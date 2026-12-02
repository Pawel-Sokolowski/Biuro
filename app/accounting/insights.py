"""Comparison and follow-up rules; missing source reads are never zero-filled."""
from datetime import date, timedelta
from app.integrations.enova.accounting import accounting_breakdown, decoded, documents, monthly_declaration_entries
from app.integrations.enova.checking import history_months

HR_LABELS = {'employee': 'Pracownicy z Enovy', 'contract_end': 'Koniec umowy',
             'medical_exam': 'Badania lekarskie', 'ohs_training': 'Szkolenie BHP'}


def _count(row, report, department, kind=None):
    counts = report.get('documents', {}).get(department)
    if department == 'accounting':
        counts = accounting_breakdown(row, counts)
    if counts is None:
        return None
    return sum(counts.values()) if kind is None else counts.get(kind, 0)


def comparison(row, month, department, kind=None):
    counts = documents(row, department)
    full = bool(decoded(row.get('checking')))
    current = None if counts is None or (kind is not None and kind not in counts and not full) else (
        sum(counts.values()) if kind is None else counts.get(kind, 0))
    history = {report['month']: report for report in row.get('history', []) if report.get('month')}
    previous = history_months(month, 1)[0]
    prior = _count(row, history.get(previous, {}), department, kind)
    delta = current - prior if current is not None and prior is not None else None
    return {'current': current, 'previous': prior, 'delta': delta,
            'percent': delta / prior * 100 if delta is not None and prior else None,
            'new': current is not None and current > 0 and prior == 0}


def previous_active_types(row, month):
    previous = history_months(month, 1)[0]
    return {kind for report in row.get('history', []) if report.get('month') == previous
            for kind, count in (accounting_breakdown(row, report.get('documents', {}).get('accounting')) or {}).items()
            if count > 0}


def declaration_issue(entry):
    status = entry.get('status')
    if status == 'not_applicable':
        return None
    if status == 'accepted' and entry.get('upo'):
        return None
    return {'sent': 'Oczekuje na UPO', 'accepted': 'Brak potwierdzenia UPO',
            'rejected': 'Odrzucona', 'failed': 'Błąd przetwarzania', 'cancelled': 'Anulowana', 'not_sent': 'Niewysłana', 'prepared': 'Przygotowana, niewysłana',
            'processing': 'Przetwarzana', 'unknown': 'status wysyłki/UPO nieustalony'}.get(status, 'Nie sprawdzono')


def hr_status(event, today=None, days=30):
    today = today or date.today()
    if event.get('status') != 'active':
        return None
    employment_end = event.get('employment_end')
    if employment_end and date.fromisoformat(employment_end) < today:
        return None
    kind = event['event_type']
    if kind == 'employee':
        return 'Aktywny'
    if not event.get('due_date'):
        return 'Bezterminowa' if kind == 'contract_end' else 'Brak terminu'
    due = date.fromisoformat(event['due_date'])
    if due < today:
        return 'Po terminie' if kind != 'contract_end' and due.year == today.year else None
    if due == today:
        return 'Dzisiaj'
    if due <= today + timedelta(days=days):
        return 'Zbliża się termin'
    return 'Późniejszy termin'


def documents_need_attention(row, department, month=None):
    counts = documents(row, department)
    if counts is None:
        return True
    expected = previous_active_types(row, month) if month and department == 'accounting' else set()
    return any(counts.get(kind, 0) == 0 for kind in expected)


def needs_attention(row, department, today, days=30, month=None):
    """Czy firma naprawdę wymaga uwagi: zaległość w dokumentach albo w deklaracji.

    Filtr nie może ukrywać zaległości dokumentów: brak dokumentów, które firma
    zwykle dostarcza w poprzednim miesiącu, jest właśnie powodem do uwagi.
    """
    if department == 'accounting' and documents_need_attention(row, department, month):
        return True
    if any(declaration_issue(entry) for entry in monthly_declaration_entries(row, department)):
        return True
    return department == 'payroll' and any(hr_status(event, today, days) in
        ('Po terminie', 'Dzisiaj', 'Zbliża się termin', 'Brak terminu')
        for event in decoded(row.get('hr')).get('events') or [])
