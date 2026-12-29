"""Validate a structured extraction against the source PDF and trusted SQLite records."""

import hashlib
import json
import re
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader

from .extraction import ExtractionError, HEADER, LINE, validate_shape


def _text(value):
    return " ".join((value or "").split())


def _minor(value):
    if not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,2})?", value or ""):
        return None
    whole, _, cents = value.partition(".")
    return int(whole) * 100 + int(cents.ljust(2, "0"))


def _iban(value):
    return "".join((value or "").split()).upper()


def normalize_dates(data):
    normalized = data.copy()
    for field in ("due_date", "invoice_date"):
        for fmt in ("%d %B %Y", "%d %b %Y"):
            try:
                normalized[field]=datetime.strptime(data[field] or "",fmt).date().isoformat()
                break
            except ValueError:
                continue
        if _text(data[field]).casefold() in {"", "-", "–", "—", "n/a"}:
            normalized[field] = None
    return normalized


def _fields(data):
    for key in HEADER:
        yield key, data[key]
    for index, line in enumerate(data["lines"]):
        for key in LINE:
            yield f"lines[{index}].{key}", line[key]


class Review:
    def __init__(self, data, pages):
        self.data = normalize_dates(data)
        self.findings = []
        self.evidence = {}
        for path, value in _fields(data):
            # Store the PDF bytes and digest with this map. A page hit establishes
            # presence, not that the model assigned the value to the correct field.
            hits = []
            if _text(value):
                pattern = re.compile(r"(?<!\w)" + re.escape(_text(value)) + r"(?!\w)")
                hits = [i for i, page in enumerate(pages, 1) if pattern.search(page)]
                if path=="currency" and value=="EUR" and not hits:
                    hits=[i for i,page in enumerate(pages,1) if re.search(r"€\s*\d",page)]
                    if any(re.search(r"[$£]|\b(?:USD|GBP)\b",page) for page in pages):
                        self.flag("conflicting_currency",path)
            self.evidence[path] = {"pages": hits}
            if path in ("due_date", "invoice_date") and self.data[path] != value:
                self.evidence[path]["raw_value"] = value
            if not _text(self.data.get(path, value)):
                self.flag("missing_field", path)
            elif not hits:
                self.flag("unverified_pdf_value", path)
        if not data["lines"]:
            self.flag("missing_field", "lines")
        # A model can omit a second destination or select the old IBAN from a footer.
        accounts = {_iban(m.group()) for page in pages for m in
                    re.finditer(r"(?<![A-Z0-9])DE\s*\d{2}(?:\s*\d){18}(?!\d)", page, re.I)}
        if accounts - {_iban(data["iban"])}:
            self.flag("conflicting_pdf_account", "iban")

    def flag(self, code, *fields, reference=None, expected=None):
        finding = {"code": code, "fields": list(fields)}
        if reference is not None:
            finding.update(reference=reference, expected=expected)
        self.findings.append(finding)

    def compare(self, field, actual, expected, source, code):
        self.evidence.setdefault(field, {}).setdefault("references", []).append(
            {"source": source, "expected": expected})
        if actual != expected:
            self.flag(code, field, reference=source, expected=expected)

    def arithmetic(self):
        d = self.data
        dates = []
        for field in ("invoice_date", "due_date"):
            try:
                dates.append(date.fromisoformat(d[field] or ""))
            except ValueError:
                if d[field]:
                    self.flag("invalid_date", field)
        if len(dates) == 2 and dates[1] < dates[0]:
            self.flag("due_before_issue", "invoice_date", "due_date")
        if d["currency"] not in {"EUR", "GBP", "USD"}:
            self.flag("unsupported_currency", "currency")
        amounts = {}
        for field, value in _fields(d):
            if field.rsplit(".", 1)[-1] in {"unit_price", "line_total", "subtotal", "tax", "total"}:
                amounts[field] = _minor(value)
                if value and amounts[field] is None:
                    self.flag("invalid_money", field)
        if amounts["total"] == 0:
            self.flag("nonpositive_total", "total")
        quantities = []
        extensions = []
        for i, line in enumerate(d["lines"]):
            p = f"lines[{i}]."
            quantity = int(line["quantity"]) if re.fullmatch(r"[1-9][0-9]{0,7}", line["quantity"] or "") else None
            quantities.append(quantity)
            if quantity is None and line["quantity"]:
                self.flag("invalid_quantity", p+"quantity")
            price, net = amounts[p+"unit_price"], amounts[p+"line_total"]
            extensions.append(net)
            if None not in (quantity, price, net) and quantity * price != net:
                self.flag("line_arithmetic", p+"quantity", p+"unit_price", p+"line_total")
        if None not in extensions and sum(extensions) != amounts["subtotal"]:
            self.flag("subtotal_mismatch", "subtotal", *(f"lines[{i}].line_total" for i in range(len(extensions))))
        if None not in (amounts["subtotal"], amounts["tax"], amounts["total"]):
            if amounts["subtotal"] + amounts["tax"] != amounts["total"]:
                self.flag("total_mismatch", "subtotal", "tax", "total")
        return amounts, quantities

    def match_order(self, db, supplier_id, amounts, quantities):
        d = self.data
        po = db.execute("""SELECT p.*, t.lines_json, c.id contract_id, c.currency contract_currency,
                                  c.prices_json FROM purchase_orders p
                           LEFT JOIN purchase_order_terms t ON t.po_id=p.id
                           LEFT JOIN contracts c ON c.id=t.contract_id
                           WHERE p.supplier_id=? AND p.number=?""",
                        (supplier_id, _text(d["po_number"]).upper())).fetchone()
        if po is None:
            self.flag("unmatched_order", "po_number", reference=f"suppliers/{supplier_id}/purchase_orders")
            return None
        source = f"purchase_orders/{po['id']}"
        self.evidence["po_number"]["references"] = [{"source": source+"/number", "expected": po["number"]}]
        self.compare("currency", d["currency"], po["currency"], source+"/currency", "currency_mismatch")
        self.compare("total", amounts["total"], po["amount_minor"], source+"/amount_minor", "order_total_mismatch")
        if po["contract_id"] is None:
            self.flag("missing_order_terms", "po_number", reference=source)
            return po["id"]
        contract = f"contracts/{po['contract_id']}"
        self.compare("currency", d["currency"], po["contract_currency"], contract+"/currency", "currency_mismatch")
        ordered = {item["sku"]: item for item in json.loads(po["lines_json"])}
        prices = json.loads(po["prices_json"])
        seen = set()
        for i, line in enumerate(d["lines"]):
            p = f"lines[{i}]."
            sku = line["sku"]
            if sku in seen:
                self.flag("repeated_sku", p+"sku", reference=source+"/lines")
            seen.add(sku)
            if sku not in ordered:
                self.flag("unexpected_sku", p+"sku", reference=source+"/lines")
                continue
            entry = ordered[sku]
            ref = source+"/lines/"+sku
            self.compare(p+"quantity", quantities[i], entry["quantity"], ref+"/quantity", "quantity_mismatch")
            price = amounts[p+"unit_price"]
            self.compare(p+"unit_price", price, entry["unit_minor"], ref+"/unit_minor", "order_price_mismatch")
            if sku not in prices:
                self.flag("missing_contract_price", p+"sku", reference=contract+"/prices")
            else:
                self.compare(p+"unit_price", price, prices[sku], contract+"/prices/"+sku, "contract_price_mismatch")
        for sku in sorted(ordered.keys() - seen):
            self.flag("missing_order_line", "lines", reference=source+"/lines/"+sku, expected=sku)
        return po["id"]

    def match_account(self, db, supplier_id):
        rows = db.execute("SELECT * FROM active_bank_accounts WHERE supplier_id=?", (supplier_id,)).fetchall()
        accounts = [r for r in rows if _iban(r["destination"]) == _iban(self.data["iban"])]
        matches = [r for r in accounts if _text(r["beneficiary"]).casefold() == _text(self.data["beneficiary"]).casefold()]
        if len(matches) != 1:
            code = "changed_bank_account" if not accounts else "beneficiary_mismatch"
            self.flag(code, "iban", "beneficiary", reference=f"suppliers/{supplier_id}/bank_accounts",
                      expected=[r["id"] for r in rows])
            return None
        row = matches[0]
        for field, column in (("iban", "destination"), ("beneficiary", "beneficiary")):
            self.evidence[field]["references"] = [{"source": f"bank_accounts/{row['id']}/{column}"}]
        return row["id"]


