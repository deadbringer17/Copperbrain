import asyncio
import hashlib
import threading
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import ValidationError

from copperbrain import server
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    BomLine,
    ComponentCandidate,
    DrcReport,
    ErrorCode,
    ManufacturingProfile,
    NetClassAssignment,
    NetClassRule,
    PcbPhaseRequest,
    PcbRuleSet,
    PriceBreak,
    RequirementSet,
    ValidationReport,
)
from copperbrain.server import _resolve_asset, mcp

Result = TypeVar("Result")

READ_ONLY_TOOLS = {
    "check_requirements",
    "validate_design_spec",
    "generate_design_plan",
    "list_circuit_blocks",
    "validate_manufacturing_package",
    "analyze_pcb_constraints",
    "analyze_placement",
    "analyze_schematic",
    "analyze_unrouted_nets",
    "assess_pcb_readiness",
    "compare_components",
    "detect_kicad",
    "estimate_bom_cost",
    "estimate_component_cost",
    "find_alternatives",
    "get_component_details",
    "get_connectivity_metrics",
    "get_footprint_placement",
    "get_pcb_summary",
    "get_project_summary",
    "get_project_creation_status",
    "get_routing_backend_status",
    "get_schematic_change_details",
    "inspect_pcb_net",
    "open_project",
    "propose_component_placement",
    "propose_design_rules",
    "propose_pcb_routing",
    "run_drc",
    "run_erc",
    "search_components",
    "suggest_bom_substitutions",
    "trace_net",
    "validate_change",
    "validate_pcb_acceptance",
    "validate_pcb_rule_change",
    "validate_project_creation",
}


def call(handler: Coroutine[Any, Any, Result]) -> Result:
    """Drive one async MCP tool from a synchronous test."""
    return asyncio.run(handler)


class Dump:
    def __init__(self, value: dict[str, object] | None = None) -> None:
        self.value = value or {"ok": True}

    def model_dump(self, *, mode: str) -> dict[str, object]:
        assert mode == "json"
        return self.value


def part(lcsc: str = "C1") -> ComponentCandidate:
    return ComponentCandidate(
        lcsc=lcsc,
        mpn="M1",
        manufacturer="Acme",
        description="buck converter",
        package="SOT-23",
        stock=100,
        price_breaks=(PriceBreak(quantity=1, unit_price=0.1),),
    )


def test_server_exposes_complete_mvp_contract() -> None:
    names = set(mcp._tool_manager._tools)
    assert names == {
        "check_requirements",
        "validate_design_spec",
        "generate_design_plan",
        "list_circuit_blocks",
        "validate_manufacturing_package",
        "create_design_spec",
        "prepare_circuit_block",
        "run_engineering_review",
        "check_schematic_parity",
        "audit_bom",
        "get_board_statistics",
        "render_board",
        "inspect_board_layers",
        "generate_project_documentation",
        "compare_revisions",
        "prepare_manufacturing_package",
        "accept_schematic",
        "accept_design_rules",
        "prepare_pcb_acceptance",
        "validate_pcb_acceptance",
        "accept_pcb",
        "rollback_accepted_phase",
        "detect_kicad",
        "prepare_project_creation",
        "validate_project_creation",
        "open_project",
        "get_project_summary",
        "analyze_schematic",
        "trace_net",
        "run_erc",
        "run_drc",
        "analyze_pcb_constraints",
        "propose_design_rules",
        "prepare_pcb_rule_change",
        "validate_pcb_rule_change",
        "get_pcb_summary",
        "inspect_pcb_net",
        "get_footprint_placement",
        "analyze_placement",
        "propose_component_placement",
        "get_routing_backend_status",
        "get_connectivity_metrics",
        "analyze_unrouted_nets",
        "propose_pcb_routing",
        "assess_pcb_readiness",
        "search_components",
        "get_component_details",
        "compare_components",
        "find_alternatives",
        "estimate_component_cost",
        "import_component_assets",
        "generate_symbol_from_pinout",
        "prepare_schematic_change",
        "validate_change",
        "get_schematic_change_details",
        "generate_bom",
        "estimate_bom_cost",
        "suggest_bom_substitutions",
        "get_project_creation_status",
    }


