"""Traceable design requirements and explicit, unqualified circuit templates."""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from html import escape
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    ChangeOperation,
    ErrorCode,
    PcbPadInspection,
    PcbSummary,
    ProjectSession,
    ProjectSummary,
)


def check(value: object, message: str) -> None:
    if not value:
        raise CopperbrainError(ErrorCode.INVALID_INPUT, message)


Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\r\n\t]+$")]
Ref = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,40}\d$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Requirement(Strict):
    id: Name
    description: Name
    kind: Literal["component", "connection", "manual", "test_point", "decoupling", "protection"]
    reference: Ref | None = None
    pin: Name | None = None
    net: Name | None = None
    value: Name | None = None
    footprint: Name | None = None
    mpn: Name | None = None
    near: Ref | None = None
    max_distance_mm: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def consistent(self) -> Requirement:
        if self.kind != "manual" and not self.reference:
            raise ValueError("Measured requirements need a reference")
        if self.kind == "connection" and not (self.pin and self.net):
            raise ValueError("Connection requires pin and net")
        if bool(self.pin) != bool(self.net) or bool(self.near) != bool(self.max_distance_mm):
            raise ValueError("Supply both pin/net and both near/max_distance_mm")
        return self


class Rail(Strict):
    name: Name
    volts: float = Field(gt=0)
    capacity_ma: float = Field(gt=0)
    loads_ma: dict[Name, Annotated[float, Field(ge=0)]] = Field(min_length=1, max_length=200)


class Measurement(Strict):
    """External measurement, not an internally simulated value."""

    domain: Literal[
        "SI",
        "PI",
        "EMC",
        "thermal",
        "impedance",
        "isolation",
        "stackup",
        "DFM",
        "ratings",
        "compliance",
    ]
    quantity: Name
    unit: Name
    observed: float
    minimum: float | None = None
    maximum: float | None = None
    source: Name
    digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    recorded_at: AwareDatetime

    @model_validator(mode="after")
    def limits(self) -> Measurement:
        if self.minimum is None and self.maximum is None:
            raise ValueError("Provide at least one measured limit")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Inverted measurement limits")
        return self

    def evaluate(self, digest: str | None) -> dict[str, Any]:
        status = "within_limits"
        if self.digest != digest:
            status = "unverified_revision"
        elif (self.minimum is not None and self.observed < self.minimum) or (
            self.maximum is not None and self.observed > self.maximum
        ):
            status = "outside_limits"
        return {**self.model_dump(mode="json"), "status": status}


class Spec(Strict):
    schema_version: Literal[1] = 1
    name: Name
    revision: Name
    brief: str = Field(min_length=1, max_length=8192)
    requirements: list[Requirement] = Field(min_length=1, max_length=500)
    measurements: list[Measurement] = Field(default_factory=list, max_length=256)
    rails: list[Rail] = Field(default_factory=list, max_length=64)
    interfaces: list[Name] = Field(default_factory=list, max_length=64)
    mechanical: Name | None = None
    environment: Name | None = None
    manufacturing: Name | None = None


def validate(spec: Spec) -> dict[str, Any]:
    errors = []
    gaps = [
        k
        for k in ("rails", "mechanical", "environment", "manufacturing", "interfaces")
        if not getattr(spec, k)
    ]
    if len({r.id for r in spec.requirements}) != len(spec.requirements):
        errors.append("Duplicate requirement ID")
    if len({s.name for s in spec.rails}) != len(spec.rails):
        errors.append("Duplicate supply")
    gpio: dict[tuple[str, str], str] = {}
    for r in spec.requirements:
        if (
            r.reference
            and r.pin
            and r.net
            and gpio.setdefault((r.reference, r.pin), r.net) != r.net
        ):
            errors.append(f"{r.id} conflicting pin assignment")
    budget = []
    for rail in spec.rails:
        total = sum(rail.loads_ma.values())
        budget.append(
            dict(
                rail=rail.name,
                current_ma=total,
                watts=rail.volts * total / 1000,
                margin_ma=rail.capacity_ma - total,
            )
        )
        if total > rail.capacity_ma:
            errors.append(f"{rail.name} over declared capacity")
    return {
        "errors": errors,
        "missing_constraints": gaps,
        "declared_power_budget": budget,
        "pin_map": [dict(ref=k[0], pin=k[1], net=v) for k, v in sorted(gpio.items())],
    }


def plan(spec: Spec) -> dict[str, Any]:
    groups: dict[str, list[str]] = defaultdict(list)
    for req in spec.requirements:
        groups[req.reference or "manual"].append(req.id)
    return {
        **validate(spec),
        "requirement_groups": dict(groups),
        "supply_edges": [[r.name, k] for r in spec.rails for k in sorted(r.loads_ma)],
        "interfaces": spec.interfaces,
        "stages": [
            "resolve constraints",
            "select components and verify data sheets",
            "prepare_schematic_change",
            "validate_change",
            "accept_schematic",
            "accept_design_rules",
            "prepare_pcb_acceptance",
            "validate_pcb_acceptance",
            "accept_pcb",
            "check_requirements",
            "run_engineering_review",
        ],
    }


