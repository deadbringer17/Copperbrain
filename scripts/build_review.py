"""Build the skill from a closed file list. No project data or runtime files."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/pcb-review"


def build(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, "w") as archive:
        for name, path in [
            ("scripts/review.py", ROOT / "src/copperbrain/review.py"),
            ("LICENSE", ROOT / "LICENSE"),
            *(
                (name, SKILL / name)
                for name in (
                    "SKILL.md",
                    "templates/manual.md",
                    "examples/erc.json",
                    "examples/drc.json",
                    "examples/bom.csv",
                    "examples/expected/review.json",
                    "examples/expected/review.md",
                )
            ),
        ]:
            archive.writestr(ZipInfo(name), path.read_bytes().replace(b"\r\n", b"\n"), ZIP_DEFLATED)


if __name__ == "__main__":
    build(ROOT / "dist/copperbrain-pcb-review.zip")