def test_server_exposes_exactly_three_explicit_acceptance_gates() -> None:
    tools = mcp._tool_manager._tools
    confirmed_tools = {
        name for name, tool in tools.items() if "confirmed" in tool.parameters.get("properties", {})
    }
    assert confirmed_tools == {"accept_schematic", "accept_design_rules", "accept_pcb"}


def test_server_exposes_only_three_preview_phases() -> None:
    tools = set(mcp._tool_manager._tools)
    assert tools & {
        "prepare_project_creation",
        "prepare_schematic_change",
        "prepare_pcb_rule_change",
        "prepare_pcb_acceptance",
        "prepare_placement_change",
        "grounding_pcb",
        "export_pcb_preview",
        "prepare_routing_change",
        "prepare_pcb_finalization",
        "prepare_pcb_layout_change",
    } == {
        "prepare_project_creation",
        "prepare_schematic_change",
        "prepare_pcb_rule_change",
        "prepare_pcb_acceptance",
    }


def test_every_tool_publishes_a_title_and_behaviour_hints() -> None:
    for name, tool in mcp._tool_manager._tools.items():
        annotations = tool.annotations
        assert annotations is not None, name
        assert tool.title, name
        assert annotations.title == tool.title, name
        assert annotations.readOnlyHint is (name in READ_ONLY_TOOLS), name
        if annotations.readOnlyHint:
            assert annotations.destructiveHint is False, name


def test_acceptance_and_rollback_tools_are_marked_destructive() -> None:
    tools = mcp._tool_manager._tools
    destructive = {
        name
        for name, tool in tools.items()
        if tool.annotations is not None and tool.annotations.destructiveHint
    }
    assert destructive == {
        "accept_schematic",
        "accept_design_rules",
        "accept_pcb",
        "rollback_accepted_phase",
    }


def _opaque_properties(schema: dict[str, object]) -> set[str]:
    """Find parameters an MCP client cannot fill in because they carry no field schema."""
    properties = schema.get("properties")
    assert isinstance(properties, dict)
    opaque: set[str] = set()
    for name, definition in properties.items():
        payload = definition if isinstance(definition, dict) else {}
        if payload.get("type") == "object" and "properties" not in payload:
            opaque.add(name)
        items = payload.get("items")
        if isinstance(items, dict) and items.get("type") == "object" and "properties" not in items:
            opaque.add(name)
    return opaque


def test_no_tool_exposes_an_untyped_object_parameter() -> None:
    """Free-form ``object`` parameters leave an MCP client guessing the payload shape."""
    for name, tool in mcp._tool_manager._tools.items():
        assert _opaque_properties(tool.parameters) == set(), name


def test_typed_request_parameters_publish_their_field_schema() -> None:
    routing = mcp._tool_manager._tools["propose_pcb_routing"].parameters
    assert routing["properties"]["request"]["$ref"] == "#/$defs/RoutingRequest"
    definition = routing["$defs"]["RoutingRequest"]["properties"]
    assert definition["preferred_layer"]["enum"] == ["F.Cu", "B.Cu"]
    assert definition["candidate_count"]["maximum"] == 3

    schematic = mcp._tool_manager._tools["prepare_schematic_change"].parameters
    operations = schematic["$defs"]["ChangeOperation"]["anyOf"]
    add_component = next(item for item in operations if item["title"] == "add_component")
    parameters = add_component["properties"]["parameters"]
    assert parameters["required"] == ["lib_id", "x", "y"]
    assert parameters["properties"]["lib_id"]["type"] == "string"
    assert parameters["properties"]["x"]["type"] == "number"


