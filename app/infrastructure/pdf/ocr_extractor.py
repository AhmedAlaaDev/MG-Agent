import os
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import fitz
import numpy as np
import pytesseract
from PIL import Image, ImageOps

from app.core.config import settings
from app.infrastructure.observability.extraction_diagnostics import count_ocr_run
from app.infrastructure.pdf.pdf_extractor import normalize_text

_HEADER_END_FRACTION = 0.28
_BODY_START_FRACTION = 0.22
_SPARSE_OCR_WORD_THRESHOLD = 40
_SPARSE_OCR_CONFIDENCE_THRESHOLD = 45
# Production runs on 2 CPUs; more Tesseract processes only add memory and context switches.
_OCR_PAGE_WORKERS = 2
# One Tesseract pass on a 200-360 DPI page takes a few seconds; a hung process must not hold the request.
# pytesseract raises RuntimeError("Tesseract process timeout") past this.
TESSERACT_TIMEOUT_SECONDS = 60


if settings.tesseract_cmd:
    pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
elif os.name == "nt":
    for possible in (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ):
        if os.path.exists(possible):
            pytesseract.pytesseract.tesseract_cmd = possible
            break


@dataclass
class OcrPageResult:
    page: int
    text: str
    word_count: int
    average_confidence: float
    rotated: bool = False


@dataclass
class OcrPassResult:
    text: str
    header_text: str
    body_text: str
    word_count: int
    average_confidence: float


def _page_image(page: fitz.Page, dpi: int) -> Image.Image:
    zoom = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
    return Image.frombytes("RGB", [pix.width, pix.height], pix.samples)


def render_pdf_pages(pdf_bytes: bytes, dpi: int = 300) -> List[Image.Image]:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        return [_page_image(page, dpi) for page in doc]
    finally:
        doc.close()


def preprocess_for_ocr(image: Image.Image) -> Image.Image:
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray)
    arr = np.asarray(gray)
    threshold = max(150, int(arr.mean() * 0.92))
    arr = np.where(arr > threshold, 255, arr).astype(np.uint8)
    return Image.fromarray(arr)


def _ocr_text(image: Image.Image, psm: int) -> str:
    return pytesseract.image_to_string(
        image,
        lang=settings.tesseract_lang,
        config=f"--oem 3 --psm {psm}",
        timeout=TESSERACT_TIMEOUT_SECONDS,
    )


def _ocr_line_records(data: Dict[str, Any]) -> List[Tuple[int, str]]:
    groups: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
    for word, block, paragraph, line, top in zip(
        data["text"],
        data["block_num"],
        data["par_num"],
        data["line_num"],
        data["top"],
    ):
        word = str(word).strip()
        if not word:
            continue
        try:
            top_value = int(top)
        except (TypeError, ValueError):
            top_value = 0
        group_key = (int(block), int(paragraph), int(line))
        group = groups.setdefault(group_key, {"words": [], "tops": []})
        group["words"].append(word)
        group["tops"].append(top_value)
    return [
        (min(group["tops"]), " ".join(group["words"]))
        for group in groups.values()
    ]


def _ocr_confidence(data: Dict[str, Any]) -> Tuple[int, float]:
    confidences: List[float] = []
    word_count = 0
    for word, confidence in zip(data["text"], data["conf"]):
        if not str(word).strip():
            continue
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError):
            continue
        if confidence_value >= 25:
            word_count += 1
        if confidence_value >= 0:
            confidences.append(confidence_value)
    average_confidence = (
        round(sum(confidences) / len(confidences), 2) if confidences else 0.0
    )
    return word_count, average_confidence


def _ocr_pass(image: Image.Image, psm: int) -> OcrPassResult:
    data = pytesseract.image_to_data(
        image,
        lang=settings.tesseract_lang,
        config=f"--oem 3 --psm {psm}",
        output_type=pytesseract.Output.DICT,
        timeout=TESSERACT_TIMEOUT_SECONDS,
    )
    lines = _ocr_line_records(data)
    word_count, average_confidence = _ocr_confidence(data)
    return OcrPassResult(
        text="\n".join(text for _, text in lines),
        header_text="\n".join(
            text
            for top, text in lines
            if top < image.height * _HEADER_END_FRACTION
        ),
        body_text="\n".join(
            text
            for top, text in lines
            if top >= image.height * _BODY_START_FRACTION
        ),
        word_count=word_count,
        average_confidence=average_confidence,
    )


