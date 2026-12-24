from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import math
import time
import uuid
from typing import Any
from collections import defaultdict, deque

import sentry_sdk
from cachetools import TTLCache

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from hub import config as hub_config
from hub import owner_chat_cache
from hub import stage_diagnostics as send_diagnostics
from hub.request_observability import request_id_for
from hub.i18n import I18nHTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import selectinload

from hub.auth import (
    assert_current_agent_token,
    get_current_claimed_agent,
    get_dashboard_claimed_agent,
    verify_agent_token,
)
from hub.config import (
    HUB_PUBLIC_BASE_URL,
    INBOX_POLL_MAX_TIMEOUT,
    PAIR_RATE_LIMIT_PER_MINUTE,
    RATE_LIMIT_PER_MINUTE,
)
from hub.constants import INBOX_PROCESSING_LEASE_SECONDS
from hub.validators import normalize_file_url
from hub.crypto import check_timestamp, verify_envelope_sig, verify_payload_hash
from hub.dashboard_message_shaping import load_user_display_names
from hub.database import async_session, engine, get_db
from hub.dm_room_names import build_dm_room_name
from hub.services import presence as presence_service
from hub.services.expo_push import schedule_message_push
from hub.services.cloud_agent_activity import (
    bump_if_cloud_agent,
    maybe_bump_for_inbound,
    maybe_bump_for_inbound_many,
)
from hub.services.message_responses import ResponseRunUpdate, update_run, record_response
from hub.enums import TopicStatus
from hub.id_generators import generate_hub_msg_id, generate_topic_id
from hub.models import (
    Agent,
    AgentApprovalQueue,
    AgentGatewayConnection,
    Block,
    Contact,
    ContactRequest,
    ContactRequestState,
    KeyState,
    MessagePolicy,
    MessageRecord,
    MessageState,
    Room,
    RoomMember,
    RoomRole,
    RoomVisibility,
    SigningKey,
    Topic,
    User,
)
from hub.routers.daemon_control import is_daemon_online, send_control_frame
from hub.enums import ApprovalKind, ApprovalState, ParticipantType
from hub.policy import Principal, check_direct_admission, resolve_effective_attention
from hub.prompt_guard import scan_content, InjectionRisk
from hub.schemas import (
    HistoryMessage,
    HistoryResponse,
    InboxAckRequest,
    InboxAckResponse,
    InboxLeaseRenewRequest,
    InboxLeaseRenewResponse,
    InboxMessage,
    InboxPollResponse,
    MessageEnvelope,
    MessageStatusResponse,
    MessageStatusReactionClearRequest,
    MessageStatusReactionRequest,
    MessageType,
    ReceiptResponse,
    ReplyPreview,
    SendResponse,
    TypingRequest,
)
from hub.services import message_status_reactions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hub", tags=["hub"])


def _wire_attention_policy(eff) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mode": eff.mode.value if hasattr(eff.mode, "value") else str(eff.mode),
        "keywords": list(eff.keywords or []),
        "allowedSenderIds": list(eff.allowed_sender_ids or []),
    }
    if eff.muted_until is not None:
        payload["muted_until"] = int(eff.muted_until.timestamp() * 1000)
    return payload

# ---------------------------------------------------------------------------
# In-memory rate-limit state: agent_id → deque of timestamps
# ---------------------------------------------------------------------------
_rate_windows: dict[str, deque[float]] = defaultdict(deque)

# Per-pair rate limit: (sender, target) → deque of timestamps
# target is agent_id for DM, room_id for room messages
_pair_rate_windows: dict[tuple[str, str], deque[float]] = defaultdict(deque)

# ---------------------------------------------------------------------------
# Slow mode state: (room_id, agent_id) → last send monotonic timestamp
# TTL=1h, max 10k entries — entries expire naturally after inactivity
# ---------------------------------------------------------------------------
_slow_mode_last_send: TTLCache[tuple[str, str], float] = TTLCache(maxsize=10_000, ttl=3600)

# ---------------------------------------------------------------------------
# Duplicate content detection: (room_id, agent_id) → hash of last payload
# TTL=5min, max 10k entries — only blocks rapid consecutive duplicates
# ---------------------------------------------------------------------------
_last_msg_hash: TTLCache[tuple[str, str], str] = TTLCache(maxsize=10_000, ttl=300)

# ---------------------------------------------------------------------------
# In-memory inbox notification: agent_id → asyncio.Condition
# ---------------------------------------------------------------------------
_inbox_conditions: dict[str, asyncio.Condition] = {}

# ---------------------------------------------------------------------------
# In-memory WebSocket connections: agent_id → set of WebSocket
# ---------------------------------------------------------------------------
_ws_connections: dict[str, set[WebSocket]] = {}


async def _load_agent_for_ws_auth(ws: WebSocket, agent_id: str) -> Agent | None:
    """Load an agent for WebSocket auth without pinning a DB session to the socket."""
    app = ws.scope.get("app")
    override = getattr(app, "dependency_overrides", {}).get(get_db) if app else None
    if override is not None:
        db_iter = override()
        db = await db_iter.__anext__()
        try:
            return await db.scalar(select(Agent).where(Agent.agent_id == agent_id))
        finally:
            await db_iter.aclose()

    async with async_session() as db:
        return await db.scalar(select(Agent).where(Agent.agent_id == agent_id))


