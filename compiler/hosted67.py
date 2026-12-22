"""Generate and build the checked stdin/stdout stream applications."""
import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from typing import Iterable

from . import block_c, block_check, compile_files, emit_c
from .blocks import Node
from .model import Diagnostic, Span

MAX_BUFFER_BYTES = 4096
# The block ABI permits 28 characters for an exported function name.
MAX_PROJECT_NAME_LENGTH = 28 - len("_finish")
PROJECT_NAME_REQUIREMENT = (
    f"project name must be a Wootz identifier of at most {MAX_PROJECT_NAME_LENGTH} characters"
)
OPTIMIZATIONS = ("-O0", "-O1", "-O2", "-O3", "-Os")
ADAPTER = Path(__file__).with_name("hosted67_adapter.c")


@dataclass(frozen=True)
class _Application:
    module: str
    fields: tuple[tuple[str, str], ...]
    optional: tuple[str, ...] = ()
    errors: tuple[tuple[str, str, int, str], ...] = ()


APPLICATIONS = {
    "wframes": _Application("wframes", tuple((n, n) for n in (
        "frames", "payload_bytes", "event_frames", "control_frames", "max_payload"
    ))),
    "wstats": _Application(
        "wstats_stream", (("count", "count"), ("sum", "sum"),
                          ("min", "minimum"), ("max", "maximum")),
        ("minimum", "maximum"), (
            ("stream_bytes", "ExpectedDigit", 1, "expected an ASCII decimal digit or LF"),
            ("stream_bytes", "DecimalOverflow", 2, "value exceeds u64"),
            ("wstats_stream", "EmptyRecord", 4, "empty record"),
            ("wstats_stream", "AggregateOverflow", 5, "count or sum exceeds u64"),
        ),
    ),
}


def project_name(name: object) -> bool:
    return (isinstance(name, str) and len(name) <= MAX_PROJECT_NAME_LENGTH
            and bool(block_check.IDENT.fullmatch(name))
            and name not in block_check.RESERVED)


def _validate_options(program, buffer_bytes, entry_module):
    if entry_module is None and program not in APPLICATIONS:
        raise Diagnostic("E_HOSTED_APP", f"unknown hosted application '{program}'", Span.origin("<cli>"))
    if entry_module is not None and not project_name(program):
        raise Diagnostic("E_HOSTED_APP", PROJECT_NAME_REQUIREMENT, Span.origin("<cli>"))
    if type(buffer_bytes) is not int or not 1 <= buffer_bytes <= MAX_BUFFER_BYTES:
        raise Diagnostic("E_HOSTED_BUFFER", f"buffer size must be in 1..{MAX_BUFFER_BYTES}",
                         Span.origin("<cli>"))


def _contract(program: str, sources: Iterable[Path], buffer_bytes: int,
              entry_module: str | None = None):
    _validate_options(program, buffer_bytes, entry_module)
    paths = tuple(map(Path, sources))
    if not paths:
        raise Diagnostic("E_HOSTED_ENTRY", "expected Wootz source modules", Span.origin("<cli>"))
    return _checked_contract(program, compile_files(paths), entry_module, str(paths[-1]))


def _checked_contract(program, modules, entry_module, last_path):
    """Check the application against one already verified module snapshot."""
    name = entry_module if entry_module is not None else APPLICATIONS[program].module
    module = next((m for m in modules if type(m) is Node and m.value == name), None)
    if module is None:
        raise Diagnostic("E_HOSTED_ENTRY", f"expected module '{name}'", Span.origin(last_path))

    structs = {d.value: d for d in module.args if d.kind == "struct"}
    functions = {d.value: d for d in module.args if d.kind == "fn"}
    heap_users = block_check.try_users(modules, block_check.has_heap)

    def entry(suffix, parameters, result, throws):
        name = f"{program}_{suffix}"
        fn = functions.get(name)
        signature = f"export fn {name}({', '.join(parameters)}) -> {result}"
        if throws:
            signature += " throws"
        if (fn is None or not block_check.exported(fn) or block_check.throws(fn) != throws
                or tuple(p.ty for p in fn.args[1].args) != parameters or fn.ty != result
                or fn.args[0].args):
            raise Diagnostic("E_HOSTED_ENTRY", f"expected unconditional '{signature}'",
                             (fn or module).span)
        if f"{module.value}::{name}" in heap_users:
            raise Diagnostic("E_HOSTED_HEAP", f"'{name}' must run without heap allocation", fn.span)

    entry("start", (), "State", False)
    entry("feed", ("State", block_check.VIEW), "State", True)
    entry("finish", ("State",), "Report", True)
    if "State" not in structs or "Report" not in structs:
        raise Diagnostic("E_HOSTED_ENTRY", "State and Report must be value structs", module.span)
    report = structs["Report"]
    if entry_module is not None:
        for field in report.args:
            if field.ty != "u64":
                raise Diagnostic("E_HOSTED_REPORT", f"Report field '{field.value}' must be u64",
                                 field.span)
        fields = tuple((field.value, field.value) for field in report.args)
        return modules, module, _Application(module.value, fields)

    app = APPLICATIONS[program]
    actual = {field.value: field.ty for field in report.args}
    expected = {field: "u64" for _, field in app.fields}
    if app.optional:
        expected["has_values"] = "bool"
    for field, ty in expected.items():
        if actual.get(field) != ty:
            raise Diagnostic("E_HOSTED_REPORT", f"Report requires '{field}: {ty}'", report.span)
    return modules, module, app


