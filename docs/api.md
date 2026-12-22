# HTTP API

Interactive OpenAPI UI: `GET /docs`. ReDoc: `GET /redoc`.

Unless noted, JSON bodies use UTF-8. File uploads are `multipart/form-data`.

Gemini is the only AI provider. Per-request `llm_provider` / `llm_model` override `LLM_PROVIDER` / `GEMINI_MODEL` from `.env`.

## Health and configuration

### `GET /health`

Returns process status, configured Gemini model, whether a Gemini key is present, and whether Dataverse env vars are complete (`AZURE_APP_API_URL`, `TENANT_ID`, `CLIENT_ID`, `CLIENT_SECRET`).

### `GET /business-rules`

Describes CRM post-extraction rules and the `CUSTOM_BUSINESS_RULES_ENABLED` / `apply_custom_rules` toggles.

### `GET /llm/models`

Lists allowed Gemini model ids (`app.core.config.GEMINI_MODELS`).

## Bill of Lading extraction

Shared extract response (`ExtractResponse`):

| Field | Meaning |
| ----- | ------- |
| `success` | Extraction completed without a hard failure |
| `data` | Master-shaped CRM JSON (or the house payload when `bl_type=house` and there is a single house) |
| `house_data` | House-shaped CRM JSON when produced |
| `records` | List of master payloads when multiple B/Ls were found |
| `raw_text` | Truncated OCR/native text preview |
| `extraction_quality` | Source, scores, LLM usage, `bl_type` |
| `dataverse_result` / `dataverse_error` | Upload outcome when `post_to_dataverse=true` |

`bl_type` is `master` (Dynamics `mesco_bltype` 886150001) or `house` (886150002).

### `POST /extract/file`

Primary endpoint. Accepts PDF, XLSX, XLS, or CSV.

Form fields:

| Field | Default | Notes |
| ----- | ------- | ----- |
| `file` | required | Document bytes |
| `bl_type` | `master` | Master vs house stamp |
| `llm_provider` | `gemini` | Only `gemini` is valid |
| `llm_model` | settings default | Must be in `GEMINI_MODELS` |
| `post_to_dataverse` | `true` | Upsert after extraction |
| `download` | `false` | Return `crm_output.json` attachment instead of JSON body |
| `apply_custom_rules` | `true` | Freight/booking/load-type/TEU rules |

Uploads are logged in the audit store (original file + response).

### `POST /extract/pdf` and `POST /extract/excel`

Same pipeline as `/extract/file`. Query parameters instead of form fields for `bl_type`, LLM, Dataverse, and download flags.

### `POST /extract/text`

JSON body: `{ "ocr_text": "...", "bl_type": "master", "llm_provider": "gemini", "llm_model": null }`.

Does not upload to Dataverse.

### `POST /extract/master` and `POST /extract/house`

Convenience wrappers around `/extract/file` with `bl_type` fixed.

### `POST /extract/crm`

JSON body: `{ "crm_json": { ... } }` — a Dynamics `mesco_operation` payload (or house list). Maps CRM fields back into internal B/L records and validates them. Used to round-trip exported Dynamics JSON.

### `POST /test/pdf/batch`

Multiple PDFs. Extract + validate only (no Dataverse). Used by `GET /test/pdf`. Each result includes `records`, the flat extracted B/L fields (internal `_` keys removed), and `crm_masters` when `include_crm_json` is set.

### `POST /test/pdf/rebuild-crm`

JSON body `{ "records": [ ... ] }` with the reviewed records from `/test/pdf/batch`. Returns `{ "crm_masters": [ ... ] }`, the CRM master JSON rebuilt from the edited fields. Nothing is sent to Dataverse. The `/test/pdf` page calls this after a reviewer edits fields.

### `POST /test/pdf/post-dynamics`

JSON body `{ "crm_masters": [ ... ] }` with CRM master JSON, plus optional `bl_type` (default master). Each master gets the same preparation as `POST /upload/dataverse/json` (B/L type, custom rules) and is uploaded with `upload_crm_json`, which reuses existing operations. Returns `{ "success": bool, "results": [{ "index", "success", "result" | "error" }] }`. Each master is posted independently, so one failure does not stop the others. This writes to Dynamics 365. The review page sends it only after the reviewer confirms, and only when the CRM JSON matches the edited fields.

