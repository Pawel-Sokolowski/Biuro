"""Read the authenticated history, including read entries, with a private browser profile.

Selectors are configured against the actual Saldeo UI. No guessed endpoint or selectors.
"""
import hashlib
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo
from app.db.dao_conn import get_coordination_conn
from app.config import get_data_dir
from app.utils.saldeo_names import name_key as _normalized_context, notification_company_name
from .executable import resolve as resolve_browser


DOCUMENT_LIST_PATH = '/biuro/dokumenty/lista-dokumentow.hta'
MONTH_LABELS = ('', 'styczeń', 'luty', 'marzec', 'kwiecień', 'maj', 'czerwiec',
                'lipiec', 'sierpień', 'wrzesień', 'październik', 'listopad', 'grudzień')
OPERATIONS_EXTRACT = """nodes => nodes.slice(0, 1000).flatMap((row, index) => {
    const read = selector => (row.querySelector(selector)?.innerText || '').trim();
    const cell = n => read(':scope > bs-mat-cell.col-order-' + n);
    const type = cell(1);
    if (type.toLowerCase() !== 'komplet dokumentów') return [];
    const company = cell(2).replace(/\\s+/g, ' ');
    const period = cell(6);
    const time = cell(5);
    const actionCell = row.querySelector(':scope > bs-mat-cell.col-order-7');
    const actions = actionCell ? [...actionCell.querySelectorAll('button')]
        .filter(button => button.innerText.trim() === 'Przejdź') : [];
    const title = company + ' - Komplet dokumentów';
    return [{row_index: index, company, period, time, title, action_count: actions.length}];
})"""


@contextmanager
def browser_lock():
    with get_coordination_conn() as conn:
        acquired = conn.execute('SELECT pg_try_advisory_xact_lock(748214)').fetchone()[0]
        yield acquired


def profile_path():
    from app.config import get_dsn
    # Isolate offices that share one Windows account.
    path = get_data_dir() / 'saldeo-browser' / hashlib.sha256(get_dsn().encode()).hexdigest()[:24]
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return str(path)


def same_origin(page, config):
    actual, expected = urlsplit(page.url), urlsplit(config['login_url'])
    return (actual.scheme, actual.hostname, actual.port or 443) == (expected.scheme, expected.hostname, expected.port or 443)


def open_authenticated_history(page, config):
    """Open the history, attempting one sign-in when the session has expired."""
    from playwright.sync_api import TimeoutError

    history = config['history_url']
    page.goto(history, wait_until='domcontentloaded', timeout=45000)
    if not same_origin(page, config):
        return False
    marker = page.locator(config['logged_in_selector']).filter(visible=True).first
    login = page.locator(config['username_selector']).filter(visible=True).first
    # The history shell and login form can both be rendered after DOMContentLoaded.
    try:
        marker.or_(login).first.wait_for(state='visible')
    except TimeoutError:
        if urlsplit(page.url).path != urlsplit(config['login_url']).path:
            raise
    if marker.is_visible() and not login.is_visible():
        return same_origin(page, config)
    if not config['username'] or not config['password_enc']:
        return False

    page.goto(config['login_url'], wait_until='domcontentloaded', timeout=45000)
    if not same_origin(page, config):
        return False
    try:
        login.wait_for(state='visible')
        if not attempt_saved_login(page, config):
            return False
        marker.wait_for(state='visible')
        if not same_origin(page, config):
            return False
        page.goto(history, wait_until='domcontentloaded', timeout=45000)
        if not same_origin(page, config):
            return False
        marker.wait_for(state='visible')
    except TimeoutError:
        return False
    return same_origin(page, config)


