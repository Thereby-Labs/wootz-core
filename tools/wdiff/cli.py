#!/usr/bin/env python3
"""Count unified diff hunks or ask the compiler about two Wootz projects."""
import argparse
import ctypes as c
import json
from pathlib import Path
import sys


class View(c.Structure):
    _fields_ = [("data", c.c_char_p), ("length", c.c_uint64)]


class State(c.Structure):
    _fields_ = [(k, c.c_uint64) for k in ("added", "removed", "hunks", "old", "new")]


def count(stream):
    lib = c.CDLL(str(Path(__file__).resolve().with_name("wdiff-native.so")))
    line, end = lib.wz_patch_line, lib.wz_patch_end
    line.argtypes = [State, View, c.POINTER(State)]
    end.argtypes = [State, c.POINTER(c.c_uint64)]
    line.restype = end.restype = c.c_uint32
    state = State()
    number = 0
    files = 0
    can_mark = False
    limit = 1 << 20
    while raw := stream.readline(limit + 2):
        number += 1
        raw = raw.removesuffix(b"\n")
        if len(raw) > limit:
            raise ValueError(f"line {number} exceeds 1 MiB")
        if raw.startswith((b"GIT binary patch", b"Binary files ", b"diff --cc ", b"diff --combined ")):
            raise ValueError(f"unsupported binary or combined patch at line {number}")
        if raw.startswith(b"diff --git "):
            files += 1
        if raw.startswith(b"\\") and (not can_mark or raw != b"\\ No newline at end of file"):
            raise ValueError(f"invalid marker at line {number}")
        in_hunk = bool(state.old or state.new)
        if not in_hunk and raw.startswith(b" "):
            raise ValueError(f"unexpected context at line {number}")
        can_mark = in_hunk and raw.startswith((b"+", b"-", b" "))
        error = line(state, View(raw, len(raw)), c.byref(state))
        if error:
            raise ValueError(f"invalid hunk at line {number} (status={error})")
    if end(state, c.byref(c.c_uint64())):
        raise ValueError("truncated hunk")
    if number and not state.hunks and not files:
        raise ValueError("expected a Git or unified text diff")
    return dict(git_sections=files, hunks=state.hunks, added=state.added, removed=state.removed)


def impact(before, after, test_map):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
    from compiler.incremental79 import Session
    from compiler.project77 import read_project, _unique_keys
    session = Session()
    tests = {}
    if test_map is not None:
        tests = json.loads(test_map.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(tests, dict) or not all(
                type(keys) is list and all(isinstance(k, str) for k in keys)
                for keys in tests.values()):
            raise ValueError("expected a map of test names to lists of qualified symbols")
    if "project-smoke" in tests:
        raise ValueError("project-smoke is reserved for the hosted project test")
    from hashlib import file_digest
    from compiler.model import Diagnostic

    def fixtures(project):
        hashes = []
        try:
            for path in project.fixtures():
                with path.open("rb") as stream:
                    hashes.append(file_digest(stream, "sha256").digest())
        except (Diagnostic, OSError):
            return None
        return hashes

    projects = []
    reports = []
    for index, directory in enumerate((before, after)):
        try:
            project = read_project(directory)
        except Diagnostic as error:
            return dict(status="error", checked=False, tested=False, reason="diagnostic",
                        tests=sorted([*tests, "project-smoke"]), review_interface=True,
                        diagnostic=error.to_dict(), failed_snapshot=("before", "after")[index])
        projects.append(project)
        entry = project.module + "::" + project.name
        smoke = [entry + suffix for suffix in ("_start", "_feed", "_finish")]
        sources = {p.relative_to(project.directory).as_posix(): p.read_bytes().decode("utf-8")
                   for p in project.sources}
        reports.append(session.check(sources, tests={**tests, "project-smoke": smoke},
                                     project=(project.name, project.module)))
        if not reports[-1]["checked"]:
            break
    report = reports[-1]
    report.pop("schema", None)
    report["before"] = reports[0]["content"]
    left, right = projects[0], projects[-1]
    def manifest(p):
        return p.name, p.module, [f.relative_to(p.directory) for f in p.sources]
    report["manifest_changed"] = len(projects) < 2 or manifest(left) != manifest(right)
    a, b = fixtures(left), fixtures(right)
    report["fixtures"] = ("unavailable" if a is None or b is None or len(projects) < 2
                          else "changed" if a != b else "unchanged")
    if report["fixtures"] != "unchanged":
        report["tests"] = sorted(set(report["tests"]) | {"project-smoke"})
    if report["manifest_changed"]:
        report["tests"] = sorted(set(tests) | {"project-smoke"})
    report["review_interface"] = (report["manifest_changed"] or
                                  report["reason"] not in ("unchanged", "body"))
    report["failed_snapshot"] = (None if report["checked"] else
                                 ("before" if len(reports) == 1 else "after"))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", nargs="?", help="unified diff file, default stdin")
    parser.add_argument("--impact", nargs=2, type=Path, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--test-map", type=Path, help="JSON test-to-symbol map")
    parser.add_argument("--summary", action="store_true", help="summarize the patch (default)")
    fmt = parser.add_mutually_exclusive_group()
    for flag in ("human", "json", "agent"):
        fmt.add_argument("--" + flag, action="store_true")
    args = parser.parse_args()
    if args.impact and (args.patch or args.summary) or args.test_map and not args.impact:
        parser.error("select either a patch or two projects with an optional test map")
    if args.impact:
        result = impact(*args.impact, args.test_map)
    elif not args.patch or args.patch == "-":
        result = count(sys.stdin.buffer)
    else:
        with open(args.patch, "rb") as stream:
            result = count(stream)
    if args.json:
        print(json.dumps({"schema": "wootz.wdiff.v1", **result}, separators=(",", ":")))
    elif args.agent:
        if args.impact:
            result = {k: result[k] for k in (
                "content", "status", "reason", "changed", "affected", "checked_modules",
                "tests", "tested", "fixtures", "review_interface", "diagnostic", "failed_snapshot") if k in result}
        print(json.dumps(result, separators=(",", ":")))
    elif not args.impact:
        print(" ".join(f"{k}={v}" for k, v in result.items()))
    else:
        for key in ("status", "reason", "changed", "affected", "checked_modules", "reused_modules",
                    "review_interface", "fixtures", "tests", "tested", "failed_snapshot", "diagnostic"):
            if result.get(key) is not None:
                print(f"{key}={result[key]}")
    return int(result.get("status") == "error")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(f"wdiff: {error}")
