"""Install and use the offline Wootz developer kit for hosted applications."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from . import __version__, compile_files
from .hosted67 import build_application, check_application
from .model import Diagnostic, Span
from .project77 import MANIFEST, Project, init_project, read_project, remove_created

COMPILER = Path(__file__).resolve().parent
DIAGNOSTICS_SCHEMA = "wootz.kit.diagnostics.v1"
APPLICATIONS = {
    "wframes": ("std/bytes.wz", "examples/wframes.wz"),
    "wstats": ("examples/stream_bytes.wz", "examples/wstats_stream.wz"),
}
SMOKE_CASES = {
    "wframes": (
        b"\x01\x01\x00\x03abc\x2b\x01\x02\x00\x00\x03",
        b"frames=2\npayload_bytes=3\nevent_frames=1\ncontrol_frames=1\nmax_payload=3\n",
    ),
    "wstats": (b"10\n2\n99", b"count=3\nsum=111\nmin=2\nmax=99\n"),
}
KIT_FILES = (
    "__init__.py", "arena34.py", "arith22.py", "backend.py", "base14.py", "block_c.py",
    "block_check.py", "block_parse.py", "blocks.py", "frontend.py", "generics33.py",
    "hosted67.py", "hosted67_adapter.c", "ir.py", "kit68.py", "loans25.py", "model.py",
    "ownership.py", "project77.py", "stride69.py", "variants31.py",
)
LAUNCHER = """#!/usr/bin/env python3
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from compiler.kit68 import main