def read_history(config, stop=None, progress=None, *, summary_ready=None, items_ready=None):
    from playwright.sync_api import sync_playwright
    from app.integrations.saldeo_web.settings import OPERATIONS_ROWS, validate
    validate(config)
    items = []
    pages = rows_seen = 0
    operations = verified = inferred = incomplete = 0
    unverified = Counter()
    seen_pages = set()
    seen_operations = set()
    seen_completions = set()
    summary = None
    company_names = config.get('verification_company_names', {})
    published = 0

    def result(state, *, reason=None):
        return {'state': state, 'items': items[:5000], 'pages': pages,
                'rows_seen': rows_seen, 'operations': operations, 'verified': verified,
                'inferred': inferred, 'incomplete': incomplete, 'unverified': unverified.total(),
                **({'unverified_reasons': dict(unverified)} if unverified else {}),
                'reason': reason, **({'settlement_summary': summary} if summary is not None else {})}

    def report(stage):
        nonlocal published
        if items_ready and published < min(len(items), 5000):
            batch = items[published:5000]
            items_ready(batch)
            published += len(batch)
        if progress:
            progress(stage, {'pages': pages, 'rows_seen': rows_seen, 'items': len(items),
                             'operations': operations, 'verified': verified,
                             'inferred': inferred, 'incomplete': incomplete,
                             'unverified': unverified.total(),
                             **({'settlement_summary': summary} if summary is not None else {}),
                             **({'unverified_reasons': dict(unverified)} if unverified else {})})

    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(profile_path(), executable_path=resolve_browser(config), headless=True,
                                                       accept_downloads=False, service_workers='allow')
        try:
            page = context.pages[0] if context.pages else context.new_page()
            # The operations table is an Angular view: give it time on a slow office link.
            page.set_default_timeout(45000)
            report('opening_history')
            if not open_authenticated_history(page, config):
                report('login_required')
                return result('login_required', reason='login_required')
            if config.get('summary_enabled') and (stop is None or not stop.is_set()):
                from playwright.sync_api import Error as BrowserError
                from .settlement_summary import read_summary

                report('opening_summary')
                summary_page = context.new_page()
                summary_page.set_default_timeout(20000)
                try:
                    snapshot = read_summary(summary_page, config)
                except BrowserError:
                    snapshot = {'state': 'unavailable'}
                finally:
                    summary_page.close()
                summary = (summary_ready(snapshot) if summary_ready is not None else
                           {key: value for key, value in snapshot.items() if key != 'rows'})
                report('settlement_summary_read')
            if config.get('open_selector'):
                page.locator(config['open_selector']).first.click()
            while True:
                if stop and stop.is_set():
                    report('interrupted')
                    return result('interrupted', reason='stopped')
                marker = _history_page_marker(page, config)
                if marker in seen_pages:
                    report('pagination_loop')
                    return result('partial', reason='pagination_loop')
                seen_pages.add(marker)
                # Require a positive page marker, never treat a failed selector as an empty success.
                page.locator(config['logged_in_selector']).first.wait_for(state='visible')
                # The list renders in place: wait for rows, or for the paginator that an
                # account without operations still shows, instead of timing out on rows.
                ready = page.locator(config['item_selector']).or_(
                    page.locator('input[qa-id="paginatorPage"]'))
                if config.get('empty_selector'):
                    ready = ready.or_(page.locator(config['empty_selector']))
                ready.first.wait_for(state='visible')
                rows = page.locator(config['item_selector']).filter(visible=True)
                row_count = rows.count()
                if row_count == 0:
                    empty = config.get('empty_selector')
                    if not empty or not page.locator(empty).filter(visible=True).count():
                        report('rows_not_found')
                        return result('partial', reason='rows_not_found')
                pages += 1
                rows_seen += row_count
                if config['item_selector'] == OPERATIONS_ROWS:
                    batch = rows.evaluate_all(OPERATIONS_EXTRACT)
                    operations += len(batch)
                    for index, operation in enumerate(batch):
                        if stop is not None and stop.is_set():
                            report('interrupted')
                            return result('interrupted', reason='stopped')
                        if index and index % 10 == 0:
                            report('verifying_operations')
                        company = notification_company_name(operation.get('company'), company_names)
                        period = str(operation.get('period') or '').strip()
                        if not company or not period:
                            unverified['operation_context_missing'] += 1
                            continue
                        key = (_normalized_context(company), _normalized_context(period))
                        if key in seen_operations:
                            continue
                        seen_operations.add(key)
                        if operation.get('action_count') != 1:
                            unverified['action_ambiguous'] += 1
                            continue
                        completions, verification_reason, restored = _verify_operation(
                            page, config, {**operation, 'company': company},
                        )
                        if not restored:
                            unverified[verification_reason or 'history_restore_failed'] += 1
                            report('history_restore_failed')
                            return result('partial', reason='history_restore_failed')
                        if not completions:
                            if verification_reason == 'completion_unchecked':
                                incomplete += 1
                            else:
                                unverified[verification_reason or 'completion_not_confirmed'] += 1
                        for completion in completions:
                            key = (_normalized_context(completion['company']),
                                   _normalized_context(completion['period']))
                            if key in seen_completions:
                                continue
                            seen_completions.add(key)
                            items.append(completion)
                            if completion['completion_basis'] == 'inferred_previous_month':
                                inferred += 1
                            else:
                                verified += 1
                        if items_ready and items and not published:
                            report('verifying_operations')
                else:
                    batch = rows.evaluate_all('''nodes => nodes.slice(0,1000).map(e => ({
                    id: e.getAttribute('data-notification-id') || e.getAttribute('data-id') || '',
                    text: e.innerText, time: e.querySelector('time')?.getAttribute('datetime') || '',
                    title: e.querySelector('.content-col .font-14')?.innerText || '',
                    period: e.querySelector('.content-col .font-12-grey')?.innerText || ''}))''')
                    items.extend(batch)
                report('history_page_read')
                if len(items) >= 5000:
                    return result('partial', reason='item_limit')
                if not config['next_selector']:
                    # Explicitly partial: absence of a configured paginator does not prove full history.
                    return result('partial', reason='paginator_not_configured')
                advance = pages < config['max_pages']
                has_next_page = _next_page(page, config, advance=advance)
                if has_next_page is None:
                    report('paginator_not_found')
                    return result('partial', reason='paginator_not_found')
                if not has_next_page:
                    report('history_complete')
                    return result('ok')
                if not advance:
                    report('page_limit')
                    return result('partial', reason='page_limit')
                if stop:
                    if stop.wait(config['pause_seconds']):
                        report('interrupted')
                        return result('interrupted', reason='stopped')
                else:
                    page.wait_for_timeout(config['pause_seconds'] * 1000)
        finally:
            context.close()


