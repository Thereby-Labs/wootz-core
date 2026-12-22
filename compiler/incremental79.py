"""Revision-bound, module-granular checks and native development builds."""

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import RLock
from time import perf_counter_ns
from uuid import uuid4

from . import block_check, emit_header, generics33, graph, hosted67, incremental50, package56, project77, query93
from .block_parse import parse_module
from .blocks import origin_index
from .model import Diagnostic, Span
from .ownership import _verify_with_origins
from .service70 import CheckService
from .variants31 import ownership_tree


@dataclass(frozen=True)
class _Snapshot:
    sources: dict
    parsed: tuple
    modules: tuple
    index: dict
    header: str
    templates: set


def _full(sources, parsed):
    modules = generics33.lower(parsed)
    header = emit_header(modules)  # includes the independent IR reconstruction
    templates = {d.span for m in parsed for d in m.args if d.kind == "template"}
    index = graph._describe(sources, modules, templates, [])
    return _Snapshot(sources, parsed, modules, index, header, templates)


def _outside_bodies(module, text):
    """Compare exact segments, including flags, origins, contracts and delimiters."""
    cursor = 0
    for decl in module.args:
        if decl.kind == "fn":
            body = decl.args[-1].span
            yield (decl.value, text[cursor:body.start])
            cursor = body.end
    yield text[cursor:]


def _lower_one(prefix, parsed):
    # The unchanged declaration sequence has already passed global uniqueness,
    # export, error-code and layout checks. Only earlier modules are visible.
    checker = block_check._Checker()
    checker.modules.update((m.value, m) for m in prefix)
    block_check.shape(parsed)
    checker.module(parsed)
    typed = checker.modules[parsed.value]
    origins = {f"{m.value}::{fn.value}": origin_index(fn)
               for m in prefix for fn in m.args
               if fn.kind == "fn" and fn.args[2].kind == "borrowed"}
    _verify_with_origins((ownership_tree(typed),), origins)
    return typed


def _erase(node):
    return replace(node, ty="", args=tuple(map(_erase, node.args)))


def _effects(index):
    return {key: (info["direct_effects"], info["effects"], info["errors"])
            for key, info in index["symbols"].items() if info["kind"] == "fn"}


def _candidate(old, sources, parsed, position):
    module = parsed[position]
    path = module.span.path
    if old.templates or any(n.kind in generics33._SURFACE for n in generics33._walk((module,))):
        return None, "instances"
    before = tuple(_outside_bodies(old.parsed[position], old.sources[path]))
    if before != tuple(_outside_bodies(module, sources[path])):
        return None, "declarations"
    prefix = old.modules[:position]
    typed = _lower_one(prefix, module)
    previous = old.modules[position]
    if block_check.has_word_storage(previous) != block_check.has_word_storage(typed):
        # A local u32 buffer alone can introduce the global slice_u32 ABI symbol.
        return None, "storage"
    block_check.shape(typed)
    if typed != _lower_one(prefix, _erase(typed)):
        return None, "annotations"
    modules = (*prefix, typed, *old.modules[position + 1:])
    index = graph._describe(sources, modules, set(), [])
    if any(info["unresolved"] for info in index["symbols"].values()):
        return None, "unresolved"
    if _effects(index) != _effects(old.index):
        return None, "effects"
    return _Snapshot(sources, parsed, modules, index, old.header, set()), "body"


def _changes(old, current, reason):
    new = current.index["symbols"]
    if old is None:
        return sorted(new), sorted(new)
    previous = old.index["symbols"]
    names = previous.keys() | new.keys()
    changed = {key for key in names if key not in previous or key not in new
               or previous[key]["digest"] != new[key]["digest"]}
    if reason == "unchanged":
        return [], []
    if reason != "body":
        return sorted(changed), sorted(names)
    affected = graph._reachable(old.index, changed) | graph._reachable(current.index, changed)
    return sorted(changed), sorted(affected)


