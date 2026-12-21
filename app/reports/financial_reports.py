"""Aging of open sales invoices and evidence for a review of client fees."""
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.db.dao_invoices import INVOICE_BUYER_NAME_SQL
from app.db.dao_payments import INVOICE_PAYMENT_MATCH, LAST_BANK_STATEMENT_IMPORT_DAY, contractor_key
from app.remote.boundary import endpoint as office_endpoint
from app.security.authorization import allowed_tabs, can
from app.utils.months import current_month, previous_month

AGING_BUCKETS = (
    ('due_soon', 'Dziś i do 7 dni'),
    ('later', 'Termin za ponad 7 dni'),
    ('overdue_1_7', '1–7 dni po terminie'),
    ('overdue_8_30', '8–30 dni po terminie'),
    ('overdue_31_plus', 'Ponad 30 dni po terminie'),
    ('no_due_date', 'Brak terminu'),
)
ZERO = Decimal('0.00')


def warsaw_today():
    return datetime.now(ZoneInfo('Europe/Warsaw')).date()


def _require_finances(actor_id):
    if 'Raporty' not in allowed_tabs(actor_id) or not can(actor_id, 'can_view_finances'):
        raise PermissionError('Do tego raportu wymagany jest dostęp do Raportów i finansów.')


def _iso_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.isoformat() == value else None


# A final invoice includes the source balance. Keep a single payable entry in the report.
OPEN_INVOICE_FILTER = """
    i.status = 'wystawiona' AND i.cancelled_at IS NULL
    AND i.rodzaj IN ('faktura', 'zaliczkowa', 'korekta')
    AND i.kwota_brutto > 0
    AND (i.rodzaj = 'korekta' OR i.ksef_paid_in_full IS NOT TRUE)
    AND NOT EXISTS (
        SELECT 1 FROM faktury_kosz trash WHERE trash.faktura_id = i.id AND trash.restored_at IS NULL
    )
    AND NOT EXISTS (
        SELECT 1 FROM faktury final
        WHERE final.dokument_zrodlowy_id = i.id AND final.status = 'wystawiona'
          AND final.cancelled_at IS NULL
    )
"""
INVOICE_PAYMENT_TOTAL = f"SELECT SUM(p.kwota) FROM faktury_platnosci p WHERE {INVOICE_PAYMENT_MATCH}"
OPEN_INVOICE_BALANCE = f"i.kwota_brutto - COALESCE(({INVOICE_PAYMENT_TOTAL}), 0)"


def _aging_bucket(today, due):
    if due is None:
        return 'no_due_date'
    days = (today - due).days
    if days > 30:
        return 'overdue_31_plus'
    if days > 7:
        return 'overdue_8_30'
    if days > 0:
        return 'overdue_1_7'
    return 'due_soon' if days >= -7 else 'later'


