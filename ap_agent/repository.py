"""One-page purchasing documents for the synthetic repository; only this layout is supported."""
import hashlib
import json
import re
from datetime import date
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from .intake import _minor, normalize_dates


def demo_documents(root):
    """Explicit setup only; polling never restores missing files."""
    (root / "receipts").mkdir(parents=True, exist_ok=True)
    from .process_invoice import FIXTURES
    supplier = json.loads((FIXTURES / "supplier.json").read_text())["name"]
    common = [f"Supplier: {supplier}", "Version: 1", "From: 2026-01-01", "Through: 2026-12-31", "Currency: EUR"]
    documents = {
        "orders/PO-2407.pdf": ["Purchase order", "Number: PO-2407", *common, "Contract: CT-11",
                               "Gross total: 47.60", "SKU | Units | Unit price", "PAD-A5 | 10 | 3.20", "CLIP-50 | 4 | 2.00"],
        "contracts/CT-11.pdf": ["Supply agreement", "Number: CT-11", *common,
                                "SKU | Unit price", "PAD-A5 | 3.20", "CLIP-50 | 2.00"],
    }
    for name, lines in documents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as stream:
                canvas = Canvas(stream, invariant=1)
                for index, line in enumerate(lines):
                    canvas.setFont("Helvetica-Bold" if index == 0 else "Helvetica", 22 if index == 0 else 13)
                    canvas.drawString(54, 760 - index * 32, line)
                canvas.drawString(54, 54, "Synthetic procurement record   |   Page 1")
                canvas.save()


def parse(pdf):
    reader = PdfReader(BytesIO(pdf))
    if len(reader.pages) != 1:
        raise ValueError
    title, *lines = reader.pages[0].extract_text().strip().splitlines()
    if "PURCHASE ORDER" in lines or "FRAMEWORK SUPPLY AGREEMENT" in lines:
        return labelled_document([title,*lines])
    order = title == "Purchase order"
    if not order and title != "Supply agreement":
        raise ValueError
    fields = {}
    items = {}
    for line in lines:
        if line in {"Synthetic procurement record   |   Page 1", "SKU | Units | Unit price", "SKU | Unit price"}:
            continue
        if ": " in line:
            key, value = line.split(": ", 1)
            if key in fields:
                raise ValueError
            fields[key] = value
        else:
            parts = line.split(" | ")
            sku = parts[0]
            price = _minor(parts[-1])
            if (len(parts) != (3 if order else 2) or not re.fullmatch(r"[A-Z0-9-]+", sku)
                    or sku in items or price is None):
                raise ValueError
            if order and not re.fullmatch(r"[1-9][0-9]{0,7}", parts[1]):
                raise ValueError
            items[sku] = {"sku": sku, "quantity": int(parts[1]), "unit_minor": price} if order else price
    required = {"Supplier", "Version", "Number", "Currency", "From", "Through"}
    if order:
        required.update({"Contract", "Gross total"})
    if (set(fields) != required or not items or any(not value.strip() for value in fields.values())
            or date.fromisoformat(fields["From"]) > date.fromisoformat(fields["Through"])
            or not re.fullmatch("[A-Z]{3}", fields["Currency"])
            or (order and not _minor(fields["Gross total"]))):
        raise ValueError
    return {"kind": "order" if order else "contract", "fields": fields, "items": items}


def discover(root, data):
    data = normalize_dates(data)
    root = Path(root)
    candidates = []
    errors = []
    for path in sorted(root.rglob("*.pdf")):
        relative = path.relative_to(root).as_posix()
        if relative.split("/")[0].casefold()=="receipts":
            continue
        try:
            if not path.resolve().is_relative_to(root.resolve()) or path.stat().st_size > 5_000_000:
                raise ValueError
            pdf = path.read_bytes()
            doc = parse(pdf)
        except Exception:
            errors.append({"code": "unreadable_reference", "path": relative})
            continue
        candidates.append(dict(doc, path=relative, page=1, sha256=hashlib.sha256(pdf).hexdigest()))
    def choose(kind, number):
        matches = [d for d in candidates if d["kind"] == kind and d["fields"]["Number"] == number
                   and d["fields"]["From"] <= (data["invoice_date"] or "") <= d["fields"]["Through"]]
        if matches and any(d["fields"]["Supplier"].strip().casefold()!=(data["supplier"] or "").strip().casefold() for d in matches):
            errors.append({"code":kind+"_supplier_conflict","number":number})
            return None
        if len(matches) == 1:
            return matches[0]
        errors.append({"code": ("ambiguous_" if matches else "missing_") + kind + "_document",
                       "number": number, "candidates": matches})
    order = choose("order", data["po_number"])
    contract = choose("contract", order["fields"]["Contract"]) if order else None
    if order and contract and (order["fields"]["Currency"] != contract["fields"]["Currency"]
              or any(contract["items"].get(k) != v["unit_minor"] for k, v in order["items"].items())):
        errors.append({"code": "contradictory_reference_terms"})
    return {"order": order, "contract": contract, "errors": errors}


