"""Build the reproducible Wootz Core source candidate from reviewed files only."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from compiler import kit68
from tools import portable

ROOT = Path(__file__).resolve().parents[1]
# This list is for the offline tools, in addition to the smaller kit.
EXTRA = (
    "simd14c.py", "tile74.py", "bench/box74.wz", "bench/linear74.wz",
    "examples/checksum14c.wz", "examples/planes14b.wz",
    "context13.py", "context60.py", "expressions63.py", "focus.py", "formatter.py",
    "graph.py", "incremental50.py", "incremental79.py", "package56.py", "plan85.py",
    "project35.py", "query93.py", "service70.py", "tooling.py", "std/ascii.wz", "std/words.wz",
)
TOOLS = (
    "__init__.py", "install.py", "core14c.py", "core/LICENSE", "core/README.md",
    "core/smoke.py", "text81/adapter.c", "text81/build.py", "text81/utf8.wz",
    "wlog/main.wz", "wfind/main.wz", "wdiff/patch.wz", "wdiff/cli.py",
    "wbench/summary.wz", "wbench/cli.py", "wdoc/build.py", "wdoc/fences.wz", "wdoc/host.py",
)
PINS = "tools/core/pins.json"


def paths():
    c = (*kit68.KIT_FILES, *EXTRA, "examples/table82.wz",
         *(p for files in kit68.APPLICATIONS.values() for p in files))
    return sorted({*("compiler/"+f for f in c), *("tools/"+f for f in TOOLS), *portable.SOURCES,
                   "CONTRIBUTING.md", "VERSION", "tools/core/repack.py"})


def read(root, name):
    path = root / name
    if (path.resolve().relative_to(root).as_posix() != name or not path.is_file()
            or path.stat().st_nlink != 1):
        raise ValueError(f"untrusted core file: {name}")
    return path.read_bytes()


def snapshot(root=ROOT):
    files = {f: read(root, f) for f in paths()}
    files[PINS] = read(root, PINS)
    actual = {name: sha256(value).hexdigest() for name, value in files.items() if name != PINS}
    if json.loads(files[PINS]) != actual:
        raise ValueError("unreviewed core change: compare and review pins before packaging")
    return files


def archive(root=ROOT):
    from tools.core.repack import archive_from
    files = snapshot(root)
    for name in ("LICENSE", "README.md"):
        files[name] = read(root, name)
        if files[name] != files["tools/core/" + name]:
            raise ValueError(f"mismatched {name}")
    return archive_from(files, read(root, "SHA256SUMS"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = archive()
    if args.output:
        with args.output.open("xb") as handle:
            handle.write(data)
    print(json.dumps(dict(sha256=sha256(data).hexdigest(), files=len(paths())+4,
                          target_license="Apache-2.0 WITH LLVM-exception", published=False)))
