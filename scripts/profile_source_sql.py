"""Profile shipped Enova and Płatnik reads on a SQL Server copy."""
import argparse
from datetime import date
from math import ceil
import os
from pathlib import Path
import re
from statistics import median
from time import perf_counter
from xml.etree import ElementTree

from app.integrations.platnik.declarations import source_query
from app.integrations.platnik.insurance import scope_xml
from app.utils.nip import normalize_nip

QUERIES = Path(__file__).resolve().parents[1] / 'docs/enova/queries'
PLAN_COLUMN = 'Microsoft SQL Server 2005 XML Showplan'


SERVER_TIMING = re.compile(
    r'SQL Server (parse and compile time|execution times):'
    r'(?:(?!SQL Server (?:parse and compile time|execution times):).)*?'
    r'elapsed time\s*=\s*(\d+)\s*ms',
    re.IGNORECASE | re.DOTALL,
)
SERVER_TIMING_LABELS = {
    'parse and compile time': 'SQL Server compile',
    'execution times': 'SQL Server execution',
}


def server_timings(messages):
    """Sum SQL Server's reported elapsed times, including explicit zeroes."""
    timings = {}
    for kind, milliseconds in SERVER_TIMING.findall('\n'.join(messages)):
        label = SERVER_TIMING_LABELS[kind.lower()]
        timings[label] = timings.get(label, 0) + int(milliseconds)
    return {label: milliseconds / 1000 for label, milliseconds in timings.items()}


def print_plan_summary(plan_xml):
    """Show index and read hotspots without printing bound values or SQL text."""
    root = ElementTree.fromstring(plan_xml)
    namespace = {'p': 'http://schemas.microsoft.com/sqlserver/2004/07/showplan'}
    operators = []
    for node in root.findall('.//p:RelOp', namespace):
        access = node.find('./*/p:Object', namespace)
        counters = node.findall('./p:RunTimeInformation/p:RunTimeCountersPerThread', namespace)
        if access is None or not counters:
            continue
        def total(attribute):
            return sum(int(thread.get(attribute, '0')) for thread in counters)
        table = '.'.join(access.get(key) for key in ('Schema', 'Table', 'Index') if access.get(key))
        operators.append((total('ActualLogicalReads'), total('ActualRowsRead'),
                          total('ActualRows'), total('ActualExecutions'), node.get('PhysicalOp', ''), table))
    if operators:
        print('Actual plan — busiest table/index operators:')
        for reads, rows_read, rows, calls, operation, table in sorted(operators, reverse=True)[:10]:
            print(f'  {operation} {table}: logical reads={reads:,}, rows read={rows_read:,}, '
                  f'rows returned={rows:,}, executions={calls:,}')
    indexes = {}
    for group in root.findall('.//p:MissingIndexGroup', namespace):
        impact = float(group.get('Impact', 0))
        for index in group.findall('p:MissingIndex', namespace):
            table = '.'.join(index.get(key) for key in ('Schema', 'Table') if index.get(key))
            columns = tuple((column_group.get('Usage'),
                             ', '.join(column.get('Name', '') for column in column_group.findall('p:Column', namespace)))
                            for column_group in index.findall('p:ColumnGroup', namespace))
            indexes[(table, columns)] = max(impact, indexes.get((table, columns), 0))
    if indexes:
        print('SQL Server missing-index estimates:')
        for (table, columns), impact in sorted(indexes.items(), key=lambda item: item[1], reverse=True):
            keys = '; '.join(f'{usage} {names}' for usage, names in columns)
            print(f'  {table}: estimated impact={impact:.1f}%; {keys}')


def profile(cursor, query, parameters, plan_path, *, verbose=True):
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
    elapsed = perf_counter() - started
    timings = {'': elapsed, **server_timings(statistics)}
    if not verbose:
        return timings
    print(f'Rows: {rows}, elapsed: {elapsed:.3f} s')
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
        print_plan_summary(plans[0])
    return timings


def connection_string(enova, nips, pyodbc, *, config=None):
    explicit = os.getenv('BIURO_SQLSERVER_PROFILE_DSN')
    if explicit:
        return explicit

    from app.integrations.enova.document_counts import sql_connection_string, sql_credentials, sources_by_nip
    from app.integrations.enova.odbc_support import resolve_driver

    if enova:
        from app.integrations.enova.connection_settings import load_connection

        if config is None:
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


def stage_timings(label, timings):
    return {f'{label} [{kind}]' if kind else label: elapsed for kind, elapsed in timings.items()}


def profile_workflow(cursor, args, query, parameters, enova, *, verbose=True):
    """Measure bundled source reads without invoking the writing import."""
    stages = {}

    def measure(label, sql, values):
        if verbose:
            print(f'\n{label}')
        timings = profile(cursor, sql, values, None, verbose=verbose)
        stages.update(stage_timings(label.split(' [', 1)[0], timings))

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
            measure(f'Enova {name} [{dates[0]}, {dates[1]})',
                    (QUERIES / name).read_text(encoding='utf-8-sig'), dates)
        started = perf_counter()
        names = _document_type_names(cursor)
        elapsed = perf_counter() - started
        stages['Enova document-type catalogue'] = elapsed
        if verbose:
            print(f'\nEnova document-type catalogue: {len(names)} symbols, elapsed: {elapsed:.3f} s')
        return stages

    from app.integrations.platnik.insurance import OWNER_CANDIDATES, QUERY, registry_available
    from app.integrations.platnik.links import PAYER_CANDIDATES

    scope = parameters[-1]
    measure('Płatnik payer catalogue', PAYER_CANDIDATES, [scope])
    monthly = args.query == 'platnik-monthly'
    has_registry = monthly and registry_available(cursor)
    if has_registry:
        measure('Płatnik owner candidates', OWNER_CANDIDATES, [scope])
    measure(f'{args.query} declarations', query, parameters)
    if has_registry:
        measure('Płatnik insurance periods', QUERY, [scope])
    elif monthly:
        print('Płatnik insurance registry unavailable in this database.')
    return stages


