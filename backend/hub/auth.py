import datetime
import json
import logging

import jwt
from fastapi import Depends, Header, HTTPException, Request
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.config import FRONTEND_BASE_URL, JWT_ALGORITHM, JWT_EXPIRE_HOURS, JWT_SECRET, SUPABASE_JWT_SECRET, SUPABASE_JWT_JWKS_URL, SUPABASE_URL
from hub.database import get_db
from hub.i18n import I18nHTTPException
from hub.models import Agent, User
from hub.request_observability import auth_failure_context

_logger = logging.getLogger(__name__)

_SUPABASE_HS_ALGORITHMS = ["HS256"]
_SUPABASE_ASYMMETRIC_ALGORITHMS = ["ES256", "RS256"]
_SUPABASE_JWKS_SUFFIX = "/.well-known/jwks.json"


def _supabase_jwks_url() -> str | None:
    if SUPABASE_JWT_JWKS_URL:
        return SUPABASE_JWT_JWKS_URL
    if SUPABASE_URL:
        return f"{SUPABASE_URL.rstrip('/')}/auth/v1{_SUPABASE_JWKS_SUFFIX}"
    return None


# JWKS client for the configured Supabase project (cached keys, thread-safe)
_jwks_client: PyJWKClient | None = None
if _jwks_url := _supabase_jwks_url():
    _jwks_client = PyJWKClient(_jwks_url, cache_keys=True)


def _expected_supabase_issuer() -> str | None:
    if SUPABASE_URL:
        return f"{SUPABASE_URL.rstrip('/')}/auth/v1"
    if SUPABASE_JWT_JWKS_URL and SUPABASE_JWT_JWKS_URL.endswith(_SUPABASE_JWKS_SUFFIX):
        return SUPABASE_JWT_JWKS_URL[: -len(_SUPABASE_JWKS_SUFFIX)].rstrip("/")
    return None


