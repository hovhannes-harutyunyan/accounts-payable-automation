"""Business-level presentation of the underlying invoice findings."""
import json
import re
from datetime import date, datetime, timezone
from .database import WorkflowError
from .intake import _minor


def money(value, currency):
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(currency, currency + " ")
    return f"{'-' if value < 0 else ''}{symbol}{abs(value)//100:,}.{abs(value)%100:02d}"


def reasoning_amounts(case):
    """Explicit major/minor representations for advice prompts only."""
    currency=case["currency"]
    def display(value):
        return f"{currency} {value//100}.{value%100:02d} ({value} cents)"
    context=dict(case)
    context["order_lines"]=[dict(line,unit_price_display=display(line["unit_minor"])) for line in case["order_lines"]]
    context["issues"]=[dict(i,expected_amount_display=display(i["expected"])) if i["code"] in
        {"order_price_mismatch","contract_price_mismatch","order_total_mismatch"} else i for i in case["issues"]]
    if isinstance(case.get("amount_minor"),int):
        context["invoice_total_display"]=display(case["amount_minor"])
    return context


def local_time(value):
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%d %b %Y %H:%M %z")
    except ValueError:
        return value


def urgency(due):
    try:
        days = (date.fromisoformat(due) - date.today()).days
    except (TypeError, ValueError):
        return "Date unavailable"
    if days < 0:
        return f"{-days} days overdue"
    if days == 0:
        return "Due today"
    return f"Due in {days} days"


def business_issues(case, data):
    groups = {}
    gross_issue = None
    orders = {line["sku"]: line for line in case.get("order_lines", [])}
    currency = case.get("currency") or ""
    for issue in case.get("issues", []):
        code, field = issue["code"], issue["fields"][0]
        if code == "order_total_mismatch":
            gross_issue = issue
            continue
        entry = groups.setdefault(field, {"key": issue["id"], "issues": [], "facts": [], "net": None,
                                          "title": code.replace("_", " ").capitalize()})
        entry["issues"].append(issue["id"])
        if code in {"contract_price_mismatch", "order_price_mismatch", "quantity_mismatch"}:
            line = data["lines"][int(field.split("[")[1].split("]")[0])]
            ordered = orders.get(line["sku"], {})
            price = _minor(line["unit_price"])
            qty = int(line["quantity"]) if (line["quantity"] or "").isdigit() else None
            entry["item"] = line["description"] or line["sku"]
            if code == "quantity_mismatch" and ordered and qty is not None:
                entry.update(title="Quantity discrepancy", net=(qty-ordered["quantity"])*ordered["unit_minor"])
                entry["observed_quantity"]=qty
                entry["facts"].append(f'{qty} units invoiced; {ordered["quantity"]} ordered at {money(ordered["unit_minor"],currency)} per unit.')
            elif price is not None:
                source = "PO" if code == "order_price_mismatch" else "Contract"
                entry.update(title="Price discrepancy", observed_price=price)
                entry["facts"].append(f'{source} price {money(issue["expected"],currency)} per unit; invoiced {money(price,currency)} for {qty} units.')
                if ordered and qty is not None:
                    entry["net"] = (price-ordered["unit_minor"])*qty
    bridge = None
    if gross_issue:
        total = case.get("amount_minor")
        gross = total-gross_issue["expected"] if total is not None else None
        po_net = sum(l["quantity"]*l["unit_minor"] for l in orders.values())
        amounts = [_minor(data.get(k)) for k in ("subtotal","tax","total")]
        if groups and orders and None not in amounts and all(g["net"] is not None for g in groups.values()):
            net = sum(g["net"] for g in groups.values())
            vat = amounts[1] - (gross_issue["expected"]-po_net)
            if amounts[0]-po_net == net and net+vat == gross and amounts[0]+amounts[1]==total:
                bridge = dict(net=money(net,currency), vat=money(vat,currency), gross=money(gross,currency), id=gross_issue["id"])
        if not bridge:
            groups["total"] = dict(key=gross_issue["id"],issues=[gross_issue["id"]],facts=[],net=None,title="Order total discrepancy")
    return list(groups.values()), bridge


def issue_evidence(groups, replies):
    for group in groups:
        cites = {}
        approved = set()
        partial = False
        for reply in replies:  # latest first, one assessment per finding
            for ident, a in json.loads(reply["analysis_json"] or "{}").items():
                if ident not in reply.get("applicable",group["issues"]):
                    continue
                if ident not in group["issues"] or ident in cites:
                    continue
                if "supported" in a:
                    cites[ident]=" / ".join(
                        f'Reply {reply["id"]}, {c["document_ref"] or "Reply evidence"} · {c["source"]}: {c["quote"]}'
                        for c in a["citations"])
                    if a["supported"] and reply["role"]=="buyer":
                        approved.add(ident)
                    elif a["citations"] and a["assessment"]=="further information required":
                        partial=True
                    continue
                cites[ident] = f'Reply {reply["id"]}, {a["source"]}: {a["quote"]}' if a["quote"] else ""
                # A quoted identifier or price copied from the disputed invoice cannot
                # substantiate a change. The reviewer still verifies authority and scope.
                quote = a["quote"].casefold()
                approval_words = (r"\b(approved|authorized|authorised|amended|agreed)\b" if group["title"]=="Price discrepancy"
                                  else r"\b(received|accepted delivery)\b")
                substantive = re.search(approval_words,quote) and re.search(r"\d",quote)
                if "observed_price" in group:
                    amount = group["observed_price"]
                    numeral = f"{amount//100}.{amount%100:02d}"
                    substantive = substantive and re.search(r"(?<![\d.])"+re.escape(numeral)+r"(?!\d)",quote.replace(",","."))
                if "observed_quantity" in group:
                    substantive = substantive and re.search(r"\b"+str(group["observed_quantity"])+r"\b",quote)
                if re.search(r"\b(not|never|denied|rejected|unapproved)\b", quote):
                    substantive = False
                if a["quote"] and reply["role"]=="buyer" and a["assessment"]!="unresolved" and len(quote.split())>=4:
                    partial = True
                if substantive and a["assessment"]=="resolved" and reply["role"]=="buyer":
                    approved.add(ident)
        group["citations"] = list(dict.fromkeys(filter(None,cites.values())))
        group["supported"] = approved == set(group["issues"])
        group["status"] = "Evidence supported · awaiting human decision" if group["supported"] else ("Partially resolved" if partial else "Unresolved")


def decision_basis(groups, bridge, form):
    fields = {}
    for group in groups:
        choice = form.get("resolution_"+group["key"])
        if choice == "evidence" and group["supported"]:
            basis = "Reviewed evidence: " + " / ".join(group["citations"])
        else:
            raise WorkflowError("Document authorization or review sufficient supporting evidence for each issue.")
        fields.update(dict.fromkeys(group["issues"], basis))
    if bridge:
        fields[bridge["id"]] = f'Reconciled {bridge["gross"]} gross from reviewed issues: ' + " / ".join(dict.fromkeys(fields.values()))
    return fields
