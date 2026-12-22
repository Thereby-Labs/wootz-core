"""Immutable vocabulary shared by the module parser and structured Wootz IR."""
from dataclasses import dataclass

from .model import Span


BUFFER = "[u8]"
MUT_VIEW = "[]mut u8"
BUFFERS = {BUFFER, "[u32]"}
READ_VIEWS = {"[]u8", "[]u32"}
MUT_VIEWS = {MUT_VIEW, "[]mut u32"}
VIEWS = READ_VIEWS | MUT_VIEWS
HEAP_LIMIT = 16 * 1024 * 1024
HEAP_TOO_LARGE = 65536
HEAP_UNAVAILABLE = 65537
ARITHMETIC_OVERFLOW = 65538


def element(ty: str) -> str:
    """Element type of a verified owner or view."""
    return "u32" if "u32" in ty else "u8"


def element_bytes(ty: str) -> int:
    return 4 if element(ty) == "u32" else 1


@dataclass(frozen=True)
class Node:
    kind: str
    value: str
    args: tuple["Node", ...]
    span: Span
    ty: str = ""


def origin_index(fn: Node) -> int | None:
    """Resolve a verified return contract to a zero-based argument position."""
    _, params, result, _ = fn.args
    if result.kind != "borrowed":
        return None
    origin, = result.args
    return next(i for i, p in enumerate(params.args) if p.value == origin.value)


def origin_text(fn: Node, *, positional: bool = False) -> str:
    index = origin_index(fn)
    if index is None:
        return ""
    name = f"p{index}" if positional else fn.args[1].args[index].value
    return f" from {name}"
