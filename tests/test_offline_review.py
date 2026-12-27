import json
import shutil
from pathlib import Path

import pytest

from copperbrain.review import LIMIT, publish, review

EXAMPLES = Path(__file__).parents[1] / "skills/pcb-review/examples"


@pytest.fixture
def exports(tmp_path: Path) -> tuple[Path, Path, Path]:
    def copy(name: str) -> Path:
        return Path(shutil.copy(EXAMPLES / name, tmp_path))

    return copy("erc.json"), copy("drc.json"), copy("bom.csv")


def test_golden(exports: tuple[Path, Path, Path], tmp_path: Path) -> None:
    before = [p.read_bytes() for p in exports]
    result = review(*exports)
    assert result == json.loads((EXAMPLES / "expected/review.json").read_bytes())
    assert result["severity_counts"] == {"error": 3, "warning": 1}
    assert result["coverage"]["bom"]["quantity"] == 3
    assert result["coverage"]["bom"]["excluded"] == ["D1"]
    publish(result, tmp_path / "out")
    with pytest.raises(FileExistsError):
        publish(result, tmp_path)
    assert [p.read_bytes() for p in exports] == before


@pytest.mark.parametrize(
    "data",
    [b"{}", b"{", b"[]", b"\xff", b"x" * (LIMIT + 1), None],
    ids=["empty", "truncated", "array", "encoding", "large", "missing"],
)
def test_missing(exports: tuple[Path, Path, Path], data: bytes | None) -> None:
    for path in exports:
        if data is None:
            path.unlink()
        else:
            path.write_bytes(data)
    result = review(*exports)
    assert result["status"] == "incomplete"
    assert not any(m["complete"] for m in result["coverage"].values())


def test_coverage(exports: tuple[Path, Path, Path]) -> None:
    erc, drc, bom = exports
    e = json.loads(erc.read_bytes())
    e["sheets"][0]["violations"] = []
    e["revision"] = "A"
    erc.write_text(json.dumps(e))
    d = json.loads(drc.read_bytes())
    sample = d["violations"][0]
    d.update(revision="A", violations=[], unconnected_items=[])
    drc.write_text(json.dumps(d))
    bom.write_text('Refs,Qty,Value,Footprint,DNP,MPN,Project,Revision\nR1,1,"1,5",R,,X,sample,A\n')
    clean = review(*exports)
    assert clean["status"] == "review_required" and clean["manual_checks"] and not clean["findings"]
    sample["severity"] = "exclusion"
    d.update(violations=[sample], schematic_parity=[sample], revision="B")
    drc.write_text(json.dumps(d))
    result = review(*exports)
    assert result["severity_counts"] == {"exclusion": 1}
    assert len(result["findings"][0]["locations"]) == 2
    assert "revision mismatch" in result["missing_evidence"]
    sample["severity"] = "alien"
    drc.write_text(json.dumps(d))
    assert not review(*exports)["coverage"]["drc"]["complete"]
    for field in ("violations", "unconnected_items", "schematic_parity", "ignored_checks"):
        drc.write_text(json.dumps({k: v for k, v in d.items() if k != field}))
        assert not review(*exports)["coverage"]["drc"]["complete"]


@pytest.mark.parametrize(
    "body",
    [
        "R1,2,R,X,",
        "R1,1,R,X,\nR1,1,C,Y,",
        "R1,1,R,X,maybe",
        "R1,1,R,X,\nR1,1,R,X,",
        "R1;1;R;X;",
        "R1,1.5,R,X,",
    ],
)
def test_invalid_bom(exports: tuple[Path, Path, Path], body: str) -> None:
    exports[2].write_text("Refs,Qty,Value,Footprint,DNP\n" + body)
    assert not review(*exports)["coverage"]["bom"]["complete"]


def test_hostile_text_and_unsupported_version(
    exports: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    doc = json.loads(exports[0].read_bytes())
    doc["kicad_version"] = "9.0.0"
    exports[0].write_text(json.dumps(doc))
    doc = json.loads(exports[1].read_bytes())
    doc["violations"][0]["description"] = "<img src=x>\n[run](file:///demo)"
    doc["extra_checks"] = [{"test": 1}]
    exports[1].write_text(json.dumps(doc))
    result = review(*exports)
    assert not result["coverage"]["erc"]["complete"]
    assert not result["coverage"]["drc"]["complete"]
    publish(result, tmp_path / "out")
    message = (tmp_path / "out/review.md").read_text(encoding="utf-8")
    assert "<img" not in message and "[run](" not in message
