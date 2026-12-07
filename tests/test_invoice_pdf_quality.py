"""PDF text, clickable verification and seller/buyer information parity."""
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox
from pypdf import PdfReader
from app.invoices.invoice_preview import InvoicePreviewDialog, invoice_html, write_invoice_pdf
from app.invoices.ksef import ksef_url

_app = QApplication.instance() or QApplication(['invoice-pdf-quality'])
SETTINGS = {'faktury_sprzedawca_nazwa': 'Biuro Łódź', 'faktury_sprzedawca_nip': '9240000010',
            'faktury_sprzedawca_regon': '123456789', 'faktury_sprzedawca_email': 'biuro@example.com',
            'faktury_sprzedawca_kraj': 'PL', 'faktury_sprzedawca_adres': 'Testowa 1'}
INVOICE = {'numer': 'FV/0001/11/2026', 'data_wystawienia': '2026-11-05',
           'seller_snapshot': {key.replace('faktury_', ''): value for key, value in SETTINGS.items()},
           'ksef_numer': '9240000010-20261105-4DCCB6C0000A-25',
           'ksef_nip_wysylki': '9240000010', 'ksef_hash_faktury': 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=',
           'nabywca_pelna': 'Nabywca Żółć', 'nabywca_nip': '1234567890',
           'nabywca_adres': 'Przykładowa 15', 'nabywca_kod': '71-450', 'nabywca_miasto': 'Szczecin',
           'nabywca_regon': '987654321', 'nabywca_kraj': 'PL', 'nabywca_email': 'faktury@example.com',
           'data_sprzedazy': '2026-11-05', 'termin_platnosci': '2026-11-12',
           'konto_bankowe': '46105015591000000981362718', 'kwota_netto': 100, 'kwota_brutto': 123}