def _history_page_marker(page, config):
    paginators = page.locator('input[qa-id="paginatorPage"]')
    count = paginators.count()
    if count:
        values = tuple(paginators.nth(index).input_value() for index in range(count))
        return ('page', values) if len(set(values)) == 1 else ('page_ambiguous', values)
    rows = page.locator(config['item_selector']).all_inner_texts()
    signature = hashlib.sha256('\n'.join(rows).encode()).hexdigest()
    return ('rows', urlsplit(page.url).path, signature)


def _period_parts(period):
    from app.utils.saldeo_status import MONTHS

    match = re.fullmatch(r'([^\W\d_]+)\s+(\d{4})', str(period or '').strip(), re.UNICODE)
    if not match:
        return None
    month = MONTHS.get(match.group(1).casefold())
    year = int(match.group(2))
    return (year, month) if month and 2000 <= year <= 2100 else None


def _calendar_month_pair(today):
    current = f'{MONTH_LABELS[today.month]} {today.year}'
    previous_date = date(today.year, today.month, 1) - timedelta(days=1)
    previous = f'{MONTH_LABELS[previous_date.month]} {previous_date.year}'
    return current, previous


def _completion_outputs(operation, current_state, previous_state, today):
    current_period, previous_period = _calendar_month_pair(today)
    if _normalized_context(operation['period']) != _normalized_context(current_period):
        if current_state != 'complete':
            return []
        targets = [(operation['period'], 'verified', operation['period'])]
    else:
        targets = []
        if previous_state == 'complete':
            targets.append((previous_period, 'verified', previous_period))
        if current_state == 'complete':
            if previous_state == 'unchecked':
                targets = [(previous_period, 'inferred_previous_month', current_period)]
            elif previous_state == 'complete':
                targets.append((current_period, 'verified', current_period))

    return [{
        'company': operation['company'],
        'title': operation['company'] + ' - Komplet dokumentów',
        'period': period,
        'source_period': source_period,
        'time': operation.get('time', ''),
        'completion_basis': basis,
        'text': (operation['company'] + ' - Komplet dokumentów\n' + period
                 + ('\nLokalne wnioskowanie na podstawie zaznaczenia miesiąca '
                    + current_period + '; Saldeo nie zostało zmienione.'
                    if basis == 'inferred_previous_month' else '')),
    } for period, basis, source_period in targets]


