"""Fail-closed commercial evidence policy for the local purchasing demo."""
import hashlib
import json
import re
from datetime import date
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

from .business_review import business_issues, decision_basis
from .database import WorkflowError
from .intake import _minor

TITLE = "AP purchasing evidence v1"
FIELDS = ("Document", "Kind", "Supplier", "Invoice", "PO", "SKU", "Currency", "Unit price",
          "Quantity cap", "Net cap", "Issued", "Effective", "Expires", "Condition", "Approval")
KINDS = {"Purchase amendment", "Goods receipt", "Price approval", "Order and receipt", "Inspection passed", "Delivery accepted"}
CONDITIONS = {"None", "Inspection passed", "Delivery accepted"}
TRANSMITTAL = "I confirm the attached purchasing records."
NO_EVIDENCE = "I have no supporting documents."


def parse_form(text):
    lines = text.strip().splitlines()
    if not lines or lines[0] != TITLE:
        raise ValueError
    pairs = [line.split(": ", 1) for line in lines[1:]]
    if any(len(p) != 2 for p in pairs) or [p[0] for p in pairs] != list(FIELDS):
        raise ValueError
    return dict(pairs)


def records(db, case):
    """Read every linked message, including newer or unassessed adverse evidence."""
    rows = db.execute("""SELECT r.id,r.raw,c.recipient,COALESCE(parent.provider_rfc_id,c.rfc_id) rfc_id,c.state,a.id contact_id,a.address,a.role,a.supplier_id
        FROM clarification_replies r JOIN clarifications c ON c.id=r.request_id
        JOIN investigations v ON v.id=c.investigation_id JOIN test_contacts a ON a.id=c.contact_id
        LEFT JOIN clarification_reply_parents parent ON parent.reply_id=r.id
        WHERE v.intake_id=? ORDER BY r.id""", (case["intake_id"],))
    rows=list(rows)
    thread=json.dumps([hashlib.sha256(r["raw"]).hexdigest() for r in rows])
    reviewed=db.execute("SELECT documents_json,authority_file,authority_digest FROM reviewed_evidence_packets WHERE intake_id=? AND thread_json=? ORDER BY id DESC LIMIT 1",
                        (case["intake_id"],thread)).fetchone()
    if reviewed:
        try:
            available=hashlib.sha256(Path(reviewed["authority_file"]).read_bytes()).hexdigest()
        except OSError:
            available=None
        if available!=reviewed["authority_digest"]:
            raise WorkflowError("Independent purchasing confirmation changed or was withdrawn.")
    admitted=json.loads(reviewed[0]) if reviewed else {}
    docs = {}
    for r in rows:
        msg = BytesParser(policy=policy.default).parsebytes(r["raw"])
        senders = getaddresses(msg.get_all("From", []))
        refs = " ".join(msg.get_all("References", []) + msg.get_all("In-Reply-To", [])).split()
        if (r["state"] != "sent" or r["supplier_id"] != case["supplier_id"] or r["role"] != "buyer"
                or len(senders) != 1 or senders[0][1].casefold() != r["address"].casefold()
                or r["recipient"].casefold() != r["address"].casefold() or r["rfc_id"] not in refs):
            raise WorkflowError("An unverified or non-buyer reply requires independent purchasing reconciliation.")
        body = msg.get_body(preferencelist=("plain",))
        parts = list(msg.iter_attachments())
        content = body.get_content().strip() if body else ""
        if msg.defects or body is None or any(p.defects for p in msg.walk()):
            raise WorkflowError("Malformed purchasing correspondence.")
        if content == NO_EVIDENCE and not parts and not msg.is_multipart():
            continue
        cover_note = re.fullmatch(
            r"(?:please (?:see|find) (?:the )?attached (?:purchasing )?(?:records|documents)|"
            r"(?:the |signed )?(?:purchasing )?(?:records|decision|documents) (?:are )?attached)"
            r"[.!]?",content,re.I)
        if not reviewed and ((content != TRANSMITTAL and not cover_note) or not parts or len(list(msg.walk()))!=len(parts)+2 or body.get_content_type()!="text/plain"):
            raise WorkflowError("Unstructured or conflicting correspondence requires purchasing reconciliation.")
        for index, part in enumerate(parts, 1):
            data = part.get_payload(decode=True) or b""
            if reviewed and admitted.get(hashlib.sha256(data).hexdigest()):
                continue
            if part.get_content_type() != "application/pdf" or not data.startswith(b"%PDF-") or len(data)>5_000_000:
                raise WorkflowError("An unrecognized attachment requires purchasing reconciliation.")
            digest = hashlib.sha256(data).hexdigest()
            registered = db.execute("SELECT mandate_id,terms_json,active FROM purchasing_evidence_register WHERE sha256=?", (digest,)).fetchone()
            if not registered or not registered["active"]:
                raise WorkflowError("The PDF has no active independently registered purchasing authorization.")
            try:
                pages = PdfReader(BytesIO(data)).pages
                if len(pages) != 1:
                    raise ValueError
                text = pages[0].extract_text()
                if registered["terms_json"] is None:
                    # Canonical forms are plain visible text. Embedded graphics, PDF
                    # annotations or extra rendering layers need independent registration.
                    page=pages[0]
                    safe_ops={b"cm",b"BT",b"Tf",b"TL",b"ET",b"Tm",b"Tj",b"T*"}
                    if (page.get("/Annots") or page.get("/AA") or page.get("/Contents") is None or
                            any(op not in safe_ops for _,op in page.get_contents().operations)):
                        raise ValueError
                terms = json.loads(registered["terms_json"]) if registered["terms_json"] is not None else parse_form(text)
                if (set(terms) != set(FIELDS) or not all(isinstance(v,str) and v.strip() for v in terms.values())
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{1,79}",terms["Document"])
                    or terms["Document"] not in text):
                    raise ValueError
            except WorkflowError:
                raise
            except Exception as error:
                raise WorkflowError("Unrecognized purchasing terms or document identity. Request a complete purchasing record.") from error
            mandate=db.execute("""SELECT * FROM purchasing_mandates WHERE contact_id=? AND lower(address)=lower(?)
                AND kind=? AND currency=? AND active=1""",(r["contact_id"],r["address"],terms["Kind"],terms["Currency"])).fetchone()
            if not mandate or mandate["id"]!=registered["mandate_id"]:
                raise WorkflowError("No active purchasing authority for the sender, evidence type and currency.")
            start,end=(date.fromisoformat(mandate[k]) for k in ("valid_from","valid_through"))
            issued=date.fromisoformat(terms["Issued"])
            net_cap=_minor(terms["Net cap"])
            if not (start<=issued<=end and start<=date.today()<=end and net_cap is not None and net_cap<=mandate["max_net_minor"]):
                raise WorkflowError("Purchasing approval exceeds the issuer's dated spending mandate.")
            number = terms["Document"]
            used=db.execute("SELECT intake_id FROM commercial_document_uses WHERE supplier_id=? AND document_number=?",
                            (case["supplier_id"],number)).fetchone()
            if used and used[0]!=case["intake_id"]:
                raise WorkflowError("Purchasing document already used for another invoice.")
            if number in docs and docs[number]["digest"] != digest:
                raise WorkflowError("Conflicting versions of purchasing document "+number)
            docs[number] = dict(terms=terms,digest=digest,reply=r["id"],attachment=index,mandate=mandate["id"],mandate_limit=mandate["max_net_minor"],mail_digest=hashlib.sha256(r["raw"]).hexdigest(),source=f"Reply {r['id']}, {number} · Attachment {index} ({part.get_filename()}) p.1")
    return list(docs.values())


