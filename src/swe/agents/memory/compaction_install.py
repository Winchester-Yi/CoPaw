# -*- coding: utf-8 -*-
"""Crash-safe installation of one asynchronously summarized message prefix."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agentscope.message import Msg

from ...app.runner.session_lock import (
    compaction_recovery_pointer as recovery_pointer,
)

from .compaction_errors import CompactionRecoveryError
from .chat_checkpoint import CheckpointRecord, validate_checkpoint_update
from .checkpoint_storage_v2 import (
    CheckpointStorageV2,
    atomic_bytes,
    canonical_bytes,
    sync_directory,
)
from .conversation_archive import (
    _MANIFEST_NAME,
    ConversationArchiveBoundary,
    ConversationArchiveStore,
)
from .turn_state_chunks import archiveable_turn_ids, write_turn_chunk

DIRECTORY = "async-compaction-v1"


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _identity(record: CheckpointRecord) -> str:
    return fingerprint(record.to_dict())


@dataclass(frozen=True)
class Prefix:
    epoch: int
    revision: int
    base_sequence: int
    checkpoint_digest: str
    message_ids: tuple[str, ...]
    message_digest: str
    summary_digest: str
    sequence: int

    def matches(self, messages, summary: str) -> bool:
        size = len(self.message_ids)
        return (
            len(messages) >= size
            and tuple(message["id"] for message in messages[:size])
            == self.message_ids
            and fingerprint(messages[:size]) == self.message_digest
            and fingerprint(summary) == self.summary_digest
        )


def _read_base_locked(store, chat_id, messages):
    if store._tombstone_path(chat_id).exists():
        return None
    storage = CheckpointStorageV2(store.path_for(chat_id))
    if not storage.exists:
        return None
    storage.check_writable()
    head = storage.head()
    record = storage.record(head)
    size = len(messages)
    ids = tuple(message["id"] for message in messages)
    if not size or len(set(ids)) != size:
        return None
    sequence = record.applied_event_sequence + size
    if sequence > head["last_event_sequence"]:
        return None
    events = tuple(
        storage.events(head, record.applied_event_sequence, sequence),
    )
    if len(events) != size:
        return None
    for offset, (message, event) in enumerate(zip(messages, events), start=1):
        message_id = message["id"]
        if (
            event.epoch != head["epoch"]
            or event.sequence != record.applied_event_sequence + offset
            or event.type != "message_added"
            or dict(event.facts)
            != {"message_id": message_id, "role": message["role"]}
            or event.source_refs != (f"message:{message_id}",)
        ):
            return None
    return record, sequence


def capture_prefix(
    store,
    chat_id,
    messages,
    summary,
) -> tuple[Prefix, CheckpointRecord] | None:
    with store._chat_lock(chat_id, timeout=0.1):
        return capture_prefix_locked(store, chat_id, messages, summary)


def capture_prefix_locked(store, chat_id, messages, summary):
    base = _read_base_locked(store, chat_id, messages)
    if base is None:
        return None
    record, sequence = base
    return (
        Prefix(
            record.epoch,
            record.revision,
            record.applied_event_sequence,
            _identity(record),
            tuple(message["id"] for message in messages),
            fingerprint(messages),
            fingerprint(summary),
            sequence,
        ),
        record,
    )


def validate_prefix_locked(store, chat_id, prefix, messages):
    base = _read_base_locked(store, chat_id, messages)
    if base is None:
        return None
    record, sequence = base
    if (
        (record.epoch, record.revision, record.applied_event_sequence)
        != (prefix.epoch, prefix.revision, prefix.base_sequence)
        or _identity(record) != prefix.checkpoint_digest
        or sequence != prefix.sequence
    ):
        return None
    return record


def memory_state(state: dict) -> dict:
    return state["agent"]["memory"]


def memory_messages(memory: dict) -> list[dict]:
    return [
        entry[0] if isinstance(entry, (tuple, list)) else entry
        for entry in memory["content"]
    ]


def session_matches(path: Path, store: ConversationArchiveStore) -> bool:
    dialog = store.path_for_root.resolve()
    return (
        path.parent.name == "sessions"
        and (path.parent.parent / "dialog").resolve() == dialog
        and path.parent.resolve() == dialog.parent / "sessions"
        and not path.is_symlink()
    )


def _intent_path(store, chat_id):
    return store.path_for(chat_id) / DIRECTORY / "install-intent.json"


def _read_json(path: Path):
    return json.loads(path.read_bytes())


def _remove(path: Path):
    path.unlink(missing_ok=True)
    sync_directory(path.parent)


def _replace_memory(
    session: dict,
    memory: dict,
    revision: int,
    turn_states: dict | None = None,
) -> dict:
    value = {
        **session,
        "revision": revision,
        "agent": {**session["agent"], "memory": memory},
    }
    if turn_states is not None:
        value["turn_states"] = turn_states
    return value


def recover_session(path: Path) -> bool:
    """Repair the on-disk snapshot under the caller's Session lock."""
    pointer = recovery_pointer(path)
    try:
        reference = _read_json(pointer)
    except FileNotFoundError:
        return False
    except (ValueError, OSError) as exc:
        raise CompactionRecoveryError(
            "Cannot read Session compaction pointer",
        ) from exc

    try:
        store = ConversationArchiveStore(path.parent.parent / "dialog")
        if not session_matches(path, store):
            raise ValueError("Invalid Session compaction path")
        chat_id = store._validate_chat_id(reference["chat_id"])
        intent_path = _intent_path(store, chat_id)
        with store._chat_lock(chat_id):
            try:
                intent = _read_json(intent_path)
            except FileNotFoundError:
                # An unconfirmed intent unlink must be durable before its
                # Session pointer can be discarded.
                if intent_path.parent.is_dir():
                    sync_directory(intent_path.parent)
                _remove(pointer)
                return False
            if (
                reference["version"] != 1
                or intent["version"] != 1
                or reference["boundary_id"] != intent["boundary_id"]
                or path.name != intent["session_file"]
            ):
                raise ValueError(
                    "Install intent does not belong to this Session",
                )

            boundary_id = store._validate_chat_id(intent["boundary_id"])
            storage = CheckpointStorageV2(store.path_for(chat_id))
            head = storage.head()
            record = storage.record(head)
            manifest = store._read_manifest(
                store.path_for(chat_id) / _MANIFEST_NAME,
            )
            boundary = next(
                (
                    entry
                    for entry in manifest["boundaries"]
                    if entry["id"] == boundary_id
                ),
                None,
            )
            session = _read_json(path)
            if session["schema_version"] != 2:
                raise ValueError("Session schema changed during compaction")
            current = memory_state(session)
            current_turns = session.get("turn_states")
            if not isinstance(current_turns, dict):
                current_turns = {}
            revision = session["revision"]
            before = (
                revision == intent["revision"]
                and fingerprint(current) == intent["before"]
                and (
                    intent.get("turn_before") is None
                    or fingerprint(current_turns) == intent["turn_before"]
                )
            )
            after = (
                revision == intent["revision"] + 1
                and fingerprint(current) == intent["after"]
                and (
                    intent.get("turn_after") is None
                    or fingerprint(current_turns) == intent["turn_after"]
                )
            )
            if (
                boundary is None
                and _identity(record) == intent["base"]
                and before
            ):
                batch = store.path_for(chat_id) / f"{boundary_id}.jsonl"
                _remove(batch)
                _remove(batch.with_suffix(".offsets"))
                published = False
            elif (
                boundary is not None
                and boundary["archived_message_count"] == len(intent["ids"])
                and boundary["first_message_id"] == intent["ids"][0]
                and boundary["last_message_id"] == intent["ids"][-1]
                and _identity(record) == intent["target"]
                and (before or after)
            ):
                # Also covers replace succeeding just before a failed fsync.
                sync_directory(store.path_for(chat_id))
                if before:
                    updated = _patched_memory(current, intent)
                    if fingerprint(updated) != intent["after"]:
                        raise ValueError(
                            "Session repair does not match expected state",
                        )
                    patched_turns = _patched_turn_states(
                        current_turns,
                        intent,
                    )
                    if (
                        intent.get("turn_after") is not None
                        and fingerprint(patched_turns) != intent["turn_after"]
                    ):
                        raise ValueError(
                            "Session turn repair does not match expected state",
                        )
                    atomic_bytes(
                        path,
                        canonical_bytes(
                            _replace_memory(
                                session,
                                updated,
                                revision + 1,
                                patched_turns,
                            ),
                        ),
                    )
                else:
                    sync_directory(path.parent)
                published = True
            else:
                raise ValueError(
                    "Archive and Session do not match install intent",
                )
            _remove(intent_path)
            _remove(pointer)
            return published
    except Exception as exc:
        raise CompactionRecoveryError(
            "Cannot safely recover Session compaction",
        ) from exc


