"""PDF delivery for issued invoices and documents accepted in KSeF."""
from app.remote.boundary import endpoint as office_endpoint
import json
import base64
import hashlib
from pathlib import Path
import re
from app.db.dao_conn import get_conn
from app.invoices.ksef_client import KsefError


def parse_recipients(value):
    addresses = list(dict.fromkeys(part.strip() for part in re.split(r'[,;]', str(value or '')) if part.strip()))
    if not addresses or len(addresses) > 10 or any(not re.fullmatch(r'[^\s<>@,;\r\n]+@[^\s<>@,;\r\n]+\.[^\s<>@,;\r\n]+', address) or len(address) > 254 for address in addresses):
        raise ValueError('Podaj poprawny adres e-mail do faktur; kilka adresów oddziel przecinkiem (maks. 10).')
    return addresses


def _delivery_rows(conn, invoice_ids, *, lock=False):
    from app.companies.identities import is_civil
    from app.db.dao_companies import get_partners_for_companies

    ordering = ' ORDER BY i.id FOR UPDATE OF i' if lock else ''
    rows = {row['id']: dict(row) for row in conn.execute("""
        SELECT i.id, i.numer, i.nabywca_pelna, i.nabywca_skrocona, i.nabywca_email, i.nabywca_nip,
               i.firma_id, i.eksportowana, i.rodzaj, i.cancelled_at,
               i.ksef_numer, i.ksef_status, i.ksef_referencja_sesji, i.ksef_referencja_faktury,
               i.invoice_email_status, i.invoice_email_recipients, i.invoice_email_account_id, i.invoice_email_mode,
               i.invoice_email_sent_at,
               CASE WHEN f.id IS NOT NULL THEN jsonb_build_object(
                     'nazwa', f.nazwa, 'nip', f.nip, 'forma_dzialalnosci', f.forma_dzialalnosci,
                     'email_faktury', f.email_faktury, 'adres_email', f.adres_email)
                    ELSE jsonb_build_object('nazwa', k.nazwa, 'nip', k.nip, 'email', k.email)
               END AS buyer
        FROM faktury i
        LEFT JOIN firmy f ON f.id = i.firma_id
        LEFT JOIN kontrahenci k ON k.id = i.kontrahent_id
        WHERE i.id = ANY(%s) AND NOT EXISTS (
            SELECT 1 FROM faktury_kosz t WHERE t.faktura_id=i.id AND t.restored_at IS NULL
        )
    """ + ordering, (list(invoice_ids),))}
    partners = get_partners_for_companies(
        (row['firma_id'] for row in rows.values() if row['firma_id'] and is_civil(row['buyer'])
         and not any(str(value or '').strip() for value in (row['nabywca_email'], row['buyer'].get('email_faktury'),
                                                            row['buyer'].get('adres_email')))),
        connection=conn,
    )
    for row in rows.values():
        row['partners'] = partners.get(row['firma_id'], ())
    return rows


def _invoice_recipients(invoice, buyer, partners=()):
    from app.companies.identities import is_civil, company_recipients
    from app.utils.nip import normalize_nip

    try:
        snapshot_nip = normalize_nip(invoice.get('nabywca_nip'))
        current_nip = normalize_nip(buyer.get('nip'))
    except ValueError:
        pass
    else:
        if snapshot_nip != current_nip:
            raise ValueError('NIP na fakturze różni się od NIP-u przypisanego nabywcy. Sprawdź powiązanie faktury.')

    billing = str(buyer.get('email_faktury') or '').strip()
    if billing:
        return parse_recipients(billing)
    snapshot = str(invoice.get('nabywca_email') or '').strip()
    contact = str(buyer.get('adres_email') or buyer.get('email') or '').strip()
    if invoice.get('firma_id') and is_civil(buyer):
        if contact or snapshot:
            return parse_recipients(contact or snapshot)
        try:
            return company_recipients(buyer, partners)
        except ValueError as exc:
            raise ValueError('Uzupełnij e-mail do faktur w kartotece spółki albo popraw adresy wspólników.') from exc
    return parse_recipients(snapshot or contact)


