"""Public compiler pipeline. No dependency on either reference implementation."""
from dataclasses import asdict
from functools import cache
from pathlib import Path
from typing import Iterable

from . import backend, block_c, block_check, generics33
from .block_parse import is_module, parse_module
from .blocks import (ARITHMETIC_OVERFLOW, HEAP_LIMIT, HEAP_TOO_LARGE, HEAP_UNAVAILABLE,
                     Node, origin_text)
from .frontend import parse
from .ir import Expr, Function, lower, verify as verify_legacy
from .model import Diagnostic, Span

__version__ = "0.1.0-rc.1"

Signature = tuple[tuple[str, ...], str]


Module = tuple[Function, ...] | tuple[Node, ...]


def _structured(module):
    return type(module) is tuple and bool(module) and type(module[0]) is Node


def verify(module: Module) -> None:
    (block_check.verify if _structured(module) else verify_legacy)(module)


def emit_c(module: Module, *, stride=False, bases=False, decisions=None) -> str:
    """Optionally prove strided or planar reads and report eliminated checks per function."""
    if _structured(module):
        return block_c.emit_c(module, stride=stride, bases=bases, decisions=decisions)
    return backend.emit_c(module)


def emit_header(module: Module) -> str:
    return (block_c if _structured(module) else backend).emit_header(module)


def signatures(module: Module) -> dict[str, Signature]:
    if _structured(module):
        verify(module)

        types = {(m.value, d.value): d for m in module for d in m.args
                 if d.kind in ("struct", "enum")}

        @cache
        def abi(ty, name):
            if ty in block_check.SCALARS or ty in block_check.READ_VIEWS:
                return ty
            decl = types[name, ty]
            if decl.kind == "enum":
                fields = "enum " + ",".join(v.value + ":" + v.ty for v in decl.args)
            else:
                fields = ",".join(f.value + ":" + abi(f.ty, name) for f in decl.args)
            return name + "::" + ty + "{" + fields + "}"

        return {f.value: (tuple(abi(p.ty, m.value) for p in f.args[1].args),
                          abi(f.ty, m.value) + origin_text(f, positional=True)
                          + (" throws" if block_check.throws(f) else ""))
                for m in module for f in m.args if f.kind == "fn" and block_check.exported(f)}
    return {f.name: (tuple(p.ty for p in f.params), f.result) for f in module}


def compile_files(paths: Iterable[str | Path], expected: dict[str, Signature] | None = None
                  ) -> Module:
    declarations = []
    structured = None
    for path in map(Path, paths):
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as error:
            raise Diagnostic("E_INPUT", str(error), Span.origin(str(path))) from error
        mode = is_module(text, str(path))
        if structured is not None and structured != mode:
            raise Diagnostic("E_IMPORT", "cannot mix modules and legacy files", Span.origin(str(path)))
        structured = mode
        if mode:
            declarations.append(parse_module(text, str(path)))
        else:
            declarations.extend(parse(text, str(path)))
    module = (generics33.lower if structured else lower)(tuple(declarations))
    verify(module)
    if expected is not None:
        actual = signatures(module)
        exports = ({f.value: f for m in module for f in m.args
                    if f.kind == "fn" and block_check.exported(f)}
                   if structured else {f.name: f for f in module})
        for name, signature in actual.items():
            if expected.get(name) != signature:
                raise Diagnostic("E_ABI", f"unexpected export or signature: {name}", exports[name].span)
        missing = expected.keys() - actual.keys()
        if missing:
            raise Diagnostic("E_ABI", f"missing exports: {sorted(missing)}", module[0].span)
    return module


def ir_document(module: Module) -> dict:
    verify(module)
    if _structured(module):
        document = {"schema": "wootz.ir.v3", "arithmetic": "wrap-to-width",
                    "short_circuit": ["&&", "||"], "bounds": "trap",
                    "modules": [asdict(m) for m in module]}
        if any(map(block_check.has_heap, module)):
            document.update(schema="wootz.ir.v4", heap={
                "live_bytes_per_call": HEAP_LIMIT, "initialization": "zero",
                "release": "owner-block-exit", "limit_status": HEAP_TOO_LARGE,
                "allocation_status": HEAP_UNAVAILABLE})
        if any(map(block_check.has_contracts, module)):
            document.update(schema="wootz.ir.v5", arithmetic="wrap-to-width-unless-checked",
                            requires="trap", checked_overflow="trap",
                            try_overflow_status=ARITHMETIC_OVERFLOW)
        if any(f.kind == "fn" and f.args[2].kind == "borrowed" for m in module for f in m.args):
            document.update(schema="wootz.ir.v6", borrowed_result="single-read-only-parameter")
        if any(d.kind == "enum" for m in module for d in m.args):
            document.update(schema="wootz.ir.v7", variants="closed-exhaustive")
        if any(map(block_check.has_mutable_views, module)):
            document.update(schema="wootz.ir.v8", mutable_views="local-disjoint-literal-ranges")
        if any(f.ty not in block_check.SCALARS for m in module for d in m.args
               if d.kind == "struct" for f in d.args):
            document.update(schema="wootz.ir.v9", nested_values="module-local-copy")
        if any(block_check.has_word_storage(m) or block_check.has_mutable_parameter(m) for m in module):
            document.update(schema="wootz.ir.v10", typed_views="element-counts-byte-budget")
            if "mutable_views" in document:
                document["mutable_views"] = "disjoint-literal-ranges-private-call-reborrows"
        if any(map(block_check.has_divisibility, module)):
            document.update(schema="wootz.ir.v11", divisibility="u64-zero-divisor-false")
        return document

    def extended(expr: Expr) -> bool:
        return expr.op in ("if", "call") or any(extended(a) for a in expr.args)

    functions = [asdict(fn) for fn in module]
    schema = "wootz.ir.v2"
    if not any(fn.bindings or extended(fn.body) for fn in module):
        schema = "wootz.ir.v1"
        for fn in functions:
            del fn["bindings"]
    return {"schema": schema, "arithmetic": "modulo-2^64",
            "short_circuit": ["&&", "||"], "functions": functions}
