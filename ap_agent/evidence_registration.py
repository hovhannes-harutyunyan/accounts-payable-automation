"""Compare inbox evidence with independently supplied purchasing confirmations.

The trusted directory is a deployment setting, never a path supplied by a form,
email or model. A confirmation describes the complete reviewed correspondence,
including adverse material, and the authoritative terms for each document.
"""
import hashlib
import json
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path

from . import commercial
from .database import WorkflowError


def digest(data):
    return hashlib.sha256(data).hexdigest()


def proposals(db, case, directory):
    rows=db.execute("""SELECT r.*,c.rfc_id,c.recipient,c.state,COALESCE(parent.provider_rfc_id,c.rfc_id) parent_id,c.contact_id,a.role,a.address,a.supplier_id
        FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id
        JOIN investigations v ON v.id=c.investigation_id JOIN test_contacts a ON a.id=c.contact_id
        LEFT JOIN clarification_reply_parents parent ON parent.reply_id=r.id WHERE v.intake_id=? ORDER BY r.id""",(case["intake_id"],)).fetchall()
    if not rows:
        return None
    messages=[digest(r["raw"]) for r in rows]
    identity=digest(json.dumps([case["pdf_sha256"],messages]).encode())
    result=dict(identity=identity,extracted=[],token=identity,messages=messages,documents=[],citations=[],candidates=[],ready=False,
                reason="Awaiting independent purchasing confirmation of the documents and correspondence.")
    attachments={}
    for row in rows:
        msg=BytesParser(policy=policy.default).parsebytes(row["raw"])
        senders=getaddresses(msg.get_all("From",[]))
        if (row["role"]!="buyer" or row["state"]!="sent" or row["supplier_id"]!=case["supplier_id"] or
                len(senders)!=1 or senders[0][1].casefold()!=row["address"].casefold() or
                row["address"].casefold()!=row["recipient"].casefold()):
            result["reason"]="A reply requires clarification through the established purchasing contact."
            return result
        refs=" ".join(msg.get_all("References",[])+msg.get_all("In-Reply-To",[])).split()
        if row["parent_id"] not in refs:
            result["needs_parent"]=True
        for a in json.loads(row["analysis_json"] or "{}").values():
            for entry in a.get("proposed_records",[]):
                item=dict(entry,reply=row["id"])
                if item not in result["extracted"]: result["extracted"].append(item)
            for c in a.get("citations",[]):
                cite=dict(reply=row["id"],source=c["source"],quote=c["quote"])
                if cite not in result["citations"]:
                    result["citations"].append(cite)
        for idx,part in enumerate(msg.iter_attachments(),1):
            data=part.get_payload(decode=True) or b""
            fingerprint=digest(data)
            doc=dict(reply=row["id"],index=idx,name=part.get_filename() or "Attachment",hash=fingerprint,
                     pdf=data.startswith(b"%PDF-"),contact=row["contact_id"],mail_source=f"Attachment {idx} ({part.get_filename() or 'unnamed'}) p.1")
            attachments[fingerprint]=doc
            result["documents"].append(doc)
    data=json.loads(db.execute("SELECT extracted_json FROM invoice_intakes WHERE id=?",(case["intake_id"],)).fetchone()[0])
    from .business_review import business_issues
    for group in business_issues(case,data)[0]:
        selected=[]
        for row in rows:
            analysis=json.loads(row["analysis_json"] or "{}")
            for key in group["issues"]:
                for c in analysis.get(key,{}).get("citations",[]):
                    fact=dict(source=c["source"],quote=c["quote"])
                    if fact not in selected: selected.append(fact)
        result["candidates"].append(dict(title=group["title"],item=group.get("item"),scope=case["number"]+" / "+str(case["po_number"]),
                                         invoice_terms=group["facts"],evidence=selected))
    # Build a draft even without an independent answer. Neither invoice values
    # nor the model populate the authority register.
    worksheet={"invoice_hash":case["pdf_sha256"],"thread":messages,"disposition":"pending","reference":"","documents":{}}
    for doc in result["documents"]:
        terms=dict.fromkeys(commercial.FIELDS,"")
        extracted=next((e for e in result["extracted"] if e["reply"]==doc["reply"]
                        and e["citation"]["source"]==doc["mail_source"]),{})
        for target,field in (("Document","document"),("Kind","kind"),("Invoice","invoice"),("PO","order"),
                             ("SKU","sku"),("Currency","currency"),("Unit price","rate"),("Quantity cap","quantity"),
                             ("Net cap","net_cap"),("Issued","issued"),("Effective","effective"),("Expires","expiry"),
                             ("Condition","condition")):
            terms[target]=extracted.get(field,"")
        terms["Supplier"]=case["supplier_name"]
        mandate=db.execute("SELECT id FROM purchasing_mandates WHERE contact_id=? AND kind=? AND currency=? AND active=1",
                           (doc["contact"],terms["Kind"],terms["Currency"])).fetchone()
        worksheet["documents"][doc["hash"]]=dict(disposition="pending",mandate_id=mandate[0] if mandate else None,
                                                  terms=terms,reason="")
    result["worksheet"]=worksheet
    # Only procurement can publish a reconciliation in this directory. An AP
    # review can register a match, never originate or change its authority.
    path=Path(directory)/(identity+".json")
    if result.get("needs_parent"):
        result["reason"]="Verify the archived reply against the original Gmail message identifier."
        return result
    if not path.is_file():
        return result
    try:
        raw=path.read_bytes()
        packet=json.loads(raw)
        if (packet["thread"]!=messages or packet["invoice_hash"]!=case["pdf_sha256"] or
                packet["disposition"]!="reconciled" or not packet["reference"].strip() or
                set(packet["documents"])!=set(attachments)):
            raise ValueError
        for h,doc in attachments.items():
            entry=packet["documents"][h]
            if entry.get("disposition")=="irrelevant":
                if not entry["reason"].strip(): raise ValueError
                doc["excluded"]=entry["reason"]
                continue
            terms=entry["terms"]
            if not doc["pdf"] or set(terms)!=set(commercial.FIELDS) or entry["disposition"]!="verified":
                raise ValueError
            mandate=db.execute("SELECT * FROM purchasing_mandates WHERE id=? AND contact_id=? AND active=1",
                               (entry["mandate_id"],doc["contact"])).fetchone()
            if not mandate or mandate["kind"]!=terms["Kind"] or mandate["currency"]!=terms["Currency"]:
                raise ValueError
            doc.update(terms=terms,mandate=mandate["id"],authority=mandate["address"])
        if not any("terms" in d for d in attachments.values()):
            raise ValueError
        result.update(token=digest(raw+identity.encode()),ready=True,reason="",reference=packet["reference"],authority_file=str(path.resolve()),authority_digest=digest(raw))
    except (TypeError,KeyError,ValueError,OSError):
        result["reason"]="Independent confirmation is incomplete or does not match the current packet and mandate."
    return result


def register(store,case,directory,token,reviewer):
    from .investigation import assess, save_investigation, precedents
    with store._write() as db:
        current=assess(db,case["intake_id"])
        if current!=case: raise WorkflowError("Reinvestigate the current source evidence.")
        previous=db.execute("SELECT * FROM investigations WHERE intake_id=? ORDER BY id DESC LIMIT 1",(case["intake_id"],)).fetchone()
        report=json.loads(previous["report_json"]) if previous else {}
        if not previous or current!=json.loads(previous["case_json"]) or report.get("precedents")!=precedents(db,current):
            raise WorkflowError("The investigation changed. Review the latest findings first.")
        p=proposals(db,current,directory)
        if not p or not p["ready"] or p["token"]!=token:
            raise WorkflowError("Independent confirmation is unavailable or has changed.")
        if db.execute("SELECT 1 FROM reviewed_evidence_packets WHERE token=?",(token,)).fetchone():
            raise WorkflowError("This evidence packet has already been registered.")
        for d in p["documents"]:
            if "terms" not in d: continue
            value=json.dumps(d["terms"],sort_keys=True)
            db.execute("INSERT OR IGNORE INTO purchasing_evidence_register VALUES (?,?,?,1)",(d["hash"],d["mandate"],value))
            existing=db.execute("SELECT * FROM purchasing_evidence_register WHERE sha256=?",(d["hash"],)).fetchone()
            if not existing["active"] or existing["mandate_id"]!=d["mandate"] or json.loads(existing["terms_json"] or "{}")!=d["terms"]:
                raise WorkflowError("Conflicting or revoked purchasing record.")
        approved={d["hash"]:d.get("excluded","") for d in p["documents"]}
        db.execute("""INSERT INTO reviewed_evidence_packets(intake_id,thread_json,documents_json,reference,reviewer,token,authority_file,authority_digest)
            VALUES (?,?,?,?,?,?,?,?)""",(case["intake_id"],json.dumps(p["messages"]),json.dumps(approved),p["reference"],reviewer,token,p["authority_file"],p["authority_digest"]))
        # Same checks as final release, including scope, document identity, caps,
        # dates and inspection. A failed check rolls registration back.
        commercial.required_basis(db,current)
        store._record("intake",case["intake_id"],"evidence.registered",reviewer,reference=p["reference"],packet=token)
        save_investigation(store,current,report,previous["model"])

def verify_gmail_parents(store,intake,mailbox):
    """Look up only each locally recorded outgoing message in the held case."""
    rows=store.connection.execute("""SELECT r.id,r.raw,c.gmail_id,c.thread_id,c.rfc_id FROM clarification_replies r
        JOIN clarifications c ON c.id=r.request_id JOIN investigations v ON v.id=c.investigation_id
        JOIN invoice_intakes t ON t.id=v.intake_id WHERE t.id=? AND t.invoice_id IS NULL AND c.state='sent'""",(intake,)).fetchall()
    matched={}
    for row in rows:
        item=mailbox.users.messages().get(userId="me",id=row["gmail_id"],format="metadata",
            metadataHeaders=["Message-ID"],fields="id,threadId,payload/headers").execute()
        parent=next((h["value"] for h in item.get("payload",{}).get("headers",[]) if h["name"].lower()=="message-id"),None)
        msg=BytesParser(policy=policy.default).parsebytes(row["raw"])
        refs=" ".join(msg.get_all("References",[])+msg.get_all("In-Reply-To",[])).split()
        if item.get("id")!=row["gmail_id"] or item.get("threadId")!=row["thread_id"] or not parent or parent not in refs:
            raise WorkflowError("The archived reply could not be linked to its recorded Gmail request.")
        matched[row["id"]]=parent
    with store._write() as db:
        for key,parent in matched.items():
            db.execute("INSERT OR IGNORE INTO clarification_reply_parents VALUES (?,?)",(key,parent))
            if db.execute("SELECT provider_rfc_id FROM clarification_reply_parents WHERE reply_id=?",(key,)).fetchone()[0]!=parent:
                raise WorkflowError("Conflicting Gmail parent record.")
        if matched:
            store._record("intake",intake,"clarification.thread_verified","gmail",replies=list(matched))
