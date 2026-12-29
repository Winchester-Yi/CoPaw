# -*- coding: utf-8 -*-
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from swe.agents.context_measurement import (
    notify_provider_usage,
    provider_usage_scope,
)
from swe.app.runner.context_usage import (
    CONTEXT_USAGE_STATE_KEY,
    ContextUsageSnapshot,
    capture_context_usage,
)


def _agent(
    *,
    max_input_length: int = 1000,
    prompt_tokens: int | None = None,
    completion_tokens: int = 0,
    reasoning_tokens: int | None = None,
):
    compact = SimpleNamespace(
        lightweight_governance_ratio=0.65,
        memory_compact_ratio=0.80,
        emergency_compact_ratio=0.90,
    )
    agent = SimpleNamespace(
        _resolved_model_slot={"provider_id": "p", "model": "m"},
        _agent_config=SimpleNamespace(
            running=SimpleNamespace(
                max_input_length=max_input_length,
                context_compact=compact,
            ),
        ),
    )
    if prompt_tokens is not None:
        metadata = (
            {
                "total_tokens": prompt_tokens + completion_tokens,
                "completion_tokens_details": {
                    "reasoning_tokens": reasoning_tokens,
                },
            }
            if reasoning_tokens is not None
            else {"total_tokens": prompt_tokens + completion_tokens}
        )
        with provider_usage_scope(agent):
            notify_provider_usage(
                SimpleNamespace(
                    input_tokens=prompt_tokens,
                    output_tokens=completion_tokens,
                    metadata=metadata,
                ),
            )
    return agent


@pytest.mark.asyncio
async def test_returns_none_without_provider_usage_and_never_estimates() -> (
    None
):
    agent = _agent(max_input_length=1000, prompt_tokens=None)
    assert CONTEXT_USAGE_STATE_KEY == "context_usage"
    assert await capture_context_usage(agent) is None


@pytest.mark.asyncio
async def test_snapshot_uses_provider_total_tokens_without_categories() -> (
    None
):
    sampled_at = datetime(2026, 9, 2, tzinfo=timezone.utc)
    agent = _agent(
        max_input_length=1000,
        prompt_tokens=300,
        completion_tokens=120,
    )

    snapshot = await capture_context_usage(agent, sampled_at=sampled_at)

    assert snapshot is not None
    assert snapshot.schema_version == 3
    assert snapshot.used_tokens == 420
    assert snapshot.max_tokens == 1000
    assert snapshot.remaining_tokens == 580
    assert snapshot.usage_ratio == pytest.approx(0.42)
    assert snapshot.status == "normal"
    assert snapshot.as_of == sampled_at
    assert snapshot.measurement["prompt_tokens"] == 300
    assert snapshot.measurement["completion_tokens"] == 120
    assert snapshot.measurement["total_tokens"] == 420


@pytest.mark.asyncio
async def test_overflow_clamps_only_remaining_capacity() -> None:
    agent = _agent(
        max_input_length=100,
        prompt_tokens=90,
        completion_tokens=30,
    )

    snapshot = await capture_context_usage(agent)

    assert snapshot is not None
    assert snapshot.used_tokens == 120
    assert snapshot.max_tokens == 100
    assert snapshot.remaining_tokens == 0
    assert snapshot.usage_ratio == pytest.approx(1.2)
    assert snapshot.status == "overflow"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("used", "status"),
    [
        (64, "normal"),
        (65, "governance"),
        (80, "active"),
        (90, "emergency"),
        (100, "overflow"),
    ],
)
async def test_status_follows_runtime_thresholds(
    used: int,
    status: str,
) -> None:
    snapshot = await capture_context_usage(
        _agent(max_input_length=100, prompt_tokens=used, completion_tokens=0),
    )
    assert snapshot is not None
    assert snapshot.status == status


def test_legacy_persisted_snapshot_remains_readable() -> None:
    legacy_payload = {
        "schema_version": 2,
        "used_tokens": 500,
        "max_tokens": 1000,
        "remaining_tokens": 500,
        "usage_ratio": 0.5,
        "system_context_tokens": 100,
        "tool_definition_tokens": 50,
        "conversation_tokens": 350,
        "governance_threshold_ratio": 0.65,
        "active_threshold_ratio": 0.8,
        "emergency_threshold_ratio": 0.9,
        "status": "normal",
        "estimated": True,
        "source": "estimate",
        "estimated_tokens": 500,
        "as_of": "2026-09-02T08:00:00Z",
    }
    parsed = ContextUsageSnapshot.model_validate(legacy_payload)
    assert parsed.used_tokens == 500
    assert parsed.remaining_tokens == 500
    assert parsed.status == "normal"
