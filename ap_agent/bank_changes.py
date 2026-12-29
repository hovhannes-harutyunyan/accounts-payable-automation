"""Separate demo reviewer actions for proposing, verifying and activating bank instructions."""
import hashlib
import json
import re

from .database import WorkflowError
from .workspace_payments import REVIEWER

DEMO_METHOD = "Simulated independent verification (demo)"
METHODS = ("Callback to supplier-master phone", "Independent bank verification portal")


def propose(store, intake, beneficiary, iban, replaces=None):
    iban = "".join(iban.split()).upper()
    beneficiary = beneficiary.strip()
    if (not beneficiary or len(beneficiary)>160 or not re.fullmatch(r"DE[0-9]{20}", iban)
            or int(iban[4:]+"1314"+iban[2:4]) % 97 != 1):
        raise WorkflowError("Enter a beneficiary and a valid German IBAN for this demo.")
    with store._write() as db:
        row = db.execute("SELECT supplier_id FROM invoice_intakes WHERE id=?", (intake,)).fetchone()
        if not row or not db.execute("""SELECT 1 FROM test_contacts WHERE supplier_id=?
                UNION ALL SELECT 1 FROM supplier_onboardings WHERE supplier_id=?""",(row[0],row[0])).fetchone():
            raise WorkflowError("Select a designated demo supplier.")
        if replaces and not db.execute("SELECT 1 FROM active_bank_accounts WHERE id=? AND supplier_id=?",
                                       (replaces,row[0])).fetchone():
            raise WorkflowError("Select an active account of this supplier.")
        if db.execute("SELECT 1 FROM bank_accounts WHERE supplier_id=? AND destination=? AND beneficiary=?",
                      (row[0],iban,beneficiary)).fetchone():
            raise WorkflowError("This exact account already has a master record.")
        if db.execute("SELECT 1 FROM bank_changes WHERE intake_id=? AND beneficiary=? AND iban=? AND activated_at IS NULL",
                      (intake,beneficiary,iban)).fetchone():
            raise WorkflowError("This account already has a pending proposal. Review its verification step.")
        key = db.execute("""INSERT INTO bank_changes(intake_id,supplier_id,replaces,beneficiary,iban,requested_by)
                            VALUES (?,?,?,?,?,?)""",(intake,row[0],replaces,beneficiary,iban,REVIEWER)).lastrowid
        store._record("intake",intake,"bank.change_proposed",REVIEWER,change_id=int(key),replaces=replaces)
        return key


def proposal_digest(change):
    fields=["id","intake_id","supplier_id","beneficiary","iban","replaces","requested_at"]
    return hashlib.sha256(json.dumps([change[k] for k in fields]).encode()).hexdigest()


def require_demo_source(directory,change,source,evidence):
    record=verification_evidence(directory,change) if directory and change else None
    if (not record or record["trusted_method"]!=DEMO_METHOD or record["trusted_source"]!=source
            or record["trusted_evidence"]!=evidence or change["replaces"] is not None):
        raise WorkflowError("The simulated result is missing, stale or does not match this proposal.")


def verify(store,intake,key,method,source,evidence,attested,*,directory=None):
    if method==DEMO_METHOD and not attested:
        raise WorkflowError("Review and explicitly confirm the synthetic result first.")
    if method not in (*METHODS,DEMO_METHOD) or not source.strip() or not evidence.strip() or not attested:
        raise WorkflowError("Record the independent check, its trusted source and result, and confirm the record matches this proposal.")
    with store._write() as db:
        if method==DEMO_METHOD:
            change=db.execute("SELECT * FROM bank_changes WHERE id=? AND intake_id=?",(key,intake)).fetchone()
            require_demo_source(directory,change,source,evidence)
        elif source.strip().upper().startswith("DEMO-IV-"):
            raise WorkflowError("Synthetic sources require the simulated verification method.")
        changed = db.execute("""UPDATE bank_changes SET method=?,source=?,evidence=?,verified_by=?,
            verified_at=CURRENT_TIMESTAMP WHERE id=? AND intake_id=? AND verified_at IS NULL""",
            (method,source.strip(),evidence.strip(),REVIEWER,key,intake)).rowcount
        if changed!=1: raise WorkflowError("This proposal is unavailable for verification.")
        if method==DEMO_METHOD:
            store._record("intake",intake,"bank.simulation_reviewed",REVIEWER,change_id=int(key),
                          method=method,source=source,synthetic=True)
            return
        store._record("intake",intake,"bank.independently_verified",REVIEWER,change_id=int(key),method=method,attestation="Demo reviewer confirmed independent verification record")


