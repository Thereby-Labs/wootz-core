"""Lexer and parser for Wootz functions with local bindings and a result."""

from dataclasses import dataclass, replace
import re
from typing import Iterator

from .model import Diagnostic, Span


_TOKENS = re.compile(
    r"(?P<trivia>//[^\r\n]*|\s+)"
    r"|(?P<identifier>[A-Za-z][A-Za-z0-9_]*)"
    r"|(?P<number>[0-9]+)"
    r"|(?P<symbol>->|&&|\|\||==|!=|>=|<=|[(){}:;,<>+*!=-])"
)
_RESERVED = {"export", "fn", "return", "true", "false", "u64", "bool"}
_BOOLEAN = {"true", "false"}
_PRECEDENCE = {
    "||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, ">": 4,
    "<=": 4, ">=": 4, "+": 5, "-": 5, "*": 6,
}
_MAX_NAME_LENGTH = 48
_MAX_EXPRESSION_DEPTH = 128


@dataclass(frozen=True)
class Param:
    name: str
    ty: str
    span: Span
    type_token: Span


@dataclass(frozen=True)
class Expr:
    op: str
    value: str | None
    args: tuple["Expr", ...]
    span: Span
    token: Span


@dataclass(frozen=True)
class Binding:
    kind: str
    name: str
    init: Expr
    span: Span


@dataclass(frozen=True)
class Function:
    name: str
    params: tuple[Param, ...]
    result: str
    body: Expr
    span: Span
    token: Span
    result_token: Span
    bindings: tuple[Binding, ...] = ()


@dataclass(frozen=True)
class _Token:
    text: str
    kind: str
    span: Span


def _scan(text: str, path: str, tokens: re.Pattern[str] = _TOKENS, *,
          trivia: bool = False) -> Iterator[_Token]:
    offset = 0
    line = column = 1
    while offset < len(text):
        match = tokens.match(text, offset)
        if match is None:
            span = Span(path, offset, offset + 1, line, column, line, column + 1)
            raise Diagnostic("E_LEX", f"unrecognized character {text[offset]!r}", span)

        word = match[0]
        end = match.end()
        lines = word.replace("\r\n", "\n").replace("\r", "\n")
        line_breaks = lines.count("\n")
        end_line = line + line_breaks
        if line_breaks:
            end_column = len(lines) - lines.rfind("\n")
        else:
            end_column = column + len(word)
        if trivia or match.lastgroup != "trivia":
            span = Span(path, offset, end, line, column, end_line, end_column)
            yield _Token(word, match.lastgroup, span)
        offset, line, column = end, end_line, end_column

    yield _Token("", "eof", Span(path, offset, offset, line, column, line, column))


def _cover(first: Span, last: Span) -> Span:
    return Span(
        first.path, first.start, last.end, first.line, first.column,
        last.end_line, last.end_column,
    )


class _Parser:
    def __init__(self, text: str, path: str):
        self.tokens = _scan(text, path)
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

    def _type(self) -> _Token:
        if self.at.kind != "identifier":
            raise self._syntax("a type name")
        return self._take()

    def _check_depth(self, depth: int, span: Span) -> None:
        if depth > _MAX_EXPRESSION_DEPTH:
            raise Diagnostic(
                "E_LIMIT", f"expression exceeds depth {_MAX_EXPRESSION_DEPTH}", span,
            )

    def _atom(self, nesting: int) -> tuple[Expr, int]:
        token = self.at
        self._check_depth(nesting, token.span)
        if token.text == "(":
            self._take()
            expr, depth = self._expression(nesting=nesting + 1)
            close = self._take(")")
            return replace(expr, span=_cover(token.span, close.span)), depth
        if token.text == "!":
            self._take()
            child, depth = self._atom(nesting + 1)
            depth += 1
            self._check_depth(depth, token.span)
            return Expr("!", None, (child,), _cover(token.span, child.span), token.span), depth
        if token.text in _BOOLEAN:
            op = "bool"
            self._take()
        elif token.kind == "number":
            op = "number"
            self._take()
        elif token.kind == "identifier":
            op = "name"
            self._name()
            # Contextual keywords preserve existing variables named 'if' and 'else'.
            if token.text == "if" and (self.at.kind in ("identifier", "number")
                                       or self.at.text in ("!", "(")):
                cond, dc = self._expression(nesting=nesting + 1)
                self._take("{")
                yes, dy = self._expression(nesting=nesting + 1)
                self._take("}")
                self._take("else")
                self._take("{")
                no, dn = self._expression(nesting=nesting + 1)
                close = self._take("}")
                depth = 1 + max(dc, dy, dn)
                self._check_depth(depth, token.span)
                return Expr("if", None, (cond, yes, no), _cover(token.span, close.span),
                            token.span), depth
            if self.at.text == "(":
                self._take("(")
                args = []
                depth = 1
                if self.at.text != ")":
                    while True:
                        arg, d = self._expression(nesting=nesting + 1)
                        args.append(arg)
                        depth = max(depth, d + 1)
                        if self.at.text != ",":
                            break
                        self._take(",")
                close = self._take(")")
                self._check_depth(depth, token.span)
                return Expr("call", token.text, tuple(args), _cover(token.span, close.span),
                            token.span), depth
        else:
            raise self._syntax("an expression")
        return Expr(op, token.text, (), token.span, token.span), 1

    def _expression(self, floor: int = 1, nesting: int = 1) -> tuple[Expr, int]:
        left, depth = self._atom(nesting)
        while _PRECEDENCE.get(self.at.text, 0) >= floor:
            op = self._take()
            right, right_depth = self._expression(_PRECEDENCE[op.text] + 1, nesting + 1)
            depth = max(depth, right_depth) + 1
            self._check_depth(depth, op.span)
            left = Expr(op.text, None, (left, right), _cover(left.span, right.span), op.span)
        return left, depth

    def _function(self) -> Function:
        start = self._take("export")
        self._take("fn")
        name = self._name()
        self._take("(")
        params = []
        if self.at.text != ")":
            while True:
                token = self._name()
                self._take(":")
                ty = self._type()
                params.append(Param(token.text, ty.text, token.span, ty.span))
                if self.at.text != ",":
                    break
                self._take(",")
        self._take(")")
        self._take("->")
        result = self._type()
        self._take("{")
        bindings = []
        while self.at.text in ("let", "const"):
            kind = self._take()
            local = self._name()
            self._take("=")
            init, _ = self._expression()
            self._take(";")
            bindings.append(Binding(kind.text, local.text, init, local.span))
        self._take("return")
        body, _ = self._expression()
        self._take(";")
        end = self._take("}")
        return Function(
            name.text, tuple(params), result.text, body, _cover(start.span, end.span),
            name.span, result.span, tuple(bindings),
        )

    def parse(self) -> tuple[Function, ...]:
        if not self.at.text:
            raise Diagnostic("E_EMPTY", "expected at least one export", self.at.span)
        functions = []
        while self.at.text:
            functions.append(self._function())
        return tuple(functions)


def parse(text: str, path: str = "<input>") -> tuple[Function, ...]:
    """Parse exported functions and retain their source spans and raw values."""
    return _Parser(text, path).parse()
