"""Convert document and backup dates and invoice positions without rounding."""

VERSION = '20261210_02'

DATE_COLUMNS = {
    'dokumenty': {'data_wyst': 'date'},
    'firmy': {'data_ostatniej_kopii': 'date', 'zapis_ostatniej_kopii': 'timestamp without time zone'},
}
POSITION_NUMBERS = ('ilosc', 'cena_netto', 'cena_brutto', 'wartosc_netto', 'wartosc_brutto')
TABLES = {
    **DATE_COLUMNS,
    'faktury_pozycje': dict.fromkeys(POSITION_NUMBERS, 'numeric'),
}


def pending_columns(conn):
    pending = {}
    for table, expected in TABLES.items():
        actual = dict(conn.execute("""
            SELECT attname, format_type(atttypid, atttypmod)
            FROM pg_attribute
            WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped
        """, (table,)).fetchall())
        for column, target in expected.items():
            source = 'double precision' if target == 'numeric' else 'text'
            if actual.get(column) == source:
                pending.setdefault(table, {})[column] = target
            elif actual.get(column) != target:
                raise ValueError(f'Nieoczekiwany typ pola {table}.{column}: {actual.get(column, "brak kolumny")}.')
    return pending


def _trimmed(column):
    return f"btrim({column}, E' \\t\\n\\r')"


def _numeric(column):
    # float8 -> numeric directly rounds to 15 significant digits in PostgreSQL.
    return f'{column}::text::numeric'


def _bad_value(column, target):
    if target == 'numeric':
        return (f"(CASE WHEN {column} IS NULL THEN false "
                f"WHEN {column}::text IN ('NaN', 'Infinity', '-Infinity') THEN true "
                f"ELSE {_numeric(column)}::double precision IS DISTINCT FROM {column} END)")
    value = _trimmed(column)
    day = f'substring({value}, 9, 2)::integer'
    month = f'substring({value}, 6, 2)::integer'
    year = f'left({value}, 4)::integer'
    date_shape = r'[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])'
    time_shape = '' if target == 'date' else r'[ T]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]{1,6})?)?'
    return (
        f"(CASE WHEN {column} IS NULL OR {value} = '' THEN false "
        f"WHEN {value} ~ '^{date_shape}{time_shape}$' AND left({value}, 4) <> '0000' "
        f"THEN {day} > extract(day FROM make_date({year}, {month}, 1) + interval '1 month - 1 day') "
        "ELSE true END)"
    )


def invalid_examples(conn, pending):
    """Return bounded examples of blocked rows, with IDs and column names only."""
    conn.execute('SET LOCAL extra_float_digits = 3')
    examples = []
    for table, columns in pending.items():
        checks = {column: _bad_value(column, target) for column, target in columns.items()}
        flags = ', '.join(f"CASE WHEN {expr} THEN '{column}' END" for column, expr in checks.items())
        rows = conn.execute(f"""
            SELECT id, array_remove(ARRAY[{flags}], NULL)
            FROM {table}
            WHERE {' OR '.join(checks.values())}
            ORDER BY id
            LIMIT 10
        """).fetchall()
        examples.extend((table, row_id, fields) for row_id, fields in rows)
    return examples


def apply(conn):
    pending = pending_columns(conn)
    if pending:
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute(f"LOCK TABLE {', '.join(pending)} IN ACCESS EXCLUSIVE MODE")
        # Verify the same records we will convert while concurrent writes are excluded.
        if examples := invalid_examples(conn, pending):
            details = '\n'.join(f'{table} id={row_id} ({", ".join(fields)})' for table, row_id, fields in examples)
            raise ValueError(f'Konwersję wstrzymano. Sprawdź wartości w podanych rekordach.\n{details}')
        for table, columns in pending.items():
            alterations = []
            for column, target in columns.items():
                expression = _numeric(column) if target == 'numeric' else f"NULLIF({_trimmed(column)}, '')::{target}"
                alterations.append(f'ALTER COLUMN {column} TYPE {target} USING {expression}')
            conn.execute(f"ALTER TABLE {table} {', '.join(alterations)}")
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
