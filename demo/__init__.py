"""Offline replay. The financial workflow runs on an isolated temporary database."""
import hashlib
import io
import json
from contextlib import closing
from email.message import EmailMessage

from flask import abort, request
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from ap_agent import evidence_registration, mail_intake
from ap_agent.database import Database, WorkflowError
from ap_agent.intake import gmail_correction
from ap_agent.investigation import assess, investigate
from ap_agent.process_invoice import FIXTURES
from ap_agent.web import create_app
from tests.commercial_fixtures import reply


class Replay:
    """Only known fixture bytes have transcripts. No model or external mailbox."""
    name = "Synthetic response replay"

    def __init__(self):
        fields = json.loads((FIXTURES / "expected.json").read_text(encoding="utf8"))
        self.records = {(FIXTURES / f).read_bytes(): data for f, data in fields.items()}

    def extract(self, pdf):
        if pdf not in self.records:
            raise WorkflowError("Only packaged fixtures have an offline transcript.")
        return self.records[pdf]

    def propose(self, case, history):
        return {"analysis": [{"finding": issue["id"], "route": issue["routes"][0]}
                             for issue in case["issues"]]}

    def correction(self):
        original = (FIXTURES / "bank-change.pdf").read_bytes()
        disputed = self.records[original]
        verified = json.loads((FIXTURES / "supplier.json").read_text())["iban"]
        writer = PdfWriter()
        page = writer.add_page(PdfReader(io.BytesIO(original)).pages[0])
        stream = DecodedStreamObject()
        stream.set_data(page.get_contents().get_data().replace(disputed["iban"].encode(), verified.encode()))
        page[NameObject("/Contents")] = writer._add_object(stream)
        out = io.BytesIO()
        writer.write(out)
        self.records[out.getvalue()] = dict(disputed, iban=verified)
        return out.getvalue()


def evidence(store, root, model):
    """Procurement fixture, scoped to the two original synthetic evidence hashes."""
    db = store.connection
    key = db.execute("SELECT id FROM investigations WHERE intake_id=2").fetchone()[0]
    common = dict(Supplier="Nordlicht Musterbedarf GmbH", Invoice="NL-102", PO="PO-2407",
                  Currency="EUR", Issued="2026-11-24", Effective="2026-11-02",
                  Expires="Invoice only", Condition="None", Approval="-")
    records = [
        ("PE-102-01", "Price approval", "PAD-A5", "3.50", "10", "35.00",
         "2d0caa6655ebde4487bd02b487d6c8a1cea26a5412b21a1648b58c301881104b"),
        ("GR-102-01", "Order and receipt", "CLIP-50", "2.00", "6", "12.00",
         "9fb52c00830555b7ce2961d4dc0bfdf450f843553e8ea0ab2c3039d7ea7bd5d1")]
    files = []
    for ref, *_, digest in records:
        pdf = (FIXTURES.parent/"commercial"/(ref+".pdf")).read_bytes()
        if hashlib.sha256(pdf).hexdigest() != digest:
            raise WorkflowError("Synthetic evidence changed.")
        files.append((ref+".pdf", pdf))
    reply(store, key, files, body="Please see the attached purchasing records.")
    investigate(store, 2, model)
    folder = root / "purchasing-confirmations"
    folder.mkdir()
    proposal = evidence_registration.proposals(db, assess(db, 2), folder)
    packet = proposal["worksheet"]
    packet.update(disposition="reconciled", reference="Synthetic purchasing review 102")
    for ref, kind, sku, price, qty, net, digest in records:
        terms = dict(common, Document=ref, Kind=kind, SKU=sku,
                     **{"Unit price": price, "Quantity cap": qty, "Net cap": net})
        mandate = db.execute("SELECT id FROM purchasing_mandates WHERE kind=?", (kind,)).fetchone()[0]
        packet["documents"][digest] = dict(disposition="verified", mandate_id=mandate, terms=terms)
    (folder / (proposal["identity"]+".json")).write_text(json.dumps(packet), encoding="utf8")


def build(root):
    mail_intake.setup(root)
    path = root / "gmail-demo.sqlite"
    model = Replay()
    with closing(Database(path)) as store:
        messages = [(f, (FIXTURES / f).read_bytes()) for f in
                    ("valid.pdf", "discrepancy.pdf", "bank-change.pdf")]
        messages.append(("corrected.pdf", model.correction()))
        for n, (name, data) in enumerate(messages, 1):
            msg = EmailMessage()
            msg["From"] = "supplier@example.invalid"
            msg["To"] = "desk+invoices@example.invalid"
            msg.set_content("Synthetic invoice for review.")
            msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
            mail_intake.archive(store, f"example-{n}", f"case-{n}", 1795608000000+n, msg.as_bytes())
        mail_intake.work_queue(store, root/"documents", model, model)
        if not gmail_correction(store.connection, 3):
            raise WorkflowError("Missing synthetic correction.")
        evidence(store, root, model)
    app = create_app(path, archive=None)
    app.config.update(OFFLINE=True, EXTRACTOR_FACTORY=lambda: model,
                      REPLY_STATUS="Recorded synthetic reply. No mail service.")

    @app.before_request
    def replay_only():
        if request.method == "POST" and (request.endpoint != "act" or
                request.view_args["action"] not in {"register-evidence", "decision", "link-correction", "authorize"}):
            abort(403)

    return app, path
