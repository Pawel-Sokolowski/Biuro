"""Eligibility, individual civil partners and last-moment mailing rechecks (CI only)."""
import json
from unittest import TestCase
from unittest.mock import patch

from tests.base import DbTestCase
from app.companies import holiday_eligibility as rules
from app.db.dao_app_settings import set_setting
from app.utils.crypto import encrypt_password
from app.email.bulk_mail import BulkMailPlan,send_bulk_batch

MONTH = '2026-12'
NIP = '1112223344'


def confirmed(nip=NIP, **changes):
    return {**dict.fromkeys(rules.CONDITIONS,True), 'payer_nip':nip,'month':MONTH,
            'insurance_code':'05 10 00','insured_count':1,'verified_month':'2026-11','evidence_hash':rules.evidence_hash([]), **changes}


class EligibilityRulesTests(TestCase):
    def decide(self,profile=None,rows=(),month=MONTH):
        return rules.assess(profile if profile is not None else confirmed(),list(rows),rules.context(month),NIP,now_month='2026-11')

    def test_insurance_code_is_only_one_of_the_required_conditions(self):
        for code in ('0510','0512','0570','0572','0590','0592'):
            self.assertEqual(self.decide(confirmed(insurance_code=code+'00'))[0],'eligible')
            self.assertEqual(self.decide({'payer_nip':NIP,'month':MONTH,'insurance_code':code})[0],'review')
        for name in rules.CONDITIONS:
            self.assertNotEqual(self.decide(confirmed(**{name:None}))[0],'eligible')
            self.assertNotEqual(self.decide(confirmed(**{name:False}))[0],'eligible')

    def test_health_only_krs_employee_and_relief_titles_are_excluded(self):
        for code in ('05 40 00','054300','011000','051400','057400','059400'):
            self.assertEqual(self.decide(confirmed(insurance_code=code))[0],'ineligible')
        self.assertEqual(self.decide(confirmed(insured_count=10))[0],'eligible')
        self.assertEqual(self.decide(confirmed(insured_count=11))[0],'ineligible')
        self.assertEqual(self.decide(confirmed(insured_count=None))[0],'review')

    def test_active_rws_overrides_manual_unused_and_inactive_is_not_refusal(self):
        row = {'status_zrodlowy':'A','source_id':1,'miesiac':'12'}
        self.assertEqual(self.decide(rows=[row])[0],'used')
        inactive = {**row,'status_zrodlowy':'N'}
        self.assertEqual(self.decide(profile={},rows=[inactive])[0],'review')
        self.assertEqual(self.decide(confirmed(evidence_hash=rules.evidence_hash([inactive])),[inactive])[0],'eligible')
        self.assertEqual(self.decide(confirmed(),[inactive])[0],'review')
        self.assertEqual(self.decide(confirmed(evidence_hash=rules.evidence_hash([{**row,'status_zrodlowy':'?'}])),[{**row,'status_zrodlowy':'?'}])[0],'review')

    def test_monthly_facts_and_income_years_follow_application_not_benefit_year(self):
        period = rules.context('2027-01')
        self.assertEqual(period['application_month'],'2026-12')
        self.assertEqual(period['reference_month'],'2026-11')
        self.assertEqual(period['income_years'],[2024,2025])
        self.assertEqual(self.decide(confirmed(month='2027-01'),month='2027-01')[0],'review')
        self.assertEqual(self.decide(month='2026-11')[0],'ineligible')
        self.assertEqual(self.decide(confirmed(payer_nip='9999999999'))[0],'review')
        self.assertEqual(self.decide(confirmed(month='2026-10'))[0],'review')
        self.assertEqual(self.decide(confirmed(verified_month='2026-10'))[0],'review')
        self.assertEqual(rules.default_relief_month(2027, '2026-12'), '2027-01')
        self.assertEqual(rules.default_relief_month(2026, '2026-12'), '2026-12')


class HolidayMailingDataTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.clock = patch.object(rules,'current_month',return_value='2026-11')
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.company = self.make_company('JDG test',nip=NIP,adres_email='client@example.com',forma_dzialalnosci='JDG')

    def save(self,company=None,person='company',revision=0,**changes):
        values = {**dict.fromkeys(rules.CONDITIONS,True),'insurance_code':'051000','insured_count':1,**changes}
        return rules.save_conditions(1,company or self.company,MONTH,person,values,revision)

    def candidates(self):
        return rules.list_candidates(1,MONTH)['companies']

    def test_worksheet_uses_verified_month_conditions_and_shares_access_with_payroll(self):
        from app.integrations.platnik.holiday_tracking import read_tracking_year

        def worksheet(month=MONTH):
            return next(row for row in read_tracking_year(1, 2026, month)['rows']
                        if row['firma_id'] == self.company)

        self.assertEqual(worksheet()['moze_skorzystac'], 'Do sprawdzenia')
        with patch.object(rules, 'allowed_tabs', return_value=['Sprawdzanie']):
            self.save()
            self.assertEqual(rules.read_conditions(1, self.company, MONTH)['people'][0]['status'], 'eligible')
            with self.assertRaises(PermissionError):
                rules.list_candidates(1, MONTH)
        self.assertEqual(worksheet()['moze_skorzystac'], 'Tak')
        self.assertEqual(worksheet('2026-11')['moze_skorzystac'], 'Nie')
        self.assertIn('Termin', worksheet('2026-11')['eligibility'][0]['reasons'][0])
        self.save(revision=1, active_in_relief_month=None)
        self.assertEqual(worksheet()['moze_skorzystac'], 'Do sprawdzenia')
        self.save(revision=2, active_in_relief_month=False)
        self.assertEqual(worksheet()['moze_skorzystac'], 'Nie')

    def test_worksheet_rolls_up_civil_partners_using_each_payers_rca(self):
        from app.db.checking_storage import save_snapshot
        from app.db.dao_companies import get_partners, save_partner
        from app.db.dao_conn import get_conn
        from app.integrations.platnik.holiday_tracking import read_tracking_year

        company = self.make_company('Spółka testowa', nip='5555555555', forma_dzialalnosci='Spółka cywilna')
        for name, nip in [('Pierwsza', '3333333333'), ('Drugi', '4444444444')]:
            save_partner(company, {'imie_pierwsze': name, 'nazwisko': 'Test', 'nip': nip})
        for person in get_partners(company):
            self.save(company, str(person['id']))
        report = {'form': 'ZUS RCA', 'payer_nip': '3333333333', 'employee_id': '12',
                  'insurance_code': '05 14 00', 'status': 'accepted', 'upo': 'TEST-RECEIPT'}
        with get_conn() as conn:
            save_snapshot(conn, 'platnik_declarations', company, '2026-09',
                          encrypt_password(json.dumps({'declarations': [report]})))
        row = next(row for row in read_tracking_year(1, 2026, MONTH)['rows'] if row['firma_id'] == company)
        self.assertEqual(row['moze_skorzystac'], 'Tak — 1 z 2 wspólników')
        self.assertEqual([person['status'] for person in row['eligibility']], ['used', 'eligible'])

        from app.accounting.holiday_ui import ContributionHolidays
        from app.integrations.platnik.holiday_tracking import save_field

        parties = {person['nip']: str(person['id']) for person in get_partners(company)}
        first, second = '3333333333', '4444444444'
        save_field(1, 2026, company, 'zlozone', 'Wcześniejszy stan spółki', 0)
        save_field(1, 2026, company, 'zlozone', 'Tak, 9.11', 0, person_id=parties[first])
        payload = read_tracking_year(1, 2026, MONTH, split_partners=True)
        people = {entry['nip']: entry for entry in payload['rows'] if entry['firma_id'] == company}
        self.assertEqual(set(people), {first, second})
        self.assertEqual(people[first]['firma'], 'Spółka testowa — Pierwsza Test')
        self.assertEqual(people[first]['moze_skorzystac'], 'Wykorzystano według RCA')
        self.assertEqual(people[first]['zlozone'], 'Tak, 9.11')
        self.assertEqual(people[first]['miesiac'], '9')
        self.assertEqual(people[second]['moze_skorzystac'], 'Tak')
        self.assertIsNone(people[second]['zlozone'])
        self.assertIsNone(people[second]['miesiac'])
        self.assertEqual(people[second]['rca_holidays'], [])
        self.assertEqual(people[second]['shared_notes']['zlozone']['value'], 'Wcześniejszy stan spółki')
        with self.assertRaises(ValueError):
            save_field(1, 2026, self.company, 'zlozone', 'Obcy wspólnik', 0, person_id=parties[first])

        panel = ContributionHolidays(1)
        self.addCleanup(panel.close)
        panel.loaded(payload)
        panel.search.setText('pierwsza')
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 0).text(), 'Spółka testowa — Pierwsza Test')
        self.assertIn('Wcześniejszy wspólny wpis spółki', panel.table.item(0, 3).toolTip())

    def test_no_rws_does_not_mean_entitled_until_verified_and_changes_are_audited(self):
        company = next(c for c in self.candidates() if c['id']==self.company)
        self.assertEqual(company['holiday_addresses']['eligible'],'')
        self.assertEqual(company['holiday_addresses']['review'],'client@example.com')
        self.save()
        company = next(c for c in self.candidates() if c['id']==self.company)
        self.assertEqual(company['holiday_addresses']['eligible'],'client@example.com')
        saved = rules.read_conditions(1,self.company,MONTH)['people'][0]
        self.assertEqual(saved['values']['actor_id'],1)
        self.assertEqual(saved['values']['insured_count'],1)
        with self.assertRaises(rules.EligibilityConflict):
            self.save()
        self.save(revision=1,insured_count=11)
        self.assertEqual(next(c for c in self.candidates() if c['id']==self.company)['holiday_addresses']['eligible'],'')

    def test_conditions_show_latest_import_for_reference_month_and_payer_as_evidence(self):
        from app.db.checking_storage import save_snapshot
        from app.db.dao_conn import get_conn

        with get_conn() as conn:
            for period, insured_count in (('2026-10', 3), ('2026-11', 9)):
                payload = {'contributions': {
                    NIP: {'holiday_evidence': {'dra_insured_count': insured_count, 'owner_social_reported': True}},
                    '1234567890': {'holiday_evidence': {'dra_insured_count': 10}},
                }}
                save_snapshot(conn, 'platnik_declarations', self.company, period, encrypt_password(json.dumps(payload)))

        person = rules.read_conditions(1, self.company, MONTH)['people'][0]
        self.assertEqual(person['platnik_evidence'], {'dra_insured_count': 3, 'owner_social_reported': True})
        self.assertEqual(person['values'], {})
        self.assertEqual(person['status'], 'review')

    def test_civil_partners_are_individual_and_only_the_unused_owner_gets_mail(self):
        from app.db.dao_companies import save_partner,get_partners
        company = self.make_company('SC test',nip='5555555555',forma_dzialalnosci='Spółka cywilna')
        for name,nip,email in [('Pierwszy','9999999999','first@example.com'),('Drugi','8888888888','second@example.com')]:
            save_partner(company,{'imie_pierwsze':name,'nazwisko':'Test','nip':nip,'email':email})
        for person in get_partners(company):
            self.save(company,str(person['id']))
        raw = [{'nip':'9999999999','source_id':1,'status_zrodlowy':'A','rok':2026,'miesiac':'10'}]
        set_setting('platnik_holidays_2026',json.dumps({'rows_enc':encrypt_password(json.dumps(raw))}))
        row = next(c for c in self.candidates() if c['id']==company)
        self.assertEqual(row['holiday_addresses']['eligible'],'second@example.com')
        self.assertEqual(row['holiday_people'][0]['status'],'used')
        self.assertEqual(row['holiday_people'][1]['status'],'eligible')
        plan = BulkMailPlan(1,10,'office@example.com','Wakacje ZUS','Treść',
                            ((company,('second@example.com',)),),holiday_month=MONTH)
        with patch('app.email.email_storage.get_email_accounts_for_employee',return_value=[{'id':10,'email':plan.sender}]), \
             patch('app.email.bulk_mail.send_email_smtp',return_value=(True,'OK')) as smtp:
            self.assertTrue(send_bulk_batch(plan,plan.recipients)['ok'])
        self.assertEqual(smtp.call_args.args[1], ['second@example.com'])
        self.assertNotIn('bcc', smtp.call_args.kwargs)

    def test_permissions_and_owner_identity_cannot_be_selected_from_another_company(self):
        with patch.object(rules,'allowed_tabs',return_value=[]):
            with self.assertRaises(PermissionError):
                rules.list_candidates(1,MONTH)
        with patch.object(rules,'assigned_company_ids',return_value=set()):
            with self.assertRaises(PermissionError):
                rules.read_conditions(1,self.company,MONTH)
        with self.assertRaises(ValueError):
            self.save(person='other-person')

    def test_new_rws_blocks_the_next_campaign_batch_without_smtp(self):
        self.save()
        plan = BulkMailPlan(1,10,'office@example.com','Wakacje ZUS','Treść',
                            ((self.company,('client@example.com',)),),holiday_month=MONTH)
        raw = [{'nip':NIP,'source_id':1,'status_zrodlowy':'A','rok':2026,'miesiac':'12'}]
        set_setting('platnik_holidays_2026',json.dumps({'rows_enc':encrypt_password(json.dumps(raw))}))
        with patch('app.email.email_storage.get_email_accounts_for_employee',return_value=[{'id':10,'email':plan.sender}]), \
             patch('app.email.bulk_mail.send_email_smtp') as smtp:
            result = send_bulk_batch(plan,plan.recipients)
        self.assertTrue(result['blocked'])
        smtp.assert_not_called()


