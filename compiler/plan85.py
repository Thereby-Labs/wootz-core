"""Checked access plans for the opt-in C11 lowering and bounded agent queries."""
import argparse
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sys

from . import block_c, block_check, compile_files, Diagnostic, ir_document
from .blocks import Node, READ_VIEWS, VIEWS, element_bytes
from .stride69 import _walk, proven_reads


@dataclass(frozen=True)
class Access:
    node: Node
    view: str
    rule: str
    width: int

    @property
    def direct(self):
        return self.rule in ("cursor", "stride", "disjoint-peer", "guarded-length", "lookback")


@dataclass(frozen=True)
class FunctionPlan:
    name: str
    reads: tuple[Access, ...]

    def summary(self, limit):
        return dict(function=self.name, reads=len(self.reads),
                    removed=sum(a.direct for a in self.reads),
                    sites=[dict(line=a.node.span.line, column=a.node.span.column,
                                view=a.view, rule=a.rule, bytes=a.width)
                           for a in self.reads[:limit]],
                    omitted=max(0, len(self.reads) - limit))


def _extent(node):
    if node.kind == "call" and node.value == "len" and node.args[0].kind == "name":
        return node.args[0].value


def _separate(a, b):
    # Literal element intervals within one verified local array. No pointer
    # ordering across allocations and no claims about bytes outside a view.
    if not a or not b:
        return False
    owner, lo, hi = a
    other, start, end = b
    return (owner == other and 0 < hi - lo == end - start
            and (hi <= start or end <= lo))


def _function(module, fn):
    body = fn.args[3]
    counts = Counter(id(n) for n in _walk(body) if n.kind == "index")
    stride = proven_reads(fn)
    reads = []
    params = {p.value for p in fn.args[1].args if p.ty in READ_VIEWS}

    def visit(node, loops, views, equal, arrays):
        if node.kind == "block":
            local, lengths, owned = views.copy(), equal.copy(), arrays.copy()
            for stmt in node.args:
                visit(stmt, loops, local, lengths, owned)
                if stmt.kind == "bind":
                    mode, _, init = stmt.args
                    if init.kind == "zero":
                        owned.add(stmt.value)
                    if mode.value == "let" and init.kind == "slice":
                        base, lo, hi = init.args
                        if (base.kind == "name" and base.value in owned
                                and lo.kind == hi.kind == "number"):
                            local[stmt.value] = (base.value, int(lo.value), int(hi.value))
                if stmt.kind == "if":
                    test, yes, no = stmt.args
                    if (test.kind == "binary" and test.value == "!=" and not no.args
                            and len(yes.args) == 1 and yes.args[0].kind == "fail"):
                        a, b = map(_extent, test.args)
                        if a in params and b in params:
                            lengths.add(frozenset((a, b)))
            return
        if node.kind == "for":
            start, end, inner = node.args
            for bound in (start, end):
                visit(bound, loops, views, equal, arrays)
            origin = _extent(end)
            minimum = int(start.value) if start.kind == "number" else 0
            visit(inner, {**loops, node.value: (origin, minimum)}, views, equal, arrays)
            return
        if node.kind == "set" and node.args[0].kind == "index":
            # Never grant a store permission. Its subexpressions can still read.
            children = (*node.args[0].args, node.args[1])
        else:
            children = node.args
        if node.kind == "index":
            base, index = node.args
            view = base.value if base.kind == "name" else ""
            fixed = view and (base.ty in VIEWS or view in arrays)
            rule = "checked"
            if counts[id(node)] != 1:
                rule = "shared-node"
            elif id(node) in stride:
                rule = "stride"
            elif fixed and index.kind == "name" and index.value in loops:
                origin, _ = loops[index.value]
                if origin == view:
                    rule = "cursor"
                elif frozenset((origin, view)) in equal:
                    rule = "guarded-length"
                elif _separate(views.get(origin), views.get(view)):
                    rule = "disjoint-peer"
            elif (fixed and index.kind in ("binary", "checked_binary") and index.value == "-"
                  and index.args[0].kind == "name" and index.args[1].kind == "number"):
                origin, minimum = loops.get(index.args[0].value, (None, 0))
                if origin == view and int(index.args[1].value) <= minimum:
                    rule = "lookback"
            reads.append(Access(node, view, rule, element_bytes(base.ty)))
        for child in children:
            visit(child, loops, views, equal, arrays)

    visit(body, {}, {}, set(), set())
    return FunctionPlan(f"{module}::{fn.value}", tuple(reads))


def analyze(modules):
    block_check.verify(modules)
    return tuple(_function(m.value, fn) for m in modules for fn in m.args if fn.kind == "fn")


def emit_c(modules):
    """Derive proofs only from this verification, never from client JSON."""
    def lower(unit, module, fn):
        result = block_c._Function(unit, module, fn)
        result.direct_reads = frozenset(id(a.node) for a in _function(module, fn).reads if a.direct)
        return result
    return block_c._emit_c(modules, lower)


def revision(modules):
    # asdict alone loses shared node identity. Record the reuse counts in
    # lexical order, never serialize a process-local address.
    uses = []
    for m in modules:
        for fn in m.args:
            if fn.kind == "fn":
                keys = [id(n) for n in _walk(fn.args[3]) if n.kind == "index"]
                counts = Counter(keys)
                uses.append([counts[k] for k in keys])
    payload = json.dumps([ir_document(modules), uses], sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def query(modules, *, function=None, limit=8, expected=None):
    if type(limit) is not int or not 0 <= limit <= 64:
        raise ValueError("limit must be in 0..64")
    plans = analyze(modules)
    key = revision(modules)
    if expected is not None and expected != key:
        raise ValueError("stale IR revision")
    if function is not None:
        plans = tuple(p for p in plans if p.name == function)
        if not plans:
            raise ValueError("unknown qualified function")
    # Limit total output independently of file size. Never return source text.
    remaining = limit
    results = []
    for plan in plans[:16]:
        results.append(plan.summary(remaining))
        remaining -= len(results[-1]["sites"])
    return dict(schema="wootz.access.v1", revision=key, functions=results,
                omitted_functions=len(plans) - len(results))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+")
    parser.add_argument("--function", help="module::function")
    parser.add_argument("--expect", help="required typed IR revision")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--emit-c", type=Path, help="write optimized C11 to a new file")
    args = parser.parse_args(argv)
    try:
        modules = compile_files(args.sources)
        if not modules or not isinstance(modules[0], Node):
            raise ValueError("expected structured Wootz modules")
        reply = query(modules, function=args.function, limit=args.limit, expected=args.expect)
        if args.emit_c:
            code = emit_c(modules)
            with args.emit_c.open("x", encoding="utf-8") as out:
                out.write(code)
    except (ValueError, OSError) as exc:
        error = exc.to_dict() if isinstance(exc, Diagnostic) else dict(code="E_PLAN", message=str(exc))
        print(json.dumps(dict(schema="wootz.access.v1", error=error)), file=sys.stderr)
        return 1
    print(json.dumps(reply, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
