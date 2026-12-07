from datetime import date

from django.test import SimpleTestCase

from c360 import birthdays as b
from c360.services import birthdays as svc


class BirthdayRuleTests(SimpleTestCase):
    today = date(2026, 12, 7)

    def test_placeholder_and_future_dates_are_dropped(self):
        self.assertIsNone(b.valid_dob('0000-12-30', self.today))
        self.assertIsNone(b.valid_dob('1899-12-08', self.today))
        self.assertIsNone(b.valid_dob('2027-01-01', self.today))
        self.assertIsNone(b.valid_dob(None, self.today))
        self.assertEqual(b.valid_dob('1985-12-09', self.today), date(1985, 12, 9))

    def test_next_birthday_wraps_the_year_and_keeps_29_feb_on_28th(self):
        self.assertEqual(b.next_birthday(date(1990, 1, 3), date(2026, 12, 30)), date(2027, 1, 3))
        self.assertEqual(b.next_birthday(date(1992, 2, 29), date(2027, 2, 20)), date(2027, 2, 28))
        self.assertEqual(b.next_birthday(date(1992, 2, 29), date(2028, 2, 20)), date(2028, 2, 29))
        self.assertEqual(b.next_birthday(date(1990, 12, 7), self.today), self.today)

    def test_window_crosses_new_year_and_carries_29_feb(self):
        mds = b.window_month_days(date(2026, 12, 25), 14)
        self.assertEqual(mds[0], '12-25')
        self.assertEqual(mds[-1], '01-08')
        self.assertIn('02-29', b.window_month_days(date(2027, 2, 20), 14))
        self.assertNotIn('02-29', b.window_month_days(date(2026, 12, 1), 14))

    def test_customer_and_family_items(self):
        items = b.build(today=self.today, customers=[
            {'cust_id': 1, 'name': 'JANE', 'segment': 'PB', 'branch': 'X', 'dob': '1985-12-09'},
            {'cust_id': 2, 'name': 'LATE', 'dob': '1985-12-25'},          # outside 14 days
            {'cust_id': 3, 'name': 'JUNK', 'dob': '0000-12-30'},
        ], relatives=[
            {'cust_id': 9, 'name': 'JOHN', 'relative_id': 1, 'relative_name': 'JANE',
             'relative_dob': '1985-12-09', 'link': 'HUSBAND_WIFE'},
            {'cust_id': 9, 'name': 'JOHN', 'relative_id': 1, 'relative_name': 'JANE',
             'relative_dob': '1985-12-09', 'link': 'HUSBAND_WIFE'},       # linked twice
            {'cust_id': 9, 'name': 'JOHN', 'relative_id': 5, 'relative_name': 'X',
             'relative_dob': '2000-12-08', 'link': 'REPRESENTS'},         # not a family link
        ])
        self.assertEqual([(a['kind'], a['cust_id']) for a in items], [('customer', '1'), ('family', '9')])
        self.assertEqual(items[0]['date'], '2026-12-09')
        self.assertEqual(items[0]['days_left'], 2)
        self.assertEqual(items[0]['turns'], 41)
        self.assertEqual(items[1]['relationship'], 'spouse')
        self.assertIn('JANE (spouse): birthday in 2 days, turns 41 on 09 Dec', items[1]['title'])

    def test_book_filter(self):
        items = [{'rm_code': 'A1'}, {'rm_code': 'B2'}, {'rm_code': None}]
        self.assertEqual(b.for_codes(items, ['A1']), [{'rm_code': 'A1'}])
        self.assertEqual(len(b.for_codes(items, None)), 3)

    def test_in_book_applies_days_and_book(self):
        payload = {'available': True, 'today': '2026-12-07', 'window_days': 14, 'items': [
            {'kind': 'customer', 'days_left': 1, 'rm_code': 'A1'},
            {'kind': 'family', 'days_left': 10, 'rm_code': 'A1'},
            {'kind': 'customer', 'days_left': 2, 'rm_code': 'B2'},
        ]}
        out = svc.in_book(payload, ['A1'], 7)
        self.assertEqual(out['total'], 1)
        self.assertEqual(out['customers'], 1)
        self.assertEqual(out['family'], 0)
        self.assertFalse(out['whole_book'])
        self.assertEqual(svc.in_book(payload, None, 14)['total'], 3)
        self.assertEqual(svc.in_book({'available': False, 'detail': 'x'}, ['A1'], 7)['available'], False)


class BirthdayEmailTests(SimpleTestCase):
    bday = {'kind': 'family', 'cust_id': '9', 'name': 'JOHN', 'date': '2026-12-09', 'days_left': 2,
            'turns': 41, 'relative_id': '1', 'relative_name': 'JANE', 'relationship': 'spouse'}

    def test_birthdays_only_email(self):
        from c360.reports import rm_alerts
        msg = rm_alerts.build('CM1', [], as_of='2026-12-04', birthdays=[self.bday])
        self.assertEqual(msg['subject'], 'Customer 360: 1 birthday in your book')
        self.assertIn('JANE (spouse), customer 1 turns 41', msg['text'])
        self.assertIn('2026-12-09 (in 2 days)', msg['html'])

    def test_alerts_email_unchanged_without_birthdays(self):
        from c360.reports import rm_alerts
        alert = {'kind': 'maturity', 'cust_id': '5', 'name': 'A', 'date': '2026-12-10', 'amount': 100,
                 'title': 'FD matures in 3 days', 'detail': 'x'}
        msg = rm_alerts.build('CM1', [alert], as_of='2026-12-04')
        self.assertEqual(msg['subject'], 'Customer 360: 1 alert in your book')
        self.assertNotIn('Birthdays', msg['text'])
        both = rm_alerts.build('CM1', [alert], as_of='2026-12-04', birthdays=[self.bday])
        self.assertEqual(both['subject'], 'Customer 360: 1 alert and 1 birthday in your book')
