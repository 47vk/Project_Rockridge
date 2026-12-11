"""Rebuild deploy/server/requirements.lock from requirements.txt.

Run it on the laptop after changing requirements.txt:

    python deploy/make-lock.py

It asks pip which exact packages the server needs (Ubuntu 24.04, Python 3.12, 64-bit
Intel/AMD) and writes each one with its version and SHA-256. The server then installs
with --require-hashes, so it refuses any file that is not exactly the one listed here.

Every package is held at the version installed in the Python that runs this script,
which is the one the tests were run with. So run the tests first, then this: the server
gets what was tested, not whatever was newest that day.
Nothing is installed on the laptop: pip only looks the packages up.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "deploy" / "server" / "requirements.lock"

# Packages the server takes at a newer version than the one installed on the laptop,
# each for a stated reason. Find new ones with:
#     python -m pip_audit -r deploy/server/requirements.lock --disable-pip
# Remove an entry once the laptop has that version too (pip install name==version,
# run the tests, rebuild the lock).
NEWER_ON_SERVER = {
    # GHSA-mf5v-w3w3-f6cg: a slow regular expression in trace-header parsing. Needed by FastAPI.
    "opentelemetry-api": "1.45.2",
}

# What the droplet is: CPython 3.12 on 64-bit Linux with a recent glibc.
TARGET = [
    "--python-version", "3.12", "--implementation", "cp", "--abi", "cp312",
    "--platform", "manylinux_2_39_x86_64", "--platform", "manylinux_2_34_x86_64",
    "--platform", "manylinux_2_28_x86_64", "--platform", "manylinux_2_17_x86_64",
    "--platform", "manylinux2014_x86_64", "--platform", "linux_x86_64",
]


def requirements_fingerprint() -> str:
    """SHA-256 of requirements.txt, the same whether git checked it out with Windows or
    Unix line endings."""
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main() -> None:
    with tempfile.TemporaryDirectory() as scratch:
        report = Path(scratch) / "report.json"
        # Hold every package to the version installed here, where the tests ran.
        installed = Path(scratch) / "installed.txt"
        held = {
            dist.name.lower().replace("_", "-"): dist.version
            for dist in metadata.distributions()
            if dist.name
        }
        held.update(NEWER_ON_SERVER)
        installed.write_text(
            "".join(f"{name}=={version}\n" for name, version in sorted(held.items())), encoding="utf-8"
        )
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet",
             "--only-binary=:all:", "--target", str(Path(scratch) / "unused"),
             "--constraint", str(installed),
             "--report", str(report), *TARGET, "-r", str(ROOT / "requirements.txt")],
            check=True,
        )
        found = json.loads(report.read_text(encoding="utf-8"))["install"]

    lines = [
        "# Written by deploy/make-lock.py from requirements.txt. Do not edit by hand.",
        "# Every package the server installs, for Python 3.12 on 64-bit Linux, with its hash.",
        # push.ps1 compares this with requirements.txt as it is now, and refuses to send
        # a lock made from an older one. (File dates cannot be used: git does not keep them.)
        f"# requirements.txt sha256: {requirements_fingerprint()}",
        "",
    ]
    for item in sorted(found, key=lambda entry: entry["metadata"]["name"].lower()):
        name, version = item["metadata"]["name"], item["metadata"]["version"]
        digest = item["download_info"]["archive_info"]["hashes"]["sha256"]
        lines.append(f"{name}=={version} \\")
        lines.append(f"    --hash=sha256:{digest}")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(found)} packages written to {LOCK.relative_to(ROOT)}")
    for name, version in NEWER_ON_SERVER.items():
        print(f"  note: {name} is {version} on the server, newer than on this laptop (see NEWER_ON_SERVER)")


if __name__ == "__main__":
    main()
