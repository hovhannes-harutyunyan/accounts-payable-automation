import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from commercial_fixtures import document,reply,terms_for
from test_intake import fixture_transcript
from ap_agent.commercial import required_basis
from ap_agent.database import Database,WorkflowError
from ap_agent.intake import process_pdf
from ap_agent.investigation import assess,decide,investigate
from ap_agent.process_invoice import FIXTURES,seed_demo


class CommercialControlTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store=Database(root/"only.sqlite")
        self.addCleanup(self.store.close)
        seed_demo(self.store)
        extractor=Mock();extractor.name="synthetic";extractor.extract.side_effect=fixture_transcript
        self.k=process_pdf(self.store,FIXTURES/"discrepancy.pdf",extractor)
        self.db=self.store.connection
        self.model=Mock(); self.model.name="advisory"
        self.model.propose.side_effect=lambda c,h:{"analysis":[dict(finding=i["id"],route=i["routes"][0]) for i in c["issues"]]}
        self.key=investigate(self.store,self.k,self.model)
        self.terms=terms_for(self.store,self.key)

    def attach(self,records):
        reply(self.store,self.key,[(t["Document"]+".pdf",document(t)) for t in records],register_forms=True)

    def snapshot(self):
        self.key=investigate(self.store,self.k,self.model)
        return assess(self.db,self.k)

    def blocked(self,case):
        with self.assertRaises(WorkflowError):
            required_basis(self.db,case)
        fake=dict.fromkeys((i["id"] for i in case["issues"]),"No approval exists")
        with self.assertRaises(WorkflowError):
            decide(self.store,self.key,"accept","AP","No approval exists",fake)
        for table in ("invoices","exception_decisions","resolution_memory","precedent_context","approvals","payments"):
            self.assertEqual(self.db.execute("select count(*) from "+table).fetchone()[0],0)
        self.assertIsNone(self.db.execute("select invoice_id from invoice_intakes").fetchone()[0])

    def release(self,case):
        basis=required_basis(self.db,case)
        inv=decide(self.store,self.key,"accept","AP","Reviewed current purchasing records",basis)
        self.assertEqual(self.store.invoice(inv)["state"],"review")
        self.assertEqual(self.db.execute("select count(*) from resolution_memory").fetchone()[0],1)
        for table in ("approvals","payments"):
            self.assertEqual(self.db.execute("select count(*) from "+table).fetchone()[0],0)

    def test_no_authority_or_false_model_cannot_release(self):
        self.blocked(self.snapshot())

    def test_condition_precedent_and_completion(self):
        price,quantity=self.terms
        self.attach([dict(price,Condition="Inspection passed"),quantity])
        self.blocked(self.snapshot())
        self.attach([dict(price,Document="QA-21",Kind="Inspection passed",Approval=price["Document"])])
        self.release(self.snapshot())

    def test_unrelated_tax_increase_cannot_use_approved_line_documents(self):
        from ap_agent.commercial import review
        self.attach(self.terms)
        case=self.snapshot()
        data=json.loads(self.db.execute("select extracted_json from invoice_intakes").fetchone()[0])
        groups,_=review(self.db,dict(case,amount_minor=6593),dict(data,tax="18.93",total="65.93"))
        self.assertTrue(groups)
        self.assertTrue(all(not g["supported"] for g in groups))
        self.assertIn("tax",groups[0]["requirements"][-1][0])

    def test_scope_dates_caps_contradiction_and_unknowns(self):
        for change in ({"Invoice":"NL-1020"},{"PO":"PO-other"},{"Effective":"2099-01-01"},
                       {"Expires":"2025-01-01"},{"Quantity cap":"9"},{"Net cap":"34.99"},
                       {"Unit price":"3.51"},{"Kind":"Revoked"},{"Condition":"Maybe later"},
                       {"Kind":"Superseded"},{"Currency":"USD"}):
            with self.subTest(change=change):
                self.db.execute("savepoint scenario")
                key=self.key
                try:
                    self.attach([dict(self.terms[0],**change),self.terms[1]])
                    self.blocked(self.snapshot())
                finally:
                    self.db.execute("rollback to scenario");self.db.execute("release scenario")
                    self.key=key
        self.attach(self.terms+[dict(self.terms[0],Document="SECOND-9")])
        self.blocked(self.snapshot())

    def test_original_nl102_pdfs_bound_to_independent_register(self):
        files=[]
        expected={"PE-102-01":"2d0caa6655ebde4487bd02b487d6c8a1cea26a5412b21a1648b58c301881104b",
                  "GR-102-01":"9fb52c00830555b7ce2961d4dc0bfdf450f843553e8ea0ab2c3039d7ea7bd5d1"}
        # Independent purchasing register fixture, transcribed from the original
        # signed records. No field or limit is derived from the invoice under test.
        issued=dict(Supplier="Nordlicht Musterbedarf GmbH",Invoice="NL-102",PO="PO-2407",
                    Currency="EUR",Issued="2026-11-24",Effective="2026-11-02",Expires="Invoice only",Condition="None",Approval="-")
        register=[
            dict(issued,Document="PE-102-01",Kind="Price approval",SKU="PAD-A5",
                 **{"Unit price":"3.50","Quantity cap":"10","Net cap":"35.00"}),
            dict(issued,Document="GR-102-01",Kind="Order and receipt",SKU="CLIP-50",
                 **{"Unit price":"2.00","Quantity cap":"6","Net cap":"12.00"})]
        # Independently authorize this demo buyer for the two offline records.
        from ap_agent.commercial import NO_EVIDENCE
        reply(self.store,self.key,[],body=NO_EVIDENCE)
        for terms in register:
            name=terms["Document"]
            data=(FIXTURES.parent/"commercial"/(name+".pdf")).read_bytes()
            digest=hashlib.sha256(data).hexdigest()
            self.assertEqual(digest,expected[name])
            self.db.execute("insert into purchasing_evidence_register select ?,id,?,1 from purchasing_mandates where kind=?",
                            (digest,json.dumps(terms),terms["Kind"]))
            files.append((name+".pdf",data))
        reply(self.store,self.key,files)
        case=self.snapshot()
        basis=required_basis(self.db,case)
        self.assertIn("PE-102-01",basis["F2"])
        self.assertIn("GR-102-01",basis["F4"])
        self.db.execute("update purchasing_evidence_register set active=0")
        with self.assertRaises(WorkflowError):
            decide(self.store,self.key,"accept","AP","Old evidence",basis)
        self.assertEqual(self.db.execute("select count(*) from resolution_memory").fetchone()[0],0)
        self.db.execute("update purchasing_evidence_register set active=1")
        self.release(case)

    def test_new_adverse_reply_invalidates_displayed_basis(self):
        self.attach(self.terms)
        case=self.snapshot()
        basis=required_basis(self.db,case)
        reply(self.store,self.key,[],body="This approval was revoked.")
        with self.assertRaises(WorkflowError):
            decide(self.store,self.key,"accept","AP","Stale review",basis)
        self.blocked(case)

    def test_contact_without_active_spending_mandate_cannot_authorize(self):
        self.attach(self.terms)
        self.db.execute("update purchasing_mandates set max_net_minor=1")
        self.blocked(self.snapshot())
        self.db.execute("update purchasing_mandates set active=0")
        self.blocked(self.snapshot())

    def test_po_scoped_document_consumed_only_with_human_decision(self):
        self.attach([dict(t,Invoice="PO only") for t in self.terms])
        case=self.snapshot()
        self.assertFalse(self.db.execute("select 1 from commercial_document_uses").fetchone())
        self.release(case)
        self.assertEqual(self.db.execute("select count(*) from commercial_document_uses").fetchone()[0],2)
        from ap_agent.commercial import records
        # Same PO and document IDs on a second intake must not reuse the ceiling.
        raw=self.db.execute("select * from invoice_intakes where id=?",(self.k,)).fetchone()
        cols=["sha256","pdf","extractor","extracted_json","evidence_json","findings_json","supplier_id","number"]
        vals=[raw[c] for c in cols]; vals[0]="a"*64;vals[-1]="NEXT"
        next_id=self.db.execute("insert into invoice_intakes("+",".join(cols)+") values (?,?,?,?,?,?,?,?)",vals).lastrowid
        inv=self.db.execute("insert into investigations(intake_id,model,case_json,report_json) values (?,'test','{}','{}')",
                            (next_id,)).lastrowid
        reply(self.store,inv,[(t["Document"]+".pdf",document(dict(t,Invoice="PO only"))) for t in self.terms])
        with self.assertRaisesRegex(WorkflowError,"already used"):
            records(self.db,dict(case,intake_id=next_id))

    def test_claimed_buyer_identity_and_unregistered_pdf_are_insufficient(self):
        reply(self.store,self.key,[(t["Document"],document(t)) for t in self.terms])
        self.blocked(self.snapshot())

    def test_supplier_has_no_purchasing_authority(self):
        reply(self.store,self.key,[(t["Document"],document(t)) for t in self.terms],role="supplier")
        self.blocked(self.snapshot())
