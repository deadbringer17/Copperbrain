import json
import shutil
from pathlib import Path

import pytest

from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    Component,
    IntegrationStatus,
    KicadDetection,
    Net,
    NetPin,
    ProjectSession,
    ProjectSummary,
)
from copperbrain.services import engineering as eng
from copperbrain.services import intent
from copperbrain.services.projects import ProjectService, aggregate_hash

EXAMPLES = Path(__file__).parents[1] / "skills/pcb-review/examples"


def test_design_trace() -> None:
    spec = intent.Spec.model_validate(
        {
            "name": "Example",
            "brief": "supply",
            "revision": "A",
            "rails": [{"name": "VCC", "volts": 3, "capacity_ma": 100, "loads_ma": {"U1": 125}}],
            "requirements": [
                {
                    "id": "REQ1",
                    "kind": "connection",
                    "description": "power",
                    "reference": "U1",
                    "pin": "1",
                    "net": "VCC",
                },
                {
                    "id": "REQ2",
                    "kind": "connection",
                    "description": "power",
                    "reference": "U1",
                    "pin": "1",
                    "net": "GND",
                },
                {"id": "REQ3", "kind": "manual", "description": "EMC"},
            ],
        }
    )
    assert len(intent.plan(spec)["errors"]) == 2
    summary = ProjectSummary(
        session_id="test",
        sheets=(),
        power_symbols=(),
        components=(Component(reference="U1", value="IC"),),
        nets=(Net(name="VCC", pins=(NetPin(reference="U1", pin="1"),)),),
    )
    results = intent.assess(spec, summary, None)["requirements"]
    assert [r["status"] for r in results] == ["matched", "failed", "review_required"]


@pytest.mark.parametrize("name", sorted(intent.BLOCKS))
def test_templates(name: str) -> None:
    roles = intent.BLOCKS[name]
    parts = {
        role: intent.Part(
            reference=f"U{i}",
            lib_id="Demo:IC",
            value="sample",
            datasheet="test",
            footprint="Demo:Package",
            x=50 + i * 15,
            y=50,
            pins={port: str(pin + 1) for pin, port in enumerate(ports)},
        )
        for i, (role, ports) in enumerate(roles.items())
    }
    signals = {p: p for ports in roles.values() for p in ports}
    block = intent.Block(template=name, parts=parts, signals=signals)
    ops = intent.operations(block)
    assert sum(o.kind == "label" for o in ops) == sum(map(len, roles.values()))
    signals.pop(next(iter(signals)))
    with pytest.raises(CopperbrainError):
        intent.operations(block.model_copy(update={"signals": signals}))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectSession:
    root = tmp_path / "project"
    root.mkdir()
    for ext in ("pro", "sch", "pcb"):
        (root / ("sample.kicad_" + ext)).write_text("{}")
    cli = tmp_path / "kicad-cli"
    detection = KicadDetection(
        selected_cli=cli,
        user_data_directories=(),
        plugins=(),
        installations=(
            IntegrationStatus(name="KiCad", available=True, path=cli, version="10.0.9"),
        ),
    )
    monkeypatch.setattr(eng, "detect_kicad", lambda: detection)
    monkeypatch.setattr(
        eng,
        "board_evidence",
        lambda pcb: {
            "layers": ["F.Cu", "In1.Cu", "B.Cu"],
            "placements": {},
            "nets": {},
            "copper": {},
        },
    )

    def fake(cli: Path, sch: Path, pcb: Path, dest: Path, name: str) -> None:
        assert root not in sch.parents and root not in pcb.parents
        target = dest / name
        if name.endswith("/"):
            target = target / "data"
        target.parent.mkdir(parents=True, exist_ok=True)
        if name in ("erc.json", "drc.json"):
            d = json.loads((EXAMPLES / name).read_bytes())
            if name == "erc.json":
                d["sheets"][0]["violations"] = []
            else:
                d.update(violations=[], unconnected_items=[])
            target.write_text(json.dumps(d))
        elif name == "bom.csv":
            shutil.copyfile(EXAMPLES / name, target)
        elif name == "netlist.xml":
            target.write_text(
                "<export><components>"
                + "".join(f'<comp ref="{r}"><value>IC</value></comp>' for r in ["U1", "R1", "R2"])
                + "</components></export>"
            )
        elif name == "assembly/bom.csv":
            target.write_text("Refs,Footprint\nU1,Demo:Test\n")
        elif name == "assembly/positions.csv":
            target.write_text("Ref,Package\nU1,Test\n")
        else:
            target.write_text('{"board":{}}')

    monkeypatch.setattr(eng, "export", fake)
    return ProjectService().open_project(root)


