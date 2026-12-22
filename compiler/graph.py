"""Inspect module dependencies and verify atomic function-body edits in memory."""
import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sys

from . import block_check, emit_header, generics33
from .arith22 import CHECKED, OPERATORS
from .block_parse import parse_module
from .blocks import ARITHMETIC_OVERFLOW, HEAP_TOO_LARGE, HEAP_UNAVAILABLE
from .focus import _version
from .model import Diagnostic, Span


_REFERENTS = {"call": ("fn", "struct"), "type": ("struct", "enum"),
              "borrowed": ("enum",), "fail": ("error",)}


def _error(message, code="E_GRAPH"):
    return Diagnostic(code, message, Span.origin("<graph>"))


def _walk(node, parent=None):
    yield node, parent
    for child in node.args:
        yield from _walk(child, node.kind)


def _source(text, node):
    return text[node.span.start:node.span.end]


def _function(info, fn, text, visible, symbols, checked, module):
    flags, params, result, body = fn.args
    info.update(signature=text[fn.span.start:body.span.start].rstrip(),
                body=asdict(body.span), exported=block_check.exported(fn),
                throws=block_check.throws(fn), requires=[_source(text, c) for c in flags.args],
                parameters={p.value: p.args[0].value for p in params.args}, result=result.value)
    if result.kind == "borrowed":
        info["origin"] = result.args[0].value
    effects, errors, calls = set(), set(), set()
    if flags.args:
        effects.add("contract_trap")
    if any(ty in block_check.VIEWS for ty in info["parameters"].values()):
        effects.add("borrow")
    # Only preceding declarations are visible, including for contextual builtins.
    for node, parent in _walk(fn):
        kind, name = node.kind, node.value
        target = visible.get(name)
        other = symbols.get(target)
        builtin = kind == "call" and (other is None or other["kind"] in {"error", "enum"})
        if kind in {"index", "slice"}:
            effects.add("bounds_trap")
            if kind == "slice":
                effects.add("borrow")
        elif kind == "set" and node.args[0].kind == "index":
            effects.add("write_owner")
        elif kind in ("binary", "checked_binary") and name in block_check.ARITH:
            effects.add("overflow_trap" if checked else "wrap")
        elif kind == "try":
            effects.add("propagate")
        elif kind == "arith" or (builtin and name in OPERATORS):
            if parent == "try" and name in CHECKED.values():
                effects.add("overflow_error")
                errors.add(ARITHMETIC_OVERFLOW)
            else:
                effects.add("overflow_trap" if name.startswith("checked_") else "wrap")
        elif builtin and name == "is_divisible":
            continue
        elif builtin and name == "alloc":
            effects.add("allocate")
            errors.update((HEAP_TOO_LARGE, HEAP_UNAVAILABLE))
        elif kind == "call" and name == "move":
            effects.add("move")
        elif kind == "call" and name in block_check.SCALARS | {"len"}:
            continue
        elif kind in {"type", "borrowed"} and (
                not name or name in block_check.SCALARS or name.startswith("[")):
            continue
        elif kind == "get" and node.args[0].ty:
            # Only the typed IR establishes the declaring struct of an inferred value.
            info["references"].append(dict(kind="field", target=f"{module}::{node.args[0].ty}",
                                           field=name, span=asdict(node.span)))
        elif kind == "call" and other is None and "::" in name:
            qualifier, variant = name.split("::", 1)
            enum = visible.get(qualifier)
            if variant in symbols.get(enum, {}).get("variants", {}):
                info["references"].append(dict(kind="variant", target=enum, variant=variant,
                                               span=asdict(node.span)))
            else:
                info["unresolved"].append(dict(kind=kind, name=name, span=asdict(node.span)))
        elif kind == "match" and node.args[0].ty:
            enum = visible[node.args[0].ty]
            info["references"].extend(dict(kind="pattern", target=enum, variant=arm.value,
                                           span=asdict(arm.span)) for arm in node.args[1:])
        elif kind in _REFERENTS:
            if not other or other["kind"] not in _REFERENTS[kind]:
                info["unresolved"].append(dict(kind=kind, name=name, span=asdict(node.span)))
                continue
            if kind == "call":
                if other["kind"] == "struct":
                    kind = "construct"
                else:
                    calls.add(target)
            if kind == "fail":
                effects.add("fail")
                if other["code"] is not None:
                    errors.add(other["code"])
            info["references"].append(dict(kind=kind, target=target, span=asdict(node.span)))
    info["calls"] = sorted(calls)
    info["direct_effects"] = sorted(effects)
    for target in calls:
        effects.update(symbols[target]["effects"])
        errors.update(symbols[target]["errors"])
    info.update(effects=sorted(effects), errors=sorted(errors))


