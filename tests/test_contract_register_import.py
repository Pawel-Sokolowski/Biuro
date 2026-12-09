from datetime import date
from pathlib import Path

from openpyxl import Workbook

from app.companies.contract_register_import import import_contract_register
from app.db.dao_companies import get_company
from app.db.dao_notes import get_notes_for_company
from tests.base import DbTestCase


class ContractRegisterImportTests(DbTestCase):
    def workbook(self, rows):
        path = Path(self._tmp) / 'umowy.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.title = 'Rejestr'
        sheet.append(['Umowy z klientami'])
        sheet.append([
            'LP.', 'Nazwisko, imię\xa0', 'Numer', 'Numer Umowy', 'UMOWA AKTYWNA',
            'Umowa podpisana', 'Umowa rozwiązana', 'Nowa Umowa', 'Umowa rozwiązana2',
            '2012   księgowość', '2012 kadry', 'SKANY DOKUMENTÓW', 'UPL', 'PEL', 'CEIDG',
            'UWAGI, WYCOFANIE PEŁNOMONICTW', 'SALDEO',
        ])
        for row in rows:
            sheet.append(row)
        book.save(path)
        book.close()
        return str(path)

    def test_imports_archival_match_by_name_and_preserves_contract_history(self):
        company = self.make_company('Iga Łącka PRZYKŁAD', status='Archiwalne')
        active = self.make_company('Firma Aktywna', numer_umowy='OBECNA', status='Aktywne')
        path = self.workbook([
            [1, '’PRZYKŁAD’’   Iga Łącka', '001', 1, 'N', date(2008, 4, 17), '30.11.2015', None,
             '4.04.2016', 'T', None, 'T', 'N', 'N', None, 'Wycofano pełnomocnictwa', 'T'],
            [2, 'FIRMA AKTYWNA', None, 2, 'N', date(2008, 4, 17), date(2015, 11, 30)],
        ])
        plan = import_contract_register(path, 1)
        self.assertEqual((plan['companies'], plan['updated'], plan['notes'], plan['skipped']), (2, 2, 2, 0))
        self.assertFalse(get_notes_for_company(company))
        self.assertEqual(plan['rows'][0]['status'], 'Archiwalne')
        result = import_contract_register(path, 1, confirmation=plan['confirmation'])
        self.assertEqual(result['updated'], 2)

        card = get_company(company)
        self.assertEqual((card['numer_klienta'], card['numer_umowy'], card['data_rozpoczecia_obslugi']),
                         ('001', '1', '2008-04-17'))
        self.assertEqual(card['status'], 'Archiwalne')
        note, = get_notes_for_company(company)
        for text in ('30.11.2015', '4.04.2016', 'Księgowość — 2012: T', 'Skany dokumentów — T',
                     'Wycofano pełnomocnictwa', 'Saldeo — T'):
            self.assertIn(text, note['tresc'])
        current = get_company(active)
        self.assertEqual((current['status'], current['numer_umowy']), ('Aktywne', 'OBECNA'))
        self.assertFalse(current['data_zakonczenia_obslugi'])
        self.assertEqual(import_contract_register(path, 1)['updated'], 0)

    def test_skips_ambiguous_and_missing_names(self):
        one = self.make_company('Ewa Nowak', status='Archiwalne')
        two = self.make_company('Druga Ewa', nazwa_skrocona='Ewa Nowak')
        path = self.workbook([
            [1, 'Ewa Nowak', None, '11', 'T'],
            [2, 'Brak firmy', None, '12', 'T'],
        ])
        plan = import_contract_register(path, 1)
        self.assertEqual((plan['companies'], plan['skipped']), (0, 2))
        self.assertEqual([row['outcome'] for row in plan['rows']], ['Kilka pasujących firm', 'Brak firmy po nazwie'])
        result = import_contract_register(path, 1, confirmation=plan['confirmation'])
        self.assertEqual(result['updated'], 0)
        self.assertFalse(get_notes_for_company(one))
        self.assertFalse(get_notes_for_company(two))
        with self.assertRaises(PermissionError):
            import_contract_register(path, self.make_employee())

    def test_apply_requires_the_same_match_and_workbook_as_the_preview(self):
        company = self.make_company('Podgląd Test')
        path = self.workbook([[1, 'Podgląd Test', '', '1', 'T']])
        plan = import_contract_register(path, 1)
        self.workbook([[1, 'Podgląd Test', '', '2', 'T']])
        with self.assertRaisesRegex(ValueError, 'zmieniły się'):
            import_contract_register(path, 1, confirmation=plan['confirmation'])
        self.assertFalse(get_notes_for_company(company))
