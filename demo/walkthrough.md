# Run Payables Desk offline

Use Python 3.12 and a source checkout including the test fixtures. No account, API key, environment file, OAuth grant or private database is required. Run these commands from the repository root.

### Windows PowerShell

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m demo
```

### macOS or Linux

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock.txt
.venv/bin/python -m demo
```

Installation needs a package index or predownloaded wheels. To prepare an offline machine, download the lockfile with `python -m pip download --only-binary=:all: -r requirements.lock.txt -d wheels` on a matching platform. Transfer the wheels separately and install with `python -m pip install --no-index --find-links wheels -r requirements.lock.txt`.

Open **127.0.0.1:8750** in a browser. The local server listens on loopback only. The working directory must contain the supplied assets. Do not upload real records. Stop with Ctrl+C. Restarting creates a fresh temporary session. A forced process termination can leave temporary synthetic state behind.

## A five-minute review

1. **Inbox.** Four intake records represent three invoice identities. One version is a proposed correction. Dates refer to a November 2026 exercise and overdue labels use your computer's clock. The screenshots show different stages.
2. **NL-103.** Start on the version with the bank discrepancy. Compare the two PDFs and the suffix change from 0072 to 0071. Confirm the replacement for payment review only if the records match. The original becomes superseded. One NL-103 enters review. A genuine supplier change follows a different path, covered in tests.
3. **NL-102.** Inspect PE-102-01 and GR-102-01 in Review purchasing evidence. Check the independently supplied synthetic mandate, caps, dates and invoice scope. Confirm and register evidence. Both issues should now be supported and the invoice should remain held.
4. **Human decision.** The default is Keep on hold. To rehearse acceptance, select Accept verified evidence for payment review, check both resolutions and the proposed justification, then record the decision. Confirm that NL-102 appears in Payment Review without a payment approval. A rejection or alternative path can be reset by restarting.
5. **NL-101.** Inspect the beneficiary, synthetic IBAN, revision, amount and currency in Payment Review. Stop here for a review-only walkthrough. To exercise the optional *local simulation*, confirm the exact mock instruction and choose Authorize mock payment. Observe Payments and Activity over the following 20 seconds. Refresh if needed. Only simulated jobs can advance.

The public launcher seeds synthetic mail envelopes locally. A simulated buyer response and a separate purchasing packet arrive with NL-102. The browser cannot fetch mail, send messages or call external models or payment providers. Real account verification and live clarification are outside this replay.

[Return to overview](../README.md) · [Scope and limitations](../docs/limitations.md)
