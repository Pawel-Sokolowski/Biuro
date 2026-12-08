import unittest
from pathlib import Path

from app.remote.operations import OPERATIONS
from scripts.generate_office_api import catalogue_errors


class OfficeApiCatalogueTests(unittest.TestCase):
    def test_annual_document_limit_check_is_registered_for_checking(self):
        operation = 'app.reports.reports_logic.annual_document_limit_check'
        self.assertIn(operation, OPERATIONS)
        self.assertEqual(OPERATIONS[operation], {
            'actors': ['pracownik_id'],
            'arguments': ['pracownik_id', 'year'],
            'capability': 'tab:Sprawdzanie',
            'function': 'annual_document_limit_check',
            'module': 'app.reports.reports_logic',
        })

        app_root = Path(__file__).resolve().parents[1] / 'app'
        self.assertEqual(list(catalogue_errors(OPERATIONS, app_root)), [])


if __name__ == '__main__':
    unittest.main()
