"""Opt-in GNU C11 builds with a local, content-addressed function object cache."""

import argparse
from contextlib import suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from . import block_c, compile_files, emit_header
from .arith22 import contract_text
from .block_check import exported
from .blocks import Node, origin_text
from .model import Diagnostic, Span


_HIDDEN = '__attribute__((visibility("hidden"))) '
_INCLUDES = "#include <stdint.h>\n#include <stddef.h>\n#include <stdlib.h>\n"
_FORMAT = b"wootz-incremental50/v1\0"
_MAX_OBJECT = 64 * 1024 * 1024


def _digest(*parts: bytes) -> bytes:
    digest = sha256()
    for part in parts:
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.digest()


def function_sources(modules: tuple[Node, ...]) -> dict[str, str]:
    """Partition verified block C emission at real function boundaries."""
    return _units(modules, by_module=False)[0]


def _units(modules, *, by_module):
    """Emit the same reachable bodies with declarations and helpers once per object."""
    block_c.verify(modules)
    return _render_units(modules, by_module=by_module)


def _render_units(modules, *, by_module):
    """Emit only from a verified snapshot owned by the calling compiler pass."""
    unit = block_c._Unit(modules)
    functions = {f"{name}::{fn.value}": (name, fn) for name, fn in unit.functions}
    unit.symbols = {name: "wi_" + sha256(name.encode()).hexdigest()[:28] for name in functions}
    if len(set(unit.symbols.values())) != len(functions):
        raise Diagnostic("E_SYMBOL", "internal C symbol collision", modules[0].span)

    def prototype(name):
        module, fn = functions[name]
        signature = origin_text(fn, positional=True) + contract_text(fn, positional=True)
        return (_HIDDEN + block_c._prototype(module, fn, unit.symbols[name],
                                            heap=name in unit.heap_users)
                + ";" + (f" /*{signature} */" if signature else "") + "\n")

    declarations = {name: prototype(name) for name in functions}
    preamble = block_c._types(modules) + "#include <stdlib.h>\n"
    reachable = set()
    groups = {}
    count = 0
    for name in reversed(functions):
        module, fn = functions[name]
        if not exported(fn) and name not in reachable:
            continue
        unit.needed.clear()
        unit.helpers.clear()
        body = block_c._Function(unit, module, fn).render(internal_linkage=_HIDDEN)
        reachable.update(unit.needed)
        key = module if by_module else name
        dependencies, helpers, bodies = groups.setdefault(key, (set(), set(), []))
        dependencies.update(unit.needed)
        helpers.update(unit.helpers)
        bodies.append(body)
        count += 1
    sources = {}
    for key, (dependencies, helpers, bodies) in sorted(groups.items()):
        sources[key] = preamble + "".join(declarations[dep] for dep in sorted(dependencies))
        sources[key] += "\n".join([*(block_c._HELPERS[h] for h in sorted(helpers)),
                                   *reversed(bodies), ""])
    return sources, count


def _command(args, span, env, *, data=None, warnings=False, cwd=None):
    try:
        proc = subprocess.run(args, input=data, capture_output=True, timeout=60, env=env, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Diagnostic("E_CC", str(error), span) from error
    if proc.returncode:
        raise Diagnostic("E_CC", proc.stderr.decode(errors="replace").strip(), span)
    if warnings and proc.stderr:
        sys.stderr.write(proc.stderr.decode(errors="replace"))
    return proc.stdout


def _tool(args, name, span, env):
    command = _command([*args, f"-print-prog-name={name}"], span, env).decode().strip()
    if not (path := shutil.which(command, path=env["PATH"])):
        raise Diagnostic("E_CC", f"could not resolve GNU C tool {command!r}", span)
    return Path(path).resolve()


def _compiler(cc, optimization, march, target, span):
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "SOURCE_DATE_EPOCH": "0"}
    if not (driver := shutil.which(cc, path=env["PATH"])):
        raise Diagnostic("E_CC", f"C compiler {cc!r} was not found", span)
    # Preserve the selected driver's name and path for GCC's companion search.
    driver = str(Path(driver).absolute())
    triple = _command([driver, "-dumpmachine"], span, env).decode().strip()
    if "-linux" not in triple or (target is not None and triple != target):
        raise Diagnostic("E_CC", f"expected GNU C Linux target {target or '(any)'}, got {triple}", span)
    args = [driver, "-std=c11", f"-O{optimization}", "-Wall", "-Wextra", "-fPIC"]
    if march:
        args.append(f"-march={march}")
    return args, env, triple


