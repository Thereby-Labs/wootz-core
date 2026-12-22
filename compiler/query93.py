"""Opt-in read-only queries over a host-selected subset of verified block IR."""
import json
from threading import RLock
from uuid import uuid4

from . import block_check, Diagnostic, plan85
from .blocks import origin_index
from .stride69 import _walk


def _index(modules, allow):
    if (type(allow) not in (set, frozenset, tuple, list)
            or any(type(name) is not str for name in allow)):
        raise ValueError("E_SCOPE")
    allowed = frozenset(allow)
    try:
        # W-85 reconstructs annotations and verifies ownership before analysis.
        plans = {p.name: p for p in plan85.analyze(modules) if p.name in allowed}
    except Diagnostic:
        raise ValueError("E_IR") from None
    if plans.keys() != allowed:
        raise ValueError("E_SCOPE")

    for plan in plans.values():
        for access in plan.reads:
            span = access.node.span
            if any(type(n) is not int or not 1 <= n < 2**63 for n in (span.line, span.column)):
                raise ValueError("E_IR")

    signatures = {}
    callers = {name: set() for name in allowed}
    for module in modules:
        imports = {d.value for d in module.args if d.kind == "import"}
        local = {}
        for fn in module.args:
            name = f"{module.value}::{fn.value}"
            if fn.kind != "fn" or name not in allowed:
                continue
            params = fn.args[1].args
            origin = origin_index(fn)
            signatures[name] = dict(parameters={p.value: p.ty for p in params},
                                    result=fn.ty, throws=block_check.throws(fn),
                                    origin=None if origin is None else params[origin].value)
            for node in _walk(fn.args[3]):
                if node.kind != "call":
                    continue
                # Qualified enum constructors need not refer to an imported
                # module. Local calls resolve only to earlier declarations.
                prefix, sep, _ = node.value.partition("::")
                target = node.value if sep and prefix in imports else local.get(node.value)
                if target in callers:
                    callers[target].add(name)
            local[fn.value] = name
    return plans, signatures, {name: sorted(users) for name, users in callers.items()}


def _encode(reply, field, max_bytes):
    # At most 64 items. Remove whole trailing entries and include the updated
    # omission count and truncation flag in the measured wire representation.
    while True:
        reply["truncated"] = bool(reply.get("omitted"))
        data = json.dumps(reply, separators=(",", ":")).encode("utf-8")
        if len(data) <= max_bytes:
            return data
        if not field or not reply[field]:
            raise ValueError("E_BUDGET")
        reply[field].pop()
        reply["omitted"] += 1


class Session:
    """One trusted host, one active revision and one explicit read scope."""

    def __init__(self):
        self._lock = RLock()
        self.clear()

    def clear(self):
        """Revoke outstanding revisions, including after a failed source check."""
        with self._lock:
            self._revision = self._index = None

    def replace(self, modules, *, allow):
        """Host only. Every attempt invalidates the previous revision."""
        with self._lock:
            self.clear()
            self._index = _index(modules, allow)
            self._revision = uuid4().hex
            return self._revision

    def current(self, expected):
        """Check freshness of a retained host response, not its authenticity."""
        with self._lock:
            return type(expected) is str and expected == self._revision

    def query(self, *, function, expected, kind="access", limit=8, max_bytes=2048):
        """Return one bounded UTF-8 JSON object. No paths or raw diagnostics."""
        with self._lock:
            if not self.current(expected):
                raise ValueError("E_STALE")
            plans, signatures, callers = self._index
            if type(function) is not str or function not in plans:
                raise ValueError("E_SCOPE")
            if (type(limit) is not int or not 0 <= limit <= 64
                    or type(max_bytes) is not int or not 1 <= max_bytes <= 65536):
                raise ValueError("E_BUDGET")
            if type(kind) is not str or kind not in ("access", "signature", "callers"):
                raise ValueError("E_QUERY")
            reply = dict(schema="wootz.query.v1", revision=expected, kind=kind, function=function)
            if kind == "signature":
                reply.update(signatures[function])
                return _encode(reply, None, max_bytes)
            if kind == "callers":
                names = callers[function]
                reply.update(callers=names[:limit], omitted=max(0, len(names) - limit))
                return _encode(reply, "callers", max_bytes)
            reply.update(plans[function].summary(limit))
            return _encode(reply, "sites", max_bytes)