def _validate(sources):
    if not sources or any(type(p) is not str or type(s) is not str for p, s in sources.items()):
        raise _error("expected a nonempty path to source mapping", "E_INPUT")
    try:
        for path, text in sources.items():
            path.encode("utf-8")
            text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _error("expected UTF-8 paths and sources", "E_INPUT") from exc


def _analyze(sources, *, strict=False):
    _validate(sources)
    trees = tuple(parse_module(text, path) for path, text in sources.items())
    templates = {d.span for m in trees for d in m.args if d.kind == "template"}
    diagnostics = []
    header = None
    try:
        trees = generics33.lower(trees)
    except Diagnostic as exc:
        if strict or templates or exc.code == "E_IR":
            raise
        report = exc.to_dict()
        span = report.pop("span")
        diagnostics.append(dict(report, symbol=None, **span))
    else:
        header = emit_header(trees)  # reconstruct types and ownership before emission

    return _describe(sources, trees, templates, diagnostics), header


def _describe(sources, trees, templates, diagnostics):
    """Index typed trees or annotate a partial graph after a reported error."""
    symbols, modules, exports = {}, {}, {}
    for tree in trees:
        name, path = tree.value, tree.span.path
        if name in modules:
            raise Diagnostic("E_DUP", "ambiguous module", tree.span)
        visible, imports = {}, []
        checked = tree.kind == "checked_module"
        modules[name] = dict(path=path, imports=imports, arithmetic="checked" if checked else "wrapping")
        text = sources[path]
        for item in tree.args:
            if item.kind == "import":
                imports.append(item.value)
                visible.update(exports.get(item.value, {}))
                continue
            key = f"{name}::{item.value}"
            if key in symbols:
                raise Diagnostic("E_DUP", f"ambiguous symbol {key}", item.span)
            source = _source(text, item)
            info = dict(kind=item.kind, span=asdict(item.span), references=[], unresolved=[],
                        callers=[], users=[], digest=sha256(source.encode()).hexdigest())
            if item.span in templates:
                info["specialization"] = True
            if item.kind == "fn":
                _function(info, item, text, visible, symbols, checked, name)
                if info["exported"]:
                    exports.setdefault(name, {})[key] = key
                for target in info["calls"]:
                    symbols[target]["callers"].append(key)
            else:
                info["signature"] = source
                if item.kind == "struct":
                    info["fields"] = {f.value: f.args[0].value for f in item.args}
                    for field in item.args:
                        ty = field.args[0]
                        if field.ty and field.ty not in block_check.SCALARS:
                            info["references"].append(dict(kind="type", target=f"{name}::{ty.value}",
                                                           span=asdict(ty.span)))
                elif item.kind == "enum":
                    info["variants"] = {v.value: v.args[0].value if v.args else None
                                        for v in item.args}
                elif item.kind == "error":
                    # Even invalid, arbitrarily long literals must be inspectable.
                    code = item.args[0].value.lstrip("0") or "0"
                    value = int(code) if len(code) <= 5 else 0
                    info["code"] = value if 1 <= value <= 65535 else None
            visible[item.value] = key
            symbols[key] = info
            for error in diagnostics:
                if (error["path"] == path and item.span.start <= error["start"]
                        and error["end"] <= item.span.end):
                    error["symbol"] = key
    # Field types can be declared after their containing struct.
    for key, info in symbols.items():
        for target in {r["target"] for r in info["references"]}:
            symbols[target]["users"].append(key)
    graph = dict(schema="wootz.graph.v1", version=_version(sources),
                 status="partial" if diagnostics else "verified", diagnostics=diagnostics,
                 modules=modules, symbols=symbols)
    return graph


