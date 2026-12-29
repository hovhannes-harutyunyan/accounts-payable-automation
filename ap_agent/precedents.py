"""Issue-scoped, advisory history from immutable human decision snapshots."""
import json
import re

from .business_review import business_issues, money


def issue_profiles(case, data):
    orders = {line["sku"]: line for line in case["order_lines"]}
    contract_prices = json.loads(case["contract"]["prices_json"])
    profiles = {}
    for group in business_issues(case, data)[0]:
        if group["title"] not in ("Price discrepancy", "Quantity discrepancy"):
            continue
        finding = next(i for i in case["issues"] if i["id"] == group["key"])
        field = finding["fields"][0]
        line = data["lines"][int(field.split("[")[1].split("]")[0])]
        sku = line["sku"]
        order = orders.get(sku)
        if not order or sku not in contract_prices:
            continue
        price = group["title"] == "Price discrepancy"
        actual = group.get("observed_price" if price else "observed_quantity")
        if actual is None:
            continue
        # A group may compare against both PO and contract. Preserve each
        # reference's baseline and direction independently, including mixed signs.
        comparisons = []
        for i in case["issues"]:
            if i["id"] in group["issues"]:
                expected = i["expected"]
                comparisons.append((i["code"], expected, (actual>expected)-(actual<expected)))
        key = (sku,group["title"],order["unit_minor"],contract_prices[sku],tuple(sorted(comparisons)))
        profiles[key] = dict(group, sku=sku, actual=actual, units=line["quantity"],
                             expected=order["unit_minor"] if price else order["quantity"])
    return profiles


def same_terms(case, prior):
    def contract_hash(c):
        return ((c.get("source_documents") or {}).get("contract") or {}).get("sha256")
    return (prior["supplier_id"] == case["supplier_id"] and prior["currency"] == case["currency"]
            and prior["contract"] == case["contract"] and contract_hash(prior) == contract_hash(case))


def cited_documents(old, ids, bases):
    docs = []
    for reply in old.get("reply_evidence", []):
        for ident in ids:
            assessment = reply["assessment"].get(ident,{})
            for c in assessment.get("citations",[]):
                match = re.fullmatch(r"Attachment (\d+) \(.+\) p\.(\d+)", c["source"])
                basis = bases[ident]
                if (not match or not basis.startswith("Reviewed evidence:") or not c["quote"]
                        or f'Reply {reply["reply_id"]}, ' not in basis
                        or c["source"] not in basis or c["quote"] not in basis):
                    continue
                doc = dict(reply=reply["reply_id"], attachment=int(match[1]), page=int(match[2]),
                           label=c["document_ref"] or c["source"], quote=c["quote"])
                if doc not in docs:
                    docs.append(doc)
    return docs


def precedents(db, case):
    if not case["issues"] or not case["contract"]:
        return []
    data = db.execute("SELECT extracted_json FROM invoice_intakes WHERE id=?", (case["intake_id"],)).fetchone()
    if not data:
        return []
    current = issue_profiles(case,json.loads(data[0]))
    if not current:
        return []
    rows = db.execute("""SELECT d.*, cs.requirements_json, v.case_json, t.extracted_json, m.id memory_id
        FROM exception_decisions d JOIN investigations v ON v.id=d.investigation_id
        JOIN invoice_intakes t ON t.id=v.intake_id
        LEFT JOIN commercial_review_snapshots cs ON cs.investigation_id=v.id
        LEFT JOIN precedent_context p ON p.decision_id=d.id
        LEFT JOIN resolution_memory m ON m.id=p.memory_id AND m.invoice_id=t.invoice_id
        WHERE t.supplier_id=? AND (d.decision='reject' OR (d.decision='accept' AND m.id IS NOT NULL))
        ORDER BY d.id DESC""",(case["supplier_id"],))
    blocked = set()
    counts = dict.fromkeys(current,0)
    results = []
    for row in rows:
        old = json.loads(row["case_json"])
        if not same_terms(case,old):
            continue
        prior = issue_profiles(old,json.loads(row["extracted_json"]))
        if row["decision"]=="reject":
            blocked.update(prior)
            continue
        if old["intake_id"]==case["intake_id"]:
            continue
        bases = json.loads(row["evidence_json"])
        matches, eligible = [], []
        for signature,g in current.items():
            if signature not in prior or signature in blocked or counts[signature]>=3:
                continue
            h = prior[signature]
            if not all(isinstance(bases.get(i),str) and bases[i].strip() for i in h["issues"]):
                continue
            price = g["title"]=="Price discrepancy"
            def value(n):
                return money(n,case["currency"]) if price else f"{n} units"
            comparison = (f'{case["supplier_name"]} · {case["contract"]["number"]} · {g["sku"]}. '
                          f'Prior invoice {value(h["actual"])} against {value(h["expected"])} ordered; '
                          f'current invoice {value(g["actual"])} against {value(g["expected"])} ordered.')
            if price:
                comparison += f' Contract rate {money(signature[3],case["currency"])} per unit. Quantities: {h["units"]} prior, {g["units"]} current.'
            need = (f'Obtain dated buyer pricing approval or an amendment covering {case["number"]}, {case["po_number"]}, '
                    f'{g["units"]} units at {value(g["actual"])} each.' if price else
                    f'Obtain the buyer order amendment and receipt for {value(g["actual"])} on {case["po_number"]}.')
            documents=cited_documents(old,h["issues"],bases)
            if row["requirements_json"]:
                documents=[d for g0 in json.loads(row["requirements_json"]) if g0["key"]==h["key"] for d in g0.get("documents",[])]
            matches.append(dict(group_key=g["key"],title=g["title"],comparison=comparison,need=need,
                                bases=list(dict.fromkeys(bases[i] for i in h["issues"])),
                                documents=documents))
            eligible.extend(g["issues"])
            counts[signature]+=1
        if not matches:
            continue
        if (old["match_key"]==case["match_key"] and len(matches)==len(current) and prior.keys()==current.keys()
                and all(i["code"] in {"quantity_mismatch","order_price_mismatch","contract_price_mismatch","order_total_mismatch"} for i in case["issues"])):
            eligible.extend(i["id"] for i in case["issues"] if i["code"]=="order_total_mismatch")
        results.append(dict(id=row["memory_id"],prior_invoice=old["number"],prior_po=old["po_number"],
            prior_amount_minor=old["amount_minor"],prior_intake=old["intake_id"],decision_id=row["id"],
            reviewed_resolution=row["justification"],prior_reviewer=row["reviewer"],prior_decided_at=row["created_at"],
            eligible_findings=eligible,matches=matches,
            applicability=f'The recorded approval covers {old["number"]} only. {case["number"]} requires current evidence and a fresh human decision.'))
    return results
