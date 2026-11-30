"""The model's reason must state the customer's real value, never a flattering
fixed phrase (a customer five months in was told "long-standing relationship")."""
import math

from django.test import SimpleTestCase

from c360.ml.model import _num_phrase


class NumPhraseTests(SimpleTestCase):
    def test_short_tenure_is_never_called_long(self):
        self.assertIsNone(_num_phrase('tenure_years', 0.4))
        self.assertEqual(_num_phrase('tenure_years', 2.6), '2 years with us')
        self.assertEqual(_num_phrase('tenure_years', 7.1), '7 years with us')

    def test_balances_are_stated_not_praised(self):
        self.assertEqual(_num_phrase('log_dep_bal', math.log1p(52_839)), 'deposits of KES 52,839')
        self.assertIsNone(_num_phrase('log_loan_bal', 0.0))
