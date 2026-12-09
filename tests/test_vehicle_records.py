"""Client vehicles preserve company scope and exact deduction percentages."""
from app.companies.vehicle_records import delete_vehicle, list_vehicles, save_vehicle
from tests.base import DbTestCase


class VehicleRecordsTests(DbTestCase):
    def test_company_vehicle_lifecycle_and_scope(self):
        company = self.make_company('Firma z pojazdem')
        other = self.make_company('Druga firma')
        values = {
            'registration': 'wa 12345',
            'vin': 'WVWZZZ1JZXW000001',
            'vat_percent': '50%',
            'cost_percent': '75,1234',
            'notes': 'Informacja dla księgowości',
        }
        record = save_vehicle(1, company, values)
        self.assertEqual(list_vehicles(1, company), [{
            'id': record, 'registration': 'WA12345', 'vin': values['vin'],
            'vat_amount': None, 'deductible_cost': None, 'vat_percent': '50.0000',
            'cost_percent': '75.1234', 'notes': values['notes'],
        }])
        self.assertEqual(list_vehicles(1, other), [])
        with self.assertRaises(PermissionError):
            save_vehicle(self.make_employee(), company, values)
        with self.assertRaises(ValueError):
            save_vehicle(1, other, values, record)
        with self.assertRaises(ValueError):
            save_vehicle(1, company, values)
        with self.assertRaises(ValueError):
            save_vehicle(1, company, {**values, 'cost_percent': '100,1'}, record)
        save_vehicle(1, company, {**values, 'cost_percent': '0'}, record)
        self.assertEqual(list_vehicles(1, company)[0]['cost_percent'], '0.0000')
        delete_vehicle(1, other, record)
        self.assertEqual(len(list_vehicles(1, company)), 1)
        delete_vehicle(1, company, record)
        self.assertEqual(list_vehicles(1, company), [])

    def test_a_legacy_amount_remains_an_amount_after_saving_percentages(self):
        company = self.make_company()
        identity = {'registration': 'WA12345', 'vin': 'WVWZZZ1JZXW000001'}
        record = save_vehicle(1, company, {**identity, 'vat_amount': '50', 'deductible_cost': '75'})
        self.assertIsNone(list_vehicles(1, company)[0]['vat_percent'])
        save_vehicle(1, company, {**identity, 'vat_percent': '100', 'cost_percent': '20'}, record)
        row, = list_vehicles(1, company)
        self.assertEqual((row['vat_amount'], row['vat_percent'], row['cost_percent']), ('50.00', '100.0000', '20.0000'))
