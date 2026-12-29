import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from ap_agent import commercial, evidence_registration as evidence
from ap_agent.database import Database, WorkflowError
from ap_agent.investigation import assess, investigate
from ap_agent.web import create_app
from commercial_fixtures import reply
from evaluation.day5.run import BANK, SUPPLIER, intake, pdf, HERE


def investigator():
    agent=Mock()
    agent.name="synthetic investigation"
    agent.propose.side_effect=lambda c,h:{"analysis":[dict(finding=i["id"],route=i["routes"][0]) for i in c["issues"]]}
    return agent


class EvidenceWorkflow(unittest.TestCase):
    def scenario(self,ident):
        directory=Path(self.enterContext(tempfile.TemporaryDirectory()))
        db=Database(directory/"case.sqlite")
        self.addCleanup(db.close)
        db.verify_account(db.add_supplier(SUPPLIER,"fixture"),SUPPLIER,BANK,"fixture")
        repo=directory/"documents";repo.mkdir()
        row=next(line.split("|",7) for line in (HERE/"scenarios.psv").read_text(encoding="utf-8-sig").splitlines() if line.startswith(ident+"|"))
        _,_,_,kind,_,role,body,attachments=row
        k,_=intake(db,repo,ident,kind)
        agent=investigator()
        v=investigate(db,k,agent)
        files=[(f"record-{j}.pdf",pdf([doc.replace("#",ident).replace(" Q"," CRYO-7")])) for j,doc in enumerate(attachments.split("||"),1)]
        reply(db,v,files,body,role)
        v=investigate(db,k,agent)
        case=assess(db.connection,k)
        p=evidence.proposals(db.connection,case,directory)
        self.assertFalse(p["ready"])
        with self.assertRaises(WorkflowError):
            commercial.required_basis(db.connection,case)
        packet=p["worksheet"]
        packet.update(disposition="reconciled",reference="Independent synthetic purchasing review "+ident)
        for j,(name,blob) in enumerate(files):
            digest=hashlib.sha256(blob).hexdigest()
            if ident=="T5" and j==1:
                packet["documents"][digest]=dict(disposition="irrelevant",reason="Vendor catalogue leaflet, separate from the signed purchasing decision.")
                continue
            kind=("Purchase amendment","Goods receipt")[j] if ident=="D5" else "Price approval"
            label={"C6":["D17"],"D5":["POA-41","GR-88"],"T5":["BUY-19"]}[ident][j]
            terms=dict(Document=label,Kind=kind,Supplier=SUPPLIER,Invoice=ident,PO="PO-"+ident,SKU="CRYO-7",Currency="EUR",
                       Issued="2026-10-20",Effective="2026-10-20",Expires="Invoice only",Condition="None",Approval="-",
                       **{"Unit price":"15.00" if ident=="D5" else "18.75","Quantity cap":"8","Net cap":"120.00" if ident=="D5" else "150.00"})
            mid=db.connection.execute("SELECT id FROM purchasing_mandates WHERE kind=?",(kind,)).fetchone()[0]
            packet["documents"][digest]=dict(disposition="verified",mandate_id=mid,terms=terms)
        confirmation=directory/(p["identity"]+".json")
        confirmation.write_text(json.dumps(packet))
        app=create_app(directory/"case.sqlite",archive=None)
        app.config["PURCHASING_CONFIRMATIONS"]=directory
        client=app.test_client()
        self.assertIn(b"Confirm and register evidence",client.get(f"/invoice/{k}").data)
        with client.session_transaction() as session:csrf=session["csrf"]
        p=evidence.proposals(db.connection,case,directory)
        def post(action,**fields):
            return client.post(f"/invoice/{k}/{action}",data=dict(csrf=csrf,**fields),follow_redirects=True)
        post("register-evidence",token="stale",confirm="yes")
        self.assertEqual(db.connection.execute("select count(*) from purchasing_evidence_register").fetchone()[0],0)
        res=post("register-evidence",token=p["token"],confirm="yes")
        self.assertIn(b"Evidence registered",res.data)
        self.assertIn(b'selected value="hold"',res.data)
        self.assertIn(b"supported by ",res.data)
        self.assertNotIn(b"Confirm and register evidence",res.data)
        self.assertFalse(db.connection.execute("select 1 from exception_decisions").fetchone())
        basis=commercial.required_basis(db.connection,case)
        original=confirmation.read_bytes()
        confirmation.write_text("{}")
        with self.assertRaisesRegex(WorkflowError,"withdrawn"):
            commercial.required_basis(db.connection,case)
        confirmation.write_bytes(original)
        new=db.connection.execute("select max(id) from investigations").fetchone()[0]
        fields={"basis_"+key:value for key,value in basis.items()}
        res=post("decision",investigation=new,decision="accept",reason="Verified purchasing documents",**fields)
        self.assertIn(b"Human-approved",res.data)
        self.assertNotIn(b"awaiting human decision",res.data)
        self.assertIn(b"/attachment/1#page=1",res.data)
        inbox=client.get(f"/invoice/{k}?view=inbox").data
        self.assertIn(b"?view=review#instruction",inbox)
        self.assertNotIn(b"Authorize mock payment",inbox)
        self.assertIn(b"Authorize mock payment",client.get(f"/invoice/{k}?view=review").data)
        self.assertEqual(db.connection.execute("select state from invoices").fetchone()[0],"review")
        self.assertFalse(db.connection.execute("select 1 from approvals").fetchone())
        self.assertFalse(db.connection.execute("select 1 from payments").fetchone())

    def test_emergency_premium(self):
        self.scenario("C6")

    def test_order_and_receipt(self):
        self.scenario("D5")

    def test_unrelated_leaflet(self):
        self.scenario("T5")
