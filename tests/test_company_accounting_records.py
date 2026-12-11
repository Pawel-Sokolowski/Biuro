"""Client accounting registers, user selection and deduction import."""
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app.companies.accounting_records import (
    delete_record, list_records, list_registers, register_context, remember_register_company, save_record,
)
from app.integrations.enova.company_registers import import_registers
from tests.base import DbTestCase, QT_APP


@skipUnless(QT_APP, 'Requires Qt')
class AccountingRecordsPageTests(TestCase):
    def test_returning_to_registers_preserves_the_company_filter_and_selected_record(self):
        from app.companies.accounting_records_ui import AccountingRecordsPage

        page = AccountingRecordsPage(1)
        self.addCleanup(page.close)
        page.company.addItem('Firma testowa', 1)
        vehicle = {'id': 42, 'registration': 'WA12345', 'vat_percent': '50.0000'}
        result = {'registers': {'vehicles': [vehicle]}}
        page._load_records(result)
        page.search.setText('50%')
        page.tables['vehicles'].selectRow(0)
        context = {'editable': True, 'last_company': 2, 'companies': [
            {'id': 1, 'nazwa': 'Firma testowa'}, {'id': 2, 'nazwa': 'Druga firma'},
        ]}

        with patch.object(page.records_reader, 'submit', side_effect=lambda read, done, error, **_: done(result)):
            page._load_companies(context)
        self.assertEqual(page.company.currentData(), 1)
        self.assertEqual(page.search.text(), '50%')
        self.assertEqual(page._selected('vehicles'), vehicle)

    def test_filter_keeps_the_correct_record_and_edit_permissions(self):
        from app.companies.accounting_records_ui import AccountingRecordsPage

        page = AccountingRecordsPage(1)
        self.addCleanup(page.close)
        page.company.addItem('Firma testowa', 1)
        page.editable = True
        manual = {'id': 42, 'registration': 'WA12345', 'vat_percent': '50.0000'}
        imported = {'source': 'Enova', 'source_id': '1', 'registration': 'PO12345', 'vat_percent': '75.0000'}
        page._load_records({'registers': {'vehicles': [manual, imported]}})
        table = page.tables['vehicles']
        page.search.setText('50%')
        self.assertEqual(table.model().rowCount(), 1)
        table.selectRow(0)
        self.assertEqual(page._selected('vehicles'), manual)
        self.assertTrue(page.actions['vehicles'][1].isEnabled())
        page.search.setText('enova 75%')
        self.assertIsNone(page._selected('vehicles'))
        self.assertEqual(table.model().rowCount(), 1)
        table.selectRow(0)
        self.assertEqual(page._selected('vehicles'), imported)
        self.assertFalse(page.actions['vehicles'][1].isEnabled())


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
            'annual_rate': '20',
            'method': 'Liniowa',
            'deductible_percent': '75,5',
            'remaining_amount': '6500,25',
            'notes': 'Wartości z ewidencji',
        }
        record = save_record(1, company, 'depreciation', values)
        self.assertEqual(list_records(1, company, 'depreciation'), [{
            **values, 'id': record, 'initial_value': None, 'annual_rate': '20.0000',
            'deducted_amount': None, 'deductible_percent': '75.5000', 'remaining_amount': '6500.25',
        }])
        self.assertEqual(list_records(1, company, 'premises'), [])
        with self.assertRaises(ValueError):
            save_record(1, company, 'depreciation', {**values, 'start_date': '2026-11-31'})
        with self.assertRaises(ValueError):
            save_record(1, company, 'depreciation', {**values, 'deductible_percent': '100,0001'})

    def test_each_employee_remembers_their_own_company(self):
        company = self.make_company('Pierwsza firma')
        other = self.make_company('Druga firma')
        employee = self.make_employee()
        self.assertIsNone(register_context(employee)['last_company'])
        remember_register_company(1, company)
        remember_register_company(employee, other)
        self.assertEqual(register_context(1)['last_company'], company)
        self.assertEqual(register_context(employee)['last_company'], other)

    def test_enova_replaces_saved_import_and_keeps_manual_records(self):
        company = self.make_company(nip='1112223344')
        other = self.make_company('Druga firma', nip='1234563218')
        save_record(1, company, 'premises', {'name': 'Ręczny', 'address': 'Testowa 1', 'cost_share': '12'})
        config = {'sources': [{'nip': '1112223344', 'database': 'ENOVA_CI'}]}
        source_rows = [
            {'kind': 'vehicles', 'source_id': '1', 'registration': 'WA12345', 'vat_percent': 50, 'cost_percent': 75},
            {'kind': 'premises', 'source_id': '1', 'name': 'Biuro', 'cost_share': 35},
            {'kind': 'depreciation', 'source_id': '3', 'name': 'Maszyna', 'annual_rate': 20,
             'deductible_percent': 50, 'remaining_amount': 1234.50},
        ]
        module = 'app.integrations.enova.company_registers'
        with patch(module + '.load_connection', return_value=config), \
                patch(module + '.fetch_counts', return_value=source_rows) as fetch:
            self.assertEqual(import_registers(1, company), {'vehicles': 1, 'premises': 1, 'depreciation': 1})
            self.assertEqual(fetch.call_args.args[1]['database'], 'ENOVA_CI')
            self.assertEqual(fetch.call_args.kwargs['result_kind'], 'company_registers')
            with self.assertRaises(ValueError):
                import_registers(1, other)
            source_rows[0]['vat_percent'] = 101
            with self.assertRaises(ValueError):
                import_registers(1, company)
            self.assertEqual(list_registers(1, company)['registers']['vehicles'][0]['vat_percent'], '50.0000')
            source_rows[0]['vat_percent'] = 100
            import_registers(1, company)
        registers = list_registers(1, company)['registers']
        self.assertEqual(len(registers['vehicles']), 1)
        self.assertEqual(registers['vehicles'][0]['vat_percent'], '100.0000')
        self.assertEqual({row['cost_share'] for row in registers['premises']}, {'12.0000', '35.0000'})
        self.assertEqual(registers['depreciation'][0]['deductible_percent'], '50.0000')
        self.assertEqual(registers['depreciation'][0]['remaining_amount'], '1234.50')
        self.assertFalse(any(list_registers(1, other)['registers'].values()))
