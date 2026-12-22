"""Parse Wootz modules and retain source locations for the block IR."""

from dataclasses import replace
from itertools import tee
import re

from .blocks import Node
from .frontend import _MAX_EXPRESSION_DEPTH, _MAX_NAME_LENGTH, _PRECEDENCE, _Token, _cover, _scan
from .model import Diagnostic, Span


_TOKENS = re.compile(
    r"(?P<trivia>//[^\r\n]*|\s+)"
    r"|(?P<identifier>[A-Za-z][A-Za-z0-9_]*)"
    r"|(?P<number>[0-9]+)"
    r"|(?P<symbol>->|&&|\|\||==|!=|>=|<=|::|\.\.|[(){}\[\]:;,.<>+*!=-])"
)
_SCALAR_TYPES = {"u8", "u32", "u64", "i64", "bool"}
_BUILTIN_CALLS = _SCALAR_TYPES | {"len", "move"}
_BINDINGS = {"var", "let", "const"}
_BOOLEAN = {"true", "false"}
_RESERVED = _BUILTIN_CALLS | _BINDINGS | _BOOLEAN | {
    "module", "import", "struct", "error", "export", "fn", "throws",
    "try", "for", "in", "if", "else", "return", "fail", "zero",
}
_MAX_BLOCK_DEPTH = 64
_MAX_TYPE_ARGUMENTS = 8


def _point(span: Span, *, end: bool = False) -> Span:
    if end:
        return Span(span.path, span.end, span.end, span.end_line, span.end_column,
                    span.end_line, span.end_column)
    return replace(span, end=span.start, end_line=span.line, end_column=span.column)


def _expression_node(
    kind: str, value: str, children: tuple[tuple[Node, int], ...], span: Span,
) -> tuple[Node, int]:
    depth = 1 + max((depth for _, depth in children), default=0)
    _check_expression_depth(depth, span)
    return Node(kind, value, tuple(child for child, _ in children), span), depth


def _check_expression_depth(depth: int, span: Span) -> None:
    if depth > _MAX_EXPRESSION_DEPTH:
        raise Diagnostic("E_LIMIT", f"expression exceeds depth {_MAX_EXPRESSION_DEPTH}", span)


