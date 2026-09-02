"""Bearer-token auth.

GETs are public; POSTs, ``WS /api/events`` and ``GET /api/board/<slug>/shell-url``
require ``Authorization: Bearer <token>`` (the events socket also accepts
``?token=``). Tokens come from ``gw-secrets.yaml``; a bad or absent token is a
401 — with no tokens configured every protected route is a 401, which is the
safe default for a half-deployed gateway.
"""

from __future__ import annotations

import hmac

from fpgas_online_gw.config import Secrets


def token_ok(secrets: Secrets, token: str | None) -> bool:
    if not token:
        return False
    return any(hmac.compare_digest(token, good) for good in secrets.tokens.values())


def bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer …`` header value."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


def header_ok(secrets: Secrets, authorization: str | None) -> bool:
    return token_ok(secrets, bearer_token(authorization))
