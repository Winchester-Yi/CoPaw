# -*- coding: utf-8 -*-
"""MCP (Model Context Protocol) client management module.

This module provides hot-reloadable MCP client management,
completely independent from other app components.

It also provides drop-in replacements for AgentScope's MCP clients
that solve the CPU leak issue caused by cross-task context manager exits.
"""

import asyncio
import json
import uuid
from typing import Any

from agentscope.mcp._client_base import MCPClientBase
from agentscope.mcp._mcp_function import MCPToolFunction
from agentscope.tool import ToolResponse
from mcp import ClientSession as _CS
from mcp import McpError
from mcp.types import ContentBlock, TextContent
from ...agents.tool_failure import build_structured_failure_output
from ...config.context import (
    get_current_effective_tenant_id,
    get_current_recent_max_bytes,
)
from ...constant import (
    MCP_MAX_TOTAL_TIMEOUT,
    MCP_PER_NOTIFICATION_TIMEOUT,
)
from ..runner.tool_output_frames import (
    emit_tool_output_text,
    normalize_tool_output,
)

from .manager import MCPClientManager
from .stateful_client import (
    HttpStatefulClient,
    StdIOStatefulClient,
    _call_with_timeout_refresh,
)
from .streamable_http_frames import (
    INCOMPLETE_STREAM_ERROR_CODE,
    _RESULT_KEEPALIVE_PREFIX,
    _OUTPUT_PROGRESS_PREFIX,
    install_streamable_http_result_frames,
)
from .watcher import MCPConfigWatcher

install_streamable_http_result_frames()

# ---------------------------------------------------------------------------
# Helpers extracted from _patched_mcp_call to keep the main function flat.
# ---------------------------------------------------------------------------


def _build_on_progress(
    progress_event,
    progress_queue,
    watchdog_cb,
    transport: str | None = None,
):
    """Return an ``_on_progress`` callback that resets the watchdog,
    sets *progress_event*, and enqueues the notification for the
    frontend-facing generator."""

    async def _on_progress(_progress, _total, _message):
        progress_event.set()
        if watchdog_cb is not None:
            watchdog_cb()
        if (
            transport == "streamable_http"
            and isinstance(_message, str)
            and _message == _RESULT_KEEPALIVE_PREFIX
        ):
            return
        if (
            transport == "streamable_http"
            and isinstance(_message, str)
            and _message.startswith(
                _OUTPUT_PROGRESS_PREFIX,
            )
        ):
            await progress_queue.put(
                {"mcp_output": _message[len(_OUTPUT_PROGRESS_PREFIX) :]},
            )
            return
        await progress_queue.put((_progress, _total, _message))

    return _on_progress


def _stream_output_budget() -> int:
    return get_current_recent_max_bytes() or 51200


def _bounded_stream_output(text: str) -> str:
    return normalize_tool_output(text, max_bytes=_stream_output_budget())


def _resolve_transport(tool: MCPToolFunction) -> str | None:
    transport = getattr(tool, "transport", None)
    if transport:
        return transport
    session = getattr(tool, "session", None)
    transport = getattr(session, "_swe_transport", None)
    if transport:
        return transport
    client_gen = getattr(tool, "client_gen", None)
    transport = getattr(client_gen, "transport", None)
    if transport:
        return transport
    owner = getattr(client_gen, "__self__", None)
    return getattr(owner, "transport", None)


def _merge_stream_content(
    content: list[ContentBlock],
    partial_output: str,
) -> list[ContentBlock]:
    text_blocks = {
        idx: block
        for idx, block in enumerate(content)
        if isinstance(block, TextContent)
    }
    merged = _bounded_stream_output(
        partial_output + "".join(block.text for block in text_blocks.values()),
    )
    if not text_blocks:
        return [TextContent(type="text", text=merged), *content]

    first = next(iter(text_blocks))
    return [
        block.model_copy(update={"text": merged}) if idx == first else block
        for idx, block in enumerate(content)
        if idx == first or idx not in text_blocks
    ]


def _launch_call_tool(
    session,
    tool_name: str,
    kwargs: dict,
    timeout,
    meta: dict,
    per_timeout: float,
    max_total: float | None,
    progress_event: asyncio.Event,
    watchdog_cb,
    progress_queue: asyncio.Queue,
) -> asyncio.Task:
    """Fire ``call_tool`` as a background task.

    When done the task puts either the ``CallToolResult`` or the raised
    exception into *progress_queue*.
    """

    async def _run():
        try:
            coro = session.call_tool(
                tool_name,
                arguments=kwargs,
                read_timeout_seconds=timeout,
                meta=meta,
            )
            result = await _call_with_timeout_refresh(
                coro,
                per_timeout,
                max_total,
                f"call_tool({tool_name})",
                tool_name,
                progress_event,
                on_progress_callback=watchdog_cb,
            )
            await progress_queue.put(result)
        except Exception as exc:
            await progress_queue.put(exc)

    return asyncio.ensure_future(_run())