def match_records(db, review, amounts, quantities, number, exclude_intake=None, exclude_invoice=None):
    data = review.data
    suppliers = [r for r in db.execute("SELECT id,name FROM suppliers")
                 if _text(r["name"]).casefold() == _text(data["supplier"]).casefold()]
    supplier_id = po_id = account_id = None
    if len(suppliers) != 1:
        review.flag("unmatched_supplier" if not suppliers else "ambiguous_supplier", "supplier",
                    reference="suppliers/name", expected=[r["id"] for r in suppliers])
    else:
        supplier_id = suppliers[0]["id"]
        review.evidence["supplier"]["references"] = [{"source": f"suppliers/{supplier_id}/name"}]
        po_id = review.match_order(db, supplier_id, amounts, quantities)
        account_id = review.match_account(db, supplier_id)
        for table in ("invoices", "invoice_intakes"):
            sql = f"SELECT id FROM {table} WHERE supplier_id=? AND number=?"
            params = [supplier_id, number]
            if table == "invoice_intakes" and exclude_intake is not None:
                sql += " AND id<>? AND id NOT IN (SELECT original FROM invoice_corrections WHERE replacement=?)"
                params.extend((exclude_intake, exclude_intake))
            if table == "invoices" and exclude_invoice is not None:
                sql += " AND id<>?"
                params.append(exclude_invoice)
            prior = db.execute(sql + " ORDER BY id LIMIT 1", params).fetchone()
            if prior:
                review.flag("duplicate_invoice", "invoice_number", reference=f"{table}/{prior['id']}/number")
                break
    return supplier_id, po_id, account_id


