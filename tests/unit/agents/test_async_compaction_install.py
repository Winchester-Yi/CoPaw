# -*- coding: utf-8 -*-
import json
from dataclasses import replace

import pytest
from agentscope.message import Msg

from swe.agents.memory import compaction_install
from swe.agents.memory.chat_checkpoint import CheckpointEvent, CheckpointRecord
from swe.agents.memory.checkpoint_storage_v2 import CheckpointStorageV2
from swe.agents.memory.conversation_archive import ConversationArchiveStore
from swe.app.runner.session import SessionExecution

CHAT = "16374f34-c02e-4bb9-87bf-eb5e64348cef"


@pytest.fixture
def archived_session(tmp_path):
    store = ConversationArchiveStore(tmp_path / "dialog")
    storage = CheckpointStorageV2(store.path_for(CHAT))
    record = CheckpointRecord.new(chat_id=CHAT, epoch=1)
    storage.initialize(record, {"boundaries": []}, {}, {})
    messages = [
        Msg("user", f"message {i}", "user").to_dict() for i in range(3)
    ]
    for i, message in enumerate(messages, start=1):
        storage.append(
            CheckpointEvent.new(
                sequence=i,
                epoch=1,
                type="message_added",
                facts={"message_id": message["id"], "role": "user"},
                source_refs=(f"message:{message['id']}",),
            ),
        )
    path = tmp_path / "sessions" / "test.json"
    path.parent.mkdir()
    state = {
        "schema_version": 2,
        "revision": 2,
        "extra": "kept",
        "agent": {
            "memory": {
                "content": [[m, []] for m in messages],
                "_compressed_summary": "prior summary",
            },
        },
    }
    path.write_text(json.dumps(state), encoding="utf-8")
    prefix, _ = compaction_install.capture_prefix(
        store,
        CHAT,
        messages[:2],
        "prior summary",
    )
    candidate = replace(
        record,
        revision=1,
        source_revision=0,
        applied_event_sequence=2,
    )
    return path, store, storage, messages, prefix, candidate


def _install(data, messages=None):
    path, store, _, original, prefix, candidate = data
    return compaction_install.install_prefix(
        path,
        store,
        CHAT,
        prefix,
        original[:2] if messages is None else messages,
        candidate,
        "prior summary",
        "prior summary plus checkpoint",
        2,
    )


@pytest.mark.asyncio
async def test_install_preserves_suffix_and_uncommitted_session_fields(
    archived_session,
):
    path, _, storage, messages, _, _ = archived_session
    applied = []
    async with SessionExecution(str(path)) as execution:
        execution.state["uncommitted"] = "working"
        boundary = await execution.install_compaction(
            lambda: _install(archived_session),
            applied.append,
        )
        assert execution.state["uncommitted"] == "working"
        assert execution.revision == 3

    persisted = json.loads(path.read_bytes())
    assert "uncommitted" not in persisted
    assert persisted["extra"] == "kept"
    assert persisted["agent"]["memory"]["content"] == [[messages[2], []]]
    assert (
        persisted["agent"]["memory"]["_compressed_summary"]
        == "prior summary plus checkpoint"
    )
    assert storage.head()["applied_event_sequence"] == 2
    assert boundary == applied[0]
    assert boundary.archived_message_count == 2
    assert not compaction_install.recovery_pointer(path).exists()


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.asyncio
async def test_reopen_recovers_interrupted_install(
    archived_session,
    monkeypatch,
    published,
):
    path, store, storage, messages, _, _ = archived_session

    class Interrupted(BaseException):
        pass

    with monkeypatch.context() as patch:
        method = "_commit_locked" if not published else None

        def interrupt(*_args, **_kwargs):
            raise Interrupted()

        if method:
            patch.setattr(store, method, interrupt)
        else:
            patch.setattr(compaction_install, "recover_session", interrupt)
        with pytest.raises(Interrupted):
            _install(archived_session)

    assert compaction_install.recovery_pointer(path).exists()
    async with SessionExecution(str(path)) as execution:
        assert execution.compaction_recovered is published
        assert execution.state["agent"]["memory"]["content"] == [
            [message, []]
            for message in (messages[2:] if published else messages)
        ]
    assert storage.head()["applied_event_sequence"] == (2 if published else 0)
    assert not compaction_install.recovery_pointer(path).exists()


