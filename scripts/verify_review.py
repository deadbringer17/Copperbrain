"""Run the actual ZIP in isolation on Windows and Linux."""

import hashlib
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


def verify(package: Path) -> None:
    with tempfile.TemporaryDirectory() as temp, zipfile.ZipFile(package) as archive:
        root = Path(temp)
        expected = {
            "SKILL.md",
            "LICENSE",
            "scripts/review.py",
            "templates/manual.md",
            "examples/erc.json",
            "examples/drc.json",
            "examples/bom.csv",
            "examples/expected/review.md",
            "examples/expected/review.json",
        }
        if set(archive.namelist()) != expected or len(archive.namelist()) != len(expected):
            raise ValueError("unexpected archive contents")
        archive.extractall(root)

        def hashes() -> dict[str, str]:
            return {f: hashlib.sha256((root / f).read_bytes()).hexdigest() for f in expected}

        before = hashes()
        command = [
            sys.executable,
            "-ISB",
            "scripts/review.py",
            "--erc",
            "examples/erc.json",
            "--drc",
            "examples/drc.json",
            "--bom",
            "examples/bom.csv",
            "--output",
        ]
        for folder, options in (
            ("out", []),
            ("declared", ["--declare", "sample", "A"]),
            ("verified", ["--manifest", "declared/exports.manifest.json"]),
        ):
            subprocess.run([*command, folder, *options], cwd=root, check=True, timeout=20)
        declared = json.loads((root / "declared/review.json").read_bytes())
        if (
            declared["missing_evidence"]
            or declared["status"] != "blocked"
            or declared["declared_provenance"]["revision"] != "A"
        ):
            raise ValueError("unexpected declared review")
        for file in ("review.md", "review.json"):
            if (root / "declared" / file).read_bytes() != (root / "verified" / file).read_bytes():
                raise ValueError("manifest replay differs")
        if hashes() != before:
            raise ValueError("source changed")
        for file in ("review.md", "review.json"):
            if (root / "out" / file).read_bytes() != (
                root / "examples/expected" / file
            ).read_bytes():
                raise ValueError(f"golden mismatch {file}")
        print("Verified", sys.platform, sys.version.split()[0])


if __name__ == "__main__":
    verify(Path(__file__).resolve().parents[1] / "dist/copperbrain-pcb-review.zip")
