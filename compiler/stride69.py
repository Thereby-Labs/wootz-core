"""Prove in-bounds byte reads on verified typed IR, independent of the target."""

from collections import Counter

from .arith22 import LIMITS, OPERATORS
from .blocks import Node


def _walk(node):
    yield node
    for child in node.args:
        yield from _walk(child)


def _rejections(test):
    # Reaching the successor of a failing OR means every disjunct was false.
    if test.kind == "binary" and test.value == "||":
        for child in test.args:
            yield from _rejections(child)
    else:
        yield test


def _literal_operand(node, operator):
    """Split a commutative u64 operation. A user function is never arithmetic."""
    if node.ty != "u64" or node.kind not in ("binary", "checked_binary", "arith"):
        return
    if (OPERATORS[node.value] if node.kind == "arith" else node.value) != operator:
        return
    left, right = node.args
    if left.kind == "number":
        left, right = right, left
    if right.kind == "number":
        return left, int(right.value)


def _scale(node):
    product = _literal_operand(node, "*")
    if product:
        variable, width = product
        if variable.kind == "name" and width > 0:
            return variable.value, width


def _guard(test, params, limits, shapes):
    if test.kind != "binary":
        return
    left, right = test.args
    if test.value == "!=":
        if right.kind == "call" and right.value == "len":
            left, right = right, left
        if left.kind == "call" and left.value == "len":
            data, = left.args
            product = _scale(right)
            if data.kind == "name" and params.get(data.value) == "[]u8" and product:
                count, width = product
                if params.get(count) == "u64":
                    shapes.add((data.value, count, width))
        return
    if test.value in ("<", "<="):
        left, right = right, left
    elif test.value not in (">", ">="):
        return
    if left.kind == "name" and params.get(left.value) == "u64" and right.kind == "number":
        bound = int(right.value) - (test.value in (">=", "<="))
        if bound >= 0:
            limits[left.value] = min(limits.get(left.value, bound), bound)


def _reads(loop, limits, shapes):
    _, stop, body = loop.args
    if stop.kind != "name" or stop.value not in limits:
        return
    # Verified scopes forbid shadowing. A loop cursor and a let binding
    # remain unchanged within this iteration, including nested blocks.
    offsets = {}
    for stmt in body.args:
        for node in _walk(stmt):
            if node.kind != "index":
                continue
            data, index = node.args
            if data.kind != "name" or data.ty != "[]u8":
                continue
            base, field = _literal_operand(index, "+") or (index, 0)
            product = offsets.get(base.value) if base.kind == "name" else _scale(base)
            if not product:
                continue
            cursor, width = product
            if (cursor == loop.value and field < width
                    and (data.value, stop.value, width) in shapes
                    and limits[stop.value] * width <= LIMITS["u64"][1]):
                yield id(node)
        if stmt.kind == "bind" and stmt.args[0].value == "let":
            offsets[stmt.value] = _scale(stmt.args[2])


def proven_reads(fn: Node) -> frozenset[int]:
    """Return local node identities after full IR verification by the caller."""
    params = {p.value: p.ty for p in fn.args[1].args}
    body = fn.args[3]
    # Only unconditional, earlier top-level guards on immutable parameters
    # dominate the loop. Never move a test or a read across a possible exit.
    limits, shapes, candidates = {}, set(), set()
    for stmt in body.args:
        if stmt.kind == "if":
            test, yes, no = stmt.args
            if not no.args and len(yes.args) == 1 and yes.args[0].kind == "fail":
                for rejected in _rejections(test):
                    _guard(rejected, params, limits, shapes)
        elif stmt.kind == "for" and shapes:
            candidates.update(_reads(stmt, limits, shapes))
    # Caller-supplied IR can reuse a read object in a different lexical scope.
    uses = Counter(id(node) for node in _walk(body) if node.kind == "index")
    return frozenset(read for read in candidates if uses[read] == 1)
