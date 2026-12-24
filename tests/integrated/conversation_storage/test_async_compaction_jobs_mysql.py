# -*- coding: utf-8 -*-
"""Exercise the compaction job CAS against an explicitly provisioned MySQL DB."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from swe.app.runner.async_compaction_jobs import CompactionJobs, JobScope
from swe.database import DatabaseConfig, DatabaseConnection


@pytest.mark.asyncio
async def test_compaction_job_claim_publish_and_fencing_mysql():
    raw = os.environ.get("SWE_COMPACTION_TEST_MYSQL_JSON")
    if not raw:
        pytest.skip(
            "set SWE_COMPACTION_TEST_MYSQL_JSON for a disposable MySQL schema",
        )

    config = DatabaseConfig(**json.loads(raw))
    db = DatabaseConnection(config)
    await db.connect()
    scope = JobScope("test-compaction", "1" * 64, str(uuid4()), 1)
    try:
        migration = (
            Path(__file__).resolve().parents[3]
            / "deploy/migrations/2026_12_23_add_swe_chat_compaction_jobs.sql"
        )
        await db.execute(migration.read_text(encoding="utf-8-sig"))
        jobs = CompactionJobs(db)
        base = SimpleNamespace(revision=0, base_sequence=0)
        next_base = SimpleNamespace(revision=1, base_sequence=8)
        owner = uuid4().hex
        second_owner = uuid4().hex
        first_job = await jobs.claim(scope, base, "provider/A", owner)
        assert first_job
        assert (
            await jobs.claim(scope, base, "provider/B", second_owner) is None
        )
        assert not await jobs.renew(scope, first_job, second_owner)

        await db.execute(
            "UPDATE swe_chat_compaction_jobs SET expires_at=UTC_TIMESTAMP(3) "
            "- INTERVAL 1 SECOND WHERE job_id=%s",
            (first_job,),
        )
        assert not await jobs.renew(scope, first_job, owner)
        assert not await jobs.publish(
            scope,
            first_job,
            owner,
            str(uuid4()),
            (10, 2),
        )
        assert (
            await jobs.claim(scope, base, "provider/B", second_owner) is None
        )

        second_job = await jobs.claim(
            scope,
            next_base,
            "provider/B",
            second_owner,
        )
        assert second_job and second_job != first_job
        assert not await jobs.publish(
            scope,
            first_job,
            owner,
            str(uuid4()),
            (10, 2),
        )
        assert await jobs.renew(scope, second_job, second_owner)
        candidate_id = str(uuid4())
        assert await jobs.publish(
            scope,
            second_job,
            second_owner,
            candidate_id,
            (11, 3),
        )
        row = await jobs.ready(scope)
        assert row["job_id"] == second_job
        assert row["candidate_id"] == candidate_id
        assert row["input_tokens"] == 11
        assert await jobs.finish(scope, second_job, "ready", "consumed")
        assert await jobs.ready(scope) is None
    finally:
        try:
            await db.execute(
                "DELETE FROM swe_chat_compaction_jobs WHERE chat_id=%s",
                (scope.chat_id,),
            )
        finally:
            await db.close()
