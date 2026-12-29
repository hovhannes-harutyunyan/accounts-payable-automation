"""AP workspace payment controls and a local-only Airwallex response simulator."""
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal

from .airwallex import Airwallex, ProviderError
from .database import WorkflowError
from .investigation import assess, COMMERCIAL

REVIEWER = "Morgan Ellis (demo AP manager)"


def snapshot(invoice):
    fields = ("id", "number", "revision", "supplier_id", "account_id", "beneficiary", "destination",
              "amount_minor", "currency")
    return hashlib.sha256(json.dumps([invoice[k] for k in fields]).encode()).hexdigest()


def validate(store, intake_id, invoice):
    db = store.connection
    if not db.execute("SELECT 1 FROM intake_context WHERE intake_id=?", (intake_id,)).fetchone():
        raise WorkflowError("Purchasing document evidence is required.")
    case = assess(db, intake_id, linked_invoice=invoice["id"])
    if (not case["account"] or case["account"]["id"] != invoice["account_id"]
            or any(case[k] != invoice[k] for k in ("supplier_id","po_id","number","amount_minor","currency"))):
        raise WorkflowError("Current source or verified payment details differ from this instruction.")
    if case["issues"] or case["original_hold_codes"]:
        approved = db.execute("""SELECT i.case_json,d.evidence_json,s.investigation_id FROM investigations i JOIN exception_decisions d
            ON d.investigation_id=i.id LEFT JOIN commercial_review_snapshots s ON s.investigation_id=i.id WHERE i.intake_id=? AND d.decision='accept' ORDER BY i.id DESC LIMIT 1""",
            (intake_id,)).fetchone()
        if (not approved or json.loads(approved[0]) != case
                or any(issue["code"] not in COMMERCIAL for issue in case["issues"])):
            raise WorkflowError("Current financial controls require a new exception review.")
        if approved[2] is not None and case["issues"]:
            from .commercial import required_basis
            if json.loads(approved[1]) != required_basis(db,case):
                raise WorkflowError("Purchasing evidence changed after exception approval.")


# Fingerprint of the single verified Day 5 instruction, including revision and routing.
NL101_INSTRUCTION = "1d35b32fe9f316ead40c27fc693796d0268b59922e194ed1bc5feaa44eeed814"


def authorize(store, intake_id, displayed, *, sandbox=False):
    with store._write() as db:
        row = db.execute("SELECT invoice_id FROM invoice_intakes WHERE id=?", (intake_id,)).fetchone()
        if not row or not row[0]:
            raise WorkflowError("Resolve this intake before payment approval.")
        invoice = store.invoice(row[0])
        if invoice["state"] not in {"review", "ready"} or displayed != snapshot(invoice):
            raise WorkflowError("This instruction is stale or already authorized. Refresh the invoice.")
        if sandbox and displayed != NL101_INSTRUCTION:
            raise WorkflowError("This revision is outside the sandbox acceptance test.")
        validate(store, intake_id, invoice)
        if invoice["state"] == "review":
            store.review_invoice(invoice["id"], invoice["revision"], "ready", REVIEWER)
        store.approve_invoice(invoice["id"], invoice["revision"], REVIEWER)
        payment = store.prepare_payment(invoice["id"], "AP workspace")
        if sandbox:
            db.execute("INSERT INTO sandbox_workspace_jobs(payment_id,intake_id,instruction_hash) VALUES (?,?,?)",
                       (payment,intake_id,displayed))
            store._record("payment", payment, "sandbox.execution_authorized", REVIEWER, instruction_hash=displayed)
            return payment
        db.execute("INSERT INTO demo_payment_jobs(payment_id,intake_id) VALUES (?,?)", (payment,intake_id))
        store._record("payment", payment, "mock.execution_queued", REVIEWER)
        return payment


def mock_receipt(row):
    return {"id": "MOCK-"+row["idempotency_key"], "request_id": row["idempotency_key"],
            "reference": row["number"], "transfer_currency": row["currency"], "amount_minor": row["amount_minor"],
            "beneficiary": {"bank_details": {"account_name": row["beneficiary"], "iban": row["destination"]}}}


def observe(store, instruction, receipt, status):
    response = dict(receipt, transfer_amount=Decimal(receipt["amount_minor"]).scaleb(-2),
                    status=status, funding={"status":"FUNDED" if status != "SCHEDULED" else "PROCESSING"},
                    updated_at=datetime.now(timezone.utc).isoformat())
    Airwallex._observe(store, instruction, response)


