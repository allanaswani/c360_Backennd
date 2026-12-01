"""Pitch brief (c360/advisor.py): Claude may only reorder and explain the candidates the
model and rules produced - never add a product - and sends only the allowlisted
record. The Anthropic client is mocked; no test calls the API."""
import json
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, override_settings

from c360 import advisor
from c360.tests.test_assistant import CUSTOMER, INSIGHTS

RECS = {'eligibility': {'passed': True}, 'items': [
    {'product': 'business_loan', 'product_name': 'Business loan / working capital', 'domain': 'HFCB',
     'reason': 'About 1 in 25 customers with this profile opened one within 6 months.',
     'evidence': ['235 transactions in the last 90 days'], 'basis': 'model', 'lift': 72.6,
     'url': 'https://hfcb.co.ke/borrow', 'eligible': True},
    {'product': 'target_savings', 'product_name': 'Target Savings', 'domain': 'HFCB',
     'reason': 'About 1 in 73 ...', 'evidence': [], 'basis': 'model', 'lift': 12.2, 'eligible': True},
]}


def _resp(obj, stop='end_turn'):
    return SimpleNamespace(stop_reason=stop, model='claude-opus-5-5',
                           content=[SimpleNamespace(type='text', text=json.dumps(obj))])


@override_settings(C360_ASSISTANT_ENABLED=True)
class BriefTests(SimpleTestCase):
    def _brief(self, resp, recs=RECS):
        with mock.patch('anthropic.Anthropic') as cls:
            cls.return_value.beta.messages.create.return_value = resp
            out = advisor.brief(CUSTOMER, INSIGHTS, recs)
            return out, cls.return_value.beta.messages.create.call_args.kwargs if cls.return_value.beta.messages.create.called else None

    def _pick(self, product, verdict='also'):
        return {'product': product, 'verdict': verdict, 'why': 'w', 'opener': 'o',
                'talking_points': ['t'], 'check_first': []}

    def test_invented_products_are_dropped_and_only_one_lead_kept(self):
        out, _ = self._brief(_resp({'summary': 's', 'picks': [
            self._pick('business_loan', 'lead'), self._pick('target_savings', 'lead'),
            self._pick('mortgage', 'lead')]}))
        self.assertEqual([p['product'] for p in out['picks']], ['business_loan', 'target_savings'])
        self.assertEqual([p['verdict'] for p in out['picks']], ['lead', 'also'])

    def test_record_is_allowlisted_and_output_is_schema_bound(self):
        _, kw = self._brief(_resp({'summary': 's', 'picks': []}))
        sent = kw['messages'][0]['content']
        for secret in ('0700000000', 'x@example.com', '12345678', '1980-01-01'):
            self.assertNotIn(secret, sent)
        self.assertIn('business_loan', sent)
        self.assertIn('hfcb_note', sent)
        self.assertEqual(kw['output_config']['format']['type'], 'json_schema')
        self.assertIn('Never say or imply that the customer qualifies', kw['system'])

    def test_no_candidates_means_no_call(self):
        with mock.patch('anthropic.Anthropic') as cls:
            out = advisor.brief(CUSTOMER, INSIGHTS, {'items': [], 'withheld': []})
            cls.assert_not_called()
        self.assertIn('error', out)

    def test_refusal_and_truncation_are_errors_not_answers(self):
        self.assertIn('error', self._brief(_resp({}, stop='refusal'))[0])
        self.assertIn('error', self._brief(_resp({}, stop='max_tokens'))[0])
