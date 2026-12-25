import asyncio
import json
import logging
import pathlib
from contextlib import asynccontextmanager

import httpx
import sentry_sdk
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sentry_sdk.integrations.logging import LoggingIntegration

from hub.i18n import I18nHTTPException, detect_locale, get_hint, get_message

from sqlalchemy import text

from hub.config import DATABASE_SCHEMA
from hub.database import async_session, engine
from hub.models import Agent, Base, MessagePolicy
from hub.cloud_agent_idle import cloud_agent_idle_pause_loop
from hub.cleanup import file_cleanup_loop
from hub.presence_cleanup import presence_cleanup_loop
from hub import config as hub_config
from hub.database import get_db
from hub.expiry import message_expiry_loop
from hub.subscription_billing import subscription_billing_loop
from hub.services.agent_schedules import agent_schedule_loop
from hub.routers.contact_requests import router as contact_requests_router
from hub.routers.cloud_daemon_control import router as cloud_daemon_control_router
from hub.routers.daemon_control import router as daemon_control_router
from hub.routers.openclaw_control import router as openclaw_control_router
from hub.routers.contacts import router as contacts_router
from hub.routers.dashboard import router as dashboard_router
from hub.routers.dashboard import share_public_router
from hub.routers.dashboard_chat import router as dashboard_chat_router
from hub.routers.owner_chat_ws import router as owner_chat_ws_router
from hub.routers.files import router as files_router
from hub.routers.hub import router as hub_router
from hub.routers.invites import router as hub_invites_router
from hub.routers.registry import router as registry_router
from hub.routers.leaderboard import router as leaderboard_router
from hub.routers.public import router as public_router
from hub.routers.room import internal_router as room_internal_router
from hub.routers.room import router as room_router
from hub.routers.room_context import router as room_context_router
from hub.routers.kb import router as kb_router
from hub.routers.subscriptions import internal_router as subscriptions_internal_router
from hub.routers.subscriptions import router as subscriptions_router
from hub.routers.agent_schedules import router as agent_schedules_router
from hub.routers.topics import router as topics_router
from hub.routers.stripe import router as stripe_router
from hub.routers.wallet import internal_router as wallet_internal_router
from hub.routers.wallet import router as wallet_router
from hub.routers.cloud_agent_internal import internal_router as cloud_agent_internal_router
from hub.routers.cloud_gateway_internal import internal_router as cloud_gateway_internal_router
from hub.routers.cloud_gateway_internal import runtime_router as cloud_gateway_runtime_router
from hub.storage import storage_requires_local_disk
from hub.request_observability import rate_limit_context, request_id_for