def _patched_memory(memory: dict, intent: dict) -> dict:
    size = len(intent["ids"])
    messages = memory_messages(memory)
    if tuple(message["id"] for message in messages[:size]) != tuple(
        intent["ids"],
    ):
        raise ValueError("Session prefix does not match install intent")
    return {
        **memory,
        "content": memory["content"][size:],
        "_compressed_summary": intent["summary"],
    }


def _patched_turn_states(
    turn_states: dict,
    intent: dict,
) -> dict:
    ids = intent.get("turn_ids")
    if ids is None:
        return turn_states
    if not isinstance(ids, list):
        raise ValueError("Install intent turn list is invalid")
    result = dict(turn_states)
    for turn_id in ids:
        if not isinstance(turn_id, str) or turn_id not in result:
            raise ValueError("Session turn does not match install intent")
        result.pop(turn_id)
    return result


def install_prefix(
    path: Path,
    store: ConversationArchiveStore,
    chat_id: str,
    prefix: Prefix,
    messages: list[dict],
    checkpoint: CheckpointRecord,
    old_summary: str,
    summary: str,
    expected_revision: int,
) -> ConversationArchiveBoundary | None:
    """Publish v2 archive head and finish Session repair under one Session lock."""
    if not session_matches(path, store):
        return None
    if recovery_pointer(path).exists():
        raise CompactionRecoveryError("Previous compaction requires recovery")
    size = len(prefix.message_ids)
    if (
        not size
        or len(messages) != size
        or not prefix.matches(messages, old_summary)
    ):
        return None

    boundary = None
    boundary_id = str(uuid.uuid4())
    try:
        with store._chat_lock(chat_id, timeout=0.1):
            record = validate_prefix_locked(store, chat_id, prefix, messages)
            if record is None or (
                checkpoint.revision != record.revision + 1
                or checkpoint.source_revision != record.revision
                or checkpoint.applied_event_sequence != prefix.sequence
                or not validate_checkpoint_update(record, checkpoint).is_valid
            ):
                return None
            session = _read_json(path)
            if (
                session.get("schema_version") != 2
                or session.get("revision") != expected_revision
            ):
                return None
            memory = memory_state(session)
            if not prefix.matches(
                memory_messages(memory),
                memory.get("_compressed_summary", ""),
            ):
                return None
            turn_states = session.get("turn_states")
            if not isinstance(turn_states, dict):
                turn_states = {}
            turn_ids = archiveable_turn_ids(
                turn_states,
                {message["id"] for message in messages},
            )
            after_turns = _patched_turn_states(
                turn_states,
                {"turn_ids": turn_ids},
            )

            target = replace(checkpoint, archived_through=boundary_id)
            intent = {
                "version": 1,
                "boundary_id": boundary_id,
                "session_file": path.name,
                "revision": expected_revision,
                "ids": prefix.message_ids,
                "base": prefix.checkpoint_digest,
                "target": _identity(target),
                "summary": summary,
                "before": fingerprint(memory),
                "turn_ids": turn_ids,
                "turn_before": fingerprint(turn_states),
                "turn_after": fingerprint(after_turns),
            }
            intent["after"] = fingerprint(_patched_memory(memory, intent))
            intent_path = _intent_path(store, chat_id)
            if intent_path.exists():
                raise CompactionRecoveryError(
                    "Chat already has a pending compaction",
                )
            atomic_bytes(
                recovery_pointer(path),
                canonical_bytes(
                    {
                        "version": 1,
                        "chat_id": chat_id,
                        "boundary_id": boundary_id,
                    },
                ),
            )
            atomic_bytes(intent_path, canonical_bytes(intent))
            if turn_ids:
                write_turn_chunk(
                    store.path_for(chat_id),
                    chat_id,
                    boundary_id,
                    {turn_id: turn_states[turn_id] for turn_id in turn_ids},
                )
            boundary = store._commit_locked(
                chat_id,
                [Msg.from_dict(message) for message in messages],
                checkpoint=checkpoint,
                boundary_id=boundary_id,
            )
    except CompactionRecoveryError:
        raise
    except Exception:
        if not recover_session(path):
            return None
        # Publishing the head may have succeeded even if the writer raised.
        try:
            storage = CheckpointStorageV2(store.path_for(chat_id))
            with store._chat_lock(chat_id):
                manifest = store._read_manifest(
                    store.path_for(chat_id) / _MANIFEST_NAME,
                )
                return ConversationArchiveBoundary.from_dict(
                    next(
                        entry
                        for entry in manifest["boundaries"]
                        if entry["id"] == boundary_id
                    ),
                )
        except Exception as exc:
            raise CompactionRecoveryError(
                "Published compaction boundary could not be read",
            ) from exc
    if not recover_session(path):
        raise CompactionRecoveryError(
            "Published compaction did not repair its Session",
        )
    return boundary