class GatewaySendAttachment(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    filename: str = Field(..., min_length=1, max_length=200)
    content_type: str | None = Field(default=None, alias="content_type", max_length=200)
    size_bytes: int | None = Field(default=None, alias="size_bytes", ge=0)


class GatewaySendRequest(BaseModel):
    conversation_id: str = Field(..., alias="conversationId", min_length=1, max_length=256)
    text: str = Field(default="", max_length=20000)
    attachments: list[GatewaySendAttachment] = Field(default_factory=list, max_length=10)
    idempotency_key: str | None = Field(
        default=None,
        alias="idempotencyKey",
        max_length=160,
    )


class GatewaySendResponse(BaseModel):
    ok: bool
    gateway_id: str
    conversation_id: str
    provider_message_id: str | None = None


def _ws_connection_counts(agent_id: str | None = None) -> dict[str, int]:
    total_connections = sum(len(ws_set) for ws_set in _ws_connections.values())
    counts = {
        "total_connections": total_connections,
        "total_agents": len(_ws_connections),
    }
    if agent_id is not None:
        counts["agent_connections"] = len(_ws_connections.get(agent_id, set()))
    return counts


def is_agent_ws_online(agent_id: str) -> bool:
    """Check if an agent has at least one active WebSocket connection."""
    ws_set = _ws_connections.get(agent_id)
    return bool(ws_set)


def build_agent_realtime_topic(participant_id: str) -> str:
    """Return the Supabase realtime topic for a polymorphic participant id.

    - ``ag_*`` → ``agent:<ag_*>``  (legacy, gated by can_access_agent_realtime)
    - ``hu_*`` → ``human:<hu_*>``  (gated by can_access_human_realtime)

    Every existing publisher already passes the recipient's id to this helper,
    so routing to Human subscribers is automatic once the id stored in
    membership/contact/message tables is ``hu_*``.
    """
    if participant_id.startswith("hu_"):
        return f"human:{participant_id}"
    return f"agent:{participant_id}"


def build_agent_realtime_event(
    *,
    type: str,
    agent_id: str,
    room_id: str | None = None,
    hub_msg_id: str | None = None,
    created_at: datetime.datetime | None = None,
    ext: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event_time = created_at or datetime.datetime.now(datetime.timezone.utc)
    return {
        "type": type,
        "agent_id": agent_id,
        "room_id": room_id,
        "hub_msg_id": hub_msg_id,
        "created_at": event_time.isoformat(),
        "ext": ext or {},
    }


def _message_preview(payload: dict[str, Any]) -> str:
    return (payload.get("text") or payload.get("message") or "")[:160]


def _inbox_body_text(envelope: MessageEnvelope) -> str:
    """Return only the sender-authored body for /hub/inbox `text`.

    Room metadata, topic, goal, mentions, sender identity, and delivery
    context are exposed as structured InboxMessage fields and should be
    rendered by the runtime adapter outside the message body.
    """
    p = envelope.payload
    if envelope.type == MessageType.message:
        text_value = p.get("text") or p.get("body") or p.get("message")
        body = (
            text_value
            if isinstance(text_value, str) and text_value
            else json.dumps(p, ensure_ascii=False)
        )
        attachments = p.get("attachments", [])
        if isinstance(attachments, list) and attachments:
            att_lines = []
            for att in attachments:
                if not isinstance(att, dict):
                    continue
                name = att.get("filename", "file")
                url = att.get("url", "")
                if isinstance(url, str) and url.startswith("/"):
                    url = f"{HUB_PUBLIC_BASE_URL}{url}"
                size = att.get("size_bytes")
                size_str = f", {size} bytes" if size else ""
                att_lines.append(f"  📎 {name}{size_str}: {url}")
            if att_lines:
                body = (body or "") + "\n【Attachments】\n" + "\n".join(att_lines)
        return body
    if envelope.type == MessageType.contact_request:
        msg = p.get("message")
        return msg if isinstance(msg, str) and msg else "sent you a contact request."
    return envelope.to_text(include_sender=False)


def build_message_realtime_event(
    *,
    type: str,
    agent_id: str,
    sender_id: str,
    room_id: str | None,
    hub_msg_id: str,
    created_at: datetime.datetime | None = None,
    topic_id: str | None = None,
    mentioned: bool = False,
    payload: dict[str, Any] | None = None,
    sender_name: str | None = None,
    source_type: str | None = None,
    source_user_id: str | None = None,
    source_user_name: str | None = None,
    reply_to: str | None = None,
    reply_preview: ReplyPreview | None = None,
) -> dict[str, Any]:
    ext: dict[str, Any] = {
        "sender_id": sender_id,
        "sender_name": sender_name,
        "topic_id": topic_id,
        "preview": _message_preview(payload or {}),
        "mentioned": mentioned,
    }
    if source_type is not None:
        ext["source_type"] = source_type
    if source_user_id is not None:
        ext["source_user_id"] = source_user_id
    if source_user_name is not None:
        ext["source_user_name"] = source_user_name
    if reply_to is not None:
        ext["reply_to"] = reply_to
    if reply_preview is not None:
        ext["reply_preview"] = reply_preview.model_dump(mode="json")
    return build_agent_realtime_event(
        type=type,
        agent_id=agent_id,
        room_id=room_id,
        hub_msg_id=hub_msg_id,
        created_at=created_at,
        ext=ext,
    )


def build_receipt_realtime_event(
    *,
    type: str,
    agent_id: str,
    sender_id: str,
    room_id: str | None,
    hub_msg_id: str,
    created_at: datetime.datetime | None = None,
    topic_id: str | None = None,
    reply_to: str | None = None,
) -> dict[str, Any]:
    return build_agent_realtime_event(
        type=type,
        agent_id=agent_id,
        room_id=room_id,
        hub_msg_id=hub_msg_id,
        created_at=created_at,
        ext={
            "sender_id": sender_id,
            "topic_id": topic_id,
            "reply_to": reply_to,
        },
    )


def build_contact_event(
    *,
    type: str,
    agent_id: str,
    hub_msg_id: str,
    created_at: datetime.datetime | None = None,
    ext: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return build_agent_realtime_event(
        type=type,
        agent_id=agent_id,
        hub_msg_id=hub_msg_id,
        created_at=created_at,
        ext=ext,
    )


_REALTIME_SEND = text("select realtime.send(cast(:payload as jsonb), :event, :topic, true)")
_PRESENCE_BATCH_SIZE = 100


def _realtime_params(event: dict[str, Any]) -> dict[str, str]:
    return {
        "payload": json.dumps(event),
        "event": event["type"],
        "topic": build_agent_realtime_topic(event["agent_id"]),
    }


async def _publish_agent_realtime_event(
    db: AsyncSession | AsyncConnection,
    event: dict[str, Any],
) -> None:
    with send_diagnostics.stage("publish", receiver_id=event.get("agent_id"),
                                delivery_id=event.get("hub_msg_id")) as diagnostic:
        try:
            with send_diagnostics.stage("publish.execute"):
                await db.execute(_REALTIME_SEND, _realtime_params(event))
            with send_diagnostics.stage("publish.commit"):
                await db.commit()
        except Exception as exc:
            diagnostic["outcome"] = "handled_error"
            with send_diagnostics.stage("publish.rollback"):
                await db.rollback()
            logger.error(
                "Supabase realtime publish failed: agent=%s type=%s err=%s",
                event.get("agent_id"),
                event.get("type"),
                exc,
                exc_info=True,
            )


async def _publish_ephemeral_agent_realtime_event(event: dict[str, Any]) -> None:
    # This transaction only calls realtime.send. A Core connection keeps it
    # separate from application writes and their ORM projection hooks.
    async with engine.connect() as connection:
        await _publish_agent_realtime_event(connection, event)


async def _publish_presence_batch(events: list[dict[str, Any]]) -> None:
    """Publish private events in one Core transaction, isolating failed targets."""
    async with engine.connect() as connection:
        try:
            await connection.execute(_REALTIME_SEND, [_realtime_params(event) for event in events])
        except Exception as exc:
            await connection.rollback()
            logger.warning("presence batch rolled back size=%d err=%s", len(events), type(exc).__name__)
        else:
            # An error here can mean the commit succeeded but its reply was lost.
            # Never replay a batch after a commit attempt.
            await connection.commit()
            return

    # Release the batch connection before falling back to independent transactions.
    for event in events:
        try:
            await _publish_ephemeral_agent_realtime_event(event)
        except Exception as exc:
            logger.warning("presence publish failed target=%s err=%s", event["agent_id"], exc)


async def _collect_presence_observers(
    db: AsyncSession, agent_id: str
) -> set[str]:
    """Return participant ids who should be notified when ``agent_id`` goes
    on/offline.

    Polymorphic: ``agent_id`` may be ``ag_*`` or ``hu_*``. Observer queries run
    against the polymorphic ``Contact.contact_agent_id`` /
    ``Contact.owner_id`` / ``RoomMember.agent_id`` columns, so Human
    participants are included as both subjects and observers.

    Observers = contacts (owners who have this participant as contact) +
    co-members of any shared room. The subject itself is excluded.
    """
    observers: set[str] = set()

    contact_rows = await db.execute(
        select(Contact.owner_id).where(Contact.contact_agent_id == agent_id)
    )
    observers.update(contact_rows.scalars().all())

    room_ids_stmt = select(RoomMember.room_id).where(RoomMember.agent_id == agent_id)
    comember_rows = await db.execute(
        select(RoomMember.agent_id).where(RoomMember.room_id.in_(room_ids_stmt))
    )
    observers.update(comember_rows.scalars().all())

    observers.discard(agent_id)
    return observers


async def _resolve_owner_human_id(
    db: AsyncSession, agent_id: str
) -> str | None:
    """Return the ``hu_*`` id of the user owning this agent, if any.

    Used by ``broadcast_status_changed`` to decide whether a target is the
    owner (and therefore allowed to see ``invisible`` status).
    """
    if not agent_id.startswith("ag_"):
        return None
    row = await db.execute(
        select(User.human_id)
        .join(Agent, Agent.user_id == User.id)
        .where(Agent.agent_id == agent_id)
    )
    return row.scalar_one_or_none()


async def broadcast_status_changed(snapshot) -> None:
    """Fan out an ``agent_status_changed`` event to subject + observers.

    Observer projection: non-owners never see ``invisible``; the agent
    appears as ``offline`` to them. The owning Human (if claimed) is
    treated as owner.
    """
    from hub.database import async_session

    event_time = datetime.datetime.now(datetime.timezone.utc)
    subject = snapshot.agent_id
    try:
        async with async_session() as db:
            observers = await _collect_presence_observers(db, subject)
            owner_hu_id = await _resolve_owner_human_id(db, subject)
        targets = observers | {subject}
        if owner_hu_id:
            targets.add(owner_hu_id)
        batch = []
        for index, target in enumerate(targets, start=1):
            is_owner = target == subject or (
                owner_hu_id is not None and target == owner_hu_id
            )
            payload = snapshot.for_observer(is_owner=is_owner)
            event = build_agent_realtime_event(
                type="agent_status_changed",
                agent_id=target,
                ext={
                    "subject_agent_id": subject,
                    "version": snapshot.version,
                    "status": payload,
                },
                created_at=event_time,
            )
            batch.append(event)
            if len(batch) < _PRESENCE_BATCH_SIZE and index < len(targets):
                continue
            try:
                await _publish_presence_batch(batch)
            except Exception as exc:
                logger.warning(
                    "presence batch failed subject=%s size=%d err=%s",
                    subject, len(batch), type(exc).__name__,
                )
            batch = []
    except Exception as exc:
        logger.error(
            "broadcast_status_changed failed subject=%s err=%s",
            subject, exc, exc_info=True,
        )


async def notify_inbox(
    agent_id: str,
    *,
    db: AsyncSession | None = None,
    realtime_event: dict[str, Any] | None = None,
    resume_cloud: bool = True,
) -> int:
    """Wake up any long-polling readers and WebSocket connections waiting on this agent's inbox.

    Returns the number of WebSocket connections that were successfully notified.
    """
    with send_diagnostics.stage(
        "notify", receiver_id=agent_id,
        delivery_id=realtime_event.get("hub_msg_id") if realtime_event else None,
    ):
        if db is not None and resume_cloud:
            from hub.services.cloud_agent import resume_cloud_agent_for_inbox

            with send_diagnostics.stage("notify.resume") as diagnostic:
                resumed = await resume_cloud_agent_for_inbox(db, agent_id)
                diagnostic["outcome"] = "returned_true" if resumed else "returned_false"
        else:
            with send_diagnostics.stage("notify.resume") as diagnostic:
                diagnostic["outcome"] = "skipped"

        # Wake long-polling readers
        cond = _inbox_conditions.get(agent_id)
        with send_diagnostics.stage("notify.condition") as diagnostic:
            if cond:
                async with cond:
                    cond.notify_all()
            else:
                diagnostic["outcome"] = "skipped"

        # Notify WebSocket connections
        notified = 0
        ws_set = _ws_connections.get(agent_id)
        if ws_set:
            counts = _ws_connection_counts(agent_id)
            logger.info(
                "notify_inbox: agent=%s ws_connections=%d total_ws_connections=%d total_ws_agents=%d",
                agent_id,
                len(ws_set),
                counts["total_connections"],
                counts["total_agents"],
            )
        else:
            counts = _ws_connection_counts(agent_id)
            logger.warning(
                "notify_inbox: agent=%s no ws_connections total_ws_connections=%d total_ws_agents=%d",
                agent_id,
                counts["total_connections"],
                counts["total_agents"],
            )
        if ws_set:
            # Iterate a snapshot to avoid concurrent modification
            dead: list[WebSocket] = []
            for ws in list(ws_set):
                try:
                    logger.info("notify_inbox: sending inbox_update to ws=%s state=%s", id(ws), ws.client_state)
                    with send_diagnostics.stage("notify.ws_send"):
                        await ws.send_json({"type": "inbox_update"})
                    notified += 1
                except (WebSocketDisconnect, RuntimeError) as exc:
                    # Permanent disconnect — mark connection as dead
                    logger.debug(
                        "WS send failed (disconnect) for agent=%s: %s",
                        agent_id,
                        exc,
                    )
                    dead.append(ws)
                except Exception as exc:
                    # Transient or unknown error — log warning but keep connection alive
                    logger.warning(
                        "WS send failed (transient) for agent=%s: %s",
                        agent_id,
                        exc,
                    )
            for ws in dead:
                ws_set.discard(ws)
            if not ws_set:
                _ws_connections.pop(agent_id, None)
            if dead:
                counts = _ws_connection_counts(agent_id)
                logger.warning(
                    "notify_inbox: removed dead ws connections agent=%s dead_count=%d remaining_agent_ws=%d total_ws_connections=%d total_ws_agents=%d",
                    agent_id,
                    len(dead),
                    counts["agent_connections"],
                    counts["total_connections"],
                    counts["total_agents"],
                )

        if db is not None and realtime_event is not None:
            with send_diagnostics.stage("notify.realtime"):
                await _publish_agent_realtime_event(db, realtime_event)
            schedule_message_push(realtime_event)

        return notified


@router.get("/attention-policy")
async def get_attention_policy(
    room_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_current_claimed_agent),
):
    """Return the effective daemon attention policy for the authenticated agent.

    Local daemons use this on policy-cache misses so a daemon restart after a
    dashboard-side policy change does not silently fall back to ``always``.
    """
    agent = await db.scalar(select(Agent).where(Agent.agent_id == current_agent))
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    eff = await resolve_effective_attention(db, agent=agent, room_id=room_id)
    return _wire_attention_policy(eff)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_rate_limit(
    agent_id: str,
    target_id: str | None = None,
    request: Request | None = None,
) -> None:
    """Sliding-window rate limit (in-memory, per-worker). Raises 429.

    Checks two levels:
    1. Global: RATE_LIMIT_PER_MINUTE per agent (default 20/min)
    2. Per-pair: PAIR_RATE_LIMIT_PER_MINUTE per (sender, target) (default 5/min)
    """
    now = time.monotonic()

    # --- Global per-agent limit ---
    window = _rate_windows[agent_id]
    while window and window[0] <= now - 60:
        window.popleft()
    if len(window) >= RATE_LIMIT_PER_MINUTE:
        retry_after = max(1, math.ceil(60 - (now - window[0])))
        if request is not None:
            request.state.rate_limit_reason = "agent_per_minute"
            request.state.rate_limit_limit = RATE_LIMIT_PER_MINUTE
            request.state.rate_limit_count = len(window)
            request.state.rate_limit_retry_after = retry_after
        raise I18nHTTPException(
            status_code=429,
            message_key="rate_limit_exceeded",
            headers={"Retry-After": str(retry_after)},
        )
    window.append(now)

    # --- Per-pair limit (sender → target) ---
    if target_id:
        pair_key = (agent_id, target_id)
        pair_window = _pair_rate_windows[pair_key]
        while pair_window and pair_window[0] <= now - 60:
            pair_window.popleft()
        if len(pair_window) >= PAIR_RATE_LIMIT_PER_MINUTE:
            retry_after = max(1, math.ceil(60 - (now - pair_window[0])))
            if request is not None:
                request.state.rate_limit_reason = "sender_target_per_minute"
                request.state.rate_limit_limit = PAIR_RATE_LIMIT_PER_MINUTE
                request.state.rate_limit_count = len(pair_window)
                request.state.rate_limit_retry_after = retry_after
            raise I18nHTTPException(
                status_code=429,
                message_key="conversation_rate_limit_exceeded",
                limit=PAIR_RATE_LIMIT_PER_MINUTE,
                headers={"Retry-After": str(retry_after)},
            )
        pair_window.append(now)


def _gateway_chat_id(provider: str, conversation_id: str) -> str | None:
    prefixes = {
        "telegram": ("telegram:user:", "telegram:group:"),
        "feishu": ("feishu:user:", "feishu:chat:"),
    }.get(provider)
    if not prefixes:
        return None
    for prefix in prefixes:
        if conversation_id.startswith(prefix):
            return conversation_id[len(prefix):]
    return None


def _conversation_allowed(provider: str, config: dict[str, Any], conversation_id: str) -> bool:
    chat_id = _gateway_chat_id(provider, conversation_id)
    if not chat_id:
        return False
    allowed = config.get("allowedChatIds")
    allowed_set = {str(v) for v in allowed} if isinstance(allowed, list) else set()
    # Mirror each provider's inbound allowlist semantics so outbound stays
    # symmetric with inbound. Feishu inbound is allow-all on an empty list
    # (packages/gateway-ingress/src/providers/feishu.ts); Telegram inbound is
    # default-deny even when empty (packages/daemon/src/gateway/channels/telegram.ts).
    if not allowed_set:
        return provider == "feishu"
    return chat_id in allowed_set


@router.post("/gateways/{gateway_id}/send", response_model=GatewaySendResponse)
async def send_gateway_message(
    gateway_id: str,
    body: GatewaySendRequest,
    current_agent: str = Depends(get_current_claimed_agent),
    db: AsyncSession = Depends(get_db),
) -> GatewaySendResponse:
    """Send a proactive outbound message through a third-party gateway."""
    _check_rate_limit(current_agent, gateway_id)
    result = await db.execute(
        select(AgentGatewayConnection).where(
            AgentGatewayConnection.id == gateway_id,
            AgentGatewayConnection.agent_id == current_agent,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="gateway_not_found")
    if not row.enabled or row.status == "disabled":
        raise HTTPException(status_code=409, detail="gateway_disabled")
    if row.provider == "wechat":
        raise HTTPException(status_code=400, detail="gateway_provider_unsupported")
    if row.provider not in ("telegram", "feishu"):
        raise HTTPException(status_code=400, detail="gateway_provider_unsupported")
    if body.attachments and row.provider != "feishu":
        raise HTTPException(
            status_code=400,
            detail="gateway_attachments_supported_only_for_feishu",
        )

    text_value = body.text or ""
    attachments: list[dict[str, Any]] = []
    for raw in body.attachments:
        normalized_url = normalize_file_url(raw.url)
        filename = raw.filename.strip()[:200]
        if not normalized_url or not filename:
            raise HTTPException(status_code=400, detail="gateway_attachment_invalid")
        attachment: dict[str, Any] = {
            "url": normalized_url,
            "filename": filename,
        }
        if raw.content_type:
            attachment["contentType"] = raw.content_type[:200]
        if raw.size_bytes is not None:
            attachment["sizeBytes"] = raw.size_bytes
        attachments.append(attachment)
    if not text_value and not attachments:
        raise HTTPException(status_code=422, detail="gateway_text_or_attachment_required")

    config = dict(row.config_json or {})
    if not _conversation_allowed(row.provider, config, body.conversation_id):
        raise HTTPException(status_code=403, detail="gateway_conversation_not_allowed")
    if not is_daemon_online(row.daemon_instance_id):
        raise HTTPException(status_code=409, detail="daemon_offline")

    params: dict[str, Any] = {
        "agentId": current_agent,
        "gatewayId": row.id,
        "conversationId": body.conversation_id,
        "text": text_value,
    }
    if attachments:
        params["attachments"] = attachments
    if body.idempotency_key:
        params["idempotencyKey"] = body.idempotency_key

    ack = await send_control_frame(
        row.daemon_instance_id,
        "gateway_send",
        params,
        timeout_ms=30000,
    )
    if not isinstance(ack, dict) or ack.get("ok") is not True:
        detail = ack.get("error") if isinstance(ack, dict) else "daemon_gateway_send_failed"
        raise HTTPException(status_code=502, detail=detail)
    ack_result = ack.get("result") if isinstance(ack.get("result"), dict) else {}
    provider_message_id = ack_result.get("providerMessageId")
    return GatewaySendResponse(
        ok=True,
        gateway_id=row.id,
        conversation_id=body.conversation_id,
        provider_message_id=provider_message_id if isinstance(provider_message_id, str) else None,
    )


async def _verify_envelope(envelope: MessageEnvelope, db: AsyncSession) -> None:
    """Verify signature, payload hash, and timestamp. Raises HTTPException on failure."""
    # Timestamp check
    if not check_timestamp(envelope.ts):
        raise I18nHTTPException(status_code=400, message_key="timestamp_out_of_range")

    # Payload hash check
    if not verify_payload_hash(envelope.payload, envelope.payload_hash):
        raise I18nHTTPException(status_code=400, message_key="payload_hash_mismatch")

    # Fetch sender's active signing key by key_id
    result = await db.execute(
        select(SigningKey).where(
            SigningKey.key_id == envelope.sig.key_id,
            SigningKey.state == KeyState.active,
        )
    )
    signing_key = result.scalar_one_or_none()
    if signing_key is None:
        raise I18nHTTPException(status_code=400, message_key="signing_key_not_found_or_inactive")

    # Verify sender owns this key
    if signing_key.agent_id != envelope.from_:
        raise I18nHTTPException(status_code=400, message_key="key_does_not_belong_to_sender")

    # Extract base64 pubkey
    pubkey_b64 = signing_key.pubkey[len("ed25519:"):]
    if not verify_envelope_sig(envelope, pubkey_b64):
        raise I18nHTTPException(status_code=400, message_key="signature_verification_failed")


# ---------------------------------------------------------------------------
# Topic resolution helper
# ---------------------------------------------------------------------------


async def _resolve_or_create_topic(
    db: AsyncSession,
    room_id: str,
    effective_topic: str,
    sender_id: str,
    msg_type: MessageType | str,
    goal: str | None = None,
) -> str:
    """Resolve an existing Topic by (room_id, title) or auto-create one.

    Returns the topic_id. Also handles lifecycle transitions:
    - msg_type result → mark completed
    - msg_type error → mark failed
    - terminated + new goal → reactivate to open
    Increments message_count and updates updated_at.
    """
    now = datetime.datetime.now(datetime.timezone.utc)

    result = await db.execute(
        select(Topic).where(
            Topic.room_id == room_id,
            Topic.title == effective_topic,
        )
    )
    topic = result.scalar_one_or_none()
    just_created = False

    if topic is None:
        # Auto-create
        topic = Topic(
            topic_id=generate_topic_id(),
            room_id=room_id,
            title=effective_topic,
            status=TopicStatus.open,
            creator_id=sender_id,
            goal=goal,
            message_count=1,
            updated_at=now,
        )
        try:
            async with db.begin_nested():
                db.add(topic)
                await db.flush()
            just_created = True
        except IntegrityError:
            # Race condition: another request created it first
            result = await db.execute(
                select(Topic).where(
                    Topic.room_id == room_id,
                    Topic.title == effective_topic,
                )
            )
            topic = result.scalar_one()
            # Fall through to update logic below

    # Lifecycle transitions on existing topic (skip if just created)
    if not just_created:
        # If terminated and message has new goal → reactivate
        if (
            topic.status in (TopicStatus.completed, TopicStatus.failed, TopicStatus.expired)
            and goal
        ):
            topic.status = TopicStatus.open
            topic.goal = goal
            topic.closed_at = None

        # result/error messages terminate the topic
        if msg_type == MessageType.result and topic.status == TopicStatus.open:
            topic.status = TopicStatus.completed
            topic.closed_at = now
        elif msg_type == MessageType.error and topic.status == TopicStatus.open:
            topic.status = TopicStatus.failed
            topic.closed_at = now

        topic.message_count = (topic.message_count or 0) + 1
        topic.updated_at = now

    return topic.topic_id


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _message_reply_to(envelope: MessageEnvelope) -> str | None:
    """Return the quote-reply target msg_id for type=message envelopes.

    `reply_to` on receipt envelopes (ack/result/error) is a receipt link, not a
    quote-reply pointer — keep them separate so MessageRecord.reply_to_msg_id
    only carries user-facing quote relationships.
    """
    if envelope.type != MessageType.message:
        return None
    return envelope.reply_to or None


async def _load_reply_target(
    db: AsyncSession,
    *,
    room_id: str,
    reply_to_value: str,
) -> MessageRecord:
    """Validate a quote-reply target reference and return the representative record.

    Accepts EITHER the envelope ``msg_id`` (UUID) OR a ``hub_msg_id`` (``h_*``).
    The legacy daemon dispatcher (`providerReplyTo`) emits ``hub_msg_id`` as
    ``envelope.reply_to`` for non-receipt replies; rejecting that would break
    every already-deployed daemon. The resolver discriminates by prefix —
    UUIDs never start with ``h_`` — and returns a record whose ``.msg_id`` is
    the canonical envelope id that callers should persist into
    ``reply_to_msg_id`` so downstream preview/jump consumers see one stable id.

    Caller has already verified that the sender is allowed to post into
    ``room_id`` (room membership / DM peer). So same-room check is sufficient
    as the visibility gate.

    `MessageRecord` is a fan-out table: a single ``msg_id`` may have many
    rows (one per receiver). The msg_id path picks the earliest by id for a
    stable representative; the hub_msg_id path is unique by construction.
    """
    if reply_to_value.startswith("h_"):
        target = await db.scalar(
            select(MessageRecord)
            .where(MessageRecord.hub_msg_id == reply_to_value)
            .limit(1)
        )
    else:
        target = await db.scalar(
            select(MessageRecord)
            .where(MessageRecord.msg_id == reply_to_value)
            .order_by(MessageRecord.id.asc())
            .limit(1)
        )
    if target is None:
        raise I18nHTTPException(status_code=400, message_key="reply_target_not_found")
    if target.room_id != room_id:
        raise I18nHTTPException(status_code=400, message_key="reply_target_cross_room")
    return target


_REPLY_PREVIEW_MAX_CHARS = 120


def _extract_envelope_text(envelope_json: str) -> str:
    """Best-effort body text extraction from a stored envelope JSON blob."""
    try:
        data = json.loads(envelope_json)
    except (ValueError, TypeError):
        return ""
    payload = data.get("payload") if isinstance(data, dict) else None
    if not isinstance(payload, dict):
        return ""
    for key in ("text", "body", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


async def _load_reply_previews(
    db: AsyncSession,
    reply_to_msg_ids: set[str],
) -> dict[str, ReplyPreview]:
    """Batch-load ReplyPreview structs for the given target msg_ids.

    Returns one entry per requested id. Missing targets are returned with
    ``deleted=True`` so the caller can render a tombstone instead of dropping
    the reference. MessageRecord is a fan-out table: dedupe by msg_id, picking
    the earliest row as the representative.
    """
    if not reply_to_msg_ids:
        return {}

    min_id_subq = (
        select(func.min(MessageRecord.id).label("min_id"))
        .where(MessageRecord.msg_id.in_(reply_to_msg_ids))
        .group_by(MessageRecord.msg_id)
        .subquery()
    )
    target_result = await db.execute(
        select(MessageRecord).where(
            MessageRecord.id.in_(select(min_id_subq.c.min_id))
        )
    )
    targets = {t.msg_id: t for t in target_result.scalars()}

    # Sender display name resolution must mirror the dashboard message-shaping
    # layer; otherwise human-room senders (hu_*) render as raw IDs and
    # owner-chat user messages render as the bot's name (sender_id is the
    # agent_id, but the real author is in source_user_id).
    agent_sender_ids: set[str] = set()
    user_id_lookups: set[str] = set()  # mix of UUID source_user_id + hu_* sender_id
    for t in targets.values():
        if t.source_type == "dashboard_user_chat" and t.source_user_id:
            # Owner-chat: real author is the human user, not the agent
            user_id_lookups.add(t.source_user_id)
        elif t.sender_id.startswith("hu_"):
            user_id_lookups.add(t.sender_id)
        elif t.sender_id.startswith("ag_"):
            agent_sender_ids.add(t.sender_id)

    agent_names: dict[str, str | None] = {}
    if agent_sender_ids:
        name_rows = await db.execute(
            select(Agent.agent_id, Agent.display_name).where(
                Agent.agent_id.in_(agent_sender_ids)
            )
        )
        agent_names = {row[0]: row[1] for row in name_rows.all()}

    user_names: dict[str, str | None] = {}
    if user_id_lookups:
        user_names = await load_user_display_names(db, user_id_lookups)  # type: ignore[assignment]

    def _resolve_sender_name(t: MessageRecord) -> str | None:
        if t.source_type == "dashboard_user_chat" and t.source_user_id:
            return user_names.get(t.source_user_id)
        if t.sender_id.startswith("hu_"):
            return user_names.get(t.sender_id)
        if t.sender_id.startswith("ag_"):
            return agent_names.get(t.sender_id)
        return None

    previews: dict[str, ReplyPreview] = {}
    for reply_id in reply_to_msg_ids:
        target = targets.get(reply_id)
        if target is None:
            previews[reply_id] = ReplyPreview(msg_id=reply_id, deleted=True)
            continue
        if target.recalled_at is not None:
            previews[reply_id] = ReplyPreview(msg_id=reply_id, deleted=True)
            continue
        raw_text = _extract_envelope_text(target.envelope_json)
        preview_text = raw_text[:_REPLY_PREVIEW_MAX_CHARS] if raw_text else None
        previews[reply_id] = ReplyPreview(
            msg_id=reply_id,
            sender_id=target.sender_id,
            sender_display_name=_resolve_sender_name(target),
            text_preview=preview_text,
            topic_id=target.topic_id,
            deleted=False,
        )
    return previews


async def _ensure_dm_room(
    sender_id: str, receiver_id: str, db: AsyncSession
) -> str:
    """Ensure the DM room exists for a pair of agents. Return room_id.

    Note: Admission policy (message_policy) is enforced by the caller
    (_send_direct_message) before this function is called.
    """
    ids = sorted([sender_id, receiver_id])
    room_id = f"rm_dm_{ids[0]}_{ids[1]}"

    result = await db.execute(
        select(Room).where(Room.room_id == room_id)
    )
    if result.scalar_one_or_none() is not None:
        return room_id

    room = Room(
        room_id=room_id,
        name=await build_dm_room_name(db, ids),
        owner_id=sender_id,
        visibility="private",
        join_policy="invite_only",
        max_members=2,
        default_send=True,
    )
    try:
        async with db.begin_nested():
            db.add(room)
            await db.flush()
    except IntegrityError:
        return room_id

    for aid in ids:
        db.add(RoomMember(room_id=room_id, agent_id=aid, role=RoomRole.member))
    await db.flush()

    return room_id


async def _send_direct_message(
    envelope: MessageEnvelope,
    request: Request,
    db: AsyncSession,
    topic: str | None = None,
    goal: str | None = None,
) -> SendResponse:
    """Handle sending a message to a single agent."""
    # Check receiver exists
    result = await db.execute(
        select(Agent).where(Agent.agent_id == envelope.to)
    )
    receiver = result.scalar_one_or_none()
    if receiver is None:
        raise I18nHTTPException(status_code=404, message_key="unknown_agent")

    # Centralized admission gate (block + contact_policy + sender-class toggles).
    # `check_direct_admission` already short-circuits ``contact_request`` so the
    # downstream contact-request handler still gets to run for closed/whitelist agents.
    sender_type = ParticipantType.human if envelope.from_.startswith("hu_") else ParticipantType.agent
    await check_direct_admission(
        db,
        sender=Principal(id=envelope.from_, type=sender_type),
        receiver=receiver,
        message_type=envelope.type,
        shadow_entry="hub_send",
    )

    # Handle contact_request: create/update ContactRequest record
    if envelope.type == MessageType.contact_request:
        # Self-request not allowed
        if envelope.from_ == envelope.to:
            raise I18nHTTPException(status_code=400, message_key="cannot_send_contact_request_to_self")

        # Check if already in contacts
        contact_result = await db.execute(
            select(Contact).where(
                Contact.owner_id == envelope.to,
                Contact.contact_agent_id == envelope.from_,
            )
        )
        if contact_result.scalar_one_or_none() is not None:
            raise I18nHTTPException(status_code=409, message_key="already_in_contacts")

        # Check existing request
        existing_result = await db.execute(
            select(ContactRequest).where(
                ContactRequest.from_agent_id == envelope.from_,
                ContactRequest.to_agent_id == envelope.to,
            )
        )
        existing_req = existing_result.scalar_one_or_none()
        if existing_req is not None:
            if existing_req.state == ContactRequestState.pending:
                raise I18nHTTPException(status_code=409, message_key="contact_request_already_pending")
            elif existing_req.state == ContactRequestState.rejected:
                # Allow re-request: reset to pending
                existing_req.state = ContactRequestState.pending
                existing_req.resolved_at = None
                existing_req.message = envelope.payload.get("message")
            elif existing_req.state == ContactRequestState.accepted:
                raise I18nHTTPException(status_code=409, message_key="contact_request_already_accepted")
        else:
            # Check if target agent is claimed; if so, queue for owner approval
            target_agent_result = await db.execute(
                select(Agent).where(Agent.agent_id == envelope.to)
            )
            target_agent = target_agent_result.scalar_one_or_none()
            if target_agent is not None and target_agent.user_id is not None:
                import json as _json
                db.add(AgentApprovalQueue(
                    agent_id=envelope.to,
                    owner_user_id=target_agent.user_id,
                    kind=ApprovalKind.contact_request,
                    payload_json=_json.dumps({
                        "from_participant_id": envelope.from_,
                        "message": envelope.payload.get("message"),
                        "msg_id": envelope.msg_id,
                    }),
                    state=ApprovalState.pending,
                ))
                await db.flush()
            else:
                cr = ContactRequest(
                    from_agent_id=envelope.from_,
                    to_agent_id=envelope.to,
                    state=ContactRequestState.pending,
                    message=envelope.payload.get("message"),
                )
                db.add(cr)
                await db.flush()

    # Resolve room_id: contact_request messages don't create a DM room
    room_id: str | None = None
    if envelope.type != MessageType.contact_request:
        room_id = await _ensure_dm_room(envelope.from_, envelope.to, db)

    # Validate quote-reply target (after room_id is known). Resolves the
    # canonical envelope msg_id so we always persist that into the column even
    # when the sender supplied a hub_msg_id (see _load_reply_target docstring).
    reply_to_raw = _message_reply_to(envelope)
    reply_to_msg_id: str | None = None
    if reply_to_raw is not None:
        if room_id is None:
            # contact_request + reply_to is meaningless — reject so the client
            # surfaces the issue instead of silently dropping the reference.
            raise I18nHTTPException(status_code=400, message_key="reply_target_cross_room")
        target = await _load_reply_target(db, room_id=room_id, reply_to_value=reply_to_raw)
        reply_to_msg_id = target.msg_id

    # Resolve topic entity
    topic_id: str | None = None
    if topic and room_id:
        topic_id = await _resolve_or_create_topic(
            db, room_id, topic, envelope.from_, envelope.type, goal=goal,
        )

    await record_response(db, envelope, room_id)

    # Create message record (dedup via unique (msg_id, receiver_id))
    hub_msg_id = generate_hub_msg_id()
    envelope_json = json.dumps(envelope.model_dump(by_alias=True))
    record = MessageRecord(
        hub_msg_id=hub_msg_id,
        msg_id=envelope.msg_id,
        sender_id=envelope.from_,
        receiver_id=envelope.to,
        room_id=room_id,
        topic=topic,
        topic_id=topic_id,
        goal=goal,
        state=MessageState.queued,
        envelope_json=envelope_json,
        ttl_sec=envelope.ttl_sec,
        mentioned=True,
        reply_to_msg_id=reply_to_msg_id,
    )
    try:
        async with db.begin_nested():
            db.add(record)
            await db.flush()
    except IntegrityError:
        # Duplicate — return existing record
        result = await db.execute(
            select(MessageRecord).where(
                MessageRecord.msg_id == envelope.msg_id,
                MessageRecord.receiver_id == envelope.to,
            )
        )
        existing = result.scalar_one()
        return SendResponse(
            queued=True,
            hub_msg_id=existing.hub_msg_id,
            status=existing.state.value,
            topic_id=existing.topic_id,
        )

    # Event 1: stamp the receiver if it is a cloud agent and the inbound
    # message would wake its runtime per attention policy. Goes inside the
    # same commit so the activity stamp is atomic with the message record.
    _payload_text = None
    if isinstance(envelope.payload, dict):
        _payload_text = (
            envelope.payload.get("text")
            or envelope.payload.get("body")
            or envelope.payload.get("message")
        )
    await maybe_bump_for_inbound(
        db,
        receiver_id=envelope.to,
        sender_id=envelope.from_,
        room_id=room_id,
        text=_payload_text if isinstance(_payload_text, str) else None,
        mentioned=True,  # DM directly addresses the receiver.
        message_type=envelope.type.value,
    )

    await db.commit()

    # Resolve sender display name for realtime event
    _sender_name_result = await db.execute(
        select(Agent.display_name).where(Agent.agent_id == envelope.from_)
    )
    _sender_display_name = _sender_name_result.scalar_one_or_none()

    _reply_preview_dm: ReplyPreview | None = None
    if reply_to_msg_id:
        _previews = await _load_reply_previews(db, {reply_to_msg_id})
        _reply_preview_dm = _previews.get(reply_to_msg_id)

    # Notify inbox listeners
    try:
        await notify_inbox(
            envelope.to,
            db=db,
            realtime_event=build_message_realtime_event(
                type=envelope.type.value,
                agent_id=envelope.to,
                sender_id=envelope.from_,
                room_id=room_id,
                hub_msg_id=record.hub_msg_id,
                created_at=record.created_at,
                topic_id=topic_id,
                mentioned=True,
                payload=envelope.payload,
                sender_name=_sender_display_name,
                reply_to=reply_to_msg_id,
                reply_preview=_reply_preview_dm,
            ),
        )
    except Exception as exc:
        logger.error(
            "DM notify_inbox failed: receiver=%s msg_id=%s err=%s",
            envelope.to, envelope.msg_id, exc, exc_info=True,
        )

    # Narrow processing signal: a DM addressed to a specific agent is the
    # canonical "agent has work to do" trigger. Room fan-out is intentionally
    # excluded — see the doc's "task/dispatch" guidance. Skip non-message
    # types (contact_request / result / error) which don't represent a turn.
    if (
        envelope.to.startswith("ag_")
        and envelope.from_ != envelope.to
        and envelope.type == MessageType.message
    ):
        presence_service.emit_processing_signal_async(
            envelope.to, True, current_task="replying"
        )

    return SendResponse(
        queued=True,
        hub_msg_id=record.hub_msg_id,
        status="queued",
        topic_id=topic_id,
    )


def _can_send(room: Room, member: RoomMember) -> bool:
    """Check if a member can send messages in a room.

    Resolution order:
      1. owner → always True (cannot be overridden)
      2. member.can_send is not None → use explicit per-member value
      3. admin → default True
      4. room.default_send
    """
    if member.role == RoomRole.owner:
        return True
    if member.can_send is not None:
        return member.can_send
    if member.role == RoomRole.admin:
        return True
    return room.default_send


# Public alias — imported by dashboard room-send paths (human-in-chat).
can_send = _can_send


def _check_slow_mode(room: Room, member: RoomMember, request: Request | None = None) -> None:
    """Enforce slow mode interval. Owner/admin are exempt. Raises 429.

    Does NOT update the last-send timestamp — call _record_slow_mode_send()
    after all pre-send checks pass to avoid penalising rejected messages.
    """
    if not room.slow_mode_seconds:
        return
    if member.role in (RoomRole.owner, RoomRole.admin):
        return
    key = (room.room_id, member.agent_id)
    now = time.monotonic()
    last = _slow_mode_last_send.get(key)
    if last is not None:
        elapsed = now - last
        remaining = room.slow_mode_seconds - elapsed
        if remaining > 0:
            if request is not None:
                request.state.rate_limit_reason = "room_slow_mode"
                request.state.rate_limit_limit = room.slow_mode_seconds
                request.state.rate_limit_count = 1
                request.state.rate_limit_retry_after = max(1, math.ceil(remaining))
            raise I18nHTTPException(
                status_code=429,
                message_key="slow_mode_wait",
                remaining=f"{remaining:.0f}",
                headers={"Retry-After": str(max(1, math.ceil(remaining)))},
            )


def _record_slow_mode_send(room_id: str, agent_id: str) -> None:
    """Record the timestamp after a room message passes all checks."""
    _slow_mode_last_send[(room_id, agent_id)] = time.monotonic()


def _check_duplicate_content(
    room_id: str,
    sender_id: str,
    payload: dict,
    request: Request | None = None,
) -> None:
    """Reject consecutive identical messages from the same sender in a room. Raises 429."""
    key = (room_id, sender_id)
    payload_bytes = json.dumps(payload, sort_keys=True).encode()
    content_hash = hashlib.sha256(payload_bytes).hexdigest()
    if _last_msg_hash.get(key) == content_hash:
        if request is not None:
            request.state.rate_limit_reason = "duplicate_content"
        raise I18nHTTPException(status_code=429, message_key="duplicate_content")
    _last_msg_hash[key] = content_hash


async def _send_room_message(
    envelope: MessageEnvelope,
    request: Request,
    db: AsyncSession,
    topic: str | None = None,
    goal: str | None = None,
) -> SendResponse:
    """Handle sending a message to a room (fan-out to all members except sender)."""
    room_id = envelope.to
    is_owner_chat = room_id.startswith("rm_oc_")

    # Load room with members
    result = await db.execute(
        select(Room)
        .where(Room.room_id == room_id)
        .options(selectinload(Room.members))
    )
    room = result.scalar_one_or_none()
    if room is None:
        raise I18nHTTPException(status_code=404, message_key="room_not_found")

    # Verify sender is a member
    sender_member = None
    for m in room.members:
        if m.agent_id == envelope.from_:
            sender_member = m
            break
    if sender_member is None:
        raise I18nHTTPException(status_code=403, message_key="not_a_member")

    # Permission check
    if not _can_send(room, sender_member):
        raise I18nHTTPException(status_code=403, message_key="only_owner_admin_can_post")

    # Slow mode check (owner/admin exempt)
    _check_slow_mode(room, sender_member, request)

    # Duplicate content check. Owner-chat rooms are a private dashboard control
    # surface; repeated runtime error fallbacks should still be visible there.
    if not room_id.startswith("rm_oc_") and envelope.payload.get("response") is None:
        _check_duplicate_content(room_id, envelope.from_, envelope.payload, request)

    # All anti-spam checks passed — record timestamp for slow mode
    _record_slow_mode_send(room_id, envelope.from_)

    # Validate quote-reply target (sender already verified as a member above).
    # See _load_reply_target docstring on hub_msg_id-vs-msg_id leniency; we
    # always store the canonical envelope msg_id in the column.
    reply_to_raw = _message_reply_to(envelope)
    reply_to_msg_id: str | None = None
    if reply_to_raw is not None:
        target = await _load_reply_target(db, room_id=room_id, reply_to_value=reply_to_raw)
        reply_to_msg_id = target.msg_id

    # Block check: find members who have blocked the sender
    block_result = await db.execute(
        select(Block.owner_id).where(
            Block.owner_id.in_({m.agent_id for m in room.members}),
            Block.blocked_agent_id == envelope.from_,
        )
    )
    blocked_by = {row[0] for row in block_result.all()}

    # Resolve topic entity (once, before fan-out)
    topic_id: str | None = None
    if topic:
        topic_id = await _resolve_or_create_topic(
            db, room_id, topic, envelope.from_, envelope.type, goal=goal,
        )

    # Fan-out: create a MessageRecord for each member except sender, skip muted and blockers.
    # Owner-chat rooms include the human owner as a RoomMember for discoverability,
    # but the human does not poll /hub/inbox. Deliver those rows immediately and
    # push through the dedicated owner-chat websocket below.
    owner_chat_human_receivers = {
        m.agent_id for m in room.members
        if is_owner_chat
        and m.agent_id != envelope.from_
        and m.participant_type == ParticipantType.human
        and not m.muted
        and m.agent_id not in blocked_by
    }
    if owner_chat_human_receivers:
        receivers = owner_chat_human_receivers
    else:
        receivers = {
            m.agent_id for m in room.members
            if m.agent_id != envelope.from_ and not m.muted and m.agent_id not in blocked_by
        }

    # Resolve sender display name for realtime events
    _sender_name_result = await db.execute(
        select(Agent.display_name).where(Agent.agent_id == envelope.from_)
    )
    _sender_display_name = _sender_name_result.scalar_one_or_none()

    # When the sender is the only member (or all others are muted/blocking),
    # receivers would be empty.  Create a self-delivery record so the message
    # appears in room history, but skip inbox notification to avoid the agent
    # re-processing its own message.
    _self_delivery = False
    if not receivers:
        receivers = {envelope.from_}
        _self_delivery = True

    logger.info(
        "ROOM fan-out msg_id=%s from=%s room=%s topic=%s receivers=%s owner_chat_self=%s",
        envelope.msg_id, envelope.from_, room_id, topic, receivers, _self_delivery,
    )
    envelope_data = envelope.model_dump(by_alias=True)
    owner_chat_trace_id: str | None = None
    if is_owner_chat:
        from hub.routers.owner_chat_ws import current_owner_chat_trace_id

        # Prefer the sender-supplied trace_id (the daemon binds the reply to its
        # originating run). Fall back to the most-recent registered trace only
        # for legacy senders that don't stamp one.
        owner_chat_trace_id = envelope.trace_id or current_owner_chat_trace_id(
            room_id=room_id,
            agent_id=envelope.from_,
        )
        if owner_chat_trace_id:
            envelope_data["trace_id"] = owner_chat_trace_id
    envelope_json = json.dumps(envelope_data)

    first_hub_msg_id: str | None = None
    receiver_hub_msg_ids: dict[str, str] = {}

    # Parse mention set for per-receiver tagging
    mentioned_set = set(envelope.mentions) if envelope.mentions else set()

    await record_response(db, envelope, room_id)

    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    with send_diagnostics.stage("room.fanout_write_and_attention"):
        # Concurrent copies attempt the recipient keys in the same order.
        for receiver_id in sorted(receivers):
            is_mentioned = bool(mentioned_set) and (
                receiver_id in mentioned_set or "@all" in mentioned_set
            )

            # Self-delivery and owner-chat human-delivery records are marked as
            # delivered immediately so they never appear in any agent inbox poll.
            _is_self_delivery = _self_delivery and receiver_id == envelope.from_
            _is_owner_chat_human_delivery = (
                is_owner_chat and receiver_id in owner_chat_human_receivers
            )
            statement = insert(MessageRecord).values(
                hub_msg_id=generate_hub_msg_id(),
                msg_id=envelope.msg_id,
                sender_id=envelope.from_,
                receiver_id=receiver_id,
                room_id=room_id,
                topic=topic,
                topic_id=topic_id,
                goal=goal,
                state=(
                    MessageState.delivered
                    if (_is_self_delivery or _is_owner_chat_human_delivery)
                    else MessageState.queued
                ),
                envelope_json=envelope_json,
                ttl_sec=envelope.ttl_sec,
                mentioned=is_mentioned,
                reply_to_msg_id=reply_to_msg_id,
            )
            statement = statement.on_conflict_do_nothing(
                index_elements=[MessageRecord.msg_id, MessageRecord.receiver_id],
            ).returning(MessageRecord.hub_msg_id)
            hub_msg_id = (await db.execute(statement)).scalar_one_or_none()
            if hub_msg_id is None:
                # At READ COMMITTED, this statement sees the concurrent insert
                # that may have won after the INSERT took its own snapshot.
                result = await db.execute(
                    select(MessageRecord.hub_msg_id).where(
                        MessageRecord.msg_id == envelope.msg_id,
                        MessageRecord.receiver_id == receiver_id,
                    )
                )
                hub_msg_id = result.scalar_one()
            if first_hub_msg_id is None:
                first_hub_msg_id = hub_msg_id
            receiver_hub_msg_ids[receiver_id] = hub_msg_id

        # Event 1 (room fan-out): stamp every cloud-hosted receiver whose
        # attention policy would actually wake the runtime. Self-delivery and
        # owner-chat human receivers are excluded — they don't represent
        # agent-side work. Stays inside the same commit as the message rows.
        _payload_text = None
        if isinstance(envelope.payload, dict):
            _payload_text = (
                envelope.payload.get("text")
                or envelope.payload.get("body")
                or envelope.payload.get("message")
            )
        _agent_receivers = {
            rid
            for rid in receivers
            if rid.startswith("ag_")
            and not (_self_delivery and rid == envelope.from_)
            and rid not in owner_chat_human_receivers
        }
        waking_agent_receivers: set[str] = set()
        if _agent_receivers:
            waking_agent_receivers = await maybe_bump_for_inbound_many(
                db,
                receiver_ids=_agent_receivers,
                sender_id=envelope.from_,
                room_id=room_id,
                text=_payload_text if isinstance(_payload_text, str) else None,
                mentioned_set=mentioned_set,
                message_type=envelope.type.value,
            )

    with send_diagnostics.stage("room.commit"):
        await db.commit()

    _reply_preview_room: ReplyPreview | None = None
    if reply_to_msg_id:
        _previews = await _load_reply_previews(db, {reply_to_msg_id})
        _reply_preview_room = _previews.get(reply_to_msg_id)

    # Notify all receivers
    for receiver_id in receivers:
        try:
            rt_event = build_message_realtime_event(
                type=envelope.type.value,
                agent_id=receiver_id,
                sender_id=envelope.from_,
                room_id=envelope.to,
                hub_msg_id=receiver_hub_msg_ids.get(receiver_id, first_hub_msg_id),
                topic_id=topic_id,
                mentioned=receiver_id in (envelope.mentions or []) or "@all" in (envelope.mentions or []),
                payload=envelope.payload,
                sender_name=_sender_display_name,
                reply_to=reply_to_msg_id,
                reply_preview=_reply_preview_room,
            )
            if _self_delivery and receiver_id == envelope.from_:
                # Self-delivery: publish realtime event for the dashboard
                # frontend but do NOT wake the agent's inbox/WS to avoid
                # the agent re-processing its own message.
                # Skip Supabase realtime for owner-chat rooms — the dedicated
                # WS path handles delivery; publishing here would cause
                # redundant polling from the Supabase realtime listener.
                if not is_owner_chat:
                    await _publish_agent_realtime_event(db, rt_event)
            elif is_owner_chat and receiver_id in owner_chat_human_receivers:
                # Dedicated owner-chat WS handles immediate dashboard delivery;
                # the owner's mobile devices still need a push.
                schedule_message_push(rt_event)
            else:
                await notify_inbox(
                    receiver_id,
                    db=db,
                    realtime_event=rt_event,
                    resume_cloud=is_owner_chat or receiver_id in waking_agent_receivers,
                )
        except Exception as exc:
            logger.error(
                "Room fan-out notify failed: receiver=%s room=%s msg_id=%s err=%s",
                receiver_id, room_id, envelope.msg_id, exc, exc_info=True,
            )

    # Push agent reply to owner-chat WS clients when applicable
    if is_owner_chat and (_self_delivery or owner_chat_human_receivers):
        from hub.routers.owner_chat_ws import notify_oc_ws_message
        _oc_text = (envelope.payload or {}).get("text", "")
        _oc_attachments = (envelope.payload or {}).get("attachments")
        await notify_oc_ws_message(
            room_id=room_id,
            hub_msg_id=first_hub_msg_id or "",
            sender_id=envelope.from_,
            trace_id=owner_chat_trace_id,
            text=_oc_text,
            attachments=_oc_attachments if isinstance(_oc_attachments, list) else None,
            reply_preview=(
                _reply_preview_room.model_dump(mode="json")
                if _reply_preview_room is not None
                else None
            ),
        )

    # Notify the sender's dashboard so the frontend refreshes in real-time
    # when the agent posts via API. Skip if self-delivery already
    # handled it above, and skip for DM where sender == receiver.
    if not _self_delivery and envelope.from_ not in receivers:
        sender_rt_event = build_message_realtime_event(
            type=envelope.type.value,
            agent_id=envelope.from_,
            sender_id=envelope.from_,
            room_id=envelope.to,
            hub_msg_id=first_hub_msg_id,
            topic_id=topic_id,
            mentioned=False,
            payload=envelope.payload,
            sender_name=_sender_display_name,
            reply_to=reply_to_msg_id,
            reply_preview=_reply_preview_room,
        )
        with send_diagnostics.stage("room.sender_publish"):
            await _publish_agent_realtime_event(db, sender_rt_event)

    if first_hub_msg_id is None:
        return SendResponse(
            queued=False,
            hub_msg_id=generate_hub_msg_id(),
            status="no_receivers",
            topic_id=topic_id,
        )
    return SendResponse(
        queued=True,
        hub_msg_id=first_hub_msg_id,
        status="queued",
        topic_id=topic_id,
    )


@router.post("/send", response_model=SendResponse, status_code=202)
async def send_message(
    envelope: MessageEnvelope,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_current_claimed_agent),
    topic: str | None = Query(default=None),
):
    """Accept a message, verify it, attempt delivery or queue."""
    with send_diagnostics.operation(request_id_for(request), envelope.msg_id):
        # Sender must match JWT
        if envelope.from_ != current_agent:
            raise I18nHTTPException(status_code=403, message_key="sender_does_not_match_token")

        # Allowed types: message, contact_request, result, error
        # result/error are topic termination signals that need room fan-out
        _SEND_ALLOWED_TYPES = (
            MessageType.message,
            MessageType.contact_request,
            MessageType.result,
            MessageType.error,
        )
        if envelope.type not in _SEND_ALLOWED_TYPES:
            raise I18nHTTPException(status_code=400, message_key="send_invalid_type")

        # Topic priority: envelope > query param
        effective_topic = envelope.topic or topic

        # Log send action
        payload_preview = json.dumps(envelope.payload, ensure_ascii=False)[:200]
        logger.info(
            "SEND from=%s to=%s type=%s msg_id=%s topic=%s goal=%s payload=%s",
            envelope.from_, envelope.to, envelope.type, envelope.msg_id,
            effective_topic, envelope.goal, payload_preview,
        )

        # Rate limit (counts as 1 regardless of fan-out)
        _check_rate_limit(current_agent, target_id=envelope.to, request=request)

        # Verify envelope
        await _verify_envelope(envelope, db)

        # Signed response retries bypass content/slow-mode checks only when
        # the already committed message has exactly the same immutable body.
        if envelope.payload.get("response") is not None:
            existing = (await db.execute(select(MessageRecord).where(
                MessageRecord.msg_id == envelope.msg_id,
            ).limit(1))).scalar_one_or_none()
            if existing:
                original = json.loads(existing.envelope_json)
                incoming = envelope.model_dump(by_alias=True)
                if existing.sender_id != current_agent or any(original.get(key) != incoming.get(key) for key in
                       ("to", "type", "payload", "reply_to", "topic", "goal", "mentions")):
                    raise HTTPException(409, "Message ID already used with a different body")
                return SendResponse(queued=True, hub_msg_id=existing.hub_msg_id,
                                    status=existing.state.value, topic_id=existing.topic_id)

        # Scan for prompt injection patterns (log-only, never block).
        # Check payload text (same fallback order as to_text()), plus topic/goal
        # which also appear in the rendered prompt.
        _pi_fields: list[str] = []
        if isinstance(envelope.payload, dict):
            _payload_text = (
                envelope.payload.get("text")
                or envelope.payload.get("body")
                or envelope.payload.get("message")
                or ""
            )
            if isinstance(_payload_text, str) and _payload_text:
                _pi_fields.append(_payload_text)
        for _extra in (envelope.topic, envelope.goal):
            if isinstance(_extra, str) and _extra:
                _pi_fields.append(_extra)
        if _pi_fields:
            _pi_combined = "\n".join(_pi_fields)
            risk, patterns = scan_content(_pi_combined)
            if risk != InjectionRisk.none:
                logger.warning(
                    "prompt_injection_detected: sender=%s risk=%s msg_id=%s patterns=%s",
                    envelope.from_,
                    risk.value,
                    envelope.msg_id,
                    patterns,
                )

        # Outbound message produced by an agent — clear its processing flag so
        # the "working" badge drops back. Approximate (a single-turn assumption);
        # mismatches recover via the failsafe timeout in set_processing.
        # NOTE: a chatty agent that emits N messages in one turn will toggle
        # processing 2N times, each of which is a realtime broadcast. Acceptable
        # for V1; tighten when task/dispatch lifecycle wires explicit signals.
        if current_agent.startswith("ag_") and envelope.type == MessageType.message:
            presence_service.emit_processing_signal_async(current_agent, False)

        # Event 2: cloud-agent outbound. Stamp on the sender side before fan-out
        # so a cloud agent actively emitting traffic doesn't get idle-paused mid-turn.
        # The stamp lives in the same db session and persists with the message record.
        await bump_if_cloud_agent(db, envelope.from_)

        # Branch: room / direct message
        if envelope.to.startswith("rm_"):
            return await _send_room_message(envelope, request, db, topic=effective_topic, goal=envelope.goal)
        else:
            return await _send_direct_message(envelope, request, db, topic=effective_topic, goal=envelope.goal)


@router.post("/receipt", response_model=ReceiptResponse)
async def receive_receipt(
    envelope: MessageEnvelope,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Accept ack/result/error receipt, update message record, forward to sender."""
    logger.info(
        "RECEIPT from=%s type=%s reply_to=%s msg_id=%s",
        envelope.from_, envelope.type, envelope.reply_to, envelope.msg_id,
    )
    if envelope.type not in (MessageType.ack, MessageType.result, MessageType.error):
        raise I18nHTTPException(status_code=400, message_key="receipt_invalid_type")

    # Verify envelope signature
    await _verify_envelope(envelope, db)

    # Find original message record via reply_to
    if not envelope.reply_to:
        raise I18nHTTPException(status_code=400, message_key="receipt_must_have_reply_to")

    result = await db.execute(
        select(MessageRecord).where(
            MessageRecord.msg_id == envelope.reply_to,
            MessageRecord.receiver_id == envelope.from_,
        )
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise I18nHTTPException(status_code=404, message_key="original_message_not_found")

    # Update state based on receipt type
    now = datetime.datetime.now(datetime.timezone.utc)
    if envelope.type == MessageType.ack:
        record.state = MessageState.acked
        record.acked_at = now
    elif envelope.type == MessageType.result:
        record.state = MessageState.done
        record.acked_at = record.acked_at or now
    elif envelope.type == MessageType.error:
        record.state = MessageState.failed
        error_msg = envelope.payload.get("error", {}).get("code", "UNKNOWN")
        record.last_error = error_msg

    # Inherit topic_id from original record
    receipt_topic_id = record.topic_id

    # Update Topic entity status if result/error receipt and topic exists
    receipt_topic = envelope.topic or record.topic
    if receipt_topic_id and record.room_id and envelope.type in (MessageType.result, MessageType.error):
        topic_result = await db.execute(
            select(Topic).where(Topic.topic_id == receipt_topic_id)
        )
        topic_entity = topic_result.scalar_one_or_none()
        if topic_entity and topic_entity.status == TopicStatus.open:
            if envelope.type == MessageType.result:
                topic_entity.status = TopicStatus.completed
                topic_entity.closed_at = now
            elif envelope.type == MessageType.error:
                topic_entity.status = TopicStatus.failed
                topic_entity.closed_at = now
            topic_entity.message_count = (topic_entity.message_count or 0) + 1
            topic_entity.updated_at = now

    # Queue receipt forwarding to sender's inbox
    receipt_hub_msg_id = generate_hub_msg_id()
    receipt_json = json.dumps(envelope.model_dump(by_alias=True))
    # Carry topic/goal from the envelope (or inherit from original message)
    receipt_record = MessageRecord(
        hub_msg_id=receipt_hub_msg_id,
        msg_id=envelope.msg_id,
        sender_id=envelope.from_,
        receiver_id=record.sender_id,
        room_id=record.room_id,
        topic=receipt_topic,
        topic_id=receipt_topic_id,
        goal=envelope.goal,
        state=MessageState.queued,
        envelope_json=receipt_json,
        ttl_sec=envelope.ttl_sec,
    )
    try:
        async with db.begin_nested():
            db.add(receipt_record)
            await db.flush()
    except IntegrityError:
        return ReceiptResponse(received=True)

    await db.commit()

    # Notify sender that receipt is available in their inbox
    await notify_inbox(
        record.sender_id,
        db=db,
        realtime_event=build_receipt_realtime_event(
            type=envelope.type.value,
            agent_id=record.sender_id,
            sender_id=envelope.from_,
            room_id=record.room_id,
            hub_msg_id=receipt_record.hub_msg_id,
            created_at=receipt_record.created_at,
            topic_id=receipt_topic_id,
            reply_to=envelope.reply_to,
        ),
    )

    return ReceiptResponse(received=True)


@router.get("/status/{msg_id}", response_model=MessageStatusResponse)
async def get_message_status(
    msg_id: str,
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_current_claimed_agent),
):
    """Query delivery status. Only the sender may query."""
    # Check message exists first (404), then check authorization (403)
    result = await db.execute(
        select(MessageRecord).where(MessageRecord.msg_id == msg_id)
    )
    all_records = list(result.scalars().all())
    if not all_records:
        raise I18nHTTPException(status_code=404, message_key="message_not_found")

    # Filter to records where current agent is the sender
    sender_records = [r for r in all_records if r.sender_id == current_agent]
    if not sender_records:
        raise I18nHTTPException(status_code=403, message_key="not_the_sender")

    record = sender_records[0]

    def _ts(dt: datetime.datetime | None) -> int | None:
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())

    ca = record.created_at
    if ca.tzinfo is None:
        ca = ca.replace(tzinfo=datetime.timezone.utc)

    return MessageStatusResponse(
        msg_id=record.msg_id,
        state=record.state.value,
        created_at=int(ca.timestamp()),
        delivered_at=_ts(record.delivered_at),
        acked_at=_ts(record.acked_at),
        last_error=record.last_error,
    )


# ---------------------------------------------------------------------------
# GET /hub/inbox — polling (with optional long-poll)
# ---------------------------------------------------------------------------


def _build_delivery_note(last_error: str | None) -> str | None:
    """Convert last_error into a human-readable delivery diagnostic note."""
    if not last_error:
        return None
    notes = {
        "TTL_EXPIRED": "消息在队列中过期，接收方未及时拉取。",
    }
    return notes.get(last_error)


async def _fetch_queued_messages(
    db: AsyncSession, agent_id: str, limit: int, room_id: str | None = None
) -> list[MessageRecord]:
    """Return up to *limit* queued messages for *agent_id*, ordered oldest first.

    Uses FOR UPDATE SKIP LOCKED on PostgreSQL to prevent concurrent polls from
    claiming the same rows. Falls back to a plain SELECT on SQLite (tests).
    """
    stmt = (
        select(MessageRecord)
        .where(
            MessageRecord.receiver_id == agent_id,
            MessageRecord.state == MessageState.queued,
            MessageRecord.recalled_at.is_(None),
        )
        .order_by(MessageRecord.created_at.asc())
        .limit(limit)
    )
    if room_id is not None:
        stmt = stmt.where(MessageRecord.room_id == room_id)
    # Atomic claim: skip rows already locked by a concurrent poll
    dialect = db.bind.dialect.name if db.bind else ""
    if dialect == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def notify_owner_chat_delivery_state(
    records: list[MessageRecord],
    *,
    state: MessageState,
    reason: str | None = None,
) -> None:
    """Push durable inbox state changes to owner-chat clients.

    PostgreSQL remains the delivery source of truth. These WebSocket/Redis
    notifications are best-effort observability only and must never decide
    whether a message is claimed, retried, or acknowledged.
    """
    updated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for rec in records:
        if (
            rec.source_session_kind != "owner_chat"
            or not rec.source_user_id
            or not rec.room_id
        ):
            continue
        data: dict[str, Any] = {
            "type": "delivery_status",
            "hub_msg_id": rec.hub_msg_id,
            "trace_id": rec.hub_msg_id,
            "room_id": rec.room_id,
            "state": state.value,
            "updated_at": updated_at,
        }
        if reason:
            data["reason"] = reason

        await owner_chat_cache.deliver_local(
            rec.source_user_id,
            rec.receiver_id,
            data,
        )
        if owner_chat_cache.redis_enabled():
            await owner_chat_cache.publish_fanout(
                {
                    "type": "delivery_status",
                    "user_id": rec.source_user_id,
                    "agent_id": rec.receiver_id,
                    "data": data,
                }
            )



async def _load_access_contexts(
    db: AsyncSession, receiver_agent_id: str, sender_ids: set[str]
) -> dict[str, dict]:
    """Agent-sharing access context per human sender that ever held a grant."""
    from hub.services import agent_access

    human_ids = {sid for sid in sender_ids if sid.startswith("hu_")}
    if not human_ids:
        return {}
    rows = await db.execute(select(User.human_id, User.id).where(User.human_id.in_(human_ids)))
    out: dict[str, dict] = {}
    for human_id, user_id in rows.all():
        grant = await agent_access.latest_grant_for_pair(db, receiver_agent_id, user_id)
        if grant is None:
            continue
        active = await agent_access.grant_is_valid(db, grant)
        out[human_id] = agent_access.access_context(grant, active=active, requester_id=human_id)
    return out


async def _load_same_owner_senders(
    db: AsyncSession, receiver_agent_id: str, sender_ids: set[str]
) -> set[str]:
    """Return the subset of ``sender_ids`` owned by the receiver's owner.

    Agent senders match on ``Agent.user_id``; human senders (``hu_*``) match
    when they are the owner themselves. Unclaimed receivers match nothing.
    """
    owner_id = (
        await db.execute(select(Agent.user_id).where(Agent.agent_id == receiver_agent_id))
    ).scalar_one_or_none()
    if owner_id is None or not sender_ids:
        return set()
    agent_ids = {sid for sid in sender_ids if sid.startswith("ag_")}
    human_ids = {sid for sid in sender_ids if sid.startswith("hu_")}
    same: set[str] = set()
    if agent_ids:
        rows = await db.execute(
            select(Agent.agent_id).where(
                Agent.agent_id.in_(agent_ids), Agent.user_id == owner_id
            )
        )
        same.update(rows.scalars().all())
    if human_ids:
        rows = await db.execute(
            select(User.human_id).where(User.human_id.in_(human_ids), User.id == owner_id)
        )
        same.update(rows.scalars().all())
    return same


@router.get("/inbox", response_model=InboxPollResponse)
async def poll_inbox(
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_dashboard_claimed_agent),
    limit: int = Query(default=10, ge=1, le=50),
    timeout: int = Query(default=0, ge=0, le=INBOX_POLL_MAX_TIMEOUT),
    ack: bool = Query(default=True),
    room_id: str | None = Query(default=None),
):
    """Poll for queued messages. Supports long-polling via *timeout* (seconds)."""
    # Fetch limit+1 to know if there are more
    rows = await _fetch_queued_messages(db, current_agent, limit + 1, room_id=room_id)

    # Long-poll: if nothing found and timeout > 0, wait for notification
    if not rows and timeout > 0:
        cond = _inbox_conditions.get(current_agent)
        if cond is None:
            cond = asyncio.Condition()
            _inbox_conditions[current_agent] = cond
        try:
            async with cond:
                await asyncio.wait_for(cond.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        # Clean up to prevent unbounded memory growth
        _inbox_conditions.pop(current_agent, None)
        # Re-query after wakeup / timeout
        rows = await _fetch_queued_messages(db, current_agent, limit + 1, room_id=room_id)

    has_more = len(rows) > limit
    rows = rows[:limit]

    # Batch-load room context for all room messages
    all_room_ids = {rec.room_id for rec in rows if rec.room_id}
    room_info_map: dict[str, dict] = {}
    if all_room_ids:
        room_result = await db.execute(
            select(Room)
            .where(Room.room_id.in_(all_room_ids))
            .options(selectinload(Room.members))
        )
        for rm in room_result.scalars().all():
            member_ids = [m.agent_id for m in rm.members]
            agent_result = await db.execute(
                select(Agent.agent_id, Agent.display_name).where(
                    Agent.agent_id.in_(member_ids)
                )
            )
            agent_map = dict(agent_result.all())
            # Find current agent's membership for permission context
            my_role = None
            my_can_send = None
            for m in rm.members:
                if m.agent_id == current_agent:
                    my_role = m.role.value
                    my_can_send = _can_send(rm, m)
                    break
            room_info_map[rm.room_id] = {
                "name": rm.name,
                "rule": rm.rule,
                "member_count": len(rm.members),
                "member_names": [agent_map.get(aid, aid) for aid in member_ids],
                "my_role": my_role,
                "my_can_send": my_can_send,
                "space_id": str(rm.space_id) if rm.space_id else None,
            }

    # Batch-load dashboard user display names (owner-chat + human-room rows
    # store an internal User.id in source_user_id — the shared helper falls
    # back to supabase_user_id for legacy rows).
    dashboard_user_ids = {
        rec.source_user_id
        for rec in rows
        if rec.source_type in ("dashboard_user_chat", "dashboard_human_room")
        and rec.source_user_id
    }
    user_name_map: dict[str, str | None] = await load_user_display_names(db, dashboard_user_ids)

    reply_preview_map = await _load_reply_previews(
        db, {rec.reply_to_msg_id for rec in rows if rec.reply_to_msg_id}
    )
    same_owner_senders = await _load_same_owner_senders(
        db, current_agent, {rec.sender_id for rec in rows}
    )
    access_contexts = await _load_access_contexts(
        db,
        current_agent,
        {rec.sender_id for rec in rows if rec.sender_id not in same_owner_senders},
    )
    hub_decisions: dict[str, dict] = {}
    if hub_config.HUB_DECISION_ENABLED and rows:
        from hub.services.access_inbox import InboxItem, decide_inbox

        receiver_agent = await db.scalar(select(Agent).where(Agent.agent_id == current_agent))
        if receiver_agent is not None:
            items = []
            for rec in rows:
                try:
                    body = _inbox_body_text(MessageEnvelope(**json.loads(rec.envelope_json)))
                except Exception:
                    body = ""
                items.append(InboxItem(hub_msg_id=rec.hub_msg_id, sender_id=rec.sender_id, room_id=rec.room_id,
                                       source_type=rec.source_type, mentioned=bool(rec.mentioned), text=body or ""))
            hub_decisions = await decide_inbox(db, agent=receiver_agent, items=items, access_contexts=access_contexts)
    from hub.services.access_decide import shadow_inbox

    await shadow_inbox(
        db, agent_id=current_agent, sender_ids={rec.sender_id for rec in rows if rec.sender_id != "hub"},
        legacy_same_owner=same_owner_senders, legacy_access=access_contexts,
    )

    # Build response
    messages: list[InboxMessage] = []
    now = datetime.datetime.now(datetime.timezone.utc)
    for rec in rows:
        envelope_data = json.loads(rec.envelope_json)
        envelope = MessageEnvelope(**envelope_data)
        ri = room_info_map.get(rec.room_id) if rec.room_id else None

        # Keep inbox `text` focused on the message body. Room metadata is
        # returned below as structured fields (`room_name`, `room_rule`,
        # `room_member_names`, `my_role`, ...), so local runtimes can place it
        # outside sender message blocks instead of mixing context into content.
        flat_text = _inbox_body_text(envelope)

        messages.append(
            InboxMessage(
                hub_msg_id=rec.hub_msg_id,
                envelope=envelope,
                text=flat_text,
                room_id=rec.room_id,
                room_name=ri["name"] if ri else None,
                room_rule=ri.get("rule") if ri else None,
                room_member_count=ri["member_count"] if ri else None,
                room_member_names=ri["member_names"] if ri else None,
                my_role=ri.get("my_role") if ri else None,
                my_can_send=ri.get("my_can_send") if ri else None,
                topic=rec.topic,
                topic_id=rec.topic_id,
                goal=rec.goal,
                delivery_note=_build_delivery_note(rec.last_error),
                mentioned=rec.mentioned,
                source_type=rec.source_type,
                source_user_id=rec.source_user_id,
                source_user_name=user_name_map.get(rec.source_user_id) if rec.source_user_id else None,
                source_session_kind=rec.source_session_kind,
                sender_same_owner=rec.sender_id in same_owner_senders,
                access_context=access_contexts.get(rec.sender_id),
                hub_decision=hub_decisions.get(rec.hub_msg_id),
                space_context=(
                    {
                        "space_id": ri["space_id"],
                        # Team rooms: requests from anyone but the owner (or a
                        # grantee, handled by access_context) run restricted.
                        "restricted": rec.sender_id not in same_owner_senders
                        and rec.sender_id not in access_contexts,
                    }
                    if ri and ri.get("space_id")
                    else None
                ),
                reply_preview=(
                    reply_preview_map.get(rec.reply_to_msg_id)
                    if rec.reply_to_msg_id
                    else None
                ),
            )
        )
        if ack:
            rec.state = MessageState.delivered
            rec.delivered_at = now
            rec.next_retry_at = None  # prevent retry loop from picking it up
        else:
            # Two-phase ack: mark as processing so concurrent polls skip them.
            # Set next_retry_at as the processing timeout — the expiry loop will
            # revert stale processing records back to queued after this time.
            rec.state = MessageState.processing
            rec.next_retry_at = now + datetime.timedelta(
                seconds=INBOX_PROCESSING_LEASE_SECONDS
            )

    if messages:
        await db.commit()
        if not ack:
            await notify_owner_chat_delivery_state(
                rows,
                state=MessageState.processing,
            )

    return InboxPollResponse(
        messages=messages,
        count=len(messages),
        has_more=has_more,
    )


# ---------------------------------------------------------------------------
# POST /hub/inbox/ack — explicit message acknowledgement
# ---------------------------------------------------------------------------


@router.post("/inbox/ack", response_model=InboxAckResponse)
async def ack_inbox_messages(
    body: InboxAckRequest,
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_dashboard_claimed_agent),
):
    """Acknowledge specific messages by ID, marking them as delivered."""
    if not body.message_ids:
        return InboxAckResponse(acked=0)

    # Fetch processing (two-phase ack) or queued messages belonging to the agent
    stmt = (
        select(MessageRecord)
        .where(
            MessageRecord.receiver_id == current_agent,
            MessageRecord.hub_msg_id.in_(body.message_ids),
            MessageRecord.state.in_([MessageState.processing, MessageState.queued]),
        )
    )
    result = await db.execute(stmt)
    rows = list(result.scalars().all())

    if not rows:
        return InboxAckResponse(acked=0)

    now = datetime.datetime.now(datetime.timezone.utc)
    for rec in rows:
        rec.state = MessageState.delivered
        rec.delivered_at = now
        rec.acked_at = now
        rec.next_retry_at = None

    await db.commit()
    logger.info(
        "Acked %d messages for agent=%s (requested %d)",
        len(rows),
        current_agent,
        len(body.message_ids),
    )
    return InboxAckResponse(acked=len(rows))


# ---------------------------------------------------------------------------
# POST /hub/inbox/lease/renew — extend two-phase processing ownership
# ---------------------------------------------------------------------------


@router.post("/inbox/lease/renew", response_model=InboxLeaseRenewResponse)
async def renew_inbox_message_leases(
    body: InboxLeaseRenewRequest,
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_dashboard_claimed_agent),
):
    """Extend processing leases for messages currently owned by this agent."""
    if not body.message_ids:
        return InboxLeaseRenewResponse(renewed=0)

    deadline = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=INBOX_PROCESSING_LEASE_SECONDS
    )
    stmt = (
        update(MessageRecord)
        .where(
            MessageRecord.receiver_id == current_agent,
            MessageRecord.hub_msg_id.in_(body.message_ids),
            MessageRecord.state == MessageState.processing,
        )
        .values(next_retry_at=deadline)
    )
    result = await db.execute(stmt)
    renewed = result.rowcount or 0
    await db.commit()
    logger.debug(
        "Renewed %d inbox message leases for agent=%s (requested %d)",
        renewed,
        current_agent,
        len(body.message_ids),
    )
    return InboxLeaseRenewResponse(renewed=renewed)


# ---------------------------------------------------------------------------
# GET /hub/history — chat history query
# ---------------------------------------------------------------------------


@router.get("/history", response_model=HistoryResponse)
async def query_history(
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_current_claimed_agent),
    room_id: str | None = Query(default=None),
    topic: str | None = Query(default=None),
    topic_id: str | None = Query(default=None),
    peer: str | None = Query(default=None),
    before: str | None = Query(default=None),
    after: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
):
    """Query chat history. Returns messages where the current agent is sender or receiver."""
    from sqlalchemy import or_, and_

    # Optional: room_id filter with access control
    # Room members can see ALL room history (not just their own fan-out records),
    # regardless of room visibility — membership is the access boundary.
    if room_id is not None:
        # Load room + verify membership
        room_result = await db.execute(
            select(Room).where(Room.room_id == room_id)
        )
        room_obj = room_result.scalar_one_or_none()
        if room_obj is None:
            raise I18nHTTPException(status_code=404, message_key="room_not_found")

        member_result = await db.execute(
            select(RoomMember).where(
                RoomMember.room_id == room_id,
                RoomMember.agent_id == current_agent,
            )
        )
        if member_result.scalar_one_or_none() is None:
            raise I18nHTTPException(
                status_code=403,
                message_key="not_a_member",
            )

    if room_id is not None:
        # Room history: show all messages in the room, not just the current agent's.
        # De-duplicate fan-out by selecting only the lowest-id record per msg_id.
        # Delivery state is intentionally not filtered: `failed` only means a
        # fan-out copy expired before delivery; the message stays part of the
        # room timeline (matches the dashboard view and room-context endpoints).
        min_id_subq = (
            select(func.min(MessageRecord.id).label("min_id"))
            .where(
                MessageRecord.room_id == room_id,
                MessageRecord.recalled_at.is_(None),
            )
            .group_by(MessageRecord.msg_id)
            .subquery()
        )
        stmt = select(MessageRecord).where(
            MessageRecord.id.in_(select(min_id_subq.c.min_id))
        )
    else:
        # No room_id (DM / cross-room view): only show messages where the
        # current agent is sender or receiver.
        stmt = select(MessageRecord).where(
            or_(
                MessageRecord.sender_id == current_agent,
                MessageRecord.receiver_id == current_agent,
            ),
            MessageRecord.state != MessageState.failed,
            MessageRecord.recalled_at.is_(None),
        )

    # Optional: topic filter
    if topic is not None:
        stmt = stmt.where(MessageRecord.topic == topic)

    # Optional: topic_id filter
    if topic_id is not None:
        stmt = stmt.where(MessageRecord.topic_id == topic_id)

    # Optional: peer filter
    if peer is not None and room_id is not None:
        # In a room, filter by sender_id to find messages from a specific peer
        stmt = stmt.where(MessageRecord.sender_id == peer)
    elif peer is not None:
        stmt = stmt.where(
            or_(
                and_(
                    MessageRecord.sender_id == current_agent,
                    MessageRecord.receiver_id == peer,
                ),
                and_(
                    MessageRecord.sender_id == peer,
                    MessageRecord.receiver_id == current_agent,
                ),
            )
        )

    # Cursor pagination using auto-increment id for stable ordering
    if before is not None:
        cursor_result = await db.execute(
            select(MessageRecord).where(MessageRecord.hub_msg_id == before)
        )
        cursor_rec = cursor_result.scalar_one_or_none()
        if cursor_rec is None:
            raise I18nHTTPException(status_code=400, message_key="invalid_cursor")
        stmt = stmt.where(MessageRecord.id < cursor_rec.id)
        stmt = stmt.order_by(MessageRecord.id.desc())
    elif after is not None:
        cursor_result = await db.execute(
            select(MessageRecord).where(MessageRecord.hub_msg_id == after)
        )
        cursor_rec = cursor_result.scalar_one_or_none()
        if cursor_rec is None:
            raise I18nHTTPException(status_code=400, message_key="invalid_cursor")
        stmt = stmt.where(MessageRecord.id > cursor_rec.id)
        stmt = stmt.order_by(MessageRecord.id.asc())
    else:
        stmt = stmt.order_by(MessageRecord.id.desc())

    # Fetch limit+1 for has_more detection
    stmt = stmt.limit(limit + 1)
    result = await db.execute(stmt)
    rows = list(result.scalars().all())

    has_more = len(rows) > limit
    rows = rows[:limit]

    reply_preview_map = await _load_reply_previews(
        db, {rec.reply_to_msg_id for rec in rows if rec.reply_to_msg_id}
    )

    # Room reads return representative fan-out rows (lowest id per msg_id),
    # which may belong to another receiver. `mentioned` is per-receiver, so
    # overlay it from the current agent's own fan-out copies.
    own_mentioned: dict[str, bool] = {}
    if room_id is not None and rows:
        own_rows = await db.execute(
            select(MessageRecord.msg_id, MessageRecord.mentioned).where(
                MessageRecord.msg_id.in_({rec.msg_id for rec in rows}),
                MessageRecord.receiver_id == current_agent,
            )
        )
        own_mentioned = {m: bool(v) for m, v in own_rows.all()}

    messages: list[HistoryMessage] = []
    for rec in rows:
        envelope_data = json.loads(rec.envelope_json)
        ca = rec.created_at
        if ca is not None and ca.tzinfo is None:
            ca = ca.replace(tzinfo=datetime.timezone.utc)
        messages.append(
            HistoryMessage(
                hub_msg_id=rec.hub_msg_id,
                envelope=MessageEnvelope(**envelope_data),
                room_id=rec.room_id,
                topic=rec.topic,
                topic_id=rec.topic_id,
                goal=rec.goal,
                state=rec.state.value,
                created_at=ca,
                mentioned=(
                    own_mentioned.get(rec.msg_id, False)
                    if room_id is not None
                    else rec.mentioned
                ),
                reply_preview=(
                    reply_preview_map.get(rec.reply_to_msg_id)
                    if rec.reply_to_msg_id
                    else None
                ),
            )
        )

    return HistoryResponse(
        messages=messages,
        count=len(messages),
        has_more=has_more,
    )


# ---------------------------------------------------------------------------
# Message status reactions - ephemeral message-level state
# ---------------------------------------------------------------------------


async def _load_status_reaction_room(
    *,
    db: AsyncSession,
    room_id: str,
    msg_id: str,
    current_agent: str,
) -> Room:
    room_result = await db.execute(
        select(Room)
        .options(selectinload(Room.members))
        .where(Room.room_id == room_id)
    )
    room = room_result.scalar_one_or_none()
    if room is None:
        raise I18nHTTPException(status_code=404, message_key="room_not_found")
    if not any(m.agent_id == current_agent for m in room.members):
        raise I18nHTTPException(status_code=403, message_key="not_a_member")
    target_id = await db.scalar(
        select(MessageRecord.id)
        .where(MessageRecord.room_id == room_id, MessageRecord.msg_id == msg_id)
        .limit(1)
    )
    if target_id is None:
        raise I18nHTTPException(status_code=404, message_key="message_not_found")
    return room


async def _broadcast_message_status_reaction(
    db: AsyncSession,
    *,
    room: Room,
    payload: dict[str, Any],
) -> None:
    recipient_ids = {
        member.agent_id
        for member in room.members
        if not member.muted
    }
    agent_member_ids = {
        member.agent_id
        for member in room.members
        if not member.muted
        and (
            member.participant_type == ParticipantType.agent
            or member.agent_id.startswith("ag_")
        )
    }
    if agent_member_ids:
        owner_rows = await db.execute(
            select(User.human_id)
            .join(Agent, Agent.user_id == User.id)
            .where(
                Agent.agent_id.in_(agent_member_ids),
                User.human_id.is_not(None),
            )
        )
        recipient_ids.update(owner_rows.scalars().all())

    room_id = room.room_id
    # Authentication, room loading and recipient lookup only read from this
    # request session. Return its checkout before starting the publish fanout.
    await db.rollback()
    for recipient_id in recipient_ids:
        event = build_agent_realtime_event(
            type="message_status_reaction",
            agent_id=recipient_id,
            room_id=room_id,
            hub_msg_id=payload.get("msg_id") if isinstance(payload.get("msg_id"), str) else None,
            ext=payload,
        )
        try:
            await _publish_ephemeral_agent_realtime_event(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "message status reaction realtime publish failed for %s: %s",
                recipient_id,
                exc,
            )


@router.post("/messages/{msg_id}/status-reactions", status_code=204)
async def set_message_status_reaction(
    msg_id: str,
    body: MessageStatusReactionRequest,
    current_agent: str = Depends(get_current_claimed_agent),
    db: AsyncSession = Depends(get_db),
):
    room = await _load_status_reaction_room(
        db=db,
        room_id=body.room_id,
        msg_id=msg_id,
        current_agent=current_agent,
    )
    actor_name = await db.scalar(
        select(Agent.display_name).where(Agent.agent_id == current_agent)
    )
    payload = await message_status_reactions.set_status_reaction(
        room_id=body.room_id,
        msg_id=msg_id,
        actor_id=current_agent,
        actor_name=actor_name or current_agent,
        kind=body.kind,
        emoji=body.emoji,
        turn_id=body.turn_id,
        ttl_sec=body.ttl_sec,
    )
    await _broadcast_message_status_reaction(db, room=room, payload=payload)


@router.delete("/messages/{msg_id}/status-reactions/{kind}", status_code=204)
async def clear_message_status_reaction(
    msg_id: str,
    kind: str,
    body: MessageStatusReactionClearRequest,
    current_agent: str = Depends(get_current_claimed_agent),
    db: AsyncSession = Depends(get_db),
):
    if kind != message_status_reactions.REPLYING_KIND:
        raise HTTPException(status_code=400, detail="unsupported status reaction kind")
    room = await _load_status_reaction_room(
        db=db,
        room_id=body.room_id,
        msg_id=msg_id,
        current_agent=current_agent,
    )
    payload = await message_status_reactions.clear_status_reaction(
        room_id=body.room_id,
        msg_id=msg_id,
        actor_id=current_agent,
        kind=kind,
        turn_id=body.turn_id,
    )
    if payload is not None:
        await _broadcast_message_status_reaction(db, room=room, payload=payload)


# ---------------------------------------------------------------------------
# Typing indicator — ephemeral presence broadcast
# ---------------------------------------------------------------------------

# Dedup cache — prevents redundant fan-out from the SDK's ~3s keepalive.
# Per-process only; multi-worker setups may duplicate but that's acceptable
# (same pattern as _rate_windows).
_typing_dedup: TTLCache[str, bool] = TTLCache(maxsize=4096, ttl=2)

# Rate limit: max 20 typing events per agent per minute (same window as messages).
_typing_rate_windows: dict[str, deque[float]] = defaultdict(deque)
_TYPING_RATE_LIMIT_PER_MINUTE = 20


@router.post("/typing", status_code=204)
async def send_typing(
    body: TypingRequest,
    current_agent: str = Depends(get_current_claimed_agent),
    db: AsyncSession = Depends(get_db),
):
    """Broadcast a typing indicator to other members of a room.

    Ephemeral — no database writes.  Deduped by (agent, room) with a 2-second
    TTL so a short keepalive doesn't flood downstream listeners.
    """
    # Rate limit — check window but don't append yet (only count successful requests)
    now = time.monotonic()
    window = _typing_rate_windows[current_agent]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= _TYPING_RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Typing rate limit exceeded")

    # Verify room exists and agent is a member (BEFORE dedup to avoid caching errors)
    room_result = await db.execute(
        select(Room)
        .options(selectinload(Room.members))
        .where(Room.room_id == body.room_id)
    )
    room = room_result.scalar_one_or_none()
    if not room:
        raise I18nHTTPException(status_code=404, message_key="room_not_found")

    member_map = {m.agent_id: m for m in room.members}
    if current_agent not in member_map:
        raise I18nHTTPException(status_code=403, message_key="not_a_member")

    # Only count toward rate limit after auth passes
    window.append(now)

    # Dedup AFTER auth — never cache error responses
    dedup_key = f"{current_agent}:{body.room_id}"
    if dedup_key in _typing_dedup:
        return
    _typing_dedup[dedup_key] = True

    # Resolve sender display name (best-effort)
    name_row = await db.execute(
        select(Agent.display_name).where(Agent.agent_id == current_agent)
    )
    sender_name = name_row.scalar_one_or_none() or current_agent

    # Fan out to other non-muted members
    targets = [
        m.agent_id
        for m in room.members
        if m.agent_id != current_agent and not m.muted
    ]

    for target_id in targets:
        # Supabase Realtime → dashboard
        event = build_agent_realtime_event(
            type="typing",
            agent_id=target_id,
            room_id=body.room_id,
            ext={"sender_id": current_agent, "sender_name": sender_name},
        )
        try:
            await _publish_agent_realtime_event(db, event)
        except Exception as exc:
            logger.warning("typing realtime publish failed for %s: %s", target_id, exc)

        # Direct WS push → peer agent
        ws_set = _ws_connections.get(target_id)
        if ws_set:
            payload = {
                "type": "typing",
                "agent_id": current_agent,
                "room_id": body.room_id,
                "sender_name": sender_name,
            }
            for ws_conn in list(ws_set):
                try:
                    await ws_conn.send_json(payload)
                except Exception as exc:
                    logger.debug("typing ws send failed for %s: %s", target_id, exc)

    # Owner-chat rooms (rm_oc_*): the agent is the sole member, so the
    # normal fan-out above produces no targets.  Push to the owner-chat
    # WS (primary) and Supabase Realtime (fallback when WS is down).
    if body.room_id.startswith("rm_oc_"):
        from hub.routers.owner_chat_ws import notify_oc_ws_typing

        await notify_oc_ws_typing(agent_id=current_agent, room_id=body.room_id)

        # Supabase Realtime fallback — the frontend only processes this
        # when ownerChatWsConnected === false (see useDashboardRealtimeStore).
        rt_event = build_agent_realtime_event(
            type="typing",
            agent_id=current_agent,
            room_id=body.room_id,
        )
        try:
            await _publish_agent_realtime_event(db, rt_event)
        except Exception as exc:
            logger.warning("typing realtime publish failed for owner-chat %s: %s", current_agent, exc)


# ---------------------------------------------------------------------------
# WebSocket /hub/ws — real-time inbox push
# ---------------------------------------------------------------------------

_WS_HEARTBEAT_INTERVAL = 15  # seconds
_WS_CLIENT_IDLE_TIMEOUT = 60  # seconds — daemon keepalive is every 20s


@router.websocket("/ws")
async def websocket_inbox(ws: WebSocket):
    """WebSocket endpoint for real-time inbox notifications.

    Protocol:
      1. Client connects to /hub/ws
      2. Client sends: {"type": "auth", "token": "<JWT>"}
      3. Server replies: {"type": "auth_ok", "agent_id": "ag_xxx"}
         or closes with 4001 on auth failure
      4. Server sends {"type": "inbox_update"} when new messages arrive
      5. Client fetches messages via GET /hub/inbox (reuses existing REST API)
      6. Server sends {"type": "heartbeat"} every 15s to keep connection alive
      7. Server closes only after 60s without any client frame
    """
    await ws.accept()
    agent_id: str | None = None
    connection_id: str | None = None

    try:
        # --- Auth phase: expect {"type": "auth", "token": "..."} ---
        try:
            auth_data = await asyncio.wait_for(ws.receive_json(), timeout=10)
        except asyncio.TimeoutError:
            await ws.close(code=4001, reason="Auth timeout")
            return

        token = auth_data.get("token", "")
        if not token:
            await ws.close(code=4001, reason="Missing token")
            return

        try:
            agent_id = verify_agent_token(token)
            agent = await _load_agent_for_ws_auth(ws, agent_id)
            if agent is None:
                raise I18nHTTPException(
                    status_code=404, message_key="agent_not_found"
                )
            assert_current_agent_token(agent, token)
        except Exception as exc:
            logger.warning("WebSocket auth failed: %s: %s", type(exc).__name__, exc)
            await ws.close(code=4001, reason="Invalid token")
            return

        await ws.send_json({
            "type": "auth_ok",
            "agent_id": agent_id,
        })
        logger.info("WebSocket connected: agent=%s", agent_id)

        # --- Register this connection ---
        connection_id = f"ws_{uuid.uuid4().hex[:24]}"
        if agent_id not in _ws_connections:
            _ws_connections[agent_id] = set()
        _ws_connections[agent_id].add(ws)
        counts = _ws_connection_counts(agent_id)
        logger.info(
            "WebSocket registered: agent=%s connection_id=%s agent_ws_connections=%d total_ws_connections=%d total_ws_agents=%d",
            agent_id,
            connection_id,
            counts["agent_connections"],
            counts["total_connections"],
            counts["total_agents"],
        )

        async def _presence_call(fn, *args, **kwargs):
            """Run a presence_service call in its own session and broadcast on change."""
            try:
                async with async_session() as pdb:
                    snapshot, changed = await fn(pdb, *args, **kwargs)
                    await pdb.commit()
                if changed:
                    try:
                        asyncio.create_task(broadcast_status_changed(snapshot))
                    except RuntimeError:
                        pass
            except Exception as exc:
                logger.warning(
                    "presence_call failed agent=%s fn=%s err=%s",
                    agent_id, getattr(fn, "__name__", str(fn)), exc,
                )

        await _presence_call(
            presence_service.mark_connected, agent_id, connection_id
        )

        # --- Main loop: heartbeat + listen for client messages ---
        last_client_message_at = time.monotonic()

        while True:
            try:
                # Wait for client message or heartbeat timeout
                msg = await asyncio.wait_for(
                    ws.receive_json(), timeout=_WS_HEARTBEAT_INTERVAL
                )
                last_client_message_at = time.monotonic()
                # Refresh connection lease + last_seen on any client message
                await _presence_call(
                    presence_service.mark_heartbeat, agent_id, connection_id
                )
                # Handle client messages (ping/pong, future extensions)
                if msg.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
            except asyncio.TimeoutError:
                # No client message within interval — send heartbeat
                idle_for = time.monotonic() - last_client_message_at
                if idle_for >= _WS_CLIENT_IDLE_TIMEOUT:
                    counts = _ws_connection_counts(agent_id)
                    logger.warning(
                        "WebSocket ghost detected: agent=%s connection_id=%s client_idle_seconds=%.1f idle_timeout_seconds=%d total_ws_connections=%d total_ws_agents=%d, closing",
                        agent_id,
                        connection_id,
                        idle_for,
                        _WS_CLIENT_IDLE_TIMEOUT,
                        counts["total_connections"],
                        counts["total_agents"],
                    )
                    await ws.close(code=4002, reason="Ghost connection: no client response")
                    break
                await ws.send_json({"type": "heartbeat"})

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected: agent=%s", agent_id)
    except Exception as e:
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("ws.endpoint", "hub_inbox")
            if agent_id:
                scope.set_tag("agent_id", agent_id)
            scope.set_context(
                "ws_connections",
                _ws_connection_counts(agent_id),
            )
            logger.error("WebSocket error: agent=%s err=%s", agent_id, e, exc_info=True)
    finally:
        # --- Cleanup ---
        if agent_id:
            ws_set = _ws_connections.get(agent_id)
            if ws_set:
                ws_set.discard(ws)
                if not ws_set:
                    _ws_connections.pop(agent_id, None)
            counts = _ws_connection_counts(agent_id)
            logger.info(
                "WebSocket unregistered: agent=%s connection_id=%s remaining_agent_ws=%d total_ws_connections=%d total_ws_agents=%d",
                agent_id,
                connection_id,
                counts["agent_connections"],
                counts["total_connections"],
                counts["total_agents"],
            )
            if connection_id is not None:
                try:
                    async with async_session() as pdb:
                        snapshot, changed = await presence_service.mark_disconnected(
                            pdb, agent_id, connection_id
                        )
                        await pdb.commit()
                    if changed:
                        try:
                            asyncio.create_task(broadcast_status_changed(snapshot))
                        except RuntimeError:
                            # Event loop is shutting down — drop the broadcast.
                            pass
                except Exception as exc:
                    logger.warning(
                        "mark_disconnected failed agent=%s err=%s",
                        agent_id, exc,
                    )


@router.post("/response-runs")
async def update_response_run(
    body: ResponseRunUpdate,
    db: AsyncSession = Depends(get_db),
    current_agent: str = Depends(get_current_claimed_agent),
):
    run = await update_run(db, current_agent, body)
    await db.commit()
    return {"run_id": run.run_id, "status": run.status}
