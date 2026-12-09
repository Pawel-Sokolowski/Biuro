"""Client vehicles preserve the company scope and exact accounting amounts."""
from app.companies.vehicle_records import delete_vehicle, list_vehicles, save_vehicle
from tests.base import DbTestCase


class VehicleRecordsTests(DbTestCase):
    def test_company_vehicle_lifecycle_and_scope(self):
        company = self.make_company('Firma z pojazdem')
        other = self.make_company('Druga firma')
        values = {
            'registration': 'wa 12345',
            'vin': 'WVWZZZ1JZXW000001',
            'vat_amount': '1 234,56',
            'deductible_cost': '2500,10',
            'notes': 'Informacja dla księgowości',
        }
        record = save_vehicle(1, company, values)
        self.assertEqual(list_vehicles(1, company), [{
            'id': record, 'registration': 'WA12345', 'vin': values['vin'],
            'vat_amount': '1234.56', 'deductible_cost': '2500.10', 'notes': values['notes'],
        }])
        self.assertEqual(list_vehicles(1, other), [])
        with self.assertRaises(PermissionError):
            save_vehicle(self.make_employee(), company, values)
        with self.assertRaises(ValueError):
            save_vehicle(1, other, values, record)
        with self.assertRaises(ValueError):
            save_vehicle(1, company, values)
        save_vehicle(1, company, {**values, 'deductible_cost': '2000.00'}, record)
        self.assertEqual(list_vehicles(1, company)[0]['deductible_cost'], '2000.00')
        delete_vehicle(1, other, record)
        self.assertEqual(len(list_vehicles(1, company)), 1)
        delete_vehicle(1, company, record)
        self.assertEqual(list_vehicles(1, company), [])
