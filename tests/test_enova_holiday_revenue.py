"""Annual PIT amounts matched to the owner, with uncertain evidence kept open."""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from app.integrations.enova.holiday_revenue import annual_limit, income_suggestion, read_revenue, revenue_by_person

NIP = '1112223344'
SPOUSE = '2223334455'


def pit(form, revision, year, fields, *, correction=False, date='2026-03-20T12:00:00+01:00',
        accepted=True, spouse=''):
    subjects = f'<Podmiot1><OsobaFizyczna><etd:NIP>{NIP}</etd:NIP></OsobaFizyczna></Podmiot1>'
    if spouse:
        subjects += f'<Podmiot2><OsobaFizyczna><etd:NIP>{spouse}</etd:NIP></OsobaFizyczna></Podmiot2>'
    positions = ''.join(f'<P_{key}>{value}</P_{key}>' for key, value in fields.items())
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Deklaracja xmlns="http://crd.gov.pl/wzor/2024/10/29/13559/" xmlns:etd="urn:fixture">'
        f'<Naglowek><KodFormularza>{form}</KodFormularza><WariantFormularza>{revision}</WariantFormularza>'
        f'<CelZlozenia>{2 if correction else 1}</CelZlozenia><Rok>{year}</Rok></Naglowek>'
        f'{subjects}<PozycjeSzczegolowe>{positions}</PozycjeSzczegolowe></Deklaracja>'
    )
    return {'tax_year': year, 'declaration_xml': xml, 'accepted_at': date, 'accepted': accepted}


