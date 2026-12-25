"""Only classify a failed callback. No host log subscription."""

import re
from contextvars import ContextVar

in_background: ContextVar[bool] = ContextVar(
    "system_watchdog_background", default=False
)

_HTTP = (
    r"(?:\bhttp(?:/\d(?:\.\d)?)?|\bstatus(?:[ _]code)?|\berror code|状态码)\s*[:=]?\s*"
)
_RULES = (
    (
        "context_overflow",
        re.compile(
            r"maximum context length|context[_ -](?:length[_ -]exceeded|overflow|too long)"
            r"|context (?:still )?exceeds|prompt is too long|上下文.{0,10}(?:过长|超限|超出|溢出|超过限制)"
        ),
    ),
    (
        "rate_limit",
        re.compile(
            _HTTP
            + r"429\b|rate[_ -]?limit|too many requests|限流|请求过于频繁|调用过于频繁"
        ),
    ),
    ("timeout", re.compile(_HTTP + r"(?:408|504)\b|timed? out|timeout|超时")),
    (
        "auth",
        re.compile(
            _HTTP
            + r"(?:401|403)\b|unauthorized|forbidden|authentication(?:error| failed)"
            r"|(?:invalid|incorrect)[_ -]api[_ -]key|鉴权失败|认证失败|未授权"
        ),
    ),
)


def classify_failure(text) -> str:
    """Recognise known failure categories, never return the source text."""
    sample = text[:4096].lower() if type(text) is str else ""
    return next((code for code, rule in _RULES if rule.search(sample)), "unknown")
