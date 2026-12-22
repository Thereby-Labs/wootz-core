#!/usr/bin/env python3
"""Check opt-in Wootz examples in local Markdown documents."""

import argparse
import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
SCHEMA = "wootz.wdoc.v1"
KIT_SCHEMA = "wootz.kit.diagnostics.v1"
MAX_DOCUMENT_BYTES = 1024 * 1024
CHECK, FAIL, RUN, PROJECT, INPUT, OUTPUT, INVALID, UNCLOSED = range(1, 9)
MODES = {CHECK: "check", FAIL: "fail", RUN: "run", PROJECT: "project"}


class Slice(ctypes.Structure):
    _fields_ = [("data", ctypes.c_char_p), ("length", ctypes.c_uint64)]


class Fence(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "kind", "line", "indent", "body", "end", "next_at", "next_line",
        "arg", "arg_end", "module_at", "module_end",
    )]


@dataclass(frozen=True)
class Example:
    fence: Fence
    sample: bytes = b""
    expected: bytes = b""


class DocError(ValueError):
    def __init__(self, fence, message):
        super().__init__(message)
        self.fence = fence


def load_scanner():
    library = ctypes.CDLL(str(HERE / "wdoc-native.so"))
    scan = library.wz_wdoc_next
    scan.argtypes = [Slice, ctypes.c_uint64, ctypes.c_uint64]
    scan.restype = Fence
    return scan


