import io
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config import get_schema
from app.db.dao_conn import get_conn
from app.db.schema import schema_is_current, upgrade_database
from scripts.convert_database import main
from tests.base import create_test_schema, drop_test_schema


class TypedValuesMigrationTests(unittest.TestCase):
    def setUp(self):
        previous = get_schema()
        self.schema = create_test_schema()
        self.addCleanup(drop_test_schema, self.schema, previous)
        config = Config()
        config.set_main_option('script_location', str(Path(__file__).resolve().parents[1] / 'app/db/migrations'))
        command.upgrade(config, '20261210_01')
        with get_conn() as conn:
            conn.execute("INSERT INTO firmy(nazwa) VALUES ('Firma testowa')")

    def test_preview_keeps_types_and_upgrade_preserves_cents_and_float_precision(self):
        with get_conn() as conn:
            conn.execute("""
                UPDATE firmy SET data_ostatniej_kopii='2024-02-29',
                                 zapis_ostatniej_kopii='2024-02-29 08:15:12.123456'
            """)
            conn.execute("INSERT INTO dokumenty(firma_id, data_wyst) VALUES (1,'2024-02-29'), (1,'  '), (1,NULL)")
            conn.execute("INSERT INTO faktury(firma_id,miesiac,kwota_netto,kwota_brutto,pozycje_json) "
                         "VALUES (1,'2024-02',-19.99,-24.59,'[]')")
            conn.execute("""
                INSERT INTO faktury_pozycje(invoice_id, ilosc, cena_netto, wartosc_netto, wartosc_brutto)
                VALUES (1, 0.12345678901234567, 1.005, -19.99, -24.59)
            """)
            stored_float = conn.execute('SELECT ilosc FROM faktury_pozycje').fetchone()[0]

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--schema', self.schema]), 0)
        self.assertIn('dokumenty.data_wyst', output.getvalue())
        self.assertFalse(schema_is_current())
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT pg_typeof(data_wyst)::text FROM dokumenty LIMIT 1").fetchone()[0], 'text')

        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--schema', self.schema, '--apply']), 0)
        self.assertTrue(schema_is_current())
        upgrade_database()
        with get_conn() as conn:
            self.assertEqual([row[0] for row in conn.execute(
                'SELECT data_wyst FROM dokumenty ORDER BY id')], [date(2024, 2, 29), None, None])
            self.assertEqual(conn.execute('SELECT data_ostatniej_kopii, zapis_ostatniej_kopii FROM firmy').fetchone(),
                             (date(2024, 2, 29), datetime(2024, 2, 29, 8, 15, 12, 123456)))
            self.assertEqual(conn.execute(
                'SELECT ilosc, cena_netto, wartosc_netto, wartosc_brutto FROM faktury_pozycje'
            ).fetchone(), tuple(map(Decimal, (str(stored_float), '1.005', '-19.99', '-24.59'))))
            self.assertEqual(conn.execute('SELECT kwota_netto, kwota_brutto FROM faktury').fetchone(),
                             (Decimal('-19.99'), Decimal('-24.59')))
            self.assertTrue(conn.execute("SELECT to_regclass('idx_dokumenty_data_firma')").fetchone()[0])

    def test_unreliable_dates_and_nonfinite_positions_block_the_transaction(self):
        with get_conn() as conn:
            conn.execute("""
                INSERT INTO dokumenty(firma_id,data_wyst)
                VALUES (1,'2026-02'), (1,'2026-02-29'), (1,'0000-01-01')
            """)
            conn.execute("INSERT INTO faktury_pozycje(cena_netto) VALUES ('NaN')")
            conn.execute("UPDATE firmy SET zapis_ostatniej_kopii='2026-01-01T10:00:00+01:00'")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--schema', self.schema]), 2)
        for field in ('data_wyst', 'cena_netto', 'zapis_ostatniej_kopii'):
            self.assertIn(field, output.getvalue())
        with self.assertRaisesRegex(ValueError, 'Konwersję wstrzymano'):
            upgrade_database()
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT version_num FROM alembic_version").fetchone()[0], '20261210_01')
            self.assertEqual(conn.execute("SELECT data_wyst FROM dokumenty WHERE id=1").fetchone()[0], '2026-02')
            self.assertEqual(conn.execute("SELECT pg_typeof(cena_netto)::text FROM faktury_pozycje").fetchone()[0],
                             'double precision')
