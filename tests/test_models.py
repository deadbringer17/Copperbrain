from datetime import UTC, datetime

import pytest
from pydantic import TypeAdapter, ValidationError

from copperbrain.models import (
    ChangeOperation,
    ComponentCandidate,
    ConnectivityMetricRecord,
    GroundDomainRequest,
    GroundingRequest,
    ManufacturingProfile,
    NetClassAssignment,
    NetClassRule,
    PcbBounds,
    PcbLayoutPlan,
    PcbRuleSet,
    PlacementOperation,
    PlacementRequest,
    PriceBreak,
    ProjectCreationSpec,
    RectangularBoardOutline,
    utc_now,
)


def test_change_operation_enforces_kind_specific_parameters() -> None:
    operation = ChangeOperation(
        kind="add_component",
        target="U1",
        parameters={"lib_id": "Device:R", "x": 10, "y": 20},
    )
    assert operation.parameters["lib_id"] == "Device:R"
    with pytest.raises(ValidationError, match="accepted fields"):
        ChangeOperation(
            kind="add_component",
            target="U1",
            parameters={"lib_id": "Device:R", "x": 10, "y": 20, "payload": "bad"},
        )
    with pytest.raises(ValidationError, match="missing x, y"):
        ChangeOperation(kind="add_component", target="U1", parameters={"lib_id": "Device:R"})


