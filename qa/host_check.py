"""Offline lifecycle check. Run python -I -B -X utf8 qa/host_check.py CORE ZIP."""

import asyncio
import contextlib
import copy
import functools
import gc
import importlib.util
import inspect
import io
import json
import logging
import os
import platform
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check import HOST_RANGE, HOSTS, NAME, RUNTIME, VERSION, read  # noqa: E402

sys.path.pop(0)

PACKAGE = f"data.plugins.{NAME}"
ENTRY = f"{PACKAGE}.main"
OUT = sys.stdout
ARITY = {
    "OnLLMRequestEvent": 2,
    "OnAgentBeginEvent": 2,
    "OnLLMResponseEvent": 2,
    "OnAgentDoneEvent": 3,
    "OnLLMToolRespondEvent": 4,
    "OnPluginErrorEvent": 5,
    "AdapterMessageEvent": 2,
}
CANARY = "synthetic_watchdog_private_example"
CONDITION = "kind == 'tool' and tool_chars == 0"


def emit(phase, **details):
    print(
        json.dumps(dict(phase=phase, **details), ensure_ascii=False),
        file=OUT,
        flush=True,
    )


def stage(dest, archive):
    """Copy only this project's runtime files, never execute arbitrary archive contents."""
    # A GitHub source ZIP can contain tests and QA scripts. They are never imported.
    snapshot = dest.parents[2] / "candidate.zip"
    assert archive.stat().st_size < 32_000_000
    snapshot.write_bytes(archive.read_bytes())
    with ZipFile(snapshot) as package:
        entries = package.infolist()
        names = package.namelist()
        assert len(names) == len({n.casefold() for n in names})
        for entry in entries:
            name = entry.filename
            assert name == entry.orig_filename and ":" not in name and "\\" not in name
            assert all(
                part not in {"", ".", ".."} and part == part.rstrip(" .")
                for part in name.removesuffix("/").split("/")
            )
            assert not stat.S_ISLNK(entry.external_attr >> 16)
        prefix = "" if "main.py" in names else names[0].split("/")[0] + "/"
        assert all(n.startswith(prefix) for n in names)
        paths = {n.removeprefix(prefix) for n in names}
        assert {
            n
            for n in paths
            if n.endswith(".py") and not n.startswith(("qa/", "tests/"))
        } == {n for n in RUNTIME if n.endswith(".py")}
        assert not paths.intersection({"requirements.txt", "metadata.yml"})
        dest.mkdir(parents=True)
        for name in RUNTIME:
            original = read(name)
            entry = package.getinfo(prefix + name)
            assert entry.file_size <= 2 * len(original)
            data = package.read(entry)
            # Account for Git's line-ending conversion on Windows.
            assert data.replace(b"\r\n", b"\n") == original.replace(b"\r\n", b"\n"), (
                name
            )
            (dest / name).write_bytes(data)
    emit("staged", source="zip", files=len(RUNTIME))


