"""Standalone receiving task for KEDU files staged for import in Płatnik."""
import argparse
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import logging
from logging.handlers import RotatingFileHandler
from os import scandir
from pathlib import Path
import re
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4
from xml.etree import ElementTree as ET


SCHEMAS = {'5.6': 'http://www.zus.pl/2024/KEDU_5_6', '5.7': 'http://www.zus.pl/2026/KEDU_5_7'}
REPORTS = ('ZUSDRA', 'ZUSRCA', 'ZUSRSA', 'ZUSRPA')
MAX_BYTES = 16 * 1024 * 1024
NIP_PATTERN = re.compile(r'[0-9]{10}')
BATCH_FILENAME = re.compile(r'(?P<payer>[0-9]{10})-(?P<period>[0-9]{4}-[0-9]{2})-(?P<declaration>[0-9]{2})\.xml')
MONTHLY_FOLDER = '1.DO PŁATNIKA'


@dataclass(frozen=True)
class Batch:
    payer: str
    period: str
    declaration: str
    digest: str

    @property
    def filename(self):
        return f'{self.payer}-{self.period}-{self.declaration}.xml'


def load_xml(path):
    with path.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('Plik KEDU przekracza 16 MB.')
    return data


def inspect_batch(data, version):
    try:
        text = data.decode('utf-8-sig')
    except UnicodeError:
        raise ValueError('Plik KEDU nie ma kodowania UTF-8.') from None
    if re.search(r'<!DOCTYPE|<!ENTITY', text, flags=re.IGNORECASE):
        raise ValueError('Plik KEDU zawiera deklaracje DTD lub encji.')
    ns = SCHEMAS[version]
    root = ET.fromstring(text)
    if root.tag != f'{{{ns}}}KEDU' or root.get('wersja_schematu') != '1':
        raise ValueError(f'Plik nie jest plikiem KEDU w wybranej wersji {version}.')

    def single_field(element, path):
        values = element.findall(path, {'': ns})
        if len(values) != 1 or len(values[0]) or not values[0].text:
            raise ValueError('Brak jednoznacznego pola płatnika lub okresu w dokumencie KEDU.')
        return values[0].text.strip()

    dra = 0
    documents = []
    identities = set()
    document_ids = set()
    for element in root:
        if element.tag == f'{{{ns}}}naglowek.KEDU':
            continue
        form = next((name for name in REPORTS if element.tag == f'{{{ns}}}{name}'), None)
        if not form:
            raise ValueError('Wykryto dokument inny niż DRA, RCA, RSA lub RPA w zestawie.')
        document_id = element.get('id_dokumentu')
        if not document_id or document_id in document_ids:
            raise ValueError('Brak unikatowych identyfikatorów dokumentów KEDU.')
        document_ids.add(document_id)
        dra += int(form == 'ZUSDRA')
        payer = single_field(element, 'II/p1')
        identity_path = 'I/p2' if form == 'ZUSDRA' else 'I/p1'
        serial = single_field(element, f'{identity_path}/p1')
        month_year = single_field(element, f'{identity_path}/p2')
        if not (NIP_PATTERN.fullmatch(payer) and re.fullmatch(r'[0-9]{2}', serial)
                and re.fullmatch(r'[0-9]{6}', month_year)):
            raise ValueError('Nieprawidłowy NIP, numer deklaracji lub miesiąc w pliku KEDU.')
        period = date(int(month_year[2:]), int(month_year[:2]), 1).isoformat()[:7]
        identities.add((payer, period, serial))
        documents.append(ET.canonicalize(ET.tostring(element, encoding='unicode')))
    if dra != 1 or len(identities) != 1:
        raise ValueError('Zestaw musi zawierać jedną DRA i zgodny NIP, miesiąc oraz numer wszystkich raportów.')
    payer, period, serial = identities.pop()
    digest = sha256('\n'.join(documents).encode('utf-8')).hexdigest()
    return Batch(payer, period, serial, digest)


def atomic_write(destination, content):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, prefix='.incoming-', delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
        except Exception:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _published_files(directory):
    try:
        # glob suppresses directory enumeration errors on current Python.
        return sorted(path for path in directory.iterdir() if path.suffix.casefold() == '.xml')
    except FileNotFoundError:
        # Enova creates the directory on its first export.
        return []


def _directories(directory):
    try:
        entries = scandir(directory)
    except FileNotFoundError:
        return []
    with entries:
        return sorted(Path(entry.path) for entry in entries if entry.is_dir())


def _monthly_root(share):
    # A UNC share itself has a drive name but no final Path.name.
    name = share.name or share.drive.rsplit('\\', 1)[-1]
    return share if name.casefold() == MONTHLY_FOLDER.casefold() else share / MONTHLY_FOLDER


def _source_directories(share, companies):
    for folder in _directories(share / 'outbox'):
        if folder.name in companies:
            yield folder, share / 'zaimportowane' / folder.name, folder.name, None

    for year in _directories(_monthly_root(share)):
        if not re.fullmatch(r'[0-9]{4}', year.name):
            continue
        for month in _directories(year):
            if re.fullmatch(rf'{year.name}\.(0[1-9]|1[0-2])', month.name):
                yield month, month / 'wprowadzone', None, month.name.replace('.', '-')


