"""Session-bound KiCad analysis, review, documentation and controlled release."""

from __future__ import annotations

import csv
import json
import re
import shutil
import tempfile
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any

from copperbrain.adapters.engineering import TIMEOUT, board_evidence, export
from copperbrain.adapters.kicad_cli import parse_kicad_xml_netlist
from copperbrain.adapters.kicad_detection import detect_kicad
from copperbrain.adapters.pcb_design import PcbFileAdapter
from copperbrain.errors import CopperbrainError
from copperbrain.models import ConnectivityMetricRecord, ErrorCode, ProjectSession, ProjectSummary
from copperbrain.review import publish, review, safe
from copperbrain.services.connectivity_metrics import ConnectivityMetricsStore
from copperbrain.services.evidence import Pricing, Profile, estimate, fabrication
from copperbrain.services.intent import Spec, assess, diagram
from copperbrain.services.outputs import project_output_root
from copperbrain.services.projects import ProjectService, aggregate_hash, hash_file

QUALITY = ("erc.json", "drc.json", "bom.csv", "stats.json", "netlist.xml")
VIEWS = ("top.png", "bottom.png", "isometric.png")
DOCS = ("schematic.pdf", "pcb.pdf")
LAYERS = tuple(
    f"layers/{layer}.svg"
    for layer in ("F.Cu", "B.Cu", "F.Silkscreen", "B.Silkscreen", "F.Mask", "B.Mask", "Edge.Cuts")
)
RELEASE = (
    "assembly/bom.csv",
    "assembly/positions.csv",
    "assembly/assembly.pdf",
    "fabrication/gerbers/",
    "fabrication/drill/",
    "fabrication/test.d356",
    "mechanical/bare-board.step",
    "mechanical/board.dxf",
)
TASKS = {
    "review": QUALITY,
    "render": VIEWS,
    "layers": LAYERS,
    "stats": ("stats.json",),
    "documentation": QUALITY + DOCS + VIEWS + LAYERS,
    "production": QUALITY + DOCS + RELEASE,
    "exchange": (*QUALITY, "exchange/board.xml", "exchange/board.zip"),
    "mechanical": (
        "mechanical/board.glb",
        "mechanical/board.stl",
        "mechanical/board.step",
        "mechanical/board.dxf",
    ),
}
Record = dict[str, Any]


def check(condition: object, message: str) -> None:
    if not condition:
        raise CopperbrainError(ErrorCode.VALIDATION_FAILED, message)


def digest(root: Path) -> dict[str, str]:
    return {
        f.relative_to(root).as_posix(): hash_file(f)
        for f in sorted(root.rglob("*"))
        if f.is_file() and f != root / "manifest.json"
    }


def current(session: ProjectSession) -> None:
    fresh = ProjectService().open_project(session.project_file)
    check(fresh.hashes == session.hashes, "Project changed. Reopen before exporting.")


def destination(session: ProjectSession) -> Path:
    parent = project_output_root(session.root) / "engineering"
    check(parent.resolve() == parent, "Refuse redirected output directory")
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def stage(session: ProjectSession, root: Path) -> None:
    current(session)
    for name, expected in session.hashes.items():
        path = session.root / name
        check(
            path.resolve() == path
            and path.is_relative_to(session.root)
            and ".." not in Path(name).parts,
            "Unsafe project path",
        )
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        check(hash_file(target) == expected, "Stale source copy")
    for name in ("fp-lib-table", "sym-lib-table"):
        table = session.root / name
        if table.is_file() and table.resolve() == table:
            shutil.copyfile(table, root / name)


