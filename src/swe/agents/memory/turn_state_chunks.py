# -*- coding: utf-8 -*-
"""Boundary-scoped storage for archived schema-v2 turn states.

A turn state is moved out of the Session root JSON only after its anchor user
message is included in an archived compacted prefix.  The immutable JSON payload
file (``<boundary_id>.turns.json``) remains on NAS beside the archive batch,
while all ``turn_id -> boundary_id`` index and summary metadata live in MySQL
(``swe_conversation_archived_turns``).

Read-only legacy helpers are retained solely to read pre-migration NAS files
when MySQL does not yet contain records for an older Chat.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Mapping

from .checkpoint_storage_v2 import atomic_bytes, canonical_bytes

SIDECAR_VERSION = 1
SIDECAR_SUFFIX = ".turns.json"
_LEGACY_INDEX_PARTS = ("async-compaction-v1", "turn-index")
TERMINAL_NON_STATES = frozenset({"", "admitted"})


def _canonical_boundary_id(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("turn chunk boundary id must be a UUID") from exc
    if str(parsed) != value:
        raise ValueError("turn chunk boundary id must be a canonical UUID")
    return value


def sidecar_path(chat_dir: Path, boundary_id: str) -> Path:
    canonical = _canonical_boundary_id(boundary_id)
    return Path(chat_dir) / f"{canonical}{SIDECAR_SUFFIX}"


def _legacy_index_path(chat_dir: Path, turn_id: str) -> Path:
    key = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
    return (
        Path(chat_dir).joinpath(*_LEGACY_INDEX_PARTS) / key[:2] / f"{key}.json"
    )


def archiveable_turn_ids(
    turn_states: Mapping[str, Any] | None,
    archived_message_ids: set[str],
) -> list[str]:
    """Return terminal turns whose anchor user message is archived.

    A turn whose anchor is still outside the compacted prefix (or is still
    admitted) must remain in the root Session state.
    """
    if not isinstance(turn_states, Mapping):
        return []
    result: list[str] = []
    for turn_id, turn in turn_states.items():
        if not isinstance(turn_id, str) or not isinstance(turn, dict):
            continue
        status = turn.get("status")
        if not isinstance(status, str) or status in TERMINAL_NON_STATES:
            continue
        message = turn.get("message")
        message_id = message.get("id") if isinstance(message, dict) else None
        if message_id not in archived_message_ids:
            continue
        result.append(turn_id)
    return result


def write_turn_chunk(
    chat_dir: Path,
    chat_id: str,
    boundary_id: str,
    turns: Mapping[str, Any],
) -> None:
    """Atomically persist one immutable boundary turn payload on NAS.

    Index and summary metadata are written to MySQL, never to NAS turn-index
    files.
    """
    if not isinstance(turns, Mapping):
        raise ValueError("turn chunk payload must be a mapping")
    payload_turns = dict(turns)
    for turn_id in payload_turns:
        if not isinstance(turn_id, str):
            raise ValueError("turn chunk ids must be strings")
    payload = {
        "version": SIDECAR_VERSION,
        "chat_id": chat_id,
        "boundary_id": boundary_id,
        "turns": payload_turns,
        "digest": hashlib.sha256(
            canonical_bytes(payload_turns),
        ).hexdigest(),
    }
    atomic_bytes(sidecar_path(chat_dir, boundary_id), canonical_bytes(payload))


def load_turn_chunk(chat_dir: Path, boundary_id: str) -> dict[str, dict]:
    path = sidecar_path(chat_dir, boundary_id)
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError("turn chunk is invalid") from exc
    if (
        not isinstance(value, dict)
        or value.get("version") != SIDECAR_VERSION
        or value.get("boundary_id") != boundary_id
        or not isinstance(value.get("turns"), dict)
        or value.get("digest")
        != hashlib.sha256(
            canonical_bytes(value["turns"]),
        ).hexdigest()
    ):
        raise ValueError("turn chunk is invalid")
    return value["turns"]


def load_turn_from_boundary(
    chat_dir: Path,
    boundary_id: str,
    turn_id: str,
) -> dict | None:
    """Read one archived turn state directly from its boundary payload file."""
    if not isinstance(turn_id, str) or not turn_id:
        return None
    try:
        turns = load_turn_chunk(chat_dir, boundary_id)
    except (OSError, ValueError):
        return None
    turn = turns.get(turn_id)
    return turn if isinstance(turn, dict) else None


def load_turn_state_legacy(chat_dir: Path, turn_id: str) -> dict | None:
    """Read-only fallback for pre-migration NAS turn-index files."""
    if not isinstance(turn_id, str) or not turn_id:
        return None
    try:
        index_entry = json.loads(
            _legacy_index_path(chat_dir, turn_id).read_bytes(),
        )
    except (FileNotFoundError, OSError, ValueError):
        return None
    if (
        not isinstance(index_entry, dict)
        or index_entry.get("version") != SIDECAR_VERSION
        or index_entry.get("turn_id") != turn_id
    ):
        return None
    boundary_id = index_entry.get("boundary_id")
    if not isinstance(boundary_id, str):
        return None
    return load_turn_from_boundary(chat_dir, boundary_id, turn_id)


def load_archived_turn_state_legacy(
    dialog_root: Path,
    chat_id: str | None,
    turn_id: str,
) -> dict | None:
    """Read-only legacy fallback using a known Chat id."""
    if not isinstance(chat_id, str) or not chat_id:
        return None
    try:
        if str(uuid.UUID(chat_id)) != chat_id:
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    return load_turn_state_legacy(Path(dialog_root) / chat_id, turn_id)


def load_archived_turn_states_legacy(chat_dir: Path) -> dict[str, dict]:
    """Read-only fallback scanning pre-migration NAS sidecar files."""
    result: dict[str, dict] = {}
    root = Path(chat_dir)
    if not root.is_dir():
        return result
    for path in root.glob(f"*{SIDECAR_SUFFIX}"):
        boundary_id = path.name[: -len(SIDECAR_SUFFIX)]
        try:
            turns = load_turn_chunk(root, boundary_id)
        except (OSError, ValueError):
            continue
        for turn_id, turn in turns.items():
            if isinstance(turn_id, str) and isinstance(turn, dict):
                result[turn_id] = turn
    return result


# Backwards-compatible read-only aliases
load_turn_state = load_turn_state_legacy
load_archived_turn_state = load_archived_turn_state_legacy
load_archived_turn_states = load_archived_turn_states_legacy