def test_boundary_validation_is_actionable_and_hides_pydantic_details() -> None:
    tool = mcp._tool_manager._tools["prepare_schematic_change"]
    with pytest.raises(ToolError) as captured:
        asyncio.run(
            tool.run(
                {
                    "session_id": "s",
                    "operations": [
                        {"kind": "add_component", "target": "U1", "payload": {"lib_id": "x"}}
                    ],
                }
            )
        )
    message = str(captured.value)
    assert "invalid_input:" in message
    assert "operations[].parameters" in message
    assert "pydantic.dev" not in message
    assert "2.13" not in message


def test_non_schematic_validation_error_omits_the_operations_hint() -> None:
    with pytest.raises(ValidationError) as raised:
        PcbPhaseRequest.model_validate({"routing_batches": []})

    message = server._validation_message(raised.value)

    assert "routing_batches" in message
    assert "operations[].parameters" not in message


def test_schematic_validation_error_keeps_the_operations_hint() -> None:
    tool = mcp._tool_manager._tools["prepare_schematic_change"]
    with pytest.raises(ToolError) as captured:
        asyncio.run(
            tool.run(
                {
                    "session_id": "s",
                    "operations": [
                        {
                            "kind": "add_component",
                            "target": "R1",
                            "lib_id": "Device:R",
                            "x": 1,
                            "y": 2,
                        }
                    ],
                }
            )
        )
    message = str(captured.value)
    assert "operations[].parameters" in message


def test_enumerated_string_parameters_replace_undocumented_magic_values() -> None:
    tools = mcp._tool_manager._tools
    assert tools["accept_schematic"].parameters["properties"]["change_kind"]["enum"] == [
        "project_creation",
        "schematic",
    ]
    assert tools["rollback_accepted_phase"].parameters["properties"]["phase"]["enum"] == [
        "project_creation",
        "schematic",
        "design_rules",
        "pcb",
    ]
    assert (
        "successful acceptance"
        in tools["rollback_accepted_phase"].parameters["properties"]["change_set_id"]["description"]
    )
    creation_schema = tools["prepare_project_creation"].parameters
    assert "request_id" in creation_schema["required"]
    assert creation_schema["properties"]["request_id"]["minLength"] == 8


