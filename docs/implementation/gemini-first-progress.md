# Gemini-first extraction: progress (temporary; delete when accepted)

Branch `feature/gemini-first-extraction`, worktree `C:/Users/AhmedAlaa/worktrees/extractor-gemini-first`.
Measurement kit and results (outside the repo): `C:/Users/AhmedAlaa/worktrees/extractor-gemini-first-measure/`.
Python: the main checkout's `.venv` (`E:/OneDrive - MESCO/Desktop/MG%20Operation/apps/intelligent_bl_extractor_fastapi/.venv/Scripts/python.exe`).
Untracked test fixtures were copied into this worktree's `tests/test_fixtures/` from the main checkout (not committed).

## Decisions (user, 2026-12-17)
- Accuracy: verified test fixtures only; Invoices/ samples reported as before/after agreement, not accuracy.
- Phased: invoice paths Gemini-first; scanned B/L keeps OCR, made lazy and non-blocking.
- Gemini budget: about 600 requests for before + after. Used so far: about 470.
- First commit carries the OCR memory fix from the main worktree.

## Root causes found
1. `extract_native_pdf_text` scores text by B/L keywords, so 46/60 sample PDFs are "native_sparse" and run OCR,
   though only 5 have no text layer (invoices rarely say "shipper"/"vessel").
2. `extract_pdf_text_professionally` re-raised an OCR error when the PDF has no text layer, so a missing
   Tesseract or an OCR crash stopped extraction before Gemini saw the PDF; the B/L route returned "No text".
3. Invoice review OCRed fully scanned PDFs only to find boundaries, while Gemini already read every page.
4. `ocr_cargo_fields` rendered every page at 360 DPI for one page and let Tesseract errors propagate.

## Status
- [x] Worktree, memory-fix commit f241e52
- [x] Implementation commit 38aaa04; fix A + doc + tests in the commit after it
- [x] Baseline measured: `before.json` (123 runs, snapshot of f241e52), 144 Gemini requests
- [ ] After measured: `after.json` has 89/123 runs on the current code. PAUSED by user.
- [ ] Compare, noise check, report
- [ ] Full verification, final commit; delete this file and move durable facts to docs/configuration.md (done)

## Tests
- Baseline: 868 passed, 10 failed (pre-existing), 6 skipped; tests/test_excel.py and test_full.py need Downloads files.
- After implementation: 886 passed, same 10 failed. Focused suites after fix A: 23 passed.
  Run: `pytest -p no:cacheprovider --ignore=tests/test_excel.py --ignore=tests/test_full.py -q -o addopts=""`

## Measurement so far
- Verified fixtures unchanged: SACO scan 12/12, COSCO 22/22 (before and after).
- OCR use (runs with OCR, before -> after): review 43 -> 36 before fix A (26 of those were text PDFs, fixed
  by fix A: no OCR when every page has a text layer), single 43 -> 0, multi 7 -> 0, B/L 4 -> 3.
- Seconds (before -> after run 1): review 1147 -> 768, single 1285 -> 690, multi 289 -> 102, B/L 389 -> 190.
- Gemini requests per path unchanged or lower (review 75 -> 71).
- Gemini-first on scans verified directly (`why_fallback.py`): SACO and thc-4-8 group by reference, all complete.
- Run 1 hit a network outage (getaddrinfo): 30 failed runs re-run; 3 scan reviews degraded silently
  (fell back to OCR with "AI enrichment was unavailable") and are among the 34 still to re-run.
- Open differences to judge after the re-run: 226-15,32.pdf single currency "EGP" -> "LE" (check whether
  OCR text gave EGP; LE is not ISO), master/house B/L swap there; MANIFESTO review document_type
  OTHER -> VENDOR_INVOICE and charges labelled with HBL. Payment Request subtotal difference is Gemini noise
  (identical path both runs).

## Resume
1. Re-run the missing 34 after-runs (skips saved ones):
   `cd <worktree> && <venv python> -I <measure>/harness.py . <measure>/after.json --paths review`
   then without `--paths` to catch any others.
2. `<venv python> <measure>/compare.py <measure>/before.json <measure>/after.json <measure>/report-2.md`
3. Noise check: re-run differing files on both sides into before2.json/after2.json; a field that also differs
   before vs before2 is Gemini variance.
4. Investigate real regressions (currency "LE" first), fix, focused tests, full suite, commit.
