import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from ap_agent.database import Database, WorkflowError
from ap_agent.investigation import AIInvestigator, decide, investigate
from ap_agent.intake import normalize_dates, process_pdf
from ap_agent.process_invoice import FIXTURES, seed_demo
from test_intake import fixture_transcript


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Database(self.folder / "test.sqlite")
        self.addCleanup(self.db.close)
        seed_demo(self.db)
        self.sql = self.db.connection.execute
        self.extractor = Mock()
        self.extractor.name = "synthetic-transcriber"
        self.extractor.extract.side_effect = fixture_transcript
        self.agent = Mock()
        self.agent.name = "mock-investigator"
        self.agent.propose.side_effect = lambda case, history: {"analysis": [
            {"finding": i["id"], "route": i["routes"][0], "precedent": next((p["id"] for p in history if i["id"] in p["eligible_findings"]),None)}
            for i in case["issues"]]}

    def intake(self, name="discrepancy.pdf"):
        return process_pdf(self.db, FIXTURES / name, self.extractor)

    def investigation(self, intake):
        if not self.sql("select 1 from investigations where intake_id=?",(intake,)).fetchone():
            from commercial_fixtures import supply
            # Seed source documents before taking the snapshot for positive journeys.
            if self.sql("select number from invoice_intakes where id=?",(intake,)).fetchone()[0]=="NL-102":
                seed=investigate(self.db,intake,self.agent)
                supply(self.db,seed)
        key = investigate(self.db, intake, self.agent)
        row = self.sql("SELECT * FROM investigations WHERE id=?", (key,)).fetchone()
        return key, json.loads(row["case_json"]), json.loads(row["report_json"])

    def accept(self, key, case):
        from ap_agent.commercial import required_basis
        basis = (required_basis(self.db.connection,case) if case["issues"] and
                 all(i["code"] in {"quantity_mismatch","order_total_mismatch","order_price_mismatch","contract_price_mismatch"}
                     for i in case["issues"]) and case["number"]=="NL-102" else dict.fromkeys((i["id"] for i in case["issues"]),"test"))
        return decide(self.db, key, "accept", "fixture-reviewer", "Buyer confirmed this invoice only.", basis)

    def recurring(self, price="3.50"):
        # A separate source PDF and PO, with the same supplier and contract.
        po = self.db.add_purchase_order(1, "PO-2408", 4760, "EUR", "fixture")
        self.sql("""INSERT INTO purchase_order_terms SELECT ?,supplier_id,contract_id,lines_json
                    FROM purchase_order_terms WHERE po_id=1""", (po,))
        writer = PdfWriter()
        page = writer.add_page(PdfReader(FIXTURES / "discrepancy.pdf").pages[0])
        stream = page.get_contents().get_data().replace(b"NL-102", b"NL-105").replace(b"PO-2407", b"PO-2408")
        if price == "3.00":
            # Both the price and the gross variance reverse or change relative to the first decision.
            for old, new in [(b"3.50", b"3.00"), (b"35.00", b"30.00"), (b"47.00", b"42.00"),
                             (b"8.93", b"7.98"), (b"55.93", b"49.98")]:
                stream = stream.replace(b"("+old+b")", b"("+new+b")")
        content = DecodedStreamObject()
        content.set_data(stream)
        page[NameObject("/Contents")] = writer._add_object(content)
        path = self.folder / "recurring.pdf"
        writer.write(path)
        return process_pdf(self.db, path, self.extractor)

    def test_commercial_evidence_memory_and_recurring_review(self):
        intake = self.intake()
        key, case, report = self.investigation(intake)
        self.assertEqual(len(report["analyses"]), 4)
        self.assertEqual(report["precedents"], [])
        issue = next(i for i in case["issues"] if i["code"] == "contract_price_mismatch")
        self.assertEqual((issue["facts"][0]["pages"], issue["facts"][0]["invoice_value"], issue["expected"]),
                         ([1], "3.50", 320))
        self.assertEqual(issue["reference"], "contracts/1/prices/PAD-A5")
        invoice = self.accept(key, case)
        row = self.db.invoice(invoice)
        self.assertEqual((row["state"], row["amount_minor"], row["account_id"]), ("review", 5593, 1))
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0], 0)
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0], 0)
        next_intake = self.recurring()
        next_key, next_case, next_report = self.investigation(next_intake)
        prior = next_report["precedents"][0]
        self.assertEqual((prior["prior_invoice"], next_case["number"]), ("NL-102", "NL-105"))
        self.assertNotEqual(prior["prior_po"], next_case["po_number"])
        self.assertTrue(all(a["precedent"] == prior["id"] for a in next_report["analyses"]))
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes WHERE id=?", (next_intake,)).fetchone()[0])
        decision = self.sql("SELECT * FROM exception_decisions").fetchone()
        self.assertTrue(decision["created_at"])
        self.assertEqual(len(json.loads(decision["evidence_json"])), 4)
        for action in ("exception.investigated", "exception.accept", "resolution.reviewed", "intake.released_for_review"):
            self.assertTrue(self.sql("SELECT 1 FROM audit_logs WHERE action=?", (action,)).fetchone())
            self.assertTrue(self.sql("SELECT 1 FROM business_events WHERE event_type=? AND version=1", (action,)).fetchone())
        decide(self.db, next_key, "reject", "second-reviewer", "Current receipt contradicts the claimed delivery.", {})
        self.assertFalse(self.investigation(next_intake)[2]["precedents"])

    def test_contract_change_alone_excludes_a_precedent(self):
        key, case, _ = self.investigation(self.intake())
        self.accept(key, case)
        intake = self.recurring()
        self.assertEqual(len(self.investigation(intake)[2]["precedents"]), 1)
        self.sql("""INSERT INTO contracts(supplier_id,number,currency,prices_json)
                    SELECT supplier_id,'CT-12',currency,prices_json FROM contracts WHERE id=1""")
        self.sql("UPDATE purchase_order_terms SET contract_id=2 WHERE po_id=2")
        self.assertEqual(self.investigation(intake)[2]["precedents"], [])

    def test_opposite_direction_and_changed_contract_exclude_precedents(self):
        key, case, _ = self.investigation(self.intake())
        self.accept(key, case)
        recurring = self.recurring(price="3.00")
        report=self.investigation(recurring)[2]
        self.assertEqual([m["title"] for m in report["precedents"][0]["matches"]],["Quantity discrepancy"])
        self.assertEqual([a["finding"] for a in report["analyses"] if a["precedent"]],["F4"])
        self.sql("UPDATE contracts SET prices_json=?", ('{"PAD-A5":300,"CLIP-50":200}',))
        self.assertFalse(self.investigation(recurring)[2]["precedents"])
        self.assertFalse(self.investigation(self.intake("missing.pdf"))[2]["precedents"])

    def test_price_only_match_is_scoped_to_original_approval(self):
        from ap_agent.investigation import precedents
        prior_key, old, _ = self.investigation(self.intake())
        self.accept(prior_key, old)
        intake=self.recurring()
        _,current,_=self.investigation(intake)
        # Exclude the quantity finding; the gross variance alone cannot
        # inherit a decision that also covered a delivery discrepancy.
        current["issues"]=[i for i in current["issues"] if i["code"]!="quantity_mismatch"]
        prior,=precedents(self.db.connection,current)
        match,=prior["matches"]
        self.assertEqual(match["title"],"Price discrepancy")
        self.assertEqual(prior["eligible_findings"],["F2","F3"])
        self.assertIn("NL-102 only",prior["applicability"])
        self.assertIn("NL-105",match["need"])
        self.assertIn("PO-2408",match["need"])
        self.assertEqual(prior["prior_intake"],old["intake_id"])
        self.assertEqual(self.sql("SELECT count(*) FROM exception_decisions").fetchone()[0],1)
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes WHERE id=?",(intake,)).fetchone()[0])

    def test_partial_contradiction_suppresses_only_matching_business_issue(self):
        from ap_agent.investigation import precedents
        import copy
        first,old,_=self.investigation(self.intake())
        self.accept(first,old)
        intake=self.recurring()
        latest,current,_=self.investigation(intake)
        # Simulate the immutable snapshot of a newer, price-only rejected case.
        rejected=copy.deepcopy(current)
        rejected["issues"]=[i for i in current["issues"] if i["code"]!="quantity_mismatch"]
        with self.db._write() as db:
            rid=db.execute("INSERT INTO investigations(intake_id,model,case_json,report_json) VALUES (?,?,?,?)",
                           (intake,"fixture",json.dumps(rejected),"{}")).lastrowid
            db.execute("INSERT INTO exception_decisions(investigation_id,decision,reviewer,justification,evidence_json) VALUES (?,?,?,?,?)",
                       (rid,"reject","buyer","Pricing request rejected","{}"))
        prior,=precedents(self.db.connection,current)
        self.assertEqual([m["title"] for m in prior["matches"]],["Quantity discrepancy"])
        self.assertEqual(prior["eligible_findings"],["F4"])

    def test_reject_clarify_and_stale_snapshot(self):
        intake = self.intake()
        for action in ("reject", "clarify"):
            key, case, _ = self.investigation(intake)
            decide(self.db, key, action, "reviewer", "Need signed receipt", {})
            with self.assertRaises(WorkflowError):
                self.accept(key, case)
        key, case, _ = self.investigation(intake)
        with self.assertRaises(WorkflowError):
            decide(self.db, key, "accept", "reviewer", "missing case evidence", {})
        self.sql("UPDATE purchase_orders SET amount_minor=4000")
        with self.assertRaisesRegex(WorkflowError, "changed"):
            self.accept(key, case)
        self.assertEqual(self.sql("SELECT count(*) FROM resolution_memory").fetchone()[0], 0)
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes").fetchone()[0])

    def test_bank_requires_verified_master_and_fresh_review(self):
        intake = self.intake("bank-change.pdf")
        key, case, _ = self.investigation(intake)
        with self.assertRaisesRegex(WorkflowError, "master"):
            self.accept(key, case)
        original = self.sql("SELECT * FROM invoice_intakes").fetchone()
        data = json.loads(original["extracted_json"])
        verified = self.db.verify_account(1, data["beneficiary"], data["iban"], "fixture-master-verifier")
        with self.assertRaisesRegex(WorkflowError, "changed"):
            self.accept(key, case)
        key, case, report = self.investigation(intake)
        self.assertEqual((case["account"]["id"], case["issues"], report["precedents"]), (verified, [], []))
        self.assertEqual(self.db.invoice(self.accept(key, case))["account_id"], verified)
        stored = self.sql("SELECT * FROM invoice_intakes").fetchone()
        for field in ("extracted_json", "pdf", "evidence_json", "findings_json", "number"):
            self.assertEqual(stored[field], original[field])

    def test_placeholder_normalization_and_legacy_case(self):
        for placeholder in ("-", "", "  ", "—"):
            raw = {"invoice_date": placeholder, "due_date": placeholder}
            self.assertEqual(normalize_dates(raw), {"invoice_date": None, "due_date": None})
            self.assertEqual(raw["due_date"], placeholder)
        original = fixture_transcript((FIXTURES / "missing.pdf").read_bytes())
        original["due_date"] = "-"
        self.extractor.extract.side_effect = None
        self.extractor.extract.return_value = original
        intake = self.intake("missing.pdf")
        row = self.sql("SELECT * FROM invoice_intakes").fetchone()
        self.assertIsNone(json.loads(row["extracted_json"])["due_date"])
        self.assertEqual(json.loads(row["evidence_json"])["due_date"], {"pages": [1], "raw_value": "-"})
        self.assertEqual(hashlib.sha256(row["pdf"]).hexdigest(), row["sha256"])
        # Pre-Day-3 rows kept the raw placeholder in the extraction itself.
        self.sql("UPDATE invoice_intakes SET extracted_json=?,evidence_json='{}'", (json.dumps(original),))
        key, case, _ = self.investigation(intake)
        self.assertIn("missing_field", [i["code"] for i in case["issues"]])
        with self.assertRaises(WorkflowError):
            self.accept(key, case)

    def test_invalid_ai_citation_and_atomic_resolution_rollback(self):
        intake = self.intake()
        key, case, _ = self.investigation(intake)
        self.agent.propose.side_effect = lambda case, history: {"analysis": [
            {"finding": "unknown", "route": "amendment", "precedent": 999} for _ in case["issues"]]}
        with self.assertRaises(WorkflowError):
            investigate(self.db, intake, self.agent)
        self.sql("""CREATE TRIGGER inject_failure BEFORE INSERT ON business_events
                    WHEN NEW.event_type='intake.released_for_review' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.accept(key, case)
        for table in ("invoices", "exception_decisions", "resolution_memory", "precedent_context"):
            self.assertEqual(self.sql(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes").fetchone()[0])
        self.assertFalse(self.sql("SELECT 1 FROM audit_logs WHERE action='exception.accept'").fetchone())

    def test_ai_wire_schema_and_advice_only_boundary(self):
        model = AIInvestigator()
        with patch.object(model, "structured_response", return_value={"F1": {"route": "bank", "precedent": "none"}}) as api:
            key = investigate(self.db, self.intake("bank-change.pdf"), model)
        request = api.call_args.args[0]
        allowed = request["text"]["format"]["schema"]["properties"]["F1"]["properties"]
        self.assertEqual(allowed["route"]["enum"], ["bank"])
        self.assertEqual(allowed["precedent"]["enum"], ["none"])
        self.assertNotIn("tools", request)
        self.assertFalse(request["store"])
        bank = self.sql("SELECT destination FROM bank_accounts").fetchone()[0]
        self.assertNotIn(bank, request["input"])
        self.assertFalse(self.sql("SELECT 1 FROM exception_decisions WHERE investigation_id=?", (key,)).fetchone())