def cache(db, docs, supplier, *, populate=True):
    """Insert missing cache entries; never overwrite conflicting purchase records."""
    order, contract = docs["order"], docs["contract"]
    if docs["errors"] or not supplier:
        return
    c, p = contract["fields"], order["fields"]
    row = db.execute("SELECT * FROM contracts WHERE supplier_id=? AND number=?", (supplier, c["Number"])).fetchone()
    if (not row and not populate) or (row and (row["currency"] != c["Currency"] or json.loads(row["prices_json"]) != contract["items"])):
        docs["errors"].append({"code": "contract_cache_conflict"})
        return
    cid = row["id"] if row else db.execute("INSERT INTO contracts(supplier_id,number,currency,prices_json) VALUES(?,?,?,?)",
                          (supplier, c["Number"], c["Currency"], json.dumps(contract["items"]))).lastrowid
    row = db.execute("SELECT * FROM purchase_orders WHERE supplier_id=? AND number=?", (supplier, p["Number"])).fetchone()
    gross = _minor(p["Gross total"])
    if (not row and not populate) or (row and (row["amount_minor"] != gross or row["currency"] != p["Currency"])):
        docs["errors"].append({"code": "order_cache_conflict"})
        return
    pid = row["id"] if row else db.execute("INSERT INTO purchase_orders(supplier_id,number,currency,amount_minor) VALUES(?,?,?,?)",
                                           (supplier, p["Number"], p["Currency"], gross)).lastrowid
    terms = db.execute("SELECT * FROM purchase_order_terms WHERE po_id=?", (pid,)).fetchone()
    lines = list(order["items"].values())
    if terms:
        if terms["contract_id"] != cid or {v["sku"]: v for v in json.loads(terms["lines_json"])} != order["items"]:
            docs["errors"].append({"code": "order_cache_conflict"})
    elif populate:
        db.execute("INSERT INTO purchase_order_terms(po_id,supplier_id,contract_id,lines_json) VALUES(?,?,?,?)",
                   (pid, supplier, cid, json.dumps(lines)))
    else:
        docs["errors"].append({"code": "order_cache_conflict"})


def flag_documents(review, docs):
    if (docs["contract"] or {}).get("unresolved_conditions"):
        review.flag("unverified_contract_conditions","po_number",reference=docs["contract"]["path"])
    if (docs["contract"] or {}).get("delivery_review"):
        review.flag("delivery_confirmation_required","po_number",reference=docs["contract"]["path"])
    for error in docs["errors"]:
        review.flag(error["code"], "po_number", reference="repository", expected=error)

def cite_documents(review, docs):
    """Map comparison fields to the exact page, document digest, SKU and term."""
    for kind in ("order", "contract"):
        doc = docs[kind]
        if not doc:
            continue
        fields = {"currency": ("Currency", doc["fields"]["Currency"])}
        if kind == "order":
            fields.update(po_number=("Number", doc["fields"]["Number"]),
                          total=("Gross total", doc["fields"]["Gross total"]))
        for i, line in enumerate(review.data["lines"]):
            sku = line["sku"]
            if sku not in doc["items"]:
                continue
            prefix = f"lines[{i}]."
            item = doc["items"][sku]
            price = item["unit_minor"] if kind == "order" else item
            fields[prefix+"unit_price"] = (f"{sku}/unit_minor", price)
            if kind == "order":
                fields[prefix+"quantity"] = (f"{sku}/quantity", item["quantity"])
        for field, (term, value) in fields.items():
            review.evidence[field].setdefault("documents", []).append({
                "path": doc["path"], "page": doc["page"], "sha256": doc["sha256"],
                "term": term, "value": value})

