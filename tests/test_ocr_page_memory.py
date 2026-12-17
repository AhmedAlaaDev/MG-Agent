"""OCR must hold only the pages it is reading: rendering a whole scan first overran the 1 GB container."""
import threading
import time

import fitz

from app.infrastructure.pdf import ocr_extractor


def _blank_pdf(pages: int) -> bytes:
    pdf = fitz.open()
    for _ in range(pages):
        pdf.new_page(width=200, height=300)
    return pdf.tobytes()


def test_scan_pages_are_rendered_only_when_a_worker_can_read_them(monkeypatch):
    lock = threading.Lock()
    pages = {"held": 0, "peak": 0}
    render = ocr_extractor._page_image

    def counting_render(page, dpi):
        with lock:
            pages["held"] += 1
            pages["peak"] = max(pages["peak"], pages["held"])
        return render(page, dpi)

    def slow_ocr(_image, page_no):
        time.sleep(0.02)
        with lock:
            pages["held"] -= 1
        return ocr_extractor.OcrPageResult(page=page_no, text=f"page {page_no}", word_count=2, average_confidence=90.0)

    monkeypatch.setattr(ocr_extractor, "_page_image", counting_render)
    monkeypatch.setattr(ocr_extractor, "ocr_page", slow_ocr)

    result = ocr_extractor.ocr_pdf(_blank_pdf(12), dpi=20)

    assert pages["peak"] == ocr_extractor._OCR_PAGE_WORKERS
    assert [page["page"] for page in result["pages"]] == list(range(1, 13))
    assert result["ocr_summary"]["page_count"] == 12