def _is_local_invoice(invoice):
    return (
        bool(invoice.get('eksportowana') and invoice.get('numer'))
        and invoice.get('rodzaj') != 'proforma'
        and not invoice.get('cancelled_at')
        and not any(invoice.get(field) for field in
                    ('ksef_numer', 'ksef_status', 'ksef_referencja_sesji', 'ksef_referencja_faktury'))
    )


@office_endpoint('app.invoices.invoice_delivery.delivery_plan')
def delivery_plan(invoice_ids, actor_id):
    from app.security.authorization import can_manage_invoices

    if not can_manage_invoices(actor_id):
        raise PermissionError('Brak uprawnień do wysyłania faktur.')
    ids = list(dict.fromkeys(invoice_ids))
    if not ids:
        return []
    with get_conn() as conn:
        rows = _delivery_rows(conn, ids)
    result = []
    for invoice_id in ids:
        invoice = rows.get(invoice_id)
        if not invoice:
            raise PermissionError('Brak dostępu do wybranej faktury.')
        if invoice['cancelled_at']:
            result.append({'id': invoice_id, 'number': invoice['numer'] or str(invoice_id), 'buyer': '',
                           'recipients': [], 'error': 'Anulowanej faktury nie można wysłać.'})
            continue
        buyer = invoice['buyer']
        number = invoice.get('numer') or 'Robocza — numer zostanie nadany przy wystawieniu'
        name = invoice.get('nabywca_pelna') or invoice.get('nabywca_skrocona') or buyer.get('nazwa') or ''
        accepted = bool(invoice.get('ksef_numer')) and invoice.get('ksef_status') in (None, '', 'przyjeta')
        plan = {'id': invoice_id, 'number': number, 'buyer': name, 'accepted': accepted,
                'outside_ksef': _is_local_invoice(invoice), 'recipients': []}
        status = invoice.get('invoice_email_status')
        if status == 'sent':
            plan['resend'] = True
            plan['previously_sent_at'] = invoice.get('invoice_email_sent_at')
        elif status in ('sending', 'uncertain'):
            plan['error'] = 'Sprawdź wynik poprzedniej wysyłki.'
        if not plan.get('error'):
            try:
                plan['recipients'] = _invoice_recipients(invoice, buyer, invoice['partners'])
            except ValueError as exc:
                plan['error'] = str(exc)
        result.append(plan)
    return result


@office_endpoint('app.invoices.invoice_delivery.queue_deliveries')
def queue_deliveries(plans, actor_id, account_id):
    from app.email.email_storage import get_email_accounts_for_employee
    from app.security.authorization import can_manage_invoices
    if not can_manage_invoices(actor_id):
        raise PermissionError('Brak uprawnień do wysyłania faktur.')
    if account_id not in {account['id'] for account in get_email_accounts_for_employee(actor_id)}:
        raise PermissionError('Nie masz dostępu do wybranego konta nadawcy.')
    ids = {plan['id'] for plan in plans}
    if len(ids) != len(plans):
        raise ValueError('Plan zawiera powtórzoną fakturę.')
    with get_conn() as conn:
        rows = _delivery_rows(conn, ids, lock=True)
        pending = []
        for plan in plans:
            row = rows.get(plan['id'])
            if not row or row['cancelled_at']:
                raise ValueError('Faktura została usunięta lub anulowana. Odśwież listę.')
            mode = plan.get('mode', 'ksef')
            if mode not in ('ksef', 'local'):
                raise ValueError('Nieprawidłowy tryb wysyłki faktury.')
            if mode == 'local' and not _is_local_invoice(row):
                raise ValueError(f"Faktura {plan['number']} nie jest dostępna do wysyłki poza KSeF. Odśwież podgląd wysyłki.")
            current = _invoice_recipients(row, row['buyer'], row['partners'])
            if current != plan['recipients']:
                raise ValueError(f"Faktura {row['numer'] or plan['id']}: adres odbiorcy się zmienił. Otwórz ponownie podgląd wysyłki.")
            encoded = json.dumps(plan['recipients'], ensure_ascii=False)
            if (row['invoice_email_status'] in ('queued', 'preparing')
                    and row['invoice_email_recipients'] == encoded and row['invoice_email_account_id'] == account_id
                    and row['invoice_email_mode'] == mode):
                continue
            allowed = (None, '', 'failed_before_send', 'blocked_before_send', 'blocked_by_ksef')
            if plan.get('resend') and (row['invoice_email_status'] != 'sent'
                                       or row['invoice_email_sent_at'] != plan.get('previously_sent_at')):
                raise ValueError(f"Faktura {plan['number']}: stan wysyłki się zmienił. Otwórz ponownie podgląd wysyłki.")
            if row['invoice_email_status'] not in allowed and not plan.get('resend'):
                raise ValueError(f"Faktura {plan['number']}: e-mail jest już w kolejce, został wysłany albo wymaga sprawdzenia. Nie wysyłam drugi raz.")
            pending.append((plan['id'], encoded, mode))
        if pending:
            ids, recipients, modes = map(list, zip(*pending))
            conn.execute('''UPDATE faktury f SET invoice_email_status='queued', invoice_email_recipients=v.recipients,
                            invoice_email_account_id=%s, invoice_email_actor_id=%s, invoice_email_mode=v.mode,
                            invoice_email_error=NULL, invoice_email_attempts=0, invoice_email_next_attempt_at=NULL
                            FROM unnest(%s::integer[],%s::text[],%s::text[]) AS v(id,recipients,mode)
                            WHERE f.id=v.id''', (account_id, actor_id, ids, recipients, modes))


