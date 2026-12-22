"""Local project manifests and the developer kit's two-module starter."""

from contextlib import ExitStack
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import stat

from .block_check import IDENT, RESERVED
from .hosted67 import PROJECT_NAME_REQUIREMENT, project_name
from .model import Diagnostic, Span

MANIFEST = "wootz.json"
SCHEMA = "wootz.project.v1"

STARTER_MAIN = """module project_main;
import project_bytes;

struct State {{ bytes: u64 }}
struct Report {{ bytes: u64 }}

export fn {name}_start() -> State {{
    return State(0);
}}

export fn {name}_feed(previous: State, chunk: []u8) -> State throws {{
    return State(previous.bytes + project_bytes::chunk_length(chunk));
}}

export fn {name}_finish(previous: State) -> Report throws {{
    return Report(previous.bytes);
}}
"""

STARTER_HELPER = """module project_bytes;

export fn chunk_length(chunk: []u8) -> u64 {
    return len(chunk);
}
"""


@dataclass(frozen=True)
class Project:
    directory: Path
    name: str
    module: str
    sources: tuple[Path, ...]

    def fixtures(self) -> tuple[Path, Path]:
        return (local_file(self.directory, "input.txt"),
                local_file(self.directory, "expected.txt"))


def local_file(directory: Path, relative: str) -> Path:
    path = directory / relative
    span = Span.origin(str(path))
    try:
        if not path.resolve().is_relative_to(directory.resolve()):
            raise Diagnostic("E_PROJECT", "path leaves the project directory", span)
        if not stat.S_ISREG(path.stat().st_mode):
            raise Diagnostic("E_INPUT", "expected a regular file", span)
    except (OSError, RuntimeError, UnicodeError) as error:
        raise Diagnostic("E_INPUT", str(error), span) from error
    return path


def _unique_keys(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError(f"duplicate manifest key '{key}'")
        values[key] = value
    return values


def read_project(directory: Path) -> Project:
    manifest = local_file(directory, MANIFEST)
    span = Span.origin(str(manifest))
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except OSError as error:
        raise Diagnostic("E_INPUT", str(error), span) from error
    except (ValueError, RecursionError) as error:
        raise Diagnostic("E_PROJECT", str(error), span) from error
    if (not isinstance(document, dict) or set(document) != {"schema", "name", "module", "sources"}
            or document["schema"] != SCHEMA):
        raise Diagnostic("E_PROJECT", f"expected schema '{SCHEMA}' with name, module and sources", span)
    name, module, sources = document["name"], document["module"], document["sources"]
    if not project_name(name):
        raise Diagnostic("E_PROJECT", PROJECT_NAME_REQUIREMENT, span)
    if not isinstance(module, str) or not IDENT.fullmatch(module) or module in RESERVED:
        raise Diagnostic("E_PROJECT", "module must be a Wootz module identifier", span)
    if not isinstance(sources, list) or not sources:
        raise Diagnostic("E_PROJECT", "sources must list at least one local .wz file", span)
    paths = []
    for source in sources:
        if not isinstance(source, str) or "\0" in source:
            raise Diagnostic("E_PROJECT", "source paths must be strings without NUL", span)
        relative = Path(source)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix != ".wz":
            raise Diagnostic("E_PROJECT", "source paths must be relative local .wz paths", span)
        paths.append(local_file(directory, source))
    if len(set(paths)) != len(paths):
        raise Diagnostic("E_PROJECT", "source paths must be unique", span)
    return Project(directory, name, module, tuple(paths))


def remove_created(path: Path, created: os.stat_result) -> None:
    """Best-effort rollback in a trusted prefix. Do not remove a replacement."""
    try:
        if not os.path.samestat(path.lstat(), created):
            return
        if stat.S_ISDIR(created.st_mode):
            path.rmdir()
        else:
            path.unlink()
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def init_project(name: str, directory: Path) -> None:
    span = Span.origin(str(directory))
    if not project_name(name):
        raise Diagnostic("E_PROJECT", PROJECT_NAME_REQUIREMENT, span)
    manifest = {"schema": SCHEMA, "name": name, "module": "project_main",
                "sources": ["bytes.wz", "main.wz"]}
    files = {
        "bytes.wz": STARTER_HELPER,
        "main.wz": STARTER_MAIN.format(name=name),
        "input.txt": "abc\n",
        "expected.txt": "bytes=4\n",
        MANIFEST: json.dumps(manifest, indent=2) + "\n",
    }
    try:
        with ExitStack() as cleanup:
            if not os.path.lexists(directory):
                directory.mkdir()
                cleanup.callback(remove_created, directory, directory.lstat())
            if directory.is_symlink() or not directory.is_dir() or any(directory.iterdir()):
                raise Diagnostic("E_PROJECT", "project directory must be new or empty", span)
            for filename, contents in files.items():
                path = directory / filename
                with path.open("x", encoding="utf-8", newline="\n") as output:
                    cleanup.callback(remove_created, path, os.fstat(output.fileno()))
                    output.write(contents)
            cleanup.pop_all()
    except OSError as error:
        raise Diagnostic("E_PROJECT", str(error), span) from error