def _toolchain(args, span, env, triple):
    inputs = [triple.encode(), os.fsencode(env["PATH"]), *(os.fsencode(arg) for arg in args)]
    inputs.append(_command([*args, "-dumpspecs"], span, env))
    inputs.append(_command([*args, "-Q", "--help=target"], span, env))
    # With the fixed include set, this snapshots the header expansion and its
    # macros, including the compiler's preprocessing options for this target.
    inputs.append(_command([*args, "-E", "-dD", "-P", "-x", "c", "-"], span, env,
                           data=_INCLUDES.encode()))
    binaries = [Path(args[0]).resolve(), *(_tool(args, tool, span, env) for tool in ("cc1", "as"))]
    for binary in binaries:
        with binary.open("rb") as stream:
            # Keep the query host importable on Python 3.10 (before file_digest).
            digest = sha256()
            while chunk := stream.read(256 * 1024):
                digest.update(chunk)
            inputs.extend((os.fsencode(binary), digest.digest()))
    return _digest(_FORMAT, *inputs)


def _cached(path, key):
    # A single atomic record binds the data to its expected lookup key.
    # Refuse non-regular entries without blocking on a FIFO or following a link.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or not 36 <= meta.st_size <= _MAX_OBJECT + 32:
            return None, True
        with os.fdopen(fd, "rb", closefd=False) as stream:
            seal, data = stream.read(32), stream.read(_MAX_OBJECT + 1)
    except OSError:
        return None, True
    finally:
        os.close(fd)
    if not data.startswith(b"\x7fELF") or len(data) > _MAX_OBJECT or seal != _digest(key, data):
        return None, True
    return data, False


def _remember(path, key, data):
    if len(data) > _MAX_OBJECT:
        return False
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            staged = Path(stream.name)
            stream.write(_digest(key, data))
            stream.write(data)
        staged.replace(path)
        return True
    except OSError:
        return False
    finally:
        if staged is not None:
            with suppress(OSError):
                staged.unlink(missing_ok=True)


@dataclass
class BuildStats:
    target: str
    functions: int
    hits: int = 0
    compiled: int = 0
    corrupt: int = 0
    cache_write_failures: int = 0
    frontend_ns: int = 0
    setup_ns: int = 0
    objects_ns: int = 0
    link_ns: int = 0
    total_ns: int = 0


def build(paths, output: Path, *, host: Path | None = None, cache: Path | None = None,
          cc="cc", optimization="2", march=None, target=None, by_module=False) -> BuildStats:
    start = perf_counter_ns()
    paths = tuple(map(Path, paths))
    output, span = Path(output), Span.origin("<incremental>")
    host = Path(host) if host is not None else None
    if output.resolve() in {p.resolve() for p in paths + ((host,) if host else ())}:
        raise Diagnostic("E_USAGE", "output aliases an input", span)
    if cache is not None:
        cache = Path(cache).resolve()
        if output.resolve().is_relative_to(cache):
            raise Diagnostic("E_USAGE", "output lies inside the object cache", span)
    if optimization not in ("0", "1", "2", "3", "s") or (
        march is not None and not re.fullmatch(r"[a-zA-Z0-9_+.-]+", march)
    ):
        raise Diagnostic("E_USAGE", "unsupported optimization or architecture option", span)

    module = compile_files(paths)
    if not module or not isinstance(module[0], Node):
        raise Diagnostic("E_USAGE", "incremental mode requires structured Wootz modules", span)
    span = module[0].span
    sources, function_count = _units(module, by_module=by_module)
    header = emit_header(module) if host is not None else None
    return _native(sources, function_count, output, host, header, cache, cc,
                   optimization, march, target, span, start)