class InvoicePdfQualityTests(TestCase):
    def render(self, invoice=None, positions=None):
        with mock.patch('app.invoices.invoice_preview.get_setting', side_effect=SETTINGS.get), \
                mock.patch('app.invoices.invoice_preview.get_setting_first', return_value=''), \
                mock.patch('app.invoices.ksef.get_setting', return_value=None):
            return invoice_html(invoice or INVOICE, positions or [{"nazwa": "Usługa księgowa – listopad", "ilosc": 1,
                                                                  "cena_netto": 100, "netto": 100, "vat": 23, "brutto": 123}])

    def test_seller_has_regon_country_email_and_identical_verification_target_to_qr(self):
        rendered = self.render()
        self.assertIn('REGON: 123456789', rendered)
        self.assertIn('E-mail: biuro@example.com', rendered)
        self.assertIn('Kraj: PL', rendered)
        with mock.patch('app.invoices.ksef.get_setting', return_value=None):
            expected = ksef_url(INVOICE['ksef_numer'], INVOICE)
        self.assertIn(f'href="{expected}"', rendered)
        self.assertIn('Zweryfikuj fakturę w KSeF', rendered)

    def test_foreign_official_seller_does_not_inherit_our_regon_or_email(self):
        rendered = self.render({**INVOICE, '_official': True, 'sprzedawca_nip': '9876543210',
                                'sprzedawca_nazwa': 'Other seller'})
        self.assertNotIn('REGON: 123456789', rendered)
        self.assertNotIn('biuro@example.com', rendered)

    def test_exemption_basis_and_zw_rate_are_rendered_for_exempt_lines(self):
        basis = 'art. 43 ustawy o VAT'
        invoice = {**INVOICE, 'podstawa_zwolnienia': basis}
        position = {'nazwa': 'Usługa zwolniona', 'ilosc': 1, 'cena_netto': 100,
                    'netto': 100, 'vat': 0, 'vat_code': 'zw', 'brutto': 100}
        rendered = self.render(invoice, [position])

        self.assertIn("<td class='num'>zw</td>", rendered)
        self.assertIn('Podstawa zwolnienia z VAT:', rendered)
        self.assertIn(basis, rendered)

    def test_exemption_basis_is_omitted_without_exempt_lines(self):
        rendered = self.render({**INVOICE, 'podstawa_zwolnienia': 'art. 43 ustawy o VAT'})
        self.assertNotIn('Podstawa zwolnienia z VAT:', rendered)
        self.assertNotIn('art. 43 ustawy o VAT', rendered)

    def test_pdf_preserves_vector_text_clickable_link_and_single_a4_page(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invoice.pdf'
            write_invoice_pdf(path, self.render())
            raw = path.read_bytes()
            self.assertIn(b'/Subtype /Link', raw)
            self.assertIn(b'/URI', raw)
            self.assertIn(b'qr.ksef.mf.gov.pl/invoice/', raw)
            if shutil.which('pdftotext'):
                text = subprocess.check_output(['pdftotext', '-layout', str(path), '-'], text=True)
                for expected in ('Biuro Łódź', 'Nabywca Żółć', 'FV/0001/11/2026', 'Data wystawienia:', 'biuro@example.com'):
                    self.assertIn(expected, text)
            if shutil.which('pdfinfo'):
                info = subprocess.check_output(['pdfinfo', str(path)], text=True)
                self.assertRegex(info, r'Pages:\s+1\b')
            if shutil.which('pdffonts'):
                fonts = subprocess.check_output(['pdffonts', str(path)], text=True)
                lines = fonts.splitlines()[2:]
                self.assertTrue(lines)
                self.assertTrue(all(line.split()[-5] == 'yes' for line in lines))

    def test_short_invoice_keeps_payment_and_full_verification_target_on_a4(self):
        invoice = {**INVOICE, 'nabywca_pelna': 'Firma Żółć spółka z ograniczoną odpowiedzialnością',
                   'nabywca_adres': 'Franciszka Ksawerego Długiego-Nazwisko 8 lok. 2',
                   'opis_dodatkowy': 'Rozliczenie na podstawie umowy o świadczenie usług księgowych i płacowych z uzgodnieniem sald.'}
        position = {'nazwa': 'Usługa księgowa i rozliczenie zobowiązań za okres rozliczeniowy',
                    'ilosc': 1, 'cena_netto': 100, 'netto': 100, 'vat': 23, 'brutto': 123}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invoice.pdf'
            write_invoice_pdf(path, self.render(invoice, [position, {**position, 'nazwa': 'Zdrowotna'}]))
            page, = PdfReader(path).pages
            self.assertAlmostEqual(float(page.mediabox.width), 595, delta=1)
            self.assertAlmostEqual(float(page.mediabox.height), 842, delta=1)
            text = ' '.join(page.extract_text().split())
            self.assertIn('Numer rachunku', text)
            self.assertIn('Zdrowotna', text)
            self.assertIn('Zweryfikuj fakturę w KSeF', text)
            with mock.patch('app.invoices.ksef.get_setting', return_value=None):
                expected = ksef_url(invoice['ksef_numer'], invoice)
            self.assertIn(expected, [ref.get_object().get('/A', {}).get('/URI') for ref in page['/Annots']])

    def test_save_from_preview_preserves_column_wrapping_when_window_is_resized(self):
        invoice = {**INVOICE, 'id': 42,
                   'nabywca_pelna': 'Długa nazwa kupującego spółka z ograniczoną odpowiedzialnością',
                   'nabywca_adres': 'UL. PRZYKŁADOWA DŁUGA NAZWA ULICY 5/3'}
        service = 'Podpis kwalifikowany rSign - 3 lata'
        position = {'nazwa': service, 'ilosc': 1, 'cena_netto': 100, 'netto': 100, 'vat': 23, 'brutto': 123}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invoice.pdf'
            with (
                mock.patch('app.invoices.invoice_preview.get_setting', side_effect=SETTINGS.get),
                mock.patch('app.invoices.invoice_preview.get_invoice_positions', return_value=[position]),
                mock.patch('app.invoices.ksef.get_setting', return_value=None),
                mock.patch.object(QFileDialog, 'getSaveFileName', return_value=(str(path), '')),
                mock.patch.object(QMessageBox, 'information'),
                mock.patch.object(QMessageBox, 'warning') as warning,
            ):
                dialog = InvoicePreviewDialog(invoice)
                self.addCleanup(dialog.close)
                dialog.show()
                _app.processEvents()
                width = dialog.preview.document().textWidth()
                dialog.resize(870, 750)
                _app.processEvents()
                self.assertEqual(dialog.preview.document().textWidth(), width)
                dialog._save_pdf()
                warning.assert_not_called()
            page, = PdfReader(path).pages
            lines = [' '.join(line.split()) for line in page.extract_text(extraction_mode='layout').splitlines()]
            self.assertTrue(any(service in line and '100.00' in line for line in lines), lines)
            self.assertTrue(any('Wartość netto' in line and 'Wartość brutto' in line for line in lines), lines)
            self.assertTrue(any(f"{invoice['nabywca_adres']} 71-450 Szczecin" in line for line in lines), lines)

    def test_long_invoice_still_uses_multiple_a4_pages(self):
        positions = [{'nazwa': f'Usługa {i:03d}', 'ilosc': 1, 'cena_netto': 100, 'netto': 100,
                      'vat': 23, 'brutto': 123} for i in range(1, 76)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'invoice.pdf'
            write_invoice_pdf(path, self.render(positions=positions))
            pdf = PdfReader(path)
            self.assertGreater(len(pdf.pages), 1)
            self.assertTrue(all(abs(float(page.mediabox.height) - 842) <= 1 for page in pdf.pages))
            self.assertIn('Usługa 075', ' '.join(' '.join(page.extract_text().split()) for page in pdf.pages))
