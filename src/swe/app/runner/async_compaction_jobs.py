# -*- coding: utf-8 -*-
"""Durable ownership of one asynchronous compaction job per Chat epoch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from ...agents.memory.compaction_install import Prefix


@dataclass(frozen=True)
class JobScope:
    tenant: str
    workspace: str
    chat_id: str
    epoch: int

    @property
    def values(self) -> tuple:
        return self.tenant, self.workspace, self.chat_id, self.epoch


WHERE_SCOPE = "tenant_id=%s AND workspace_id=%s AND chat_id=%s AND epoch=%s"
TABLE = "swe_chat_compaction_jobs"


class CompactionJobs:
    def __init__(self, db):
        self.db = db

    async def ready(self, scope: JobScope):
        return await self.db.fetch_one(
            f"SELECT * FROM {TABLE} WHERE {WHERE_SCOPE} AND state='ready'",
            scope.values,
        )

    async def claim(
        self,
        scope: JobScope,
        prefix: Prefix,
        model: str,
        owner: str,
    ):
        """Caller holds the Chat lock and has verified the authoritative base."""
        job_id = uuid4().hex
        version = (prefix.revision, prefix.base_sequence)
        async with self.db.transaction() as connection:
            row = await connection.fetch_one(
                f"SELECT base_revision, base_sequence FROM {TABLE} WHERE {WHERE_SCOPE} FOR UPDATE",
                scope.values,
            )
            payload = (*version, job_id, owner, model)
            if row is None:
                await connection.execute(
                    f"""INSERT INTO {TABLE}
                        (tenant_id, workspace_id, chat_id, epoch,
                         base_revision, base_sequence, job_id, owner, model,
                         state, expires_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'running',
                                UTC_TIMESTAMP(3) + INTERVAL 30 SECOND)""",
                    (*scope.values, *payload),
                )
            elif version > (row["base_revision"], row["base_sequence"]):
                await connection.execute(
                    f"""UPDATE {TABLE}
                        SET base_revision=%s, base_sequence=%s, job_id=%s,
                            owner=%s, model=%s, state='running', candidate_id=NULL,
                            input_tokens=NULL, output_tokens=NULL,
                            expires_at=UTC_TIMESTAMP(3) + INTERVAL 30 SECOND
                        WHERE {WHERE_SCOPE}""",
                    (*payload, *scope.values),
                )
            else:
                return None
            await connection.execute(
                f"""DELETE FROM {TABLE}
                    WHERE tenant_id=%s AND workspace_id=%s AND chat_id=%s
                      AND epoch<%s LIMIT 32""",
                scope.values,
            )
        return job_id

    async def renew(self, scope, job_id, owner):
        return await self.db.execute(
            f"""UPDATE {TABLE} SET expires_at=UTC_TIMESTAMP(3) + INTERVAL 30 SECOND
                WHERE {WHERE_SCOPE} AND job_id=%s AND owner=%s AND state='running'
                  AND expires_at>UTC_TIMESTAMP(3)""",
            (*scope.values, job_id, owner),
        )

    async def publish(self, scope, job_id, owner, candidate_id, usage):
        return await self.db.execute(
            f"""UPDATE {TABLE} SET state='ready', candidate_id=%s,
                      input_tokens=%s, output_tokens=%s
                WHERE {WHERE_SCOPE} AND job_id=%s AND owner=%s AND state='running'
                  AND expires_at>UTC_TIMESTAMP(3)""",
            (candidate_id, *usage, *scope.values, job_id, owner),
        )

    async def finish(self, scope, job_id, original_state, state):
        return await self.db.execute(
            f"UPDATE {TABLE} SET state=%s WHERE {WHERE_SCOPE} AND job_id=%s AND state=%s",
            (state, *scope.values, job_id, original_state),
        )