def save(session: ProjectSession, spec: Spec) -> Path:
    from copperbrain.services.engineering import current, destination

    current(session)
    check(not validate(spec)["errors"], "Resolve specification conflicts before saving")
    target = destination(session) / uuid.uuid4().hex
    target.mkdir()
    output = target / "design-spec.yaml"
    temp = target / "spec.tmp"
    temp.write_text(json.dumps(spec.model_dump(mode="json"), indent=2), encoding="utf-8")
    temp.rename(output)
    (target / "supplies.svg").write_text(diagram(spec), encoding="utf-8")
    return output


def diagram(spec: Spec) -> str:
    """Supply-to-load diagram with declared current, one row per load."""
    rows = sum(len(rail.loads_ma) for rail in spec.rails)
    height = 100 + rows * 46 + len(spec.rails) * 20
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="920" height="{height}">',
        "<style>text{font:15px sans-serif;fill:#162c45}.title{font:bold 20px sans-serif}</style>",
        '<rect width="100%" height="100%" fill="#f5f8fc"/>',
        '<text class="title" x="30" y="38">Declared loads · ' + escape(spec.name[:48]) + "</text>",
    ]
    y = 75
    if not rows:
        svg.append('<text x="30" y="75">No supply data supplied</text>')
    for rail in spec.rails:
        start = y
        for load, current_ma in sorted(rail.loads_ma.items()):
            svg.extend(
                [
                    f'<path d="M360 {start} H425 V{y} H480" stroke="#28687a" fill="none"/>',
                    f'<rect x="480" y="{y - 20}" width="410" height="38" rx="6" fill="#d9edea"/>',
                    f'<text x="495" y="{y + 5}">{escape(load[:27])} · {current_ma:g} mA</text>',
                ]
            )
            y += 46
        svg.extend(
            [
                f'<rect x="30" y="{start - 20}" width="330" height="38" rx="6" fill="#cee0f4"/>',
                f'<text x="43" y="{start + 5}">{escape(rail.name[:20])} · {rail.volts:g} V</text>',
            ]
        )
        y += 20
    return "\n".join([*svg, "</svg>"])


def assess(
    spec: Spec,
    summary: ProjectSummary,
    board: PcbSummary | None,
    digest: str | None = None,
    pads: tuple[PcbPadInspection, ...] = (),
) -> dict[str, Any]:
    components = {c.reference: c for c in summary.components}
    locations = {f.reference: f for f in board.footprints} if board else {}
    pad_map: dict[tuple[str, str], list[PcbPadInspection]] = defaultdict(list)
    for pad in pads:
        pad_map[(pad.reference, pad.number)].append(pad)
    nets = {(p.reference, p.pin): n.name for n in summary.nets for p in n.pins}
    results = []
    for r in spec.requirements:
        ref = r.reference or ""
        part = components.get(ref)
        footprint = locations.get(ref)
        failures = []
        unknown = []
        evidence: dict[str, Any] = {}
        if r.kind == "manual":
            unknown.append("manual review")
        elif not part:
            failures.append("missing reference")
        else:
            evidence.update(component=part.model_dump(), net=nets.get((ref, r.pin or "")))
            for key, expected, actual in (
                ("value", r.value, part.value),
                ("footprint", r.footprint, part.footprint),
                ("MPN", r.mpn, part.properties.get("MPN")),
                ("net", r.net, evidence["net"]),
            ):
                if expected and actual != expected:
                    failures.append(key)
            if board and not footprint:
                failures.append("not on PCB")
            if footprint:
                evidence["placement"] = footprint.model_dump()
                if r.pin:
                    observed = pad_map[(ref, r.pin)]
                    evidence["pads"] = [pad.model_dump() for pad in observed]
                    if not observed:
                        failures.append("missing PCB pad")
                    elif any(pad.net != r.net for pad in observed):
                        failures.append("PCB pad net")
                if part.footprint and part.footprint != footprint.footprint:
                    failures.append("PCB footprint")
            if r.near and r.max_distance_mm:
                other = locations.get(r.near)
                if footprint and other:
                    distance = (
                        (footprint.x_mm - other.x_mm) ** 2 + (footprint.y_mm - other.y_mm) ** 2
                    ) ** 0.5
                    evidence["origin_distance_mm"] = distance
                    if distance > r.max_distance_mm:
                        failures.append("origin distance")
                else:
                    unknown.append("placement")
            if r.kind in ("decoupling", "protection", "test_point"):
                unknown.append("confirm electrical suitability and physical access")
        results.append(
            dict(
                id=r.id,
                evidence=evidence,
                failed=failures,
                unassessed=unknown,
                status="failed" if failures else "review_required" if unknown else "matched",
            )
        )
    measured = [v.evaluate(digest) for v in spec.measurements]
    validation = validate(spec)
    blocked = bool(
        validation["errors"]
        or any(r["failed"] for r in results)
        or any(m["status"] == "outside_limits" for m in measured)
    )
    return {
        **validation,
        "project": spec.name,
        "revision": spec.revision,
        "source_digest": digest,
        "requirements": results,
        "measurements": measured,
        "blocked": blocked,
        "unverified_measurements": sum(m["status"] == "unverified_revision" for m in measured),
    }