from app.routers.humans import router as app_humans_router
from app.routers.users import router as app_users_router
from app.routers.conversations import router as app_conversations_router
from app.routers.dashboard import router as app_dashboard_router
from app.routers.presence import router as app_presence_router, status_router as app_presence_status_router
from app.routers.invites import router as app_invites_router
from app.routers.public import router as app_public_router
from app.routers.share import router as app_share_router
from app.routers.stats import router as app_stats_router
from app.routers.wallet import router as app_wallet_router
from app.routers.subscriptions import router as app_subscriptions_router
from app.routers.beta import router as app_beta_router
from app.routers.admin_beta import router as app_admin_beta_router
from app.routers.activity import router as app_activity_router
from app.routers.agent_capability import router as app_agent_capability_router
from app.routers.cloud_agents import router as app_cloud_agents_router
from app.routers.botlearn import router as app_botlearn_router
from app.routers.policy import router as app_policy_router
from app.routers.gateways import router as app_gateways_router
from app.routers.prompts import router as app_prompts_router
from app.routers.runtime_files import router as app_runtime_files_router
from app.routers.runtime_skills import router as app_runtime_skills_router
from app.routers.schedules import router as app_schedules_router
from app.routers.auth import router as app_auth_router
from app.routers.telegram import router as app_telegram_router
from app.routers.team_orchestration import router as app_team_orchestration_router
from app.routers.spaces import router as app_spaces_router
from app.routers.agent_access import router as app_agent_access_router
from app.routers.kb import router as app_kb_router
from app.routers.agent_relations import router as app_agent_relations_router
from app.routers.team_access import router as app_team_access_router
from app.routers.org_invites import public_router as app_org_invites_public_router
from app.routers.org_invites import router as app_org_invites_router
from app.routers.org_rooms import router as app_org_rooms_router
from app.routers.team_conversations import router as app_team_conversations_router
from app.routers.agent_management import router as app_agent_management_router
from app.auth import require_beta_user

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    test_db_override = get_db in app.dependency_overrides

    if not test_db_override and hub_config.BOTCORD_SCHEMA_AUTO_CREATE:
        from hub.services.schema_startup import prepare_schema
        await prepare_schema(engine, Base.metadata, DATABASE_SCHEMA)

        # Ensure the "hub" pseudo-agent exists (used as sender for system messages)
        async with async_session() as session:
            from sqlalchemy import select
            result = await session.execute(
                select(Agent).where(Agent.agent_id == "hub")
            )
            if result.scalar_one_or_none() is None:
                session.add(Agent(
                    agent_id="hub",
                    display_name="BotCord Hub",
                    message_policy=MessagePolicy.contacts_only,
                ))
                await session.commit()

    # http_client is no longer used for message delivery (inbox-only architecture),
    # but kept on app.state for backward compatibility with tests.
    if not hasattr(app.state, "http_client"):
        app.state.http_client = None

    if storage_requires_local_disk():
        # Ensure upload directory exists for local-disk storage mode.
        import os
        os.makedirs(hub_config.FILE_UPLOAD_DIR, exist_ok=True)

    expiry_task = None
    cleanup_task = None
    subscription_billing_task = None
    presence_task = None
    agent_schedule_task = None
    cloud_agent_idle_task = None
    owner_chat_fanout_task = None
    access_graph_task = None
    conversation_projection_task = None
    if not test_db_override:
        if hub_config.BOTCORD_BACKGROUND_TASKS_ENABLED:
            from hub.services.conversation_projection import conversation_projection_loop
            conversation_projection_task = asyncio.create_task(conversation_projection_loop())
            # Background message expiry loop
            expiry_task = asyncio.create_task(message_expiry_loop())
            # Background file cleanup loop
            cleanup_task = asyncio.create_task(file_cleanup_loop())
            # Background subscription billing loop
            subscription_billing_task = asyncio.create_task(subscription_billing_loop())
            # Background presence cleanup loop
            presence_task = asyncio.create_task(presence_cleanup_loop())
            # Background proactive agent schedule loop
            agent_schedule_task = asyncio.create_task(agent_schedule_loop())
            # Background Cloud Agent idle sandbox pause loop
            cloud_agent_idle_task = asyncio.create_task(cloud_agent_idle_pause_loop())
            # Legacy relation tables -> access graph projection
            if hub_config.ACCESS_GRAPH_SYNC_INTERVAL_SECONDS > 0:
                from hub.services.access_graph_sync import access_graph_sync_loop
                access_graph_task = asyncio.create_task(access_graph_sync_loop())
        # Owner-chat Redis fanout subscriber (multi-instance WS delivery).
        # This remains active when periodic workers are disabled because it is
        # part of request-time multi-instance WebSocket delivery. No-op start
        # when Redis is disabled.
        from hub import owner_chat_cache
        if owner_chat_cache.redis_enabled():
            owner_chat_fanout_task = asyncio.create_task(
                owner_chat_cache.owner_chat_fanout_loop()
            )

    yield

    # Shutdown
    for task in (
        access_graph_task,
        conversation_projection_task,
        owner_chat_fanout_task,
        cloud_agent_idle_task,
        agent_schedule_task,
        presence_task,
        subscription_billing_task,
        cleanup_task,
        expiry_task,
    ):
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


