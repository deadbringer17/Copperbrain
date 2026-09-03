"""Protect schematic constructs that kicad-sch-api 0.5.6 silently discards.

The upstream parser has no concept of ``global_label`` or ``hierarchical_label`` and
drops both on save. It also rebuilds every embedded ``lib_symbols`` definition from
the on-disk symbol library: the entry is dropped outright when the library cannot be
resolved, and silently reverted to the library revision when it can. Either loss
destroys netlist connectivity or electrical intent, so every write path restores the
source blocks and then verifies that nothing disappeared.
"""

from __future__ import annotations

import re
from pathlib import Path

from copperbrain.errors import CopperbrainError
from copperbrain.models import ErrorCode

#: Top-level constructs the upstream parser cannot round-trip.
PRESERVED_KEYWORDS = ("global_label", "hierarchical_label")

#: Connectivity-bearing constructs that no allowlisted operation ever removes.
GUARDED_KEYWORDS = ("global_label", "hierarchical_label", "wire", "junction", "bus")

_SYMBOL_MARKER = '(symbol "'


def _scan_block(text: str, start: int) -> int:
    """Return the index just past the balanced s-expression starting at ``start``."""
    depth = 0
    index = start
    in_string = False
    while index < len(text):
        char = text[index]
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise CopperbrainError(
        ErrorCode.VALIDATION_FAILED,
        "Schematic source contains an unbalanced s-expression",
    )


def _find_blocks(text: str, keyword: str) -> list[str]:
    """Return every balanced ``(keyword ...)`` block found in ``text``."""
    marker = f"({keyword}"
    blocks: list[str] = []
    index = 0
    while True:
        index = text.find(marker, index)
        if index < 0:
            return blocks
        after = index + len(marker)
        if after < len(text) and (text[after].isalnum() or text[after] == "_"):
            index = after
            continue
        end = _scan_block(text, index)
        blocks.append(text[index:end])
        index = end


def _lib_symbols_span(text: str) -> tuple[int, int] | None:
    """Return the ``(lib_symbols ...)`` character span, if the section exists."""
    index = text.find("(lib_symbols")
    if index < 0:
        return None
    return index, _scan_block(text, index)


def _lib_symbol_entries(block: str) -> dict[str, str]:
    """Map each direct child symbol definition name to its source block."""
    entries: dict[str, str] = {}
    index = 0
    while True:
        index = block.find(_SYMBOL_MARKER, index)
        if index < 0:
            return entries
        end = _scan_block(block, index)
        name_start = index + len(_SYMBOL_MARKER)
        name_end = block.find('"', name_start)
        if name_end > 0:
            entries[block[name_start:name_end]] = block[index:end]
        # Jumping to the end of the definition skips its nested sub-unit symbols.
        index = end


def _insert_before_final_paren(text: str, addition: str) -> str:
    closing = text.rfind(")")
    if closing < 0:
        raise CopperbrainError(
            ErrorCode.VALIDATION_FAILED,
            "Schematic source is missing its closing expression",
        )
    return f"{text[:closing]}{addition}{text[closing:]}"


def _restore_lib_symbols(saved: str, original: str) -> str:
    """Restore the embedded symbol cache the parser dropped or rewrote from the library.

    The schematic's own ``lib_symbols`` block is what KiCad uses for connectivity and ERC,
    so it outranks the on-disk library: a pin corrected to ``power_out`` in the schematic
    must not silently revert to the library's ``output``. Every definition that already
    existed is therefore re-emitted verbatim, and only definitions an operation genuinely
    introduced are carried over from the saved block.
    """
    original_span = _lib_symbols_span(original)
    saved_span = _lib_symbols_span(saved)
    if original_span is None or saved_span is None:
        return saved

    original_block = original[original_span[0] : original_span[1]]
    original_entries = _lib_symbol_entries(original_block)
    saved_entries = _lib_symbol_entries(saved[saved_span[0] : saved_span[1]])
    introduced = [block for name, block in saved_entries.items() if name not in original_entries]

    restored_block = original_block
    if introduced:
        restored_block = _insert_before_final_paren(
            original_block, "\n" + "\n".join(introduced) + "\n"
        )
    return saved[: saved_span[0]] + restored_block + saved[saved_span[1] :]


def _counts(text: str) -> dict[str, int]:
    return {
        keyword: len(re.findall(rf"\({keyword}(?![\w_])", text)) for keyword in GUARDED_KEYWORDS
    }


def restore_dropped_constructs(schematic_path: Path, original: str) -> dict[str, int]:
    """Re-inject dropped constructs, then fail loudly if anything is still missing.

    Returns the number of restored elements per keyword so callers can report them.
    """
    saved = schematic_path.read_text(encoding="utf-8-sig")
    restored: dict[str, int] = {}

    for keyword in PRESERVED_KEYWORDS:
        original_blocks = _find_blocks(original, keyword)
        if not original_blocks:
            continue
        missing = len(original_blocks) - len(_find_blocks(saved, keyword))
        if missing <= 0:
            continue
        # Operations never mutate these constructs, so the source blocks are authoritative.
        saved = _insert_before_final_paren(saved, "\n" + "\n".join(original_blocks) + "\n")
        restored[keyword] = missing

    saved = _restore_lib_symbols(saved, original)
    schematic_path.write_text(saved, encoding="utf-8")

    before, after = _counts(original), _counts(saved)
    lost = {key: before[key] - after[key] for key in before if after[key] < before[key]}
    if lost:
        raise CopperbrainError(
            ErrorCode.VALIDATION_FAILED,
            "Schematic write dropped connectivity constructs",
            actionable_hint=(
                "The schematic was left unchanged on disk by this adapter's caller. "
                "Report the affected constructs upstream before retrying."
            ),
            details={"lost": lost},
        )
    return restored