def official_pdf(invoice, xml_path):
    from app.invoices.ksef_sync import INVOICE_KINDS, parse_fa3_invoice
    from app.invoices.invoice_preview import _qr_data_url
    raw = Path(xml_path).read_bytes()
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode('ascii')
    if digest != invoice.get('ksef_hash_faktury'):
        raise KsefError('Plik XML różni się od dokumentu zweryfikowanego w KSeF.')
    data = parse_fa3_invoice(raw.decode('utf-8-sig'), allow_buyer_without_nip=True)
    official = {**invoice, '_official':True, 'ksef_nip_wysylki':data['seller_nip'],
                'ksef_hash_faktury':digest, 'numer':data['number'], 'data_wystawienia':data['issue_date'],
                'data_sprzedazy':data['sale_date'], 'termin_platnosci':data['payment_terms'] or '—',
                'nabywca_pelna':data['buyer_name'], 'nabywca_nip':data['buyer_nip'],
                'nabywca_adres':' '.join(filter(None,(data['buyer_address'],data['buyer_address_2']))),
                'nabywca_kod':'','nabywca_miasto':'','nabywca_kraj':data['buyer_country'],
                'sprzedawca_nazwa':data['seller_name'], 'sprzedawca_nip':data['seller_nip'],
                'sprzedawca_adres':data['seller_address'], 'sprzedawca_kraj':data['seller_country'],
                'sprzedawca_email':data['seller_email'] or None,
                'nabywca_email':data['buyer_email'] or invoice.get('nabywca_email'),
                'konto_bankowe':data['account'],
                'sposob_zaplaty':data['payment_method'] or '—',
                'kwota_netto':data['net'], 'kwota_brutto':data['gross'],
                '_official_amount_due':data['amount_due'], '_official_amount_to_settle':data['amount_to_settle'],
                'ksef_paid_in_full':data['paid_in_full'],
                'rodzaj':INVOICE_KINDS.get(data['kind'], 'faktura'),
                'przyczyna_korekty':data['correction_reason'],
                'korygowana_faktura_numer':data['corrected_number']}
    official['_qr_data_url'] = _qr_data_url(official)
    if not official.get('ksef_numer') or not official['_qr_data_url']:
        raise KsefError('PDF do wysyłki wymaga numeru KSeF i poprawnie wygenerowanego kodu QR.')
    destination = Path(xml_path).with_suffix('.pdf')
    return _write_pdf_attachment(destination, official, data['positions'], show_ksef=True)


