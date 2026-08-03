"""Readability regression tests on a private copy of the BLDC benchmark schematic."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from copperbrain.adapters.schematic_api import SchematicApiAdapter
from copperbrain.adapters.schematic_readability import analyze_schematic_readability
from copperbrain.models import ComponentCandidate
from copperbrain.services.reference_design import bldc_schematic_readability_operations


def test_label_only_schematic_uses_label_based_readability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schematic_file = tmp_path / "labels.kicad_sch"
    schematic_file.write_text("fixture", encoding="utf-8")
    pins = (SimpleNamespace(x=0.0, y=0.0), SimpleNamespace(x=20.0, y=20.0))
    labels = tuple(
        SimpleNamespace(
            position=position,
            text=f"NET{index}",
            size=1.27,
            rotation=0,
        )
        for index, position in enumerate(pins)
    )
    definition = SimpleNamespace(list_pins=lambda: ({"number": "1"}, {"number": "2"}))
    component = SimpleNamespace(
        reference="U1",
        position=SimpleNamespace(x=10.0, y=10.0),
        get_symbol_definition=lambda: definition,
    )
    schematic = SimpleNamespace(
        components=SimpleNamespace(all=lambda: (component,)),
        labels=labels,
        wires=(),
        get_component_pin_position=lambda reference, pin: pins[int(pin) - 1],
    )
    monkeypatch.setattr(
        "copperbrain.adapters.schematic_readability.kicad_sch_api.load_schematic",
        lambda path: schematic,
    )

    report = analyze_schematic_readability(schematic_file)

    assert report.mode == "label_based"
    assert report.applicable
    assert report.valid
    assert report.readability_score == 100
    assert report.labels_directly_on_pins == 2
    assert any("intentional" in message for message in report.messages)


def _driver() -> ComponentCandidate:
    return ComponentCandidate(
        lcsc="UNSOURCED",
        mpn="DRV8311SRRWR",
        manufacturer="Texas Instruments",
        description="Three-phase BLDC driver with integrated FETs and SPI",
        package="WQFN-24",
        source="Texas Instruments",
    )


def test_bldc_readability_plan_improves_a_private_benchmark_copy(
    tmp_path: Path, bldc_benchmark_schematic: Path
) -> None:
    benchmark = bldc_benchmark_schematic
    source_bytes = benchmark.read_bytes()
    temporary = tmp_path / benchmark.name
    temporary.write_bytes(source_bytes)

    baseline = analyze_schematic_readability(benchmark)
    operations = bldc_schematic_readability_operations(_driver())
    SchematicApiAdapter().apply(temporary, operations)
    improved = analyze_schematic_readability(temporary)

    assert baseline.labels_directly_on_pins == 99
    assert not baseline.valid
    assert len(operations) == 127
    assert improved.valid
    assert improved.readability_score == 100
    assert improved.labels_directly_on_pins == 0
    assert improved.labels_without_wire_connection == 0
    assert improved.duplicate_label_positions == 0
    assert improved.label_overlap_count == 0
    assert improved.wire_count == 98
    assert improved.occupied_width_mm > baseline.occupied_width_mm
    assert improved.occupied_height_mm > baseline.occupied_height_mm
    assert benchmark.read_bytes() == source_bytes