def isolate(root, source):
    """Do not put the installation root or its data directory on the import path."""
    os.chdir(root)
    for key in list(os.environ):
        if key.upper() not in {
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "COMSPEC",
            "SYSTEMDRIVE",
        }:
            del os.environ[key]
    for key in (
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "ASTRBOT_ROOT",
    ):
        os.environ[key] = str(root)
    os.environ["ASTRBOT_RELOAD"] = "0"
    tempfile.tempdir = str(root)
    for name in ("config", "temp", "plugin_data"):
        (root / "data" / name).mkdir()
    py_roots = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())
    sys.path[:] = [str(root)] + [
        p
        for p in sys.path
        if p and any(Path(p).resolve().is_relative_to(d) for d in py_roots)
    ]
    attempts = []

    class Gate:
        @staticmethod
        def find_spec(fullname, path, target=None):
            if fullname.startswith("astrbot.builtin_stars") or (
                fullname.startswith("data.plugins.")
                and fullname != PACKAGE
                and not fullname.startswith(PACKAGE + ".")
            ):
                attempts.append("other plugin")
                raise ImportError("Only the staged plugin is permitted")
            return None

    def audit(event, args):
        if event in {
            "socket.getaddrinfo",
            "socket.bind",
            "socket.connect",
            "socket.sendto",
            "subprocess.Popen",
            "os.system",
            "os.startfile",
        }:
            attempts.append(event)
            raise PermissionError("Offline process")
        if event == "sqlite3.connect" and str(args[0]) != ":memory:":
            assert Path(args[0]).resolve().is_relative_to(root)
        if event not in {
            "open",
            "os.listdir",
            "os.scandir",
            "os.mkdir",
            "os.remove",
            "os.rmdir",
            "os.rename",
            "os.chmod",
            "os.link",
            "os.symlink",
        }:
            return
        writes = (
            event == "open"
            and (args[2] or 0)
            & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        ) or event not in {"open", "os.listdir", "os.scandir"}
        for item in args[: 2 if event in {"os.rename", "os.link", "os.symlink"} else 1]:
            if (
                item is None
                or isinstance(item, int)
                or os.fsdecode(item).lower() == os.devnull
            ):
                continue
            path = Path(os.fsdecode(item)).resolve()
            if path.is_relative_to(root):
                continue
            if not writes and any(path.is_relative_to(p) for p in (source, *py_roots)):
                if not path.is_relative_to(source / "builtin_stars"):
                    continue
            raise PermissionError(f"Out of scope {event}: {path.name}")

    sys.meta_path.insert(0, Gate())
    sys.addaudithook(audit)
    spec = importlib.util.spec_from_file_location("astrbot", source / "__init__.py")
    host = importlib.util.module_from_spec(spec)
    sys.modules["astrbot"] = host
    spec.loader.exec_module(host)
    assert host.__version__ in HOSTS, host.__version__
    emit("host", version=host.__version__)
    return attempts, host.__version__


def listeners():
    logs = [logging.root, *logging.root.manager.loggerDict.values()]
    return [
        (log, handler)
        for log in logs
        if isinstance(log, logging.Logger)
        for handler in log.handlers
        if type(handler).__module__.startswith(PACKAGE + ".")
    ]


def message(text=CANARY, *, group=False):
    """Construct a synthetic message, with no attached platform."""
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    msg = AstrBotMessage()
    msg.type = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
    msg.sender = MessageMember(CANARY, CANARY)
    msg.message = []
    event = AstrMessageEvent(
        text, msg, PlatformMetadata("offline", "", "offline"), CANARY
    )
    event.plugins_name = [NAME]
    return event


async def check_usage(module, version):
    """Compare the plugin to the real host's pre-compression decision."""
    from astrbot.core.agent.context.config import ContextConfig
    from astrbot.core.agent.context.manager import ContextManager
    from astrbot.core.agent.message import Message

    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="old" * 70),
        Message(role="assistant", content="answer" * 10),
        Message(role="user", content="recent" * 20),
        Message(role="assistant", content="reply" * 12),
        Message(role="user", content="current" * 9),
    ]
    totals = []
    for turns, trusted in ((2, 13003), (2, 0), (3, 13003)):
        cfg = ContextConfig(
            max_context_tokens=128000, enforce_max_turns=turns, truncate_turns=1
        )
        manager = ContextManager(cfg)
        count = manager.token_counter.count_tokens
        decide = manager.compressor.should_compress
        # Wrap only this manager. Both methods still run their host implementations.
        with (
            patch.object(manager.token_counter, "count_tokens", wraps=count) as calls,
            patch.object(
                manager.compressor, "should_compress", wraps=decide
            ) as decisions,
        ):
            kept = await manager.process(copy.deepcopy(messages), trusted)
        assert kept == ([messages[0], *messages[-3:]] if turns == 2 else messages)
        expected = trusted
        if turns == 2 and trusted and version == "4.30.5":
            expected = int(trusted * count(kept) / count(messages))
            assert 0 < expected < trusted
        assert calls.call_args.args == (kept, expected)
        total = count(kept, expected)
        decisions.assert_called_once_with(kept, total, cfg.max_context_tokens)
        run = SimpleNamespace(messages=copy.deepcopy(messages))
        state = dict(compression=dict(max_turns=turns, trim_turns=1), trusted=trusted)
        measured = module.usage_size(run, state)
        assert measured == total, (version, turns, trusted, total, measured)
        assert run.messages == messages
        totals.append(total)
    emit(
        "usage_verified",
        host=version,
        truncated=totals[0],
        estimated=totals[1],
        unchanged=totals[2],
    )


