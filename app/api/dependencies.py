import hashlib
import uuid

from fastapi import Depends, Header, HTTPException

from app.config import settings
from app.db import get_db
from app.observability.logging import bind_request_context


def get_tenant_id(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> uuid.UUID:
    """Resolve the tenant from the API key. The caller never names its own tenant."""
    digest = hashlib.sha256((x_api_key or "").encode()).hexdigest()
    tid = settings.API_KEYS.get(digest)
    if x_api_key is None or tid is None:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    bind_request_context(tenant_id=str(tid))
    return tid


TenantDep = Depends(get_tenant_id)
DBDep = Depends(get_db)
