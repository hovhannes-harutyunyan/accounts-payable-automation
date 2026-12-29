import unittest
from ap_agent.reply_validation import validate,verified_citation

class ReplyValidationTests(unittest.TestCase):
    def setUp(self):
        self.issue=dict(id="F1",code="order_price_mismatch",fields=["lines[0].unit_price"],expected=250)
        self.case=dict(number="TEST-9",currency="EUR",issues=[self.issue],order_lines=[dict(sku="ITEM-B",quantity=5,unit_minor=250)],
            invoice_data=dict(lines=[dict(sku="ITEM-B",description="Stapler",quantity="5",unit_price="3.25")]))
        self.page="Attachment 1 (memo.pdf) p.2"
        self.sources={self.page:"A-994   TEST-9  ITEM-B\r\nApproved EUR 3.25 for all\n5 staplers on this invoice.\n"}
        self.cite=dict(source=self.page,document_ref="A-994",first_line=2,last_line=3)
    def run_assessment(self,status="resolved",citations=None):
        out={"F1":dict(assessment=status,citations=[self.cite] if citations is None else citations,proposal="Review.")}
        return validate(self.case,self.sources,out,"buyer")["F1"]
    def test_sufficient_verbatim_page_evidence(self):
        self.sources["Reply body"]="Thanks, purchasing."
        result=self.run_assessment(citations=[self.cite,dict(source="Reply body",document_ref="",first_line=1,last_line=1)])
        self.assertTrue(result["supported"])
        c,=result["citations"]
        self.assertEqual(c["quote"],self.sources[self.page][c["start"]:c["end"]])
        self.assertEqual(c["quote"],"Approved EUR 3.25 for all\n5 staplers on this invoice.")
    def test_absent_confirmation(self):
        self.assertFalse(self.run_assessment("further information required",[])["supported"])
        self.sources[self.page]=self.sources[self.page].replace("Approved","Requested")
        self.assertFalse(self.run_assessment()["supported"])
    def test_contradictory_evidence(self):
        self.sources["Attachment 2 (correction.pdf) p.1"]="TEST-9 ITEM-B. The unit price was not approved."
        self.assertFalse(self.run_assessment()["supported"])
    def test_fabricated_references(self):
        for changes in ({"document_ref":"MADE-UP"},{"source":"Attachment 1 (memo.pdf) p.3"},{"last_line":23},{"first_line":0}):
            result=self.run_assessment(citations=[dict(self.cite,**changes)])
            self.assertFalse(result["supported"])
            self.assertTrue(result["rejected_citations"])
    def test_similar_but_unrelated_document(self):
        self.sources[self.page]=self.sources[self.page].replace("TEST-9","TEST-90")
        self.assertFalse(self.run_assessment()["supported"])
    def test_wrong_quantity_and_unit_price(self):
        for text in ("Approved EUR 3.25 for 15 staplers.", "Approved EUR 3.26 for 5 staplers."):
            self.sources[self.page]="A-994 TEST-9 ITEM-B\n"+text+"\nEnd."
            self.assertFalse(self.run_assessment()["supported"])
    def test_partial_receipt_conflicts_with_ordered_quantity(self):
        self.issue.update(code="quantity_mismatch",fields=["lines[0].quantity"],expected=3)
        self.sources[self.page]="A-994 TEST-9 ITEM-B\nOrdered 5 staplers, received only 3.\nEnd."
        self.assertFalse(self.run_assessment()["supported"])
