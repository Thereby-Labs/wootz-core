"""Last uses of shared and exclusive views in typed, structured Wootz blocks."""
from .blocks import MUT_VIEWS, READ_VIEWS, VIEWS, Node
from .model import Diagnostic


def _reads(expr, live, owners, accesses, *, argument=False):
    if expr.ty in MUT_VIEWS and (argument or expr.kind == "name"):
        # A mutable call argument is either a named view or its literal slice.
        # The latter has no other effects. Record the base just once.
        base = expr.args[0] if expr.kind == "slice" else expr
        live[base.value] = base
        accesses.setdefault(base.value, []).append((expr, argument))
        return
    if expr.kind == "name" and expr.ty.startswith("["):
        if expr.ty in VIEWS:
            live[expr.value] = expr
        else:
            owners.append(expr)
    for child in expr.args:
        _reads(child, live, owners, accesses, argument=expr.kind == "call" and expr.value != "len")


def _source(expr: Node, origins) -> Node:
    """Follow just the result's provenance. All arguments still count as reads."""
    while expr.kind != "name":
        if expr.kind in {"slice", "try"}:
            expr = expr.args[0]
        elif expr.kind == "call" and expr.value in origins:
            expr = expr.args[origins[expr.value]]
        else:
            raise Diagnostic("E_ESCAPE", "cannot establish a single view origin", expr.span)
    return expr


def _roots(block, outer, origins):
    """Track local storage as well as each view's first loan and owner."""
    roots = outer.copy()
    for stmt in block.args:
        if stmt.kind != "bind" or not stmt.ty.startswith("["):
            continue
        if stmt.ty in VIEWS:
            source = _source(stmt.args[2], origins)
            if source.ty in READ_VIEWS:
                roots[stmt.value] = roots[source.value]
            else:
                roots[stmt.value] = (source.value, stmt)
        else:
            roots[stmt.value] = (stmt.value, stmt)
    return roots


def _overlap(first, second):
    # Both are direct, type-checked loans with literal half-open bounds.
    _, a, b = first.args
    _, c, d = second.args
    return max(int(a.value), int(c.value)) < min(int(b.value), int(d.value))


def _call_conflict(accesses):
    # C leaves the order of ordinary operands open. Treat sibling and nested
    # calls, other reads, and the destination of a store as simultaneous.
    for name, uses in accesses.items():
        if not any(write for _, write in uses):
            continue
        for index, (first, write) in enumerate(uses):
            for other, exclusive in uses[index + 1:]:
                if not (write or exclusive):
                    continue
                if first.kind == other.kind == "slice" and not _overlap(first, other):
                    continue
                return Diagnostic("E_BORROW", f"conflicting call access to '{name}'",
                                  other.span, origin=first.span, use=other.span)
    return None


def _conflict(owner, roots, live, *, write=False, loan=None):
    for name, use in live.items():
        if name not in roots or roots[name][0] != owner.value:
            continue
        first = roots[name][1]
        if first.ty in MUT_VIEWS:
            if loan is not None and not _overlap(first.args[2], loan.args[2]):
                continue
        elif not write and loan is None:
            continue  # Multiple readers are compatible.
        origin = first.span
        return Diagnostic("E_BORROW", f"'{owner.value}' borrowed at "
                          f"{origin.line}:{origin.column}, '{name}' may be used at "
                          f"{use.span.line}:{use.span.column}", owner.span,
                          origin=origin, use=use.span)
    return None


def loan_conflicts(fn: Node, origins) -> dict[int, Diagnostic]:
    """Record a witness per conflict. Report in the forward ownership pass.

    A loop can exit immediately. Its body cannot redefine an outer view, so
    the least fixed point at its test is exactly OUT union body free reads.
    Summarize nested loops once, then check their backedges in a second pass.
    Statement identities are local to this tree, independent of source spans.
    """
    _, params, result, body = fn.args
    expected = result.args[0].value if result.kind == "borrowed" else None
    loops = {}
    errors = {}

    def walk(block, after, outer=None):
        live = after.copy()
        roots = None if outer is None else _roots(block, outer, origins)

        def read(stmt, *expressions):
            # Include uses in this expression before checking owner reads.
            # A new mutable binding is the sole exception to whole-owner access.
            owners, accesses = [], {}
            for expr in expressions:
                _reads(expr, live, owners, accesses)
            if roots is not None:
                if error := _call_conflict(accesses):
                    errors.setdefault(id(stmt), error)
                loan = stmt if stmt.kind == "bind" and stmt.ty in MUT_VIEWS else None
                for owner in owners:
                    if error := _conflict(owner, roots, live, loan=loan):
                        errors.setdefault(id(stmt), error)
                        break

        for stmt in reversed(block.args):
            kind, args = stmt.kind, stmt.args
            if kind == "if":
                cond, yes, no = args
                live = walk(yes, live, roots) | walk(no, live, roots)
                read(stmt, cond)
                continue
            if kind == "for":
                lo, hi, loop = args
                if roots is None:
                    loops[id(loop)] = walk(loop, {})
                live.update(loops[id(loop)])
                if roots is not None:
                    walk(loop, live, roots)
                # The bounds are captured once, outside the backedge.
                read(stmt, lo, hi)
                continue
            if kind in {"return", "fail"}:
                live.clear()
            if roots is not None and kind == "return" and args[0].ty == "[]u8":
                source = _source(args[0], origins)
                name, site = roots[source.value]
                if expected != name:
                    use = args[0].span
                    errors[id(stmt)] = Diagnostic(
                        "E_ESCAPE", f"view from '{name}' at {site.span.line}:{site.span.column} "
                        f"returned at {use.line}:{use.column}, expected origin '{expected}'",
                        stmt.span, origin=site.span, use=use)
            if kind == "bind":
                live.pop(stmt.value, None)
                if roots is not None:
                    # An earlier, disjoint inner scope can reuse this name.
                    roots.pop(stmt.value, None)
            # The actual store follows evaluation of index and value.
            owner = None
            if kind == "set" and args[0].kind == "index":
                owner = args[0].args[0]
            elif kind == "bind" and args[2].kind == "call" and args[2].value == "move":
                owner, = args[2].args
            if roots is not None and owner is not None:
                if error := _conflict(owner, roots, live, write=True):
                    errors[id(stmt)] = error
            read(stmt, stmt)
        return live

    walk(body, {})
    walk(body, {}, {p.value: (p.value, p) for p in params.args if p.ty in READ_VIEWS})
    return errors