class _Parser:
    def __init__(self, text: str, path: str):
        self.tokens = _scan(text, path, _TOKENS)
        self.at = next(self.tokens)

    def _syntax(self, expected: str) -> Diagnostic:
        actual = repr(self.at.text) if self.at.text else "end of input"
        return Diagnostic("E_SYNTAX", f"expected {expected}, got {actual}", self.at.span)

    def _take(self, expected: str | None = None) -> _Token:
        token = self.at
        if not token.text or (expected is not None and token.text != expected):
            raise self._syntax(repr(expected) if expected is not None else "a token")
        self.at = next(self.tokens)
        return token

    def _name(self) -> _Token:
        token = self.at
        if token.kind == "eof":
            raise self._syntax("a name")
        if (token.kind != "identifier" or token.text in _RESERVED
                or len(token.text) > _MAX_NAME_LENGTH):
            raise Diagnostic("E_NAME", f"invalid name {token.text!r}", token.span)
        return self._take()

    def _number(self) -> _Token:
        if self.at.kind != "number":
            raise self._syntax("a decimal number")
        return self._take()

    def _type_list(self, parse_item) -> Node:
        start = self._take("<")
        items = [parse_item()]
        while self.at.text == ",":
            if len(items) == _MAX_TYPE_ARGUMENTS:
                raise Diagnostic("E_LIMIT", "at most eight type arguments or parameters", self.at.span)
            self._take(",")
            items.append(parse_item())
        if self.at.text == ">=":
            # In a type list, an adjacent assignment is separate from the closing angle.
            span = self.at.span
            close = replace(span, end=span.start + 1, end_column=span.column + 1)
            self.at = replace(self.at, text="=", span=replace(span, start=close.end,
                                                             column=close.end_column))
        else:
            close = self._take(">").span
        return Node("type_list", "", tuple(items), _cover(start.span, close))

    def _type_param(self) -> Node:
        token = self._name()
        return Node("type_param", token.text, (), token.span)

    def _type(self) -> Node:
        base = self._plain_type()
        if self.at.text != "<" or not base.value[0].isalpha():
            return base
        args = self._type_list(self._plain_type)
        return Node("apply_type", base.value, args.args, _cover(base.span, args.span))

    def _plain_type(self) -> Node:
        if self.at.text != "[":
            token = self._take() if self.at.text in _SCALAR_TYPES else self._name()
            return Node("type", token.text, (), token.span)
        start = self._take("[")
        if self.at.text == "]":
            self._take("]")
            mutable = self.at.text == "mut"
            if mutable:
                self._take("mut")  # Contextual so old identifiers stay valid.
            end = self._take("u32" if self.at.text == "u32" else "u8")
            prefix = "[]mut " if mutable else "[]"
            return Node("type", prefix + end.text, (), _cover(start.span, end.span))
        element = self._take("u32" if self.at.text == "u32" else "u8").text
        if self.at.text == "]":
            end = self._take("]")
            return Node("type", f"[{element}]", (), _cover(start.span, end.span))
        self._take(";")
        size = self._number().text.lstrip("0") or "0"
        end = self._take("]")
        return Node("type", f"[{element};{size}]", (), _cover(start.span, end.span))

    def _named_type(self, kind: str) -> Node:
        name = self._name()
        self._take(":")
        ty = self._type()
        return Node(kind, name.text, (ty,), _cover(name.span, ty.span))

    def _named_types(self, kind: str, terminator: str) -> tuple[Node, ...]:
        items = []
        if self.at.text != terminator:
            while True:
                items.append(self._named_type(kind))
                if self.at.text != ",":
                    break
                self._take(",")
        return tuple(items)

    def _call(self, name: _Token, nesting: int) -> tuple[Node, int]:
        value = name.text
        type_args = None
        if self.at.text == "::" and value not in _BUILTIN_CALLS:
            self._take("::")
            if self.at.text == "<":
                type_args = self._type_list(self._plain_type)
            else:
                value += "::" + self._name().text
                if self.at.text == "::":
                    self._take("::")
                    type_args = self._type_list(self._plain_type)
        self._take("(")
        args = []
        if self.at.text != ")":
            while True:
                args.append(self._expression(nesting=nesting + 1))
                if self.at.text != ",":
                    break
                self._take(",")
        close = self._take(")")
        span = _cover(name.span, close.span)
        if type_args is not None:
            return _expression_node("generic_call", value, ((type_args, 1), *args), span)
        return _expression_node("call", value, tuple(args), span)

    def _primary(self, nesting: int) -> tuple[Node, int]:
        token = self.at
        if token.text == "(":
            self._take()
            node, depth = self._expression(nesting=nesting + 1)
            close = self._take(")")
            return replace(node, span=_cover(token.span, close.span)), depth
        if token.text == "-":
            self._take()
            digits = self._number()
            return Node("number", "-" + digits.text, (), _cover(token.span, digits.span)), 1
        if token.kind == "number":
            self._take()
            return Node("number", token.text, (), token.span), 1
        if token.text in _BOOLEAN:
            self._take()
            return Node("bool", token.text, (), token.span), 1
        if token.text == "zero":
            self._take()
            return Node("zero", "", (), token.span), 1
        if token.text in _BUILTIN_CALLS:
            return self._call(self._take(), nesting)
        if token.kind != "identifier":
            raise self._syntax("an expression")
        name = self._name()
        if self.at.text in {"(", "::"}:
            return self._call(name, nesting)
        return Node("name", name.text, (), name.span), 1

    def _postfix(self, nesting: int) -> tuple[Node, int]:
        base = self._primary(nesting)
        while self.at.text in {"[", "."}:
            start = base[0].span
            if self.at.text == ".":
                self._take(".")
                field = self._name()
                base = _expression_node("get", field.text, (base,), _cover(start, field.span))
                continue
            self._take("[")
            lo = self._expression(nesting=nesting + 1)
            if self.at.text == "..":
                self._take("..")
                hi = self._expression(nesting=nesting + 1)
                close = self._take("]")
                base = _expression_node("slice", "", (base, lo, hi), _cover(start, close.span))
            else:
                close = self._take("]")
                base = _expression_node("index", "", (base, lo), _cover(start, close.span))
        return base

    def _prefix(self, nesting: int) -> tuple[Node, int]:
        token = self.at
        _check_expression_depth(nesting, token.span)
        if token.text == "!":
            self._take()
            child = self._prefix(nesting + 1)
            return _expression_node("unary", "!", (child,), _cover(token.span, child[0].span))
        return self._postfix(nesting)

    def _expression(self, floor: int = 1, nesting: int = 1) -> tuple[Node, int]:
        left = self._prefix(nesting)
        while _PRECEDENCE.get(self.at.text, 0) >= floor:
            op = self._take()
            right = self._expression(_PRECEDENCE[op.text] + 1, nesting + 1)
            left = _expression_node("binary", op.text, (left, right),
                                    _cover(left[0].span, right[0].span))
        return left

    def _binding(self) -> Node:
        mode = self._take()
        name = self._name()
        if self.at.text == ":":
            self._take(":")
            ty = self._type()
        else:
            ty = Node("type", "", (), _point(self.at.span))
        self._take("=")
        if self.at.text == "try":
            token = self._take("try")
            callee = self._take() if self.at.text in _BUILTIN_CALLS else self._name()
            call = self._call(callee, 2)
            init, _ = _expression_node("try", "", (call,), _cover(token.span, call[0].span))
        else:
            init, _ = self._expression()
        end = self._take(";")
        return Node("bind", name.text, (Node("mode", mode.text, (), mode.span), ty, init),
                    _cover(mode.span, end.span))

    def _statement(self, depth: int) -> Node:
        token = self.at
        if token.text == "match":
            # Preserve assignments to pre-existing locals named match.
            self.tokens, peek = tee(self.tokens)
            if next(peek).text not in {"=", "["}:
                self._take("match")
                subject, _ = self._expression()
                self._take("{")
                arms = []
                while self.at.text != "}":
                    label = self._name()
                    bindings = ()
                    if self.at.text == "(":
                        self._take("(")
                        param = self._name()
                        self._take(")")
                        bindings = (Node("name", param.text, (), param.span),)
                    body = self._block(depth + 1)
                    arms.append(Node("arm", label.text, (*bindings, body),
                                     _cover(label.span, body.span)))
                close = self._take("}")
                return Node("match", "", (subject, *arms), _cover(token.span, close.span))
        if token.text in _BINDINGS:
            return self._binding()
        if token.text == "for":
            self._take("for")
            name = self._name()
            self._take("in")
            lo, _ = self._expression()
            self._take("..")
            hi, _ = self._expression()
            body = self._block(depth + 1)
            return Node("for", name.text, (lo, hi, body), _cover(token.span, body.span))
        if token.text == "if":
            self._take("if")
            cond, _ = self._expression()
            yes = self._block(depth + 1)
            if self.at.text == "else":
                self._take("else")
                no = self._block(depth + 1)
            else:
                no = Node("block", "", (), _point(yes.span, end=True))
            return Node("if", "", (cond, yes, no), _cover(token.span, no.span))
        if token.text == "return":
            self._take("return")
            value, _ = self._expression()
            end = self._take(";")
            return Node("return", "", (value,), _cover(token.span, end.span))
        if token.text == "fail":
            self._take("fail")
            name = self._name()
            end = self._take(";")
            return Node("fail", name.text, (), _cover(token.span, end.span))
        target, _ = self._expression()
        if target.kind not in {"name", "index"}:
            raise Diagnostic("E_SYNTAX", "expected an assignment target", target.span)
        self._take("=")
        value, _ = self._expression()
        end = self._take(";")
        return Node("set", "", (target, value), _cover(token.span, end.span))

    def _block(self, depth: int) -> Node:
        if depth > _MAX_BLOCK_DEPTH:
            raise Diagnostic("E_LIMIT", f"block exceeds depth {_MAX_BLOCK_DEPTH}", self.at.span)
        start = self._take("{")
        statements = []
        while self.at.text and self.at.text != "}":
            statements.append(self._statement(depth))
        end = self._take("}")
        return Node("block", "", tuple(statements), _cover(start.span, end.span))

    def _function(self) -> Node:
        start = self.at
        export = self._take("export") if self.at.text == "export" else None
        fn_token = self._take("fn")
        name = self._name()
        type_params = self._type_list(self._type_param) if self.at.text == "<" else None
        open_params = self._take("(")
        params = self._named_types("param", ")")
        close_params = self._take(")")
        params_node = Node("params", "", params, _cover(open_params.span, close_params.span))
        self._take("->")
        result = self._type()
        if self.at.text == "from":
            if result.kind == "apply_type":
                raise Diagnostic("E_ESCAPE", "only []u8 may declare an origin", result.span)
            # Contextual, like requires. Keep ordinary type nodes unchanged.
            self._take("from")
            source = self._name()
            origin = Node("origin", source.text, (), source.span)
            result = Node("borrowed", result.value, (origin,), _cover(result.span, source.span))
        throws = self._take("throws") if self.at.text == "throws" else None
        markers = tuple(marker for marker in (export, throws) if marker is not None)
        flag_span = _cover(markers[0].span, markers[-1].span) if markers else _point(fn_token.span)
        conditions = ()
        if self.at.text == "requires":
            start_condition = self._take("requires")
            self._take("(")
            condition, _ = self._expression()
            end = self._take(")")
            flag_span = _cover(flag_span if markers else start_condition.span, end.span)
            conditions = (condition,)
        flags = Node("flags", " ".join(marker.text for marker in markers), conditions, flag_span)
        body = self._block(1)
        decl = Node("fn", name.text, (flags, params_node, result, body), _cover(start.span, body.span))
        if type_params is not None:
            return Node("template", decl.value, (type_params, decl), decl.span)
        return decl

    def _declaration(self) -> Node:
        token = self.at
        if token.text == "enum":
            self._take("enum")
            name = self._name()
            self._take("{")
            variants = []
            while self.at.text != "}":
                label = self._name()
                payload, span = (), label.span
                if self.at.text == "(":
                    self._take("(")
                    payload = (self._type(),)
                    span = _cover(span, self._take(")").span)
                variants.append(Node("variant", label.text, payload, span))
                if self.at.text != ",":
                    break
                self._take(",")
            close = self._take("}")
            return Node("enum", name.text, tuple(variants), _cover(token.span, close.span))
        if token.text == "struct":
            self._take("struct")
            name = self._name()
            type_params = self._type_list(self._type_param) if self.at.text == "<" else None
            self._take("{")
            fields = self._named_types("field", "}")
            close = self._take("}")
            decl = Node("struct", name.text, fields, _cover(token.span, close.span))
            if type_params is not None:
                return Node("template", decl.value, (type_params, decl), decl.span)
            return decl
        if token.text == "error":
            self._take("error")
            name = self._name()
            self._take("=")
            value = self._number()
            end = self._take(";")
            number = Node("number", value.text, (), value.span)
            return Node("error", name.text, (number,), _cover(token.span, end.span))
        if token.text in {"export", "fn"}:
            return self._function()
        raise self._syntax("a struct, error, or function declaration")

    def parse(self) -> Node:
        start = self._take("module")
        name = self._name()
        kind = "module"
        if self.at.text == "checked":
            self._take("checked")
            kind = "checked_module"
        end = self._take(";").span
        members = []
        while self.at.text == "import":
            marker = self._take("import")
            imported = self._name()
            end = self._take(";").span
            members.append(Node("import", imported.text, (), _cover(marker.span, end)))
        while self.at.text:
            decl = self._declaration()
            members.append(decl)
            end = decl.span
        return Node(kind, name.text, tuple(members), _cover(start.span, end))


def is_module(text: str, path: str = "<input>") -> bool:
    """Identify a module by its first nontrivia token."""
    return next(_scan(text, path, _TOKENS)).text == "module"


def parse_module(text: str, path: str = "<input>") -> Node:
    """Parse one complete module."""
    return _Parser(text, path).parse()