def check(case, data, docs):
    today = date.today()
    invoice_date = date.fromisoformat(data["invoice_date"])
    lines = {line["sku"]:line for line in data["lines"]}
    for doc in docs:
        t = doc["terms"]
        if (t["Supplier"] != case["supplier_name"] or t["Invoice"] not in (case["number"],"PO only") or (t["Invoice"]=="PO only" and t["Expires"]=="Invoice only")
                or t["PO"] != case["po_number"] or t["SKU"] not in lines or t["Currency"] != data["currency"]):
            raise WorkflowError("Purchasing document is outside current invoice, PO, supplier, product or currency scope.")
        issued = date.fromisoformat(t["Issued"])
        start = date.fromisoformat(t["Effective"])
        # Invoice-specific decisions may have no calendar expiry. The invoice
        # and PO still have to match and the issuer mandate must remain active.
        end = date.max if t["Expires"]=="Invoice only" else date.fromisoformat(t["Expires"])
        if issued.isoformat()!=t["Issued"] or start.isoformat()!=t["Effective"] or t["Expires"] not in (end.isoformat(),"Invoice only"):
            raise WorkflowError("Purchasing dates must use YYYY-MM-DD.")
        if issued > today or not start <= invoice_date <= end or not start <= today <= end:
            raise WorkflowError("Purchasing evidence is expired, future-dated or outside the invoice period.")
        if (t["Kind"] not in KINDS or t["Condition"] not in CONDITIONS
                or (t["Kind"] in CONDITIONS and t["Condition"]!="None")
                or (t["Kind"] not in CONDITIONS and t["Approval"]!="-")):
            raise WorkflowError("Unsupported condition or authorization type.")
        line = lines[t["SKU"]]
        rate, cap = _minor(t["Unit price"]), _minor(t["Net cap"])
        if (rate is None or cap is None or rate != _minor(line["unit_price"])
                or not re.fullmatch(r"[1-9][0-9]{0,7}",t["Quantity cap"])
                or int(t["Quantity cap"]) < int(line["quantity"]) or cap < rate*int(line["quantity"])
                or (t["Kind"]!="Price approval" and int(t["Quantity cap"])!=int(line["quantity"]))):
            raise WorkflowError("Price, currency, quantity or monetary scope does not cover the complete invoice line.")


