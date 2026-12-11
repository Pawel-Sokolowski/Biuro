from datetime import date
from pathlib import Path

from openpyxl import Workbook

from app.companies.contract_register_import import import_contract_register
from app.db.dao_companies import get_company, get_pelnomocnictwa, update_pelnomocnictwa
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
                     'Saldeo — T'):
            self.assertIn(text, note['tresc'])
        self.assertNotIn('Wycofano pełnomocnictwa', note['tresc'])
        current = get_company(active)
        self.assertEqual((current['status'], current['numer_umowy']), ('Aktywne', 'OBECNA'))
        self.assertFalse(current['data_zakonczenia_obslugi'])
        self.assertEqual(import_contract_register(path, 1)['updated'], 0)

    def test_imports_unique_initials_and_renewal_without_reinstating_revoked_grants(self):
        company = self.make_company('Klient Importowy', data_rozpoczecia_obslugi='2017-02-11')
        attorney = self.make_employee('a@example.test', 'Alicja', 'Żak')
        revoked = self.make_employee('b@example.test', 'Beata', 'Wiśnia')
        existing = self.make_employee('c@example.test', 'Celina', 'Zając')
        self.make_employee('d@example.test', 'Dorota', 'Figa')
        self.make_employee('e@example.test', 'Daniel', 'Frączek')
        update_pelnomocnictwa(company, [('PEL', existing, True)])
        path = self.workbook([
            [1, 'Klient Importowy', None, '64', 'T', '11.02.2017', None, date(2021, 3, 5), None,
             None, None, None, 'aŻ. DF, ?', 'AŻ; BW', None, 'PEL-O BW'],
        ])
        plan = import_contract_register(path, 1)
        self.assertEqual(plan['authorizations'], 2)
        self.assertIn('UPL DF — niejednoznaczne inicjały', plan['rows'][0]['changes'])
        self.assertIn('PEL BW — wygasło lub odwołane', plan['rows'][0]['changes'])
        result = import_contract_register(path, 1, confirmation=plan['confirmation'])
        self.assertEqual(result['authorizations'], 2)
        self.assertEqual(get_company(company)['data_rozpoczecia_obslugi'], '2021-03-05')
        grants = get_pelnomocnictwa(company)
        self.assertCountEqual(grants['PEL'], [attorney, existing])
        self.assertNotIn(revoked, grants['PEL'])
        self.assertEqual(grants['UPL'], [attorney])
        self.assertEqual(import_contract_register(path, 1)['updated'], 0)

    def test_reads_authorizations_from_al_and_am_in_the_full_register(self):
        company = self.make_company('Firma Archiwalna', status='Archiwalne')
        ms = self.make_employee('ms@example.test', 'Maria', 'Sowa')
        kc = self.make_employee('kc@example.test', 'Karol', 'Cichy')
        azi = self.make_employee('azi@example.test', 'Alicja', 'Zając-Iwicka')
        path = Path(self._tmp) / 'pel-upl.xlsx'
        book = Workbook()
        sheet = book.active
        sheet.append(['LP.', 'Nazwisko, imię', 'Numer', 'Numer Umowy', 'Umowa aktywna'])
        sheet['AL1'], sheet['AN1'], sheet['AQ1'] = 'UPL\xa0', 'CEIDG', 'UPL'
        sheet.append([1, 'Firma Archiwalna', '', 'A1', 'N'])
        sheet['AL2'], sheet['AM2'], sheet['AQ2'] = '\xa0MS.   KC, ?', 'MS,    AZI', 'AA'
        book.save(path)
        book.close()

        report = import_contract_register(path, 1)
        self.assertEqual(report['authorizations'], 4)
        import_contract_register(path, 1, confirmation=report['confirmation'])
        grants = get_pelnomocnictwa(company)
        self.assertCountEqual(grants['UPL'], [ms, kc])
        self.assertCountEqual(grants['PEL'], [ms, azi])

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
