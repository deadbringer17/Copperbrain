"""Exercise the design fragment through a new temporary project and the MCP boundary."""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from copperbrain import server
from copperbrain.adapters.kicad_detection import detect_kicad


def call(name: str, **arguments: Any) -> Any:
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    return result[1] if isinstance(result, tuple) else result


@pytest.mark.skipif(detect_kicad().selected_cli is None, reason="KiCad not installed")
def test_divider_preview(tmp_path: Path, kicad_symbol_libraries: None) -> None:
    scaffold = call(
        "prepare_project_creation",
        parent=str(tmp_path),
        spec={"name": "divider", "sheets": ["Controls", "Supply"]},
        request_id="block-" + uuid.uuid4().hex,
    )
    call(
        "accept_schematic",
        change_set_id=scaffold["id"],
        change_kind="project_creation",
        confirmed=True,
        editor_closed=True,
    )
    root = tmp_path / "divider"
    session = call("open_project", path=str(root))
    assert len(session["schematic_files"]) == 3
    sample = Path(__file__).parents[2] / "docs/examples/divider.json"
    prepared = call(
        "prepare_circuit_block",
        session_id=session["id"],
        block=json.loads(sample.read_bytes()),
        sheet="Supply",
    )
    assert prepared["change_set_id"]
    assert call("open_project", path=str(root))["hashes"] == session["hashes"]
    assert list((root / "copperbrain-output").rglob("*.pdf"))
    result = call("validate_change", change_set_id=prepared["change_set_id"])
    assert result["valid"], result
    preview = Path(prepared["preview_directory"])
    assert (preview / "Supply.kicad_sch").read_bytes() != (root / "Supply.kicad_sch").read_bytes()
    assert (preview / "divider.kicad_sch").read_bytes() == (root / "divider.kicad_sch").read_bytes()
    call(
        "accept_schematic",
        change_set_id=prepared["change_set_id"],
        change_kind="schematic",
        confirmed=True,
        editor_closed=True,
    )
    changed = call("open_project", path=str(root))
    summary = call("get_project_summary", session_id=changed["id"])
    assert {p["reference"] for p in summary["components"]} == {"R1", "R2"}
    assert any({p["reference"] for p in net["pins"]} == {"R1", "R2"} for net in summary["nets"])
    call(
        "rollback_accepted_phase",
        phase="schematic",
        change_set_id=prepared["change_set_id"],
        editor_closed=True,
    )
    assert call("open_project", path=str(root))["hashes"] == session["hashes"]
