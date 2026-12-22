#!/usr/bin/env python3
"""Compare trusted, deterministic commands or summarize integer nanoseconds."""
import argparse
import ctypes as c
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
from time import perf_counter_ns


class Words(c.Structure):
    _fields_ = [("data", c.POINTER(c.c_uint32)), ("length", c.c_uint64)]


class Stats(c.Structure):
    _fields_ = [(k, c.c_uint64) for k in ("total", "middle2", "mad4", "p95", "p99")]


def summary(values):
    if not 1 <= len(values) <= 512 or any(v < 0 or v >= (1 << 61) for v in values):
        raise ValueError("expected 1..512 non-negative integers below 2^61")
    count = len(values)
    array = c.c_uint32 * count
    hi, lo = array(*(n >> 32 for n in values)), array(*(n & 0xffffffff for n in values))
    fn = c.CDLL(str(Path(__file__).resolve().with_name("wbench-native.so"))).wb_bench_stats
    fn.restype = c.c_uint32
    fn.argtypes = [Words, Words, c.POINTER(Stats), c.c_uint64]
    s = Stats()
    error = fn(Words(hi, count), Words(lo, count), c.byref(s), 8 * count)
    if error:
        raise ValueError(f"Wootz statistics failed (status={error})")
    return dict(n=count, total=s.total, median=s.middle2 / 2, mad=s.mad4 / 4,
                median_x2=s.middle2, mad_x4=s.mad4, p95=s.p95, p99=s.p99)


def digest(f):
    h = sha256()
    f.seek(0)
    for block in iter(lambda: f.read(65536), b""):
        h.update(block)
    return h.hexdigest()


def measure(command, source, timeout):
    def expired(*_):
        raise TimeoutError("command exceeded time limit")

    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        if source is not None:
            source.seek(0)
        start = perf_counter_ns()
        process = subprocess.Popen(command, stdin=source or subprocess.DEVNULL,
                                   stdout=output, stderr=errors, start_new_session=True)
        old = signal.signal(signal.SIGALRM, expired)
        try:
            signal.setitimer(signal.ITIMER_REAL, timeout)
            _, status, usage = os.wait4(process.pid, 0)
            process.returncode = os.waitstatus_to_exitcode(status)
            elapsed = perf_counter_ns() - start
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
        if process.returncode:
            raise ValueError(f"{command[0]} exited with {process.returncode}")
        # A writer surviving the primary process makes output and CPU accounting unstable.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise ValueError(f"{command[0]} left background processes")
        peak = int(usage.ru_maxrss)
        if sys.platform == "darwin":
            peak = (peak + 1023) // 1024
        return (digest(output), digest(errors)), dict(
            wall_ns=elapsed, cpu_ns=round((usage.ru_utime + usage.ru_stime) * 1e9),
            peak_kib=peak)


def compare(args):
    commands = [[v] for v in args.programs] + [shlex.split(v) for v in args.command]
    if not 1 <= len(commands) <= 16 or not all(commands):
        raise ValueError("provide 1..16 nonempty commands")
    if not 1 <= args.runs <= 512 or not 0 <= args.warmup <= 100 or not 0 < args.timeout <= 3600:
        raise ValueError("invalid run count, warm-up or timeout")
    rows = [[] for _ in commands]
    order = []
    baseline = None
    source = open(args.input, "rb") if args.input else None
    try:
        # Validate even with --warmup 0. No timer result is accepted on mismatch.
        for i in range(-1 - args.warmup, args.runs):
            offset = (i // 2) % len(commands)
            sequence = list(range(len(commands)))
            sequence = (sequence[offset:] + sequence[:offset])[::(-1 if i % 2 else 1)]
            for index in sequence:
                hashes, sample = measure(commands[index], source, args.timeout)
                if baseline is None:
                    baseline = hashes
                if hashes != baseline:
                    raise ValueError(f"output mismatch in command {index + 1}, round {i}")
                if i >= 0:
                    rows[index].append(sample)
            if i >= 0:
                order.append(sequence)
    finally:
        if source:
            source.close()
    results = []
    for argv, data in zip(commands, rows):
        results.append(dict(command=argv, wall_ns=summary([x["wall_ns"] for x in data]),
                            cpu_ns=summary([x["cpu_ns"] for x in data]),
                            peak_kib=max(x["peak_kib"] for x in data), samples=data))
    return dict(verified=True, stdout_sha256=baseline[0], stderr_sha256=baseline[1],
                warmup=args.warmup, runs=args.runs, order=order, results=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("programs", nargs="*", help="executable paths without arguments")
    parser.add_argument("--command", action="append", default=[], help="quoted argv, no shell")
    parser.add_argument("--samples", metavar="FILE", help="one duration in ns per line, or - for stdin")
    parser.add_argument("--input", type=Path)
    parser.add_argument("--runs", type=int, default=14)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=30)
    fmt = parser.add_mutually_exclusive_group()
    for flag in ("human", "json", "agent"):
        fmt.add_argument("--" + flag, action="store_true")
    args = parser.parse_args()
    if args.samples is not None:
        if args.programs or args.command or args.input:
            parser.error("--samples is exclusive with commands and input")
        source = sys.stdin.buffer if args.samples == "-" else open(args.samples, "rb")
        with source:
            data = source.read(16385)
        if len(data) > 16384 or any(not v.isdigit() or len(v) > 19 for v in data.splitlines()):
            parser.error("invalid sample file")
        values = [int(x) for x in data.splitlines()]
        report = {"results": [{"wall_ns": summary(values)}]}
    else:
        report = compare(args)
    if args.json:
        print(json.dumps({"schema": "wootz.wbench.v1", **report}, separators=(",", ":")))
    else:
        for i, item in enumerate(report["results"], 1):
            t = item["wall_ns"]
            parts = [i, t["n"], t["median"], t["mad"], t["p95"], t["p99"]]
            if "cpu_ns" in item:
                parts += [item["cpu_ns"]["median"], item["peak_kib"]]
            labels = ("id", "n", "median_ns", "mad_ns", "p95_ns", "p99_ns", "cpu_ns", "peak_kib")
            print(json.dumps(parts, separators=(",", ":")) if args.agent else
                  " ".join(f"{key}={value}" for key, value in zip(labels, parts)))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"wbench: {error}")
