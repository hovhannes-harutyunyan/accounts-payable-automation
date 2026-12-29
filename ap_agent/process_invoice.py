"""Synthetic fixture provisioning and field-level evaluation."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .database import Database, WorkflowError
from .extraction import ExtractionError, OpenAIExtractor, validate_shape
from .intake import _fields, normalize_dates, process_pdf


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "day2"


def seed_demo(store):
    """Explicitly provision trusted synthetic records in an empty demo database."""
    supplier, po, contract = [json.loads((FIXTURES / name).read_text(encoding="utf-8")) for name in
                              ("supplier.json", "purchase-order.json", "contract.json")]
    if (supplier["name"] != po["supplier"] or po["supplier"] != contract["supplier"]
            or po["contract_number"] != contract["number"]):
        raise WorkflowError("synthetic reference document identities disagree")
    with store._write() as db:
        if db.execute("SELECT 1 FROM suppliers LIMIT 1").fetchone():
            raise WorkflowError("demo initialization requires an empty supplier register")
        supplier_id = db.execute("INSERT INTO suppliers(name) VALUES (?)", (supplier["name"],)).lastrowid
        account_id = db.execute("""INSERT INTO bank_accounts(supplier_id,beneficiary,destination,verified_by)
                                   VALUES (?,?,?,'synthetic-reference')""",
                                (supplier_id, supplier["beneficiary"], supplier["iban"])).lastrowid
        po_id = db.execute("""INSERT INTO purchase_orders(supplier_id,number,amount_minor,currency)
                              VALUES (?,?,?,?)""",
                           (supplier_id, po["number"], po["amount_minor"], po["currency"])).lastrowid
        contract_id = db.execute("""INSERT INTO contracts(supplier_id,number,currency,prices_json)
                                    VALUES (?,?,?,?)""", (supplier_id, contract["number"], contract["currency"],
                                                         json.dumps(contract["prices"]))).lastrowid
        db.execute("INSERT INTO purchase_order_terms(po_id,supplier_id,contract_id,lines_json) VALUES (?,?,?,?)",
                   (po_id, supplier_id, contract_id, json.dumps(po["lines"])))
        store._record("supplier", supplier_id, "demo.references_loaded", "synthetic-reference",
                      account_id=account_id, po_id=po_id, contract_id=contract_id)


def evaluate(extractor, store=None):
    """Score predictions, optionally processing and retaining the same responses for review."""
    gold = json.loads((FIXTURES / "expected.json").read_text())
    correct = total = 0
    for filename, expected in gold.items():
        path = FIXTURES / filename
        if store is None:
            actual = validate_shape(extractor.extract(path.read_bytes()))
        else:
            key = process_pdf(store, path, extractor)
            row = store.connection.execute("SELECT extracted_json FROM invoice_intakes WHERE id=?", (key,)).fetchone()
            actual = json.loads(row["extracted_json"])
        predicted = dict(_fields(normalize_dates(actual)))
        truth = dict(_fields(expected))
        paths = truth.keys() | predicted.keys()
        matches = sum(k in truth and k in predicted and truth[k] == predicted[k] for k in paths)
        print(f"{filename}: {matches}/{len(paths)} exact fields")
        if isinstance(extractor, OpenAIExtractor) and extractor.last_usage:
            usage = extractor.last_usage
            cached = usage.get("input_tokens_details", {}).get("cached_tokens", 0)
            print(f"  tokens: {usage['input_tokens']} input ({cached} cached), {usage['output_tokens']} output")
            extractor.last_usage = None
        for field in sorted(paths):
            if field not in truth or field not in predicted or truth[field] != predicted[field]:
                print(f"  mismatch: {field}")
        correct += matches
        total += len(paths)
    print(f"{extractor.name}: {correct}/{total} exact fields")
    return correct, total