class EnovaHolidayRevenueTests(TestCase):
    def test_reads_owner_accounting_records_for_missing_pit_years(self):
        ledger = [
            {'nip': NIP, 'tax_year': 2024, 'revenue': Decimal('100.00')},
            {'nip': NIP, 'tax_year': 2025, 'revenue': Decimal('80000.50')},
            {'nip': SPOUSE, 'tax_year': 2025, 'revenue': Decimal('100000.00')},
            {'nip': SPOUSE, 'tax_year': 2025, 'revenue': Decimal('100001.00')},
            {'nip': '3334445556', 'tax_year': 2025, 'revenue': Decimal('50000.00')},
        ]
        with patch('app.integrations.enova.holiday_revenue.fetch_counts',
                   side_effect=[[pit('PIT-36', 31, 2024, {87: 90000})], ledger]) as fetch:
            data = read_revenue({}, {'nip': NIP}, {NIP, SPOUSE}, [2024, 2025])
        self.assertEqual([item.kwargs['result_kind'] for item in fetch.call_args_list], ['holiday_revenue', 'holiday_ledger'])
        self.assertEqual(data[NIP]['2024'], {'PIT-36': {'amount': '90000', 'complete': True}})
        self.assertEqual(data[NIP]['2025']['Ewidencja Enovy'],
                         {'amount': '80000.50', 'complete': False, 'accounting_evidence': True})
        self.assertIsNone(data[SPOUSE]['2025']['Ewidencja Enovy']['amount'])
        self.assertNotIn('3334445556', data)
        self.assertIsNone(income_suggestion(data[SPOUSE], [2024, 2025], Decimal(100000)))

    def test_reads_business_revenue_for_each_spouse_and_excludes_costs_and_private_rent(self):
        rows = [
            pit('PIT-36', 31, 2024, {87: 90000, 88: 12000, 75: 500, 145: 130000, 76: 700}, spouse=SPOUSE),
            pit('PIT-28', 27, 2025, {35: 35000, 45: 2000, 25: 300, 48: 24000}),
        ]
        data = revenue_by_person(rows, {NIP, SPOUSE, '3334445556'}, [2024, 2025])
        self.assertEqual(data[NIP]['2024']['PIT-36'], {'amount': '90500', 'complete': True})
        self.assertEqual(data[SPOUSE]['2024']['PIT-36'], {'amount': '130700', 'complete': True})
        self.assertEqual(data[NIP]['2025']['PIT-28'], {'amount': '37300', 'complete': True})
        self.assertEqual(data['3334445556'], {})

    def test_selects_later_accepted_correction_but_keeps_pending_and_special_attachments_open(self):
        original = pit('PIT-36L', 21, 2025, {28: 20000, 29: 4000})
        correction = pit('PIT-36L', 21, 2025, {28: 21000, 23: 600}, correction=True,
                         date='2026-03-21T12:00:00+01:00')
        pending = pit('PIT-36L', 21, 2025, {28: 22000}, correction=True, accepted=False, date=None)
        special = pit('PIT-36L', 20, 2024, {28: 12000, 177: 1})
        data = revenue_by_person([correction, original], {NIP}, [2025])[NIP]
        self.assertEqual(data['2025']['PIT-36L'], {'amount': '21600', 'complete': True})
        data = revenue_by_person([correction, original, pending, special], {NIP}, [2024, 2025])[NIP]
        self.assertEqual(data['2024']['PIT-36L'], {'amount': '12000', 'complete': False})
        self.assertEqual(data['2025']['PIT-36L'], {'amount': '21600', 'complete': False})
        self.assertIsNone(income_suggestion(data, [2024, 2025], Decimal(100000)))

    def test_matches_year_and_never_treats_unknown_or_ambiguous_values_as_zero(self):
        rows = [
            pit('PIT-36', 32, 2024, {87: 7000}),
            pit('PIT-36', 32, 2025, {87: 9000}),
            pit('PIT-36', 32, 2025, {87: 9900}, date='2026-04-20T12:00:00+01:00'),
        ]
        data = revenue_by_person(rows, {NIP}, [2024, 2025])[NIP]
        self.assertEqual(data['2024']['PIT-36'], {'amount': None, 'complete': False})
        self.assertEqual(data['2025']['PIT-36'], {'amount': None, 'complete': False})

    def test_reads_unique_enova_return_filed_elsewhere_without_presuming_filing(self):
        record = pit('PIT-36', 32, 2025, {87: 60000}, accepted=False, date=None)
        result = revenue_by_person([record], {NIP}, [2025])[NIP]
        self.assertEqual(result['2025']['PIT-36'], {
            'amount': '60000', 'complete': True, 'filing_evidence': False,
        })
        self.assertIsNone(income_suggestion(result, [2024, 2025], Decimal(100000)))

    def test_multiple_unfiled_copies_are_ambiguous(self):
        records = [pit('PIT-36', 32, 2025, {87: amount}, accepted=False, date=None)
                   for amount in (60000, 70000)]
        self.assertEqual(revenue_by_person(records, {NIP}, [2025])[NIP]['2025']['PIT-36'], {
            'amount': None, 'complete': False, 'filing_evidence': False,
        })

    def test_limit_is_taken_from_the_year_before_the_application(self):
        self.assertEqual(annual_limit(2026), (Decimal('8453400.00'), '2025-12-31'))
        with patch('app.integrations.enova.holiday_revenue.urlopen') as request:
            request.return_value.__enter__.return_value.read.return_value = (
                b'{"table":"A","code":"EUR","rates":[{"effectiveDate":"2026-12-31","mid":4.2456}]}'
            )
            with patch('app.integrations.enova.holiday_revenue.datetime') as clock:
                from datetime import datetime
                clock.now.return_value = datetime(2027, 1, 1)
                self.assertEqual(annual_limit(2027), (Decimal('8491200.00'), '2026-12-31'))
            self.assertIn('/a/eur/2026-12-31/', request.call_args.args[0])
            from app.integrations.enova.holiday_revenue import _limit_on
            self.addCleanup(_limit_on.cache_clear)

    def test_threshold_uses_verified_amounts_from_the_two_reference_years(self):
        def amounts(*values):
            return {str(year): {'PIT-36': {'amount': str(value), 'complete': True}}
                    for year, value in zip([2024, 2025], values)}

        limit = Decimal(100)
        self.assertIs(income_suggestion(amounts(120, 100), [2024, 2025], limit), True)
        self.assertIs(income_suggestion(amounts(120, 101), [2024, 2025], limit), False)
        self.assertIs(income_suggestion(amounts(100), [2024, 2025], limit), True)
        self.assertIsNone(income_suggestion(amounts(101), [2024, 2025], limit))
        self.assertIsNone(income_suggestion(amounts(0), [2024, 2025], limit))
        self.assertIs(income_suggestion(amounts(0, 0), [2024, 2025], None), True)