async def dispatch(instance, cid):
    """Run registered hooks with inert inputs. No model, agent or tool is executed."""
    from astrbot.core.agent.message import Message
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.tool import FunctionTool
    from astrbot.core.astr_agent_runtime.context import AstrAgentContext
    from astrbot.core.pipeline.context_utils import call_event_hook
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
    from astrbot.core.star.star_handler import EventType
    from mcp.types import CallToolResult, TextContent

    event = message()
    umo = event.unified_msg_origin
    conversations = instance.context.conversation_manager
    assert await conversations.get_curr_conversation_id(umo) == cid
    conversation = await conversations.get_conversation(umo, cid)
    assert conversation.cid == cid
    room = instance.service.room(umo, cid)
    previous = copy.deepcopy(room.data)
    req = ProviderRequest(
        conversation=conversation,
        prompt=CANARY,
        contexts=[
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": CANARY}}],
            }
        ],
    )
    history = copy.deepcopy(req.contexts)
    run = ContextWrapper(
        context=AstrAgentContext(context=instance.context, event=event),
        messages=[Message(role="user", content=CANARY)],
    )
    tool = FunctionTool(name=CANARY, description=CANARY, parameters={"type": "object"})
    result = CallToolResult(content=[TextContent(type="text", text=CANARY)])
    resp = LLMResponse(
        role="assistant",
        completion_text=CANARY,
        usage=TokenUsage(input_other=4000, input_cached=1800, output=10),
    )

    # The host normally catches plugin exceptions and continues dispatching.
    # Check the actual end status even for hooks that only update pending state.
    completed = []
    record = event.trace.record

    def capture(action, **fields):
        if action == "handler_end":
            completed.append((fields["plugin"], fields["hook"], fields["status"]))
        return record(action, **fields)

    event.trace.record = capture

    async def fire(kind, *args, metric=None):
        completed.clear()
        assert not await call_event_hook(event, kind, *args)
        assert completed == [(NAME, kind.name, "success")], (kind.name, completed)
        if metric:
            assert room.metrics and room.metrics["kind"] == metric, kind.name
            assert CANARY not in json.dumps(room.metrics)

    await fire(EventType.OnLLMRequestEvent, req)
    assert instance.pending[id(event)]["room"] is room
    await fire(EventType.OnAgentBeginEvent, run, metric="request")
    assert room.metrics["history_images"] == 1 and room.metrics["input_tokens"] > 0
    assert id(event) in instance.pending
    await fire(
        EventType.OnLLMToolRespondEvent, tool, {"arg": CANARY}, result, metric="tool"
    )
    assert room.metrics["tool_chars"] == len(CANARY)
    assert room.metrics["outputs"] == 1 and not room.metrics["structured"]
    assert room.metrics["hop"] == room.metrics["repeat"] == 1
    await fire(EventType.OnLLMResponseEvent, resp, metric="response")
    assert room.metrics["input_tokens"] == 5800
    assert id(event) in instance.pending
    run.run_end_reason = "completed"
    await fire(EventType.OnAgentDoneEvent, run, resp, metric="done")
    assert (
        not instance.pending
        and room.metrics["hop"] == 1
        and "elapsed_ms" in room.metrics
    )
    await fire(
        EventType.OnPluginErrorEvent,
        CANARY,
        CANARY,
        ValueError(CANARY),
        CANARY,
        metric="plugin",
    )
    assert req.prompt == resp.completion_text == CANARY and req.contexts == history
    assert len(run.messages) == 1 and run.messages[0].content == CANARY
    assert event.get_result() is None and not event._has_send_oper
    assert (
        not instance.service.stats["errors"]
        and not instance.service.stats["estimate_failed"]
    )
    assert room.data == previous and room.data["pending"] is None
    assert not room.data["history"] and not room.data["wakes"]
    # Exercise an unfinished event, object reclamation and a synthetic address
    # collision without relying on a particular allocator or session id.
    dangling = message()
    await instance.request(dangling, req)
    key = id(dangling)
    assert key in instance.pending
    del dangling
    gc.collect()
    assert key not in instance.pending
    owner, unrelated = message(), message(group=True)
    assert unrelated.unified_msg_origin != owner.unified_msg_origin
    await instance.request(owner, req)
    snapshot = dict(room.metrics)
    instance.pending[id(unrelated)] = instance.pending[id(owner)]
    await instance.response(unrelated, resp)
    assert room.metrics == snapshot and id(unrelated) not in instance.pending
    assert id(owner) in instance.pending
    await instance.done(
        owner, SimpleNamespace(context=SimpleNamespace(is_subagent=True)), resp
    )
    assert id(owner) not in instance.pending
    emit(
        "identity_checked",
        gc_cleanup=True,
        other_scope_unchanged=True,
        subagent_cleanup=True,
    )
    emit(
        "dispatched",
        hooks=6,
        models=False,
        chat_mutated=False,
        listeners=len(listeners()),
    )
    return room


