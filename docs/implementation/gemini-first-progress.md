# Gemini-first extraction: progress (temporary; delete when accepted)

Branch `feature/gemini-first-extraction`, worktree `C:/Users/AhmedAlaa/worktrees/extractor-gemini-first`.
Harness and results: `C:/Users/AhmedAlaa/AppData/Local/Temp/claude/s/927281243875/scratchpad/gemini-first/`.

## Decisions (user, 2026-12-17)
- Accuracy: verified test fixtures only; Invoices/ samples reported as before/after agreement, not accuracy.
- Phased: invoice paths Gemini-first; scanned B/L keeps OCR, made lazy and non-blocking.
- Gemini budget: about 600 calls for before + after.
- First commit carries the OCR memory fix from the main worktree.

## Root causes found
1. `extract_native_pdf_text` scores text by B/L keywords, so 46/60 sample PDFs are "native_sparse" and run OCR,
   though only 5 have no text layer (invoices rarely say "shipper"/"vessel").
2. `extract_pdf_text_professionally` re-raises an OCR error when the PDF has no text layer, so a missing
   Tesseract or an OCR crash stops extraction before Gemini sees the PDF; the B/L route returns "No text".
3. Invoice review OCRs fully scanned PDFs only to find boundaries, while Gemini already reads every page.
4. `ocr_cargo_fields` renders every page at 360 DPI for one page and lets Tesseract errors propagate.

## Status
- [x] Worktree, memory-fix commit f241e52
- [ ] Baseline measured (running from snapshot of f241e52: scratchpad/gemini-first/before.json; COSCO added after)
- [x] Implementation committed (see branch log)
- Tests at baseline: 868 passed, 10 failed (pre-existing), 6 skipped; test_excel.py/test_full.py need Downloads files.
- Tests after implementation: 886 passed, same 10 failed, 6 skipped.
- [ ] After measured and compared
- [ ] Full verification, commit
