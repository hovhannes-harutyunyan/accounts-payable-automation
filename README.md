# Accounts Payable Automation & Financial Controls

**Module 1 — AI-Assisted Invoice and Payment Automation**

**From manual invoice processing to intelligent, exception-driven accounts payable.**

I designed and built Payables Desk as a working finance-transformation prototype: a control-led AP operating model that moves routine invoices through deterministic validation, directs specialists to evidence-based exceptions and keeps payment authorization separate from the decision to accept an expense.

**Automate** intake, matching and financial validation. **Investigate** exceptions with AI-assisted evidence collection and institutional memory. **Control** human decisions, exact payment authorization and auditable history.

**Hovhannes Harutyunyan · INSEAD MBA**  
Strategic Finance, FP&A & AI Automation

[Run the offline demo](demo/walkthrough.md) · [Financial controls](docs/financial-controls.md) · [Evaluation and tests](docs/validation.md) · [Limitations](docs/limitations.md) · [Publication report](docs/publication-report.md)

[Business process and controls map](docs/artifacts/business-process-controls.svg) · [System architecture and AI governance map](docs/artifacts/system-architecture-ai-governance.svg)

![Business Process & Financial Controls Map](docs/artifacts/business-process-controls.png)

Planned GitHub Pages case study URL (not live): <https://hovhannes-harutyunyan.github.io/accounts-payable-automation/> · [Open the local executive case study](index.html)

**Executive case study** — Open [index.html](index.html) locally in a browser after downloading the project. All images and styles are included.

![Payables Desk showing one commercial hold and two invoices ready for separate approval after a corrected invoice was confirmed](demo/screenshots/inbox.png)

## Financial controls in practice

The synthetic demonstrations show why a redesigned AP operating model needs different controls for incorrect expenditure, misdirected payments and unauthorized payments. In the first case, a supplier billed **€55.93** against an order for **€47.60**. The invoice adds up; four validation findings point to two business questions.

| Question | Evidence required | Difference |
|---|---|---:|
| Who approved €3.50 instead of €3.20 for ten pads? | [Dated approval for this invoice](tests/fixtures/commercial/PE-102-01.pdf) | €3.00 |
| Why were six boxes billed against four ordered? | [Purchase amendment and receipt confirmation](tests/fixtures/commercial/GR-102-01.pdf) | €4.00 |
| Does the tax change follow from those lines? | 19% on the €7.00 increase | €1.33 |
| **Gross variance** | **Pending human decision after registration** | **€8.33** |

A reviewer can accept the supported exception for payment review. The AP manager must still authorize the exact instruction. Prior decisions can inform a new investigation, but each new invoice needs its own evidence.

## Different risks require different controls

- **Supplier bank mismatch.** Both invoice versions are retained. A reviewer confirms a bank-only correction against an existing verified account. Genuine account changes require separate verification and activation steps.
- **Payment uncertainty.** A unique key is persisted before submission. An unclear outcome requires reconciliation of the existing attempt.
- **Settlement.** A historical Airwallex sandbox observation reconciled €47.60 to the beneficiary plus a €2.73 fee to €50.33 payable by the payer. Processing and funding did not confirm settlement.

## What the tests establish

The primary comparable result is **16/21** raw model assessments for reply evidence, rising to **21/21** after deterministic evidence validation. Four precedent retrieval checks passed separately in both conditions. Five historical synthetic replies accepted insufficient evidence; the validation rules caught all five. The combined **20/25 versus 25/25** result is secondary evidence, not general model accuracy. [See the scoring method and individual outcomes](docs/validation.md).

The local edition uses synthetic documents, recorded field values, scripted investigation choices and a mock payment lifecycle. No external accounts are required. The [architecture](docs/architecture.md) describes the integration boundaries.

**Scope.** This is a demonstrable invoice-to-payment prototype. It does not enforce cumulative order consumption, detect every economic duplicate or authenticate multiple independent approvers. Accounting recognition, GL mapping and ledger posting are planned for Module 2.
