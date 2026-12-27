"""Run the actual ZIP in isolation on Windows and Linux."""

import hashlib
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
        subprocess.run(
            [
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
                "out",
            ],
            cwd=root,
            check=True,
            timeout=20,
        )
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
