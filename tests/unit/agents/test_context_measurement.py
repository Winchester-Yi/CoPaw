# -*- coding: utf-8 -*-
"""Provider usage anchor calibration for context occupancy."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from swe.agents.context_measurement import (
    calibrated_context_tokens,
    capture_provider_usage_anchor,
    notify_provider_usage,
    provider_usage_scope,
)
from swe.app.runner.context_usage import (
    capture_context_usage,
    estimate_context_usage_parts,
)


class _Message:
    def __init__(self, message_id: str, content: str) -> None:
        self.id = message_id
        self.content = content

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "role": "user",
            "name": "user",
            "content": self.content,
        }


class _Memory:
    def __init__(self, messages: list[_Message]) -> None:
        self.live = list(messages)
        self.summary = ""

    async def get_memory(self, *, prepend_summary: bool = True) -> list[_Message]:
        return list(self.live)

    def get_compressed_summary(self) -> str:
        return self.summary


class _Toolkit:
    def get_json_schemas(self) -> list[dict]:
        return []


class _Agent:
    def __init__(self, messages: list[_Message]) -> None:
        self.sys_prompt = "sys"
        self.toolkit = _Toolkit()
        self.memory = _Memory(messages)
        self._resolved_model_slot = {"provider_id": "p", "model": "m"}
        self._agent_config = SimpleNamespace(
            running=SimpleNamespace(
                max_input_length=1000,
                context_compact=SimpleNamespace(
                    provider_usage_enabled=True,
                    lightweight_governance_ratio=0.65,
                    memory_compact_ratio=0.80,
                    emergency_compact_ratio=0.90,
                ),
            ),
        )

    def state_dict(self) -> dict:
        return {
            "memory": {
                "content": [[message.to_dict(), []] for message in self.memory.live],
            },
        }


class _CountingCounter:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def count(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        text: str | None = None,
        **kwargs,
    ) -> int:
        self.calls.append(
            {"messages": messages, "tools": tools, "text": text},
        )
        total = 0
        if text is not None:
            total += len(text)
        total += sum(
            len(json.dumps(message, sort_keys=True)) for message in messages
        )
        if tools is not None:
            total += len(json.dumps(tools, sort_keys=True))
        return total


@pytest.fixture
def counter(monkeypatch) -> _CountingCounter:
    value = _CountingCounter()
    monkeypatch.setattr(
        "swe.app.runner.context_usage.get_swe_token_counter",
        lambda _config: value,
    )
    return value


@pytest.mark.asyncio
async def test_provider_usage_anchor_calibrates_with_estimate_delta(counter):
    agent = _Agent([_Message("m1", "first")])
    await capture_provider_usage_anchor(agent)
    anchor = agent._provider_usage_pending_anchor
    assert isinstance(anchor, dict)
    assert anchor["model_key"] == "p/m"
    assert anchor["message_count"] == 1
    estimated_at_call = anchor["estimated_at_call"]

    usage = SimpleNamespace(
        input_tokens=333,
        output_tokens=3,
        metadata={
            "total_tokens": 336,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
    )
    with provider_usage_scope(agent):
        notify_provider_usage(usage)
    measurement = agent._provider_usage_measurement
    assert measurement["prompt_tokens"] == 333
    assert measurement["completion_tokens"] == 3
    assert measurement["total_tokens"] == 336
    assert measurement["cached_tokens"] == 0
    assert measurement["reasoning_tokens"] == 2
    assert measurement["estimated_at_call"] == estimated_at_call

    agent.memory.live.append(_Message("m2", "appended"))
    estimate_now = (
        await estimate_context_usage_parts(agent, agent.state_dict())
    )["used_tokens"]
    assert estimate_now > estimated_at_call
    calibrated = await calibrated_context_tokens(agent, estimate_now)
    assert calibrated == max(
        estimate_now,
        333 + max(0, estimate_now - estimated_at_call),
    )

    snapshot = await capture_context_usage(agent, agent.state_dict())
    assert snapshot.used_tokens == calibrated
    assert snapshot.source == "provider_calibrated"
    assert snapshot.estimated_tokens == estimate_now
    assert snapshot.measurement["prompt_tokens"] == 333
    assert snapshot.measurement["anchor_applied"] is True
    assert snapshot.estimated is True


@pytest.mark.asyncio
async def test_provider_usage_anchor_invalidates_on_model_prefix_or_summary_change(
    counter,
):
    agent = _Agent([_Message("m1", "first")])
    await capture_provider_usage_anchor(agent)
    with provider_usage_scope(agent):
        notify_provider_usage(
            SimpleNamespace(input_tokens=333, output_tokens=3, metadata=None),
        )
    estimate = (await estimate_context_usage_parts(agent, agent.state_dict()))[
        "used_tokens"
    ]
    assert await calibrated_context_tokens(agent, estimate) is not None

    agent._resolved_model_slot = {"provider_id": "p", "model": "other"}
    assert await calibrated_context_tokens(agent, estimate) is None
    agent._resolved_model_slot = {"provider_id": "p", "model": "m"}

    agent.memory.live[0].content = "rewritten"
    assert await calibrated_context_tokens(agent, estimate) is None
    agent.memory.live[0].content = "first"

    agent.memory.summary = "changed"
    assert await calibrated_context_tokens(agent, estimate) is None


@pytest.mark.asyncio
async def test_anchor_can_grow_with_new_messages_but_not_shrink(counter):
    agent = _Agent([_Message("m1", "first")])
    await capture_provider_usage_anchor(agent)
    with provider_usage_scope(agent):
        notify_provider_usage(
            SimpleNamespace(input_tokens=333, output_tokens=3, metadata=None),
        )
    estimate = (await estimate_context_usage_parts(agent, agent.state_dict()))[
        "used_tokens"
    ]
    # The provider measurement is a floor; it never lowers the projection.
    shrunk = estimate - 100
    assert await calibrated_context_tokens(agent, shrunk) == max(
        shrunk,
        333,
    )


@pytest.mark.asyncio
async def test_calibration_is_disabled_by_switch_but_measurement_is_recorded(
    counter,
):
    agent = _Agent([_Message("m1", "first")])
    await capture_provider_usage_anchor(agent)
    with provider_usage_scope(agent):
        notify_provider_usage(
            SimpleNamespace(input_tokens=333, output_tokens=3, metadata=None),
        )
    agent._agent_config.running.context_compact.provider_usage_enabled = False
    estimate = (await estimate_context_usage_parts(agent, agent.state_dict()))[
        "used_tokens"
    ]
    assert await calibrated_context_tokens(agent, estimate) is None
    snapshot = await capture_context_usage(agent, agent.state_dict())
    assert snapshot.used_tokens == estimate
    assert snapshot.source == "estimate"
    assert snapshot.measurement["prompt_tokens"] == 333
    assert snapshot.measurement["anchor_applied"] is False


@pytest.mark.asyncio
async def test_provider_usage_outside_main_scope_is_ignored(counter):
    agent = _Agent([_Message("m1", "first")])
    await capture_provider_usage_anchor(agent)
    notify_provider_usage(
        SimpleNamespace(input_tokens=333, output_tokens=3, metadata=None),
    )
    assert not hasattr(agent, "_provider_usage_measurement")


@pytest.mark.asyncio
async def test_legacy_projected_tokens_include_tool_definitions(counter):
    from swe.agents.hooks.memory_compaction import MemoryCompactionHook

    tools = [{"name": "tool"}]
    value = await MemoryCompactionHook._count_projected_tokens(
        counter,
        [],
        "sys",
        tools,
    )
    assert any(call["tools"] == tools for call in counter.calls)
    assert value > len("sys")
