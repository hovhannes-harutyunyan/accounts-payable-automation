# How the payment decision is controlled

| Risk | Control and evidence | Implementation |
|---|---|---|
| Incorrect invoice or omitted field | Retain PDF, digest, references and validation findings. Verify presence, dates, line calculations, subtotal, tax addition, total and currency. | [Intake](../ap_agent/intake.py) |
| Unsupported price or quantity | Compare order, contract and SKU. Require independently registered authority, applicable dates, sufficient caps and completion of material conditions. Recheck at decision time. | [Purchasing checks](../ap_agent/commercial.py) · [Registration](../ap_agent/evidence_registration.py) |
| Invented or stale support | Validate citations against source text. Reassess the current case and compare the displayed investigation and evidence. A justification alone is insufficient. | [Citations](../ap_agent/reply_validation.py) · [Decision](../ap_agent/investigation.py) |
| Unreceived items | For agreements requiring delivery evidence, match supplier, order, receipt, date, SKUs and quantities. Separate receiving confirmation from AP registration. | [Receipts](../ap_agent/receipts.py) |
| Incorrect supplier details | Supplier approval creates no verified account. A bank-only correction must match the original commercial terms and a previously verified account. Preserve both versions. | [Onboarding](../ap_agent/onboarding.py) · [Correction tests](../tests/test_workflow_refinements.py) |
| New payment destination | Propose, record verification, authorize activation and revalidate. Retirement invalidates affected open approvals and defers changes affecting in-flight attempts. | [Supplier master](../ap_agent/bank_changes.py) |
| Repeated paperwork or execution | Reuse identical document hashes. Check supplier and normalized invoice number. Enforce one payment row per invoice with a unique request key. | [Schema](../ap_agent/schema.sql) |
| Instruction changed after review | Compare invoice ID, number, revision, supplier, account, beneficiary, destination, minor-unit amount and currency. Recheck the source and approval evidence before dispatch. | [Authorization](../ap_agent/workspace_payments.py) |
| Submission outcome unknown | Persist an attempt before submission. On uncertainty, look up the existing ID or stable request key. Reject identity mismatches and ambiguous results. | [Provider contract](../ap_agent/airwallex.py) |
| Incomplete audit | Record state changes, review evidence and versioned events transactionally. Failure injection tests roll back partial writes. | [Transactions](../ap_agent/database.py) · [Tests](../tests/test_database.py) |

## How to interpret the payment register

Authorization permits one instruction. Scheduled and processing describe the provider's progress. Funding describes the source of funds. Even a provider report of PAID still needs settlement evidence. The local simulator matches its stored mock receipt before recording simulated reconciliation. Failure and uncertainty have separate paths.

The historical sandbox observation was €47.60 beneficiary amount, €2.73 fee and €50.33 payer total. The fee was charged to the payer. The observation was PROCESSING and FUNDED. It is historical evidence of cost arithmetic and status handling. No bank statement or final settlement was established.

## The role of prior decisions

[Issue-level comparisons](../ap_agent/precedents.py) use supplier, currency, contract, SKU, reference terms and variance direction. A price precedent can remain relevant when the quantity issue does not recur. Contradictory decisions restrict retrieval. A reviewer still needs evidence applicable to the current invoice. The [investigation tests](../tests/test_investigation.py) exercise these distinctions.

[Control limits](limitations.md) · [Validation](validation.md)
