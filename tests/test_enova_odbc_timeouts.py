"""pyodbc query timeout belongs to the connection, never the cursor."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app.integrations.enova.connection_settings import check_connection
from app.integrations.enova.document_counts import fetch_counts, source_reads, validate_source_read
from app.integrations.enova.query_defaults import bundled_directory
from app.integrations.enova.schema_probe import inspect_schema
from app.integrations.enova.discovery import discover


class OdbcTimeoutTests(TestCase):
    def setUp(self):
        # A permissive Mock used to conceal assignment of unsupported cursor fields.
        self.cursor = Mock(spec_set=['execute', 'fetchone', 'fetchmany', 'description'])
        self.connection = Mock()
        self.connection.cursor.return_value = self.cursor
        self.driver = SimpleNamespace(connect=Mock(return_value=self.connection),
                                      drivers=lambda: ['ODBC Driver 18 for SQL Server'])
        self.patch = patch.dict('sys.modules', {'pyodbc': self.driver})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.config = {'server': r'sql\ENOVA', 'username': 'reader'}

    def test_connection_test_uses_connection_query_timeout(self):
        self.cursor.fetchone.return_value = ('master',)
        results = check_connection(self.config, password='secret')
        self.assertTrue(results[0]['ok'], results)
        self.assertEqual(self.connection.timeout, 15)
        self.assertEqual(self.driver.connect.call_args.kwargs['timeout'], 15)
        self.connection.close.assert_called_once()

    def test_document_query_uses_connection_query_timeout(self):
        self.cursor.description = [('nip',), ('miesiac',), ('dokumenty',), ('pozycje_bankowe',)]
        self.cursor.fetchmany.return_value = [('1234567890', '2026-11', 1, 0)]
        with tempfile.TemporaryDirectory() as directory:
            query = Path(directory) / 'counts.sql'
            query.write_text('SELECT source_counts WHERE date >= ? AND date < ?')
            source = {'database': 'ClientA', 'count_query': str(query)}
            with patch('app.integrations.enova.document_counts.sql_credentials', return_value=('reader', 'secret')):
                rows = fetch_counts(self.config, source, ['2026-11'])
        self.assertEqual(rows[0]['dokumenty'], 1)
        self.assertEqual(self.connection.timeout, 120)
        self.connection.close.assert_called_once()

    def test_document_query_uses_connection_query_timeout_with_custom_limit(self):
        self.cursor.description = [('nip',), ('miesiac',), ('dokumenty',), ('pozycje_bankowe',)]
        self.cursor.fetchmany.return_value = [('1234567890', '2026-11', 1, 0)]
        with tempfile.TemporaryDirectory() as directory:
            query = Path(directory) / 'counts.sql'
            query.write_text('SELECT source_counts WHERE date >= ? AND date < ?')
            config = {**self.config, 'discovery_query_timeout': 1200}
            with patch('app.integrations.enova.document_counts.sql_credentials', return_value=('reader', 'secret')):
                fetch_counts(config, {'database': 'A', 'count_query': str(query)}, ['2026-11'])
        self.assertEqual(self.connection.timeout, 1200)
        self.assertEqual(self.driver.connect.call_args.kwargs['timeout'], 15)

    def test_empty_bundled_result_does_not_claim_zero_after_binding_mapping(self):
        self.cursor.description = [('nip',),('miesiac',),('dokumenty',),('pozycje_bankowe',)]
        self.cursor.fetchmany.side_effect = [[(None,),('',)],[]]
        query = Path(__file__).resolve().parents[1]/'docs/enova/queries/kpir.sql'
        source = {'database':'ClientA','nip':'1234567890','count_query':str(query)}
        with patch('app.integrations.enova.document_counts.sql_credentials',return_value=('reader','secret')):
            with self.assertRaisesRegex(ValueError,'mimo ustalonego powiązania'):
                fetch_counts(self.config,source,['2026-11'])
        self.assertTrue(any('sp_set_session_context' in call.args[0] for call in self.cursor.execute.call_args_list))
        self.connection.close.assert_called_once()

    def test_metadata_export_uses_connection_query_timeout(self):
        self.cursor.description = [('schema_name',), ('object_name',), ('column_name',), ('data_type',)]
        self.cursor.fetchmany.side_effect = [[('dbo', 'Deklaracje', 'Status', 'int')], [], []]
        progress = Mock()
        result = inspect_schema({**self.config,'discovery_query_timeout':1200}, 'ClientA', password='secret',progress=progress)
        self.assertEqual(result['columns'][0]['object_name'], 'Deklaracje')
        self.assertEqual(self.connection.timeout, 1200)
        self.assertEqual(self.cursor.execute.call_count, 2)
        self.assertIn('1200',str(progress.call_args_list))
        self.connection.close.assert_called_once()

    def test_discovery_custom_query_timeout_is_separate_from_login_timeout(self):
        self.cursor.fetchmany.return_value = []
        result = discover({**self.config,'discovery_query_timeout':1200},password='secret')
        self.assertEqual(result['visible'],0)
        self.assertEqual(self.connection.timeout,1200)
        self.assertEqual(self.driver.connect.call_args.kwargs['timeout'],15)
        self.connection.close.assert_called_once()

    def test_invalid_discovery_timeout_never_opens_sql(self):
        for timeout in (0,10,1201,True,'120'):
            with self.subTest(timeout=timeout),self.assertRaises(ValueError):
                discover({**self.config,'discovery_query_timeout':timeout},password='secret')
        self.driver.connect.assert_not_called()


class SourceReadsTests(TestCase):
    def setUp(self):
        self.config = {'server': 'sql', 'username': 'reader'}
        self.source = {'database': 'ClientA', 'nip': '1234567890', 'accounting_type': 'KH',
                       'count_query': str(bundled_directory() / 'monthly-documents.sql')}
        self.months = ['2026-11']

    def test_bundled_adapters_share_read_only_connection_and_rebind_after_failure(self):
        class OdbcError(Exception):
            pass

        columns = [('nip',), ('miesiac',), ('rodzaj',), ('liczba',)]
        reply = [('1234567890', '2026-11', 'Lista płac', 1)]
        first = Mock(description=columns)
        first.fetchmany.side_effect = [[('1234567890',)], reply]
        failing = Mock()
        failing.execute.side_effect = OdbcError('query timeout')
        retry = Mock(description=columns)
        retry.fetchmany.side_effect = [[('1234567890',)], reply]
        custom_read = Mock(description=columns)
        custom_read.fetchmany.return_value = reply
        first_connection, custom_connection, second_connection = Mock(), Mock(), Mock()
        first_connection.cursor.side_effect = [first, failing]
        custom_connection.cursor.return_value = custom_read
        second_connection.cursor.return_value = retry
        driver = SimpleNamespace(connect=Mock(side_effect=[first_connection, custom_connection, second_connection]),
                                 drivers=lambda: ['ODBC Driver 18 for SQL Server'], Error=OdbcError)
        source = {**self.source, 'count_query': str(bundled_directory() / 'payroll.sql')}
        with patch.dict('sys.modules', {'pyodbc': driver}), \
             patch('app.integrations.enova.document_counts.sql_credentials', return_value=('reader', 'secret')), \
             source_reads(), tempfile.TemporaryDirectory() as directory:
            driver.connect.assert_not_called()
            self.assertEqual(fetch_counts(self.config, source, self.months, result_kind='payroll')[0]['liczba'], 1)
            custom = Path(directory) / 'payroll.sql'
            custom.write_text('SELECT custom_payroll', encoding='utf-8')
            self.assertEqual(fetch_counts(self.config, {**source, 'count_query': str(custom)}, self.months,
                                          result_kind='payroll')[0]['liczba'], 1)
            custom_read.execute.assert_called_once()
            self.assertNotIn('autocommit', driver.connect.call_args.kwargs)
            custom_connection.close.assert_called_once()
            with self.assertRaises(OdbcError):
                fetch_counts(self.config, source, self.months, result_kind='payroll')
            self.assertEqual(driver.connect.call_count, 2)
            first_connection.close.assert_called_once()
            self.assertEqual(fetch_counts(self.config, source, self.months, result_kind='payroll')[0]['liczba'], 1)
        self.assertEqual(driver.connect.call_count, 3)
        self.assertEqual(driver.connect.call_args.kwargs, {'timeout': 15, 'attrs_before': {101: 1}, 'autocommit': True})
        for cursor in (first, retry):
            cursor.close.assert_called_once()
            self.assertTrue(any('sp_set_session_context' in call.args[0] for call in cursor.execute.call_args_list))
        second_connection.close.assert_called_once()

    def test_job_cache_keeps_only_validated_bundled_results_and_exact_scope(self):
        read = Mock(side_effect=[[], [{'dokumenty': 2}], [{'dokumenty': 3}], [{'dokumenty': 4}], [{'dokumenty': 5}],
                                 [{'dokumenty': 6}], [{'dokumenty': 7}]])

        def validate(rows):
            if not rows:
                raise ValueError('missing rows')
            return rows[0]['dokumenty']

        def count(source=self.source, months=self.months):
            return validate_source_read(self.config, source, months, read, validate, result_kind='counts')

        with tempfile.TemporaryDirectory() as directory:
            custom = {**self.source, 'count_query': str(Path(directory) / 'monthly-documents.sql')}
            with source_reads(share_results=True):
                with self.assertRaises(ValueError):
                    count()
                self.assertEqual(count(), 2)
                with source_reads():
                    self.assertEqual(count(), 2)
                self.assertEqual(count({**self.source, 'vat_czynny': True}), 3)
                self.assertEqual(count(months=['2026-10', *self.months]), 4)
                self.assertEqual(count(custom), 5)
                self.assertEqual(count(custom), 6)
            with source_reads(share_results=True):
                self.assertEqual(count(), 7)
