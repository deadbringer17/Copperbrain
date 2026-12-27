"""Run the actual ZIP in isolation on Windows and Linux."""

import hashlib
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

REPORTS = {"review.json", "review.md"}
MANIFEST = "exports.manifest.json"


def verify_buyer(archive: zipfile.ZipFile) -> None:
    """Only the script is available to the buyer. Never extract the tree here."""
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp).resolve()
        staging = base / "agent staging"
        inputs = base / "customer exports"
        cwd = base / "unrelated cwd"
        outputs = base / "review results"
        for folder in (staging, inputs, cwd, outputs):
            folder.mkdir()
        script = staging / "temporary script.py"
        script.write_bytes(archive.read("scripts/review.py"))
        for file in ("erc.json", "drc.json", "bom.csv"):
            (inputs / file).write_bytes(archive.read("examples/" + file))

        def snapshot() -> dict[Path, bytes | None]:
            return {p: p.read_bytes() if p.is_file() else None for p in base.rglob("*")}

        def run(name: str, *options: str, fail: bool = False) -> dict[str, Any]:
            out = outputs / name
            command = [sys.executable, "-ISB", str(script)]
            for kind, filename in (("erc", "erc.json"), ("drc", "drc.json"), ("bom", "bom.csv")):
                command.extend(["--" + kind, str(inputs / filename)])
            before = snapshot()
            result = subprocess.run(
                [*command, "--output", str(out), *options],
                cwd=cwd,
                timeout=20,
                capture_output=True,
                check=False,
            )
            after = snapshot()
            if fail:
                if (
                    result.returncode != 2
                    or b"revision mismatch" not in result.stderr
                    or after != before
                ):
                    raise ValueError("conflicting declaration was not safely rejected")
                return {}
            result.check_returncode()
            files = REPORTS | ({MANIFEST} if "--declare" in options else set())
            if after.keys() - before.keys() != {out, *(out / f for f in files)} or any(
                p not in after or after[p] != data for p, data in before.items()
            ):
                raise ValueError(f"{name}: unexpected changes outside the requested reports")
            return dict(json.loads((out / "review.json").read_bytes()))

        original = run("no manifest")
        for file in REPORTS:
            if (outputs / "no manifest" / file).read_bytes() != archive.read(
                "examples/expected/" + file
            ):
                raise ValueError(f"buyer golden mismatch {file}")
        declared = run("revision A", "--declare", "sample", "A")
        manifest = outputs / "revision A" / MANIFEST
        replay = ("--manifest", str(manifest))
        run("replayed", *replay)
        if declared["missing_evidence"] or declared["blocking"] != original["blocking"]:
            raise ValueError("declaration changed blockers or failed to resolve provenance")
        for file in REPORTS:
            if (outputs / "revision A" / file).read_bytes() != (
                outputs / "replayed" / file
            ).read_bytes():
                raise ValueError(f"buyer replay differs {file}")

        def check_gap(report: dict[str, Any], reason: str, blockers: set[str]) -> None:
            if (
                report["status"] != "blocked"
                or set(report["blocking"]) != blockers
                or "declared_provenance" in report
                or not any(reason in gap for gap in report["missing_evidence"])
            ):
                raise ValueError(f"buyer failed to preserve evidence for {reason}")

        blockers = set(original["blocking"])
        erc = inputs / "erc.json"
        raw = erc.read_bytes()
        erc.write_bytes(raw + b"\n")
        check_gap(run("changed bytes", *replay), "SHA-256 mismatch", blockers)
        erc.write_bytes(raw)
        corrupt = inputs / "invalid manifest.json"
        corrupt.write_bytes(b"{")
        check_gap(run("invalid manifest", "--manifest", str(corrupt)), "manifest -", blockers)
        erc.unlink()
        remaining = {
            f["id"] for f in original["findings"] if f["blocking"] and f["source"] != "erc"
        }
        check_gap(run("missing export", *replay), "erc -", remaining)
        erc.write_text(json.dumps({**json.loads(raw), "revision": "B"}), encoding="utf-8")
        run("wrong revision", "--declare", "sample", "A", fail=True)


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
        if archive.getinfo("scripts/review.py").file_size >= 20_000:
            raise ValueError("standalone script must stay below 20 KB")
        verify_buyer(archive)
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
