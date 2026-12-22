"""Matched Linux kernel probes. Emulated probes never report execution speed."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import tempfile
from time import perf_counter_ns

from compiler import compile_files, emit_c, emit_header

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("compiler/bench/digits87.wz", "tools/portable.py",
           "tools/targets14c/host.c", "tools/targets14c/digits.S",
           "tools/targets14c/digits.rs", "tools/targets14c/digits.cpp")
TARGETS = {
    # cross prefix, rust target, user emulator
    "arm64": ("aarch64-linux-gnu", "aarch64-unknown-linux-gnu", "qemu-aarch64"),
    "arm32": ("arm-linux-gnueabihf", "armv7-unknown-linux-gnueabihf", "qemu-arm"),
    "rv64": ("riscv64-linux-gnu", "riscv64gc-unknown-linux-gnu", "qemu-riscv64"),
    "x64": ("x86_64-linux-gnu", "x86_64-unknown-linux-gnu", "qemu-x86_64"),
}
NATIVE = {"x86_64": "x64", "aarch64": "arm64", "armv7l": "arm32", "riscv64": "rv64"}
LENGTHS = (0, 1, 2, 7, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129,
           255, 256, 257, 4096, 16384, 65536, 65537)
NAMES = ("wootz", "c11", "cpp20", "rust", "assembly")


def cases():
    return {n: sum(48 <= ((73*i + i//8 + n) % 256) <= 57 for i in range(n))
            for n in LENGTHS}


def commands(target, native):
    prefix, triple, _ = TARGETS[target]
    cc = "" if native else prefix + "-"
    options = ["-O3", "-c"]
    rust = [] if native else ["--target", triple]
    return [
        [cc+"gcc", *options, "-std=c11", "kernel.c", "-o", "wz.o"],
        [cc+"gcc", *options, "-std=c11", *(["-DNATIVE_SAMPLES"] if native else []),
         "host.c", "-o", "host.o"],
        [cc+"g++", *options, "-std=c++20", "digits.cpp", "-o", "cpp.o"],
        ["rustc", *rust, "--edition=2021", "--crate-type=lib", "--emit=obj", "-C",
         "panic=abort", "-C", "opt-level=3", "digits.rs", "-o", "rust.o"],
        [cc+"gcc", "-c", "digits.S", "-o", "hand.o"],
        [cc+"gcc", *([] if native else ["-static"]), "host.o", "wz.o", "cpp.o", "rust.o",
         "hand.o", "-o", "digits"]]


def generated():
    module = compile_files([ROOT / SOURCES[0]])
    return {"kernel.c": emit_c(module).encode(), "abi.h": emit_header(module).encode()}


def digest():
    files = {f: (ROOT / f).read_bytes() for f in SOURCES}
    return {k: sha256(v).hexdigest() for k, v in {**files, **generated()}.items()}


def audit(report):
    target, mode = report["target"], report["mode"]
    if target not in TARGETS or mode not in ("native", "qemu"):
        raise ValueError("unrecognized platform")
    native = mode == "native"
    binaries = {cmd[0] for cmd in commands(target, native)}
    if not native:
        binaries.add(TARGETS[target][2])
    if (report["schema"] != "wootz.portable/1" or report["release"] is not False
            or report["sources"] != digest() or report["commands"] != commands(target, native)
            or set(report["versions"]) != binaries or not all(report["versions"].values())
            or (native and NATIVE.get(report["host_arch"]) != target)
            or len(report["rows"]) != len(LENGTHS)
            or report["paths"] != list(NAMES)
            or len(report["build_ns"]) != 6
            or not all(type(v) is int and v > 0 for v in report["build_ns"])):
        raise ValueError("invalid experiment or incompatible source")
    medians = {}
    for (n, expected), row in zip(cases().items(), report["rows"]):
        timed = native and n >= 4096
        if (len(row) != 5 + 50*int(timed) or row[:5] != [expected]*5
                or any(type(x) is not int for x in row) or any(t <= 0 for t in row[5:])):
            raise ValueError(f"mismatch at length {n}")
        if timed:
            times = {key: [] for key in NAMES}
            for i, t in enumerate(row[5:]):
                r, slot = divmod(i, 5)
                path = NAMES[((4-slot if r % 2 else slot) + r//2) % 5]
                times[path].append(t / (1048576//n))
            medians[n] = {k: statistics.median(v) for k, v in times.items()}
    return dict(target=target, mode=mode, checks=5*len(LENGTHS), median_ns=medians, release=False)


def measure(target=None):
    if platform.system() != "Linux":
        raise ValueError("Linux required")
    native = target is None
    target = target or NATIVE.get(platform.machine())
    if target not in TARGETS:
        raise ValueError("unsupported target")
    plan = commands(target, native)
    runner = [] if native else [TARGETS[target][2]]
    versions = {exe: subprocess.check_output([exe, "--version"], text=True, timeout=20).splitlines()[0]
                for exe in sorted({cmd[0] for cmd in plan} | set(runner))}
    build = []
    mask = os.sched_getaffinity(0)
    with tempfile.TemporaryDirectory() as work:
        d = Path(work)
        for f in SOURCES[2:]:
            (d / Path(f).name).write_bytes((ROOT / f).read_bytes())
        for name, data in generated().items():
            (d / name).write_bytes(data)
        for cmd in plan:
            start = perf_counter_ns()
            subprocess.run(cmd, check=True, cwd=d, timeout=90)
            build.append(perf_counter_ns()-start)
        inputs = "".join(f"{n} {value}\n" for n, value in cases().items())
        try:
            os.sched_setaffinity(0, {min(mask)})
            result = subprocess.run([*runner, "./digits"], cwd=d, input=inputs, text=True,
                                    stdout=subprocess.PIPE, timeout=60, check=True)
        finally:
            os.sched_setaffinity(0, mask)
        rows = [list(map(int, line.split())) for line in result.stdout.splitlines()]
        info = Path("/proc/cpuinfo").read_text()
        model = next((v.split(":", 1)[1].strip() for v in info.splitlines()
                      if v.startswith(("model name", "Hardware", "uarch")) and ":" in v), "unknown")
        report = dict(schema="wootz.portable/1", mode="native" if native else "qemu", target=target,
                      host_arch=platform.machine(), host_cpu=model, kernel=platform.release(),
                      cpu=min(mask), page_bytes=os.sysconf("SC_PAGE_SIZE"), versions=versions,
                      commands=plan, sources=digest(), paths=list(NAMES), build_ns=build,
                      binary_bytes=(d / "digits").stat().st_size, rows=rows, release=False)
    audit(report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--qemu", choices=TARGETS)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output", type=Path)
    group.add_argument("--audit", type=Path)
    args = parser.parse_args()
    if args.audit:
        if args.qemu:
            parser.error("audit uses the recorded target")
        data = json.loads(args.audit.read_bytes())
    else:
        data = measure(args.qemu)
        with args.output.open("x") as stream:
            json.dump(data, stream, indent=2)
    print(json.dumps(audit(data)))
