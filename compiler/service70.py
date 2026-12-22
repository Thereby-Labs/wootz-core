"""One local, revision-bound compiler session per trusted editor workspace."""

from hashlib import sha256
import os
from pathlib import PurePosixPath
from uuid import uuid4

from . import context60, graph, package56
from .tooling import Workspace, _error


class CheckService(Workspace):
    """Reuse one verified graph across focused questions. Proposals stay in memory."""

    def __init__(self, sources):
        super().__init__(sources)
        self._session = uuid4().hex
        self._index = None
        self._checked_serial = None

    @classmethod
    def from_package(cls, root, *, host=None):
        """Import a locked W-56 snapshot. Never run the host or modify the lock."""
        return cls(cls._locked_snapshot(root, host=host)[0])

    @staticmethod
    def _locked_snapshot(root, *, host=None):
        host_bytes = None
        try:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as error:
            raise _error("E_PATH", str(error), str(root)) from error
        try:
            modules, lock = package56.load_graph(directory)
            if host is not None:
                path = package56.relative(host, ".c", "<host>")
                try:
                    data = package56.read_at(directory, path)
                except OSError as error:
                    raise _error("E_INPUT", str(error), str(path)) from error
                host_bytes = data
                lock["host"] = dict(path=str(path), sha256=sha256(data).hexdigest())
            try:
                raw = package56.read_at(directory, PurePosixPath(package56.LOCK))
            except FileNotFoundError as error:
                raise _error("E_LOCK", "missing package lock", package56.LOCK) from error
            except OSError as error:
                raise _error("E_PATH", str(error), package56.LOCK) from error
            if raw != package56.canonical(lock):
                raise _error("E_LOCK", "stale package lock", package56.LOCK)
            sources = {}
            for module in modules:
                package = lock["packages"][module.value]
                path = package["source"]
                try:
                    data = package56.read_at(directory, PurePosixPath(path))
                except OSError as error:
                    raise _error("E_LOCK", "source unavailable during import", path) from error
                if sha256(data).hexdigest() != package["source_sha256"]:
                    raise _error("E_LOCK", "source changed during import", path)
                sources[path] = package56.decode_utf8(data, path)
            return sources, lock, host_bytes
        finally:
            os.close(directory)

    def _revision(self):
        # Keep the content digest after the first colon for W-63 previews.
        return f"{self._session}-{super()._revision()}"

    def _verified(self):
        # Workspace serials also advance on committed body edits and A -> B -> A.
        if self._checked_serial != self._serial:
            self._index = None
            self._index, _ = graph._analyze(self._sources, strict=True)
            self._checked_serial = self._serial
        return self._index

    def question(self, target, include=(), *, syntax=False, loop_hint=False):
        """Return W-60 text with the host's session revision. No graph escapes."""
        with self._lock:
            index = self._verified()
            bodies = tuple(dict.fromkeys((target, *include)))
            text = context60._render(self._sources, index, bodies, target, syntax, loop_hint)
            return self._envelope(self._revision(), dict(target=target, text=text))

    def preview_body(self, version, target, body, include=()):
        """The host supplies version, target and includes. Only body is a proposal."""
        with self._lock:
            if type(version) is not str or version != self._revision():
                raise _error("E_STALE", "input revision changed")
            index = self._verified()
            bodies = tuple(dict.fromkeys((target, *include)))
            context60._render(self._sources, index, bodies, target, False, False)
            candidate = graph.apply(self._sources, index["version"], {target: body})
            context60.capture(candidate, target, bodies[1:])
            changes = {path: text for path, text in candidate.items() if text != self._sources[path]}
            return self._envelope(version, dict(sources=changes))
