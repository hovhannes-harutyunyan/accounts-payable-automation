"""NL-101 can leave the workspace only after a separate sandbox-specific approval."""
import json
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import test_mail
from ap_agent.airwallex import Airwallex, ProviderError, wire_json
from ap_agent.web import create_app
from ap_agent.workspace_payments import monitor, monitor_sandbox, snapshot


class DeskSandboxTests(unittest.TestCase):
    send=test_mail.MailTests.send
    poll=test_mail.MailTests.poll

    def setUp(self):
        test_mail.MailTests.setUp(self)
        self.send("A","valid.pdf")
        self.poll()
        app=create_app(self.private/"gmail-demo.sqlite",archive=None,nl101_sandbox=True)
        self.web=app.test_client()
        self.page=self.web.get("/invoice/1").data
        with self.web.session_transaction() as session:
            self.fields=dict(csrf=session["csrf"],snapshot=snapshot(self.store.invoice(1)),confirm="yes")
        self.client=Airwallex()
        self.client.login=Mock()
        self.client._create_beneficiary=Mock(return_value="test-contact")
        self.calls=[]
        self.ambiguous=False

        def transport(method,path,*,payload=None):
            self.calls.append((method,path))
            if method=="POST":
                self.sent=json.loads(wire_json(payload),parse_float=Decimal)
                if self.ambiguous:
                    raise ProviderError("Ambiguous test response")
            result=dict(self.sent,id="test-transfer",status="PROCESSING",funding={"status":"FUNDED"},
                        updated_at="2026-11-25T12:00:00Z")
            return {"items":[result]} if path.startswith("transfers?") else result
        self.client._request=transport

    def post(self,action="authorize-sandbox",**fields):
        return self.web.post("/invoice/1/"+action,data=dict(self.fields,**fields))

    def run_worker(self):
        monitor_sandbox(self.store,lambda:self.client)

    def test_exact_provider_authorization_and_durable_lookup(self):
        self.assertIn(b"Authorize Airwallex sandbox transfer",self.page)
        self.post("authorize"); self.post(confirm=""); self.post(snapshot="stale")
        self.assertEqual(self.sql("select count(*) from approvals").fetchone()[0],0)
        self.post(); self.post()
        self.assertEqual(self.sql("select count(*) from approvals").fetchone()[0],1)
        self.assertEqual(self.sql("select count(*) from demo_payment_jobs").fetchone()[0],0)
        monitor(self.store)
        self.assertEqual(self.store.sandbox_instruction(1)["state"],"prepared")
        self.ambiguous=True
        self.run_worker()
        self.assertEqual(self.store.sandbox_instruction(1)["state"],"uncertain")
        self.run_worker(); self.run_worker()
        self.assertEqual([m for m,p in self.calls],["POST","GET"])
        self.assertEqual(self.sent["transfer_amount"],Decimal("47.60"))
        row=self.store.sandbox_instruction(1)
        self.assertEqual((row["transfer_id"],row["funding_status"],row["idempotency_key"]),("test-transfer","FUNDED",self.sent["request_id"]))
        self.assertEqual(self.store.invoice(1)["state"],"paying")
        self.assertIn(b"test-transfer",self.web.get("/payment/workspace-sandbox/1").data)
        self.assertEqual(self.web.get("/payment/mock/1").status_code,404)

    def test_evidence_changed_during_provider_preparation(self):
        self.post()
        def changed(beneficiary):
            (self.root/"contracts/CT-11.pdf").unlink()
            return "test-contact"
        self.client._create_beneficiary.side_effect=changed
        self.run_worker();self.run_worker()
        self.assertEqual(self.calls,[])
        self.assertTrue(self.sql("select attention from sandbox_workspace_jobs").fetchone()[0])
        self.assertEqual(self.store.sandbox_instruction(1)["state"],"prepared")
        self.client._create_beneficiary.assert_called_once()
