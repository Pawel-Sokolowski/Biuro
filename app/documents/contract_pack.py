"""Fill the supplied office templates and produce a single printable PDF.

Word/LibreOffice perform pagination and PDF export; python-docx preserves the
templates rather than rebuilding their layout in HTML. No document is sent.
"""
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import base64
import binascii
from copy import deepcopy
import json
import locale
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from docx.image.exceptions import UnrecognizedImageError
from docx.shared import Inches, Pt
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from app.utils.parsing import normalize_identifier

TEMPLATES = Path(__file__).with_name('templates')
CONTRACT_FOOTER_KEY = 'faktury_stopka_umowy'
EMKA_NIP = '8522605060'
EMKA_CONTRACT_FOOTER = (
    'Biuro Rachunkowe EM-KA spółka z ograniczoną odpowiedzialnością',
    'Sąd Rejonowy Szczecin-Centrum w Szczecinie XIII Wydział Gospodarczy; '
    'KRS 0000482087; Kapitał zakładowy 15000zł',
    'Prezes Zarządu: Monika Sokołowska',
)
STATIC_PDFS = {}
DOCUMENTS = (
    ('00_framework', 'Umowa ramowa', True),
    ('01_terms', 'Ogólne warunki świadczenia usług', True),
    ('02_prices', 'Cennik', True),
    ('03_processing', 'Umowa powierzenia danych', True),
    ('04_checklist', 'Oświadczenia i lista kontrolna', True),
    ('05_pep', 'Oświadczenie PEP', True),
    ('06_ksef', 'Uzgodnienie obsługi KSeF', True),
    ('07_gdpr', 'Klauzula RODO', True),
    ('09_authorization', 'Upoważnienie do odbioru dokumentów', True),
    ('10_termination', 'Wypowiedzenie umowy', False),
    ('11_upl', 'UPL-1(6) — formularz do druku', False),
    ('12_pel', 'PEL — formularz do druku (3 strony)', False),
    ('13_pel_z', 'PEL-Z — załącznik z przedstawicielami', False),
)


def company_context(company, partners=(), contacts=()):
    from app.documents.power_of_attorney import split_street, principal_kind_for_company
    structured_street = split_street(company.get('ulica'))
    street = str(company.get('ulica') or '').strip()
    building = str(company.get('adres_budynek') or '').strip()
    apartment = str(company.get('adres_lokal') or '').strip()
    # Some legacy cards contain the building number inside the street field.
    if building and not street.endswith(building):
        street += ' ' + building
    if apartment:
        street += '/' + apartment
    locality = ' '.join(str(company.get(k) or '').strip() for k in ('kod_pocztowy', 'miasto')).strip()
    from app.companies.identities import is_civil
    partner_data = []
    for partner in partners[:4]:
        p = dict(partner)
        if is_civil(company) and not p.get('stanowisko'):
            p['stanowisko'] = 'Wspólnik'
        address = ' '.join(str(p.get(k) or '').strip() for k in ('ulica', 'nr_domu'))
        if p.get('nr_mieszkania'):
            address += '/' + str(p['nr_mieszkania'])
        p['adres_zamieszkania'] = ', '.join(v for v in (address.strip(),
            ' '.join(str(p.get(k) or '').strip() for k in ('kod_pocztowy', 'miejscowosc')).strip()) if v)
        partner_data.append(p)
    return {
        'name': company.get('nazwa') or '',
        'address': ', '.join(p for p in (street.strip(), locality) if p),
        'phone': company.get('nr_telefonu') or '', 'email': company.get('adres_email') or '',
        'nip': company.get('nip') or '', 'krs': company.get('krs') or '', 'pesel': company.get('pesel') or (partner_data[0].get('pesel') if len(partner_data) == 1 and principal_kind_for_company(company) == 'person' else '') or '',
        'document_limit': '' if company.get('limit_dokumentow') is None else str(company['limit_dokumentow']),
        'extra_document_price': '' if company.get('cena_ponad_limit') is None else str(company['cena_ponad_limit']),
        'tax_office': company.get('urzad_skarbowy') or '',
        'short_name': company.get('nazwa_skrocona') or '', 'regon': company.get('regon') or '',
        'principal_kind': principal_kind_for_company(company),
        'street': structured_street['street'] if not building or structured_street['building'] == building else company.get('ulica') or '',
        'building': building or structured_street['building'], 'apartment': apartment or structured_street['apartment'],
        'postcode': company.get('kod_pocztowy') or '', 'city': company.get('miasto') or '',
        'country': 'PL' if str(company.get('kraj') or 'PL').casefold() in ('pl', 'polska', 'poland') else company['kraj'],
        'region': company.get('wojewodztwo') or '', 'county': company.get('powiat') or '', 'municipality': company.get('gmina') or '',
        'civil_partnership': is_civil(company),
        'principal_birth_date': partner_data[0].get('data_urodzenia', '') if len(partner_data) == 1 and principal_kind_for_company(company) == 'person' else '',
        'principal_first_name': partner_data[0].get('imie_pierwsze', '') if len(partner_data) == 1 and principal_kind_for_company(company) == 'person' else '',
        'principal_surname': partner_data[0].get('nazwisko', '') if len(partner_data) == 1 and principal_kind_for_company(company) == 'person' else '',
        'representatives': [], 'partners': partner_data,
        'representative_candidates': [*partner_data, *[
            dict(imie_pierwsze=c.get('imie') or '', nazwisko=c.get('nazwisko') or '',
                 telefon=c.get('telefon') or '', stanowisko=c.get('rola') or '') for c in contacts]],
    }


