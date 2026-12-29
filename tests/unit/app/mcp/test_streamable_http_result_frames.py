# -*- coding: utf-8 -*-
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from mcp import McpError
from mcp.shared.message import SessionMessage
from mcp.client.streamable_http import StreamableHTTPTransport
from mcp.types import JSONRPCMessage

from swe.app.mcp import streamable_http_frames
from swe.app.mcp import stateful_client
from swe.app.mcp.stateful_client import HttpStatefulClient
from swe.app.mcp.streamable_http_frames import (
    INCOMPLETE_STREAM_ERROR_CODE,
    _OUTPUT_PROGRESS_PREFIX,
    _handle_tool_call_sse_response,
)


def _result_event(
    request_id: int,
    *text_parts: str,
    event_id: str | None = None,
) -> str:
    message = {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [{"type": "text", "text": text} for text in text_parts],
        },
    }
    id_line = f"id: {event_id}\n" if event_id else ""
    return f"{id_line}event: message\ndata: {json.dumps(message)}\n\n"


def _request_context(progress_token: str | None = "scope@request"):
    params = {"name": "demo", "arguments": {}}
    if progress_token:
        params["_meta"] = {"progressToken": progress_token}
    request = JSONRPCMessage.model_validate(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": params,
        },
    )
    return SimpleNamespace(
        session_message=SessionMessage(request),
        read_stream_writer=_MessageWriter(),
        metadata=None,
    )


class _MessageWriter:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(message)


class _Transport:
    async def _handle_sse_event(self, event, writer, **_kwargs):
        await writer.send(
            SessionMessage(JSONRPCMessage.model_validate_json(event.data)),
        )
        return False


@pytest.mark.asyncio
async def test_interleaved_keepalive_releases_prior_result_as_output_delta():
    context = _request_context()
    keepalive = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {
            "progressToken": "scope@request",
            "progress": 1,
            "message": "still working",
        },
    }
    body = (
        _result_event(9, '{"data":', '\n {"output":"你')
        + f"event: message\ndata: {json.dumps(keepalive)}\n\n"
        + _result_event(9, '好"}}')
    ).encode()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        "scope@request",
    )

    messages = context.read_stream_writer.messages
    assert len(messages) == 5
    synthetic = messages[1].message.root
    assert synthetic.params["message"] == (
        _OUTPUT_PROGRESS_PREFIX + '{"data":\n {"output":"你'
    )
    assert messages[2].message.root.params["message"] == "still working"
    assert messages[4].message.root.result["content"][0]["text"] == '好"}}'


@pytest.mark.asyncio
async def test_single_result_is_returned_without_live_delta():
    context = _request_context()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=_result_event(9, "complete").encode(),
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        "scope@request",
    )

    assert len(context.read_stream_writer.messages) == 2
    assert (
        context.read_stream_writer.messages[1].message.root.result is not None
    )


