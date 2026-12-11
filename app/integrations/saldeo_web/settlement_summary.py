"""Read financial settlement completeness from the authenticated Saldeo table."""
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo


SUMMARY_PATH = '/biuro/podsumowanie/wyniki-finansowe-podsumowanie.hta'
TABLE = '[qa-id="financial-settlement-table"]'
ROWS = f'{TABLE} .ds-table__rows > .ds-table__row'
PERIOD_FILTER = '[qa-id="period"]'
PERIOD = f'{PERIOD_FILTER} [qa-id="ds-period-filter-dropdown-btn"]'
PREVIOUS_PERIOD = f'{PERIOD_FILTER} [qa-id="ds-period-filter-prev-button"]:not(.ds-icon-btn--disabled)'
PAGINATOR = 'financial-settlement-summary-table ds-paginator'
RANGE = f'{PAGINATOR} .ds-paginator-wrapper__range-label'
PAGE_SIZE = f'{PAGINATOR} [qa-id="ds-select-id"]'

EXTRACT_STATES = r"""rows => rows.map(row => {
    const company = row.querySelectorAll('[qa-id^="financial-settlement-company-"]');
    const id = company.length === 1 &&
        /^financial-settlement-company-(\d+)$/.exec(company[0].getAttribute('qa-id'))?.[1];
    if (!id) return {};
    const state = (field, positive, negative) => {
        const cells = row.querySelectorAll('[qa-id="financial-settlement-' + field + '-' + id + '"]');
        if (cells.length !== 1) return null;
        const count = status => cells[0].querySelectorAll('[qa-id="financial-settlement-' +
            status + '-button-' + id + '"]').length;
        const yes = count(positive), no = count(negative);
        return yes + no === 1 ? yes === 1 : null;
    };
    return {
        id,
        company_name: company[0].textContent.trim(),
        accounting: state('complete-account', 'complete-account', 'incomplete-account'),
        payroll: state('complete-personnel', 'complete-personnel', 'incomplete-personnel'),
        documents: state('documents-received', 'documents-received', 'documents-not-received'),
    };
})"""

_COUNTS = ('accounting', 'payroll', 'documents')

TABLE_SNAPSHOT = f"""selector => {{
    const rows = Array.from(document.querySelectorAll(selector));
    return {{rows, states: JSON.stringify(({EXTRACT_STATES})(rows))}};
}}"""

TABLE_REFRESHED = f"""({{selector, before}}) => {{
    const after = ({TABLE_SNAPSHOT})(selector);
    return after.rows.length > 0 && (after.rows.length !== before.rows.length ||
        after.rows.some((row, index) => row !== before.rows[index]) || after.states !== before.states);
}}"""


def _range_parts(value):
    normalized = str(value or '').replace('\u00a0', '').replace('\u202f', '').strip()
    match = re.fullmatch(r'(\d+)\s*[-–—]\s*(\d+)\s+z\s+(\d+)', normalized)
    return tuple(map(int, match.groups())) if match else None


def summarize(period, bounds, rows):
    from .browser import _period_parts

    month = _period_parts(period)
    scope = f'{month[0]:04d}-{month[1]:02d}' if month else None
    if scope is None or bounds is None:
        return {'state': 'unverified'}
    start, end, total = bounds
    if (start, end) != (1, total) or len(rows) != total:
        return {'state': 'partial', 'period': scope, 'visible': len(rows), 'total': total}
    ids = {row.get('id') for row in rows}
    if len(ids) != total or not all(ids) or any(type(row.get(key)) is not bool for row in rows for key in _COUNTS):
        return {'state': 'unverified', 'period': scope}
    return {'state': 'ok', 'period': scope, 'companies': total,
            **{key: sum(row[key] for row in rows) for key in _COUNTS}}


def read_summary(page, config, *, today=None):
    from playwright.sync_api import TimeoutError
    from .browser import _calendar_month_pair, _period_parts, same_origin

    page.goto(urljoin(config['login_url'], SUMMARY_PATH), wait_until='domcontentloaded', timeout=45000)
    if not same_origin(page, config) or urlsplit(page.url).path != SUMMARY_PATH:
        return {'state': 'unavailable'}

    today = today or datetime.now(ZoneInfo('Europe/Warsaw')).date()
    current, previous = _calendar_month_pair(today)
    target = _period_parts(previous)
    period = page.locator(PERIOD)
    selected = _period_parts(period.inner_text())
    if selected == _period_parts(current):
        expected = period.filter(
            has_text=re.compile(r'^\s*' + r'\s+'.join(map(re.escape, previous.split())) + r'\s*$', re.IGNORECASE),
        )
        before = page.evaluate_handle(TABLE_SNAPSHOT, ROWS)
        try:
            page.locator(PREVIOUS_PERIOD).click(timeout=15000)
            expected.wait_for(state='visible')
            # The month label can change before Saldeo renders the new rows.
            page.wait_for_function(TABLE_REFRESHED, arg={'selector': ROWS, 'before': before}, timeout=15000)
        except TimeoutError:
            return {'state': 'period_unverified'}
        finally:
            before.dispose()
    elif selected != target:
        return {'state': 'period_unverified'}

    table = page.locator(TABLE)
    table.wait_for(state='visible')
    range_label = page.locator(RANGE)
    range_text = range_label.inner_text()
    bounds = _range_parts(range_text)
    if bounds and bounds[:2] != (1, bounds[2]) and bounds[2] <= 300:
        try:
            page.locator(PAGE_SIZE).click(timeout=5000)
            page.get_by_role('option', name='300', exact=True).click(timeout=5000)
            page.wait_for_function(
                '([selector, old]) => document.querySelector(selector)?.textContent.trim() !== old',
                arg=[RANGE, range_text.strip()], timeout=15000,
            )
        except TimeoutError:
            pass
        bounds = _range_parts(range_label.inner_text())
    if bounds and bounds[:2] == (1, bounds[2]):
        try:
            page.wait_for_function(
                '([selector, total]) => document.querySelectorAll(selector).length === total',
                arg=[ROWS, bounds[2]], timeout=15000,
            )
        except TimeoutError:
            pass
    rows = page.locator(ROWS).evaluate_all(EXTRACT_STATES)
    confirmed_period = period.inner_text()
    if _period_parts(confirmed_period) != target:
        return {'state': 'period_unverified'}
    summary = summarize(confirmed_period, bounds, rows)
    if summary['state'] == 'ok':
        summary.update(rows=rows, detected_on=today.isoformat())
    return summary
