import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ap_agent.airwallex import COMPANY, IBAN, NUMBER, Airwallex, ProviderError
from credential_fixtures import sandbox_credentials as parse_credentials
from ap_agent.database import Database, WorkflowError
from ap_agent.sandbox import execute


def response(body, status=200):
    return Mock(status=status, read=Mock(return_value=json.dumps(body).encode()))


class AirwallexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "probe.sqlite"
        self.enterContext(patch("ap_agent.airwallex.sandbox_credentials",
                                side_effect=lambda: parse_credentials(self.path.parent, os.environ)))
        self.db = Database(self.path)
        self.addCleanup(self.db.close)
        supplier = self.db.add_supplier(COMPANY, "fixture")
        account = self.db.verify_account(supplier, COMPANY, IBAN, "fixture")
        self.invoice = self.db.add_invoice(supplier, NUMBER, 1000, "EUR", "fixture", account_id=account)
        self.client = Airwallex()
        self.https = self.enterContext(patch("ap_agent.airwallex.offline.connection"))
        self.http = self.https.return_value
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": directory.name,
                                                 "USERNAME": "test-reviewer", "AIRWALLEX_CLIENT_ID": "test-id",
                                                 "AIRWALLEX_API_KEY": "test-secret"}, clear=True))
        self.bank = {"iban": IBAN, "account_name": COMPANY, "account_currency": "EUR",
                     "bank_country_code": "DE"}
        self.contact = response({"id": "ben-1", "beneficiary": {"bank_details": self.bank}}, 201)
        self.login = response({"token": "test-token"}, 201)

    def prepare(self):
        self.db.review_invoice(self.invoice, 1, "ready", "human")
        self.db.approve_invoice(self.invoice, 1, "human")
        payment = self.db.prepare_payment(self.invoice, "worker")
        self.key = self.db.sandbox_instruction(payment)["idempotency_key"]
        return payment

    def transfer(self, status="SCHEDULED", **fields):
        return {"id": "txn-1", "request_id": self.key, "short_reference_id": "P-DEMO",
                "transfer_amount": 10, "transfer_currency": "EUR", "reference": NUMBER,
                "beneficiary": {"bank_details": self.bank},
                "updated_at": "2026-01-01T12:00:00Z", "status": status, **fields}

    def test_wire_contract_simulation_and_late_failure(self):
        payment = self.prepare()
        sent = response(self.transfer("SENT"))
        paid = response(self.transfer("PAID", updated_at="2026-01-01T12:01:00Z"))
        failed = response(self.transfer("FAILED", updated_at="2026-01-01T12:02:00Z"))
        self.http.getresponse.side_effect = [self.login, self.contact, sent, sent,
                                             paid, paid, paid, failed, failed]
        self.client.login()
        self.client.submit(self.db, payment)
        self.client.simulate(self.db, payment, "PAID")
        self.assertEqual(self.db.invoice(self.invoice)["state"], "paying")
        self.client.simulate(self.db, payment, "FAILED")
        self.assertEqual(self.db.invoice(self.invoice)["state"], "failed")
        row = self.db.connection.execute("SELECT * FROM sandbox_transfers").fetchone()
        self.assertEqual((row["transfer_id"], row["short_reference_id"], row["status"]),
                         ("txn-1", "P-DEMO", "FAILED"))
        calls = self.http.request.call_args_list
        self.assertEqual(calls[0].args, ("POST", "/api/v1/authentication/login"))
        self.assertEqual(calls[0].kwargs["headers"]["x-api-key"], "test-secret")
        self.assertEqual(calls[1].args, ("POST", "/api/v1/beneficiaries/create"))
        self.assertEqual(calls[2].args, ("POST", "/api/v1/transfers/create"))
        body = json.loads(calls[2].kwargs["body"])
        self.assertEqual(body["request_id"], self.key)
        self.assertEqual(body["beneficiary"]["bank_details"], self.bank)
        self.assertEqual((body["reference"], body["transfer_amount"], body["transfer_method"]),
                         (NUMBER, 10, "LOCAL"))
        self.assertEqual(calls[7].args, ("POST", "/api/v1/simulation/transfers/txn-1/transition"))
        self.assertEqual(json.loads(calls[7].kwargs["body"]),
                         {"next_status": "FAILED", "failure_type": "ACCOUNT_CLOSED"})
        self.assertEqual(calls[-1].args, ("GET", "/api/v1/transfers/txn-1"))
        for call in calls[1:]:
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-token")
            self.assertNotIn("x-api-key", call.kwargs["headers"])
        self.assertTrue(all(c.args == ("api.sandbox.airwallex.com",) for c in self.https.call_args_list))

    def test_timeout_reconciles_after_restart_without_another_post(self):
        payment = self.prepare()
        self.http.getresponse.side_effect = [
            self.login, self.contact, TimeoutError(), response({"items": []}),
            response({"items": [self.transfer(request_id="wrong")]}),
            response({"items": [self.transfer()]}),
        ]
        self.client.login()
        with self.assertRaises(ProviderError):
            self.client.submit(self.db, payment)
        with closing(Database(self.path)) as reopened:
            self.assertEqual(reopened.sandbox_instruction(payment)["state"], "uncertain")
            with self.assertRaises(WorkflowError):
                self.client.submit(reopened, payment)
            for _ in range(2):
                with self.assertRaises(ProviderError):
                    self.client.reconcile(reopened, payment)
            row = self.client.reconcile(reopened, payment)
            self.assertEqual((row["transfer_id"], row["status"], row["state"]),
                             ("txn-1", "SCHEDULED", "submitting"))
        paths = [c.args[1] for c in self.http.request.call_args_list]
        self.assertEqual(paths.count("/api/v1/transfers/create"), 1)
        self.assertTrue(all(f"request_id={self.key}" in path for path in paths[-3:]))

    def test_no_approval_or_declined_cli_makes_no_requests(self):
        with self.assertRaises(WorkflowError):
            self.client.submit(self.db, 1)
        with patch("builtins.input", return_value="no"), redirect_stdout(io.StringIO()):
            with self.assertRaises(WorkflowError):
                execute("run", self.path, self.client)
        self.https.assert_not_called()
        self.assertEqual(self.db.invoice(self.invoice)["state"], "review")

    def test_wrong_returned_account_prevents_transfer(self):
        payment = self.prepare()
        bad_contact = response({"id": "ben-1", "beneficiary": {"bank_details": dict(self.bank, iban="other")}})
        self.http.getresponse.side_effect = [self.login, bad_contact]
        self.client.login()
        with self.assertRaises(ProviderError):
            self.client.submit(self.db, payment)
        self.assertEqual(self.http.request.call_count, 2)
        self.assertEqual(self.db.sandbox_instruction(payment)["state"], "prepared")

    def test_authorized_cli_creates_once_then_reads_existing_transfer(self):
        path = self.path.with_name("cli.sqlite")
        self.key = "a" * 32
        observed = response(self.transfer())
        self.http.getresponse.side_effect = [self.login, self.contact, observed, observed, self.login, observed]
        with patch("ap_agent.database.uuid4", return_value=Mock(hex=self.key)), redirect_stdout(io.StringIO()):
            with patch("builtins.input", return_value=f"APPROVE SANDBOX {NUMBER} REV 1") as consent:
                execute("run", path, self.client)
                execute("run", path, self.client)
                consent.assert_called_once()
        paths = [call.args[1] for call in self.http.request.call_args_list]
        self.assertEqual(paths.count("/api/v1/transfers/create"), 1)
        with closing(Database(path)) as db:
            self.assertEqual(db.sandbox_instruction(1)["transfer_id"], "txn-1")
            self.assertEqual(db.connection.execute("SELECT approved_by FROM approvals").fetchone()[0],
                             "test-reviewer")

    def test_missing_credentials_and_redirect(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.path.parent)}, clear=True), self.assertRaises(ProviderError):
            self.client.login()
        self.https.assert_not_called()
        self.http.getresponse.return_value = response({"token": "secret body"}, 307)
        with self.assertRaisesRegex(ProviderError, "HTTP 307") as error:
            self.client.login()
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual(self.http.request.call_count, 1)

    def test_local_credentials_load_without_echo_or_mixing_sources(self):
        folder = self.path.parent / "InvoicePaymentAgent"
        folder.mkdir()
        path = folder / ".env"
        path.write_text("AIRWALLEX_CLIENT_ID=local-id\nAIRWALLEX_API_KEY=test=key", encoding="utf-8-sig")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(parse_credentials(self.path.parent, os.environ), ("local-id", "test=key"))
            for invalid in ("AIRWALLEX_CLIENT_ID=local-id", "secret-malformed-line"):
                path.write_text(invalid)
                with self.assertRaises(ProviderError) as error:
                    parse_credentials(self.path.parent, os.environ)
                self.assertNotIn(invalid, str(error.exception))
        self.assertEqual(output.getvalue(), "")

    def test_funding_refresh_on_existing_database(self):
        self.db.connection.execute("ALTER TABLE sandbox_transfers DROP COLUMN funding_status")
        with closing(Database(self.path)) as upgraded:
            payment = self.prepare()
            self.http.getresponse.side_effect = [
                self.login, self.contact, response(self.transfer()),
                response(self.transfer(funding={"status": "FUNDED"})),
            ]
            self.client.login()
            self.client.submit(upgraded, payment)
            row = self.client.reconcile(upgraded, payment)
            self.assertEqual((row["status"], row["funding_status"]), ("SCHEDULED", "FUNDED"))
            payload = upgraded.connection.execute("SELECT payload FROM business_events ORDER BY id DESC LIMIT 1").fetchone()[0]
            self.assertEqual(json.loads(payload)["funding_status"], "FUNDED")

    def test_observation_rolls_back_with_events(self):
        payment = self.prepare()
        self.http.getresponse.side_effect = [self.login, self.contact, response(self.transfer("FAILED"))]
        self.db.connection.execute("""CREATE TRIGGER abort_status BEFORE INSERT ON business_events
            WHEN NEW.event_type='invoice.failed' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        self.client.login()
        with self.assertRaises(sqlite3.IntegrityError):
            self.client.submit(self.db, payment)
        row = self.db.sandbox_instruction(payment)
        self.assertEqual((row["state"], row["transfer_id"]), ("submitting", None))
        self.assertEqual(self.db.invoice(self.invoice)["state"], "paying")
        self.assertFalse(self.db.connection.execute(
            "SELECT 1 FROM audit_logs WHERE action='sandbox.status_observed'").fetchone())