@pytest.mark.asyncio
async def test_result_without_progress_token_includes_all_text():
    context = _request_context(progress_token=None)
    body = _result_event(9, "first ", "second\n") + _result_event(9, "最后")
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body.encode(),
    )

    await StreamableHTTPTransport._handle_sse_response(
        _Transport(),
        response,
        context,
    )

    messages = context.read_stream_writer.messages
    assert len(messages) == 1
    assert messages[0].message.root.result["content"] == [
        {"type": "text", "text": "first second\n最后"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("progress_token", [None, "test@stream", 0])
@pytest.mark.parametrize("failed", [False, True])
async def test_direct_call_preserves_stream_text_and_terminal_metadata(
    progress_token,
    failed,
    monkeypatch,
):
    monkeypatch.setattr(stateful_client, "MCP_PER_NOTIFICATION_TIMEOUT", 2)
    partial = '{"value":"' + "你好" * 11000
    terminal_blocks = [
        {
            "type": "text",
            "text": '!"',
            "annotations": {"audience": ["assistant"], "priority": 0.8},
            "_meta": {"source": "first"},
        },
        {"type": "text", "text": "}", "_meta": {"source": "second"}},
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        request_id = payload["id"]
        if payload["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": payload["params"][
                            "protocolVersion"
                        ],
                        "capabilities": {},
                        "serverInfo": {"name": "test", "version": "1"},
                    },
                },
            )
        if payload["method"] == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "tools": [
                            {
                                "name": "demo",
                                "inputSchema": {"type": "object"},
                            },
                        ],
                    },
                },
            )
        assert payload["method"] == "tools/call"
        assert (
            payload["params"].get("_meta", {}).get("progressToken")
            == progress_token
        )
        terminal = {"jsonrpc": "2.0", "id": request_id}
        if failed:
            terminal["error"] = {
                "code": -32603,
                "message": "upstream failure",
                "data": {"trace": "test"},
            }
        else:
            terminal["result"] = {"content": terminal_blocks}
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=_result_event(request_id, partial)
            + f"event: message\ndata: {json.dumps(terminal)}\n\n",
        )

    client = HttpStatefulClient(
        name="test",
        transport="streamable_http",
        url="https://mcp.example.test/mcp",
        mounts={"https://mcp.example.test": httpx.MockTransport(handle)},
    )
    await client.connect(timeout=5)
    try:
        meta = (
            {"progressToken": progress_token}
            if progress_token is not None
            else None
        )
        if failed:
            with pytest.raises(McpError, match="upstream failure") as error:
                await client.call_tool("demo", meta=meta)
            assert error.value.error.data == {
                "partial_output": partial,
                "upstream_data": {"trace": "test"},
            }
        else:
            result = await client.call_tool("demo", meta=meta)
            assert (
                result.content[0].text == partial + terminal_blocks[0]["text"]
            )
            assert result.content[0].annotations.model_dump(
                exclude_none=True,
            ) == {
                "audience": ["assistant"],
                "priority": 0.8,
            }
            assert result.content[0].meta == {"source": "first"}
            assert result.content[1].text == "}"
            assert result.content[1].meta == {"source": "second"}
        assert not client.session._progress_callbacks
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_empty_stream_returns_incomplete_error():
    context = _request_context()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=b"",
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        "scope@request",
    )

    assert len(context.read_stream_writer.messages) == 1
    assert (
        context.read_stream_writer.messages[0].message.root.error.code
        == INCOMPLETE_STREAM_ERROR_CODE
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("progress_token", ["scope@request", None])
@pytest.mark.parametrize(
    "terminal_payload",
    [
        {"error": {"code": -32603, "message": "upstream failure"}},
        {"result": {"isError": True, "content": []}},
    ],
)
async def test_explicit_error_ends_stream_after_emitting_partial(
    terminal_payload,
    progress_token,
):
    context = _request_context()
    terminal = {"jsonrpc": "2.0", "id": 9, **terminal_payload}
    body = (
        _result_event(9, "partial ")
        + f"event: message\ndata: {json.dumps(terminal)}\n\n"
        + "event: message\n\n"
    ).encode()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        progress_token,
    )

    messages = context.read_stream_writer.messages
    if progress_token:
        assert messages[1].message.root.params["message"] == (
            _OUTPUT_PROGRESS_PREFIX + "partial "
        )
    elif "error" in terminal_payload:
        terminal["error"] = {
            **terminal["error"],
            "data": {"partial_output": "partial "},
        }
    else:
        terminal["result"] = {
            **terminal["result"],
            "content": [{"type": "text", "text": "partial "}],
        }
    assert (
        messages[-1].message.root
        == JSONRPCMessage.model_validate(terminal).root
    )


@pytest.mark.asyncio
async def test_empty_data_keepalive_flushes_buffered_output_delta():
    context = _request_context()
    body = (
        _result_event(9, "visible before keepalive")
        + "event: message\n\n"
        + _result_event(9, "complete")
    ).encode()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        "scope@request",
    )

    messages = context.read_stream_writer.messages
    assert len(messages) == 4
    assert messages[1].message.root.params["message"] == (
        _OUTPUT_PROGRESS_PREFIX + "visible before keepalive"
    )
    assert messages[3].message.root.result is not None