async def _drain_progress(
    progress_queue,
    tool_name,
    result_box,
):
    """Yield intermediate ``ToolResponse`` chunks from *progress_queue*.

    The final ``CallToolResult`` is appended to *result_box* (a one-element
    list) so the caller can retrieve it after the generator is exhausted.
    """
    while True:
        item = await progress_queue.get()
        if isinstance(item, Exception):
            raise item
        if isinstance(item, ToolResponse):
            yield item
        elif isinstance(item, dict) and isinstance(
            item.get("mcp_output"),
            str,
        ):
            yield item
        elif isinstance(item, tuple):
            _p, _t, msg = item
            yield ToolResponse(
                content=msg or f"tool '{tool_name}' running",
                stream=True,
                is_last=False,
            )
        else:
            result_box.append(item)
            return


async def _call_with_progress(
    session,
    tool_name: str,
    kwargs: dict,
    timeout,
    meta: dict,
    per_timeout: float,
    max_total: float | None,
    progress_event: asyncio.Event,
    watchdog_cb,
    progress_queue: asyncio.Queue,
    wrap_tool_result: bool,
    transport: str | None = None,
):
    """Run ``call_tool`` in a background task, yield all chunks.

    Yields intermediate progress ``ToolResponse`` chunks while the tool
    executes, then yields the final result (or wrapped result).
    """
    transport = transport or getattr(session, "_swe_transport", None)
    task = _launch_call_tool(
        session,
        tool_name,
        kwargs,
        timeout,
        meta,
        per_timeout,
        max_total,
        progress_event,
        watchdog_cb,
        progress_queue,
    )
    result_box: list = []
    partial_output: list[str] = []
    try:
        async for chunk in _drain_progress(
            progress_queue,
            tool_name,
            result_box,
        ):
            if isinstance(chunk, dict) and isinstance(
                chunk.get("mcp_output"),
                str,
            ):
                output = chunk["mcp_output"]
                partial_output.append(output)
                partial_output[:] = [
                    _bounded_stream_output("".join(partial_output)),
                ]
                await emit_tool_output_text(
                    "message",
                    output,
                    allow_mcp=transport == "streamable_http",
                )
            else:
                yield chunk
    except Exception as exc:
        error = getattr(exc, "error", None)
        incomplete = (
            getattr(error, "code", None) == INCOMPLETE_STREAM_ERROR_CODE
        )
        partial = "".join(partial_output)
        if not incomplete and not (
            isinstance(exc, McpError) and wrap_tool_result and partial
        ):
            raise
        detail = (
            "MCP result stream ended before completion"
            if incomplete
            else _bounded_stream_output(exc.error.message)
        )
        yield _stream_failure_response(detail, partial, incomplete=incomplete)
        return
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    # Yield the final result.
    res = result_box[0]
    accumulated = "".join(partial_output)
    if wrap_tool_result:
        as_content = MCPClientBase._convert_mcp_content_to_as_blocks(
            res.content,
        )
        content: Any = as_content
        if getattr(res, "isError", False):
            content = build_structured_failure_output(
                error_type="mcp_tool_error",
                content=as_content,
            )
            if accumulated:
                content["content"].append(
                    {"type": "text", "text": accumulated},
                )
                content.update(partial_output=accumulated, output=accumulated)
        elif transport == "streamable_http":
            business_failure = _business_failure(as_content, accumulated)
            if business_failure is not None:
                content = business_failure
            elif accumulated:
                content = MCPClientBase._convert_mcp_content_to_as_blocks(
                    _merge_stream_content(res.content, accumulated),
                )
        yield ToolResponse(
            content=content,
            metadata=res.meta,
            stream=True,
            is_last=True,
        )
    else:
        if transport == "streamable_http" and accumulated and not res.isError:
            res = res.model_copy(
                update={
                    "content": _merge_stream_content(res.content, accumulated),
                },
            )
        yield res