def command_filters(handler, cfg):
    from astrbot.core.star.filter.command import CommandFilter, GreedyStr
    from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter

    (command,) = [f for f in handler.event_filters if isinstance(f, CommandFilter)]
    (permission,) = [
        f for f in handler.event_filters if isinstance(f, PermissionTypeFilter)
    ]
    assert command.command_name == "syswatch" and command.handler_params == {
        "text": GreedyStr
    }
    assert permission.permission_type == PermissionType.ADMIN
    event = message("syswatch")
    event.is_at_or_wake_command = True
    assert not permission.filter(event, cfg)
    event.role = "admin"
    assert permission.filter(event, cfg)
    assert command.filter(event, cfg) and event.get_extra("parsed_params") == {
        "text": ""
    }
    return command, permission


async def admin_command(handler, cfg, text):
    """Run a private admin command through the real filters and bound handler."""
    from astrbot.core.pipeline.context_utils import call_handler

    command, permission = command_filters(handler, cfg)
    # The pipeline removes the wake prefix before it calls CommandFilter.
    event = message("syswatch " + text)
    event.is_at_or_wake_command = True
    assert not permission.filter(event, cfg)
    event.role = "admin"
    assert permission.filter(event, cfg) and command.filter(event, cfg)
    params = event.get_extra("parsed_params")
    assert params == {"text": text}
    replies = [
        event.get_result() async for _ in call_handler(event, handler.handler, **params)
    ]
    assert len(replies) == 1 and replies[0] is not None and not event._has_send_oper
    return replies[0].get_plain_text()


async def check_no_conversation(instance, handler, cfg, umo):
    conversations = instance.context.conversation_manager
    assert not await conversations.get_curr_conversation_id(umo)
    test = '试算 {"kind":"tool","tool_chars":0} | ' + CONDITION
    assert json.loads(await admin_command(handler, cfg, test))["matched"] is True
    writes = (
        f"添加 demo {CONDITION}",
        "暂停",
        "定时 demo 600",
        '设置 {"op":"set","name":"demo","after_seconds":600}',
    )
    for text in writes:
        reply = await admin_command(handler, cfg, text)
        assert "先发一条普通消息" in reply, text
        assert not instance.service.rooms
        assert not any(p.is_file() for p in instance.service.path.rglob("*"))
        assert not await conversations.get_curr_conversation_id(umo)
    empty = instance.service.room(umo, "")
    assert not empty.data["rules"] and not empty.data["paused"]
    emit("no_conversation", trial=True, writes_refused=len(writes), files=0)


async def add_rule(instance, handler, cfg, room):
    """Exercise the actual space-preserving command filter and bound handler."""
    from astrbot.core.pipeline.context_utils import call_handler

    text = f"添加 demo {CONDITION}"
    # Even if the host filter changes, the handler still protects private state.
    for group, role in ((False, "member"), (True, "admin")):
        denied = message("syswatch " + text, group=group)
        denied.role = role
        answers = [
            denied.get_result()
            async for _ in call_handler(denied, handler.handler, text=text)
        ]
        assert len(answers) == 1 and "仅支持管理员私聊" in answers[0].get_plain_text()
        assert not any(instance.service.path.glob("*.json"))
    assert not room.data["rules"] and not room.path.exists()
    answer = await admin_command(handler, cfg, text)
    (rule,) = room.data["rules"]
    assert rule["name"] == "demo" and rule["condition"] == CONDITION
    assert json.loads(answer)["rule"] == rule
    assert room.path.resolve().parent == instance.service.path.resolve()
    assert json.loads(room.path.read_text("utf-8")) == room.data
    assert CANARY not in room.path.read_text("utf-8") and CANARY not in room.path.name
    assert not instance.service.room(message().unified_msg_origin, "other-id").data[
        "rules"
    ]
    emit(
        "command",
        admin_only=True,
        private_only=True,
        greedy_text=True,
        saved_rules=1,
        separate_conversations=True,
    )
    return copy.deepcopy(rule)