def _inspect_document_list(page, config, operation):
    from playwright.sync_api import TimeoutError

    if not same_origin(page, config) or urlsplit(page.url).path != DOCUMENT_LIST_PATH:
        return 'unverified', 'destination_mismatch'

    company_field = page.locator('input[qa-id="clientId-input-selected"]')
    period_button = page.locator('button[qa-id="open-period-drop-down"]')
    document_rows = page.locator('bs-mat-table .mat-row').filter(visible=True)
    try:
        company_field.first.wait_for(state='visible')
        period_button.first.wait_for(state='visible')
        document_rows.first.wait_for(state='visible')
    except TimeoutError:
        return 'unverified', 'destination_timeout'
    if company_field.count() != 1 or period_button.count() != 1 or document_rows.count() == 0:
        return 'unverified', 'destination_context_ambiguous'
    period = period_button.evaluate('''element => {
        const clone = element.cloneNode(true);
        clone.querySelectorAll('mat-icon').forEach(icon => icon.remove());
        return clone.textContent.trim();
    }''')
    company_names = config.get('verification_company_names', {})
    expected_name = _normalized_context(notification_company_name(operation['company'], company_names))
    actual_name = _normalized_context(notification_company_name(company_field.input_value(), company_names))
    known_names = company_names.get(expected_name, ())
    if actual_name != expected_name and actual_name not in known_names:
        return 'unverified', 'destination_company_mismatch'
    if _normalized_context(period) != _normalized_context(operation['period']):
        return 'unverified', 'destination_period_mismatch'
    period_parts = _period_parts(operation['period'])
    query = parse_qsl(urlsplit(page.url).query)
    if (not period_parts
            or sum(key == 'clientId' for key, _value in query) != 1
            or sum(key == 'year' for key, _value in query) != 1
            or sum(key == 'month' for key, _value in query) != 1
            or not dict(query).get('clientId')):
        return 'unverified', 'destination_context_mismatch'
    try:
        query_period = (int(dict(query)['year']), int(dict(query)['month']))
    except ValueError:
        return 'unverified', 'destination_context_mismatch'
    if query_period != period_parts:
        return 'unverified', 'destination_period_mismatch'

    markers = page.locator('[qa-id="document-completed-info-id"]')
    if markers.count() != 1:
        return ('unchecked', None) if markers.count() == 0 else ('unverified', 'completion_marker_ambiguous')
    icons = markers.locator('mat-icon')
    if icons.count() != 1:
        return 'unverified', 'completion_marker_ambiguous'
    icon = _normalized_context(icons.inner_text())
    if icon == 'check_circle_outline':
        return 'complete', None
    if icon == 'radio_button_unchecked':
        return 'unchecked', None
    return 'unverified', 'completion_not_confirmed'


def _period_url(page, period):
    parts = _period_parts(period)
    current_url = urlsplit(page.url)
    query = parse_qsl(current_url.query, keep_blank_values=True)
    if (current_url.path != DOCUMENT_LIST_PATH or not parts
            or sum(key == 'clientId' for key, _value in query) != 1
            or sum(key == 'year' for key, _value in query) != 1
            or sum(key == 'month' for key, _value in query) != 1
            or not dict(query).get('clientId')):
        return None
    new_query = [(key, value) for key, value in query if key not in ('year', 'month')]
    new_query.extend((('year', str(parts[0])), ('month', str(parts[1]))))
    return urlunsplit((current_url.scheme, current_url.netloc, current_url.path,
                       urlencode(new_query), current_url.fragment))


def _inspect_previous_period(page, config, operation, period):
    from playwright.sync_api import TimeoutError

    original_url = page.url
    target_url = _period_url(page, period)
    if not target_url:
        return 'unverified', False
    try:
        page.goto(target_url, wait_until='domcontentloaded', timeout=45000)
        state, _reason = _inspect_document_list(
            page, config, {'company': operation['company'], 'period': period})
    except TimeoutError:
        state = 'unverified'
    try:
        page.goto(original_url, wait_until='domcontentloaded', timeout=45000)
        restored, _reason = _inspect_document_list(page, config, operation)
    except TimeoutError:
        return state, False
    return state, restored == 'complete' or restored == 'unchecked'


