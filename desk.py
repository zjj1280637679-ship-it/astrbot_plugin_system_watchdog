"""Local triggers, one private history per conversation. No plugin dependencies."""

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
import weakref
from collections import Counter, OrderedDict, deque
from pathlib import Path
from statistics import median

from .conditions import compile_rule, validate_event
from .memory import compact
from .telemetry import in_background
from .wakeboard import Board, MAX_RULES, RESERVED


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.blake2s(value.encode(), digest_size=16).hexdigest()


def _storage_path(folder, filename_length):
    """Use extended Windows paths when a child could reach MAX_PATH."""
    if os.name == "nt":
        absolute = os.path.abspath(folder)
        if len(absolute.encode("utf-16-le")) // 2 + 1 + filename_length >= 260:
            if absolute.startswith(("\\\\?\\", "\\\\.\\")):
                return Path(absolute)
            if absolute.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + absolute[2:])
            return Path("\\\\?\\" + absolute)
    return folder


def save(path, state):
    data = encode(state).encode("utf-8")
    if len(data) > 8_000_000 or path.is_symlink():
        raise ValueError("Invalid state")
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def protect(job, names):
    """Old instructions must not overwrite later edits, even after a restart."""
    if not job:
        return None
    return dict(job, blocked=sorted(set(job.get("blocked", ())) | names))


def samples(job):
    return job.get("samples") or {n: job.get("event") for n in job["reasons"]}


def latest_sample(events, kept):
    return next((events[n] for n in reversed(kept) if events.get(n) is not None), None)


def replay(inflight, pending):
    if not inflight or not pending:
        return inflight or pending
    names = [n for n in inflight["reasons"] if n not in pending["reasons"]] + pending[
        "reasons"
    ]
    ordinary = [n for n in names if n not in RESERVED][-MAX_RULES:]
    kept = [n for n in names if n in RESERVED or n in ordinary]
    job = dict(
        pending, reasons=kept, manual=pending.get("manual") or inflight.get("manual")
    )
    for field in ("deadlines", "stop_checks"):
        values = {**inflight.get(field, {}), **pending.get(field, {})}
        job[field] = {n: values[n] for n in kept if n in values}
    events = {**samples(inflight), **samples(pending)}
    job["samples"] = {n: events.get(n) for n in kept}
    job["event"] = latest_sample(events, kept)
    # A newer explicit request is allowed to change a previously revoked rule.
    if pending.get("manual") and not inflight.get("manual"):
        return job
    return protect(job, set(inflight.get("blocked", ())))


def without(job, names):
    """Drop only affected wake causes, including already-consumed timers."""
    if not job or not names.intersection(job["reasons"]):
        return job
    kept = [n for n in job["reasons"] if n not in names]
    if not kept:
        return None
    events = samples(job)
    return dict(
        job,
        reasons=kept,
        samples={n: events.get(n) for n in kept},
        event=latest_sample(events, kept),
        deadlines={n: t for n, t in job.get("deadlines", {}).items() if n in kept},
        stop_checks={n: c for n, c in job.get("stop_checks", {}).items() if n in kept},
    )


def validate_pending(job):
    """Reject a partial journal before the worker or a host hook can use it."""
    if job is None:
        return
    if not isinstance(job, dict) or type(job.get("at")) is not int:
        raise ValueError("Invalid wake record")
    reasons = job.get("reasons")
    if not isinstance(reasons, list) or not 1 <= len(reasons) <= MAX_RULES + len(
        RESERVED
    ):
        raise ValueError("Invalid wake reasons")
    for group in (reasons, job.get("blocked", [])):
        if not isinstance(group, list) or not all(
            isinstance(n, str) and 0 < len(n) <= 32 for n in group
        ):
            raise ValueError("Invalid rule name")
    if job.get("manual") is not None and not isinstance(job["manual"], str):
        raise ValueError("Invalid manual request")
    if job.get("event") is not None:
        validate_event(job["event"])
    for field in ("deadlines", "stop_checks", "samples"):
        entries = job.get(field, {})
        if not isinstance(entries, dict) or entries.keys() - set(reasons):
            raise ValueError("Invalid wake metadata")
        for value in entries.values():
            if field == "deadlines":
                if type(value) not in (int, float) or not 0 <= value <= 10**15:
                    raise ValueError("Invalid deadline")
            elif field == "stop_checks":
                compile_rule(value)
            elif value is not None:
                validate_event(value)


