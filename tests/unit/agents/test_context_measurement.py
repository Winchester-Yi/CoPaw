# -*- coding: utf-8 -*-
"""Provider-reported usage tracking for context occupancy and compaction."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from swe.agents.context_measurement import (
    clear_provider_usage_measurement,
    compute_context_tokens,
    get_measured_context_tokens,
    get_provider_usage_measurement,
    notify_provider_usage,
    provider_usage_scope,
    restore_provider_usage_measurement,
    suppress_provider_usage,
)
from swe.app.runner.context_usage import capture_context_usage
from swe.token_usage import model_wrapper


class _Agent:
    def __init__(self, *, max_input_length: int = 1000) -> None:
        self._resolved_model_slot = {"provider_id": "p", "model": "m"}
        self._agent_config = SimpleNamespace(
            running=SimpleNamespace(
                max_input_length=max_input_length,
                context_compact=SimpleNamespace(
                    lightweight_governance_ratio=0.65,
                    memory_compact_ratio=0.80,
                    emergency_compact_ratio=0.90,
                ),
            ),
        )


def test_compute_context_tokens_uses_total_and_deducts_reasoning() -> None:
    assert (
        compute_context_tokens(
            prompt_tokens=600,
            completion_tokens=200,
            total_tokens=800,
            reasoning_tokens=None,
        )
        == 800
    )
    assert (
        compute_context_tokens(
            prompt_tokens=600,
            completion_tokens=200,
            total_tokens=800,
            reasoning_tokens=150,
        )
        == 650
    )
    # Never falls below prompt_tokens even if reasoning_tokens equals completion.
    assert (
        compute_context_tokens(
            prompt_tokens=600,
            completion_tokens=200,
            total_tokens=800,
            reasoning_tokens=200,
        )
        == 600
    )


@pytest.mark.asyncio
async def test_provider_usage_captured_directly_without_local_estimation() -> (
    None
):
    agent = _Agent(max_input_length=1000)
    assert get_measured_context_tokens(agent) is None
    assert await capture_context_usage(agent) is None

    usage = SimpleNamespace(
        input_tokens=600,
        output_tokens=200,
        metadata={
            "total_tokens": 800,
            "prompt_tokens_details": {"cached_tokens": 120},
            "completion_tokens_details": {"reasoning_tokens": 50},
        },
    )
    with provider_usage_scope(agent):
        notify_provider_usage(usage)

    raw_measurement = get_provider_usage_measurement(agent)
    assert isinstance(raw_measurement, dict)
    measurement = dict(raw_measurement)
    assert measurement["prompt_tokens"] == 600
    assert measurement["completion_tokens"] == 200
    assert measurement["total_tokens"] == 800
    assert measurement["reasoning_tokens"] == 50
    assert measurement["context_tokens"] == 750
    assert get_measured_context_tokens(agent) == 750

    snapshot = await capture_context_usage(agent)
    assert snapshot is not None
    assert snapshot.schema_version == 3
    assert snapshot.used_tokens == 750
    assert snapshot.remaining_tokens == 250
    assert snapshot.usage_ratio == pytest.approx(0.75)
    assert snapshot.status == "governance"
    assert snapshot.measurement["prompt_tokens"] == 600
    assert snapshot.measurement["total_tokens"] == 800
    assert snapshot.measurement["context_tokens"] == 750
    dumped = snapshot.model_dump()
    assert "source" not in dumped
    assert "estimated" not in dumped
    assert "estimated_tokens" not in dumped
    assert "system_context_tokens" not in dumped
    assert "tool_definition_tokens" not in dumped
    assert "conversation_tokens" not in dumped


@pytest.mark.asyncio
async def test_provider_usage_restores_across_turns_and_clears() -> None:
    turn1_agent = _Agent(max_input_length=1000)
    with provider_usage_scope(turn1_agent):
        notify_provider_usage(
            SimpleNamespace(
                input_tokens=700,
                output_tokens=100,
                metadata=None,
            ),
        )
    persisted = (await capture_context_usage(turn1_agent)).model_dump(
        mode="json",
    )

    turn2_agent = _Agent(max_input_length=1000)
    assert get_measured_context_tokens(turn2_agent) is None
    restore_provider_usage_measurement(turn2_agent, persisted)
    assert get_measured_context_tokens(turn2_agent) == 800

    clear_provider_usage_measurement(turn2_agent)
    assert get_measured_context_tokens(turn2_agent) is None


def test_provider_usage_outside_main_scope_and_suppressed_is_ignored() -> None:
    agent = _Agent()
    notify_provider_usage(
        SimpleNamespace(input_tokens=333, output_tokens=3, metadata=None),
    )
    assert get_measured_context_tokens(agent) is None

    with provider_usage_scope(agent):
        notify_provider_usage(
            SimpleNamespace(input_tokens=400, output_tokens=50, metadata=None),
        )
        with suppress_provider_usage():
            notify_provider_usage(
                SimpleNamespace(
                    input_tokens=999,
                    output_tokens=1,
                    metadata=None,
                ),
            )
    assert get_measured_context_tokens(agent) == 450


@pytest.mark.asyncio
async def test_stream_wrapper_only_records_same_attempt_usage(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        model_wrapper,
        "get_token_usage_manager",
        lambda: SimpleNamespace(record=AsyncMock()),
    )
    agent = _Agent()

    async def empty_usage_stream():
        yield SimpleNamespace(content="hi", usage=None)

    model = AsyncMock(
        return_value=empty_usage_stream(),
        model_name="m",
        stream=True,
        _last_usage=SimpleNamespace(input_tokens=999, output_tokens=1),
    )
    wrapper = model_wrapper.TokenRecordingModelWrapper("p", model)
    with provider_usage_scope(agent):
        stream = await wrapper([{"role": "user", "content": "hi"}])
        async for _ in stream:
            pass
    # Stale _last_usage from an earlier call must NOT pollute context usage.
    assert get_measured_context_tokens(agent) is None

    async def valid_usage_stream():
        yield SimpleNamespace(
            content="ok",
            usage=SimpleNamespace(input_tokens=200, output_tokens=50),
        )

    model.return_value = valid_usage_stream()
    with provider_usage_scope(agent):
        stream = await wrapper([{"role": "user", "content": "hi"}])
        async for _ in stream:
            pass
    assert get_measured_context_tokens(agent) == 250
