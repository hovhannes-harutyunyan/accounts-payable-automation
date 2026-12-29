import io
import json
import unittest
from unittest.mock import Mock
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
import test_followup
from ap_agent import business_review as review, correspondence
from ap_agent.investigation import investigate
from ap_agent.process_invoice import FIXTURES
from ap_agent.web import create_app
from ap_agent.workspace_payments import authorize, snapshot
from ap_agent.database import WorkflowError


class WorkflowRefinements(unittest.TestCase):
    setUp=test_followup.FollowupTests.setUp
    send=test_followup.FollowupTests.send
    poll=test_followup.FollowupTests.poll
    intake=test_followup.FollowupTests.intake
    post=test_followup.FollowupTests.post

    def test_grouped_review_and_targeted_messages(self):
        k=self.intake("discrepancy")
        page=self.web.get(f"/invoice/{k}").get_data(as_text=True)
        for value in ("€3.00","€4.00","€7.00","€1.33","€8.33"):
            self.assertIn(value,page)
        self.assertEqual(page.count('name="resolution_'),2)
        for role,greeting in [("buyer","Hello purchasing team"),("supplier","Hello supplier accounts team")]:
            q=correspondence.new_draft(self.store,k,1,"agent",role)
            body=self.sql("SELECT body FROM clarifications WHERE id=?",(q,)).fetchone()[0]
            self.assertTrue(body.startswith(greeting))
            for fact in ("€3.50","€3.20","6 units","4 ordered"):
                self.assertIn(fact,body)
        inbox=self.web.get("/?view=exceptions").data
        self.assertIn(b"On hold",inbox)
        self.assertIn(b"Draft ready",inbox)
        args=dict(investigation=1,decision="accept",reason="Checked amendment and receiving authority",
                  resolution_F2="evidence",resolution_F4="evidence")
        self.post(k,"decision",**args)
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes").fetchone()[0])
        self.post(k,"decision",**dict(args,resolution_F2="exception",authority_F2="Buyer approval PO amendment A",
                                     resolution_F4="exception",authority_F4="Receiver and manager signed note B"))
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes").fetchone()[0])
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],0)

    def test_reply_citations_require_substantive_buyer_support(self):
        g=dict(key="F1",issues=["F1"],title="Price discrepancy")
        def evidence(role,quote):
            a=dict(assessment="resolved",quote=quote,source="Reply body")
            review.issue_evidence([g],[dict(role=role,id=2,analysis_json=json.dumps({"F1":a}))])
        evidence("supplier","Approved EUR 3.50 per unit")
        self.assertFalse(g["supported"])
        evidence("buyer","PO-2407")
        self.assertFalse(g["supported"])
        evidence("buyer","I authorized EUR 3.50 per unit for NL-102 per amendment A")
        self.assertTrue(g["supported"])
        fields=review.decision_basis([g],None,{"resolution_F1":"evidence"})
        self.assertIn("amendment A",fields["F1"])

    def test_corrected_pdf_versions_and_separate_authorization(self):
        self.correction_journey(already_received=False)

    def test_correction_already_received_by_gmail(self):
        self.correction_journey(already_received=True)

    def correction_journey(self,already_received):
        k=self.intake("bank-change")
        original=self.sql("SELECT pdf,extracted_json FROM invoice_intakes").fetchone()
        disputed=json.loads(original[1])["iban"]
        verified=self.sql("SELECT destination FROM bank_accounts").fetchone()[0]
        writer=PdfWriter()
        page=writer.add_page(PdfReader(io.BytesIO(original[0])).pages[0])
        stream=DecodedStreamObject()
        stream.set_data(page.get_contents().get_data().replace(disputed.encode(),verified.encode()))
        page[NameObject("/Contents")]=writer._add_object(stream)
        out=io.BytesIO()
        writer.write(out)
        self.app.config["EXTRACTOR_FACTORY"]=lambda:self.extract
        if already_received:
            from email.message import EmailMessage
            msg=EmailMessage()
            msg.set_content("Corrected synthetic invoice attached.")
            msg.add_attachment(out.getvalue(),maintype="application",subtype="pdf",filename="corrected.pdf")
            self.mail["replacement"]=msg.as_bytes()
            self.poll()
            held=self.web.get("/invoice/1").data
            self.assertIn(b"corrected.pdf",held)
            self.assertIn(b"previously verified account",held)
            self.assertIn(b"Compare both versions",self.web.get("/invoice/2").data)
            fingerprints=self.sql("SELECT sha256 FROM invoice_intakes ORDER BY id").fetchall()
            fields=dict(original_digest=fingerprints[0][0],digest=fingerprints[1][0],replacement=2,confirm="yes")
            with self.store._write() as db:
                from ap_agent.intake import gmail_correction
                db.execute("SAVEPOINT competing_version")
                db.execute("""INSERT INTO invoice_intakes(sha256,pdf,extractor,extracted_json,evidence_json,
                    findings_json,supplier_id,number) SELECT ?,pdf,extractor,extracted_json,evidence_json,
                    findings_json,supplier_id,number FROM invoice_intakes WHERE id=2""",("0"*64,))
                self.assertIsNone(gmail_correction(db,k))
                db.execute("ROLLBACK TO competing_version")
                db.execute("RELEASE competing_version")
            for invalid in (dict(confirm=""),dict(original_digest="stale"),dict(digest="stale")):
                self.post(k,"link-correction",**(fields|invalid))
                self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0],0)
            response=self.post(k,"link-correction",**fields)
            self.assertIn(b"Payment review",response.data)
            self.post(k,"link-correction",**fields)
            self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0],1)
            self.assertEqual(self.sql("SELECT source FROM invoice_corrections").fetchone()[0],
                             "Confirmed Gmail correction: bank-change -> replacement")
        else:
            correction=dict(pdf=(io.BytesIO(out.getvalue()),"corrected.pdf"),source="Trusted reply from supplier")
            response=self.post(k,"correct",**correction)
            self.assertIn(b"Corrected invoice revalidated",response.data)
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],0)
        self.assertEqual(self.sql("SELECT original,replacement FROM invoice_corrections").fetchone()[:],(1,2))
        self.assertEqual(self.web.get("/invoice/1/document/invoice").data,original[0])
        self.assertEqual(self.web.get("/invoice/2/document/invoice").data,out.getvalue())
        with self.assertRaises(WorkflowError): investigate(self.store,k,self.model)
        if already_received:
            self.assertEqual(self.store.invoice(1)["destination"],verified)
            self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],0)
            return
        authorize(self.store,2,snapshot(self.store.invoice(1)))
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],1)
        self.assertIn(b"Corrected document received",self.web.get("/?view=activity&invoice=NL-103").data)

    def test_register_and_lookup_only(self):
        self.intake("valid")
        authorize(self.store,1,snapshot(self.store.invoice(1)))
        app=create_app(self.private/"gmail-demo.sqlite",archive=self.private/"gmail-demo.sqlite")
        client=Mock()
        app.config["STATUS_CLIENT"]=lambda:client
        web=app.test_client()
        self.assertIn(b"Airwallex sandbox",web.get("/?view=payments").data)
        self.assertIn(b"Approved instruction",web.get("/payment/mock/1").data)
        with web.session_transaction() as sess: csrf=sess["csrf"]
        web.post("/payment/sandbox/1",data={"csrf":csrf})
        client.reconcile.assert_called_once()
        client.submit.assert_not_called()
        self.assertEqual(self.sql("SELECT count(*) FROM payments").fetchone()[0],1)
    def test_specialist_release_requires_completed_inspection(self):
        from commercial_fixtures import terms_for, reply, document
        k=self.intake("discrepancy")
        price,quantity=terms_for(self.store,1)
        price=dict(price,Condition="Inspection passed")
        def attach(key,terms):
            reply(self.store,key,[(t["Document"]+".pdf",document(t)) for t in terms],register_forms=True)
            return investigate(self.store,k,self.model)
        def release(key):
            return self.post(k,"decision",investigation=key,reason="Reviewed commercial records",
                             decision="accept",resolution_F2="evidence",resolution_F4="evidence")
        v=attach(1,[price,quantity])
        self.assertIn(b"separate dated completion record",release(v).data)
        self.assertFalse(self.sql("select 1 from exception_decisions").fetchone())
        self.assertFalse(self.sql("select 1 from resolution_memory").fetchone())
        v=attach(v,[dict(price,Kind="Inspection passed",Document="QA-202",Approval=price["Document"],Condition="None")])
        self.assertIn(b"Authorize mock payment",release(v).data)
        self.assertEqual(self.sql("select state,amount_minor from invoices").fetchone()[:],("review",5593))
        self.assertEqual(self.sql("select count(*) from resolution_memory").fetchone()[0],1)
        for t in ("payments","approvals"):
            self.assertEqual(self.sql("select count(*) from "+t).fetchone()[0],0)

    def test_linked_buyer_evidence_to_mock_settlement(self):
        from email.message import EmailMessage
        from ap_agent.workspace_payments import monitor
        k=self.intake("discrepancy")
        from commercial_fixtures import supply
        supply(self.store,1)
        v=investigate(self.store,k,self.model)
        response=self.post(k,"decision",investigation=v,reason="Checked amendment A and receipt B",
                           decision="accept",resolution_F2="evidence",resolution_F4="evidence")
        self.assertIn(b"Authorize mock payment",response.data)
        decision=json.loads(self.sql("SELECT evidence_json FROM exception_decisions").fetchone()[0])
        self.assertIn("Price approval",decision["F2"])
        self.assertIn("Order and receipt",decision["F4"])
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],0)
        authorize(self.store,k,snapshot(self.store.invoice(1)))
        for _ in range(4): monitor(self.store)
        self.assertEqual(self.store.invoice(1)["state"],"paid")
