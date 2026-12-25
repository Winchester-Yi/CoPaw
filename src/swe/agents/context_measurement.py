"""Calibrate byte-based context estimates with provider-reported usage.

The provider's ``prompt_tokens`` is the only measured input value.  A
measurement is paired with the estimate made for the same request and can be
reused on a later turn only while the model, prompt, tools, summary prefix and
message prefix are unchanged and only append-only growth happened.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Iterator


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8"),
    ).hexdigest()


def _read_field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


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
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached if type(cached) is int else None,
        "reasoning_tokens": reasoning if type(reasoning) is int else None,
        "system_fingerprint": (
            system_fingerprint
            if isinstance(system_fingerprint, str)
            else None
        ),
    }


def _model_key(agent: Any) -> str:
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
    if provider_id and model:
        return f"{provider_id}/{model}"
    return "unknown"


async def _anchor_material(agent: Any) -> dict[str, Any]:
    memory = agent.memory
    full = await memory.get_memory(prepend_summary=True)
    live = await memory.get_memory(prepend_summary=False)
    prefix_count = max(len(full) - len(live), 0)
    prefix = full[:prefix_count]
    live_dicts = [message.to_dict() for message in live]
    prefix_dicts = [message.to_dict() for message in prefix]
    schemas = []
    toolkit = getattr(agent, "toolkit", None)
    getter = getattr(toolkit, "get_json_schemas", None)
    if callable(getter):
        schemas = getter()
    return {
        "model_key": _model_key(agent),
        "summary_sha256": _digest(memory.get_compressed_summary() or ""),
        "system_prompt_sha256": _digest(agent.sys_prompt or ""),
        "tools_sha256": _digest(schemas or []),
        "prefix_sha256": _digest(prefix_dicts),
        "message_count": len(live_dicts),
        "message_prefix_sha256": _digest(live_dicts),
        "_live_dicts": live_dicts,
    }


async def capture_provider_usage_anchor(agent: Any) -> None:
    """Freeze the E0 estimate and the identity material before a main call."""
    try:
        fields = await _anchor_material(agent)
        from ..app.runner.context_usage import estimate_context_usage_parts

        parts = await estimate_context_usage_parts(agent, agent.state_dict())
        fields = dict(fields)
        fields.pop("_live_dicts", None)
        fields["estimated_at_call"] = int(parts["used_tokens"])
        agent._provider_usage_pending_anchor = fields
    except Exception:
        agent._provider_usage_pending_anchor = None


class _AgentUsageObserver:
    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def record(self, usage: Any) -> None:
        try:
            agent = self.agent
            anchor = getattr(agent, "_provider_usage_pending_anchor", None)
            if not isinstance(anchor, dict):
                return
            values = _usage_values(usage)
            if values is None:
                return
            if values["prompt_tokens"] <= 0:
                return
            measurement = {
                **anchor,
                **values,
                "provider_id": anchor.get("model_key", "unknown").partition("/")[0],
                "model": anchor.get("model_key", "unknown").partition("/")[2],
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            agent._provider_usage_measurement = measurement
        except Exception:
            return
        finally:
            try:
                self.agent._provider_usage_pending_anchor = None
            except Exception:
                pass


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


def notify_provider_usage(usage: Any) -> None:
    """Called by the token-usage wrapper after a successful model call."""
    observer = _current_usage_observer.get()
    if observer is not None:
        observer.record(usage)


async def anchor_matches(agent: Any, measurement: dict[str, Any]) -> bool:
    try:
        current = await _anchor_material(agent)
    except Exception:
        return False
    for key in (
        "model_key",
        "summary_sha256",
        "system_prompt_sha256",
        "tools_sha256",
        "prefix_sha256",
    ):
        if current.get(key) != measurement.get(key):
            return False
    count = measurement.get("message_count")
    if type(count) is not int or count < 0:
        return False
    live = current.get("_live_dicts") or []
    if len(live) < count:
        return False
    return _digest(live[:count]) == measurement.get("message_prefix_sha256")


async def calibrated_context_tokens(
    agent: Any,
    estimated_tokens: int,
) -> int | None:
    """Return the anchored projection, or None when calibration is unsafe."""
    config = getattr(getattr(agent, "_agent_config", None), "running", None)
    compact = getattr(config, "context_compact", None)
    if not getattr(compact, "provider_usage_enabled", False):
        return None
    measurement = getattr(agent, "_provider_usage_measurement", None)
    if not isinstance(measurement, dict):
        return None
    if not await anchor_matches(agent, measurement):
        return None
    prompt = measurement.get("prompt_tokens")
    estimated_at_call = measurement.get("estimated_at_call")
    if type(prompt) is not int or prompt <= 0:
        return None
    if type(estimated_at_call) is not int or estimated_at_call < 0:
        return None
    return max(
        estimated_tokens,
        prompt + max(0, estimated_tokens - estimated_at_call),
    )
