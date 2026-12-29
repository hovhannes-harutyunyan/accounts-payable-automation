"""Build synthetic, scoped purchasing records in a caller-owned test database."""
import hashlib
import io
import json
from email.message import EmailMessage

from reportlab.pdfgen.canvas import Canvas
from ap_agent.commercial import FIELDS, TITLE, TRANSMITTAL
from ap_agent.correspondence import record_reply
from ap_agent.investigation import assess


def document(terms):
    buf=io.BytesIO()
    c=Canvas(buf,invariant=1)
    for n,line in enumerate([TITLE]+[key+": "+terms[key] for key in FIELDS]):
        c.drawString(20,790-20*n,line)
    c.save()
    return buf.getvalue()


def terms_for(store,key):
    db=store.connection
    intake=db.execute("select intake_id from investigations where id=?",(key,)).fetchone()[0]
    case=assess(db,intake)
    data=json.loads(db.execute("select extracted_json from invoice_intakes where id=?",(intake,)).fetchone()[0])
    terms=[]
    for issue in case["issues"]:
        if issue["code"] not in ("quantity_mismatch","order_price_mismatch"):
            continue
        line=data["lines"][int(issue["fields"][0].split("[")[1].split("]")[0])]
        terms.append(dict(zip(FIELDS,[
            "BUY-"+issue["id"],"Order and receipt" if issue["code"]=="quantity_mismatch" else "Price approval",
            data["supplier"],case["number"],case["po_number"],line["sku"],data["currency"],line["unit_price"],
            line["quantity"],line["line_total"],data["invoice_date"],data["invoice_date"],"2099-12-31","None","-"],strict=True)))
    return terms


def reply(store,key,files,body=TRANSMITTAL,role="buyer",register_forms=False):
    db=store.connection
    case=db.execute("select v.intake_id,t.supplier_id from investigations v join invoice_intakes t on t.id=v.intake_id where v.id=?",(key,)).fetchone()
    db.execute("insert or ignore into test_contacts(supplier_id,role,address) values (?,?,?)",(case[1],role,role+"@example.invalid"))
    contact=db.execute("select * from test_contacts where supplier_id=? and role=?",(case[1],role)).fetchone()
    if role=="buyer":
        from ap_agent.commercial import KINDS
        for kind in KINDS:
            db.execute("""insert or ignore into purchasing_mandates(contact_id,address,kind,currency,max_net_minor,
                valid_from,valid_through,active) values (?,?,?,'EUR',100000,'2025-01-01','2099-12-31',1)""",
                (contact["id"],contact["address"],kind))
    if register_forms:
        from ap_agent.commercial import parse_form
        from pypdf import PdfReader
        for _,pdf in files:
            terms=parse_form(PdfReader(io.BytesIO(pdf)).pages[0].extract_text())
            mandate=db.execute("select id from purchasing_mandates where contact_id=? and kind=?",(contact["id"],terms["Kind"])).fetchone()
            if mandate:
                db.execute("insert or ignore into purchasing_evidence_register(sha256,mandate_id,active) values (?,?,1)",
                           (hashlib.sha256(pdf).hexdigest(),mandate[0]))
    ref=f"<test-{db.execute('select count(*) from clarifications').fetchone()[0]}@example.invalid>"
    request=db.execute("""insert into clarifications(investigation_id,contact_id,recipient,subject,body,mode,rfc_id,state)
        values (?,?,?,'synthetic','test only','manual',?,'sent')""",(key,contact["id"],contact["address"],ref)).lastrowid
    msg=EmailMessage()
    msg["From"]=contact["address"];msg["In-Reply-To"]=ref
    msg.set_content(body)
    for name,data in files:
        msg.add_attachment(data,maintype="application",subtype="pdf",filename=name)
    record_reply(store,dict(id=request,intake_id=case[0]),"mock-"+str(request),msg.as_bytes())


def supply(store,key):
    reply(store,key,[(t["Document"]+".pdf",document(t)) for t in terms_for(store,key)],register_forms=True)