def _orientation_score(image: Image.Image) -> Tuple[float, OcrPassResult]:
    ocr_pass = _ocr_pass(image, psm=6)
    normalized = ocr_pass.text.upper()
    anchors = sum(
        bool(re.search(pattern, normalized))
        for pattern in (
            r"\bINVOICE\b",
            r"\b(?:INV|INVOICE)[-/ ]*\d{4}[-/]\d+",
            r"\b(?:EGP|EUR|USD)\b",
            r"\b(?:TOTAL|VAT|TAX)\b",
            r"\b[A-Z]{4}\d{7}\b",
        )
    )
    score = (
        ocr_pass.average_confidence
        + min(ocr_pass.word_count, 100) * 0.05
        + anchors * 8
    )
    return score, ocr_pass


def _best_ocr_orientation(image: Image.Image) -> Tuple[Image.Image, OcrPassResult]:
    rotated = image.rotate(180, expand=True)
    upright_score, upright_pass = _orientation_score(image)
    rotated_score, rotated_pass = _orientation_score(rotated)
    if rotated_score > upright_score:
        return rotated, rotated_pass
    return image, upright_pass


def ocr_page(image: Image.Image, page_no: int) -> OcrPageResult:
    upright = preprocess_for_ocr(image)

    processed, orientation_pass = _best_ocr_orientation(upright)

    full_page_pass = _ocr_pass(processed, psm=4)
    full_text_11 = ""
    if (
        full_page_pass.word_count < _SPARSE_OCR_WORD_THRESHOLD
        or full_page_pass.average_confidence < _SPARSE_OCR_CONFIDENCE_THRESHOLD
    ):
        full_text_11 = _ocr_text(processed, psm=11)

    best_full_text = (
        full_page_pass.text
        if full_page_pass.average_confidence >= orientation_pass.average_confidence
        else orientation_pass.text
    )
    word_count = max(full_page_pass.word_count, orientation_pass.word_count)
    avg_conf = max(
        full_page_pass.average_confidence,
        orientation_pass.average_confidence,
    )

    merged = "\n".join(
        [
            "[OCR HEADER PSM6]",
            orientation_pass.header_text,
            "[OCR BODY PSM4]",
            full_page_pass.body_text,
            "[OCR FULL PAGE BEST]",
            best_full_text,
            "[OCR FULL PAGE SPARSE]",
            full_text_11,
        ]
    )

    return OcrPageResult(
        page=page_no,
        text=normalize_text(merged),
        word_count=word_count,
        average_confidence=avg_conf,
        rotated=processed is not upright,
    )


def ocr_pdf(pdf_bytes: bytes, dpi: Optional[int] = None) -> Dict[str, Any]:
    count_ocr_run()
    dpi = dpi if dpi is not None else settings.ocr_dpi
    # Each page runs its own Tesseract process, so pages are read side by side. A page is rendered only when a
    # worker is free: rendering every page first held ~12 MB per page at 200 DPI plus its OCR copies, and a
    # 20-page scan overran the 1 GB container on its own.
    free_workers = threading.BoundedSemaphore(_OCR_PAGE_WORKERS)
    futures: List["Future[OcrPageResult]"] = []
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        with ThreadPoolExecutor(max_workers=_OCR_PAGE_WORKERS) as pool:
            for page_no, page in enumerate(doc, start=1):
                free_workers.acquire()
                image = _page_image(page, dpi)
                # MuPDF keeps decoded scan images in a process-wide cache of up to 256 MB. Each page is
                # rendered once, so the cache only held memory (measured: ~220 MB left after a 20-page scan).
                fitz.TOOLS.store_shrink(100)
                future = pool.submit(ocr_page, image, page_no)
                future.add_done_callback(lambda _: free_workers.release())
                futures.append(future)
    finally:
        doc.close()
    results = [future.result() for future in futures]
    merged = "\n\n".join(f"--- PAGE {r.page} ---\n{r.text}" for r in results)
    avg = round(sum(r.average_confidence for r in results) / len(results), 2) if results else 0.0
    return {
        "raw_text": normalize_text(merged),
        "pages": [r.__dict__ for r in results],
        "ocr_summary": {
            "page_count": len(results),
            "average_confidence": avg,
            "total_word_count": sum(r.word_count for r in results),
            "rotated_pages": [r.page for r in results if r.rotated],
        },
    }
