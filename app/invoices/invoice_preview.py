"""Lokalny podgląd faktury i zapis do PDF bez zależności zewnętrznych."""

from __future__ import annotations

import html
import base64
import io
import logging
import os
import re
import tempfile
from pathlib import Path
from decimal import Decimal, InvalidOperation
from functools import cache
from unicodedata import normalize

from PyQt6.QtCore import QMarginsF, QSizeF, QTimer
from PyQt6.QtGui import QFont, QFontDatabase, QImage, QPageLayout, QPageSize, QPdfWriter, QTextDocument
from PyQt6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QMessageBox, QPushButton, QTextBrowser, QVBoxLayout,
)

from app.db.dao_app_settings import get_setting, get_setting_first
from app.db.dao_companies import get_company
from app.db.dao_invoices import get_invoice_positions
from app.db.dao_kontrahenci import get_kontrahent
from app.invoices.ksef import ksef_url
from app.invoices.vat_summary import summary_html, vat_code

logger = logging.getLogger(__name__)

INVOICE_FONT_PT = 11.0
INVOICE_LAYOUT_WIDTH = 1104
INVOICE_LAYOUT_DPI = 96


def _with_buyer_data(invoice: dict) -> dict:
    result = dict(invoice)
    buyer = None
    source = {}
    if result.get("firma_id"):
        buyer = get_company(int(result["firma_id"]))
        if buyer:
            source = {
                "nabywca_pelna": buyer.get("nazwa"),
                "nabywca_skrocona": buyer.get("nazwa_skrocona") or buyer.get("nazwa"),
                "nabywca_adres": " ".join(filter(None, (buyer.get("ulica"), buyer.get("adres_budynek"), buyer.get("adres_lokal")))),
                "nabywca_kod": buyer.get("kod_pocztowy"), "nabywca_miasto": buyer.get("miasto"),
                "nabywca_nip": buyer.get("nip"), "nabywca_regon": buyer.get("regon"),
                "nabywca_kraj": buyer.get("kraj") or "Polska", "nabywca_email": buyer.get("adres_email"),
            }
    elif result.get("kontrahent_id"):
        buyer = get_kontrahent(int(result["kontrahent_id"]))
        source = ({
            "nabywca_pelna": buyer.get("nazwa"), "nabywca_skrocona": buyer.get("nazwa"),
            "nabywca_adres": buyer.get("adres"), "nabywca_kod": buyer.get("kod"),
            "nabywca_miasto": buyer.get("miasto"), "nabywca_nip": buyer.get("nip"),
            "nabywca_regon": buyer.get("regon"), "nabywca_kraj": buyer.get("kraj") or "Polska",
            "nabywca_email": buyer.get("email"),
        } if buyer else {})
    for key, value in source.items():
        if not result.get(key) and value:
            result[key] = value
    return result


def _escape(value) -> str:
    return html.escape(str(value or ""))


def _money(value) -> str:
    try:
        return f"{Decimal(str(value or 0)):.2f}"
    except (InvalidOperation, ValueError):
        return "0.00"


def _qr_data_url(invoice: dict) -> str:
    if not invoice.get("ksef_numer"):
        return ""
    try:
        # Jawne API działa także wtedy, gdy pakiet nie eksportuje skrótu
        # qrcode.make na najwyższym poziomie.
        from qrcode.constants import ERROR_CORRECT_M
        from qrcode.main import QRCode
        code = QRCode(version=None, error_correction=ERROR_CORRECT_M, box_size=6, border=2)
        code.add_data(ksef_url(invoice.get("ksef_numer"), invoice=invoice))
        code.make(fit=True)
        image = code.make_image(fill_color="black", back_color="white")
        output = io.BytesIO()
        image.save(output, format="PNG")
        return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        logger.exception("Nie udało się wygenerować kodu QR KSeF")
        return ""


