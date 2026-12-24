# -*- coding: utf-8 -*-
"""Chunked storage for append-only Cron task session message content.

Cron sessions never load history into the agent (``skip_history=True``); they
only append the messages of each run.  Long-running tasks therefore kept an
unbounded ``agent.memory.content`` in the Session root JSON.  Each saved run is
written as one immutable chunk in a sibling hidden directory and the root JSON
keeps only a small pointer marker.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from ...agents.memory.checkpoint_storage_v2 import (
    atomic_bytes,
    canonical_bytes,
)

MARKER_KEY = "chunked_history"
MARKER_VERSION = 1
INDEX_VERSION = 1
CHUNK_VERSION = 1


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


def _read_index(session_path: Path | str, generation: str) -> dict[str, Any]:
    path = _generation_dir(session_path, generation) / "index.json"
    value = _read_json(path)
    if (
        not isinstance(value, dict)
        or value.get("version") != INDEX_VERSION
        or value.get("generation") != generation
        or not isinstance(value.get("chunks"), list)
        or not isinstance(value.get("count"), int)
    ):
        raise ValueError("Cron history chunk index is invalid")
    return value


def _write_chunk(
    session_path: Path | str,
    generation: str,
    ordinal: int,
    content: list[Any],
) -> dict[str, Any]:
    chunk_id = str(uuid.uuid4())
    payload = canonical_bytes(
        {
            "version": CHUNK_VERSION,
            "generation": generation,
            "ordinal": ordinal,
            "content": content,
        },
    )
    directory = _generation_dir(session_path, generation)
    atomic_bytes(directory / f"{chunk_id}.json", payload)
    return {"id": chunk_id, "count": len(content)}


def _load_chunk(
    session_path: Path | str,
    generation: str,
    chunk_id: str,
) -> list[Any]:
    path = _generation_dir(session_path, generation) / f"{chunk_id}.json"
    value = _read_json(path)
    if (
        not isinstance(value, dict)
        or value.get("version") != CHUNK_VERSION
        or value.get("generation") != generation
        or not isinstance(value.get("content"), list)
    ):
        raise ValueError("Cron history chunk is invalid")
    return value["content"]


def total_content_count(session_path: Path | str, state: dict) -> int:
    """Count persisted messages without expanding chunk files."""
    value = marker(state)
    if value is not None:
        index = _read_index(session_path, value["generation"])
        return int(index["count"])
    memory = state.get("agent", {}).get("memory", {})
    content = memory.get("content") if isinstance(memory, dict) else None
    return len(content) if isinstance(content, list) else 0


def persist_saved_cron_content(
    session_path: Path | str,
    previous_state: dict,
    merged_state: dict,
) -> dict:
    """Move the merged content into chunk files and clear the root field."""
    merged_state = dict(merged_state)
    agent = dict(merged_state.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    content = memory.get("content")
    if not isinstance(content, list):
        content = []
    old_marker = marker(previous_state)
    if old_marker is None:
        if not content:
            return merged_state
        generation = str(uuid.uuid4())
        chunk = _write_chunk(session_path, generation, 0, content)
        index = {
            "version": INDEX_VERSION,
            "generation": generation,
            "count": len(content),
            "chunks": [chunk],
        }
    else:
        generation = old_marker["generation"]
        index = _read_index(session_path, generation)
        if content:
            chunk = _write_chunk(
                session_path,
                generation,
                len(index["chunks"]),
                content,
            )
            index["chunks"].append(chunk)
            index["count"] += len(content)
    index_path = _generation_dir(session_path, generation) / "index.json"
    atomic_bytes(index_path, canonical_bytes(index))
    memory["content"] = []
    agent["memory"] = memory
    merged_state["agent"] = agent
    merged_state[MARKER_KEY] = {
        "version": MARKER_VERSION,
        "generation": generation,
        "count": index["count"],
    }
    return merged_state


def hydrate_cron_state(session_path: Path | str, state: dict) -> dict:
    """Return a read-only view with full ``agent.memory.content`` restored."""
    value = marker(state)
    if value is None:
        return state
    index = _read_index(session_path, value["generation"])
    content: list[Any] = []
    for chunk in index["chunks"]:
        chunk_id = chunk.get("id") if isinstance(chunk, dict) else None
        if not isinstance(chunk_id, str):
            raise ValueError("Cron history chunk index is invalid")
        content.extend(
            _load_chunk(session_path, value["generation"], chunk_id)
        )
    if len(content) != index["count"]:
        raise ValueError("Cron history chunk count is invalid")
    result = dict(state)
    agent = dict(result.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    memory["content"] = content
    agent["memory"] = memory
    result["agent"] = agent
    return result


def rewrite_cron_chunks(session_path: Path | str, state: dict) -> dict:
    """After a rare state mutator, write a fresh generation and clear root."""
    value = marker(state)
    if value is None:
        return state
    result = dict(state)
    agent = dict(result.get("agent") or {})
    memory = dict(agent.get("memory") or {})
    content = memory.get("content")
    if not isinstance(content, list):
        content = []
    generation = str(uuid.uuid4())
    chunks: list[dict[str, Any]] = []
    if content:
        chunks.append(_write_chunk(session_path, generation, 0, content))
    index = {
        "version": INDEX_VERSION,
        "generation": generation,
        "count": len(content),
        "chunks": chunks,
    }
    atomic_bytes(
        _generation_dir(session_path, generation) / "index.json",
        canonical_bytes(index),
    )
    memory["content"] = []
    agent["memory"] = memory
    result["agent"] = agent
    result[MARKER_KEY] = {
        "version": MARKER_VERSION,
        "generation": generation,
        "count": len(content),
    }
    return result