def _restore_history_page(page, config, history_url, page_number):
    from playwright.sync_api import TimeoutError

    history_path = urlsplit(history_url).path
    try:
        if not same_origin(page, config) or urlsplit(page.url).path != history_path:
            page.go_back(wait_until='domcontentloaded', timeout=30000)
        if not same_origin(page, config) or urlsplit(page.url).path != history_path:
            page.goto(history_url, wait_until='domcontentloaded', timeout=45000)
        if not same_origin(page, config):
            return False
        page.locator(config['logged_in_selector']).first.wait_for(state='visible')
        if page_number is not None:
            paginators = page.locator('input[qa-id="paginatorPage"]')
            count = paginators.count()
            if not count:
                return False
            values = [paginators.nth(index).input_value() for index in range(count)]
            if len(set(values)) != 1:
                return False
            paginator = paginators.first
            current = paginator.input_value()
            if current != page_number:
                previous = page.locator(config['item_selector']).all_inner_texts()
                paginator.fill(page_number)
                paginator.press('Enter')
                page.wait_for_function(
                    '''s => {
                        const input = document.querySelector('input[qa-id="paginatorPage"]');
                        const inputs = Array.from(document.querySelectorAll('input[qa-id="paginatorPage"]'));
                        const rows = JSON.stringify(Array.from(document.querySelectorAll(s.selector)).map(e=>e.innerText));
                        return input && inputs.every(item=>item.value === s.pageNumber) &&
                            rows !== JSON.stringify(s.previous);
                    }''',
                    arg={'selector': config['item_selector'], 'pageNumber': page_number, 'previous': previous})
        page.locator(config['item_selector']).first.wait_for(state='visible')
        return True
    except TimeoutError:
        return False


def _verify_operation(page, config, operation, *, today=None):
    from playwright.sync_api import TimeoutError

    history_url = page.url
    today = today or datetime.now(ZoneInfo('Europe/Warsaw')).date()
    pair_restore_failed = False
    paginator = page.locator('input[qa-id="paginatorPage"]').first
    page_number = paginator.input_value() if paginator.count() else None
    row = page.locator(config['item_selector']).filter(visible=True).nth(operation['row_index'])
    buttons = row.locator(':scope > bs-mat-cell.col-order-7 button')
    actions = []
    for index in range(buttons.count()):
        button = buttons.nth(index)
        if ' '.join(button.inner_text().split()) == 'Przejdź':
            actions.append(button)
    if len(actions) != 1:
        return [], 'action_ambiguous', True

    completions = []
    reason = None
    try:
        actions[0].click()
        page.wait_for_url(lambda url: urlsplit(url).path == DOCUMENT_LIST_PATH, timeout=30000)
        current_state, reason = _inspect_document_list(page, config, operation)
        current_period, previous_period = _calendar_month_pair(today)
        if (_normalized_context(operation['period']) == _normalized_context(current_period)
                and current_state != 'unverified'):
            previous_state, previous_restored = _inspect_previous_period(
                page, config, operation, previous_period)
            if not previous_restored:
                reason = 'previous_period_restore_failed'
                pair_restore_failed = True
            else:
                completions = _completion_outputs(
                    operation, current_state, previous_state, today)
                if not completions:
                    reason = ('previous_period_unverified' if previous_state == 'unverified'
                              else 'completion_unchecked')
        elif current_state == 'complete':
            completions = _completion_outputs(operation, current_state, 'unverified', today)
        elif current_state == 'unchecked':
            reason = 'completion_unchecked'
    except TimeoutError:
        reason = 'destination_timeout'
    restored = _restore_history_page(page, config, history_url, page_number)
    return completions, reason, restored and not pair_restore_failed


def _next_page(page, config, *, advance=True):
    """Check for a next page and optionally open it.

    False means complete and None means the control could not be verified.

    Saldeo has two paginators: a page-number input (qa-id=paginatorPage with a max) and,
    for custom views, a next/prev button. Both are supported so an existing installation
    keeps working after the default changed.
    """
    control = page.locator(config['next_selector']).first
    if not control.count() or not control.is_visible():
        return None
    is_input = control.evaluate('e => e.tagName.toLowerCase()') == 'input'
    if is_input:
        maximum = str(control.get_attribute('max') or '').strip()
        current = str(control.input_value() or '1').strip()
        paginators = page.locator('input[qa-id="paginatorPage"]')
        count = paginators.count()
        if count > 1:
            values = [paginators.nth(index).input_value() for index in range(count)]
            maxima = [paginators.nth(index).get_attribute('max') for index in range(count)]
            if len(set(values)) != 1 or len(set(maxima)) != 1:
                return None
        if maximum.isdigit() and current.isdigit() and int(current) >= int(maximum):
            return False
    elif control.is_disabled() or control.get_attribute('aria-disabled') == 'true':
        return False
    if not advance:
        return True
    previous = page.locator(config['item_selector']).all_inner_texts()
    if is_input:
        next_page = str(int(current) + 1 if current.isdigit() else 2)
        control.fill(next_page)
        control.press('Enter')
    else:
        control.click()
    page.wait_for_function('''s => JSON.stringify(Array.from(document.querySelectorAll(s.selector)).map(e=>e.innerText)) !== JSON.stringify(s.previous)''',
                           arg={'selector': config['item_selector'], 'previous': previous})
    return True