def process_pdf(store, path, extractor):
    with Path(path).open("rb") as stream:
        pdf = stream.read(5_000_001)
    return process_bytes(store, pdf, extractor)


def gmail_correction(db, original_id):
    """Offer one unambiguous, bank-only replacement from archived Gmail intake."""
    original = db.execute("SELECT * FROM invoice_intakes WHERE id=?", (original_id,)).fetchone()
    if not original or original["invoice_id"]:
        return None
    findings = json.loads(original["findings_json"])
    if len(findings)!=1 or findings[0]["code"]!="changed_bank_account":
        return None
    versions = db.execute("""SELECT * FROM invoice_intakes WHERE supplier_id=? AND number=? AND id<>?
        ORDER BY id""",(original["supplier_id"],original["number"],original_id)).fetchall()
    if len(versions)!=1:
        return None
    new, = versions
    flags=json.loads(new["findings_json"])
    if (new["id"]<=original_id or new["invoice_id"] or len(flags)!=1 or flags[0]["code"]!="duplicate_invoice"
            or flags[0].get("reference")!=f"invoice_intakes/{original_id}/number"):
        return None
    old_data,current=(json.loads(r["extracted_json"]) for r in (original,new))
    if ({k:v for k,v in old_data.items() if k!="iban"}!={k:v for k,v in current.items() if k!="iban"}
            or _iban(old_data["iban"])==_iban(current["iban"])):
        return None
    accounts=db.execute("SELECT * FROM active_bank_accounts WHERE supplier_id=?",(original["supplier_id"],))
    matches=[r for r in accounts if _iban(r["destination"])==_iban(current["iban"])
             and _text(r["beneficiary"]).casefold()==_text(current["beneficiary"]).casefold()]
    if len(matches)!=1 or matches[0]["id"] not in findings[0]["expected"]:
        return None
    sources=[]
    for r in (original,new):
        mail=db.execute("""SELECT p.filename,p.message_id,m.discovered_at FROM gmail_parts p
            JOIN gmail_messages m ON m.id=p.message_id WHERE p.intake_id=? AND p.completed=1 AND p.digest=?
            ORDER BY p.id LIMIT 1""",(r["id"],r["sha256"])).fetchone()
        if not mail or hashlib.sha256(r["pdf"]).hexdigest()!=r["sha256"]:
            return None
        sources.append(dict(mail))
    return dict(id=new["id"],original_digest=original["sha256"],digest=new["sha256"],
                suffix=current["iban"][-4:],sources=sources)