def _archive_source(source, target, batch, version):
    if inspect_batch(load_xml(source), version) != batch:
        raise ValueError('Plik KEDU zmienił się przed przeniesieniem do archiwum SMB.')
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if inspect_batch(load_xml(target), version) != batch:
            raise ValueError('Archiwum SMB zawiera inny zestaw o tej samej nazwie.')
        source.unlink()
    else:
        source.rename(target)


def _confirmed_history(directory, destinations, documents):
    try:
        entries = scandir(directory)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            if entry.name in documents or not (identity := BATCH_FILENAME.fullmatch(entry.name)):
                continue
            fields = identity.groupdict()
            matches = destinations.get(fields['payer'], ())
            if len(matches) == 1 and entry.is_file():
                (owner, symbol), = matches
                yield {'file': entry.name, 'owner': owner, 'symbol': symbol, **fields, 'state': 'potwierdzony'}


def scan(share, local, version):
    mapping = share / 'routes.json'
    snapshot = mapping.read_bytes()
    routes = json.loads(snapshot.decode('utf-8-sig'))
    if routes.get('version') != 1 or not isinstance(routes.get('companies'), dict):
        raise ValueError('Nieznana wersja mapowania KEDU.')
    companies = routes['companies']
    destinations = defaultdict(list)
    for owner, route in companies.items():
        if not NIP_PATTERN.fullmatch(owner):
            raise ValueError('Nieprawidłowy NIP bazy enova w mapowaniu.')
        symbols = route['symbols']
        if set(route['payers']) != set(symbols):
            raise ValueError('Mapowanie KEDU nie zawiera symboli wszystkich płatników.')
        for payer, symbol in symbols.items():
            destinations[payer].append((owner, symbol))

    manifest = []
    documents = defaultdict(list)
    inspected = {}

    def inspect(data):
        # Share validation only for identical bytes within this scan.
        digest = sha256(data).digest()
        if digest not in inspected:
            inspected[digest] = inspect_batch(data, version)
        return inspected[digest]

    for directory, archive, scoped_owner, period in _source_directories(share, companies):
        for path in _published_files(directory):
            try:
                batch = inspect(load_xml(path))
                if period is not None and batch.period != period:
                    raise ValueError('Miesiąc rozliczenia KEDU różni się od miesiąca katalogu SMB.')
                matches = destinations.get(batch.payer, ())
                if scoped_owner is not None:
                    matches = [match for match in matches if match[0] == scoped_owner]
                if len(matches) != 1:
                    raise ValueError('Brak jednoznacznego przypisania NIP-u płatnika do bazy enova.')
                (owner, symbol), = matches
            except (ValueError, ET.ParseError) as exc:
                manifest.append({'source': path.name, 'state': 'do_sprawdzenia',
                                 'reason': str(exc) if isinstance(exc, ValueError) else type(exc).__name__})
                continue
            documents[batch.filename].append((owner, path, batch, symbol, archive / path.name))

    if mapping.read_bytes() != snapshot:
        raise ValueError('Mapowanie KEDU zmieniło się podczas odczytu. Ponów sprawdzenie.')
    ready = local / 'do_importu'
    for filename, candidates in sorted(documents.items()):
        company, source, batch, symbol, _ = candidates[0]
        variants = {(owner, entry.digest) for owner, _, entry, _, _ in candidates}
        staged = ready / filename
        archived = local / 'potwierdzone' / filename
        row = {'file': filename, 'owner': company, 'payer': batch.payer, 'symbol': symbol,
               'period': batch.period, 'declaration': batch.declaration}
        if len(variants) > 1:
            row.update(state='do_sprawdzenia', reason='Kilka różnych wersji dokumentu o tym samym identyfikatorze.')
        elif archived.is_file():
            row['state'] = 'potwierdzony' if inspect(load_xml(archived)) == batch else 'do_sprawdzenia'
            if row['state'] == 'do_sprawdzenia':
                row['reason'] = 'Potwierdzono wcześniej dokument o tym samym identyfikatorze i innej zawartości.'
        elif staged.is_file():
            if inspect(load_xml(staged)) == batch:
                row['state'] = 'gotowy'
            else:
                row.update(state='do_sprawdzenia', reason='Lokalny plik oczekujący ma inną zawartość.')
        else:
            content = load_xml(source)
            if inspect(content) != batch:
                raise ValueError('Plik KEDU zmienił się w czasie odczytu. Ponów sprawdzenie.')
            atomic_write(staged, content)
            row['state'] = 'gotowy'
        manifest.append(row)

    for row in manifest:
        if row['state'] != 'potwierdzony':
            continue
        for _, source, batch, _, destination in documents[row['file']]:
            try:
                _archive_source(source, destination, batch, version)
            except (OSError, ValueError, ET.ParseError) as error:
                row['oczekuje_na_archiwum_smb'] = True
                row['blad_archiwum_smb'] = str(error) if isinstance(error, ValueError) else type(error).__name__
    manifest.extend(_confirmed_history(local / 'potwierdzone', destinations, documents))
    manifest.sort(key=lambda row: row.get('file', ''))
    valid_files = {row['file'] for row in manifest if row['state'] == 'gotowy'}
    for path in ready.glob('*.xml'):
        if path.name not in valid_files:
            review = local / 'do_sprawdzenia'
            review.mkdir(parents=True, exist_ok=True)
            path.rename(review / f'{path.stem}-{uuid4().hex}.xml')
    status_path = local / 'stan.json'
    status_content = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')
    try:
        if status_path.read_bytes() == status_content:
            return manifest
    except OSError:
        # First scan or an inaccessible old status file. Try the normal atomic write.
        pass
    atomic_write(status_path, status_content)
    return manifest


