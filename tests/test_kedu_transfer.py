from contextlib import nullcontext
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app.companies.identities import payer_nips
from app.integrations.platnik.kedu_inbox import SCHEMAS, confirm_import, inspect_batch, scan
from app.integrations.platnik.kedu_routes import build_routes
from app.integrations.platnik import gui_kedu, kedu_inbox
from app.integrations.platnik.gui_evidence import ReadError


COMPANY = '1112223344'
OWNER = '2223334455'
OTHER = '3334445556'


def xml(payer=OWNER, *, rca_payer=None, revision='01', version='5.7', amount=0, day='2026-12-10'):
    identifier = f'<p1>{revision}</p1><p2>112026</p2>'
    return f'''<?xml version="1.0" encoding="UTF-8"?>
    <KEDU xmlns="{SCHEMAS[version]}" wersja_schematu="1">
      <naglowek.KEDU><data_utworzenia_KEDU>{day}</data_utworzenia_KEDU></naglowek.KEDU>
      <ZUSDRA id_dokumentu="1"><I><p2>{identifier}</p2></I><II><p1>{payer}</p1></II>
        <IV><p1>{amount}</p1></IV></ZUSDRA>
      <ZUSRCA id_dokumentu="2"><I><p1>{identifier}</p1></I><II><p1>{rca_payer or payer}</p1></II></ZUSRCA>
    </KEDU>'''.encode()


def receiver_command():
    if executable := os.getenv('BIO_KEDU_RECEIVER_TEST_EXE'):
        return [executable]
    return [sys.executable, '-m', 'app.integrations.platnik.kedu_inbox']


class KeduReceiverTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.share = Path(temp) / 'share'
        self.local = Path(temp) / 'local'
        self.outbox = self.share / 'outbox' / COMPANY
        self.archive = self.share / 'zaimportowane' / COMPANY
        self.month = self.share / '1.DO PŁATNIKA' / '2026' / '2026.11'
        self.outbox.mkdir(parents=True)
        self.routes = {'version': 1, 'companies': {COMPANY: {
            'database': 'Baza_SC', 'payers': [OWNER, OTHER], 'symbols': {OWNER: 'Anna', OTHER: 'Jan'},
        }}}
        self.write_routes()

    def write_routes(self):
        (self.share / 'routes.json').write_text(json.dumps(self.routes), encoding='utf-8')

    def test_payer_and_period_are_taken_from_dra_and_confirmed_on_reports(self):
        batch = inspect_batch(xml(), '5.7')
        self.assertEqual((batch.payer, batch.period, batch.declaration), (OWNER, '2026-11', '01'))
        self.assertEqual(batch, inspect_batch(xml(day='2026-12-11'), '5.7'))
        self.assertEqual(inspect_batch(xml(version='5.6'), '5.6').payer, OWNER)
        with self.assertRaisesRegex(ValueError, 'wybranej wersji'):
            inspect_batch(xml(version='5.6'), '5.7')
        with self.assertRaisesRegex(ValueError, 'zgodny NIP'):
            inspect_batch(xml(rca_payer=OTHER), '5.7')

    def test_one_enova_database_routes_the_partners_and_civil_partnership_separately(self):
        company = {'id': 1, 'nip': COMPANY, 'status': 'Aktywne', 'forma_dzialalnosci': 's. c.'}
        payers = payer_nips(company, [{'nip': OWNER}, {'nip': OTHER}])
        self.routes = build_routes(
            [company], [{'nip': COMPANY, 'database': 'Baza_SC'}],
            dict.fromkeys(payers, company['id']), {COMPANY: 'Spółka', OWNER: 'Anna', OTHER: 'Jan'},
        )
        self.write_routes()
        self.month.mkdir(parents=True)
        (self.month / 'a.xml').write_bytes(xml())
        (self.month / 'b.xml').write_bytes(xml(payer=OTHER))
        (self.month / 'c.xml').write_bytes(xml(payer=COMPANY))
        (self.month / 'unpublished.tmp').write_bytes(xml(revision='02'))
        result = scan(self.share, self.local, '5.7')
        self.assertEqual({row['payer']: (row['symbol'], row['state']) for row in result},
                         {OWNER: ('Anna', 'gotowy'), OTHER: ('Jan', 'gotowy'), COMPANY: ('Spółka', 'gotowy')})
        owner_file = next(row['file'] for row in result if row['payer'] == OWNER)
        confirm_import(self.share, self.local, '5.7', owner_file)
        monthly_archive = self.month / 'wprowadzone'
        self.assertEqual((monthly_archive / 'a.xml').read_bytes(), xml())
        self.assertFalse((self.month / 'a.xml').exists())
        self.assertTrue((self.month / 'b.xml').is_file())
        (self.month / 'a.xml').write_bytes(xml(day='2026-12-11'))
        self.assertEqual({row['payer']: row['state'] for row in scan(self.share, self.local, '5.7')},
                         {OWNER: 'potwierdzony', OTHER: 'gotowy', COMPANY: 'gotowy'})
        self.assertFalse((self.month / 'a.xml').exists())
        self.assertEqual((monthly_archive / 'a.xml').read_bytes(), xml())

    def test_existing_monthly_root_and_duplicate_legacy_source_are_both_supported(self):
        root = self.share / '1.DO PŁATNIKA'
        self.month.mkdir(parents=True)
        (root / 'routes.json').write_bytes((self.share / 'routes.json').read_bytes())
        prepared = self.month / 'partner.xml'
        prepared.write_bytes(xml())
        archived_only = self.month / 'wprowadzone' / 'already-imported.xml'
        archived_only.parent.mkdir()
        archived_only.write_bytes(xml(payer=OTHER))
        legacy = root / 'outbox' / COMPANY / 'old.xml'
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(xml())

        row, = scan(root, self.local, '5.7')
        self.assertEqual((row['payer'], row['state']), (OWNER, 'gotowy'))
        confirm_import(root, self.local, '5.7', row['file'])
        self.assertEqual((self.month / 'wprowadzone' / prepared.name).read_bytes(), xml())
        self.assertEqual((root / 'zaimportowane' / COMPANY / legacy.name).read_bytes(), xml())
        self.assertEqual(archived_only.read_bytes(), xml(payer=OTHER))
        self.assertFalse(prepared.exists())
        self.assertFalse(legacy.exists())

    def test_monthly_source_requires_the_dra_month_and_one_confirmed_payer(self):
        self.month.mkdir(parents=True)
        december = self.month.with_name('2026.12')
        december.mkdir()
        (december / 'wrong-period.xml').write_bytes(xml())
        (self.month / 'ambiguous.xml').write_bytes(xml())
        self.routes['companies']['5556667778'] = {
            'database': 'Baza_2', 'payers': [OWNER], 'symbols': {OWNER: 'Druga kartoteka'},
        }
        self.write_routes()
        rows = scan(self.share, self.local, '5.7')
        self.assertEqual({row['source']: row['state'] for row in rows},
                         {'wrong-period.xml': 'do_sprawdzenia', 'ambiguous.xml': 'do_sprawdzenia'})
        self.assertFalse((self.local / 'do_importu').exists())

    def test_share_move_failure_retries_without_making_the_confirmed_file_available_again(self):
        source = self.outbox / 'partner.xml'
        source.write_bytes(xml())
        row, = scan(self.share, self.local, '5.7')
        rename = Path.rename

        def denied_source(path, target):
            if path == source:
                raise PermissionError('Archiwum niedostępne')
            return rename(path, target)

        with patch.object(Path, 'rename', denied_source):
            confirmed = confirm_import(self.share, self.local, '5.7', row['file'])
        self.assertEqual(confirmed['state'], 'potwierdzony')
        self.assertTrue(confirmed['oczekuje_na_archiwum_smb'])
        self.assertTrue(source.is_file())
        self.assertEqual(list((self.local / 'do_importu').glob('*.xml')), [])

        retried, = scan(self.share, self.local, '5.7')
        self.assertEqual(retried['state'], 'potwierdzony')
        self.assertNotIn('oczekuje_na_archiwum_smb', retried)
        self.assertFalse(source.exists())
        self.assertEqual((self.archive / source.name).read_bytes(), xml())

    def test_archive_collision_preserves_both_files(self):
        source = self.outbox / 'partner.xml'
        source.write_bytes(xml())
        self.archive.mkdir(parents=True)
        existing = self.archive / source.name
        existing.write_bytes(xml(amount=1))
        row, = scan(self.share, self.local, '5.7')

        confirmed = confirm_import(self.share, self.local, '5.7', row['file'])

        self.assertTrue(confirmed['oczekuje_na_archiwum_smb'])
        self.assertIn('inny zestaw', confirmed['blad_archiwum_smb'])
        self.assertEqual(source.read_bytes(), xml())
        self.assertEqual(existing.read_bytes(), xml(amount=1))

    def test_archived_queue_writes_status_only_when_rows_change(self):
        (self.outbox / 'partner.xml').write_bytes(xml())
        row, = scan(self.share, self.local, '5.7')
        confirm_import(self.share, self.local, '5.7', row['file'])
        original = scan(self.share, self.local, '5.7')

        with patch.object(kedu_inbox, 'atomic_write', wraps=kedu_inbox.atomic_write) as write:
            self.assertEqual(scan(self.share, self.local, '5.7'), original)
            write.assert_not_called()
            self.routes['companies'][COMPANY]['symbols'][OWNER] = 'Anna po zmianie'
            self.write_routes()
            changed, = scan(self.share, self.local, '5.7')
            write.assert_called_once()
        self.assertEqual(changed['symbol'], 'Anna po zmianie')
        self.assertEqual(json.loads((self.local / 'stan.json').read_text(encoding='utf-8')), [changed])

    def test_conflicting_versions_remove_the_file_from_ready_until_review(self):
        first = self.outbox / 'first.xml'
        first.write_bytes(xml())
        self.assertEqual(scan(self.share, self.local, '5.7')[0]['state'], 'gotowy')
        (self.outbox / 'conflict.xml').write_bytes(xml(amount=5))
        result = scan(self.share, self.local, '5.7')
        self.assertEqual(result[0]['state'], 'do_sprawdzenia')
        self.assertEqual(list((self.local / 'do_importu').glob('*.xml')), [])
        self.assertEqual(len(list((self.local / 'do_sprawdzenia').glob('*.xml'))), 1)

    def test_ready_file_uses_one_share_read_and_one_parse_per_scan(self):
        source = self.outbox / 'partner.xml'
        source.write_bytes(xml())
        row, = scan(self.share, self.local, '5.7')
        staged = self.local / 'do_importu' / row['file']
        with (patch.object(kedu_inbox, 'load_xml', wraps=kedu_inbox.load_xml) as load,
              patch.object(kedu_inbox, 'inspect_batch', wraps=inspect_batch) as inspect):
            self.assertEqual(scan(self.share, self.local, '5.7'), [row])
            self.assertEqual([call.args[0] for call in load.call_args_list], [source, staged])
            self.assertEqual(inspect.call_count, 1)

    def test_changed_source_is_revalidated_before_new_file_is_staged(self):
        source = self.outbox / 'partner.xml'
        source.write_bytes(xml())
        with patch.object(kedu_inbox, 'load_xml', side_effect=[xml(), xml(amount=1)]):
            with self.assertRaisesRegex(ValueError, 'zmienił się w czasie odczytu'):
                scan(self.share, self.local, '5.7')
        self.assertFalse((self.local / 'do_importu').exists())

    def test_revoked_mapping_and_unrecognised_payer_are_not_staged(self):
        (self.outbox / 'partner.xml').write_bytes(xml())
        scan(self.share, self.local, '5.7')
        # A registered partnership that files for employees is a separate payer.
        # Its valid NIP must never stand in for the partner's missing mapping.
        self.routes['companies'][COMPANY] = {
            'database': 'Baza_SC', 'payers': [COMPANY, OTHER], 'symbols': {COMPANY: 'Spółka', OTHER: 'Jan'},
        }
        self.write_routes()
        (self.outbox / 'employees.xml').write_bytes(xml(payer=COMPANY))
        rejected, employees = scan(self.share, self.local, '5.7')
        self.assertEqual(rejected['state'], 'do_sprawdzenia')
        self.assertEqual((employees['payer'], employees['symbol'], employees['state']), (COMPANY, 'Spółka', 'gotowy'))
        self.assertEqual([path.name for path in (self.local / 'do_importu').glob('*.xml')], [employees['file']])

    def test_correction_is_separate_and_dtd_is_rejected(self):
        (self.outbox / 'original.xml').write_bytes(xml())
        (self.outbox / 'correction.xml').write_bytes(xml(revision='02'))
        result = scan(self.share, self.local, '5.7')
        self.assertEqual([row['declaration'] for row in result], ['01', '02'])
        with self.assertRaisesRegex(ValueError, 'DTD'):
            inspect_batch(b'<!DOCTYPE KEDU [<!ENTITY x "example">]><KEDU/>', '5.7')

    def test_share_read_error_preserves_staged_files_and_manifest(self):
        (self.outbox / 'partner.xml').write_bytes(xml())
        row, = scan(self.share, self.local, '5.7')
        manifest = self.local / 'stan.json'
        previous = manifest.read_bytes()
        with patch.object(Path, 'iterdir', side_effect=PermissionError('offline')):
            with self.assertRaises(PermissionError):
                scan(self.share, self.local, '5.7')
        self.assertEqual(manifest.read_bytes(), previous)
        self.assertTrue((self.local / 'do_importu' / row['file']).is_file())

    def test_command_logs_unavailable_share_locally(self):
        missing = self.share / 'unavailable'
        command = [*receiver_command(), '--share', str(missing), '--local', str(self.local), '--schema', '5.7']
        result = subprocess.run(command, capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        log = (self.local / 'logi' / 'skrzynka.log').read_text(encoding='utf-8')
        self.assertIn('Udział KEDU jest niedostępny', log)
        self.assertNotIn(str(missing), log)

    def test_command_help_works_with_a_windows_1252_output_stream(self):
        run = subprocess.run([*receiver_command(), '--help'],
                             env={**os.environ, 'PYTHONIOENCODING': 'cp1252'}, capture_output=True, check=True)
        self.assertIn('Płatnika', run.stdout.decode('utf-8'))

    def test_command_stages_a_partner_month_then_records_the_confirmed_import(self):
        self.month.mkdir(parents=True)
        source = self.month / 'partner.xml'
        source.write_bytes(xml())
        command = [*receiver_command(), '--share', str(self.share), '--local', str(self.local), '--schema', '5.7']
        subprocess.run(command, capture_output=True, check=True, timeout=30)
        manifest = self.local / 'stan.json'
        staged = json.loads(manifest.read_text(encoding='utf-8'))[0]
        self.assertEqual((staged['payer'], staged['period'], staged['state']), (OWNER, '2026-11', 'gotowy'))

        if os.environ.get('BIO_KEDU_RECEIVER_TEST_EXE') or sys.platform != 'win32':
            run = subprocess.run([*command, '--select-file', staged['file']], capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertIn(run.stderr.decode('utf-8').strip(), [
                'Pulpit konta agenta jest niedostępny.', 'Płatnik nie jest dostępny na pulpicie agenta.',
            ])

        subprocess.run([*command, '--confirm-import', staged['file']], capture_output=True, check=True, timeout=30)
        log = (self.local / 'logi' / 'skrzynka.log').read_text(encoding='utf-8')
        self.assertIn('Gotowe do importu: 1', log)
        self.assertIn('Zapisano potwierdzenie importu', log)
        self.assertNotIn(OWNER, log)
        confirmed = json.loads(manifest.read_text(encoding='utf-8'))[0]
        self.assertEqual(confirmed['state'], 'potwierdzony')
        self.assertTrue((self.local / 'potwierdzone' / staged['file']).is_file())
        self.assertEqual((self.month / 'wprowadzone' / source.name).read_bytes(), xml())
        self.assertFalse(source.exists())


class KeduRouteTests(TestCase):
    def test_explicit_monthly_unc_share_is_not_nested_twice(self):
        explicit = PureWindowsPath(r'\\server\1.do płatnika')
        parent = PureWindowsPath(r'\\server\KEDU')
        self.assertEqual(kedu_inbox._monthly_root(explicit), explicit)
        self.assertEqual(kedu_inbox._monthly_root(parent), parent / '1.DO PŁATNIKA')

    def test_import_capture_labels_steps_without_retaining_window_titles(self):
        from app.integrations.platnik.gui_diagnostic_capture import classify_window

        self.assertEqual(classify_window('Kreator importu dokumentów – krok 2/5'),
                         {'kind': 'import_wizard', 'step': {'current': 2, 'total': 5}})
        self.assertEqual(classify_window('Płatnik – krok 6/6', 'TfKreatorKeduA'),
                         {'kind': 'import_wizard', 'step': {'current': 6, 'total': 6}})

    def test_import_diagnostics_keep_fixed_indicators_instead_of_company_and_report_text(self):
        from app.integrations.platnik.gui_diagnostic_capture import kedu_indicators

        self.assertEqual(kedu_indicators('Import dla wielu\n płatników'), ['many_payers'])
        self.assertEqual(kedu_indicators('Nie zaimportowano dokumentu firmy X. Błąd krytyczny.'),
                         ['not_imported_mention', 'critical_error'])
        self.assertEqual(kedu_indicators('Raport z importu: zaimportowano dokumenty firmy X.'),
                         ['import_report', 'imported_mention'])
        self.assertEqual(kedu_indicators('Firma X, NIP: 1234567890'), [])

    def test_only_active_firms_with_unique_enova_mapping_and_confirmed_payers_are_published(self):
        companies = [
            {'id': 1, 'nip': COMPANY, 'status': 'Aktywne'},
            {'id': 2, 'nip': '4445556667', 'status': 'Archiwalne'},
            {'id': 3, 'nip': '5556667778', 'status': 'Aktywne'},
        ]
        sources = [{'nip': COMPANY, 'database': 'Baza_SC'},
                   {'nip': '4445556667', 'database': 'Archiwum'},
                   {'nip': '5556667778', 'database': 'Pierwsza'},
                   {'nip': '5556667778', 'database': 'Druga'}]
        result = build_routes(companies, sources, {OWNER: 1, OTHER: 1, '5556667778': 3, '4445556667': 2},
                              {OWNER: 'Anna', '5556667778': 'Ewa', '4445556667': 'Jan'})
        self.assertEqual(result['companies'], {COMPANY: {
            'database': 'Baza_SC', 'payers': [OWNER], 'symbols': {OWNER: 'Anna'},
        }})


class KeduFilePickerTests(TestCase):
    def test_selects_an_exact_path_only_in_the_file_dialog_owned_by_step_three(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / 'one document.xml'
        path.write_bytes(xml())
        for is_owned in (True, False):
            with self.subTest(is_owned=is_owned):
                main = self.control(1, gui_kedu.MAIN_WINDOW_CLASS, 'Płatnik - Anna')
                wizard = self.control(2, 'TfKreatorKeduA', 'Kreator importu — krok 3/6')
                picker = self.control(3, '#32770', 'Otwórz')
                edit = self.control(4, 'Edit', str(path.resolve()), native_id=1148)
                accept = self.control(5, 'Button', 'Otwórz', native_id=1)
                picker.descendants.side_effect = lambda class_name: [edit if class_name == 'Edit' else accept]
                browse, next_button = Mock(), Mock()
                executable = root / 'P2.exe'
                with (patch.object(gui_kedu, 'interactive_desktop', return_value=True),
                      patch.object(gui_kedu, 'automation', return_value=nullcontext()),
                      patch.object(gui_kedu, 'discover_executable', return_value=executable),
                      patch.object(gui_kedu, 'process_image', return_value=executable),
                      patch.object(gui_kedu, 'desktop_windows', side_effect=[
                          [main, wizard], [main, wizard], [main, wizard, picker], [main, wizard, picker], [main, wizard],
                      ]), patch.object(gui_kedu, 'dialog_button', side_effect=[None, browse, next_button]),
                      patch.object(gui_kedu, 'owned_by', return_value=is_owned) as owner,
                      patch.object(gui_kedu, 'read_native_text', return_value=str(path.resolve())),
                      patch.object(gui_kedu, 'press_button') as press):
                    if is_owned:
                        gui_kedu.select_in_open_wizard(path, 'Anna')
                    else:
                        with self.assertRaises(ReadError):
                            gui_kedu.select_in_open_wizard(path, 'Anna')
                press.assert_called_once_with(wizard, browse)
                if is_owned:
                    self.assertTrue(all(call.args == (3, 2, 91) for call in owner.call_args_list))
                    edit.set_edit_text.assert_called_once_with(str(path.resolve()))
                    accept.post_message.assert_called_once_with(gui_kedu.BM_CLICK)
                else:
                    edit.set_edit_text.assert_not_called()
                    accept.post_message.assert_not_called()

    @staticmethod
    def control(handle, class_name, title, *, native_id=None):
        item = Mock(handle=handle, element_info=SimpleNamespace(class_name=class_name))
        item.window_text.return_value = title
        item.process_id.return_value = 91
        item.control_id.return_value = native_id
        item.is_enabled.return_value = True
        item.is_visible.return_value = True
        return item