async def check_attribution(instance, root, cid):
    """Run host callbacks on disposable desks, including a real worker with a stub."""
    from astrbot.core.agent.message import Message
    from astrbot.core.pipeline.context_utils import call_event_hook
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest
    from astrbot.core.star.star_handler import EventType

    module = sys.modules[ENTRY]
    conversations = instance.context.conversation_manager
    umo = message().unified_msg_origin
    calls = []
    answered = asyncio.Event()

    async def provider(**kwargs):
        assert kwargs["chat_provider_id"] == "local"
        assert CANARY not in kwargs["prompt"]
        calls.append(json.loads(kwargs["prompt"])["唤醒"])
        answered.set()
        return LLMResponse("assistant", completion_text="offline result")

    model = module.Investigator(
        SimpleNamespace(llm_generate=provider, get_provider_by_id=lambda _: None),
        "local",
        128000,
    )
    response = LLMResponse("assistant", completion_text=CANARY)
    done = SimpleNamespace(
        context=SimpleNamespace(is_subagent=False), run_end_reason="completed"
    )

    async def fire(event, kind, *args):
        # AstrBot reports a failed handler through tracing and continues dispatch.
        with patch.object(event.trace, "record", wraps=event.trace.record) as trace:
            assert not await call_event_hook(event, kind, *args)
        results = [
            (call.kwargs["plugin"], call.kwargs["hook"], call.kwargs["status"])
            for call in trace.call_args_list
            if call.args and call.args[0] == "handler_end"
        ]
        assert results == [(NAME, kind.name, "success")], (kind.name, results)

    async def request():
        event = message()
        req = ProviderRequest(prompt=CANARY)
        event.set_extra("provider_request", req)
        await fire(event, EventType.OnLLMRequestEvent, req)
        return event

    async def begin():
        event = await request()
        run = SimpleNamespace(
            context=done.context, messages=[Message(role="user", content=CANARY)]
        )
        await fire(event, EventType.OnAgentBeginEvent, run)
        return event

    async def switched(mode):
        desk = instance.service
        a = desk.room(umo, cid)
        if mode == "paused":
            desk.control(a, dict(op="pause", value=True))
        if mode == "active":
            desk.control(a, dict(op="set", name="owner", condition="kind == 'plugin'"))
        if mode == "pre_upgrade":
            # An event already in flight at installation predates our marker.
            event = message()
            conversation = await conversations.get_conversation(umo, cid)
            req = ProviderRequest(prompt=CANARY, conversation=conversation)
            event.set_extra("provider_request", req)
            assert id(event) not in instance.pending
        else:
            event = await begin()
            if mode != "paused":
                assert instance.pending[id(event)]["room"] is a
                assert a.metrics["kind"] == "request"
            else:
                assert a.data["paused"] and a.metrics is None
        if mode == "evicted":
            # Retain the events so eviction cannot be confused with weakref cleanup.
            others = [await request() for _ in range(257)]
            assert id(event) not in instance.pending
            assert id(others[-1]) in instance.pending
        other_id = await conversations.new_conversation(umo, platform_id="offline")
        assert other_id != cid
        assert await conversations.get_curr_conversation_id(umo) == other_id
        b = desk.room(umo, other_id)
        for kind in ("response", "tool", "plugin", "done"):
            desk.control(
                b, dict(op="set", name=kind, condition=f"kind == '{kind}'", once=True)
            )
        desk.control(
            b,
            dict(
                op="set",
                name="keep",
                condition="kind == 'request'",
                stop_when="kind == 'plugin'",
            ),
        )
        before = copy.deepcopy(b.data)
        saved = b.path.read_bytes()
        if mode == "ended":
            await fire(event, EventType.OnAgentDoneEvent, done, response)
            assert id(event) not in instance.pending
        await fire(event, EventType.OnLLMResponseEvent, response)
        if mode == "active":
            assert a.metrics["kind"] == "response"
        await fire(
            event,
            EventType.OnLLMToolRespondEvent,
            SimpleNamespace(name=CANARY),
            {},
            SimpleNamespace(content=[], isError=False),
        )
        if mode == "active":
            assert a.metrics["kind"] == "tool"
        await fire(
            event,
            EventType.OnPluginErrorEvent,
            CANARY,
            CANARY,
            ValueError(CANARY),
            CANARY,
        )
        if mode == "active":
            assert a.metrics["kind"] == "plugin"
            assert a.data["pending"]["reasons"] == ["owner"]
            await desk.process(a)
            assert a.data["wakes"] == 1 and calls[0]["event"]["kind"] == "plugin"
        await fire(event, EventType.OnAgentDoneEvent, done, response)
        if mode == "active":
            assert a.metrics["kind"] == "done"
        elif mode in ("paused", "pre_upgrade"):
            assert a.metrics is None
        await desk.process(b)
        assert b.metrics is None and b.data == before, mode
        assert b.board.dump() == before["rules"] and b.path.read_bytes() == saved, mode
        assert len(calls) == int(mode == "active") and not desk.stats["errors"], mode
        emit("attribution", mode=mode, owner_calls=len(calls), other_untouched=True)

    async def recovery():
        desk = instance.service
        room = desk.room(umo, cid)
        desk.control(
            room,
            dict(
                op="set",
                name="watch",
                condition="kind == 'response' and not success",
                stop_when="kind == 'response' and success",
            ),
        )
        keep = desk.control(room, dict(op="set", name="keep", after_seconds=3600))
        worker = asyncio.create_task(desk.worker())
        try:
            event = await begin()
            failure = LLMResponse("err", completion_text=CANARY)
            await fire(event, EventType.OnLLMResponseEvent, failure)
            await asyncio.wait_for(answered.wait(), timeout=5)
            assert calls[0]["reasons"] == ["watch"] and not calls[0]["event"]["success"]
            assert room.data["wakes"] == 1 and len(room.data["history"]) == 2
            assert room.data["last"]["note"] == "offline result"
            assert room.board.dump()[0]["last_hit"] is not None
            await fire(event, EventType.OnAgentDoneEvent, done, failure)
            recovered = await begin()
            await fire(recovered, EventType.OnLLMResponseEvent, response)
            assert room.metrics["success"] and desk.stats["retired"] == 1
            assert room.board.dump() == room.data["rules"] == [keep["rule"]]
            await fire(recovered, EventType.OnAgentDoneEvent, done, response)
            assert not room.data["pending"] and not room.busy and not instance.pending
            assert not desk.stats["errors"] and not room.data["failures"]
            assert not worker.done() and len(calls) == 1
            assert json.loads(room.path.read_bytes()) == room.data
            emit(
                "automatic_stop", simulated_calls=1, retired=1, unrelated_retained=True
            )
        finally:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker

    assert not instance.pending
    for mode in ("same", "active", "paused", "evicted", "ended", "pre_upgrade"):
        calls.clear()
        answered.clear()
        desk = module.Desk(root / "probes" / mode, model)
        with (
            patch.object(instance, "service", desk),
            patch.object(instance, "pending", instance.pending.copy()),
        ):
            try:
                assert await conversations.get_curr_conversation_id(umo) == cid
                if mode == "same":
                    await recovery()
                else:
                    await switched(mode)
            finally:
                await conversations.switch_conversation(umo, cid)


