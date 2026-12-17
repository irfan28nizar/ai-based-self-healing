"""One shared admin token for the endpoints that can change what the system does.

Phase 8, slice 8.2 (decision D26: the owner is the only admin). The token comes from
the ADMIN_TOKEN environment variable. It is compared in constant time and never
logged, stored or echoed. If it is missing or too short the guarded endpoints refuse
every request (fail closed) instead of falling back to open access.
"""
from __future__ import annotations

import hmac
import os

from fastapi import Header, HTTPException

MIN_TOKEN_LENGTH = 16


def admin_token() -> str:
    return os.getenv("ADMIN_TOKEN", "")


def check_admin_token(authorization: str | None) -> None:
    token = admin_token()
    if len(token) < MIN_TOKEN_LENGTH:
        raise HTTPException(
            status_code=503,
            detail=f"admin token is not configured (ADMIN_TOKEN, at least {MIN_TOKEN_LENGTH} characters); write endpoints are disabled",
        )
    scheme, _, given = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.encode(), token.encode()):
        raise HTTPException(
            status_code=401,
            detail="missing or invalid admin token",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def require_admin(authorization: str | None = Header(default=None)) -> None:
    """FastAPI dependency: use as ``dependencies=[Depends(require_admin)]``."""
    check_admin_token(authorization)
