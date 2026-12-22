"""Show a focused maintenance view and check one complete body without writing it."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys

from . import graph
from .focus import _version
from .model import Diagnostic


SYNTAX = """Blocks: let x = e; var y: u64 = 0; y = u64(x);
if cond { return y; } else { fail ErrorName; }
for i in 0..len(data) { ... }  // exclusive end
let v = try f(x);  // propagate in throws
&& and || short-circuit. wrapping_add(a,b) wraps."""
LOOP_HINT = "No continue statement. Guard the loop action with if condition { ... }."
DIAGNOSTIC_BYTES = 160


def compact(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=True)


def diagnostic(error, view=None, body=""):
    """Bound serialized ASCII, including escapes. Never echo paths or source lines."""
    if not isinstance(error, Diagnostic):
        return compact(dict(code="E_INPUT", message="invalid input"))
    result = dict(code=error.code)
    if view and error.span.path == view.path:
        offset = error.span.start - view.start
        text = body.strip()
        if 0 <= offset < len(text):
            # Parser offsets refer to original text, including both characters of CRLF.
            prefix = text[:offset].replace("\r\n", "\n").replace("\r", "\n")
            result["body"] = [prefix.count("\n") + 1, len(prefix) - prefix.rfind("\n")]
    message = error.message
    for length in range(min(len(message), DIAGNOSTIC_BYTES), -1, -1):
        result["message"] = message[:length] + ("..." if length < len(message) else "")
        data = compact(result)
        if len(data) <= DIAGNOSTIC_BYTES:
            return data
    return compact(dict(code="E_LIMIT"))


@dataclass(frozen=True)
class View:
    version: str
    target: str
    text: str
    path: str
    start: int
    include: tuple[str, ...] = ()

    def apply(self, sources, body):
        """Host holds both identity and revision. The proposal is only Wootz text."""
        candidate = graph.apply(sources, self.version, {self.target: body})
        # A legal program may introduce a dependency this view cannot represent.
        capture(candidate, self.target, self.include)
        return candidate


def capture(sources, target, include=(), *, syntax=False, loop_hint=False):
    """Show direct references once. Explicit expansion never extends write access."""
    sources = dict(sources)
    index, _ = graph._analyze(sources, strict=True)
    bodies = tuple(dict.fromkeys((target, *include)))
    text = _render(sources, index, bodies, target, syntax, loop_hint)
    body = index["symbols"][target]["body"]
    return View(index["version"], target, text, body["path"], body["start"], bodies[1:])


def read_text(sources, target):
    """Render a read-only function and direct signatures without creating an edit view."""
    sources = dict(sources)
    index, _ = graph._analyze(sources, strict=True)
    return _render(sources, index, (target,), None, False, False)


def _render(sources, index, bodies, target, syntax, loop_hint):
    symbols = index["symbols"]
    selected = set(bodies)
    for key in bodies:
        info = graph._symbol(index, key)
        if info["kind"] != "fn" or info.get("specialization"):
            raise graph._error("expected source functions", "E_PATCH")
        selected.update(ref["target"] for ref in info["references"])
    lines = []
    module = None
    for key, info in symbols.items():
        if key not in selected:
            continue
        if info.get("specialization"):
            raise graph._error("generic dependencies are unsupported", "E_PATCH")
        owner = key.split("::")[0]
        if module != owner:
            module = owner
            lines.append(f"{owner} ({index['modules'][owner]['arithmetic']})")
        if key not in bodies:
            lines.append(info["signature"])
            continue
        effects = ",".join(info["effects"]) or "-"
        errors = ",".join(map(str, info["errors"])) or "-"
        mode = "edit" if key == target else "read"
        lines.append(f"{mode} effects={effects} errors={errors}")
        span = info["span"]
        lines.append(sources[span["path"]][span["start"]:span["end"]])
    if syntax:
        lines.append(SYNTAX)
    if loop_hint:
        lines.append(LOOP_HINT)
    return "\n".join(lines)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("target", metavar="MODULE::FUNCTION")
    cli.add_argument("paths", type=Path, nargs="+")
    cli.add_argument("--include", action="append", default=[], metavar="MODULE::FUNCTION")
    cli.add_argument("--syntax", action="store_true")
    cli.add_argument("--loop-hint", action="store_true")
    cli.add_argument("--check", metavar="VERSION", help="read a raw replacement body from stdin")
    args = cli.parse_args(argv)
    view, body = None, ""
    try:
        sources = {str(path): path.read_bytes().decode("utf-8") for path in args.paths}
        if len(sources) != len(args.paths):
            raise graph._error("duplicate module path", "E_INPUT")
        if args.check is not None and args.check != _version(sources):
            raise graph._error("input revision changed", "E_STALE")
        view = capture(sources, args.target, args.include, syntax=args.syntax,
                       loop_hint=args.loop_hint)
        if args.check is None:
            result = dict(schema="wootz.maintenance.v1", target=view.target,
                          version=view.version, text=view.text)
        else:
            body = sys.stdin.buffer.read().decode("utf-8")
            candidate = view.apply(sources, body)
            result = dict(schema="wootz.maintenance-check.v1", status="verified",
                          target=view.target, version=_version(candidate))
        print(compact(result))
    except (OSError, ValueError, RecursionError) as error:
        print(diagnostic(error, view, body), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
