"""Synthetic source documents for the onboarding and receiving replays."""
from io import BytesIO
from reportlab.pdfgen.canvas import Canvas

SUPPLIER = "Marenfeld B\u00fcrobedarf GmbH"
PARTY = [SUPPLIER, "Example Park 12", "10115 Berlin"]
PO = "PO-261123-018"
AGREEMENT = "CT-MFB-2026-01"
INVOICE = "MFB-2026-118"
LINES = [("MFB-PAP-A4", "Paper A4", "12", "5.00", "60.00"),
         ("MFB-ENV-C5", "Envelopes C5", "6", "5.00", "30.00")]


def pdf(lines):
    data = BytesIO()
    c = Canvas(data, invariant=True)
    c.setAuthor("Synthetic procurement")
    for i, line in enumerate(lines):
        c.drawString(32, 800 - i * 19, line)
    c.save()
    return data.getvalue()


def documents(repo):
    for name in ("contracts", "orders"):
        (repo/name).mkdir(parents=True, exist_ok=True)
    items, rates = [], []
    for sku, label, units, rate, total in LINES:
        items.extend([sku, label, units, "\u20ac"+rate, "\u20ac"+total])
        rates.extend([sku, label, "each", "\u20ac"+rate])
    (repo/"orders"/(PO+".pdf")).write_bytes(pdf([
        "Synthetic purchase", "PURCHASE ORDER", PO, "SUPPLIER", *PARTY, "Ship to",
        "Example buyer", "PO: "+PO, "Contract: "+AGREEMENT, "Order date: 23 Nov 2026",
        "Net total", *items, "Net subtotal", "\u20ac90.00", "VAT (19%)", "\u20ac17.10",
        "TOTAL ORDER", "\u20ac107.10"]))
    (repo/"contracts"/(AGREEMENT+".pdf")).write_bytes(pdf([
        "Synthetic contract", "FRAMEWORK SUPPLY AGREEMENT", AGREEMENT, "SELLER", *PARTY,
        "BUYER", "Example buyer", "Effective 01 January 2026 | Expires 31 December 2026 | Currency EUR",
        "Unit price, net", *rates, "2. Ordering, acceptance and evidence",
        "VAT at 19% applies. Payment due 14 calendar days after invoice date",
        "subject to satisfactory invoice, PO and delivery verification."]))
    raw = dict(supplier=SUPPLIER, invoice_number=INVOICE, invoice_date="2026-11-25",
               due_date="2026-12-09", po_number=PO, currency="EUR", beneficiary=SUPPLIER,
               iban="DEMO-UNVERIFIED-0186", subtotal="90.00", tax="17.10", total="107.10",
               lines=[dict(zip(("sku","description","quantity","unit_price","line_total"), line))
                      for line in LINES])
    return pdf(["Synthetic invoice", *PARTY, *[v for v in raw.values() if isinstance(v,str)],
                "Contract", AGREEMENT, "Delivery / receipt", "25 Nov 2026 / GR-261125-018",
                *[v for line in LINES for v in line]]), raw


def receipt():
    items = [v for sku, label, qty, _, _ in LINES for v in [sku,label,qty,qty]]
    return pdf(["Synthetic receiving record", "GOODS RECEIPT CONFIRMATION", "GR-261125-018",
                "Receipt: GR-261125-018", "PO: "+PO, "Contract: "+AGREEMENT, "Invoice: "+INVOICE,
                "Received: 25 Nov 2026", "DELIVERED BY", SUPPLIER, "Item code", "Description",
                "Ordered", "Received", *items, "Receiving confirmation",
                "All items received in full and in acceptable condition."])

