"""Versioned in-memory compiler queries and checked edits for Wootz modules."""

from threading import RLock

from . import block_parse, expressions63, frontend, graph
from .focus import _version
from .formatter import format_source
from .model import Diagnostic, Span

SCHEMA = "wootz.compiler.v1"


def _error(code, message, path="<workspace>"):
    return Diagnostic(code, message, Span.origin(path))


def _validate_source(path, text):
    if type(path) is not str or not path or type(text) is not str:
        raise _error("E_INPUT", "expected a nonempty path and source text")
    try:
        path.encode("utf-8")
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _error("E_INPUT", "expected UTF-8 paths and sources") from error


def _report(diag):
    data = dict(diag)
    span = {key: data.pop(key) for key in Span.__dataclass_fields__}
    return dict(data, span=span)


def _tokens(text, span):
    return frontend._scan(text[span["start"]:span["end"]], span["path"], block_parse._TOKENS)


def _bounds(span, first, last=None):
    return [span["start"] + first.span.start, span["start"] + (last or first).span.end]


def _selection(text, info):
    span = info["span"]
    tokens = _tokens(text, span)
    if next(tokens).text == "export":
        next(tokens)
    return _bounds(span, next(tokens))


def _reference(text, ref):
    span = ref["span"]
    tokens = list(_tokens(text, span))[:-1]
    if ref["kind"] == "field":
        return _bounds(span, next(token for token in reversed(tokens) if token.kind == "identifier"))
    if ref["kind"] == "pattern":
        return _bounds(span, tokens[0])
    name = ref["target"].rsplit("::", 1)[-1]
    first_name = next(i for i, token in enumerate(tokens) if token.kind == "identifier")
    if (ref["kind"] == "call" and first_name + 2 < len(tokens)
            and tokens[first_name + 1].text == "::" and tokens[first_name + 2].text == name):
        return _bounds(span, tokens[first_name], tokens[first_name + 2])
    for i, token in enumerate(tokens):
        if token.text == name:
            if i + 2 < len(tokens) and tokens[i + 1].text == "::" and "variant" in ref:
                return _bounds(span, token, tokens[i + 2])
            first = tokens[i - 2] if i >= 2 and tokens[i - 1].text == "::" else token
            return _bounds(span, first, token)
    # A generated generic instance has a synthetic target name. Only
    # its original identifier denotes the template, never the arguments.
    return _bounds(span, tokens[first_name])