def invoice_html(invoice: dict, positions: list[dict], *, font_family: str = "Arial", show_ksef=True) -> str:
    from app.invoices.invoice_identity import with_seller_identity
    invoice = with_seller_identity(invoice)
    frozen = invoice.get('_seller_frozen')
    seller = invoice.get('sprzedawca_nazwa', '') if frozen else invoice.get("sprzedawca_nazwa") or get_setting("faktury_sprzedawca_nazwa") or invoice.get("wystawca") or get_setting_first(
        ("wystawca_faktur", "wystawca", "faktury_wystawca"), "Biuro rachunkowe",
    )
    seller_nip = invoice.get('sprzedawca_nip', '') if frozen else invoice.get("sprzedawca_nip") or get_setting("faktury_sprzedawca_nip") or invoice.get("ksef_nip_wysylki") or ""
    seller_address = invoice.get('sprzedawca_adres', '') if frozen else invoice.get("sprzedawca_adres") or " ".join(filter(None, (
        get_setting("faktury_sprzedawca_adres"), get_setting("faktury_sprzedawca_kod"),
        get_setting("faktury_sprzedawca_miasto"),
    )))
    configured_nip = re.sub(r"\D", "", get_setting("faktury_sprzedawca_nip") or "")
    matching_seller = bool(configured_nip and configured_nip == re.sub(r"\D", "", seller_nip))
    def seller_detail(field):
        value = invoice.get("sprzedawca_" + field)
        if value is None and not frozen and (not invoice.get("_official") or matching_seller):
            value = get_setting("faktury_sprzedawca_" + field)
        return value or ""
    seller_regon, seller_country, seller_email = (seller_detail(field) for field in ("regon", "kraj", "email"))
    logo = get_setting("faktury_logo_data") or ""
    logo_html = (
        f'<img class="invoice-logo" src="{_escape(logo)}" width="176">'
        if logo.startswith("data:image/") else ""
    )
    qr = (invoice.get("_qr_data_url") or _qr_data_url(invoice)) if show_ksef else ""
    verification_url = ksef_url(invoice["ksef_numer"], invoice=invoice) if show_ksef and invoice.get("ksef_numer") else ""
    verification_html = ""
    if verification_url.startswith("https://"):
        verification_html = f'<a class="verify-link" href="{_escape(verification_url)}">Zweryfikuj fakturę w KSeF</a>'
    qr_html = (f'<img src="{_escape(qr)}" width="92" height="92">' if qr else
               '<span style="color:#8b98a5">Kod QR niedostępny</span><br>')
    buyer_address = " ".join(filter(None, (
        invoice.get("nabywca_adres"), invoice.get("nabywca_kod"), invoice.get("nabywca_miasto"),
    )))
    rows = []
    for index, item in enumerate(positions, 1):
        quantity = item.get("ilosc") or 0
        unit_net = item.get("cena_netto")
        if unit_net in (None, "", 0, 0.0) and quantity:
            try:
                unit_net = Decimal(str(item.get("netto", item.get("wartosc_netto")) or 0)) / Decimal(str(quantity))
            except (InvalidOperation, ZeroDivisionError):
                unit_net = 0
        rows.append(
            "<tr>"
            f"<td>{index}</td><td>{_escape(item.get('nazwa') or item.get('opis'))}</td>"
            f"<td class='num'>{_escape(quantity)}</td><td>{_escape(item.get('jednostka') or 'szt.')}</td>"
            f"<td class='num'>{_money(unit_net)}</td>"
            f"<td class='num'>{_escape(vat_code(item))}</td>"
            f"<td class='num'>{_money(item.get('netto', item.get('wartosc_netto')))}</td>"
            f"<td class='num'>{_money(Decimal(str(item.get('brutto', item.get('wartosc_brutto')) or 0)) - Decimal(str(item.get('netto', item.get('wartosc_netto')) or 0)))}</td>"
            f"<td class='num'>{_money(item.get('brutto', item.get('wartosc_brutto')))}</td>"
            "</tr>"
        )
    exemption_basis = str(invoice.get("podstawa_zwolnienia") or "").strip()
    exemption_html = (
        f'<div class="box extra-desc" style="margin-top:4px"><b>Podstawa zwolnienia z VAT:</b><br>'
        f'{_escape(exemption_basis)}</div>'
        if exemption_basis and any(vat_code(item) == "zw" for item in positions) else ""
    )
    document_title = {"korekta": "FAKTURA KORYGUJĄCA", "zaliczkowa": "FAKTURA ZALICZKOWA",
                      "proforma": "FAKTURA PROFORMA"}.get(invoice.get("rodzaj"), "FAKTURA VAT")
    document_number = invoice.get("numer") or "Dokument KSeF"
    amount_due = invoice.get('kwota_brutto')
    amount_label = "Razem do zapłaty"
    if invoice.get('_official_amount_to_settle') is not None:
        amount_due = invoice['_official_amount_to_settle']
        amount_label = "Do rozliczenia"
    elif invoice.get('ksef_paid_in_full') and invoice.get('rodzaj') in ('faktura', 'zaliczkowa'):
        amount_due = 0
    elif invoice.get('_official_amount_due') is not None:
        amount_due = invoice['_official_amount_due']
    elif invoice.get('dokument_zrodlowy_id'):
        from app.db.dao_payments import payments_for_invoices

        invoice_id = int(invoice['id'])
        payments = payments_for_invoices([invoice_id]).get(invoice_id, ())
        paid = sum((Decimal(str(payment['kwota'])) for payment in payments), Decimal('0'))
        amount_due = max(Decimal('0'), Decimal(str(amount_due or 0)) - paid)
    payment_method = invoice.get("sposob_zaplaty") or "Przelew"
    account = invoice.get("konto_bankowe") or ("" if invoice.get("_official") else get_setting("konto_bankowe_biura")) or ""
    ksef_date = str(invoice.get("ksef_data") or "")[:10]
    number_part = str(invoice.get("ksef_numer") or "").split("-")
    if len(number_part) >= 3 and re.fullmatch(r"\d{8}", number_part[1]):
        # Data z numeru KSeF to faktyczna data nadania; ksef_data w starszych importach bywa datą pobrania.
        ksef_date = f"{number_part[1][:4]}-{number_part[1][4:6]}-{number_part[1][6:]}"
    ksef_heading = (
        f'<div><b>Nr KSeF:</b> <span class="ksef-head">{_escape(invoice.get("ksef_numer") or "—")}</span></div>'
        f'<div><span class="label">Data przyjęcia do KSeF:</span> <b>{_escape(ksef_date or "—")}</b></div>'
    ) if show_ksef else ""
    ksef_verification = (
        f'<div class="verify-box"><table width="100%" border="0" cellspacing="0" cellpadding="0"><tr>'
        f'<td class="qr-cell" width="21%">{qr_html}</td>'
        f'<td class="verify-copy" width="79%"><b>Zweryfikuj fakturę w KSeF</b><br>'
        f'Zeskanuj kod, aby zweryfikować fakturę w KSeF.<br>'
        f'Możesz również kliknąć w poniższy link:<br>{verification_html}<br>'
        f'<span class="muted">Link kieruje do systemu Ministerstwa Finansów (KSeF).</span></td>'
        f'</tr></table></div>'
    ) if show_ksef else ""
    return f"""
    <html><head><style>
      body {{ background-color: white; font-family: '{font_family}'; font-size: {INVOICE_FONT_PT:g}pt; color: #111; margin: 4px; }}
      table {{ border-collapse: collapse; }}
      td {{ vertical-align: top; }}
      .box {{ border: 1px solid #8a8a8a; }}
      .header td {{ padding: 5px 8px; vertical-align: middle; }}
      .invoice-logo {{ display: block; }}
      .doc-title {{ font-size: 11pt; font-weight: bold; text-align: right; }}
      .doc-number {{ font-size: 12pt; font-weight: bold; text-align: right; }}
      .ksef-head {{ color: #d71920; font-size: 9.5pt; font-weight: bold; }}
      .label {{ color: #333; font-size: 10pt; }}
      .section-head {{ background: #eeeeee; font-weight: bold; padding: 4px 8px; border-bottom: 1px solid #8a8a8a; }}
      .party {{ padding: 6px 8px; line-height: 1.22; }}
      .party-name {{ font-size: 11pt; font-weight: bold; }}
      .payment td {{ padding: 4px 8px; line-height: 1.25; }}
      .items th {{ background: #eeeeee; padding: 4px 3px; font-size: 10pt; }}
      .items td {{ padding: 5px 3px; font-size: 10pt; }}
      .num {{ text-align: right; white-space: nowrap; }}
      .amount-due td {{ background: #eeeeee; padding: 6px 9px; font-size: 12pt; font-weight: bold; }}
      .extra-desc {{ font-size: {INVOICE_FONT_PT:g}pt; color: #111; padding: 6px 8px; }}
      .verify-box {{ border: 1px solid #8a8a8a; padding: 6px; page-break-inside: avoid; }}
      .qr-cell {{ text-align: center; vertical-align: middle; border-right: 1px solid #aaa; }}
      .verify-copy {{ padding-left: 12px; vertical-align: middle; line-height: 1.3; }}
      .verify-link {{ color: #0563c1; font-weight: bold; }}
      .muted {{ color: #777; font-size: 9pt; }}
    </style></head><body>
    {('<h1>ANULOWANA</h1><p>' + _escape(invoice.get('cancelled_reason')) + '</p>') if invoice.get('cancelled_at') else ''}
      <table class="box header" width="100%" border="0" cellspacing="0" cellpadding="0"><tr>
        <td width="50%">{logo_html}</td>
        <td width="50%" align="right" style="border-left:1px solid #8a8a8a"><div class="doc-number">{_escape(document_title)} nr: {_escape(document_number)}</div>
        {ksef_heading}</td>
      </tr></table>
      <table class="box" width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top:5px"><tr>
        <td width="50%" style="padding:4px 8px"><b>Data wystawienia:</b>&nbsp; {_escape(invoice.get('data_wystawienia'))}</td>
        <td width="50%" style="padding:4px 8px;border-left:1px solid #8a8a8a"><b>Data sprzedaży:</b>&nbsp; {_escape(invoice.get('data_sprzedazy'))}</td>
      </tr></table>
      <table class="box" width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top:6px">
        <tr><td class="section-head" width="50%">Sprzedawca</td><td class="section-head" width="50%" style="border-left:1px solid #8a8a8a">Nabywca</td></tr>
        <tr><td class="party"><span class="party-name">{_escape(seller)}</span><br>
        {_escape(seller_address)}<br>NIP: <b>{_escape(seller_nip)}</b><br>
        REGON: {_escape(seller_regon)}<br>Kraj: {_escape(seller_country)}<br>
        E-mail: {_escape(seller_email)}</td><td class="party" style="border-left:1px solid #8a8a8a"><span class="party-name">{_escape(invoice.get('nabywca_pelna') or invoice.get('firma_nazwa'))}</span><br>
        {_escape(buyer_address)}<br>NIP: <b>{_escape(invoice.get('nabywca_nip'))}</b><br>
        REGON: {_escape(invoice.get('nabywca_regon'))}<br>Kraj: {_escape(invoice.get('nabywca_kraj'))}<br>
        E-mail: {_escape(invoice.get('nabywca_email'))}</td>
      </tr></table>
      <table class="box payment" width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top:6px">
        <tr><td width="50%"><b>Sposób zapłaty:</b>&nbsp; {_escape(payment_method)}</td>
        <td width="50%" style="border-left:1px solid #8a8a8a"><b>Termin płatności:</b>&nbsp; {_escape(invoice.get('termin_platnosci'))}</td></tr>
        <tr><td colspan="2"><b>Numer rachunku bankowego:</b>&nbsp; {_escape(account)}</td></tr>
      </table>
      <table class="items" width="100%" border="1" cellspacing="0" cellpadding="0" style="margin-top:7px"><thead><tr>
      <th width="4%">Lp.</th><th width="25%">Nazwa towaru lub usługi</th><th width="7%">Ilość</th><th width="6%">J.m.</th>
      <th width="12%">Cena netto</th><th width="7%">VAT&nbsp;%</th><th width="13%">Wartość netto</th><th width="12%">Kwota VAT</th><th width="14%">Wartość brutto</th></tr></thead>
      <tbody>{''.join(rows)}</tbody></table>
      <div style="margin:7px 0 0 40%">{summary_html(positions, paper=True, accepted_amounts=bool(invoice.get("_official")))}</div>
      {exemption_html}
      <table class="box amount-due" width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top:7px"><tr>
        <td width="55%">{amount_label}:</td><td width="45%" align="right">{_money(amount_due)}&nbsp;PLN</td>
      </tr></table>
      {f'<div class="box extra-desc" style="margin-top:6px"><b>Uwagi:</b><br>{_escape(invoice.get("opis_dodatkowy"))}</div>' if invoice.get("opis_dodatkowy") else ''}
      {f'<div><b>Faktura korygowana:</b> {_escape(invoice.get("korygowana_faktura_numer"))}<br><b>Przyczyna:</b> {_escape(invoice.get("przyczyna_korekty"))}</div>' if invoice.get('rodzaj') == 'korekta' else ''}
      {f'<div class="ksef-bottom" style="margin-top:7px">{ksef_verification}</div>' if ksef_verification else ''}
    </body></html>
    """