## Dataverse upload and read-back

### `POST /upload/dataverse`

Multipart file: previously downloaded CRM JSON (`?download=true`). Query: `bl_type`, `apply_custom_rules`.

### `POST /upload/dataverse/json`

Same as above with a JSON body equal to the `data` field from extract endpoints.

### `GET /dynamics/operation/{master_id}`

Master operation expanded with nested houses, containers, and cargo. OData annotations stripped.

### `GET /dynamics/operation/{master_id}/full`

Same expand, but **keeps** formatted-value and lookup annotations for the operation review UI.

### `GET /dynamics/operation/{master_id}/houses`

Houses where `_mesco_operation_value` equals the master id.

### `GET /dynamics/house/{house_id}`

Single house with containers and cargo.

### `POST /dynamics/compare`

Body: `{ "master_id": "...", "sent_payload": { ... } }`. Flattens sent vs saved fields for debugging lost mappings.

## Invoices

### `POST /extract/invoice`

Single invoice / debit note (PDF or image). Form: `file`, `current_bl`, `operation_id`, `post_to_dataverse`, LLM fields.

Looks up the Dynamics operation by MBL/HBL, maps vendor/service/currency, and can post quote cost lines.

### `POST /extract/invoice/multi`

Multi-HBL debit notes. Supports a `reviewed_json` form field: skip a second LLM call and post exactly the payload the user reviewed.

### `POST /extract/invoice/excel`

WE-CAN proxy invoice workbooks (`.xls` / `.xlsx`). Deterministic parser — no OCR and no LLM. Same posting path as multi-invoice.

### `POST /extract/invoice/rcl-import/parse` (hidden legacy route)

Not shown in OpenAPI. Kept for existing callers. It uses the same FAR137 parser as `/api/rcl-sales/extract`, but its response keeps the legacy contract: an exchange-based `financialReconciliation` status and `exchangeRate` fields. Do not use it for new work; use `/api/rcl-sales/extract`.

Extracts an RCL Feeder import tax invoice (FAR137 report V.1.2) exactly as printed. Multipart form: `file` (one PDF, at most 10 MB), and optional `review` (boolean, default `false`). Deterministic native-text parsing with PyMuPDF only: no OCR, no LLM, no calculation, no currency conversion, no Dataverse, no database, no NestJS, no MG Operation ids. Nothing is written anywhere.

```bash
curl -F "file=@RCL_invoice.pdf" http://localhost:8000/extract/invoice/rcl-import/parse
```

Printed values are never recalculated, converted, or replaced. Extraction and financial reconciliation are reported separately.

- `validation` is extraction only. `validation.ok` is `false` only when the document was not read correctly (a 422 with the extraction error codes below).
- `financialReconciliation` is the independent check of the printed amounts. Each check is `PASSED`, `FAILED` (the printed values disagree) or `UNVERIFIABLE` (a value it needs is blank). Each entry in `checks` gives `expected`, `actual` and `difference` in the invoice currency. The overall `status` is:
  - `RECONCILED`: every check passed. The only status that may be submitted.
  - `MISMATCH`: at least one check failed.
  - `UNVERIFIABLE`: no check failed, but at least one needed value is blank. A blank VAT is never treated as zero.
  - `EXTRACTION_FAILED`: the document was not read correctly.
- `submission` is `{"eligible": true|false, "reasonCodes": [...]}`. It is `eligible` only when the status is `RECONCILED`.

A `MISMATCH` or `UNVERIFIABLE` invoice is still extracted and returned with HTTP 200. The printed values are kept as printed, and `submission.eligible` is `false`.

Amounts are compared to the cent with half-up rounding. There is no tolerance. The printed invoice VAT total of an RCL import invoice can disagree with its rows (for example VAT 204.75 printed against 136.50 from the rows). That is reported as `TOTAL_VAT_MISMATCH`, not corrected.

A customer address printed on more than one line is returned with its lines joined by `\n`.

