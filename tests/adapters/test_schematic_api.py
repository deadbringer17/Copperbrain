import shutil
from pathlib import Path
from types import SimpleNamespace

import kicad_sch_api
import pytest
from pydantic import ValidationError
from sexpdata import Symbol

from copperbrain.adapters import schematic_api
from copperbrain.adapters.schematic_api import (
    SchematicApiAdapter,
    _number,
    _remove_private_library_properties,
    _string,
)
from copperbrain.errors import CopperbrainError
from copperbrain.models import ChangeOperation

FIXTURE = Path(__file__).parents[1] / "fixtures" / "kicad10_minimal" / "demo.kicad_sch"


def test_operation_parameter_helpers() -> None:
    assert _number({"x": 1}, "x") == 1.0
    assert _string({"name": "LCSC"}, "name") == "LCSC"
    with pytest.raises(CopperbrainError):
        _number({"x": True}, "x")
    with pytest.raises(CopperbrainError):
        _string({}, "name")


def test_validate_rejects_non_schematic(tmp_path: Path) -> None:
    path = tmp_path / "bad.kicad_sch"
    path.write_text("bad", encoding="utf-8")
    report = SchematicApiAdapter().validate(path)
    assert not report.valid


def test_private_library_property_workaround_preserves_public_properties(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    symbol = SimpleNamespace(
        raw_kicad_data=[
            Symbol("symbol"),
            "DRV8311S",
            [Symbol("property"), Symbol("private"), "KLC_NOTE", "documentation"],
            [Symbol("property"), "Reference", "U"],
        ],
        property_positions={"private": (0, 0, 0), "Reference": (1, 1, 0)},
    )
    cache = SimpleNamespace(get_symbol=lambda lib_id: symbol)
    monkeypatch.setattr(schematic_api, "get_symbol_cache", lambda: cache)

    _remove_private_library_properties("Driver_Motor:DRV8311S")

    assert symbol.raw_kicad_data == [
        Symbol("symbol"),
        "DRV8311S",
        [Symbol("property"), "Reference", "U"],
    ]
    assert symbol.property_positions == {"Reference": (1, 1, 0)}


def test_update_property_replaces_existing_standard_footprint(tmp_path: Path) -> None:
    schematic = tmp_path / "demo.kicad_sch"
    shutil.copy2(FIXTURE, schematic)
    footprint = "TerminalBlock_Phoenix:TerminalBlock_Phoenix_MKDS-3-2-5.08"

    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="update_property",
                target="J1",
                parameters={
                    "name": "Footprint",
                    "value": footprint,
                    "hidden": True,
                },
            ),
        ),
    )

    reloaded = kicad_sch_api.load_schematic(str(schematic))
    assert reloaded.components.get("J1").footprint == footprint
    assert footprint in schematic.read_text(encoding="utf-8-sig")


def test_set_paper_size_accepts_allowlisted_size(tmp_path: Path) -> None:
    schematic = tmp_path / "paper.kicad_sch"
    created = kicad_sch_api.create_schematic("paper")
    created.save(schematic)

    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="set_paper_size",
                target="schematic",
                parameters={"paper": "A3"},
            ),
        ),
    )

    assert '(paper "A3")' in schematic.read_text(encoding="utf-8-sig")


def test_set_paper_size_rejects_non_allowlisted_size() -> None:
    with pytest.raises(ValidationError, match="paper must be"):
        ChangeOperation(
            kind="set_paper_size",
            target="schematic",
            parameters={"paper": "custom"},
        )


