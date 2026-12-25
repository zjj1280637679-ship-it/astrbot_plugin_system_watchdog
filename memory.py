"""One-pass compaction of the investigator's private, completed text turns."""

import json
from collections.abc import Awaitable, Callable

_SUMMARY = "早期对话摘要（仅供参考）"
_FRAME = 4  # Approximate chat framing per message, excluding the system prompt.


class CompactError(ValueError):
    """The caller must retain its existing history and skip this update."""


def estimate(text: str) -> int:
    """Approximate one token per three UTF-8 bytes, with extra room for emoji."""
    size = len(text.encode("utf-8"))
    if not text.isascii():
        size += 2 * sum(ord(char) > 0xFFFF for char in text)
    return (size + 2) // 3


async def compact(
    history: list[dict],
    *,
    limit: int,
    reserve: int,
    incoming: str,
    summarize: Callable[[str], Awaitable[str]],
    count: Callable[[str], int] | None = None,
) -> list[dict]:
    """Return a detached history, excluding the pending user input.

    Supply only completed private user/assistant pairs. The caller provides a
    tool-free summarizer with fixed instructions. Its input is old turns only.
    Reserve covers instructions, tools and generation for either request.
    """
    if type(limit) is not int or type(reserve) is not int or not 0 <= reserve < limit:
        raise CompactError("Invalid context budget")
    if not isinstance(history, list) or len(history) % 2 or type(incoming) is not str:
        raise CompactError("Expected complete text turns and a separate input")

    def cost(text: str) -> int:
        try:
            if count is None:
                size = estimate(text)
            else:
                text.encode(
                    "utf-8"
                )  # Reject unpaired surrogates even with a custom counter.
                size = count(text)
        except Exception:
            raise CompactError("Cannot measure this text") from None
        if type(size) is not int or size < 0:
            raise CompactError("Invalid token count")
        return size + _FRAME

    messages = []
    for i, item in enumerate(history):
        role = ("user", "assistant")[i % 2]
        if (
            not isinstance(item, dict)
            or item.get("role") != role
            or type(item.get("content")) is not str
        ):
            raise CompactError("Expected alternating user and assistant text")
        messages.append({"role": role, "content": item["content"]})

    hard = limit - reserve
    input_size = cost(incoming)
    available = hard - input_size
    pairs = [
        cost(messages[i]["content"]) + cost(messages[i + 1]["content"])
        for i in range(0, len(messages), 2)
    ]
    total = sum(pairs)
    if available < (pairs[-1] if pairs else 0):
        raise CompactError("Latest turn and input do not fit")
    if len(pairs) < 2 or total + input_size <= min(limit * 82 // 100, hard):
        return messages

    # Leave room for a summary when a large input consumes most of the window.
    target = min(limit // 2, available * 3 // 4)
    split = len(pairs) - 1
    recent = pairs[-1]
    while split > 1 and recent + pairs[split - 1] <= target:
        split -= 1
        recent += pairs[split]

    prefix = cost(_SUMMARY)
    if recent + prefix + _FRAME >= min(total, available):
        if total <= available:
            return messages
        raise CompactError("No room for a summary beside the latest turn")

    # JSON strings keep embedded line breaks inside their original speaker's text.
    prompt = "\n".join(
        ("问 " if item["role"] == "user" else "答 ")
        + json.dumps(item["content"], ensure_ascii=False)
        for item in messages[: 2 * split]
    )
    if cost(prompt) > hard:
        raise CompactError("Old turns exceed the summarizer's input budget")
    try:
        summary = await summarize(prompt)
    except Exception:
        raise CompactError("Summary request failed") from None
    if type(summary) is not str or not summary.strip():
        raise CompactError("Missing summary")
    summary = summary.strip()
    used = recent + prefix + cost(summary)
    if used > available or used >= total:
        raise CompactError("Summary exceeds the budget or does not shorten the history")
    return [
        {"role": "user", "content": _SUMMARY},
        {"role": "assistant", "content": summary},
        *messages[2 * split :],
    ]