def build(sources: dict[str, str]) -> dict:
    """Return a JSON-ready graph. Partial graphs are untrusted repair hints only."""
    return _analyze(sources)[0]


def _metadata(graph, schema):
    return dict(schema=f"wootz.{schema}.v1", version=graph["version"],
                status=graph["status"], diagnostics=graph["diagnostics"])


def _symbol(graph, target):
    if type(target) is not str or target not in graph["symbols"]:
        raise _error(f"unknown symbol {target}")
    return graph["symbols"][target]


def find(sources: dict[str, str], query: str = "") -> dict:
    """Locate declarations by a substring without returning any bodies."""
    graph = build(sources)
    return dict(_metadata(graph, "find"), matches={
        key: dict(path=d["span"]["path"], line=d["span"]["line"], signature=d["signature"])
        for key, d in graph["symbols"].items() if query in key})


def context(sources: dict[str, str], target: str | None = None) -> dict:
    """Inspect one body and the signatures it uses. Default to the diagnostic site."""
    graph = build(sources)
    view = _metadata(graph, "context")
    if target is None:
        if not graph["diagnostics"]:
            raise _error("no diagnostic, supply a symbol or use --find")
        target = graph["diagnostics"][0]["symbol"]
        if not target:
            return dict(view, target=None)
    info = _symbol(graph, target)
    if info["kind"] != "fn":
        return dict(view, target=target, signature=info["signature"], users=info["users"])
    span = info["body"]
    dependencies = {r["target"]: graph["symbols"][r["target"]]["signature"]
                    for r in info["references"]}
    return dict(view, target=target, signature=info["signature"], dependencies=dependencies,
                arithmetic=graph["modules"][target.split("::")[0]]["arithmetic"],
                fragment=sources[span["path"]][span["start"]:span["end"]],
                callers=info["callers"], effects=info["effects"], errors=info["errors"],
                unresolved=[r["name"] for r in info["unresolved"]])


def _reachable(graph, roots, edge="users"):
    seen = set(roots)
    pending = list(seen)
    while pending:
        for key in _symbol(graph, pending.pop())[edge]:
            if key not in seen:
                seen.add(key)
                pending.append(key)
    return seen


def closure(graph: dict, roots: list[str]) -> list[str]:
    """Select entry points and all known callees in declaration order."""
    if not roots or any(_symbol(graph, key)["kind"] != "fn" for key in roots):
        raise _error("expected function roots")
    found = _reachable(graph, roots, "calls")
    return [key for key in graph["symbols"] if key in found]


def impact(sources: dict[str, str], target: str, tests: dict[str, list[str]] | None = None) -> dict:
    """Map all reverse dependencies to explicitly supplied test entry points."""
    graph = build(sources)
    users = _reachable(graph, [target])
    full = graph["status"] == "partial"
    selected = []
    for test, entries in (tests or {}).items():
        if not entries or any(_symbol(graph, key)["kind"] != "fn" for key in entries):
            raise _error(f"invalid test roots for {test}")
        if full or users.intersection(entries):
            selected.append(test)
    sites = [dict(user=user, **ref) for user in _symbol(graph, target)["users"]
             for ref in graph["symbols"][user]["references"] if ref["target"] == target]
    return dict(_metadata(graph, "impact"), target=target, references=sites,
                affected=sorted(users), full_recheck=full, tests=sorted(selected))