class Room:
    def __init__(self, path, state=None, *, retain=None):
        self.path = path
        self._retain = retain
        self.data = dict(
            rules=[],
            history=[],
            pending=None,
            last=None,
            paused=False,
            above=False,
            wakes=0,
            summaries=0,
            failures=0,
            error="",
        )
        if state is not None:
            if not isinstance(state, dict) or state.keys() != self.data.keys():
                raise ValueError("Unexpected private state")
            if not isinstance(state["history"], list) or len(state["history"]) % 2:
                raise ValueError("Unexpected history")
            validate_pending(state["pending"])
            for k in ("summaries", "wakes", "failures"):
                if type(state[k]) is not int or state[k] < 0:
                    raise ValueError("Unexpected counter")
            self.data.update(state)
        self.board = Board(self.data["rules"])
        self.revision = 0
        self.metrics = None
        self.busy = False
        self.inflight = None
        self.counts = OrderedDict()
        self.response_times = deque(maxlen=16)
        self.calls = deque()

    def commit(self, *, board=None, keep_inflight=None, **edits):
        draft = dict(self.data, **edits)
        draft["rules"] = (board or self.board).dump()
        if (
            self.inflight is not None
            and (keep_inflight or board is None)
            and "last" not in edits
            and "failures" not in edits
            and (keep_inflight or "pending" not in edits or edits["pending"])
        ):
            save(
                self.path,
                dict(
                    draft,
                    pending=replay(keep_inflight or self.inflight, draft["pending"]),
                ),
            )
        else:
            save(self.path, draft)
        if self._retain is not None:
            self._retain(self)
            self._retain = None
        self.data = draft
        if board is not None:
            self.board = board

    def measure(self, event, now):
        validate_event(event)
        e = dict(event)
        kind = e["kind"]
        key = (kind, e.get("source"), e.get("code"), e.get("fingerprint"))
        first, n = self.counts.get(key, (now, 0))
        if now - first >= 300:
            first, n = now, 0
        self.counts[key] = (first, n + 1)
        if len(self.counts) > 128:
            self.counts.popitem(last=False)
        e.update(count=n + 1, age_s=max(0, int(now - first)))
        if kind == "response":
            if len(self.response_times) >= 3:
                e["baseline_ms"] = int(median(self.response_times))
            if e.get("success") and "elapsed_ms" in e:
                self.response_times.append(e["elapsed_ms"])
        self.metrics = e
        return e


