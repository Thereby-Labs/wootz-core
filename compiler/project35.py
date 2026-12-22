"""Resolve a closed set of Wootz sources without filesystem import search."""
import argparse
import json
from pathlib import Path
import sys

from . import emit_c, emit_header, generics33, verify
from .block_parse import parse_module
from .model import Diagnostic, Span


def resolve(entry: str, sources: dict[str, str]):
    """Topologically order the explicit, UTF-8 module set and check visibility."""
    trees = {}
    for path in sorted(sources):
        tree = parse_module(sources[path], path)
        if tree.value in trees:
            raise Diagnostic("E_DUP", f"duplicate module {tree.value}", tree.span)
        trees[tree.value] = tree
    if entry not in trees:
        raise Diagnostic("E_IMPORT", f"unknown entry {entry}", Span.origin("<project>"))
    # Explicit stack also handles long chains without Python recursion.
    ordered = {}
    visiting = set()
    todo = [(entry, None)]
    while todo:
        name, edge = todo.pop()
        if name in ordered:
            continue
        if name not in trees:
            raise Diagnostic("E_IMPORT", f"unresolved module {name}", edge.span)
        tree = trees[name]
        if edge is tree:
            visiting.remove(name)
            ordered[name] = tree
            continue
        if name in visiting:
            raise Diagnostic("E_CYCLE", f"cyclic import of {name}", edge.span)
        visiting.add(name)
        todo.append((name, tree))
        todo.extend((node.value, node) for node in reversed(tree.args) if node.kind == "import")
    for name in sorted(trees.keys() - ordered.keys()):
        raise Diagnostic("E_IMPORT", f"unused project module {name}", trees[name].span)
    module = generics33.lower(tuple(ordered.values()))
    verify(module)
    return module


def load(entry, paths):
    sources = {}
    for path in map(Path, paths):
        if str(path) in sources:
            raise Diagnostic("E_DUP", "repeated source path", Span.origin(str(path)))
        try:
            sources[str(path)] = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as error:
            raise Diagnostic("E_INPUT", str(error), Span.origin(str(path))) from error
    return resolve(entry, sources)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", required=True, help="root module name")
    parser.add_argument("--emit", choices=("order", "c", "header"), default="order")
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)
    try:
        unit = load(args.entry, args.paths)
        if args.emit == "order":
            print(json.dumps([m.value for m in unit]))
        else:
            print((emit_c if args.emit == "c" else emit_header)(unit), end="")
    except Diagnostic as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
