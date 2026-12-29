import unittest
from ap_agent.register import berlin_time, reconcile_cost


class PaymentPresentationTests(unittest.TestCase):
    def test_exact_currency_and_amount_checks(self):
        cost=dict(beneficiary_minor=10011,fee_minor=102,payer_minor=10113,
                  beneficiary_currency="EUR",fee_currency="EUR",payer_currency="EUR")
        self.assertEqual(reconcile_cost(cost),"Amounts match")
        self.assertEqual(reconcile_cost(cost|dict(fee_minor=0,payer_minor=10011)),"Amounts match")
        self.assertEqual(reconcile_cost(cost|dict(payer_minor=10112)),"Amount discrepancy")
        self.assertEqual(reconcile_cost(cost|dict(payer_currency="USD")),"Different currencies")
        self.assertEqual(reconcile_cost(cost|dict(fee_minor=None)),"Amounts incomplete")

    def test_berlin_clock_change_retains_offset_identity(self):
        self.assertEqual(berlin_time("2026-10-25 00:30:00"),"25 Oct 2026 02:30:00 CEST")
        self.assertEqual(berlin_time("2026-10-25T01:30:00+00:00"),"25 Oct 2026 02:30:00 CET")
