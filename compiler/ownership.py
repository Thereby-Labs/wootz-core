"""Check owner availability and last-use loans after module type checking.

The type checker resolves names without shadowing and checks expression shapes,
call signatures and scalar-only fields. Only a binding can transfer ownership.
"""
from collections import ChainMap
from dataclasses import dataclass

from .blocks import BUFFERS, MUT_VIEWS, VIEWS, Node, origin_index
from .loans25 import loan_conflicts
from .model import Diagnostic


@dataclass
class _Scope:
    # An owner maps to its possible move site, or None while definitely live.
    owners: dict[str, Node | None]
    views: set[str]
    conflicts: dict[int, Diagnostic]

    def read(self, expr: Node) -> None:
        if expr.kind == "name" and expr.ty.startswith("["):
            name = expr.value
            if expr.ty in VIEWS:
                if name not in self.views:
                    raise Diagnostic("E_ESCAPE", f"view '{name}' is out of scope", expr.span)
            elif name not in self.owners:
                raise Diagnostic("E_ESCAPE", f"owner '{name}' is out of scope", expr.span)
            elif (site := self.owners[name]) is not None:
                raise Diagnostic("E_MOVED", f"'{name}' may have been moved on line "
                                 f"{site.span.line}", expr.span)
        if expr.kind == "call" and expr.value == "move":
            raise Diagnostic("E_ESCAPE", "move must initialize a new owner", expr.span)
        for child in expr.args:
            self.read(child)

    def exclusive(self, owner: Node) -> None:
        if owner.kind != "name" or owner.value not in self.owners:
            raise Diagnostic("E_BORROW", "expected a named owner", owner.span)

    def bind(self, stmt: Node) -> None:
        mode, _, init = stmt.args
        if stmt.ty in BUFFERS or stmt.ty.startswith(("[u8;", "[u32;")):
            if mode.value != "var":
                raise Diagnostic("E_ESCAPE", "arrays require a local var", stmt.span)
            if init.kind == "call" and init.value == "move":
                source, = init.args
                self.read(source)
                self.exclusive(source)
                self.owners[source.value] = source
            elif stmt.ty in BUFFERS:
                if (init.kind != "try" or len(init.args) != 1
                        or init.args[0].kind != "call" or init.args[0].value != "alloc"):
                    raise Diagnostic("E_ESCAPE", "a buffer requires try alloc or move", init.span)
                self.read(init)
            elif init.kind != "zero":
                raise Diagnostic("E_ESCAPE", "use zero or move to initialize an array", init.span)
            self.owners[stmt.value] = None
            return

        self.read(init)
        if stmt.ty in VIEWS:
            # The loan pass has traced slices, aliases and calls to a named root.
            if mode.value != "let":
                raise Diagnostic("E_ESCAPE", "a view requires a local let", stmt.span)
            self.views.add(stmt.value)

    def block(self, body: Node) -> dict[str, Node] | None:
        """Return new moves of outer owners on fallthrough, or None if no path continues."""
        local = _Scope(self.owners.copy(), self.views.copy(), self.conflicts)
        for stmt in body.args:
            if id(stmt) in self.conflicts:
                raise self.conflicts[id(stmt)]
            if stmt.kind == "bind":
                local.bind(stmt)
            elif stmt.kind == "set":
                target, value = stmt.args
                local.read(target)
                local.read(value)
                if value.ty.startswith("["):
                    raise Diagnostic("E_ESCAPE", "cannot reassign an array or view", value.span)
                if target.kind == "index" and target.args[0].ty not in MUT_VIEWS:
                    local.exclusive(target.args[0])
            elif stmt.kind == "if":
                condition, yes, no = stmt.args
                local.read(condition)
                left, right = local.block(yes), local.block(no)
                if left is None and right is None:
                    return None
                # A move on either continuing path prevents future use.
                local.owners.update(left or {})
                local.owners.update(right or {})
            elif stmt.kind == "for":
                lo, hi, loop = stmt.args
                local.read(lo)
                local.read(hi)
                moves = local.block(loop)
                if moves:
                    site = next(iter(moves.values()))
                    raise Diagnostic("E_LOOP_MOVE", f"'{site.value}' could be moved again "
                                     "on the next iteration", site.span)
            elif stmt.kind == "return":
                result, = stmt.args
                local.read(result)
                if result.ty.startswith("[") and result.ty != "[]u8":
                    raise Diagnostic("E_ESCAPE", "cannot return an owner", result.span)
                return None
            elif stmt.kind == "fail":
                return None
            else:
                raise Diagnostic("E_IR", "unknown statement in ownership check", stmt.span)
        return {name: site for name, site in local.owners.items()
                if site is not None and name in self.owners and self.owners[name] is None}


def verify_ownership(modules: tuple[Node, ...]) -> None:
    """Verify typed modules without changing the IR or sharing state across functions."""
    # Type checking already enforces visibility. Trust a callee's declared
    # origin only after checking every return in its body, including imports.
    _verify_with_origins(modules, {})


def _verify_with_origins(modules, qualified):
    """Extend the checked return origins of previously verified modules."""
    for module in modules:
        origins = ChainMap({}, qualified)
        for fn in module.args:
            if fn.kind == "fn":
                _, params, _, body = fn.args
                views = {p.value for p in params.args if p.ty in VIEWS}
                _Scope({}, views, loan_conflicts(fn, origins)).block(body)
                if (index := origin_index(fn)) is not None:
                    origins[fn.value] = index
                    qualified[f"{module.value}::{fn.value}"] = index