class Desk:
    """Events and commands mutate state on one loop. Model jobs have no host tools."""

    def __init__(self, path, model=None, *, allowed=(), clock=time.time):
        # Two 32-character hashes, a hyphen and the .json suffix.
        self.path = _storage_path(Path(path) / "desk-v2", 70)
        self.path.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.clock = clock
        self.allowed = {digest(x) for x in allowed}
        # Disk-backed rooms stay registered for timers. Bound only the recent
        # measurements cache, never the number of live requests or wake jobs.
        self.rooms = {}
        self._observing = weakref.WeakValueDictionary()
        self._recent = OrderedDict()
        self.stats = Counter()
        self._stopping = False
        self.changed = asyncio.Event()
        self.changed.set()
        for p in self.path.glob("*.json"):
            # Copies and exports must never turn into extra billed jobs.
            if not re.fullmatch(r"[0-9a-f]{32}-[0-9a-f]{32}\.json", p.name):
                continue
            if self.allowed and p.stem.split("-")[0] not in self.allowed:
                continue
            try:
                if p.is_symlink() or p.stat().st_size > 8_000_000:
                    raise ValueError("Invalid file")
                room = Room(p, json.loads(p.read_text("utf-8")))
                self.rooms[p.stem] = room
            except (OSError, ValueError, TypeError, RecursionError):
                self.stats["unreadable"] += 1

    def _retain(self, room):
        key = room.path.stem
        self.rooms[key] = room
        self._recent.pop(key, None)
        self._observing.pop(key, None)

    def room(self, umo, cid=""):
        tag = digest(umo)
        if not umo or (self.allowed and tag not in self.allowed):
            return None
        key = tag + "-" + digest(str(cid or ""))
        if key in self.rooms:
            return self.rooms[key]
        room = self._observing.get(key)
        if room is None:
            p = self.path / (key + ".json")
            if p.exists():
                raise ValueError("Existing unreadable state, original retained")
            room = Room(p, retain=self._retain)
            self._observing[key] = room
        self._recent[key] = room
        self._recent.move_to_end(key)
        if len(self._recent) > 256:
            self._recent.popitem(last=False)
        return room

    def _revoke(self, room, draft, names):
        # A late model reply may not install an old rule after an outside edit.
        pending = room.data["pending"]
        if room.inflight and names.isdisjoint(room.inflight["reasons"]):
            # An unrelated request should finish once, without overwriting newer edits.
            inflight = protect(room.inflight, names)
            room.commit(
                board=draft,
                pending=protect(without(pending, names), names),
                keep_inflight=inflight,
            )
            room.inflight = inflight
        else:
            pending = replay(room.inflight, pending)
            room.commit(board=draft, pending=protect(without(pending, names), names))
            room.revision += 1
            room.inflight = None
        self.changed.set()

    def _retire(self, room, event=None):
        now = self.clock()
        names = room.board.retiring(now, event)
        for job in (room.data["pending"], room.inflight):
            if job:
                names.update(
                    n for n, end in job.get("deadlines", {}).items() if now >= end
                )
                if event is not None:
                    # A one-shot has already disappeared from the board.
                    for name, source in job.get("stop_checks", {}).items():
                        try:
                            if compile_rule(source)(event):
                                names.add(name)
                        except ValueError:
                            names.add(name)
        if names:
            draft = Board([r for r in room.board.dump() if r["name"] not in names])
            self._revoke(room, draft, names)
            self.stats["retired"] += len(names)
        return names

    def control(self, room, action):
        now = self.clock()
        self._retire(room)
        if action.get("op") == "pause":
            if type(action.get("value")) is not bool:
                raise ValueError("Expected a boolean pause state")
            if action["value"] == room.data["paused"]:
                return {"paused": action["value"]}
            room.commit(paused=action["value"], pending=None)
            result = {"paused": room.data["paused"]}
        elif action.get("op") in ("archive", "restore"):
            # A manual escape hatch when switching to a much smaller model window.
            if room.busy or room.data["pending"]:
                raise ValueError("Wait until the current wake is complete")
            # A history archive also appends a hyphen and a 16-character ID.
            folder = _storage_path(self.path / "archives", 87)
            folder.mkdir(exist_ok=True)
            if folder.is_symlink():
                raise ValueError("Unexpected folder")
            if action["op"] == "archive":
                old = room.data["history"]
                if not old:
                    return {"archived": 0}
                key = digest(encode(old))[:16]
                save(folder / (room.path.stem + "-" + key + ".json"), old)
                room.commit(history=[], error="", last=None)
                return {"archived": len(old) // 2, "id": key}
            key = action.get("id", "")
            if (
                room.data["history"]
                or len(key) != 16
                or not all(c in "0123456789abcdef" for c in key)
            ):
                raise ValueError("Archive current history first or check ID")
            path = folder / (room.path.stem + "-" + key + ".json")
            if path.is_symlink() or path.stat().st_size > 8_000_000:
                raise ValueError("Invalid archive")
            old = json.loads(path.read_text("utf-8"))
            if type(old) is not list or digest(encode(old))[:16] != key:
                raise ValueError("Invalid archive")
            room.commit(history=old, error="")
            return {"restored": len(old) // 2}
        elif action.get("op") == "wake":
            if room.data["paused"] or not self.model:
                raise ValueError("Paused or missing provider")
            note = action.get("text", "")
            if not isinstance(note, str) or not 0 < len(note.strip()) <= 1800:
                raise ValueError("Expected 1 to 1800 characters")
            if any(
                job and job.get("manual")
                for job in (room.inflight, room.data["pending"])
            ):
                return {
                    "queued": False,
                    "reason": "前一条手动唤醒还未完成，请稍后重试。",
                }
            self._queue(room, ["管理员"], room.metrics, now, manual=note)
            return {"queued": True}
        else:
            draft = Board(room.board.dump())
            result = draft.apply(action, now)
            if action["op"] in ("list", "test"):
                return result
            name = action["name"].strip()
            if result.get("removed") is False:
                if not any(
                    job and name in job["reasons"]
                    for job in (room.data["pending"], room.inflight)
                ):
                    return result
                result["removed"] = True
            self._revoke(room, draft, {name})
            return result
        room.revision += 1
        room.inflight = None
        self.changed.set()
        return result

    def _queue(
        self,
        room,
        reasons,
        event,
        now,
        manual=None,
        deadlines=None,
        stop_checks=None,
        **edits,
    ):
        job = dict(
            at=int(now),
            reasons=reasons,
            event=event,
            manual=manual,
            deadlines=deadlines or {},
            stop_checks=stop_checks or {},
        )
        room.commit(pending=replay(room.data["pending"], job), **edits)
        self.changed.set()

    def observe(self, room, event=None, *, check_line=False):
        """The sole built-in wake is a crossing of the native token threshold."""
        if not room or room.data["paused"]:
            return []
        now = self.clock()
        e = room.measure(event, now) if event is not None else None
        self._retire(room, e)
        if not self.model:
            return []
        old = room.board.dump()
        hit = room.board.match(e, now)
        above = room.data["above"]
        if check_line and e and "input_tokens" in e and e.get("context_limit", 0) > 0:
            new = e["input_tokens"] * 100 > e["context_limit"] * 82
            if new and not above:
                hit.append("主对话压缩红线")
            above = new
        try:
            if hit:
                self._queue(
                    room,
                    hit,
                    e,
                    now,
                    above=above,
                    stop_checks={
                        r["name"]: r["stop_when"]
                        for r in old
                        if r["name"] in hit and r["once"] and "stop_when" in r
                    },
                    deadlines={
                        r["name"]: r["expires_at"]
                        for r in old
                        if r["name"] in hit and "expires_at" in r
                    },
                )
            elif above != room.data["above"] or old != room.board.dump():
                room.commit(above=above)
        except Exception:
            room.board = Board(old)
            raise
        return hit

    def stop(self):
        self._stopping = True
        self.changed.set()

    def _check_cancelled(self):
        # Some providers turn cancellation into an ordinary error or a result.
        if self._stopping or asyncio.current_task().cancelling():
            raise asyncio.CancelledError

    async def process(self, room):
        """Claim one wake. A rejected tool action cannot erase the model's note."""
        self._check_cancelled()
        self._retire(room)
        job = room.data["pending"]
        if not self.model or room.data["paused"] or not job or room.busy:
            return
        room.busy = True
        revision = room.revision
        room.calls.append(self.clock())
        # Keep the durable copy until completion. A normal interruption is replayable.
        room.inflight = job
        room.data["pending"] = None
        token = in_background.set(True)
        try:
            async with asyncio.timeout(120):
                limit = self.model.limit()
                visible = {
                    k: v
                    for k, v in job.items()
                    if k in ("at", "reasons", "manual", "event")
                }
                incoming = encode(visible)
                prompt = encode({"唤醒": visible, "当前规则": room.board.dump()})
                history = room.data["history"]
                budget = min(8192, max(1024, limit // 5))
                prior = await compact(
                    history,
                    limit=limit,
                    reserve=budget,
                    incoming=prompt,
                    summarize=self.model.summarize,
                )
                self._check_cancelled()
                self._retire(room)
                if revision != room.revision:
                    return
                note, actions = await self.model.ask(prompt, prior)
                self._check_cancelled()
                self._retire(room)
                if revision != room.revision:
                    return
                if not isinstance(note, str) or not isinstance(actions, list):
                    raise ValueError("Invalid investigator response")
                if not note.strip() and not actions:
                    raise ValueError("Empty investigator response")
                note = note.strip()[:2400]
                note.encode("utf-8")
                draft = Board(room.board.dump())
                results = []
                pending = room.data["pending"]
                for op in actions[:8]:
                    try:
                        if (
                            isinstance(op, dict)
                            and isinstance(op.get("name"), str)
                            and op["name"].strip() in room.inflight.get("blocked", ())
                        ):
                            raise ValueError(
                                "Rule changed while the request was running"
                            )
                        if (
                            isinstance(op, dict)
                            and op.get("op") == "set"
                            and op.get("stop_when") is not None
                        ):
                            # System event counters cannot establish business progress.
                            compile_rule(op["stop_when"], single_event=True)
                        value = draft.apply(op, self.clock())
                        if op.get("op") in ("set", "remove"):
                            trimmed = without(pending, {op["name"].strip()})
                            if trimmed is not pending and op["op"] == "remove":
                                value["removed"] = True
                            # A manual request queued after this call began is newer.
                            # Keep any protections from direct edits or expiry intact.
                            pending = trimmed
                            if (
                                pending
                                and not pending.get("manual")
                                and (op["op"] == "set" or value.get("removed"))
                            ):
                                pending = protect(pending, {op["name"].strip()})
                        results.append({"ok": True, "result": value})
                    except (ValueError, TypeError, RecursionError) as exc:
                        results.append({"ok": False, "error": str(exc)[:120]})
                if len(actions) > 8:
                    results.append(
                        {"ok": False, "error": "At most 8 actions per response"}
                    )
                last = dict(
                    at=job["at"], reasons=job["reasons"], note=note, actions=results
                )
                compact_results = [
                    r
                    if not r["ok"]
                    or "matched" in r["result"]
                    or "removed" in r["result"]
                    else {"ok": True, "operation": next(iter(r["result"]))}
                    for r in results
                ]
                diary = note + (
                    "\n操作结果 " + encode(compact_results) if results else ""
                )
                room.commit(
                    board=draft,
                    pending=pending,
                    history=prior
                    + [
                        {"role": "user", "content": incoming},
                        {"role": "assistant", "content": diary},
                    ],
                    summaries=room.data["summaries"] + int(prior != history),
                    wakes=room.data["wakes"] + 1,
                    last=last,
                    error="",
                )
        except (Exception, asyncio.CancelledError) as exc:
            if self._stopping or asyncio.current_task().cancelling():
                # The journal already holds the merged job. Cancelling must
                # never depend on another successful write to that journal.
                if revision == room.revision:
                    room.data["pending"] = replay(room.inflight, room.data["pending"])
                raise asyncio.CancelledError from None
            if revision == room.revision:
                room.commit(
                    failures=room.data["failures"] + 1,
                    error=type(exc).__name__,
                    pending=room.data["pending"],
                )
        finally:
            in_background.reset(token)
            room.inflight = None
            room.busy = False

    async def worker(self):
        """Idle until an event or the earliest requested timer. No polling of models."""
        while not self._stopping:
            self._check_cancelled()
            self.changed.clear()
            delay = None
            for room in list(self.rooms.values()):
                self._check_cancelled()
                if not self.model or room.data["paused"]:
                    continue
                try:
                    self.observe(room)
                    now = self.clock()
                    while room.calls and now - room.calls[0] >= 60:
                        room.calls.popleft()
                    if room.data["pending"]:
                        if len(room.calls) < 4:
                            await self.process(room)
                        else:
                            wait = max(0.1, room.calls[0] + 60 - now)
                            delay = wait if delay is None else min(wait, delay)
                    for row in room.board.dump():
                        end = row.get("due_at", row.get("expires_at"))
                        wait = max(0.1, end - self.clock())
                        delay = wait if delay is None else min(wait, delay)
                except Exception:
                    self.stats["errors"] += 1
                    delay = 5 if delay is None else min(5, delay)
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except TimeoutError:
                pass
