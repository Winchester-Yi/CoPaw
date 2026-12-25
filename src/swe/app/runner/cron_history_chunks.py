"""Chunked storage for append-only Cron task session state.

Cron sessions never load history into the agent (``skip_history=True``); they
only append the messages of each run.  Long-running tasks therefore kept an
unbounded ``agent.memory.content`` plus unbounded ``task_runs`` /
``task_messages`` arrays in the Session root JSON.  Each saved run is written
as one immutable chunk in a sibling hidden directory and the root JSON keeps
only a small pointer marker.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from ...agents.memory.checkpoint_storage_v2 import atomic_bytes, canonical_bytes

MARKER_KEY = "chunked_history"
MARKER_VERSION = 1
INDEX_VERSION = 2
CHUNK_VERSION = 2


def _root(session_path: Path | str) -> Path:
    path = Path(session_path)
    return path.parent / ".session-chunks" / path.stem


def _generation_dir(session_path: Path | str, generation: str) -> Path:
    return _root(session_path) / generation


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def marker(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    value = state.get(MARKER_KEY)
    if (
        not isinstance(value, dict)
        or value.get("version") != MARKER_VERSION
        or not isinstance(value.get("generation"), str)
    ):
        return None
    return value


def _list(value: Any) -> list:
    return list(value) if isinstance(value, list) else []


def _read_index(session_path: Path | str, generation: str) -> dict[str, Any]:
    path = _generation_dir(session_path, generation) / "index.json"
    value = _read_json(path)
    if (
        not isinstance(value, dict)
        or value.get("version") != INDEX_VERSION
        or value.get("generation") != generation
        or not isinstance(value.get("chunks"), list)
        or type(value.get("count")) is not int
        or type(value.get("task_runs_count")) is not int
        or type(value.get("task_messages_count")) is not int
    ):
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
    return {"id": chunk_id}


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


def _counts(index: dict[str, Any]) -> tuple[int, int, int]:
    return (
        int(index["count"]),
        int(index["task_runs_count"]),
        int(index["task_messages_count"]),
    )


def total_content_count(session_path: Path | str, state: dict) -> int:
    """Count persisted messages without expanding chunk files."""
    value = marker(state)
    if value is not None:
        index = _read_index(session_path, value["generation"])
        return int(index["count"])
    memory = state.get("agent", {}).get("memory", {})
    content = memory.get("content") if isinstance(memory, dict) else None
    return len(content) if isinstance(content, list) else 0


def hydrate_cron_state(session_path: Path | str, state: dict) -> dict:
    """Return a read-only view with all chunked Cron arrays restored."""
    value = marker(state)
    if value is None:
        return state
    index = _read_index(session_path, value["generation"])
    content: list[Any] = []
    task_runs: list[Any] = []
    task_messages: list[Any] = []
    for chunk in index["chunks"]:
        chunk_id = chunk.get("id") if isinstance(chunk, dict) else None
        if not isinstance(chunk_id, str):
            raise ValueError("Cron history chunk index is invalid")
        chunk_content, chunk_runs, chunk_messages = _load_chunk(
            session_path,
            value["generation"],
            chunk_id,
        )
        content.extend(chunk_content)
        task_runs.extend(chunk_runs)
        task_messages.extend(chunk_messages)
    if (len(content), len(task_runs), len(task_messages)) != _counts(index):
        raise ValueError("Cron history chunk count is invalid")
    result = dict(state)
    agent = dict(result.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    memory["content"] = content
    agent["memory"] = memory
    result["agent"] = agent
    result["task_runs"] = task_runs
    result["task_messages"] = task_messages
    return result


def _delta(previous: list, current: list, label: str) -> list:
    if current[: len(previous)] != previous:
        raise ValueError(f"Cron history {label} is not append-only")
    return current[len(previous) :]


def persist_saved_cron_content(
    session_path: Path | str,
    previous_state: dict,
    merged_state: dict,
) -> dict:
    """Append this run's new arrays as a chunk and clear the root fields.

    ``previous_state`` must be the hydrated state used to build the merged
    state (it still carries the marker).  Only the delta is written, so the
    write cost no longer grows with the full history.
    """
    merged_state = dict(merged_state)
    agent = dict(merged_state.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    content = _list(memory.get("content"))
    task_runs = _list(merged_state.get("task_runs"))
    task_messages = _list(merged_state.get("task_messages"))
    old_marker = marker(previous_state)
    if old_marker is None:
        if not (content or task_runs or task_messages):
            return merged_state
        generation = str(uuid.uuid4())
        chunk = _write_chunk(
            session_path,
            generation,
            0,
            content,
            task_runs,
            task_messages,
        )
        index = {
            "version": INDEX_VERSION,
            "generation": generation,
            "count": len(content),
            "task_runs_count": len(task_runs),
            "task_messages_count": len(task_messages),
            "chunks": [chunk],
        }
    else:
        generation = old_marker["generation"]
        index = _read_index(session_path, generation)
        old_content = _list(
            (previous_state.get("agent", {}).get("memory") or {}).get(
                "content",
            ),
        )
        old_runs = _list(previous_state.get("task_runs"))
        old_messages = _list(previous_state.get("task_messages"))
        if (
            len(old_content),
            len(old_runs),
            len(old_messages),
        ) != _counts(index):
            raise ValueError("Cron history previous state is not hydrated")
        content_delta = _delta(old_content, content, "content")
        runs_delta = _delta(old_runs, task_runs, "task_runs")
        messages_delta = _delta(old_messages, task_messages, "task_messages")
        if content_delta or runs_delta or messages_delta:
            chunk = _write_chunk(
                session_path,
                generation,
                len(index["chunks"]),
                content_delta,
                runs_delta,
                messages_delta,
            )
            index["chunks"].append(chunk)
            index["count"] += len(content_delta)
            index["task_runs_count"] += len(runs_delta)
            index["task_messages_count"] += len(messages_delta)
    index_path = _generation_dir(session_path, generation) / "index.json"
    atomic_bytes(index_path, canonical_bytes(index))
    memory["content"] = []
    agent["memory"] = memory
    merged_state["agent"] = agent
    merged_state["task_runs"] = []
    merged_state["task_messages"] = []
    merged_state[MARKER_KEY] = {
        "version": MARKER_VERSION,
        "generation": generation,
        "count": index["count"],
        "task_runs_count": index["task_runs_count"],
        "task_messages_count": index["task_messages_count"],
    }
    return merged_state


def rewrite_cron_chunks(session_path: Path | str, state: dict) -> dict:
    """After a rare state mutator, write a fresh generation and clear root."""
    value = marker(state)
    if value is None:
        return state
    result = dict(state)
    agent = dict(result.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    content = _list(memory.get("content"))
    task_runs = _list(result.get("task_runs"))
    task_messages = _list(result.get("task_messages"))
    generation = str(uuid.uuid4())
    chunks: list[dict[str, Any]] = []
    if content or task_runs or task_messages:
        chunks.append(
            _write_chunk(
                session_path,
                generation,
                0,
                content,
                task_runs,
                task_messages,
            ),
        )
    index = {
        "version": INDEX_VERSION,
        "generation": generation,
        "count": len(content),
        "task_runs_count": len(task_runs),
        "task_messages_count": len(task_messages),
        "chunks": chunks,
    }
    atomic_bytes(
        _generation_dir(session_path, generation) / "index.json",
        canonical_bytes(index),
    )
    memory["content"] = []
    agent["memory"] = memory
    result["agent"] = agent
    result["task_runs"] = []
    result["task_messages"] = []
    result[MARKER_KEY] = {
        "version": MARKER_VERSION,
        "generation": generation,
        "count": len(content),
        "task_runs_count": len(task_runs),
        "task_messages_count": len(task_messages),
    }
    return result
