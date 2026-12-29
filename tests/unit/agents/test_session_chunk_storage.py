# -*- coding: utf-8 -*-
"""MySQL-backed chunk metadata for archive boundaries, archived turns, and Cron history."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from agentscope.message import Msg

from swe.agents.memory import turn_state_chunks
from swe.agents.memory.chat_checkpoint import CheckpointRecord
from swe.agents.memory.checkpoint_storage_v2 import CheckpointStorageV2
from swe.agents.memory.conversation_archive import ConversationArchiveStore
from swe.app.conversation_storage.chunk_metadata_store import (
    ChunkMetadataStore,
    configure_chunk_metadata_store,
    reset_chunk_metadata_store,
    resolve_chunk_scope,
)
from swe.app.runner import cron_history_chunks
from swe.app.runner.session import SafeJSONSession


def _translate_mysql_to_sqlite(sql: str) -> str:
    text = re.sub(r"\s+FOR UPDATE\b", "", sql, flags=re.IGNORECASE)
    text = re.sub(
        r"id\s+BIGINT\s+UNSIGNED\s+NOT\s+NULL\s+AUTO_INCREMENT",
        "id INTEGER PRIMARY KEY AUTOINCREMENT",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r",\s*PRIMARY\s+KEY\s*\(\s*id\s*\)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"BIGINT\s+UNSIGNED", "INTEGER", text, flags=re.IGNORECASE)
    text = re.sub(r"INT\s+UNSIGNED", "INTEGER", text, flags=re.IGNORECASE)
    text = re.sub(r"TINYINT\(1\)", "INTEGER", text, flags=re.IGNORECASE)
    text = re.sub(r"VARBINARY\(\d+\)", "BLOB", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?:VAR)?CHAR\(\d+\)(?:\s+CHARACTER SET\s+\w+(?:\s+COLLATE\s+\w+)?)?",
        "TEXT",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"DATETIME\(\d+\)", "TEXT", text, flags=re.IGNORECASE)
    text = re.sub(r"ENGINE=InnoDB[^;]*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"COMMENT\s+'[^']*'", "", text, flags=re.IGNORECASE)
    text = re.sub(r",\s*KEY\s+\w+\s*\([^)]+\)", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"UNIQUE\s+KEY\s+\w+\s*\(",
        "UNIQUE (",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\bVALUES\((\w+)\)", r"excluded.\1", text)
    if "ON DUPLICATE KEY UPDATE" in text:
        if "swe_conversation_archived_turns" in text:
            conflict = "(service_unit_key,tenant_key,source_key,agent_key,chat_id,turn_id)"
        else:
            conflict = "(service_unit_key,tenant_key,source_key,agent_key,session_stem)"
        text = text.replace(
            "ON DUPLICATE KEY UPDATE",
            f"ON CONFLICT {conflict} DO UPDATE SET",
        )
    return text.replace("%s", "?")


class _FakeAsyncMySQL:
    """SQLite-backed async DB stub executing real ChunkMetadataStore SQL."""

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self.is_connected = True

    def _convert_params(self, params: tuple[Any, ...]) -> tuple[Any, ...]:
        converted = []
        for item in params:
            if hasattr(item, "isoformat"):
                converted.append(item.isoformat())
            else:
                converted.append(item)
        return tuple(converted)

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        cur = self._conn.execute(
            _translate_mysql_to_sqlite(sql),
            self._convert_params(params),
        )
        return cur.rowcount

    async def fetch_one(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> dict[str, Any] | None:
        cur = self._conn.execute(
            _translate_mysql_to_sqlite(sql),
            self._convert_params(params),
        )
        row = cur.fetchone()
        return dict(row) if row is not None else None

    async def fetch_all(
        self,
        sql: str,
        params: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            _translate_mysql_to_sqlite(sql),
            self._convert_params(params),
        )
        return [dict(row) for row in cur.fetchall()]

    @asynccontextmanager
    async def transaction(self):
        try:
            yield self
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise


@pytest.fixture
async def db_chunk_store():
    db = _FakeAsyncMySQL()
    store = configure_chunk_metadata_store(db)
    assert store is not None
    try:
        await store.ensure_schema()
        yield store
    finally:
        reset_chunk_metadata_store()


def _message(index: int) -> Msg:
    message = Msg(
        name="user",
        role="user",
        content=f"message-{index}",
        timestamp=f"2026-08-01 12:00:{index:02d}.000",
    )
    message.id = f"message:{index}"
    return message


def _store_v2(tmp_path: Path, chunk_store: ChunkMetadataStore):
    chat_id = str(uuid.uuid4())
    store = ConversationArchiveStore(
        tmp_path / "dialog",
        chunk_metadata_store=chunk_store,
    )
    storage = CheckpointStorageV2(store.path_for(chat_id))
    storage.initialize(
        CheckpointRecord.new(chat_id=chat_id, epoch=1),
        {"boundaries": []},
        {},
        {},
    )
    return chat_id, store, storage


@pytest.mark.asyncio
async def test_archive_boundaries_stored_in_db_not_nas(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
) -> None:
    chat_id, store, storage = _store_v2(tmp_path, db_chunk_store)
    first = await store.commit(chat_id, [_message(1), _message(2)])
    second = await store.commit(chat_id, [_message(3)])

    assert first.epoch == 1
    assert second.epoch == 1
    # No NAS manifest sharding or growth in v2 root or manifest.json.
    assert not (store.path_for(chat_id) / "chunk-index-v1").exists()
    assert not (store.path_for(chat_id) / "manifest.json").exists()
    assert storage.read_object(storage.head()["manifest"]) == {
        "boundaries": [],
    }
    assert storage.read_object(storage.head()["evidence"]) == {}

    # Boundaries live in DB and serve read_page & recover_evidence.
    db_boundaries = await db_chunk_store.list_archive_boundaries(
        store._chunk_scope(),
        chat_id,
    )
    assert [item["id"] for item in db_boundaries] == [first.id, second.id]
    assert [item["epoch"] for item in db_boundaries] == [1, 1]

    page = await store.read_page(chat_id, limit=10)
    assert [m.id for m in page.messages] == [
        "message:1",
        "message:2",
        "message:3",
    ]
    recovered = await store.recover_evidence(
        chat_id,
        epoch=1,
        refs=["message:3"],
    )
    assert [message.id for message in recovered] == ["message:3"]
    assert (
        await store.recover_evidence(chat_id, epoch=2, refs=["message:3"])
        == []
    )

    await store.delete_chat(chat_id)
    assert (
        await db_chunk_store.list_archive_boundaries(
            store._chunk_scope(),
            chat_id,
        )
        == []
    )


@pytest.mark.asyncio
async def test_mysql_archive_ignores_legacy_nas_manifest_even_when_empty(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
) -> None:
    chat_id = str(uuid.uuid4())
    # Simulate an older Chat created before DB metadata existed (no DB rows).
    reset_chunk_metadata_store()
    legacy_store = ConversationArchiveStore(tmp_path / "dialog")
    first = await legacy_store.commit(chat_id, [_message(1), _message(2)])
    assert (legacy_store.path_for(chat_id) / "manifest.json").is_file()

    # SQL mode exposes only boundaries registered in MySQL.
    configure_chunk_metadata_store(db_chunk_store.db)
    db_store = ConversationArchiveStore(
        tmp_path / "dialog",
        chunk_metadata_store=db_chunk_store,
    )
    page = await db_store.read_page(chat_id, limit=10)
    assert page.messages == []
    assert page.boundaries == []
    assert not page.has_more
    assert (
        await db_store.recover_evidence(
            chat_id,
            epoch=1,
            refs=["message:1"],
        )
        == []
    )

    newest = await db_store.commit(chat_id, [_message(3)])
    page = await db_store.read_page(chat_id, limit=10)
    assert [m.id for m in page.messages] == ["message:3"]
    assert [b.id for b in page.boundaries] == [newest.id]
    assert (legacy_store.path_for(chat_id) / f"{first.id}.jsonl").is_file()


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


@pytest.mark.asyncio
async def test_archived_turns_index_and_summaries_live_in_db_not_nas(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
) -> None:
    chat_id = str(uuid.uuid4())
    boundary_id = str(uuid.uuid4())
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True)
    chat_dir = tmp_path / "dialog" / chat_id
    turns = {
        "turn-1": {
            "status": "completed",
            "created_at": "2026-08-01T12:00:01Z",
            "message": {"id": "turn-1", "content": "hello world"},
        },
        "turn-2": {
            "status": "stopped",
            "created_at": "2026-08-01T12:00:02Z",
            "message": {"id": "turn-2", "content": "second question"},
        },
    }
    turn_state_chunks.write_turn_chunk(chat_dir, chat_id, boundary_id, turns)
    # No NAS turn-index files are written anymore.
    assert not (chat_dir / "async-compaction-v1" / "turn-index").exists()

    scope = resolve_chunk_scope(root_path=tmp_path)
    await db_chunk_store.upsert_archived_turns(
        scope,
        chat_id,
        boundary_id,
        turns,
    )

    session = SafeJSONSession(save_dir=str(sessions_dir))
    session_file = sessions_dir / "s1.json"
    session_file.write_text(
        json.dumps({"schema_version": 2, "turn_states": {}}),
        encoding="utf-8",
    )

    # Point lookup resolves boundary via DB and reads payload from NAS sidecar.
    loaded = await session.get_turn_state(
        "s1",
        "",
        {"schema_version": 2, "turn_states": {}},
        "turn-1",
        chat_id=chat_id,
    )
    assert loaded == turns["turn-1"]

    # Turn summaries come directly from MySQL without scanning NAS sidecars.
    summaries = await session.get_turn_summaries("s1", "", chat_id)
    assert [item["question_id"] for item in summaries] == ["turn-1", "turn-2"]
    assert summaries[0]["question_preview"] == "hello world"
    assert summaries[1]["status"] == "stopped"

    # Sidecar tamper detection still holds on payload reads.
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


@pytest.mark.asyncio
async def test_cron_history_chunks_metadata_in_db_and_legacy_fallback(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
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
    first = await cron_history_chunks.persist_saved_cron_content_async(
        session_path,
        legacy,
        merged,
        chunk_store=db_chunk_store,
    )
    assert first["agent"]["memory"]["content"] == []
    assert first["task_runs"] == []
    assert first["task_messages"] == []
    assert first["chunked_history"]["storage"] == "db"
    gen = first["chunked_history"]["generation"]
    # No NAS index.json written!
    assert not (
        tmp_path
        / "sessions"
        / ".session-chunks"
        / "cron-session"
        / gen
        / "index.json"
    ).exists()

    assert (
        await cron_history_chunks.total_content_count_async(
            session_path,
            first,
            chunk_store=db_chunk_store,
        )
        == 3
    )
    hydrated = await cron_history_chunks.hydrate_cron_state_async(
        session_path,
        first,
        chunk_store=db_chunk_store,
    )
    assert hydrated["agent"]["memory"]["content"] == ["m1", "m2", "m3"]
    assert hydrated["task_runs"] == [{"run_id": "r1"}, {"run_id": "r2"}]
    assert hydrated["task_messages"] == [{"id": "tm1"}, {"id": "tm2"}]

    next_state = await cron_history_chunks.hydrate_cron_state_async(
        session_path,
        first,
        chunk_store=db_chunk_store,
    )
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
    second = await cron_history_chunks.persist_saved_cron_content_async(
        session_path,
        hydrated,
        next_state,
        chunk_store=db_chunk_store,
    )
    assert (
        await cron_history_chunks.total_content_count_async(
            session_path,
            second,
            chunk_store=db_chunk_store,
        )
        == 4
    )
    hydrated_second = await cron_history_chunks.hydrate_cron_state_async(
        session_path,
        second,
        chunk_store=db_chunk_store,
    )
    assert hydrated_second["agent"]["memory"]["content"] == [
        "m1",
        "m2",
        "m3",
        "m4",
    ]

    # Rewrite switches active generation atomically in DB.
    hydrated_second["agent"]["memory"]["content"] = ["m1", "m3"]
    hydrated_second["task_runs"] = [{"run_id": "r2"}]
    hydrated_second["task_messages"] = []
    rewritten = await cron_history_chunks.rewrite_cron_chunks_async(
        session_path,
        hydrated_second,
        chunk_store=db_chunk_store,
    )
    assert rewritten["chunked_history"]["generation"] != gen
    assert (
        await cron_history_chunks.total_content_count_async(
            session_path,
            rewritten,
            chunk_store=db_chunk_store,
        )
        == 2
    )
    rewritten_hydrated = await cron_history_chunks.hydrate_cron_state_async(
        session_path,
        rewritten,
        chunk_store=db_chunk_store,
    )
    assert rewritten_hydrated["agent"]["memory"]["content"] == ["m1", "m3"]
    assert rewritten_hydrated["task_runs"] == [{"run_id": "r2"}]
    assert rewritten_hydrated["task_messages"] == []


@pytest.mark.asyncio
async def test_mysql_archive_does_not_read_nas_when_store_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swe.app.conversation_storage.errors import StorageUnavailable

    reset_chunk_metadata_store()
    chat_id = str(uuid.uuid4())
    store = ConversationArchiveStore(tmp_path / "dialog")
    await store.commit(chat_id, [_message(1)])
    monkeypatch.setenv("SWE_CONVERSATION_STORAGE_AUTHORITY", "mysql-metadata")

    with pytest.raises(StorageUnavailable):
        await store.read_page(chat_id)


@pytest.mark.asyncio
async def test_mysql_turn_reads_skip_legacy_turn_indexes_on_sql_miss(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swe.agents.memory import turn_state_chunks
    from swe.app.runner.session import SafeJSONSession

    def unexpected_legacy_read(*_args):
        raise AssertionError("MySQL mode must not read the legacy turn index")

    monkeypatch.setattr(
        turn_state_chunks,
        "load_archived_turn_state_legacy",
        unexpected_legacy_read,
    )
    monkeypatch.setattr(
        turn_state_chunks,
        "load_archived_turn_states_legacy",
        unexpected_legacy_read,
    )
    session = SafeJSONSession(save_dir=str(tmp_path / "sessions"))
    chat_id = str(uuid.uuid4())
    assert (
        await session.get_turn_state(
            "s1",
            "",
            {"schema_version": 2},
            "turn-1",
            chat_id=chat_id,
        )
        is None
    )
    assert await session.get_turn_summaries("s1", "", chat_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("acknowledged", [False, True])
async def test_cron_session_open_reconciles_interrupted_sql_publication(
    tmp_path,
    db_chunk_store,
    monkeypatch,
    acknowledged,
):
    from swe.app.runner.session import SafeJSONSession

    session = SafeJSONSession(save_dir=str(tmp_path / "sessions"))
    path = Path(session._get_save_path("cron-test", ""))
    old = {
        "agent": {"memory": {"content": ["m1"]}},
        "task_runs": [{"run_id": "r1"}],
    }
    async with session.execution("cron-test") as execution:
        old = await cron_history_chunks.persist_saved_cron_content_async(
            path,
            execution.state,
            old,
            journal=True,
        )
        await execution.commit_state(old)
        await cron_history_chunks.recover_pending_cron_commit(path)

    append = db_chunk_store.append_cron_chunk

    async def interrupted(*args, **kwargs):
        if acknowledged:
            await append(*args, **kwargs)
        raise OSError("simulated lost SQL acknowledgment")

    monkeypatch.setattr(db_chunk_store, "append_cron_chunk", interrupted)
    merged = {
        "agent": {"memory": {"content": ["m1", "m2"]}},
        "task_runs": [{"run_id": "r1"}, {"run_id": "r2"}],
    }
    async with session.execution("cron-test") as execution:
        hydrated = await cron_history_chunks.hydrate_cron_state_async(
            path,
            execution.state,
        )
        with pytest.raises(OSError, match="lost SQL acknowledgment"):
            await cron_history_chunks.persist_saved_cron_content_async(
                path,
                hydrated,
                merged,
                journal=True,
            )
        still_visible = await session.get_persisted_session_state_dict(
            "cron-test",
        )
        assert still_visible["task_runs"] == [{"run_id": "r1"}]

    async with session.execution("cron-test") as execution:
        state = await cron_history_chunks.hydrate_cron_state_async(
            path,
            execution.state,
        )
        expected = merged["task_runs"] if acknowledged else [{"run_id": "r1"}]
        assert state["task_runs"] == expected
    assert not cron_history_chunks.cron_commit_intent_path(path).exists()


@pytest.mark.asyncio
async def test_bound_memory_history_and_delete_share_the_workspace_sql_scope(
    tmp_path,
    db_chunk_store,
):
    from types import SimpleNamespace

    from swe.app.conversation_storage.identity import WorkspaceScope
    from swe.app.runner.api import _archive_store

    scope = WorkspaceScope("tenant", "source", "agent", service_unit_id="unit")
    store = ConversationArchiveStore(tmp_path / "dialog", scope=scope)
    workspace = SimpleNamespace(
        workspace_dir=tmp_path,
        chat_manager=SimpleNamespace(archive_store=store),
    )
    chat_id = str(uuid.uuid4())
    message = _message(1)
    memory = SimpleNamespace(content=[(message, [])])
    await store.prepare_memory(memory, chat_id)
    boundary = await memory.archive_compacted_messages([message])
    assert memory.content == []

    reader = _archive_store(workspace)
    assert reader is store
    assert [
        item.id for item in (await reader.read_page(chat_id)).messages
    ] == [message.id]
    rows = await db_chunk_store.list_archive_boundaries(
        scope.sql_values,
        chat_id,
    )
    assert [row["id"] for row in rows] == [boundary.id]
    await store.delete_chat(chat_id)
    assert (
        await db_chunk_store.list_archive_boundaries(scope.sql_values, chat_id)
        == []
    )


@pytest.mark.asyncio
async def test_sync_compaction_archives_turn_states_into_mysql_index(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
) -> None:
    from types import SimpleNamespace

    from swe.agents.hooks.memory_compaction import MemoryCompactionHook
    from swe.app.conversation_storage.identity import WorkspaceScope

    scope = WorkspaceScope(
        "tenant-a",
        "src-a",
        "agent-a",
        service_unit_id="su-1",
    )
    store = ConversationArchiveStore(
        tmp_path / "dialog",
        chunk_metadata_store=db_chunk_store,
        scope=scope,
    )
    chat_id = str(uuid.uuid4())
    msg = _message(1)
    boundary = await store.commit(chat_id, [msg])

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True)
    session = SafeJSONSession(save_dir=str(sessions_dir))
    session.archive_scope = scope
    session_file = sessions_dir / "sync-s1.json"
    session_file.write_text(
        json.dumps({"schema_version": 2, "turn_states": {}}),
        encoding="utf-8",
    )

    dirty = []
    execution = SimpleNamespace(
        schema_version=2,
        state={
            "turn_states": {
                "turn-sync-1": {
                    "status": "completed",
                    "created_at": "2026-08-01T12:00:01Z",
                    "message": {"id": msg.id, "content": "sync turn question"},
                },
            },
        },
        mark_state_dirty=lambda: dirty.append(True),
    )
    agent = SimpleNamespace(
        _compaction_session_execution=execution,
        memory=SimpleNamespace(
            chat_checkpoint_store=store,
            _chat_checkpoint_chat_id=chat_id,
        ),
    )

    await MemoryCompactionHook._archive_turn_states(agent, boundary, [msg])

    assert dirty == [True]
    assert execution.state["turn_states"] == {}
    loaded = await session.get_turn_state(
        "sync-s1",
        "",
        {"schema_version": 2, "turn_states": {}},
        "turn-sync-1",
        chat_id=chat_id,
    )
    assert loaded is not None
    assert loaded["message"]["content"] == "sync turn question"
    summaries = await session.get_turn_summaries("sync-s1", "", chat_id)
    assert [item["question_id"] for item in summaries] == ["turn-sync-1"]


@pytest.mark.asyncio
async def test_cron_session_propagates_archive_scope_across_read_write_and_recovery(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swe.app.conversation_storage.identity import WorkspaceScope

    scope = WorkspaceScope(
        "tenant-c",
        "src-c",
        "agent-c",
        service_unit_id="su-c",
    )
    session = SafeJSONSession(save_dir=str(tmp_path / "sessions"))
    session.archive_scope = scope
    path = Path(session._get_save_path("cron-scoped", ""))

    # Initial chunk write under explicit archive_scope.
    first = {
        "agent": {"memory": {"content": ["m1"]}},
        "task_runs": [{"run_id": "r1"}],
        "task_messages": [{"id": "tm1"}],
    }
    async with session.execution("cron-scoped") as execution:
        persisted = await cron_history_chunks.persist_saved_cron_content_async(
            path,
            execution.state,
            first,
            scope=scope,
            journal=True,
        )
        await execution.commit_state(persisted)
        await cron_history_chunks.recover_pending_cron_commit(
            path,
            scope=scope,
        )

    # DB head must be stored under the explicit WorkspaceScope, not fallback scope.
    assert (
        await db_chunk_store.get_cron_chunk_head(scope.sql_values, path.stem)
        is not None
    )
    fallback_scope = resolve_chunk_scope(root_path=tmp_path)
    assert (
        await db_chunk_store.get_cron_chunk_head(fallback_scope, path.stem)
        is None
    )

    # SafeJSONSession reads & mutate_session_state propagate archive_scope cleanly.
    read_back = await session.get_session_state_dict("cron-scoped")
    assert read_back["task_runs"] == [{"run_id": "r1"}]
    persisted_read = await session.get_persisted_session_state_dict(
        "cron-scoped",
    )
    assert persisted_read["task_runs"] == [{"run_id": "r1"}]

    mutated = await session.mutate_session_state(
        "cron-scoped",
        lambda st: {**st, "task_runs": [{"run_id": "r1-updated"}]},
    )
    assert mutated["chunked_history"]["storage"] == "db"
    assert (await session.get_session_state_dict("cron-scoped"))[
        "task_runs"
    ] == [
        {"run_id": "r1-updated"},
    ]

    # Interrupted SQL publication reconciles cleanly when session reopens.
    append = db_chunk_store.append_cron_chunk

    async def interrupted(*args, **kwargs):
        await append(*args, **kwargs)
        raise OSError("lost ack")

    monkeypatch.setattr(db_chunk_store, "append_cron_chunk", interrupted)
    async with session.execution("cron-scoped") as execution:
        hydrated = await cron_history_chunks.hydrate_cron_state_async(
            path,
            execution.state,
            scope=scope,
        )
        merged = {
            **hydrated,
            "task_runs": [*hydrated["task_runs"], {"run_id": "r2"}],
        }
        with pytest.raises(OSError, match="lost ack"):
            await cron_history_chunks.persist_saved_cron_content_async(
                path,
                hydrated,
                merged,
                scope=scope,
                journal=True,
            )

    async with session.execution("cron-scoped") as execution:
        recovered = await cron_history_chunks.hydrate_cron_state_async(
            path,
            execution.state,
            scope=scope,
        )
        assert recovered["task_runs"] == [
            {"run_id": "r1-updated"},
            {"run_id": "r2"},
        ]


@pytest.mark.asyncio
async def test_compaction_install_intent_records_and_recovers_workspace_scope(
    tmp_path: Path,
    db_chunk_store: ChunkMetadataStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from swe.agents.memory import compaction_install
    from swe.agents.memory.chat_checkpoint import CheckpointEvent
    from swe.app.conversation_storage.identity import WorkspaceScope

    scope = WorkspaceScope(
        "tenant-i",
        "src-i",
        "agent-i",
        service_unit_id="su-i",
    )
    chat_id = str(uuid.uuid4())
    store = ConversationArchiveStore(
        tmp_path / "dialog",
        chunk_metadata_store=db_chunk_store,
        scope=scope,
    )
    storage = CheckpointStorageV2(store.path_for(chat_id))
    record = CheckpointRecord.new(chat_id=chat_id, epoch=1)
    storage.initialize(record, {"boundaries": []}, {}, {})
    msgs = [
        _message(1).to_dict(),
        _message(2).to_dict(),
        _message(3).to_dict(),
    ]
    for idx, item in enumerate(msgs, start=1):
        storage.append(
            CheckpointEvent.new(
                sequence=idx,
                epoch=1,
                type="message_added",
                facts={"message_id": item["id"], "role": "user"},
                source_refs=(f"message:{item['id']}",),
            ),
        )
    session_path = tmp_path / "sessions" / "scoped.json"
    session_path.parent.mkdir(parents=True)
    session_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "revision": 2,
                "agent": {
                    "memory": {
                        "content": [[m, []] for m in msgs],
                        "_compressed_summary": "prior",
                    },
                },
                "turn_states": {
                    "t-1": {"status": "completed", "message": msgs[0]},
                },
            },
        ),
        encoding="utf-8",
    )
    prefix, _ = compaction_install.capture_prefix(
        store,
        chat_id,
        msgs[:2],
        "prior",
    )
    candidate = replace(
        record,
        revision=1,
        source_revision=0,
        applied_event_sequence=2,
    )

    class Interrupted(BaseException):
        pass

    async def fail_commit(*_args, **_kwargs):
        raise Interrupted()

    monkeypatch.setattr(
        db_chunk_store,
        "commit_boundary_and_turns",
        fail_commit,
    )
    with pytest.raises(Interrupted):
        await compaction_install.install_prefix_async(
            session_path,
            store,
            chat_id,
            prefix,
            msgs[:2],
            candidate,
            "prior",
            "prior + checkpoint",
            2,
        )
    monkeypatch.undo()

    # Even without explicit scope passed to recover_session_async, it uses the
    # scope recorded in install-intent.json to commit DB metadata accurately.
    assert await compaction_install.recover_session_async(session_path) is True
    boundaries = await db_chunk_store.list_archive_boundaries(
        scope.sql_values,
        chat_id,
    )
    assert len(boundaries) == 1
    assert (
        await db_chunk_store.get_archived_turn_boundary(
            scope.sql_values,
            chat_id,
            "t-1",
        )
        == boundaries[0]["id"]
    )