def assembly(root: Path) -> Record:
    def rows(name: str) -> list[dict[str, str]]:
        with (root / "assembly" / name).open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    parts = rows("bom.csv")
    positions = rows("positions.csv")
    refs = [r["Refs"] for r in parts]
    packages = {p["Ref"]: p["Package"] for p in positions}
    placed = [r["Ref"] for r in positions]
    position_values = {p["Ref"]: p.get("Val") for p in positions}
    check(
        parts and positions and len(set(refs)) == len(refs) and len(set(placed)) == len(placed),
        "Empty or duplicate assembly data",
    )
    return {
        "without_position": sorted(set(refs) - set(placed)),
        "without_bom": sorted(set(placed) - set(refs)),
        "value_mismatch": sorted(
            ref
            for ref, value in {r["Refs"]: r.get("Value") for r in parts}.items()
            if ref in packages and value != position_values[ref]
        ),
        "footprint_mismatch": sorted(
            ref
            for ref, footprint in {r["Refs"]: r["Footprint"].split(":")[-1] for r in parts}.items()
            if ref in packages and footprint != packages[ref]
        ),
    }


def validate_package(session: ProjectSession, run_id: str) -> Record:
    check(len(run_id) == 32 and all(c in "0123456789abcdef" for c in run_id), "Invalid run")
    root = destination(session) / run_id
    check(
        root.resolve() == root and all(p.resolve() == p for p in root.rglob("*")), "Redirected file"
    )
    current(session)
    manifest = json.loads((root / "manifest.json").read_bytes())
    files = digest(root)
    check(
        manifest["task"] in ("production", "exchange")
        and manifest["run_id"] == run_id
        and manifest["sources"] == session.hashes
        and files == manifest["files"],
        "Package changed or stale",
    )
    for name in TASKS[manifest["task"]]:
        check(
            any(k.startswith(name) if name.endswith("/") else k == name for k in files),
            "Missing " + name,
        )
    check({"quality/review.md", "quality/review.json"} <= files.keys(), "Missing review")
    audit = assembly(root) if manifest["task"] == "production" else {}
    check(not any(audit.values()), "Assembly evidence inconsistent")
    return {"integrity": "verified", "assembly": audit, "requires_manual_review": True}


def trace(spec: Spec, summary: ProjectSummary, pcb: Path | None, fingerprint: str) -> Record:
    adapter = PcbFileAdapter()
    board = adapter.summary(pcb, summary.session_id) if pcb else None
    pads = adapter.pads(pcb) if pcb and board else ()
    return assess(spec, summary, board, fingerprint, pads)


def analyze_exports(
    session: ProjectSession,
    result: Path,
    pcb: Path | None,
    summary: Record,
    report: Record,
    spec: Spec | None,
) -> None:
    """Bind the offline findings to a consistent source snapshot and selected evidence."""
    fingerprint = summary["source_digest"]
    components, nets = parse_kicad_xml_netlist(
        (result / "netlist.xml").read_text(encoding="utf-8-sig")
    )
    summary["nets"] = {n.name: sorted(f"{p.reference}.{p.pin}" for p in n.pins) for n in nets}
    summary["observations"] = {f["id"]: f["description"] for f in report["findings"]}
    summary["valid_inputs"] = all(m["complete"] for m in report["coverage"].values()) and not any(
        "mismatch" in gap for gap in report["missing_evidence"]
    )
    summary["bom_netlist_difference"] = sorted(
        {p["ref"] for p in report["coverage"]["bom"].get("parts", [])}
        - {c.reference for c in components}
    )
    report["staged_source_digest"] = fingerprint
    report["population_variant"] = summary["population_variant"]
    if summary["valid_inputs"]:
        report["missing_evidence"] = [
            g for g in report["missing_evidence"] if "unverifiable across all inputs" not in g
        ]
        if report["status"] == "incomplete" and not report["missing_evidence"]:
            report["status"] = "review_required"
    if summary["bom_netlist_difference"]:
        report["missing_evidence"].append("BOM references absent from netlist")
        summary["valid_inputs"] = False
    if "fabrication" in summary:
        report["fabrication"] = summary["fabrication"]
        measurements = summary["fabrication"]["measurements"]
        layers_ok = summary["fabrication"]["layers_within_limit"]
        if layers_ok is False or any(m["status"] == "outside_limit" for m in measurements):
            report["blocking"].append("FABRICATION")
            report["status"] = "blocked"
        if layers_ok is None or any(m["status"] == "unknown" for m in measurements):
            report["missing_evidence"].append("Incomplete fabrication measurements")
    if report["missing_evidence"] and report["status"] != "blocked":
        report["status"] = "incomplete"
    if spec:
        assessed = trace(
            spec,
            ProjectSummary(
                session_id=session.id,
                sheets=(),
                components=components,
                nets=nets,
                power_symbols=(),
            ),
            pcb,
            fingerprint,
        )
        if assessed["blocked"]:
            report["status"] = "blocked"
            report["blocking"].append("DESIGN-SPEC")
        if assessed["unverified_measurements"]:
            report["missing_evidence"].append("Measurements for another revision")
            if report["status"] != "blocked":
                report["status"] = "incomplete"
        report["design_review"] = assessed
        summary["design_review"] = assessed
        (result / "supplies.svg").write_text(diagram(spec), encoding="utf-8")
        (result / "design-spec.yaml").write_text(spec.model_dump_json(indent=2), encoding="utf-8")
    publish(report, result / "quality")
    summary.update(
        status=report["status"],
        blocking=report["blocking"],
        counts=report["severity_counts"],
        missing_evidence=report["missing_evidence"],
        parity=[f for f in report["findings"] if f["section"] == "schematic_parity"],
        bom=report["coverage"]["bom"],
    )


