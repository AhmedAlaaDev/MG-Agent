"""X-API-Key check for the observability data routes, as the D365FO middleware protects its admin logs.

The key is OBSERVABILITY_API_KEY. When it is not set the data routes answer 503, so they are never open by
default.
"""

import hmac

from fastapi import Header, HTTPException

from app.core.config import settings


def require_observability_key(x_api_key: str = Header(default="", alias="X-API-Key")) -> None:
    expected = settings.observability_api_key.strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Observability is not configured. Set OBSERVABILITY_API_KEY.")
    if not hmac.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="A valid X-API-Key is required.")