def test_same_id_rewrite_does_not_publish(archived_session):
    _, _, storage, messages, _, _ = archived_session
    rewritten = [{**messages[0], "content": "modified"}, messages[1]]
    assert _install(archived_session, rewritten) is None
    assert storage.head()["applied_event_sequence"] == 0


@pytest.mark.asyncio
async def test_prewarm_then_install_on_different_model(
    archived_session,
    monkeypatch,
):
    import asyncio
    from types import SimpleNamespace

    from swe.app.runner import async_compaction
    from swe.config.context import tenant_context

    path, store, storage, messages, _, candidate = archived_session
    service = async_compaction.AsyncCompaction()
    release = asyncio.Event()
    calls = []

    async def summarize(*args):
        calls.append(args[2].model)
        await release.wait()
        return candidate, (100, 20)

    monkeypatch.setattr(async_compaction, "_summarize", summarize)
    online = [Msg.from_dict(item) for item in messages]
    memory = SimpleNamespace(
        _chat_checkpoint_epoch=1,
        _compressed_summary="prior summary",
        content=[(message, []) for message in online],
    )
    memory.get_compressed_summary = lambda: memory._compressed_summary
    agent = SimpleNamespace(
        agent_id="agent",
        _resolved_model_slot={"model": "large", "provider_id": "provider"},
        _resolved_model_provider=SimpleNamespace(id="provider"),
        memory=memory,
    )

    with tenant_context(tenant_id="default"):
        async with SessionExecution(str(path)) as execution:
            await service.prewarm(
                agent,
                execution,
                store,
                CHAT,
                online[:2],
                None,
            )
            # Duplicate prewarm on same version is ignored.
            await service.prewarm(
                agent,
                execution,
                store,
                CHAT,
                online[:2],
                None,
            )
            assert len(service.tasks) == 1

        release.set()
        await asyncio.gather(*service.tasks)
        # Candidate lives strictly in process memory, never written to NAS.
        assert not (
            store.path_for(CHAT) / "async-compaction-v1" / "candidates"
        ).exists()

        agent._resolved_model_slot["model"] = "small"
        async with SessionExecution(str(path)) as execution:
            assert await service.install_ready(
                agent,
                execution,
                store,
                CHAT,
                2,
                online,
            )
            # Second install on same slot returns False (slot consumed).
            assert not await service.install_ready(
                agent,
                execution,
                store,
                CHAT,
                2,
                online,
            )
        await service.close()

    assert calls == ["large"]
    assert storage.head()["applied_event_sequence"] == 2
    assert [m.id for m, _ in memory.content] == [online[2].id]
    assert "prior summary" in memory._compressed_summary


@pytest.mark.asyncio
async def test_install_ready_cancels_in_flight_prewarm_on_fallback(
    archived_session,
    monkeypatch,
):
    import asyncio
    from types import SimpleNamespace

    from swe.app.runner import async_compaction
    from swe.config.context import tenant_context

    path, store, _, messages, _, candidate = archived_session
    service = async_compaction.AsyncCompaction()
    gate = asyncio.Event()

    async def summarize(*_args):
        await gate.wait()
        return candidate, (10, 5)

    monkeypatch.setattr(async_compaction, "_summarize", summarize)
    online = [Msg.from_dict(item) for item in messages]
    memory = SimpleNamespace(
        _chat_checkpoint_epoch=1,
        _compressed_summary="prior summary",
        content=[(message, []) for message in online],
    )
    memory.get_compressed_summary = lambda: memory._compressed_summary
    agent = SimpleNamespace(
        agent_id="agent",
        _resolved_model_slot={"model": "large", "provider_id": "provider"},
        _resolved_model_provider=SimpleNamespace(id="provider"),
        memory=memory,
    )

    with tenant_context(tenant_id="default"):
        async with SessionExecution(str(path)) as execution:
            await service.prewarm(agent, execution, store, CHAT, online[:2])
            running_tasks = tuple(service.tasks)
            assert len(running_tasks) == 1
            assert not await service.install_ready(
                agent,
                execution,
                store,
                CHAT,
                2,
                online,
            )
            await asyncio.gather(*running_tasks, return_exceptions=True)
            assert running_tasks[0].cancelled()
        await service.close()