def tick(store, payment, *, next_status=None):
    """Advance one local observation. An uncertain attempt is only looked up by its original key."""
    with store._write() as db:
        job = db.execute("SELECT * FROM demo_payment_jobs WHERE payment_id=?", (payment,)).fetchone()
        if not job or job["reconciled_at"] or job["blocked_reason"]:
            return
        row = store.sandbox_instruction(payment)
        if row["state"] == "failed":
            return
        if row["state"] == "prepared":
            invoice_id = db.execute("SELECT invoice_id FROM payments WHERE id=?", (payment,)).fetchone()[0]
            validate(store, job["intake_id"], store.invoice(invoice_id))
            store.claim_sandbox_transfer(payment, "MOCK-BENEFICIARY-"+str(store.invoice(invoice_id)["account_id"]))
            receipt = mock_receipt(row)
            db.execute("UPDATE demo_payment_jobs SET receipt_json=? WHERE payment_id=?", (json.dumps(receipt),payment))
            if next_status == "uncertain":
                store.mark_sandbox_uncertain(payment)
                return
            observe(store, row, receipt, "SCHEDULED")
            return
        if not job["receipt_json"]:
            raise WorkflowError("Awaiting evidence for the original attempt.")
        receipt = json.loads(job["receipt_json"])
        if row["status"] == "PAID":
            # Compare the independent stored mock transfer receipt with the immutable instruction.
            observe(store, row, receipt, "PAID")
            store._advance_payment(payment, "succeeded", "mock reconciliation")
            db.execute("UPDATE demo_payment_jobs SET reconciled_at=CURRENT_TIMESTAMP WHERE payment_id=?", (payment,))
            store._record("payment", payment, "mock.settlement_reconciled", "mock reconciliation",
                          transfer_id=receipt["id"])
        else:
            status = next_status or {None:"SCHEDULED", "SCHEDULED":"PROCESSING","PROCESSING":"PAID"}.get(row["status"])
            if status not in {"SCHEDULED","PROCESSING","PAID","FAILED"}:
                raise WorkflowError("Unexpected mock provider status.")
            observe(store, row, receipt, status)


def monitor(store):
    jobs = store.connection.execute("""SELECT j.payment_id FROM demo_payment_jobs j JOIN payments p
        ON p.id=j.payment_id WHERE j.blocked_reason IS NULL AND j.reconciled_at IS NULL AND p.state<>'failed'""")
    for job in jobs.fetchall():
        try:
            tick(store, job[0])
        except (WorkflowError, ProviderError) as error:
            with store._write() as db:
                db.execute("UPDATE demo_payment_jobs SET blocked_reason=? WHERE payment_id=?", (str(error),job[0]))
                store._record("payment", job[0], "mock.execution_blocked", "financial controls")

def monitor_sandbox(store, factory=Airwallex):
    """Consume the explicit sandbox authorization once. Subsequent work is lookup only."""
    db=store.connection
    jobs=db.execute("""SELECT j.*,p.invoice_id,p.state,s.beneficiary_id FROM sandbox_workspace_jobs j
        JOIN payments p ON p.id=j.payment_id LEFT JOIN sandbox_transfers s ON s.payment_id=p.id
        WHERE p.state NOT IN ('failed','succeeded') AND (j.started_at IS NULL OR
        (s.beneficiary_id IS NOT NULL AND (last_lookup_at IS NULL OR last_lookup_at < datetime('now','-60 seconds'))))""").fetchall()
    for job in jobs:
        key=job["payment_id"]
        def check():
            invoice=store.invoice(job["invoice_id"])
            if (invoice["state"]!="paying" or snapshot(invoice)!=NL101_INSTRUCTION
                    or job["instruction_hash"]!=NL101_INSTRUCTION):
                raise WorkflowError("Sandbox instruction no longer matches authorization.")
            validate(store,job["intake_id"],invoice)
            return store.sandbox_instruction(key)
        try:
            client=factory()
            if job["started_at"] is None:
                with store._write():
                    if not db.execute("UPDATE sandbox_workspace_jobs SET started_at=CURRENT_TIMESTAMP WHERE payment_id=? AND started_at IS NULL",(key,)).rowcount:
                        continue
                    store._record("payment",key,"sandbox.dispatch_started","AP workspace")
                row=check()
                client.login()
                client._submit_approved(store,row,check)
            else:
                db.execute("UPDATE sandbox_workspace_jobs SET last_lookup_at=CURRENT_TIMESTAMP WHERE payment_id=?",(key,))
                client.login()
                client.reconcile(store,key)
            db.execute("UPDATE sandbox_workspace_jobs SET attention=NULL WHERE payment_id=?",(key,))
        except (WorkflowError,ProviderError) as err:
            with store._write():
                if db.execute("UPDATE sandbox_workspace_jobs SET attention=? WHERE payment_id=? AND attention IS NOT ?",(str(err),key,str(err))).rowcount:
                    store._record("payment",key,"sandbox.review_required","AP workspace",reason=str(err))
