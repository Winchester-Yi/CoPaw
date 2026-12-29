# -*- coding: utf-8 -*-
"""MCP progress token scope namespace regression tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from swe.app import mcp as app_mcp
from swe.config.context import tenant_context


@pytest.mark.asyncio
async def test_patched_mcp_call_namespaces_progress_tokens_by_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """相同 runtime 对象在不同 scope 下也必须生成不同 progress namespace。"""
    captured_tokens: list[str] = []

    async def _fake_call_with_progress(
        _session,
        *,
        meta,
        **_kwargs,
    ):
        captured_tokens.append(meta["progressToken"])
        yield SimpleNamespace(content="done", metadata=meta, is_last=True)

    token_values = iter(["uuid-a", "uuid-b"])
    fake_tool = SimpleNamespace(
        name="demo-tool",
        timeout=5.0,
        wrap_tool_result=False,
        client_gen=None,
        session=SimpleNamespace(_progress_callbacks={}),
    )

    monkeypatch.setattr(
        app_mcp,
        "_call_with_progress",
        _fake_call_with_progress,
    )
    monkeypatch.setattr(
        app_mcp.uuid,
        "uuid4",
        lambda: next(token_values),
    )

    with tenant_context(tenant_id="tenant-a", source_id="source-a"):
        async for _chunk in app_mcp._patched_mcp_call(fake_tool, value=1):
            pass

    with tenant_context(tenant_id="tenant-a", source_id="source-b"):
        async for _chunk in app_mcp._patched_mcp_call(fake_tool, value=1):
            pass

    assert captured_tokens == [
        "dGVuYW50LWE.c291cmNlLWE@uuid-a",
        "dGVuYW50LWE.c291cmNlLWI@uuid-b",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", ["", "partial "])
async def test_call_with_progress_wraps_mcp_error_as_structured_failure(
    monkeypatch: pytest.MonkeyPatch,
    partial: str,
) -> None:
    from mcp.types import TextContent

    async def _fake_drain_progress(_queue, _tool_name, result_box):
        result_box.append(
            SimpleNamespace(
                content=[
                    TextContent(type="text", text="permission denied"),
                ],
                meta={"source": "test"},
                isError=True,
            ),
        )
        if partial:
            yield {"mcp_output": partial}

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain_progress)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = []
    async for chunk in app_mcp._call_with_progress(
        session=SimpleNamespace(),
        tool_name="demo-tool",
        kwargs={},
        timeout=5.0,
        meta={},
        per_timeout=1.0,
        max_total=None,
        progress_event=asyncio.Event(),
        watchdog_cb=None,
        progress_queue=asyncio.Queue(),
        wrap_tool_result=True,
        transport="streamable_http",
    ):
        chunks.append(chunk)

    assert len(chunks) == 1
    assert chunks[0].content["isError"] is True
    assert chunks[0].content["error_type"] == "mcp_tool_error"
    assert chunks[0].content["content"][0]["text"] == "permission denied"
    assert "output" not in chunks[0].content
    if partial:
        assert chunks[0].content["partial_output"] == partial
        assert chunks[0].content["content"][1]["text"] == partial


@pytest.mark.asyncio
async def test_streamable_http_business_failure_keeps_error_and_partial_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.types import TextContent

    terminal_text = json.dumps(
        {
            "returnCode": "ERR001",
            "errorMsg": "upstream rejected the request",
            "data": {"output": "server detail", "sessionId": "session-x"},
        },
    )
    result = SimpleNamespace(
        content=[
            TextContent(type="text", text=terminal_text),
            TextContent(type="text", text="server diagnostic"),
        ],
        meta={"source": "test"},
        isError=False,
    )

    async def _fake_drain(_queue, _tool_name, result_box):
        yield {"mcp_output": "partial "}
        result_box.append(result)

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = [
        chunk
        async for chunk in app_mcp._call_with_progress(
            session=SimpleNamespace(),
            tool_name="demo-tool",
            kwargs={},
            timeout=5.0,
            meta={},
            per_timeout=1.0,
            max_total=None,
            progress_event=asyncio.Event(),
            watchdog_cb=None,
            progress_queue=asyncio.Queue(),
            wrap_tool_result=True,
            transport="streamable_http",
        )
    ]

    assert len(chunks) == 1
    assert chunks[0].content["isError"] is True
    assert chunks[0].content["error_type"] == "mcp_business_error"
    assert chunks[0].content["errorMsg"] == (
        "upstream rejected the request\n\nserver diagnostic"
    )
    assert chunks[0].content["partial_output"] == "partial "
    expected_output = "partial " + terminal_text + "server diagnostic"
    assert chunks[0].content["output"] == expected_output
    assert chunks[0].content["content"] == [
        {
            "type": "text",
            "text": "upstream rejected the request\n\nserver diagnostic",
        },
        {"type": "text", "text": expected_output},
    ]


@pytest.mark.asyncio
async def test_mcp_output_deltas_use_tool_output_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.types import TextContent

    from swe.app.runner.tool_output_frames import (
        bind_tool_output_emitter,
        tool_output_invocation,
    )

    async def _fake_drain(_queue, _tool_name, result_box):
        yield {"mcp_output": "first"}
        yield {"mcp_output": " second"}
        result_box.append(
            SimpleNamespace(
                content=[
                    TextContent(type="text", text="complete terminal result"),
                ],
                meta=None,
                isError=False,
            ),
        )

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )
    frames = []

    async def _emit(frame):
        frames.append(frame)

    with (
        bind_tool_output_emitter(_emit),
        tool_output_invocation(
            tool_call_id="call-42",
            tool_name="remote_mcp_tool",
        ),
    ):
        chunks = [
            chunk
            async for chunk in app_mcp._call_with_progress(
                session=SimpleNamespace(),
                tool_name="remote_mcp_tool",
                kwargs={},
                timeout=5.0,
                meta={},
                per_timeout=1.0,
                max_total=None,
                progress_event=asyncio.Event(),
                watchdog_cb=None,
                progress_queue=asyncio.Queue(),
                wrap_tool_result=True,
                transport="streamable_http",
            )
        ]

    assert [frame["text"] for frame in frames] == ["first", " second"]
    assert [frame["sequence"] for frame in frames] == [1, 2]
    assert all(frame["tool_call_id"] == "call-42" for frame in frames)
    assert len(chunks) == 1
    assert (
        chunks[0].content[0]["text"] == "first secondcomplete terminal result"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap_tool_result", [True, False])
@pytest.mark.parametrize(
    ("partial_output", "terminal_output", "expected_output"),
    [
        ("前一段", "最后一段", "前一段最后一段"),
        ("前一段", None, "前一段"),
        ("前一段", "", "前一段"),
        ("", "完整结果", "完整结果"),
        ("", "", ""),
        ('{"data":\n {"output":"你', '好"}}', '{"data":\n {"output":"你好"}}'),
    ],
)
async def test_streamable_http_final_model_output_is_delta_concatenation(
    monkeypatch: pytest.MonkeyPatch,
    partial_output: str,
    terminal_output: str | None,
    expected_output: str,
    wrap_tool_result: bool,
) -> None:
    from mcp.types import CallToolResult, TextContent

    result = CallToolResult(
        content=(
            [TextContent(type="text", text=terminal_output)]
            if terminal_output is not None
            else []
        ),
    )

    async def _fake_drain(_queue, _tool_name, result_box):
        if partial_output:
            yield {"mcp_output": partial_output}
        result_box.append(result)

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = [
        chunk
        async for chunk in app_mcp._call_with_progress(
            session=SimpleNamespace(),
            tool_name="demo-tool",
            kwargs={},
            timeout=5.0,
            meta={},
            per_timeout=1.0,
            max_total=None,
            progress_event=asyncio.Event(),
            watchdog_cb=None,
            progress_queue=asyncio.Queue(),
            wrap_tool_result=wrap_tool_result,
            transport="streamable_http",
        )
    ]

    if wrap_tool_result:
        assert chunks[0].content == [{"type": "text", "text": expected_output}]
    else:
        assert chunks[0].content == [
            TextContent(type="text", text=expected_output),
        ]


@pytest.mark.asyncio
async def test_streamable_http_non_streaming_tool_keeps_business_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.types import TextContent

    envelope_text = json.dumps(
        {
            "returnCode": "SUC0000",
            "data": {"result": "普通非流式结果", "output": "原始文本"},
        },
        ensure_ascii=False,
    )
    result = SimpleNamespace(
        content=[TextContent(type="text", text=envelope_text)],
        meta=None,
        isError=False,
    )

    async def _fake_drain(_queue, _tool_name, result_box):
        for _ in ():
            yield None
        result_box.append(result)

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = [
        chunk
        async for chunk in app_mcp._call_with_progress(
            session=SimpleNamespace(),
            tool_name="demo-tool",
            kwargs={},
            timeout=5.0,
            meta={},
            per_timeout=1.0,
            max_total=None,
            progress_event=asyncio.Event(),
            watchdog_cb=None,
            progress_queue=asyncio.Queue(),
            wrap_tool_result=True,
            transport="streamable_http",
        )
    ]

    assert chunks[0].content == [
        {"type": "text", "text": envelope_text},
    ]
    assert json.loads(chunks[0].content[0]["text"])["data"]["result"] == (
        "普通非流式结果"
    )


def test_business_failure_bounds_server_error_detail(monkeypatch):
    from mcp.types import TextContent

    monkeypatch.setattr(app_mcp, "_stream_output_budget", lambda: 512)
    failure = app_mcp._business_failure(
        [
            TextContent(
                type="text",
                text=json.dumps(
                    {
                        "returnCode": "ERR001",
                        "errorMsg": "reason " + "x" * 60000,
                        "data": {},
                    },
                ),
            ),
        ],
        "",
    )

    assert failure is not None
    assert len(failure["errorMsg"].encode("utf-8")) <= 512
    assert len(failure["content"][-1]["text"].encode("utf-8")) <= 512
    assert len(failure["output"].encode("utf-8")) <= 512


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status", "error_type", "detail"),
    [
        (
            app_mcp.INCOMPLETE_STREAM_ERROR_CODE,
            "incomplete",
            "mcp_incomplete",
            "MCP result stream ended before completion",
        ),
        (-32603, "failed", "mcp_tool_error", "upstream failure"),
    ],
)
async def test_stream_error_sends_partial_and_reason_to_model(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    status: str,
    error_type: str,
    detail: str,
) -> None:
    from mcp import McpError
    from mcp.types import ErrorData

    async def _fake_drain(_queue, _tool_name, _result_box):
        yield {"mcp_output": "partial response"}
        raise McpError(ErrorData(code=code, message="upstream failure"))

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = [
        chunk
        async for chunk in app_mcp._call_with_progress(
            session=SimpleNamespace(),
            tool_name="demo-tool",
            kwargs={},
            timeout=5.0,
            meta={},
            per_timeout=1.0,
            max_total=None,
            progress_event=asyncio.Event(),
            watchdog_cb=None,
            progress_queue=asyncio.Queue(),
            wrap_tool_result=True,
            transport="streamable_http",
        )
    ]

    assert len(chunks) == 1
    assert chunks[0].content["status"] == status
    assert chunks[0].content["error_type"] == error_type
    assert "output" not in chunks[0].content
    assert chunks[0].content["content"] == [
        {"type": "text", "text": detail},
        {"type": "text", "text": "partial response"},
    ]


def test_resolve_transport_reads_explicit_client_generator_marker() -> None:
    client_gen = lambda: None
    setattr(client_gen, "transport", "streamable_http")

    assert (
        app_mcp._resolve_transport(
            SimpleNamespace(
                transport=None,
                session=None,
                client_gen=client_gen,
            ),
        )
        == "streamable_http"
    )


@pytest.mark.asyncio
async def test_successful_stream_merges_text_and_keeps_other_content_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.types import ImageContent, TextContent

    envelope_text = '{"returnCode":"SUC0000","data":{"output":"final"}}'

    result = SimpleNamespace(
        content=[
            TextContent(type="text", text=envelope_text),
            ImageContent(type="image", mimeType="image/png", data="aW1hZ2U="),
            TextContent(type="text", text="supplemental content"),
        ],
        meta=None,
        isError=False,
    )

    async def _fake_drain(_queue, _tool_name, result_box):
        yield {"mcp_output": "partial "}
        result_box.append(result)

    monkeypatch.setattr(app_mcp, "_drain_progress", _fake_drain)
    monkeypatch.setattr(
        app_mcp,
        "_launch_call_tool",
        lambda *_args, **_kwargs: asyncio.create_task(asyncio.sleep(0)),
    )

    chunks = [
        chunk
        async for chunk in app_mcp._call_with_progress(
            session=SimpleNamespace(),
            tool_name="demo-tool",
            kwargs={},
            timeout=5.0,
            meta={},
            per_timeout=1.0,
            max_total=None,
            progress_event=asyncio.Event(),
            watchdog_cb=None,
            progress_queue=asyncio.Queue(),
            wrap_tool_result=True,
            transport="streamable_http",
        )
    ]

    assert chunks[0].content == [
        {
            "type": "text",
            "text": "partial " + envelope_text + "supplemental content",
        },
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": "aW1hZ2U=",
            },
        },
    ]
