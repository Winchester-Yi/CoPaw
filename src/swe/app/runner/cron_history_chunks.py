# -*- coding: utf-8 -*-
"""Chunked storage for append-only Cron task session state.

Immutable chunk payload files (``<chunk_id>.json``) live on NAS under
``.session-chunks/<session_stem>/<generation>/``, while all generation heads,
chunk orderings, and aggregate counters live in MySQL
(``swe_cron_session_chunk_heads`` and ``swe_cron_session_chunks``).

Legacy NAS ``index.json`` files from earlier deployments are supported as a
read-only fallback; new writes never create or update ``index.json`` on NAS.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from functools import partial
from pathlib import Path
from typing import Any

from ...agents.memory.checkpoint_storage_v2 import (
    atomic_bytes,
    canonical_bytes,
    sync_directory,
)
from ...runtime_workers import run_runtime_state_work
from ..conversation_storage.chunk_metadata_store import (
    ChunkMetadataStore,
    get_chunk_metadata_store,
    resolve_chunk_scope,
)
from ..conversation_storage.errors import StorageUnavailable
from ..conversation_storage.identity import WorkspaceScope

MARKER_KEY = "chunked_history"
LEGACY_MARKER_VERSION = 1
DB_MARKER_VERSION = 3
OLD_DB_MARKER_VERSION = 2
LEGACY_INDEX_VERSION = 2
CHUNK_VERSION = 2


def _root(session_path: Path | str) -> Path:
    path = Path(session_path)
    return path.parent / ".session-chunks" / path.stem


def _generation_dir(session_path: Path | str, generation: str) -> Path:
    return _root(session_path) / generation


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def _list(value: Any) -> list:
    return list(value) if isinstance(value, list) else []


def marker(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    value = state.get(MARKER_KEY)
    if (
        not isinstance(value, dict)
        or value.get("version")
        not in (
            LEGACY_MARKER_VERSION,
            OLD_DB_MARKER_VERSION,
            DB_MARKER_VERSION,
        )
        or not isinstance(value.get("generation"), str)
    ):
        return None
    return value


def _is_valid_legacy_index(value: Any, generation: str) -> bool:
    if not isinstance(value, dict):
        return False
    if value.get("version") != LEGACY_INDEX_VERSION:
        return False
    if value.get("generation") != generation:
        return False
    if not isinstance(value.get("chunks"), list):
        return False
    return (
        type(value.get("count")) is int
        and type(value.get("task_runs_count")) is int
        and type(value.get("task_messages_count")) is int
    )


def _read_legacy_index(
    session_path: Path | str,
    generation: str,
) -> dict[str, Any] | None:
    path = _generation_dir(session_path, generation) / "index.json"
    if not path.is_file():
        return None
    value = _read_json(path)
    if not _is_valid_legacy_index(value, generation):
        raise ValueError("Cron history chunk index is invalid")
    return value


def _write_chunk(
    session_path: Path | str,
    generation: str,
    ordinal: int,
    content: list[Any],
    task_runs: list[Any],
    task_messages: list[Any],
) -> dict[str, Any]:
    chunk_id = str(uuid.uuid4())
    payload = canonical_bytes(
        {
            "version": CHUNK_VERSION,
            "generation": generation,
            "ordinal": ordinal,
            "content": content,
            "task_runs": task_runs,
            "task_messages": task_messages,
        },
    )
    directory = _generation_dir(session_path, generation)
    atomic_bytes(directory / f"{chunk_id}.json", payload)
    return {
        "id": chunk_id,
        "content_count": len(content),
        "task_runs_count": len(task_runs),
        "task_messages_count": len(task_messages),
    }


def _load_chunk(
    session_path: Path | str,
    generation: str,
    chunk_id: str,
) -> tuple[list[Any], list[Any], list[Any]]:
    path = _generation_dir(session_path, generation) / f"{chunk_id}.json"
    value = _read_json(path)
    if (
        not isinstance(value, dict)
        or value.get("generation") != generation
        or not isinstance(value.get("content"), list)
        or value.get("version") not in (1, CHUNK_VERSION)
    ):
        raise ValueError("Cron history chunk is invalid")
    return (
        value["content"],
        _list(value.get("task_runs")),
        _list(value.get("task_messages")),
    )


def _load_chunks_payload(
    session_path: Path | str,
    generation: str,
    chunks: list[dict[str, Any]],
    expected_counts: tuple[int, int, int],
) -> tuple[list[Any], list[Any], list[Any]]:
    content: list[Any] = []
    task_runs: list[Any] = []
    task_messages: list[Any] = []
    for chunk in chunks:
        chunk_id = chunk.get("id") if isinstance(chunk, dict) else None
        if not isinstance(chunk_id, str):
            raise ValueError("Cron history chunk index is invalid")
        chunk_content, chunk_runs, chunk_messages = _load_chunk(
            session_path,
            generation,
            chunk_id,
        )
        content.extend(chunk_content)
        task_runs.extend(chunk_runs)
        task_messages.extend(chunk_messages)
    if (len(content), len(task_runs), len(task_messages)) != expected_counts:
        raise ValueError("Cron history chunk count is invalid")
    return content, task_runs, task_messages


def _counts(index: dict[str, Any]) -> tuple[int, int, int]:
    return (
        int(index["count"]),
        int(index["task_runs_count"]),
        int(index["task_messages_count"]),
    )


def _delta(previous: list, current: list, label: str) -> list:
    if current[: len(previous)] != previous:
        raise ValueError(f"Cron history {label} is not append-only")
    return current[len(previous) :]


def _require_store(
    chunk_store: ChunkMetadataStore | None,
) -> ChunkMetadataStore:
    store = chunk_store or get_chunk_metadata_store()
    if store is None:
        raise RuntimeError(
            "Cron history chunk metadata requires a configured database store",
        )
    return store


def _scope_for_session(
    session_path: Path | str,
    scope: WorkspaceScope | None,
) -> tuple[bytes, bytes, bytes, bytes]:
    return resolve_chunk_scope(
        scope=scope,
        root_path=Path(session_path).parent.parent,
    )


def cron_commit_intent_path(session_path: Path | str) -> Path:
    path = Path(session_path)
    return path.with_name(f".{path.name}.cron-chunk-commit.json")


def _optional_json(path: Path):
    try:
        return _read_json(path)
    except FileNotFoundError:
        return None


def _clear_intent(path: Path) -> None:
    path.unlink(missing_ok=True)
    sync_directory(path.parent)


def _root_digest(root):
    return hashlib.sha256(canonical_bytes(root)).hexdigest()


def _published_root(state, head, commit_id):
    agent = dict(state.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    memory["content"] = []
    agent["memory"] = memory
    return {
        **state,
        "agent": agent,
        "task_runs": [],
        "task_messages": [],
        MARKER_KEY: {
            "version": DB_MARKER_VERSION,
            "storage": "db",
            "commit_id": commit_id,
            **head,
        },
    }


def _head_after(generation, base_count, base_totals, chunks):
    count, runs, messages = base_totals
    return {
        "generation": generation,
        "chunk_count": base_count + len(chunks),
        "count": count + sum(item["content_count"] for item in chunks),
        "task_runs_count": runs
        + sum(item["task_runs_count"] for item in chunks),
        "task_messages_count": messages
        + sum(item["task_messages_count"] for item in chunks),
    }


async def _publish_index(
    session_path,
    state,
    previous_head,
    head,
    last_chunk,
    scope_values,
    publish,
    *,
    journal,
):
    target = _published_root(state, head, uuid.uuid4().hex)

    async def prepare_and_publish():
        if journal:
            path = Path(session_path)
            before = await run_runtime_state_work(_optional_json, path)
            intent_path = cron_commit_intent_path(path)
            if intent_path.exists():
                raise StorageUnavailable(
                    "Cron history publication requires recovery",
                )
            await run_runtime_state_work(
                atomic_bytes,
                intent_path,
                canonical_bytes(
                    {
                        "before_digest": _root_digest(before or {}),
                        "before_marker": marker(before),
                        "before_head": previous_head,
                        "scope": [value.hex() for value in scope_values],
                        "head": head,
                        "last_chunk": last_chunk,
                        "root": target,
                    },
                ),
            )
        actual = await publish()
        if actual != head:
            raise StorageUnavailable(
                "Cron history committed a different index",
            )

    if publish is not None:
        from .session import _await_durable_worker

        await _await_durable_worker(prepare_and_publish())
    return target


def validate_cron_commit_target(intent_path: Path, state: dict) -> None:
    intent = _optional_json(intent_path)
    if intent is not None and marker(state) != marker(intent["root"]):
        raise StorageUnavailable(
            "Cron history publication must be reconciled before saving",
        )


async def recover_pending_cron_commit(session_path, *, scope=None):
    """Reconcile a durable SQL commit while holding the Session writer lock."""
    path = Path(session_path)
    intent_path = cron_commit_intent_path(path)
    intent = await run_runtime_state_work(_optional_json, intent_path)
    if intent is None:
        return
    root = await run_runtime_state_work(_optional_json, path) or {}
    target = intent["root"]
    if marker(root) == marker(target):
        # The root replace may have completed immediately before cancellation.
        await run_runtime_state_work(sync_directory, path.parent)
    else:
        if _root_digest(root) != intent["before_digest"]:
            raise StorageUnavailable(
                "Cron Session does not match pending publication",
            )
        store = _require_store(None)
        scope_values = _scope_for_session(path, scope)
        if [value.hex() for value in scope_values] != intent["scope"]:
            raise StorageUnavailable("Cron history publication scope changed")
        head = await store.get_cron_chunk_head(
            scope_values,
            path.stem,
            reconcile_pending=True,
        )
        if head == intent["head"]:
            if intent["last_chunk"] is not None:
                chunks = await store.list_cron_chunks(
                    scope_values,
                    path.stem,
                    head["generation"],
                )
                if (
                    len(chunks) != head["chunk_count"]
                    or chunks[-1]["id"] != intent["last_chunk"]
                ):
                    raise StorageUnavailable(
                        "Cron history publication has a different chunk",
                    )
            from .session import _durable_state_write

            target = {
                **target,
                "schema_version": root.get("schema_version", 2),
                "revision": root.get("revision", 0) + 1,
            }
            # The existing v3 ledger writer advances the revision itself.
            if root.get("schema_version") == 3:
                target["revision"] = root["revision"]
            await _durable_state_write(str(path), target, root)
        elif head != intent["before_head"]:
            raise StorageUnavailable(
                "Cron history publication outcome is unknown",
            )
    await run_runtime_state_work(_clear_intent, intent_path)


async def _committed_view(session_path, value, store, scope_values):
    if value is None or value["version"] == LEGACY_MARKER_VERSION:
        return None
    if value["version"] == DB_MARKER_VERSION:
        return value
    # A v2 root carries no count. While a transition is pending, use the
    # recorded prior head rather than exposing the new SQL state.
    intent = await run_runtime_state_work(
        _optional_json,
        cron_commit_intent_path(session_path),
    )
    if intent is not None and intent["before_marker"] == value:
        committed = intent["before_head"]
    else:
        committed = await store.get_cron_chunk_head(
            scope_values,
            Path(session_path).stem,
        )
    if committed is None or committed["generation"] != value["generation"]:
        raise StorageUnavailable(
            "Cron history does not match the Session generation",
        )
    return committed


async def total_content_count_async(
    session_path,
    state,
    *,
    chunk_store=None,
    scope=None,
):
    value = marker(state)
    if value is not None and value["version"] != LEGACY_MARKER_VERSION:
        store = _require_store(chunk_store)
        committed = await _committed_view(
            session_path,
            value,
            store,
            _scope_for_session(session_path, scope),
        )
        return int(committed["count"])
    if value is not None:
        legacy = await run_runtime_state_work(
            _read_legacy_index,
            session_path,
            value["generation"],
        )
        if legacy is not None:
            return int(legacy["count"])
    memory = state.get("agent", {}).get("memory", {})
    return len(_list(memory.get("content")))


async def hydrate_cron_state_async(
    session_path,
    state,
    *,
    chunk_store=None,
    scope=None,
):
    """Expand only the chunks visible from the supplied committed Session root."""
    value = marker(state)
    if value is None:
        return state
    generation = value["generation"]
    if value["version"] == LEGACY_MARKER_VERSION:
        committed = await run_runtime_state_work(
            _read_legacy_index,
            session_path,
            generation,
        )
        if committed is None:
            return state
        chunks = committed["chunks"]
    else:
        store = _require_store(chunk_store)
        scope_values = _scope_for_session(session_path, scope)
        committed = await _committed_view(
            session_path,
            value,
            store,
            scope_values,
        )
        all_chunks = await store.list_cron_chunks(
            scope_values,
            Path(session_path).stem,
            generation,
        )
        count = int(committed["chunk_count"])
        chunks = all_chunks[:count]
        if [chunk["ordinal"] for chunk in chunks] != list(range(count)):
            raise StorageUnavailable(
                "Committed Cron chunk sequence is incomplete",
            )

    content, task_runs, task_messages = await run_runtime_state_work(
        _load_chunks_payload,
        session_path,
        generation,
        chunks,
        _counts(committed),
    )
    agent = dict(state.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    memory["content"] = content
    agent["memory"] = memory
    return {
        **state,
        "agent": agent,
        "task_runs": task_runs,
        "task_messages": task_messages,
    }


def _arrays(state):
    memory = state.get("agent", {}).get("memory") or {}
    return (
        _list(memory.get("content")),
        _list(state.get("task_runs")),
        _list(state.get("task_messages")),
    )


async def _resolve_cron_persist_base(
    session_path,
    head,
    value,
    arrays,
    store,
    scope_values,
):
    if head is not None:
        committed = await _committed_view(
            session_path,
            value,
            store,
            scope_values,
        )
        if committed is None or (
            committed["generation"] != head["generation"]
            or int(committed["chunk_count"]) != head["chunk_count"]
            or _counts(committed) != _counts(head)
        ):
            raise StorageUnavailable(
                "Cron history has a pending or unmatched SQL head",
            )
        return head["generation"], head["chunk_count"], _counts(head), []
    if value is not None:
        if value["version"] != LEGACY_MARKER_VERSION:
            raise StorageUnavailable("Cron history SQL head is missing")
        generation = value["generation"]
        legacy = await run_runtime_state_work(
            _read_legacy_index,
            session_path,
            generation,
        )
        if legacy is None:
            raise StorageUnavailable("Cron history chunk index is missing")
        seed_chunks = legacy["chunks"]
        return generation, len(seed_chunks), _counts(legacy), seed_chunks
    if not any(arrays):
        return None
    return str(uuid.uuid4()), 0, (0, 0, 0), []


def _compute_cron_delta(previous_state, value, arrays, totals):
    if value is None:
        return arrays
    previous_arrays = _arrays(previous_state)
    if tuple(map(len, previous_arrays)) != totals:
        raise StorageUnavailable(
            "Cron history previous state is not hydrated",
        )
    return tuple(
        _delta(before, after, name)
        for before, after, name in zip(
            previous_arrays,
            arrays,
            ("content", "task_runs", "task_messages"),
        )
    )


async def persist_saved_cron_content_async(
    session_path,
    previous_state,
    merged_state,
    *,
    chunk_store=None,
    scope=None,
    journal=False,
):
    store = _require_store(chunk_store)
    stem = Path(session_path).stem
    scope_values = _scope_for_session(session_path, scope)
    head = await store.get_cron_chunk_head(scope_values, stem)
    value = marker(previous_state)
    arrays = _arrays(merged_state)

    resolved = await _resolve_cron_persist_base(
        session_path,
        head,
        value,
        arrays,
        store,
        scope_values,
    )
    if resolved is None:
        return merged_state
    generation, base_count, totals, seed_chunks = resolved
    arrays = _compute_cron_delta(previous_state, value, arrays, totals)

    chunks = []
    if any(arrays):
        chunks.append(
            await run_runtime_state_work(
                _write_chunk,
                session_path,
                generation,
                base_count,
                *arrays,
            ),
        )
    target_head = _head_after(generation, base_count, totals, chunks)
    chunk_id = None
    content_count = 0
    task_runs_count = 0
    task_messages_count = 0
    if chunks:
        chunk_data = chunks[0]
        chunk_id = chunk_data["id"]
        content_count = chunk_data["content_count"]
        task_runs_count = chunk_data["task_runs_count"]
        task_messages_count = chunk_data["task_messages_count"]
    publish = None
    if chunk_id is not None or head is None:
        publish = partial(
            store.append_cron_chunk,
            scope_values,
            stem,
            generation=generation,
            chunk_id=chunk_id,
            content_count=content_count,
            task_runs_count=task_runs_count,
            task_messages_count=task_messages_count,
            seed_chunks=seed_chunks,
            seed_totals=totals if head is None else (0, 0, 0),
        )
    last_chunk_id = chunk_id or (
        seed_chunks[-1]["id"] if seed_chunks else None
    )
    return await _publish_index(
        session_path,
        merged_state,
        head,
        target_head,
        last_chunk_id,
        scope_values,
        publish,
        journal=journal,
    )


async def rewrite_cron_chunks_async(
    session_path,
    state,
    *,
    chunk_store=None,
    scope=None,
    journal=False,
):
    if marker(state) is None:
        return state
    store = _require_store(chunk_store)
    stem = Path(session_path).stem
    scope_values = _scope_for_session(session_path, scope)
    before_head = await store.get_cron_chunk_head(scope_values, stem)
    generation = str(uuid.uuid4())
    arrays = _arrays(state)
    chunks = []
    if any(arrays):
        chunks.append(
            await run_runtime_state_work(
                _write_chunk,
                session_path,
                generation,
                0,
                *arrays,
            ),
        )
    target_head = _head_after(generation, 0, (0, 0, 0), chunks)
    publish = partial(
        store.replace_cron_generation,
        scope_values,
        stem,
        generation=generation,
        chunks=chunks,
    )
    return await _publish_index(
        session_path,
        state,
        before_head,
        target_head,
        chunks[-1]["id"] if chunks else None,
        scope_values,
        publish,
        journal=journal,
    )
