"""Evidence-based manufacturing checks and variant-specific component estimates."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Record = dict[str, Any]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Profile(BaseModel):
    """Limits supplied by the reviewer, never inferred from a supplier name."""

    model_config = ConfigDict(extra="forbid")
    manufacturer: Literal["JLCPCB", "PCBWay", "other"]
    revision: str = Field(min_length=1, max_length=100)
    source: str = Field(min_length=1, max_length=512)
    retrieved_at: AwareDatetime
    min_track_width_mm: Positive
    min_clearance_mm: Positive
    min_drill_mm: Positive
    min_edge_box_margin_mm: Positive
    max_width_mm: Positive
    max_height_mm: Positive
    max_layers: int = Field(ge=1, le=32)


def fabrication(profile: Profile, stats: Record, geometry: Record) -> Record:
    board = stats.get("board", {})
    checks = []
    for name, key, limit, minimum in [
        ("width", "width", profile.max_width_mm, False),
        ("height", "height", profile.max_height_mm, False),
        ("track", "min_track_width", profile.min_track_width_mm, True),
        ("clearance", "min_track_clearance", profile.min_clearance_mm, True),
        ("drill", "min_drill_diameter", profile.min_drill_mm, True),
    ]:
        match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*mm", str(board.get(key, "")))
        value = float(match[1].replace(",", ".")) if match else None
        status = (
            "unknown"
            if value is None
            else (
                "within_limit"
                if (value >= limit if minimum else value <= limit)
                else "outside_limit"
            )
        )
        checks.append(dict(check=name, observed_mm=value, limit_mm=limit, status=status))
    edge = {
        ref: v
        for ref, v in geometry.get("outline_box_margin_mm", {}).items()
        if v < profile.min_edge_box_margin_mm
    }
    layers = len(geometry.get("layers", []))
    return {
        "profile": profile.model_dump(mode="json"),
        "measurements": checks,
        "layer_count": layers,
        "layers_within_limit": layers <= profile.max_layers if layers else None,
        "inspect_edge_boxes": edge,
        "manual": [
            "Nonrectangular cutouts and edge connectors",
            "Actual stackup and impedance",
            "Assembly access, stencil and process tolerances",
        ],
    }


class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mpn: str = Field(min_length=1, max_length=128)
    source: str = Field(min_length=1, max_length=512)
    retrieved_at: AwareDatetime
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    stock: int | None = Field(default=None, ge=0)
    lifecycle: Literal["active", "obsolete", "unknown"] = "unknown"
    prices: dict[
        Annotated[int, Field(gt=0)],
        Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=8)],
    ] = Field(min_length=1, max_length=100)


class Pricing(BaseModel):
    quotes: list[Quote] = Field(min_length=1, max_length=2000)
    quantities: list[Annotated[int, Field(gt=0, le=1000000)]] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def consistent(self) -> Pricing:
        if len({q.currency for q in self.quotes}) != 1:
            raise ValueError("Mixed currencies need explicit conversion evidence")
        if len({q.mpn for q in self.quotes}) != len(self.quotes):
            raise ValueError("Choose one quote per MPN")
        return self


def estimate(parts: list[Record], pricing: Pricing) -> Record:
    groups: dict[str, list[str]] = defaultdict(list)
    for part in parts:
        if not part["excluded"]:
            groups[part["MPN"]].append(part["ref"])
    index = {q.mpn: q for q in pricing.quotes}
    results = []
    for qty in sorted(set(pricing.quantities)):
        missing = []
        subtotal = Decimal(0)
        lines = []
        for code, refs in sorted(groups.items()):
            need = qty * len(refs)
            quote = index.get(code)
            tier = max((n for n in quote.prices if n <= need), default=0) if quote else 0
            if not quote or not tier:
                missing.extend(refs)
                continue
            cost = quote.prices[tier] * need
            subtotal += cost
            lines.append(
                {
                    "refs": refs,
                    "required": need,
                    "mpn": code,
                    "tier": tier,
                    "unit_price": str(quote.prices[tier]),
                    "extended": str(cost),
                    "stock_shortfall": max(0, need - quote.stock)
                    if quote.stock is not None
                    else None,
                    "lifecycle": quote.lifecycle,
                    "source": quote.source,
                    "retrieved_at": quote.retrieved_at.isoformat(),
                }
            )
        results.append(
            {
                "boards": qty,
                "lines": lines,
                "missing_prices": missing,
                "known_component_subtotal": str(subtotal),
                "components_per_board": str(subtotal / qty) if not missing else None,
            }
        )
    return {
        "currency": pricing.quotes[0].currency,
        "estimates": results,
        "excluded_costs": ["PCB", "assembly", "stencil", "shipping", "taxes", "duties"],
    }
