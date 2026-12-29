# -*- coding: utf-8 -*-
"""Support incremental result frames from streamable HTTP MCP tools."""

from __future__ import annotations

import logging
from typing import Any

import anyio
from httpx_sse import EventSource
from httpx_sse import aconnect_sse
from mcp.client.streamable_http import (
    DEFAULT_RECONNECTION_DELAY_MS,
    LAST_EVENT_ID,
    MAX_RECONNECTION_ATTEMPTS,
    StreamableHTTPTransport,
)
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCError, JSONRPCMessage

logger = logging.getLogger(__name__)

_OUTPUT_PROGRESS_PREFIX = "__swe_mcp_output__:"
_RESULT_KEEPALIVE_PREFIX = "__swe_mcp_result_keepalive__"
INCOMPLETE_STREAM_ERROR_CODE = -32098


def _tool_request_details(ctx: Any) -> tuple[Any, str | None] | None:
    request = ctx.session_message.message.root
    if getattr(request, "method", None) != "tools/call":
        return None

    raw_params = getattr(request, "params", {})
    if hasattr(raw_params, "model_dump"):
        params = raw_params.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        params = {}
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return request.id, None
    return request.id, meta.get("progressToken")


def _result_output(message: JSONRPCMessage) -> str | None:
    result = getattr(message.root, "result", None)
    if not isinstance(result, dict):
        return None
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return None
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def _progress_notification(
    progress_token: str,
    message: str,
) -> SessionMessage:
    notification = JSONRPCMessage.model_validate(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": progress_token,
                "progress": 0,
                "message": message,
            },
        },
    )
    return SessionMessage(notification)


def _output_notification(progress_token: str, output: str) -> SessionMessage:
    return _progress_notification(
        progress_token,
        _OUTPUT_PROGRESS_PREFIX + output,
    )


def _result_keepalive_notification(progress_token: str) -> SessionMessage:
    return _progress_notification(progress_token, _RESULT_KEEPALIVE_PREFIX)


def _incomplete_response(request_id: Any) -> SessionMessage:
    return SessionMessage(
        JSONRPCMessage(
            JSONRPCError(
                jsonrpc="2.0",
                id=request_id,
                error={
                    "code": INCOMPLETE_STREAM_ERROR_CODE,
                    "message": "MCP stream ended before its final result",
                },
            ),
        ),
    )


async def _send_nonterminal_result(
    result: JSONRPCMessage,
    progress_token: str | None,
    read_stream_writer: Any,
) -> None:
    output = _result_output(result)
    if output and progress_token:
        await read_stream_writer.send(
            _output_notification(progress_token, output),
        )


async def _send_result_keepalive(
    result: JSONRPCMessage,
    progress_token: str | None,
    read_stream_writer: Any,
) -> None:
    if result is not None and progress_token:
        await read_stream_writer.send(
            _result_keepalive_notification(progress_token),
        )


# pylint: disable=too-many-statements
async def _handle_tool_call_sse_response(
    transport: StreamableHTTPTransport,
    response: Any,
    ctx: Any,
    request_id: Any,
    progress_token: str | None,
) -> None:
    pending_result: JSONRPCMessage | None = None
    last_event_id: str | None = None
    retry_interval_ms: int | None = None
    attempts = 0
    interrupted = False
    first_attempt = True

    async def consume(current_response: Any) -> bool:
        nonlocal last_event_id, retry_interval_ms, pending_result
        async for event in EventSource(current_response).aiter_sse():
            if event.id:
                last_event_id = event.id
            event_retry = getattr(event, "retry", None)
            if event_retry is not None:
                retry_interval_ms = event_retry
            if pending_result is not None:
                await _send_nonterminal_result(
                    pending_result,
                    progress_token,
                    ctx.read_stream_writer,
                )
                pending_result = None

            if event.event != "message" or not event.data:
                callback = getattr(
                    ctx.metadata,
                    "on_resumption_token_update",
                    None,
                )
                if event.id and callback is not None:
                    await callback(event.id)
                continue

            message = JSONRPCMessage.model_validate_json(event.data)
            root = message.root
            result = getattr(root, "result", None)
            if result is not None or isinstance(root, JSONRPCError):
                await _send_result_keepalive(
                    message,
                    progress_token,
                    ctx.read_stream_writer,
                )
                root.id = request_id
                callback = getattr(
                    ctx.metadata,
                    "on_resumption_token_update",
                    None,
                )
                if event.id and callback is not None:
                    await callback(event.id)
                if (
                    isinstance(root, JSONRPCError)
                    or result.get("isError") is True
                ):
                    await ctx.read_stream_writer.send(SessionMessage(message))
                    await current_response.aclose()
                    return True
                pending_result = message
                continue
            complete = await transport._handle_sse_event(
                event,
                ctx.read_stream_writer,
                resumption_callback=getattr(
                    ctx.metadata,
                    "on_resumption_token_update",
                    None,
                ),
            )
            if complete:
                await current_response.aclose()
                return True
        return False

    while True:
        if first_attempt:
            first_attempt = False
            try:
                complete = await consume(response)
                if complete:
                    return
                # A clean EOF with an event ID must follow the SDK resumption
                # path before declaring the result incomplete.
                if pending_result is not None or last_event_id is None:
                    break
            except Exception:
                interrupted = True
                logger.exception(
                    "MCP streamable HTTP tool result stream was interrupted",
                )

        if last_event_id is None or attempts >= MAX_RECONNECTION_ATTEMPTS:
            break
        attempts += 1
        delay_ms = (
            retry_interval_ms
            if retry_interval_ms is not None
            else DEFAULT_RECONNECTION_DELAY_MS
        )
        await anyio.sleep(delay_ms / 1000.0)
        headers = transport._prepare_headers()
        headers[LAST_EVENT_ID] = last_event_id
        try:
            async with aconnect_sse(
                ctx.client,
                "GET",
                transport.url,
                headers=headers,
            ) as resumed:
                resumed.response.raise_for_status()
                previous_pending = pending_result
                complete = await consume(resumed.response)
                if complete:
                    return
                # A resumed stream is complete only if it supplied a new
                # result frame. Otherwise preserve the interrupted state so
                # buffered output is returned as an incomplete result.
                if pending_result is not previous_pending:
                    interrupted = False
                break
        except Exception:
            interrupted = True
            logger.exception("MCP streamable HTTP result resumption failed")
            if attempts >= MAX_RECONNECTION_ATTEMPTS:
                break
            continue

    if interrupted and pending_result is not None:
        await _send_nonterminal_result(
            pending_result,
            progress_token,
            ctx.read_stream_writer,
        )
        pending_result = None
    if pending_result is not None:
        await ctx.read_stream_writer.send(SessionMessage(pending_result))
    else:
        await ctx.read_stream_writer.send(_incomplete_response(request_id))
    await response.aclose()


def install_streamable_http_result_frames() -> None:
    """Patch the SDK handler while retaining its normal initialize behavior."""
    if getattr(StreamableHTTPTransport, "_swe_result_frames_installed", False):
        return

    original = StreamableHTTPTransport._handle_sse_response

    async def handle_sse_response(
        self,
        response,
        ctx,
        is_initialization=False,
    ):
        details = None if is_initialization else _tool_request_details(ctx)
        if details is None:
            return await original(self, response, ctx, is_initialization)

        request_id, progress_token = details
        await _handle_tool_call_sse_response(
            self,
            response,
            ctx,
            request_id,
            progress_token,
        )

    StreamableHTTPTransport._handle_sse_response = handle_sse_response
    StreamableHTTPTransport._swe_result_frames_installed = True