def invalidated(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Conservative symbol invalidation. Positions always belong to one revision."""
    if before == after and list(before) == list(after):
        return []
    old, new = build(before), build(after)
    a, b = old["symbols"], new["symbols"]
    if (old["status"] != "verified" or new["status"] != "verified"
            or list(old["modules"].items()) != list(new["modules"].items())
            or list(a) != list(b)):
        return sorted(a.keys() | b.keys())
    # A template can keep its source text while instance IDs are
    # reassigned. Invalidate those symbols and both sets of callers.
    changed = {key for key in a if a[key]["digest"] != b[key]["digest"]
               or a[key].get("specialization") or b[key].get("specialization")}
    return sorted(_reachable(old, changed) | _reachable(new, changed))


def _budget_entries(graph):
    return {key for key, info in graph["symbols"].items()
            if info.get("exported") and info["throws"] and "allocate" in info["effects"]}


def apply(sources: dict[str, str], version: str, edits: dict[str, str]) -> dict[str, str]:
    """Replace whole bodies atomically. Never read or write paths from a patch."""
    sources = dict(sources)
    if version != _version(sources):
        raise _error("input revision changed", "E_STALE")
    if type(edits) is not dict or not edits or any(type(v) is not str for v in edits.values()):
        raise _error("expected symbol to function body mapping", "E_PATCH")
    old, header = _analyze(sources)
    changes = {}
    for key, value in edits.items():
        info = _symbol(old, key)
        if info["kind"] != "fn" or info.get("specialization"):
            raise _error("expected an editable source function", "E_PATCH")
        span = info["body"]
        replacement = (span["start"], span["end"], key, value.strip())
        changes.setdefault(span["path"], []).append(replacement)
    candidate = sources.copy()
    expected = {}
    for path, items in changes.items():
        cursor, offset, parts = 0, 0, []
        for start, end, key, value in sorted(items):
            parts.extend((sources[path][cursor:start], value))
            expected[key] = (path, start + offset, start + offset + len(value))
            offset += len(value) - (end - start)
            cursor = end
        candidate[path] = "".join(parts) + sources[path][cursor:]
    new, public = _analyze(candidate, strict=True)
    for key, bounds in expected.items():
        body = _symbol(new, key).get("body")
        if not body or (body["path"], body["start"], body["end"]) != bounds:
            raise _error("replacement crossed the selected body", "E_PATCH")
    if ((header is not None and public != header)
            or _budget_entries(old) != _budget_entries(new)):
        raise _error("public ABI changed", "E_ABI")
    return candidate


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise _error("duplicate JSON key", "E_PATCH")
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("paths", type=Path, nargs="+")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--context", metavar="SYMBOL")
    mode.add_argument("--diagnose", action="store_true")
    mode.add_argument("--find", metavar="SUBSTRING")
    mode.add_argument("--impact", metavar="SYMBOL")
    mode.add_argument("--apply", metavar="VERSION", help="read a JSON body map from stdin")
    args = cli.parse_args(argv)
    try:
        sources = {str(p): p.read_bytes().decode("utf-8") for p in args.paths}
        if len(sources) != len(args.paths):
            raise _error("duplicate module path", "E_INPUT")
        if args.apply is not None:
            edits = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=_unique)
            revised = apply(sources, args.apply, edits)
            result = dict(schema="wootz.patch.v1", status="verified", version=_version(revised),
                          sources={p: s for p, s in revised.items() if s != sources[p]},
                          invalidated=invalidated(sources, revised))
        elif args.impact is not None:
            result = impact(sources, args.impact)
        elif args.find is not None:
            result = find(sources, args.find)
        elif args.context is not None or args.diagnose:
            result = context(sources, args.context)
        else:
            result = build(sources)
        print(json.dumps(result, separators=(",", ":")))
    except (OSError, ValueError, RecursionError) as exc:
        error = exc if isinstance(exc, Diagnostic) else _error(str(exc), "E_INPUT")
        print(json.dumps(error.to_dict()), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