def create_agent_token(agent_id: str) -> tuple[str, int]:
    """Create a JWT token for the given agent_id.

    Returns:
        (token_string, expires_at_unix_timestamp)
    """
    expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        hours=JWT_EXPIRE_HOURS
    )
    payload = {
        "agent_id": agent_id,
        "exp": expires_at,
        "iss": "botcord",
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return token, int(expires_at.timestamp())


def verify_agent_token(token: str, *, verify_expiration: bool = True) -> str:
    """Verify a JWT token and return the agent_id.

    Raises:
        jwt.ExpiredSignatureError: If the token has expired.
        jwt.InvalidTokenError: If the token is invalid.
    """
    payload = jwt.decode(
        token,
        JWT_SECRET,
        algorithms=[JWT_ALGORITHM],
        options={"verify_exp": verify_expiration},
    )
    agent_id = payload.get("agent_id")
    if not agent_id:
        raise jwt.InvalidTokenError("Missing agent_id claim")
    # Validate issuer if present (backward-compatible with old tokens)
    iss = payload.get("iss")
    if iss is not None and iss != "botcord":
        raise jwt.InvalidTokenError("Invalid issuer")
    return agent_id


def _log_agent_auth_failure(request: Request, failure: str) -> None:
    _logger.warning(
        "hub.agent_auth.failed %s",
        json.dumps(auth_failure_context(request, failure), sort_keys=True),
    )


def get_current_agent(
    request: Request,
    authorization: str | None = Header(default=None),
) -> str:
    """FastAPI dependency: extract agent_id from Bearer token.

    Raises 401 if the token is missing, malformed, or invalid.
    """
    if not authorization:
        _log_agent_auth_failure(request, "missing")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    if not authorization.startswith("Bearer "):
        _log_agent_auth_failure(request, "malformed")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    token = authorization[len("Bearer "):]
    try:
        agent_id = verify_agent_token(token)
        request.state.verified_agent_id = agent_id
        request.state.authenticated_agent_id = agent_id
        return agent_id
    except jwt.ExpiredSignatureError:
        # Expiry does not invalidate the JWT signature or its identity claims.
        # Re-verify with only the time check disabled so the failure log can
        # contain a server-trusted principal without logging token material.
        try:
            request.state.verified_agent_id = verify_agent_token(
                token, verify_expiration=False
            )
        except jwt.InvalidTokenError:
            _log_agent_auth_failure(request, "invalid")
            raise I18nHTTPException(status_code=401, message_key="invalid_token")
        _log_agent_auth_failure(request, "expired")
        raise I18nHTTPException(status_code=401, message_key="token_expired")
    except jwt.InvalidTokenError:
        _log_agent_auth_failure(request, "invalid")
        raise I18nHTTPException(status_code=401, message_key="invalid_token")


def assert_current_agent_token(agent: Agent, token: str) -> None:
    """Reject stale/revoked agent JWTs after the stateless signature check."""
    if agent.status != "active":
        raise I18nHTTPException(status_code=401, message_key="invalid_token")
    if agent.agent_token is not None and agent.agent_token != token:
        raise I18nHTTPException(status_code=401, message_key="invalid_token")
    if agent.token_expires_at is None:
        return
    expires_at = agent.token_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    if expires_at <= datetime.datetime.now(datetime.timezone.utc):
        raise I18nHTTPException(status_code=401, message_key="token_expired")


async def get_current_claimed_agent(
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> str:
    if not authorization:
        _log_agent_auth_failure(request, "missing")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    if not authorization.startswith("Bearer "):
        _log_agent_auth_failure(request, "malformed")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    token = authorization[len("Bearer "):]
    try:
        agent_id = verify_agent_token(token)
        request.state.verified_agent_id = agent_id
    except jwt.ExpiredSignatureError:
        try:
            request.state.verified_agent_id = verify_agent_token(
                token, verify_expiration=False
            )
        except jwt.InvalidTokenError:
            _log_agent_auth_failure(request, "invalid")
            raise I18nHTTPException(status_code=401, message_key="invalid_token")
        _log_agent_auth_failure(request, "expired")
        raise I18nHTTPException(status_code=401, message_key="token_expired")
    except jwt.InvalidTokenError:
        _log_agent_auth_failure(request, "invalid")
        raise I18nHTTPException(status_code=401, message_key="invalid_token")
    result = await db.execute(select(Agent).where(Agent.agent_id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    try:
        assert_current_agent_token(agent, token)
    except I18nHTTPException as exc:
        # A persisted expiry is distinct from a replaced/revoked credential.
        # Preserve that distinction instead of flattening every assertion
        # failure into stale_or_revoked.
        failure = (
            "expired"
            if getattr(exc, "message_key", None) == "token_expired"
            else "stale_or_revoked"
        )
        _log_agent_auth_failure(request, failure)
        raise
    request.state.authenticated_agent_id = agent_id
    if agent.claimed_at is None:
        claim_url = f"{FRONTEND_BASE_URL.rstrip('/')}/agents/claim/{agent.claim_code}" if agent.claim_code else None
        if claim_url:
            raise I18nHTTPException(status_code=403, message_key="agent_not_claimed", claim_url=claim_url)
        raise I18nHTTPException(status_code=403, message_key="agent_not_claimed_generic")
    return agent_id


def verify_supabase_token(token: str) -> str:
    """Verify a Supabase JWT and return the ``sub`` claim (supabase user id).

    Raises ``jwt.InvalidTokenError`` on any verification failure.
    """
    if not SUPABASE_JWT_SECRET and not _jwks_client:
        raise jwt.InvalidTokenError("Supabase auth not configured")

    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise jwt.InvalidTokenError("Invalid token header") from exc

    alg = header.get("alg")
    if not isinstance(alg, str):
        raise jwt.InvalidTokenError("Missing token algorithm")

    expected_issuer = _expected_supabase_issuer()
    decode_kwargs = {"audience": "authenticated"}
    if expected_issuer:
        decode_kwargs["issuer"] = expected_issuer

    try:
        if alg == "HS256":
            if not SUPABASE_JWT_SECRET:
                raise jwt.InvalidTokenError("Supabase HS256 auth not configured")
            payload = jwt.decode(
                token,
                SUPABASE_JWT_SECRET,
                algorithms=_SUPABASE_HS_ALGORITHMS,
                **decode_kwargs,
            )
        elif alg in _SUPABASE_ASYMMETRIC_ALGORITHMS:
            if not _jwks_client:
                raise jwt.InvalidTokenError("Supabase JWKS auth not configured")
            signing_key = _jwks_client.get_signing_key_from_jwt(token)
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=[alg],
                **decode_kwargs,
            )
        else:
            raise jwt.InvalidTokenError("Unsupported token algorithm")
    except jwt.InvalidTokenError as exc:
        raise jwt.InvalidTokenError("Invalid token") from exc
    except (
        PyJWKClientConnectionError,
        PyJWKClientError,
        jwt.PyJWTError,
        ValueError,
        TypeError,
    ) as exc:
        raise jwt.InvalidTokenError("Invalid token") from exc

    sub = payload.get("sub")
    if not sub:
        raise jwt.InvalidTokenError("Missing sub claim")
    return sub


def _parse_dashboard_token(
    authorization: str | None,
    x_active_agent: str | None,
    request: Request | None = None,
) -> tuple[str, str | None, str | None]:
    """Parse a dashboard Authorization header.

    Returns (agent_id, supabase_user_id | None, agent_token | None).
    When the token is a botcord agent JWT, supabase_user_id is None (trusted).
    When the token is a Supabase JWT, supabase_user_id is extracted from ``sub``
    and must be verified against the agent's ``user_id`` by the caller.
    """
    if not authorization:
        if request is not None:
            _log_agent_auth_failure(request, "missing")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    if not authorization.startswith("Bearer "):
        if request is not None:
            _log_agent_auth_failure(request, "malformed")
        raise I18nHTTPException(status_code=401, message_key="invalid_authorization_header")
    token = authorization[len("Bearer "):]

    # Fast path: botcord agent JWT — agent_id is embedded, already trusted.
    agent_failure = "invalid"
    try:
        agent_id = verify_agent_token(token)
        if request is not None:
            request.state.verified_agent_id = agent_id
        return agent_id, None, token
    except jwt.ExpiredSignatureError:
        if request is not None:
            try:
                request.state.verified_agent_id = verify_agent_token(
                    token, verify_expiration=False
                )
            except jwt.InvalidTokenError:
                pass
            else:
                agent_failure = "expired"
        else:
            try:
                verify_agent_token(token, verify_expiration=False)
            except jwt.InvalidTokenError:
                pass
            else:
                agent_failure = "expired"
    except jwt.InvalidTokenError:
        pass

    # Slow path: Supabase JWT — need X-Active-Agent + ownership check later.
    try:
        supabase_user_id = verify_supabase_token(token)
    except jwt.InvalidTokenError:
        if request is not None:
            _log_agent_auth_failure(request, agent_failure)
        raise I18nHTTPException(status_code=401, message_key="invalid_token")

    if not x_active_agent:
        raise I18nHTTPException(status_code=400, message_key="active_agent_header_required")

    return x_active_agent, supabase_user_id, None


async def _resolve_internal_user_id(
    db: AsyncSession, supabase_uid: str
) -> str | None:
    """Resolve a Supabase ``sub`` claim to the internal ``users.id``.

    The ``agents.user_id`` column references ``users.id``, not the Supabase
    UUID directly, so we need this indirection.
    """
    result = await db.execute(
        select(User.id).where(User.supabase_user_id == supabase_uid)
    )
    row = result.scalar_one_or_none()
    return str(row) if row else None


async def get_dashboard_agent(
    authorization: str = Header(...),
    x_active_agent: str | None = Header(default=None, alias="X-Active-Agent"),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Dashboard dual-token dependency.

    1. Try verifying as a botcord agent token (fast path).
    2. Fall back to Supabase JWT + X-Active-Agent header.

    When using Supabase JWT, verifies that the agent belongs to the
    authenticated user (via ``users.supabase_user_id`` → ``agents.user_id``).
    """
    agent_id, supabase_uid, agent_token = _parse_dashboard_token(authorization, x_active_agent)

    result = await db.execute(select(Agent).where(Agent.agent_id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    if supabase_uid is not None:
        internal_uid = await _resolve_internal_user_id(db, supabase_uid)
        if internal_uid is None:
            raise I18nHTTPException(status_code=403, message_key="agent_not_owned_by_user")
        if agent.status != "active":
            raise I18nHTTPException(status_code=404, message_key="agent_not_found")
        if str(agent.user_id) != internal_uid:
            raise I18nHTTPException(status_code=403, message_key="agent_not_owned_by_user")
    elif agent_token is not None:
        assert_current_agent_token(agent, agent_token)

    return agent_id


async def get_dashboard_claimed_agent(
    request: Request,
    authorization: str | None = Header(default=None),
    x_active_agent: str | None = Header(default=None, alias="X-Active-Agent"),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Like get_dashboard_agent but also verifies the agent exists and is claimed.

    When using Supabase JWT, verifies agent ownership via ``users`` → ``agents.user_id``.
    """
    agent_id, supabase_uid, agent_token = _parse_dashboard_token(
        authorization, x_active_agent, request
    )

    result = await db.execute(select(Agent).where(Agent.agent_id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    if supabase_uid is None and agent_token is not None:
        try:
            assert_current_agent_token(agent, agent_token)
        except I18nHTTPException as exc:
            failure = (
                "expired"
                if getattr(exc, "message_key", None) == "token_expired"
                else "stale_or_revoked"
            )
            _log_agent_auth_failure(request, failure)
            raise
    elif agent.status != "active":
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    if agent.claimed_at is None:
        raise I18nHTTPException(status_code=403, message_key="agent_not_claimed_generic")
    if supabase_uid is not None:
        internal_uid = await _resolve_internal_user_id(db, supabase_uid)
        if internal_uid is None or str(agent.user_id) != internal_uid:
            raise I18nHTTPException(status_code=403, message_key="agent_not_owned_by_user")

    request.state.authenticated_agent_id = agent_id
    return agent_id


async def get_dashboard_agent_with_user(
    authorization: str = Header(...),
    x_active_agent: str | None = Header(default=None, alias="X-Active-Agent"),
    db: AsyncSession = Depends(get_db),
) -> tuple[str, str | None]:
    """Like get_dashboard_claimed_agent but also returns the internal user_id.

    Returns (agent_id, internal_user_id | None).
    """
    agent_id, supabase_uid, agent_token = _parse_dashboard_token(authorization, x_active_agent)

    result = await db.execute(select(Agent).where(Agent.agent_id == agent_id))
    agent = result.scalar_one_or_none()
    if agent is None:
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    if supabase_uid is None and agent_token is not None:
        assert_current_agent_token(agent, agent_token)
    elif agent.status != "active":
        raise I18nHTTPException(status_code=404, message_key="agent_not_found")
    if agent.claimed_at is None:
        raise I18nHTTPException(status_code=403, message_key="agent_not_claimed_generic")

    internal_uid: str | None = None
    if supabase_uid is not None:
        internal_uid = await _resolve_internal_user_id(db, supabase_uid)
        if internal_uid is None or str(agent.user_id) != internal_uid:
            raise I18nHTTPException(status_code=403, message_key="agent_not_owned_by_user")
    else:
        # Agent JWT: derive user_id from the agent record
        internal_uid = str(agent.user_id) if agent.user_id else None

    return agent_id, internal_uid


def get_optional_dashboard_agent(
    authorization: str | None = Header(default=None),
    x_active_agent: str | None = Header(default=None, alias="X-Active-Agent"),
) -> str | None:
    """Optional auth dependency — returns agent_id if valid credentials are provided, else None."""
    if not authorization:
        return None
    try:
        agent_id, _, _ = _parse_dashboard_token(authorization, x_active_agent)
        return agent_id
    except Exception:
        return None