Success (HTTP 200): `{"success": true, "data": {...}}`, where `data` holds `templateId`, `parserVersion`, `invoice`, `customer`, `shipment`, `charges` (each with `sources`), `totals` (with `sources`), `validation`, `financialReconciliation`, `submission`, and `salesLineCandidates`. A Sales Line candidate copies the charge's printed values. It is source data for a future consumer, not a write payload, and it carries no internal service, operation, or invoice ids.

`totals`: `transactionCurrency` and `transactionTotal` hold a printed foreign-currency total (for example "Total Amount in USD"); `currency`, `vat`, `total` ("Total Amount in EGP") and `totalPayable` hold the printed EGP totals; `subtotal` is `null`.

`sources`: for each monetary field, the printed column or label, whether the value was printed, and its currency.

Failure: `{"success": false, "error": {"code", "message"}, "errors": [...], "warnings": [...]}`. A failure is limited to genuine document problems. No charge data is returned, unless `review=true` and the document was read.

| Code | HTTP | Meaning |
|---|---|---|
| `INVALID_PDF` | 400 | Not a PDF, empty, malformed, or encrypted |
| `FILE_TOO_LARGE` | 413 | Over 10 MB |
| `UNSUPPORTED_RCL_TEMPLATE` | 422 | Not the FAR137 V1.2 template, or not one page |
| `NATIVE_TEXT_UNAVAILABLE` | 422 | Scanned file; OCR is not enabled, so it is rejected rather than guessed |
| `MISSING_INVOICE_NUMBER` / `MISSING_BL_NUMBER` | 422 | Mandatory document identity is absent |
| `INVALID_CHARGE_TABLE` | 422 | Unreadable charge table, or a value that cannot be read reliably as a number |
| `UNSUPPORTED_CURRENCY_FORMAT` | 422 | A currency cell is not a currency code |
| `INVALID_HEADER_FIELD` | 422 | A header date or port that cannot be read |
| `FINANCIAL_TOTAL_MISMATCH` | 422 | Not returned by `parse` any more. Reconciliation results are in `financialReconciliation`. Kept for compatibility only. |

### `POST /extract/invoice/rcl-import/submit` (hidden alias of `/api/rcl-sales/submit`)

Not shown in OpenAPI. It runs the same workflow as `/api/rcl-sales/submit`, with the same gates and the same backend body. Earlier versions gated on the exchange-based status and forwarded the PDF exchange rate; that is no longer the case. The description below applies to both routes.

The only route that can stage an RCL import invoice. Multipart form: `file` (one PDF). It accepts no JSON and no reconciliation flags: the financial payload is derived from the PDF on the server, so a client cannot change the amounts or the decision.

The PDF is extracted and reconciled first. Only `financialReconciliation.status = RECONCILED` is forwarded to the staging backend (`POST /rcl-invoice-imports`), together with the file's SHA-256. The backend recomputes the reconciliation from the payload and refuses anything that is not `RECONCILED`. Every other case returns before any outbound call:

| Case | HTTP | `error.code` |
|---|---|---|
| Extraction failed | 422 | the extraction error code |
| `MISMATCH` | 422 | `FINANCIAL_RECONCILIATION_FAILED` |
| `UNVERIFIABLE` | 422 | `FINANCIAL_RECONCILIATION_UNVERIFIABLE` |

A 422 from the reconciliation gate has this body: `{"success": false, "error": {"code", "message", "invoiceNumber", "financialStatus"}, "issues": [{code, checkId, status, rowNumber, field, currency, expected, actual, difference, message}]}`. `issues` lists every check that did not pass, with its printed values. No record is created for a blocked invoice.

Errors from the staging backend are passed through with the backend's status and body.

## RCL Sales: `/api/rcl-sales`

The RCL Sales workflow reads one FAR137 INVOICE REPORT V.1.2 PDF (import or export) and returns one Sales Line Candidate per physical charge row. Both routes accept a PDF only.

- `POST /api/rcl-sales/extract`: extract only. Nothing is written or forwarded. Accepts one or more PDFs (see below).
- `POST /api/rcl-sales/submit`: extract, then forward to the staging backend only when `financialReconciliation.status` is `RECONCILED`. Otherwise it returns 422 before any outbound call, with the same body shape as the legacy submit.