@office_endpoint('app.documents.contract_pack.office_context')
def office_context():
    from app.db.dao_app_settings import get_setting
    from app.documents.power_of_attorney import office_email
    keys = {'office_name': 'nazwa', 'office_nip': 'nip', 'office_city': 'miasto', 'office_street': 'adres',
            'office_phone': 'telefon', 'office_representative': 'reprezentant',
            'office_data_contact': 'kontakt_rodo', 'office_legal_footer': 'stopka_prawna'}
    result = {name: str(get_setting('faktury_sprzedawca_' + key) or '') for name, key in keys.items()}
    result['office_postal'] = ' '.join(str(get_setting('faktury_sprzedawca_' + key) or '') for key in ('kod', 'miasto')).strip()
    result['office_address'] = ', '.join(v for v in (result['office_street'], result['office_postal']) if v)
    result['office_email'] = office_email()
    result['office_logo'] = get_setting('faktury_logo_data') or ''
    result['office_contract_footer'] = get_setting(CONTRACT_FOOTER_KEY) or ''
    return result


@office_endpoint('app.documents.contract_pack.load_context')
def load_context(company_id, actor_id):
    from app.security.authorization import assigned_company_ids
    from app.db.dao_companies import get_company, get_partners, get_contacts
    if not actor_id or company_id not in assigned_company_ids(actor_id):
        raise PermissionError('Brak dostępu do firmy.')
    company = get_company(company_id)
    if not company:
        raise ValueError('Firma nie istnieje.')
    return {**company_context(company, get_partners(company_id), get_contacts(company_id)), **office_context()}


def _cell(cell, text):
    """Write only the designated value cell, retaining its paragraph properties."""
    paragraph = cell.paragraphs[0]
    for child in list(paragraph._p):
        if child.tag != qn('w:pPr'):
            paragraph._p.remove(child)
    run = paragraph.add_run(str(text or ''))
    run.font.size = Pt(10)  # Matches the supplied contract tables.


def _replace(paragraph, old, new):
    """Replace a literal across split runs without discarding shapes or styling."""
    nodes = paragraph._p.xpath('.//w:t')
    while True:
        text = ''.join(n.text or '' for n in nodes)
        start = text.find(old)
        if start < 0:
            return
        end, offset = start + len(old), 0
        inserted = False
        for node in nodes:
            value = node.text or ''
            left, right = max(start - offset, 0), min(end - offset, len(value))
            if right > left:
                replacement = str(new) if not inserted else ''
                node.text = value[:left] + replacement + value[right:]
                node.set(qn('xml:space'), 'preserve')
                inserted = True
            offset += len(value)
        if old in str(new):
            return