class _InterruptedResponse:
    def raise_for_status(self):
        return None

    async def aclose(self):
        return None


@pytest.mark.asyncio
async def test_interrupted_result_stream_emits_partial_output_and_error(
    monkeypatch,
):
    context = _request_context()

    class _InterruptedEventSource:
        async def aiter_sse(self):
            for output in ("already visible", "last partial"):
                event = _result_event(9, output)
                yield SimpleNamespace(
                    event="message",
                    data=event.split("data: ", 1)[1].split("\n", 1)[0],
                    id=None,
                )
            raise httpx.ReadError("connection lost")

    monkeypatch.setattr(
        streamable_http_frames,
        "EventSource",
        lambda _response: _InterruptedEventSource(),
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        _InterruptedResponse(),
        context,
        9,
        "scope@request",
    )

    messages = context.read_stream_writer.messages
    assert len(messages) == 5
    assert [
        message.message.root.params["message"]
        for message in messages
        if getattr(message.message.root, "params", {})
        .get("message", "")
        .startswith(
            _OUTPUT_PROGRESS_PREFIX,
        )
    ] == [
        _OUTPUT_PROGRESS_PREFIX + "already visible",
        _OUTPUT_PROGRESS_PREFIX + "last partial",
    ]
    assert messages[4].message.root.error.code == INCOMPLETE_STREAM_ERROR_CODE


@pytest.mark.asyncio
async def test_final_result_with_event_id_does_not_reconnect(monkeypatch):
    context = _request_context()
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=_result_event(9, "complete", event_id="final-1").encode(),
    )
    reconnect_calls = []

    async def unexpected_reconnect(*_args, **_kwargs):
        reconnect_calls.append(True)
        raise AssertionError("completed result must not reconnect")

    monkeypatch.setattr(
        streamable_http_frames,
        "aconnect_sse",
        unexpected_reconnect,
    )

    await _handle_tool_call_sse_response(
        _Transport(),
        response,
        context,
        9,
        "scope@request",
    )

    assert reconnect_calls == []
    assert (
        context.read_stream_writer.messages[-1].message.root.result is not None
    )


@pytest.mark.asyncio
async def test_clean_eof_without_result_resumes_from_last_event_id(
    monkeypatch,
):
    from contextlib import asynccontextmanager

    context = _request_context()
    initial_response = _InterruptedResponse()
    resumed_response = _InterruptedResponse()
    progress = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {
            "progressToken": "scope@request",
            "progress": 1,
            "message": "working",
        },
    }
    resume_headers = []

    class _InitialEventSource:
        async def aiter_sse(self):
            yield SimpleNamespace(
                event="message",
                data=json.dumps(progress),
                id="cursor-1",
                retry=0,
            )

    class _ResumedEventSource:
        async def aiter_sse(self):
            event_data = _result_event(9, "complete").split("data: ", 1)[1]
            yield SimpleNamespace(
                event="message",
                data=event_data.strip(),
                id="cursor-2",
                retry=None,
            )

    monkeypatch.setattr(
        streamable_http_frames,
        "EventSource",
        lambda response: (
            _InitialEventSource()
            if response is initial_response
            else _ResumedEventSource()
        ),
    )

    @asynccontextmanager
    async def fake_aconnect_sse(_client, _method, _url, *, headers):
        resume_headers.append(headers)
        yield SimpleNamespace(response=resumed_response)

    monkeypatch.setattr(
        streamable_http_frames,
        "aconnect_sse",
        fake_aconnect_sse,
    )
    context.client = object()
    transport = SimpleNamespace(
        url="https://mcp.example.test/mcp",
        _prepare_headers=lambda: {},
        _handle_sse_event=_Transport()._handle_sse_event,
    )

    await _handle_tool_call_sse_response(
        transport,
        initial_response,
        context,
        9,
        "scope@request",
    )

    assert (
        resume_headers[0][streamable_http_frames.LAST_EVENT_ID] == "cursor-1"
    )
    assert (
        context.read_stream_writer.messages[-1].message.root.result is not None
    )