**Authentication.** Every RCL upload route requires the MG Operation Ticket that the signed-in Dynamics user already holds, sent as `Authorization: Ticket <ticketId>`. No second sign-in is needed. The routes are `/api/rcl-sales/extract`, `/api/rcl-sales/submit`, `/api/rcl-costs/extract`, and the hidden legacy aliases `/extract/invoice/rcl-import/parse` and `/extract/invoice/rcl-import/submit`. Before the body is read, FastAPI:

1. Reads the scheme and id. A `Bearer` token is refused (`BEARER_NOT_ACCEPTED`), so no application or service token can act as a person.
2. Reads the Ticket record (`mesco_apiticket`) with the server-side Dataverse application credentials, read-only. The Ticket must exist, be active (`statecode` 0, `statuscode` 1) and not be expired: `createdon` plus `TICKET_EXPIRY_SECONDS` (default 600). The Operation backend's `TICKET_EXPIRY` must have the same value.
3. Reads the Ticket's creating system user (`createdby`). The user must exist, not be disabled, not be an application or integration user (`NOT_A_PERSON`), and have a directory identity (`USER_NO_DIRECTORY_IDENTITY`). The effective roles, direct and team-inherited, are read with `RetrieveAadUserRoles`, as the Operation backend reads them.
4. Checks access. Extraction needs only the verified person, which is the MG Operation access the Ticket already grants. `RCL_ALLOWED_ROLES`, when set, narrows extraction to those roles. Submission also needs a role listed in `RCL_SUBMIT_ALLOWED_ROLES`; an empty list denies submission (`ROLE_POLICY_NOT_CONFIGURED`).

A Ticket is reusable until it expires, as in the Operation backend. The backend deactivates expired Tickets only when it next sees them, so an active state alone does not prove validity; the expiry check does.

Refusals: 401 with `WWW-Authenticate: Ticket realm="mg-operation"` for `AUTHORIZATION_REQUIRED`, `BEARER_NOT_ACCEPTED`, `UNSUPPORTED_SCHEME`, `INVALID_TICKET`, `TICKET_INACTIVE`, `TICKET_EXPIRED` and `TICKET_USER_MISSING`; 403 for `USER_NOT_FOUND`, `USER_DISABLED`, `NOT_A_PERSON`, `USER_NO_DIRECTORY_IDENTITY`, `FORBIDDEN` and `ROLE_POLICY_NOT_CONFIGURED`. When Dynamics cannot be asked, the answer is 503 `AUTH_UNAVAILABLE` with `Retry-After` (fail closed). A verified result is cached for `RCL_AUTH_CACHE_SECONDS` (default 60, at most 900), and never beyond the Ticket's own expiry. Only the verified user id and role names are cached. Upload limits are keyed by the verified Dynamics user id, never by a client-sent user id. Refusals carry the CORS headers, so a browser can read them.

**What this proves and what it does not.** Verification proves, at the time of the check, that the Ticket is active and unexpired and that its creating Dynamics user is an enabled person with the effective roles read from Dynamics. The Dataverse field names and relationships were checked read-only against the configured organisation. A real signed-in session was not exercised, so the end-to-end user path is not yet verified. A disabled user or revoked Ticket keeps access for up to `RCL_AUTH_CACHE_SECONDS`.

**Caller contract.** A browser caller sends the Ticket that the Operation frontend already issues, with no second sign-in: `Authorization: Ticket <ticketId>`, taken from `TicketManager.getValidTicket()` in `apps/frontend/src/modules/api-ticket/services/ticket-manager.service.ts`. The Operation API client attaches it the same way (`apps/frontend/src/api/index.ts`, around lines 104-106). On a 401 the caller should request a fresh Ticket once with `getValidTicket(true)` and retry. The caller's origin must be in `CORS_ALLOWED_ORIGINS`; the default covers the Dynamics organisation. No RCL caller exists in this repository yet.

**Browser origins.** The API allows the origins in `CORS_ALLOWED_ORIGINS` (comma-separated). When that is empty, the default is the Dynamics organisation (the `BASE_URL` origin, where the platform web resources run) and `https://crmtools.corporate-mg.com`. Credentials are not allowed, because the API uses a Bearer header and no cookies, and no caller sends credentials. `*` allows any origin and is for development only. The allowlist is a browser control. It does not replace the Dynamics check above.

