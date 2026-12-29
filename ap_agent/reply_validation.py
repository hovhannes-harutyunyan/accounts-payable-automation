"""Resolve model-selected page lines to original evidence and screen commercial claims."""
import re
from decimal import Decimal

from .business_review import business_issues
from .extraction import _object


def response_schema(case, sources):
    string = {"type": "string"}
    line = {"type": "integer"}
    cite = _object({"source": {"type":"string", "enum":list(sources)}, "document_ref":string,
                    "first_line":line, "last_line":line})
    assessment = _object({"assessment":{"type":"string","enum":["resolved","unresolved","further information required"]},
                          "citations":{"type":"array","items":cite}, "proposal":string,
                          "proposed_records":{"type":"array","items":_object({
                              "document":string,"kind":string,"invoice":string,"order":string,"sku":string,
                              "currency":string,"rate":string,"quantity":string,"net_cap":string,
                              "issued":string,"effective":string,"expiry":string,"condition":string,
                              "claimed_authority":string,"outstanding":string,"citation":cite})},
                          "prerequisites":{"type":"array","items":_object({"requirement":string,
                              "status":{"type":"string","enum":["unmet","uncertain","satisfied"]},
                              "evidence":cite})}})
    _, bridge = business_issues(case, case["invoice_data"])
    return {i["id"]:assessment for i in case["issues"] if not bridge or i["id"] != bridge["id"]}


def source_span(content, quote):
    """Find a legacy free-text quote allowing only inter-word whitespace to differ."""
    tokens = quote.split()
    if not tokens or len(quote)>4000:
        return None
    pattern = r"\s+".join(re.escape(token) for token in tokens)
    hit = re.search(r"(?<!\w)" + pattern + r"(?!\w)", content)
    return hit.span() if hit else None


def contains(text, value):
    return bool(value and re.search(r"(?<![\w-])"+re.escape(value)+r"(?![\w-])", text, re.I))


def verified_citation(raw, sources):
    label, ref = raw["source"], raw["document_ref"].strip()
    content = sources.get(label, "")
    lines = content.splitlines(keepends=True)
    first, last = raw["first_line"], raw["last_line"]
    if (type(first) is not int or type(last) is not int or not 1<=first<=last<=len(lines)
            or last-first>=12):
        raise ValueError("Invalid cited source or line range.")
    start = sum(map(len,lines[:first-1]))
    excerpt = "".join(lines[first-1:last]).rstrip("\r\n")
    if not excerpt.strip():
        raise ValueError("Cited lines contain no evidence.")
    if ref and not contains(content,ref):
        raise ValueError("Document reference does not occur on the cited page.")
    return dict(source=label, document_ref=ref, first_line=first, last_line=last,
                start=start, end=start+len(excerpt), quote=excerpt)


def commercial_checks(case, issue, sources, citations, rejected):
    index = int(issue["fields"][0].split("[")[1].split("]")[0])
    line = case["invoice_data"]["lines"][index]
    is_quantity = issue["code"]=="quantity_mismatch"
    reasons = []
    applicable = set()
    authority = r"(?:receiv\w*|order\w*|deliver\w*)" if is_quantity else r"(?:approv\w*|authori[sz]\w*|agree\w*)"
    for label, text in sources.items():
        page = " ".join(text.split())
        if not contains(page,case["number"]) or not any(contains(page,line[x]) for x in ("sku","description")):
            continue
        applicable.add(label)
        if re.search(r"\b(?:not|never)\s+(?:been\s+)?"+authority+r"\b|\b(?:approval|authorization|receipt|order) (?:was )?(?:denied|revoked|cancelled)\b",page,re.I):
            reasons.append("Conflicting evidence in "+label)
        if is_quantity:
            receipts = re.findall(r"\breceived (?:only |all )?(\d+)\b",page,re.I)
            if any(int(n)!=int(line["quantity"]) for n in receipts):
                reasons.append("Receipt count requires reconciliation in "+label)
        else:
            rates = re.findall(r"\b(?:approved|authorized|agreed)\s+(?:EUR|GBP|USD|€|£|\$)\s*(\d+(?:[.,]\d{1,2})?)",page,re.I)
            if any(Decimal(n.replace(",","."))!=Decimal(line["unit_price"]) for n in rates):
                reasons.append("Approved price differs in "+label)
    for c in citations:
        if c["source"] not in applicable:
            rejected.append(dict(c,reason="Source does not identify this invoice and line."))
    scoped = [c for c in citations if c["source"] in applicable]
    if not scoped:
        return scoped, reasons+["No cited source identifies this invoice and line."]
    quotes = " ".join(" ".join(c["quote"].lower().split()) for c in scoped)
    if re.search(r"\b(not|never|denied|rejected|unapproved|revoked|incorrect|cancelled)\b",quotes):
        reasons.append("Cited language disputes or qualifies the instruction.")
    qty = r"(?<![\d.,])"+re.escape(line["quantity"])+r"(?![\d.,]\d|\d)"
    if is_quantity:
        if not (re.search(qty,quotes) and re.search(r"\b(received|accepted delivery)\b",quotes)
                and re.search(r"\b(ordered|purchased)\b",quotes)):
            reasons.append("Order confirmation and receipt for the invoiced quantity are required.")
    else:
        price = re.escape(format(Decimal(line["unit_price"]),".2f")).replace(r"\.",r"[.,]")
        if not (re.search(r"\b(approved|authorized|authorised|amended|agreed)\b",quotes)
                and re.search(r"(?<![\d.])"+price+r"(?!\d)",quotes) and re.search(qty,quotes)):
            reasons.append("Approval must cover the invoiced unit price and quantity.")
    return scoped, reasons