def link_received_correction(store, original_id, replacement_id, reviewer, source):
    """Revalidate a corrected PDF that Gmail already retained as a duplicate identity."""
    from .database import WorkflowError
    from .investigation import assess, investigate, decide

    with store._write() as db:
        original = db.execute("SELECT * FROM invoice_intakes WHERE id=?", (original_id,)).fetchone()
        received = db.execute("SELECT * FROM invoice_intakes WHERE id=?", (replacement_id,)).fetchone()
        if (not original or not received or original["invoice_id"] or received["invoice_id"] or not source or not reviewer
                or db.execute("SELECT 1 FROM invoice_corrections WHERE original=? OR replacement=?",
                              (original_id,replacement_id)).fetchone()):
            raise WorkflowError("This document already belongs to an invoice or correction.")
        old_findings = json.loads(original["findings_json"])
        findings = json.loads(received["findings_json"])
        previous, new = (json.loads(r["extracted_json"]) for r in (original,received))
        if ({f["code"] for f in old_findings} != {"changed_bank_account"} or len(findings)!=1
                or findings[0].get("reference")!=f"invoice_intakes/{original_id}/number"
                or findings[0]["code"]!="duplicate_invoice" or original["supplier_id"]!=received["supplier_id"]
                or any(previous[k]!=new[k] for k in previous if k!="iban")):
            raise WorkflowError("The existing document is not a bank-only correction of this invoice.")
        if not db.execute("SELECT 1 FROM intake_context WHERE intake_id=?", (replacement_id,)).fetchone():
            raise WorkflowError("The corrected document requires purchasing evidence.")
        db.execute("INSERT INTO invoice_corrections(original,replacement,reviewer,source) VALUES (?,?,?,?)",
                   (original_id,replacement_id,reviewer,source))
        case = assess(db,replacement_id)
        if case["issues"] or not case["account"] or case["account"]["id"] not in old_findings[0]["expected"]:
            raise WorkflowError("The corrected document did not pass current controls.")
        investigation = investigate(store,replacement_id,None)
        decide(store,investigation,"accept",reviewer,"Validated bank-only correction: "+source,{})
        store._record("intake",original_id,"invoice.correction_received",reviewer,replacement=replacement_id,source=source)
        store._record("intake",replacement_id,"invoice.correction_validated",reviewer,original=original_id)
        return replacement_id