raise SystemExit(main())
"""


# W-64c covers a restricted profile. The example is compiled in test_guide64.
GUIDE_EXAMPLE = "module demo; error Empty = 7; export fn example(xs: []u8) -> u64 throws { if len(xs) == 0 { fail Empty; } var s: u64 = 0; for i in 0..len(xs) { let x = u64(xs[i]); if x > 0 { s = s + x; } } return s; }"
GUIDE = (
    "Syntax note: " + GUIDE_EXAMPLE +
    " Half-open for. Allowed + - * && || ! and comparisons. No while, break, continue, "
    "compound assignment, else-if, implicit integer widening or expressions as statements. "
    "Unsigned arithmetic wraps. Use return or fail inside loops."
)


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        raise Diagnostic("E_USAGE", message, Span.origin("<cli>"))


def install(prefix: Path) -> None:
    try:
        with ExitStack() as cleanup:
            package = prefix / "lib" / "compiler"
            source_files = tuple(path for paths in APPLICATIONS.values() for path in paths)
            files = (*KIT_FILES, *source_files)
            subdirectories = {parent for path in files for parent in Path(path).parents
                              if parent != Path(".")}
            directories = sorted(subdirectories, key=lambda path: (len(path.parts), path))
            for directory in (prefix, package.parent, package, *(package / p for p in directories),
                              prefix / "bin"):
                directory.mkdir()
                cleanup.callback(remove_created, directory, directory.lstat())
            for path in files:
                destination = package / path
                with (COMPILER / path).open("rb") as source, destination.open("xb") as output:
                    cleanup.callback(remove_created, destination, os.fstat(output.fileno()))
                    shutil.copyfileobj(source, output)
            # Keep the scoped Core license on every subsequent offline install.
            notice = (COMPILER.parent.parent / "LICENSE" if COMPILER.parent.name == "lib"
                      else COMPILER.parent / "tools/core/LICENSE")
            destination = prefix / "LICENSE"
            with notice.open("rb") as source, destination.open("xb") as output:
                cleanup.callback(remove_created, destination, os.fstat(output.fileno()))
                shutil.copyfileobj(source, output)
            launcher = prefix / "bin" / "wootz"
            with launcher.open("x", encoding="utf-8") as script:
                cleanup.callback(remove_created, launcher, os.fstat(script.fileno()))
                script.write(LAUNCHER)
                script.flush()
                os.fchmod(script.fileno(), 0o755)
            cleanup.pop_all()
    except OSError as error:
        raise Diagnostic("E_INSTALL", str(error), Span.origin(str(prefix))) from error


def sources_for(program: str, custom: Path | None) -> tuple[Path, Path]:
    dependency, example = APPLICATIONS[program]
    return COMPILER / dependency, custom if custom is not None else COMPILER / example


def build(program: str, sources: tuple[Path, ...], output: Path, cc: str, **host_options) -> None:
    try:
        if os.path.lexists(output):
            raise FileExistsError(f"output already exists: {output}")
        with tempfile.TemporaryDirectory(dir=output.parent) as directory:
            artifact = Path(directory).resolve() / "application"
            build_application(program, sources, artifact, cc=cc, **host_options)
            # Refuse concurrent writers at publication as well as existing paths.
            os.link(artifact, output)
    except OSError as error:
        raise Diagnostic("E_OUTPUT", str(error), Span.origin(str(output))) from error


def read_fixture(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise Diagnostic("E_INPUT", str(error), Span.origin(str(path))) from error


def run_test(program: str, sources: tuple[Path, ...], cc: str,
             input_path: Path | None, expected_path: Path | None, *,
             project: Project | None = None, **host_options) -> None:
    if (input_path is None) != (expected_path is None):
        raise Diagnostic("E_USAGE", "--input and --expect must be used together",
                         Span.origin("<cli>"))
    if input_path is None and project is not None:
        input_path, expected_path = project.fixtures()
    if input_path is None:
        sample, expected = SMOKE_CASES[program]
    else:
        sample, expected = read_fixture(input_path), read_fixture(expected_path)
    span = Span.origin(str(project.directory / MANIFEST if project is not None else sources[-1]))
    try:
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "application"
            build_application(program, sources, artifact, cc=cc, **host_options)
            result = subprocess.run([artifact], input=sample, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Diagnostic("E_TEST", str(error), span) from error
    if result.returncode or result.stderr:
        raise Diagnostic("E_TEST", f"{program} exited with {result.returncode} "
                         f"and stderr {result.stderr[:256]!r}", span)
    if result.stdout != expected:
        raise Diagnostic("E_TEST", f"{program} stdout differed from expected output "
                         f"({len(result.stdout)} bytes vs {len(expected)} bytes)", span)


def main(argv=None) -> int:
    common = CommandParser(add_help=False, allow_abbrev=False)
    common.add_argument("--diagnostics", choices=("text", "json"), default="text")
    parser = CommandParser(prog="wootz", description=__doc__, parents=[common], allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"Wootz {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    guide = commands.add_parser("guide", help="print the compact unsigned loop profile",
                                allow_abbrev=False)
    guide.add_argument("--json", action="store_true", help="print a versioned guide envelope")
    installer = commands.add_parser("install", help="install into a new local prefix",
                                    allow_abbrev=False)
    installer.add_argument("--prefix", type=Path, required=True)
    initializer = commands.add_parser("init", help="create a local two-module project",
                                      allow_abbrev=False)
    initializer.add_argument("name", help="project name and entry function prefix")
    initializer.add_argument("--directory", type=Path, help="destination (default: project name)")
    verbs = {"check": "check Wootz sources", "build": "build a native executable",
             "test": "run a byte-for-byte smoke test"}
    for name, help_text in verbs.items():
        command = commands.add_parser(name, help=help_text, allow_abbrev=False)
        command.add_argument("program", nargs="?", choices=APPLICATIONS, help="built-in example")
        command.add_argument("--project", type=Path, help="directory containing wootz.json")
        command.add_argument("--source", type=Path, help="use a replacement application source")
        command.add_argument("--buffer-bytes", type=int, help="hosted input buffer (default: 4096)")
        if name != "check":
            command.add_argument("--cc", default="cc", help="C11 compiler executable")
        if name == "build":
            command.add_argument("-o", "--output", type=Path, required=True)
        if name == "test":
            command.add_argument("--input", type=Path)
            command.add_argument("--expect", type=Path, help="file containing expected stdout")
    diagnostics = []
    diagnostic_format = "text"
    try:
        options, remaining = common.parse_known_args(argv)
        diagnostic_format = options.diagnostics
        args = parser.parse_args(remaining)
        if args.command == "guide":
            if args.json:
                print(json.dumps({"schema": "wootz.guide.v1", "profile": "unsigned-loops",
                                  "compiler": __version__, "text": GUIDE}))
            else:
                print(GUIDE)
        elif args.command == "install":
            install(args.prefix)
        elif args.command == "init":
            init_project(args.name, args.directory if args.directory is not None else Path(args.name))
        elif args.project is not None and (args.program is not None or args.source is not None):
            raise Diagnostic("E_USAGE", "--project cannot be combined with a built-in or --source",
                             Span.origin("<cli>"))
        elif args.command == "check" and args.program is None and args.source is not None:
            if args.buffer_bytes is not None:
                raise Diagnostic("E_USAGE", "--buffer-bytes requires a hosted application",
                                 Span.origin("<cli>"))
            compile_files([args.source])
        else:
            project = None
            host_options = {}
            if args.buffer_bytes is not None:
                host_options["buffer_bytes"] = args.buffer_bytes
            if args.program is not None:
                program, sources = args.program, sources_for(args.program, args.source)
            else:
                directory = args.project if args.project is not None else Path(".")
                if args.source is not None or (args.project is None and not os.path.lexists(MANIFEST)):
                    raise Diagnostic("E_USAGE", "specify a built-in program or a project directory",
                                     Span.origin("<cli>"))
                project = read_project(directory)
                program, sources = project.name, project.sources
                host_options["entry_module"] = project.module
            if args.command == "check":
                check_application(program, sources, **host_options)
            elif args.command == "build":
                build(program, sources, args.output, args.cc, **host_options)
            else:
                run_test(program, sources, args.cc, args.input, args.expect,
                         project=project, **host_options)
    except Diagnostic as error:
        diagnostics.append(error.to_dict())
        if diagnostic_format == "text":
            print(error, file=sys.stderr)
    if diagnostic_format == "json":
        print(json.dumps({"schema": DIAGNOSTICS_SCHEMA, "diagnostics": diagnostics}), file=sys.stderr)
    return int(bool(diagnostics))


if __name__ == "__main__":
    raise SystemExit(main())