def validate(case, sources, output, role):
    issues = case["issues"]
    groups, bridge = business_issues(case,case["invoice_data"])
    if set(output)!={i["id"] for i in issues if not bridge or i["id"]!=bridge["id"]}:
        raise ValueError("Assessment does not cover every finding.")
    results = {}
    for issue in issues:
        ident = issue["id"]
        if bridge and ident==bridge["id"]:
            continue
        response = output[ident]
        reasons, citations, rejected = [], [], []
        status = response["assessment"]
        if status not in ("resolved","unresolved","further information required"):
            raise ValueError("Unknown evidence status.")
        for raw in response["citations"]:
            try:
                cite = verified_citation(raw,sources)
            except ValueError as error:
                reasons.append(str(error))
                rejected.append(dict(raw,reason=str(error)))
                continue
            if cite not in citations:
                citations.append(cite)
        if role!="buyer":
            reasons.append("Independent buyer confirmation required.")
        if issue["code"] not in {"order_price_mismatch","contract_price_mismatch","quantity_mismatch"}:
            reasons.append("Independent review is required for this control.")
        if status=="resolved" and not reasons:
            citations, reasons = commercial_checks(case,issue,sources,citations,rejected)
        proposed=[]
        for entry in response.get("proposed_records",[]):
            try:
                source=verified_citation(entry["citation"],sources)
            except (ValueError,TypeError,KeyError):
                continue
            proposed.append(dict(entry,citation=source))
        conditions = []
        for condition in response.get("prerequisites", []):
            try:
                evidence = verified_citation(condition["evidence"],sources)
            except (KeyError, ValueError, TypeError):
                evidence = None
            conditions.append(dict(requirement=condition["requirement"],status=condition["status"],evidence=evidence))
            if condition["status"]!="satisfied" or evidence is None:
                reasons.append("Outstanding requirement: "+condition["requirement"])
        if issue["code"] in {"changed_bank_account","beneficiary_mismatch","conflicting_pdf_account"}:
            reasons=["Use a previously trusted supplier contact and independently verify through the supplier-master process."]
        if status=="resolved" and any(re.search(r"\b(?:only if|subject to|conditional|pending inspection|unless|contingent)\b",s,re.I) for s in sources.values()):
            reasons.append("Conditional evidence requires independent verification of completion.")
        supported = status=="resolved" and not reasons
        first = citations[0] if citations else {}
        results[ident] = dict(assessment="further information required" if reasons else status,
            model_assessment=status,proposed_records=proposed,requirements=conditions,rejected_citations=rejected,validation=reasons,supported=supported,citations=citations,
            source=first.get("source",""),quote=first.get("quote",""),code=issue["code"],fields=issue["fields"],
            proposal="Review the cited evidence and its authority." if supported else
                     (" ".join(reasons) if reasons else response["proposal"]))
    if bridge:
        original = next(i for i in issues if i["id"]==bridge["id"])
        children = [results[i] for g in groups for i in g["issues"]]
        supported = all(x["supported"] for x in children)
        cites = []
        for child in children:
            for c in child["citations"]:
                if c not in cites:
                    cites.append(c)
        results[bridge["id"]] = dict(code=original["code"],fields=original["fields"],validation=[],
            basis="deterministic variance reconciliation",supported=supported,
            assessment="resolved" if supported else "further information required",citations=cites,
            source=cites[0]["source"] if cites else "",quote=cites[0]["quote"] if cites else "",
            proposal=f'{bridge["net"]} net plus {bridge["vat"]} VAT explains {bridge["gross"]} gross. '
                     + ("Review the supporting line evidence." if supported else "Resolve the outstanding evidence."))
    return results
