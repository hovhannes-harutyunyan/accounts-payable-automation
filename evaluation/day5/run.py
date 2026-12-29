"""Portable synthetic case builders for evidence-registration tests."""
import io
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[2]
from ap_agent import correspondence
from ap_agent.database import Database
from ap_agent.extraction import OpenAIExtractor
from ap_agent.intake import process_bytes, _fields
from ap_agent.investigation import assess, decide, investigate, AIInvestigator
from ap_agent.process_invoice import FIXTURES
from ap_agent.reply_validation import validate

HERE = Path(__file__).parent
SUPPLIER = "Boreal Sterile Logistics (Synthetic)"
BANK = json.loads((FIXTURES/"supplier.json").read_text())["iban"]


def pdf(lines):
    buffer = io.BytesIO()
    c = Canvas(buffer, invariant=1)
    for n, line in enumerate(lines):
        c.drawString(28, 790-20*n, line)
    c.save()
    return buffer.getvalue()


def intake(db, repo, number, kind, contract="CS-80", sku="CRYO-7", combined=False):
    po = "PO-"+number
    common = [f"Supplier: {SUPPLIER}","Version: 1","From: 2025-01-01",
              "Through: "+("2025-12-31" if kind=="expired" else "2027-12-31"),"Currency: EUR"]
    terms = pdf(["Supply agreement","Number: "+contract,*common,"CRYO-7 | 15.00","DRY-2 | 15.00"])
    (repo/(contract+".pdf")).write_bytes(terms)
    qty = 5 if kind=="qty" or combined else 8
    gross = Decimal("18")*qty
    (repo/(po+".pdf")).write_bytes(pdf(["Purchase order","Number: "+po,*common[:3],
        "Through: 2027-12-31","Currency: EUR","Contract: "+contract,f"Gross total: {gross:.2f}",f"{sku} | {qty} | 15.00"]))
    rate = Decimal("18.75" if kind=="price" else "15.00")
    net = 8*rate
    data = dict(supplier=SUPPLIER, invoice_number=number, invoice_date="2026-10-21", due_date="2026-11-20",
        po_number=po,currency="EUR",beneficiary="Ridge Subsidiary" if kind=="holder" else SUPPLIER,
        iban=BANK[:-1]+"2" if kind=="bank" else BANK,subtotal=f"{net:.2f}",tax=f"{net/5:.2f}",
        total=f"{net*Decimal('1.2')+int(kind=='tax'):.2f}",lines=[dict(sku=sku,description="Thermal capsule",
        quantity="8",unit_price=f"{rate:.2f}",line_total=f"{net:.2f}")])
    lines = [str(v) for _,v in _fields(data)]
    if kind=="footer":
        lines.append("Alternate: "+BANK[:-1]+"2")
    extractor = Mock(); extractor.name = "controlled synthetic transcription"; extractor.extract.return_value=data
    key = process_bytes(db,pdf(lines),extractor,repository=repo)
    return key,data


