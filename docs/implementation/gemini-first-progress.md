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

## Status (2026-12-17): implementation measured and committed; awaiting review
- Final results: measure folder `report-final.md` (before vs after, 123 runs) and `noise-report.md`.
- Tests: 893 passed, the same 10 pre-existing failures, 6 skipped.
- Gemini requests used: about 500 of the 600 budget.

## What the measurement changed in the design
- Gemini-only scans lost verified accuracy (SACO review: VAT and B/L; single route: container). Scanned pages keep
  OCR (lazy, non-blocking); text PDFs never OCR on invoice routes.
- Gemini page reads give scan boundaries (Binder33: 5 invoices, the OCR path merged them into one); OCR supplies
  VAT/B/L/container per document. Same vendor VAT + total in one upload is flagged (Binder33 receipt + invoice).
- "LE" in an amount in words reads as EGP (296-10,29 regressed to "LE" without OCR text in the prompt).

## Open, reported to the user, not fixed here
- Deterministic parser takes the OCR marker "[OCR HEADER PSM6]" as a vendor name on some scans (pre-existing).

## On acceptance
Delete this file; durable facts are in docs/configuration.md.
