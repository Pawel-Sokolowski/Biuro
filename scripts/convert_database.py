"""Sprawdź dane Biuro i uruchom wersjonowaną konwersję PostgreSQL."""
import argparse
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Zastosuj migrację po sprawdzeniu danych.')
    parser.add_argument('--env-file', type=Path, help='Plik z ustawieniem DB_URL, np. worker.env.')
    parser.add_argument('--schema', default='public', help='Schemat Biuro. Domyślnie public.')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[a-z_][a-z0-9_]*', args.schema):
        parser.error('Podaj nazwę schematu z małych liter, cyfr i znaków podkreślenia.')
    configured_dsn = None
    if args.env_file:
        from dotenv import dotenv_values

        if not args.env_file.is_file():
            parser.error('Nie znaleziono podanego pliku konfiguracji.')
        configured_dsn = (dotenv_values(args.env_file, interpolate=False).get('DB_URL') or '').strip()
        if not configured_dsn:
            parser.error('Podany plik konfiguracji nie zawiera DB_URL.')

    import psycopg
    from alembic.util.exc import CommandError
    from sqlalchemy.exc import DBAPIError
    from app.config import set_schema
    from app.db.dao_conn import get_conn
    from app.db.schema import schema_is_current, upgrade_database
    from app.db.typed_values_schema import VERSION, invalid_examples, pending_columns

    if configured_dsn:
        os.environ['DB_URL'] = configured_dsn
    set_schema(args.schema)
    try:
        with get_conn() as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            database, schema = conn.execute('SELECT current_database(), current_schema()').fetchone()
            print(f'Baza {database}, schemat {schema}, migracja {VERSION}.')
            if schema != args.schema or not conn.execute("SELECT to_regclass('app_settings') IS NOT NULL").fetchone()[0]:
                raise ValueError('Nie znaleziono schematu Biuro w wybranej bazie.')
            pending = pending_columns(conn)
            for table, columns in pending.items():
                for column, target in columns.items():
                    print(f'  {table}.{column} → {target}')
            problems = invalid_examples(conn, pending)
        if problems:
            print('Konwersję wstrzymano. Przykładowe rekordy wymagające sprawdzenia:')
            for table, row_id, fields in problems:
                print(f'  {table}, id {row_id}, pola {", ".join(fields)}')
            return 2
        if not args.apply:
            print('Dane przeszły sprawdzenie.' if pending else 'Kolumny mają już docelowe typy.')
            return 0
        upgrade_database()
        if not schema_is_current():
            raise RuntimeError('Migracja nie osiągnęła docelowej wersji schematu.')
        print('Baza ma aktualny schemat.')
        return 0
    except (DBAPIError, psycopg.Error) as error:
        original = getattr(error, 'orig', error)
        if getattr(original, 'sqlstate', None) == '55P03':
            message = 'Tabele są zajęte. Zatrzymaj worker i usługę Biuro przed ponowieniem migracji.'
        else:
            message = getattr(getattr(original, 'diag', None), 'message_primary', None) or str(original)
        print(f'Konwersję przerwano. {message}', file=sys.stderr)
        return 1
    except (ValueError, RuntimeError, CommandError) as error:
        print(f'Konwersję przerwano. {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
