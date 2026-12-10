"""Enova symbols used by the monthly count and the company settings."""

SALES_SYMBOLS = frozenset(('SPU', 'SPR', 'SPD', 'SPT', 'SPUUE', 'SPTUE', 'SPUEX', 'SPTEX', 'VME'))
PURCHASE_SYMBOLS = frozenset(('ZR', 'ZP', 'ZT', 'ZUE', 'ZŚT', 'ZST'))
DEFAULT_SYMBOLS = {
    'KPIR': SALES_SYMBOLS | PURCHASE_SYMBOLS | frozenset((
        'SPFVP', 'SPZE', 'SPOSS', 'SPZAL', 'DW', 'DWNZC', 'DWNNC', 'RK', 'RKEW', 'RKVE',
    )),
    'KH': frozenset((
        'AMO', 'CIT', 'CIT-2', 'CIT-8', 'DR', 'DRA2', 'DW', 'DWNNZ', 'DWNNC', 'FI', 'LPEW', 'LT', 'OT',
        'PIT-5L', 'PIT-5', 'PIT11', 'PIT4', 'RKE', 'RKMWE', 'RKVA', 'RMKE', 'RDEW', 'REPE', 'RK', 'RKEW',
        'RKRE', 'RKVE', 'RMK', 'RUEW', 'SAD', 'SPD', 'SPFVP', 'SPR', 'SPTEX', 'SPU', 'SPUUE', 'SPZE',
        'SPOSS', 'SPT', 'SPTUE', 'SPUEX', 'SPZAL', 'STE', 'VAT', 'VAT7', 'VAT8', 'VATUE', 'VAT27', 'VAT7PR',
        'VAT9M', 'VATUE/A', 'VME', 'WB', 'WBEW', 'WZUE', 'ZD', 'ZK', 'ZP', 'ZST', 'ZT', 'ZR', 'ZSWA', 'ZUE', 'ZŚT',
    )),
}
WEIGHTED_SYMBOLS = frozenset(('WBEW', 'RKEW', 'RKVE'))
LEGACY_GROUPS = frozenset(('SPU', 'ZR', 'BANK', 'POZ'))
SYMBOL_MODE = 'symbols'

SYMBOL_LABELS = {
    'SPU': 'Sprzedaż', 'ZR': 'Zakup', 'DW': 'Dokument wewnętrzny',
    'AMO': 'Amortyzacja', 'BOE': 'Bilans otwarcia ewidencji', 'DR': 'Dokument rozliczeniowy',
    'CIT': 'Rozliczenie podatku dochodowego od osób prawnych',
    'CIT-2': 'Deklaracja CIT-2', 'CIT-8': 'Zeznanie roczne CIT-8', 'CIT-8E': 'Deklaracja ryczałtu od dochodów spółek',
    'DRA': 'Deklaracja rozliczeniowa ZUS', 'DRA2': 'Deklaracja rozliczeniowa ZUS DRA II',
    'DWNNC': 'Dokument wewnętrzny nabycia — VAT naliczony',
    'DWNZC': 'Dokument wewnętrzny nabycia — VAT naliczony',
    'DWNNZ': 'Dokument wewnętrzny nabycia — VAT należny',
    'FI': 'Faktura importowa', 'LPEW': 'Lista płac – ewidencja', 'PKE': 'Polecenie księgowania',
    'PIT-5': 'Deklaracja PIT-5', 'PIT-5L': 'Deklaracja PIT-5L', 'PIT11': 'Informacja PIT-11',
    'PIT4': 'Deklaracja PIT-4', 'RDEW': 'Rozliczenie dokumentów w ewidencji',
    'REPE': 'Rozliczenie EP w ewidencji',
    'RK': 'Raport kasowy', 'RKE': 'Różnice kursowe',
    'RKEW': 'Raport kasowy w ewidencji', 'RKVE': 'Rozliczenie VAT lub raport kasowy VAT',
    'RKMWE': 'Różnice kursowe MW', 'RKRE': 'Różnice kursowe KPiR',
    'RMK': 'Dokument rozliczeń międzyokresowych', 'RMKE': 'Rozliczenia międzyokresowe kosztów',
    'RUEW': 'Planowana lista płac w ewidencji', 'SAD': 'Dokument celny SAD',
    'SPD': 'Sprzedaż detaliczna', 'SPR': 'Sprzedaż', 'SPT': 'Sprzedaż towarów',
    'SPUUE': 'Sprzedaż usług do UE', 'SPTUE': 'Sprzedaż towarów do UE',
    'SPUEX': 'Eksport usług', 'SPTEX': 'Eksport towarów',
    'SPFVP': 'Faktura do paragonu', 'SPOSS': 'Sprzedaż OSS', 'SPZAL': 'Sprzedaż zaliczkowa',
    'SPZE': 'Sprzedaż zbiorcza',
    'STE': 'Ewidencja środków trwałych', 'UE': 'Wypłaty umów cywilnoprawnych',
    'OT': 'Przyjęcie środka trwałego', 'LT': 'Likwidacja środka trwałego',
    'VAT': 'Deklaracja VAT', 'VAT7': 'Deklaracja VAT-7', 'VAT7PR': 'Parametr rozliczeń VAT-7',
    'VAT8': 'Deklaracja VAT-8', 'VAT9M': 'Deklaracja VAT-9M', 'VAT27': 'Deklaracja VAT-27',
    'VATUE': 'Informacja VAT-UE', 'VATUE/A': 'Załącznik VAT-UE/A', 'VME': 'VAT marża',
    'WB': 'Wyciąg bankowy', 'WBEW': 'Wyciąg bankowy (pozycje po przeliczeniu)',
    'WZUE': 'Wydanie zewnętrzne UE', 'ZD': 'Dokument złych długów', 'ZP': 'Zakup', 'ZSWA': 'ZUS ZSWA',
    'ZT': 'Zakup towarów', 'ZUE': 'Nabycie z UE', 'ZŚT': 'Zakup środków trwałych', 'ZST': 'Zakup środków trwałych',
    'BEZ DEFINICJI': 'Dokument bez przypisanej definicji',
}
KNOWN_SYMBOLS = frozenset(SYMBOL_LABELS)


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
