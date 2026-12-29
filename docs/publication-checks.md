# Portfolio verification

Recorded locally using Python 3.12 on Windows. The preparation checks are separate from the historical sandbox and AI exercises.

| Check | Result |
|---|---|
| Clean source copy, pinned dependencies, package consistency | Passed |
| All 100 inherited tests and 3 new offline boundary tests | 103 passed, no skips |
| Browser replay | One commercial decision and one correction. Three invoices in review. Zero payment approvals and zero payment attempts in this walkthrough. |
| SQLite controls | Integrity and foreign-key checks passed on the synthetic walkthrough database. |
| External service boundary | No working network transport or credential discovery. Mock-only authorization. No live endpoints contacted by the demo. |
| Static site | Five viewport sizes checked from 320 to 1440 pixels, local navigation, image enlargement and relative links. |
| Sanitization | Six synthetic fixture PDFs, six application screenshots and two explanatory exhibits reviewed. PNG metadata is empty; PDFs contain no active content markers. Synthetic account values remain in test fixtures. |
| Independent Gitleaks directory scan | No findings in the final 108-file prepared source tree. No Git history is distributed. |
| Explanatory exhibits | Editable SVG, 1600×980 PNG and landscape 1200×735.12-point PDF exports opened and inspected for legibility and selectable headline text. |
| Final documentation and links | 96 local Markdown/HTML links checked; 0 broken links after the executive editorial refinement. |
| Final inventory and hashes | 108 public files recorded in the private evidence package with SHA-256 manifest. |

To repeat the source scan with Gitleaks 8.30.1, run `gitleaks dir --redact --no-banner .` from a clean copy before installing dependencies. Scanning cannot prove that material is safe to disclose. Repeat the file, PDF, image and metadata review before each publication.

The [CI workflow](../.github/workflows/tests.yml) is configured for tests. The [manual Pages workflow](../.github/workflows/pages.yml) stages only the case study, its stylesheet and script, screenshots, the aggregate case scorecard and the two explanatory exhibits. Neither workflow has been executed on GitHub as part of this local verification.

The final clean-directory run is historical evidence recorded in the private review package as 103/103 tests passing with outbound connections denied; it was not rerun during this documentation-only refinement. The original working project remains outside this copy and its independent SHA-256 comparison recorded 5,937 unchanged files.

The executive editorial refinement changed only the case-study HTML/CSS, README wording and publication documentation. Fresh desktop/mobile renders and the clean PDF review export are private review evidence; the responsive regression evidence remains the previously validated five-viewport run.