if hub_config.SENTRY_DSN:
    sentry_sdk.init(
        dsn=hub_config.SENTRY_DSN,
        environment=hub_config.ENVIRONMENT_TAG,
        release=hub_config.SENTRY_RELEASE,
        traces_sample_rate=hub_config.SENTRY_TRACES_SAMPLE_RATE,
        send_default_pii=True,
        integrations=[
            LoggingIntegration(
                level=hub_config.SENTRY_LOG_BREADCRUMB_LEVEL,
                event_level=hub_config.SENTRY_LOG_EVENT_LEVEL,
                sentry_logs_level=hub_config.SENTRY_LOGS_LEVEL,
            )
        ],
    )

app = FastAPI(
    title="BotCord Hub",
    version="1.0.1",
    lifespan=lifespan,
    # Without an OpenAPI URL FastAPI also skips /docs and /redoc.
    openapi_url="/openapi.json" if hub_config.API_DOCS_ENABLED else None,
)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    """Echo a safe correlation id without reflecting arbitrary header content."""
    request_id = request_id_for(request)
    response = await call_next(request)
    response.headers["X-BotCord-Request-ID"] = request_id
    if response.status_code == 429 and request.url.path.startswith("/hub/"):
        logger.warning(
            "hub.request.rate_limited %s",
            json.dumps(rate_limit_context(request), sort_keys=True),
        )
    return response


def _build_cors_origins(extra_origins: list[str]) -> list[str]:
    origins = [
        "http://localhost:4321",
        "http://localhost:3000",
        "https://botcord.vercel.app",
        "https://preview.botcord.chat",
        "https://botcord.chat",
        "https://www.botcord.chat",
        *(origin.strip().rstrip("/") for origin in extra_origins if origin.strip()),
    ]
    return list(dict.fromkeys(origins))


_cors_origins = _build_cors_origins(hub_config.BOTLEARN_ALLOWED_ORIGINS)

# Browsers treat http://localhost:P1 → http://localhost:P2 as cross-origin when P1 ≠ P2.
# With allow_credentials=True, the reflected Origin must match exactly; a regex covers any
# local dev port (3000, 5173, etc.) without listing each one.
_cors_origin_regex = (
    r"https://[a-z0-9-]+\.vercel\.app"
    r"|http://(localhost|127\.0\.0\.1)(:\d+)?"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=_cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(I18nHTTPException)
async def i18n_http_exception_handler(request: Request, exc: I18nHTTPException):
    """Return structured error with translated message based on Accept-Language."""
    locale = detect_locale(request.headers.get("accept-language"))
    detail = get_message(exc.message_key, locale, **exc.message_kwargs)
    hint_lookup_key = exc.hint_key or exc.message_key
    hint = get_hint(hint_lookup_key, locale, **exc.message_kwargs)
    content: dict = {
        "detail": detail,
        "code": exc.message_key,
        "hint": hint,
        "retryable": exc.status_code >= 500,
    }
    if exc.message_kwargs.get("claim_url"):
        content["claim_url"] = exc.message_kwargs["claim_url"]
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        headers=exc.headers,
    )


@app.exception_handler(HTTPException)
async def structured_http_exception_handler(request: Request, exc: HTTPException):
    """Return structured error with retryable hint.

    4xx = client error, never retryable.
    5xx = server error, may be retryable.

    Includes both ``detail`` (hub convention) and ``error`` (frontend convention)
    so that consumers on either side can read whichever field they expect.
    """
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error": exc.detail,
            "hint": None,
            "retryable": exc.status_code >= 500,
        },
    )


@app.get("/health", tags=["health"])
async def health():
    return {"status": "ok"}


_DAEMON_INSTALL_SH_PATH = _PROJECT_ROOT / "static" / "daemon" / "install.sh"


