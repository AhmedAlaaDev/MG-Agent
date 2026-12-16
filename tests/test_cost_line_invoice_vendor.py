"""The supplier lookup a posted cost line gets, after the Vendor (mesco_vendor) migration."""
import pytest
from requests import HTTPError, Response

from app.api.routers import invoices

VENDOR_ID = "a6144876-10e7-f011-8544-6045bd8b6d18"  # Vendor "Saco Egypt"
SHIPPING_LINE_ID = "1222aee4-7264-ef11-bfe3-00224888a24f"  # legacy Shipping Line "Saco Shipping Egypt"


class _Client:
    """Answers like DataverseClientService: a missing record raises HTTPError, others return 200."""

    def __init__(self, vendors=(), error_status=None):
        self.vendors = set(vendors)
        self.error_status = error_status
        self.reads = []

    def get(self, url):
        self.reads.append(url)
        status = self.error_status or (200 if any(v in url for v in self.vendors) else 404)
        response = Response()
        response.status_code = status
        if status != 200:
            raise HTTPError(response=response)
        return response


@pytest.fixture(autouse=True)
def _empty_cache(monkeypatch):
    monkeypatch.setattr(invoices, "_VENDOR_RECORD_CACHE", {})


def test_a_vendor_from_the_review_screen_is_written_to_the_invoice_vendor_lookup():
    binding = invoices._invoice_vendor_binding(_Client(vendors=[VENDOR_ID]), VENDOR_ID)

    assert binding == {"mesco_InvoiceVendor@odata.bind": f"/mesco_vendors({VENDOR_ID})"}


def test_a_shipping_line_from_the_extractors_own_matching_keeps_the_legacy_lookup():
    binding = invoices._invoice_vendor_binding(_Client(), SHIPPING_LINE_ID)

    assert binding == {"mesco_invoicevendor_shippingline@odata.bind": f"/mesco_shippinglines({SHIPPING_LINE_ID})"}


def test_each_supplier_is_read_once():
    client = _Client(vendors=[VENDOR_ID])

    for _ in range(3):
        invoices._invoice_vendor_binding(client, VENDOR_ID)
        invoices._invoice_vendor_binding(client, SHIPPING_LINE_ID)

    assert len(client.reads) == 2


def test_a_dataverse_failure_is_not_taken_for_a_missing_vendor():
    with pytest.raises(HTTPError):
        invoices._invoice_vendor_binding(_Client(error_status=503), VENDOR_ID)
    assert invoices._VENDOR_RECORD_CACHE == {}
