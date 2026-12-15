"""Seller fields must be editable on the actual navigated settings page."""
from pathlib import Path
from unittest import mock
from docx import Document
from PyQt6.QtWidgets import QApplication, QScrollArea
from app.admin.settings.settings_ui import GlobalSettingsPage
from app.admin.settings.invoice_settings import InvoiceSettings
from app.db.dao_app_settings import get_setting
from tests.base import DbTestCase

_app = QApplication.instance() or QApplication(['seller-settings'])


class SellerSettingsNavigationTests(DbTestCase):
    def test_seller_contact_fields_are_visible_on_top_and_saved(self):
        page = GlobalSettingsPage(1, True)
        self.addCleanup(page.close)
        page.resize(1100, 800)
        page.show()
        row = next(i for i in range(page.nav.count()) if page.nav.item(i).text().strip() == 'Faktury i KSeF')
        page.nav.setCurrentRow(row)
        _app.processEvents()
        area = page.stack.currentWidget()
        self.assertIsInstance(area, QScrollArea)
        settings = area.widget()
        self.assertIsInstance(settings, InvoiceSettings)
        for key, text in [('faktury_sprzedawca_regon', '123456789'),
                          ('faktury_sprzedawca_email', 'faktury@biuro.example')]:
            field = settings.seller_fields[key]
            self.assertTrue(field.isVisibleTo(area.viewport()))
            self.assertLess(field.y(), settings.number_pattern.y())
            field.setText(text)
        with mock.patch('app.admin.settings.invoice_settings.QMessageBox.information'):
            settings._save()
        self.assertEqual(get_setting('faktury_sprzedawca_regon'), '123456789')
        self.assertEqual(get_setting('faktury_sprzedawca_email'), 'faktury@biuro.example')

    def test_imported_contract_footer_is_saved_and_loaded_with_the_existing_seller_name(self):
        from app.db.dao_app_settings import set_setting
        from app.documents.contract_pack import CONTRACT_FOOTER_KEY, office_context

        set_setting('faktury_sprzedawca_nazwa', 'Nazwa z faktur')
        lines = ['Pełna nazwa testowego biura', 'Sąd testowy, KRS 123, kapitał 1 000 zł',
                 'Prezes Zarządu: Anna Testowa']
        path = Path(self._tmp) / 'wzor.docx'
        document = Document()
        footer = document.sections[0].footer
        for line in lines:
            footer.add_paragraph(line)
        document.save(path)

        settings = InvoiceSettings(pracownik_id=1)
        self.addCleanup(settings.close)
        with mock.patch('app.admin.settings.invoice_settings.QFileDialog.getOpenFileName', return_value=(str(path), '')):
            settings._import_contract_footer()
        self.assertEqual(settings.contract_footer.toPlainText(), '\n'.join(lines))
        with mock.patch('app.admin.settings.invoice_settings.QMessageBox.information'):
            settings._save()
        self.assertEqual(get_setting(CONTRACT_FOOTER_KEY), '\n'.join(lines))
        context = office_context()
        self.assertEqual(context['office_contract_footer'], '\n'.join(lines))
        self.assertEqual(context['office_name'], 'Nazwa z faktur')
