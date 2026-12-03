"""Explicitly queued PDF delivery, only after confirmed KSeF acceptance."""
from app.remote.boundary import endpoint as office_endpoint
import json
import base64
import hashlib
import os
from pathlib import Path
import re
import tempfile
from app.db.dao_conn import get_conn
from app.invoices.ksef_client import KsefError


def parse_recipients(value):
    addresses = list(dict.fromkeys(part.strip() for part in re.split(r'[,;]', str(value or '')) if part.strip()))
    if not addresses or len(addresses) > 10 or any(not re.fullmatch(r'[^\s<>@,;\r\n]+@[^\s<>@,;\r\n]+\.[^\s<>@,;\r\n]+', address) or len(address) > 254 for address in addresses):
        raise ValueError('Podaj poprawny adres e-mail do faktur; kilka adresów oddziel przecinkiem (maks. 10).')
    return addresses


def _invoice_buyer(invoice):
    from app.db.dao_companies import get_company
    from app.db.dao_kontrahenci import get_kontrahent

    if invoice.get('firma_id'):
        return get_company(invoice['firma_id']) or {}
    if invoice.get('kontrahent_id'):
        return get_kontrahent(invoice['kontrahent_id']) or {}
    return {}


def _invoice_recipients(invoice, buyer):
    from app.companies.identities import is_civil, company_recipients
    from app.db.dao_companies import get_partners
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
            return company_recipients(buyer, get_partners(invoice['firma_id']))
        except ValueError as exc:
            raise ValueError('Uzupełnij e-mail do faktur w kartotece spółki albo popraw adresy wspólników.') from exc
    return parse_recipients(snapshot or contact)


@office_endpoint('app.invoices.invoice_delivery.delivery_plan')
def delivery_plan(invoice_ids, actor_id):
    from app.invoices.ksef_submission import _authorized_invoice

    result = []
    for invoice_id in dict.fromkeys(invoice_ids):
        try:
            invoice = _authorized_invoice(invoice_id, actor_id)
        except KsefError as exc:
            result.append({'id': invoice_id, 'number': str(invoice_id), 'buyer': '', 'recipients': [], 'error': str(exc)})
            continue
        buyer = _invoice_buyer(invoice)
        number = invoice.get('numer') or 'Robocza — numer zostanie nadany przy wystawieniu'
        name = invoice.get('nabywca_pelna') or invoice.get('nabywca_skrocona') or buyer.get('nazwa') or ''
        accepted = bool(invoice.get('ksef_numer')) and invoice.get('ksef_status') in (None, '', 'przyjeta')
        plan = {'id': invoice_id, 'number': number, 'buyer': name, 'accepted': accepted, 'recipients': []}
        status = invoice.get('invoice_email_status')
        if status == 'sent':
            plan['error'] = 'PDF już wysłano.'
        elif status in ('sending', 'uncertain'):
            plan['error'] = 'Sprawdź wynik poprzedniej wysyłki.'
        else:
            try:
                plan['recipients'] = _invoice_recipients(invoice, buyer)
            except ValueError as exc:
                plan['error'] = str(exc)
        result.append(plan)
    return result


