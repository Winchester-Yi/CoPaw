# -*- coding: utf-8 -*-
"""Boundary-level epoch, sharded manifest, and archived turn-state chunks."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from agentscope.message import Msg

from swe.agents.memory.chat_checkpoint import CheckpointRecord
from swe.agents.memory.checkpoint_storage_v2 import CheckpointStorageV2
from swe.agents.memory import turn_state_chunks
from swe.agents.memory.conversation_archive import ConversationArchiveStore
from swe.app.runner import cron_history_chunks


def _message(index: int) -> Msg:
    message = Msg(
        name="user",
        role="user",
        content=f"message-{index}",
        timestamp=f"2026-08-01 12:00:{index:02d}.000",
    )
    message.id = f"message:{index}"
    return message


def _store_v2(tmp_path: Path):
    chat_id = str(uuid.uuid4())
    store = ConversationArchiveStore(tmp_path / "dialog")
    storage = CheckpointStorageV2(store.path_for(chat_id))
    storage.initialize(
        CheckpointRecord.new(chat_id=chat_id, epoch=1),
        {"boundaries": []},
        {},
        {},
    )
    return chat_id, store, storage


@pytest.mark.asyncio
async def test_boundary_epoch_replaces_evidence_and_sharded_manifest_reads(
    tmp_path: Path,
) -> None:
    chat_id, store, storage = _store_v2(tmp_path)
    first = await store.commit(chat_id, [_message(1), _message(2)])
    second = await store.commit(chat_id, [_message(3)])

    assert first.epoch == 1
    assert second.epoch == 1
    head = storage.head()
    raw = storage.read_object(head["manifest"])
    assert raw["version"] == 2
    assert "boundaries" not in raw
    assert len(raw["active"]) == 2
    assert storage.read_object(head["evidence"]) == {}
    # The old full evidence map is not read or rewritten for new boundaries.
    assert head["evidence"] is not None
    expanded = store._read_manifest(store.path_for(chat_id) / "manifest.json")
    assert [item["id"] for item in expanded["boundaries"]] == [
        first.id,
        second.id,
    ]
    assert [item["epoch"] for item in expanded["boundaries"]] == [1, 1]

    recovered = await store.recover_evidence(
        chat_id,
        epoch=1,
        refs=["message:3"],
    )
    assert [message.id for message in recovered] == ["message:3"]
    assert (
        await store.recover_evidence(
            chat_id,
            epoch=2,
            refs=["message:3"],
        )
        == []
    )


@pytest.mark.asyncio
async def test_sharded_manifest_seals_segments_and_keeps_order(
    tmp_path: Path,
    monkeypatch,
) -> None:
    chat_id, store, storage = _store_v2(tmp_path)
    monkeypatch.setattr(ConversationArchiveStore, "_MAX_INDEX_ENTRIES", 2)
    boundaries = []
    for index in range(5):
        boundaries.append(await store.commit(chat_id, [_message(index)]))
    expanded = store._read_manifest(store.path_for(chat_id) / "manifest.json")
    assert [item["id"] for item in expanded["boundaries"]] == [
        boundary.id for boundary in boundaries
    ]
    raw = storage.read_object(storage.head()["manifest"])
    assert raw["count"] == 5
    assert len(raw["active"]) == 1
    assert raw["sealed"]["count"] == 2
    sealed_files = sorted(
        (store.path_for(chat_id) / "chunk-index-v1").glob("*.json"),
    )
    assert len(sealed_files) == 2


@pytest.mark.asyncio
async def test_old_full_manifest_is_converted_on_next_boundary(
    tmp_path: Path,
) -> None:
    chat_id, store, storage = _store_v2(tmp_path)
    first = await store.commit(chat_id, [_message(1)])
    raw = storage.read_object(storage.head()["manifest"])
    # Simulate a pre-sharding full manifest that still points at one boundary.
    legacy = {"boundaries": list(raw["active"])}
    storage.publish(manifest=legacy)
    second = await store.commit(chat_id, [_message(2)])
    expanded = store._read_manifest(store.path_for(chat_id) / "manifest.json")
    assert [item["id"] for item in expanded["boundaries"]] == [
        first.id,
        second.id,
    ]


def test_archiveable_turn_ids_requires_terminal_anchor_in_prefix() -> None:
    turn_states = {
        "t-1": {"status": "completed", "message": {"id": "m-1"}},
        "t-2": {"status": "admitted", "message": {"id": "m-2"}},
        "t-3": {"status": "stopped", "message": {"id": "m-3"}},
        "t-4": {"status": "completed", "message": {"id": "m-4"}},
    }
    assert turn_state_chunks.archiveable_turn_ids(
        turn_states,
        {"m-1", "m-2", "m-3"},
    ) == ["t-1", "t-3"]


def test_turn_state_chunk_roundtrip_and_tamper_detection(
    tmp_path: Path,
) -> None:
    chat_id = str(uuid.uuid4())
    boundary_id = str(uuid.uuid4())
    chat_dir = tmp_path / "dialog" / chat_id
    turns = {
        "turn-1": {"status": "completed", "message": {"id": "turn-1"}},
        "turn-2": {"status": "stopped", "message": {"id": "turn-2"}},
    }
    turn_state_chunks.write_turn_chunk(chat_dir, chat_id, boundary_id, turns)

    assert (
        turn_state_chunks.load_turn_state(chat_dir, "turn-1")
        == turns["turn-1"]
    )
    assert turn_state_chunks.load_archived_turn_states(chat_dir) == turns
    sidecar = chat_dir / f"{boundary_id}.turns.json"
    payload = json.loads(sidecar.read_bytes())
    payload["turns"]["turn-1"]["status"] = "failed"
    sidecar.write_bytes(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
            "utf-8",
        ),
    )
    with pytest.raises(ValueError):
        turn_state_chunks.load_turn_chunk(chat_dir, boundary_id)


def test_cron_history_chunks_append_migrate_and_rewrite(
    tmp_path: Path,
) -> None:
    session_path = tmp_path / "sessions" / "cron-session.json"
    session_path.parent.mkdir(parents=True)
    legacy = {
        "agent": {"memory": {"content": ["m1", "m2"]}},
        "task_runs": [{"run_id": "r1"}],
        "task_messages": [{"id": "tm1"}],
    }
    merged = {
        "agent": {"memory": {"content": ["m1", "m2", "m3"]}},
        "task_runs": [{"run_id": "r1"}, {"run_id": "r2"}],
        "task_messages": [{"id": "tm1"}, {"id": "tm2"}],
    }
    first = cron_history_chunks.persist_saved_cron_content(
        session_path,
        legacy,
        merged,
    )
    assert first["agent"]["memory"]["content"] == []
    assert first["task_runs"] == []
    assert first["task_messages"] == []
    assert cron_history_chunks.total_content_count(session_path, first) == 3
    hydrated = cron_history_chunks.hydrate_cron_state(session_path, first)
    assert hydrated["agent"]["memory"]["content"] == ["m1", "m2", "m3"]
    assert hydrated["task_runs"] == [{"run_id": "r1"}, {"run_id": "r2"}]
    assert hydrated["task_messages"] == [{"id": "tm1"}, {"id": "tm2"}]

    next_state = cron_history_chunks.hydrate_cron_state(session_path, first)
    next_state["agent"]["memory"]["content"] = ["m1", "m2", "m3", "m4"]
    next_state["task_runs"] = [
        {"run_id": "r1"},
        {"run_id": "r2"},
        {"run_id": "r3"},
    ]
    next_state["task_messages"] = [
        {"id": "tm1"},
        {"id": "tm2"},
        {"id": "tm3"},
    ]
    second = cron_history_chunks.persist_saved_cron_content(
        session_path,
        hydrated,
        next_state,
    )
    assert cron_history_chunks.total_content_count(session_path, second) == 4
    hydrated_second = cron_history_chunks.hydrate_cron_state(
        session_path,
        second,
    )
    assert hydrated_second["agent"]["memory"]["content"] == [
        "m1",
        "m2",
        "m3",
        "m4",
    ]
    assert len(hydrated_second["task_runs"]) == 3
    assert len(hydrated_second["task_messages"]) == 3

    hydrated_second["agent"]["memory"]["content"] = ["m1", "m3"]
    hydrated_second["task_runs"] = [{"run_id": "r2"}]
    hydrated_second["task_messages"] = []
    rewritten = cron_history_chunks.rewrite_cron_chunks(
        session_path,
        hydrated_second,
    )
    assert rewritten["agent"]["memory"]["content"] == []
    assert rewritten["task_runs"] == []
    assert rewritten["task_messages"] == []
    assert cron_history_chunks.total_content_count(session_path, rewritten) == 2
    rewritten_hydrated = cron_history_chunks.hydrate_cron_state(
        session_path,
        rewritten,
    )
    assert rewritten_hydrated["agent"]["memory"]["content"] == ["m1", "m3"]
    assert rewritten_hydrated["task_runs"] == [{"run_id": "r2"}]
    assert rewritten_hydrated["task_messages"] == []
