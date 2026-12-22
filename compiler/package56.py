"""Lock and build a local Wootz module graph with explicit package versions."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile

from . import __version__, emit_c, emit_header, signatures
from .arith22 import contract_text
from .block_check import exported, try_users
from .block_parse import parse_module
from .blocks import BUFFERS
from .model import Diagnostic, Span
from .project35 import resolve

MANIFEST = "wootz.json"
LOCK = "wootz.lock"
PACKAGE_SCHEMA = "wootz.package.v1"
LOCK_SCHEMA = "wootz.lock.v1"
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def reject(code, message, path):
    raise Diagnostic(code, message, Span.origin(str(path)))


def version(value, path):
    if not isinstance(value, str) or not (match := VERSION.fullmatch(value)):
        reject("E_VERSION", f"expected exact major.minor.patch, got {value!r}", path)
    return tuple(map(int, match.groups()))


def relative(value, suffix, at):
    if (not isinstance(value, str) or "\\" in value or "\0" in value or
            any(part in ("", ".", "..") for part in value.split("/")) or
            PurePosixPath(value).suffix != suffix):
        reject("E_PATH", f"expected a relative {suffix} file path, got {value!r}", at)
    return PurePosixPath(value)


def read_at(parent, path):
    """Read a regular file beneath an open directory, following no symlinks."""
    directory = os.dup(parent)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                reject("E_PATH", "expected a regular file", path)
            return source.read()
    finally:
        os.close(directory)


def unique_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def decode_utf8(data, path):
    try:
        return data.decode("utf-8")
    except UnicodeError as error:
        reject("E_INPUT", str(error), path)


def document(data, path, code):
    try:
        value = json.loads(decode_utf8(data, path), object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError) as error:
        reject(code, f"invalid JSON: {error}", path)
    if not isinstance(value, dict):
        reject(code, "expected a JSON object", path)
    return value


def canonical(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode()


def manifest(data, path):
    value = document(data, path, "E_PACKAGE")
    if set(value) != {"schema", "name", "version", "source", "dependencies"}:
        reject("E_PACKAGE", "expected schema, name, version, source, dependencies", path)
    if value["schema"] != PACKAGE_SCHEMA:
        reject("E_PACKAGE", f"expected {PACKAGE_SCHEMA}", path)
    name = value["name"]
    if not isinstance(name, str) or not NAME.fullmatch(name):
        reject("E_PACKAGE", "invalid package name", path)
    version(value["version"], path)
    relative(value["source"], ".wz", path)
    deps = value["dependencies"]
    if not isinstance(deps, dict):
        reject("E_PACKAGE", "dependencies must be an object", path)
    for dependency, exact in deps.items():
        if not NAME.fullmatch(dependency):
            reject("E_PACKAGE", f"invalid dependency name {dependency!r}", path)
        version(exact, path)
    return value


def load_graph(directory):
    sources, packages = {}, {}
    root = PurePosixPath(MANIFEST)
    todo = [(root, None, None)]
    while todo:
        path, expected_name, expected_version = todo.pop()
        if expected_name in packages:
            if packages[expected_name]["version"] != expected_version:
                reject("E_VERSION", f"conflicting versions for {expected_name}", path)
            continue
        try:
            raw_manifest = read_at(directory, path)
        except OSError as error:
            reject("E_INPUT", str(error), path)
        package = manifest(raw_manifest, path)
        name, exact = package["name"], package["version"]
        if expected_name is not None and (name, exact) != (expected_name, expected_version):
            reject("E_VERSION", f"expected {expected_name}@{expected_version}, got {name}@{exact}", path)
        source = path.parent / package["source"]
        try:
            raw_source = read_at(directory, source)
        except OSError as error:
            reject("E_INPUT", str(error), source)
        name_in_source = source.as_posix()
        if name_in_source in sources:
            reject("E_PACKAGE", "source is already assigned to a package", source)
        text = decode_utf8(raw_source, source)
        tree = parse_module(text, name_in_source)
        if tree.value != name:
            reject("E_PACKAGE", f"declared module must be {name}", source)
        dependencies = package["dependencies"]
        imports = {node.value for node in tree.args if node.kind == "import"}
        if imports != dependencies.keys():
            reject("E_IMPORT", f"manifest imports {sorted(dependencies)}, source imports {sorted(imports)}",
                   source)
        sources[name_in_source] = text
        packages[name] = {
            "version": exact, "manifest": path.as_posix(), "source": name_in_source,
            "manifest_sha256": sha256(raw_manifest).hexdigest(),
            "source_sha256": sha256(raw_source).hexdigest(), "dependencies": dependencies,
        }
        if path == root:
            entry = name
        todo.extend((PurePosixPath("vendor", dep, ver, MANIFEST), dep, ver)
                    for dep, ver in sorted(dependencies.items(), reverse=True))
    modules = resolve(entry, sources)
    api = signatures(modules)
    heap_users = try_users(modules, lambda call: call.ty in BUFFERS)
    for module in modules:
        exports = {}
        for node in module.args:
            if node.kind == "fn" and exported(node):
                params, result = api[node.value]
                exports[node.value] = {
                    "params": list(params), "result": result,
                    "heap_entry": f"{module.value}::{node.value}" in heap_users,
                    "requires": contract_text(node, positional=True).strip(),
                }
        packages[module.value]["exports"] = exports
    return modules, {
        "schema": LOCK_SCHEMA, "compiler_version": __version__, "root": entry, "packages": packages,
    }


def incompatible_exports(previous, current):
    return sorted(name for name, contract in previous.items()
                  if name not in current or current[name] != contract)


def check_upgrade(previous, current):
    root = current["root"]
    if (previous.get("schema") != LOCK_SCHEMA or previous.get("root") != root
            or not isinstance(previous.get("packages"), dict)
            or root not in previous["packages"]):
        reject("E_LOCK", "lock schema or root mismatch", LOCK)
    old_project_exports = {}
    for name, old in previous["packages"].items():
        if (not isinstance(old, dict) or not isinstance(old.get("exports"), dict)
                or "version" not in old):
            reject("E_LOCK", f"invalid locked package {name}", LOCK)
        old_project_exports.update(old["exports"])
        old_version = version(old["version"], LOCK)
        if name not in current["packages"]:
            continue
        new = current["packages"][name]
        new_version = version(new["version"], new["manifest"])
        if new_version < old_version:
            reject("E_VERSION", f"{name} cannot downgrade from {old['version']}", new["manifest"])
        breaks = incompatible_exports(old["exports"], new["exports"])
        if new_version[0] == old_version[0] and breaks:
            reject("E_ABI", f"{name} requires a major version bump for exports: {', '.join(breaks)}",
                   new["manifest"])
        if name != root and new_version == old_version and any(
                new[field] != old.get(field) for field in ("manifest_sha256", "source_sha256")):
            reject("E_VERSION", f"changed vendored package {name} requires a new version",
                   new["manifest"])
    new_project_exports = {
        name: contract for package in current["packages"].values()
        for name, contract in package["exports"].items()
    }
    breaks = incompatible_exports(old_project_exports, new_project_exports)
    old_major = version(previous["packages"][root]["version"], LOCK)[0]
    new_major = version(current["packages"][root]["version"], MANIFEST)[0]
    if new_major == old_major and breaks:
        reject("E_ABI", f"project {root} requires a major version bump for exports: {', '.join(breaks)}",
               MANIFEST)


def atomic_write(target, data):
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "output"
        staged.write_bytes(data)
        staged.replace(target)


def build_executable(modules, host, target):
    """Compile the locked input snapshots with stable, relative filenames."""
    with tempfile.TemporaryDirectory(dir=target.parent.resolve()) as tmp:
        work = Path(tmp)
        (work / "module.c").write_bytes(emit_c(modules).encode("utf-8"))
        (work / "wootz.h").write_bytes(emit_header(modules).encode("utf-8"))
        (work / "host.c").write_bytes(host)
        args = ["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror=date-time",
                f"-ffile-prefix-map={work}=.", "-frandom-seed=wootz-package-v1",
                "-include", "wootz.h", "host.c", "module.c", "-o", "output"]
        env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "SOURCE_DATE_EPOCH": "0"}
        try:
            result = subprocess.run(args, cwd=work, env=env, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            reject("E_CC", str(error), target)
        if result.returncode:
            reject("E_CC", result.stderr.decode(errors="replace").strip(), target)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        (work / "output").replace(target)


def run(args):
    directory = os.open(args.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        modules, current = load_graph(directory)
        host = None
        if args.host is not None:
            host_path = relative(args.host, ".c", "<cli>")
            try:
                host = read_at(directory, host_path)
            except OSError as error:
                reject("E_INPUT", str(error), host_path)
            current["host"] = {"path": host_path.as_posix(), "sha256": sha256(host).hexdigest()}
        try:
            previous = read_at(directory, PurePosixPath(LOCK))
        except FileNotFoundError:
            previous = None
    finally:
        os.close(directory)
    locked = canonical(current)
    if args.command == "lock":
        if previous is not None:
            check_upgrade(document(previous, LOCK, "E_LOCK"), current)
        atomic_write(args.root / LOCK, locked)
        return
    if previous != locked:
        reject("E_LOCK", "missing or stale lock; review inputs and run lock", LOCK)
    inputs = {LOCK}
    for package in current["packages"].values():
        inputs.update((package["manifest"], package["source"]))
    if host is not None:
        inputs.add(current["host"]["path"])
    if args.output.resolve() in {(args.root / path).resolve() for path in inputs}:
        reject("E_PATH", "output aliases a locked input", args.output)
    if args.emit == "exe":
        build_executable(modules, host, args.output)
    else:
        render = emit_c if args.emit == "c" else emit_header
        atomic_write(args.output, render(modules).encode("utf-8"))


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=Path("."))
    commands = cli.add_subparsers(dest="command", required=True)
    lock = commands.add_parser("lock", help="check inputs and write wootz.lock")
    build = commands.add_parser("build", help="verify the exact lock and emit an artifact")
    for command in (lock, build):
        command.add_argument("--host", help="relative path to an explicitly trusted C host")
    build.add_argument("--emit", choices=("c", "header", "exe"), default="c")
    build.add_argument("-o", "--output", required=True, type=Path)
    args = cli.parse_args(argv)
    if args.command == "build" and args.emit == "exe" and args.host is None:
        cli.error("--emit exe requires --host")
    try:
        run(args)
    except (Diagnostic, OSError, RuntimeError) as error:
        if not isinstance(error, Diagnostic):
            error = Diagnostic("E_PATH", str(error), Span.origin(str(args.root)))
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