def _local_pdf(invoice):
    from app.config import get_data_dir
    from app.db.dao_invoices import get_invoice_by_id
    from app.invoices.positions import decode_positions

    positions = decode_positions(invoice.get('pozycje_json'))
    if not positions:
        raise ValueError('Brak pozycji wystawionej faktury.')
    if original_id := invoice.get('korygowana_faktura_id'):
        original = get_invoice_by_id(original_id) or {}
        invoice = {**invoice, 'korygowana_faktura_numer': original.get('numer')}
    folder = get_data_dir() / 'invoice-pdfs' / str(int(invoice['id']))
    folder.mkdir(parents=True, exist_ok=True)
    safe_number = re.sub(r'[^A-Za-z0-9._-]+', '_', invoice['numer'])[:100]
    return _write_pdf_attachment(folder / f'Faktura_{safe_number}.pdf', invoice, positions, show_ksef=False)


def _write_pdf_attachment(destination, invoice, positions, *, show_ksef):
    from app.invoices.invoice_preview import invoice_attachment_font, invoice_html, write_invoice_pdf

    family = invoice_attachment_font()
    required = ('Sprzedawca', 'Ilość', invoice['numer'])
    if show_ksef:
        required += (invoice['ksef_numer'],)
    write_invoice_pdf(
        destination, invoice_html(invoice, positions, font_family=family, show_ksef=show_ksef),
        title='Faktura ' + invoice['numer'], font_family=family, required_text=required,
    )
    return str(destination)


def _log_delivery(invoice_id, recipients, attachment_size, message_id):
    """Ślad wysyłki: kto dostał, ile ważył załącznik. Bez treści i bez adresów w logu."""
    import logging
    logging.getLogger(__name__).info(
        'invoice_email_sent invoice=%s recipients=%d attachment_bytes=%d message_id=%s',
        invoice_id, len(recipients), attachment_size, message_id)


def _delivery_state(invoice_id, status, *, error=None, pdf=None, expected=None, history_id=None):
    conn = get_conn()
    try:
        predicate = ''
        snapshot = ()
        if expected is not None:
            predicate = ''' AND invoice_email_recipients IS NOT DISTINCT FROM %s
                            AND invoice_email_account_id IS NOT DISTINCT FROM %s
                            AND invoice_email_actor_id IS NOT DISTINCT FROM %s
                            AND invoice_email_mode = %s'''
            snapshot = (expected.get('invoice_email_recipients'), expected.get('invoice_email_account_id'),
                        expected.get('invoice_email_actor_id'), expected.get('invoice_email_mode', 'ksef'))
        if history_id is not None:
            predicate += " AND invoice_email_status = 'sending'"
        else:
            predicate += " AND invoice_email_status IN ('queued','preparing','failed_before_send')"
        conn.execute('''UPDATE faktury SET invoice_email_status=%s, invoice_email_error=%s,
                        invoice_email_pdf_path=COALESCE(%s,invoice_email_pdf_path),
                        invoice_email_sent_at=CASE WHEN %s='sent' THEN now() ELSE invoice_email_sent_at END
                        WHERE id=%s''' + predicate,
                     (status,error,pdf,status,invoice_id) + snapshot)
        if history_id is not None:
            detail = str(error).splitlines()[0][:1000] if error else None
            conn.execute("""
                UPDATE invoice_email_history SET status=%s, finished_at=now(), detail=%s,
                    accepted_at=CASE WHEN %s='sent' THEN COALESCE(accepted_at,now()) ELSE accepted_at END
                WHERE id=%s AND status='sending'
            """, (status, detail, status, history_id))
        conn.commit()
    finally:
        conn.close()


