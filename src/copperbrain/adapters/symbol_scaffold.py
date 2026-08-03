"""Typed serializer for bounded KiCad custom-symbol scaffolds."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from kicad_sch_api.library import SymbolLibraryCache

from copperbrain.models import SymbolPinSpec, SymbolScaffoldRequest, ValidationReport


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pin(pin: SymbolPinSpec, index: int, count: int) -> str:
    y = (count - 1) * 1.27 - index * 2.54
    x = -12.7 if pin.side == "left" else 12.7
    rotation = 0 if pin.side == "left" else 180
    return (
        f"      (pin {pin.electrical_type} line (at {x:.3f} {y:.3f} {rotation}) "
        f"(length 2.54)\n"
        f"        (name {_quoted(pin.name)} (effects (font (size 1.27 1.27))))\n"
        f"        (number {_quoted(pin.number)} (effects (font (size 1.27 1.27)))))"
    )


def render_symbol_library(request: SymbolScaffoldRequest) -> str:
    """Serialize only validated domain fields into a minimal KiCad 10 symbol library."""
    height = max(10.16, len(request.pins) * 2.54 + 2.54)
    half_height = height / 2
    properties = (
        ("Reference", request.reference_prefix, 0, half_height + 2.54, False),
        ("Value", request.symbol_name, 1, half_height, False),
        ("Footprint", request.footprint or "", 2, 0, True),
        ("Datasheet", request.datasheet or "", 3, 0, True),
        ("Description", request.description, 4, 0, True),
        ("Package", request.package or "", 5, 0, True),
    )
    property_lines = []
    for name, value, _identifier, y, hidden in properties:
        hide = " hide" if hidden else ""
        property_lines.append(
            f"    (property {_quoted(name)} {_quoted(value)} (at 0 {y:.3f} 0)\n"
            f"      (effects (font (size 1.27 1.27)){hide}))"
        )
    pins = "\n".join(_pin(pin, index, len(request.pins)) for index, pin in enumerate(request.pins))
    return (
        "(kicad_symbol_lib (version 20231120) (generator copperbrain)\n"
        f"  (symbol {_quoted(request.symbol_name)}\n"
        "    (pin_names (offset 0.508))\n"
        "    (exclude_from_sim no)\n"
        "    (in_bom yes)\n"
        "    (on_board yes)\n" + "\n".join(property_lines) + "\n"
        f"    (symbol {_quoted(request.symbol_name + '_0_1')}\n"
        f"      (rectangle (start -10.16 {half_height:.3f}) "
        f"(end 10.16 {-half_height:.3f})\n"
        "        (stroke (width 0) (type default)) (fill (type background))))\n"
        f"    (symbol {_quoted(request.symbol_name + '_1_1')}\n"
        f"{pins})\n"
        "  )\n"
        ")\n"
    )


def write_symbol_library(path: Path, request: SymbolScaffoldRequest) -> ValidationReport:
    """Atomically write and structurally validate a generated private library."""
    content = render_symbol_library(request)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    messages: tuple[str, ...] = ()
    try:
        cache = SymbolLibraryCache(enable_persistence=False)
        cache.add_library_path(path)
        parsed = cache.get_symbol(f"{path.stem}:{request.symbol_name}")
    except Exception as exc:  # pragma: no cover - parser versions differ in failure details
        parsed = None
        messages = (f"Generated symbol library could not be parsed: {type(exc).__name__}",)
    checks = {
        "library_header": content.startswith("(kicad_symbol_lib"),
        "parser_valid": parsed is not None,
        "pin_count": parsed is not None and len(parsed.pins) == len(request.pins),
        "written": path.is_file() and path.stat().st_size > 0,
    }
    return ValidationReport(valid=all(checks.values()), checks=checks, messages=messages)
