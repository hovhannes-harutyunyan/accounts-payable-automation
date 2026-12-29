"""Day 1 persistence. Each public write owns one SQLite transaction."""

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class WorkflowError(ValueError):
    """A command conflicts with the recorded workflow."""


def _money(amount_minor, currency):
    if type(amount_minor) is not int or not 0 < amount_minor <= 2**63 - 1:
        raise ValueError("amount must be a positive signed 64-bit integer in minor units")
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError("expected a three-letter uppercase currency code")


class Database:
    def __init__(self, path):
        self.connection = sqlite3.connect(path, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        try:
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.executescript(Path(__file__).with_name("schema.sql").read_text())
            with self._write() as db:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(sandbox_transfers)")}
                if "funding_status" not in columns:
                    db.execute("ALTER TABLE sandbox_transfers ADD COLUMN funding_status TEXT")
        except BaseException:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()

    @contextmanager
    def _write(self):
        # Serialize the eligibility read with the subsequent writes across connections.
        if self.connection.in_transaction:
            point = "unit_" + uuid4().hex
            self.connection.execute("SAVEPOINT " + point)
            try:
                yield self.connection
            except BaseException:
                self.connection.execute("ROLLBACK TO " + point)
                raise
            finally:
                self.connection.execute("RELEASE " + point)
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def _record(self, entity, entity_id, action, actor, **details):
        payload = json.dumps(details, sort_keys=True)
        self.connection.execute(
            "INSERT INTO audit_logs(entity, entity_id, action, actor, details) VALUES (?,?,?,?,?)",
            (entity, entity_id, action, actor, payload),
        )
        self.connection.execute(
            """INSERT INTO business_events(entity, entity_id, event_type, version, payload)
               VALUES (?,?,?,1,?)""",
            (entity, entity_id, action, payload),
        )

    def add_supplier(self, name, actor):
        with self._write() as db:
            key = db.execute("INSERT INTO suppliers(name) VALUES (?)", (name,)).lastrowid
            self._record("supplier", key, "supplier.created", actor)
            return key

    def verify_account(self, supplier_id, beneficiary, destination, actor):
        """Record a human's independently verified routing details."""
        with self._write() as db:
            key = db.execute(
                """INSERT INTO bank_accounts(supplier_id,beneficiary,destination,verified_by)
                   VALUES (?,?,?,?)""", (supplier_id, beneficiary, destination, actor)
            ).lastrowid
            self._record("account", key, "account.verified", actor, supplier_id=supplier_id)
            return key

    def add_purchase_order(self, supplier_id, number, amount_minor, currency, actor):
        _money(amount_minor, currency)
        with self._write() as db:
            key = db.execute(
                """INSERT INTO purchase_orders(supplier_id,number,amount_minor,currency)
                   VALUES (?,?,?,?)""", (supplier_id, number.strip().upper(), amount_minor, currency)
            ).lastrowid
            self._record("purchase_order", key, "purchase_order.created", actor)
            return key

    def add_invoice(self, supplier_id, number, amount_minor, currency, actor, *, account_id=None, po_id=None):
        with self._write():
            return self._insert_invoice(supplier_id, number, amount_minor, currency, actor, account_id, po_id)

    def _insert_invoice(self, supplier_id, number, amount_minor, currency, actor, account_id, po_id):
        _money(amount_minor, currency)
        key = self.connection.execute(
            """INSERT INTO invoices(supplier_id,number,amount_minor,currency,account_id,po_id)
               VALUES (?,?,?,?,?,?)""",
            (supplier_id, number.strip().upper(), amount_minor, currency, account_id, po_id),
        ).lastrowid
        self._record("invoice", key, "invoice.received", actor, state="review", revision=1,
                     supplier_id=supplier_id, account_id=account_id, po_id=po_id,
                     amount_minor=amount_minor, currency=currency)
        return key

    def invoice(self, invoice_id):
        """One consistent view of the fields the reviewer must see."""
        row = self.connection.execute(
            """SELECT i.*, a.beneficiary, a.destination FROM invoices i
               LEFT JOIN bank_accounts a ON a.id=i.account_id WHERE i.id=?""", (invoice_id,)
        ).fetchone()
        if row is None:
            raise WorkflowError("unknown invoice")
        return row

    def _invoice_state(self, invoice, state, actor, **details):
        self.connection.execute("UPDATE invoices SET state=? WHERE id=?", (state, invoice["id"]))
        self._record("invoice", invoice["id"], "invoice." + state, actor,
                     previous=invoice["state"], state=state, revision=invoice["revision"], **details)

    def revise_invoice(self, invoice_id, revision, amount_minor, currency, account_id, actor):
        """Pass None as account_id when an incoming destination needs verification."""
        _money(amount_minor, currency)
        with self._write() as db:
            row = self.invoice(invoice_id)
            if row["revision"] != revision or row["state"] not in {"review", "ready", "approved"}:
                raise WorkflowError("invoice cannot be revised from this snapshot")
            db.execute(
                """UPDATE invoices SET amount_minor=?, currency=?, account_id=?, state='review',
                   revision=revision+1 WHERE id=?""", (amount_minor, currency, account_id, invoice_id)
            )
            self._record("invoice", invoice_id, "invoice.revised", actor, previous=row["state"],
                         state="review", revision=revision + 1, account_id=account_id,
                         amount_minor=amount_minor, currency=currency)

    def review_invoice(self, invoice_id, revision, decision, actor):
        with self._write():
            row = self.invoice(invoice_id)
            if row["state"] != "review" or row["revision"] != revision:
                raise WorkflowError("review requires the current invoice revision in review")
            if decision not in {"ready", "rejected"}:
                raise WorkflowError("unknown review decision")
            if decision == "ready" and row["account_id"] is None:
                raise WorkflowError("verified account required")
            self._invoice_state(row, decision, actor)

    def approve_invoice(self, invoice_id, revision, actor):
        with self._write() as db:
            row = self.invoice(invoice_id)
            if row["state"] != "ready" or row["revision"] != revision:
                raise WorkflowError("approval requires the reviewed invoice revision")
            approval_id = db.execute(
                """INSERT INTO approvals(invoice_id,revision,supplier_id,account_id,amount_minor,
                   currency,approved_by) VALUES (?,?,?,?,?,?,?)""",
                (invoice_id, revision, row["supplier_id"], row["account_id"],
                 row["amount_minor"], row["currency"], actor),
            ).lastrowid
            self._invoice_state(row, "approved", actor, approval_id=approval_id)
            return approval_id

    def prepare_payment(self, invoice_id, actor):
        with self._write() as db:
            row = self.invoice(invoice_id)
            approval = db.execute(
                """SELECT id FROM approvals WHERE invoice_id=? AND revision=? AND supplier_id=?
                   AND account_id=? AND amount_minor=? AND currency=?""",
                (invoice_id, row["revision"], row["supplier_id"], row["account_id"],
                 row["amount_minor"], row["currency"]),
            ).fetchone()
            if row["state"] != "approved" or approval is None:
                raise WorkflowError("current authorization required")
            key = db.execute(
                """INSERT INTO payments(invoice_id,approval_id,idempotency_key,state)
                   VALUES (?,?,?,'prepared')""", (invoice_id, approval["id"], uuid4().hex)
            ).lastrowid
            self._record("payment", key, "payment.prepared", actor, invoice_id=invoice_id,
                         approval_id=approval["id"], state="prepared")
            self._invoice_state(row, "paying", actor, payment_id=key)
            return key

    def advance_payment(self, payment_id, state, actor):
        with self._write():
            self._advance_payment(payment_id, state, actor)

    def _advance_payment(self, payment_id, state, actor):
        transitions = {
            "prepared": {"submitting"},
            "submitting": {"uncertain", "succeeded", "failed"},
            "uncertain": {"succeeded", "failed"},
        }
        db = self.connection
        payment = db.execute("SELECT * FROM payments WHERE id=?", (payment_id,)).fetchone()
        if payment is None or state not in transitions.get(payment["state"], ()):
            raise WorkflowError("invalid payment transition")
        invoice = self.invoice(payment["invoice_id"])
        if invoice["state"] != "paying":
            raise WorkflowError("invoice has no active payment")
        db.execute("UPDATE payments SET state=? WHERE id=?", (state, payment_id))
        self._record("payment", payment_id, "payment." + state, actor, previous=payment["state"],
                     state=state, invoice_id=invoice["id"])
        if state in {"succeeded", "failed"}:
            self._invoice_state(invoice, "paid" if state == "succeeded" else "failed",
                                actor, payment_id=payment_id)

    def sandbox_instruction(self, payment_id):
        row = self.connection.execute(
            """SELECT p.id, p.state, p.idempotency_key, i.number, a.amount_minor, a.currency,
                      b.beneficiary, b.destination, s.transfer_id, s.status, s.beneficiary_id,
                      s.funding_status, s.short_reference_id
               FROM payments p JOIN approvals a ON a.id=p.approval_id
               JOIN invoices i ON i.id=p.invoice_id AND i.id=a.invoice_id AND i.revision=a.revision
                   AND i.account_id=a.account_id AND i.supplier_id=a.supplier_id
                   AND i.amount_minor=a.amount_minor AND i.currency=a.currency
               JOIN bank_accounts b ON b.id=a.account_id
               LEFT JOIN sandbox_transfers s ON s.payment_id=p.id WHERE p.id=?""", (payment_id,)
        ).fetchone()
        if row is None:
            raise WorkflowError("no matching approved payment instruction")
        return row

    def claim_sandbox_transfer(self, payment_id, beneficiary_id):
        with self._write() as db:
            self.sandbox_instruction(payment_id)
            self._advance_payment(payment_id, "submitting", "sandbox")
            db.execute("INSERT INTO sandbox_transfers(payment_id, beneficiary_id) VALUES (?,?)",
                       (payment_id, beneficiary_id))
            self._record("payment", payment_id, "sandbox.beneficiary_created", "sandbox",
                         beneficiary_id=beneficiary_id)

    def observe_sandbox_transfer(self, payment_id, transfer_id, status, short_ref, updated_at, funding_status):
        with self._write() as db:
            row = self.sandbox_instruction(payment_id)
            if not row["beneficiary_id"] or row["transfer_id"] not in (None, transfer_id):
                raise WorkflowError("transfer does not match the claimed attempt")
            previous = db.execute("SELECT * FROM sandbox_transfers WHERE payment_id=?",
                                  (payment_id,)).fetchone()
            if previous["provider_updated_at"] and updated_at < previous["provider_updated_at"]:
                return
            if row["state"] == "failed" and status not in {"CANCELLED", "FAILED"}:
                return
            if row["status"] == "CANCELLED" and status != "CANCELLED":
                return
            if (row["status"] == status and row["funding_status"] == funding_status and
                    previous["provider_updated_at"] == updated_at and previous["short_reference_id"] == short_ref):
                return
            db.execute("""UPDATE sandbox_transfers SET transfer_id=?, status=?, short_reference_id=?,
                          provider_updated_at=?, funding_status=? WHERE payment_id=?""",
                       (transfer_id, status, short_ref, updated_at, funding_status, payment_id))
            self._record("payment", payment_id, "sandbox.status_observed", "sandbox",
                         transfer_id=transfer_id, status=status, short_reference_id=short_ref,
                         funding_status=funding_status)
            if status in {"FAILED", "CANCELLED"} and row["state"] != "failed":
                self._advance_payment(payment_id, "failed", "sandbox")
            elif row["state"] == "uncertain":
                # Recovery found the original POST. Only 'prepared' can issue a POST.
                db.execute("UPDATE payments SET state='submitting' WHERE id=?", (payment_id,))
                self._record("payment", payment_id, "payment.reconciled", "sandbox",
                             previous="uncertain", state="submitting", transfer_id=transfer_id)

    def mark_sandbox_uncertain(self, payment_id):
        with self._write():
            row = self.sandbox_instruction(payment_id)
            if row["state"] == "submitting" and row["transfer_id"] is None:
                self._advance_payment(payment_id, "uncertain", "sandbox")

    def remember_resolution(self, invoice_id, issue, resolution, actor):
        with self._write() as db:
            key = db.execute(
                """INSERT INTO resolution_memory(invoice_id,issue,resolution,reviewed_by)
                   VALUES (?,?,?,?)""", (invoice_id, issue, resolution, actor)
            ).lastrowid
            self._record("resolution", key, "resolution.reviewed", actor, invoice_id=invoice_id)
            return key
