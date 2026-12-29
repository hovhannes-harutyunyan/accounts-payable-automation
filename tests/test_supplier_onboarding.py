"""Portable synthetic purchasing and receipt records."""
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from ap_agent import onboarding
from ap_agent.database import Database, WorkflowError
from receiving_fixtures import documents
from ap_agent.investigation import assess,decide
from ap_agent.intake import process_bytes
from ap_agent.web import create_app


class OnboardingReplay(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo=root/"documents"
        self.pdf,self.raw=documents(self.repo)
        self.path=root/"replay.sqlite"
        self.store=Database(self.path);self.addCleanup(self.store.close)
        self.db=self.store.connection
        self.model=Mock(name="archived extraction")
        self.model.name="Recorded extraction"
        self.model.extract.return_value=self.raw
        self.k=process_bytes(self.store,self.pdf,self.model,self.repo)
        self.token=self.db.execute("select token from supplier_proposals").fetchone()[0]
        self.web=create_app(self.path,archive=None).test_client()
        self.web.get(f"/invoice/{self.k}")
        with self.web.session_transaction() as session:self.csrf=session["csrf"]

    def post(self,action,**fields):
        return self.web.post(f"/invoice/{self.k}/{action}",data=dict(csrf=self.csrf,**fields),follow_redirects=True)

    def test_original_pdfs_without_master(self):
        case=assess(self.db,self.k)
        self.assertEqual({i["code"] for i in case["issues"]},{"unmatched_supplier","delivery_confirmation_required"})
        self.assertEqual(case["amount_minor"],10710)
        view=self.web.get(f"/invoice/{self.k}").data
        self.assertIn(b"Approve supplier-record creation",view)
        for kind,ref in (("order","PO-261123-018"),("contract","CT-MFB-2026-01")):
            self.assertEqual(case["source_documents"][kind]["fields"]["Number"],ref)
            self.assertTrue(self.web.get(f"/invoice/{self.k}/document/{kind}").data.startswith(b"%PDF-"))
        self.post("approve-supplier",token=self.token)
        self.post("hold-supplier",token=self.token,reason="Awaiting identity review")
        self.assertFalse(self.db.execute("select 1 from suppliers").fetchone())
        result=self.post("approve-supplier",token=self.token,confirm_supplier="yes")
        self.assertIn(b"Supplier record created",result.data)
        self.assertIn(b"Save unverified proposal",result.data)
        self.post("approve-supplier",token=self.token,confirm_supplier="yes")
        self.assertEqual(self.db.execute("select count(*) from suppliers").fetchone()[0],1)
        now=assess(self.db,self.k)
        self.assertEqual({i["code"] for i in now["issues"]},{"delivery_confirmation_required","changed_bank_account"})
        inv=self.db.execute("select max(id) from investigations").fetchone()[0]
        with self.assertRaises(WorkflowError):decide(self.store,inv,"accept","demo","Onboarded",{})
        for table in ("bank_accounts","invoices","approvals","payments","resolution_memory"):
            self.assertFalse(self.db.execute("select 1 from "+table).fetchone())
        self.assertEqual(process_bytes(self.store,self.pdf,self.model,self.repo),self.k)

    def test_stale_missing_and_conflicting_evidence(self):
        doc=next((self.repo/"contracts").glob("*MFB*"))
        blob=doc.read_bytes()
        doc.unlink()
        self.assertEqual(self.web.get(f"/invoice/{self.k}/document/contract").data,blob)
        self.post("approve-supplier",token=self.token,confirm_supplier="yes")
        self.assertFalse(self.db.execute("select 1 from suppliers").fetchone())
        view=self.post("refresh-onboarding")
        self.assertNotIn(b"Approve supplier-record creation",view.data)
        doc.write_bytes(blob)
        (doc.parent/"competing.pdf").write_bytes(blob)
        view=self.post("refresh-onboarding")
        self.assertNotIn(b"Approve supplier-record creation",view.data)
        self.assertIn(b"ambiguous_contract_document",view.data)
        self.assertFalse(self.db.execute("select 1 from suppliers").fetchone())
        self.assertEqual(self.db.execute("select count(*) from invoice_intakes").fetchone()[0],1)
