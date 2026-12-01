"""Profile shipped Enova and Płatnik reads on a SQL Server copy."""
import argparse
from datetime import date
import os
from pathlib import Path
from time import perf_counter

from app.integrations.platnik.declarations import source_query
from app.integrations.platnik.insurance import scope_xml
from app.utils.nip import normalize_nip

QUERIES = Path(__file__).resolve().parents[1] / 'docs/enova/queries'
PLAN_COLUMN = 'Microsoft SQL Server 2005 XML Showplan'


def profile(cursor, query, parameters, plan_path):
    cursor.execute('SET STATISTICS IO ON; SET STATISTICS TIME ON;')
    if plan_path:
        cursor.execute('SET STATISTICS XML ON;')
    started = perf_counter()
    cursor.execute(query, *parameters)
    rows = 0
    plans = []
    statistics = []
    def collect_messages():
        statistics.extend(message for _, message in cursor.messages)
        del cursor.messages[:]

    while True:
        collect_messages()
        if cursor.description:
            is_plan = cursor.description[0][0] == PLAN_COLUMN
            while True:
                batch = cursor.fetchmany(1000)
                collect_messages()
                if not batch:
                    break
                if is_plan:
                    plans.extend(row[0] for row in batch)
                else:
                    rows += len(batch)
        if not cursor.nextset():
            collect_messages()
            break
    print(f'Rows: {rows}, elapsed: {perf_counter() - started:.3f} s')
    diagnostics = [
        message for message in statistics
        if any(marker in message.lower() for marker in
               ('(3615)', '(3612)', '(3613)', 'logical reads', 'cpu time', 'elapsed time'))
    ]
    for message in diagnostics:
        print(message)
    if not diagnostics:
        print('The ODBC driver returned no SQL Server IO/time messages. Use --plan for per-operator metrics.')
    if plan_path:
        if len(plans) != 1:
            raise RuntimeError(f'Expected one execution plan, received {len(plans)}.')
        with plan_path.open('x', encoding='utf-8') as output:
            output.write(plans[0])


def connection_string(enova, nips, pyodbc):
    explicit = os.getenv('BIURO_SQLSERVER_PROFILE_DSN')
    if explicit:
        return explicit

    from app.integrations.enova.document_counts import sql_connection_string, sql_credentials, sources_by_nip
    from app.integrations.enova.odbc_support import resolve_driver

    if enova:
        from app.integrations.enova.connection_settings import load_connection

        config = load_connection()
        sources = sources_by_nip(config['sources']).get(nips[0], [])
        if len(sources) != 1:
            raise ValueError('This NIP requires exactly one saved Enova database mapping. Configure it in Biuro or set BIURO_SQLSERVER_PROFILE_DSN.')
        database = sources[0]['database']
    else:
        from app.integrations.platnik.holidays import load

        config = load()
        database = config.get('database')
    if not config.get('server') or not database:
        raise ValueError('SQL Server and database must be configured in Biuro or BIURO_SQLSERVER_PROFILE_DSN.')

    if config.get('password_enc'):
        from app.integrations.enova.connection_settings import credentials

        user, password = credentials(config)
    else:
        user, password = sql_credentials()
    config = {**config, 'driver': resolve_driver(config, pyodbc)}
    return sql_connection_string(config, database, user, password)