@office_endpoint('app.reports.financial_reports.receivables_report')
def receivables_report(company_ids: list[int], actor_id: int) -> dict:
    _require_finances(actor_id)
    today = warsaw_today()
    buyer = INVOICE_BUYER_NAME_SQL.replace('f.', 'i.')
    scope = 'AND i.firma_id = ANY(%s)' if company_ids else ''
    with get_conn() as conn:
        invoices = conn.execute(f"""
            SELECT i.id, i.firma_id, i.kontrahent_id, i.numer, i.termin_platnosci, i.promised_payment_date,
                   COALESCE(NULLIF(i.nabywca_nip, ''), c.nip, k.nip) AS nip,
                   COALESCE({company_label_sql('c')}, {buyer}) AS buyer,
                   i.kwota_brutto - COALESCE(payments.paid, 0) AS balance,
                   (SELECT max(log.sent_at AT TIME ZONE 'Europe/Warsaw')::date
                    FROM email_reminder_log log
                    WHERE log.kind = 'payments' AND log.target = i.id::text AND log.status = 'sent'
                   ) AS last_reminder
            FROM faktury i
            LEFT JOIN firmy c ON c.id = i.firma_id
            LEFT JOIN kontrahenci k ON k.id = i.kontrahent_id
            CROSS JOIN LATERAL ({INVOICE_PAYMENT_TOTAL}) payments(paid)
            WHERE {OPEN_INVOICE_FILTER} {scope} AND i.kwota_brutto > COALESCE(payments.paid, 0)
            ORDER BY i.termin_platnosci NULLS LAST, i.id
        """, (company_ids,) if company_ids else ()).fetchall()
        bank = conn.execute('SELECT wartosc FROM app_settings WHERE klucz = %s',
                            (LAST_BANK_STATEMENT_IMPORT_DAY,)).fetchone()
    zero_balances = dict.fromkeys((bucket for bucket, _ in AGING_BUCKETS), ZERO)
    totals = zero_balances.copy()
    clients = {}
    for invoice in invoices:
        key = contractor_key(dict(invoice))
        client = clients.setdefault(key, {
            'buyer': invoice['buyer'], 'balances': zero_balances.copy(), 'invoices': [], 'last_reminder': None,
        })
        due = _iso_date(invoice['termin_platnosci'])
        bucket = _aging_bucket(today, due)
        balance = invoice['balance']
        totals[bucket] += balance
        client['balances'][bucket] += balance
        client['invoices'].append({
            'id': invoice['id'], 'number': invoice['numer'], 'balance': balance, 'bucket': bucket, 'due': due,
            'promised_payment_date': invoice['promised_payment_date'], 'last_reminder': invoice['last_reminder'],
        })
        if invoice['last_reminder'] and (not client['last_reminder'] or invoice['last_reminder'] > client['last_reminder']):
            client['last_reminder'] = invoice['last_reminder']
    for client in clients.values():
        client['total'] = sum(client['balances'].values(), ZERO)
    return {
        'date': today, 'statement_date': _iso_date(bank[0]) if bank else None,
        'totals': totals, 'total': sum(totals.values(), ZERO),
        'clients': sorted(clients.values(), key=lambda row: (-row['total'], row['buyer'].casefold())),
    }


@office_endpoint('app.reports.financial_reports.save_promised_payment_date')
def save_promised_payment_date(invoice_id: int, expected_date: date | None, new_date: date | None, actor_id: int) -> None:
    _require_finances(actor_id)
    if new_date is not None and type(new_date) is not date:
        raise ValueError('Podaj prawidłową datę obiecanej wpłaty.')
    with get_conn() as conn:
        invoice = conn.execute(f"""
            SELECT i.promised_payment_date FROM faktury i
            WHERE i.id = %s AND {OPEN_INVOICE_FILTER} AND {OPEN_INVOICE_BALANCE} > 0
            FOR UPDATE OF i
        """, (invoice_id,)).fetchone()
        if not invoice or invoice[0] != expected_date:
            raise ValueError('Dane faktury zmieniły się. Odśwież raport.')
        if invoice[0] == new_date:
            return
        conn.execute('UPDATE faktury SET promised_payment_date = %s WHERE id = %s', (new_date, invoice_id))
        conn.execute("""
            INSERT INTO audit_log(tabela, rekord_id, akcja, uzytkownik_id, szczegoly)
            VALUES ('faktury', %s, 'promised_payment_date', %s, %s)
        """, (invoice_id, actor_id, f'{expected_date or "—"} → {new_date or "—"}'))


