"""The documented gate sequence must be reachable using published MCP tools only.

This is the regression guard for the plan's central claim: a project created from
nothing reaches an accepted PCB without any KiCad GUI work. Before the layout stage
was folded into ``prepare_pcb_acceptance`` the sequence dead-ended, because a freshly
scaffolded board carries no footprints and no Edge.Cuts outline, and every PCB stage
assumed both already existed.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest

from copperbrain import server
from copperbrain.adapters.kicad_detection import detect_kicad

pytestmark = pytest.mark.skipif(
    detect_kicad().selected_cli is None, reason="KiCad CLI is not installed"
)


def _call(name: str, arguments: dict[str, Any]) -> Any:
    """Invoke a published MCP tool the way a client would, and return its payload."""
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    # FastMCP returns (content, structured_payload); older versions return the payload alone.
    if isinstance(result, tuple):
        return result[1] if len(result) > 1 else result[0]
    return result


def test_created_project_reaches_an_accepted_pcb(tmp_path: Path, kicad_symbol_libraries) -> None:
    # The creation idempotency key is persisted under the real data dir, so it has to be
    # unique per run or a second run resolves to the first run's change set.
    creation = _call(
        "prepare_project_creation",
        {
            "parent": str(tmp_path),
            "spec": {"name": "reachable"},
            "request_id": f"reach-{uuid.uuid4().hex[:12]}",
        },
    )
    assert (
        _call(
            "accept_schematic",
            {
                "change_set_id": creation["id"],
                "change_kind": "project_creation",
                "confirmed": True,
                "editor_closed": True,
            },
        )["status"]
        == "applied"
    )

    root = tmp_path / "reachable"
    session = _call("open_project", {"path": str(root)})

    # A divider with both outer pins terminated by labels: leaving R1.1 or R2.2 dangling
    # is a genuine `pin_not_connected` ERC error and the schematic gate refuses it.
    schematic = _call(
        "prepare_schematic_change",
        {
            "session_id": session["id"],
            "operations": [
                {
                    "kind": "add_component",
                    "target": "R1",
                    "parameters": {
                        "lib_id": "Device:R",
                        "x": 100.0,
                        "y": 100.0,
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0603_1608Metric",
                    },
                },
                {
                    "kind": "add_component",
                    "target": "R2",
                    "parameters": {
                        "lib_id": "Device:R",
                        "x": 130.0,
                        "y": 100.0,
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0603_1608Metric",
                    },
                },
                {
                    "kind": "connect",
                    "target": "",
                    "parameters": {
                        "from_reference": "R1",
                        "from_pin": "2",
                        "to_reference": "R2",
                        "to_pin": "1",
                    },
                },
                {
                    "kind": "label",
                    "target": "",
                    "parameters": {"text": "IN", "reference": "R1", "pin": "1"},
                },
                {
                    "kind": "label",
                    "target": "",
                    "parameters": {"text": "OUT", "reference": "R2", "pin": "2"},
                },
            ],
        },
    )
    assert schematic["valid"] is True, schematic
    assert (
        _call(
            "accept_schematic",
            {
                "change_set_id": schematic["change_set_id"],
                "change_kind": "schematic",
                "confirmed": True,
                "editor_closed": True,
            },
        )["status"]
        == "applied"
    )

    # Rollback and acceptance both invalidate the source hashes, so re-open before continuing.
    session = _call("open_project", {"path": str(root)})
    summary = _call("get_project_summary", {"session_id": session["id"]})

    # Take the net name from KiCad rather than hardcoding it. Single-pad nets (the two
    # labels) carry nothing to route; only the pin-to-pin net does.
    routable = sorted(net["name"] for net in summary["nets"] if len(net["pins"]) > 1)
    assert routable, summary["nets"]

    phase = _call(
        "prepare_pcb_acceptance",
        {
            "session_id": session["id"],
            "request": {
                "layout": {
                    "outline": {"width_mm": 40.0, "height_mm": 30.0},
                    "placements": [
                        {"reference": "R1", "x_mm": 95.0, "y_mm": 90.0},
                        {"reference": "R2", "x_mm": 105.0, "y_mm": 90.0},
                    ],
                },
                "routing_batches": [{"nets": routable}],
                "require_board_complete": False,
            },
        },
    )
    assert phase["status"] == "validated", phase["validation_report"]

    diff = " ".join(phase["semantic_diff"])
    assert "initialize rectangular PCB" in diff
    assert "place 2 schematic footprints" in diff

    assert _call("validate_pcb_acceptance", {"change_set_id": phase["id"]})["valid"] is True
    assert (
        _call(
            "accept_pcb",
            {"change_set_id": phase["id"], "confirmed": True, "editor_closed": True},
        )["status"]
        == "applied"
    )

    # The board on disk must now carry what the aggregate promised.
    applied_session = _call("open_project", {"path": str(root)})
    board = _call("get_pcb_summary", {"session_id": applied_session["id"]})
    assert sorted(item["reference"] for item in board["footprints"]) == ["R1", "R2"]
    assert board["track_count"] > 0
    assert board["board_bounds"] is not None
