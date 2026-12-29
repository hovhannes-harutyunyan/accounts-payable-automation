# One local application, two distinct decisions

```text
Synthetic email and PDF fixtures
    → archived message and immutable source digest
    → field replay, order and contract discovery, deterministic matching
         ├─ clean invoice ───────────────────────────────────┐
         └─ hold → investigation → evidence → human decision ┤
                                                             ↓
      approved supplier account + invoice revision → Payment Review
                                                             ↓
      explicit exact authorization → mock job → status and reconciliation

    SQLite stores the source, decisions, attempts, audit and business events.
```

A held intake can retain supporting documents and findings without becoming a payable invoice. A decision on an exception creates an invoice in review. A separate authorization creates the attempt. The published launcher creates its own temporary SQLite file and purchasing repository, binds the web interface to loopback and runs the local simulation monitor only.

| Historical integration | Public evidence and boundary |
|---|---|
| Gmail plus-address or test-label intake, explicit clarification send and reply matching | [Message selection](../ap_agent/gmail.py), [MIME handling](../ap_agent/mail_intake.py) and [correspondence tests](../tests/test_followup.py). No Gmail client, OAuth implementation, live polling or outbound sender. |
| Structured OpenAI extraction and investigation | [Schema and response parsing](../ap_agent/extraction.py), [investigation](../ap_agent/investigation.py) and [wire tests](../tests/test_intake.py). The [replay](../demo/__init__.py) maps exact fixture bytes to transcriptions and selects predefined advisory routes. No live inference. |
| Restricted Airwallex sandbox feasibility and NL-101 exercise | [Wire contract](../ap_agent/airwallex.py), [adapter tests](../tests/test_airwallex.py) and [workspace tests](../tests/test_desk_sandbox.py). The original desk restricted its sandbox job to a fingerprinted instruction. The public copy contains no working network transport. |
| Receiving sign-in and registration | [Receiving tests](../tests/test_receipts.py) use injected synthetic identities and generated source documents. Interactive sign-in is absent. |

The [offline transport](../ap_agent/offline.py) always fails closed. Test doubles replace it explicitly. No environment switch reconnects these services. The public web session allows evidence registration, an exception decision, a stored correction and mock payment authorization only.

The Python package and SQLite schema remain together. Business events are versioned records for potential future consumers. They produce no journal entry.

[Walkthrough](../demo/walkthrough.md) · [Limitations](limitations.md)
