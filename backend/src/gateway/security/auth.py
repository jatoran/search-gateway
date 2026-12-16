from typing import Optional

import hashlib
import hmac
import os

from fastapi import Header, HTTPException, Request

from gateway.util.common import parse_kv_env


API_KEYS = parse_kv_env(os.environ.get("API_KEYS"))
API_KEYS_SHA256 = parse_kv_env(os.environ.get("API_KEYS_SHA256"))  # client:hex_sha256(api_key)
HMAC_SECRETS = parse_kv_env(os.environ.get("HMAC_SECRETS"))  # client:hmac_secret
ADMIN_CLIENT_IDS = set((os.environ.get("ADMIN_CLIENT_IDS", "") or "").split(",")) if os.environ.get("ADMIN_CLIENT_IDS") else set()


async def require_client(
    request: Request,
    x_client_id: Optional[str] = Header(None, alias="X-Client-Id"),
    x_api_key: Optional[str] = Header(None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(None, alias="X-Signature"),
):
    if not x_client_id:
        raise HTTPException(status_code=400, detail="Missing X-Client-Id")
    # API key enforcement (plain or SHA256) only for listed clients
    if API_KEYS and x_client_id in API_KEYS:
        expected = API_KEYS.get(x_client_id)
        if expected != (x_api_key or ""):
            raise HTTPException(status_code=401, detail="Invalid API key")
    if API_KEYS_SHA256 and x_client_id in API_KEYS_SHA256:
        expected_hash = API_KEYS_SHA256.get(x_client_id)
        if not x_api_key or hashlib.sha256(x_api_key.encode()).hexdigest() != expected_hash:
            raise HTTPException(status_code=401, detail="Invalid API key (sha256)")
    # Optional HMAC signature enforcement for clients with HMAC secret
    if HMAC_SECRETS and x_client_id in HMAC_SECRETS:
        secret = HMAC_SECRETS[x_client_id].encode()
        body = await request.body()
        sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
        if (x_signature or "") != sig:
            raise HTTPException(status_code=401, detail="Invalid signature")
    return x_client_id


async def require_admin(x_client_id: str = Header(..., alias="X-Client-Id")):
    # Simple RBAC: admins by env ADMIN_CLIENT_IDS
    if x_client_id not in ADMIN_CLIENT_IDS:
        raise HTTPException(status_code=403, detail="admin_required")
    return x_client_id
