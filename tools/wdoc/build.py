"""Install the Python host and the natively compiled Wootz fence scanner."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from compiler import compile_files, emit_c

SOURCE = Path(__file__).resolve().parent


def build(destination: Path) -> None:
    destination = destination.resolve()
    library = destination / "wdoc-native.so"
    launcher = destination / "wdoc"
    if library.exists() or library.is_symlink() or launcher.exists() or launcher.is_symlink():
        raise FileExistsError("wdoc destination already exists")
    with tempfile.TemporaryDirectory(dir=destination) as directory:
        unit = Path(directory) / "scanner.c"
        native = Path(directory) / library.name
        host = Path(directory) / launcher.name
        unit.write_text(emit_c(compile_files([SOURCE / "fences.wz"])), encoding="utf-8")
        link_mode = "-dynamiclib" if sys.platform == "darwin" else "-shared"
        subprocess.run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-fPIC", link_mode,
                        str(unit), "-o", str(native)], check=True, timeout=60)
        shutil.copyfile(SOURCE / "host.py", host)
        host.chmod(0o755)
        os.link(native, library)
        try:
            os.link(host, launcher)
        except OSError:
            if os.path.samestat(native.stat(), library.lstat()):
                library.unlink()
            raise