def test_package(project: ProjectSession, tmp_path: Path) -> None:
    data = tmp_path / "private"
    with pytest.raises(CopperbrainError):
        eng.run(project, data, "production", confirmed=True, approval="wrong")
    info = eng.run(
        project, data, "production", confirmed=True, approval=aggregate_hash(project.hashes)
    )
    assert info["status"] == "review_required"
    assert eng.validate_package(project, info["run_id"])["integrity"] == "verified"
    path = Path(info["directory"]) / "assembly/bom.csv"
    path.write_text("changed")
    with pytest.raises(CopperbrainError):
        eng.validate_package(project, info["run_id"])
    with pytest.raises(CopperbrainError):
        eng.validate_package(project, "../invalid")
    assert eng.compare(project, project, data)["parts"] == {
        "added": {},
        "removed": {},
        "changed": {},
    }
    assert "layers/In1.Cu.svg" in eng.run(project, data, "layers")["files"]
    project.root_schematic.write_text("stale")
    with pytest.raises(CopperbrainError):
        eng.run(project, data, "review")
    metrics = [json.loads(p.read_bytes()) for p in (data / "metrics").rglob("*.json")]
    assert {m["outcome"] for m in metrics} == {"success", "failure"}


def test_reject_blockers(
    project: ProjectSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = eng.export

    def blocked(cli: Path, sch: Path, pcb: Path, dest: Path, name: str) -> None:
        original(cli, sch, pcb, dest, name)
        if name == "drc.json":
            shutil.copyfile(EXAMPLES / name, dest / name)

    monkeypatch.setattr(eng, "export", blocked)
    with pytest.raises(CopperbrainError, match="Blocking"):
        eng.run(
            project,
            tmp_path / "data",
            "production",
            confirmed=True,
            approval=aggregate_hash(project.hashes),
        )
    assert not (project.root / "copperbrain-output").exists()


def test_pricing_and_fabrication() -> None:
    from copperbrain.services.evidence import Pricing, Profile, estimate, fabrication

    examples = Path(__file__).parents[1] / "docs/examples"
    pricing = Pricing.model_validate_json((examples / "quotes.json").read_bytes())
    profile = Profile.model_validate_json((examples / "fabrication.json").read_bytes())
    parts = [dict(ref="R1", MPN="R10K", excluded=False), dict(ref="R2", MPN="", excluded=True)]
    estimates = estimate(parts, pricing)["estimates"]
    assert estimates[2]["known_component_subtotal"] == "1.00"
    assert estimates[-1]["lines"][0]["stock_shortfall"] == 500
    parts[1]["excluded"] = False
    assert estimate(parts, pricing)["estimates"][0]["components_per_board"] is None
    audit = fabrication(
        profile,
        {"board": {"width": "90,25 mm", "height": "85 mm"}},
        {"layers": ["F.Cu", "B.Cu"], "outline_box_margin_mm": {"U1": 0.1}},
    )
    assert [m["status"] for m in audit["measurements"][:3]] == [
        "within_limit",
        "outside_limit",
        "unknown",
    ]
    assert audit["inspect_edge_boxes"] == {"U1": 0.1}


def test_reject_unsafe_variant(project: ProjectSession, tmp_path: Path) -> None:
    with pytest.raises(CopperbrainError):
        eng.run(project, tmp_path / "data", "review", variant="../bad")
    with pytest.raises(CopperbrainError):
        eng.run(
            project,
            tmp_path / "data",
            "production",
            variant="alternate",
            confirmed=True,
            approval=aggregate_hash(project.hashes),
        )


def test_visual_delta(tmp_path: Path) -> None:
    from xml.etree import ElementTree

    first = {"geometry": {"placements": {"R1": {"x_mm": 5, "y_mm": 10}}}}
    last = {"geometry": {"placements": {"R1": {"x_mm": 7, "y_mm": 10}}}}
    delta = {
        k: {} for k in ("parts", "placements", "nets", "routing", "copper_changes", "observations")
    }
    eng.write_comparison(
        tmp_path, delta, dict(first, source_digest="a"), dict(last, source_digest="b")
    )
    root = ElementTree.parse(tmp_path / "placement.svg")
    assert len(root.findall("{http://www.w3.org/2000/svg}line")) == 1


def test_measurement_binding() -> None:
    from xml.etree import ElementTree

    sample = Path(__file__).parents[1] / "docs/examples/design-spec.json"
    payload = json.loads(sample.read_bytes())
    payload["measurements"] = [
        dict(
            domain="thermal",
            quantity="case",
            unit="C",
            maximum=80,
            observed=85,
            source="fixture",
            digest="a" * 64,
            recorded_at="2026-01-01T00:00:00Z",
        )
    ]
    spec = intent.Spec.model_validate(payload)
    assert spec.measurements[0].evaluate("b" * 64)["status"] == "unverified_revision"
    assert spec.measurements[0].evaluate("a" * 64)["status"] == "outside_limits"
    ElementTree.fromstring(intent.diagram(spec))


def test_production_requires_design_match(
    project: ProjectSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = intent.Spec.model_validate_json(
        (Path(__file__).parents[1] / "docs/examples/design-spec.json").read_bytes()
    )
    monkeypatch.setattr(eng.PcbFileAdapter, "summary", lambda *args: None)
    result = eng.run(project, tmp_path / "data", "review", spec=spec)
    assert result["status"] == "blocked"
    assert "DESIGN-SPEC" in result["blocking"]
    with pytest.raises(CopperbrainError, match="Blocking"):
        eng.run(
            project,
            tmp_path / "data",
            "production",
            spec=spec,
            approval=result["source_digest"],
            confirmed=True,
        )


@pytest.mark.parametrize("names", [["demo"], ["a", "A"], ["../a"], ["CON"], ["x"] * 13])
def test_sheet_names(names: list[str]) -> None:
    from copperbrain.models import ProjectCreationSpec

    with pytest.raises(ValueError):
        ProjectCreationSpec(name="demo", sheets=tuple(names))


def test_grid_and_sourcing_fields() -> None:
    sample = Path(__file__).parents[1] / "docs/examples/divider.json"
    payload = json.loads(sample.read_bytes())
    for item in payload["parts"].values():
        del item["x"], item["y"]
        item.update(mpn="R10K", lcsc="C100")
    ops = intent.operations(intent.Block.model_validate(payload))
    assert len({o.parameters["x"] for o in ops if o.kind == "add_component"}) == 2
    assert sum(o.parameters.get("name") == "MPN" for o in ops) == 2


def test_missing_profile_evidence(project: ProjectSession, tmp_path: Path) -> None:
    from copperbrain.services.evidence import Profile

    profile = Profile.model_validate_json(
        (Path(__file__).parents[1] / "docs/examples/fabrication.json").read_bytes()
    )
    result = eng.run(project, tmp_path / "data", "review", profile=profile)
    assert result["status"] == "incomplete"
    with pytest.raises(CopperbrainError):
        eng.run(
            project,
            tmp_path / "data",
            "production",
            profile=profile,
            approval=result["source_digest"],
            confirmed=True,
        )


def test_physical_pad_trace() -> None:
    from copperbrain.models import PcbBounds, PcbFootprintPlacement, PcbPadInspection, PcbSummary

    spec = intent.Spec.model_validate_json(
        (Path(__file__).parents[1] / "docs/examples/design-spec.json").read_bytes()
    )
    summary = ProjectSummary(
        session_id="test",
        sheets=(),
        power_symbols=(),
        components=(Component(reference="U1", value="IC"),),
        nets=(Net(name="VCC", pins=(NetPin(reference="U1", pin="1"),)),),
    )
    board = PcbSummary(
        session_id="test",
        pcb_file=Path("demo.kicad_pcb"),
        ipc=IntegrationStatus(name="test", available=False),
        footprints=(
            PcbFootprintPlacement(
                reference="U1",
                footprint="IC",
                x_mm=5,
                y_mm=4,
                layer="F.Cu",
                bounds=PcbBounds(min_x_mm=3, min_y_mm=2, max_x_mm=7, max_y_mm=6),
            ),
        ),
    )
    pad = PcbPadInspection(
        reference="U1",
        number="1",
        net="GND",
        x_mm=4,
        y_mm=5,
        width_mm=1,
        height_mm=1,
        layers=("F.Cu",),
    )
    result = intent.assess(spec, summary, board, pads=(pad,))
    assert result["blocked"]
    assert result["requirements"][0]["failed"] == ["PCB pad net"]
    pad = pad.model_copy(update={"net": "VCC"})
    assert not intent.assess(spec, summary, board, pads=(pad,))["blocked"]