class HolidayIncomeDialogTests(DbTestCase):
    def test_finance_user_reads_the_two_years_and_prefills_the_unsaved_income_answer(self):
        from app.email.holiday_conditions_dialog import HolidayConditionsDialog
        from tests.test_enova_holiday_revenue import pit
        from tests.test_review_optimizations import wait_until

        company_id = self.make_company('Podatnik', nip=NIP, forma_dzialalnosci='JDG')
        rows = [pit('PIT-36', 31, 2024, {87: 170000}), pit('PIT-36L', 21, 2025, {28: 180000})]
        with patch('app.integrations.enova.connection_settings.load_connection',
                   return_value={'sources': [{'nip': NIP, 'database': 'office_enova'}]}), \
                patch('app.integrations.enova.holiday_revenue.fetch_counts', return_value=rows) as fetched:
            dialog = HolidayConditionsDialog(1, company_id, '2027-01')
            self.addCleanup(dialog.close)
            self.assertTrue(wait_until(dialog.income_button.isEnabled))
            self.assertIsNone(dialog.answers['income'].currentData())
            dialog.income_button.click()
            self.assertTrue(wait_until(lambda: dialog.answers['income'].currentData() is True))
        self.assertEqual(fetched.call_args.args[2], ['2024-01', '2025-12'])
        self.assertIn('PIT-36 170 000,00 zł', dialog.income_note.text())
        self.assertIn('PIT-36L 180 000,00 zł', dialog.income_note.text())
        self.assertIn('8 453 400,00 zł', dialog.income_note.text())
        self.assertIsNone(rules.read_conditions(1, company_id, '2027-01')['people'][0]['values'].get('income'))
