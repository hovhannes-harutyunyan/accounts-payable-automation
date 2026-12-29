BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK(trim(name) <> '')
) STRICT;

-- Each row is one verified, immutable routing instruction.
CREATE TABLE IF NOT EXISTS bank_accounts (
    id INTEGER PRIMARY KEY,
    supplier_id INTEGER NOT NULL REFERENCES suppliers,
    beneficiary TEXT NOT NULL CHECK(trim(beneficiary) <> ''),
    destination TEXT NOT NULL CHECK(trim(destination) <> ''),
    verified_by TEXT NOT NULL CHECK(trim(verified_by) <> ''),
    verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(supplier_id, beneficiary, destination),
    UNIQUE(supplier_id, id)
) STRICT;
CREATE TRIGGER IF NOT EXISTS immutable_account BEFORE UPDATE ON bank_accounts
BEGIN SELECT RAISE(ABORT, 'verified account is immutable'); END;

CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY,
    supplier_id INTEGER NOT NULL REFERENCES suppliers,
    number TEXT NOT NULL CHECK(trim(number) <> ''),
    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    UNIQUE(supplier_id, number),
    UNIQUE(supplier_id, id)
) STRICT;
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    supplier_id INTEGER NOT NULL REFERENCES suppliers,
    number TEXT NOT NULL CHECK(number <> '' AND number = upper(trim(number))),
    po_id INTEGER,
    account_id INTEGER,
    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    state TEXT NOT NULL DEFAULT 'review' CHECK(state IN
        ('review','ready','approved','paying','paid','failed','rejected')),
    UNIQUE(supplier_id, number),
    FOREIGN KEY(supplier_id, po_id) REFERENCES purchase_orders(supplier_id, id),
    FOREIGN KEY(supplier_id, account_id) REFERENCES bank_accounts(supplier_id, id),
    CHECK(state IN ('review','rejected') OR account_id IS NOT NULL)
) STRICT;
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices,
    revision INTEGER NOT NULL,
    supplier_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
    currency TEXT NOT NULL,
    approved_by TEXT NOT NULL CHECK(trim(approved_by) <> ''),
    approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(supplier_id, account_id) REFERENCES bank_accounts(supplier_id, id),
    UNIQUE(invoice_id, revision),
    UNIQUE(invoice_id, id)
) STRICT;
CREATE TRIGGER IF NOT EXISTS immutable_invoice_identity BEFORE UPDATE OF supplier_id, number ON invoices
BEGIN SELECT RAISE(ABORT, 'invoice identity is immutable'); END;
CREATE TRIGGER IF NOT EXISTS immutable_approval BEFORE UPDATE ON approvals
BEGIN SELECT RAISE(ABORT, 'approval is immutable'); END;
CREATE TRIGGER IF NOT EXISTS retain_approval BEFORE DELETE ON approvals
BEGIN SELECT RAISE(ABORT, 'retain approval evidence'); END;

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL UNIQUE,
    approval_id INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('prepared','submitting','uncertain','succeeded','failed')),
    FOREIGN KEY(invoice_id, approval_id) REFERENCES approvals(invoice_id, id)
) STRICT;
CREATE TABLE IF NOT EXISTS resolution_memory (
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices,
    issue TEXT NOT NULL,
    resolution TEXT NOT NULL,
    reviewed_by TEXT NOT NULL CHECK(trim(reviewed_by) <> ''),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TRIGGER IF NOT EXISTS immutable_payment_identity
BEFORE UPDATE OF id, invoice_id, approval_id, idempotency_key ON payments
BEGIN SELECT RAISE(ABORT, 'payment identity is immutable'); END;
CREATE TRIGGER IF NOT EXISTS retain_payment BEFORE DELETE ON payments
BEGIN SELECT RAISE(ABORT, 'retain payment attempt'); END;
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY,
    entity TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL CHECK(trim(actor) <> ''),
    details TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS business_events (
    id INTEGER PRIMARY KEY,
    entity TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
-- Additive to Day 1 databases. One provider record per existing local attempt.
CREATE TABLE IF NOT EXISTS sandbox_transfers (
    payment_id INTEGER PRIMARY KEY REFERENCES payments,
    beneficiary_id TEXT NOT NULL,
    transfer_id TEXT UNIQUE,
    status TEXT,
    funding_status TEXT,
    short_reference_id TEXT,
    provider_updated_at TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS contracts (
    id INTEGER PRIMARY KEY,
    supplier_id INTEGER NOT NULL REFERENCES suppliers,
    number TEXT NOT NULL,
    currency TEXT NOT NULL,
    prices_json TEXT NOT NULL,
    UNIQUE(supplier_id, number),
    UNIQUE(supplier_id, id)
) STRICT;
CREATE TABLE IF NOT EXISTS purchase_order_terms (
    po_id INTEGER PRIMARY KEY,
    supplier_id INTEGER NOT NULL,
    contract_id INTEGER NOT NULL,
    lines_json TEXT NOT NULL,
    FOREIGN KEY(supplier_id, po_id) REFERENCES purchase_orders(supplier_id,id),
    FOREIGN KEY(supplier_id, contract_id) REFERENCES contracts(supplier_id,id)
) STRICT;
CREATE TABLE IF NOT EXISTS invoice_intakes (
    id INTEGER PRIMARY KEY,
    sha256 TEXT NOT NULL UNIQUE,
    pdf BLOB NOT NULL,
    extractor TEXT NOT NULL,
    extracted_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    findings_json TEXT NOT NULL,
    supplier_id INTEGER REFERENCES suppliers,
    number TEXT,
    invoice_id INTEGER UNIQUE REFERENCES invoices,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE INDEX IF NOT EXISTS intake_identity ON invoice_intakes(supplier_id, number);
CREATE TABLE IF NOT EXISTS investigations (
    id INTEGER PRIMARY KEY,
    intake_id INTEGER NOT NULL REFERENCES invoice_intakes,
    model TEXT NOT NULL,
    case_json TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE INDEX IF NOT EXISTS investigation_intake ON investigations(intake_id,id);
CREATE TABLE IF NOT EXISTS exception_decisions (
    id INTEGER PRIMARY KEY,
    investigation_id INTEGER NOT NULL UNIQUE REFERENCES investigations,
    decision TEXT NOT NULL CHECK(decision IN ('accept','reject','clarify')),
    reviewer TEXT NOT NULL CHECK(trim(reviewer) <> ''),
    justification TEXT NOT NULL CHECK(trim(justification) <> ''),
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS precedent_context (
    memory_id INTEGER PRIMARY KEY REFERENCES resolution_memory,
    decision_id INTEGER NOT NULL UNIQUE REFERENCES exception_decisions,
    match_key TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS precedent_match ON precedent_context(match_key);
CREATE TABLE IF NOT EXISTS intake_context (
    intake_id INTEGER PRIMARY KEY REFERENCES invoice_intakes,
    root TEXT NOT NULL, documents_json TEXT NOT NULL, history_json TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS gmail_messages (
    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, received_ms TEXT NOT NULL, raw BLOB NOT NULL,
    discovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS gmail_parts (
    id INTEGER PRIMARY KEY, message_id TEXT NOT NULL REFERENCES gmail_messages, part TEXT NOT NULL,
    filename TEXT NOT NULL, content_type TEXT NOT NULL, digest TEXT NOT NULL,
    intake_id INTEGER REFERENCES invoice_intakes, completed INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, UNIQUE(message_id,part)
) STRICT;
-- Only payments explicitly authorized through the mock web workspace are monitored here.
CREATE TABLE IF NOT EXISTS demo_payment_jobs (
    payment_id INTEGER PRIMARY KEY REFERENCES payments,
    intake_id INTEGER NOT NULL UNIQUE REFERENCES invoice_intakes,
    receipt_json TEXT, blocked_reason TEXT, reconciled_at TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS test_contacts (
 id INTEGER PRIMARY KEY, supplier_id INTEGER NOT NULL REFERENCES suppliers,
 role TEXT NOT NULL CHECK(role IN ('supplier','buyer')), address TEXT NOT NULL,
 UNIQUE(supplier_id,role)
) STRICT;
CREATE TABLE IF NOT EXISTS clarifications (
 id INTEGER PRIMARY KEY, investigation_id INTEGER NOT NULL REFERENCES investigations,
 contact_id INTEGER NOT NULL REFERENCES test_contacts, recipient TEXT NOT NULL, subject TEXT NOT NULL,
 body TEXT NOT NULL, mode TEXT NOT NULL, rfc_id TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL CHECK(state IN ('draft','sending','sent')), gmail_id TEXT UNIQUE, thread_id TEXT,
 authorized_by TEXT, authorized_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS clarification_replies (
 id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES clarifications,
 gmail_id TEXT NOT NULL UNIQUE, raw BLOB NOT NULL, sources_json TEXT NOT NULL,
 analysis_json TEXT, model TEXT, attempts INTEGER NOT NULL DEFAULT 0,
 received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS bank_changes (
 id INTEGER PRIMARY KEY, intake_id INTEGER NOT NULL REFERENCES invoice_intakes, supplier_id INTEGER NOT NULL REFERENCES suppliers,
 replaces INTEGER REFERENCES bank_accounts, beneficiary TEXT NOT NULL, iban TEXT NOT NULL,
 requested_by TEXT NOT NULL, requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 verified_by TEXT, verified_at TEXT, method TEXT, source TEXT, evidence TEXT,
 activated_by TEXT, activated_at TEXT, account_id INTEGER UNIQUE REFERENCES bank_accounts
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS single_retirement ON bank_changes(replaces) WHERE activated_at IS NOT NULL;
CREATE VIEW IF NOT EXISTS active_bank_accounts AS SELECT b.* FROM bank_accounts b WHERE NOT EXISTS
 (SELECT 1 FROM bank_changes c WHERE c.replaces=b.id AND c.activated_at IS NOT NULL);
CREATE TRIGGER IF NOT EXISTS active_account_approval BEFORE INSERT ON approvals
 WHEN NOT EXISTS(SELECT 1 FROM active_bank_accounts WHERE id=NEW.account_id AND supplier_id=NEW.supplier_id)
 BEGIN SELECT RAISE(ABORT,'inactive payment account'); END;
CREATE TABLE IF NOT EXISTS invoice_corrections (
    original INTEGER PRIMARY KEY REFERENCES invoice_intakes,
    replacement INTEGER NOT NULL UNIQUE REFERENCES invoice_intakes,
    reviewer TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(original <> replacement)
) STRICT;
CREATE TABLE IF NOT EXISTS sandbox_workspace_jobs (
    payment_id INTEGER PRIMARY KEY REFERENCES payments,
    intake_id INTEGER NOT NULL UNIQUE REFERENCES invoice_intakes,
    instruction_hash TEXT NOT NULL,
    started_at TEXT,
    last_lookup_at TEXT,
    attention TEXT
) STRICT;
COMMIT;

-- Independent issuer/digest register. Null terms use the closed purchasing form.
-- AP review forms, email intake and AI have no writer for this register.
CREATE TABLE IF NOT EXISTS purchasing_evidence_register (
    sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),
    mandate_id INTEGER NOT NULL REFERENCES purchasing_mandates,
    terms_json TEXT CHECK(terms_json IS NULL OR json_valid(terms_json)),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
) STRICT;

CREATE TABLE IF NOT EXISTS commercial_review_snapshots (
    investigation_id INTEGER PRIMARY KEY REFERENCES investigations,
    requirements_json TEXT NOT NULL
) STRICT;

-- Separately provisioned purchasing authority. A trusted address alone cannot approve spend.
CREATE TABLE IF NOT EXISTS purchasing_mandates (
    id INTEGER PRIMARY KEY,
    contact_id INTEGER NOT NULL REFERENCES test_contacts,
    address TEXT NOT NULL,
    kind TEXT NOT NULL,
    currency TEXT NOT NULL,
    max_net_minor INTEGER NOT NULL CHECK(max_net_minor > 0),
    valid_from TEXT NOT NULL,
    valid_through TEXT NOT NULL,
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    UNIQUE(contact_id,kind,currency)
) STRICT;

-- One use per purchasing document, including an approval scoped only to the PO.
CREATE TABLE IF NOT EXISTS commercial_document_uses (
    supplier_id INTEGER NOT NULL REFERENCES suppliers,
    document_number TEXT NOT NULL,
    intake_id INTEGER NOT NULL REFERENCES invoice_intakes,
    decision_id INTEGER NOT NULL REFERENCES exception_decisions,
    PRIMARY KEY(supplier_id,document_number)
) STRICT;

-- The provider can rewrite an outbound RFC Message-ID. Retain the actual
-- parent matched in the authenticated thread lookup alongside the raw reply.
CREATE TABLE IF NOT EXISTS clarification_reply_parents (
    reply_id INTEGER PRIMARY KEY REFERENCES clarification_replies,
    provider_rfc_id TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS reviewed_evidence_packets (
 id INTEGER PRIMARY KEY, intake_id INTEGER NOT NULL REFERENCES invoice_intakes,
 thread_json TEXT NOT NULL, documents_json TEXT NOT NULL, reference TEXT NOT NULL,
 reviewer TEXT NOT NULL, token TEXT NOT NULL UNIQUE, authority_file TEXT NOT NULL, authority_digest TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS transfer_cost_observations (
 payment_id INTEGER NOT NULL REFERENCES payments, provider_time TEXT NOT NULL,
 beneficiary_minor INTEGER, beneficiary_currency TEXT,
 fee_minor INTEGER, fee_currency TEXT, payer_minor INTEGER, payer_currency TEXT,
 source TEXT NOT NULL, PRIMARY KEY(payment_id,provider_time,source)
) STRICT;

-- One immutable snapshot per distinct supplier proposal. Source intake remains intact.
CREATE TABLE IF NOT EXISTS supplier_proposals (
 id INTEGER PRIMARY KEY, intake_id INTEGER NOT NULL REFERENCES invoice_intakes,
 token TEXT NOT NULL, documents TEXT NOT NULL, assessment TEXT NOT NULL,
 order_pdf BLOB, contract_pdf BLOB, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS supplier_onboardings (
 intake_id INTEGER PRIMARY KEY REFERENCES invoice_intakes,
 proposal_id INTEGER NOT NULL UNIQUE REFERENCES supplier_proposals,
 supplier_id INTEGER NOT NULL REFERENCES suppliers, reviewer TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;

-- A receiving designation is limited to one intake, supplier and existing PO.
CREATE TABLE IF NOT EXISTS receipt_authorities (
 intake_id INTEGER PRIMARY KEY REFERENCES invoice_intakes,
 supplier_id INTEGER NOT NULL REFERENCES suppliers,
 po_id INTEGER NOT NULL REFERENCES purchase_orders,
 address TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1))
) STRICT;
CREATE TABLE IF NOT EXISTS receipt_submissions (
 id INTEGER PRIMARY KEY, intake_id INTEGER NOT NULL REFERENCES invoice_intakes,
 pdf BLOB NOT NULL, digest TEXT NOT NULL, facts TEXT NOT NULL,
 token TEXT NOT NULL UNIQUE, submitted_by TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS receipt_confirmations (
 submission_id INTEGER PRIMARY KEY REFERENCES receipt_submissions,
 buyer TEXT NOT NULL, confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE IF NOT EXISTS registered_receipts (
 intake_id INTEGER PRIMARY KEY REFERENCES invoice_intakes,
 submission_id INTEGER NOT NULL UNIQUE REFERENCES receipt_confirmations,
 supplier_id INTEGER NOT NULL REFERENCES suppliers,
 receipt_number TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, reviewer TEXT NOT NULL,
 registered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(supplier_id,receipt_number)
) STRICT;

CREATE TABLE IF NOT EXISTS receipt_searches (
 intake_id INTEGER PRIMARY KEY REFERENCES invoice_intakes,
 signature TEXT NOT NULL, outcome TEXT NOT NULL,
 checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