def run(
    session: ProjectSession,
    data_dir: Path,
    task: str,
    *,
    confirmed: bool = False,
    approval: str = "",
    profile: Profile | None = None,
    spec: Spec | None = None,
    variant: str = "",
) -> Record:
    check(task in TASKS, "Unknown export task")
    check(spec is None or "netlist.xml" in TASKS[task], "This task does not review requirements")
    if variant:
        check(
            task in ("production", "review")
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_. -]{0,63}", variant),
            "Invalid population variant or task",
        )
    fingerprint = aggregate_hash(
        {**session.hashes, "@variant": variant} if variant else session.hashes
    )
    if task in ("production", "exchange"):
        check(confirmed and approval == fingerprint, "Confirm reviewed source digest before export")
    run_id = uuid.uuid4().hex
    start = datetime.now(UTC)
    success = False
    report: Record = {}
    geometry: Record = {}
    version = None
    try:
        detection = detect_kicad()
        cli = detection.selected_cli
        if not cli:
            raise CopperbrainError(ErrorCode.INTEGRATION_UNAVAILABLE, "KiCad CLI missing")
        version = next((x.version for x in detection.installations if x.path == cli), None)
        check(version and version.startswith("10."), "Select KiCad 10")
        data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=data_dir) as temp:
            workspace = Path(temp) / "project"
            result = Path(temp) / "result"
            stage(session, workspace)
            sch = workspace / session.root_schematic.relative_to(session.root)
            pcb = (
                workspace / session.pcb_file.relative_to(session.root) if session.pcb_file else None
            )
            summary: Record = {
                "run_id": run_id,
                "task": task,
                "source_digest": fingerprint,
                "population_variant": variant or "default",
                "kicad_version": version,
                "started_at": start.isoformat(),
            }
            recipes = list(TASKS[task])
            if pcb and task not in ("render", "mechanical"):
                geometry = board_evidence(pcb)
                result.mkdir(exist_ok=True)
                (result / "geometry.json").write_text(
                    json.dumps(geometry, sort_keys=True), encoding="utf-8"
                )
                if task in ("documentation", "layers"):
                    recipes.extend(
                        f"layers/{layer}.svg"
                        for layer in geometry["layers"]
                        if layer.startswith("In")
                    )
            for name in recipes:
                if variant:
                    export(cli, sch, pcb, result, name, variant=variant)
                else:
                    export(cli, sch, pcb, result, name)
                if name == "stats.json":
                    summary["statistics"] = json.loads((result / name).read_bytes())
                    if profile:
                        audit = fabrication(profile, summary["statistics"], geometry)
                        summary["fabrication"] = audit
                if name == "netlist.xml":
                    report = review(result / "erc.json", result / "drc.json", result / "bom.csv")
                    analyze_exports(session, result, pcb, summary, report, spec)
                    if task in ("production", "exchange"):
                        check(not summary["bom_netlist_difference"], "BOM not present in netlist")
                        check(
                            not report["blocking"]
                            and not report["missing_evidence"]
                            and summary["valid_inputs"],
                            "Blocking findings or invalid evidence. Run review.",
                        )
            if task == "production":
                summary["assembly"] = assembly(result)
                check(not any(summary["assembly"].values()), "BOM and placement mismatch")
            files = digest(result)
            manifest = {**summary, "sources": session.hashes, "files": files, "schema_version": 1}
            (result / "manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
            )
            parent = destination(session)
            target = parent / run_id
            with tempfile.TemporaryDirectory(dir=parent) as pending:
                staged = Path(pending) / "publish"
                shutil.copytree(result, staged)
                current(session)
                staged.rename(target)
            success = True
            return {
                **summary,
                "directory": str(target),
                "files": sorted(files),
                "geometry": geometry,
            }
    finally:
        end = datetime.now(UTC)
        found = report.get("findings", [])
        drc = [f for f in found if f["source"] == "drc"]
        ConnectivityMetricsStore(data_dir).write(
            ConnectivityMetricRecord(
                run_id=run_id,
                operation="engineering_review",
                phase="validate",
                outcome="success" if success else "failure",
                started_at=start,
                finished_at=end,
                duration_seconds=(end - start).total_seconds(),
                project_fingerprint=fingerprint,
                source_hashes={str(i): h for i, h in enumerate(session.hashes.values())},
                board_width_mm=geometry.get("width"),
                board_height_mm=geometry.get("height"),
                copper_layer_count=len(geometry.get("layers", [])),
                footprint_count=len(geometry.get("placements", {})),
                pad_count=geometry.get("pad_count", 0),
                segment_count=geometry.get("tracks", 0),
                via_count=geometry.get("vias", 0),
                routed_length_mm=geometry.get("length_mm", 0),
                backend="kicad-cli",
                backend_version=version,
                effective_configuration={
                    "task": task,
                    "timeout": TIMEOUT,
                    "drc_observed": bool(report.get("coverage", {}).get("drc", {}).get("complete")),
                },
                baseline_open_connection_count=sum(
                    f["section"] == "unconnected_items" for f in drc
                ),
                baseline_drc_error_count=sum(f["severity"] == "error" for f in drc)
                if report
                else None,
                baseline_drc_warning_count=sum(f["severity"] == "warning" for f in drc)
                if report
                else None,
                error_code=None if success else ErrorCode.VALIDATION_FAILED,
            )
        )


