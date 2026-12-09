"""Client accounting registers retain exact amounts and company scope."""
from app.companies.accounting_records import delete_record, list_records, save_record
from tests.base import DbTestCase


class CompanyAccountingRecordsTests(DbTestCase):
    def test_premises_percentage_and_company_scope(self):
        company = self.make_company('Firma z lokalem')
        other = self.make_company('Druga firma')
        values = {
            'name': 'Biuro',
            'address': 'Testowa 1',
            'area_m2': '',
            'cost_share': '12,3456',
            'notes': 'Proporcja z umowy',
        }
        record = save_record(1, company, 'premises', values)
        self.assertEqual(list_records(1, company, 'premises'), [{
            **values, 'id': record, 'area_m2': None, 'cost_share': '12.3456',
        }])
        self.assertEqual(list_records(1, other, 'premises'), [])
        with self.assertRaises(PermissionError):
            save_record(self.make_employee(), company, 'premises', values)
        with self.assertRaises(ValueError):
            save_record(1, other, 'premises', values, record)
        with self.assertRaises(ValueError):
            save_record(1, company, 'premises', {**values, 'cost_share': '100,01'}, record)
        save_record(1, company, 'premises', {**values, 'area_m2': '45,50'}, record)
        self.assertEqual(list_records(1, company, 'premises')[0]['area_m2'], '45.50')
        delete_record(1, other, 'premises', record)
        self.assertEqual(len(list_records(1, company, 'premises')), 1)
        delete_record(1, company, 'premises', record)
        self.assertEqual(list_records(1, company, 'premises'), [])

    def test_depreciation_dates_and_deductions(self):
        company = self.make_company('Firma ze środkiem trwałym')
        values = {
            'name': 'Wyposażenie biura',
            'inventory_number': 'ST-4',
            'start_date': '2026-11-01',
            'initial_value': '10 000,00',
            'annual_rate': '20',
            'method': 'Liniowa',
            'deducted_amount': '1500,50',
            'notes': 'Wartości z ewidencji',
        }
        record = save_record(1, company, 'depreciation', values)
        self.assertEqual(list_records(1, company, 'depreciation'), [{
            **values, 'id': record, 'initial_value': '10000.00', 'annual_rate': '20.0000',
            'deducted_amount': '1500.50',
        }])
        self.assertEqual(list_records(1, company, 'premises'), [])
        with self.assertRaises(ValueError):
            save_record(1, company, 'depreciation', {**values, 'start_date': '2026-11-31'})
        with self.assertRaises(ValueError):
            save_record(1, company, 'depreciation', {**values, 'deducted_amount': '11000'})