def read_document(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as document:
        if not stat.S_ISREG(os.fstat(document.fileno()).st_mode):
            raise ValueError("expected a regular Markdown file")
        data = document.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError(f"Markdown exceeds {MAX_DOCUMENT_BYTES} bytes")
    data.decode("utf-8")
    return data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")


def fences(scan, data):
    view = Slice(data, len(data))
    offset, line = 0, 1
    while offset < len(data):
        fence = scan(view, offset, line)
        if fence.kind == 0:
            return
        if fence.kind == INVALID:
            raise DocError(fence, "invalid wdoc fence header")
        if fence.kind == UNCLOSED:
            raise DocError(fence, "unclosed wdoc fence")
        yield fence
        offset, line = fence.next_at, fence.next_line


def examples(scan, data):
    directives = fences(scan, data)
    for fence in directives:
        if fence.kind in (CHECK, FAIL):
            if not data[fence.body:fence.end].strip():
                raise DocError(fence, "expected Wootz source in this fence")
            yield Example(fence)
            continue
        if fence.kind not in (RUN, PROJECT):
            raise DocError(fence, "input and output fixtures must follow a runnable example")
        body = data[fence.body:fence.end].strip()
        if fence.kind == RUN and not body:
            raise DocError(fence, "expected Wootz source in this fence")
        if fence.kind == PROJECT and body:
            raise DocError(fence, "the wdoc-project fence must be empty")
        sample = next(directives, None)
        if sample is None or sample.kind != INPUT:
            raise DocError(fence, "expected a wdoc-input fence after this example")
        expected = next(directives, None)
        if expected is None or expected.kind != OUTPUT:
            raise DocError(fence, "expected a wdoc-output fence after wdoc-input")
        yield Example(fence, data[sample.body:sample.end], data[expected.body:expected.end])


def record(path, status, code, message, fence=None, diagnostic=None):
    line, column, mode = 1, 1, "document"
    if fence is not None:
        line, column = fence.line, fence.indent + 1
        mode = MODES.get(fence.kind, "document")
    result = {"path": str(path), "line": line, "column": column, "mode": mode,
              "status": status, "code": code, "message": message}
    if diagnostic is not None:
        result["diagnostic"] = diagnostic
    return result


def kit(arguments, directory):
    executable = HERE / "wootz"
    with subprocess.Popen([executable, "--diagnostics", "json", *arguments], cwd=directory,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            _, stderr = process.communicate(timeout=90)
        except subprocess.TimeoutExpired as error:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise ValueError("wootz timed out") from error
    try:
        document = json.loads(stderr)
        diagnostics = document["diagnostics"]
        if (document["schema"] != KIT_SCHEMA or not isinstance(diagnostics, list) or
                (process.returncode, len(diagnostics)) not in ((0, 0), (1, 1))):
            raise ValueError("unexpected kit status or diagnostic count")
        if not diagnostics:
            return None
        issue = diagnostics[0]
        span = issue["span"]
        if (not all(isinstance(value, str) for value in (issue["code"], issue["message"], span["path"]))
                or not all(type(value) is int and value > 0 for value in (span["line"], span["column"]))):
            raise ValueError("unexpected kit diagnostic shape")
        return {"code": issue["code"], "message": issue["message"], "path": span["path"],
                "line": span["line"], "column": span["column"]}
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"invalid diagnostics from installed wootz (status {process.returncode})") from error


def run_example(path, data, example, args):
    fence = example.fence
    runnable = fence.kind in (RUN, PROJECT)
    if runnable and not args.run:
        return record(path, "skip", "WDOC_RUN_DISABLED", "execution requires --run", fence)
    if fence.kind == PROJECT and args.project is None:
        return record(path, "fail", "WDOC_PROJECT", "wdoc-project requires --project", fence)
    try:
        with tempfile.TemporaryDirectory(prefix="wootz-wdoc-") as temporary:
            directory = Path(temporary).resolve()
            source = directory / "example.wz"
            if fence.kind != PROJECT:
                source.write_bytes(data[fence.body:fence.end])
            if not runnable:
                issue = kit(["check", "--source", source], directory)
            else:
                project = directory
                if fence.kind == RUN:
                    manifest = {
                        "schema": "wootz.project.v1",
                        "name": data[fence.arg:fence.arg_end].decode("ascii"),
                        "module": data[fence.module_at:fence.module_end].decode("ascii"),
                        "sources": [source.name],
                    }
                    (directory / "wootz.json").write_text(json.dumps(manifest), encoding="utf-8")
                else:
                    project = args.project.resolve()
                sample = directory / "input.txt"
                expected = directory / "expected.txt"
                sample.write_bytes(example.sample)
                expected.write_bytes(example.expected)
                issue = kit(["test", "--project", project, "--input", sample, "--expect", expected], directory)
    except (OSError, ValueError, RuntimeError) as error:
        return record(path, "fail", "WDOC_KIT", str(error), fence)

    in_source = issue is not None and issue["path"] == str(source)
    if issue is not None and issue["path"].startswith(str(directory) + os.sep):
        issue["path"] = str(path)
        if in_source:
            issue["line"] += fence.line
        else:
            issue["line"], issue["column"] = fence.line, fence.indent + 1
    if fence.kind == FAIL:
        expected_code = data[fence.arg:fence.arg_end].decode("ascii")
        if in_source and issue["code"] == expected_code:
            return record(path, "pass", expected_code, "observed expected diagnostic", fence, issue)
        actual = issue["code"] if issue else "success"
        return record(path, "fail", "WDOC_EXPECTED_DIAGNOSTIC",
                      f"expected {expected_code} in this example, observed {actual}", fence, issue)
    if issue is not None:
        return record(path, "fail", issue["code"], issue["message"], fence, issue)
    return record(path, "pass", "OK", "stdout matched" if runnable else "source checked", fence)


def check_document(path, scan, args):
    try:
        data = read_document(path)
    except (OSError, ValueError) as error:
        return [record(path, "fail", "WDOC_INPUT", str(error))]
    try:
        cases = list(examples(scan, data))
    except DocError as error:
        return [record(path, "fail", "WDOC_FENCE", str(error), error.fence)]
    if not cases:
        return [record(path, "fail", "WDOC_EMPTY", "no wdoc examples found")]
    return [run_example(path, data, case, args) for case in cases]


def terminal_text(value):
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in value)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="wdoc", description=__doc__, allow_abbrev=False)
    parser.add_argument("--run", action="store_true", help="execute trusted examples and project tests")
    parser.add_argument("--project", type=Path, help="local project directory for wdoc-project examples")
    formats = parser.add_mutually_exclusive_group()
    for style in ("human", "json", "agent"):
        formats.add_argument(f"--{style}", dest="style", action="store_const", const=style)
    parser.set_defaults(style="human")
    parser.add_argument("documents", nargs="+", type=Path, metavar="MARKDOWN")
    args = parser.parse_args(argv)
    try:
        scan = load_scanner()
    except (OSError, AttributeError) as error:
        results = [record("<wdoc>", "fail", "WDOC_SCANNER", str(error))]
    else:
        results = [result for path in args.documents for result in check_document(path, scan, args)]
    counts = dict.fromkeys(("pass", "fail", "skip"), 0)
    for result in results:
        counts[result["status"]] += 1
    if args.style == "human":
        for result in results:
            diagnostic = result.get("diagnostic", result)
            location = f"{diagnostic['path']}:{diagnostic['line']}:{diagnostic['column']}"
            line = f"{location}: {result['status']} {result['code']}: {result['message']}"
            print(terminal_text(line))
        print(f"{counts['pass']} passed, {counts['fail']} failed, {counts['skip']} skipped")
    else:
        envelope = {"schema": SCHEMA, "results": results, "summary": counts}
        if args.style == "json":
            print(json.dumps(envelope, indent=2))
        else:
            print(json.dumps(envelope, separators=(",", ":")))
    return int(bool(counts["fail"]))


if __name__ == "__main__":
    raise SystemExit(main())
