"""Build the native W-81 tools with their shared POSIX adapter."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

from compiler import compile_files, emit_c

HERE = Path(__file__).resolve().parent
# Darwin's strict POSIX namespace hides O_NOFOLLOW. Never compile out that check.
FILE_API = "-D_DARWIN_C_SOURCE" if sys.platform == "darwin" else "-D_POSIX_C_SOURCE=200809L"


def build(destination: Path) -> None:
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    adapter = (HERE / "adapter.c").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        for name in ("wlog", "wfind"):
            modules = compile_files((HERE / "utf8.wz", HERE.parent / name / "main.wz"))
            program = Path(tmp) / name
            unit = program.with_suffix(".c")
            unit.write_text(emit_c(modules) + "\n" + adapter, encoding="utf-8")
            subprocess.run(["cc", "-std=c11", "-O2", FILE_API,
                            f"-DWLOG={int(name == 'wlog')}", str(unit), "-o", str(program)],
                           check=True)
        for name in ("wlog", "wfind"):
            (Path(tmp) / name).replace(destination / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    build(parser.parse_args().destination)
