"""AstrBot adapter for the isolated self-wake workbench."""

import asyncio
import contextlib
import json
import time
import weakref
from collections import OrderedDict
from typing import Any

from astrbot import __version__ as HOST_VERSION
from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.context.truncator import ContextTruncator
from astrbot.core.star.filter.command import GreedyStr

from .agent import Investigator, window
from .desk import Desk, digest, encode
from .telemetry import classify_failure, in_background

NAME = "astrbot_plugin_system_watchdog"
VERSION = "0.2.3"
_ORIGIN = "_" + NAME + "_origin"


class MissingConversation(ValueError):
    """A persistent action needs a stable conversation ID."""


def get(obj, key, default=None):
    return (
        obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
    )


def images(parts):
    return (
        sum(get(p, "type") in ("image_url", "image", "input_image") for p in parts)
        if isinstance(parts, (tuple, list))
        else 0
    )


def elapsed(run):
    return max(0, int(1000 * (time.monotonic() - run["started"])))


def usage_size(run_context, run):
    original = list(run_context.messages)
    values = original
    counter = EstimateTokenCounter()
    trusted = run["trusted"]
    cfg = run["compression"]
    turns = cfg.get("max_turns", -1)
    if turns != -1:
        drop = cfg.get("trim_turns", 1)
        values = ContextTruncator().truncate_by_turns(
            values,
            keep_most_recent_turns=turns,
            drop_turns=max(1, min(max(1, drop), turns - 1 if turns > 0 else drop)),
        )
    # 4.30.5 discounts trusted usage if the host dropped older turns.
    # Preserve 4.30.4's accounting, including its treatment of trusted counts.
    if HOST_VERSION == "4.30.5" and values is not original and trusted > 0:
        total = counter.count_tokens(original)
        trusted = (
            int(trusted * counter.count_tokens(values) / total) if total > 0 else 0
        )
    return counter.count_tokens(values, trusted)


