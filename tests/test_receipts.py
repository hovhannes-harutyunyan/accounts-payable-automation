import io
import json
import unittest
from unittest.mock import Mock, patch

from reportlab.pdfgen.canvas import Canvas

import test_supplier_onboarding
from ap_agent import receipts, onboarding
from ap_agent.database import WorkflowError
from ap_agent.investigation import assess,decide


def sample():
    facts=dict(receipt="GR-261125-018",po="PO-261123-018",invoice="MFB-2026-118",supplier="",
               date="25 November 2026",accepted=True,items=[])
    pdf=io.BytesIO()
    canvas=Canvas(pdf,invariant=True)
    rows=["Synthetic goods receipt",facts["receipt"],facts["po"],facts["date"],facts["invoice"]]
    for sku,qty in [("MFB-PAP-A4","12"),("MFB-ENV-C5","6")]:
        rows.append(f"{sku} received {qty}")
        facts["items"].append(dict(sku=sku,quantity=qty,page=1,quote=rows[-1]))
    for i,line in enumerate(rows):
        canvas.drawString(60,750-i*25,line)
    canvas.save()
    return pdf.getvalue(),facts


class ReceiptReview(unittest.TestCase):
    post=test_supplier_onboarding.OnboardingReplay.post

    def setUp(self):
        test_supplier_onboarding.OnboardingReplay.setUp(self)
        self.supplier=onboarding.approve(self.store,self.k,self.token,"synthetic reviewer",True)
        self.buyer="buyer@example.invalid"
        self.db.execute("insert into receipt_authorities values(?,?,?,?,1)",
                        (self.k,self.supplier,assess(self.db,self.k)["po_id"],self.buyer))
        self.blob,self.facts=sample()
        self.web.application.config.update(RECEIPT_EXTRACTOR=lambda pages:self.facts,
                                           BUYER_IDENTITY=lambda:self.buyer)

    def submit(self):
        return self.post("submit-receipt",pdf=(io.BytesIO(self.blob),"receipt.pdf"))

    def test_registration_requires_separate_buyer_and_ap_actions(self):
        before=self.web.get(f"/invoice/{self.k}").data
        self.assertIn(b"Review goods receipt",before)
        self.assertIn(b"Historical intake findings",before)
        self.assertIn(b"Confirm as buyer",self.submit().data)
        token=receipts.latest(self.db,self.k)["token"]
        self.post("register-receipt",token=token,confirm="yes")
        self.web.application.config["BUYER_IDENTITY"]=lambda:"supplier@example.invalid"
        self.post("confirm-receipt",token=token,confirm="yes")
        self.assertFalse(self.db.execute("select 1 from receipt_confirmations").fetchone())
        self.web.application.config["BUYER_IDENTITY"]=lambda:self.buyer
        self.post("confirm-receipt",token=token,confirm="yes")
        self.post("register-receipt",token=token)
        self.post("register-receipt",token="stale",confirm="yes")
        self.assertFalse(self.db.execute("select 1 from registered_receipts").fetchone())
        with patch.object(onboarding,"record_checks",side_effect=WorkflowError("rollback")):
            self.post("register-receipt",token=token,confirm="yes")
        self.assertFalse(self.db.execute("select 1 from registered_receipts").fetchone())
        result=self.post("register-receipt",token=token,confirm="yes")
        self.assertIn(b"Verified and registered",result.data)
        self.assertNotIn(b"Delivery confirmation required",result.data.split(b"Historical intake findings")[0])
        self.post("register-receipt",token=token,confirm="yes")
        self.assertEqual(self.db.execute("select count(*) from registered_receipts").fetchone()[0],1)
        self.assertEqual([i["code"] for i in assess(self.db,self.k)["issues"]],["changed_bank_account"])
        last=self.db.execute("select max(id) from investigations").fetchone()[0]
        with self.assertRaises(WorkflowError):decide(self.store,last,"accept","AP","Received",{})
        for t in ("bank_accounts","approvals","payments","invoices"):
            self.assertFalse(self.db.execute("select 1 from "+t).fetchone())
        self.assertEqual(self.db.execute("select count(*) from audit_logs where action='receipt.registered'").fetchone()[0],1)
        self.db.execute("update receipt_authorities set active=0")
        self.assertIn("delivery_confirmation_required",[i["code"] for i in assess(self.db,self.k)["issues"]])

    def test_untrusted_or_incomplete_evidence(self):
        for change in [dict(po="PO-other"),dict(invoice="other"),dict(accepted=False),
                       dict(date="26 November 2026"),dict(items=self.facts["items"][:1]),
                       dict(items=[dict(self.facts["items"][0],quantity="1"),self.facts["items"][1]])]:
            with self.subTest(change=list(change)):
                with self.assertRaises(WorkflowError):
                    receipts.submit(self.store,self.k,self.blob,"AP",lambda pages:self.facts|change)
        self.db.execute("update receipt_authorities set active=0")
        with self.assertRaises(WorkflowError):
            receipts.submit(self.store,self.k,self.blob,"AP",Mock())
        self.assertFalse(self.db.execute("select 1 from receipt_submissions").fetchone())

    def test_receiving_repository_actual_pdf(self):
        from pathlib import Path
        from ap_agent.mail_intake import poll
        from receiving_fixtures import receipt
        source=self.repo.parent/"internal-receipt.pdf"
        source.write_bytes(receipt())
        folder=self.repo/"receipts"
        folder.mkdir(exist_ok=True)
        target=folder/"receiving-record.pdf"
        target.write_bytes(source.read_bytes())
        mailbox=Mock()
        mailbox.messages.return_value=[]
        poll(self.store,mailbox,self.repo,Mock(),Mock())
        result=self.web.get(f"/invoice/{self.k}").data
        self.assertIn(b"receipts/receiving-record.pdf",result)
        self.assertIn(b"Confirm as buyer (simulation)",result)
        pending=receipts.latest(self.db,self.k)
        self.assertIsNone(pending["buyer"])
        facts=json.loads(pending["facts"])
        self.assertEqual(facts["supplier"],self.raw["supplier"])
        self.assertEqual((facts["po"],facts["receipt"],facts["date"]),("PO-261123-018","GR-261125-018","25 Nov 2026"))
        self.assertEqual([(i["sku"],i["quantity"]) for i in facts["items"]],[("MFB-PAP-A4","12"),("MFB-ENV-C5","6")])
        self.assertEqual(self.web.get(f"/invoice/{self.k}/receipt/{pending['id']}").data,source.read_bytes())
        self.post("recheck-receipts")
        self.assertEqual(self.db.execute("select count(*) from receipt_submissions").fetchone()[0],1)
        token=pending["token"]
        self.post("register-receipt",token=token,confirm="yes")
        self.assertFalse(self.db.execute("SELECT 1 FROM registered_receipts").fetchone())
        self.post("confirm-receipt",token=token,confirm="yes")
        self.assertEqual(receipts.latest(self.db,self.k)["buyer"],self.buyer)
        target.write_bytes(source.read_bytes()+b"\n")
        self.post("register-receipt",token=token,confirm="yes")
        self.assertFalse(self.db.execute("SELECT 1 FROM registered_receipts").fetchone())
        target.write_bytes(source.read_bytes())
        self.post("register-receipt",token=token,confirm="yes")
        self.assertEqual([f["code"] for f in assess(self.db,self.k)["issues"]],["changed_bank_account"])
        self.assertEqual(self.db.execute("select count(*) from registered_receipts").fetchone()[0],1)
        for table in ("approvals","payments","invoices","bank_accounts"):
            self.assertFalse(self.db.execute("select 1 from "+table).fetchone())

    def test_repository_collision_and_shortage(self):
        folder=self.repo/"receipts"
        folder.mkdir(exist_ok=True)
        (folder/"one.pdf").write_bytes(self.blob)
        (folder/"two.pdf").write_bytes(self.blob+b"\n")
        self.assertIn(b"Multiple different records",self.post("recheck-receipts").data)
        self.assertIsNone(receipts.latest(self.db,self.k))
        bound,docs=receipts.current(self.db,self.k)
        pages=receipts.read_pages(self.blob)
        with self.assertRaises(WorkflowError):
            receipts.validate([pages[0]+" No shortage recorded. Shortage reported later."],self.facts,bound,docs)
        with self.assertRaises(WorkflowError):
            receipts.validate(pages,self.facts|dict(supplier="Wrong Ltd"),bound,docs)