def deliver_if_queued(invoice_id, actor_id, xml_path=None):
    """Deliver only the document source approved when the invoice was queued."""
    from app.invoices.ksef_submission import _authorized_invoice
    from app.email.email_storage import get_email_accounts_for_employee
    from app.email.email_actions import _send_smtp_message, get_smtp_config_for_account, prepare_message
    invoice = _authorized_invoice(invoice_id,actor_id)
    mode = invoice.get('invoice_email_mode', 'ksef')
    local = mode == 'local'
    status = invoice.get('invoice_email_status')
    if not status or local != (xml_path is None):
        return None
    if status == 'sent':
        return {'status':'sent','recipients':invoice.get('invoice_email_recipients'),
                'warning':invoice.get('invoice_email_error')}
    if status in ('sending','uncertain'):
        return {'status':'uncertain','error':'Wynik poprzedniej wysyłki SMTP jest niepewny. Sprawdź folder Wysłane przed ponowieniem.'}
    if status in ('blocked_before_send', 'blocked_by_ksef'):
        return {'status':status,'error':invoice.get('invoice_email_error')}
    if not local and (invoice.get('ksef_status') != 'przyjeta' or not invoice.get('ksef_numer')):
        raise KsefError('PDF można wysłać dopiero po przyjęciu faktury w KSeF.')
    try:
        if local and not _is_local_invoice(invoice):
            raise ValueError('Faktura nie jest już dostępna do wysyłki poza KSeF. Sprawdź jej bieżący status.')
        recipients = json.loads(invoice.get('invoice_email_recipients') or '[]')
        parse_recipients(','.join(recipients))
        account_id = invoice.get('invoice_email_account_id')
        if account_id not in {account['id'] for account in get_email_accounts_for_employee(actor_id)}:
            raise PermissionError('Brak dostępu do konta nadawcy zapisanego w kolejce.')
        config = get_smtp_config_for_account(account_id)
        if not config.get('host') or not config.get('user'):
            raise ValueError('Uzupełnij konfigurację SMTP wybranego nadawcy.')
        pdf = _local_pdf(invoice) if local else official_pdf(invoice,xml_path)
        attachment = Path(pdf).read_bytes()
        if not attachment.startswith(b'%PDF-') or not attachment.rstrip().endswith(b'%%EOF'):
            raise OSError('Plik PDF faktury jest niekompletny. Wiadomość nie została wysłana.')
        subject = 'Faktura ' + str(invoice['numer'])
        body = f"Dzień dobry,\n\nw załączeniu faktura {invoice['numer']}."
        if not local:
            body += f"\nNumer KSeF: {invoice['ksef_numer']}"
        body += "\n\nPozdrawiamy"
        message = prepare_message(config['user'], config.get('display_name'), recipients, subject, body)
        # Freeze the validated bytes in the MIME message before reserving SMTP.
        message.add_attachment(attachment, maintype='application', subtype='pdf', filename=Path(pdf).name)
    except (PermissionError, ValueError) as exc:
        _delivery_state(invoice_id,'blocked_before_send',error=str(exc),expected=invoice)
        raise
    except Exception as exc:
        _delivery_state(invoice_id,'failed_before_send',error=str(exc),expected=invoice)
        raise
    # Only the process that atomically reserves this row may enter SMTP.
    conn = get_conn()
    try:
        reserved = conn.execute('''WITH reserved AS (UPDATE faktury SET invoice_email_status='sending', invoice_email_error=NULL,
                                   invoice_email_pdf_path=%s WHERE id=%s
                                   AND invoice_email_status IN ('queued','preparing','failed_before_send')
                                   AND cancelled_at IS NULL AND NOT EXISTS (
                                       SELECT 1 FROM faktury_kosz t WHERE t.faktura_id=faktury.id
                                        AND t.restored_at IS NULL
                                   )
                                   AND invoice_email_recipients IS NOT DISTINCT FROM %s
                                   AND invoice_email_account_id IS NOT DISTINCT FROM %s
                                   AND invoice_email_actor_id IS NOT DISTINCT FROM %s
                                   AND invoice_email_mode = %s
                                   AND (invoice_email_mode = 'ksef' OR
                                        (COALESCE(ksef_numer, '') = '' AND COALESCE(ksef_status, '') = ''))
                                   RETURNING id)
                                   INSERT INTO invoice_email_history
                                       (invoice_id, account_id, sender, recipients, message_id, status)
                                   SELECT id, %s, %s, %s, %s, 'sending' FROM reserved RETURNING id''',
                                (pdf, invoice_id, invoice.get('invoice_email_recipients'), account_id,
                                 invoice.get('invoice_email_actor_id'), mode, account_id, config['user'],
                                 invoice['invoice_email_recipients'], str(message['Message-ID']))).fetchone()
        conn.commit()
    finally:
        conn.close()
    if not reserved:
        return {'status':'uncertain','error':'Inny proces obsłużył tę wysyłkę. Nie wysyłam ponownie.'}
    history_id = reserved[0]
    try:
        status, info = _send_smtp_message(account_id, config, message, recipients, subject, save_copy=True,
                                          on_accepted=lambda: _record_smtp_acceptance(history_id))
    except Exception as exc:
        status, info = 'uncertain', str(exc)
    if status != 'sent':
        _delivery_state(invoice_id,status,error=info,pdf=pdf,expected=invoice,history_id=history_id)
        return {'status':status,'error':info}
    warning = info if info and info != 'OK' else None
    _delivery_state(invoice_id,'sent',error=warning,pdf=pdf,expected=invoice,history_id=history_id)
    _log_delivery(invoice_id, recipients, len(attachment), message['Message-ID'])
    return {'status':'sent','recipients':recipients,'path':pdf,'warning':warning}


def _record_smtp_acceptance(history_id):
    with get_conn() as conn:
        conn.execute("UPDATE invoice_email_history SET accepted_at=now() WHERE id=%s", (history_id,))


def recover_confirmed_deliveries(conn):
    # Let the normal sender finish saving the IMAP copy and any warnings first.
    conn.execute(
        """
        WITH recovered AS (
            UPDATE faktury i SET invoice_email_status='sent', invoice_email_sent_at=h.accepted_at,
                invoice_email_error=%s
            FROM invoice_email_history h
            WHERE i.id=h.invoice_id AND i.invoice_email_status='sending' AND h.status='sending'
              AND h.accepted_at < now() - interval '5 minutes'
            RETURNING h.id, h.account_id, h.message_id
        ), copies AS (
            UPDATE email_sent_copies c SET state='pending', retry_at=now()
            FROM recovered r
            WHERE c.konto_id=r.account_id AND c.message_id=r.message_id AND c.state='reserved'
        )
        UPDATE invoice_email_history h SET status='sent', finished_at=now(), detail=%s
        FROM recovered r WHERE r.id=h.id
        """,
        ('SMTP potwierdził przyjęcie. Sprawdź kopię w folderze Wysłane.',
         'Odzyskano status na podstawie potwierdzenia SMTP.'),
    )


@office_endpoint('app.invoices.invoice_delivery.delivery_history')
def delivery_history(invoice_id, actor_id):
    from app.email.email_storage import get_email_accounts_for_employee
    from app.security.authorization import allowed_tabs, can_manage_invoices

    if not can_manage_invoices(actor_id):
        raise PermissionError('Brak dostępu do faktury.')
    accounts = ({account['id'] for account in get_email_accounts_for_employee(actor_id)}
                if 'E-mail' in allowed_tabs(actor_id) else set())
    with get_conn() as conn:
        rows = [dict(row) for row in conn.execute(
            """
            SELECT account_id, sender, recipients, message_id, status, started_at, finished_at, detail
            FROM invoice_email_history WHERE invoice_id=%s ORDER BY id DESC LIMIT 100
            """, (invoice_id,))]
    for row in rows:
        account = row.pop('account_id')
        message_id = row.pop('message_id')
        row['recipients'] = json.loads(row['recipients'])
        row['mail_target'] = ({'account_id': account, 'message_id': message_id}
                              if account in accounts and row['status'] in ('sent', 'uncertain') else None)
    return rows


def load_delivery_review(invoice_ids, actor_id):
    from app.email.email_storage import get_email_accounts_for_employee

    return delivery_plan(invoice_ids, actor_id), get_email_accounts_for_employee(actor_id)


