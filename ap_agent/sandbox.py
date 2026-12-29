"""Historical feasibility contract exercised by tests only. No executable command."""

import argparse
import getpass
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .airwallex import AMOUNT_MINOR, COMPANY, IBAN, NUMBER, SIMULATIONS, Airwallex, ProviderError
from .database import Database, WorkflowError


DATABASE = None


def execute(action, path, client, next_status=None):
    actor = getpass.getuser()
    if not path.exists():
        if action != "run":
            raise WorkflowError("no local feasibility attempt")
        path.parent.mkdir(exist_ok=True, parents=True)
        # Exclusive creation prevents a second runner seeding another supplier/invoice.
        path.touch(exist_ok=False)
        with closing(Database(path)) as db:
            supplier = db.add_supplier(COMPANY, "synthetic-fixture")
            account = db.verify_account(supplier, COMPANY, IBAN, "synthetic-fixture")
            db.add_invoice(supplier, NUMBER, AMOUNT_MINOR, "EUR", "synthetic-fixture", account_id=account)

    with closing(Database(path)) as db:
        invoice = db.invoice(1)
        attempt = db.connection.execute("SELECT id,state FROM payments WHERE invoice_id=1").fetchone()
        if action == "run" and (not attempt or attempt["state"] == "prepared"):
            total, cents = divmod(invoice["amount_minor"], 100)
            print(f"Sandbox invoice {invoice['number']} (ID 1, revision {invoice['revision']})\n"
                  f"Beneficiary {invoice['beneficiary']}\nSynthetic account ending {invoice['destination'][-4:]}\n"
                  f"Transfer {total}.{cents:02d} {invoice['currency']} via LOCAL, payer covers fees.")
            phrase = f"APPROVE SANDBOX {invoice['number']} REV {invoice['revision']}"
            if input(f"To authorize this exact instruction and sandbox API access, type {phrase}\n") != phrase:
                raise WorkflowError("authorization declined")
            if invoice["state"] == "review":
                db.review_invoice(1, invoice["revision"], "ready", actor)
            if invoice["state"] in {"review", "ready"}:
                db.approve_invoice(1, invoice["revision"], actor)
            payment_id = attempt["id"] if attempt else db.prepare_payment(1, actor)
            client.login()
            client.submit(db, payment_id)
        else:
            if attempt is None:
                raise WorkflowError("no payment prepared")
            payment_id = attempt["id"]
            client.login()
        if action == "simulate":
            row = client.simulate(db, payment_id, next_status)
        else:
            row = client.reconcile(db, payment_id)
        print(f"Airwallex transfer {row['transfer_id']} | provider {row['status']} | "
              f"funding {row['funding_status'] or 'unreported'} | "
              f"invoice {db.invoice(1)['state']}")


