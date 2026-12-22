"""Entry contracts and conservative integer intervals for verified block IR."""
from .blocks import Node
from .model import Diagnostic


OPERATORS = {f"{mode}_{name}": op for mode in ("checked", "wrapping")
             for name, op in (("add", "+"), ("sub", "-"), ("mul", "*"))}
CHECKED = {op: name for name, op in OPERATORS.items() if name.startswith("checked_")}
LIMITS = {"u8": (0, 255), "u32": (0, 2**32 - 1), "u64": (0, 2**64 - 1),
          "i64": (-2**63, 2**63 - 1)}
_REVERSE = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "=="}
Interval = tuple[int, int]


def contract_text(fn: Node, *, positional: bool = False) -> str:
    """Format the verified predicate for Wootz or a positional C prototype."""
    names = {p.value: f"p{i}" for i, p in enumerate(fn.args[1].args)} if positional else {}

    def text(node):
        if node.kind == "binary":
            a, b = node.args
            return text(a) + " " + node.value + " " + text(b)
        return names.get(node.value, node.value)

    return f" requires({text(fn.args[0].args[0])})" if fn.args[0].args else ""


def contract_ranges(flags: Node) -> dict[str, Interval]:
    """Normalize conjunctions of typed bounds into inclusive intervals."""
    ranges = {}

    def narrow(node):
        a, b = node.args
        op = node.value
        if op == "&&":
            narrow(a)
            narrow(b)
            return
        if a.kind == "number":
            a, b, op = b, a, _REVERSE[op]
        value = int(b.value)
        lo, hi = ranges.get(a.value, LIMITS[a.ty])
        if op in (">", ">=", "=="):
            lo = max(lo, value + (op == ">"))
        if op in ("<", "<=", "=="):
            hi = min(hi, value - (op == "<"))
        if lo > hi:
            raise Diagnostic("E_CONTRACT", f"empty range for '{a.value}'", node.span)
        ranges[a.value] = lo, hi

    if flags.args:
        narrow(flags.args[0])
    return ranges


def fits(ty: str, bounds: Interval) -> bool:
    lo, hi = LIMITS[ty]
    return lo <= bounds[0] <= bounds[1] <= hi


def mathematical(node: Node, known: dict[str, Interval]) -> Interval:
    """Bound a single operation before any check or wrapping takes place."""
    op = OPERATORS[node.value] if node.kind == "arith" else node.value
    a, b = interval(node.args[0], known)
    c, d = interval(node.args[1], known)
    if op == "+":
        return a + c, b + d
    if op == "-":
        return a - d, b - c
    assert op == "*"
    products = (a * c, a * d, b * c, b * d)
    return min(products), max(products)


def interval(node: Node, known: dict[str, Interval]) -> Interval:
    """Only immutable names have facts. Never propagate a possible wrap."""
    full = LIMITS[node.ty]
    if node.kind == "number":
        n = int(node.value)
        return n, n
    if node.kind == "name":
        return known.get(node.value, full)
    if node.kind in ("binary", "checked_binary", "arith"):
        bounds = mathematical(node, known)
    elif node.kind == "call" and node.value in LIMITS:  # Integer cast
        bounds = interval(node.args[0], known)
    else:
        return full
    return bounds if fits(node.ty, bounds) else full
