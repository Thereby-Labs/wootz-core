"""Install the offline toolkit from a trusted Wootz checkout."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from compiler import compile_files, emit_c, kit68
from tools.core14c import EXTRA, snapshot
from tools.text81 import build as text
from tools.wdoc import build as docs

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = ("wootz", "wlog", "wfind", "wdiff", "wbench", "wdoc")


def native(dest, name, files):
    modules = compile_files([ROOT / file for file in files])
    mode = "-dynamiclib" if sys.platform == "darwin" else "-shared"
    subprocess.run(["cc", "-std=c11", "-O2", "-fPIC", mode, "-x", "c", "-",
                    "-o", dest / (name + "-native.so")],
                   input=emit_c(modules).encode(), check=True, timeout=90)
    shutil.copyfile(ROOT / "tools" / name / "cli.py", dest / name)
    (dest / name).chmod(0o755)


def install(prefix):
    if sys.version_info < (3, 11) or sys.platform not in ("linux", "darwin"):
        raise ValueError("the complete toolkit requires Linux or macOS and Python 3.11+")
    prefix = Path(prefix).absolute()
    if prefix.exists() or prefix.is_symlink():
        raise FileExistsError(f"choose a new path: {prefix}")
    sources = snapshot(ROOT)
    with tempfile.TemporaryDirectory(dir=prefix.parent, prefix=".wootz-") as tmp:
        staged = Path(tmp) / "kit"
        kit68.install(staged)
        dest = staged / "bin"
        for name in EXTRA:
            target = staged / "lib/compiler" / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(sources["compiler/" + name])
        if (staged / "LICENSE").read_bytes() != sources["tools/core/LICENSE"]:
            raise ValueError("unexpected license")
        text.build(dest)
        docs.build(dest)
        native(dest, "wdiff", ["tools/wdiff/patch.wz"])
        native(dest, "wbench", ["compiler/std/words.wz", "compiler/examples/table82.wz",
                                "tools/wbench/summary.wz"])
        for name in PROGRAMS:
            if not os.access(dest / name, os.X_OK):
                raise ValueError(f"missing executable {name}")
        # Publish only when the complete kit has built. This requires a trusted parent.
        if prefix.exists() or prefix.is_symlink():
            raise FileExistsError(f"path appeared during installation: {prefix}")
        staged.rename(prefix)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, required=True)
    args = parser.parse_args()
    try:
        install(args.prefix)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    print(args.prefix.absolute() / "bin")


if __name__ == "__main__":
    main()