def differences(before: Record, after: Record) -> Record:
    return {
        "added": {k: after[k] for k in sorted(after.keys() - before.keys())},
        "removed": {k: before[k] for k in sorted(before.keys() - after.keys())},
        "changed": {
            k: {"before": before[k], "after": after[k]}
            for k in sorted(before.keys() & after.keys())
            if before[k] != after[k]
        },
    }


def compare(
    left: ProjectSession, right: ProjectSession, data_dir: Path, pricing: Pricing | None = None
) -> Record:
    check(left.project_file.stem == right.project_file.stem, "Project names must match")
    a, b = (run(s, data_dir, "review") for s in (left, right))
    current(left)
    current(right)
    check(a["kicad_version"] == b["kicad_version"], "KiCad version mismatch")
    check(all(r["valid_inputs"] for r in (a, b)), "Incomplete exports cannot establish a delta")
    diff: Record = {
        "before": a["source_digest"],
        "after": b["source_digest"],
        "runs": [a["run_id"], b["run_id"]],
        "parts": differences(
            {p["ref"]: p for p in a["bom"]["parts"]}, {p["ref"]: p for p in b["bom"]["parts"]}
        ),
        "nets": differences(a["nets"], b["nets"]),
        "placements": differences(a["geometry"]["placements"], b["geometry"]["placements"]),
        "copper_changes": differences(a["geometry"]["copper"], b["geometry"]["copper"]),
        "routing": differences(a["geometry"]["nets"], b["geometry"]["nets"]),
        "drills": {
            "before": a["statistics"].get("drill_holes"),
            "after": b["statistics"].get("drill_holes"),
        },
        "statistics": differences(a["statistics"]["board"], b["statistics"]["board"]),
        "observations": differences(a["observations"], b["observations"]),
        "limitations": [
            "Changes in observation identity can reflect wording or UUID changes.",
            "Prices, signal integrity and engineering suitability require evidence.",
        ],
    }
    if pricing:
        first, last = (estimate(r["bom"]["parts"], pricing) for r in (a, b))
        diff["cost"] = {
            "before": first,
            "after": last,
            "currency": first["currency"],
            "component_deltas": [
                {
                    "boards": x["boards"],
                    "delta": str(
                        Decimal(y["known_component_subtotal"])
                        - Decimal(x["known_component_subtotal"])
                    )
                    if not x["missing_prices"] and not y["missing_prices"]
                    else None,
                }
                for x, y in zip(first["estimates"], last["estimates"], strict=True)
            ],
        }
    target = destination(right) / uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=target.parent) as temp_root:
        directory = Path(temp_root) / "delta"
        directory.mkdir()
        write_comparison(directory, diff, a, b)
        current(left)
        current(right)
        directory.rename(target)
    diff["directory"] = str(target)
    return diff


