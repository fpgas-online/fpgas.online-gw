import hashlib
import hmac

import pytest

from fpgas_online_gw import auth

TOKENS = {"web": hashlib.sha256(b"one").digest(), "other": hashlib.sha256(b"two").digest(),
          "of-nothing": hashlib.sha256(b"").digest()}


def test_each_token_gives_its_own_name():
    assert auth.name_of([b"Bearer one"], TOKENS) == "web"
    assert auth.name_of([b"bearer two"], TOKENS) == "other"


@pytest.mark.parametrize("headers", [
    [], [b""], [b"Bearer"], [b"Bearer "], [b"Bearer three"], [b"one"], [b"Basic one"], [b"Bearer one two"],
    [b"Bearer \xff"], [b"Bearer one", b"Bearer one"],
    # an empty token, whatever the file holds
    [b"Bearer "], [b"bearer"],
    # the digest in the file is not a token
    [b"Bearer " + TOKENS["web"].hex().encode()],
])
def test_nothing_else_is_a_token(headers):
    assert auth.name_of(headers, TOKENS) is None


def test_every_stored_token_is_compared_in_constant_time(monkeypatch):
    compared = []

    def compare(a, b):
        compared.append(b)
        return hmac.compare_digest(a, b)

    monkeypatch.setattr(auth, "compare_digest", compare)
    assert auth.name_of([b"Bearer one"], TOKENS) == "web"
    assert compared == list(TOKENS.values())


def test_a_new_token_is_long_random_and_fits_its_digest():
    token, digest = auth.new_token()
    assert len(token) >= 43  # 32 random bytes
    assert hashlib.sha256(token.encode()).hexdigest() == digest
    assert auth.new_token()[0] != token
