"""Local AP workspace. The offline launcher only uses simulated payment jobs."""
import hashlib
import json
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from time import sleep

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for, Response
from waitress import create_server

from .database import Database, WorkflowError
from .extraction import ExtractionError, OpenAIExtractor
from .gmail import connect
from .investigation import AIInvestigator, COMMERCIAL, decide, investigate
from .mail_intake import poll
from .sandbox import DATABASE as FEASIBILITY
from .workspace_payments import REVIEWER, authorize, monitor, monitor_sandbox, snapshot, NL101_INSTRUCTION
from . import receipts, onboarding, bank_changes, correspondence, register, evidence_registration
from . import business_review as business
from .intake import gmail_correction, process_bytes
from .airwallex import Airwallex, ProviderError

PORT = 8740
VIEWS = {"inbox":"Invoice inbox", "exceptions":"Exceptions", "review":"Payment review", "payments":"Payments", "activity":"Activity"}
ROWS = """SELECT t.id,t.number,t.supplier_id intake_supplier,t.received_at,json_extract(t.extracted_json,'$.supplier') supplier,
 json_extract(t.extracted_json,'$.total') total,json_extract(t.extracted_json,'$.currency') currency,
 json_extract(t.extracted_json,'$.due_date') due,t.findings_json,
 (SELECT replacement FROM invoice_corrections WHERE original=t.id) superseded,
 (SELECT original FROM invoice_corrections WHERE replacement=t.id) previous,
 EXISTS(SELECT 1 FROM sandbox_workspace_jobs sj WHERE sj.payment_id=p.id) sandbox_job,t.invoice_id,i.state,i.account_id,p.id payment_id,p.state payment_state,s.status,s.funding_status,s.transfer_id,
 (SELECT c.state FROM clarifications c JOIN investigations v ON v.id=c.investigation_id
 WHERE v.intake_id=t.id ORDER BY c.id DESC LIMIT 1) communication,
 (SELECT count(*) FROM clarification_replies e JOIN clarifications c ON c.id=e.request_id
 JOIN investigations v ON v.id=c.investigation_id WHERE v.intake_id=t.id) replies,
 j.blocked_reason,j.reconciled_at, (SELECT count(*) FROM investigations WHERE intake_id=t.id) reports,
 (SELECT d.decision FROM investigations v LEFT JOIN exception_decisions d ON d.investigation_id=v.id
 WHERE v.intake_id=t.id ORDER BY v.id DESC LIMIT 1) decision
 FROM invoice_intakes t LEFT JOIN invoices i ON i.id=t.invoice_id LEFT JOIN payments p ON p.invoice_id=i.id
 LEFT JOIN sandbox_transfers s ON s.payment_id=p.id LEFT JOIN demo_payment_jobs j ON j.payment_id=p.id"""


def hold_summary(issues,proposal):
    groups={}
    for issue in issues:
        code=issue["code"]
        if code in {"unmatched_supplier","ambiguous_supplier"}:
            title,action="Supplier onboarding","Review the purchasing evidence and confirm the supplier identity."
        elif code in correspondence.BANK or code=="unverified_destination":
            title,action="Bank verification","Verify the exact destination independently before authorizing master activation."
        elif code=="delivery_confirmation_required":
            title,action="Delivery evidence","Obtain an independent receiving record for this PO, its items and quantities."
        elif code in COMMERCIAL:
            title,action="Commercial discrepancy","Review the differences and obtain purchasing evidence for each business issue."
        else:
            title,action="Document validation","Inspect the source fields and resolve missing or conflicting evidence."
        details=groups.setdefault((title,action),[])
        finding=code.replace("_"," ")+" ("+", ".join(issue["fields"])+")"
        if finding not in details: details.append(finding)
    if proposal and proposal["errors"]:
        groups[("Document validation","Resolve the purchasing evidence and refresh the proposal.")]=proposal["errors"]
    rows=[]
    for (title,action),details in groups.items():
        evidence="; ".join(dict.fromkeys(details))
        if title=="Supplier onboarding" and proposal:
            evidence=f"{proposal['name']} has no approved master association for this intake."
        elif title=="Bank verification" and any(i["code"]=="unverified_destination" for i in issues):
            evidence="The invoice supplies a destination. No independently activated supplier account has been matched."
        elif title=="Delivery evidence":
            evidence="Purchasing terms require delivery verification. A supplier-stated receipt reference does not confirm receipt."
        rows.append((title,evidence,action))
    return rows