def write_comparison(directory: Path, diff: Record, a: Record, b: Record) -> None:
    temp = directory / "changes.tmp"
    temp.write_text(json.dumps(diff, indent=2, sort_keys=True), encoding="utf-8")
    temp.rename(directory / "changes.json")
    lines = ["# Revision comparison", "", a["source_digest"] + " → " + b["source_digest"], ""]
    for category in ("parts", "placements", "nets", "routing", "copper_changes", "observations"):
        lines.append("## " + category)
        for action, entries in diff[category].items():
            lines.append(f"- {action} ({len(entries)}) " + ", ".join(safe(x) for x in entries))
    (directory / "changes.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    before, after = a["geometry"]["placements"], b["geometry"]["placements"]
    points = [p for p in (*before.values(), *after.values())]
    if not points:
        return
    x0 = min(p["x_mm"] for p in points) - 6
    y0 = min(p["y_mm"] for p in points) - 6
    width = max(p["x_mm"] for p in points) - x0 + 12
    height = max(p["y_mm"] for p in points) - y0 + 6
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x0} {y0} {width} {height + 7}">',
        "<title>Footprint origins in mm. Orange before, blue after, grey unchanged</title>",
        f'<rect x="{x0}" y="{y0}" width="{width}" height="{height + 7}" fill="white"/>',
        f'<text x="{x0 + 2}" y="{y0 + 2}" font-size="1.7">'
        "Orange before / Blue after / Grey unchanged</text>",
    ]
    for ref in sorted(before.keys() | after.keys()):
        old, new = before.get(ref), after.get(ref)
        if old and new and old != new:
            svg.append(
                f'<line x1="{old["x_mm"]}" y1="{old["y_mm"]}" x2="{new["x_mm"]}" '
                f'y2="{new["y_mm"]}" stroke="#475569" stroke-width=".25"/>'
            )
        for part, color in [(old, "#d97706"), (new, "#0369a1")]:
            if part:
                x, y = part["x_mm"], part["y_mm"]
                if old == new:
                    color = "#64748b"
                svg.append(
                    f'<circle cx="{x}" cy="{y}" r=".65" fill="{color}">'
                    f"<title>{escape(ref)}</title></circle>"
                )
                if part is new or not new:
                    svg.append(f'<text x="{x + 1}" y="{y}" font-size="1.4">{escape(ref)}</text>')
                if old == new:
                    break
    (directory / "placement.svg").write_text("\n".join([*svg, "</svg>"]), encoding="utf-8")