# Each tuple lists the role and its logical ports. Physical pin mappings are user-selected.
BLOCKS = {
    "divider": {"upper": ["IN", "OUT"], "lower": ["OUT", "GND"]},
    "decoupling": {"capacitor": ["VCC", "GND"]},
    "pullup": {"resistor": ["VCC", "SIGNAL"]},
    "rc_filter": {"series": ["IN", "OUT"], "capacitor": ["OUT", "GND"]},
    "led": {"resistor": ["IN", "A"], "indicator": ["A", "GND"]},
    "protection": {"fuse": ["IN", "OUT"], "tvs": ["OUT", "GND"]},
    "ldo": {
        "regulator": ["IN", "OUT", "GND"],
        "input_cap": ["IN", "GND"],
        "output_cap": ["OUT", "GND"],
    },
    "rs485": {"transceiver": ["VCC", "GND", "TX", "RX", "DE", "A", "B"]},
    "can": {"transceiver": ["VCC", "GND", "TX", "RX", "H", "L"]},
    "programming": {"header": ["VCC", "GND", "SWDIO", "SWCLK", "RESET"]},
    "optocoupler": {"isolator": ["ANODE", "CATHODE", "COLLECTOR", "EMITTER"]},
    "mosfet": {"switch": ["G", "D", "S"]},
    "relay": {"relay": ["COIL_A", "COIL_B", "COM", "NO"]},
    "adc": {"converter": ["VCC", "GND", "REF", "IN", "SDA", "SCL"]},
    "microcontroller": {"mcu": ["VCC", "GND", "RESET"]},
    "usb": {"connector": ["VBUS", "GND", "DP", "DM"]},
    "buck": {"converter": ["VIN", "GND", "SW", "FB"]},
    "ethernet": {"phy": ["VCC", "GND", "TXP", "TXN", "RXP", "RXN"]},
}


class Part(Strict):
    reference: Ref
    lib_id: Name
    value: Name
    footprint: Name
    datasheet: Name
    pins: dict[Name, Name] = Field(min_length=1, max_length=100)
    x: float | None = Field(default=None, gt=0, lt=1189)
    y: float | None = Field(default=None, gt=0, lt=841)
    mpn: Name | None = None
    lcsc: Annotated[str, Field(pattern=r"^C[0-9]{1,15}$")] | None = None

    @model_validator(mode="after")
    def position(self) -> Part:
        if (self.x is None) != (self.y is None):
            raise ValueError("Provide both coordinates or leave both for grid placement")
        return self


class Block(Strict):
    template: Name
    parts: dict[Name, Part] = Field(min_length=1, max_length=32)
    signals: dict[Name, Name] = Field(min_length=1, max_length=100)


def operations(block: Block) -> list[ChangeOperation]:
    roles = BLOCKS.get(block.template)
    if roles is None:
        raise CopperbrainError(ErrorCode.INVALID_INPUT, "Unknown template")
    check(set(roles) == set(block.parts), "Provide exactly the listed roles")
    check(len({p.reference for p in block.parts.values()}) == len(roles), "Duplicate reference")
    check(set(block.signals) == {s for ports in roles.values() for s in ports}, "Port mismatch")
    check(
        len(set(block.signals.values())) == len(block.signals), "Distinct ports need distinct nets"
    )
    result = []
    used = set()
    for i, (role, ports) in enumerate(roles.items()):
        p = block.parts[role]
        x = p.x if p.x is not None else 50.8 + 63.5 * i
        y = p.y if p.y is not None else 76.2
        check((x, y) not in used, "Overlapping component anchors")
        used.add((x, y))
        check(
            set(p.pins) == set(ports) and len(set(p.pins.values())) == len(ports),
            "Invalid pin mapping",
        )
        result.append(
            ChangeOperation(
                kind="add_component",
                target=p.reference,
                parameters={
                    "lib_id": p.lib_id,
                    "footprint": p.footprint,
                    "value": p.value,
                    "x": x,
                    "y": y,
                },
            )
        )
        result.append(
            ChangeOperation(
                kind="update_property",
                target=p.reference,
                parameters={"name": "Datasheet", "value": p.datasheet, "hidden": True},
            )
        )
        for name, value in (("MPN", p.mpn), ("LCSC", p.lcsc)):
            if value:
                result.append(
                    ChangeOperation(
                        kind="update_property",
                        target=p.reference,
                        parameters={"name": name, "value": value, "hidden": True},
                    )
                )
        for port in ports:
            result.append(
                ChangeOperation(
                    kind="label",
                    target="",
                    parameters={
                        "reference": p.reference,
                        "pin": p.pins[port],
                        "text": block.signals[port],
                    },
                )
            )
    return result
