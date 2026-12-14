import base64
import datetime as dt
import hashlib
import io
import json
import unittest
import zipfile
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from cryptography.x509.oid import NameOID

from app.db import dao_invoices
from app.db.dao_app_settings import get_setting
from app.db.dao_conn import get_conn
from app.db.dao_payments import get_invoice_payment_summary, record_cash_payment
from app.invoices import ksef_client, ksef_sync
from app.invoices.ksef import ksef_url
from tests.base import DbTestCase


FA3_XML = '''<?xml version="1.0" encoding="UTF-8"?>
<Faktura xmlns="http://crd.gov.pl/wzor/2025/06/25/13775/">
  <Podmiot1><DaneIdentyfikacyjne><NIP>1234567890</NIP><Nazwa>Biuro Testowe</Nazwa></DaneIdentyfikacyjne></Podmiot1>
  <Podmiot2><DaneIdentyfikacyjne><NIP>5252525252</NIP><Nazwa>Klient z KSeF SA</Nazwa></DaneIdentyfikacyjne>
    <Adres><AdresPol><KodKraju>PL</KodKraju><AdresL1>Testowa 1</AdresL1><AdresL2>00-001 Warszawa</AdresL2></AdresPol></Adres></Podmiot2>
  <Fa><KodWaluty>PLN</KodWaluty><P_1>2026-10-15</P_1><P_2>7/10/2026</P_2><P_6>2026-10-14</P_6><RodzajFaktury>VAT</RodzajFaktury>
    <P_13_1>200.00</P_13_1><P_14_1>46.00</P_14_1><P_15>246.00</P_15>
    <TerminPlatnosci><Termin>2026-10-29</Termin></TerminPlatnosci>
    <FaWiersz><NrWierszaFa>1</NrWierszaFa><P_7>Usługa z KSeF</P_7><P_8A>szt.</P_8A><P_8B>2</P_8B><P_9A>100</P_9A><P_11>200</P_11><P_12>23</P_12><P_11A>246</P_11A></FaWiersz>
  </Fa>
</Faktura>'''


def _make_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ksef-test")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1)).sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.DER)


class FakeResponse:
    def __init__(self, data=None, content=b"", status=200, headers=None):
        self._data, self.content = data, content
        self.status_code, self.ok, self.text = status, status < 400, ""
        self.headers = headers or {}

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, certificate_der, invoices):
        self.cert = certificate_der
        self.invoices = invoices
        self.calls = []
        self.encrypted = None

    def request(self, method, url, headers=None, json=None, params=None, timeout=None):
        path = url.split("/v2", 1)[1]
        self.calls.append((method, path))
        if path == "/auth/challenge":
            return FakeResponse({"challenge": "c" * 36, "timestampMs": 1700000000000})
        if path == "/security/public-key-certificates":
            return FakeResponse([{"certificate": base64.b64encode(self.cert).decode(), "usage": ["KsefTokenEncryption"]}])
        if path == "/auth/ksef-token":
            self.encrypted = json["encryptedToken"]
            assert json["contextIdentifier"] == {"type": "Nip", "value": "1234567890"}
            return FakeResponse({"referenceNumber": "R1", "authenticationToken": {"token": "tmp"}})
        if path == "/auth/R1":
            return FakeResponse({"status": {"code": 200}})
        if path == "/auth/token/redeem":
            valid = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)).isoformat()
            return FakeResponse({"accessToken": {"token": "acc", "validUntil": valid}, "refreshToken": {"token": "r"}})
        if path == "/invoices/query/metadata":
            assert headers["Authorization"] == "Bearer acc"
            return FakeResponse({"hasMore": False, "invoices": self.invoices})
        if path.startswith("/invoices/ksef/"):
            xml = FA3_XML
            if "CCCCCC" in path:
                xml = xml.replace("5252525252", "9999999999").replace("7/10/2026", "OBCA/1")
            return FakeResponse(content=xml.encode())
        raise AssertionError(path)


class RateLimitedSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def request(self, *args, **kwargs):
        self.calls += 1
        return self.responses.pop(0)