def test_blocking_handlers_leave_the_event_loop_thread_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Long KiCad and router calls must not stall the stdio loop that carries them."""
    observed: dict[str, int] = {}

    def record(path: Path) -> Dump:
        observed["worker"] = threading.get_ident()
        return Dump({"path": str(path)})

    monkeypatch.setattr(server.projects, "open_project", record)

    async def drive() -> None:
        observed["loop"] = threading.get_ident()
        await server.open_project(str(tmp_path))

    asyncio.run(drive())
    assert observed["worker"] != observed["loop"]


def test_project_creation_status_bypasses_mutation_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_prepare(*args: object, **kwargs: object) -> Dump:
        started.set()
        assert release.wait(timeout=5)
        return Dump()

    monkeypatch.setattr(server.project_creation, "prepare", slow_prepare)
    monkeypatch.setattr(
        server.project_creation,
        "request_status",
        lambda request_id: {"request_id": request_id, "status": "in_progress"},
    )

    async def exercise() -> dict[str, object]:
        prepare = asyncio.create_task(
            server.prepare_project_creation(".", {"name": "bench"}, "creation-request-001")
        )
        await asyncio.to_thread(started.wait, 2)
        try:
            status = await asyncio.wait_for(
                server.get_project_creation_status("creation-request-001"), timeout=2
            )
        finally:
            release.set()
        await prepare
        return status

    assert asyncio.run(exercise())["status"] == "in_progress"


def test_structured_errors_reach_the_client_with_code_hint_and_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(session_id: str) -> Dump:
        raise CopperbrainError(
            ErrorCode.CONFLICT,
            "The reviewed phase preview has been superseded",
            actionable_hint="Prepare the phase again before accepting it.",
            details={"change_set_id": "c"},
        )

    monkeypatch.setattr(server.projects, "run_erc", refuse)
    with pytest.raises(ToolError) as failure:
        call(server.run_erc("s"))
    message = str(failure.value)
    assert "conflict:" in message
    assert "next step: Prepare the phase again before accepting it." in message
    assert '"change_set_id": "c"' in message


def test_aggregate_acceptance_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.project_creation, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.changes, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_rules, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_phase, "prepare", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_phase, "validate", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_phase, "apply", lambda *args, **kwargs: Dump())
    rolled_back = SimpleNamespace(
        id="c", session_id="old", status=SimpleNamespace(value="rolled_back")
    )
    monkeypatch.setattr(server.pcb_phase, "rollback", lambda *args, **kwargs: rolled_back)
    monkeypatch.setattr(
        server.projects,
        "get_session",
        lambda session_id: SimpleNamespace(id=session_id, root=Path("p")),
    )
    monkeypatch.setattr(server.projects, "open_project", lambda root: SimpleNamespace(id="fresh"))

    assert call(server.accept_schematic("c", "project_creation", True, True))["ok"]
    assert call(server.accept_schematic("c", "schematic", True, True, verbosity="full"))["ok"]
    assert call(server.accept_design_rules("c", True, True))["ok"]
    request = {"routing_batches": [{"nets": ["/SIG"]}]}
    assert call(server.prepare_pcb_acceptance("s", request))["ok"]
    assert call(server.validate_pcb_acceptance("c"))["ok"]
    assert call(server.accept_pcb("c", True, True))["ok"]
    rollback = call(server.rollback_accepted_phase("pcb", "c", True))
    assert rollback["status"] == "rolled_back"
    assert rollback["session_id"] == "fresh"


def test_every_acceptance_gate_requires_an_editor_attestation() -> None:
    for name in ("accept_schematic", "accept_design_rules", "accept_pcb"):
        schema = server.mcp._tool_manager._tools[name].parameters
        assert "editor_closed" in schema["required"], name


def test_resolve_asset_preserves_local_path_and_rejects_url_extension() -> None:
    assert _resolve_asset("relative/part.pdf", "datasheet") == Path("relative/part.pdf")
    with pytest.raises(CopperbrainError, match="unsupported extension"):
        _resolve_asset("https://lcsc.com/part.exe", "datasheet")


def test_project_transport_wrappers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(server, "detect_kicad_service", lambda: Dump({"detected": True}))
    monkeypatch.setattr(server.projects, "open_project", lambda path: Dump({"path": str(path)}))
    monkeypatch.setattr(server.projects, "summary", lambda session: Dump({"session": session}))
    monkeypatch.setattr(server.projects, "analyze", lambda session: {"session": session})
    monkeypatch.setattr(server.projects, "trace_net", lambda session, net: Dump({"net": net}))
    monkeypatch.setattr(server.projects, "run_erc", lambda session: Dump({"erc": True}))
    monkeypatch.setattr(server.projects, "run_drc", lambda session: Dump({"drc": True}))
    assert call(server.detect_kicad())["detected"]
    assert call(server.open_project(str(tmp_path)))["path"] == str(tmp_path)
    assert call(server.get_project_summary("s"))["session"] == "s"
    assert call(server.analyze_schematic("s"))["session"] == "s"
    assert call(server.trace_net("s", "VCC"))["net"] == "VCC"
    assert call(server.run_erc("s"))["erc"]
    assert call(server.run_drc("s"))["drc"]


def test_pcb_rule_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = PcbRuleSet(
        manufacturing=ManufacturingProfile(),
        classes=(
            NetClassRule(
                name="SIGNAL",
                clearance_mm=0.2,
                track_width_min_mm=0.2,
                track_width_preferred_mm=0.2,
                via_diameter_mm=0.6,
                via_drill_mm=0.3,
            ),
        ),
        assignments=(NetClassAssignment(net="/SIG", netclass="SIGNAL"),),
    )
    monkeypatch.setattr(server.pcb_rules, "analyze", lambda session: Dump({"analysis": True}))
    monkeypatch.setattr(server.pcb_rules, "propose", lambda *args: rules)
    monkeypatch.setattr(server.pcb_rules, "prepare", lambda *args: Dump())
    monkeypatch.setattr(
        server.pcb_rules,
        "validate",
        lambda change: (ValidationReport(valid=True), DrcReport(available=True)),
    )
    monkeypatch.setattr(server.pcb_rules, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_rules, "rollback", lambda *args, **kwargs: Dump())
    assert call(server.analyze_pcb_constraints("s"))["analysis"]
    serialized = call(server.propose_design_rules("s", {}, []))
    assert serialized["classes"][0]["name"] == "SIGNAL"
    assert call(server.prepare_pcb_rule_change("s", rules.model_dump(mode="json")))["ok"]
    assert call(server.validate_pcb_rule_change("c"))["validation"]["valid"]
    assert server.apply_pcb_rule_change("c", True, True)["ok"]
    assert server.rollback_pcb_rule_change("c", True, True)["ok"]


def test_pcb_design_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.pcb_design, "summary", lambda session: Dump({"summary": True}))
    monkeypatch.setattr(server.pcb_design, "inspect_net", lambda session, net: Dump({"net": net}))
    monkeypatch.setattr(
        server.pcb_design,
        "footprint",
        lambda session, reference: Dump({"reference": reference}),
    )
    monkeypatch.setattr(
        server.pcb_design, "analyze_placement", lambda session: Dump({"score": 100})
    )
    monkeypatch.setattr(server.pcb_design, "propose", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_design, "prepare", lambda *args: Dump())
    monkeypatch.setattr(
        server.pcb_design,
        "validate",
        lambda change: (ValidationReport(valid=True), DrcReport(available=True)),
    )
    monkeypatch.setattr(server.pcb_design, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_design, "rollback", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_design, "export_preview", lambda session: Path("preview.pdf"))
    monkeypatch.setattr(server.pcb_grounding, "prepare", lambda *args: Dump())
    monkeypatch.setattr(
        server.pcb_grounding,
        "validate",
        lambda change: (
            ValidationReport(valid=True),
            DrcReport(available=True),
            Dump({"complete": True}),
        ),
    )
    monkeypatch.setattr(server.pcb_grounding, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_grounding, "rollback", lambda *args, **kwargs: Dump())
    assert call(server.get_pcb_summary("s"))["summary"]
    assert call(server.inspect_pcb_net("s", "GND"))["net"] == "GND"
    assert call(server.get_footprint_placement("s", "R1"))["reference"] == "R1"
    assert call(server.analyze_placement("s"))["score"] == 100
    request = {
        "references": ["R1"],
        "region": {"min_x_mm": 0, "min_y_mm": 0, "max_x_mm": 10, "max_y_mm": 10},
    }
    assert call(server.propose_component_placement("s", request))["ok"]
    operation = {"reference": "R1", "x_mm": 5, "y_mm": 5}
    assert server.prepare_placement_change("s", [operation])["ok"]
    assert server.validate_placement_change("c")["validation"]["valid"]
    assert server.apply_placement_change("c", True, True)["ok"]
    assert server.rollback_placement_change("c", True, True)["ok"]
    assert server.grounding_pcb("s", {"allow_vias": True})["ok"]
    assert server.validate_grounding_pcb("c")["grounding_analysis"]["complete"]
    assert server.apply_grounding_pcb("c", True, True)["ok"]
    assert server.rollback_grounding_pcb("c", True, True)["ok"]
    assert server.export_pcb_preview("s")["preview_pdf"] == "preview.pdf"


def test_pcb_layout_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.pcb_layout, "prepare", lambda *args: Dump())
    monkeypatch.setattr(
        server.pcb_layout,
        "validate",
        lambda change: (
            ValidationReport(valid=True),
            Dump({"available": True}),
            DrcReport(available=True),
            Dump({"score": 100}),
        ),
    )
    monkeypatch.setattr(server.pcb_layout, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_layout, "rollback", lambda *args, **kwargs: Dump())
    plan = {
        "outline": {"width_mm": 20, "height_mm": 10},
        "placements": [{"reference": "R1", "x_mm": 85, "y_mm": 85}],
    }
    assert server.prepare_pcb_layout_change("s", plan)["ok"]
    assert server.validate_pcb_layout_change("c")["validation"]["valid"]
    assert server.apply_pcb_layout_change("c", True, True)["ok"]
    assert server.rollback_pcb_layout_change("c", True, True)["ok"]


def test_pcb_routing_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server.pcb_routing,
        "backend_status",
        lambda *args: Dump({"available": True}),
    )
    monkeypatch.setattr(server.pcb_routing, "metrics_for_run", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_routing, "analyze", lambda *args: Dump({"complete": False}))
    monkeypatch.setattr(server.pcb_routing, "propose", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_routing, "prepare", lambda *args: Dump())
    monkeypatch.setattr(
        server.pcb_routing,
        "validate",
        lambda change: (
            ValidationReport(valid=True),
            DrcReport(available=True),
            Dump({"complete": True}),
        ),
    )
    monkeypatch.setattr(server.pcb_routing, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_routing, "rollback", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_routing, "restore_snapshot", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_routing, "review", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_finalization, "assess", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_finalization, "prepare", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_finalization, "validate", lambda *args: Dump())
    monkeypatch.setattr(server.pcb_finalization, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.pcb_finalization, "report", lambda *args: Dump())
    assert call(server.get_routing_backend_status())["available"]
    assert call(server.get_connectivity_metrics("a" * 32))["ok"]
    assert not call(server.analyze_unrouted_nets("s"))["complete"]
    request = {"nets": ["GND"], "default_track_width_mm": 0.25}
    assert call(server.propose_pcb_routing("s", request))["ok"]
    plan = {
        "session_id": "s",
        "request": request,
        "segments": [
            {
                "net": "GND",
                "start_x_mm": 1,
                "start_y_mm": 1,
                "end_x_mm": 2,
                "end_y_mm": 1,
                "width_mm": 0.25,
            }
        ],
        "target_nets": ["GND"],
        "analysis_before": {
            "session_id": "s",
            "complete": False,
            "net_count": 1,
            "routed_net_count": 0,
            "unrouted_net_count": 1,
            "unrouted_connection_count": 1,
        },
        "predicted_complete": True,
    }
    assert server.prepare_routing_change("s", plan)["ok"]
    assert server.validate_routing_change("c")["validation"]["valid"]
    assert server.apply_routing_change("c", True, True)["ok"]
    assert server.rollback_routing_change("c", True, True)["ok"]
    assert server.restore_routing_snapshot("s", "a" * 32, True, True)["ok"]
    assert server.get_routing_change_summary("c")["ok"]
    assert call(server.assess_pcb_readiness("s"))["ok"]
    assert server.prepare_pcb_finalization("s", request)["ok"]
    assert server.validate_pcb_finalization("c")["ok"]
    assert server.apply_pcb_finalization("c", True, True)["ok"]
    assert server.get_pcb_finalization_report("c")["ok"]


def test_sourcing_transport_wrappers(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = part()
    monkeypatch.setattr(server.sourcing, "search", lambda *args, **kwargs: (candidate,))
    monkeypatch.setattr(server.sourcing, "details", lambda lcsc: candidate)
    monkeypatch.setattr(
        server.sourcing,
        "compare",
        lambda *args, **kwargs: ({"lcsc": "C1", "score": 1},),
    )
    monkeypatch.setattr(server.sourcing, "alternatives", lambda *args, **kwargs: (part("C2"),))
    serialized = candidate.model_dump(mode="json")
    assert call(server.search_components("buck", {}, 10))[0]["lcsc"] == "C1"
    assert call(server.get_component_details("C1"))["mpn"] == "M1"
    assert call(server.compare_components([serialized], {}, 10))[0]["score"] == 1
    assert call(server.find_alternatives("C1", {}, 10))[0]["lcsc"] == "C2"
    assert call(server.estimate_component_cost("C1", 10))["component_cost"] == 1


def test_asset_and_change_transport_wrappers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(server.projects, "get_session", lambda session_id: session)
    monkeypatch.setattr(
        server.assets, "import_bundle", lambda root, bundle: Dump({"lcsc": bundle.lcsc})
    )
    assert (
        call(server.import_component_assets("s", "C1", "CB", "a.kicad_sym", "a.kicad_mod"))["lcsc"]
        == "C1"
    )
    monkeypatch.setattr(server.changes, "prepare", lambda session_id, operations: Dump())
    monkeypatch.setattr(server.changes, "validate", lambda change_id: Dump())
    monkeypatch.setattr(server.changes, "apply", lambda *args, **kwargs: Dump())
    monkeypatch.setattr(server.changes, "rollback", lambda *args, **kwargs: Dump())
    operation = {
        "kind": "label",
        "target": "VCC",
        "parameters": {"text": "VCC", "x": 1, "y": 2},
    }
    assert call(server.prepare_schematic_change("s", [operation], "full"))["ok"]
    assert call(server.validate_change("c", "full"))["ok"]
    assert server.apply_change("c", True, True)["ok"]
    assert server.rollback_change("c", True, True)["ok"]


def test_schematic_summary_does_not_echo_large_operation_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = ValidationReport(valid=True)
    change = SimpleNamespace(
        id="change-1",
        session_id="session-1",
        status=SimpleNamespace(value="validated"),
        validation_report=report,
        readability_report=None,
        preview_directory=Path("preview"),
        operations=tuple(range(500)),
        affected_files=(Path("board.kicad_sch"),),
        semantic_diff=tuple(f"change {index}" for index in range(500)),
        risks=("review ERC",),
    )
    monkeypatch.setattr(server.changes, "prepare", lambda session_id, operations: change)
    operation = {
        "kind": "label",
        "target": "VCC",
        "parameters": {"text": "VCC", "x": 1, "y": 2},
    }

    result = call(server.prepare_schematic_change("s", [operation]))

    assert result["change_set_id"] == "change-1"
    assert result["operation_count"] == 500
    assert "operations" not in result
    assert "semantic_diff" not in result


def test_schematic_details_are_bounded_and_paginated(monkeypatch: pytest.MonkeyPatch) -> None:
    operations = tuple(
        SimpleNamespace(model_dump=lambda mode, index=index: {"index": index})
        for index in range(125)
    )
    change = SimpleNamespace(
        id="change-1",
        operations=operations,
        semantic_diff=(),
        validation_report=ValidationReport(valid=True),
    )
    monkeypatch.setattr(server.changes, "get_change_set", lambda change_set_id: change)

    result = call(server.get_schematic_change_details("change-1", "operations", 120, 20))

    assert result["total"] == 125
    assert len(result["items"]) == 5
    assert result["next_offset"] is None


def test_bom_transport_wrappers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    line = BomLine(
        references=("R1",),
        quantity_per_board=1,
        value="10k",
        lcsc="C1",
        unit_prices={10: 0.1},
        stock=100,
    )
    monkeypatch.setattr(server, "_bom_with_catalog", lambda session, quantities: ((line,), ()))
    monkeypatch.setattr(
        server.projects,
        "get_session",
        lambda session: type("Session", (), {"root": tmp_path})(),
    )
    monkeypatch.setattr(
        server,
        "export_bom",
        lambda lines, destination, output_format: destination,
    )
    result = call(server.generate_bom("s", "json", "bom.json"))
    assert result["exported"] == [str(tmp_path / "copperbrain-output" / "bom" / "bom.json")]
    assert result["catalog_failures"] == []
    costs = call(server.estimate_bom_cost("s", [10, 10]))
    assert costs["estimates"][0]["component_cost"] == 1
    assert costs["catalog_failures"] == []

    monkeypatch.setattr(server.projects, "summary", lambda session: Dump())
    monkeypatch.setattr(server, "generate_bom_lines", lambda summary: (line,))
    monkeypatch.setattr(server.sourcing, "alternatives", lambda *args, **kwargs: (part("C2"),))
    report = call(server.suggest_bom_substitutions("s", RequirementSet().model_dump(), 10))
    assert report["suggestions"][0]["alternatives"][0]["lcsc"] == "C2"
    assert report["truncated"] is False
    assert report["sourced_line_count"] == 1


def _bom_line(lcsc: str, reference: str) -> BomLine:
    return BomLine(references=(reference,), quantity_per_board=1, value="10k", lcsc=lcsc)


def test_unresolved_catalog_identifiers_are_reported_instead_of_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unpriced BOM line has to say why its identifier could not be resolved."""
    lines = (_bom_line("C1", "R1"), _bom_line("C1", "R2"), _bom_line("C2", "R3"))
    monkeypatch.setattr(server.projects, "summary", lambda session: Dump())
    monkeypatch.setattr(server, "generate_bom_lines", lambda summary: lines)

    attempts: list[str] = []

    def details(lcsc: str) -> ComponentCandidate:
        attempts.append(lcsc)
        if lcsc == "C1":
            raise CopperbrainError(
                ErrorCode.NOT_FOUND,
                "Component was not found in the catalog",
                actionable_hint="Verify the LCSC identifier.",
            )
        return part(lcsc)

    monkeypatch.setattr(server.sourcing, "details", details)
    enriched, failures = server._bom_with_catalog("s", (1,))

    assert attempts == ["C1", "C2"]
    assert len(failures) == 1
    assert failures[0].startswith("C1: not_found: Component was not found in the catalog")
    assert "next step: Verify the LCSC identifier." in failures[0]
    assert enriched[0].stock is None
    assert enriched[2].stock == 100


