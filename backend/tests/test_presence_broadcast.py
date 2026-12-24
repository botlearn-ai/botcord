"""Exercise presence batch boundaries without a live Realtime endpoint."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hub.routers import hub


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "checkout", "rollback", "commit"])
async def test_presence_continues_after_failed_batch_without_replay(
    real_realtime_publisher, monkeypatch, failure
):
    subject = "ag_subject"
    owner = "hu_owner"
    observers = {f"hu_observer_{i}" for i in range(99)} | {owner}
    targets = observers | {subject}
    monkeypatch.setattr("hub.database.async_session", MagicMock())
    monkeypatch.setattr(hub, "_collect_presence_observers", AsyncMock(return_value=observers))
    monkeypatch.setattr(hub, "_resolve_owner_human_id", AsyncMock(return_value=owner))
    fallback = AsyncMock()
    monkeypatch.setattr(hub, "_publish_ephemeral_agent_realtime_event", fallback)
    first, last = AsyncMock(), AsyncMock()
    if failure == "rollback":
        first.__aenter__.return_value.execute.side_effect = RuntimeError("send failed")
        first.__aenter__.return_value.rollback.side_effect = RuntimeError("rollback failed")
    elif failure == "commit":
        first.__aenter__.return_value.commit.side_effect = RuntimeError("lost reply")

    engine = MagicMock()
    engine.connect.side_effect = [
        RuntimeError("pool timeout") if failure == "checkout" else first,
        last,
    ]
    monkeypatch.setattr(hub, "engine", engine)
    snapshot = SimpleNamespace(
        agent_id=subject, version=1, for_observer=lambda *, is_owner: {"visible": is_owner},
    )
    await hub.broadcast_status_changed(snapshot)

    assert engine.connect.call_count == 2
    fallback.assert_not_awaited()
    remainder = last.__aenter__.return_value
    remainder.execute.assert_awaited_once()
    remainder.commit.assert_awaited_once()
    tail = remainder.execute.await_args.args[1]
    assert len(tail) == 1
    if failure == "checkout":
        return
    batch = first.__aenter__.return_value
    batch.execute.assert_awaited_once()
    rows = batch.execute.await_args.args[1]
    assert len(rows) == 100
    payloads = [json.loads(row["payload"]) for row in rows + tail]
    assert {event["agent_id"] for event in payloads} == targets
    assert {event["agent_id"] for event in payloads if event["ext"]["status"]["visible"]} == {
        owner, subject,
    }
    if failure == "rollback":
        batch.rollback.assert_awaited_once()
        batch.commit.assert_not_awaited()
    else:
        batch.commit.assert_awaited_once()