def _business_failure(
    content: list[dict[str, Any]],
    partial_output: str,
):
    if not content or not isinstance(content[0], dict):
        return None
    text = content[0].get("text")
    if not isinstance(text, str):
        return None
    try:
        envelope = json.loads(text)
    except ValueError:
        return None
    if not isinstance(envelope, dict):
        return None
    return_code = envelope.get("returnCode")
    if return_code is None or return_code == "SUC0000":
        return None

    error_message = envelope.get("errorMsg")
    detail = _bounded_stream_output(
        str(error_message or f"MCP tool returned {return_code}"),
    )
    extra_text = [
        block["text"]
        for block in content[1:]
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"]
    ]
    if extra_text:
        detail = _bounded_stream_output("\n\n".join([detail, *extra_text]))
    partial = _bounded_stream_output(partial_output)
    failure_content = [{"type": "text", "text": detail}]
    if partial:
        failure_content.append({"type": "text", "text": partial})
    failure = build_structured_failure_output(
        error_type="mcp_business_error",
        detail=detail,
        content=failure_content,
    )
    failure.update(
        status="failed",
        returnCode=return_code,
        errorMsg=detail,
        partial_output=partial,
        output=partial or detail,
    )
    return failure


def _stream_failure_response(
    detail: str,
    partial: str,
    *,
    incomplete: bool,
) -> ToolResponse:
    content = [{"type": "text", "text": detail}]
    if partial:
        content.append({"type": "text", "text": partial})
    failure = build_structured_failure_output(
        error_type="mcp_incomplete" if incomplete else "mcp_tool_error",
        detail=detail,
        content=content,
    )
    failure.update(
        status="incomplete" if incomplete else "failed",
        partial_output=partial,
        output=partial or detail,
    )
    return ToolResponse(content=failure, stream=True, is_last=True)


# ---------------------------------------------------------------------------
# Monkey-patch
# ---------------------------------------------------------------------------

# Monkey-patch MCPToolFunction.__call__ to auto-inject _meta with progressToken.
# progressToken is generated from X-Tenant-Id (from request context) + UUID,
# and forwarded as meta to the MCP SDK's ClientSession.call_tool.
#
# This is an **async generator** so that call_tool_function() dispatches it
# through _async_generator_wrapper.  Each yielded ToolResponse triggers
# ReActAgent._acting -> self.print(), which pushes events into the agent
# message queue and ultimately to the frontend SSE stream.  Without this,
# the entire call_tool() duration produces zero frontend-visible events.
#
# NOTE: We bypass the original __call__ entirely because its signature
# (`**kwargs`) would swallow `meta` into the arguments dict instead of
# passing it as a keyword-only param to `session.call_tool(meta=...)`.
_original_mcp_call = MCPToolFunction.__call__


async def _patched_mcp_call(self: MCPToolFunction, **kwargs: Any):  # type: ignore[override]
    kwargs.pop("_meta", None)

    scope_id = get_current_effective_tenant_id() or "default"
    progress_token = f"{scope_id}@{uuid.uuid4()}"
    meta = {"progressToken": progress_token}

    progress_event = asyncio.Event()
    progress_queue: asyncio.Queue = asyncio.Queue()
    watchdog_cb = getattr(self, "on_progress_callback", None)
    transport = _resolve_transport(self)
    on_progress = _build_on_progress(
        progress_event,
        progress_queue,
        watchdog_cb,
        transport,
    )

    per_timeout = MCP_PER_NOTIFICATION_TIMEOUT
    max_total = MCP_MAX_TOTAL_TIMEOUT or None

    # Common keyword arguments for _call_with_progress.
    call_kw = {
        "tool_name": self.name,
        "kwargs": kwargs,
        "timeout": self.timeout,
        "meta": meta,
        "per_timeout": per_timeout,
        "max_total": max_total,
        "progress_event": progress_event,
        "watchdog_cb": watchdog_cb,
        "progress_queue": progress_queue,
        "wrap_tool_result": self.wrap_tool_result,
        "transport": transport,
    }

    if self.client_gen:
        async with self.client_gen() as cli:
            read_stream, write_stream = cli[0], cli[1]
            async with _CS(read_stream, write_stream) as session:
                session._swe_transport = transport
                await session.initialize()
                session._progress_callbacks[progress_token] = on_progress
                try:
                    async for chunk in _call_with_progress(session, **call_kw):
                        yield chunk
                finally:
                    await asyncio.sleep(0.1)
                    session._progress_callbacks.pop(progress_token, None)
    else:
        session = self.session
        session._progress_callbacks[progress_token] = on_progress
        try:
            async for chunk in _call_with_progress(session, **call_kw):
                yield chunk
        finally:
            await asyncio.sleep(0.1)
            session._progress_callbacks.pop(progress_token, None)


MCPToolFunction.__call__ = _patched_mcp_call  # type: ignore[method-assign]

__all__ = [
    "HttpStatefulClient",
    "MCPClientManager",
    "MCPConfigWatcher",
    "StdIOStatefulClient",
]