@register(NAME, "zjj1280637679-ship-it", "暗智能体自唤醒工作台", VERSION)
class SystemWatchdog(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.cfg = dict(config or {})
        self.running = False
        self.service = None
        self.pending = OrderedDict()
        self.jobs = set()

    async def initialize(self):
        if self.running or not self.cfg.get("enabled", True):
            return
        provider = str(self.cfg.get("wake_provider_id") or "").strip()
        own = self.cfg.get("own_window", 128000)
        if type(own) is not int or not 4096 <= own <= 2000000:
            raise ValueError("own_window must be 4096..2000000")
        if (
            type(self.cfg.get("redline_window", 0)) is not int
            or self.cfg.get("redline_window", 0) < 0
        ):
            raise ValueError("Invalid redline_window")
        model = Investigator(self.context, provider, own) if provider else None
        sessions = [u.strip() for u in self.cfg.get("sessions", []) if u.strip()]
        self.service = Desk(StarTools.get_data_dir(NAME), model, allowed=sessions)
        self.jobs.add(asyncio.create_task(self.service.worker(), name=NAME + ".worker"))
        self.running = True

    async def terminate(self):
        self.running = False
        if self.service is not None:
            self.service.stop()
        for task in self.jobs:
            task.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        self.jobs.clear()
        self.pending.clear()
        self.service = None

    def _allowed(self, event):
        return (
            self.running
            and not in_background.get()
            and not (
                get(event, "source") == "plugin" and get(event, "source_id") == NAME
            )
        )

    async def _room(self, event, cid=None, *, strict=False, require_cid=False):
        umo = event.unified_msg_origin
        if not self._allowed(event) or not umo:
            return None
        desk = self.service
        try:
            manager = getattr(self.context, "conversation_manager", None)
            if cid is None and manager is not None:
                cid = await manager.get_curr_conversation_id(umo)
            if (
                self.service is not desk
                or not self._allowed(event)
                or umo != event.unified_msg_origin
            ):
                return None
            if require_cid and not cid:
                raise MissingConversation
            return desk.room(umo, cid or "")
        except MissingConversation:
            raise
        except Exception:
            # Storage/host lookup failures must not escape an observation hook.
            desk.stats["errors"] += 1
            if strict:
                raise ValueError("Private conversation state unavailable") from None
            return None

    def _run(self, event, *, finish=False):
        """Use id only as an index, never as proof of identity or session."""
        key = id(event)
        run = self.pending.get(key)
        if not run:
            return None
        if run["owner"]() is not event or run["scope"] != digest(
            event.unified_msg_origin or ""
        ):
            self.pending.pop(key, None)
            return None
        if finish:
            self.pending.pop(key, None)
        return run

    def _emit(
        self, room, kind, source, *, check=False, code="ok", level="info", **metrics
    ):
        if not self.running or not room:
            return
        try:
            event = dict(kind=kind, source=source, code=code, level=level)
            event.update({k: v for k, v in metrics.items() if v is not None})
            self.service.observe(room, event, check_line=check)
        except Exception:
            self.service.stats["errors"] += 1

    async def _window(self, event, compression):
        override = self.cfg.get("redline_window")
        if override:
            return override
        provider = None
        with contextlib.suppress(Exception):
            selected = event.get_extra("selected_provider")
            if selected:
                provider = self.context.get_provider_by_id(selected)
            if not provider:
                provider = await self.context.get_using_provider_async(
                    umo=event.unified_msg_origin
                )
        return window(provider, compression.get("fallback_max_tokens", 128000))

    @filter.on_llm_request()
    async def request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._allowed(event):
            return
        desk = self.service
        origin = event.unified_msg_origin
        existing = self._run(event)
        if existing and existing.get("begun"):
            return
        self.pending.pop(id(event), None)
        # A late callback can outlive the bounded request map. Mark the event
        # before any await, including requests we must ignore (e.g. pause).
        try:
            setattr(event, _ORIGIN, "")
        except (AttributeError, TypeError):
            desk.stats["errors"] += 1
            return
        conv = get(req, "conversation")
        room = await self._room(event, get(conv, "cid"))
        if not room or room.data["paused"]:
            return
        compression = {}
        with contextlib.suppress(Exception):
            config = self.context.get_config(event.unified_msg_origin)
            compression = (
                config.get("agent", {}).get("config", {}).get("compression", {}) or {}
            )
        history = sum(images(get(m, "content")) for m in req.contexts or ())
        trusted = get(conv, "token_usage", 0)
        limit = await self._window(event, compression)
        if (
            self.service is not desk
            or not self._allowed(event)
            or origin != event.unified_msg_origin
        ):
            return
        key, pending = id(event), self.pending

        def release(owner):
            if pending.get(key, {}).get("owner") is owner:
                pending.pop(key, None)

        try:
            owner = weakref.ref(event, release)
        except TypeError:
            # Unsupported event classes cannot safely be correlated by address.
            self.service.stats["errors"] += 1
            return
        while len(self.pending) >= 256:
            self.pending.popitem(last=False)
        run = dict(
            owner=owner,
            scope=digest(origin),
            room=room,
            trusted=trusted if type(trusted) is int and trusted > 0 else 0,
            compression=compression,
            started=time.monotonic(),
            hop=0,
            last="",
            repeat=0,
            metrics=dict(
                history_images=history,
                images=history
                + len(req.image_urls or ())
                + images(req.extra_user_content_parts),
                context_limit=limit,
            ),
        )
        setattr(event, _ORIGIN, room.path.stem)
        self.pending[id(event)] = run

    @filter.on_agent_begin()
    async def begin(self, event: AstrMessageEvent, run_context: Any):
        run = self._run(event)
        if (
            not self._allowed(event)
            or not run
            or get(get(run_context, "context"), "is_subagent", False)
        ):
            return
        if run.get("begun"):
            return
        run["begun"] = True
        try:
            size = usage_size(run_context, run)
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            self.service.stats["estimate_failed"] += 1
            size = run["trusted"] or None
        self._emit(
            run["room"],
            "request",
            "provider",
            check=size is not None,
            input_tokens=size,
            **run["metrics"],
        )

    @filter.on_llm_response()
    async def response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self._allowed(event) or get(resp, "is_chunk"):
            return
        run = self._run(event)
        if not run:
            return
        room = run["room"]
        usage = get(resp, "usage")
        bad = get(resp, "role") == "err"
        self._emit(
            room,
            "response",
            "provider",
            input_tokens=get(usage, "input"),
            output_tokens=get(usage, "output"),
            elapsed_ms=elapsed(run),
            success=not bad,
            level="error" if bad else "info",
            code=classify_failure(get(resp, "completion_text")) if bad else "ok",
            **run["metrics"],
        )

    @filter.on_llm_tool_respond()
    async def tool(
        self, event: AstrMessageEvent, tool: Any, tool_args: Any, tool_result: Any
    ):
        if not self._allowed(event):
            return
        run = self._run(event)
        if not run:
            return
        room = run["room"]
        name = digest(str(get(tool, "name") or ""))
        run["repeat"] = run["repeat"] + 1 if run["last"] == name else 1
        run["last"] = name
        run["hop"] += 1
        extra = dict(repeat=run["repeat"], hop=run["hop"])
        if tool_result is not None:
            parts = get(tool_result, "content") or []
            extra.update(
                outputs=len(parts),
                images=images(parts),
                structured=get(tool_result, "structuredContent") is not None,
                tool_chars=sum(
                    len(t) for p in parts if isinstance(t := get(p, "text"), str)
                ),
            )
        failed = bool(get(tool_result, "isError"))
        self._emit(
            room,
            "tool",
            "tools",
            success=not failed if tool_result is not None else None,
            code="tool_failed" if failed else "ok",
            level="error" if failed else "info",
            **extra,
        )

    @filter.on_agent_done()
    async def done(
        self, event: AstrMessageEvent, run_context: Any, response: LLMResponse | None
    ):
        if not self._allowed(event):
            return
        if get(get(run_context, "context"), "is_subagent", False):
            entry = self._run(event)
            if entry and not entry.get("begun"):
                self.pending.pop(id(event), None)
            return
        run = self._run(event, finish=True)
        if not run:
            return
        room = run["room"]
        reason = get(run_context, "run_end_reason")
        reason = get(reason, "value", reason)
        bad = reason == "error" or get(response, "role") == "err"
        code = (
            classify_failure(get(run_context, "run_error"))
            if bad
            else (str(reason) if reason in ("cancelled", "max_steps") else "ok")
        )
        self._emit(
            room,
            "done",
            "agent",
            code=code,
            level="error" if bad else "info",
            success=code == "ok" and response is not None,
            hop=run["hop"],
            elapsed_ms=elapsed(run),
        )

    @filter.on_plugin_error()
    async def plugin_error(
        self,
        event: AstrMessageEvent,
        plugin_name: str,
        handler_name: str,
        error: Exception,
        traceback_text: str,
    ):
        if not self._allowed(event) or plugin_name == NAME:
            return
        run = self._run(event)
        if run:
            room = run["room"]
        else:
            # A standalone plugin error need not have an LLM request. For
            # a finished/evicted request only its original room may receive it.
            origin = getattr(event, _ORIGIN, None)
            # A request from before installation or an older plugin may
            # have no marker. It is not a standalone plugin error.
            if origin == "" or (
                origin is None and event.get_extra("provider_request") is not None
            ):
                return
            room = await self._room(event)
            if origin is not None and (not room or room.path.stem != origin):
                return
        if room:
            self._emit(
                room,
                "plugin",
                "plugin",
                code="unknown",
                level="error",
                success=False,
                fingerprint=digest(
                    encode(
                        [
                            room.path.stem,
                            plugin_name,
                            handler_name,
                            type(error).__name__,
                        ]
                    )
                ),
            )

    def command(self, room, text):
        op, _, rest = text.strip().partition(" ")
        rest = rest.strip()
        desk = self.service
        if op in ("", "状态", "工作台"):
            count = len(desk.control(room, {"op": "list"})["rules"])
            d = room.data
            mode = "暂停" if d["paused"] else "仅本地" if not desk.model else "运行"
            if any(t.done() for t in self.jobs):
                mode = "后台已停止"
            return (
                f"暗智能体 v{VERSION} · {mode} · 本会话\n"
                f"默认仅主对话越过压缩红线唤醒 · 自定义 {count} 条\n"
                f"已完成 {d['wakes']} 次 · 失败 {d['failures']} 次 · 内部错误 {desk.stats['errors']} 次\n"
                f"私有历史 {len(d['history']) // 2} 轮 · 普通摘要 {d['summaries']} 次\n"
                + (
                    "历史超预算或摘要失败。可调整模型窗口，或用 /syswatch 归档历史 。\n"
                    if d["error"] == "CompactError"
                    else ""
                )
                + f"待处理 {int(bool(d['pending']))} · 执行中 {int(room.busy)} · 最近错误 {d['error'] or '无'}\n"
                "/syswatch 帮助 · 列表 · 添加 · 试算 · 设置 · 定时 · 撤销 · 唤醒 · 最近 · 暂停 · 恢复"
            )
        if op == "帮助":
            return (
                "管理员私聊可用，本对话独立。先试算，再按需设置。\n"
                '/syswatch 试算 {"kind":"request","history_images":9} | kind == \'request\' and history_images >= 8\n'
                "/syswatch 添加 图片回看 kind == 'request' and history_images >= 8\n"
                "用 设置 指定 stop_when，条件满足即在本地撤销，无需唤醒模型。\n"
                '/syswatch 设置 {"op":"set","name":"慢响应","condition":"kind == \'response\' and elapsed_ms > 6000","stop_when":"kind == \'response\' and success and elapsed_ms <= 2000"}\n'
                "/syswatch 定时 确认 600\n"
                "/syswatch 撤销 图片回看\n"
                "/syswatch 唤醒 请设置工具连续重复 4 次才提醒自己检查的规则。\n"
                "规则默认有效 7 天，冷却 300 秒。仅本地模式下不调用模型。\n窗口缩小时可归档历史，恢复历史须提供归档号且当前私有历史为空。"
            )
        if op == "最近":
            return encode(room.data["last"] or {"记录": "暂无"})[:2600]
        if op == "列表":
            rules = desk.control(room, {"op": "list"})["rules"]
            return "\n".join(encode(row) for row in rules) or "暂无自定义唤醒。"
        if op in ("暂停", "恢复"):
            action = {"op": "pause", "value": op == "暂停"}
        elif op == "唤醒":
            action = {"op": "wake", "text": rest}
        elif op == "归档历史":
            action = {"op": "archive"}
        elif op == "恢复历史":
            action = {"op": "restore", "id": rest}
        elif op == "撤销":
            action = {"op": "remove", "name": rest}
        elif op == "添加":
            name, _, cond = rest.partition(" ")
            action = {"op": "set", "name": name, "condition": cond.strip()}
        elif op == "定时":
            name, _, seconds = rest.partition(" ")
            action = {"op": "set", "name": name, "after_seconds": int(seconds)}
        elif op in ("试算", "测试"):
            sample, sep, cond = rest.partition(" | ")
            if not sep and not room.metrics:
                return '本对话还没有事件。可指定样本，例如 /syswatch 试算 {"count":3} | count > 2'
            action = {
                "op": "test",
                "condition": cond if sep else rest,
                "event": json.loads(sample) if sep else room.metrics or {},
            }
        elif op == "设置":
            action = json.loads(rest)
            if type(action) is not dict or action.get("op") != "set":
                raise ValueError("Expected a set action")
        else:
            return "使用 /syswatch 状态 查看命令。"
        return encode(desk.control(room, action))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("syswatch")
    async def manage(self, event: AstrMessageEvent, text: GreedyStr):
        """当前私聊的自唤醒工作台。"""
        if not event.is_admin() or not event.is_private_chat():
            yield event.plain_result("仅支持管理员私聊。")
            return
        try:
            op = text.strip().partition(" ")[0]
            read_only = op in (
                "",
                "状态",
                "工作台",
                "帮助",
                "试算",
                "测试",
                "列表",
                "最近",
            )
            room = await self._room(event, strict=True, require_cid=not read_only)
            reply = (
                self.command(room, text)
                if room
                else "工作台未启用或当前会话不在范围内。"
            )
        except MissingConversation:
            reply = (
                "当前私聊还没有对话编号。请先发一条普通消息，"
                "等机器人回复后再发这条命令。也可以先用 /syswatch 试算。"
            )
        except (ValueError, TypeError, OSError, RecursionError) as exc:
            reply = (
                "未执行。请检查命令、模型设置、当前状态或存储。" + type(exc).__name__
            )
        yield event.plain_result(reply)