def process_bytes(store, pdf, extractor, repository=None, *, correction=None, reviewer=None, source=None):
    from .database import WorkflowError
    from .repository import discover, cache, flag_documents, cite_documents
    from .history import comparable
    if not pdf.startswith(b"%PDF-") or len(pdf) > 5_000_000:
        raise ExtractionError("expected an invoice PDF of at most 5 MB")
    digest = hashlib.sha256(pdf).hexdigest()
    lookup = "SELECT id FROM invoice_intakes WHERE sha256=?"
    prior = store.connection.execute(lookup, (digest,)).fetchone()
    if prior:
        if correction is not None:
            return link_received_correction(store,correction,prior["id"],reviewer,source)
        return prior["id"]
    try:
        reader = PdfReader(BytesIO(pdf))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 20:
            raise ValueError
        pages = [_text(page.extract_text()) for page in reader.pages]
    except Exception:
        raise ExtractionError("unreadable, encrypted, or oversized invoice PDF") from None
    data = validate_shape(extractor.extract(pdf))
    review = Review(data, pages)
    amounts, quantities = review.arithmetic()
    number = (data["invoice_number"] or "").strip().upper()
    docs = discover(repository, review.data) if repository is not None else None
    with store._write() as db:
        prior = db.execute(lookup, (digest,)).fetchone()
        if prior:
            if correction is not None:
                return link_received_correction(store,correction,prior["id"],reviewer,source)
            return prior["id"]
        if docs is not None:
            matches = [r["id"] for r in db.execute("SELECT id,name FROM suppliers")
                       if _text(r["name"]).casefold() == _text(data["supplier"]).casefold()]
            cache(db, docs, matches[0] if len(matches) == 1 else None)
            flag_documents(review, docs)
        if correction is not None:
            original = db.execute("SELECT * FROM invoice_intakes WHERE id=?", (correction,)).fetchone()
            if (not original or original["invoice_id"] or not reviewer or not source or
                    db.execute("SELECT 1 FROM invoice_corrections WHERE original=?", (correction,)).fetchone()):
                raise WorkflowError("Select an open bank discrepancy.")
            codes = {f["code"] for f in json.loads(original["findings_json"])}
            previous = json.loads(original["extracted_json"])
            if codes != {"changed_bank_account"} or any(previous[k] != review.data[k] for k in previous if k != "iban"):
                raise WorkflowError("The correction must address only the disputed account on this invoice.")
        supplier_id, po_id, account_id = match_records(db, review, amounts, quantities, number, correction)
        if correction is not None:
            old_refs = json.loads(original["findings_json"])[0]["expected"]
            if review.findings or account_id not in old_refs or supplier_id != original["supplier_id"]:
                raise WorkflowError("Correction did not match the previously verified account and purchasing records.")
        if docs is not None:
            cite_documents(review, docs)
        invoice_id = None
        if not review.findings:
            invoice_id = store._insert_invoice(supplier_id, number, amounts["total"], data["currency"],
                                               "invoice-intake", account_id, po_id)
        key = db.execute("""INSERT INTO invoice_intakes(sha256,pdf,extractor,extracted_json,evidence_json,
                            findings_json,supplier_id,number,invoice_id) VALUES (?,?,?,?,?,?,?,?,?)""",
                         (digest, pdf, extractor.name, json.dumps(review.data), json.dumps(review.evidence),
                          json.dumps(review.findings), supplier_id, number, invoice_id)).lastrowid
        if correction is not None:
            db.execute("INSERT INTO invoice_corrections(original,replacement,reviewer,source) VALUES (?,?,?,?)",
                       (correction,key,reviewer,source))
            store._record("intake",correction,"invoice.correction_received",reviewer,replacement=key,source=source)
            store._record("intake",key,"invoice.correction_validated",reviewer,original=correction)
        if docs is not None:
            history = comparable(db, supplier_id, review.data, docs)
            db.execute("INSERT INTO intake_context VALUES (?,?,?,?)",
                       (key, str(repository.resolve()), json.dumps(docs), json.dumps(history)))
        if docs is not None and supplier_id is None:
            from .onboarding import refresh
            refresh(store,key,"invoice-intake")
        store._record("intake", key, "intake.held" if review.findings else "intake.matched",
                      "invoice-intake", invoice_id=invoice_id, finding_count=len(review.findings))
        return key