def _selected(tests, affected, symbols, full):
    selected = []
    for name, entries in (tests or {}).items():
        if (full or not entries or any(symbols.get(key, {}).get("kind") != "fn" for key in entries)
                or set(entries).intersection(affected)):
            selected.append(name)
    return sorted(selected)


class Session:
    """Hold only the current checked snapshot. No caller-supplied IR is trusted."""

    def __init__(self):
        self._lock = RLock()
        self._session = uuid4().hex
        self._serial = 0
        self._current = None
        self._version = None
        self._binding = b""
        self._host = None
        self._inputs = ()
        self._project = None
        self._queries = query93.Session()

    def clear(self):
        """Host only. Withdraw query permissions without invalidating the build."""
        with self._lock:
            self._queries.clear()

    def scope(self, version, *, allow):
        """Host only. Grant read access to selected functions of one checked snapshot."""
        with self._lock:
            self._queries.clear()
            if type(version) is not str or self._version != version or self._current is None:
                raise ValueError("E_STALE")
            return self._queries.replace(self._current.modules, allow=allow)

    def current(self, expected):
        """Check a query revision, never a build version."""
        with self._lock:
            return self._queries.current(expected)

    def query(self, **request):
        """Read a bounded W-93 answer under the same lock as check and scope."""
        with self._lock:
            return self._queries.query(**request)

    def check(self, sources, *, tests=None, project=None):
        """Check ordered path-to-text sources. Tests map names to qualified entries."""
        with self._lock:
            return self._check(sources, tests, project=project)

    def check_project(self, directory, *, tests=None):
        """Check a trusted W-77 project, revoking before even reading its manifest."""
        with self._lock:
            return self._check(None, tests, directory=directory)

    def check_package(self, root, *, host=None, tests=None):
        """Always resolve and validate the entire W-56 lock before accepting a package."""
        with self._lock:
            return self._check(None, tests, root=root, host=host)

    def _check(self, sources, tests, *, project=None, directory=None, root=None, host=None):
        self._queries.clear()
        old = self._current
        self._current = self._version = None
        self._serial += 1
        revision = f"{self._session}-{self._serial}"
        report = dict(schema="wootz.incremental.v1", version=revision, content=None,
                      checked=False, built=False, tested=False, diagnostic=None,
                      checked_modules=[], reused_modules=[], checked_functions=None)
        parsed = ()
        reason = "initial"
        try:
            binding = b""
            host_bytes = None
            if directory is not None:
                manifest = project77.read_project(Path(directory))
                project = (manifest.name, manifest.module)
                sources = {}
                for path in manifest.sources:
                    try:
                        sources[str(path)] = path.read_bytes().decode("utf-8")
                    except (OSError, UnicodeError) as error:
                        raise Diagnostic("E_INPUT", str(error), Span.origin(str(path))) from error
            if root is not None:
                root = Path(root)
                reason = "package"
                sources, lock, host_bytes = CheckService._locked_snapshot(root, host=host)
                binding = sha256(package56.canonical(lock)).digest()
                inputs = [root / package56.LOCK]
                for item in lock["packages"].values():
                    inputs.extend((root / item["manifest"], root / item["source"]))
                if host is not None:
                    inputs.append(root / host)
                report["lock_sha256"] = binding.hex()
            else:
                sources = dict(sources)
            graph._validate(sources)
            if root is None:
                inputs = list(map(Path, sources))
                if directory is not None:
                    inputs.append(manifest.directory / project77.MANIFEST)
            report["content"] = graph._version(sources)
            report["version"] = revision + ":" + report["content"]
            current = None
            checked = None
            if project is not None:
                project = tuple(project)
            if old and self._project != project:
                reason = "project"
            elif old and not binding and not self._binding and list(sources) == list(old.sources):
                changed = [i for i, p in enumerate(sources) if sources[p] != old.sources[p]]
                if not changed:
                    current, checked, reason = old, [], "unchanged"
                elif len(changed) == 1:
                    i = changed[0]
                    path = old.parsed[i].span.path
                    parsed = (*old.parsed[:i], parse_module(sources[path], path), *old.parsed[i + 1:])
                    try:
                        current, reason = _candidate(old, sources, parsed, i)
                    except Diagnostic:
                        # Reproduce clean diagnostic priority, including global ABI errors.
                        reason = "recheck"
                    if current:
                        checked = [parsed[i].value]
                else:
                    reason = "multiple"
            elif old and root is None:
                reason = "package" if self._binding else "inputs"
            if current is None:
                parsed = tuple(parse_module(text, path) for path, text in sources.items())
                current = _full(sources, parsed)
                checked = list(current.index["modules"])
            if project is not None:
                name, entry = project
                hosted67._validate_options(name, hosted67.MAX_BUFFER_BYTES, entry)
                hosted67._checked_contract(name, current.modules, entry, current.modules[-1].span.path)
        except Diagnostic as error:
            known = set(old.index["symbols"]) if old else set()
            known.update(f"{m.value}::{d.value}" for m in parsed for d in m.args if d.kind != "import")
            report.update(status="error", reason="diagnostic", diagnostic=error.to_dict(),
                          affected=sorted(known), changed=[], tests=sorted(tests or {}))
            return report
        changed, affected = _changes(old, current, reason)
        selected = _selected(tests, affected, current.index["symbols"], reason not in ("body", "unchanged"))
        report.update(status="verified", checked=True, reason=reason,
                      checked_modules=checked, changed=changed, affected=affected, tests=selected,
                      reused_modules=[m.value for m in current.modules if m.value not in checked],
                      checked_functions=sum(d.kind == "fn" for m in current.modules
                                            if m.value in checked for d in m.args))
        self._binding, self._host, self._inputs = binding, host_bytes, tuple(inputs)
        self._project = project
        self._current, self._version = current, report["version"]
        return report

    def build(self, version, output, *, cache=None, host=None, project=None,
              buffer_bytes=hosted67.MAX_BUFFER_BYTES, cc="cc"):
        """Build the exact checked snapshot with a trusted host or (program, entry_module)."""
        with self._lock:
            start = perf_counter_ns()
            span = Span.origin("<incremental79>")
            if type(version) is not str or self._version != version or self._current is None:
                raise Diagnostic("E_STALE", "expected the current checked revision", span)
            if self._project is not None and (host is not None or project != self._project):
                raise Diagnostic("E_USAGE", "expected the checked project entry", span)
            state = self._current
            inputs = list(self._inputs)
            output = Path(output)
            cache = Path(cache).resolve() if cache is not None else None
            header = state.header
            if self._binding:
                if project is not None or host is not None or self._host is None:
                    raise Diagnostic("E_LOCK", "expected the locked host", span)
                source = self._host
            elif project is not None and host is None:
                name, entry = project
                hosted67._validate_options(name, buffer_bytes, entry)
                _, _, app = hosted67._checked_contract(name, state.modules, entry,
                                                        state.modules[-1].span.path)
                inputs.append(hosted67.ADAPTER)
                header = None  # The POSIX feature macro must precede all headers.
                source = ("#define _POSIX_C_SOURCE 200809L\n#include <stdlib.h>\n" + state.header
                          + hosted67._entry(name, app, state.modules, buffer_bytes)).encode()
                source += hosted67.ADAPTER.read_bytes()
            elif host is not None and project is None:
                source = Path(host)
                inputs.append(source)
            else:
                raise Diagnostic("E_USAGE", "select one C host or hosted project", span)
            if output.resolve() in {p.resolve() for p in inputs} or (
                    cache is not None and output.resolve().is_relative_to(cache)):
                raise Diagnostic("E_USAGE", "output aliases an input or object cache", span)
            units, count = incremental50._render_units(state.modules, by_module=True)
            stats = incremental50._native(units, count, output, None, header, cache, cc,
                                          "2", None, None, span, start,
                                          host_source=source, binding=self._binding)
            return dict(version=version, status="built", checked=True, built=True, tested=False,
                        artifact=str(output), stats=asdict(stats))