def test_async_compaction_disabled_by_default():
    from swe.config.config import ContextCompactConfig

    assert not ContextCompactConfig().async_compaction_enabled


@pytest.mark.asyncio
async def test_reopen_after_session_publication_is_idempotent(
    archived_session,
    monkeypatch,
):
    path, _, storage, messages, _, _ = archived_session
    remove = compaction_install._remove

    class Interrupted(BaseException):
        pass

    def interrupt_on_cleanup(target):
        if target.name == "install-intent.json":
            raise Interrupted()
        remove(target)

    with monkeypatch.context() as patch:
        patch.setattr(compaction_install, "_remove", interrupt_on_cleanup)
        with pytest.raises(Interrupted):
            _install(archived_session)
    assert json.loads(path.read_bytes())["revision"] == 3

    async with SessionExecution(str(path)) as execution:
        assert execution.state["agent"]["memory"]["content"] == [
            [messages[2], []],
        ]
        assert execution.revision == 3
    manifest = ConversationArchiveStore._read_manifest(
        storage.chat_dir / "manifest.json",
    )
    assert len(manifest["boundaries"]) == 1
    assert not compaction_install.recovery_pointer(path).exists()


@pytest.mark.asyncio
async def test_install_moves_archived_terminal_turn_states_to_sidecar(
    archived_session,
):
    path, store, storage, messages, _, _ = archived_session
    state = json.loads(path.read_bytes())
    state["turn_states"] = {
        messages[0]["id"]: {
            "status": "completed",
            "message": messages[0],
        },
        messages[1]["id"]: {
            "status": "stopped",
            "message": messages[1],
        },
        messages[2]["id"]: {
            "status": "completed",
            "message": messages[2],
        },
        "admitted-turn": {
            "status": "admitted",
            "message": messages[0],
        },
    }
    path.write_text(json.dumps(state), encoding="utf-8")

    boundary = _install(archived_session)
    assert boundary is not None
    saved = json.loads(path.read_bytes())
    assert set(saved["turn_states"]) == {
        messages[2]["id"],
        "admitted-turn",
    }
    sidecar = store.path_for(CHAT) / f"{boundary.id}.turns.json"
    assert sidecar.is_file()
    from swe.agents.memory.turn_state_chunks import load_turn_chunk

    moved = load_turn_chunk(store.path_for(CHAT), boundary.id)
    assert set(moved) == {messages[0]["id"], messages[1]["id"]}


@pytest.mark.asyncio
async def test_legacy_summary_over_budget_does_not_call_model():
    from unittest.mock import AsyncMock

    from swe.agents.hooks.memory_compaction import _BudgetCheckedSummaryModel
    from swe.agents.memory.compaction_errors import CompactionContextOverflow

    provider = AsyncMock()
    counter = AsyncMock()
    counter.count.return_value = 120
    model = _BudgetCheckedSummaryModel(provider, counter, 100)
    with pytest.raises(CompactionContextOverflow):
        await model([{"role": "user", "content": "previous summary"}])
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_blocks_unrecognized_session_changes(
    archived_session,
    monkeypatch,
):
    path, _, storage, _, _, _ = archived_session

    class Interrupted(BaseException):
        pass

    def interrupt(*_args):
        raise Interrupted()

    with monkeypatch.context() as patch:
        patch.setattr(compaction_install, "recover_session", interrupt)
        with pytest.raises(Interrupted):
            _install(archived_session)

    persisted = json.loads(path.read_bytes())
    persisted["agent"]["memory"]["_compressed_summary"] = "different history"
    path.write_text(json.dumps(persisted), encoding="utf-8")
    with pytest.raises(compaction_install.CompactionRecoveryError):
        async with SessionExecution(str(path)):
            pytest.fail("An inconsistent Session was admitted")
    assert storage.head()["applied_event_sequence"] == 2
    assert compaction_install.recovery_pointer(path).exists()
    assert json.loads(path.read_bytes()) == persisted


def test_compaction_recovery_error_is_not_retried_even_with_transient_cause():
    from swe.app.runner.retry_classifier import is_query_retryable

    network_error = RuntimeError("Network timeout")
    network_error.status_code = 503
    pending = compaction_install.CompactionRecoveryError("Pending compaction")
    pending.__cause__ = network_error
    wrapped = RuntimeError("Request timed out")
    wrapped.__cause__ = pending
    assert not is_query_retryable(wrapped)


