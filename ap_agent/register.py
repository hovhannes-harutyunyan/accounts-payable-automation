"""Read models for the payment register and the AP journal."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")


def berlin_time(stamp):
    if not stamp:
        return "—"
    dt=datetime.fromisoformat(stamp.replace("Z","+00:00"))
    if dt.tzinfo is None:
        dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BERLIN).strftime("%d %b %Y %H:%M:%S %Z")


def reconcile_cost(cost):
    if not cost or any(cost[k+"_minor"] is None for k in ("beneficiary","fee","payer")):
        return "Amounts incomplete"
    if len({cost[k+"_currency"] for k in ("beneficiary","fee","payer")})!=1:
        return "Different currencies"
    return "Amounts match" if cost["beneficiary_minor"]+cost["fee_minor"]==cost["payer_minor"] else "Amount discrepancy"


PAYMENTS = """SELECT p.id,i.number,v.name supplier,a.amount_minor,a.currency,b.destination,b.beneficiary,
    a.approved_by,a.approved_at,a.revision,p.state,s.status,s.transfer_id,s.funding_status,s.provider_updated_at,
    (SELECT max(created_at) FROM audit_logs WHERE entity='payment' AND entity_id=p.id) observed
    FROM payments p JOIN approvals a ON a.id=p.approval_id JOIN invoices i ON i.id=p.invoice_id
    JOIN suppliers v ON v.id=a.supplier_id JOIN bank_accounts b ON b.id=a.account_id
    LEFT JOIN sandbox_transfers s ON s.payment_id=p.id"""


def payments(db, provider):
    result = []
    for row in db.execute(PAYMENTS):
        r=dict(row,provider=provider)
        job = db.execute("SELECT * FROM demo_payment_jobs WHERE payment_id=?", (r["id"],)).fetchone() if provider=="mock" else None
        sandbox = db.execute("SELECT * FROM sandbox_workspace_jobs WHERE payment_id=?", (r["id"],)).fetchone() if provider=="mock" else None
        if sandbox:
            r["provider"]="workspace-sandbox"
        if sandbox and sandbox["attention"]:
            status,action="Needs review",sandbox["attention"]
        elif sandbox and sandbox["started_at"] and r["state"]=="prepared":
            status,action="Dispatch started","Check existing attempt"
        elif job and job["blocked_reason"]:
            status,action="Blocked",job["blocked_reason"]
        elif job and job["reconciled_at"]:
            status,action="Reconciled","View simulated receipt"
        elif r["state"]=="failed":
            status,action="Failed","Review failure"
        elif r["state"]=="uncertain":
            status,action="Outcome uncertain","Reconcile existing attempt"
        elif r["status"]=="PAID":
            status,action="Provider reported paid","Verify settlement evidence"
        elif r["state"]=="prepared":
            status,action="Authorized","Await submission"
        else:
            status,action=r["status"] or "Initiated","Monitor transfer"
        cost=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='transfer_cost_observations'").fetchone():
            cost=db.execute("SELECT * FROM transfer_cost_observations WHERE payment_id=? ORDER BY provider_time DESC,source DESC LIMIT 1",(r["id"],)).fetchone()
        settlement="Mock settlement reconciled" if job and job["reconciled_at"] else "Settlement unconfirmed"
        result.append(dict(r,label=status,action=action,cost=dict(cost) if cost else None,
                           cost_check=reconcile_cost(cost),settlement=settlement))
    return result


LABELS = {"mail.received":"Email attachment received","mail.review_available":"Invoice available for review",
          "mail.processing_failed":"Attachment processing needs attention","exception.investigated":"AI investigation completed","intake.held":"Invoice placed on hold",
          "intake.matched":"Invoice matched and validated","exception.accept":"Exception accepted",
          "exception.reject":"Resolution rejected","exception.clarify":"Clarification requested",
          "sandbox.status_observed":"Provider status recorded","invoice.approved":"Payment authorized",
          "mock.settlement_reconciled":"Mock settlement reconciled","gmail.part_processed":"Invoice attachment processed",
          "invoice.correction_received":"Corrected document received","invoice.correction_validated":"Corrected invoice validated"}


LABELS.update({
    "sandbox.execution_authorized":"Sandbox payment authorized",
    "sandbox.dispatch_started":"Sandbox submission started",
    "sandbox.beneficiary_created":"Sandbox beneficiary registered",
    "sandbox.cost_observed":"Provider amounts recorded",
    "payment.prepared":"Payment attempt prepared",
    "payment.submitting":"Payment submission in progress",
    "payment.reconciled":"Existing payment attempt located",
    "intake.released_for_review":"Invoice released for payment review",
    "clarification.reply_assessed":"Clarification reply assessed",
})


def observation_label(action,details):
    if action=="sandbox.status_observed" and details.get("status"):
        return "Provider reported "+details["status"]+(" · funding "+details["funding_status"] if details.get("funding_status") else "")
    return event_name(action)


def event_name(action):
    return LABELS.get(action,action.replace("."," ").replace("_"," ").capitalize())


def journal(db):
    rows=db.execute("""SELECT l.*, p.id payment_id, CASE WHEN sj.payment_id IS NULL THEN 'mock' ELSE 'workspace-sandbox' END payment_provider, t.id intake_id,t.number,t.findings_json,coalesce(v.name,po.number) related FROM audit_logs l
        LEFT JOIN gmail_parts m ON l.entity='gmail_part' AND m.id=l.entity_id
        LEFT JOIN payments p ON l.entity='payment' AND p.id=l.entity_id
        LEFT JOIN sandbox_workspace_jobs sj ON sj.payment_id=p.id
        LEFT JOIN resolution_memory rm ON l.entity='resolution' AND rm.id=l.entity_id
        LEFT JOIN invoice_intakes t ON t.id=CASE WHEN l.entity='intake' THEN l.entity_id ELSE m.intake_id END
             OR t.invoice_id=CASE WHEN l.entity='invoice' THEN l.entity_id ELSE coalesce(p.invoice_id,rm.invoice_id) END
        LEFT JOIN purchase_orders po ON l.entity='purchase_order' AND po.id=l.entity_id
        LEFT JOIN bank_accounts b ON l.entity='account' AND b.id=l.entity_id
        LEFT JOIN suppliers v ON v.id=CASE WHEN l.entity='supplier' THEN l.entity_id ELSE b.supplier_id END
        ORDER BY l.id DESC""")
    for r in rows:
        name=observation_label(r["action"],json.loads(r["details"]))
        if r["action"]=="intake.held" and any(f["code"]=="changed_bank_account" for f in json.loads(r["findings_json"] or "[]")):
            name="Bank-account mismatch detected"
        yield dict(r,label=name)