**The printed Exch. Rate is never used.** It is not read for any amount, not used in reconciliation or eligibility, and not written to any candidate or to the backend payload. A changed or garbled Exch. Rate cell cannot change the candidates or the decision. No response contains an `exchangeRate` field.

Every amount is printed exactly as it appears. Amounts in different currencies are never compared or converted. A printed total that can only be checked by converting (for example an EGP VAT total against USD line VAT) is `NOT_COMPARABLE_CURRENCY`, which blocks submission but is not reported as a mismatch.

Success (200): `{"success": true, "data": {...}}`, where `data` holds `templateId` (`RCL_FAR137_V1_2`), `documentType` (`RCL_SALES_INVOICE`), `invoice`, `customer`, `shipment`, `totals`, `salesLineCandidates`, `validation`, `financialReconciliation` and `submission`.

Each candidate has `sourceKey` (a hash of the invoice identity, the row number and the charge code), `sourceInvoiceNumber`, `blNumber`, `rowNumber`, `chargeCode` (kept as printed, leading zeros included), `logisticsServiceDescription`, `rawDescription`, `chargeSuffix`, `sizeType`, `quantity`, `currency`, `unitPrice`, `netAmount`, `vatPercentage` and `vatAmount` (both nullable, never zero by default), `grossAmount`, `invoiceAmountEGP` (the printed EGP amount, not calculated), and `serviceMappingStatus` (`PENDING_BACKEND_MAPPING`). The backend resolves the logistics service against verified mappings. Duplicate charge codes are never merged.

`shipment.direction` is `null`, because the document does not print a direction. `shipment.operationLink` is `PENDING_BACKEND_MATCH`, because the Operation match is made by the backend.

| Code | HTTP | Meaning |
|---|---|---|
| `UNSUPPORTED_TEMPLATE` | 422 | The PDF is not a FAR137 V1.2 invoice report |
| `INVALID_PDF`, `NATIVE_TEXT_UNAVAILABLE`, `INVALID_CHARGE_TABLE`, and other extraction codes | 400 / 422 | As for the legacy endpoint |
| `FINANCIAL_RECONCILIATION_FAILED` | 422 | Submit only: at least one printed amount disagrees |
| `FINANCIAL_RECONCILIATION_UNVERIFIABLE` | 422 | Submit only: a needed value is blank, or a check is not comparable across currencies |
| `BACKEND_COMPATIBILITY_BLOCKER` | 422 | Submit only: a known limit of the NestJS backend (listed in `blockers`, each with its source file) makes safe creation impossible. Nothing is sent. |

Zero VAT: when the invoice prints total VAT `0.00`, every charge VAT cell is blank, and gross equals net on every row, FastAPI accepts zero VAT at invoice level (`vatEvidence.zeroVatAccepted`). Charge VAT values stay `null`. The backend has no equivalent rule, so the submit route reports `ZERO_VAT_NOT_IN_BACKEND` for these invoices.

While the backend gaps listed in `app/application/rcl_nestjs_contract.py` apply, submit sends no request. A successful response from the backend means only that the invoice was staged. It does not mean that Dynamics 365 Sales Lines were created.

Canonical OpenAPI operations: `POST /api/rcl-sales/extract` ("Extract RCL Sales Invoice") and `POST /api/rcl-sales/submit` ("Submit RCL Sales Invoice"). The legacy paths under `/extract/invoice/rcl-import/` are hidden from OpenAPI and still answer. Only the parse path keeps its exchange-based contract, as described above. The staging backend recomputes its own check without the exchange rate for all payloads.

Extraction warnings (for example `PRINT_DATE_BEFORE_INVOICE_DATE`, `CONTAINER_MISSING`, `CHARGE_CELL_MISSING`, `FINANCIAL_VALUES_NOT_VERIFIED`) do not block the response. Unverifiable financial checks appear in `financialReconciliation.warnings` (for example `VAT_NOT_VERIFIABLE`, `TOTAL_NOT_PRINTED`, `EXCHANGE_RATE_NOT_VERIFIABLE`).

