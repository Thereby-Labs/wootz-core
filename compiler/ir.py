"""Resolve names and types, then independently check the IR at the backend boundary."""
from __future__ import annotations

from dataclasses import dataclass
import re

from . import frontend
from .model import Diagnostic, Span


@dataclass(frozen=True, slots=True)
class Param:
    name: str
    ty: str
    span: Span


@dataclass(frozen=True, slots=True)
class Expr:
    op: str
    ty: str
    value: int | bool | str | None
    args: tuple[Expr, ...]
    span: Span


@dataclass(frozen=True, slots=True)
class Binding:
    kind: str
    name: str
    ty: str
    init: Expr
    span: Span


@dataclass(frozen=True, slots=True)
class Function:
    name: str
    params: tuple[Param, ...]
    result: str
    body: Expr
    span: Span
    bindings: tuple[Binding, ...] = ()


_TYPES = ("u64", "bool")
_UNKNOWN = Span.origin("<ir>")


@dataclass(frozen=True)
class _Symbol:
    kind: str
    ty: str
    index: int


def _lower_expr(node: frontend.Expr, scope: dict[str, _Symbol],
                exports: dict[str, Function], constant: bool = False) -> Expr:
    op, value = node.op, node.value
    if op == "name":
        if value is None or value not in scope:
            raise Diagnostic("E_OPERAND", f"unknown value {value}", node.token)
        symbol = scope[value]
        if constant and symbol.kind != "const":
            raise Diagnostic("E_CONST", "expected a constant reference", node.token)
        ref = "param" if symbol.kind == "param" else "local"
        return Expr(ref, symbol.ty, symbol.index, (), node.span)
    if op == "bool":
        return Expr("literal", "bool", value == "true", (), node.span)
    if op == "number":
        if value is None or len(value) > 20:
            raise Diagnostic("E_RANGE", "u64 literal must have at most 20 digits", node.token)
        number = int(value)
        if number >= 2**64:
            raise Diagnostic("E_RANGE", "literal outside u64 range", node.token)
        return Expr("literal", "u64", number, (), node.span)

    # Type check both sides even when evaluation will short-circuit.
    args = tuple(_lower_expr(child, scope, exports, constant) for child in node.args)
    if op == "call":
        if constant:
            raise Diagnostic("E_CONST", "constant cannot call a function", node.token)
        if value is None or value not in exports:
            raise Diagnostic("E_CALL", f"expected an earlier export, got {value}", node.token)
        target = exports[value]
        if tuple(arg.ty for arg in args) != tuple(p.ty for p in target.params):
            raise Diagnostic("E_ARGS", f"arguments do not match {value}", node.token)
        return Expr("call", target.result, value, args, node.span)
    if op == "if":
        condition, yes, no = args
        if condition.ty != "bool":
            raise Diagnostic("E_BOOL", "if expects bool", node.token)
        if yes.ty != no.ty:
            raise Diagnostic("E_MIX", "branches must have the same type", node.token)
        return Expr("if", yes.ty, None, args, node.span)
    operand = args[0].ty
    if op != "!" and operand != args[1].ty:
        raise Diagnostic("E_MIX", f"{op} cannot mix {operand} and {args[1].ty}", node.token)
    if op in ("!", "&&", "||"):
        if operand != "bool":
            raise Diagnostic("E_BOOL", f"{op} expects bool", node.token)
    elif op not in ("==", "!=") and operand != "u64":
        raise Diagnostic("E_U64", f"{op} expects u64", node.token)
    ty = "u64" if op in ("+", "-", "*") else "bool"
    return Expr(op, ty, None, args, node.span)


def lower(functions: tuple[frontend.Function, ...]) -> tuple[Function, ...]:
    """Build a module with positional parameter references in declaration order."""
    exports = {}
    for fn in functions:
        if fn.name in exports:
            raise Diagnostic("E_DUPLICATE", f"duplicate export {fn.name}", fn.token)
        scope = {}
        for index, param in enumerate(fn.params):
            if param.name in scope:
                raise Diagnostic("E_DUPLICATE", f"duplicate parameter {param.name}", param.span)
            if param.ty not in _TYPES:
                raise Diagnostic("E_TYPE", f"unknown type {param.ty}", param.type_token)
            scope[param.name] = _Symbol("param", param.ty, index)
        if fn.result not in _TYPES:
            raise Diagnostic("E_TYPE", f"unknown type {fn.result}", fn.result_token)
        params = tuple(Param(p.name, p.ty, p.span) for p in fn.params)
        bindings = []
        for index, local in enumerate(fn.bindings):
            if local.name in scope:
                raise Diagnostic("E_DUPLICATE", f"duplicate binding {local.name}", local.span)
            init = _lower_expr(local.init, scope, exports, local.kind == "const")
            bindings.append(Binding(local.kind, local.name, init.ty, init, local.span))
            scope[local.name] = _Symbol(local.kind, init.ty, index)
        body = _lower_expr(fn.body, scope, exports)
        if body.ty != fn.result:
            raise Diagnostic("E_RESULT", f"expected {fn.result}, got {body.ty}", fn.body.token)
        exports[fn.name] = Function(fn.name, params, fn.result, body, fn.span, tuple(bindings))
    if not exports:
        raise Diagnostic("E_EMPTY", "expected an exported function", _UNKNOWN)
    return tuple(exports.values())