def _pricing_rows(companies, months, work_rows, counts, foreign_currency):
    month_data = {}
    for row in work_rows:
        key = (row['firma_id'], row['sekcja'], row['miesiac'])
        slot = month_data.setdefault(key, {
            'seconds': 0, 'extra_seconds': 0, 'main': ZERO, 'extra': ZERO, 'cost': ZERO,
        })
        slot['seconds'] += row['sekundy']
        slot['extra_seconds'] += row['sek_dodatkowy']
        slot['main'] += Decimal(str(row['cena_glowna']))
        slot['extra'] += Decimal(str(row['cena_dodatkowa']))
        slot['cost'] += Decimal(str(row['koszt']))

    report = []
    for company in companies:
        company_id = company['id']
        for section in ('ksiegowosc', 'kadry'):
            measured = [month_data[(company_id, section, month)] for month in months
                        if (company_id, section, month) in month_data]
            documents = [counts[('ksiegowosc', company_id, month)] for month in months
                         if ('ksiegowosc', company_id, month) in counts] if section == 'ksiegowosc' else []
            limit = (company['limit_dokumentow'] or 0) if section == 'ksiegowosc' else 0
            fixed_fee = company[f'stala_kwota_{section}']
            fees = sum((slot['main'] + slot['extra'] for slot in measured), ZERO)
            cost = sum((slot['cost'] for slot in measured), ZERO)
            losses = sum(ZERO < slot['main'] + slot['extra'] < slot['cost'] for slot in measured)
            unbilled_extra = sum(slot['extra_seconds'] > 0 and slot['main'] > 0 and slot['extra'] <= 0
                                 for slot in measured)
            over_limit = sum(count > limit for count in documents) if limit > 0 else 0
            reasons = []
            fees_comparable = company_id not in foreign_currency
            if fees_comparable and fixed_fee and unbilled_extra == 3:
                reasons.append('3 mies. pracy dodatkowej bez osobnej opłaty przy stałej cenie')
            if fees_comparable and losses >= 2:
                reasons.append(f'{losses} mies. z kosztem pracy wyższym od sprzedaży')
            if company['fakturowac'] and company['fakturowac_ksiegowosc'] and over_limit >= 2:
                reasons.append(f'{over_limit} mies. powyżej limitu dokumentów')
            if reasons:
                report.append({
                    'buyer': company['buyer'], 'section': section, 'reasons': reasons,
                    'fixed_fee': Decimal(str(fixed_fee)).quantize(Decimal('0.01')) if fixed_fee else None,
                    'revenue': fees if fees_comparable and any(slot['main'] or slot['extra'] for slot in measured) else None,
                    'cost': cost if cost else None, 'seconds': sum(slot['seconds'] for slot in measured),
                    'extra_seconds': sum(slot['extra_seconds'] for slot in measured),
                    'document_count': sum(documents) if documents else None, 'document_months': len(documents),
                    'limit': limit if limit > 0 else None,
                })
    return sorted(report, key=lambda row: (-len(row['reasons']), row['buyer'].casefold(), row['section']))


@office_endpoint('app.reports.financial_reports.client_pricing_report')
def client_pricing_report(company_ids: list[int], end_month: str, actor_id: int) -> dict:
    from app.reports.import_dao import _profitability_data
    from app.reports.import_parse import MIN_YEAR

    _require_finances(actor_id)
    last = _iso_date(f'{end_month}-01')
    if not last or last.year < MIN_YEAR or end_month >= current_month(warsaw_today()):
        raise ValueError('Wybierz zakończony miesiąc.')
    prior = previous_month(end_month)
    months = [month for month in (previous_month(prior), prior, end_month) if int(month[:4]) >= MIN_YEAR]
    scope = 'f.id = ANY(%s)' if company_ids else "f.status = 'Aktywne'"
    with get_conn() as conn:
        companies = conn.execute(f"""
            SELECT f.id, {company_label_sql('f')} AS buyer, f.limit_dokumentow,
                   f.stala_kwota_ksiegowosc, f.stala_kwota_kadry, f.fakturowac, f.fakturowac_ksiegowosc
            FROM firmy f WHERE {scope}
        """, (company_ids,) if company_ids else ()).fetchall()
    if not companies:
        return {'months': months, 'rows': [], 'foreign_currency_clients': 0}
    work_rows, counts, foreign_currency = _profitability_data(
        [company['id'] for company in companies], months, issued_only=True)
    return {
        'months': months, 'rows': _pricing_rows(companies, months, work_rows, counts, foreign_currency),
        'foreign_currency_clients': len(foreign_currency),
    }
