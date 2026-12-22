"""Canonical layout for Wootz sources without modifying token or comment text."""

import argparse
from pathlib import Path
import sys

from . import block_parse, frontend
from .model import Diagnostic


_BINARY = set(frontend._PRECEDENCE) | {"=", "->"}
_EXPRESSION_START = _BINARY | {"(", "[", ",", ":", "..", "!", "return", "if", "in", "match", "=>"}


def _significant(text, path, grammar):
    return [token for token in frontend._scan(text, path, grammar, trivia=True)
            if token.kind != "eof" and (token.kind != "trivia" or token.text.startswith("//"))]


def _space(left, right, unary):
    if left in {"(", "[", "::", ".", ".."} or right in {")", "]", ",", ";", ":", "::", ".", ".."}:
        return False
    if right == "(" and left not in _EXPRESSION_START:
        return False
    if right == "[" and left not in _EXPRESSION_START | {";"}:
        return False
    if left == "]" and right in {"u8", "u32", "mut"}:
        return False
    return not unary


def _type_angles(module):
    # Angle brackets also denote comparisons. Use parsed spans to tell the
    # two cases apart. In "Pair<u8>=..." the lexer keeps the >= token.
    markers = set()
    pending = [module]
    while pending:
        node = pending.pop()
        if node.kind in ("type_list", "apply_type"):
            markers.add(node.span.end - 1)
        pending.extend(node.args)
    return markers


def format_source(text: str, path: str = "<input>") -> str:
    """Format a syntactically valid module or legacy source, including comments."""
    if block_parse.is_module(text, path):
        angles = _type_angles(block_parse.parse_module(text, path))
        grammar = block_parse._TOKENS
    else:
        angles = set()
        frontend.parse(text, path)
        grammar = frontend._TOKENS
    tokens = _significant(text, path, grammar)
    tight = set()
    if angles:
        opening = None
        for item in tokens:
            if item.text == "<":
                opening = item.span.start
            if item.span.start in angles and opening is not None:
                tight.update((opening, item.span.start))
    parts = []
    braces = brackets = 0
    previous = None
    last_code = ""
    unary = False
    statement_end = False
    for token in tokens:
        word = token.text
        comment = token.kind == "trivia"
        if word == "}":
            braces -= 1
        if previous is None:
            parts.append("    " * braces)
        elif comment and token.span.line == previous.span.end_line and previous.kind != "trivia":
            parts.append(" ")
        elif (previous.kind == "trivia" or (comment and token.span.line > previous.span.end_line)
              or (last_code == "{" and word != "}") or statement_end
              or (last_code == "}" and word not in {"else", ";", ",", ")", "]", "(", "[", "."})
              or (word == "}" and last_code != "{")):
            parts.extend(("\n\n" if token.span.line > previous.span.end_line + 1 else "\n", "    " * braces))
        elif token.span.start in tight or (last_code == "<" and previous.span.start in tight):
            pass
        elif last_code == ">" and previous.span.start in tight and word == "(":
            pass
        elif word != "}" and _space(last_code, word, unary):
            parts.append(" ")
        parts.append(word)
        previous = token
        if not comment:
            unary = word == "!" or (word == "-" and last_code in _EXPRESSION_START)
            last_code = word
            if word == "{":
                braces += 1
            brackets += (word == "[") - (word == "]")
            statement_end = word == ";" and brackets == 0
    formatted = "".join(parts) + "\n"
    before = [(token.kind, token.text) for token in tokens]
    after = [(token.kind, token.text) for token in _significant(formatted, path, grammar)]
    if after != before:
        raise Diagnostic("E_FORMAT", "formatting changed tokens", tokens[0].span)
    return formatted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", type=Path, help="input file, defaults to stdin")
    args = parser.parse_args(argv)
    path = str(args.path) if args.path is not None else "<stdin>"
    try:
        source = args.path.read_bytes() if args.path is not None else sys.stdin.buffer.read()
        sys.stdout.buffer.write(format_source(source.decode("utf-8"), path).encode("utf-8"))
    except (OSError, UnicodeError, Diagnostic) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
