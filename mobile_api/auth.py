"""Autenticación por token (Bearer o ?token= para SSE y media)."""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, Query, Request


def _extract_token(authorization: str | None, token: str | None) -> str:
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            return value.strip()
    return (token or "").strip()


async def require_auth(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None, description="Token para SSE y media"),
) -> None:
    settings = request.app.state.settings
    if not settings.auth_required:
        return
    supplied = _extract_token(authorization, token)
    if not supplied or not hmac.compare_digest(supplied, settings.token):
        raise HTTPException(
            status_code=401,
            detail="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )
