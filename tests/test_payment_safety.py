"""Import walut, storna, daty księgowania oraz ograniczenia rozliczeń."""
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from app.db.dao_conn import get_conn
from app.db.dao_global_settings import add_role, assign_role, set_role_tabs
from app.db.dao_invoices import can_access_invoice, create_manual_invoice, create_or_update_invoice, mark_exported
from app.db.dao_kontrahenci import save_kontrahent
from app.db.dao_payments import (
    PaymentError, _money, confirm_bank_payment, get_invoice_payment_summary,
    import_mt940_file, list_company_choices, list_invoice_choices, list_settlements, list_unsettled_transfers,
    parse_ing_mt940, payments_for_invoices, record_cash_payment, revert_settlement,
    suggested_invoice_ids,
)
from tests.base import DbTestCase


def statement(number="1", account="PL44105000997603123456789123", currency="PLN", direction="C",
              value_date="260907", entry_date="0908", amount="123,00"):
    return (
        f":20:STATEMENT{number}\n:25:{account}\n:28C:{number}/1\n"
        f":60F:C260901{currency}0,00\n"
        f":61:{value_date}{entry_date}{direction}{amount}NTRFREF{number}\n:86:FV/001/09/2026\n"
        f":62F:C260908{currency}123,00\n"
    ).encode()


class Mt940SafetyTests(unittest.TestCase):
    def test_ing_operation_field_keeps_advance_and_proforma_references(self):
        from app.db.dao_payments import bank_invoice_references, match_invoice_contractor

        for number in ("FZAL/001/09/2026", "PRO/001/09/2026", "FKOR/001/09/2026"):
            with self.subTest(number=number):
                raw = statement().replace(b":86:FV/001/09/2026", f":86:~00{number}~20Zaplata".encode())
                record, = parse_ing_mt940(raw)
                self.assertEqual(record["invoice_number"], number)
                self.assertIn(number, record["title"])
                existing = {"opis_surowy": record["raw_title"], "tytul": "Zaplata", "kwota": "123.00"}
                invoice = {"id": 1, "firma_id": 2, "numer": number, "balance": "123.00"}
                self.assertIn(number.replace("/", ""), bank_invoice_references([existing]))
                self.assertEqual(match_invoice_contractor(existing, [invoice])["company_key"], ("firma", 2))
                self.assertEqual(suggested_invoice_ids(existing, [invoice]), [1])

    def test_fingerprints_are_stable_for_separate_and_combined_statements(self):
        first = statement()
        second = statement("2", account="PL22105000997603123456789123", currency="EUR")
        separate = parse_ing_mt940(first) + parse_ing_mt940(second)
        combined = parse_ing_mt940(first + second)
        self.assertEqual([t["hash"] for t in separate], [t["hash"] for t in combined])
        self.assertEqual(combined[1]["currency"], "EUR")
        self.assertEqual(combined[0]["title"], "FV/001/09/2026")

    def test_booking_date_is_used_and_value_date_preserved_across_new_year(self):
        record = parse_ing_mt940(statement(value_date="261231", entry_date="0102"))[0]
        self.assertEqual(record["date"], "2027-01-02")
        self.assertEqual(record["value_date"], "2026-12-31")

    def test_unique_bank_reference_is_stable_across_overlapping_exports(self):
        original = statement().replace(b"NTRFREF1\n", b"NTRFREF1//BANK-UNIQUE\n")
        overlapping = original.replace(b":20:STATEMENT1", b":20:STATEMENT2").replace(b":28C:1/1", b":28C:2/1")
        overlapping = overlapping.replace(
            b":61:260907", b":61:2609050906C1,00NTRFOTHER//BANK-OTHER\n:86:Other\n:61:260907", 1
        )
        self.assertEqual(parse_ing_mt940(original)[0]["hash"], parse_ing_mt940(overlapping)[1]["hash"])

    def test_reversal_status_remains_distinguishable_from_incoming_payment(self):
        for direction, amount in (("C", "123.00"), ("D", "-123.00"), ("RC", "-123.00"), ("RD", "123.00")):
            with self.subTest(direction=direction):
                record = parse_ing_mt940(statement(direction=direction))[0]
                self.assertEqual(record["direction"], direction)
                self.assertEqual(record["amount"], Decimal(amount))

    def test_money_rejects_nonfinite_and_fractional_cents(self):
        for value in ("NaN", "sNaN", "Infinity", "-Infinity", "123.456"):
            with self.subTest(value=value), self.assertRaises(PaymentError):
                _money(value)
        with self.assertRaises(PaymentError):
            parse_ing_mt940(statement(amount="123,456"))

    def test_missing_currency_is_not_assumed_to_be_pln(self):
        with self.assertRaises(PaymentError):
            parse_ing_mt940(b":20:S\n:25:PL123\n:28C:1/1\n:61:260907C123,00NTRFREF\n:86:invoice")