def test_bom_substitutions_are_bounded_and_survive_one_refused_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long BOM must not turn into an unbounded run of catalog searches."""
    lines = tuple(_bom_line(f"C{index}", f"R{index}") for index in range(5))
    monkeypatch.setattr(server.projects, "summary", lambda session: Dump())
    monkeypatch.setattr(server, "generate_bom_lines", lambda summary: lines)

    searched: list[str] = []

    def alternatives(
        lcsc: str, requirements: object, *, quantity: int
    ) -> tuple[ComponentCandidate, ...]:
        searched.append(lcsc)
        if lcsc == "C1":
            raise CopperbrainError(ErrorCode.NETWORK_ERROR, "Catalog search failed")
        return (part("C99"),)

    monkeypatch.setattr(server.sourcing, "alternatives", alternatives)
    report = call(server.suggest_bom_substitutions("s", {}, 10, 3))

    assert searched == ["C0", "C1", "C2"]
    assert report["examined_line_count"] == 3
    assert report["sourced_line_count"] == 5
    assert report["truncated"] is True
    assert [item["source_lcsc"] for item in report["suggestions"]] == ["C0", "C2"]
    assert report["catalog_failures"] == ["C1: network_error: Catalog search failed"]


def test_a_truncated_asset_cache_entry_is_downloaded_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        server, "settings", server.settings.model_copy(update={"cache_dir": tmp_path})
    )
    url = "https://lcsc.com/part.pdf"
    cached = tmp_path / "downloads" / f"{hashlib.sha256(url.encode()).hexdigest()}.pdf"
    cached.parent.mkdir(parents=True)
    cached.touch()

    downloaded: list[str] = []

    def download(value: str, destination: Path, *, allowed_content_types: tuple[str, ...]) -> Path:
        downloaded.append(value)
        destination.write_bytes(b"%PDF-1.4")
        return destination

    monkeypatch.setattr(server.downloads, "download", download)
    assert _resolve_asset(url, "datasheet") == cached
    assert downloaded == [url]

    assert _resolve_asset(url, "datasheet") == cached
    assert downloaded == [url]


def test_pcb_acceptance_documents_the_layout_stage() -> None:
    tool = mcp._tool_manager._tools["prepare_pcb_acceptance"]
    description = tool.description or ""

    assert "layout" in description
    assert "footprint" in description