Review mode (`review=true`): when a document problem still leaves a readable extraction (for example a missing B/L), the response is HTTP 200 with `success: false`, `reviewMode: true` and `data`. Every candidate is marked `validated: false` and `readyForSalesLines` is `false`. Use it to inspect, never to create records.

### Several PDFs in one request

Send the multipart field `file` once per PDF. With one file, the response is exactly the single-invoice response above. With two or more files, the response is:

```json
{
  "success": false,
  "mode": "batch",
  "summary": {"filesReceived": 2, "filesSucceeded": 1, "filesFailed": 1, "invoicesExtracted": 1, "salesLineCandidates": 1},
  "results": [
    {"index": 0, "filename": "a.pdf", "success": true, "status": 200, "data": {...}, "error": null},
    {"index": 1, "filename": "b.pdf", "success": false, "status": 400, "data": null, "error": {"code": "INVALID_PDF", "message": "..."}}
  ]
}
```

- `results` follow the order of the uploaded files (`index` starts at 0). Each item carries the same `data` or `error` as the single-file response for that file.
- Files are isolated. A bad file reports its own error and the others still run. The batch returns HTTP 200 once it is accepted; `success` is `true` only when every file succeeded.
- A request is refused as a whole, with no extraction, when it exceeds a limit (below) or when admission control refuses it (below).
- Per file, a document that takes longer than the timeout returns `DOCUMENT_TIMEOUT` (status 504) and a failed worker returns `EXTRACTION_UNAVAILABLE` (status 503).

| Setting (environment variable) | Default | Effect |
|---|---|---|
| `RCL_BATCH_MAX_FILES` | 32 | More files in one request: 422 `TOO_MANY_FILES` |
| `RCL_BATCH_MAX_TOTAL_BYTES` | 25,000,000 | PDF bytes accepted in one request over this total: 413 `BATCH_TOO_LARGE` |
| `RCL_REQUEST_OVERHEAD_BYTES` | 1,000,000 | Allowance for multipart framing. A request above total + overhead is refused before it is read: 413 `FILE_TOO_LARGE` |
| `RCL_EXTRACT_WORKERS` | 4 | Worker processes that parse PDFs (one per physical core on the benchmark machine) |
| `RCL_DOCUMENT_TIMEOUT_SECONDS` | 60 | Per-document parse timeout, counted from when the worker is ready. Must be greater than 0 |
| `RCL_MAX_CONCURRENT_REQUESTS` | 8 | Requests admitted at once in this process: 503 `SERVICE_BUSY` beyond it |
| `RCL_USER_MAX_CONCURRENT_REQUESTS` | 2 | Requests admitted at once for one caller: 429 `USER_CONCURRENCY_LIMIT` beyond it |
| `RCL_MAX_PENDING_DOCUMENTS` | 64 | PDFs admitted at once in this process (all callers): 503 `SERVICE_BUSY` beyond it |
| `RCL_RETRY_AFTER_SECONDS` | 5 | Value of `Retry-After` on 429 and 503 |

Per-file size (`MAX_PDF_BYTES`, 10 MB) and page count (the FAR137 template check) are unchanged.

Admission control refuses at once and never queues. It runs before the body is read: an upload that is over its caller's limit, or that the process cannot take, is refused without being buffered. Per-caller limits are keyed by the verified Dynamics user id, so several tokens of one user share one slot. The global limits apply to all callers. The document budget (`RCL_MAX_PENDING_DOCUMENTS`) is checked once the upload has been parsed.

Size: a request whose body is over `RCL_BATCH_MAX_TOTAL_BYTES + RCL_REQUEST_OVERHEAD_BYTES` is refused with 413 before any byte is read (when `Content-Length` declares it), or at the first byte past that limit (when the length is not declared). Memory: `RCL_MAX_CONCURRENT_REQUESTS` requests may each hold up to `RCL_BATCH_MAX_TOTAL_BYTES` of PDF bytes in memory at once (8 × 25 MB = 200 MB with the defaults). Measured server-plus-worker memory stayed between 395 and 431 MB across every run below.

Parsing: each PDF is parsed in its own worker process, and the event loop is not blocked. Measured on this machine (Python 3.11.15, Windows, 4 physical cores):