class PaymentSafetyTests(DbTestCase):
    def invoice(self, issued=True):
        company = self.make_company()
        invoice_id = create_or_update_invoice(company, "2026-09", [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 100, "vat": 23}], 100, 123)
        if issued:
            mark_exported([invoice_id], 1)
        return invoice_id

    def transfer(self, currency="PLN", direction="C"):
        conn = get_conn()
        try:
            row = conn.execute(
                "INSERT INTO bank_transakcje(hash,data_operacji,kwota,waluta,kierunek) "
                "VALUES (%s, '2026-09-08', 123.00, %s, %s) RETURNING id",
                (uuid.uuid4().hex, currency, direction),
            ).fetchone()
            conn.commit()
            return row[0]
        finally:
            conn.close()

    def test_draft_cannot_receive_bank_or_cash_payment(self):
        invoice = self.invoice(issued=False)
        transfer = self.transfer()
        with self.assertRaises(PaymentError):
            record_cash_payment(invoice, "2026-09-07", "1.00", 1)
        with self.assertRaises(PaymentError):
            confirm_bank_payment(transfer, invoice, "1.00", 1)

    def test_foreign_and_reversed_transfers_cannot_settle_pln_invoice(self):
        invoice = self.invoice()
        for currency, direction in (("EUR", "C"), ("PLN", "RD"), ("PLN", "RC"), ("PLN", None)):
            with self.subTest(currency=currency, direction=direction):
                transfer = self.transfer(currency, direction)
                with self.assertRaises(PaymentError):
                    confirm_bank_payment(transfer, invoice, "1.00", 1)
                visible = [row['id'] for row in list_unsettled_transfers(1)]
                if direction is None:
                    self.assertIn(transfer, visible)  # visible legacy row still needs explicit confirmation
                else:
                    self.assertNotIn(transfer, visible)
        self.assertEqual(get_invoice_payment_summary(invoice, 1)["paid"], Decimal("0.00"))

    def test_partial_and_final_cash_payments_have_exact_remaining_balance(self):
        invoice = self.invoice()
        record_cash_payment(invoice, "2026-09-07", "0.10", 1)
        record_cash_payment(invoice, "2026-09-08", "0.20", 1)
        summary = get_invoice_payment_summary(invoice, 1)
        self.assertEqual(summary["balance"], Decimal("122.70"))
        self.assertIsNone(summary["paid_on"])
        record_cash_payment(invoice, "2026-09-09", "122.70", 1)
        self.assertEqual(get_invoice_payment_summary(invoice, 1)["paid_on"], "2026-09-09")
        with self.assertRaises(PaymentError):
            record_cash_payment(invoice, "2026-09-09", "0.01", 1)

    def test_importing_combined_file_does_not_duplicate_separate_imports(self):
        first, second = statement(), statement("2")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "statement.sta"
            for content in (first, second):
                path.write_bytes(content)
                self.assertEqual(import_mt940_file(str(path), 1)["new"], 1)
            path.write_bytes(first + second)
            self.assertEqual(import_mt940_file(str(path), 1), {"all": 2, "new": 0, "duplicates": 2, "own": 0})

    def test_transfers_between_own_accounts_are_skipped_on_import(self):
        a, b, external = ("44105000997603123456789123", "22105000997603123456789123",
                          "11105000997603123456789123")

        def entry(sign, amount, ref, partner):
            return (f":61:2610131013{sign}{amount}S0{ref}\n"
                    f":86:034~00XX20PRZELEW~20{ref}~32KTOS~38PL{partner}\n")

        text = (
            f":20:A\n:25:/PL{a}\n:28C:1\n:60F:C261013PLN0,00\n"
            + entry("D", "100,00", "1111", b) + entry("C", "50,00", "2222", external)
            + ":62F:C261013PLN0,00\n"
            + f":20:B\n:25:/PL{b}\n:28C:1\n:60F:C261013PLN0,00\n"
            + entry("C", "100,00", "3333", a) + ":62F:C261013PLN0,00\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "own.sta"
            path.write_bytes(text.encode("cp1250"))
            report = import_mt940_file(str(path), 1)
            self.assertEqual(report, {"all": 3, "new": 1, "duplicates": 0, "own": 2})
            conn = get_conn()
            try:
                rows = conn.execute("SELECT kwota FROM bank_transakcje").fetchall()
            finally:
                conn.close()
            self.assertEqual([Decimal(str(r[0])) for r in rows], [Decimal("50.00")])

    def test_balance_only_statement_identifies_an_own_account_on_later_imports(self):
        account = '22105000997603123456789123'
        balances = (
            f':20:BALANCES\n:25:PL{account}\n:28C:1/1\n:60F:C260901PLN0,00\n:62F:C260908PLN0,00\n'
        ).encode()
        own = statement("2").replace(b':86:FV/001/09/2026', f':86:~38PL{account}'.encode())
        labeled = statement("3").replace(b':86:FV/001/09/2026', ':86:~00PRZELEW WŁASNY'.encode('cp1250'))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'statement.sta'
            path.write_bytes(balances)
            self.assertEqual(import_mt940_file(str(path), 1), {'all': 0, 'new': 0, 'duplicates': 0, 'own': 0})
            path.write_bytes(own + labeled + statement("4", direction='RD') + statement("5") + statement("6", amount='0,00'))
            self.assertEqual(import_mt940_file(str(path), 1), {'all': 5, 'new': 1, 'duplicates': 0, 'own': 2})

    def test_receipt_becomes_ineligible_when_its_origin_is_imported_as_an_office_account(self):
        source_account = '22105000997603123456789123'
        receipt = statement().replace(b':86:FV/001/09/2026',
            f':86:034~00PRZELEW~20FV/001/09/2026~38PL{source_account}'.encode())
        balance_only = (
            f':20:OFFICE\n:25:PL{source_account}\n:28C:9\n'
            ':60F:C260901PLN0,00\n:62F:C260908PLN0,00\n'
        ).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'statement.sta'
            path.write_bytes(receipt)
            self.assertEqual(import_mt940_file(str(path), 1)['new'], 1)
            transfer = list_unsettled_transfers(1)[0]['id']
            path.write_bytes(balance_only)
            import_mt940_file(str(path), 1)
        self.assertEqual(list_unsettled_transfers(1), [])
        self.assertTrue(list_unsettled_transfers(1, include_all=True)[0]['own_transfer'])
        with self.assertRaisesRegex(PaymentError, 'własnymi rachunkami'):
            confirm_bank_payment(transfer, self.invoice(), '1.00', 1)

    def test_iban_and_nrb_reimports_match_a_fingerprint_from_an_older_release(self):
        account = '44105000997603123456789123'
        first = statement(account=f'/PL{account}').replace(b'NTRFREF1\n', b'NTRFREF1//BANK-UNIQUE\n')
        second = first.replace(f':25:/PL{account}'.encode(), f':25:{account}'.encode())
        self.assertEqual(parse_ing_mt940(first)[0]['hash'], parse_ing_mt940(second)[0]['hash'])
        legacy_identity = [f'/PL{account}', 'BANK-UNIQUE', '2026-09-07', '2026-09-08', '123.00', 'PLN', 'C']
        legacy_hash = hashlib.sha256(json.dumps(legacy_identity).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'statement.sta'
            path.write_bytes(first)
            self.assertEqual(import_mt940_file(str(path), 1)['new'], 1)
            with get_conn() as conn:
                conn.execute('UPDATE bank_transakcje SET hash = %s', (legacy_hash,))
            path.write_bytes(second)
            self.assertEqual(import_mt940_file(str(path), 1)['duplicates'], 1)
        self.assertEqual(len(list_unsettled_transfers(1)), 1)

    def test_employee_without_finance_permission_cannot_add_payment(self):
        employee = self.make_employee()
        invoice = self.invoice()
        with self.assertRaises(PermissionError):
            record_cash_payment(invoice, "2026-09-07", "1.00", employee)

    def test_settlements_list_and_revert_restores_balance_and_transfer(self):
        invoice = self.invoice()
        transfer = self.transfer()
        confirm_bank_payment(transfer, invoice, "100.00", 1)
        record_cash_payment(invoice, "2026-09-10", "23.00", 1)
        remaining = lambda: next(r["remaining"] for r in list_unsettled_transfers(1) if r["id"] == transfer)
        self.assertEqual(Decimal(str(remaining())), Decimal("23.00"))
        payments = payments_for_invoices([invoice])[invoice]
        self.assertEqual([p["sposob"] for p in payments], ["bank", "gotowka"])
        rows = list_settlements(1)
        self.assertEqual({r["faktura_id"] for r in rows}, {invoice})
        bank_row = next(r for r in rows if r["sposob"] == "bank")
        revert_settlement(bank_row["id"], 1)
        self.assertEqual(get_invoice_payment_summary(invoice, 1)["paid"], Decimal("23.00"))
        self.assertEqual(Decimal(str(remaining())), Decimal("123.00"))
        with self.assertRaises(PaymentError):
            revert_settlement(bank_row["id"], 1)
        with self.assertRaises(PermissionError):
            revert_settlement(rows[0]["id"], self.make_employee())

    def test_settlements_limit_and_invoice_module_access(self):
        employee = self.make_employee()
        role = add_role("Rozliczenia", can_view_finances=True)
        assign_role(employee, role)
        set_role_tabs(role, ["Pulpit"])
        contractor = save_kontrahent({"typ": "osoba_fizyczna", "nazwa": "Testowy Kontrahent"})
        invoice = create_manual_invoice(
            "kontrahent", contractor, [{"nazwa": "Usługa", "ilosc": 1, "cena_netto": 100, "vat": 23}],
            "2026-09-01", "2026-09-01", "2026-09-15", actor_id=1,
        )
        mark_exported([invoice], 1)
        record_cash_payment(invoice, "2026-09-08", "1.00", 1)
        record_cash_payment(invoice, "2026-09-10", "2.00", 1)
        record_cash_payment(invoice, "2026-09-10", "3.00", 1)

        with patch("app.db.dao_payments.get_conn") as connect:
            self.assertEqual(list_settlements(employee), [])
            connect.assert_not_called()

        set_role_tabs(role, ["Faktury"])
        connection = Mock(wraps=get_conn())
        with (
            patch("app.db.dao_payments.get_conn", return_value=connection),
            patch("app.db.dao_payments.can_access_invoice", wraps=can_access_invoice) as check_access,
        ):
            rows = list_settlements(employee, search="Kontrahent", limit=2, kontrahent_id=contractor)
        self.assertEqual([row["faktura_id"] for row in rows], [invoice, invoice])
        self.assertEqual([row["firma_id"] for row in rows], [None, None])
        self.assertEqual([row["kwota"] for row in rows], [Decimal("3.00"), Decimal("2.00")])
        check_access.assert_called_once_with(employee, None)
        self.assertEqual(connection.execute.call_count, 1)
        self.assertEqual(connection.execute.call_args.args[1][-1], 2)

    def test_company_choices_include_firms_without_open_invoices(self):
        company = self.make_company()
        self.assertIn(company, [row["id"] for row in list_company_choices(1)])

    def test_invoice_choice_balance_keeps_decimal_precision_for_suggestions(self):
        invoice = self.invoice(issued=False)
        conn = get_conn()
        try:
            conn.execute("UPDATE faktury SET kwota_brutto=123.33, numer='FV/DECIMAL' WHERE id=%s", (invoice,))
            conn.commit()
        finally:
            conn.close()
        mark_exported([invoice], 1)
        record_cash_payment(invoice, "2026-09-07", "100.11", 1)
        choice = next(row for row in list_invoice_choices(1) if row["id"] == invoice)
        self.assertEqual(choice["balance"], Decimal("23.22"))
        self.assertEqual(suggested_invoice_ids({"tytul": "FV/DECIMAL", "remaining": "23.22"}, [choice]), [invoice])
