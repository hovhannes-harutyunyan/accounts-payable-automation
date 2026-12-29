"""Automatic synthetic Gmail intake and human review queue."""
import argparse
import hashlib
import json
import re
import time
from contextlib import closing
from email import policy
from email.parser import BytesParser
from io import BytesIO

from pypdf import PdfReader

from .database import Database, WorkflowError
from .extraction import OpenAIExtractor
from .intake import process_bytes
from .investigation import AIInvestigator, investigate
from .process_invoice import FIXTURES
from .repository import demo_documents


def setup(private):
    demo_documents(private / "documents")
    with closing(Database(private / "gmail-demo.sqlite")) as store:
        source = json.loads((FIXTURES / "supplier.json").read_text())
        with store._write() as db:
            if not db.execute("SELECT 1 FROM suppliers LIMIT 1").fetchone():
                sid = db.execute("INSERT INTO suppliers(name) VALUES(?)", (source["name"],)).lastrowid
                account = db.execute("""INSERT INTO bank_accounts(supplier_id,beneficiary,destination,verified_by)
                    VALUES (?,?,?,'synthetic-master')""", (sid, source["beneficiary"], source["iban"])).lastrowid
                store._record("supplier", sid, "demo.master_loaded", "synthetic-master", account_id=account)


def attachments(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    def walk(part, key):
        if part.get_content_maintype() == "multipart":
            for index, child in enumerate(part.iter_parts()):
                yield from walk(child, f"{key}.{index}")
        elif part.get_filename() and part.get_filename().lower().endswith(".pdf"):
            yield key, part.get_filename(), part.get_content_type(), part.get_payload(decode=True) or b""
    yield from walk(message, "0")


def archive(store, mid, thread, received, raw):
    with store._write() as db:
        if db.execute("SELECT 1 FROM gmail_messages WHERE id=?", (mid,)).fetchone():
            return
        db.execute("INSERT INTO gmail_messages(id,thread_id,received_ms,raw) VALUES(?,?,?,?)",
                   (mid, thread, received, raw))
        for part, name, mime, pdf in attachments(raw):
            key = db.execute("""INSERT INTO gmail_parts(message_id,part,filename,content_type,digest)
                VALUES(?,?,?,?,?)""", (mid, part, name, mime, hashlib.sha256(pdf).hexdigest())).lastrowid
            store._record("gmail_part", key, "mail.received", "gmail-intake")


def document_kind(pdf):
    """Screen the PDF locally before sending anything to the financial extractor."""
    if not pdf.startswith(b"%PDF-") or len(pdf) > 5_000_000:
        return "needs_document_review"
    try:
        reader = PdfReader(BytesIO(pdf))
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 20:
            return "needs_document_review"
        text = (reader.pages[0].extract_text() or "").casefold()
    except Exception:
        return "needs_document_review"
    heading = "\n".join(text.strip().splitlines()[:5])
    if re.search(r"(?m)^\s*(?:purchase order|supply agreement|quotation|pro[ -]?forma invoice|credit note|delivery note)\s*$", heading):
        return "other_document"
    identity = re.search(r"\b(?:invoice\s*(?:no\.?|number|#)|rechnungs(?:nummer|nr))", text)
    title = re.search(r"(?m)^\s*(?:(?:supplier|tax|commercial|sales)\s+)?(?:invoice|rechnung)\s*$", heading)
    amounts = re.search(r"\b(?:amount due|total|subtotal|balance due|gesamtbetrag|rechnungsbetrag)\b", text)
    if (title or identity) and amounts:
        return "invoice"
    return "needs_document_review"


def work_queue(store, root, extractor, model):
    rows = store.connection.execute("""SELECT p.* FROM gmail_parts p WHERE completed=0 AND attempts<3
                                       ORDER BY id""").fetchall()
    for row in rows:
        key = row["id"]
        try:
            raw = store.connection.execute("SELECT raw FROM gmail_messages WHERE id=?", (row["message_id"],)).fetchone()[0]
            pdf = next(pdf for part, _, _, pdf in attachments(raw) if part == row["part"])
            if hashlib.sha256(pdf).hexdigest() != row["digest"]:
                raise WorkflowError("archived part differs")
            kind = document_kind(pdf)
            if kind != "invoice":
                with store._write() as db:
                    changed = db.execute("""UPDATE gmail_parts SET completed=1,attempts=attempts+1,
                        last_error=NULL WHERE id=? AND completed=0""", (key,)).rowcount
                    if changed:
                        store._record("gmail_part", key, "mail."+kind, "gmail-intake")
                continue
            intake = process_bytes(store, pdf, extractor, root)
            state = store.connection.execute("SELECT invoice_id FROM invoice_intakes WHERE id=?", (intake,)).fetchone()
            if not store.connection.execute("SELECT 1 FROM intake_context WHERE intake_id=?", (intake,)).fetchone():
                raise WorkflowError("previous intake lacks repository validation")
            if state["invoice_id"]:
                destination = f"invoice {state['invoice_id']} awaiting payment review"
            else:
                report = investigate(store, intake, model, reuse=True)
                destination = f"exception review, investigation {report}"
            with store._write() as db:
                changed = db.execute("""UPDATE gmail_parts SET intake_id=?,completed=1,attempts=attempts+1,
                                last_error=NULL WHERE id=? AND completed=0""", (intake, key)).rowcount
                if changed:
                    store._record("gmail_part", key, "mail.review_available", "gmail-intake", intake_id=intake)
            if changed:
                print(f"Intake {intake} | {destination}", flush=True)
        except Exception as exc:
            # Never log arbitrary provider errors, document content or MIME filenames.
            with store._write() as db:
                code = type(exc).__name__
                db.execute("UPDATE gmail_parts SET attempts=attempts+1,last_error=? WHERE id=?", (code, key))
                store._record("gmail_part", key, "mail.processing_failed", "gmail-intake", error=code)
            print(f"Attachment {key} | processing failed ({code})", flush=True)


def poll(store, mailbox, root, extractor, model):
    def archived(mid):
        return store.connection.execute("SELECT 1 FROM gmail_messages WHERE id=?", (mid,)).fetchone()
    try:
        for message in mailbox.messages(archived):
            archive(store, *message)
    finally:
        work_queue(store, root, extractor, model)
        from .receipts import search_holds
        search_holds(store)