def check_issue(group,case,data,docs):
    issue = next(i for i in case["issues"] if i["id"]==group["key"])
    field = re.fullmatch(r"lines\[(\d+)\]\.(?:quantity|unit_price)",issue["fields"][0])
    sku = data["lines"][int(field[1])]["sku"] if field else None
    kind = {"Price discrepancy":"Price approval","Quantity discrepancy":"Order and receipt"}.get(group["title"])
    matching = [d for d in docs if d["terms"]["SKU"]==sku and d["terms"]["Kind"]==kind]
    companion=[]
    if kind=="Order and receipt":
        purchase=[d for d in docs if d["terms"]["SKU"]==sku and d["terms"]["Kind"]=="Purchase amendment"]
        receipt=[d for d in docs if d["terms"]["SKU"]==sku and d["terms"]["Kind"]=="Goods receipt"]
        if purchase or receipt:
            if matching or len(purchase)!=1 or len(receipt)!=1 or receipt[0]["terms"]["Condition"]!="None":
                raise WorkflowError("One current order amendment and one unconditional receipt are required.")
            matching=purchase
            companion=receipt
    if len(matching)!=1:
        raise WorkflowError("One unambiguous purchasing record is required for "+group["title"]+".")
    doc, = matching
    terms=doc["terms"]
    group["documents"]=[dict(reply=doc["reply"],attachment=doc["attachment"],page=1,label=terms["Document"],quote=terms["Document"])]
    group["requirements"]=[
        (f"Purchasing mandate {doc['mandate']} · {terms['Document']}","verified"),
        (f"{terms['Supplier']} · {terms['Invoice']} · {terms['PO']} · {terms['SKU']}","verified"),
        (f"Issued {terms['Issued']} · effective {terms['Effective']} through {terms['Expires']}","verified"),
        (f"{terms['Currency']} {terms['Unit price']} per unit · quantity cap {terms['Quantity cap']} · net cap {terms['Net cap']}","verified")]
    proof = [doc]+companion
    cond = doc["terms"]["Condition"]
    if cond!="None":
        corroboration = [d for d in docs if d["terms"]["SKU"]==sku and d["terms"]["Kind"]==cond
                         and d["terms"]["Approval"]==doc["terms"]["Document"]
                         and d["terms"]["Issued"]>=doc["terms"]["Issued"]]
        if len(corroboration)!=1:
            raise WorkflowError(cond+" requires a separate dated completion record for "+doc["terms"]["Document"]+".")
        proof += corroboration
    group["citations"] = [d["source"]+f" · purchasing mandate {d['mandate']} (limit {d['mandate_limit']} cents) · message {d['mail_digest']} · PDF SHA-256 "+d["digest"]+" · "+json.dumps(d["terms"],sort_keys=True) for d in proof]
    group["documents"] = [dict(reply=d["reply"],attachment=d["attachment"],page=1,label=d["terms"]["Document"],quote=d["terms"]["Document"]) for d in proof]
    group["requirements"].append((cond if cond!="None" else "Additional conditions",
                                  proof[-1]["terms"]["Document"]+" verified" if cond!="None" else "none declared"))
    group.update(supported=True,status="Evidence supported · awaiting human decision")


def review(db,case,data):
    groups,bridge=business_issues(case,data)
    try:
        docs=records(db,case)
        check(case,data,docs)
        if groups:
            order_net = sum(line["unit_minor"] * line["quantity"] for line in case["order_lines"])
            order = db.execute("SELECT amount_minor FROM purchase_orders WHERE id=?", (case["po_id"],)).fetchone()
            net, tax = _minor(data.get("subtotal")), _minor(data.get("tax"))
            # Full-order, single-rate prototype. A line approval cannot cover an
            # unrelated tax increase, even when the gross arithmetic balances.
            if not order or order_net <= 0 or net is None or tax is None or order[0] < order_net:
                raise WorkflowError("Missing order basis for tax reconciliation.")
            expected_tax = (2 * net * (order[0] - order_net) + order_net) // (2 * order_net)
            if tax != expected_tax:
                raise WorkflowError("The commercial evidence does not cover the changed tax amount.")
        for group in groups:
            try:
                check_issue(group,case,data,docs)
            except WorkflowError as error:
                group.setdefault("requirements",[]).append((str(error),"outstanding"))
                group.update(supported=False,status="On hold",citations=[])
    except (WorkflowError,ValueError,TypeError,KeyError) as error:
        reason=str(error) or "Incomplete purchasing record"
        for group in groups:
            group.update(supported=False,status="On hold",requirements=[(reason,"outstanding")],citations=[])
    return groups,bridge


def required_basis(db,case):
    data=json.loads(db.execute("SELECT extracted_json FROM invoice_intakes WHERE id=?",(case["intake_id"],)).fetchone()[0])
    groups,bridge=review(db,case,data)
    if any(not g["supported"] for g in groups):
        raise WorkflowError("Commercial release blocked. "+next(g["requirements"][-1][0] for g in groups if not g["supported"]))
    return decision_basis(groups,bridge,{"resolution_"+g["key"]:"evidence" for g in groups})