@pytest.mark.asyncio
async def test_runner_binding_requires_opt_in_and_unshared_session(
    archived_session,
    monkeypatch,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from swe.app.runner import async_compaction
    from swe.config.config import ContextCompactConfig

    path, store, storage, _, _, _ = archived_session
    # Session filenames are derived from the same application helper as Runner.
    chat = SimpleNamespace(
        id=CHAT,
        session_id="test",
        user_id="",
    )
    path = path.rename(
        path.with_name(
            async_compaction.session_filename(chat.session_id, chat.user_id),
        ),
    )
    compact = ContextCompactConfig()
    agent = SimpleNamespace(
        _agent_config=SimpleNamespace(
            running=SimpleNamespace(context_compact=compact),
        ),
        memory=SimpleNamespace(chat_checkpoint_store=store),
    )
    runtime = SimpleNamespace(chat=chat, skip_history=False, agent=agent)
    manager = SimpleNamespace(list_chats=AsyncMock(return_value=[chat]))
    owner = SimpleNamespace(_chat_manager=manager)
    service = async_compaction.AsyncCompaction()
    monkeypatch.setattr(async_compaction, "_service", service)
    request = SimpleNamespace(execution_origin=None)
    async with SessionExecution(str(path)) as execution:
        await async_compaction.bind_compaction_execution(
            owner,
            runtime,
            execution,
            request,
        )
        assert not getattr(agent, "_async_compaction_binding", None)
        manager.list_chats.assert_not_awaited()

        compact.async_compaction_enabled = True
        legacy_root = storage.root_path.with_suffix(".backup")
        storage.root_path.rename(legacy_root)
        await async_compaction.bind_compaction_execution(
            owner,
            runtime,
            execution,
            request,
        )
        assert not getattr(agent, "_async_compaction_binding", None)
        manager.list_chats.assert_not_awaited()

        legacy_root.rename(storage.root_path)
        await async_compaction.bind_compaction_execution(
            owner,
            runtime,
            execution,
            request,
        )
        assert agent._async_compaction_binding == (service, execution, store)

        manager.list_chats.return_value = [
            chat,
            SimpleNamespace(
                id="another",
                session_id=chat.session_id,
                user_id=chat.user_id,
            ),
        ]
        await async_compaction.bind_compaction_execution(
            owner,
            runtime,
            execution,
            request,
        )
        assert agent._async_compaction_binding is None


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", [None, "old", "new"])
async def test_candidate_preserves_unresolved_work_without_new_completion_evidence(
    archived_session,
    monkeypatch,
    completion,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from swe.agents.memory.chat_checkpoint import (
        NextStep,
        ProgressItem,
        ProgressState,
        render_checkpoint_projection,
    )
    from swe.app.runner import async_compaction

    _, _, storage, _, prefix, _ = archived_session
    base = storage.record(storage.head())
    step = NextStep("Follow up with operations", ("message:older",))
    blocked = ProgressItem(
        "Waiting on approval",
        "blocked",
        ("message:older",),
    )
    base = replace(
        base,
        next_steps=(step,),
        progress=ProgressState(blocked=(blocked,)),
    )

    progress = {"in_progress": [], "blocked": [], "done": []}
    if completion:
        progress["done"] = [
            {
                "text": step.text,
                "status": "done",
                "evidence_refs": [
                    (
                        f"message:{prefix.message_ids[0]}"
                        if completion == "new"
                        else "message:older"
                    ),
                ],
            },
        ]
    response = SimpleNamespace(
        content=[
            {
                "type": "text",
                "text": json.dumps({"next_steps": [], "progress": progress}),
            },
        ],
        usage=None,
    )
    model = AsyncMock(return_value=response, max_input_length=100_000)
    formatter = SimpleNamespace(format=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        async_compaction,
        "prepare_model_config_async",
        AsyncMock(),
    )
    monkeypatch.setattr(
        async_compaction,
        "create_model_and_formatter",
        lambda **_: (model, formatter),
    )

    candidate, _ = await async_compaction._summarize(
        "agent",
        "tenant",
        None,
        None,
        base,
        prefix,
        b"{}",
        SimpleNamespace(count=AsyncMock(return_value=1)),
        None,
    )
    assert candidate.next_steps == (() if completion == "new" else (step,))
    assert bool(candidate.progress.done) is (completion == "new")
    assert candidate.progress.blocked == (blocked,)
    assert step.text in async_compaction._render_summary(
        base,
        candidate,
        render_checkpoint_projection(base),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_format", ["current", "preexisting"])
async def test_emergency_projection_preserves_carried_legacy_history(
    archived_session,
    previous_format,
):
    from types import SimpleNamespace

    from swe.agents.memory.chat_checkpoint import render_checkpoint_projection
    from swe.agents.memory.conversation_archive import (
        attach_conversation_archive,
    )
    from swe.app.runner.async_compaction import _render_summary

    _, store, storage, _, _, _ = archived_session
    base = storage.record(storage.head())
    fact = "Original approval deadline was Friday"
    if previous_format == "current":
        previous = _render_summary(base, base, fact)
    else:
        previous = f"## 此前同步压缩保留的历史\n\n{fact}\n\n{render_checkpoint_projection(base)}"

    memory = attach_conversation_archive(
        SimpleNamespace(content=[], _compressed_summary=previous),
        store.path_for_root,
        CHAT,
    )
    await memory.install_degraded_checkpoint([])
    await memory.install_degraded_checkpoint([])
    assert memory._compressed_summary.count(fact) == 1
    assert memory._compressed_summary.count("# Chat Checkpoint") == 1


@pytest.mark.asyncio
async def test_retry_uses_post_compaction_snapshot_and_rejects_older_snapshot(
    archived_session,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from swe.app.runner.query_attempt import (
        _retry_snapshot_for_execution,
        stream_retryable_query_error,
    )
    from swe.app.runner.session_lifecycle import restore_session_state

    path, _, _, _, _, _ = archived_session
    async with SessionExecution(str(path)) as execution:
        before = execution.revision
        await execution.install_compaction(
            lambda: _install(archived_session),
            lambda _: None,
        )
        result = {
            "memory": {"content": ["tool result obtained after compaction"]},
        }
        agent = SimpleNamespace(
            state_dict=Mock(return_value=result),
            memory=SimpleNamespace(add=AsyncMock()),
        )
        retry_state = SimpleNamespace(agent=agent)
        runtime = SimpleNamespace(session_execution=execution)
        async for _ in stream_retryable_query_error(
            None,
            exc=TimeoutError("provider timeout"),
            retry_attempt=0,
            max_retry_attempts=2,
            max_retries=1,
            retry_state=retry_state,
            runtime=runtime,
            session_id="test",
        ):
            pass

        assert retry_state.agent_state_snapshot_revision == execution.revision
        loaded = SimpleNamespace(load_state_dict=Mock())
        await restore_session_state(
            None,
            loaded,
            "test",
            False,
            "",
            coerce_session_id=str,
            coerce_user_id=str,
            session_execution=execution,
            retry_state_snapshot=_retry_snapshot_for_execution(
                retry_state,
                execution,
            ),
        )
        loaded.load_state_dict.assert_called_once_with(result)
        retry_state.agent_state_snapshot_revision = before
        assert _retry_snapshot_for_execution(retry_state, execution) is None


@pytest.mark.asyncio
async def test_delete_recovers_install_started_after_its_first_check(
    archived_session,
    monkeypatch,
):
    path, store, _, messages, _, _ = archived_session
    delete_archive = store._delete_chat
    attempts = 0

    class Interrupted(BaseException):
        pass

    def interrupt(*_args):
        raise Interrupted()

    def race_delete(chat_id):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            with monkeypatch.context() as patch:
                patch.setattr(compaction_install, "recover_session", interrupt)
                with pytest.raises(Interrupted):
                    _install(archived_session)
        delete_archive(chat_id)

    monkeypatch.setattr(store, "_delete_chat", race_delete)
    await store.delete_chat(CHAT)

    assert attempts == 2
    persisted = json.loads(path.read_bytes())
    assert persisted["agent"]["memory"]["content"] == [[messages[2], []]]
    assert not compaction_install.recovery_pointer(path).exists()
    assert not store.path_for(CHAT).exists()