def display(row):
    if row["blocked_reason"]: return "Blocked", "Review controls", "red"
    if row["reconciled_at"]: return "Reconciled", "View receipt", "green"
    if row["state"] == "failed": return "Failed", "Review failure", "red"
    if row["payment_state"] == "uncertain": return "Uncertain", "Reconcile attempt", "amber"
    if row["payment_id"]:
        if row["payment_state"]=="prepared" and not row["status"]:
            return "Authorized", "View payment attempt", "blue"
        return {"PAID":"Provider reported paid","PROCESSING":"Processing","SCHEDULED":"Scheduled"}.get(row["status"],row["status"] or "Initiated"), "Track payment", "blue"
    if not row["invoice_id"]:
        if row["superseded"]: return "Superseded", "View corrected invoice", "blue"
        if row["decision"]=="reject": return "On hold", "Review rejected resolution", "amber"
        if row["decision"]=="clarify": return "On hold", "Review clarification", "amber"
        if any(f["code"]=="unmatched_supplier" for f in json.loads(row["findings_json"])):
            return "On hold", "Review supplier onboarding" if not row["account_id"] and not row["intake_supplier"] else "Review verification requirements", "amber"
        if row["replies"]: return "On hold", "Assess reply evidence", "amber"
        bank=any(i["code"] in correspondence.BANK for i in json.loads(row["findings_json"]))
        return "On hold", "Resolve bank discrepancy" if bank else "Resolve commercial exception" if row["reports"] else "Investigate", "amber"
    if row["state"] in {"review","ready"}:
        if not row["account_id"]: return "Master review", "Review bank change", "amber"
        return "Payment review", "Review instruction", "green"
    return row["state"].capitalize(), "View invoice", "blue"


