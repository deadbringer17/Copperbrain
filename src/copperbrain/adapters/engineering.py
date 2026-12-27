"""Fixed KiCad 10 export recipes, run only against a staged project."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from copperbrain.adapters.pcb_design import PcbFileAdapter
from copperbrain.errors import CopperbrainError
from copperbrain.models import ErrorCode

TIMEOUT = 180
FIELDS = "Reference,Value,Footprint,QUANTITY,DNP,MPN,LCSC"
LABELS = "Refs,Value,Footprint,Qty,DNP,MPN,LCSC"
RECIPES = {
    "erc.json": "sch erc --format json --severity-all",
    "drc.json": (
        "pcb drc --format json --severity-all --schematic-parity --all-track-errors --refill-zones"
    ),
    "bom.csv": f"sch export bom --fields {FIELDS} --labels {LABELS}",
    "netlist.xml": "sch export netlist --format kicadxml",
    "stats.json": "pcb export stats --format json --units mm",
    "schematic.pdf": "sch export pdf",
    "pcb.pdf": "pcb export pdf --layers F.Cu,B.Cu,Edge.Cuts,F.Silkscreen,B.Silkscreen",
    "top.png": "pcb render --side top",
    "bottom.png": "pcb render --side bottom",
    "isometric.png": "pcb render --rotate -45,0,45",
    "mechanical/board.step": "pcb export step",
    "mechanical/bare-board.step": "pcb export step --board-only",
    "mechanical/board.dxf": "pcb export dxf --layers Edge.Cuts --mode-single",
    "mechanical/board.glb": "pcb export glb",
    "mechanical/board.stl": "pcb export stl",
    "assembly/bom.csv": f"sch export bom --exclude-dnp --fields {FIELDS} --labels {LABELS}",
    "assembly/positions.csv": "pcb export pos --format csv --units mm --exclude-dnp",
    "assembly/assembly.pdf": "pcb export pdf --layers F.Fab,B.Fab,Edge.Cuts",
    "fabrication/gerbers/": "pcb export gerbers --check-zones",
    "fabrication/drill/": "pcb export drill",
    "fabrication/test.d356": "pcb export ipcd356",
    "exchange/board.xml": "pcb export ipc2581",
    "exchange/board.zip": "pcb export odb --compression zip",
}
LAYERS = (
    "F.Cu",
    "B.Cu",
    "F.Mask",
    "B.Mask",
    "F.Silkscreen",
    "B.Silkscreen",
    "Edge.Cuts",
    *(f"In{i}.Cu" for i in range(1, 31)),
)
for layer in LAYERS:
    RECIPES[f"layers/{layer}.svg"] = f"pcb export svg --mode-single --layers {layer}"


def export(
    cli: Path, sch: Path, pcb: Path | None, dest: Path, name: str, *, variant: str = ""
) -> None:
    command = RECIPES[name].split()
    if variant and name in {
        "bom.csv",
        "netlist.xml",
        "assembly/positions.csv",
        "assembly/bom.csv",
        "assembly/assembly.pdf",
    }:
        command.extend(["--variant", variant])
    source = sch if command[0] == "sch" else pcb
    if not source or not source.is_file():
        raise CopperbrainError(ErrorCode.NOT_FOUND, "Missing staged source for " + name)
    copper: tuple[str, ...] = ()
    if name == "fabrication/gerbers/":
        copper = PcbFileAdapter().parse(source).copper_layers
        if not copper or any(layer not in LAYERS for layer in copper):
            raise CopperbrainError(ErrorCode.VALIDATION_FAILED, "Unsupported copper layer table")
        command.extend(
            [
                "--layers",
                ",".join(
                    (
                        *copper,
                        "F.Mask",
                        "B.Mask",
                        "F.Paste",
                        "B.Paste",
                        "F.Silkscreen",
                        "B.Silkscreen",
                        "Edge.Cuts",
                    )
                ),
            ]
        )
    output = dest / name
    directory = name.endswith("/")
    (output if directory else output.parent).mkdir(exist_ok=True, parents=True)
    try:
        result = subprocess.run(
            [str(cli), *command, "--output", str(output) + ("/" if directory else ""), str(source)],
            cwd=source.parent,
            timeout=TIMEOUT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CopperbrainError(
            ErrorCode.INTEGRATION_UNAVAILABLE, f"KiCad failed or timed out exporting {name}"
        ) from exc
    files = list(output.glob("*")) if directory else [output]
    if (
        result.returncode
        or not files
        or any(not f.is_file() or not f.stat().st_size for f in files)
    ):
        raise CopperbrainError(
            ErrorCode.VALIDATION_FAILED,
            f"KiCad export failed for {name} (exit {result.returncode})",
        )

    if copper:
        jobs = list(output.glob("*.gbrjob"))
        if len(jobs) != 1:
            raise CopperbrainError(ErrorCode.VALIDATION_FAILED, "Missing Gerber job")
        entries = json.loads(jobs[0].read_bytes())["FilesAttributes"]
        roles = {entry["FileFunction"] for entry in entries}
        if (
            "Profile" not in roles
            or sum(role.startswith("Copper,") for role in roles) != len(copper)
            or not {entry["Path"] for entry in entries} <= {file.name for file in files}
        ):
            raise CopperbrainError(ErrorCode.VALIDATION_FAILED, "Incomplete Gerber layer set")


def board_evidence(pcb: Path) -> dict[str, Any]:
    """Collect typed geometry independently of localized CLI labels."""
    adapter = PcbFileAdapter()
    parsed = adapter.parse(pcb)
    bounds = parsed.summary.board_bounds
    distance = {}
    if bounds:
        for part in parsed.summary.footprints:
            box = part.bounds
            distance[part.reference] = round(
                min(
                    box.min_x_mm - bounds.min_x_mm,
                    bounds.max_x_mm - box.max_x_mm,
                    box.min_y_mm - bounds.min_y_mm,
                    bounds.max_y_mm - box.max_y_mm,
                ),
                5,
            )
    segments, vias = adapter.routing_items(pcb)
    copper: dict[str, list[str]] = defaultdict(list)
    for via in vias:
        copper[via.net].append(via.model_dump_json())
    for item in segments:
        copper[item.net].append(item.model_dump_json())
    return {
        "width": bounds.max_x_mm - bounds.min_x_mm if bounds else None,
        "height": bounds.max_y_mm - bounds.min_y_mm if bounds else None,
        "layers": list(parsed.copper_layers),
        "pad_count": len(parsed.pads),
        "placements": {f.reference: f.model_dump() for f in parsed.summary.footprints},
        "outline_box_margin_mm": distance,
        "tracks": parsed.summary.track_count,
        "vias": parsed.summary.via_count,
        "length_mm": sum(n.routed_length_mm for n in parsed.nets.values()),
        "copper": {
            net: hashlib.sha256("\n".join(sorted(items)).encode()).hexdigest()
            for net, items in copper.items()
        },
        "nets": {k: v.model_dump(exclude={"session_id", "code"}) for k, v in parsed.nets.items()},
    }
