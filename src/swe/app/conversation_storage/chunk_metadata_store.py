# -*- coding: utf-8 -*-
"""MySQL metadata repository for long-session segmentation & chunking.

Follows ADR 0038 / ADR 0039: immutable content payloads remain on NAS
(``<boundary_id>.jsonl``, ``<boundary_id>.turns.json``, ``<chunk_id>.json``),
while all segmentation indices and lightweight summaries live in MySQL.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .identity import SERVICE_UNIT_ENV, WorkspaceScope, identity_bytes

ARCHIVE_BOUNDARIES_TABLE = "swe_conversation_archive_boundaries"
ARCHIVED_TURNS_TABLE = "swe_conversation_archived_turns"
CRON_CHUNK_HEADS_TABLE = "swe_cron_session_chunk_heads"
CRON_CHUNKS_TABLE = "swe_cron_session_chunks"

_SCOPE_WHERE = (
    "service_unit_key=%s AND tenant_key=%s AND source_key=%s AND agent_key=%s"
)
_SOURCE_WHERE = "service_unit_key=%s AND tenant_key=%s AND source_key=%s"

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS {ARCHIVE_BOUNDARIES_TABLE} (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        service_unit_key VARBINARY(256) NOT NULL,
        tenant_key VARBINARY(256) NOT NULL,
        source_key VARBINARY(256) NOT NULL,
        agent_key VARBINARY(256) NOT NULL,
        chat_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        boundary_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        ordinal INT UNSIGNED NOT NULL,
        epoch BIGINT UNSIGNED NOT NULL,
        archived_message_count INT UNSIGNED NOT NULL,
        first_message_id VARCHAR(256) NOT NULL,
        last_message_id VARCHAR(256) NOT NULL,
        first_timestamp VARCHAR(64) NULL,
        last_timestamp VARCHAR(64) NULL,
        created_at DATETIME(6) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_archive_boundary_id (service_unit_key, tenant_key, source_key, agent_key, chat_id, boundary_id),
        UNIQUE KEY uq_archive_boundary_ord (service_unit_key, tenant_key, source_key, agent_key, chat_id, ordinal),
        KEY ix_archive_boundary_epoch (service_unit_key, tenant_key, source_key, agent_key, chat_id, epoch, ordinal)
    ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {ARCHIVED_TURNS_TABLE} (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        service_unit_key VARBINARY(256) NOT NULL,
        tenant_key VARBINARY(256) NOT NULL,
        source_key VARBINARY(256) NOT NULL,
        agent_key VARBINARY(256) NOT NULL,
        chat_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        turn_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        boundary_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        anchor_message_id VARCHAR(256) NULL,
        status VARCHAR(32) NOT NULL,
        admission_order BIGINT UNSIGNED NOT NULL DEFAULT 0,
        capture_disabled TINYINT(1) NOT NULL DEFAULT 0,
        question_preview VARCHAR(256) NULL,
        turn_created_at VARCHAR(64) NULL,
        archived_at DATETIME(6) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_archived_turn (service_unit_key, tenant_key, source_key, agent_key, chat_id, turn_id),
        KEY ix_archived_turn_boundary (service_unit_key, tenant_key, source_key, agent_key, chat_id, boundary_id),
        KEY ix_archived_turn_order (service_unit_key, tenant_key, source_key, agent_key, chat_id, admission_order)
    ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {CRON_CHUNK_HEADS_TABLE} (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        service_unit_key VARBINARY(256) NOT NULL,
        tenant_key VARBINARY(256) NOT NULL,
        source_key VARBINARY(256) NOT NULL,
        agent_key VARBINARY(256) NOT NULL,
        session_stem VARBINARY(512) NOT NULL,
        active_generation CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        chunk_count INT UNSIGNED NOT NULL DEFAULT 0,
        total_content_count INT UNSIGNED NOT NULL DEFAULT 0,
        total_task_runs_count INT UNSIGNED NOT NULL DEFAULT 0,
        total_task_messages_count INT UNSIGNED NOT NULL DEFAULT 0,
        updated_at DATETIME(6) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_cron_chunk_head (service_unit_key, tenant_key, source_key, agent_key, session_stem)
    ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {CRON_CHUNKS_TABLE} (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
        service_unit_key VARBINARY(256) NOT NULL,
        tenant_key VARBINARY(256) NOT NULL,
        source_key VARBINARY(256) NOT NULL,
        agent_key VARBINARY(256) NOT NULL,
        session_stem VARBINARY(512) NOT NULL,
        generation CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        ordinal INT UNSIGNED NOT NULL,
        chunk_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        content_count INT UNSIGNED NOT NULL DEFAULT 0,
        task_runs_count INT UNSIGNED NOT NULL DEFAULT 0,
        task_messages_count INT UNSIGNED NOT NULL DEFAULT 0,
        created_at DATETIME(6) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY uq_cron_chunk_ord (service_unit_key, tenant_key, source_key, agent_key, session_stem, generation, ordinal),
        UNIQUE KEY uq_cron_chunk_id (service_unit_key, tenant_key, source_key, agent_key, session_stem, generation, chunk_id)
    ) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4
    """,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_sql_datetime(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    return _utc_now()


def _iso_utc(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _session_stem_bytes(session_stem: str) -> bytes:
    encoded = session_stem.encode("utf-8")
    if len(encoded) <= 512:
        return encoded
    digest = hashlib.sha256(encoded).hexdigest()
    return f"sha256:{digest}".encode("ascii")


def _extract_turn_row_fields(
    turn_id: str,
    turn: Mapping[str, Any],
) -> tuple[str | None, str, int, int, str | None, str | None]:
    from ..runner.turn_ledger import turn_summary

    summary = turn_summary(turn_id, dict(turn))
    message = turn.get("message")
    anchor_message_id = (
        str(message.get("id"))
        if isinstance(message, dict) and message.get("id")
        else None
    )
    if anchor_message_id is not None and len(anchor_message_id) > 256:
        anchor_message_id = anchor_message_id[:256]
    status = str(summary.get("status") or "unknown")[:32]
    order_raw = summary.get("order")
    order = order_raw if isinstance(order_raw, int) and order_raw >= 0 else 0
    capture_disabled = 1 if summary.get("capture_disabled") else 0
    preview = summary.get("question_preview")
    if isinstance(preview, str):
        preview = preview[:256]
    else:
        preview = None
    created_at = summary.get("created_at")
    if isinstance(created_at, str):
        created_at = created_at[:64]
    else:
        created_at = None
    return (
        anchor_message_id,
        status,
        order,
        capture_disabled,
        preview,
        created_at,
    )


def resolve_chunk_scope(
    *,
    scope: WorkspaceScope | None = None,
    root_path: Path | str | None = None,
) -> tuple[bytes, bytes, bytes, bytes]:
    """Build stable 4-tuple SQL scope keys for chunk metadata tables."""
    if scope is not None:
        return scope.sql_values

    service_unit = (os.environ.get(SERVICE_UNIT_ENV) or "default").strip()
    if not service_unit:
        service_unit = "default"

    from ...config.context import (
        decode_scope_id,
        get_current_source_id,
        get_current_tenant_id,
    )

    raw_tenant = get_current_tenant_id() or ""
    raw_source = get_current_source_id() or ""
    tenant_id = "default"
    source_id = raw_source or "default"
    if raw_tenant:
        try:
            decoded_tenant, decoded_source = decode_scope_id(raw_tenant)
            tenant_id = decoded_tenant or "default"
            if not raw_source and decoded_source:
                source_id = decoded_source
        except ValueError:
            tenant_id = raw_tenant

    agent_key = "default"
    if root_path is not None:
        resolved = str(Path(root_path).resolve())
        agent_key = hashlib.sha256(resolved.encode("utf-8")).hexdigest()

    return (
        identity_bytes(service_unit, 256),
        identity_bytes(tenant_id, 256),
        identity_bytes(source_id, 256),
        identity_bytes(agent_key, 256),
    )


class ChunkMetadataStore:
    """Async MySQL store for long-session archive, turn, and cron chunk metadata."""

    def __init__(self, db: Any) -> None:
        self.db = db

    async def ensure_schema(self) -> None:
        for statement in _SCHEMA_STATEMENTS:
            await self.db.execute(statement)

    # ------------------------------------------------------------------
    # Archive boundaries (replaces chunk-index-v1 & manifest.json)
    # ------------------------------------------------------------------

    async def append_archive_boundary(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        boundary: Any,
    ) -> int:
        """Idempotently append one archive boundary and return its ordinal."""
        async with self.db.transaction() as conn:
            return await self._append_archive_boundary_in_tx(
                conn,
                scope_values,
                boundary,
            )

    async def _append_archive_boundary_in_tx(
        self,
        conn: Any,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        boundary: Any,
    ) -> int:
        existing = await conn.fetch_one(
            f"SELECT ordinal FROM {ARCHIVE_BOUNDARIES_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s AND boundary_id=%s",
            (*scope_values, boundary.chat_id, boundary.id),
        )
        if existing is not None:
            return int(existing["ordinal"])
        row = await conn.fetch_one(
            f"SELECT COALESCE(MAX(ordinal), 0) AS max_ord "
            f"FROM {ARCHIVE_BOUNDARIES_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s FOR UPDATE",
            (*scope_values, boundary.chat_id),
        )
        next_ordinal = int((row or {}).get("max_ord") or 0) + 1
        epoch = int(boundary.epoch) if boundary.epoch is not None else 1
        await conn.execute(
            f"INSERT INTO {ARCHIVE_BOUNDARIES_TABLE} "
            "(service_unit_key,tenant_key,source_key,agent_key,"
            "chat_id,boundary_id,ordinal,epoch,archived_message_count,"
            "first_message_id,last_message_id,first_timestamp,last_timestamp,"
            "created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                *scope_values,
                boundary.chat_id,
                boundary.id,
                next_ordinal,
                epoch,
                int(boundary.archived_message_count),
                boundary.first_message_id,
                boundary.last_message_id,
                boundary.first_timestamp,
                boundary.last_timestamp,
                _parse_sql_datetime(boundary.created_at),
            ),
        )
        return next_ordinal

    async def list_archive_boundaries(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        *,
        epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return ordered boundary dicts (compatible with ConversationArchiveBoundary)."""
        where = f"{_SCOPE_WHERE} AND chat_id=%s"
        params: list[Any] = [*scope_values, chat_id]
        if epoch is not None:
            where += " AND epoch=%s"
            params.append(int(epoch))
        rows = await self.db.fetch_all(
            f"SELECT boundary_id,chat_id,epoch,archived_message_count,"
            f"first_message_id,last_message_id,first_timestamp,last_timestamp,"
            f"created_at "
            f"FROM {ARCHIVE_BOUNDARIES_TABLE} "
            f"WHERE {where} ORDER BY ordinal ASC",
            tuple(params),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {
                "id": _text(row["boundary_id"]),
                "chat_id": _text(row["chat_id"]),
                "created_at": _iso_utc(row["created_at"]),
                "archived_message_count": int(row["archived_message_count"]),
                "first_message_id": _text(row["first_message_id"]),
                "last_message_id": _text(row["last_message_id"]),
                "first_timestamp": _text(row["first_timestamp"]),
                "last_timestamp": _text(row["last_timestamp"]),
                "epoch": int(row["epoch"]),
            }
            result.append(item)
        return result

    async def has_archive_boundary(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        boundary_id: str,
    ) -> bool:
        row = await self.db.fetch_one(
            f"SELECT 1 AS ok FROM {ARCHIVE_BOUNDARIES_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s AND boundary_id=%s",
            (*scope_values, chat_id, boundary_id),
        )
        return row is not None

    async def delete_chat_boundaries(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
    ) -> None:
        await self.db.execute(
            f"DELETE FROM {ARCHIVE_BOUNDARIES_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s",
            (*scope_values, chat_id),
        )

    # ------------------------------------------------------------------
    # Archived turn states (replaces async-compaction-v1/turn-index)
    # ------------------------------------------------------------------

    async def upsert_archived_turns(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        boundary_id: str,
        turns: Mapping[str, Any],
    ) -> None:
        if not turns:
            return
        async with self.db.transaction() as conn:
            await self._upsert_archived_turns_in_tx(
                conn,
                scope_values,
                chat_id,
                boundary_id,
                turns,
            )

    async def _upsert_archived_turns_in_tx(
        self,
        conn: Any,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        boundary_id: str,
        turns: Mapping[str, Any],
    ) -> None:
        now = _utc_now()
        for turn_id, turn in turns.items():
            if not isinstance(turn_id, str) or not isinstance(turn, Mapping):
                continue
            (
                anchor_message_id,
                status,
                order,
                capture_disabled,
                preview,
                turn_created_at,
            ) = _extract_turn_row_fields(turn_id, turn)
            await conn.execute(
                f"INSERT INTO {ARCHIVED_TURNS_TABLE} "
                "(service_unit_key,tenant_key,source_key,agent_key,"
                "chat_id,turn_id,boundary_id,anchor_message_id,status,"
                "admission_order,capture_disabled,question_preview,"
                "turn_created_at,archived_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE "
                "boundary_id=VALUES(boundary_id),"
                "anchor_message_id=VALUES(anchor_message_id),"
                "status=VALUES(status),"
                "admission_order=VALUES(admission_order),"
                "capture_disabled=VALUES(capture_disabled),"
                "question_preview=VALUES(question_preview),"
                "turn_created_at=VALUES(turn_created_at),"
                "archived_at=VALUES(archived_at)",
                (
                    *scope_values,
                    chat_id,
                    turn_id,
                    boundary_id,
                    anchor_message_id,
                    status,
                    order,
                    capture_disabled,
                    preview,
                    turn_created_at,
                    now,
                ),
            )

    async def commit_boundary_and_turns(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        boundary: Any,
        turns: Mapping[str, Any] | None = None,
    ) -> int:
        """Atomically persist one archive boundary and its archived turn index."""
        async with self.db.transaction() as conn:
            ordinal = await self._append_archive_boundary_in_tx(
                conn,
                scope_values,
                boundary,
            )
            if turns:
                await self._upsert_archived_turns_in_tx(
                    conn,
                    scope_values,
                    boundary.chat_id,
                    boundary.id,
                    turns,
                )
            return ordinal

    async def delete_boundary_and_turns(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        boundary_id: str,
    ) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                f"DELETE FROM {ARCHIVED_TURNS_TABLE} "
                f"WHERE {_SCOPE_WHERE} AND chat_id=%s AND boundary_id=%s",
                (*scope_values, chat_id, boundary_id),
            )
            await conn.execute(
                f"DELETE FROM {ARCHIVE_BOUNDARIES_TABLE} "
                f"WHERE {_SCOPE_WHERE} AND chat_id=%s AND boundary_id=%s",
                (*scope_values, chat_id, boundary_id),
            )

    async def get_archived_turn_boundary(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
        turn_id: str,
    ) -> str | None:
        row = await self.db.fetch_one(
            f"SELECT boundary_id FROM {ARCHIVED_TURNS_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s AND turn_id=%s",
            (*scope_values, chat_id, turn_id),
        )
        return _text(row["boundary_id"]) if row is not None else None

    async def list_archived_turn_summaries(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
    ) -> dict[str, dict[str, Any]]:
        """Return turn_summary dicts directly from MySQL without scanning NAS."""
        rows = await self.db.fetch_all(
            f"SELECT turn_id,status,admission_order,capture_disabled,"
            f"question_preview,turn_created_at "
            f"FROM {ARCHIVED_TURNS_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s "
            f"ORDER BY admission_order ASC, turn_id ASC",
            (*scope_values, chat_id),
        )
        summaries: dict[str, dict[str, Any]] = {}
        for row in rows:
            turn_id = _text(row["turn_id"])
            if not turn_id:
                continue
            summaries[turn_id] = {
                "chat_id": chat_id,
                "question_id": turn_id,
                "order": int(row["admission_order"] or 0),
                "created_at": _text(row["turn_created_at"]),
                "status": _text(row["status"]) or "unknown",
                "capture_disabled": bool(row["capture_disabled"]),
                "question_preview": _text(row["question_preview"]),
            }
        return summaries

    async def delete_chat_archived_turns(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        chat_id: str,
    ) -> None:
        await self.db.execute(
            f"DELETE FROM {ARCHIVED_TURNS_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND chat_id=%s",
            (*scope_values, chat_id),
        )

    # ------------------------------------------------------------------
    # Cron session history chunks (replaces .session-chunks/.../index.json)
    # ------------------------------------------------------------------

    async def get_cron_chunk_head(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        session_stem: str,
        *,
        reconcile_pending: bool = False,
    ) -> dict[str, Any] | None:
        stem_key = _session_stem_bytes(session_stem)
        query = (
            f"SELECT active_generation,chunk_count,total_content_count,"
            f"total_task_runs_count,total_task_messages_count "
            f"FROM {CRON_CHUNK_HEADS_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND session_stem=%s"
        )
        params = (*scope_values, stem_key)
        if reconcile_pending:
            # Wait for a preceding transaction to settle before deciding
            # whether a prepared Session root must be published.
            async with self.db.transaction() as connection:
                row = await connection.fetch_one(query + " FOR UPDATE", params)
        else:
            row = await self.db.fetch_one(query, params)
        if row is None:
            return None
        return {
            "generation": _text(row["active_generation"]),
            "chunk_count": int(row["chunk_count"]),
            "count": int(row["total_content_count"]),
            "task_runs_count": int(row["total_task_runs_count"]),
            "task_messages_count": int(row["total_task_messages_count"]),
        }

    async def list_cron_chunks(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        session_stem: str,
        generation: str,
    ) -> list[dict[str, Any]]:
        stem_key = _session_stem_bytes(session_stem)
        rows = await self.db.fetch_all(
            f"SELECT ordinal,chunk_id,content_count,task_runs_count,"
            f"task_messages_count "
            f"FROM {CRON_CHUNKS_TABLE} "
            f"WHERE {_SCOPE_WHERE} AND session_stem=%s AND generation=%s "
            f"ORDER BY ordinal ASC",
            (*scope_values, stem_key, generation),
        )
        return [
            {
                "ordinal": int(row["ordinal"]),
                "id": _text(row["chunk_id"]),
                "content_count": int(row["content_count"]),
                "task_runs_count": int(row["task_runs_count"]),
                "task_messages_count": int(row["task_messages_count"]),
            }
            for row in rows
        ]

    async def append_cron_chunk(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        session_stem: str,
        *,
        generation: str,
        chunk_id: str | None,
        content_count: int,
        task_runs_count: int,
        task_messages_count: int,
        seed_chunks: Sequence[Mapping[str, Any]] | None = None,
        seed_totals: tuple[int, int, int] | None = None,
    ) -> dict[str, Any]:
        """Atomically append one cron chunk and update the generation head."""
        stem_key = _session_stem_bytes(session_stem)
        now = _utc_now()
        async with self.db.transaction() as conn:
            head = await conn.fetch_one(
                f"SELECT active_generation,chunk_count,total_content_count,"
                f"total_task_runs_count,total_task_messages_count "
                f"FROM {CRON_CHUNK_HEADS_TABLE} "
                f"WHERE {_SCOPE_WHERE} AND session_stem=%s FOR UPDATE",
                (*scope_values, stem_key),
            )
            if head is None:
                base_count = int(seed_totals[0]) if seed_totals else 0
                base_runs = int(seed_totals[1]) if seed_totals else 0
                base_msgs = int(seed_totals[2]) if seed_totals else 0
                ordinal = 0
                if seed_chunks:
                    for item in seed_chunks:
                        await conn.execute(
                            f"INSERT INTO {CRON_CHUNKS_TABLE} "
                            "(service_unit_key,tenant_key,source_key,agent_key,"
                            "session_stem,generation,ordinal,chunk_id,"
                            "content_count,task_runs_count,task_messages_count,"
                            "created_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (
                                *scope_values,
                                stem_key,
                                generation,
                                ordinal,
                                str(item["id"]),
                                int(item.get("content_count") or 0),
                                int(item.get("task_runs_count") or 0),
                                int(item.get("task_messages_count") or 0),
                                now,
                            ),
                        )
                        ordinal += 1
                if chunk_id is not None:
                    await conn.execute(
                        f"INSERT INTO {CRON_CHUNKS_TABLE} "
                        "(service_unit_key,tenant_key,source_key,agent_key,"
                        "session_stem,generation,ordinal,chunk_id,"
                        "content_count,task_runs_count,task_messages_count,"
                        "created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            *scope_values,
                            stem_key,
                            generation,
                            ordinal,
                            chunk_id,
                            int(content_count),
                            int(task_runs_count),
                            int(task_messages_count),
                            now,
                        ),
                    )
                    ordinal += 1
                total_content = base_count + int(content_count)
                total_runs = base_runs + int(task_runs_count)
                total_msgs = base_msgs + int(task_messages_count)
                await conn.execute(
                    f"INSERT INTO {CRON_CHUNK_HEADS_TABLE} "
                    "(service_unit_key,tenant_key,source_key,agent_key,"
                    "session_stem,active_generation,chunk_count,"
                    "total_content_count,total_task_runs_count,"
                    "total_task_messages_count,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        *scope_values,
                        stem_key,
                        generation,
                        ordinal,
                        total_content,
                        total_runs,
                        total_msgs,
                        now,
                    ),
                )
                return {
                    "generation": generation,
                    "chunk_count": ordinal,
                    "count": total_content,
                    "task_runs_count": total_runs,
                    "task_messages_count": total_msgs,
                }

            active_gen = _text(head["active_generation"])
            if active_gen != generation:
                raise ValueError("Cron history chunk generation mismatch")
            next_ordinal = int(head["chunk_count"])
            total_content = int(head["total_content_count"])
            total_runs = int(head["total_task_runs_count"])
            total_msgs = int(head["total_task_messages_count"])
            if chunk_id is not None:
                await conn.execute(
                    f"INSERT INTO {CRON_CHUNKS_TABLE} "
                    "(service_unit_key,tenant_key,source_key,agent_key,"
                    "session_stem,generation,ordinal,chunk_id,"
                    "content_count,task_runs_count,task_messages_count,"
                    "created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        *scope_values,
                        stem_key,
                        generation,
                        next_ordinal,
                        chunk_id,
                        int(content_count),
                        int(task_runs_count),
                        int(task_messages_count),
                        now,
                    ),
                )
                next_ordinal += 1
                total_content += int(content_count)
                total_runs += int(task_runs_count)
                total_msgs += int(task_messages_count)
                await conn.execute(
                    f"UPDATE {CRON_CHUNK_HEADS_TABLE} "
                    "SET chunk_count=%s,total_content_count=%s,"
                    "total_task_runs_count=%s,total_task_messages_count=%s,"
                    "updated_at=%s "
                    f"WHERE {_SCOPE_WHERE} AND session_stem=%s",
                    (
                        next_ordinal,
                        total_content,
                        total_runs,
                        total_msgs,
                        now,
                        *scope_values,
                        stem_key,
                    ),
                )
            return {
                "generation": generation,
                "chunk_count": next_ordinal,
                "count": total_content,
                "task_runs_count": total_runs,
                "task_messages_count": total_msgs,
            }

    async def replace_cron_generation(
        self,
        scope_values: tuple[bytes, bytes, bytes, bytes],
        session_stem: str,
        *,
        generation: str,
        chunks: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Atomically switch a Cron session to a fresh rewritten generation."""
        stem_key = _session_stem_bytes(session_stem)
        now = _utc_now()
        total_content = sum(
            int(item.get("content_count") or 0) for item in chunks
        )
        total_runs = sum(
            int(item.get("task_runs_count") or 0) for item in chunks
        )
        total_msgs = sum(
            int(item.get("task_messages_count") or 0) for item in chunks
        )
        async with self.db.transaction() as conn:
            for ordinal, item in enumerate(chunks):
                await conn.execute(
                    f"INSERT INTO {CRON_CHUNKS_TABLE} "
                    "(service_unit_key,tenant_key,source_key,agent_key,"
                    "session_stem,generation,ordinal,chunk_id,"
                    "content_count,task_runs_count,task_messages_count,"
                    "created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        *scope_values,
                        stem_key,
                        generation,
                        ordinal,
                        str(item["id"]),
                        int(item.get("content_count") or 0),
                        int(item.get("task_runs_count") or 0),
                        int(item.get("task_messages_count") or 0),
                        now,
                    ),
                )
            await conn.execute(
                f"INSERT INTO {CRON_CHUNK_HEADS_TABLE} "
                "(service_unit_key,tenant_key,source_key,agent_key,"
                "session_stem,active_generation,chunk_count,"
                "total_content_count,total_task_runs_count,"
                "total_task_messages_count,updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE "
                "active_generation=VALUES(active_generation),"
                "chunk_count=VALUES(chunk_count),"
                "total_content_count=VALUES(total_content_count),"
                "total_task_runs_count=VALUES(total_task_runs_count),"
                "total_task_messages_count=VALUES(total_task_messages_count),"
                "updated_at=VALUES(updated_at)",
                (
                    *scope_values,
                    stem_key,
                    generation,
                    len(chunks),
                    total_content,
                    total_runs,
                    total_msgs,
                    now,
                ),
            )
            # A concurrent reader can still hold a committed Session root
            # referencing the previous immutable generation.
        return {
            "generation": generation,
            "chunk_count": len(chunks),
            "count": total_content,
            "task_runs_count": total_runs,
            "task_messages_count": total_msgs,
        }

    async def clear_tenant_metadata(
        self,
        service_unit_key: bytes,
        tenant_key: bytes,
        source_key: bytes,
    ) -> None:
        async with self.db.transaction() as conn:
            for table in (
                ARCHIVED_TURNS_TABLE,
                ARCHIVE_BOUNDARIES_TABLE,
                CRON_CHUNKS_TABLE,
                CRON_CHUNK_HEADS_TABLE,
            ):
                await conn.execute(
                    f"DELETE FROM {table} WHERE {_SOURCE_WHERE}",
                    (service_unit_key, tenant_key, source_key),
                )


_chunk_metadata_store: ChunkMetadataStore | None = None


def configure_chunk_metadata_store(db: Any) -> ChunkMetadataStore | None:
    global _chunk_metadata_store
    _chunk_metadata_store = ChunkMetadataStore(db) if db is not None else None
    return _chunk_metadata_store


def get_chunk_metadata_store() -> ChunkMetadataStore | None:
    return _chunk_metadata_store


def reset_chunk_metadata_store() -> None:
    global _chunk_metadata_store
    _chunk_metadata_store = None