def check_application(program: str, sources: Iterable[Path], *, buffer_bytes: int = MAX_BUFFER_BYTES,
                      entry_module: str | None = None) -> None:
    """Verify Wootz sources and the selected generated entry contract."""
    _contract(program, sources, buffer_bytes, entry_module)


def _entry(program: str, app: _Application, modules: tuple[Node, ...], buffer_bytes: int) -> str:
    state = block_c._ctype(app.module, "State")
    report = block_c._ctype(app.module, "Report")
    writes = []
    for label, field in app.fields:
        numeric = f'printf("{label}=%" PRIu64 "\\n", report->f_{field})'
        if field in app.optional:
            numeric = f'(report->f_has_values ? {numeric} : fputs("{label}=none\\n", stdout))'
        writes.append(f"{numeric} >= 0")
    declared = {(module.value, decl.value, int(decl.args[0].value))
                for module in modules for decl in module.args if decl.kind == "error"}
    cases = "\n".join(f'    case {number}: fputs(HOSTED_NAME ": {message}\\n", stderr); return;'
                      for module, name, number, message in app.errors
                      if (module, name, number) in declared)
    stream_errors = """    fprintf(stderr, HOSTED_NAME ": invalid stream (status=%" PRIu32 ")\\n", status);"""
    if cases:
        stream_errors = f"    switch (status) {{\n{cases}\n    }}\n{stream_errors}"
    write_report = " &&\n           ".join(writes)
    return f'''
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#define HOSTED_NAME "{program}"
#define HOSTED_BUFFER_BYTES {buffer_bytes}
#define hosted_start wz_{program}_start
#define hosted_feed wz_{program}_feed
#define hosted_finish wz_{program}_finish
typedef {state} HostedState;
typedef {report} HostedReport;

static bool hosted_write_report(const HostedReport *report)
{{
    return {write_report};
}}

static void hosted_report_stream_error(uint32_t status)
{{
{stream_errors}
}}
'''


def _translation_unit(program, app, modules, buffer_bytes):
    return ("#define _POSIX_C_SOURCE 200809L\n" + emit_c(modules)
            + _entry(program, app, modules, buffer_bytes) + ADAPTER.read_text(encoding="utf-8"))


def build_application(program: str, sources: Iterable[Path], output: Path, *, cc: str = "cc",
                      optimization: str = "-O2", buffer_bytes: int = MAX_BUFFER_BYTES,
                      entry_module: str | None = None) -> None:
    """Compile an executable using only the verified Wootz and generated adapter."""
    paths = tuple(map(Path, sources))
    output = Path(output)
    modules, module, app = _contract(program, paths, buffer_bytes, entry_module)
    if optimization not in OPTIMIZATIONS:
        raise Diagnostic("E_HOSTED_OPTION", f"unsupported optimization '{optimization}'", module.span)
    if any(path.resolve() == output.resolve() for path in (*paths, ADAPTER)):
        raise Diagnostic("E_HOSTED_OUTPUT", "output aliases an input", Span.origin(str(output)))

    source = _translation_unit(program, app, modules, buffer_bytes)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        unit = Path(tmp) / "module.c"
        artifact = Path(tmp) / "program"
        unit.write_text(source, encoding="utf-8")
        try:
            proc = subprocess.run([cc, "-std=c11", optimization, "-Wall", "-Wextra",
                                   str(unit.resolve()), "-o", str(artifact.resolve())],
                                  capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Diagnostic("E_CC", str(error), module.span) from error
        if proc.returncode:
            message = proc.stderr.decode(errors="replace").strip()
            raise Diagnostic("E_CC", message or f"C compiler exited with status {proc.returncode}",
                             module.span)
        try:
            result = artifact.lstat()
        except OSError as error:
            raise Diagnostic("E_CC", "C compiler did not produce an executable", module.span) from error
        if not (stat.S_ISREG(result.st_mode) and result.st_size and os.access(artifact, os.X_OK)):
            raise Diagnostic("E_CC", "C compiler did not produce an executable", module.span)
        artifact.replace(output)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", choices=APPLICATIONS)
    parser.add_argument("sources", nargs="+", type=Path)
    parser.add_argument("-o", type=Path, help="write an executable (omit to check the contract)")
    parser.add_argument("--buffer-bytes", type=int, default=MAX_BUFFER_BYTES)
    args = parser.parse_args(argv)
    try:
        if args.o is None:
            check_application(args.program, args.sources, buffer_bytes=args.buffer_bytes)
        else:
            build_application(args.program, args.sources, args.o, buffer_bytes=args.buffer_bytes)
    except (OSError, Diagnostic) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
