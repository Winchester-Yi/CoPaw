# -*- coding: utf-8 -*-
"""Capture and restore provider-reported token usage for context occupancy.

Context occupancy relies exclusively on provider-reported model usage (no local
byte/tokenizer estimation and no source distinction).  The effective post-turn
context size uses the last main reasoning call's ``total_tokens``
(``prompt_tokens + completion_tokens``), subtracting ``reasoning_tokens`` when
reported as non-persisted thinking output.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator


def _read_field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _model_identity(agent: Any) -> tuple[str | None, str | None]:
    slot = getattr(agent, "_resolved_model_slot", None) or {}
    provider = getattr(agent, "_resolved_model_provider", None)
    provider_id = (
        slot.get("provider_id")
        if isinstance(slot, dict)
        else getattr(slot, "provider_id", None)
    ) or getattr(provider, "id", None)
    model = (
        slot.get("model")
        if isinstance(slot, dict)
        else getattr(slot, "model", None)
    )
    return (
        str(provider_id) if provider_id else None,
        str(model) if model else None,
    )


def compute_context_tokens(
    *,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    reasoning_tokens: int | None = None,
) -> int:
    """Return effective post-turn context tokens from provider usage.

    Uses ``total_tokens`` (at least ``prompt_tokens + completion_tokens``),
    deducting ``reasoning_tokens`` when reported within ``completion_tokens``
    because reasoning traces are not re-sent as conversation history.
    """
    effective_total = (
        total_tokens
        if type(total_tokens) is int and total_tokens >= prompt_tokens
        else prompt_tokens + completion_tokens
    )
    if (
        type(reasoning_tokens) is int
        and 0 < reasoning_tokens <= completion_tokens
    ):
        return max(prompt_tokens, effective_total - reasoning_tokens)
    return max(prompt_tokens, effective_total)


def _usage_values(usage: Any) -> dict[str, Any] | None:
    prompt = _read_field(usage, "input_tokens")
    completion = _read_field(usage, "output_tokens")
    if type(prompt) is not int or type(completion) is not int:
        return None
    if prompt < 0 or completion < 0:
        return None
    metadata = _read_field(usage, "metadata")
    total = _read_field(metadata, "total_tokens")
    if type(total) is not int or total < prompt or total < completion:
        total = prompt + completion
    prompt_details = _read_field(metadata, "prompt_tokens_details")
    completion_details = _read_field(metadata, "completion_tokens_details")
    cached = _read_field(prompt_details, "cached_tokens")
    reasoning = _read_field(completion_details, "reasoning_tokens")
    system_fingerprint = _read_field(metadata, "system_fingerprint")
    reasoning_int = (
        reasoning if type(reasoning) is int and reasoning >= 0 else None
    )
    context_tokens = compute_context_tokens(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        reasoning_tokens=reasoning_int,
    )
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "context_tokens": context_tokens,
        "cached_tokens": cached if type(cached) is int else None,
        "reasoning_tokens": reasoning_int,
        "system_fingerprint": (
            system_fingerprint if isinstance(system_fingerprint, str) else None
        ),
    }


class _AgentUsageObserver:
    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def record(self, usage: Any) -> None:
        try:
            values = _usage_values(usage)
            if values is None:
                return
            if values["prompt_tokens"] <= 0 and values["total_tokens"] <= 0:
                return
            provider_id, model = _model_identity(self.agent)
            measurement = {
                **values,
                "provider_id": provider_id,
                "model": model,
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            self.agent._provider_usage_measurement = measurement
        except Exception:
            return


_current_usage_observer: ContextVar[_AgentUsageObserver | None] = ContextVar(
    "swe_provider_usage_observer",
    default=None,
)


@contextmanager
def provider_usage_scope(agent: Any) -> Iterator[None]:
    """Capture usage only from main reasoning calls made in this scope."""
    token = _current_usage_observer.set(_AgentUsageObserver(agent))
    try:
        yield
    finally:
        _current_usage_observer.reset(token)


@contextmanager
def suppress_provider_usage() -> Iterator[None]:
    """Exclude auxiliary model calls (e.g. summarization) from main usage."""
    token = _current_usage_observer.set(None)
    try:
        yield
    finally:
        _current_usage_observer.reset(token)


def notify_provider_usage(usage: Any) -> None:
    """Called by the token-usage wrapper after a successful same-attempt call."""
    observer = _current_usage_observer.get()
    if observer is not None:
        observer.record(usage)


def get_provider_usage_measurement(agent: Any) -> dict[str, Any] | None:
    """Return the latest provider-reported usage measurement on the agent."""
    measurement = getattr(agent, "_provider_usage_measurement", None)
    return measurement if isinstance(measurement, dict) else None


def get_measured_context_tokens(agent: Any) -> int | None:
    """Return the latest provider-reported context occupancy in tokens."""
    measurement = get_provider_usage_measurement(agent)
    if measurement is None:
        return None
    context_tokens = measurement.get("context_tokens")
    if type(context_tokens) is int and context_tokens > 0:
        return context_tokens
    prompt = measurement.get("prompt_tokens")
    completion = measurement.get("completion_tokens")
    total = measurement.get("total_tokens")
    reasoning = measurement.get("reasoning_tokens")
    if type(prompt) is int and prompt > 0:
        completion_int = (
            completion if type(completion) is int and completion >= 0 else 0
        )
        total_int = (
            total
            if type(total) is int and total >= prompt
            else prompt + completion_int
        )
        return compute_context_tokens(
            prompt_tokens=prompt,
            completion_tokens=completion_int,
            total_tokens=total_int,
            reasoning_tokens=(
                reasoning
                if type(reasoning) is int and reasoning >= 0
                else None
            ),
        )
    return None


def _normalize_persisted_measurement(
    raw_measurement: dict[str, Any],
) -> dict[str, Any] | None:
    prompt = raw_measurement.get("prompt_tokens")
    if type(prompt) is not int or prompt <= 0:
        return None
    completion = raw_measurement.get("completion_tokens")
    completion_int = (
        completion if type(completion) is int and completion >= 0 else 0
    )
    total = raw_measurement.get("total_tokens")
    total_int = (
        total
        if type(total) is int and total >= prompt
        else prompt + completion_int
    )
    reasoning = raw_measurement.get("reasoning_tokens")
    reasoning_int = (
        reasoning if type(reasoning) is int and reasoning >= 0 else None
    )
    context_tokens = raw_measurement.get("context_tokens")
    if type(context_tokens) is not int or context_tokens <= 0:
        context_tokens = compute_context_tokens(
            prompt_tokens=prompt,
            completion_tokens=completion_int,
            total_tokens=total_int,
            reasoning_tokens=reasoning_int,
        )
    return {
        **raw_measurement,
        "prompt_tokens": prompt,
        "completion_tokens": completion_int,
        "total_tokens": total_int,
        "context_tokens": context_tokens,
        "reasoning_tokens": reasoning_int,
    }


def restore_provider_usage_measurement(
    agent: Any,
    persisted_snapshot: Any,
) -> None:
    """Restore the last persisted provider usage onto a fresh request Agent."""
    if not isinstance(persisted_snapshot, dict):
        return
    raw_measurement = persisted_snapshot.get("measurement")
    if isinstance(raw_measurement, dict):
        normalized = _normalize_persisted_measurement(raw_measurement)
        if normalized is not None:
            agent._provider_usage_measurement = normalized
            return
    used_tokens = persisted_snapshot.get("used_tokens")
    if (
        type(used_tokens) is int
        and used_tokens > 0
        and persisted_snapshot.get("schema_version", 1) >= 3
    ):
        agent._provider_usage_measurement = {
            "prompt_tokens": used_tokens,
            "completion_tokens": 0,
            "total_tokens": used_tokens,
            "context_tokens": used_tokens,
            "cached_tokens": None,
            "reasoning_tokens": None,
            "provider_id": None,
            "model": None,
            "system_fingerprint": None,
            "captured_at": persisted_snapshot.get("as_of"),
        }


def clear_provider_usage_measurement(agent: Any) -> None:
    """Clear cached provider usage after context reset or compaction."""
    if hasattr(agent, "_provider_usage_measurement"):
        agent._provider_usage_measurement = None
