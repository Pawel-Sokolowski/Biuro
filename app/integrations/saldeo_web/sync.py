import json
from datetime import datetime
from zoneinfo import ZoneInfo
from app.db.dao_app_settings import get_setting, set_setting
from app.remote.boundary import endpoint as office_endpoint
from .settings import OPERATIONS_ROWS, load
from .browser import browser_lock, read_history
from .history import ingest, apply_pending, parse, verified_event_keys, verification_company_names
from .settlement_results import apply_summary


def run(stop=None):
    config = load()
    if not config['enabled']:
        return {'state': 'disabled', 'mode': 'disabled'}
    with browser_lock() as acquired:
        if not acquired:
            return {'state': 'browser_busy', 'mode': 'busy'}
        started = datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()
        stage = 'starting'
        processed = recognized = inferred = suppressed_unverified = inserted = applied = 0

        def persist_items(items):
            nonlocal processed, recognized, inferred, suppressed_unverified, inserted, applied
            accepted = []
            for item in items:
                is_completion = bool(
                    parse((str(item.get('title') or '') + '\n' + str(item.get('period') or '')).strip())
                    or parse(str(item.get('text') or '')))
                basis = item.get('completion_basis')
                if is_completion and basis not in ('verified', 'inferred_previous_month'):
                    suppressed_unverified += 1
                    continue
                if is_completion:
                    recognized += 1
                    inferred += int(basis == 'inferred_previous_month')
                accepted.append(item)
            inserted += ingest(accepted, config['history_url'])
            applied += apply_pending(verified_event_keys(accepted, config['history_url']))
            processed += len(items)

        def update_progress(current_stage, counts):
            nonlocal stage
            stage = current_stage
            set_setting('saldeo_web_status', json.dumps({
                'state': 'running', 'stage': stage, 'checked_at': started, **counts,
                'recognized': recognized, 'new': inserted, 'applied': applied,
            }))

        set_setting('saldeo_web_status', json.dumps({
            'state': 'running', 'stage': stage, 'checked_at': started,
        }))
        try:
            reader_config = config
            if config.get('item_selector') == OPERATIONS_ROWS:
                reader_config = {**config, 'verification_company_names': verification_company_names()}
            result = read_history(reader_config, stop, progress=update_progress,
                                  items_ready=persist_items,
                                  summary_ready=apply_summary if config.get('summary_enabled') else None)
            if remaining := result['items'][processed:]:
                persist_items(remaining)
            status = {'state': result['state'], 'stage': 'complete', 'pages': result.get('pages', 0),
                      'rows_seen': result.get('rows_seen', 0), 'scanned': len(result['items']),
                      'operations': result.get('operations', 0), 'verified': result.get('verified', 0),
                      'inferred': max(result.get('inferred', 0), inferred),
                      'incomplete': result.get('incomplete', 0),
                      'unverified': max(result.get('unverified', 0), suppressed_unverified),
                      'recognized': recognized, 'new': inserted, 'applied': applied,
                      'reason': result.get('reason'),
                      'checked_at': datetime.now(ZoneInfo('Europe/Warsaw')).isoformat()}
            if 'settlement_summary' in result:
                status['settlement_summary'] = result['settlement_summary']
            if result.get('unverified_reasons'):
                status['unverified_reasons'] = result['unverified_reasons']
            set_setting('saldeo_web_status', json.dumps(status))
            if result['state'] == 'login_required':
                raise RuntimeError('Saldeo wymaga logowania lub dokończenia weryfikacji.')
            if result['state'] == 'partial':
                raise RuntimeError('Historia Saldeo nie została odczytana w całości.')
            if result['state'] == 'interrupted':
                raise RuntimeError('Sprawdzenie historii Saldeo zostało przerwane.')
            return status
        except Exception as error:
            # Do not log browser exception strings: URLs or page content may contain secrets.
            try:
                current = json.loads(get_setting('saldeo_web_status') or '{}')
                if not isinstance(current, dict):
                    current = {}
            except (TypeError, ValueError):
                current = {}
            current.update(stage=stage, error_type=type(error).__name__,
                           checked_at=datetime.now(ZoneInfo('Europe/Warsaw')).isoformat())
            if current.get('state') not in ('partial', 'login_required', 'interrupted'):
                current['state'] = 'error'
            set_setting('saldeo_web_status', json.dumps(current))
            raise RuntimeError('Sprawdzenie Saldeo nieukończone. Sprawdź status w panelu Saldeo.') from None


@office_endpoint('app.integrations.saldeo_web.sync.run_now')
def run_now(actor_id, stop=None):
    from app.security.authorization import is_administrator

    if not is_administrator(actor_id):
        raise PermissionError('Tylko administrator może uruchomić odczyt Saldeo.')
    return run(stop)