def attempt_saved_login(page,config):
    """Submit only unique visible controls on the configured HTTPS origin."""
    selectors = ('username_selector','password_selector','submit_selector')
    if not same_origin(page,config) or not config.get('username') or not config.get('password_enc') or not all(config.get(k) for k in selectors):
        return False
    controls = [page.locator(config[key]) for key in selectors]
    if not all(control.count()==1 and control.is_visible() for control in controls):
        return False
    from app.utils.crypto import decrypt_password
    controls[0].fill(config['username'])
    if not same_origin(page, config):
        return False
    controls[1].fill(decrypt_password(config['password_enc']))
    if not same_origin(page, config):
        return False
    controls[2].click()
    return True


def _confirm_history(context, page, config):
    """Open the operations list in the same session and wait for its table."""
    from playwright.sync_api import TimeoutError
    try:
        page.goto(config['history_url'], wait_until='domcontentloaded', timeout=60000)
        if not same_origin(page, config):
            return False
        # Either rows or the paginator must appear; an account with no operations still
        # renders the paginator, so this never waits for content that cannot exist.
        page.locator(config['item_selector']).or_(page.locator('input[qa-id="paginatorPage"]')).first.wait_for(
            state='visible', timeout=60000)
    except TimeoutError:
        return False
    except Exception:
        return False
    return same_origin(page, config)


def login_window(actor_id=None):
    """Interactive login under the same Windows account as the worker, max 15 minutes."""
    from playwright.sync_api import sync_playwright
    from app.integrations.saldeo_web.settings import load, validate
    config = load()
    # Opening a manual login window must not depend on configured monitoring CSS.
    validate({**config, 'enabled':False})
    with browser_lock() as acquired:
        if not acquired:
            raise ValueError('Przeglądarka jest używana przez worker. Spróbuj po zakończeniu sprawdzenia.')
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(profile_path(), executable_path=resolve_browser(config), headless=False,
                                                           accept_downloads=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(config['login_url'], wait_until='domcontentloaded', timeout=45000)
                deadline = time.monotonic() + 900
                learned = False
                attempted = False
                # The Saldeo header is an Angular app: after signing in it needs several
                # seconds before the notification marker is rendered.
                page.set_default_timeout(30000)
                while context.pages and time.monotonic() < deadline:
                    try:
                        page = context.pages[0]
                        if same_origin(page,config):
                            marker = config.get('logged_in_selector')
                            if marker and page.locator(marker).first.is_visible():
                                # The marker lives in the header, so it is also present on the
                                # history page: confirm the list itself before reporting success.
                                return _confirm_history(context, page, config)
                            if actor_id and not learned:
                                learned = remember_login_fields(page,actor_id)
                                if learned:
                                    config = load()
                            if not attempted:
                                try:
                                    attempted = attempt_saved_login(page,config)
                                except Exception as error:
                                    # Never log Playwright errors: they can contain filled credentials.
                                    attempted = True
                                    import logging
                                    logging.getLogger(__name__).warning('saldeo_interactive_login_failed error_type=%s',type(error).__name__)
                        page.wait_for_timeout(500)
                    except Exception:
                        break
            finally:
                try:
                    context.close()
                except Exception:
                    pass  # Closing the browser manually already closes its context.

    return False


def remember_login_fields(page, actor_id):
    """Learn verified, unique visible controls. Never read values entered by the user."""
    from app.integrations.saldeo_web.settings import load, KEY, LOGIN_SELECTORS
    candidates = LOGIN_SELECTORS
    if not all(page.locator(selector + ':visible').count()==1 for selector in candidates.values()):
        return False
    from app.security.authorization import is_administrator
    if not is_administrator(actor_id):
        return False
    import json
    from app.db.dao_app_settings import set_setting
    config = load()
    # Preserve existing user mappings and every setting, including enabled state.
    changed = False
    for key,selector in candidates.items():
        if not config.get(key):
            config[key] = selector
            changed = True
    if changed:
        set_setting(KEY,json.dumps(config,ensure_ascii=False))
    return True
