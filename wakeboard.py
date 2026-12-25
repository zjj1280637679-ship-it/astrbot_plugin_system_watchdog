"""Per-scope, in-memory wake rules. The owner supplies the clock and saves dump()."""

from .conditions import compile_rule, validate_event

MAX_RULES = 24
RESERVED = {"管理员", "主对话压缩红线"}
MAX_SECONDS = 365 * 86400
DEFAULT_TTL = 7 * 86400
DEFAULT_COOLDOWN = 300

_TIMER = {"name", "due_at", "once"}
_PATTERN = {"name", "condition", "once", "cooldown_seconds", "expires_at", "last_hit"}
_FIELDS = {
    "list": set(),
    "test": {"condition", "event"},
    "remove": {"name"},
    "set": {
        "name",
        "condition",
        "stop_when",
        "after_seconds",
        "ttl_seconds",
        "cooldown_seconds",
        "once",
    },
}
_KNOWN = set().union(*_FIELDS.values())


def _name(value):
    if (
        type(value) is not str
        or len(value) > 32
        or not value.isprintable()
        or not value.strip()
    ):
        raise ValueError("Expected a printable name of 1 to 32 characters")
    if value.strip() in RESERVED:
        raise ValueError("Reserved wake name")
    return value.strip()


def _seconds(value, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX_SECONDS:
        raise ValueError(f"Expected whole seconds from {minimum} to {MAX_SECONDS}")
    return value


def _time(value):
    if type(value) not in (int, float) or not 0 <= value <= 10**15:
        raise ValueError("Invalid timestamp")
    return value


def _checked(row):
    """Validate both restored and newly built rows before replacing anything."""
    if type(row) is not dict or any(type(k) is not str for k in row):
        raise ValueError("Invalid wake rule")
    row = dict(row, name=_name(row.get("name")))
    if row.keys() == _TIMER and row["once"] is True:
        _time(row["due_at"])
        return row, None, None
    if row.keys() - {"stop_when"} != _PATTERN or type(row["once"]) is not bool:
        raise ValueError("Invalid pattern")
    _seconds(row["cooldown_seconds"], 0)
    end = _time(row["expires_at"])
    if row["last_hit"] is not None and _time(row["last_hit"]) >= end:
        raise ValueError("Invalid last hit")
    return (
        row,
        compile_rule(row["condition"]),
        (compile_rule(row["stop_when"]) if "stop_when" in row else None),
    )


class Board:
    """One board per scope. Timers fire once on the first poll at or after due_at."""

    def __init__(self, rows=None):
        self._rules = {}
        if rows is None:
            return
        if type(rows) is not list:
            raise ValueError("Expected a list of saved rules")
        for item in rows:
            try:
                row, check, release = _checked(item)
            except ValueError:
                continue
            self._rules[row["name"]] = (row, check, release)
            if len(self._rules) >= MAX_RULES:
                break

    def dump(self) -> list[dict]:
        return [row.copy() for row, _, _ in self._rules.values()]

    def retiring(self, now, event=None):
        """A stop wins even while the notification is cooling down."""
        _time(now)
        if event is not None:
            validate_event(event)
        return {
            name
            for name, (row, check, release) in self._rules.items()
            if check is not None
            and (
                now >= row["expires_at"]
                or (event is not None and release is not None and release(event))
            )
        }

    def _expire(self, now, event=None):
        for name in self.retiring(now, event):
            del self._rules[name]

    def apply(self, action: dict, now: float) -> dict:
        _time(now)
        if type(action) is not dict or any(type(k) is not str for k in action):
            raise ValueError("Expected a wake action")
        op = action.get("op")
        if type(op) is not str or op not in _FIELDS:
            raise ValueError("Unknown wake action")
        if action.keys() - {"op"} - _KNOWN:
            raise ValueError("Unexpected wake action field")
        args = {k: v for k, v in action.items() if v is not None and k != "op"}
        if args.keys() - _FIELDS[op]:
            raise ValueError("Unexpected argument for this operation")
        if op == "test":
            event = args.get("event")
            validate_event(event)
            return {"matched": compile_rule(args.get("condition"))(event)}
        if op == "list":
            self._expire(now)
            return {"rules": self.dump()}
        name = _name(args.get("name"))
        if op == "remove":
            self._expire(now)
            return {"removed": self._rules.pop(name, None) is not None}

        if ("condition" in args) == ("after_seconds" in args):
            raise ValueError("Specify exactly one of condition or after_seconds")
        if "after_seconds" in args:
            if (
                args.get("once", True) is not True
                or {"ttl_seconds", "cooldown_seconds", "stop_when"} & args.keys()
            ):
                raise ValueError(
                    "Timers are one-shot and take no TTL, cooldown or stop_when"
                )
            item = dict(
                name=name, due_at=now + _seconds(args["after_seconds"]), once=True
            )
        else:
            item = dict(
                name=name,
                condition=args["condition"],
                once=args.get("once", False),
                cooldown_seconds=args.get("cooldown_seconds", DEFAULT_COOLDOWN),
                expires_at=now + _seconds(args.get("ttl_seconds", DEFAULT_TTL)),
                last_hit=None,
            )
            if "stop_when" in args:
                item["stop_when"] = args["stop_when"]
        row, check, release = _checked(item)
        self._expire(now)
        if name not in self._rules and len(self._rules) >= MAX_RULES:
            raise ValueError("Wake rule limit reached")
        self._rules[name] = (row, check, release)
        return {"rule": row.copy()}

    def match(self, event: dict | None, now: float) -> list[str]:
        _time(now)
        if event is not None:
            validate_event(event)
        self._expire(now, event)
        hits = []
        for name, (row, check, _) in list(self._rules.items()):
            if check is None:
                if now < row["due_at"]:
                    continue
            else:
                last = row["last_hit"]
                if last is not None and (
                    now <= last or now < last + row["cooldown_seconds"]
                ):
                    continue
                if event is None or not check(event):
                    continue
                row["last_hit"] = now
            hits.append(name)
            if row["once"]:
                del self._rules[name]
        return hits