def _footer_parts(document):
    for relation in document.part.rels.values():
        if relation.reltype == RELATIONSHIP_TYPE.FOOTER and not relation.is_external:
            yield relation.target_part.element


def contract_footer_lines(value):
    return tuple(line.strip() for line in str(value or '').splitlines() if line.strip())


def read_contract_footer(path):
    """Read the three text lines of an office footer, skipping Word fields."""
    document = Document(path)
    candidates = set()
    field_tags = {qn(tag) for tag in ('w:instrText', 'w:fldChar', 'w:fldSimple')}
    for footer in _footer_parts(document):
        texts = []
        for element in footer.iter(qn('w:p')):
            if any(node.tag in field_tags for node in element.iter()):
                continue
            texts.append(''.join(node.text or '' for node in element.iter(qn('w:t'))))
        lines = contract_footer_lines('\n'.join(texts))
        if len(lines) == 3:
            candidates.add(lines)
    if len(candidates) != 1:
        raise ValueError('Wybierz DOCX z jedną trzywierszową stopką danych biura.')
    return '\n'.join(candidates.pop())


def _contract_footer(context):
    lines = contract_footer_lines(context.get('office_contract_footer'))
    if len(lines) == 3:
        return lines
    legal_footer = context['office_legal_footer']
    if not str(legal_footer or '').strip():
        nip = normalize_identifier(context.get('office_nip'))
        name = ''.join(ch for ch in str(context.get('office_name') or '').casefold() if ch.isalnum())
        emka_names = {'biurorachunkoweemka', 'biurorachunkoweemkaspzoo',
                      'biurorachunkoweemkaspółkazograniczonąodpowiedzialnością'}
        if nip == EMKA_NIP or (not nip and name in emka_names):
            return EMKA_CONTRACT_FOOTER
    representative = str(context['office_representative'] or '').strip()
    return (context['office_name'], legal_footer, f'Reprezentant: {representative}' if representative else '')


def _prepare_footer(template, context):
    lines = _contract_footer(context)
    markers = ('{{ office_name }}', '{{ office_legal_footer }}', 'Reprezentant: {{ office_representative }}')
    replacements = {}
    for index, (marker, value) in enumerate(zip(markers, lines), start=1):
        key = f'contract_footer_line_{index}'
        context[key] = value
        replacements[marker] = '{{ ' + key + ' }}'

    document = template.get_docx()
    for footer in _footer_parts(document):
        for element in footer.iter(qn('w:p')):
            caption = ''.join(node.text or '' for node in element.iter(qn('w:t'))).strip()
            if caption in replacements:
                _replace(Paragraph(element, document), caption, replacements[caption])


def _format_footer_krs(document):
    for footer in _footer_parts(document):
        for element in footer.iter(qn('w:p')):
            paragraph = Paragraph(element, document)
            for run in paragraph.runs:
                match = re.search(r'\bKRS\s*:?\s*(\d{10})\b', run.text)
                if match is None:
                    continue
                label, number, suffix = run.text[:match.start(1)], match[1], run.text[match.end(1):]
                bold_number = Run(deepcopy(run._r), paragraph)
                bold_number.text = number
                bold_number.bold = True
                run.text = label
                run._r.addnext(bold_number._r)
                if suffix:
                    tail = Run(deepcopy(run._r), paragraph)
                    tail.text = suffix
                    bold_number._r.addnext(tail._r)


def _check(element, selected):
    # Word's content-control checkbox stores both a state and its printed glyph.
    for control in element.iter(qn('w:sdt')):
        checked = control.find('.//' + qn('w14:checked'))
        if checked is None:
            continue
        checked.set(qn('w14:val'), '1' if selected else '0')
        content = control.find(qn('w:sdtContent'))
        if content is not None:
            for node in content.iter(qn('w:t')):
                if node.text in ('☐', '☒', '☑'):
                    node.text = '☒' if selected else '☐'


