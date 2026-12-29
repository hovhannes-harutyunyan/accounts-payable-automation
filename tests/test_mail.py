import base64
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock

from ap_agent.database import Database, WorkflowError
from ap_agent.gmail import Gmail
from ap_agent.history import comparable
from ap_agent.investigation import decide
from ap_agent.mail_intake import poll, setup
from ap_agent.process_invoice import FIXTURES
from ap_agent.repository import discover
from test_intake import fixture_transcript


class MailTests(unittest.TestCase):
    def setUp(self):
        self.private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        setup(self.private)
        self.root = self.private / "documents"
        self.store = Database(self.private / "gmail-demo.sqlite")
        self.addCleanup(self.store.close)
        self.sql = self.store.connection.execute
        self.users = Mock()
        self.users.labels.return_value.list.return_value.execute.return_value = {
            "labels": [{"name": "AP-Agent-Test", "id": "test"}]}
        self.api = self.users.messages.return_value
        self.mail = {}
        self.labels = ["test"]
        self.api.list.return_value.execute.side_effect = lambda: {"messages": [{"id": k} for k in self.mail]}
        def get(id, format, **kwargs):
            return Mock(execute=lambda: {"labelIds": self.labels, "raw": base64.urlsafe_b64encode(self.mail[id]).decode(),
                                         "threadId": "t", "internalDate": "123"})
        self.api.get.side_effect = get
        self.extract = Mock(name="extractor")
        self.extract.name = "fixture"
        self.extract.extract.side_effect = fixture_transcript
        self.model = Mock()
        self.model.name = "fixture"
        self.model.propose.side_effect = lambda case, history: {"analysis": [
            {"finding": i["id"], "route": i["routes"][0]} for i in case["issues"]]}

    def send(self, mid, filename):
        msg = EmailMessage()
        msg["From"] = "unverified@example.invalid"
        msg.set_content("Synthetic mail")
        msg.add_attachment((FIXTURES / filename).read_bytes(), maintype="application", subtype="pdf", filename=filename)
        self.mail[mid] = msg.as_bytes()

    def poll(self):
        poll(self.store, Gmail(self.users), self.root, self.extract, self.model)

    def test_gmail_to_review_and_deduplication(self):
        self.send("1", "valid.pdf")
        self.poll()
        self.send("2", "discrepancy.pdf")
        self.send("3", "discrepancy.pdf")
        self.poll()
        self.poll()
        self.api.list.assert_called_with(userId="me", labelIds=["test"], q="has:attachment filename:pdf", pageToken=None)
        self.assertEqual(self.extract.extract.call_count, 2)
        self.assertEqual(self.model.propose.call_count, 1)
        self.assertEqual(self.sql("SELECT count(*) FROM gmail_parts WHERE completed=1").fetchone()[0], 3)
        self.assertEqual(self.sql("SELECT raw FROM gmail_messages WHERE id='2'").fetchone()[0], self.mail["2"])
        case = json.loads(self.sql("SELECT case_json FROM investigations").fetchone()[0])
        self.assertEqual([x["number"] for x in case["historical_observations"]], ["NL-101"])
        self.assertEqual(case["historical_observations"][0]["payment_state"], None)
        price = next(i for i in case["issues"] if i["code"] == "contract_price_mismatch")
        self.assertEqual({d["path"] for d in price["facts"][0]["documents"]}, {"orders/PO-2407.pdf", "contracts/CT-11.pdf"})
        self.assertTrue(all(d["page"] == 1 for d in price["facts"][0]["documents"]))
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0], 0)

    def test_missing_document_blocks_even_with_cached_terms(self):
        self.send("1", "valid.pdf")
        self.poll()
        (self.root / "contracts/CT-11.pdf").unlink()
        self.send("2", "discrepancy.pdf")
        self.poll()
        key, case = self.sql("SELECT id,case_json FROM investigations").fetchone()
        self.assertIn("missing_contract_document", [i["code"] for i in json.loads(case)["issues"]])
        with self.assertRaises(WorkflowError):
            decide(self.store, key, "accept", "reviewer", "attempt", {})

    def test_conflicting_contract_terms_and_ambiguous_documents(self):
        from reportlab.pdfgen.canvas import Canvas
        path = self.root / "contracts/CT-11.pdf"
        from ap_agent.repository import parse
        doc = parse(path.read_bytes())
        canvas = Canvas(str(path))
        lines = ["Supply agreement"] + [f"{k}: {v}" for k,v in doc["fields"].items()] + [
            "SKU | Unit price", "PAD-A5 | 3.90", "CLIP-50 | 2.00"]
        for n, line in enumerate(lines):
            canvas.drawString(50, 780 - 20*n, line)
        canvas.save()
        self.send("1", "valid.pdf")
        self.poll()
        self.assertIn("contradictory_reference_terms", self.sql("SELECT findings_json FROM invoice_intakes").fetchone()[0])
        (path.parent / "second.pdf").write_bytes(path.read_bytes())
        self.send("2", "discrepancy.pdf")
        self.poll()
        self.assertIn("ambiguous_contract_document", self.sql("SELECT findings_json FROM invoice_intakes WHERE id=2").fetchone()[0])

    def test_irrelevant_history_and_bank_control(self):
        self.send("1", "valid.pdf")
        self.poll()
        data = fixture_transcript((FIXTURES / "discrepancy.pdf").read_bytes())
        docs = discover(self.root, data)
        for supplier, currency, digest in [(999,"EUR",docs["contract"]["sha256"]), (1,"USD",docs["contract"]["sha256"]),
                                            (1,"EUR","other-version")]:
            docs["contract"]["sha256"] = digest
            self.assertEqual(comparable(self.store.connection, supplier, dict(data, currency=currency), docs), [])
        self.send("2", "bank-change.pdf")
        self.poll()
        self.assertIn("changed_bank_account", self.sql("SELECT case_json FROM investigations").fetchone()[0])
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes WHERE id=2").fetchone()[0])

    def test_label_removed_skips_raw_download(self):
        self.send("1", "valid.pdf")
        self.labels = []
        self.poll()
        self.api.get.assert_called_once_with(userId="me", id="1", format="minimal", fields="labelIds")
        self.assertEqual(self.sql("SELECT count(*) FROM gmail_messages").fetchone()[0], 0)

    def test_investigation_failure_resumes_without_reextracting(self):
        self.send("1", "discrepancy.pdf")
        propose = self.model.propose.side_effect
        self.model.propose.side_effect = RuntimeError("private error")
        self.poll()
        self.model.propose.side_effect = propose
        self.poll()
        self.assertEqual(tuple(self.sql("SELECT completed,attempts,last_error FROM gmail_parts").fetchone()), (1,2,None))
        self.assertEqual(self.extract.extract.call_count, 1)

    def test_historic_failed_payment_cannot_authorize_new_case(self):
        self.send("1", "valid.pdf")
        self.poll()
        # Historical transactions in this test exist only in temporary SQLite.
        self.store.review_invoice(1, 1, "ready", "fixture")
        self.store.approve_invoice(1, 1, "fixture")
        payment = self.store.prepare_payment(1, "fixture")
        self.store.advance_payment(payment, "submitting", "fixture")
        self.store.advance_payment(payment, "failed", "fixture")
        self.send("2", "discrepancy.pdf")
        self.poll()
        case = json.loads(self.sql("SELECT case_json FROM investigations").fetchone()[0])
        fact = case["historical_observations"][0]
        self.assertEqual(fact["payment_state"], "failed")
        self.assertEqual(fact["prior_payment_approvals"][0]["amount_minor"], 4760)
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes WHERE id=2").fetchone()[0])

    def test_alias_scopes_download_and_screens_mixed_attachments(self):
        alias = "fixture+invoices@gmail.com"
        self.users.getProfile.return_value.execute.return_value = {"emailAddress": "fixture@gmail.com"}
        box = Gmail(self.users)
        box.use_alias("invoices")
        self.labels = []
        msg = EmailMessage()
        msg["To"] = alias
        msg.set_content("Test")
        for filename, path in [("scan.pdf", FIXTURES / "bank-change.pdf"),
                               ("invoice.pdf", self.root / "orders/PO-2407.pdf")]:
            msg.add_attachment(path.read_bytes(), maintype="application", subtype="pdf", filename=filename)
        self.mail["alias"] = msg.as_bytes()
        self.mail["personal"] = b""
        original = self.api.get.side_effect
        def get(id, format, **kwargs):
            if format == "metadata":
                value = alias if id == "alias" else f'"{alias}" <fixture@gmail.com>'
                return Mock(execute=lambda: {"payload": {"headers": [{"name": "To", "value": value}]}})
            self.assertEqual(id, "alias")
            return original(id, format, **kwargs)
        self.api.get.side_effect = get
        for _ in range(2):
            poll(self.store, box, self.root, self.extract, self.model)
        self.users.labels.assert_not_called()
        self.assertIn("to:"+alias, self.api.list.call_args.kwargs["q"])
        self.assertNotIn("labelIds", self.api.list.call_args.kwargs)
        self.assertEqual(self.extract.extract.call_count, 1)
        self.assertEqual(self.sql("SELECT count(*) FROM gmail_messages").fetchone()[0], 1)
        self.assertEqual(self.sql("SELECT count(*) FROM audit_logs WHERE action='mail.other_document'").fetchone()[0], 1)
        self.assertIn("changed_bank_account", self.sql("SELECT case_json FROM investigations").fetchone()[0])

    def test_invalid_tag_and_unknown_pdf_fail_closed(self):
        from ap_agent.mail_intake import document_kind
        with self.assertRaises(ValueError):
            Gmail(self.users).use_alias("invoices OR in:anywhere")
        self.assertEqual(document_kind(b"invalid pdf"), "needs_document_review")