def test_relayout_pin_labels_extend_away_from_opposite_passive_pins(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    schematic = tmp_path / "passive.kicad_sch"
    kicad_sch_api.create_schematic("passive").save(schematic)
    operations = [
        ChangeOperation(
            kind="add_component",
            target="C1",
            parameters={"lib_id": "Device:C", "value": "1uF", "x": 100, "y": 100},
        )
    ]
    for pin, net in (("1", "VIN"), ("2", "GND")):
        operations.extend(
            (
                ChangeOperation(
                    kind="label",
                    target=f"{net}:C1.{pin}",
                    parameters={"text": net, "reference": "C1", "pin": pin},
                ),
                ChangeOperation(
                    kind="relayout_pin_label",
                    target=f"{net}:C1.{pin}",
                    parameters={
                        "text": net,
                        "reference": "C1",
                        "pin": pin,
                        "stub_length_mm": 10.16,
                    },
                ),
            )
        )

    SchematicApiAdapter().apply(schematic, tuple(operations))

    reloaded = kicad_sch_api.load_schematic(str(schematic))
    component = reloaded.components.get("C1")
    assert component is not None
    label_y = {str(label.text): label.position.y for label in reloaded.labels}
    assert label_y["VIN"] < component.position.y
    assert label_y["GND"] > component.position.y


def test_relayout_pin_labels_follow_pin_orientation_on_tall_connectors(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    """Labels on side pins must extend sideways, not stack along the connector column."""
    schematic = tmp_path / "connector.kicad_sch"
    kicad_sch_api.create_schematic("connector").save(schematic)
    operations = [
        ChangeOperation(
            kind="add_component",
            target="J1",
            parameters={"lib_id": "Connector_Generic:Conn_01x10", "x": 100, "y": 100},
        )
    ]
    pins = ("1", "5", "10")
    for pin in pins:
        net = f"NET_{pin}"
        operations.extend(
            (
                ChangeOperation(
                    kind="label",
                    target=f"{net}:J1.{pin}",
                    parameters={"text": net, "reference": "J1", "pin": pin},
                ),
                ChangeOperation(
                    kind="relayout_pin_label",
                    target=f"{net}:J1.{pin}",
                    parameters={
                        "text": net,
                        "reference": "J1",
                        "pin": pin,
                        "stub_length_mm": 10.16,
                    },
                ),
            )
        )

    SchematicApiAdapter().apply(schematic, tuple(operations))

    reloaded = kicad_sch_api.load_schematic(str(schematic))
    labels = {str(label.text): label for label in reloaded.labels}
    for pin in pins:
        pin_position = reloaded.get_component_pin_position("J1", pin)
        assert pin_position is not None
        label = labels[f"NET_{pin}"]
        assert label.position.y == pytest.approx(pin_position.y)
        assert abs(label.position.x - pin_position.x) == pytest.approx(10.16)


def test_failed_operation_reports_its_batch_position(tmp_path: Path) -> None:
    schematic = tmp_path / "demo.kicad_sch"
    kicad_sch_api.create_schematic("demo").save(schematic)
    operations = (
        ChangeOperation(kind="set_paper_size", target="sheet", parameters={"paper": "A3"}),
        ChangeOperation(
            kind="update_property",
            target="R404",
            parameters={"name": "Value", "value": "10k"},
        ),
    )

    with pytest.raises(CopperbrainError) as failure:
        SchematicApiAdapter().apply(schematic, operations)

    assert failure.value.error.details["operation_index"] == 1
    assert failure.value.error.details["operation_kind"] == "update_property"


GLOBAL_LABEL_UUID = "11111111-2222-3333-4444-555555555555"


def _capacitor_with_labels(tmp_path: Path, name: str) -> Path:
    """A capacitor carrying a local label on pin 1 and pin 2 sitting free."""
    schematic = tmp_path / f"{name}.kicad_sch"
    kicad_sch_api.create_schematic(name).save(schematic)
    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="add_component",
                target="C1",
                parameters={"lib_id": "Device:C", "value": "1uF", "x": 100, "y": 100},
            ),
            ChangeOperation(
                kind="label",
                target="",
                parameters={"text": "VIN", "reference": "C1", "pin": "1"},
            ),
        ),
    )
    return schematic


