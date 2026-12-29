import json
import re
import unittest

import test_mail
from ap_agent.web import create_app
from ap_agent.workspace_payments import monitor, tick


class WorkspaceTests(unittest.TestCase):
    # Reuse the existing mocked Gmail transport, synthetic PDFs and model responses.
    send = test_mail.MailTests.send
    poll = test_mail.MailTests.poll

    def setUp(self):
        test_mail.MailTests.setUp(self)
        app=create_app(self.private/"gmail-demo.sqlite",archive=None)
        app.testing=True
        self.web=app.test_client()

    def form(self, key):
        page=self.web.get(f"/invoice/{key}").get_data(as_text=True)
        return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"',page))

    def pay(self,key,fields=None):
        return self.web.post(f"/invoice/{key}/authorize",data=dict(fields or self.form(key),confirm="yes"))

    def test_two_browser_journeys(self):
        self.send("A","valid.pdf")
        self.poll()
        self.assertIn(b"NL-101",self.web.get("/").data)
        for name in ("invoice","order","contract"):
            self.assertTrue(self.web.get("/invoice/1/document/"+name).data.startswith(b"%PDF-"))
        auth=self.form(1)
        self.pay(1,auth)
        self.pay(1,auth)
        for expected in ["SCHEDULED","PROCESSING","PAID"]:
            monitor(self.store)
            self.assertEqual(self.store.sandbox_instruction(1)["status"],expected)
            self.assertEqual(self.store.invoice(1)["state"],"paying")
        monitor(self.store)
        self.assertEqual(self.store.invoice(1)["state"],"paid")
        self.send("B","discrepancy.pdf")
        self.poll()
        page=self.web.get("/invoice/2").data
        for content in (b"AI investigation",b"NL-101",b"contracts/CT-11.pdf",b"Record exception decision"):
            self.assertIn(content,page)
        case=json.loads(self.sql("SELECT case_json FROM investigations").fetchone()[0])
        self.assertEqual(case["historical_observations"][0]["payment_state"],"succeeded")
        self.assertEqual(case["historical_observations"][0]["execution_mode"],"local mock")
        from commercial_fixtures import supply
        from ap_agent.investigation import investigate
        supply(self.store,1)
        investigate(self.store,2,self.model)
        decision=dict(self.form(2),decision="accept",reason="Synthetic buyer confirmation for this invoice")
        decision.update(resolution_F2="evidence",resolution_F4="evidence")
        self.web.post("/invoice/2/decision",data=decision)
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],1)
        self.assertEqual(self.store.invoice(2)["state"],"review")
        self.assertEqual(self.sql("SELECT count(*) FROM resolution_memory").fetchone()[0],1)
        self.pay(2)
        for _ in range(4): monitor(self.store)
        self.assertEqual(self.store.invoice(2)["state"],"paid")
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],2)
        self.assertIn(b"Reconciled",self.web.get("/?view=payments").data)

    def test_stale_authorization_and_changed_evidence(self):
        self.send("A","valid.pdf")
        self.poll()
        stale=self.form(1)
        self.store.revise_invoice(1,1,4760,"EUR",1,"test reviewer")
        self.pay(1,stale)
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],0)
        self.pay(1)
        (self.root/"contracts/CT-11.pdf").unlink()
        monitor(self.store)
        self.assertTrue(self.sql("SELECT blocked_reason FROM demo_payment_jobs").fetchone()[0])
        self.assertEqual(self.sql("SELECT count(*) FROM sandbox_transfers").fetchone()[0],0)

    def test_bank_hold_and_csrf(self):
        self.send("C","bank-change.pdf")
        self.poll()
        form=self.form(1)
        self.assertNotIn(b"Authorize mock payment",self.web.get("/invoice/1").data)
        self.assertEqual(self.web.post("/invoice/1/authorize",data={"confirm":"yes"}).status_code,403)
        self.web.post("/invoice/1/decision",data=dict(form,decision="accept",reason="test"))
        self.pay(1)
        self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0],0)
        self.web.post("/invoice/1/decision",data=dict(form,decision="clarify",reason="Verify independently"))
        self.assertIn(b"Verify independently",self.web.get("/invoice/1").data)

    def test_ambiguous_lookup_and_failed_payment(self):
        self.send("A","valid.pdf")
        self.poll()
        self.pay(1)
        tick(self.store,1,next_status="uncertain")
        original=self.store.sandbox_instruction(1)
        self.assertEqual(original["state"],"uncertain")
        tick(self.store,1)
        self.assertEqual(self.store.sandbox_instruction(1)["transfer_id"],"MOCK-"+original["idempotency_key"])
        tick(self.store,1,next_status="FAILED")
        monitor(self.store)
        self.assertEqual(self.store.invoice(1)["state"],"failed")
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],1)
