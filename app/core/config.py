from pydantic import Field
from pydantic_settings import BaseSettings

from app.core.paths import PROJECT_ROOT


class Settings(BaseSettings):
    ocr_dpi: int = Field(default=300, alias="OCR_DPI")
    tesseract_lang: str = Field(default="eng", alias="TESSERACT_LANG")
    tesseract_cmd: str = Field(default="", alias="TESSERACT_CMD")

    max_input_chars: int = Field(default=90000, alias="MAX_INPUT_CHARS")
    native_min_chars: int = Field(default=600, alias="NATIVE_MIN_CHARS")
    native_min_field_hits: int = Field(default=5, alias="NATIVE_MIN_FIELD_HITS")

    # Gemini has a large context window and can read long manifests/workbooks
    # in one shot. Text beyond this budget is chunked
    # (page/line windows) and merged instead of being silently truncated.
    gemini_max_input_chars: int = Field(default=900000, alias="GEMINI_MAX_INPUT_CHARS")
    # When a PDF is uploaded with provider=gemini, send the original PDF bytes to
    # the model (true layout/table understanding) alongside the OCR text.
    gemini_native_pdf: bool = Field(default=True, alias="GEMINI_NATIVE_PDF")
    # When an Excel/CSV workbook is uploaded with provider=gemini, send the original
    # file bytes so the model reads sheet layout, merged cells, and column headers.
    gemini_native_spreadsheet: bool = Field(default=True, alias="GEMINI_NATIVE_SPREADSHEET")
    # Inline PDFs up to this size; larger PDFs go through the Files API.
    gemini_inline_pdf_max_bytes: int = Field(
        default=18_000_000, alias="GEMINI_INLINE_PDF_MAX_BYTES"
    )
    # Minimum spreadsheet rows before preferring one whole-workbook Gemini call
    # over per-row LLM calls (much better for long manifests).
    gemini_workbook_llm_min_rows: int = Field(default=3, alias="GEMINI_WORKBOOK_LLM_MIN_ROWS")

    excel_max_rows_per_sheet: int = Field(default=2500, alias="EXCEL_MAX_ROWS_PER_SHEET")
    excel_max_cols_per_sheet: int = Field(default=80, alias="EXCEL_MAX_COLS_PER_SHEET")
    excel_max_cell_chars: int = Field(default=500, alias="EXCEL_MAX_CELL_CHARS")

    # Gemini is the only supported AI extractor.
    llm_provider: str = Field(default="gemini", alias="LLM_PROVIDER")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3-pro-preview", alias="GEMINI_MODEL")

    # X-API-Key for the observability dashboard data (/observability/*). Empty turns that data off.
    observability_api_key: str = Field(default="", alias="OBSERVABILITY_API_KEY")

    # NestJS backend that stages RCL invoices. Empty disables the submit endpoint.
    rcl_backend_base_url: str = Field(default="", alias="RCL_BACKEND_BASE_URL")

    # RCL Sales extraction limits. Defaults come from the single-machine benchmarks in scripts/benchmarks.
    rcl_batch_max_files: int = Field(default=32, alias="RCL_BATCH_MAX_FILES")
    rcl_batch_max_total_bytes: int = Field(default=25_000_000, alias="RCL_BATCH_MAX_TOTAL_BYTES")
    # Allowance for multipart framing and form fields on top of the PDF bytes. The upload guard refuses
    # a request above total + overhead before it is read.
    rcl_request_overhead_bytes: int = Field(default=1_000_000, alias="RCL_REQUEST_OVERHEAD_BYTES")
    rcl_extract_workers: int = Field(default=4, alias="RCL_EXTRACT_WORKERS")
    # Invoice reviews that run at once; the others wait in their queue. One review of an 8-page scan peaks
    # near 420 MB and three near 900 MB, so more than one at a time overruns the 1 GB container (mem_limit).
    invoice_review_concurrency: int = Field(default=1, ge=1, alias="INVOICE_REVIEW_CONCURRENCY")
    rcl_document_timeout_seconds: float = Field(default=60.0, gt=0, alias="RCL_DOCUMENT_TIMEOUT_SECONDS")
    rcl_max_concurrent_requests: int = Field(default=8, alias="RCL_MAX_CONCURRENT_REQUESTS")
    rcl_user_max_concurrent_requests: int = Field(default=2, alias="RCL_USER_MAX_CONCURRENT_REQUESTS")
    rcl_max_pending_documents: int = Field(default=64, alias="RCL_MAX_PENDING_DOCUMENTS")
    rcl_retry_after_seconds: int = Field(default=5, alias="RCL_RETRY_AFTER_SECONDS")
    # MG Operation Ticket verification (see app/application/mg_operation_auth.py). The expiry must equal the Operation
    # backend's TICKET_EXPIRY (default 10 minutes).
    ticket_expiry_seconds: int = Field(default=600, gt=0, alias="TICKET_EXPIRY_SECONDS")
    # Optional extra role restriction for RCL extraction (comma-separated role names). Empty means any verified active
    # person with an MG Operation Ticket may extract. Financial submission needs RCL_SUBMIT_ALLOWED_ROLES, and an empty
    # list denies submission.
    rcl_allowed_roles: str = Field(default="", alias="RCL_ALLOWED_ROLES")
    rcl_submit_allowed_roles: str = Field(default="", alias="RCL_SUBMIT_ALLOWED_ROLES")
    # How long a verified Ticket result is trusted before Dynamics is asked again. Never longer than the ticket itself.
    rcl_auth_cache_seconds: int = Field(default=60, ge=0, le=900, alias="RCL_AUTH_CACHE_SECONDS")
    # Browser origins allowed to call the API, comma-separated. Empty means the Dynamics organisation (BASE_URL)
    # and the extractor host. "*" allows any origin (development only).
    cors_allowed_origins: str = Field(default="", alias="CORS_ALLOWED_ORIGINS")

    # Post-extraction CRM business rules (freight→booking, load type, TEUs, totals).
    custom_business_rules_enabled: bool = Field(
        default=True, alias="CUSTOM_BUSINESS_RULES_ENABLED"
    )

    base_url: str = Field(default="", alias="BASE_URL")

    class Config:
        env_file = str(PROJECT_ROOT / ".env")
        extra = "ignore"


# Gemini models supported via the Google AI API.
GEMINI_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview",
    "gemini-3-flash-preview",
    "gemini-3-pro-preview",
    "gemini-2.5-flash-lite-preview-09-2025",
    "gemini-2.5-flash-preview-09-2025",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro-preview",
    "gemini-2.5-pro-preview-05-06",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
)


Settings.model_rebuild()
settings = Settings()


def is_valid_gemini_model(model: str) -> bool:
    return (model or "").strip() in GEMINI_MODELS