def fill_template(key, data, destination):
    if key not in {key for key, _, _ in DOCUMENTS if key not in ('11_upl', '12_pel', '13_pel_z')}:
        raise ValueError('Nieznany dokument.')
    from io import BytesIO
    from docxtpl import DocxTemplate
    context = {name: '' for name in ('name', 'address', 'phone', 'email', 'nip', 'krs', 'pesel', 'monthly_fee',
        'agreement_date', 'main_agreement_date', 'document_limit', 'extra_document_price', 'insured_limit',
        'first_period', 'tax_office', 'pep_person', 'authorized_person', 'termination_date', 'last_period')}
    context.update({key: '' for key in ('office_name','office_nip','office_city','office_street','office_phone','office_representative','office_postal','office_address','office_email','office_data_contact','office_legal_footer')})
    context.update(data)
    representatives = list(data.get('representatives') or ())
    for index in range(2):
        context[f'representative_{index+1}'] = representatives[index] if index < len(representatives) else {}
    roles = []
    for person in representatives[:2]:
        name = ' '.join(str(person.get(k) or '').strip() for k in ('imie_pierwsze','nazwisko')).strip()
        if name and person.get('stanowisko'):
            roles.append(name + ' — ' + person['stanowisko'])
    context['representative_roles'] = '; '.join(roles)
    partners = list(data.get('partners') or ())
    for index in range(4):
        partner = dict(partners[index]) if index < len(partners) else {}
        partner['name'] = ' '.join(str(partner.get(k) or '') for k in ('imie_pierwsze','nazwisko')).strip()
        context[f'partner_{index+1}'] = partner
    template = DocxTemplate(TEMPLATES / (key + '.docx'))
    _prepare_footer(template, context)
    template.render(context, autoescape=True)
    rendered = BytesIO()
    template.save(rendered)
    rendered.seek(0)
    document = Document(rendered)
    _format_footer_krs(document)
    logo_type, _, encoded = str(data.get('office_logo') or '').partition(',')
    if logo_type in ('data:image/png;base64', 'data:image/jpeg;base64'):
        headers = {}
        for section in document.sections:
            for header in (section.header, section.first_page_header, section.even_page_header):
                if not header.is_linked_to_previous and header.tables:
                    headers[header.part.partname] = header
        try:
            image = base64.b64decode(encoded, validate=True)
            for header in headers.values():
                paragraph = header.tables[0].cell(0, 0).paragraphs[0]
                paragraph.add_run().add_picture(BytesIO(image), width=Inches(1.65))
        except (binascii.Error, ValueError, UnrecognizedImageError):
            pass
    for paragraph in document.element.body.iter(qn('w:p')):
        caption = ''.join(node.text or '' for node in paragraph.iter(qn('w:t'))).lower()
        for field in ('nip', 'krs', 'pesel'):
            if f'brak numeru {field}' in caption:
                _check(paragraph, not str(data.get(field) or '').strip())
                break
    if key == '00_framework':
        accounting = data.get('accounting', '')
        choices = {'Usług księgowych': bool(accounting),
                   'Ewidencji do celów ryczałtu': accounting == 'ryczalt',
                   'Podatkowej Księgi': accounting == 'kpir', 'Ksiąg Rachunkowych': accounting == 'ksiegi',
                   'Obsługi kadrowo-płacowej': bool(data.get('payroll')),
                   'Usług płacowych': data.get('payroll') == 'place',
                   'Pełnych usług kadrowo-płacowych': data.get('payroll') == 'kadry',
                   'Wystawiania faktur': bool(data.get('invoicing')), 'Generowania przelewów': bool(data.get('transfers'))}
        for paragraph in document.paragraphs:
            for prefix, selected in choices.items():
                if paragraph.text.strip().startswith(prefix):
                    _check(paragraph._p, selected)
    document.save(destination)


WORD_EXPORT = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding

