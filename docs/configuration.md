# Configuration

Copy `.env.example` to `.env`. `app.core.config.Settings` loads `{project_root}/.env` regardless of the working directory of the current module.

## Gemini

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `GEMINI_API_KEY` | empty | Required for extraction |
| `GEMINI_MODEL` | `gemini-3-pro-preview` | Default model id |
| `LLM_PROVIDER` | `gemini` | Only `gemini` / `google` are accepted |
| `GEMINI_MAX_INPUT_CHARS` | `900000` | Chunk + merge above this |
| `GEMINI_NATIVE_PDF` | `true` | Send original PDF bytes to Gemini |
| `GEMINI_NATIVE_SPREADSHEET` | `true` | Send original workbook bytes |
| `GEMINI_INLINE_PDF_MAX_BYTES` | `18000000` | Larger files use the Files API |
| `GEMINI_WORKBOOK_LLM_MIN_ROWS` | `3` | Prefer one whole-workbook LLM call |

Allowed model ids are listed in `app.core.config.GEMINI_MODELS` and exposed at `GET /llm/models`. Invalid per-request `llm_model` values return `ExtractResponse.success=false`.

## OCR and PDF

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `OCR_DPI` | `300` | Page rasterization for Tesseract |
| `TESSERACT_LANG` | `eng` | Tesseract language |
| `TESSERACT_CMD` | empty | Windows: path to `tesseract.exe`. Docker sets `/usr/bin/tesseract` |
| `MAX_INPUT_CHARS` | `90000` | Legacy text budget (Gemini uses the larger Gemini cap) |
| `NATIVE_MIN_CHARS` | `600` | B/L routes: below this, native PDF text is treated as too sparse → OCR |
| `NATIVE_MIN_FIELD_HITS` | `5` | B/L routes: B/L label hits required to trust native text |
| `INVOICE_REVIEW_CONCURRENCY` | `1` | Invoice Upload reviews that run at once; further uploads wait in the queue |

Invoice routes read the PDF's own text layer and send the PDF to Gemini. OCR
runs only for pages without a text layer, whose printed text the deterministic
rules and Gemini measurably need (without it, Gemini misread the VAT number,
B/L and container of a verified scan). A PDF with text on every page is never
OCRed on invoice routes.

- Invoice review (`/extract/invoice/documents`): a text PDF is split from its
  text layer; when that finds no document, Gemini reads the whole PDF as one
  document, flagged for review. A PDF with no text layer is split from
  Gemini's page reads, one document per run of pages printing one reference
  (compared on letters and digits). OCR then supplies the printed VAT number,
  B/L and container of each document, which win over Gemini's, while Gemini's
  amounts and charges win over the printed text's. OCR finds the boundaries
  itself when a page has no reference, a reference returns after another, a
  Gemini read fails, or a document's lines, subtotal, tax and total do not
  reconcile; that path reuses the page reads. Documents of one upload with the
  same vendor VAT number and total are kept apart and the later one is flagged:
  they are often an invoice and its receipt.
- `/extract/invoice` and `/extract/invoice/multi`: OCR only for PDFs with
  scanned pages, before Gemini, as context for it and for the deterministic
  repairs.
- An amount in words ending in the printed abbreviation `LE` or `L.E` gives
  EGP, as "Egyptian pounds" does.
- B/L routes keep the `NATIVE_MIN_*` gate above and OCR sparse PDFs.
- OCR never blocks Gemini: a missing Tesseract, a timeout (60 s per Tesseract
  call) or an OCR error leaves the text layer, and a PDF with no text goes to
  Gemini as is. Scanned review documents then say that their VAT number, B/L
  and container were read by AI only. The B/L gross-weight re-OCR runs only
  when the weight is missing, on that one page.

Review OCR uses 200 DPI; other routes use `OCR_DPI`. Each request logs its
diagnostics: method, whether OCR ran and why, Gemini requests (retries
included) and duration, with no document data. B/L responses carry them in
`extraction_quality.extraction_diagnostics`; review jobs show them on
`/observability` and in their completion event.

The Invoice Upload review uses `POST /extract/invoice/documents/jobs` to start
extraction and polls `GET /extract/invoice/documents/jobs/{job_id}` for the result.
The existing synchronous `POST /extract/invoice/documents` remains available.
Jobs run in the single production worker; completed results expire after 15
minutes, and an in-progress job is lost if the worker restarts. The Invoice
Upload screen waits through a restart (502/503/504 or no response) for up to 3
minutes, and starts a review again once if the restart forgot it.
Up to 20 reviews are accepted; a further upload gets 503 "Document review is
busy". They run `INVOICE_REVIEW_CONCURRENCY` at a time (default 1) and the rest
wait in the `queued` stage: one review of an 8-page scan peaks near 420 MB and
three together near 900 MB, so overlapping reviews overran the 1 GB container
and restarted it (502 from the proxy, lost jobs). Within a review, OCR and page
rendering run two at a time (one per container CPU), while Gemini calls and
Dynamics lookups run in parallel. OCR renders a page only when a reader is free
and clears MuPDF's image cache after each page, so its memory does not grow
with page count. Before this, rendering every page first pushed one 20-page scan
past 1 GB on its own. Measured in a 1 GB container: the OCR step peaks near
450 MB for 8 pages and 490 MB for 20, and returns to about 160 MB afterwards.
Dynamics reference data loads during OCR, and each review searches its unique
B/L references four at a time. Gemini calls time out after 5 minutes.