@pytest.mark.parametrize(
    "parameters",
    [
        {"text": "VCC", "reference": "U1", "pin": "1", "x": 10.0, "y": 10.0},
        {"text": "VCC"},
    ],
)
def test_label_rejects_ambiguous_or_incomplete_parameters(parameters: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChangeOperation(kind="label", target="sheet", parameters=parameters)


def test_connect_rejects_mixed_variants() -> None:
    with pytest.raises(ValidationError, match="mixed variants"):
        ChangeOperation(
            kind="connect",
            target="sheet",
            parameters={"x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0, "reference": "U1", "pin": "1"},
        )


def test_connect_multi_match_raises_distinct_message() -> None:
    with pytest.raises(ValidationError, match="match more than one variant"):
        ChangeOperation(
            kind="connect",
            target="sheet",
            parameters={
                "from_reference": "U1",
                "from_pin": "1",
                "to_reference": "U2",
                "to_pin": "2",
                "reference": "U3",
                "pin": "3",
                "x": 1.0,
                "y": 2.0,
            },
        )


@pytest.mark.parametrize(
    "parameters",
    [
        {"from_reference": "U1", "from_pin": "1", "to_reference": "U2", "to_pin": "2"},
        {"reference": "U1", "pin": "1", "x": 10.0, "y": 10.0},
        {"x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0},
    ],
)
def test_connect_accepts_each_single_variant(parameters: dict[str, object]) -> None:
    assert ChangeOperation(kind="connect", target="sheet", parameters=parameters)


def test_operation_schema_uses_anyof_and_self_describes_parameters() -> None:
    schema = TypeAdapter(ChangeOperation).json_schema()

    assert "anyOf" in schema
    assert "oneOf" not in schema
    description = schema["properties"]["parameters"]["description"]
    for kind in ChangeOperation.PARAMETER_CONTRACTS:
        assert kind in description
    assert "lib_id" in description
    assert "stub_length_mm" in description
    for paper_size in ChangeOperation.PAPER_SIZES:
        assert paper_size in description
    assert "> 0" in description


def test_operation_schema_documents_target_per_kind() -> None:
    schema = TypeAdapter(ChangeOperation).json_schema()

    description = schema["properties"]["target"]["description"]
    assert "set_paper_size" in description
    assert "ignored" in description.casefold()
    entries = description.removeprefix("Per kind — ").split(" | ")
    assert len(entries) == len(ChangeOperation.TARGET_CONTRACTS)
    for kind in ChangeOperation.TARGET_CONTRACTS:
        assert any(entry.startswith(f"{kind}: ") for entry in entries)


def test_utc_now_is_timezone_aware() -> None:
    assert utc_now().tzinfo is UTC


def test_candidate_accepts_sorted_unique_price_breaks() -> None:
    candidate = ComponentCandidate(
        lcsc="C1",
        mpn="MPN",
        manufacturer="Maker",
        description="Part",
        package="SOT-23",
        price_breaks=(
            PriceBreak(quantity=1, unit_price=0.2),
            PriceBreak(quantity=10, unit_price=0.1),
        ),
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert candidate.price_breaks[1].quantity == 10


@pytest.mark.parametrize(
    "breaks",
    [
        (PriceBreak(quantity=10, unit_price=0.1), PriceBreak(quantity=1, unit_price=0.2)),
        (PriceBreak(quantity=1, unit_price=0.2), PriceBreak(quantity=1, unit_price=0.1)),
    ],
)
def test_candidate_rejects_unsorted_or_duplicate_price_breaks(
    breaks: tuple[PriceBreak, PriceBreak],
) -> None:
    with pytest.raises(ValidationError, match="unique, ascending"):
        ComponentCandidate(
            lcsc="C1",
            mpn="MPN",
            manufacturer="Maker",
            description="Part",
            package="SOT-23",
            price_breaks=breaks,
        )


def test_pcb_rule_set_rejects_ambiguous_assignments() -> None:
    rule = NetClassRule(
        name="SIGNAL",
        clearance_mm=0.2,
        track_width_min_mm=0.2,
        track_width_preferred_mm=0.2,
        via_diameter_mm=0.6,
        via_drill_mm=0.3,
    )
    with pytest.raises(ValidationError, match="assigned only once"):
        PcbRuleSet(
            manufacturing=ManufacturingProfile(),
            classes=(rule,),
            assignments=(
                NetClassAssignment(net="/A", netclass="SIGNAL"),
                NetClassAssignment(net="/A", netclass="SIGNAL"),
            ),
        )


def test_placement_contracts_reject_invalid_regions_and_duplicate_references() -> None:
    with pytest.raises(ValidationError, match="positive area"):
        PcbBounds(min_x_mm=1, min_y_mm=1, max_x_mm=1, max_y_mm=2)
    with pytest.raises(ValidationError, match="unique"):
        PlacementRequest(references=("R1", "R1"))
    assert (
        PlacementRequest(references=("U1",), strategy="routing_coherent").strategy
        == "routing_coherent"
    )


def test_grounding_request_rejects_unsafe_vias_and_duplicate_layers() -> None:
    with pytest.raises(ValidationError, match="drill"):
        GroundingRequest(via_diameter_mm=0.3, via_drill_mm=0.3)
    with pytest.raises(ValidationError, match="unique"):
        GroundingRequest(layers=("F.Cu", "F.Cu"))
    with pytest.raises(ValidationError, match="copper layer"):
        GroundingRequest(layers=("F.SilkS",))
    with pytest.raises(ValidationError, match="mutually exclusive"):
        GroundingRequest(
            net_name="GND",
            domains=(GroundDomainRequest(net_name="PGND"),),
        )
    with pytest.raises(ValidationError, match="must not overlap"):
        GroundingRequest(
            copper_layers=4,
            domains=(
                GroundDomainRequest(net_name="GND", layers=("B.Cu",)),
                GroundDomainRequest(net_name="PGND", layers=("B.Cu",)),
            ),
        )
    assert GroundingRequest().copper_layers == 2
    with pytest.raises(ValidationError, match="inner copper"):
        GroundingRequest(layers=("In1.Cu",))
    with pytest.raises(ValidationError, match="bridge references"):
        GroundingRequest(bridge_references=("R0", "R0"))


def test_layout_plan_rejects_duplicate_component_references() -> None:
    with pytest.raises(ValidationError, match="unique references"):
        PcbLayoutPlan(
            outline=RectangularBoardOutline(width_mm=20, height_mm=10),
            placements=(
                PlacementOperation(reference="R1", x_mm=1, y_mm=1),
                PlacementOperation(reference="R1", x_mm=2, y_mm=2),
            ),
        )


def test_project_creation_spec_rejects_paths_and_unsupported_layers() -> None:
    assert ProjectCreationSpec(name="bench").copper_layers == 2
    with pytest.raises(ValidationError):
        ProjectCreationSpec(name="../unsafe")
    with pytest.raises(ValidationError):
        ProjectCreationSpec(name="bench", copper_layers=6)


def test_connectivity_metrics_migrate_legacy_router_fields() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    record = ConnectivityMetricRecord.model_validate(
        {
            "schema_version": 4,
            "run_id": "a" * 32,
            "phase": "candidate",
            "outcome": "success",
            "started_at": now,
            "finished_at": now,
            "duration_seconds": 1,
            "project_fingerprint": "b" * 64,
            "backend": "legacy",
            "strategy": "prioritized_single_thread",
            "baseline_open_connection_count": 2,
            "freerouting_pass_metrics": [{"pass_number": 1, "board_unrouted_count": 1}],
            "freerouting_normalization_count": 3,
        }
    )

    assert record.strategy == "original"
    assert record.routing_pass_metrics[0].board_unrouted_count == 1
    assert record.normalization_count == 3
    assert "freerouting_pass_metrics" not in record.model_dump()