def company_profiles(args, enova):
    from app.db.dao_conn import get_conn

    if not enova:
        from app.integrations.platnik.declarations import payer_mapping

        with get_conn() as conn:
            companies = conn.execute('SELECT id,nip,forma_dzialalnosci FROM firmy').fetchall()
        mapping = payer_mapping(companies)
        if not mapping:
            raise ValueError('No valid Płatnik payer NIPs found in Biuro.')
        print(f'Płatnik shared batch: {len(mapping)} payer NIPs, {len(set(mapping.values()))} companies.')
        return None, [('Płatnik batch', argparse.Namespace(**{**vars(args), 'nip': sorted(mapping)}))], 0

    from app.integrations.enova.connection_settings import load_connection
    from app.integrations.enova.document_counts import find_company, resolve_source

    config = load_connection()
    profiles = []
    skipped = 0
    with get_conn() as conn:
        for index, source in enumerate(config['sources'], 1):
            try:
                nip = normalize_nip(source['nip'])
                if args.query == 'enova-counts':
                    source = resolve_source(source, find_company(conn, nip))
                options = {**vars(args), 'nip': [nip],
                           'ledger': source.get('accounting_type'), 'vat': source.get('vat_czynny')}
                profiles.append((f'Enova mapping #{index}', argparse.Namespace(**options)))
            except ValueError:
                skipped += 1
                print(f'Enova mapping #{index}: skipped due to missing or invalid company settings.')
    if not profiles:
        raise ValueError('No valid Enova company mappings found in Biuro.')
    return config, profiles, skipped


def print_summary(timings):
    for stage, samples in timings.items():
        ordered = sorted(samples)
        p95 = ordered[ceil(.95 * len(ordered)) - 1]
        print(f'{stage}: n={len(samples)}, median={median(samples):.3f} s, p95={p95:.3f} s, '
              f'max={ordered[-1]:.3f} s, sum={sum(samples):.3f} s')


def profile_all(args, enova, pyodbc):
    config, profiles, skipped = company_profiles(args, enova)
    failures = 0
    batch_timings = {}
    for attempt in range(1, args.repeat + 1):
        print(f'\nPass {attempt}/{args.repeat}')
        timings = {}
        for label, options in profiles:
            started = perf_counter()
            try:
                dsn = connection_string(enova, options.nip, pyodbc, config=config)
                stages = run_profile(options, enova, pyodbc, dsn, verbose=False)
            except (ValueError, RuntimeError, pyodbc.Error) as error:
                failures += 1
                print(f'{label}: failed ({type(error).__name__})', flush=True)
                continue
            elapsed = perf_counter() - started
            print(f'{label}: {elapsed:.3f} s', flush=True)
            for stage, seconds in {**stages, 'Total including setup and connection': elapsed}.items():
                timings.setdefault(stage, []).append(seconds)
                if not enova:
                    batch_timings.setdefault(stage, []).append(seconds)
        print(f'Successful: {len(timings.get("Total including setup and connection", []))}/{len(profiles)}; skipped: {skipped}')
        if enova:
            print_summary(timings)
    if not enova and batch_timings:
        print(f'\nPłatnik shared batch summary across {args.repeat} passes')
        print_summary(batch_timings)
    return int(bool(failures or skipped))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('query', choices=('enova-counts', 'enova-declarations', 'platnik-monthly', 'platnik-annual'))
    parser.add_argument('start', type=date.fromisoformat)
    parser.add_argument('end', type=date.fromisoformat, help='Exclusive end date')
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--nip', action='append', type=normalize_nip)
    scope.add_argument('--all-companies', action='store_true', help='Use company mappings from Biuro.')
    parser.add_argument('--repeat', type=int, default=1, help='Number of passes with --all-companies.')
    parser.add_argument('--ledger', choices=('KPIR', 'KH', 'RYCZALT'))
    parser.add_argument('--vat', action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument('--plan', type=Path, help='New .sqlplan file. It may contain parameter values.')
    parser.add_argument('--workflow', action='store_true', help='Profile the bundled source reads for the selected import.')
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error('End must be after start.')
    enova = args.query.startswith('enova-')
    if args.repeat < 1 or (args.repeat != 1 and not args.all_companies):
        parser.error('--repeat requires --all-companies and a positive number of passes.')
    if args.all_companies and (args.ledger or args.vat is not None or args.plan):
        parser.error('--all-companies uses saved ledger and VAT settings and cannot be combined with --plan.')
    if enova and not args.all_companies and len(args.nip) != 1:
        parser.error('Enova queries require one company NIP.')
    if args.query == 'enova-counts' and args.ledger is None and not args.all_companies:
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
        if args.all_companies:
            if os.getenv('BIURO_SQLSERVER_PROFILE_DSN'):
                parser.error('Unset BIURO_SQLSERVER_PROFILE_DSN to use saved company mappings.')
            return profile_all(args, enova, pyodbc)
        dsn = connection_string(enova, args.nip, pyodbc)
    except (ValueError, RuntimeError) as error:
        parser.error(str(error))

    run_profile(args, enova, pyodbc, dsn)


def run_profile(args, enova, pyodbc, dsn, *, verbose=True):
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
            return profile_workflow(cursor, args, query, parameters, enova, verbose=verbose)
        return stage_timings(args.query, profile(cursor, query, parameters, args.plan, verbose=verbose))
    finally:
        connection.close()


if __name__ == '__main__':
    raise SystemExit(main())
