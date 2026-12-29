# -*- coding: utf-8 -*-
"""Crash-safe installation of one asynchronously summarized message prefix."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agentscope.message import Msg

from ...app.conversation_storage.chunk_metadata_store import (
    ChunkMetadataStore,
    get_chunk_metadata_store,
    resolve_chunk_scope,
)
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
from .turn_state_chunks import (
    archiveable_turn_ids,
    load_turn_chunk,
    sidecar_path,
    write_turn_chunk,
)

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


def _inspect_recovery_sync(path: Path) -> dict[str, Any] | None:
    """Inspect on-disk compaction state before DB reconciliation."""
    pointer = recovery_pointer(path)
    try:
        reference = _read_json(pointer)
    except FileNotFoundError:
        return None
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
                return {"action": "cleanup_pointer"}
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
            chat_dir = store.path_for(chat_id)
            storage = CheckpointStorageV2(chat_dir)
            head = storage.head()
            record = storage.record(head)
            db_metadata = bool(intent.get("db_metadata"))
            boundary_dict = intent.get("boundary")
            intent_scope = intent.get("scope")
            if _identity(record) == intent["target"]:
                turns: dict[str, dict] = {}
                if intent.get("turn_ids"):
                    turns = load_turn_chunk(chat_dir, boundary_id)
                return {
                    "action": "commit_db",
                    "chat_id": chat_id,
                    "boundary_id": boundary_id,
                    "db_metadata": db_metadata,
                    "boundary": boundary_dict,
                    "turns": turns,
                    "scope": intent_scope,
                }
            if _identity(record) == intent["base"]:
                return {
                    "action": "rollback_db",
                    "chat_id": chat_id,
                    "boundary_id": boundary_id,
                    "db_metadata": db_metadata,
                    "scope": intent_scope,
                }
            raise ValueError(
                "Archive and Session do not match install intent",
            )
    except CompactionRecoveryError:
        raise
    except Exception as exc:
        raise CompactionRecoveryError(
            "Cannot safely recover Session compaction",
        ) from exc


def _resolve_recovery_boundary(
    store: ConversationArchiveStore,
    chat_dir: Path,
    record: CheckpointRecord,
    intent: dict[str, Any],
    boundary_id: str,
) -> dict[str, Any] | None:
    if not intent.get("db_metadata"):
        manifest = store._read_manifest(chat_dir / _MANIFEST_NAME)
        return next(
            (
                entry
                for entry in manifest["boundaries"]
                if entry["id"] == boundary_id
            ),
            None,
        )
    batch_path = chat_dir / f"{boundary_id}.jsonl"
    if (
        record.archived_through == boundary_id
        and batch_path.is_file()
        and isinstance(intent.get("boundary"), dict)
    ):
        return intent["boundary"]
    return None


def _session_matches_intent_state(
    session: dict[str, Any],
    current: dict[str, Any],
    current_turns: dict[str, Any],
    intent: dict[str, Any],
    *,
    after: bool,
) -> bool:
    expected_rev = intent["revision"] + (1 if after else 0)
    mem_key = "after" if after else "before"
    turn_key = "turn_after" if after else "turn_before"
    if session["revision"] != expected_rev:
        return False
    if fingerprint(current) != intent[mem_key]:
        return False
    expected_turn = intent.get(turn_key)
    return expected_turn is None or fingerprint(current_turns) == expected_turn


def _boundary_matches_intent(
    boundary: dict[str, Any] | None,
    intent: dict[str, Any],
    record: CheckpointRecord,
) -> bool:
    if boundary is None:
        return False
    if boundary["archived_message_count"] != len(intent["ids"]):
        return False
    if boundary["first_message_id"] != intent["ids"][0]:
        return False
    if boundary["last_message_id"] != intent["ids"][-1]:
        return False
    return _identity(record) == intent["target"]


def _apply_session_repair(
    path: Path,
    session: dict[str, Any],
    current: dict[str, Any],
    current_turns: dict[str, Any],
    intent: dict[str, Any],
) -> None:
    updated = _patched_memory(current, intent)
    if fingerprint(updated) != intent["after"]:
        raise ValueError("Session repair does not match expected state")
    patched_turns = _patched_turn_states(current_turns, intent)
    if (
        intent.get("turn_after") is not None
        and fingerprint(patched_turns) != intent["turn_after"]
    ):
        raise ValueError("Session turn repair does not match expected state")
    atomic_bytes(
        path,
        canonical_bytes(
            _replace_memory(
                session,
                updated,
                session["revision"] + 1,
                patched_turns,
            ),
        ),
    )


def _recover_locked_intent(
    path: Path,
    store: ConversationArchiveStore,
    chat_id: str,
    reference: dict[str, Any],
    intent: dict[str, Any],
) -> bool:
    if (
        reference["version"] != 1
        or intent["version"] != 1
        or reference["boundary_id"] != intent["boundary_id"]
        or path.name != intent["session_file"]
    ):
        raise ValueError("Install intent does not belong to this Session")

    boundary_id = store._validate_chat_id(intent["boundary_id"])
    chat_dir = store.path_for(chat_id)
    storage = CheckpointStorageV2(chat_dir)
    record = storage.record(storage.head())
    boundary = _resolve_recovery_boundary(
        store,
        chat_dir,
        record,
        intent,
        boundary_id,
    )
    session = _read_json(path)
    if session["schema_version"] != 2:
        raise ValueError("Session schema changed during compaction")
    current = memory_state(session)
    current_turns = session.get("turn_states")
    if not isinstance(current_turns, dict):
        current_turns = {}
    before = _session_matches_intent_state(
        session,
        current,
        current_turns,
        intent,
        after=False,
    )
    after = _session_matches_intent_state(
        session,
        current,
        current_turns,
        intent,
        after=True,
    )
    if boundary is None and _identity(record) == intent["base"] and before:
        batch = chat_dir / f"{boundary_id}.jsonl"
        _remove(batch)
        _remove(batch.with_suffix(".offsets"))
        _remove(sidecar_path(chat_dir, boundary_id))
        return False
    if _boundary_matches_intent(boundary, intent, record) and (
        before or after
    ):
        # Also covers replace succeeding just before a failed fsync.
        sync_directory(chat_dir)
        if before:
            _apply_session_repair(
                path,
                session,
                current,
                current_turns,
                intent,
            )
        else:
            sync_directory(path.parent)
        return True
    raise ValueError("Archive and Session do not match install intent")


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
            published = _recover_locked_intent(
                path,
                store,
                chat_id,
                reference,
                intent,
            )
            _remove(intent_path)
            _remove(pointer)
            return published
    except Exception as exc:
        raise CompactionRecoveryError(
            "Cannot safely recover Session compaction",
        ) from exc


async def recover_session_async(
    path: Path,
    *,
    chunk_store: ChunkMetadataStore | None = None,
    scope: Any = None,
) -> bool:
    """Reconcile MySQL chunk metadata (if active) and repair the Session snapshot."""
    store = chunk_store or get_chunk_metadata_store()
    if store is not None:
        info = await asyncio.to_thread(_inspect_recovery_sync, path)
        if info is not None and info.get("db_metadata"):
            recorded_scope = info.get("scope")
            if (
                isinstance(recorded_scope, list)
                and len(recorded_scope) == 4
                and all(isinstance(item, str) for item in recorded_scope)
            ):
                decoded_scope: tuple[bytes, bytes, bytes, bytes] = (
                    bytes.fromhex(recorded_scope[0]),
                    bytes.fromhex(recorded_scope[1]),
                    bytes.fromhex(recorded_scope[2]),
                    bytes.fromhex(recorded_scope[3]),
                )
                if scope is not None:
                    expected_scope = resolve_chunk_scope(
                        scope=scope,
                        root_path=path.parent.parent,
                    )
                    if decoded_scope != expected_scope:
                        raise CompactionRecoveryError(
                            "Session compaction scope does not match intent",
                        )
                scope_values = decoded_scope
            else:
                scope_values = resolve_chunk_scope(
                    scope=scope,
                    root_path=path.parent.parent,
                )
            if info["action"] == "commit_db" and isinstance(
                info.get("boundary"),
                dict,
            ):
                boundary = ConversationArchiveBoundary.from_dict(
                    info["boundary"],
                )
                await store.commit_boundary_and_turns(
                    scope_values,
                    boundary,
                    info.get("turns"),
                )
            elif info["action"] == "rollback_db":
                await store.delete_boundary_and_turns(
                    scope_values,
                    info["chat_id"],
                    info["boundary_id"],
                )
    return await asyncio.to_thread(recover_session, path)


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


def _validate_locked_prepare(
    path: Path,
    store: ConversationArchiveStore,
    chat_id: str,
    prefix: Prefix,
    messages: list[dict],
    checkpoint: CheckpointRecord,
    expected_revision: int,
) -> tuple[CheckpointRecord, dict[str, Any], dict[str, Any]] | None:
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
    return record, memory, turn_states if isinstance(turn_states, dict) else {}


def _build_install_intent(
    *,
    path: Path,
    store: ConversationArchiveStore,
    chat_id: str,
    boundary_id: str,
    prefix: Prefix,
    record: CheckpointRecord,
    checkpoint: CheckpointRecord,
    msg_objs: list[Msg],
    memory: dict[str, Any],
    turn_states: dict[str, Any],
    turn_ids: list[str],
    summary: str,
    expected_revision: int,
    db_metadata: bool,
) -> dict[str, Any]:
    after_turns = _patched_turn_states(turn_states, {"turn_ids": turn_ids})
    target = replace(checkpoint, archived_through=boundary_id)
    planned_boundary = ConversationArchiveBoundary(
        id=boundary_id,
        chat_id=chat_id,
        created_at=target.updated_at,
        archived_message_count=len(msg_objs),
        first_message_id=msg_objs[0].id,
        last_message_id=msg_objs[-1].id,
        first_timestamp=msg_objs[0].timestamp,
        last_timestamp=msg_objs[-1].timestamp,
        epoch=record.epoch,
    )
    intent: dict[str, Any] = {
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
        "db_metadata": db_metadata,
        "scope": (
            [value.hex() for value in store._chunk_scope()]
            if db_metadata
            else None
        ),
        "boundary": planned_boundary.to_dict(),
    }
    intent["after"] = fingerprint(_patched_memory(memory, intent))
    return intent


def _prepare_and_publish_nas(
    path: Path,
    store: ConversationArchiveStore,
    chat_id: str,
    prefix: Prefix,
    messages: list[dict],
    checkpoint: CheckpointRecord,
    old_summary: str,
    summary: str,
    expected_revision: int,
    *,
    db_metadata: bool,
) -> tuple[ConversationArchiveBoundary, dict[str, Any]] | None:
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

    boundary_id = str(uuid.uuid4())
    with store._chat_lock(chat_id, timeout=0.1):
        validated = _validate_locked_prepare(
            path,
            store,
            chat_id,
            prefix,
            messages,
            checkpoint,
            expected_revision,
        )
        if validated is None:
            return None
        record, memory, turn_states = validated
        turn_ids = archiveable_turn_ids(
            turn_states,
            {message["id"] for message in messages},
        )
        moved_turns = {turn_id: turn_states[turn_id] for turn_id in turn_ids}
        msg_objs = [Msg.from_dict(message) for message in messages]
        intent = _build_install_intent(
            path=path,
            store=store,
            chat_id=chat_id,
            boundary_id=boundary_id,
            prefix=prefix,
            record=record,
            checkpoint=checkpoint,
            msg_objs=msg_objs,
            memory=memory,
            turn_states=turn_states,
            turn_ids=turn_ids,
            summary=summary,
            expected_revision=expected_revision,
            db_metadata=db_metadata,
        )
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
        if moved_turns:
            write_turn_chunk(
                store.path_for(chat_id),
                chat_id,
                boundary_id,
                moved_turns,
            )
        boundary = store._commit_locked(
            chat_id,
            msg_objs,
            checkpoint=checkpoint,
            boundary_id=boundary_id,
            skip_nas_manifest=db_metadata,
        )
        return boundary, moved_turns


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
    """Synchronous install helper (non-DB offline / legacy test path)."""
    try:
        published = _prepare_and_publish_nas(
            path,
            store,
            chat_id,
            prefix,
            messages,
            checkpoint,
            old_summary,
            summary,
            expected_revision,
            db_metadata=False,
        )
    except CompactionRecoveryError:
        raise
    except Exception:
        if not recover_session(path):
            return None
        raise CompactionRecoveryError(
            "Published compaction boundary could not be read",
        )
    if published is None:
        return None
    boundary, _ = published
    if not recover_session(path):
        raise CompactionRecoveryError(
            "Published compaction did not repair its Session",
        )
    return boundary


async def install_prefix_async(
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
    """Publish immutable NAS batch, commit MySQL chunk metadata, and patch Session."""
    chunk_store = store._chunk_store()
    db_metadata = chunk_store is not None
    try:
        published = await asyncio.to_thread(
            _prepare_and_publish_nas,
            path,
            store,
            chat_id,
            prefix,
            messages,
            checkpoint,
            old_summary,
            summary,
            expected_revision,
            db_metadata=db_metadata,
        )
    except CompactionRecoveryError:
        raise
    except Exception:
        if not await recover_session_async(
            path,
            chunk_store=chunk_store,
            scope=getattr(store, "_scope", None),
        ):
            return None
        raise CompactionRecoveryError(
            "Published compaction boundary could not be read",
        )
    if published is None:
        return None
    boundary, moved_turns = published
    if chunk_store is not None:
        await chunk_store.commit_boundary_and_turns(
            store._chunk_scope(),
            boundary,
            moved_turns,
        )
    if not await asyncio.to_thread(recover_session, path):
        raise CompactionRecoveryError(
            "Published compaction did not repair its Session",
        )
    return boundary


def is_async_install(callable_obj: Any) -> bool:
    return inspect.iscoroutinefunction(callable_obj)