class KsefRateLimitTests(unittest.TestCase):
    def client(self, responses):
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=RateLimitedSession(responses))
        client._access_token = "access"
        client._access_valid_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
        client._sleep = mock.Mock()
        return client

    def test_download_retries_429_using_retry_after_without_reauthenticating(self):
        client = self.client([
            FakeResponse(status=429, headers={"Retry-After": "2"}),
            FakeResponse(content=b"<Faktura/>")
        ])
        self.assertEqual(client.download_invoice_xml("KSEF-1"), "<Faktura/>")
        self.assertEqual(client.http.calls, 2)
        self.assertTrue(any(call.args == (2.0,) for call in client._sleep.call_args_list))

    def test_retry_after_is_not_truncated_to_thirty_seconds(self):
        response = FakeResponse(status=429, headers={"Retry-After": "56"})
        self.assertEqual(ksef_client.KsefClient._retry_after_seconds(response, 0), 56.0)

    def test_metadata_query_retries_429_but_invoice_submission_does_not(self):
        client = self.client([
            FakeResponse(status=429),
            FakeResponse(data={"hasMore": False, "invoices": []}),
        ])
        self.assertEqual(list(client.query_invoices(dt.datetime(2026, 10, 1))), [])
        self.assertEqual(client.http.calls, 2)
        self.assertTrue(any(call.args == (1.0,) for call in client._sleep.call_args_list))

        client = self.client([FakeResponse(status=429)])
        with self.assertRaisesRegex(ksef_client.KsefError, "operacji zapisu"):
            client._request("POST", "/sessions/online/X/invoices", token="access", json={})
        self.assertEqual(client.http.calls, 1)

    def test_truncated_metadata_is_not_an_ordinary_final_page(self):
        client = self.client([
            FakeResponse(data={"hasMore": True, "invoices": [{"ksefNumber": "first"}]}),
            FakeResponse(data={"hasMore": False, "isTruncated": True, "invoices": []}),
        ])
        with self.assertRaisesRegex(ksef_client.KsefError, "obciętą listę faktur"):
            list(client.query_invoices(dt.datetime(2026, 10, 1)))

    def test_very_long_retry_after_gives_up_instead_of_waiting(self):
        client = self.client([FakeResponse(status=429, headers={"Retry-After": "300"})])
        with self.assertRaisesRegex(ksef_client.KsefError, "ograniczył zapytania na 300 s"):
            list(client.query_invoices(dt.datetime(2026, 10, 1)))
        self.assertEqual(client.http.calls, 1)
        client._sleep.assert_not_called()

    def test_short_retry_after_is_still_waited_out(self):
        client = self.client([
            FakeResponse(status=429, headers={"Retry-After": "60"}),
            FakeResponse(data={"hasMore": False, "invoices": []}),
        ])
        self.assertEqual(list(client.query_invoices(dt.datetime(2026, 10, 1))), [])
        self.assertTrue(any(call.args == (60.0,) for call in client._sleep.call_args_list))

    def test_expired_access_token_reauthenticates_and_retries_read_once(self):
        client = self.client([FakeResponse(status=401), FakeResponse(content=b"<Faktura/>")])
        client._access_valid_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)

        def relogin():
            client._access_token = "fresh"
            client._access_valid_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
            return "fresh"

        with mock.patch.object(client, "authenticate", side_effect=relogin) as auth:
            self.assertEqual(client.download_invoice_xml("KSEF-1"), "<Faktura/>")
        auth.assert_called_once()
        self.assertEqual(client.http.calls, 2)

    def test_persistent_401_is_reported_after_a_single_retry(self):
        client = self.client([FakeResponse(status=401), FakeResponse(status=401)])

        def relogin():
            client._access_token = "fresh"
            client._access_valid_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
            return "fresh"

        with mock.patch.object(client, "authenticate", side_effect=relogin):
            with self.assertRaisesRegex(ksef_client.KsefError, "401"):
                client.download_invoice_xml("KSEF-1")
        self.assertEqual(client.http.calls, 2)

    def test_401_during_write_is_not_retried(self):
        client = self.client([FakeResponse(status=401)])
        with self.assertRaisesRegex(ksef_client.KsefError, "operacji zapisu"):
            client._request("POST", "/sessions/online/X/invoices", token="access", json={})
        self.assertEqual(client.http.calls, 1)

    def test_batch_export_decrypts_and_verifies_zip_package(self):
        _private, der = _make_cert()
        key, iv = b"K" * 32, b"I" * 16
        archive_buffer = io.BytesIO()
        metadata = {"invoices": [{"ksefNumber": "KSEF-1"}]}
        with zipfile.ZipFile(archive_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("KSEF-1.xml", FA3_XML.encode("utf-8"))
            archive.writestr("_metadata.json", json.dumps(metadata).encode("utf-8"))
        raw = archive_buffer.getvalue()
        padder = PKCS7(128).padder()
        padded = padder.update(raw) + padder.finalize()
        encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
        part = {
            "ordinalNumber": 1, "partName": "part.zip.aes", "method": "GET",
            "url": "https://storage.test/part", "partSize": len(raw),
            "partHash": base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii"),
            "encryptedPartSize": len(encrypted),
            "encryptedPartHash": base64.b64encode(hashlib.sha256(encrypted).digest()).decode("ascii"),
            "expirationDate": "2026-10-30T12:00:00Z",
        }

        class ExportSession:
            def request(self, method, url, **kwargs):
                if url.endswith("/security/public-key-certificates"):
                    return FakeResponse([{
                        "certificate": base64.b64encode(der).decode("ascii"),
                        "usage": ["SymmetricKeyEncryption"], "publicKeyId": "KEY-1",
                    }])
                if url.endswith("/invoices/exports") and method == "POST":
                    return FakeResponse({"referenceNumber": "EXPORT-1"}, status=201)
                if url.endswith("/invoices/exports/EXPORT-1"):
                    return FakeResponse({"status": {"code": 200}, "package": {
                        "invoiceCount": 1, "size": len(raw), "parts": [part],
                        "isTruncated": False, "compressionType": "Zip",
                    }})
                if url == "https://storage.test/part":
                    return FakeResponse(content=encrypted)
                raise AssertionError((method, url))

        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=ExportSession())
        client._access_token = "access"
        client._access_valid_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
        with mock.patch("app.invoices.ksef_client.os.urandom", side_effect=[key, iv]):
            result = client.export_invoice_package(
                dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc),
                dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc),
            )
        self.assertEqual(result["files"]["KSEF-1"], FA3_XML.encode("utf-8"))
        self.assertEqual(result["metadata"], metadata["invoices"])


