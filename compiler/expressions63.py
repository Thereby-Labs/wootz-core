"""Experimental, read-only previews for a single typed scalar expression."""

from dataclasses import asdict
from difflib import unified_diff
from hashlib import sha256
from io import StringIO

from . import block_check, block_parse, emit_header, frontend, generics33, graph
from .model import Diagnostic, Span


def _error(message, span=None):
    return Diagnostic("E_PATCH", message, span or Span.origin("<expression>"))


def _body(sources, target):
    parsed = tuple(block_parse.parse_module(text, path) for path, text in sources.items())
    typed = generics33.lower(parsed)
    emit_header(typed)
    # A generated specialization may share a span with several other functions.
    declared = {fn.span for module in parsed for fn in module.args if fn.kind == "fn"}
    bodies = [fn.args[3] for module in typed for fn in module.args
              if fn.kind == "fn" and fn.span in declared and f"{module.value}::{fn.value}" == target]
    if len(bodies) != 1:
        raise _error("expected one editable source function")
    return bodies[0]


def _sites(parent):
    for index, node in enumerate(parent.args):
        # Exclude assignment destinations (including their indices) and pattern bindings.
        if (parent.kind == "set" and index == 0) or (parent.kind == "arm" and node.kind == "name"):
            continue
        if (node.kind in block_check.EXPRESSIONS and node.kind != "try"
                and node.ty in block_check.SCALARS):
            yield node, parent, index
        yield from _sites(node)


def _site(version, target, node):
    # An identity for a particular occurrence. It confers no write permission.
    key = f"{version}/{target}/{node.span.start}/{node.span.end}/{node.ty}"
    return sha256(key.encode()).hexdigest()


def expressions(sources, version, target, text=None):
    """List occurrences or require a unique verbatim match in the selected body."""
    body = _body(sources, target)
    source = sources[body.span.path]
    result = []
    for node, _, _ in _sites(body):
        fragment = source[node.span.start:node.span.end]
        if text is None or fragment == text:
            result.append(dict(site=_site(version, target, node), type=node.ty,
                               span=asdict(node.span), text=fragment))
    if text is not None and len(result) != 1:
        raise _error("expected one matching expression", body.span)
    return result


def _replacement(expression, parent, index):
    text = expression.strip()
    if not text or "//" in text:
        raise _error("expected one expression without comments")
    parser = block_parse._Parser(text, "<expression>")
    node, _ = parser._expression()
    if parser.at.kind != "eof":
        raise _error("unexpected tokens after expression", parser.at.span)
    # Preserve grouping even for non-associative operations and checked overflow.
    if node.kind == "binary":
        # The parser extends a grouped node's span to its parentheses. In
        # (a+b)*c only the left child is grouped and starts at the same offset.
        if node.span.start < node.args[0].span.start:
            return text
        if parent.kind == "unary":
            return f"({text})"
        if parent.kind in ("binary", "checked_binary"):
            child_prec = frontend._PRECEDENCE[node.value]
            parent_prec = frontend._PRECEDENCE[parent.value]
            if child_prec < parent_prec or (index == 1 and child_prec == parent_prec):
                return f"({text})"
    return text


def _diff(path, before, after):
    # Unified diff lines without a terminating newline need an explicit marker.
    label = path.replace("\r", r"\r").replace("\n", r"\n").replace("\t", r"\t")
    lines = unified_diff(StringIO(before).readlines(), StringIO(after).readlines(),
                         fromfile=label, tofile=label)
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                   for line in lines)


def preview(sources, version, target, site, expression):
    """The host binds target and site before presenting the expression proposal."""
    if not sources or any(type(value) is not str for value in (target, site, expression)):
        raise _error("expected modules, function, expression site and replacement text")
    body = _body(sources, target)
    hits = [(node, parent, i) for node, parent, i in _sites(body)
            if _site(version, target, node) == site]
    if len(hits) != 1:
        raise _error("unknown or ambiguous expression site", body.span)
    old, parent, index = hits[0]
    span = old.span
    path = span.path
    text = sources[path]
    replacement = text[span.start:span.end]
    if expression != replacement:
        replacement = _replacement(expression, parent, index)
        # In compact source such as return(x), preserve the keyword boundary.
        if text[span.start-1].isalnum() and replacement[0].isalnum():
            replacement = f"({replacement})"
    new_body = text[body.span.start:span.start] + replacement + text[span.end:body.span.end]
    revised = graph.apply(sources, version.partition(":")[2], {target: new_body})
    # Require the entire replacement to survive parsing as exactly one expression.
    found = [node for node, _, _ in _sites(_body(revised, target))
             if node.span.start == span.start and node.span.end == span.start + len(replacement)]
    if len(found) != 1:
        raise _error("replacement crossed the selected expression", span)
    if found[0].ty != old.ty:
        raise Diagnostic("E_TYPE", f"expected {old.ty}, got {found[0].ty}", span)
    return dict(sources={path: revised[path]}, invalidated=graph.invalidated(sources, revised),
                span=asdict(span), replacement=replacement, diff=_diff(path, text, revised[path]))