def labelled_document(lines):
    """Read one-page purchasing records with labelled parties and vertical item tables."""
    from datetime import datetime
    rows=[s.strip() for s in lines if s.strip()]
    def after(label):
        if rows.count(label)!=1:
            raise ValueError("Ambiguous document label")
        return rows[rows.index(label)+1]
    def capture(pattern):
        values=[m for line in rows if (m:=re.fullmatch(pattern,line))]
        if len(values)!=1:
            raise ValueError("Missing or ambiguous purchasing field")
        return values[0]
    order="PURCHASE ORDER" in rows
    number=after("PURCHASE ORDER" if order else "FRAMEWORK SUPPLY AGREEMENT")
    party="SUPPLIER" if order else "SELLER"
    details=rows[rows.index(party)+1:rows.index("Ship to" if order else "BUYER")]
    if len(details)<3 or not re.fullmatch(r"[A-Za-z0-9-]+",number):
        raise ValueError("Missing supplier identity")
    fields={"Number":number,"Supplier":after(party),"Address":" | ".join(details[1:3])}
    if order:
        if capture(r"PO: (.+)")[1]!=number:
            raise ValueError("Contradictory order number")
        fields.update(Contract=capture(r"Contract: (.+)")[1],
                      From=datetime.strptime(capture(r"Order date: (.+)")[1],"%d %b %Y").date().isoformat(),
                      Through=date.max.isoformat())
        start,end=rows.index("Net total")+1,rows.index("Net subtotal")
        gross=after("TOTAL ORDER")
        if not gross.startswith("€"):
            raise ValueError("Unsupported order currency")
        fields.update(Currency="EUR",**{"Gross total":gross[1:]})
    else:
        term=capture(r"Effective (.+) \| Expires (.+) \| Currency ([A-Z]{3})")
        fields.update(From=datetime.strptime(term[1],"%d %B %Y").date().isoformat(),
                      Through=datetime.strptime(term[2],"%d %B %Y").date().isoformat(),Currency=term[3])
        start,end=rows.index("Unit price, net")+1,rows.index("2. Ordering, acceptance and evidence")
    width=5 if order else 4
    section=rows[start:end]
    if not section or len(section)%width:
        raise ValueError("Incomplete item table")
    items={}
    descriptions={}
    for i in range(0,len(section),width):
        sku,description,units,rate=section[i:i+4]
        if sku in items or not re.fullmatch(r"[A-Z0-9-]+",sku) or not rate.startswith("€") or fields["Currency"]!="EUR":
            raise ValueError("Invalid item or currency")
        descriptions[sku]=description
        price=_minor(rate[1:])
        if price is None:
            raise ValueError("Invalid rate")
        if order:
            if not re.fullmatch(r"[1-9][0-9]{0,7}",units) or section[i+4]!=f"€{int(units)*price//100}.{int(units)*price%100:02}":
                raise ValueError("Order extension mismatch")
            items[sku]=dict(sku=sku,quantity=int(units),unit_minor=price)
        else:
            items[sku]=price
    if order:
        net=sum(v["quantity"]*v["unit_minor"] for v in items.values())
        vat=capture(r"VAT \(([0-9]{1,2})%\)")
        tax=(net*int(vat[1])+50)//100
        if any(after(label)!=f"€{n//100}.{n%100:02}" for label,n in
               (("Net subtotal",net),(vat[0],tax),("TOTAL ORDER",net+tax))):
            raise ValueError("Order totals disagree")
    document=dict(kind="order" if order else "contract",fields=fields,items=items,descriptions=descriptions)
    if not order:
        terms=" ".join(rows[rows.index("2. Ordering, acceptance and evidence"):])
        tax=re.findall(r"VAT at (\d{1,2})% applies",terms)
        due=re.findall(r"due (\d{1,3}) calendar days after invoice date",terms)
        if len(tax)==1 and len(due)==1:
            document.update(vat_percent=int(tax[0]),net_days=int(due[0]))
        else:
            document["unresolved_conditions"]=True
        if "subject to satisfactory invoice, PO and delivery verification" in terms:
            document["delivery_review"]=True
        else:
            document["unresolved_conditions"]=True
    return document