| Event | Measured |
|---|---|
| Cold worker start (spawn, import, first parse) | 2.8 s |
| Worker killed after a crash: result returned | 15 ms (`EXTRACTION_UNAVAILABLE`); replacement ready after 2.8 s |
| Document timeout: result returned at the configured limit | 1.0 s for a 1.0 s limit (`DOCUMENT_TIMEOUT`); replacement ready after 2.8 s |
| Request cancelled while parsing: call returns | 0.0 s; worker killed |
| Server killed while workers are idle: workers still alive 5 s later | 0 of 4 |

The timeout counts from when the worker reports ready, so a cold start does not consume it. Limits are per process, so run one uvicorn process per instance (the Dockerfile does). If `WEB_CONCURRENCY` is greater than 1, the server logs a warning, because the limits would multiply.

`POST /api/rcl-sales/submit` is unchanged and still parses in the request.

### Measured capacity (RCL Sales extraction)

Measured on one Windows machine (Intel i5-10300H, 4 physical cores), Python 3.11.15, FastAPI 0.115.6, uvicorn 0.34.0, PyMuPDF 1.25.1, `python -m uvicorn main:app` with the default settings. The clients ran on the same machine. Latency figures are client-side. Scripts: `scripts/benchmarks/sustained_bench.py` and `integrity_fairness.py`.

| Scenario | Requests | Result | Accepted files/s | Accepted p50 / p95 / p99 | Memory (server + workers) |
|---|---|---|---|---|---|
| Sustained, 4 callers × 8 files, 300 s | 18,474 | 18,474 × 200, 0 errors | 493 | 59 / 90 / 151 ms | 396–398 MB |
| One caller, 8 clients × 8 files, 30 s | 4,661 | 975 × 200, 3,686 × 429, all with `Retry-After`, 0 errors | 260 | 65 / 92 / 115 ms | 398–411 MB |
| Two callers, 2 × 32 files, 60 s | 872 | 872 × 200, 0 errors | 464 | 130 / 194 / 263 ms | 400–404 MB |
| 50 callers, 16 clients × 4 files, 60 s | 10,863 | 5,391 × 200, 5,472 × 503, all with `Retry-After`, 0 errors | 359 | 112 / 197 / 274 ms | 400–402 MB |
| 100 clients, 500 callers, 1 file, 60 s | 7,755 | 7,059 × 200, 696 × 503, all with `Retry-After`, 0 errors | 116 | 427 / 2,794 / 5,128 ms | 401–410 MB |
| 500 simultaneous clients, 500 callers, 1 file, 30 s | 1,962 | 1,149 × 200, 813 × 503, all with `Retry-After`, 0 errors | 35 | 4,212 / 21,170 / 26,461 ms | up to 431 MB |

Integrity: 320 batches of 8 mixed fixtures from 8 concurrent callers (2,560 results), each compared with its single-file reference. Missing 0, duplicated 0, reordered 0, mismatched 0, failed 0.

Small uploads during large batches: a one-file probe took 26 ms at p50 (95th percentile 42 ms) when alone. While two 32-file batches ran, its p50 was 62 ms and its 95th percentile 95 ms. But 19 of 199 probes (10%) were refused with 503. The global document budget (64) was full, so the probe had no room.

Safe limits from these measurements (this machine, default settings): about 4 to 8 concurrent callers, with batches of up to 8 files, sustain roughly 300 to 490 files/s with p95 under 100 ms. At 16 callers the service still refuses rather than failing, but the admitted requests take about 200 ms at p95. At 500 simultaneous connections, the refusals are correct and no request fails, but admitted requests take 4 to 21 s. Do not expose this path to hundreds of interactive users on one 4-core instance.

Limitations: one process; counters are in memory; the 500-connection latency includes the client's CPU use on the same machine, and that was not separated from server time; a small request can be refused while large batches hold the document budget; a disabled user or revoked Ticket keeps access for up to `RCL_AUTH_CACHE_SECONDS` (default 60 s).

## RCL Costs: `/api/rcl-costs` (DP World Sokhna cost invoices)

`POST /api/rcl-costs/extract` reads DP World Sokhna supplier invoices (template `DP_WORLD_SOKHNA_COST_INVOICE_V1`) and returns one Cost Line Candidate per printed charge row. It is listed in Swagger under **RCL Costs**. It is extraction only: nothing is written to Dynamics or to any other system.