def create_app(path, archive=FEASIBILITY, *, nl101_sandbox=False):
    root = Path(path).resolve().parent
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secrets.token_hex(32), TRUSTED_HOSTS=["127.0.0.1","localhost"],
                      MAX_CONTENT_LENGTH=5_100_000, SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True)
    app.config["PURCHASING_CONFIRMATIONS"] = root/"purchasing-confirmations"
    app.config.update(RECEIPT_EXTRACTOR=receipts.extract,BUYER_IDENTITY=receipts.buyer_identity)
    app.config["BANK_VERIFICATIONS"] = root/"bank-verifications"
    app.config["INTAKE_STATUS"] = "Synthetic replay"
    app.config["SEND_FACTORY"] = correspondence.gmail_sender
    app.config["DRAFT_WRITER"] = correspondence.agent_draft
    app.jinja_env.filters["words"] = lambda value: str(value or "").replace("_"," ").replace("."," · ")
    app.jinja_env.filters["money"] = lambda minor: f"{minor//100:,}.{minor%100:02d}"
    app.config.update(EXTRACTOR_FACTORY=OpenAIExtractor, STATUS_CLIENT=Airwallex)
    app.jinja_env.filters.update(berlin=register.berlin_time,local=business.local_time,urgency=business.urgency,event_name=register.event_name)
    app.jinja_env.globals.update(cash=business.money)
    app.jinja_env.filters["unpack"] = json.loads
    app.jinja_env.globals.update(views=VIEWS, reviewer=REVIEWER)

    @app.before_request
    def prepare():
        if request.endpoint == "static": return
        if "csrf" not in session: session["csrf"] = secrets.token_hex(32)
        if request.method == "POST" and not secrets.compare_digest(session["csrf"],request.form.get("csrf","")):
            abort(403)
        g.store = Database(path)
        g.db = g.store.connection

    @app.teardown_request
    def close(_error):
        if "store" in g: g.store.close()

    @app.after_request
    def private(response):
        response.headers.update({"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff",
            "Referrer-Policy":"no-referrer", "Content-Security-Policy":"default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'"})
        return response

    def sandbox_route(row):
        return nl101_sandbox and row["id"]==1 and row["number"]=="NL-101"

    def record(key):
        row = g.db.execute(ROWS+" WHERE t.id=?", (key,)).fetchone()
        if row is None: abort(404)
        return dict(row, presentation=display(row))

    @app.get("/")
    def workspace():
        view = request.args.get("view","inbox")
        if view not in VIEWS: abort(404)
        rows = [dict(r,presentation=display(r)) for r in g.db.execute(ROWS+" ORDER BY t.id DESC")]
        counts = {"inbox":len(rows),"exceptions":sum(not r["invoice_id"] and not r["superseded"] for r in rows),
                  "review":sum(r["presentation"][0]=="Payment review" for r in rows),
                  "payments":sum(bool(r["payment_id"]) for r in rows)}
        if view=="exceptions": rows=[r for r in rows if not r["invoice_id"] and not r["superseded"]]
        if view=="review": rows=[r for r in rows if r["presentation"][0]=="Payment review"]
        if view=="payments": rows=[r for r in rows if r["payment_id"]]
        query=request.args.get("q","").strip()
        if query: rows=[r for r in rows if query.casefold() in (str(r["number"])+" "+str(r["supplier"])).casefold()]
        activity = list(register.journal(g.db)) if view=="activity" else []
        events=sorted({r["action"] for r in activity})
        actors=sorted({r["actor"] for r in activity})
        for param,column in (("event","action"),("actor","actor"),("invoice","number")):
            if request.args.get(param):
                activity=[r for r in activity if str(r[column] or "").casefold()==request.args[param].strip().casefold()]
        transfers = register.payments(g.db,"mock") if view=="payments" else []
        if view=="payments" and archive and Path(archive).is_file():
            with closing(sqlite3.connect(Path(archive).as_uri()+"?mode=ro",uri=True)) as old:
                old.row_factory=sqlite3.Row
                transfers.extend(register.payments(old,"sandbox"))
        transfers=[p for p in transfers if query.casefold() in (p["number"]+" "+p["supplier"]).casefold()]
        transfers.sort(key=lambda p:(p["observed"] or p["approved_at"],p["provider"],p["id"]),reverse=True)
        return render_template("inbox.html",view=view,rows=rows,counts=counts,activity=activity[:200],events=events,
                               actors=actors,transfers=transfers,query=query,intake_status=app.config["INTAKE_STATUS"])

    @app.route("/payment/<provider>/<int:key>",methods=["GET","POST"])
    def payment(provider,key):
        if provider not in {"mock","sandbox","workspace-sandbox"}: abort(404)
        file=archive if provider=="sandbox" else path
        if not file or not Path(file).is_file(): abort(404)
        with closing(sqlite3.connect(Path(file).resolve().as_uri()+"?mode=ro",uri=True)) as conn:
            conn.row_factory=sqlite3.Row
            p=next((p for p in register.payments(conn,"sandbox" if provider=="sandbox" else "mock") if p["provider"]==provider and p["id"]==key),None)
            if not p: abort(404)
            logs=conn.execute("SELECT * FROM audit_logs WHERE entity='payment' AND entity_id=? ORDER BY id DESC",(key,)).fetchall()
        if request.method=="POST":
            if provider=="mock": abort(405)
            try:
                client=app.config["STATUS_CLIENT"]()
                client.login()
                with closing(Database(file)) as store: client.reconcile(store,key)
                flash("Provider lookup completed.")
            except (WorkflowError,ProviderError):
                flash("Provider lookup could not be reconciled. The last recorded observation is shown.","error")
            return redirect(url_for("payment",provider=provider,key=key),303)
        return render_template("payment.html",view="payments",p=p,logs=logs)

    def responses(key):
        result=g.db.execute("""SELECT r.id,r.request_id,r.analysis_json,r.sources_json,r.received_at,r.attempts,a.role,v.case_json
            FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id JOIN investigations v
            ON v.id=c.investigation_id JOIN test_contacts a ON a.id=c.contact_id WHERE v.intake_id=? ORDER BY r.id DESC""",(key,)).fetchall()

        latest=g.db.execute("SELECT case_json FROM investigations WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        current=json.loads(latest[0])["issues"] if latest else []
        return [dict(row, applicable={i["id"] for i in json.loads(row["case_json"])["issues"] if i in current}, attachments=[src.split(" p.")[0] for src in json.loads(row["sources_json"])
                              if src.startswith("Attachment ") and src.endswith(" p.1")]) for row in result]

    @app.get("/invoice/<int:key>")
    def detail(key):
        row=record(key)
        t=g.db.execute("SELECT * FROM invoice_intakes WHERE id=?", (key,)).fetchone()
        x=g.db.execute("SELECT * FROM intake_context WHERE intake_id=?", (key,)).fetchone()
        v=g.db.execute("SELECT * FROM investigations WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        case=json.loads(v["case_json"]) if v else {}
        decisions=g.db.execute("""SELECT d.* FROM exception_decisions d JOIN investigations v
            ON v.id=d.investigation_id WHERE v.intake_id=? ORDER BY d.id DESC""",(key,)).fetchall()
        invoice=g.store.invoice(t["invoice_id"]) if t["invoice_id"] else None
        contacts=g.db.execute("SELECT * FROM test_contacts WHERE supplier_id=? ORDER BY role",(t["supplier_id"],)).fetchall()
        requests=g.db.execute("""SELECT c.*,a.role FROM clarifications c JOIN test_contacts a ON a.id=c.contact_id
            JOIN investigations v ON v.id=c.investigation_id WHERE v.intake_id=? ORDER BY c.id DESC""",(key,)).fetchall()
        replies=responses(key)
        data=json.loads(t["extracted_json"])
        groups,bridge=business.business_issues(case,data)
        business.issue_evidence(groups,replies)
        if v and not invoice and case["issues"] and all(i["code"] in COMMERCIAL for i in case["issues"]):
            from .commercial import review
            groups,bridge=review(g.db,case,data)
        accepted=next((d for d in decisions if d["decision"]=="accept"),None)
        current_decision=decisions[0] if decisions and v and decisions[0]["investigation_id"]==v["id"] else None
        if invoice and accepted:
            saved=g.db.execute("SELECT requirements_json FROM commercial_review_snapshots WHERE investigation_id=?",
                               (accepted["investigation_id"],)).fetchone()
            if saved:
                groups=json.loads(saved[0])
            else:
                from .precedents import cited_documents
                basis=json.loads(accepted["evidence_json"])
                for group in groups:
                    group["documents"]=cited_documents(case,[i for i in group["issues"] if i in basis],basis)
            for group in groups:
                group["status"]="Human-approved"
        elif current_decision:
            for group in groups:
                group["status"]={"reject":"Resolution rejected · on hold","clarify":"Clarification requested · on hold"}.get(current_decision["decision"],group["status"])
        packet=evidence_registration.proposals(g.db,case,app.config["PURCHASING_CONFIRMATIONS"]) if v and replies and not invoice else None
        if packet and packet["ready"]:
            packet["registered"]=bool(g.db.execute("SELECT 1 FROM reviewed_evidence_packets WHERE intake_id=? AND token=?",
                                                   (key,packet["token"])).fetchone())
        eligible=v and bool(case["account"]) and all(f["code"] in COMMERCIAL for f in case["issues"])
        release_ready=eligible and all(group["supported"] for group in groups)
        suggestion=" ".join(f"{group['title']} ({group.get('item') or row['number']}) supported by "
                            +", ".join(d["label"] for d in group["documents"])+"."
                            for group in groups if group.get("supported") and group.get("documents"))
        default_view="review" if row["presentation"][0]=="Payment review" else "exceptions" if not invoice and not row["superseded"] else "inbox"
        candidate=gmail_correction(g.db,key) if not invoice and not row["superseded"] else None
        candidates=[candidate] if candidate else []
        correction_parent=None
        flags=json.loads(t["findings_json"])
        if not invoice and not row["previous"] and len(flags)==1 and flags[0]["code"]=="duplicate_invoice":
            ref=flags[0].get("reference","").split("/")
            if len(ref)==3 and ref[0]=="invoice_intakes" and ref[1].isdigit():
                potential=gmail_correction(g.db,int(ref[1]))
                if potential and potential["id"]==key:
                    correction_parent=int(ref[1])
        requests=[dict(c) for c in requests]
        for draft in requests:
            if draft["mode"]=="agent" and draft["state"]=="draft" and v and draft["investigation_id"]==v["id"]:
                if "minor units" in draft["body"].lower() or (draft["role"]=="buyer" and "dear supplier" in draft["body"].lower()):
                    draft["body"]=correspondence.agent_draft(dict(case,business_issues=groups),[draft["role"]])["body"]
        obsolete_drafts=[]
        if any(i["code"] in correspondence.BANK for i in flags):
            obsolete_drafts=[c for c in requests if c["state"]=="draft" and
                             (invoice or row["superseded"] or not v or c["investigation_id"]!=v["id"] or c!=requests[0])]
            requests=[c for c in requests if c not in obsolete_drafts]
        changes=g.db.execute("SELECT * FROM bank_changes WHERE intake_id=? ORDER BY id DESC",(key,)).fetchall()
        # Prefill only from the independent master-verification directory.
        changes=[dict(c) for c in changes]
        for change in changes:
            trusted=bank_changes.verification_evidence(app.config["BANK_VERIFICATIONS"],change)
            if trusted:
                change.update(trusted)
        accounts=g.db.execute("SELECT * FROM active_bank_accounts WHERE supplier_id=?",(t["supplier_id"],)).fetchall()
        logs=g.db.execute("""SELECT * FROM audit_logs WHERE (entity='intake' AND entity_id=?)
          OR (entity='invoice' AND entity_id=?) OR (entity='payment' AND entity_id=?)
          OR (entity='gmail_part' AND entity_id IN (SELECT id FROM gmail_parts WHERE intake_id=?))
          OR (entity='resolution' AND entity_id IN (SELECT id FROM resolution_memory WHERE invoice_id=?))
          ORDER BY id DESC""",(key,t["invoice_id"],row["payment_id"],key,t["invoice_id"])).fetchall()
        supplier_proposal=g.db.execute("SELECT * FROM supplier_proposals WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        needs_supplier=not invoice and not row["superseded"] and t["supplier_id"] is None and x is not None
        proposal_data=json.loads(supplier_proposal["assessment"]) if supplier_proposal else None
        current_issues=case.get("issues",flags)
        if supplier_proposal and needs_supplier:
            current_issues=[dict(code="unmatched_supplier",fields=["supplier"])]
            if proposal_data["delivery"]:
                current_issues.append(dict(code="delivery_confirmation_required",fields=["po_number"]))
            current_issues.append(dict(code="unverified_destination",fields=["iban"]))
        delivery_required=any(i["code"]=="delivery_confirmation_required" for i in current_issues)
        receipt=receipts.latest(g.db,key)
        search=g.db.execute("SELECT outcome FROM receipt_searches WHERE intake_id=?",(key,)).fetchone()
        receipt_warning=""
        if receipt and not receipt["registered_at"]:
            source=json.loads(receipt["facts"]).get("repository_path")
            if delivery_required:
                try:
                    bound,_=receipts.current(g.db,key,discovery=True)
                    receipts.check_source(g.db,key,bound,receipt["digest"],source)
                    if receipts.fingerprint(bound,receipt["digest"],json.loads(receipt["facts"]))!=receipt["token"]:
                        receipt_warning="The receiving designation changed. Recheck receiving records."
                except (WorkflowError,OSError):
                    receipt_warning="The receiving source changed or is ambiguous. Recheck receiving records."
        authority=g.db.execute("SELECT address FROM receipt_authorities WHERE intake_id=? AND active=1",(key,)).fetchone()
        if receipt and receipt["registered_at"] and not invoice:
            from .investigation import assess
            current_issues=assess(g.db,key)["issues"]
            delivery_required=any(i["code"]=="delivery_confirmation_required" for i in current_issues)
            if delivery_required:
                release_ready=False
        for group in groups:
            group["delivery"]=any(i["id"] in group["issues"] and i["code"]=="delivery_confirmation_required" for i in case.get("issues",[]))
            group["bank"]=any(i["id"] in group["issues"] and i["code"] in correspondence.BANK for i in case.get("issues",[]))
        blockers=hold_summary(current_issues,proposal_data if needs_supplier else None)
        return render_template("detail.html",real_sandbox=sandbox_route(row),sandbox_eligible=invoice is not None and snapshot(invoice)==NL101_INSTRUCTION,view=request.args.get("view") if request.args.get("view") in VIEWS else default_view,r=row,data=json.loads(t["extracted_json"]),
            evidence=json.loads(t["evidence_json"]),docs=json.loads(supplier_proposal["documents"]) if supplier_proposal else json.loads(x["documents_json"]) if x else {},
            receipt=receipt,receipt_search=search,receipt_warning=receipt_warning,authority=authority,delivery_required=delivery_required,supplier_proposal=supplier_proposal,proposal_data=proposal_data,needs_supplier=needs_supplier,blockers=blockers,
            history=json.loads(x["history_json"]) if x else [], findings=json.loads(t["findings_json"]),
            investigation=v,case=case,report=json.loads(v["report_json"]) if v else {},decisions=decisions,
            groups=groups,bridge=bridge,candidates=candidates,correction_parent=correction_parent,packet=packet,suggestion=suggestion,contacts=contacts,requests=requests,obsolete_drafts=obsolete_drafts,replies=replies,changes=changes,accounts=accounts,methods=bank_changes.METHODS,demo_method=bank_changes.DEMO_METHOD,
            bank_hold=any(i["code"] in correspondence.BANK for i in current_issues) or bool(changes),
            can_accept=eligible,release_ready=release_ready,
            invoice=invoice,snapshot=snapshot(invoice) if invoice else None,logs=logs)

    @app.get("/invoice/<int:key>/purchasing-worksheet")
    def purchasing_worksheet(key):
        from .investigation import assess
        row=record(key)
        if row["invoice_id"] or row["superseded"]: abort(404)
        packet=evidence_registration.proposals(g.db,assess(g.db,key),app.config["PURCHASING_CONFIRMATIONS"])
        if not packet or "worksheet" not in packet: abort(404)
        return render_template("purchasing_worksheet.html",packet=packet,r=row,view="exceptions")

    @app.get("/invoice/<int:key>/receipt/<int:submission>")
    def receipt_pdf(key,submission):
        row=g.db.execute("SELECT pdf,digest FROM receipt_submissions WHERE id=? AND intake_id=?",(submission,key)).fetchone()
        if not row: abort(404)
        if hashlib.sha256(row["pdf"]).hexdigest()!=row["digest"]: abort(409)
        return Response(row["pdf"],mimetype="application/pdf")

    @app.get("/invoice/<int:key>/document/<kind>")
    def document(key,kind):
        if kind=="invoice":
            r=g.db.execute("SELECT pdf,sha256 FROM invoice_intakes WHERE id=?",(key,)).fetchone()
            if not r: abort(404)
            blob,digest=r
        else:
            if kind not in {"order","contract"}: abort(404)
            proposal=g.db.execute("SELECT * FROM supplier_proposals WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
            if proposal:
                blob=proposal[kind+"_pdf"]
                doc=json.loads(proposal["documents"])[kind]
                if not blob or not doc: abort(404)
                if hashlib.sha256(blob).hexdigest()!=doc["sha256"]: abort(409)
                return Response(blob,mimetype="application/pdf")
            r=g.db.execute("SELECT * FROM intake_context WHERE intake_id=?",(key,)).fetchone()
            doc=json.loads(r["documents_json"]).get(kind) if r else None
            if not doc: abort(404)
            root=Path(r["root"]).resolve()
            file=(root/doc["path"]).resolve()
            if not file.is_relative_to(root) or file.suffix.lower()!=".pdf" or not file.is_file(): abort(404)
            blob,digest=file.read_bytes(),doc["sha256"]
        if hashlib.sha256(blob).hexdigest()!=digest: abort(409)
        return Response(blob,mimetype="application/pdf",headers={"Content-Disposition":f'inline; filename="{kind}-{key}.pdf"'})

    @app.get("/invoice/<int:key>/reply/<int:reply_id>")
    def reply_original(key,reply_id):
        row=g.db.execute("""SELECT r.raw FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id
            JOIN investigations v ON v.id=c.investigation_id WHERE r.id=? AND v.intake_id=?""",(reply_id,key)).fetchone()
        if not row: abort(404)
        return Response(row[0],mimetype="application/octet-stream",
                        headers={"Content-Disposition":f'attachment; filename="reply-{reply_id}.eml"'})

    @app.get("/invoice/<int:key>/reply/<int:reply_id>/attachment/<int:index>")
    def reply_pdf(key,reply_id,index):
        from email import policy
        from email.parser import BytesParser
        row=g.db.execute("""SELECT r.raw FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id
            JOIN investigations v ON v.id=c.investigation_id WHERE r.id=? AND v.intake_id=?""",(reply_id,key)).fetchone()
        if not row or index<1: abort(404)
        parts=list(BytesParser(policy=policy.default).parsebytes(row[0]).iter_attachments())
        if index>len(parts): abort(404)
        blob=parts[index-1].get_payload(decode=True) or b""
        if len(blob)>5_000_000 or not blob.startswith(b"%PDF-"): abort(404)
        return Response(blob,mimetype="application/pdf",headers={"Content-Disposition":f'inline; filename="evidence-{reply_id}-{index}.pdf"'})

    @app.post("/invoice/<int:key>/<action>")
    def act(key,action):
        row=record(key)
        try:
            if row["superseded"]: raise WorkflowError("Open the corrected version for further action.")
            if action=="recheck-receipts":
                try:
                    receipts.discover(g.store,key,app.config["RECEIPT_EXTRACTOR"],force=True)
                except OSError:
                    flash("The receiving folder is unavailable. Check access and try again.","error")
                return redirect(url_for("detail",key=key,view="exceptions",_anchor="goods-receipt"),303)
            elif action in ("submit-receipt","confirm-receipt","register-receipt"):
                if action=="submit-receipt":
                    pdf=request.files.get("pdf")
                    if not pdf: raise WorkflowError("Select the internal receipt PDF.")
                    receipts.submit(g.store,key,pdf.read(5_000_001),REVIEWER,app.config["RECEIPT_EXTRACTOR"])
                    flash("PDF matched. Buyer confirmation is still required.")
                else:
                    token=request.form.get("token")
                    if request.form.get("confirm")!="yes":
                        raise WorkflowError("Explicit confirmation of this receipt is required.")
                    if action=="confirm-receipt":
                        pending=receipts.latest(g.db,key)
                        if not pending or pending["token"]!=token or pending["buyer"]:
                            raise WorkflowError("Review the current pending receipt.")
                        receipts.review(g.store,key,token,buyer=app.config["BUYER_IDENTITY"]())
                        flash("Buyer confirmation recorded. AP registration is pending.")
                    else:
                        receipts.review(g.store,key,token,reviewer=REVIEWER)
                        flash("Receipt registered and invoice revalidated. Review the remaining requirements.")
                return redirect(url_for("detail",key=key,view="exceptions",_anchor="goods-receipt"),303)
            elif action=="refresh-onboarding":
                onboarding.refresh(g.store,key,REVIEWER,reinvestigate=True)
                flash("Purchasing evidence rechecked against the stored invoice.")
            elif action=="approve-supplier":
                onboarding.approve(g.store,key,request.form.get("token"),REVIEWER,request.form.get("confirm_supplier")=="yes")
                flash("Supplier created. The invoice has been revalidated and remains on hold.")
            elif action=="hold-supplier":
                with g.store._write() as db:
                    current=onboarding.refresh(g.store,key,REVIEWER)
                    if current!=request.form.get("token"):
                        raise WorkflowError("Review the updated proposal.")
                    g.store._record("intake",key,"supplier.additional_evidence_requested",REVIEWER,token=current,
                                    reason=request.form.get("reason","").strip() or "Further supplier evidence required")
                flash("Evidence request recorded. Invoice remains on hold.")
            elif action=="verify-thread":
                evidence_registration.verify_gmail_parents(g.store,key,connect())
                flash("Archived Gmail linkage verified.")
            elif action=="register-evidence":
                if request.form.get("confirm")!="yes" or row["invoice_id"]:
                    raise WorkflowError("Confirm the source evidence for this held invoice.")
                from .investigation import assess
                with g.store._write() as db:
                    case=assess(db,key)
                    evidence_registration.register(g.store,case,app.config["PURCHASING_CONFIRMATIONS"],request.form.get("token",""),REVIEWER)
                flash("Evidence registered. The invoice remains on hold for a separate decision.")
            elif action=="link-correction":
                from .intake import link_received_correction
                replacement=request.form.get("replacement",type=int)
                with g.store._write() as db:
                    candidate=gmail_correction(db,key)
                    if (not candidate or replacement!=candidate["id"] or request.form.get("confirm")!="yes"
                            or request.form.get("digest")!=candidate["digest"]
                            or request.form.get("original_digest")!=candidate["original_digest"]):
                        raise WorkflowError("The comparison changed. Review both stored Gmail versions.")
                    source="Confirmed Gmail correction: "+" -> ".join(s["message_id"] for s in candidate["sources"])
                    link_received_correction(g.store,key,replacement,REVIEWER,source)
                return redirect(url_for("detail",key=replacement,view="review"),303)
            elif action=="correct":
                context=g.db.execute("SELECT root FROM intake_context WHERE intake_id=?", (key,)).fetchone()
                if not context: raise WorkflowError("Purchasing document evidence is required.")
                upload=request.files.get("pdf")
                source=request.form.get("source","").strip()
                if request.form.get("reply"):
                    from email import policy
                    from email.parser import BytesParser
                    reply=g.db.execute("""SELECT r.id,r.raw FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id
                        JOIN investigations v ON v.id=c.investigation_id JOIN test_contacts a ON a.id=c.contact_id
                        WHERE r.id=? AND v.intake_id=? AND a.role='supplier'""",(request.form["reply"],key)).fetchone()
                    if not reply: raise WorkflowError("Select a reply from the established supplier contact.")
                    attachments=list(BytesParser(policy=policy.default).parsebytes(reply["raw"]).iter_attachments())
                    index=request.form.get("attachment",type=int)
                    if not index or not 1<=index<=len(attachments): raise WorkflowError("Select the supplier PDF attachment.")
                    blob=attachments[index-1].get_payload(decode=True) or b""
                    source=f"Supplier reply {reply['id']}, attachment {index}"
                elif not upload or not source: raise WorkflowError("Select the corrected PDF and record its provenance.")
                else: blob=upload.read(5_000_001)
                replacement=process_bytes(g.store,blob,app.config["EXTRACTOR_FACTORY"](),
                    Path(context[0]),correction=key,reviewer=REVIEWER,source=source)
                flash("Corrected invoice revalidated. Review the exact payment instruction.")
                return redirect(url_for("detail",key=replacement),303)
            elif action in ("authorize","authorize-sandbox"):
                real=sandbox_route(row)
                if real != (action=="authorize-sandbox"):
                    raise WorkflowError("Payment provider changed. Review the current instruction.")

                if request.form.get("confirm")!="yes": raise WorkflowError("Confirm the exact payment instruction.")
                authorize(g.store,key,request.form.get("snapshot",""),sandbox=real)
                flash("Airwallex sandbox payment authorized. Tracking is active." if real else "Mock payment authorized. Tracking is now active.")
            elif action=="investigate":
                if row["invoice_id"]: raise WorkflowError("An unresolved intake is required.")
                investigate(g.store,key,AIInvestigator())
                flash("Investigation saved.")
            elif action=="decision":
                if request.form.get("decision")=="hold":
                    flash("Invoice remains on hold.")
                    return redirect(url_for("detail",key=key),303)
                v=g.db.execute("SELECT id,case_json FROM investigations WHERE id=? AND intake_id=?",
                               (request.form.get("investigation"),key)).fetchone()
                if not v: raise WorkflowError("Investigation does not match the selected intake.")
                fields={i["id"]:request.form.get("basis_"+i["id"],"") for i in json.loads(v["case_json"])["issues"]}
                if request.form.get("decision")=="accept" and any(k.startswith("resolution_") for k in request.form):
                    data=json.loads(g.db.execute("SELECT extracted_json FROM invoice_intakes WHERE id=?",(key,)).fetchone()[0])
                    from .commercial import review
                    groups,bridge=review(g.db,json.loads(v["case_json"]),data)
                    fields=business.decision_basis(groups,bridge,request.form)
                decide(g.store,v["id"],request.form.get("decision"),REVIEWER,request.form.get("reason",""),fields)
                if request.form.get("decision")=="clarify":
                    flash("Clarification requested. Prepare a draft below and review it before sending.")
                    return redirect(url_for("detail",key=key,_anchor="clarification"),303)
                flash("Exception decision recorded.")
            elif action=="draft":
                correspondence.new_draft(g.store,key,request.form["investigation"],request.form["mode"],
                    request.form.get("role",""),request.form.get("body",""),app.config["DRAFT_WRITER"])
                flash("Draft ready. Review the recipient and message before sending.")
            elif action=="send":
                correspondence.send_request(g.store,key,request.form["request_id"],request.form["body"],
                    request.form.get("authorize_send")=="yes",app.config["SEND_FACTORY"])
                flash("Clarification sent. Replies will appear on this invoice.")
            elif action=="propose-account":
                bank_changes.propose(g.store,key,request.form["beneficiary"],request.form["iban"],request.form.get("replaces") or None)
                flash("Proposal saved for independent verification.")
            elif action=="verify-account":
                bank_changes.verify(g.store,key,request.form["change"],request.form["method"],request.form["source"],
                                    request.form["evidence"],request.form.get("checked")=="yes",directory=app.config["BANK_VERIFICATIONS"])
                if request.form["method"]==bank_changes.DEMO_METHOD:
                    flash("Synthetic result reviewed. Demo account activation requires separate authorization.")
                else:
                    flash("Independent check recorded. Activation requires separate authorization.")
            elif action=="activate-account":
                bank_changes.activate(g.store,key,request.form["change"],request.form.get("confirm_change")=="yes",directory=app.config["BANK_VERIFICATIONS"])
                flash("Account activated. Reinvestigate the current evidence before releasing the intake.")
            else: abort(404)
        except (WorkflowError,ExtractionError) as err:
            flash(str(err),"error")
            return redirect(url_for("detail",key=key),303)
        return redirect(url_for("detail",key=key),303)
    return app


