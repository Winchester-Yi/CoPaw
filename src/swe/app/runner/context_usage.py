# -*- coding: utf-8 -*-
"""Persisted Main Agent context occupancy snapshots from provider usage."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ...agents.context_measurement import (
    get_measured_context_tokens,
    get_provider_usage_measurement,
)

CONTEXT_USAGE_STATE_KEY = "context_usage"
CONTEXT_USAGE_INVALID_STATE_KEY = "context_usage_invalid"
CONTEXT_USAGE_SCHEMA_VERSION = 3


class ContextUsageStatus(str, Enum):
    """Runtime-aligned presentation stage for context occupancy."""

    NORMAL = "normal"
    GOVERNANCE = "governance"
    ACTIVE = "active"
    EMERGENCY = "emergency"
    OVERFLOW = "overflow"


class ContextUsageSnapshot(BaseModel):
    """Numeric-only snapshot backed directly by provider-reported usage."""

    # Ignore legacy fields (e.g. estimated/source/category breakdowns) when
    # reading snapshots persisted by earlier versions.
    model_config = ConfigDict(extra="ignore")

    schema_version: int = Field(
        default=CONTEXT_USAGE_SCHEMA_VERSION,
        ge=1,
        le=CONTEXT_USAGE_SCHEMA_VERSION,
    )
    used_tokens: int = Field(ge=0)
    max_tokens: int = Field(gt=0)
    remaining_tokens: int = Field(ge=0)
    usage_ratio: float = Field(ge=0)
    governance_threshold_ratio: float = Field(ge=0, le=1)
    active_threshold_ratio: float = Field(ge=0, le=1)
    emergency_threshold_ratio: float = Field(ge=0, le=1)
    status: ContextUsageStatus
    measurement: dict[str, Any] | None = None
    as_of: datetime


class ContextUsageAvailable(ContextUsageSnapshot):
    """Available API response enriched with request-time staleness."""

    available: Literal[True] = True
    stale: bool = False


class ContextUsageUnavailable(BaseModel):
    """Stable API response for chats without a committed snapshot."""

    model_config = ConfigDict(extra="forbid")

    available: Literal[False] = False


ContextUsageResponse = ContextUsageAvailable | ContextUsageUnavailable


def _status_for_ratio(
    ratio: float,
    *,
    governance_ratio: float,
    active_ratio: float,
    emergency_ratio: float,
) -> ContextUsageStatus:
    if ratio >= 1:
        return ContextUsageStatus.OVERFLOW
    if ratio >= emergency_ratio:
        return ContextUsageStatus.EMERGENCY
    if ratio >= active_ratio:
        return ContextUsageStatus.ACTIVE
    if ratio >= governance_ratio:
        return ContextUsageStatus.GOVERNANCE
    return ContextUsageStatus.NORMAL


def _measurement_payload(
    measurement: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(measurement, dict):
        return None
    keys = (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "context_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "provider_id",
        "model",
        "system_fingerprint",
        "captured_at",
    )
    return {key: measurement.get(key) for key in keys}


async def capture_context_usage(
    agent: Any,
    cleaned_agent_state: dict[str, Any] | None = None,
    *,
    sampled_at: datetime | None = None,
) -> ContextUsageSnapshot | None:
    """Build a persisted context-occupancy snapshot from provider usage only.

    Returns ``None`` when no provider usage was reported (never falls back to
    local byte/token estimation).
    """
    del cleaned_agent_state
    used_tokens = get_measured_context_tokens(agent)
    if used_tokens is None:
        return None
    running = agent._agent_config.running  # pylint: disable=protected-access
    compact = running.context_compact
    max_tokens = int(running.max_input_length)
    measurement = get_provider_usage_measurement(agent)
    usage_ratio = used_tokens / max_tokens
    governance_ratio = float(compact.lightweight_governance_ratio)
    active_ratio = float(compact.memory_compact_ratio)
    emergency_ratio = float(compact.emergency_compact_ratio)

    return ContextUsageSnapshot(
        used_tokens=used_tokens,
        max_tokens=max_tokens,
        remaining_tokens=max(max_tokens - used_tokens, 0),
        usage_ratio=usage_ratio,
        governance_threshold_ratio=governance_ratio,
        active_threshold_ratio=active_ratio,
        emergency_threshold_ratio=emergency_ratio,
        status=_status_for_ratio(
            usage_ratio,
            governance_ratio=governance_ratio,
            active_ratio=active_ratio,
            emergency_ratio=emergency_ratio,
        ),
        measurement=_measurement_payload(measurement),
        as_of=sampled_at or datetime.now(timezone.utc),
    )
