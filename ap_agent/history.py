"""Retrieve observations within the same verified supplier and contract version."""
import json


def comparable(db, supplier, data, documents):
    contract = documents["contract"]
    if not supplier or not contract or documents["errors"]:
        return []
    rows = db.execute("""SELECT t.id,t.number,t.extracted_json,t.findings_json,t.invoice_id,
        r.documents_json,p.state payment_state,s.status provider_status,i.state invoice_state,
        j.payment_id mock_payment, w.payment_id workspace_sandbox
        FROM invoice_intakes t JOIN intake_context r ON r.intake_id=t.id
        LEFT JOIN invoices i ON i.id=t.invoice_id LEFT JOIN payments p ON p.invoice_id=i.id
        LEFT JOIN sandbox_transfers s ON s.payment_id=p.id
        LEFT JOIN demo_payment_jobs j ON j.payment_id=p.id LEFT JOIN sandbox_workspace_jobs w ON w.payment_id=p.id
        WHERE t.supplier_id=? AND t.number<>? ORDER BY t.id DESC""",
        (supplier, (data["invoice_number"] or "").strip().upper()))
    results = []
    skus = {line["sku"] for line in data["lines"]}
    for row in rows:
        old = json.loads(row["extracted_json"])
        docs = json.loads(row["documents_json"])
        if (docs["errors"] or not docs["contract"] or docs["contract"]["sha256"] != contract["sha256"]
                or old["currency"] != data["currency"] or not old["invoice_date"]
                or old["invoice_date"] > (data["invoice_date"] or "")):
            continue
        lines = [{k: line[k] for k in ("sku", "unit_price", "quantity")} for line in old["lines"] if line["sku"] in skus]
        if not lines:
            continue
        decisions = [dict(d) for d in db.execute("""SELECT d.id,d.decision,d.justification FROM
           exception_decisions d JOIN investigations i ON i.id=d.investigation_id WHERE i.intake_id=? ORDER BY d.id""",(row["id"],))]
        approvals = [dict(a) for a in db.execute("""SELECT id,revision,amount_minor,currency,approved_at
                    FROM approvals WHERE invoice_id=? ORDER BY revision""", (row["invoice_id"],))]
        results.append({"intake_id": row["id"], "number": row["number"], "observed_invoice_lines": lines,
                        "original_findings": [f["code"] for f in json.loads(row["findings_json"])],
                        "decisions": decisions, "prior_payment_approvals": approvals, "invoice_state": row["invoice_state"] or "held",
                        "payment_state": row["payment_state"], "provider_status": row["provider_status"]})
        if row["mock_payment"]:
            results[-1]["execution_mode"] = "local mock"
        elif row["workspace_sandbox"]:
            results[-1]["execution_mode"] = "Airwallex sandbox"
        if len(results) == 5:
            break
    return results