def confirm_import(share, local, version, filename):
    record = next((row for row in scan(share, local, version) if row.get('file') == filename), None)
    if record and record['state'] == 'potwierdzony':
        return record
    if not record or record['state'] != 'gotowy':
        raise ValueError('Plik nie jest gotowy do potwierdzenia.')
    confirmed = local / 'potwierdzone'
    confirmed.mkdir(parents=True, exist_ok=True)
    source = local / 'do_importu' / filename
    target = confirmed / filename
    if target.exists():
        raise ValueError('Import tego zestawu został już potwierdzony.')
    source.rename(target)
    rows = scan(share, local, version)
    return next((row for row in rows if row.get('file') == filename and row['state'] == 'potwierdzony'),
                {'oczekuje_na_archiwum_smb': True})


def main(argv=None):
    parser = argparse.ArgumentParser(description='Weryfikacja skrzynki KEDU dla Płatnika.')
    parser.add_argument('--share', type=Path, required=True)
    parser.add_argument('--local', type=Path, required=True)
    parser.add_argument('--schema', choices=SCHEMAS, required=True)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument('--confirm-import', metavar='PLIK', help='Potwierdź udany import wykonany w Płatniku')
    operation.add_argument('--select-file', metavar='PLIK', help='Wybierz gotowy plik w otwartym kroku 3 kreatora Płatnika')
    args = parser.parse_args(argv)
    if args.share.absolute() == args.local.absolute() or (
        args.share.is_dir() and args.share.resolve() == args.local.resolve()
    ):
        parser.error('Wskaż osobny katalog lokalny dla skrzynki KEDU.')
    logs = args.local / 'logi'
    logs.mkdir(parents=True, exist_ok=True)
    logger = logging.Logger('Biuro KEDU Płatnik')
    handler = RotatingFileHandler(logs / 'skrzynka.log', maxBytes=256 * 1024, backupCount=2, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    logger.addHandler(handler)
    try:
        if not args.share.is_dir():
            logger.error('Udział KEDU jest niedostępny. Sprawdź połączenie SMB i konto zadania.')
            parser.error('Wskaż dostępny udział KEDU.')
        _run_inbox(args, parser, logger)
    except Exception as error:
        # Paths, document fields and credentials can occur in exception messages.
        logger.error('Nie udało się przetworzyć skrzynki (%s).', type(error).__name__)
        raise
    finally:
        handler.close()


def _run_inbox(args, parser, logger):
    # Share a cross-process lock with the confirmation command. A terminated task
    # releases it automatically, even on an unattended Windows account.
    with closing(sqlite3.connect(args.local / 'kedu-lock.sqlite', timeout=30)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        if args.confirm_import:
            row = confirm_import(args.share, args.local, args.schema, args.confirm_import)
            logger.info('Zapisano potwierdzenie importu.')
            if row.get('oczekuje_na_archiwum_smb'):
                message = 'Import potwierdzono lokalnie. Sprawdź dostęp do archiwum SMB. Skrzynka ponowi przeniesienie.'
                logger.warning(message)
                parser.exit(1, message + '\n')
            return
        rows = scan(args.share, args.local, args.schema)
        if args.select_file:
            row = next((row for row in rows if row['state'] == 'gotowy' and row['file'] == args.select_file), None)
            if row is None:
                logger.warning('Wskazany zestaw nie jest gotowy do importu.')
                parser.error('Wskaż nazwę gotowego pliku ze stanu skrzynki KEDU.')
            from app.integrations.platnik.gui_evidence import ERRORS, ReadError
            from app.integrations.platnik.gui_kedu import select_in_open_wizard

            try:
                select_in_open_wizard(args.local / 'do_importu' / row['file'], row['symbol'])
            except ReadError as error:
                logger.error('Nie wybrano zestawu w Płatniku (%s).', error.code)
                parser.exit(1, (error.detail or ERRORS[error.code]) + '\n')
            message = 'Wybór pliku został przyjęty. W Płatniku sprawdź zestaw i wybierz Dalej.'
        else:
            message = (f"Gotowe do importu: {sum(row['state'] == 'gotowy' for row in rows)}. "
                       f"Do sprawdzenia: {sum(row['state'] == 'do_sprawdzenia' for row in rows)}. "
                       f"Oczekujące na archiwum SMB: {sum(bool(row.get('oczekuje_na_archiwum_smb')) for row in rows)}.")
    logger.info(message)
    print(message)


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    main()