def profile_workflow(cursor, args, query, parameters, enova):
    """Measure bundled source reads without invoking the writing import."""
    if enova:
        from app.integrations.enova.document_counts import _document_type_names
        from app.integrations.enova.hr_events import event_months
        from app.utils.months import month_bounds

        inputs = [
            ('monthly-documents.sql', parameters),
            ('declarations.sql', parameters),
            ('payroll.sql', parameters),
            ('jpk.sql', parameters),
        ]
        hr_end = date.fromisoformat(month_bounds(event_months(args.start)[-1])[1])
        inputs.append(('hr_events.sql', [args.start, hr_end]))
        for name, dates in inputs:
            print(f'\nEnova {name} [{dates[0]}, {dates[1]})')
            profile(cursor, (QUERIES / name).read_text(encoding='utf-8-sig'), dates, None)
        started = perf_counter()
        names = _document_type_names(cursor)
        print(f'\nEnova document-type catalogue: {len(names)} symbols, elapsed: {perf_counter() - started:.3f} s')
        return

    from app.integrations.platnik.insurance import OWNER_CANDIDATES, QUERY, registry_available
    from app.integrations.platnik.links import PAYER_CANDIDATES

    scope = parameters[-1]
    print('Płatnik payer catalogue')
    profile(cursor, PAYER_CANDIDATES, [scope], None)
    monthly = args.query == 'platnik-monthly'
    has_registry = monthly and registry_available(cursor)
    if has_registry:
        print('\nPłatnik owner candidates')
        profile(cursor, OWNER_CANDIDATES, [scope], None)
    print(f'\n{args.query} declarations')
    profile(cursor, query, parameters, None)
    if has_registry:
        print('\nPłatnik insurance periods')
        profile(cursor, QUERY, [scope], None)
    elif monthly:
        print('Płatnik insurance registry unavailable in this database.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('query', choices=('enova-counts', 'enova-declarations', 'platnik-monthly', 'platnik-annual'))
    parser.add_argument('start', type=date.fromisoformat)
    parser.add_argument('end', type=date.fromisoformat, help='Exclusive end date')
    parser.add_argument('--nip', action='append', type=normalize_nip, required=True)
    parser.add_argument('--ledger', choices=('KPIR', 'KH', 'RYCZALT'))
    parser.add_argument('--vat', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--plan', type=Path, help='New .sqlplan file. It may contain parameter values.')
    parser.add_argument('--workflow', action='store_true', help='Profile the bundled source reads for the selected import.')
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error('End must be after start.')
    enova = args.query.startswith('enova-')
    if enova and len(args.nip) != 1:
        parser.error('Enova queries require one company NIP.')
    if args.query == 'enova-counts' and args.ledger is None:
        parser.error('Enova counts require --ledger.')
    if args.workflow and args.plan:
        parser.error('--plan profiles a single query. Run without --workflow to save its plan.')
    if args.workflow and args.query == 'enova-declarations':
        parser.error('Use enova-counts with --ledger and --workflow for the Enova source reads.')
    if args.plan and args.plan.exists():
        parser.error('Choose a new plan file.')
    from app.integrations.enova.odbc_support import load_odbc
    from app.utils.env_config import load_environment

    load_environment()
    try:
        pyodbc = load_odbc()
        dsn = connection_string(enova, args.nip, pyodbc)
    except (ValueError, RuntimeError) as error:
        parser.error(str(error))

    connection = pyodbc.connect(dsn, timeout=15, autocommit=True, attrs_before={101: 1})
    try:
        connection.timeout = 120
        cursor = connection.cursor()
        parameters = [args.start, args.end]
        if enova:
            from app.integrations.enova.document_counts import _bind_company_identity

            _bind_company_identity(cursor, {'nip': args.nip[0], 'database': 'profiling connection'})
            query_file = 'declarations.sql'
            if args.query == 'enova-counts':
                query_file = 'monthly-documents.sql'
                cursor.execute("EXEC sys.sp_set_session_context @key=N'biuro_accounting_type', @value=?", args.ledger)
                cursor.execute("EXEC sys.sp_set_session_context @key=N'biuro_vat_czynny', @value=?", args.vat)
            query = (QUERIES / query_file).read_text(encoding='utf-8-sig')
        else:
            query = source_query(cursor, {}, annual=args.query == 'platnik-annual', scoped=True)
            parameters.append(scope_xml(sorted(set(args.nip))))
        if args.workflow:
            profile_workflow(cursor, args, query, parameters, enova)
        else:
            profile(cursor, query, parameters, args.plan)
    finally:
        connection.close()


if __name__ == '__main__':
    main()
