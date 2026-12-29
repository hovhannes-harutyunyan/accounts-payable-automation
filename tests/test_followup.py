import base64
import json
import unittest
from email.message import EmailMessage
from unittest.mock import Mock

import test_mail
from ap_agent import bank_changes as bank, correspondence as mail
from ap_agent.database import WorkflowError
from ap_agent.investigation import decide, investigate
from ap_agent.web import create_app
from ap_agent.workspace_payments import validate


class FollowupTests(unittest.TestCase):
    send = test_mail.MailTests.send
    poll = test_mail.MailTests.poll

    def setUp(self):
        test_mail.MailTests.setUp(self)
        self.sql("INSERT INTO test_contacts(supplier_id,role,address) VALUES(1,'supplier','ap@example.invalid'),(1,'buyer','ap@example.invalid')")
        self.app=create_app(self.private/"gmail-demo.sqlite",archive=None)
        self.app.testing=True
        self.web=self.app.test_client()
        self.web.get("/")
        with self.web.session_transaction() as session:
            self.csrf=session["csrf"]
        self.out=Mock(return_value={"id":"out","threadId":"thread"})
        self.app.config["SEND_FACTORY"]=lambda:self.out

    def intake(self,file):
        self.send(file,file+".pdf")
        self.poll()
        return self.sql("SELECT max(id) FROM invoice_intakes").fetchone()[0]

    def post(self,key,action,**fields):
        return self.web.post(f"/invoice/{key}/{action}",data=dict(csrf=self.csrf,**fields),follow_redirects=True)

    def setup_request(self,key,mode):
        v=self.sql("SELECT max(id) FROM investigations WHERE intake_id=?",(key,)).fetchone()[0]
        def draft(case,roles):
            if "buyer" in roles:
                return {"role":"buyer","body":"Confirm 3.50 versus 3.20 and six delivered versus four ordered."}
            return {"role":"supplier","body":"Please confirm the requested bank change."}
        self.app.config["DRAFT_WRITER"]=draft
        response=self.post(key,"draft",investigation=v,mode=mode,role="supplier",body="Please clarify.")
        self.assertIn(b"Send via Gmail",response.data)
        self.out.assert_not_called()
        q=self.sql("SELECT max(id) FROM clarifications").fetchone()[0]
        self.post(key,"send",request_id=q,body="Reviewed text")
        self.out.assert_not_called()
        self.post(key,"send",request_id=q,body="Reviewed text",authorize_send="yes")
        self.post(key,"send",request_id=q,body="Edited repeat",authorize_send="yes")
        self.out.assert_called_once()
        self.assertEqual(self.out.call_args.args[0]["To"],"ap@example.invalid")
        return self.sql("SELECT * FROM clarifications WHERE id=?",(q,)).fetchone()

    def receive(self,req):
        parent="<provider-assigned@example.invalid>"
        self.assertNotEqual(parent,req["rfc_id"])
        msg=EmailMessage()
        msg["From"]="ap@example.invalid"
        msg["In-Reply-To"]=parent
        msg.set_content("The buyer confirmed the line differences.")
        msg.add_attachment((self.root/"orders/PO-2407.pdf").read_bytes(),maintype="application",subtype="pdf",filename="order.pdf")
        def metadata(mid,**headers):
            return {"id":mid,"payload":{"headers":[{"name":k,"value":v} for k,v in headers.items()]}}
        mailbox=Mock()
        mailbox.users.threads.return_value.get.return_value.execute.return_value={"messages":[
            metadata("out",**{"Message-ID":parent}),
            metadata("wrong-sender",From="unknown@example.invalid",**{"In-Reply-To":parent}),
            metadata("wrong-parent",From="ap@example.invalid",**{"In-Reply-To":"<other>"}),
            metadata("reply",From=msg["From"],**{"In-Reply-To":parent})]}
        api=mailbox.users.messages.return_value
        api.get.return_value.execute.return_value={"raw":base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        def analyze(case,sources):
            source=next(s for s in sources if "order.pdf" in s)
            self.assertIn("PO-2407",sources[source])
            return {i["id"]:{"assessment":"resolved","source":source,"quote":"PO-2407",
                              "proposal":"Review the buyer attestation and attachment."} for i in case["issues"]}
        for _ in range(2):mail.poll_replies(self.store,mailbox,analyze,self.model)
        api.get.assert_called_once_with(userId="me",id="reply",format="raw",fields="raw")
        self.assertEqual(self.sql("SELECT count(*) FROM clarification_replies").fetchone()[0],1)
        self.assertEqual(self.sql("SELECT provider_rfc_id FROM clarification_reply_parents").fetchone()[0],parent)
        return self.sql("SELECT * FROM investigations ORDER BY id DESC LIMIT 1").fetchone()

    def test_unsubstantiated_commercial_reply_stays_held(self):
        k=self.intake("discrepancy")
        req=self.setup_request(k,"agent")
        inv=self.receive(req)
        case=json.loads(inv["case_json"])
        self.assertEqual(len(case["reply_evidence"][0]["assessment"]),4)
        self.assertEqual(self.sql("SELECT count(*) FROM invoices").fetchone()[0],0)
        self.assertNotIn(b"NL-102",self.web.get("/?view=review").data)
        self.assertIn(b"Reply #1",self.web.get(f"/invoice/{k}").data)
        bases={"basis_"+i["id"]:"Reply #1 and independent receiving memo" for i in case["issues"]}
        self.post(k,"decision",investigation=inv["id"],decision="accept",reason="Buyer provided a current variance approval",**bases)
        self.assertNotIn(b"NL-102",self.web.get("/?view=review").data)
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],0)

    def test_assisted_bank_change_requires_independent_check(self):
        k=self.intake("bank-change")
        req=self.setup_request(k,"agent")
        inv=self.receive(req)
        result=json.loads(inv["case_json"])["reply_evidence"][0]["assessment"]
        self.assertTrue(all(x["assessment"]=="further information required" for x in result.values()))
        with self.assertRaises(WorkflowError):
            decide(self.store,inv["id"],"accept","AP","Email said yes",{})
        self.bank_journey(k)

    def bank_journey(self,k):
        data=json.loads(self.sql("SELECT extracted_json FROM invoice_intakes WHERE id=?",(k,)).fetchone()[0])
        change=bank.propose(self.store,k,data["beneficiary"],data["iban"])
        with self.assertRaises(WorkflowError):bank.activate(self.store,k,change,True)
        with self.assertRaises(WorkflowError):bank.verify(self.store,k,change,"Email","reply","supplier confirmed",True)
        bank.verify(self.store,k,change,bank.METHODS[0],"Trusted directory contact #7","AP called back and confirmed the exact instruction",True)
        self.assertEqual(self.sql("SELECT count(*) FROM bank_accounts").fetchone()[0],1)
        with self.assertRaises(WorkflowError):bank.activate(self.store,k,change,False)
        bank.activate(self.store,k,change,True)
        inv=investigate(self.store,k,self.model)
        invoice=decide(self.store,inv,"accept","demo AP","Revalidated against independently activated master",{})
        validate(self.store,k,self.store.invoice(invoice))
        self.assertEqual(self.sql("SELECT count(*) FROM approvals").fetchone()[0],0)
        for event in ("bank.change_proposed","bank.independently_verified","bank.activation_authorized"):
            self.assertEqual(self.sql("SELECT count(*) FROM business_events WHERE event_type=?",(event,)).fetchone()[0],1)

    def test_bank_review_prefill_and_separate_confirmations(self):
        k=self.intake("bank-change")
        v=self.sql("SELECT max(id) FROM investigations").fetchone()[0]
        data=json.loads(self.sql("SELECT extracted_json FROM invoice_intakes").fetchone()[0])
        page=self.web.get(f"/invoice/{k}").get_data(as_text=True)
        for name in ("beneficiary","iban"):
            self.assertIn(f'name="{name}" value="{data[name]}"',page)
        for _ in range(2):
            page=self.post(k,"draft",investigation=v,mode="agent",role="supplier").data
        self.assertIn(b"differs from our records",page)
        self.assertIn(b"Earlier drafts (1)",page)
        self.assertEqual(page.count(b"Send via Gmail"),1)
        self.assertNotIn(b"PO PO-",page)
        self.out.assert_not_called()
        self.post(k,"propose-account",beneficiary=data["beneficiary"],iban=data["iban"])
        self.post(k,"propose-account",beneficiary=data["beneficiary"],iban=data["iban"])
        change=self.sql("SELECT * FROM bank_changes").fetchone()
        self.assertEqual(self.sql("SELECT count(*) FROM bank_changes").fetchone()[0],1)
        record={f:change[f] for f in ("intake_id","supplier_id","iban","beneficiary")}
        record.update(method=bank.METHODS[1],source="Synthetic portal record V-17",evidence="Synthetic verified account holder and IBAN.")
        self.app.config["BANK_VERIFICATIONS"]=self.private
        file=self.private/(str(change["id"])+".json")
        file.write_text(json.dumps(record|dict(iban="wrong")))
        self.assertNotIn(record["source"].encode(),self.web.get(f"/invoice/{k}").data)
        file.write_text(json.dumps(record))
        self.assertIn(record["source"].encode(),self.web.get(f"/invoice/{k}").data)
        fields=dict(change=change["id"],method=record["method"],source=record["source"],evidence=record["evidence"])
        self.post(k,"verify-account",**fields)
        self.post(k,"activate-account",change=change["id"],confirm_change="yes")
        self.assertIsNone(self.sql("SELECT verified_at FROM bank_changes").fetchone()[0])
        self.post(k,"verify-account",checked="yes",**fields)
        self.post(k,"activate-account",change=change["id"])
        self.assertIsNone(self.sql("SELECT activated_at FROM bank_changes").fetchone()[0])
        self.post(k,"activate-account",change=change["id"],confirm_change="yes")
        self.assertIsNone(self.sql("SELECT invoice_id FROM invoice_intakes").fetchone()[0])
        self.post(k,"investigate")
        latest=self.sql("SELECT max(id) FROM investigations").fetchone()[0]
        self.post(k,"decision",investigation=latest,decision="accept",reason="Reviewed synthetic independent verification")
        self.assertEqual(self.store.invoice(1)["state"],"review")
        self.assertEqual(self.store.invoice(1)["destination"],data["iban"])
        for table in ("payments","approvals"):
            self.assertEqual(self.sql("SELECT count(*) FROM "+table).fetchone()[0],0)
        self.out.assert_not_called()

    def test_manual_message_and_manual_master_change(self):
        k=self.intake("bank-change")
        self.setup_request(k,"manual")
        self.bank_journey(k)

    def test_replacement_invalidates_without_redirecting_old_approval(self):
        self.intake("valid")
        self.store.review_invoice(1,1,"ready","demo")
        self.store.approve_invoice(1,1,"demo")
        before=tuple(self.sql("SELECT * FROM approvals").fetchone())
        k=self.intake("bank-change")
        change=bank.propose(self.store,k,"Nordlicht Musterbedarf GmbH","DE64370400440000000072",1)
        bank.verify(self.store,k,change,bank.METHODS[1],"Portal check DEMO-117","Confirmed exact beneficiary and account",True)
        bank.activate(self.store,k,change,True)
        self.assertEqual(before,tuple(self.sql("SELECT * FROM approvals").fetchone()))
        i=self.store.invoice(1)
        self.assertEqual((i["revision"],i["state"],i["account_id"]),(2,"review",None))
        with self.assertRaises(WorkflowError):self.store.prepare_payment(1,"demo")

    def test_unknown_delivery_is_never_resent(self):
        k=self.intake("discrepancy")
        q=mail.new_draft(self.store,k,1,"manual","buyer","request")
        self.out.side_effect=TimeoutError
        with self.assertRaises(WorkflowError):mail.send_request(self.store,k,q,"request",True,lambda:self.out)
        with self.assertRaises(WorkflowError):mail.send_request(self.store,k,q,"request",True,lambda:self.out)
        self.out.assert_called_once()
        self.assertEqual(self.sql("SELECT state FROM clarifications").fetchone()[0],"sending")

    def test_prepared_attempt_cannot_execute_after_replacement(self):
        from ap_agent.workspace_payments import authorize, snapshot, monitor
        self.intake("valid")
        payment=authorize(self.store,1,snapshot(self.store.invoice(1)))
        k=self.intake("bank-change")
        change=bank.propose(self.store,k,"Nordlicht Musterbedarf GmbH","DE64370400440000000072",1)
        bank.verify(self.store,k,change,bank.METHODS[0],"Demo directory","Independent callback completed",True)
        bank.activate(self.store,k,change,True)
        monitor(self.store)
        self.assertEqual(self.store.sandbox_instruction(payment)["state"],"failed")
        self.assertEqual(self.sql("SELECT count(*) FROM sandbox_transfers").fetchone()[0],0)

    def test_inflight_attempt_defers_retirement(self):
        from ap_agent.workspace_payments import authorize, snapshot, tick
        self.intake("valid")
        payment=authorize(self.store,1,snapshot(self.store.invoice(1)))
        tick(self.store,payment)
        k=self.intake("bank-change")
        change=bank.propose(self.store,k,"Nordlicht Musterbedarf GmbH","DE64370400440000000072",1)
        bank.verify(self.store,k,change,bank.METHODS[0],"Demo directory","Independent callback completed",True)
        with self.assertRaises(WorkflowError):bank.activate(self.store,k,change,True)
        self.assertIsNone(self.sql("SELECT activated_at FROM bank_changes").fetchone()[0])
