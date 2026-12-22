"""Find plane-relative reads whose complete address is proved by earlier guards."""

from collections import Counter

from .arith22 import LIMITS, OPERATORS, contract_ranges
from .blocks import READ_VIEWS, Node
from .stride69 import _rejections, _scale, _walk


def _factor(expr, count):
    if expr.kind == "name" and expr.value == count:
        return 1
    scale = _scale(expr)
    if scale and scale[0] == count:
        return scale[1]


def _plane(expr, cursor, count):
    """Match i, k*n + i or i + n*k without reassociating any other arithmetic."""
    if expr.kind == "name" and expr.value == cursor:
        return 0
    if expr.kind not in ("binary", "checked_binary", "arith") or expr.ty != "u64":
        return
    if (OPERATORS[expr.value] if expr.kind == "arith" else expr.value) != "+":
        return
    left, right = expr.args
    if left.kind == "name" and left.value == cursor:
        left, right = right, left
    if right.kind == "name" and right.value == cursor:
        return _factor(left, count)


def _fact(test, params, limits, shapes):
    if test.kind != "binary":
        return
    lhs, rhs = test.args
    if test.value == "!=":
        if rhs.kind == "call" and rhs.value == "len":
            lhs, rhs = rhs, lhs
        if lhs.kind != "call" or lhs.value != "len":
            return
        data, = lhs.args
        if data.kind != "name" or params.get(data.value) not in READ_VIEWS:
            return
        if rhs.kind == "name":
            count, planes = rhs.value, 1
        else:
            count, planes = _scale(rhs) or (None, None)
        if params.get(count) == "u64":
            shapes[data.value, count] = planes
        return
    if test.value in ("<", "<="):
        lhs, rhs = rhs, lhs
    elif test.value not in (">", ">="):
        return
    if lhs.kind == "name" and params.get(lhs.value) == "u64" and rhs.kind == "number":
        high = int(rhs.value) - (test.value in (">=", "<="))
        if high >= 0:
            limits[lhs.value] = min(limits[lhs.value], high)


def plan(fn: Node):
    """Verified IR only. Map loop IDs to read IDs, parameter names and plane numbers."""
    flags, parameters, _, body = fn.args
    params = {p.value: p.ty for p in parameters.args}
    ranges = contract_ranges(flags)
    limits = {p: ranges.get(p, LIMITS[ty])[1] for p, ty in params.items() if ty == "u64"}
    shapes, loops = {}, {}
    # Reused IR objects may also occur outside the guard's scope.
    uses = Counter(id(node) for node in _walk(body) if node.kind == "index")
    for stmt in body.args:
        if stmt.kind == "if":
            cond, yes, no = stmt.args
            if not no.args and len(yes.args) == 1 and yes.args[0].kind == "fail":
                for test in _rejections(cond):
                    _fact(test, params, limits, shapes)
        if stmt.kind != "for" or not shapes:
            continue
        _, stop, inner = stmt.args
        if stop.kind != "name" or stop.value not in limits:
            continue
        # Both parameters and the loop cursor are immutable and cannot be shadowed.
        # When n <= UINT64_MAX / planes, len == planes*n is exact even in
        # wrapping mode. For i < n and k < planes every intermediate fits.
        for node in _walk(inner):
            if node.kind != "index" or uses[id(node)] != 1:
                continue
            data, index = node.args
            if data.kind != "name":
                continue
            planes = shapes.get((data.value, stop.value))
            if not planes or planes * limits[stop.value] > LIMITS["u64"][1]:
                continue
            k = _plane(index, stmt.value, stop.value)
            if k is not None and 0 <= k < planes:
                loops.setdefault(id(stmt), {})[id(node)] = (data.value, k, node.ty)
    return loops
