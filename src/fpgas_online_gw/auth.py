"""The tokens of the web servers. The gateway keeps only each token's name and SHA-256, never the token."""

import hashlib
import secrets
from hmac import compare_digest


def new_token():
    """(a new token, its SHA-256 as the configuration file wants it)"""
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


def name_of(authorization, tokens):
    """The name of the token that the request's Authorization headers carry (`authorization`: their raw values), or
    None. `tokens` is {name: digest}. Every digest is compared, in constant time, so the time taken says nothing."""
    if len(authorization) != 1:
        return None
    scheme, _, token = authorization[0].partition(b" ")
    if scheme.lower() != b"bearer" or not token:
        return None
    digest = hashlib.sha256(token).digest()
    found = None
    for name, stored in tokens.items():
        if compare_digest(digest, stored):
            found = name
    return found
