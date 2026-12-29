# Scope and operating limits

- **Duplicate scope.** A matching digest or supplier and normalized invoice number is controlled. In an isolated probe, changing only the invoice number let a second full-value invoice for the same supplier and order reach review. No payment was made. Cumulative PO consumption is not enforced. Consider order-level reconciliation before operational use.
- **People and authority.** The demo uses one named reviewer for separate actions. Independent identities, enforced segregation of duties and authenticated supplier mandates would require additional controls. The synthetic purchasing packet represents a trusted source, with no proof of a real signer's identity.
- **Bank verification.** Verification steps use demo attestations. No actual callback, bank lookup or proof of ownership is provided. The offline walkthrough exercises a correction to a known account. Replacement and activation are tested separately.
- **Documents.** Selected text PDF layouts, integer quantities and supported currencies are exercised. A page hit proves text presence, not field meaning. Scans, unfamiliar terms, mixed taxes, partial deliveries and other layouts can require manual review. The arithmetic checks do not establish tax compliance.
- **Historical approvals.** Rechecking the full commercial basis depends on retained review snapshots. Legacy approvals without such snapshots should be independently reviewed before migration. No private history is included.
- **Audit.** Approval and payment identity restrictions, transactional recording and application checks do not make local SQLite audit records tamper-proof. Someone controlling the database or repository can change data.
- **Payments.** Local settlement is simulated. The historical sandbox funding observation did not confirm settlement. There is no statement matching, production payment endpoint or unattended real disbursement. Failures can need manual reconciliation.
- **Accounting.** Module 2 is planned. Accounting classification, GL mapping, journal creation, recognition, ledger posting and accounting reconciliation are outside this implementation.

The cases demonstrate control behavior in a limited test population. There are no measured labor savings, fraud-loss reductions or promised production performance.
