"""Key source and issuer checks for Supabase user tokens on /api routes."""

import base64
import json
import logging

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException
from jwt import PyJWKClient
from jwt.algorithms import ECAlgorithm
from jwt.exceptions import PyJWKClientConnectionError

from app import auth
from hub import auth as hub_auth

PROJECT_URL = "https://project-ref.supabase.co"
ISSUER = f"{PROJECT_URL}/auth/v1"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
HS_SECRET = "test-supabase-secret-32-bytes-ok"


def _token(key, *, alg: str = "ES256", kid: str = "k1", **claims) -> str:
    payload = {"sub": "user-123", "aud": "authenticated", "exp": 9999999999, **claims}
    return jwt.encode(payload, key, algorithm=alg, headers={"kid": kid})


@pytest.fixture
def project_key(monkeypatch):
    """Configure one Supabase project and return its signing key."""
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="k1", alg="ES256", use="sig")

    def fetch_data(self):
        assert self.uri == JWKS_URL
        return {"keys": [jwk]}

    monkeypatch.setattr(PyJWKClient, "fetch_data", fetch_data)
    monkeypatch.setattr(hub_auth, "SUPABASE_URL", PROJECT_URL)
    monkeypatch.setattr(auth, "_jwks_client", PyJWKClient(JWKS_URL))
    return key


def _assert_invalid(token: str) -> None:
    with pytest.raises(HTTPException) as exc:
        auth._decode_supabase_token(token)
    assert exc.value.status_code == 401
    assert exc.value.detail == "Invalid token"


def test_configured_issuer_is_accepted(project_key):
    payload = auth._decode_supabase_token(_token(project_key, iss=ISSUER))
    assert payload["sub"] == "user-123"


@pytest.mark.parametrize("kid", ["k1", "k2"])
def test_other_issuer_and_key_is_rejected(project_key, kid):
    other_key = ec.generate_private_key(ec.SECP256R1())
    _assert_invalid(_token(other_key, kid=kid, iss="https://other.example.test/auth/v1"))


def test_other_key_with_configured_issuer_is_rejected(project_key):
    _assert_invalid(_token(ec.generate_private_key(ec.SECP256R1()), iss=ISSUER))


def test_issuer_mismatch_is_rejected(project_key):
    _assert_invalid(_token(project_key, iss="https://other.example.test/auth/v1"))


def test_missing_issuer_is_rejected(project_key):
    _assert_invalid(_token(project_key))


def test_unconfigured_key_source_is_rejected(project_key, monkeypatch):
    monkeypatch.setattr(auth, "_jwks_client", None)
    with pytest.raises(HTTPException) as exc:
        auth._decode_supabase_token(_token(project_key, iss=ISSUER))
    assert exc.value.status_code == 401


def test_key_fetch_failure_returns_503(project_key, monkeypatch, caplog):
    def fetch_data(self):
        raise PyJWKClientConnectionError("connection refused")

    monkeypatch.setattr(PyJWKClient, "fetch_data", fetch_data)
    token = _token(project_key, iss=ISSUER)
    with caplog.at_level(logging.WARNING, logger="app.auth"):
        with pytest.raises(HTTPException) as exc:
            auth._decode_supabase_token(token)
    assert exc.value.status_code == 503
    assert "connection refused" in caplog.text
    assert token not in caplog.text


def test_non_string_kid_header_is_rejected():
    header = base64.urlsafe_b64encode(b'{"alg":"ES256","kid":1}').rstrip(b"=").decode()
    _assert_invalid(f"{header}.e30.c2ln")


def test_hs256_is_still_accepted(project_key, monkeypatch):
    monkeypatch.setattr(auth, "SUPABASE_JWT_SECRET", HS_SECRET)
    payload = auth._decode_supabase_token(_token(HS_SECRET, alg="HS256"))
    assert payload["sub"] == "user-123"


@pytest.mark.parametrize(
    ("jwks_url", "project_url", "expected"),
    [
        (None, PROJECT_URL, JWKS_URL),
        (None, f"{PROJECT_URL}/", JWKS_URL),
        ("https://keys.example.test/jwks.json", PROJECT_URL, "https://keys.example.test/jwks.json"),
        (None, None, None),
    ],
)
def test_jwks_url_resolution(monkeypatch, jwks_url, project_url, expected):
    monkeypatch.setattr(hub_auth, "SUPABASE_JWT_JWKS_URL", jwks_url)
    monkeypatch.setattr(hub_auth, "SUPABASE_URL", project_url)
    assert hub_auth._supabase_jwks_url() == expected