@office_endpoint('app.invoices.invoice_delivery.queue_deliveries')
def queue_deliveries(plans, actor_id, account_id):
    from app.email.email_storage import get_email_accounts_for_employee
    from app.invoices.ksef_submission import _authorized_invoice
    if account_id not in {account['id'] for account in get_email_accounts_for_employee(actor_id)}:
        raise PermissionError('Nie masz dostępu do wybranego konta nadawcy.')
    if len({plan['id'] for plan in plans}) != len(plans):
        raise ValueError('Plan zawiera powtórzoną fakturę.')
    for plan in plans:
        _authorized_invoice(plan['id'], actor_id)
    conn = get_conn()
    try:
        # Use a fixed lock order for overlapping selections.
        for plan in sorted(plans, key=lambda item: item['id']):
            row = conn.execute('SELECT * FROM faktury WHERE id=%s FOR UPDATE', (plan['id'],)).fetchone()
            if not row or row['cancelled_at']:
                raise ValueError('Faktura została usunięta lub anulowana. Odśwież listę.')
            invoice = dict(row)
            current = _invoice_recipients(invoice, _invoice_buyer(invoice))
            if current != plan['recipients']:
                raise ValueError(f"Faktura {invoice.get('numer') or plan['id']}: adres odbiorcy się zmienił. Otwórz ponownie podgląd wysyłki.")
            encoded = json.dumps(plan['recipients'], ensure_ascii=False)
            if (row['invoice_email_status'] in ('queued', 'preparing')
                    and row['invoice_email_recipients'] == encoded and row['invoice_email_account_id'] == account_id):
                continue
            if row['invoice_email_status'] not in (None, '', 'failed_before_send', 'blocked_before_send', 'blocked_by_ksef'):
                raise ValueError(f"Faktura {plan['number']}: e-mail jest już w kolejce, został wysłany albo wymaga sprawdzenia. Nie wysyłam drugi raz.")
            conn.execute('''UPDATE faktury SET invoice_email_status='queued', invoice_email_recipients=%s,
                            invoice_email_account_id=%s, invoice_email_actor_id=%s, invoice_email_error=NULL,
                            invoice_email_attempts=0, invoice_email_next_attempt_at=NULL WHERE id=%s''',
                         (encoded,account_id,actor_id,plan['id']))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def official_pdf(invoice, xml_path):
    from app.invoices.ksef_sync import parse_fa3_invoice
    from app.invoices.invoice_preview import _qr_data_url, invoice_html, write_invoice_pdf
    raw = Path(xml_path).read_bytes()
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode('ascii')
    if digest != invoice.get('ksef_hash_faktury'):
        raise KsefError('Plik XML różni się od dokumentu zweryfikowanego w KSeF.')
    data = parse_fa3_invoice(raw.decode('utf-8-sig'), allow_buyer_without_nip=True)
    official = {**invoice, '_official':True, 'ksef_nip_wysylki':data['seller_nip'],
                'ksef_hash_faktury':digest, 'numer':data['number'], 'data_wystawienia':data['issue_date'],
                'data_sprzedazy':data['sale_date'], 'termin_platnosci':data['due_date'],
                'nabywca_pelna':data['buyer_name'], 'nabywca_nip':data['buyer_nip'],
                'nabywca_adres':' '.join(filter(None,(data['buyer_address'],data['buyer_address_2']))),
                'nabywca_kod':'','nabywca_miasto':'','nabywca_kraj':data['buyer_country'],
                'sprzedawca_nazwa':data['seller_name'], 'sprzedawca_nip':data['seller_nip'],
                'sprzedawca_adres':data['seller_address'], 'sprzedawca_kraj':data['seller_country'],
                'sprzedawca_email':data['seller_email'] or None,
                'nabywca_email':data['buyer_email'] or invoice.get('nabywca_email'),
                'konto_bankowe':data['account'],
                'kwota_netto':data['net'], 'kwota_brutto':data['gross'],
                'rodzaj':'korekta' if data['kind'] in ('KOR','KOR_ZAL','KOR_ROZ') else 'faktura',
                'przyczyna_korekty':data['correction_reason'],
                'korygowana_faktura_numer':data['corrected_number']}
    official['_qr_data_url'] = _qr_data_url(official)
    if not official.get('ksef_numer') or not official['_qr_data_url']:
        raise KsefError('PDF do wysyłki wymaga numeru KSeF i poprawnie wygenerowanego kodu QR.')
    destination = Path(xml_path).with_suffix('.pdf')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix='.pdf', delete=False) as handle:
            temporary = Path(handle.name)
        write_invoice_pdf(temporary, invoice_html(official,data['positions']), title='Faktura '+data['number'])
        if not temporary.read_bytes().startswith(b'%PDF'):
            raise OSError('Nie udało się wygenerować PDF faktury.')
        os.replace(temporary,destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return str(destination)


def _log_delivery(invoice_id, recipients, attachment_size, message_id):
    """Ślad wysyłki: kto dostał, ile ważył załącznik. Bez treści i bez adresów w logu."""
    import logging
    logging.getLogger(__name__).info(
        'invoice_email_sent invoice=%s recipients=%d attachment_bytes=%d message_id=%s',
        invoice_id, len(recipients), attachment_size, message_id)


def _delivery_state(invoice_id, status, *, error=None, pdf=None, expected=None, smtp_reserved=False):
    conn = get_conn()
    try:
        predicate = ''
        snapshot = ()
        if expected is not None:
            predicate = ''' AND invoice_email_recipients IS NOT DISTINCT FROM %s
                            AND invoice_email_account_id IS NOT DISTINCT FROM %s
                            AND invoice_email_actor_id IS NOT DISTINCT FROM %s'''
            snapshot = (expected.get('invoice_email_recipients'), expected.get('invoice_email_account_id'),
                        expected.get('invoice_email_actor_id'))
        if smtp_reserved:
            predicate += " AND invoice_email_status = 'sending'"
        else:
            predicate += " AND invoice_email_status IN ('queued','preparing','failed_before_send')"
        conn.execute('''UPDATE faktury SET invoice_email_status=%s, invoice_email_error=%s,
                        invoice_email_pdf_path=COALESCE(%s,invoice_email_pdf_path),
                        invoice_email_sent_at=CASE WHEN %s='sent' THEN now() ELSE invoice_email_sent_at END
                        WHERE id=%s''' + predicate,
                     (status,error,pdf,status,invoice_id) + snapshot)
        conn.commit()
    finally:
        conn.close()


def deliver_if_queued(invoice_id, actor_id, xml_path):
    """Deliver a queued invoice from the server's verified KSeF archive."""
    from app.invoices.ksef_submission import _authorized_invoice
    from app.email.email_storage import get_email_accounts_for_employee
    from app.email.email_actions import _send_smtp_message, get_smtp_config_for_account, prepare_message
    invoice = _authorized_invoice(invoice_id,actor_id)
    status = invoice.get('invoice_email_status')
    if not status:
        return None
    if status == 'sent':
        return {'status':'sent','recipients':invoice.get('invoice_email_recipients'),
                'warning':invoice.get('invoice_email_error')}
    if status in ('sending','uncertain'):
        return {'status':'uncertain','error':'Wynik poprzedniej wysyłki SMTP jest niepewny. Sprawdź folder Wysłane przed ponowieniem.'}
    if status in ('blocked_before_send', 'blocked_by_ksef'):
        return {'status':status,'error':invoice.get('invoice_email_error')}
    if invoice.get('ksef_status') != 'przyjeta' or not invoice.get('ksef_numer'):
        raise KsefError('PDF można wysłać dopiero po przyjęciu faktury w KSeF.')
    try:
        recipients = json.loads(invoice.get('invoice_email_recipients') or '[]')
        parse_recipients(','.join(recipients))
        account_id = invoice.get('invoice_email_account_id')
        if account_id not in {account['id'] for account in get_email_accounts_for_employee(actor_id)}:
            raise PermissionError('Brak dostępu do konta nadawcy zapisanego w kolejce.')
        config = get_smtp_config_for_account(account_id)
        if not config.get('host') or not config.get('user'):
            raise ValueError('Uzupełnij konfigurację SMTP wybranego nadawcy.')
        pdf = official_pdf(invoice,xml_path)
        attachment = Path(pdf).read_bytes()
        if not attachment.startswith(b'%PDF-') or not attachment.rstrip().endswith(b'%%EOF'):
            raise OSError('Plik PDF faktury jest niekompletny. Wiadomość nie została wysłana.')
        subject = 'Faktura ' + str(invoice['numer'])
        body = (f"Dzień dobry,\n\nw załączeniu faktura {invoice['numer']}.\n"
                f"Numer KSeF: {invoice['ksef_numer']}\n\nPozdrawiamy")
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
        reserved = conn.execute('''UPDATE faktury SET invoice_email_status='sending', invoice_email_error=NULL,
                                   invoice_email_pdf_path=%s WHERE id=%s
                                   AND invoice_email_status IN ('queued','preparing','failed_before_send')
                                   AND invoice_email_recipients IS NOT DISTINCT FROM %s
                                   AND invoice_email_account_id IS NOT DISTINCT FROM %s
                                   AND invoice_email_actor_id IS NOT DISTINCT FROM %s RETURNING id''',
                                (pdf,invoice_id,invoice.get('invoice_email_recipients'),account_id,invoice.get('invoice_email_actor_id'))).fetchone()
        conn.commit()
    finally:
        conn.close()
    if not reserved:
        return {'status':'uncertain','error':'Inny proces obsłużył tę wysyłkę. Nie wysyłam ponownie.'}
    try:
        status, info = _send_smtp_message(account_id, config, message, recipients, subject, save_copy=True)
    except Exception as exc:
        status, info = 'uncertain', str(exc)
    if status != 'sent':
        _delivery_state(invoice_id,status,error=info,pdf=pdf,expected=invoice,smtp_reserved=True)
        return {'status':status,'error':info}
    warning = info if info and info != 'OK' else None
    _delivery_state(invoice_id,'sent',error=warning,pdf=pdf,expected=invoice,smtp_reserved=True)
    _log_delivery(invoice_id, recipients, len(attachment), message['Message-ID'])
    return {'status':'sent','recipients':recipients,'path':pdf,'warning':warning}


def review_delivery(parent, invoice_ids, actor_id, *, accepted_only=False):
    from PyQt6.QtCore import QSettings
    from PyQt6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
                                 QTableWidget, QVBoxLayout, QHeaderView)
    from app.email.email_storage import get_email_accounts_for_employee
    from app.utils.table_sorting import SortableItem, enable_header_sort

    plans = delivery_plan(invoice_ids, actor_id)
    for plan in plans:
        if accepted_only and not plan.get('accepted', True) and not plan.get('error'):
            plan['error'] = 'Poczekaj na przyjęcie faktury i numer KSeF.'
    ready = [plan for plan in plans if plan['recipients'] and not plan.get('error')]
    skipped = len(plans) - len(ready)
    accounts = get_email_accounts_for_employee(actor_id)
    if not accounts:
        raise ValueError('Nie masz przypisanego konta pocztowego do wysyłki faktur.')
    dialog = QDialog(parent)
    dialog.setWindowTitle('Wysyłka faktur PDF do klientów')
    dialog.resize(970, 500)
    layout = QVBoxLayout(dialog)
    info = QLabel(
        f'Gotowe do wysyłki: {len(ready)}. Pominięte: {skipped}. '
        'Każda faktura zostanie wysłana osobnym e-mailem do odbiorców wskazanych w jej wierszu. '
        'Wysyłka PDF nastąpi po przyjęciu faktury w KSeF.'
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
    header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    for row, plan in enumerate(plans):
        values = (plan['number'], plan.get('buyer') or '—', ', '.join(plan['recipients']) or '—',
                  plan.get('error') or 'Do wysłania')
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
    settings.setValue(key, sender.currentData())
    return ready, sender.currentData()
