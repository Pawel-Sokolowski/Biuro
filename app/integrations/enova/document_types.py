"""Enova symbols used by the monthly count and the company settings."""

SALES_SYMBOLS = frozenset(('SPU', 'SPR', 'SPD', 'SPT', 'SPUUE', 'SPTUE', 'SPUEX', 'SPTEX', 'VME'))
PURCHASE_SYMBOLS = frozenset(('ZR', 'ZP', 'ZT', 'ZUE', 'ZŚT', 'ZST'))
WEIGHTED_SYMBOLS = frozenset(('WBEW', 'RKEW', 'RKVE'))
LEGACY_GROUPS = frozenset(('SPU', 'ZR', 'BANK', 'POZ'))
SYMBOL_MODE = 'symbols'

SYMBOL_LABELS = {
    'SPU': 'Sprzedaż', 'ZR': 'Zakup', 'DW': 'Dokument wewnętrzny',
    'AMO': 'Amortyzacja', 'DR': 'Dokument rozliczeniowy',
    'DWNNC': 'Dokument wewnętrzny – nabycie należny',
    'DWNNZ': 'Dokument wewnętrzny – nabycie naliczony',
    'LPEW': 'Lista płac – ewidencja', 'PKE': 'Polecenie księgowania',
    'RDEW': 'Raport dzienny ewidencji wewnętrznej',
    'RKEW': 'Raport kasowy', 'RKVE': 'Rozliczenie VAT lub raport kasowy VAT',
    'STE': 'Ewidencja środków trwałych', 'UE': 'Wypłaty umów cywilnoprawnych',
    'WBEW': 'Wyciąg bankowy', 'ZP': 'Zakup pozostały', 'ZUE': 'Nabycie z UE',
}
KNOWN_SYMBOLS = (SALES_SYMBOLS | PURCHASE_SYMBOLS | WEIGHTED_SYMBOLS | SYMBOL_LABELS.keys()
                 | {'BOE', 'CIT', 'CIT-8', 'CIT-8E', 'DRA', 'RKE', 'RMKE', 'VAT', 'BEZ DEFINICJI'})


def symbol(value):
    return ' '.join(value.upper().split())


def valid_symbol(value):
    return isinstance(value, str) and 0 < len(value) <= 80 and value.isprintable() and value == symbol(value)


def legacy_group(code):
    if code in SALES_SYMBOLS:
        return 'SPU'
    if code in PURCHASE_SYMBOLS:
        return 'ZR'
    return 'BANK' if code == 'WBEW' else 'POZ'


def selection(settings, month):
    """Return the effective code list and whether it is an exact selection."""
    periods = (settings or {}).get('periods', {})
    effective = max((key for key, entry in periods.items() if 'document_types' in entry
                     and (key == month or (key < month and not entry.get('source_month')))), default=None)
    entry = periods[effective] if effective else {}
    types = entry.get('document_types')
    exact = entry.get('document_types_mode') == SYMBOL_MODE
    return (types if exact or types else None), exact