@cache
def invoice_attachment_font() -> str:
    """Load the metric-compatible Arial substitute in the headless Qt process."""
    fonts = Path(__file__).with_name('fonts')
    family = 'Liberation Sans'
    for filename in ('LiberationSans-Regular.ttf', 'LiberationSans-Bold.ttf'):
        font_id = QFontDatabase.addApplicationFont(str(fonts / filename))
        if font_id < 0 or family not in QFontDatabase.applicationFontFamilies(font_id):
            raise OSError('Nie udało się wczytać czcionki PDF faktur. Zaktualizuj instalację Biuro na serwerze.')
    return family


def write_invoice_pdf(path, rendered_html, *, title="Faktura", font_family="Arial", required_text=()):
    """Validate a complete PDF before replacing an existing destination."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.pdf', delete=False) as handle:
            temporary = Path(handle.name)
        _write_invoice_pdf(temporary, rendered_html, title=title, font_family=font_family)
        try:
            with temporary.open('rb') as stream:
                if stream.read(5) != b'%PDF-':
                    raise OSError('Nie udało się wygenerować pliku PDF.')
                pages = PdfReader(stream).pages
                if not pages:
                    raise OSError('Nie udało się wygenerować pliku PDF.')
                if required_text:
                    text = ''.join(page.extract_text() or '' for page in pages)
                    readable = ''.join(normalize('NFKC', text).split())
                    if any(''.join(normalize('NFKC', value).split()) not in readable for value in required_text):
                        raise OSError('W PDF brakuje czytelnej treści faktury. Wiadomość nie została wysłana.')
        except (PdfReadError, ValueError, IndexError) as exc:
            raise OSError('Nie udało się wygenerować poprawnego pliku PDF.') from exc
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _invoice_layout_metrics():
    # Keep text and image geometry independent of physical screen/printer DPI.
    metrics = QImage(1, 1, QImage.Format.Format_ARGB32)
    dots_per_meter = round(INVOICE_LAYOUT_DPI / 0.0254)
    metrics.setDotsPerMeterX(dots_per_meter)
    metrics.setDotsPerMeterY(dots_per_meter)
    return metrics


def _layout_invoice(document, rendered_html, font_family, metrics, *, page_height=-1):
    document.documentLayout().setPaintDevice(metrics)
    font = QFont(font_family)
    font.setPointSizeF(INVOICE_FONT_PT)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    document.setDefaultFont(font)
    document.setUseDesignMetrics(True)
    document.setDocumentMargin(8)
    document.setHtml(rendered_html)
    document.setPageSize(QSizeF(INVOICE_LAYOUT_WIDTH, page_height))


def _write_invoice_pdf(path, rendered_html, *, title="Faktura", font_family="Arial"):
    """Scale the preview layout uniformly onto printable A4 pages."""
    writer = QPdfWriter(str(path))
    writer.setResolution(600)
    writer.setTitle(title)
    writer.setPageLayout(QPageLayout(
        QPageSize(QPageSize.PageSizeId.A4), QPageLayout.Orientation.Portrait,
        QMarginsF(10, 10, 10, 10), QPageLayout.Unit.Millimeter,
    ))
    metrics = _invoice_layout_metrics()
    document = QTextDocument()
    page_height = INVOICE_LAYOUT_WIDTH * writer.height() / writer.width()
    _layout_invoice(document, rendered_html, font_family, metrics, page_height=page_height)
    document.print(writer)
    del writer


class InvoicePreviewDialog(QDialog):
    def __init__(self, invoice: dict, parent=None):
        super().__init__(parent)
        self.invoice = _with_buyer_data(invoice)
        if self.invoice.get("korygowana_faktura_id"):
            from app.db.dao_invoices import get_invoice_by_id
            original = get_invoice_by_id(int(self.invoice["korygowana_faktura_id"]))
            self.invoice["korygowana_faktura_numer"] = (original or {}).get("numer")
        self.setWindowTitle(f"Podgląd faktury {invoice.get('numer') or invoice.get('id')}")
        self.resize(1150, 840)
        layout = QVBoxLayout(self)
        self.preview = QTextBrowser(self)
        self.preview.setOpenExternalLinks(True)
        self.preview.setLineWrapMode(QTextBrowser.LineWrapMode.FixedPixelWidth)
        self.preview.setLineWrapColumnOrWidth(INVOICE_LAYOUT_WIDTH)
        self._layout_metrics = _invoice_layout_metrics()
        self._font_family = invoice_attachment_font()
        # Invoice paper stays white independently of the application theme.
        self.preview.setStyleSheet("QTextBrowser { background: white; color: #111; }")
        self._render_preview()
        layout.addWidget(self.preview)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        save = QPushButton("Zapisz PDF…", self)
        save.clicked.connect(self._save_pdf)
        buttons.addButton(save, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._ksef_refresh_timer = QTimer(self)
        self._ksef_refresh_timer.setInterval(5000)
        self._ksef_refresh_timer.timeout.connect(self._refresh_ksef_identity)
        if self.invoice.get("ksef_status") in ("wysylanie", "oczekuje", "do_sprawdzenia"):
            self._ksef_refresh_timer.start()

    def _render_preview(self):
        self.html = invoice_html(self.invoice, get_invoice_positions(int(self.invoice["id"])),
                                 font_family=self._font_family, show_ksef=bool(self.invoice.get("ksef_numer")))
        _layout_invoice(self.preview.document(), self.html, self._font_family, self._layout_metrics)

    def _refresh_ksef_identity(self):
        from app.db.dao_invoices import get_invoice_by_id
        try:
            latest = get_invoice_by_id(int(self.invoice["id"]))
            if latest and latest.get("ksef_numer") and latest.get("ksef_numer") != self.invoice.get("ksef_numer"):
                for key in ("ksef_numer", "ksef_data", "ksef_nip_wysylki", "ksef_hash_faktury", "ksef_status"):
                    self.invoice[key] = latest.get(key)
                self._render_preview()
                self._ksef_refresh_timer.stop()
            elif latest and latest.get("ksef_status") == "odrzucona":
                self._ksef_refresh_timer.stop()
        except Exception:
            logger.exception("Nie udało się odświeżyć numeru KSeF w podglądzie")

    def _default_name(self) -> str:
        number = re.sub(r"[^A-Za-z0-9._-]+", "_", str(self.invoice.get("numer") or self.invoice["id"]))
        return f"Faktura_{number}.pdf"

    def _save_pdf(self):
        path, _ = QFileDialog.getSaveFileName(self, "Zapisz podgląd faktury", self._default_name(), "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        try:
            write_invoice_pdf(path, self.html, font_family=self._font_family, title=f"Faktura {self.invoice.get('numer') or self.invoice['id']}")
        except (OSError, RuntimeError) as exc:
            QMessageBox.warning(self, "PDF", f"Nie udało się zapisać pliku PDF: {exc}")
            return
        QMessageBox.information(self, "PDF", f"Zapisano:\n{path}")

