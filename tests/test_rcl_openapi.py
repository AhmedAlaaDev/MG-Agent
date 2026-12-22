"""The RCL upload routes in the OpenAPI document: file pickers, the Ticket scheme and the documented refusals.

Documentation only. The behaviour of each route is tested in its own file.
"""

from app.main import app

EXTRACT_PATHS = ("/api/rcl-sales/extract", "/api/rcl-costs/extract")
UPLOAD_PATHS = (*EXTRACT_PATHS, "/api/rcl-sales/submit")


def _spec() -> dict:
    return app.openapi()


def _file_field(spec: dict, path: str) -> dict:
    body_ref = spec["paths"][path]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]["$ref"]
    return spec["components"]["schemas"][body_ref.rsplit("/", 1)[-1]]["properties"]["file"]


def test_every_rcl_upload_field_is_a_binary_file_picker():
    spec = _spec()
    for path in UPLOAD_PATHS:
        field = _file_field(spec, path)
        target = field["items"] if field["type"] == "array" else field
        assert target["format"] == "binary", path
        assert "contentMediaType" not in target, path


def test_the_extract_routes_declare_the_ticket_scheme_and_the_submit_route_keeps_its_header():
    spec = _spec()
    assert spec["components"]["securitySchemes"]["MGOperationTicket"]["name"] == "Authorization"
    for path in EXTRACT_PATHS:
        assert spec["paths"][path]["post"]["security"] == [{"MGOperationTicket": []}], path
    assert "security" not in spec["paths"]["/api/rcl-sales/submit"]["post"]
    header_names = [p["name"] for p in spec["paths"]["/api/rcl-sales/submit"]["post"].get("parameters", [])]
    assert "authorization" in header_names


def test_the_refusals_the_routes_return_are_documented():
    spec = _spec()
    for path in UPLOAD_PATHS:
        responses = spec["paths"][path]["post"]["responses"]
        for status in ("401", "403", "413", "429", "503"):
            assert status in responses, (path, status)


def test_the_hidden_legacy_routes_stay_out_of_the_document():
    assert "/extract/invoice/rcl-import/submit" not in _spec()["paths"]
    assert "/extract/invoice/rcl-import/parse" not in _spec()["paths"]
