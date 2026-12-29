import base64
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from pypdf import PdfReader, PdfWriter

from ap_agent.database import Database
from ap_agent.extraction import ExtractionError, LINE, OpenAIExtractor
from ap_agent.intake import process_pdf
from ap_agent.process_invoice import FIXTURES, evaluate, seed_demo


def fixture_transcript(pdf):
    """Layout-specific test double. Read actual PDF cells without consulting the gold file."""
    cells = PdfReader(io.BytesIO(pdf)).pages[0].extract_text().splitlines()
    headings = {"invoice_number": "Invoice number", "invoice_date": "Invoice date", "due_date": "Due date",
                "po_number": "Purchase order", "currency": "Currency", "beneficiary": "Account holder",
                "iban": "IBAN", "subtotal": "Subtotal", "tax": "VAT", "total": "Total due"}
    record = {"supplier": cells[0]}
    for key, label in headings.items():
        value = cells[cells.index(label) + 1]
        record[key] = None if value == "-" else value
    items = cells[cells.index("Line net") + 1:cells.index("Subtotal")]
    record["lines"] = [dict(zip(LINE, items[i:i+5], strict=True)) for i in range(0, len(items), 5)]
    return record


class InvoiceProcessingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Database(Path(self.tmp) / "review.sqlite")
        self.addCleanup(self.db.close)
        seed_demo(self.db)
        self.model = Mock()
        self.model.name = "fixture-transcript"
        self.model.extract.side_effect = fixture_transcript
        self.sql = self.db.connection.execute

    def run_case(self, filename, model=None):
        key = process_pdf(self.db, FIXTURES / filename, model or self.model)
        row = self.sql("SELECT * FROM invoice_intakes WHERE id=?", (key,)).fetchone()
        findings = json.loads(row["findings_json"])
        return row, {finding["code"] for finding in findings}

    def test_fixture_field_accuracy_and_verdicts(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(evaluate(self.model), (84, 84))
        cases = {
            "valid.pdf": set(),
            "discrepancy.pdf": {"order_price_mismatch", "contract_price_mismatch", "quantity_mismatch",
                                "order_total_mismatch"},
            "bank-change.pdf": {"changed_bank_account"},
            "missing.pdf": {"missing_field", "order_total_mismatch", "total_mismatch"},
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                row, codes = self.run_case(name)
                self.assertEqual(codes, expected)
                self.assertEqual(row["invoice_id"] is None, bool(expected))
                self.assertEqual(row["pdf"], (FIXTURES / name).read_bytes())
                evidence = json.loads(row["evidence_json"])
                self.assertEqual(evidence["invoice_number"]["pages"], [1])
                self.assertTrue(evidence["supplier"]["references"])
                if name == "discrepancy.pdf":
                    price_refs = evidence["lines[0].unit_price"]["references"]
                    self.assertTrue(any(r["source"].startswith("contracts/") for r in price_refs))
                    self.assertEqual(price_refs[0]["expected"], 320)
        self.assertEqual(tuple(self.sql("SELECT state,amount_minor,account_id FROM invoices").fetchone()),
                         ("review", 4760, 1))
        for table in ("approvals", "payments", "resolution_memory"):
            self.assertEqual(self.sql(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.sql("SELECT count(*) FROM bank_accounts").fetchone()[0], 1)

    def test_duplicate_bytes_and_duplicate_identity(self):
        first, _ = self.run_case("valid.pdf")
        again, _ = self.run_case("valid.pdf")
        self.assertEqual(first["id"], again["id"])
        self.model.extract.assert_called_once()
        alternate = Path(self.tmp) / "different-bytes.pdf"
        alternate.write_bytes(first["pdf"] + b"\n")
        key = process_pdf(self.db, alternate, self.model)
        findings = self.sql("SELECT findings_json,invoice_id FROM invoice_intakes WHERE id=?", (key,)).fetchone()
        self.assertIn("duplicate_invoice", {x["code"] for x in json.loads(findings[0])})
        self.assertIsNone(findings[1])
        self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0], 1)

    def test_unverifiable_image_only_values_cannot_create_invoice(self):
        path = Path(self.tmp) / "no-text-layer.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(path)
        self.model.extract.side_effect = None
        self.model.extract.return_value = fixture_transcript((FIXTURES / "valid.pdf").read_bytes())
        key = process_pdf(self.db, path, self.model)
        row = self.sql("SELECT * FROM invoice_intakes WHERE id=?", (key,)).fetchone()
        self.assertIsNone(row["invoice_id"])
        self.assertEqual({f["code"] for f in json.loads(row["findings_json"])}, {"unverified_pdf_value"})

    def test_existing_approved_invoice_is_untouched_by_duplicate_intake(self):
        original = self.db.add_invoice(1, "nl-101", 4760, "EUR", "human", account_id=1)
        self.db.review_invoice(original, 1, "ready", "human")
        self.db.approve_invoice(original, 1, "human")
        row, codes = self.run_case("valid.pdf")
        self.assertEqual(codes, {"duplicate_invoice"})
        self.assertIsNone(row["invoice_id"])
        self.assertEqual(self.db.invoice(original)["state"], "approved")
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0], 0)

    def test_hallucinated_account_and_untrusted_model_fields(self):
        valid = fixture_transcript((FIXTURES / "valid.pdf").read_bytes())
        wrong = fixture_transcript((FIXTURES / "bank-change.pdf").read_bytes())
        wrong["iban"] = valid["iban"]
        self.model.extract.side_effect = None
        self.model.extract.return_value = wrong
        row, codes = self.run_case("bank-change.pdf")
        self.assertTrue({"unverified_pdf_value", "conflicting_pdf_account"} <= codes)
        self.assertIsNone(row["invoice_id"])
        self.model.extract.return_value = {**valid, "approved": True}
        with self.assertRaises(ExtractionError):
            self.run_case("valid.pdf")
        self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0], 0)

    def test_wrong_supplier_currency_and_repeated_items_are_held(self):
        base = fixture_transcript((FIXTURES / "valid.pdf").read_bytes())
        for field, value, expected in [("supplier", "Unknown", "unmatched_supplier"),
                                       ("currency", "USD", "currency_mismatch"),
                                       ("total", "1e30", "invalid_money"),
                                       ("lines", [base["lines"][0]] * 2, "repeated_sku")]:
            with self.subTest(field=field):
                path = Path(self.tmp) / (field + ".pdf")
                path.write_bytes((FIXTURES / "valid.pdf").read_bytes() + b"\n%" + field.encode())
                mock = Mock()
                mock.name = "fault"
                mock.extract.return_value = {**base, field: value}
                key = process_pdf(self.db, path, mock)
                row = self.sql("SELECT * FROM invoice_intakes WHERE id=?", (key,)).fetchone()
                self.assertIn(expected, [f["code"] for f in json.loads(row["findings_json"])])
                self.assertIsNone(row["invoice_id"])

    def test_reference_price_and_quantity_checked_by_sku(self):
        self.sql("UPDATE contracts SET prices_json=?", (json.dumps({"PAD-A5": 319, "CLIP-50": 200}),))
        _, codes = self.run_case("valid.pdf")
        self.assertEqual(codes, {"contract_price_mismatch"})

    def test_atomic_intake_rollback_and_retry(self):
        self.sql("""CREATE TRIGGER stop_intake BEFORE INSERT ON business_events
                    WHEN NEW.event_type='intake.matched' BEGIN SELECT RAISE(ABORT,'stop'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_case("valid.pdf")
        for table in ("invoices", "invoice_intakes"):
            self.assertEqual(self.sql(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(self.sql("SELECT 1 FROM audit_logs WHERE action='invoice.received'").fetchone())
        self.sql("DROP TRIGGER stop_intake")
        _, codes = self.run_case("valid.pdf")
        self.assertFalse(codes)

    def test_real_adapter_wire_contract_and_refusal(self):
        pdf = (FIXTURES / "valid.pdf").read_bytes()
        transcript = fixture_transcript(pdf)
        self.enterContext(patch("ap_agent.extraction.openai_key", return_value="mock-openai"))
        conn = self.enterContext(patch("ap_agent.extraction.offline.connection")).return_value
        reply = conn.getresponse.return_value
        reply.status = 200
        def packet(part):
            return json.dumps({"status": "completed", "output": [{"type": "message", "content": [part]}]}).encode()
        reply.read.side_effect = [
            packet({"type": "output_text", "text": json.dumps(transcript)}), packet({"type": "refusal"}),
        ]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "mock-openai"}, clear=True):
            self.assertEqual(OpenAIExtractor().extract(pdf), transcript)
            args = conn.request.call_args.args
            payload = json.loads(args[2])
            self.assertEqual(base64.b64decode(payload["input"][0]["content"][0]["file_data"].split(",")[1]), pdf)
            self.assertTrue(payload["text"]["format"]["strict"])
            self.assertNotIn("tools", payload)
            self.assertFalse(payload["store"])
            with self.assertRaises(ExtractionError):
                OpenAIExtractor().extract(pdf)

    def test_private_openai_file_and_retained_benchmark(self):
        from credential_fixtures import openai_key
        folder = Path(self.tmp) / "InvoicePaymentAgent"
        folder.mkdir()
        private = folder / "openai.env"
        private.write_text("OPENAI_API_KEY=test-private\n", encoding="utf-8-sig")
        with patch.dict(os.environ, {"LOCALAPPDATA": self.tmp}, clear=True):
            self.assertEqual(openai_key(Path(self.tmp), os.environ), "test-private")
            private.write_text("OPENAI_API_KEY=test-private\nextra=value")
            with self.assertRaises(ExtractionError) as error:
                openai_key(Path(self.tmp), os.environ)
            self.assertNotIn("test-private", str(error.exception))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(evaluate(self.model, self.db), (84, 84))
        self.assertEqual(self.model.extract.call_count, 4)
        self.assertEqual(self.sql("SELECT count(*) FROM invoice_intakes WHERE invoice_id IS NULL").fetchone()[0], 3)
