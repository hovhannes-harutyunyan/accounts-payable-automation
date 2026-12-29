"""Evidence-bound human supplier onboarding. Approval creates no payment destination."""
import hashlib
import json
import re
from io import BytesIO
from datetime import date
from pathlib import Path

from pypdf import PdfReader
from . import repository
from .database import WorkflowError
from .intake import Review, _text, _minor


def proposal(db,key):
    row=db.execute("""SELECT t.*,x.root FROM invoice_intakes t JOIN intake_context x ON x.intake_id=t.id
        WHERE t.id=? AND t.invoice_id IS NULL AND t.supplier_id IS NULL""",(key,)).fetchone()
    if not row or db.execute("SELECT 1 FROM supplier_onboardings WHERE intake_id=?",(key,)).fetchone():
        raise WorkflowError("This intake no longer needs supplier creation.")
    data=json.loads(row["extracted_json"])
    pages=[p.extract_text() for p in PdfReader(BytesIO(row["pdf"])).pages]
    if hashlib.sha256(row["pdf"]).hexdigest()!=row["sha256"]:
        raise WorkflowError("Invoice source changed.")
    archived=json.loads(row["evidence_json"])
    for field in ("invoice_date","due_date"):
        data[field]=archived.get(field,{}).get("raw_value",data[field])
    review=Review(data,[_text(p) for p in pages])
    amounts,quantities=review.arithmetic()
    docs=repository.discover(row["root"],data)
    errors=[f["code"]+" ("+", ".join(f["fields"])+")" for f in review.findings]
    errors.extend(e["code"] for e in docs["errors"])
    files={}
    for kind in ("order","contract"):
        d=docs[kind]
        if d:
            root=Path(row["root"]).resolve()
            path=(root/d["path"]).resolve()
            if not path.is_relative_to(root):
                raise WorkflowError("Document outside purchasing repository.")
            blob=path.read_bytes()
            if hashlib.sha256(blob).hexdigest()!=d["sha256"]:
                raise WorkflowError("Purchasing document changed. Refresh the proposal.")
            files[kind]=blob
    order,contract=docs["order"],docs["contract"]
    address=""
    if order and contract:
        if contract.get("unresolved_conditions"):
            errors.append("Agreement conditions require purchasing review")
        address=order["fields"].get("Address","")
        if address!=contract["fields"].get("Address",""):
            errors.append("Supplier addresses differ between purchasing records")
        if address and not any(_text(" ".join([data["supplier"],*address.split(" | ")])) in _text(p) for p in pages):
            errors.append("Invoice supplier name and address do not corroborate purchasing records")
        if "vat_percent" in contract and amounts["subtotal"] is not None:
            if (amounts["subtotal"]*contract["vat_percent"]+50)//100!=amounts["tax"]:
                errors.append("Invoice VAT differs from the agreement")
        if "net_days" in contract:
            try:
                days=(date.fromisoformat(review.data["due_date"])-date.fromisoformat(review.data["invoice_date"])).days
                if days!=contract["net_days"]:
                    errors.append("Invoice due date differs from agreement terms")
            except (ValueError,TypeError):
                errors.append("Payment terms cannot be checked without verified dates")
        rawlines=[s.strip() for p in pages for s in p.splitlines()]
        if "Contract" in rawlines and rawlines[rawlines.index("Contract")+1:rawlines.index("Contract")+2]!=[contract["fields"]["Number"]]:
            errors.append("Invoice agreement reference differs")
        if (data["currency"]!=order["fields"]["Currency"] or amounts["total"]!=_minor(order["fields"]["Gross total"])
                or len(data["lines"])!=len(order["items"]) or {l["sku"] for l in data["lines"]}!=set(order["items"])):
            errors.append("Invoice currency, gross amount or items differ from the order")
        for i,line in enumerate(data["lines"]):
            term=order["items"].get(line["sku"],{})
            for reference in (order,contract):
                description=reference.get("descriptions",{}).get(line["sku"])
                if description and _text(line["description"]).casefold()!=_text(description).casefold():
                    errors.append("Item description differs from "+reference["kind"]+": "+str(line["sku"]))
            price=amounts[f"lines[{i}].unit_price"]
            if quantities[i]!=term.get("quantity") or price!=term.get("unit_minor") or price!=contract["items"].get(line["sku"]):
                errors.append("Ordering or pricing difference: "+str(line["sku"]))
    if any(_text(s[0]).casefold()==_text(data["supplier"]).casefold() for s in db.execute("SELECT name FROM suppliers")):
        errors.append("A supplier master already exists; review the existing identity")
    tax_id=re.findall(r"(?im)^VAT ID(?: \(demo\))?:\s*([A-Z]{2}[A-Z0-9]+)$","\n".join(pages))
    receipt_refs=re.findall(r"(?m)^Delivery / receipt\s*\n([^\n]+)","\n".join(pages))
    assessment=dict(reported_receipt=receipt_refs[0] if len(receipt_refs)==1 else "",reported_tax_id=tax_id[0] if len(tax_id)==1 else "",name=data["supplier"],address=address,errors=errors,amount=data["total"],currency=data["currency"],
                    lines=data["lines"],delivery=bool(contract and contract.get("delivery_review")))
    token=hashlib.sha256(json.dumps([key,row["sha256"],data,docs,assessment],sort_keys=True).encode()).hexdigest()
    return token,docs,assessment,files