def _preprocess_host(args, span, env, parent, source: Path | bytes, header):
    """Match W-56's isolated package inputs and the full driver's loose host lookup."""
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        directory = Path(tmp).resolve()
        options = [*args, "-Werror=date-time", "-E", "-x", "c"]
        if header is not None:
            (directory / "wootz.h").write_text(header, encoding="utf-8")
            options.extend(["-include", "wootz.h"])
        if isinstance(source, Path):
            # Quoted includes start beside the actual trusted host file.
            filename = str(source.resolve())
        else:
            # Package snapshots and generated hosts see no caller-local headers.
            filename = "host.c"
            (directory / filename).write_bytes(source)
        return _command([*options, filename], span, env, cwd=directory)


def _native(sources, function_count, output, host, header, cache, cc,
            optimization, march, target, span, start, *, host_source=None, binding=b""):
    """Build rendered units. A supplied host snapshot is a separate cacheable object."""
    frontend_end = perf_counter_ns()
    args, env, triple = _compiler(cc, optimization, march, target, span)
    stats = BuildStats(triple, function_count, frontend_ns=frontend_end - start)
    if cache is not None:
        try:
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            cache = None
            stats.cache_write_failures += 1
    fingerprint = _toolchain(args, span, env, triple) if cache is not None else None
    units = [("c", source.encode()) for source in sources.values()]
    if host_source is not None:
        # Seal and compile the same bytes, including expanded host headers.
        data = _preprocess_host(args, span, env, output.parent, host_source, header)
        units.append(("cpp-output", data))
        if fingerprint is not None:
            fingerprint = _digest(fingerprint, b"wootz-incremental79/v1", binding)
    setup_end = perf_counter_ns()
    stats.setup_ns = setup_end - frontend_end
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        directory = Path(tmp).resolve()
        objects = []
        for i, (language, data) in enumerate(units):
            key = None
            if fingerprint is not None:
                key = (_digest(fingerprint, language.encode(), data) if host_source is not None
                       else _digest(fingerprint, data))
            entry = cache / (key.hex() + ".object50") if cache is not None else None
            payload, corrupt = _cached(entry, key) if entry is not None else (None, False)
            stats.corrupt += corrupt
            obj = directory / f"unit{i}.o"
            objects.append(str(obj))
            if payload is not None:
                obj.write_bytes(payload)
                stats.hits += 1
                continue
            _command([*args, "-x", language, "-c", "-", "-o", str(obj)], span, env,
                     data=data, warnings=True)
            stats.compiled += 1
            if entry is not None and not _remember(entry, key, obj.read_bytes()):
                stats.cache_write_failures += 1

        link_start = perf_counter_ns()
        stats.objects_ns = link_start - setup_end
        artifact = directory / "output"
        link = [*args]
        if host is None and host_source is None:
            link.append("-shared")
        elif host is not None:
            api = directory / "wootz.h"
            api.write_text(header, encoding="utf-8")
            link.extend(["-include", str(api), str(host.resolve())])
        _command([*link, *objects, "-Wl,-z,defs", "-o", str(artifact)], span, env, warnings=True)
        artifact.replace(output)
        stats.link_ns = perf_counter_ns() - link_start
    stats.total_ns = perf_counter_ns() - start
    return stats


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("paths", nargs="+", type=Path, help="structured Wootz sources in import order")
    cli.add_argument("-o", type=Path, required=True, help="executable or shared library output")
    cli.add_argument("--host", type=Path, help="trusted C entry point for an executable")
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--cache", type=Path, help="trusted local function object cache directory")
    mode.add_argument("--clean", action="store_true", help="compile every function without the cache")
    cli.add_argument("--by-module", action="store_true", help="group reachable functions by module")
    cli.add_argument("--cc", default="cc", help="GNU C driver for a Linux target")
    cli.add_argument("--opt", default="2", choices=("0", "1", "2", "3", "s"))
    cli.add_argument("--march", help="GNU C target architecture option")
    cli.add_argument("--target", help="require this exact GNU C target triple")
    args = cli.parse_args(argv)
    try:
        stats = build(args.paths, args.o, host=args.host, cache=args.cache, cc=args.cc,
                      optimization=args.opt, march=args.march, target=args.target,
                      by_module=args.by_module)
    except (OSError, Diagnostic) as error:
        if isinstance(error, OSError):
            error = Diagnostic("E_OUTPUT", str(error), Span.origin(str(args.o)))
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(asdict(stats), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