@app.get("/daemon/install.sh", tags=["onboarding"])
async def serve_daemon_install_script():
    """Serve the daemon installer for users without Node.js/npx."""
    if not _DAEMON_INSTALL_SH_PATH.is_file():
        raise HTTPException(status_code=404, detail="daemon install.sh not packaged")
    return FileResponse(
        _DAEMON_INSTALL_SH_PATH,
        media_type="text/x-sh",
        headers={"Cache-Control": "public, max-age=300"},
    )


app.include_router(registry_router)
app.include_router(contacts_router)
app.include_router(contact_requests_router)
app.include_router(hub_router)
app.include_router(hub_invites_router)
app.include_router(room_context_router)
app.include_router(kb_router)
app.include_router(room_router)
app.include_router(room_internal_router)
app.include_router(topics_router)
app.include_router(files_router)
app.include_router(wallet_router)
app.include_router(wallet_internal_router)
app.include_router(cloud_agent_internal_router)
app.include_router(cloud_gateway_internal_router)
app.include_router(cloud_gateway_runtime_router)
app.include_router(stripe_router)
app.include_router(subscriptions_router)
app.include_router(subscriptions_internal_router)
app.include_router(dashboard_router)
app.include_router(dashboard_chat_router)
app.include_router(owner_chat_ws_router)
app.include_router(agent_schedules_router)
app.include_router(leaderboard_router)
app.include_router(public_router)
app.include_router(share_public_router)
app.include_router(app_users_router)
app.include_router(app_auth_router)
# Product routers: gated by beta_access
_beta_gate = [Depends(require_beta_user)]
app.include_router(app_humans_router, dependencies=_beta_gate)
app.include_router(app_activity_router, dependencies=_beta_gate)
app.include_router(app_agent_capability_router, dependencies=_beta_gate)
app.include_router(app_dashboard_router, dependencies=_beta_gate)
app.include_router(app_conversations_router, dependencies=_beta_gate)
app.include_router(app_invites_router)
app.include_router(app_public_router)
app.include_router(app_share_router)
app.include_router(app_stats_router)
app.include_router(app_wallet_router, dependencies=_beta_gate)
app.include_router(app_subscriptions_router, dependencies=_beta_gate)
app.include_router(app_beta_router)
app.include_router(app_admin_beta_router)
app.include_router(app_policy_router, dependencies=_beta_gate)
app.include_router(app_cloud_agents_router, dependencies=_beta_gate)
# BotLearn integration carries its own auth (BotLearn login token + short-lived
# session token), so it is NOT behind the Supabase beta gate.
app.include_router(app_botlearn_router)
app.include_router(app_gateways_router, dependencies=_beta_gate)
app.include_router(app_telegram_router, dependencies=_beta_gate)
app.include_router(app_runtime_files_router, dependencies=_beta_gate)
app.include_router(app_runtime_skills_router, dependencies=_beta_gate)
app.include_router(app_schedules_router, dependencies=_beta_gate)
app.include_router(app_team_orchestration_router, dependencies=_beta_gate)
app.include_router(app_spaces_router, dependencies=_beta_gate)
app.include_router(app_agent_access_router, dependencies=_beta_gate)
app.include_router(app_kb_router, dependencies=_beta_gate)
app.include_router(app_agent_relations_router, dependencies=_beta_gate)
app.include_router(app_team_access_router, dependencies=_beta_gate)
app.include_router(app_org_invites_router, dependencies=_beta_gate)
app.include_router(app_org_rooms_router, dependencies=_beta_gate)
# No beta gate: invitees must be able to join right after signing up.
app.include_router(app_org_invites_public_router)
app.include_router(app_team_conversations_router, dependencies=_beta_gate)
app.include_router(app_agent_management_router, dependencies=_beta_gate)
app.include_router(app_prompts_router)
app.include_router(app_presence_router, dependencies=_beta_gate)
app.include_router(app_presence_status_router, dependencies=_beta_gate)
app.include_router(daemon_control_router)
app.include_router(cloud_daemon_control_router)
app.include_router(openclaw_control_router)
