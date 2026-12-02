"""Next-best-product model v2 (c360/ml/*_v2.py): trained on acquisitions, scored only
where it beat the baseline, offered only to eligible customers, explained in the
customer's own numbers. Synthetic data - no warehouse."""
import math
import os
import tempfile

import numpy as np
import pandas as pd
from django.test import SimpleTestCase

from c360.ml import catalog as C
from c360.ml import snapshot as S


def _frame(n, rng, window, *, salary_drives_malipo=True):
    df = pd.DataFrame({c: np.zeros(n, dtype='float32') for c in S.NUMERIC + S.HOLDINGS})
    df['cust_id'] = np.arange(n) + (0 if window == 'train' else 10_000_000)
    df['segment'] = rng.choice(['Mass', 'Standard', 'Private'], n)
    df['age'] = rng.integers(20, 70, n).astype('float32')
    df['tenure_years'] = rng.uniform(0, 15, n).astype('float32')
    df['log_dep_bal'] = rng.uniform(0, 14, n).astype('float32')
    df['n_salary'] = np.where(rng.random(n) < 0.1, 3, 0).astype('float32')
    df['is_business'] = (rng.random(n) < 0.05).astype('float32')
    for k in C.FAMILIES:
        df[f'y_{k}'] = 0
    p = np.where(df['n_salary'] >= 2, 0.25, 0.005) if salary_drives_malipo else np.full(n, 0.02)
    df['y_malipo_salary'] = ((rng.random(n) < p) & (df['is_business'] == 0)).astype('int8')
    df['window'] = window
    df['w'] = 1.0
    return df


class DriverWordingTests(SimpleTestCase):
    def test_facts_are_stated_truthfully(self):
        from c360.ml.model_v2 import driver_phrase, one_in
        self.assertEqual(driver_phrase('tenure_years', 0.4), 'joined within the last year')
        self.assertEqual(driver_phrase('tenure_years', 6.2), '6 years with us')
        self.assertEqual(driver_phrase('log_dep_bal', math.log1p(52_839)), 'deposits of KES 52,839')
        self.assertIsNone(driver_phrase('log_loan_bal', 0.0))
        self.assertEqual(driver_phrase('n_salary', 3), 'Salary credits: 3 in the last 90 days')
        self.assertIsNone(driver_phrase('n_salary', 0))
        self.assertIsNone(driver_phrase('h_mortgage', 0))
        self.assertEqual(driver_phrase('h_mortgage', 1), 'holds Home loan (mortgage)')
        self.assertIsNone(driver_phrase('days_since_trx', 3650))
        self.assertEqual(one_in(0.083), 'about 1 in 12')

    def test_gender_is_not_a_model_input(self):
        self.assertFalse(any('female' in c or c == 'sex' for c in S.NUMERIC))


class TrainAndScoreTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ['C360_ML_V2_DIR'] = cls.tmp.name
        from c360.ml import model_v2, train_v2
        rng = np.random.default_rng(3)
        cls.manifest = train_v2.train(_frame(30_000, rng, 'train'), _frame(20_000, rng, 'test'))
        model_v2.reset_model_cache()
        cls.model = model_v2.load_model()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop('C360_ML_V2_DIR', None)
        from c360.ml import model_v2
        model_v2.reset_model_cache()
        cls.tmp.cleanup()
        super().tearDownClass()

    def _row(self, **kw):
        row = {c: 0.0 for c in S.NUMERIC + S.HOLDINGS}
        row.update({'cust_id': 1, 'segment': 'Mass', 'age': 35.0, 'tenure_years': 3.0, 'log_dep_bal': 9.0})
        row.update(kw)
        return row

    def test_only_families_with_enough_acquisitions_train(self):
        fams = self.manifest['families']
        self.assertTrue(fams['malipo_salary']['trained'])
        self.assertFalse(fams['mortgage']['trained'])
        self.assertIn('too few acquisitions', fams['mortgage']['reason'])

    def test_metrics_are_out_of_time_and_beat_the_baseline(self):
        m = self.manifest['families']['malipo_salary']['metrics']
        self.assertGreater(m['lift_at_5pct'], m['baseline_lift_at_5pct'])
        self.assertGreater(m['lift_at_5pct'], 2)
        self.assertEqual(self.manifest['test_window'], 'test')

    def test_salaried_customer_gets_malipo_with_their_salary_as_the_reason(self):
        picks = self.model.recommend(self._row(n_salary=3.0))
        self.assertEqual(picks[0]['product'], 'malipo_salary')
        self.assertGreaterEqual(picks[0]['lift'], 3)
        self.assertIn('Salary credits: 3 in the last 90 days', picks[0]['evidence'])
        self.assertIn('customers with this profile opened Malipo Salary Account', picks[0]['reason'])
        self.assertTrue(picks[0]['url'].startswith('https://hfcb.co.ke/'))

    def test_no_pick_without_the_signal(self):
        self.assertEqual(self.model.recommend(self._row(n_salary=0.0)), [])

    def test_ineligible_customers_are_never_offered(self):
        self.assertEqual(self.model.recommend(self._row(n_salary=3.0, h_malipo_salary=1.0)), [])
        self.assertEqual(self.model.recommend(self._row(n_salary=3.0, is_business=1.0)), [])
        self.assertEqual(self.model.recommend(self._row(n_salary=3.0, age=16.0)), [])

    def test_a_family_that_cannot_beat_the_baseline_is_not_used(self):
        from c360.ml import model_v2
        m = dict(self.model.m)
        fams = {k: dict(v) for k, v in m['families'].items()}
        fams['malipo_salary'] = {**fams['malipo_salary'],
                                 'metrics': {**fams['malipo_salary']['metrics'], 'lift_at_5pct': 1.1}}
        weak = model_v2.NBPModel({**m, 'families': fams}, self.model.boosters)
        self.assertNotIn('malipo_salary', weak.usable_families())


class EmptyPanelNoteTests(SimpleTestCase):
    """An empty panel says why, from the customer's own last transaction."""

    def test_the_note_follows_the_customer_activity(self):
        from c360.recommendations.engine import _empty_note
        self.assertIsNone(_empty_note(None))
        self.assertIn('No transaction on record', _empty_note(3650))
        self.assertIn('No transaction for 2 years (800 days)', _empty_note(800))
        self.assertIn('Last transaction 120 days ago', _empty_note(120))
        self.assertIn('is active', _empty_note(5))