- **Authentication:** the same MG Operation Ticket check as the RCL Sales routes (see above). Missing, `Bearer`, inactive, expired or unverifiable Tickets, and callers without a permitted role, are refused before any PDF is parsed.
- **Uploads:** one or more PDFs in the field `file`. One PDF may hold several invoices (one per page, each with its own `SALES - INVOICE` heading and `Invoice No:`). A page without that heading is refused, because its invoice boundary cannot be proven.
- **Parsing:** PyMuPDF's native text and word coordinates. No OCR and no AI model. Printed values are kept exactly as printed, including thousands separators and the trailing digit of `MESCO AS AGENT FOR RCL FEEDER1`.
- **Financial checks** (`financialReconciliation.checks`, exact decimal arithmetic, no tolerance): each row's rate × quantity against its printed amount; the charge sum against the printed Sub Total, or against the printed total when no Sub Total and no VAT row are printed; Sub Total + VAT against the total. A missing VAT row is `UNVERIFIABLE`, never zero. Statuses: `PASSED`, `MISMATCH`, `NOT_APPLICABLE`, `UNVERIFIABLE`. The invoice status is `RECONCILED`, `MISMATCH` or `UNVERIFIABLE`.
- **Duplicates:** an invoice is identified by its supplier and printed invoice number. Occurrences with identical normalized content are duplicates (`DUPLICATE_OCCURRENCE`), whatever the file hash or page position. Occurrences whose content differs are `CONFLICT`, and the differing fields are listed.
- **Source keys:** a candidate's `sourceKey` is a SHA-256 over the invoice number, row number, normalized description, printed rate, quantity, amount and currency, so it is stable across occurrences.
- **Limits:** the same limits as RCL Sales (`RCL_BATCH_MAX_FILES`, `RCL_BATCH_MAX_TOTAL_BYTES`, admission, `RCL_EXTRACT_WORKERS`). Every request reserves only as many pool slots as it can use at once.

Response: `summary` (files, invoice occurrences, unique invoices, duplicate occurrences, conflicts, charge-row occurrences, unique Cost Line Candidates), `files` (each with its invoices, charge candidates, checks and duplicate status, or its own error), `uniqueInvoices` and `uniqueCostLineCandidates`.

Mapping status: every candidate is `vendorMappingStatus: PENDING_MAPPING`, `logisticsServiceMappingStatus: PENDING_MAPPING` and `operationLinkStatus: PENDING_VERIFIED_MATCH`. The PDFs carry no B/L or container numbers, so `blNumber` is `null` and `containerNumbers` is empty. Nothing is attached to an Operation by this endpoint.

Known printed discrepancy in the supplied documents: invoice I3356460 prints row amount 33,455.54 EGP for rate 9.1923 × quantity 3,639.52, which is 33,455.56. It is reported as a `MISMATCH` of −0.02 and is not corrected. Its printed total and VAT arithmetic pass.

## Audit and UI

| Method | Path | Purpose |
| ------ | ---- | ------- |
| GET | `/` | Simple upload form |
| GET | `/audit` | Live upload dashboard (`app/web/audit_view.html`) |
| GET | `/audit/uploads` | Paginated audit rows |
| GET | `/audit/uploads/{id}` | Full stored response |
| GET | `/audit/uploads/{id}/file` | Original upload |
| WS | `/audit/ws` | Realtime audit events |
| GET | `/operation` | Operation form mirror (`app/web/operation_view.html`) |
| GET | `/test/pdf` | Batch PDF tester |

## Examples

```bash
curl -X POST http://localhost:8000/extract/pdf \
  -F "file=@sample.pdf" \
  -F "bl_type=master" \
  -F "post_to_dataverse=false"

curl -X POST http://localhost:8000/extract/text \
  -H "Content-Type: application/json" \
  -d "{\"ocr_text\": \"BILL OF LADING NO. OOLU2309868980 ...\"}"

curl -X POST http://localhost:8000/extract/invoice/excel \
  -F "file=@wecan.xls" \
  -F "post_to_dataverse=false"
```
