"""Supplied DOCX templates, PDF order and safe output replacement."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn
from pypdf import PdfReader, PdfWriter

from app.documents import contract_pack as pack
from tests.base import DbTestCase


def pdf(path, widths):
    writer = PdfWriter()
    for width in widths:
        writer.add_blank_page(width=width, height=842)
    writer.write(path)
    writer.close()


class ContractTemplateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = dict(name='PPHU Jan Kowalski & Synowie', address='Długa 5/2, 71-450 Szczecin',
                         nip='9240000010', krs='0000123456', phone='123456789', email='jan@example.test',
                         agreement_date='06.11.2026', main_agreement_date='01.10.2026', accounting='kpir',
                         payroll='kadry', invoicing=True, representatives=[dict(imie_pierwsze='Jan', nazwisko='Kowalski',
                         pesel='12345678901', nr_telefonu='987654321')], document_limit='50', insured_limit='7',
                         extra_document_price='5,00', first_period='11.2026', monthly_fee='450,00',
                         tax_office='Pierwszy US w Szczecinie', pep_person='Jan Kowalski',
                         authorized_person='Anna Nowak, ABC123456, Prezydent Szczecina')

    def fill(self, key):
        path = self.root / (key + '.docx')
        pack.fill_template(key, self.data, path)
        return Document(path)

    def test_all_supplied_templates_are_valid_and_preserve_images_and_tables(self):
        for key, _, _ in pack.DOCUMENTS:
            if key in ('11_upl', '12_pel', '13_pel_z'):
                continue
            with self.subTest(key=key):
                result = self.fill(key)
                original = Document(pack.TEMPLATES / (key + '.docx'))
                self.assertEqual(len(result.tables), len(original.tables))
                self.assertEqual(len(result.inline_shapes), len(original.inline_shapes))
                self.assertEqual(result.sections[0].page_width, original.sections[0].page_width)
                self.assertEqual(result.sections[0].page_height, original.sections[0].page_height)

    def test_client_representative_dates_and_real_word_checkbox_state(self):
        result = self.fill('00_framework')
        table = result.tables[0]
        self.assertEqual(table.cell(0, 1).text, self.data['name'])
        self.assertEqual(table.cell(2, 3).text, self.data['email'])
        self.assertEqual(table.cell(7, 3).text, 'Kowalski')
        self.assertIn('06.11.2026', result.paragraphs[1].text)
        checks = {}
        for paragraph in result.paragraphs:
            state = paragraph._p.find('.//' + qn('w14:checked'))
            if state is not None:
                checks[paragraph.text.strip()] = state.get(qn('w14:val'))
        self.assertEqual(checks['Podatkowej Księgi Przychodów i Rozchodów'], '1')
        self.assertEqual(checks['Ksiąg Rachunkowych'], '0')
        self.assertEqual(checks['Pełnych usług kadrowo-płacowych'], '1')
        processing = self.fill('03_processing')
        self.assertIn('06.11.2026', processing.paragraphs[1].text)
        text = '\n'.join(p.text for p in processing.paragraphs)
        self.assertIn('01.10.2026 r.', text)
        self.assertNotIn('09.02.2026 r.', text)

    def test_framework_embeds_office_logo_and_marks_missing_pesel(self):
        from base64 import b64encode
        from io import BytesIO
        from PIL import Image

        image = BytesIO()
        Image.new('RGB', (12, 4), 'blue').save(image, format='PNG')
        self.data['office_logo'] = 'data:image/png;base64,' + b64encode(image.getvalue()).decode('ascii')
        for pesel, expected in (('', '1'), ('12345678901', '0')):
            self.data['pesel'] = pesel
            result = self.fill('00_framework')
            paragraphs = result.element.body.iter(qn('w:p'))
            row = next(p for p in paragraphs if 'brak numeru PESEL' in
                       ''.join(node.text or '' for node in p.iter(qn('w:t'))))
            self.assertEqual(row.find('.//' + qn('w14:checked')).get(qn('w14:val')), expected)
            with ZipFile(self.root / '00_framework.docx') as archive:
                self.assertTrue(any(name.startswith('word/media/') for name in archive.namelist()))

    def test_office_identity_and_privacy_contact_are_loaded_from_configuration(self):
        configured = {'faktury_sprzedawca_nazwa': 'Testowe Biuro',
                      'faktury_sprzedawca_kontakt_rodo': 'Anna Testowa',
                      'faktury_sprzedawca_stopka_prawna': 'KRS TEST',
                      'faktury_sprzedawca_email': 'office@example.test'}
        with patch('app.db.dao_app_settings.get_setting', side_effect=configured.get):
            self.data.update(pack.office_context())
        result = self.fill('03_processing')
        self.assertIn('Anna Testowa', '\n'.join(p.text for p in result.paragraphs))
        footer = '\n'.join(p.text for section in result.sections
                           for part in (section.footer, section.even_page_footer, section.first_page_footer)
                           for p in part.paragraphs)
        self.assertIn('KRS TEST', footer)
        self.assertNotIn('Reprezentant:', footer)
        self.assertNotIn('{{', footer)

    def test_contract_footer_preserves_all_lines_and_keeps_body_identity(self):
        lines = ['Pełna nazwa testowego biura', 'Sąd testowy & KRS 123; kapitał 1 000 zł',
                 'Prezes Zarządu: Anna Testowa']
        self.data.update(office_name='Nazwa biura używana w treści', office_nip=pack.EMKA_NIP,
                         office_representative='Anna Testowa',
                         office_contract_footer='\n'.join(lines))
        for key, _, _ in pack.DOCUMENTS:
            if not (pack.TEMPLATES / (key + '.docx')).is_file():
                continue
            with self.subTest(key=key):
                result = self.fill(key)
                self.assertEqual(pack.read_contract_footer(self.root / (key + '.docx')), '\n'.join(lines))
                if key == '00_framework':
                    original = Document(pack.TEMPLATES / (key + '.docx'))
                    def fields(document):
                        return [node.text for part in pack._footer_parts(document) for node in part.iter(qn('w:instrText'))]
                    self.assertEqual(fields(result), fields(original))
                    self.assertIn(self.data['office_name'], '\n'.join(p.text for p in result.paragraphs))

    def test_emka_footer_is_complete_without_a_saved_override(self):
        self.data.update(office_name='Biuro Rachunkowe EM-KA sp. z o.o.')
        result = self.fill('00_framework')
        lines = pack.read_contract_footer(self.root / '00_framework.docx').splitlines()
        self.assertEqual(lines, [
            'Biuro Rachunkowe EM-KA spółka z ograniczoną odpowiedzialnością',
            'Sąd Rejonowy Szczecin-Centrum w Szczecinie XIII Wydział Gospodarczy; '
            'KRS 0000482087; Kapitał zakładowy 15000zł',
            'Prezes Zarządu: Monika Sokołowska',
        ])
        number, = [node for footer in pack._footer_parts(result) for node in footer.iter(qn('w:t'))
                   if node.text == '0000482087']
        self.assertIsNotNone(number.getparent().find('.//' + qn('w:b')))

        self.data['office_nip'] = '1234563218'
        other = self.fill('00_framework')
        self.assertFalse(any('0000482087' in (node.text or '') for footer in pack._footer_parts(other)
                             for node in footer.iter(qn('w:t'))))

    def test_desktop_reads_saved_footer_when_an_older_worker_omits_it(self):
        output = self.root / 'komplet.zip'
        old_context = dict(name='Klient testowy', address='Testowa 1', office_name='Nazwa domyślna')
        footer = 'Pełna nazwa testowa\nSąd testowy i KRS 123\nPrezes Zarządu: Anna Testowa'
        with patch.object(pack, 'load_context', return_value=old_context), \
                patch('app.db.dao_app_settings.get_setting', return_value=footer):
            pack.generate_pack(8, 1, self.data, ['00_framework'], output, docx_only=True)
        with ZipFile(output) as bundle, bundle.open('00_framework.docx') as document:
            from io import BytesIO
            self.assertEqual(pack.read_contract_footer(BytesIO(document.read())), footer)

    def test_representative_role_is_printed_in_both_agreements_and_pesel_is_optional(self):
        self.data['representatives'] = [dict(imie_pierwsze='Anna', nazwisko='Nowak', stanowisko='Prezes zarządu', pesel='')]
        for key in ('00_framework', '03_processing'):
            with self.subTest(key=key):
                table = self.fill(key).tables[0]
                self.assertIn('Anna Nowak — Prezes zarządu', table.cell(6, 0).text)
                self.assertEqual(table.cell(8, 1).text, '')
                self.assertEqual(table.cell(7, 3).text, 'Nowak')

    def test_parameters_fee_pep_and_authorization_are_filled_without_answering_declarations(self):
        result = self.fill('04_checklist')
        self.assertEqual(result.tables[0].cell(0, 1).text, '50')
        self.assertEqual(result.tables[0].cell(3, 1).text, '11.2026')
        self.assertEqual(result.tables[1].cell(19, 1).text, self.data['tax_office'])
        self.assertEqual(self.fill('02_prices').tables[0].cell(1, 1).text, '450,00')
        pep = self.fill('05_pep')
        self.assertIn('Jan Kowalski', pep.paragraphs[1].text)
        self.assertFalse(any(n.get(qn('w14:val')) == '1' for n in pep.element.iter(qn('w14:checked'))))
        authorization = self.fill('09_authorization')
        self.assertEqual(authorization.paragraphs[8].text, self.data['authorized_person'])

    def test_pdf_merge_preserves_order_and_inserts_duplex_separator_only_between_documents(self):
        first, second, out = [self.root / (s + '.pdf') for s in ('first', 'second', 'out')]
        pdf(first, [595])
        pdf(second, [600, 601])
        pack.merge_pdfs([first, second], out, duplex=True)
        self.assertEqual([float(p.mediabox.width) for p in PdfReader(out).pages], [595, 595, 600, 601])
        pack.merge_pdfs([first, second], out)
        self.assertEqual(len(PdfReader(out).pages), 3)

    def test_context_keeps_full_legal_name_and_does_not_assume_shareholders_represent_the_company(self):
        context = pack.company_context(dict(nazwa='Full legal name', nazwa_skrocona='Short', ulica='Długa',
                                       adres_budynek='5', adres_lokal='2', miasto='Szczecin', kod_pocztowy='71-450'),
                                       [dict(imie_pierwsze='Jan', nazwisko='Kowalski', ulica='Krótka', nr_domu='3')])
        self.assertEqual(context['name'], 'Full legal name')
        self.assertEqual(context['address'], 'Długa 5/2, 71-450 Szczecin')
        self.assertEqual(context['representatives'], [])
        self.assertEqual(context['partners'][0]['adres_zamieszkania'], 'Krótka 3')
        contact = pack.company_context({'nazwa': 'Firma'}, contacts=[dict(imie='Anna', nazwisko='Nowak',
            telefon='123456789', rola='Prezes zarządu')])['representative_candidates'][0]
        self.assertEqual((contact['imie_pierwsze'], contact['stanowisko']), ('Anna', 'Prezes zarządu'))

    def test_converter_missing_or_not_producing_output_is_reported(self):
        if os.name != 'nt':
            with patch.object(pack.shutil, 'which', return_value=None):
                with self.assertRaisesRegex(RuntimeError, 'Word'):
                    pack.convert_to_pdf([], self.root / 'pdf')
        with patch.object(pack.shutil, 'which', return_value='/office'), \
             patch.object(pack.subprocess, 'run'):
            with self.assertRaisesRegex(RuntimeError, 'poprawny PDF'):
                pack.convert_to_pdf([self.root / 'first.docx'], self.root / 'pdf')

    @unittest.skipUnless(os.name == 'nt', 'Windows Word conversion failure reporting')
    def test_word_export_reports_power_shell_failure_details(self):
        error = subprocess.CalledProcessError(1, ['powershell.exe'], stderr=b'COM export failed')
        install_dirs = dict.fromkeys(('PROGRAMFILES', 'PROGRAMFILES(X86)'), str(self.root))
        with patch.dict(os.environ, install_dirs), patch.object(pack.shutil, 'which', return_value=None), \
             patch.object(pack.subprocess, 'run', side_effect=error):
            with self.assertRaisesRegex(RuntimeError, 'COM export failed'):
                pack.convert_to_pdf([], self.root / 'pdf')
        self.assertIn('$word.Quit()', pack.WORD_EXPORT)
        self.assertNotIn('$word.Quit(0)', pack.WORD_EXPORT)

    @unittest.skipUnless(os.name == 'nt', 'Requires Windows PowerShell')
    def test_word_export_recovers_from_a_disconnected_com_object(self):
        stub = r'''
$script:wordInstances = 0
function New-Object {
    param([string]$ComObject)
    if ($ComObject -ne 'Word.Application') { throw 'Unexpected COM object' }
    $script:wordInstances++
    $documents = [pscustomobject]@{}
    $documents | Add-Member ScriptMethod Open {
        param($source, $confirm, $readOnly, $recent)
        $doc = [pscustomobject]@{ Source = $source; Instance = $script:wordInstances }
        $doc | Add-Member ScriptMethod ExportAsFixedFormat {
            param($target, $format)
            if ($this.Instance -eq 2) {
                throw [Runtime.InteropServices.COMException]::new('Export disconnected', -2147417848)
            }
            if ([IO.Path]::GetFileName($this.Source) -eq 'second.docx' -and $this.Instance -ne 3) {
                throw 'Expected a fresh Word instance for the second document'
            }
            Copy-Item -LiteralPath ($this.Source + '.fixture.pdf') -Destination $target
        }
        $doc | Add-Member ScriptMethod Close {
            param($save)
            if ($this.Instance -eq 1) {
                throw [Runtime.InteropServices.COMException]::new('Close disconnected', -2147417848)
            }
        }
        return $doc
    }
    $word = [pscustomobject]@{
        Visible = $true; DisplayAlerts = 1; AutomationSecurity = 1
        Options = [pscustomobject]@{ UpdateLinksAtOpen = $true; SaveNormalPrompt = $true }
        Documents = $documents
    }
    $word | Add-Member ScriptMethod Quit {}
    return $word
}
'''
        paths = [self.root / name for name in ('first.docx', 'second.docx')]
        for path in paths:
            pdf(Path(str(path) + '.fixture.pdf'), [595])
        with patch.object(pack.shutil, 'which', return_value=None), \
                patch.object(pack, 'WORD_EXPORT', stub + pack.WORD_EXPORT):
            exported = pack.convert_to_pdf(paths, self.root / 'pdf')
        self.assertEqual([path.name for path in exported], ['first.pdf', 'second.pdf'])


class ContractPackTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.company_id = self.make_company('PPHU Jan Kowalski', nazwa_skrocona='Kowalski Jan', ulica='Długa 5', miasto='Szczecin')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = dict(agreement_date='06.11.2026')

    def test_docx_bundle_uses_template_order_and_contains_filled_legal_name(self):
        out = self.root / 'pack.zip'
        pack.generate_pack(self.company_id, 1, self.data, ['03_processing', '00_framework'], out, docx_only=True)
        with ZipFile(out) as bundle:
            self.assertEqual(bundle.namelist(), ['00_framework.docx', '03_processing.docx'])
            with bundle.open('00_framework.docx') as document:
                self.assertEqual(Document(document).tables[0].cell(0, 1).text, 'PPHU Jan Kowalski')

    def test_pdf_pipeline_merges_extra_forms_and_keeps_existing_output_on_failure(self):
        out, extra = self.root / 'pack.pdf', self.root / 'UPL-1.pdf'
        pdf(extra, [612])
        def convert(paths, directory):
            directory.mkdir()
            result = []
            for path in paths:
                dest = directory / (path.stem + '.pdf')
                pdf(dest, [595])
                result.append(dest)
            return result
        with patch.object(pack, 'convert_to_pdf', side_effect=convert):
            pack.generate_pack(self.company_id, 1, self.data, ['00_framework'], out, extra_pdfs=[extra])
        self.assertEqual([float(p.mediabox.width) for p in PdfReader(out).pages], [595, 612])
        before = out.read_bytes()
        with patch.object(pack, 'convert_to_pdf', side_effect=RuntimeError('conversion failed')):
            with self.assertRaises(RuntimeError):
                pack.generate_pack(self.company_id, 1, self.data, ['00_framework'], out)
        self.assertEqual(out.read_bytes(), before)
        self.assertFalse(list(self.root.glob('.biuro-komplet-*')))

    def test_unknown_document_and_missing_access_are_rejected_before_writing(self):
        out = self.root / 'pack.pdf'
        with self.assertRaises(PermissionError):
            pack.generate_pack(self.company_id, None, self.data, ['00_framework'], out)
        with self.assertRaises(ValueError):
            pack.generate_pack(self.company_id, 1, self.data, ['../secret'], out)
        self.assertFalse(out.exists())

    def test_terms_are_rendered_from_configurable_template_instead_of_private_static_pdf(self):
        out = self.root / 'terms.pdf'
        def convert(paths, directory):
            directory.mkdir(exist_ok=True)
            result = directory / '01_terms.pdf'
            pdf(result, [595])
            return [result]
        with patch.object(pack, 'convert_to_pdf', side_effect=convert) as conversion:
            pack.generate_pack(self.company_id, 1, self.data, ['01_terms'], out)
        conversion.assert_called_once()
        self.assertTrue(out.is_file())

    def test_dialog_defaults_to_onboarding_pack_and_can_save_without_pdf_converter(self):
        from PyQt6.QtCore import QDate
        from PyQt6.QtWidgets import QApplication
        from app.documents.contract_pack_ui import ContractPackDialog
        app = QApplication.instance() or QApplication(['contract-pack-tests'])
        dialog = ContractPackDialog(self.company_id, 1)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.values()['name'], 'PPHU Jan Kowalski')
        self.assertFalse(dialog.documents['10_termination'].isChecked())
        self.assertEqual(sum(c.isChecked() for c in dialog.documents.values()), 9)
        dialog.agreement_date.setDate(QDate(2026, 10, 1))
        self.assertEqual(dialog.main_date.date(), QDate(2026, 10, 1))
        dialog.main_date.setDate(QDate(2026, 9, 1))
        dialog.agreement_date.setDate(QDate(2026, 10, 2))
        self.assertEqual(dialog.main_date.date(), QDate(2026, 9, 1))
        out = self.root / 'pack.zip'
        with patch('app.documents.contract_pack_ui.QFileDialog.getSaveFileName', return_value=(str(out), '')), \
             patch.object(dialog.runner, 'submit') as submit:
            dialog.docx_button.click()
            self.assertTrue(dialog._busy)
            for button in (dialog.contract_button, dialog.upl_button, dialog.pel_button,
                           dialog.pdf_button, dialog.docx_button, dialog.close_button):
                self.assertFalse(button.isEnabled())
            # A second click during generation cannot queue another export.
            dialog._generate(True)
            self.assertEqual(submit.call_count, 1)
            result = submit.call_args.args[0]()
            self.assertEqual(result, str(out))
        dialog._set_busy(False)
        self.assertTrue(out.exists())
        self.assertTrue(dialog.docx_button.isEnabled())
        self.assertTrue(dialog.pdf_button.isEnabled())
        self.assertIsNotNone(app)

    def test_representative_can_be_chosen_edited_or_cleared_with_optional_pesel(self):
        from PyQt6.QtWidgets import QApplication
        from app.db.dao_companies import save_partner
        from app.documents.contract_pack_ui import ContractPackDialog
        app = QApplication.instance() or QApplication(['contract-representative-tests'])
        save_partner(self.company_id, dict(imie_pierwsze='Anna', nazwisko='Nowak', telefon='123456789', stanowisko='Prezes zarządu'))
        dialog = ContractPackDialog(self.company_id, 1)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.representative_choices[0].currentIndex(), 0)
        dialog.representative_choices[0].setCurrentIndex(1)
        person = dialog.values()['representatives'][0]
        self.assertEqual((person['imie_pierwsze'], person['nazwisko'], person['pesel'], person['nr_telefonu']),
                         ('Anna', 'Nowak', '', '123456789'))
        # A role can always be supplied/changed, even if absent from the card.
        dialog.representatives[0]['stanowisko'].setCurrentText('Członek zarządu')
        self.assertEqual(dialog.values()['representatives'][0]['stanowisko'], 'Członek zarządu')
        self.assertTrue(dialog.agreement_date.calendarPopup())
        self.assertTrue(dialog.agreement_date.calendarWidget().isNavigationBarVisible())
        dialog.representative_choices[0].setCurrentIndex(0)
        self.assertTrue(all(not v for v in dialog.values()['representatives'][0].values()))
        self.assertIsNotNone(app)