function Test-WordDisconnect($errorRecord) {
    for ($cause = $errorRecord.Exception; $null -ne $cause; $cause = $cause.InnerException) {
        if ($cause.HResult -eq -2147417848) { return $true }
    }
    return $false
}

function Release-WordObject($object) {
    try { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($object) }
    catch { Write-Warning $_.Exception.Message }
}

function Stop-Word($word) {
    if ($null -eq $word) { return }
    try { $word.Quit() }
    catch {
        if (!(Test-WordDisconnect $_)) { Write-Warning $_.Exception.Message }
    } finally { Release-WordObject $word }
}

$jobs = Get-Content -LiteralPath $args[0] -Raw -Encoding UTF8 | ConvertFrom-Json
$word = $null
try {
    foreach ($job in $jobs) {
        for ($attempt = 0; $attempt -lt 2; $attempt++) {
            $doc = $null
            $disconnected = $false
            try {
                if ($null -eq $word) {
                    $word = New-Object -ComObject Word.Application
                    $word.Visible = $false
                    $word.DisplayAlerts = 0
                    $word.AutomationSecurity = 3
                    $word.Options.UpdateLinksAtOpen = $false
                    $word.Options.SaveNormalPrompt = $false
                }
                $doc = $word.Documents.Open([string]$job.source, $false, $true, $false)
                $doc.ExportAsFixedFormat([string]$job.target, 17)
                break
            } catch {
                $disconnected = Test-WordDisconnect $_
                if (!$disconnected -or $attempt -gt 0) { throw }
                Remove-Item -LiteralPath ([string]$job.target) -ErrorAction SilentlyContinue
            } finally {
                if ($null -ne $doc) {
                    try { $doc.Close(0) }
                    catch {
                        if (Test-WordDisconnect $_) { $disconnected = $true }
                        else { Write-Warning $_.Exception.Message }
                    } finally { Release-WordObject $doc }
                }
                if ($disconnected) {
                    Stop-Word $word
                    $word = $null
                }
            }
        }
    }
} finally {
    Stop-Word $word
}
'''


def convert_to_pdf(paths, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    office = shutil.which('libreoffice') or shutil.which('soffice')
    if not office and os.name == 'nt':
        for env in ('PROGRAMFILES', 'PROGRAMFILES(X86)'):
            candidate = Path(os.environ.get(env, '')) / 'LibreOffice/program/soffice.exe'
            if candidate.is_file():
                office = str(candidate)
                break
    if os.name == 'nt':
        # Keep paths in JSON, never interpolate company data into executable code.
        script = output_dir / 'word-export.ps1'
        manifest = output_dir / 'word-jobs.json'
        script.write_text(WORD_EXPORT, encoding='utf-8-sig')
        manifest.write_text(json.dumps([{'source': str(Path(p).resolve()),
            'target': str((output_dir / (Path(p).stem + '.pdf')).resolve())} for p in paths]), encoding='utf-8')
        try:
            subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-STA', '-ExecutionPolicy', 'RemoteSigned',
                            '-File', str(script), str(manifest)], check=True, capture_output=True, timeout=240,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            return _verify_pdfs(paths, output_dir)
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            if not office:
                details = getattr(error, 'stderr', None) or getattr(error, 'stdout', None) or str(error)
                if isinstance(details, bytes):
                    try:
                        details = details.decode('utf-8-sig')
                    except UnicodeDecodeError:
                        details = details.decode(locale.getencoding(), errors='replace')
                details = '\n'.join(line.strip() for line in str(details).splitlines() if line.strip())[:1200]
                message = 'Konwersja dokumentów w Wordzie nie powiodła się. Zapisz komplet DOCX lub sprawdź komunikat błędu.'
                if details:
                    message += '\nSzczegóły: ' + details
                raise RuntimeError(message) from None
            # Word might have exported only a prefix before failing.
            for path in paths:
                (output_dir / (Path(path).stem + '.pdf')).unlink(missing_ok=True)
    if not office:
        raise RuntimeError('Do zachowania układu dokumentów potrzebny jest Word (Windows) lub LibreOffice. Możesz też zapisać komplet DOCX.')
    profile = (output_dir / 'lo-profile').resolve().as_uri()
    try:
        subprocess.run([office, '-env:UserInstallation=' + profile, '--headless', '--convert-to',
                        'pdf:writer_pdf_Export', '--outdir', str(output_dir), *map(str, paths)],
                       check=True, capture_output=True, timeout=240)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError('Konwersja dokumentów w LibreOffice nie powiodła się. Spróbuj zapisać komplet DOCX.') from None
    return _verify_pdfs(paths, output_dir)


def _verify_pdfs(paths, output_dir):
    result = [output_dir / (Path(p).stem + '.pdf') for p in paths]
    for path in result:
        try:
            with path.open('rb') as stream:
                if len(PdfReader(stream).pages) > 0:
                    continue
        except (OSError, PyPdfError):
            pass
        raise RuntimeError('Nie powstał poprawny PDF dokumentu: ' + path.stem)
    return result


def merge_pdfs(paths, destination, duplex=False):
    writer = PdfWriter()
    try:
        for index, path in enumerate(paths):
            reader = PdfReader(path)
            if reader.is_encrypted:
                raise ValueError('Załączony PDF jest zabezpieczony hasłem.')
            pages = list(reader.pages)
            if not pages:
                raise ValueError('Załączony PDF nie zawiera stron.')
            for page in pages:
                writer.add_page(page)
            if duplex and index < len(paths) - 1 and len(pages) % 2:
                writer.add_blank_page(width=float(pages[-1].mediabox.width), height=float(pages[-1].mediabox.height))
        with open(destination, 'wb') as stream:
            writer.write(stream)
    finally:
        writer.close()

def generate_document(
    company_id,
    actor_id,
    overrides,
    document_key,
    destination,
    *,
    form_renderer=None,
):
    return generate_pack(
        company_id=company_id,
        actor_id=actor_id,
        overrides=overrides,
        selected=[document_key],
        destination=destination,
        extra_pdfs=(),
        duplex=False,
        docx_only=False,
        form_renderer=form_renderer,
    )

def generate_framework_agreement(
    company_id,
    actor_id,
    overrides,
    destination,
    *,
    form_renderer=None,
):
    return generate_document(
        company_id,
        actor_id,
        overrides,
        '00_framework',
        destination,
        form_renderer=form_renderer,
    )


def generate_upl(
    company_id,
    actor_id,
    overrides,
    destination,
    *,
    form_renderer=None,
):
    return generate_document(
        company_id,
        actor_id,
        overrides,
        '11_upl',
        destination,
        form_renderer=form_renderer,
    )


def generate_pel(
    company_id,
    actor_id,
    overrides,
    destination,
    *,
    form_renderer=None,
):
    return generate_document(
        company_id,
        actor_id,
        overrides,
        '12_pel',
        destination,
        form_renderer=form_renderer,
    )


def generate_pel_z(
    company_id,
    actor_id,
    overrides,
    destination,
    *,
    form_renderer=None,
):
    return generate_document(
        company_id,
        actor_id,
        overrides,
        '13_pel_z',
        destination,
        form_renderer=form_renderer,
    )

def generate_pack(company_id, actor_id, overrides, selected, destination, *, extra_pdfs=(), duplex=False, docx_only=False, form_renderer=None):
    data = load_context(company_id, actor_id)  # Recheck access at execution time.
    data.update(overrides)
    known = {key for key, _, _ in DOCUMENTS}
    if not selected or not set(selected) <= known:
        raise ValueError('Wybierz dokumenty do wygenerowania.')
    if not str(data.get('name') or '').strip() or not str(data.get('address') or '').strip():
        raise ValueError('Uzupełnij pełną nazwę firmy i adres.')
    from datetime import datetime
    datetime.strptime(data.get('agreement_date', ''), '%d.%m.%Y')
    form_keys = [key for key, _, _ in DOCUMENTS if key in selected and key in ('11_upl', '12_pel', '13_pel_z')]
    if 'office_contract_footer' not in data and set(selected) - set(form_keys):
        from app.db.dao_app_settings import get_setting
        data['office_contract_footer'] = get_setting(CONTRACT_FOOTER_KEY) or ''
    if form_keys:
        from app.documents.power_of_attorney import reviewed_data, resolve_employee, split_street, formatted_address
        candidates = data.get('attorneys') or [data.get('attorney') or {}]
        employee_ids = [row.get('employee_id') for row in candidates]
        if not employee_ids or len(candidates) > 100 or len(set(employee_ids)) != len(employee_ids):
            raise ValueError('Zaznacz różnych pracowników (maks. 100).')
        resolved_attorneys = [resolve_employee(dict(data, attorney=person), actor_id) for person in candidates]
        data['attorney'] = resolved_attorneys[0]
        if not data.get('building'):
            data.update(split_street(data.get('street')))
        if not data.get('postcode') or not data.get('city'):
            raise ValueError('Uzupełnij kod pocztowy i miejscowość klienta w danych do pełnomocnictwa.')
        data['address'] = formatted_address(data)
        for key in form_keys:
            if key == '11_upl':
                for person in resolved_attorneys:
                    reviewed_data(dict(data, attorney=person), 'UPL-PAPER')
        data['pel_z_attached'] = '13_pel_z' in form_keys
        if form_renderer is None:
            raise ValueError('Generowanie PDF pełnomocnictw wymaga mechanizmu wydruku aplikacji.')
    destination = Path(destination)
    if destination.resolve() in {Path(p).resolve() for p in extra_pdfs}:
        raise ValueError('Plik wynikowy musi być inny niż dołączone PDF-y.')
    # Staging on the destination filesystem permits atomic replacement.
    with tempfile.TemporaryDirectory(prefix='.biuro-komplet-', dir=destination.parent,
                                     ignore_cleanup_errors=True) as temp:
        staging = Path(temp)
        documents = []
        for key, _, _ in DOCUMENTS:
            if key in selected and key not in form_keys:
                path = staging / (key + '.docx')
                fill_template(key, data, path)
                documents.append(path)
        result = staging / ('komplet.zip' if docx_only else 'komplet.pdf')
        form_pdfs = []
        for person in resolved_attorneys if form_keys else []:
            person_data = dict(data, attorney=person)
            for key in form_keys:
                pdf = staging / (key + '_pracownik_' + str(person['employee_id']) + '.pdf')
                if key == '11_upl':
                    from app.documents.upl_paper import write_pdf
                    write_pdf(person_data, pdf, form_renderer)
                elif key == '13_pel_z':
                    from app.documents.pel_z import write_pdf
                    write_pdf(person_data, pdf, form_renderer)
                else:
                    from app.documents.pel_paper import write_pdf
                    write_pdf(person_data, pdf, form_renderer)
                if not pdf.is_file() or not PdfReader(pdf).pages:
                    raise RuntimeError('Nie powstał poprawny PDF pełnomocnictwa.')
                form_pdfs.append(pdf)
        if docx_only:
            with ZipFile(result, 'w', ZIP_DEFLATED) as archive:
                for path in documents:
                    archive.write(path, path.name)
                for pdf in form_pdfs:
                    archive.write(pdf, pdf.name)
                for index, path in enumerate(extra_pdfs):
                    archive.write(path, f'zalacznik_{index + 1}_{Path(path).name}')
        else:
            dynamic = [path for path in documents if path.stem not in STATIC_PDFS]
            converted = convert_to_pdf(dynamic, staging / 'pdf') if dynamic else []
            by_key = {path.stem: path for path in converted}
            by_key.update(STATIC_PDFS)
            pdfs = [by_key[path.stem] for path in documents]
            pdfs.extend(form_pdfs)
            merge_pdfs([*pdfs, *extra_pdfs], result, duplex=duplex)
        os.replace(result, destination)
    return str(destination)