def refresh(store,key,actor,*,reinvestigate=False):
    with store._write() as db:
        token,docs,result,files=proposal(db,key)
        previous=db.execute("SELECT token FROM supplier_proposals WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        if previous and previous[0]==token:
            return token
        cur=db.execute("""INSERT INTO supplier_proposals(intake_id,token,documents,assessment,order_pdf,contract_pdf)
                          VALUES (?,?,?,?,?,?)""",(key,token,json.dumps(docs),json.dumps(result),files.get("order"),files.get("contract")))
        if cur.rowcount:
            store._record("intake",key,"supplier.proposal_prepared",actor,proposal_id=cur.lastrowid)
        if reinvestigate:
            record_checks(store,key)
        return token


def approve(store,key,token,actor,confirmed):
    if not confirmed or not actor.strip():
        raise WorkflowError("Explicit confirmation of supplier creation is required.")
    with store._write() as db:
        saved=db.execute("SELECT * FROM supplier_proposals WHERE intake_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        current,docs,result,_=proposal(db,key)
        if not saved or token!=current or saved["token"]!=current or result["errors"]:
            raise WorkflowError("Proposal is unsupported or stale. Refresh the purchasing evidence.")
        supplier=store.add_supplier(result["name"],actor)
        repository.cache(db,docs,supplier)
        if docs["errors"]:
            raise WorkflowError("Purchasing master records conflict.")
        db.execute("INSERT INTO supplier_onboardings(intake_id,proposal_id,supplier_id,reviewer) VALUES (?,?,?,?)",
                   (key,saved["id"],supplier,actor))
        db.execute("UPDATE invoice_intakes SET supplier_id=? WHERE id=?",(supplier,key))
        store._record("intake",key,"supplier.creation_approved",actor,proposal_id=saved["id"],supplier_id=supplier,token=token)
        case=record_checks(store,key)
        if any(i["code"]=="reference_documents_changed" for i in case["issues"]):
            raise WorkflowError("Purchasing evidence changed during supplier creation.")
        return supplier


def record_checks(store,key):
    from .investigation import assess, save_investigation, precedents, ROUTES
    db=store.connection
    case=assess(db,key)
    analyses=[]
    for issue in case["issues"]:
        hypothesis,missing,next_step=ROUTES[issue["routes"][0]]
        analyses.append(dict(finding=issue["id"],hypothesis=hypothesis,missing_evidence=missing,proposed_resolution=next_step,precedent=None))
    save_investigation(store,case,dict(analyses=analyses,precedents=precedents(db,case)),"Deterministic onboarding revalidation")
    return case