class Workspace:
    """Keep the explicit module order and serialize document changes and patches."""

    def __init__(self, sources=None):
        self._sources = dict(sources or {})
        for path, text in self._sources.items():
            _validate_source(path, text)
        self._serial = 0
        self._lock = RLock()

    def _revision(self):
        return f"{self._serial}:{_version(self._sources)}"

    def snapshot(self):
        """Return the version and a detached copy of the input mapping."""
        with self._lock:
            return self._revision(), dict(self._sources)

    def set_source(self, path: str, text: str | None):
        """Replace an editor buffer, or remove it when text is None."""
        _validate_source(path, "" if text is None else text)
        with self._lock:
            if text is None:
                self._sources.pop(path, None)
            else:
                self._sources[path] = text
            self._serial += 1

    @staticmethod
    def _envelope(version, result, status="verified", diagnostics=()):
        return dict(schema=SCHEMA, version=version, status=status,
                    diagnostics=list(diagnostics), result=result)

    def query(self, operation: str, **params) -> dict:
        """Return a JSON-ready result bound to one revision of the sources."""
        version, sources = self.snapshot()
        keys = {
            "diagnostics": (set(), set()), "find": (set(), {"query"}),
            "context": (set(), {"target"}), "impact": ({"target"}, {"tests"}),
            "symbols": ({"path"}, set()), "locate": ({"path", "offset"}, set()),
            "format": ({"path"}, set()), "expressions": ({"target"}, {"text"}),
        }
        if type(operation) is not str or operation not in keys:
            raise _error("E_REQUEST", "unknown compiler query")
        required, optional = keys[operation]
        if not required <= params.keys() <= required | optional:
            raise _error("E_REQUEST", f"invalid arguments for {operation}")
        for key in ("query", "path", "target", "text"):
            if key in params and type(params[key]) is not str:
                raise _error("E_REQUEST", f"expected string argument {key}")
        path = params.get("path")
        if path is not None and path not in sources:
            raise _error("E_INPUT", "unknown source path", path)
        if operation == "locate" and (type(params["offset"]) is not int
                                       or not 0 <= params["offset"] <= len(sources[path])):
            raise _error("E_REQUEST", "offset is outside the source", path)
        if "tests" in params:
            tests = params["tests"]
            if type(tests) is not dict or any(type(entries) is not list
                    or any(type(entry) is not str for entry in entries) for entries in tests.values()):
                raise _error("E_REQUEST", "expected test names mapped to lists of entry points")
        if not sources:
            return self._envelope(version, None)
        try:
            if operation == "expressions":
                result = expressions63.expressions(sources, version, **params)
                return self._envelope(version, result)
            if operation == "format":
                result = {"path": path, "text": format_source(sources[path], path)}
                return self._envelope(version, result, "syntactic")
            if operation in ("find", "context", "impact"):
                view = {"find": graph.find, "context": graph.context, "impact": graph.impact}[operation](
                    sources, **params)
                result = {key: val for key, val in view.items()
                          if key not in {"schema", "version", "status", "diagnostics"}}
            else:
                view = graph.build(sources)
                result = self._inspect(sources, view, operation, path, params.get("offset"))
        except Diagnostic as error:
            if error.code == "E_GRAPH":
                raise
            return self._envelope(version, None, "invalid", [error.to_dict()])
        return self._envelope(version, result, view["status"], map(_report, view["diagnostics"]))

    @staticmethod
    def _inspect(sources, view, operation, path, offset):
        if operation == "diagnostics":
            return None
        text = sources[path]
        declarations = []
        references = []
        for symbol, info in view["symbols"].items():
            if info["span"]["path"] != path:
                continue
            selection = _selection(text, info)
            declarations.append(dict(symbol=symbol, kind=info["kind"], span=info["span"],
                                     selection=selection, signature=info["signature"]))
            if operation == "locate" and view["status"] == "verified":
                for ref in info["references"]:
                    if not ref["span"]["start"] <= offset < ref["span"]["end"]:
                        continue
                    start, end = _reference(text, ref)
                    if start <= offset < end:
                        references.append((end - start, ref["target"]))
        if operation == "symbols":
            return declarations
        if view["status"] != "verified":
            return None
        for declaration in declarations:
            start, end = declaration["selection"]
            if start <= offset < end:
                return declaration
        if not references:
            return None
        _, target = min(references)
        info = view["symbols"][target]
        return dict(symbol=target, kind=info["kind"], span=info["span"],
                    selection=_selection(sources[info["span"]["path"]], info),
                    signature=info["signature"])

    def _patch(self, version, edits, *, commit):
        with self._lock:
            if version != self._revision():
                raise _error("E_STALE", "input revision changed")
            if not self._sources:
                raise _error("E_PATCH", "no modules to edit")
            revised = graph.apply(self._sources, _version(self._sources), edits)
            changes = {path: text for path, text in revised.items() if text != self._sources[path]}
            invalidated = graph.invalidated(self._sources, revised)
            if commit and changes:
                self._sources = revised
                self._serial += 1
            return self._envelope(self._revision(), dict(sources=changes, invalidated=invalidated))

    def preview_expression(self, version: str, target: str, site: str, expression: str) -> dict:
        """Check a single proposal for a host-selected site without changing any buffer."""
        with self._lock:
            if type(version) is not str or version != self._revision():
                raise _error("E_STALE", "input revision changed")
            _validate_source("<expression>", expression)
            result = expressions63.preview(self._sources, version, target, site, expression)
            return self._envelope(version, result)

    def preview(self, version: str, edits: dict[str, str]) -> dict:
        """Verify replacement bodies as a single transaction without changing input."""
        return self._patch(version, edits, commit=False)

    def apply(self, version: str, edits: dict[str, str]) -> dict:
        """Commit all verified replacement bodies in memory, or leave all intact."""
        return self._patch(version, edits, commit=True)