async def exercise(root, dest, version):
    from astrbot.core import LogBroker, LogManager, astrbot_config, db_helper, logger
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.star import star_manager as registry
    from astrbot.core.star.context import Context
    from astrbot.core.star.updater import _PluginUpdater

    metadata = _PluginUpdater.inspect_plugin_archive(str(root / "candidate.zip"))[
        "metadata"
    ]
    assert metadata["name"] == NAME and metadata["version"] == VERSION
    assert metadata["astrbot_version"] == HOST_RANGE
    emit("archive_validated", name=NAME, version=VERSION)
    assert Path(db_helper.db_path).resolve().is_relative_to(root)
    await db_helper.initialize()
    broker = LogBroker()
    LogManager.set_queue_handler(logger, broker)
    ctx = Context(
        event_queue=asyncio.Queue(),
        config=astrbot_config,
        db=db_helper,
        provider_manager=None,
        platform_manager=SimpleNamespace(get_insts=lambda: []),
        conversation_manager=ConversationManager(db_helper),
        message_history_manager=None,
        persona_manager=None,
        astrbot_config_mgr=None,
        knowledge_base_manager=None,
        cron_manager=None,
    )
    manager = registry.PluginManager(ctx, astrbot_config)
    manager.reserved_plugin_path = str(root / "empty-builtins")
    assert Path(manager.plugin_store_path).resolve() == dest.parent
    assert Path(manager.plugin_config_path).resolve() == root / "data/config"
    assert [m["pname"] for m in manager._get_plugin_modules()] == [NAME]
    handlers = registry.star_handlers_registry
    assert not registry.star_map and not registry.star_registry and not handlers
    baseline = asyncio.all_tasks()
    log_handlers = tuple(logger.handlers)
    assert not listeners()

    async def load(first):
        ok, error = await manager.reload(NAME, load_if_missing=first)
        assert ok, error
        await asyncio.sleep(0)
        assert set(registry.star_map) == {ENTRY} and len(registry.star_registry) == 1
        meta = registry.star_map[ENTRY]
        assert meta.initialized and meta.activated and not meta.reserved
        assert meta.name == NAME and meta.version.lstrip("v") == VERSION
        assert Path(meta.module.__file__).resolve() == dest / "main.py"
        instance = meta.star_cls
        assert type(instance) is meta.module.SystemWatchdog and instance.running
        assert instance.context is ctx
        assert instance.service is not None and instance.service.model is None
        assert instance.service.path.resolve().is_relative_to(root / "data/plugin_data")
        assert len(instance.jobs) == 1 and all(not job.done() for job in instance.jobs)
        assert set(instance.jobs) == asyncio.all_tasks() - baseline
        hooks = handlers.get_handlers_by_module_name(ENTRY)
        assert len(hooks) == len(handlers) == len(ARITY)
        assert {h.event_type.name for h in hooks} == ARITY.keys()
        for h in hooks:
            assert (
                h.enabled
                and handlers.get_handler_by_full_name(h.handler_full_name) is h
            )
            assert (
                isinstance(h.handler, functools.partial)
                and h.handler.args[0] is instance
            )
            assert handlers.get_handlers_by_event_type(
                h.event_type, plugins_name=[NAME]
            ) == [h]
            inspect.signature(h.handler).bind(*([None] * ARITY[h.event_type.name]))
            if h.event_type.name == "AdapterMessageEvent":
                command_filters(h, astrbot_config)
            else:
                assert inspect.iscoroutinefunction(h.handler)
        (command,) = [h for h in hooks if h.event_type.name == "AdapterMessageEvent"]
        assert tuple(logger.handlers) == log_handlers and not listeners()
        emit(
            "loaded" if first else "reloaded",
            version=meta.version,
            hooks=len(hooks),
            admin_only=True,
            listeners=0,
            tasks=len(instance.jobs),
        )
        return instance, command

    async def stopped(instance, previous):
        await asyncio.sleep(0)
        assert not instance.running and not instance.jobs and not instance.pending
        assert instance.service is None
        assert all(t.done() for t in previous)
        assert tuple(logger.handlers) == log_handlers and not listeners()

    try:
        original, command = await load(True)
        await check_usage(sys.modules[ENTRY], version)
        umo = message().unified_msg_origin
        await check_no_conversation(original, command, astrbot_config, umo)
        conversations = ctx.conversation_manager
        cid = await conversations.new_conversation(umo, platform_id="offline")
        assert cid and await conversations.get_curr_conversation_id(umo) == cid
        emit("conversation_created", selected=True)
        room = await dispatch(original, cid)
        rule = await add_rule(original, command, astrbot_config, room)
        assert json.loads(
            original.command(
                room,
                '试算 {"kind":"tool","structured":true} | kind == "tool" and structured == true',
            )
        )["matched"]
        assert (
            json.loads(
                original.command(
                    room,
                    '试算 {"kind":"tool","structured":true} | kind == "tool" and not structured',
                )
            )["matched"]
            is False
        )
        assert json.loads(original.command(room, "列表"))["name"] == "demo"
        from astrbot.core.provider.entities import LLMResponse

        module = sys.modules[ENTRY]

        from astrbot.core.provider.provider import Provider

        async def local_provider(**kw):
            assert kw["request_max_retries"] == 1 and kw["system_prompt"]
            if kw["func_tool"] is None:
                assert kw["prompt"] == "旧内容"
                assert not kw.get("contexts")
                return LLMResponse("assistant", completion_text="简要回顾")
            assert kw["prompt"] == "测试" and kw["contexts"] == []
            (tool,) = kw["func_tool"].openai_schema()
            assert tool["function"]["name"] == "wake_board"
            params = tool["function"]["parameters"]
            assert set(params["required"]) == set(params["properties"])
            assert params["additionalProperties"] is False
            return LLMResponse(
                "tool",
                tools_call_name=["wake_board"],
                tools_call_args=[dict(op="set", name="probe", after_seconds=5)],
            )

        async def lookup(provider_id):
            assert provider_id == "local"
            return Mock(spec=Provider, text_chat=local_provider)

        # Exercise the real Context.llm_generate and ToolSet serialization.
        providers = SimpleNamespace(get_provider_by_id=lookup)
        with patch.object(ctx, "provider_manager", providers):
            fake = module.Investigator(ctx, "local", 128000)
            _, actions = await fake.ask("测试", [])
            assert actions == [dict(op="set", name="probe", after_seconds=5)]
            assert await fake.summarize("旧内容") == "简要回顾"
        emit(
            "tool_role",
            simulated=True,
            host_generate=True,
            actions=len(actions),
            summary_tools=False,
        )
        path = room.path
        tasks = asyncio.all_tasks() - baseline
        fresh, fresh_command = await load(False)
        assert fresh is not original and type(fresh) is not type(original)
        await stopped(original, tasks)
        assert await conversations.get_curr_conversation_id(umo) == cid
        restored = fresh.service.room(umo, cid)
        listed = await admin_command(fresh_command, astrbot_config, "列表")
        assert json.loads(listed) == rule
        assert restored is not room and restored.path == path
        assert fresh.service.control(restored, {"op": "list"}) == {"rules": [rule]}
        assert restored.data == json.loads(path.read_text("utf-8"))
        emit("rules_restored", rules=1, same_conversation=True, raw_probe_stored=False)
        assert await dispatch(fresh, cid) is restored
        await check_attribution(fresh, root, cid)
        assert fresh.service.room(umo, cid) is restored
        tasks = asyncio.all_tasks() - baseline
        assert dest == root / "data/plugins" / NAME
        await manager.uninstall_plugin(NAME)
        await stopped(fresh, tasks)
        assert (
            not dest.exists() and not registry.star_map and not registry.star_registry
        )
        assert not handlers and not handlers.star_handlers_map and not listeners()
        assert (
            not broker.subscribers
            and not broker._subscriber_loops
            and not broker._pending_callbacks
        )
        assert not manager._get_plugin_related_modules(NAME)
        assert not asyncio.all_tasks() - baseline
        assert CANARY not in path.read_text("utf-8")
        emit(
            "uninstalled",
            hooks=0,
            listeners=0,
            tasks=0,
            modules=0,
            raw_probe_stored=False,
        )
    finally:
        await ctx.agent.close()
        await db_helper.engine.dispose()


def main():
    if not (
        __debug__
        and sys.flags.isolated
        and sys.dont_write_bytecode
        and sys.flags.utf8_mode
    ):
        raise SystemExit("Use python -I -B -X utf8")
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    source = Path(sys.argv[1]).resolve()
    if source.name != "astrbot":
        source = source / "astrbot"
    assert (source / "core/star/star_manager.py").is_file()
    archive = Path(sys.argv[2]).resolve(strict=True)
    assert archive.suffix.lower() == ".zip"
    platform.uname()
    origin = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="watchdog-host-") as temp:
        root = Path(temp).resolve()
        dest = root / "data/plugins" / NAME
        stage(dest, archive)
        try:
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                with asyncio.Runner() as loop:
                    # Windows may create a socket pair for the event loop's own wakeups.
                    loop.get_loop()
                    attempts, version = isolate(root, source)
                    loop.run(exercise(root, dest, version))
                    assert not attempts, attempts
        finally:
            os.chdir(origin)
    emit("ok", host=version, network=False)


if __name__ == "__main__":
    main()
