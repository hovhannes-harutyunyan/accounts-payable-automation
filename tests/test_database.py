import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from ap_agent.database import Database, WorkflowError


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "demo.sqlite"
        self.store = Database(self.path)
        self.addCleanup(self.store.close)
        self.sql = self.store.connection.execute
        self.supplier = self.store.add_supplier("Demo Stationery", "sam")
        self.account = self.store.verify_account(self.supplier, "Demo Stationery", "fake-A", "sam")
        self.fixture = json.loads(Path(__file__).with_name("fixtures").joinpath("invoice.json").read_text())
        po = self.store.add_purchase_order(self.supplier, "PO-7", 120035, "EUR", "sam")
        self.invoice = self.store.add_invoice(self.supplier, **self.fixture, actor="intake",
                                              account_id=self.account, po_id=po)

    def approve(self):
        self.store.review_invoice(self.invoice, 1, "ready", "sam")
        return self.store.approve_invoice(self.invoice, 1, "alex")

    def count(self, table):
        return self.sql(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_lifecycle_and_approval_evidence(self):
        approval = self.approve()
        payment = self.store.prepare_payment(self.invoice, "worker")
        for state in ("submitting", "uncertain", "succeeded"):
            self.store.advance_payment(payment, state, "worker")
        self.assertEqual(self.store.invoice(self.invoice)["state"], "paid")
        self.assertEqual(tuple(self.sql(
            """SELECT invoice_id,revision,approvals.supplier_id,beneficiary,destination,amount_minor,currency,
                      approved_by FROM approvals JOIN bank_accounts ON bank_accounts.id=account_id
                      WHERE approvals.id=?""",
            (approval,)).fetchone()),
            (self.invoice, 1, self.supplier, "Demo Stationery", "fake-A", 120035, "EUR", "alex"))
        event = self.sql("SELECT * FROM business_events ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual((event["event_type"], event["version"]), ("invoice.paid", 1))
        self.assertEqual(json.loads(event["payload"])["payment_id"], payment)
        self.assertEqual(self.count("audit_logs"), self.count("business_events"))

    def test_duplicate_identity_is_per_supplier(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_invoice(self.supplier, " demo-0007 ", 1, "EUR", "sam")
        other = self.store.add_supplier("Demo Two", "sam")
        self.store.add_invoice(other, **self.fixture, actor="sam")
        self.assertEqual(self.count("invoices"), 2)

    def test_amount_or_currency_change_alone_invalidates_approval(self):
        self.approve()
        for revision, amount, currency in ((1, 120036, "EUR"), (2, 120036, "USD")):
            self.store.revise_invoice(self.invoice, revision, amount, currency, self.account, "sam")
            with self.assertRaises(WorkflowError):
                self.store.prepare_payment(self.invoice, "worker")
            self.store.review_invoice(self.invoice, revision + 1, "ready", "sam")
            self.store.approve_invoice(self.invoice, revision + 1, "alex")

    def test_resolution_keeps_review_text_out_of_events_and_audit(self):
        resolution = self.store.remember_resolution(self.invoice, "PO mismatch", "private note", "alex")
        self.assertEqual(self.sql("SELECT resolution FROM resolution_memory WHERE id=?",
                                  (resolution,)).fetchone()[0], "private note")
        for payload, in self.sql("SELECT details FROM audit_logs UNION ALL SELECT payload FROM business_events"):
            self.assertNotIn("private note", payload)
            self.assertNotIn("fake-A", payload)

    def test_amounts_are_exact_integers(self):
        for amount in (10.0, True, "100", 0, -1, 2**63):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.store.add_invoice(self.supplier, "test", amount, "EUR", "sam")
        amount = 2**53 + 1
        key = self.store.add_invoice(self.supplier, "large", amount, "EUR", "sam")
        self.assertEqual(self.store.invoice(key)["amount_minor"], amount)

    def test_revision_prevents_stale_or_revived_authorization(self):
        self.approve()
        self.store.revise_invoice(self.invoice, 1, 999, "USD", None, "sam")
        with self.assertRaises(WorkflowError):
            self.store.review_invoice(self.invoice, 2, "ready", "sam")
        self.store.revise_invoice(self.invoice, 2, 120035, "EUR", self.account, "sam")
        self.store.review_invoice(self.invoice, 3, "ready", "sam")
        with self.assertRaises(WorkflowError):
            self.store.approve_invoice(self.invoice, 1, "alex")
        with self.assertRaises(WorkflowError):
            self.store.prepare_payment(self.invoice, "worker")
        self.store.approve_invoice(self.invoice, 3, "alex")
        self.assertEqual(self.count("approvals"), 2)

    def test_account_change_requires_verified_supplier_account(self):
        self.approve()
        other = self.store.add_supplier("Another Demo", "sam")
        wrong = self.store.verify_account(other, "Other", "fake-B", "sam")
        for account in (wrong, 999):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.revise_invoice(self.invoice, 1, 120035, "EUR", account, "sam")
        verified = self.store.verify_account(self.supplier, "New payee", "fake-C", "sam")
        self.store.revise_invoice(self.invoice, 1, 120035, "EUR", verified, "sam")
        with self.assertRaises(WorkflowError):
            self.store.prepare_payment(self.invoice, "worker")
        for statement in ("UPDATE bank_accounts SET destination='fake-D'",
                          "UPDATE approvals SET amount_minor=1", "DELETE FROM approvals"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.sql(statement)

    def test_rejection_is_terminal_and_approval_cannot_skip_review(self):
        with self.assertRaises(WorkflowError):
            self.store.approve_invoice(self.invoice, 1, "alex")
        self.store.review_invoice(self.invoice, 1, "rejected", "sam")
        with self.assertRaises(WorkflowError):
            self.store.review_invoice(self.invoice, 1, "ready", "sam")

    def test_uncertain_attempt_survives_restart_and_cannot_be_resubmitted(self):
        self.approve()
        payment = self.store.prepare_payment(self.invoice, "worker")
        key = self.sql("SELECT idempotency_key FROM payments").fetchone()[0]
        with self.assertRaises(WorkflowError):
            self.store.advance_payment(payment, "succeeded", "worker")
        self.store.advance_payment(payment, "submitting", "worker")
        self.store.advance_payment(payment, "uncertain", "worker")
        reopened = Database(self.path)
        self.addCleanup(reopened.close)
        for operation in (
            lambda: reopened.prepare_payment(self.invoice, "worker"),
            lambda: reopened.advance_payment(payment, "submitting", "worker"),
            lambda: reopened.revise_invoice(self.invoice, 1, 42, "USD", self.account, "sam"),
        ):
            with self.assertRaises(WorkflowError):
                operation()
        reopened.advance_payment(payment, "failed", "reconciler")
        self.assertEqual(reopened.invoice(self.invoice)["state"], "failed")
        self.assertEqual(self.sql("SELECT idempotency_key FROM payments").fetchone()[0], key)

    def test_event_failure_rolls_back_payment_invoice_audit_and_events(self):
        self.approve()
        counts = (self.count("audit_logs"), self.count("business_events"))
        self.sql("""CREATE TRIGGER fail_event BEFORE INSERT ON business_events
                    WHEN NEW.event_type='invoice.paying'
                    BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.prepare_payment(self.invoice, "worker")
        self.assertEqual(self.count("payments"), 0)
        self.assertEqual(self.store.invoice(self.invoice)["state"], "approved")
        self.assertEqual((self.count("audit_logs"), self.count("business_events")), counts)
        self.sql("DROP TRIGGER fail_event")
        self.store.prepare_payment(self.invoice, "worker")

    def test_concurrent_payment_preparation_has_one_winner(self):
        self.approve()
        barrier = Barrier(2)

        def prepare():
            store = Database(self.path)
            try:
                barrier.wait(timeout=5)
                store.prepare_payment(self.invoice, "worker")
                return True
            except WorkflowError:
                return False
            finally:
                store.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(prepare) for _ in range(2)]
            self.assertEqual(sorted(task.result() for task in results), [False, True])
        self.assertEqual(self.count("payments"), 1)
