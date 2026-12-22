"""Read a function or propose a checked replacement without modifying input files."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

from . import block_check, emit_header, generics33
from .block_parse import parse_module
from .context13 import compact
from .model import Diagnostic, Span


def _check(sources):
    trees = tuple(parse_module(text, name) for name, text in sources.items())
    ir = generics33.lower(trees)
    block_check.verify(ir)
    return trees, emit_header(ir)


def _select(trees, target, part):
    if part not in ("body", "return"):
        raise ValueError("invalid view")
    for tree in trees:
        for fn in tree.args:
            if fn.kind != "fn" or f"{tree.value}::{fn.value}" != target:
                continue
            body = fn.args[3]
            if part == "body":
                return fn, body.span
            if len(body.args) == 1 and body.args[0].kind == "return":
                return fn, body.args[0].args[0].span
            raise Diagnostic("E_FOCUS", "expected a single return statement", body.span)
    raise Diagnostic("E_FOCUS", f"unknown function {target}", trees[0].span)


def _version(sources):
    # Cover paths, module order, dependency contents and original line endings.
    return sha256(json.dumps(list(sources.items()), ensure_ascii=True).encode()).hexdigest()


def inspect(sources: dict[str, str], target: str, part: str = "body") -> dict:
    """Return UTF-8 source fragments using the parser's character offsets."""
    trees, _ = _check(sources)
    fn, span = _select(trees, target, part)
    text = sources[span.path]
    return dict(version=_version(sources), target=target, part=part,
                signature=text[fn.span.start:fn.args[3].span.start].rstrip(),
                fragment=text[span.start:span.end])


def replace(sources: dict[str, str], target: str, part: str, version: str, value: str) -> str:
    """Check the original and the integrated candidate. Return the changed module only."""
    if version != _version(sources):
        raise Diagnostic("E_STALE", "input revision changed", Span.origin("<focus>"))
    trees, abi = _check(sources)
    _, old = _select(trees, target, part)
    text = sources[old.path]
    value = value.strip()
    candidate = text[:old.start] + value + text[old.end:]
    revised, public = _check({**sources, old.path: candidate})
    _, new = _select(revised, target, part)
    if (new.path != old.path or new.start != old.start or new.end != old.start + len(value)
            or public != abi):
        raise Diagnostic("E_FOCUS", "replacement crossed the selected node or changed ABI", old)
    return candidate


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("target", help="module::function")
    cli.add_argument("paths", type=Path, nargs="+")
    cli.add_argument("--part", choices=("body", "return"), default="body")
    cli.add_argument("--replace", metavar="VERSION", help="read replacement from stdin")
    args = cli.parse_args(argv)
    try:
        sources = {str(p): p.read_bytes().decode("utf-8") for p in args.paths}
        if len(sources) != len(args.paths):
            raise Diagnostic("E_INPUT", "duplicate module path", Span.origin("<focus>"))
        if args.replace is None:
            print(json.dumps(inspect(sources, args.target, args.part), separators=(",", ":")))
        else:
            result = replace(sources, args.target, args.part, args.replace,
                             sys.stdin.buffer.read().decode("utf-8"))
            sys.stdout.buffer.write(result.encode("utf-8"))
    except (OSError, UnicodeError, Diagnostic) as exc:
        error = exc if isinstance(exc, Diagnostic) else Diagnostic(
            "E_INPUT", str(exc), Span.origin("<focus>"))
        print(compact(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
