"""Small, typed predicates over watchdog measurements. No Python code execution."""

import ast
import operator
import tokenize
from collections.abc import Callable
from io import StringIO


_FIELDS = dict.fromkeys(("kind", "level", "source", "code", "fingerprint"), str)
_FIELDS.update(
    dict.fromkeys(
        (
            "count",
            "images",
            "history_images",
            "input_tokens",
            "output_tokens",
            "context_limit",
            "tool_chars",
            "outputs",
            "elapsed_ms",
            "baseline_ms",
            "repeat",
            "age_s",
            "hop",
        ),
        float,
    )
)
_FIELDS.update(success=bool, structured=bool)

_ARITHMETIC = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_COMPARE = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}
_LIMIT = 10**15
_DEPTH = 12


def _kind(value):
    # Exact built-in types only. In particular, a bool is never a numeric reading.
    if type(value) is bool:
        return bool
    if type(value) is str and len(value) <= 128 and value.isprintable():
        return str
    if (type(value) is int or type(value) is float) and -_LIMIT <= value <= _LIMIT:
        return float
    return None


def _valid_measurement(field, value):
    if field == "outputs" and (type(value) is not int or value < 0):
        return False
    return _kind(value) is _FIELDS[field] and (
        type(value) is not str or bool(value.strip())
    )


def validate_event(event: dict) -> None:
    """Only bounded measurements from the predicate language may be supplied."""
    if type(event) is not dict:
        raise ValueError("Expected an event object")
    for field, value in event.items():
        if (
            type(field) is not str
            or field not in _FIELDS
            or not _valid_measurement(field, value)
        ):
            raise ValueError("Invalid measurement field or type")


class _BooleanAliases(ast.NodeTransformer):
    """Map only bare lowercase boolean names, never quoted text or other names."""

    def visit_Name(self, node):
        if node.id in ("true", "false"):
            return ast.Constant(value=node.id == "true")
        return node


def _validate(node, depth=1):
    if depth > _DEPTH:
        raise ValueError("Rule nested too deeply")

    def child(part):
        return _validate(part, depth + 1)

    if isinstance(node, ast.Name) and node.id in _FIELDS:
        return _FIELDS[node.id]
    if isinstance(node, ast.Constant) and (kind := _kind(node.value)):
        return kind
    if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
        if all(child(part) is bool for part in node.values):
            return bool
    if isinstance(node, ast.UnaryOp):
        kind = child(node.operand)
        if isinstance(node.op, ast.Not) and kind is bool:
            return bool
        if isinstance(node.op, (ast.UAdd, ast.USub)) and kind is float:
            return float
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        if child(node.left) is child(node.right) is float:
            return float
    if isinstance(node, ast.Compare):
        left = child(node.left)
        for op, right in zip(node.ops, node.comparators, strict=True):
            if isinstance(op, (ast.In, ast.NotIn)):
                if (
                    right is not node.comparators[-1]
                    or not isinstance(right, (ast.Tuple, ast.List))
                    or not 1 <= len(right.elts) <= 16
                ):
                    raise ValueError("Membership needs a short literal tuple or list")
                for item in right.elts:
                    atom = (
                        item.operand
                        if isinstance(item, ast.UnaryOp)
                        and isinstance(item.op, (ast.UAdd, ast.USub))
                        else item
                    )
                    if not isinstance(atom, ast.Constant) or child(item) is not left:
                        raise ValueError(
                            "Membership literals must match the field type"
                        )
            elif (
                type(op) not in _COMPARE
                or child(right) is not left
                or (left is not float and not isinstance(op, (ast.Eq, ast.NotEq)))
            ):
                raise ValueError("Invalid comparison")
        return bool
    raise ValueError("Unsupported field, operator or operand")


class _Unavailable(Exception):
    """An evaluated branch with no valid reading cannot be inverted into a match."""


def _read(node, data):
    if isinstance(node, ast.Name):
        value = data.get(node.id)
        if not _valid_measurement(node.id, value):
            raise _Unavailable
        return value
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_read(item, data) for item in node.elts)
    if isinstance(node, ast.BoolOp):
        combine = all if isinstance(node.op, ast.And) else any
        return combine(_read(part, data) for part in node.values)
    if isinstance(node, ast.UnaryOp):
        value = _read(node.operand, data)
        if isinstance(node.op, ast.Not):
            return not value
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        value = _ARITHMETIC[type(node.op)](
            _read(node.left, data), _read(node.right, data)
        )
        if _kind(value) is not float:
            raise _Unavailable
        return value
    if isinstance(node, ast.Compare):
        left = _read(node.left, data)
        for op, part in zip(node.ops, node.comparators, strict=True):
            right = _read(part, data)
            if not _COMPARE[type(op)](left, right):
                return False
            left = right
        return True
    raise _Unavailable


def compile_rule(source: str, *, single_event=False) -> Callable[[dict], bool]:
    """Validate once. A missing value or invalid arithmetic fails the whole evaluated path."""
    if type(source) is not str or len(source) > 512 or not source.strip():
        raise ValueError("Expected a condition of 1 to 512 characters")
    source = source.strip().replace("\r\n", "\n").replace("\r", "\n")
    try:
        # Parentheses disappear from the AST. Count them outside string literals.
        depth = 0
        for part in tokenize.generate_tokens(StringIO(source).readline):
            if part.type == tokenize.NAME and not part.string.isascii():
                raise ValueError("Only exact field names are permitted")
            if part.type == tokenize.OP:
                depth += (part.string in "([{") - (part.string in ")]}")
                if depth > _DEPTH:
                    raise ValueError("Rule nested too deeply")
        tree = ast.parse(source, mode="eval").body
    except (SyntaxError, RecursionError, UnicodeError, tokenize.TokenError):
        raise ValueError("Invalid condition syntax") from None
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise ValueError("Rule too large")
    if single_event and any(
        isinstance(n, ast.Name) and n.id in {"count", "age_s"} for n in ast.walk(tree)
    ):
        raise ValueError(
            "Automatic stop_when cannot use window counters count or age_s"
        )
    tree = _BooleanAliases().visit(tree)
    if _validate(tree) is not bool:
        raise ValueError("Expected a bounded boolean condition")

    def matches(data: dict) -> bool:
        if type(data) is not dict or any(type(key) is not str for key in data):
            return False
        try:
            return _read(tree, data)
        except (_Unavailable, ArithmeticError):
            return False

    return matches