def _inject_global_label(schematic: Path, text: str, reference: str, pin: str) -> None:
    """Write a global label straight into the source: the parser cannot create one."""
    position = kicad_sch_api.load_schematic(str(schematic)).get_component_pin_position(
        reference, pin
    )
    assert position is not None
    block = (
        f'\t(global_label "{text}"\n'
        "\t\t(shape input)\n"
        f"\t\t(at {position.x} {position.y} 0)\n"
        "\t\t(effects\n\t\t\t(font\n\t\t\t\t(size 1.27 1.27)\n\t\t\t)\n"
        "\t\t\t(justify left)\n\t\t)\n"
        f'\t\t(uuid "{GLOBAL_LABEL_UUID}")\n'
        '\t\t(property "Intersheetrefs" "${INTERSHEET_REFS}"\n'
        f"\t\t\t(at {position.x + 7.7} {position.y} 0)\n"
        "\t\t\t(hide yes)\n\t\t)\n"
        "\t)\n"
    )
    source = schematic.read_text(encoding="utf-8")
    closing = source.rfind(")")
    schematic.write_text(source[:closing] + block + source[closing:], encoding="utf-8")


def test_remove_label_drops_a_local_label_from_its_pin(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    schematic = _capacitor_with_labels(tmp_path, "removal")

    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="remove_label",
                target="",
                parameters={"reference": "C1", "pin": "1"},
            ),
        ),
    )

    assert not kicad_sch_api.load_schematic(str(schematic)).labels


def test_remove_label_drops_a_global_label_instead_of_re_injecting_it(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    # The parser cannot model a global label, so preservation would restore a naive removal.
    schematic = _capacitor_with_labels(tmp_path, "global_removal")
    _inject_global_label(schematic, "VBUS", "C1", "2")

    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="remove_label",
                target="",
                parameters={"reference": "C1", "pin": "2"},
            ),
        ),
    )

    source = schematic.read_text(encoding="utf-8")
    assert "VBUS" not in source
    assert "global_label" not in source
    # The untouched local label must survive the round-trip.
    assert "VIN" in source


def test_move_label_relocates_a_global_label_keeping_its_kind_and_uuid(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    schematic = _capacitor_with_labels(tmp_path, "global_move")
    _inject_global_label(schematic, "VBUS", "C1", "2")
    loaded = kicad_sch_api.load_schematic(str(schematic))
    origin = loaded.get_component_pin_position("C1", "2")
    destination = loaded.get_component_pin_position("C1", "1")
    assert origin is not None and destination is not None

    SchematicApiAdapter().apply(
        schematic,
        (
            ChangeOperation(
                kind="remove_label",
                target="",
                parameters={"reference": "C1", "pin": "1"},
            ),
            ChangeOperation(
                kind="move_label",
                target="",
                parameters={
                    "reference": "C1",
                    "pin": "2",
                    "to_reference": "C1",
                    "to_pin": "1",
                },
            ),
        ),
    )

    source = schematic.read_text(encoding="utf-8")
    assert source.count("(global_label") == 1
    assert GLOBAL_LABEL_UUID in source
    assert f"(at {destination.x:g} {destination.y:g}" in source
    assert f"(at {origin.x:g} {origin.y:g} 0)" not in source


def test_move_label_refuses_a_destination_pin_that_already_has_one(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    schematic = _capacitor_with_labels(tmp_path, "occupied")
    _inject_global_label(schematic, "VBUS", "C1", "2")

    with pytest.raises(CopperbrainError) as failure:
        SchematicApiAdapter().apply(
            schematic,
            (
                ChangeOperation(
                    kind="move_label",
                    target="",
                    parameters={
                        "reference": "C1",
                        "pin": "2",
                        "to_reference": "C1",
                        "to_pin": "1",
                    },
                ),
            ),
        )

    assert failure.value.error.details["texts"] == ["VIN"]


def test_remove_label_reports_a_pin_that_carries_no_label(
    tmp_path: Path, kicad_symbol_libraries: None
) -> None:
    schematic = _capacitor_with_labels(tmp_path, "bare")

    with pytest.raises(CopperbrainError) as failure:
        SchematicApiAdapter().apply(
            schematic,
            (
                ChangeOperation(kind="set_paper_size", target="", parameters={"paper": "A3"}),
                ChangeOperation(
                    kind="remove_label",
                    target="",
                    parameters={"reference": "C1", "pin": "2"},
                ),
            ),
        )

    assert failure.value.error.details["operation_index"] == 1
    assert failure.value.error.details["operation_kind"] == "remove_label"