# Closed allowlist of complete signatures, independent of source type inference.
_SIGNATURES = {
    ("!", ("bool",), "bool"),
    ("if", ("bool", "bool", "bool"), "bool"),
    ("if", ("bool", "u64", "u64"), "u64"),
    *((op, ("bool", "bool"), "bool") for op in ("&&", "||", "==", "!=")),
    *((op, ("u64", "u64"), "bool") for op in ("<", ">", "<=", ">=", "==", "!=")),
    *((op, ("u64", "u64"), "u64") for op in ("+", "-", "*")),
}


def _require(ok: bool, message: str, span: Span = _UNKNOWN) -> None:
    if not ok:
        raise Diagnostic("E_IR", message, span)


def _check_span(span: Span) -> None:
    _require(type(span) is Span and type(span.path) is str
             and all(type(n) is int for n in (span.start, span.end, span.line, span.column,
                                              span.end_line, span.end_column))
             and 0 <= span.start < span.end and min(span.line, span.column, span.end_column) >= 1
             and (span.line, span.column) < (span.end_line, span.end_column),
             "invalid source span")


def _check_decl(name: str, ty: str, names: set[str], span: Span) -> None:
    _check_span(span)
    _require(type(name) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", name) is not None
             and name not in ("export", "fn", "return", "true", "false", *_TYPES),
             "invalid declaration name", span)
    _require(name not in names, "duplicate declaration", span)
    _require(type(ty) is str and ty in _TYPES, "invalid declared type", span)
    names.add(name)


def _verify_expr(node: Expr, fn: Function, exports: dict[str, Function],
                 visible: int, constant: bool = False) -> str:
    _require(type(node) is Expr, "expected expression")
    _check_span(node.span)
    op, ty, value, args = node.op, node.ty, node.value, node.args
    _require(type(op) is str and type(ty) is str and ty in _TYPES and type(args) is tuple,
             "invalid expression fields", node.span)
    # Exact types matter: Python's bool is a subclass of int.
    if op == "param":
        _require(not constant and not args and type(value) is int and 0 <= value < len(fn.params)
                 and fn.params[value].ty == ty, "invalid parameter reference", node.span)
    elif op == "local":
        _require(not args and type(value) is int and 0 <= value < visible
                 and fn.bindings[value].ty == ty
                 and (not constant or fn.bindings[value].kind == "const"),
                 "invalid local reference", node.span)
    elif op == "literal":
        valid = type(value) is bool if ty == "bool" else type(value) is int and 0 <= value < 2**64
        _require(not args and valid, "invalid literal", node.span)
    else:
        inputs = tuple(_verify_expr(child, fn, exports, visible, constant) for child in args)
        if op == "call":
            _require(not constant and type(value) is str and value in exports,
                     "invalid call target", node.span)
            callee = exports[value]
            _require(ty == callee.result and inputs == tuple(p.ty for p in callee.params),
                     "invalid call signature", node.span)
        else:
            _require(value is None and (op, inputs, ty) in _SIGNATURES,
                     "invalid operator signature", node.span)
    return ty


def verify(functions: tuple[Function, ...]) -> None:
    """Reject malformed IR before any names, literals or operators reach C."""
    _require(type(functions) is tuple and len(functions) > 0, "expected nonempty module")
    names = set()
    exports = {}
    for fn in functions:
        _require(type(fn) is Function, "expected function")
        _check_decl(fn.name, fn.result, names, fn.span)
        _require(type(fn.params) is tuple, "invalid parameter list", fn.span)
        _require(type(fn.bindings) is tuple, "invalid bindings", fn.span)
        values = set()
        for param in fn.params:
            _require(type(param) is Param, "expected parameter", fn.span)
            _check_decl(param.name, param.ty, values, param.span)
        try:
            for index, local in enumerate(fn.bindings):
                _require(type(local) is Binding and type(local.kind) is str
                         and local.kind in ("const", "let"), "invalid binding", fn.span)
                _check_decl(local.name, local.ty, values, local.span)
                ty = _verify_expr(local.init, fn, exports, index, local.kind == "const")
                _require(ty == local.ty, "incorrect binding type", local.span)
            result = _verify_expr(fn.body, fn, exports, len(fn.bindings))
        except RecursionError:
            raise Diagnostic("E_IR", "cyclic or excessively deep expression", fn.span) from None
        _require(result == fn.result, "incorrect function result", fn.body.span)
        exports[fn.name] = fn