def activate(store,intake,key,confirmed,*,directory=None):
    if not confirmed: raise WorkflowError("Authorization of the displayed bank change is required.")
    with store._write() as db:
        change=db.execute("""SELECT * FROM bank_changes WHERE id=? AND intake_id=?
                             AND verified_at IS NOT NULL AND activated_at IS NULL""",(key,intake)).fetchone()
        if not change: raise WorkflowError("An independently verified pending proposal is required.")
        simulated=change["method"]==DEMO_METHOD
        if simulated:
            require_demo_source(directory,change,change["source"],change["evidence"])
        old=change["replaces"]
        if old:
            if not db.execute("SELECT 1 FROM active_bank_accounts WHERE id=?",(old,)).fetchone():
                raise WorkflowError("The original account has already changed.")
            if db.execute("""SELECT 1 FROM invoices i JOIN payments p ON p.invoice_id=i.id
                    WHERE i.account_id=? AND i.state='paying' AND p.state<>'prepared'""",(old,)).fetchone():
                raise WorkflowError("Reconcile the existing payment attempt before replacing its account.")
            # The same write lock protects submission. A prepared attempt has never been claimed.
            for attempt in db.execute("""SELECT p.id,p.invoice_id FROM payments p JOIN invoices i ON i.id=p.invoice_id
                    WHERE i.account_id=? AND p.state='prepared'""",(old,)).fetchall():
                db.execute("UPDATE payments SET state='failed' WHERE id=?",(attempt["id"],))
                store._record("payment",attempt["id"],"payment.authorization_invalidated",REVIEWER,
                              previous="prepared",state="failed",change_id=int(key))
                store._invoice_state(store.invoice(attempt["invoice_id"]),"failed",REVIEWER,
                                     payment_id=attempt["id"],change_id=int(key))
        if db.execute("SELECT 1 FROM bank_accounts WHERE supplier_id=? AND destination=? AND beneficiary=?",
                      (change["supplier_id"],change["iban"],change["beneficiary"])).fetchone():
            raise WorkflowError("Another proposal already activated this instruction.")
        actor=f"{REVIEWER} · synthetic {change['source']}" if simulated else REVIEWER
        new=store.verify_account(change["supplier_id"],change["beneficiary"],change["iban"],actor)
        db.execute("UPDATE bank_changes SET account_id=?,activated_at=CURRENT_TIMESTAMP,activated_by=? WHERE id=?",
                   (new,REVIEWER,key))
        for invoice in db.execute("""SELECT * FROM invoices WHERE account_id=? AND state IN
            ('review','ready','approved')""",(old,)).fetchall():
            store.revise_invoice(invoice["id"],invoice["revision"],invoice["amount_minor"],
                                 invoice["currency"],None,REVIEWER)
        store._record("intake",intake,"bank.activation_authorized",REVIEWER,change_id=int(key),account_id=new,replaces=old,synthetic=simulated)
        return new

def verification_evidence(directory, change):
    """Suggest only an exact match to a separately maintained verification record."""
    path=directory/(str(change["id"])+".json")
    if not path.is_file():
        return None
    try:
        record=json.loads(path.read_bytes())
        if record.get("method")==DEMO_METHOD:
            if (record.get("synthetic") is not True or record.get("result")!="match"
                    or record.get("proposal_digest")!=proposal_digest(change)
                    or not re.fullmatch(r"DEMO-IV-[A-Z0-9-]+",record["source"]) or change["replaces"] is not None):
                return None
            return dict(trusted_source=record["source"],trusted_method=DEMO_METHOD,
                        trusted_evidence=f"Synthetic match for {change['beneficiary']} · IBAN ending {change['iban'][-4:]}. No bank or supplier was contacted.")
        if (any(record.get(k)!=change[k] for k in ("intake_id","supplier_id","iban","beneficiary"))
                or record["method"] not in METHODS or not record["source"].strip() or not record["evidence"].strip()):
            return None
        return dict(trusted_source=record["source"],trusted_evidence=record["evidence"],trusted_method=record["method"])
    except (OSError,TypeError,AttributeError,ValueError,KeyError):
        return None