def review_delivery(parent, invoice_ids, actor_id, *, accepted_only=False, include_local=False, data=None):
    from PyQt6.QtCore import QSettings, Qt
    from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QDialogButtonBox,
                                 QFormLayout, QLabel, QMessageBox, QTableWidget,
                                 QVBoxLayout, QHeaderView)
    from app.utils.table_sorting import SortableItem, enable_header_sort

    plans, accounts = data if data is not None else load_delivery_review(invoice_ids, actor_id)
    for plan in plans:
        if plan.get('resend') and not accepted_only:
            plan['error'] = 'PDF już wysłano. Aby ponowić, użyj przycisku Wyślij pdf e-mailem.'
        if accepted_only and not plan.get('accepted', True) and not plan.get('error'):
            if include_local and plan.get('outside_ksef'):
                plan['mode'] = 'local'
            else:
                plan['error'] = 'Wystaw fakturę lub poczekaj na przyjęcie jej w KSeF.'
    ready = [plan for plan in plans if plan['recipients'] and not plan.get('error')]
    skipped = len(plans) - len(ready)
    if not accounts:
        raise ValueError('Nie masz przypisanego konta pocztowego do wysyłki faktur.')
    dialog = QDialog(parent)
    dialog.setWindowTitle('Wysyłka faktur PDF do klientów')
    dialog.resize(970, 500)
    layout = QVBoxLayout(dialog)
    info = QLabel(
        f'Gotowe do wysyłki: {len(ready)}. Pominięte: {skipped}. '
        'Każda faktura zostanie wysłana osobnym e-mailem do odbiorców wskazanych w jej wierszu. '
        + ('Źródło PDF jest podane przy każdej fakturze.' if include_local else
           'Wysyłka PDF nastąpi po przyjęciu faktury w KSeF.')
    )
    info.setWordWrap(True)
    layout.addWidget(info)
    settings = QSettings('Biuro', 'OfficeManager')
    sender = QComboBox()
    for account in accounts:
        sender.addItem(account['email'], account['id'])
    key = f'users/{actor_id}/invoice_sender'
    sender.setCurrentIndex(max(0, sender.findData(settings.value(key, None))))
    form = QFormLayout()
    form.addRow('Nadawca:', sender)
    layout.addLayout(form)

    table = QTableWidget(len(plans), 4)
    enable_header_sort(table)
    table.setHorizontalHeaderLabels(['Faktura', 'Nabywca', 'Adres do faktur', 'Wynik sprawdzenia'])
    header = table.horizontalHeader()
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
    header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
    header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    table.setColumnWidth(1, 260)
    table.setColumnWidth(2, 330)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideNone)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    for row, plan in enumerate(plans):
        status = 'Do wysłania'
        if include_local:
            status = 'PDF z Biura — poza KSeF' if plan.get('mode') == 'local' else 'PDF z dokumentu KSeF'
        if plan.get('resend'):
            sent_at = str(plan.get('previously_sent_at') or '').strip()
            status = 'PONOWNA WYSYŁKA' + (f' · poprzednio {sent_at}' if sent_at else '')
        values = (plan['number'], plan.get('buyer') or '—', ', '.join(plan['recipients']) or '—',
                  plan.get('error') or status)
        for column, value in enumerate(values):
            item = SortableItem(value)
            item.setToolTip(value)
            table.setItem(row, column, item)
    layout.addWidget(table)

    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
    confirm.setText(f'Potwierdź wysyłkę PDF ({len(ready)})')
    confirm.setEnabled(bool(ready))
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Anuluj')
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() != QDialog.DialogCode.Accepted or not ready:
        return None
    repeated = [plan for plan in ready if plan.get('resend')]
    if repeated:
        numbers = '\n'.join(f"• {plan['number']} → {', '.join(plan['recipients'])}"
                            for plan in repeated[:20])
        if len(repeated) > 20:
            numbers += f"\n• … i {len(repeated) - 20} kolejnych"
        answer = QMessageBox.question(
            parent,
            'Potwierdź ponowną wysyłkę',
            f'{len(repeated)} zaznaczonych faktur było już wcześniej wysłanych.\n\n'
            f'{numbers}\n\nCzy na pewno wysłać je ponownie?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None
    settings.setValue(key, sender.currentData())
    return ready, sender.currentData()