## Observability

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `OBSERVABILITY_API_KEY` | empty | `X-API-Key` for `/observability/*` data. Empty answers 503, so the data is never open by default |

`GET /observability` is the dashboard, modelled on the D365FO middleware's
observability page. The page itself is public; it asks for the key and keeps
it in session storage only. Its tabs:

- **Overview**: system health, queue status, active/waiting work,
  dependencies, capacity meters, container CPU and memory (cgroup v2, so blank
  outside Linux), a five-minute chart, and recent warnings and errors.
- **Jobs & queues**: invoice review and RCL extraction counters, and each
  invoice review job of the last 15 minutes. A job opens its stage timeline
  (queued, waiting for CPU, reading text, AI, Dynamics, done) and its events.
- **Live feed**: newest 100 events, refreshed every five seconds.
- **Logs explorer**: filters by text, route, job, request id, level, event
  type, status, and time, with paging, sorting, level counts, and a JSON
  download of the page. Any event opens its details.

Data routes, all requiring the key:

- `GET /observability/status`: jobs, capacity, process and dependency state.
- `GET /observability/events`: events, filtered by `page`, `limit`, `level`,
  `search`, `eventType`, `status`, `route`, `jobId`, `requestId`, `from`, `to`,
  and `sortDirection`.
- `DELETE /observability/events`: clears the event log.

Events are recorded for:

- every HTTP request (method, path without query string, status, duration,
  request id; the response returns the id as `X-Request-Id`);
- application warnings and errors;
- the invoice review progress lines;
- each review job's start, stage changes, and outcome.

Dashboard, health, favicon, and successful job-status polls are not recorded.
Events never contain request or response bodies, and jobs are shown by the
first 8 characters of their id only, because the full id gives access to the
result. The newest 5,000 events are kept in memory per process, so a restart or
deployment starts an empty log.
Posting reviewed data to `POST /extract/invoice` rechecks operation-scoped lines
from the text of only the selected source page(s), with OCR only when those
pages are scanned, and skips Gemini extraction.

## Excel

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `EXCEL_MAX_ROWS_PER_SHEET` | `2500` | Row cap per sheet |
| `EXCEL_MAX_COLS_PER_SHEET` | `80` | Column cap |
| `EXCEL_MAX_CELL_CHARS` | `500` | Cell truncation |

## Dataverse

| Variable | Purpose |
| -------- | ------- |
| `TENANT_ID` | Azure AD tenant |
| `CLIENT_ID` | App registration |
| `CLIENT_SECRET` | App secret |
| `BASE_URL` | Dynamics org URL (token audience + fallback API root) |
| `AZURE_APP_API_URL` | Full OData root (`.../api/data/v9.2`) |

`GET /health` reports `dataverse_configured` when the four Dataverse vars plus API URL are set.

## Business rules and audit

| Variable | Default | Purpose |
| -------- | ------- | ------- |
| `CUSTOM_BUSINESS_RULES_ENABLED` | `true` | Prepaid/Collect, FCL/LCL, TEUs, house totals |
| `BL_AUDIT_DIR` | `upload_audit` | Writable audit directory; falls back to `/tmp/bl_upload_audit` |
| `API_PORT` | `8000` | Host port in Docker Compose |
| `PORT` | `8080` in Dockerfile | Listen port inside the default Debian image |

Per-request override for rules: form/query `apply_custom_rules`.

## Azure production deployment

The Azure Pipeline runs tests and deploys commits from `main` on the
`contabo-prod-01` self-hosted agent. It builds the Docker image from the
checked-out commit and runs it in the `mgopbl-extractor-prod` Compose project.
The container port is `8080`; Docker publishes it only on server loopback at
`127.0.0.1:8000`. Extraction audit files use the named volume
`mgopbl-extractor-audit-prod`.

The Vercel Git connection has been disconnected and the Vercel deployment
configuration has been removed from this repository. Azure `main` is the
source for production deployments.

Before the first deployment, create the server-owned file
`/home/deploy/apps/mgopbl-extractor/.env.production` with the required Gemini
and Dataverse settings from `.env.example`. Keep this file private and outside
the repository. The deployment stops if the file or required settings are
missing, and checks `/health` for Gemini and Dataverse configuration before it
reports success. If a new image does not become healthy, the deployment script
attempts to restore the prior image.

The service is not publicly reachable through the domain until the server's
reverse proxy routes `/bl-extractor/` to `http://127.0.0.1:8000/`. Update the
frontend API URL to `https://crmtools.corporate-mg.com/bl-extractor` only after
that route is installed and the health check passes. The proxy must allow the
PDF upload size and request duration used by invoice extraction.

## Docker apt mirrors

Build args `APT_MIRROR` and `APT_SECURITY_MIRROR` default to `ftp.debian.org` / `security.debian.org`. Override in `.env` if `apt-get update` returns 403, or use `docker-compose.ubuntu.yml`.

## Runtime notes

- `.env`, `.venv`, `upload_audit/`, `logs/`, `tmp/`, and `*.pdf` are gitignored.
- Do not put secrets in code or in `samples/`.
- Puter.js browser extraction is **not** used by the API anymore (`uses_puter()` is a compatibility stub that returns `false`). `app/web/puter_extract.html` is a leftover UI file.