class KsefTests(DbTestCase):
    def test_token_encryption_roundtrip(self):
        key, der = _make_cert()
        encrypted = ksef_client.encrypt_token("TOKEN", 123, der)
        plain = key.decrypt(
            base64.b64decode(encrypted),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
        self.assertEqual(plain, b"TOKEN|123")

    def test_authenticate_and_sync(self):
        key, der = _make_cert()
        firma_id = self.make_company("Klient SA")
        invoice_id = dao_invoices.create_or_update_invoice(
            firma_id, "2026-10", [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 200, "vat": 23}], 200, 246
        )
        conn = get_conn()
        conn.execute("UPDATE firmy SET nip = %s WHERE id = %s", ("525-252-52-52", firma_id))
        conn.commit()
        conn.close()
        dao_invoices.set_invoice_number(invoice_id, "7/10/2026")
        dao_invoices.mark_exported([invoice_id], 1)
        record_cash_payment(invoice_id, "2026-10-20", "50.00", 1)
        session = FakeSession(der, [
            {"ksefNumber": "1234567890-20261015-AAAAAA-BB", "invoiceNumber": "7/10/2026", "grossAmount": 123.0,
             "buyer": {"identifier": {"type": "Nip", "value": "5252525252"}}},
            {"ksefNumber": "1234567890-20261015-CCCCCC-DD", "invoiceNumber": "OBCA/1", "grossAmount": 123.0,
             "buyer": {"identifier": {"type": "Nip", "value": "9999999999"}}},
        ])
        client = ksef_client.KsefClient("123-456-78-90", "TOKEN", "test", session=session)
        result = ksef_sync.sync_issued_invoices(dt.datetime(2026, 10, 1), dt.datetime(2026, 10, 30), client=client)
        self.assertEqual(result["dopasowane"], ["1234567890-20261015-AAAAAA-BB"])
        self.assertEqual(result["niedopasowane"], ["OBCA/1 — brak firmy o NIP-ie nabywcy"])
        self.assertEqual(result["niedopasowane_szczegoly"][0]["invoice_number"], "OBCA/1")
        row = dao_invoices.get_invoice_by_id(invoice_id)
        self.assertEqual(row["ksef_numer"], "1234567890-20261015-AAAAAA-BB")
        # Dane lokalnej faktury pozostają bez zmian; z KSeF dopisywane są tylko identyfikatory.
        self.assertEqual(row["kwota_netto"], 200.0)
        self.assertEqual(row["kwota_brutto"], 246.0)
        self.assertEqual(str(row["ksef_data"])[:10], "2026-10-15")
        self.assertEqual(row["ksef_nip_wysylki"], "1234567890")
        self.assertTrue(row["ksef_hash_faktury"])
        self.assertEqual(
            row["ksef_hash_faktury"],
            base64.b64encode(hashlib.sha256(FA3_XML.encode("utf-8")).digest()).decode("ascii"),
        )
        self.assertTrue(ksef_url(row["ksef_numer"], invoice=row).startswith(
            "https://qr.ksef.mf.gov.pl/invoice/1234567890/"
        ))
        self.assertEqual(dao_invoices.get_invoice_positions(invoice_id)[0]["nazwa"], "Usługa")
        self.assertEqual(get_invoice_payment_summary(invoice_id, 1)["paid"], 50)
        self.assertEqual(result["zaktualizowane"], ["1234567890-20261015-AAAAAA-BB"])
        self.assertEqual(client.download_invoice_xml("X"), FA3_XML)

        action, manual_id = ksef_sync.assign_downloaded_invoice(
            result["niedopasowane_szczegoly"][0]["data"],
            result["niedopasowane_szczegoly"][0]["ksef_number"], firma_id,
        )
        self.assertEqual(action, "utworzone")
        self.assertEqual(dao_invoices.get_invoice_by_id(manual_id)["firma_id"], firma_id)

    def test_sync_creates_invoice_for_company_matched_only_by_nip(self):
        _key, der = _make_cert()
        firma_id = self.make_company("Lokalna nazwa", nip="525-252-52-52")
        session = FakeSession(der, [{
            "ksefNumber": "1234567890-20261015-AAAAAA-BB", "invoiceNumber": "7/10/2026",
            "buyer": {"identifier": {"type": "Nip", "value": "5252525252"}},
        }])
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=session)
        progress = []
        result = ksef_sync.sync_month(
            "2026-10", client=client,
            progress=lambda done, total, text: progress.append((done, total, text)),
        )
        self.assertEqual(result["utworzone"], ["1234567890-20261015-AAAAAA-BB"])
        self.assertIn((0, 1, "Znaleziono 1 faktur sprzedaży w KSeF"), progress)
        self.assertEqual(progress[-1][:2], (1, 1))
        rows = dao_invoices.list_invoices(1, True, "2026-10", firma_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["numer"], "7/10/2026")
        self.assertEqual(rows[0]["kwota_brutto"], 246.0)

        # Ponowne uruchomienie pobiera listę, ale nie pobiera ponownie XML-a
        # dokumentu już zapisanego lokalnie. Powtórzona metadana także jest
        # deduplikowana po numerze KSeF.
        repeated = [{
            "ksefNumber": "1234567890-20261015-AAAAAA-BB", "invoiceNumber": "7/10/2026",
            "buyer": {"identifier": {"type": "Nip", "value": "5252525252"}},
        }] * 2
        session = FakeSession(der, repeated)
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=session)
        resumed = ksef_sync.sync_month("2026-10", client=client)
        self.assertEqual(resumed["znalezione"], 1)
        self.assertEqual(resumed["pominiete"], ["1234567890-20261015-AAAAAA-BB"])
        self.assertFalse(any(path.startswith("/invoices/ksef/") for _method, path in session.calls))

    def test_sync_creates_invoice_for_contractor_matched_by_nip(self):
        from app.db.dao_conn import get_conn
        _key, der = _make_cert()
        conn = get_conn()
        kid = conn.execute(
            "INSERT INTO kontrahenci (typ, nazwa, nip) VALUES ('firma', 'ENIGMA', '5252525252') RETURNING id"
        ).fetchone()[0]
        conn.commit()
        conn.close()
        session = FakeSession(der, [{
            "ksefNumber": "1234567890-20261015-EEEEEE-FF", "invoiceNumber": "9/10/2026",
            "buyer": {"identifier": {"type": "Nip", "value": "5252525252"}},
        }])
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=session)
        result = ksef_sync.sync_month("2026-10", client=client)
        self.assertEqual(result["utworzone"], ["1234567890-20261015-EEEEEE-FF"])
        conn = get_conn()
        row = conn.execute(
            "SELECT firma_id, kontrahent_id FROM faktury WHERE numer = '7/10/2026'"
        ).fetchone()
        conn.close()
        self.assertEqual((row[0], row[1]), (None, kid))

    def test_sync_does_not_import_when_buyer_nip_is_not_a_unique_company(self):
        _key, der = _make_cert()
        self.make_company("Pierwsza", nip="5252525252")
        self.make_company("Druga", nip="525-252-52-52")
        session = FakeSession(der, [{"ksefNumber": "KSEF-1", "invoiceNumber": "7/10/2026"}])
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=session)
        result = ksef_sync.sync_month("2026-10", client=client)
        self.assertEqual(result["dopasowane"], [])
        self.assertIn("kilka firm ma ten sam NIP", result["niedopasowane"][0])

    def test_sync_uses_one_export_package_for_a_larger_set(self):
        _key, der = _make_cert()
        firma_id = self.make_company("Lokalna nazwa", nip="5252525252")
        metadata = [{
            "ksefNumber": "1234567890-20261015-AAAAAA-BB", "invoiceNumber": "7/10/2026",
            "buyer": {"identifier": {"type": "Nip", "value": "5252525252"}},
        }]
        session = FakeSession(der, metadata)
        client = ksef_client.KsefClient("1234567890", "TOKEN", "test", session=session)
        with mock.patch.object(ksef_sync, "BATCH_EXPORT_THRESHOLD", 0), \
             mock.patch.object(client, "export_invoice_package", return_value={
                 "files": {"1234567890-20261015-AAAAAA-BB": FA3_XML.encode("utf-8")},
                 "metadata": metadata, "reference": "EXPORT-1",
             }) as export:
            result = ksef_sync.sync_month("2026-10", client=client)
        export.assert_called_once()
        self.assertEqual(result["utworzone"], ["1234567890-20261015-AAAAAA-BB"])
        self.assertFalse(any(path.startswith("/invoices/ksef/") for _method, path in session.calls))
        self.assertEqual(dao_invoices.list_invoices(1, True, "2026-10", firma_id)[0]["numer"], "7/10/2026")

    def test_filtered_sync_downloads_only_selected_xml_over_bulk_threshold(self):
        self.make_company("Filtered KSeF", nip="5252525252")
        number = "1234567890-20261015-AAAAAA-BB"
        client = mock.Mock()
        client.query_invoices.return_value = [
            {"ksefNumber": number, "buyer": {"identifier": {"value": "5252525252"}}},
            {"ksefNumber": "1234567890-20261015-CCCCCC-DD", "buyer": {"identifier": {"value": "9999999999"}}},
        ]
        client.download_invoice_bytes.return_value = FA3_XML.encode()
        with mock.patch.object(ksef_sync, "BATCH_EXPORT_THRESHOLD", 0):
            result = ksef_sync.sync_month("2026-10", client=client, buyer_nip="5252525252")
        self.assertEqual(result["utworzone"], [number])
        client.download_invoice_bytes.assert_called_once_with(number)
        client.export_invoice_package.assert_not_called()

    def test_scheduled_and_manual_import_keep_advance_invoice_type(self):
        company = self.make_company("Zaliczka KSeF", nip="5252525252")
        number = "1234567890-20261015-AAAAAA-BB"
        advance_xml = (FA3_XML.replace("<RodzajFaktury>VAT</RodzajFaktury>", "<RodzajFaktury>ZAL</RodzajFaktury>")
                       .replace("<TerminPlatnosci>", "<Platnosc><TerminPlatnosci>")
                       .replace("</TerminPlatnosci>", "</TerminPlatnosci></Platnosc>"))
        client = mock.Mock()
        client.query_invoices.return_value = [{"ksefNumber": number, "invoiceNumber": "7/10/2026"}]
        client.download_invoice_bytes.return_value = advance_xml.encode()
        result = ksef_sync.sync_month("2026-10", client=client)
        self.assertEqual(result["utworzone"], [number])
        imported, = dao_invoices.list_invoices(1, True, "2026-10", company)
        self.assertEqual(imported["rodzaj"], "zaliczkowa")
        self.assertEqual(imported["termin_platnosci"], "2026-10-29")

        manual_xml = advance_xml.replace("7/10/2026", "8/10/2026")
        action, invoice_id = ksef_sync.assign_downloaded_invoice(
            ksef_sync.parse_fa3_invoice(manual_xml), "1234567890-20261015-CCCCCC-DD", company_id=company,
        )
        self.assertEqual(action, "utworzone")
        self.assertEqual(dao_invoices.get_invoice_by_id(invoice_id)["rodzaj"], "zaliczkowa")

    def test_import_keeps_buyer_email_and_rejects_unsupported_manual_assignment(self):
        from app.invoices.invoice_delivery import delivery_plan

        company = self.make_company("Kontakt z KSeF", nip="5252525252")
        number = "1234567890-20261015-AAAAAA-BB"
        xml = FA3_XML.replace('</Podmiot2>', '<DaneKontaktowe><Email>xml@example.com</Email></DaneKontaktowe></Podmiot2>')
        unsupported = ksef_sync.parse_fa3_invoice(xml.replace('<KodWaluty>PLN', '<KodWaluty>EUR'))
        with self.assertRaises(ksef_client.KsefError):
            ksef_sync.assign_downloaded_invoice(unsupported, number, company_id=company)
        action, invoice_id = ksef_sync.assign_downloaded_invoice(
            ksef_sync.parse_fa3_invoice(xml), number, company_id=company,
        )
        self.assertEqual(action, 'utworzone')
        self.assertEqual(delivery_plan([invoice_id], 1)[0]['recipients'], ['xml@example.com'])
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET nabywca_email='local@example.com' WHERE id=%s", (invoice_id,))
        ksef_sync.assign_downloaded_invoice(ksef_sync.parse_fa3_invoice(xml), number, company_id=company)
        self.assertEqual(delivery_plan([invoice_id], 1)[0]['recipients'], ['local@example.com'])

    def test_import_does_not_invent_a_deadline_and_uses_the_last_of_multiple_dates(self):
        from app.services.email_reminders import _candidates

        company = self.make_company("Terminy KSeF", nip="5252525252", adres_email="client@example.com")
        dated = "<TerminPlatnosci><Termin>2026-10-29</Termin></TerminPlatnosci>"
        undated_xml = FA3_XML.replace(dated, "")
        number = "1234567890-20261015-AAAAAA-BB"
        _, invoice_id = ksef_sync.assign_downloaded_invoice(ksef_sync.parse_fa3_invoice(undated_xml), number, company_id=company)
        self.assertIsNone(dao_invoices.get_invoice_by_id(invoice_id)["termin_platnosci"])
        with get_conn() as conn:
            self.assertIsNone(next(_candidates(conn, 'payments', dt.datetime(2026, 10, 29), invoice_id), None))

        # Older builds saved P_1 when XML did not contain a payment date.
        with get_conn() as conn:
            conn.execute("UPDATE faktury SET termin_platnosci=data_wystawienia WHERE id=%s", (invoice_id,))
        ksef_sync.assign_downloaded_invoice(ksef_sync.parse_fa3_invoice(undated_xml), number, company_id=company)
        self.assertIsNone(dao_invoices.get_invoice_by_id(invoice_id)["termin_platnosci"])

        with get_conn() as conn:
            conn.execute("UPDATE faktury SET termin_platnosci='2026-11-03' WHERE id=%s", (invoice_id,))
        ksef_sync.assign_downloaded_invoice(ksef_sync.parse_fa3_invoice(undated_xml), number, company_id=company)
        self.assertEqual(dao_invoices.get_invoice_by_id(invoice_id)["termin_platnosci"], "2026-11-03")

        schedule = f"<Platnosc>{dated}{dated.replace('2026-10-29', '2026-11-29')}</Platnosc>"
        parsed = ksef_sync.parse_fa3_invoice(FA3_XML.replace(dated, schedule))
        self.assertEqual(parsed["due_date"], "2026-11-29")
        self.assertEqual(parsed["payment_terms"], "2026-10-29, 2026-11-29")

    def test_sync_and_manual_import_respect_the_trash(self):
        company = self.make_company('KSeF kosz', nip='5252525252')
        number = '1234567890-20261015-AAAAAA-BB'
        data = ksef_sync.parse_fa3_invoice(FA3_XML)
        _, invoice_id = ksef_sync._upsert_downloaded_invoice(data, number)
        dao_invoices.trash_invoice(invoice_id, 1)
        archived, = dao_invoices.list_trashed_invoices(1)
        client = mock.Mock()
        client.query_invoices.return_value = [{'ksefNumber': number, 'invoiceNumber': data['number']}]
        for force in (False, True):
            result = ksef_sync.sync_issued_invoices(dt.datetime(2026, 10, 1), dt.datetime(2026, 11, 1),
                                                    client=client, force=force)
            self.assertEqual(result['pominiete'], [number])
            self.assertEqual(result['utworzone'], [])
        client.download_invoice_bytes.assert_not_called()
        self.assertEqual(ksef_sync.assign_downloaded_invoice(data, number, company_id=company), ('w_koszu', 0))
        self.assertEqual(dao_invoices.restore_trashed_invoice(archived['id'], 1), invoice_id)

    def test_correction_imported_first_links_when_its_exact_original_arrives(self):
        self.make_company('KSeF korekty', nip='5252525252')
        original_number = '1234567890-20261015-AAAAAA-BB'
        correction_number = '1234567890-20261015-CCCCCC-DD'
        correction_xml = (FA3_XML.replace('7/10/2026', 'KOR/7/10/2026')
                          .replace('<RodzajFaktury>VAT</RodzajFaktury>',
                                   '<RodzajFaktury>KOR</RodzajFaktury><DaneFaKorygowanej>'
                                   '<DataWystFaKorygowanej>2026-10-15</DataWystFaKorygowanej>'
                                   '<NrFaKorygowanej>7/10/2026</NrFaKorygowanej>'
                                   f'<NrKSeFFaKorygowanej>{original_number}</NrKSeFFaKorygowanej>'
                                   '</DaneFaKorygowanej>'))
        correction = ksef_sync.parse_fa3_invoice(correction_xml)
        correction["invoice_hash"] = base64.b64encode(hashlib.sha256(correction_xml.encode()).digest()).decode()
        _, correction_id = ksef_sync._upsert_downloaded_invoice(correction, correction_number)
        self.assertIsNone(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'])
        _, original_id = ksef_sync._upsert_downloaded_invoice(ksef_sync.parse_fa3_invoice(FA3_XML), original_number)
        self.assertEqual(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'], original_id)

        dao_invoices.trash_invoice(original_id, 1)
        self.assertIsNone(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'])
        original_entry, = dao_invoices.list_trashed_invoices(1)
        dao_invoices.restore_trashed_invoice(original_entry['id'], 1)
        self.assertEqual(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'], original_id)

        # Both documents can also be restored when the correction is restored first.
        dao_invoices.trash_invoice(correction_id, 1)
        dao_invoices.trash_invoice(original_id, 1)
        entries = {row['faktura_id']: row['id'] for row in dao_invoices.list_trashed_invoices(1)}
        dao_invoices.restore_trashed_invoice(entries[correction_id], 1)
        self.assertIsNone(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'])
        dao_invoices.restore_trashed_invoice(entries[original_id], 1)
        self.assertEqual(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'], original_id)

        # Repair a link lost by a previous version before skipping the existing XML.
        with get_conn() as conn:
            conn.execute('UPDATE faktury SET korygowana_faktura_id = NULL WHERE id = %s', (correction_id,))
        self.assertEqual(ksef_sync._already_imported_ksef_numbers([correction_number]), {correction_number})
        self.assertEqual(dao_invoices.get_invoice_by_id(correction_id)['korygowana_faktura_id'], original_id)

    def test_import_keeps_unnumbered_draft_with_same_amount_separate(self):
        company = self.make_company("KSeF identity", nip="5252525252")
        draft_id = dao_invoices.create_manual_invoice(
            "firma", company, [{"nazwa": "Inna usługa", "ilosc": 1, "cena_netto": 200, "vat": 23}],
            "2026-10-15", "2026-10-15", "2026-10-31",
        )
        official = "1234567890-20261015-AAAAAA-BB"
        data = ksef_sync.parse_fa3_invoice(FA3_XML)
        draft = dao_invoices.get_invoice_by_id(draft_id)
        self.assertEqual(draft["kwota_brutto"], data["gross"])
        action, imported = ksef_sync._upsert_downloaded_invoice(data, official)
        self.assertEqual(action, "utworzone")
        self.assertNotEqual(imported, draft_id)
        self.assertFalse(dao_invoices.get_invoice_by_id(draft_id)["eksportowana"])
        self.assertIsNone(dao_invoices.get_invoice_by_id(draft_id)["ksef_numer"])
        self.assertEqual(dao_invoices.get_invoice_by_id(imported)["ksef_numer"], official)

    def test_import_rejects_mismatched_amounts_without_issuing_the_draft(self):
        company = self.make_company("KSeF amounts", nip="5252525252")
        draft = dao_invoices.create_or_update_invoice(
            company, '2026-10', [{'nazwa': 'Usługa', 'ilosc': 1, 'cena_netto': 100, 'vat': 23}], 100, 123,
        )
        dao_invoices.set_invoice_number(draft, '7/10/2026')
        number = '1234567890-20261015-AAAAAA-BB'
        client = mock.Mock()
        client.query_invoices.return_value = [{'ksefNumber': number, 'invoiceNumber': '7/10/2026'}]
        client.download_invoice_bytes.return_value = FA3_XML.encode()
        result = ksef_sync.sync_month('2026-10', client=client)
        self.assertEqual(result['dopasowane'], [])
        self.assertIn('kwoty w KSeF różnią się', result['niedopasowane'][0])
        self.assertEqual(ksef_sync.assign_downloaded_invoice(ksef_sync.parse_fa3_invoice(FA3_XML), number,
                                                           company_id=company), ('rozbieznosc_kwot', 0))
        invoice = dao_invoices.get_invoice_by_id(draft)
        self.assertFalse(invoice['eksportowana'])
        self.assertIsNone(invoice['ksef_numer'])
        self.assertEqual(invoice['kwota_brutto'], 123.0)

    def test_failed_invoice_download_does_not_skip_the_next_document(self):
        self.make_company("KSeF downloads", nip="5252525252")
        first, second = '1234567890-20261015-AAAAAA-BB', '1234567890-20261015-CCCCCC-DD'
        client = mock.Mock()
        client.query_invoices.return_value = [{'ksefNumber': first}, {'ksefNumber': second}]
        client.download_invoice_bytes.side_effect = [ksef_client.KsefError('Unavailable'), FA3_XML.encode()]
        result = ksef_sync.sync_month('2026-10', client=client)
        self.assertEqual(result['utworzone'], [second])
        self.assertEqual(client.download_invoice_bytes.call_args_list, [mock.call(first), mock.call(second)])
        self.assertIn(first, result['niedopasowane'][0])

    def test_import_never_reuses_a_different_number_or_overwrites_ksef_identity(self):
        company = self.make_company("KSeF identity", nip="5252525252")
        existing = dao_invoices.create_or_update_invoice(
            company, "2026-10", [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 100, "vat": 23}], 100, 123,
        )
        dao_invoices.set_invoice_number(existing, "FV/OTHER")
        dao_invoices.mark_exported([existing], 1)
        official = "1234567890-20261015-AAAAAA-BB"
        data = ksef_sync.parse_fa3_invoice(FA3_XML)
        action, imported = ksef_sync._upsert_downloaded_invoice(data, official)
        self.assertEqual(action, "utworzone")
        self.assertNotEqual(imported, existing)
        self.assertIsNone(dao_invoices.get_invoice_by_id(existing)["ksef_numer"])
        self.assertEqual(ksef_sync._upsert_downloaded_invoice(data, "1234567890-20261015-CCCCCC-DD"),
                         ("niejednoznaczna_faktura", 0))
        self.assertEqual(dao_invoices.get_invoice_by_id(imported)["ksef_numer"], official)

    def test_imports_correction_and_links_it_to_original_invoice(self):
        firma_id = self.make_company("Klient korekty", nip="5252525252")
        original_id = dao_invoices.create_or_update_invoice(
            firma_id, "2026-09",
            [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 100, "vat": 23}], 100, 123,
        )
        conn = get_conn()
        conn.execute("UPDATE faktury SET numer = %s WHERE id = %s", ("FV/09/2026", original_id))
        conn.commit()
        conn.close()
        correction_xml = (FA3_XML
            .replace("7/10/2026", "KOR/1/10/2026")
            .replace("<RodzajFaktury>VAT</RodzajFaktury>",
                     "<RodzajFaktury>KOR</RodzajFaktury><PrzyczynaKorekty>Rabat</PrzyczynaKorekty>"
                     "<DaneFaKorygowanej><NrFaKorygowanej>FV/09/2026</NrFaKorygowanej></DaneFaKorygowanej>"))
        data = ksef_sync.parse_fa3_invoice(correction_xml)
        data["invoice_hash"] = base64.b64encode(hashlib.sha256(correction_xml.encode()).digest()).decode()
        action, correction_id = ksef_sync._upsert_downloaded_invoice(data, "1234567890-20261015-KOREKTA-AA")
        self.assertEqual(action, "utworzone")
        correction = dao_invoices.get_invoice_by_id(correction_id)
        self.assertEqual(correction["rodzaj"], "korekta")
        self.assertEqual(correction["korygowana_faktura_id"], original_id)
        self.assertEqual(correction["przyczyna_korekty"], "Rabat")

    def test_nan_ksef_number_is_cleared_instead_of_matching_another_invoice(self):
        firma_id = self.make_company("Klient NaN", nip="5252525252")
        invoice_id = dao_invoices.create_or_update_invoice(
            firma_id, "2026-10", [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 10, "vat": 23}], 10, 12.3,
        )
        dao_invoices.set_ksef_number(invoice_id, "NaN")
        self.assertIsNone(dao_invoices.get_invoice_by_id(invoice_id)["ksef_numer"])
        self.assertEqual(ksef_sync._valid_ksef_number(float("nan")), "")

    def test_imports_multiple_ksef_invoices_for_one_company_and_month(self):
        firma_id = self.make_company("Klient wielu faktur", nip="5252525252")
        for suffix in ("AA", "BB"):
            xml = FA3_XML.replace("7/10/2026", f"FV/{suffix}/10/2026")
            data = ksef_sync.parse_fa3_invoice(xml)
            data["invoice_hash"] = base64.b64encode(hashlib.sha256(xml.encode()).digest()).decode()
            action, _invoice_id = ksef_sync._upsert_downloaded_invoice(
                data, f"1234567890-20261015-{suffix}AAAA-BB",
            )
            self.assertEqual(action, "utworzone")
        rows = dao_invoices.list_invoices(1, True, "2026-10", firma_id)
        self.assertEqual({row["numer"] for row in rows}, {"FV/AA/10/2026", "FV/BB/10/2026"})

    def test_exact_ksef_number_has_priority_over_another_local_invoice_number(self):
        firma_id = self.make_company("Klient priorytetu", nip="5252525252")
        positions = [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 200, "vat": 23}]
        exact_id = dao_invoices.create_or_update_invoice(firma_id, "2026-09", positions, 200, 246)
        other_id = dao_invoices.create_or_update_invoice(firma_id, "2026-10", positions, 200, 246)
        conn = get_conn()
        conn.execute("UPDATE faktury SET numer=%s, ksef_numer=%s WHERE id=%s",
                     ("7/10/2026", "1234567890-20261015-PRIORYTET-AA", exact_id))
        conn.execute("UPDATE faktury SET numer=%s WHERE id=%s", ("7/10/2026", other_id))
        conn.commit()
        conn.close()
        data = ksef_sync.parse_fa3_invoice(FA3_XML)
        action, updated_id = ksef_sync._upsert_downloaded_invoice(
            data, "1234567890-20261015-PRIORYTET-AA",
        )
        self.assertEqual((action, updated_id), ("zaktualizowane", exact_id))

    def test_update_from_ksef_does_not_collide_with_automatic_invoice_for_target_month(self):
        firma_id = self.make_company("Klient zmiany miesiąca", nip="5252525252")
        positions = [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 200, "vat": 23}]
        dao_invoices.create_or_update_invoice(firma_id, "2026-10", positions, 200, 246)
        old_id = dao_invoices.create_or_update_invoice(firma_id, "2026-09", positions, 200, 246)
        conn = get_conn()
        conn.execute("UPDATE faktury SET numer = %s WHERE id = %s", ("7/10/2026", old_id))
        conn.commit()
        conn.close()

        data = ksef_sync.parse_fa3_invoice(FA3_XML)
        data["invoice_hash"] = base64.b64encode(hashlib.sha256(FA3_XML.encode()).digest()).decode()
        action, updated_id = ksef_sync._upsert_downloaded_invoice(
            data, "1234567890-20261015-ZMIANAMIESIACA-AA",
        )

        self.assertEqual((action, updated_id), ("zaktualizowane", old_id))
        updated = dao_invoices.get_invoice_by_id(old_id)
        self.assertEqual(updated["miesiac"], "2026-09")
        self.assertEqual(updated["ksef_numer"], "1234567890-20261015-ZMIANAMIESIACA-AA")

    def test_credentials_are_stored_encrypted(self):
        ksef_sync.save_ksef_credentials("123-456-78-90", "SEKRET", "test")
        self.assertFalse(ksef_sync.is_configured())  # token nie zastępuje wymaganego certyfikatu
        self.assertNotIn("SEKRET", get_setting(ksef_sync.TOKEN_KEY))
        self.assertEqual(get_setting(ksef_sync.NIP_KEY), "1234567890")


class KsefWorkerReportingTests(unittest.TestCase):
    def test_unmatched_invoices_make_successful_downloads_partial(self):
        from app.worker import ksef_import_job
        with mock.patch.object(ksef_sync, 'is_configured', return_value=True), \
             mock.patch.object(ksef_sync, 'sync_month', side_effect=[
                 {'niedopasowane': ['Wymaga przypisania']}, {'niedopasowane': []},
             ]):
            result = ksef_import_job()
        self.assertEqual(result['mode'], 'partial')
        self.assertEqual(list(result['unmatched_by_month'].values()), [1, 0])

    def test_failed_previous_month_does_not_stop_the_current_month(self):
        from app.worker import ksef_import_job
        with mock.patch.object(ksef_sync, 'is_configured', return_value=True), \
                mock.patch.object(ksef_sync, 'sync_month', side_effect=[
                    ksef_client.KsefError('Unavailable'), {'niedopasowane': []},
                ]) as sync:
            result = ksef_import_job()
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(result['mode'], 'partial')
        self.assertEqual(result['failed_months'], [sync.call_args_list[0].args[0]])


if __name__ == "__main__":
    unittest.main()
