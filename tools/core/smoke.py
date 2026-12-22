"""Exercise a fresh offline install of Wootz Core and its five helpers."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    root = Path(__file__).resolve().parents[2]
    version = (root / "VERSION").read_text().strip()
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory() as work:
        kit = Path(work) / "offline kit"
        subprocess.run([sys.executable, "-B", "-s", "-m", "tools.install", "--prefix", kit],
                       cwd=root, env=env, check=True, timeout=100, stdout=subprocess.PIPE)

        def invoke(name, *args, data=b"", rc=0):
            p = subprocess.run([kit/"bin"/name, *args], input=data, capture_output=True,
                               timeout=30, cwd=work, env=env)
            require(p.returncode == rc, f"{name} returned {p.returncode}: {p.stderr[:500]!r}")
            return p.stdout if rc == 0 else p.stderr

        require(invoke("wootz", "--version").decode().strip() == f"Wootz {version}", "wrong version")
        invoke("wootz", "install", "--prefix", "nested")
        for installed in (kit, Path(work) / "nested"):
            require((installed / "LICENSE").read_bytes() == (root / "LICENSE").read_bytes(),
                    "missing or altered license")
        invoke("wootz", "init", "sample")
        invoke("wootz", "check", "--project", "sample")
        invoke("wootz", "build", "--project", "sample", "-o", "example")
        invoke("wootz", "test", "--project", "sample")
        invoke("wootz", "test", "wstats")
        invoke("wootz", "test", "wframes")
        for data in (b"", b"abc\n", bytes(range(256))*17):
            result = subprocess.run([Path(work) / "example"], input=data, capture_output=True,
                                    cwd=work, env=env, check=True, timeout=10)
            require(result.stdout == f"bytes={len(data)}\n".encode() and not result.stderr,
                    "byte counter produced an incorrect answer")

        def error(*args):
            response = invoke("wootz", "--diagnostics", "json", "check", *args, rc=1)
            return json.loads(response)["diagnostics"][0]

        (Path(work) / "broken.wz").write_text("module bad;\nexport fn broken() -> u64 { return true; }\n")
        require(error("--source", "broken.wz")["code"] == "E_TYPE", "missing type error")
        require(b"main.wz" in invoke("wfind", "--ext", ".wz", "module", "sample"), "missing match")
        require(invoke("wlog", "--agent", "--summary", data=b"W ok\nERROR failed\n") ==
                b'["s",2,0,1,1,0]\n', "incorrect log summary")
        diff = json.loads(invoke("wdiff", "--json", data=b"@@ -1 +1 @@\n-old\n+new\n"))
        require((diff["added"], diff["removed"]) == (1, 1), "incorrect diff")
        bench = json.loads(invoke("wbench", "--samples", "-", "--json", data=b"9\n6\n3\n"))
        require(bench["results"][0]["wall_ns"]["median"] == 6, "incorrect median")
        doc = json.loads(invoke("wdoc", "--run", "--json", root / "README.md"))
        require(doc["summary"] == {"pass": 3, "fail": 0, "skip": 0}, "README tests failed")
        main_wz = Path(work) / "sample/main.wz"
        main_wz.write_text(main_wz.read_text().replace("sample_finish", "bad_finish"))
        failure = error("--project", "sample")
        require(failure["code"] == "E_HOSTED_ENTRY" and failure["span"]["path"].endswith("main.wz")
                and failure["span"]["line"] > 0, "missing entry point location")
        print(f"Wootz Core {version} offline checks passed")


if __name__ == "__main__":
    main()
