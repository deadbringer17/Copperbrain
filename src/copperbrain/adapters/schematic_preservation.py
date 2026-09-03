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
from dataclasses import dataclass
from pathlib import Path

from copperbrain.errors import CopperbrainError
from copperbrain.models import ErrorCode

#: Top-level constructs the upstream parser cannot round-trip.
PRESERVED_KEYWORDS = ("global_label", "hierarchical_label")

#: Connectivity-bearing constructs the parser must never drop on its own. Label edits are
#: applied to the source before parsing, so a deliberate removal is already counted here.
GUARDED_KEYWORDS = ("global_label", "hierarchical_label", "wire", "junction", "bus")

#: Every construct that names a net, whatever its scope.
LABEL_KEYWORDS = ("label", "global_label", "hierarchical_label")

_SYMBOL_MARKER = '(symbol "'

_PROPERTY_MARKER = "(property"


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


def _find_block_spans(text: str, keyword: str) -> list[tuple[int, int]]:
    """Return the character span of every balanced ``(keyword ...)`` block in ``text``."""
    marker = f"({keyword}"
    spans: list[tuple[int, int]] = []
    index = 0
    while True:
        index = text.find(marker, index)
        if index < 0:
            return spans
        after = index + len(marker)
        if after < len(text) and (text[after].isalnum() or text[after] == "_"):
            index = after
            continue
        end = _scan_block(text, index)
        spans.append((index, end))
        # Jumping past the block skips the nested occurrences it already contains.
        index = end


def _find_blocks(text: str, keyword: str) -> list[str]:
    """Return every balanced ``(keyword ...)`` block found in ``text``."""
    return [text[start:end] for start, end in _find_block_spans(text, keyword)]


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


def _scan_quoted(text: str, start: int) -> int:
    """Return the index just past the quoted atom that starts at ``start``."""
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return index + 1
        index += 1
    raise CopperbrainError(
        ErrorCode.VALIDATION_FAILED,
        "Schematic source contains an unterminated quoted string",
    )


def _next_quoted(text: str, position: int) -> tuple[int, int] | None:
    """Return the span of the next quoted atom at or after ``position``."""
    index = text.find('"', position)
    if index < 0:
        return None
    return index, _scan_quoted(text, index)


def _instance_properties(block: str) -> dict[str, tuple[int, int]]:
    """Map each property name to the span of its raw value, quotes excluded."""
    properties: dict[str, tuple[int, int]] = {}
    index = 0
    while True:
        index = block.find(_PROPERTY_MARKER, index)
        if index < 0:
            return properties
        after = index + len(_PROPERTY_MARKER)
        if after < len(block) and (block[after].isalnum() or block[after] == "_"):
            index = after
            continue
        name = _next_quoted(block, after)
        if name is None:
            return properties
        value = _next_quoted(block, name[1])
        if value is None:
            return properties
        properties.setdefault(block[name[0] + 1 : name[1] - 1], (value[0] + 1, value[1] - 1))
        index = value[1]


def _instance_reference(block: str) -> str | None:
    """Return the reference of a component instance, or None for a library definition."""
    if "(lib_id" not in block:
        return None
    span = _instance_properties(block).get("Reference")
    return block[span[0] : span[1]] if span else None


def _only_gained_backslashes(saved: str, original: str) -> bool:
    """Report whether ``saved`` is ``original`` with extra escaping and nothing else."""
    if saved == original or saved.count("\\") <= original.count("\\"):
        return False
    return saved.replace("\\", "") == original.replace("\\", "")


def _restore_reescaped_properties(saved: str, original: str) -> str:
    """Undo the escape level the serializer adds to instance properties on every save.

    kicad-sch-api re-escapes a value it already read escaped, so a description holding
    ``\\"VCC\\"`` grows one backslash per write and never converges. Only values that are
    the original modulo backslashes are reverted, so an ``update_property`` that really
    changed the text is left alone.
    """
    previous: dict[str, dict[str, str]] = {}
    for start, end in _find_block_spans(original, "symbol"):
        block = original[start:end]
        reference = _instance_reference(block)
        if reference is None:
            continue
        previous[reference] = {
            name: block[span[0] : span[1]] for name, span in _instance_properties(block).items()
        }
    if not previous:
        return saved

    edits: list[tuple[int, int, str]] = []
    for start, end in _find_block_spans(saved, "symbol"):
        block = saved[start:end]
        reference = _instance_reference(block)
        if reference is None:
            continue
        for name, span in _instance_properties(block).items():
            before = previous.get(reference, {}).get(name)
            if before is not None and _only_gained_backslashes(block[span[0] : span[1]], before):
                edits.append((start + span[0], start + span[1], before))

    for begin, finish, replacement in sorted(edits, reverse=True):
        saved = saved[:begin] + replacement + saved[finish:]
    return saved


@dataclass(frozen=True)
class SourceLabel:
    """One label exactly as the schematic source spells it, with its character span."""

    keyword: str
    text: str
    x: float
    y: float
    rotation: float
    start: int
    end: int


def _millimetres(value: float) -> str:
    """Format a coordinate the way KiCad writes it: no trailing zeros, no bare point."""
    return f"{value:.4f}".rstrip("0").rstrip(".") or "0"


def _at_spans(block: str) -> list[tuple[int, int, tuple[float, ...]]]:
    """Return every ``(at ...)`` span inside ``block`` together with its numbers."""
    spans: list[tuple[int, int, tuple[float, ...]]] = []
    for start, end in _find_block_spans(block, "at"):
        try:
            numbers = tuple(float(atom) for atom in block[start + 3 : end - 1].split())
        except ValueError:
            continue
        spans.append((start, end, numbers))
    return spans


def find_source_labels(text: str) -> tuple[SourceLabel, ...]:
    """Return every label in ``text``, local and global alike, in source order."""
    labels: list[SourceLabel] = []
    for keyword in LABEL_KEYWORDS:
        for start, end in _find_block_spans(text, keyword):
            block = text[start:end]
            name = _next_quoted(block, len(keyword) + 1)
            positions = _at_spans(block)
            if name is None or not positions or len(positions[0][2]) < 2:
                continue
            anchor = positions[0][2]
            labels.append(
                SourceLabel(
                    keyword=keyword,
                    text=block[name[0] + 1 : name[1] - 1],
                    x=anchor[0],
                    y=anchor[1],
                    rotation=anchor[2] if len(anchor) > 2 else 0.0,
                    start=start,
                    end=end,
                )
            )
    return tuple(sorted(labels, key=lambda label: label.start))


def remove_source_label(text: str, label: SourceLabel) -> str:
    """Drop one label block along with the indentation and newline it occupied."""
    start, end = label.start, label.end
    while start > 0 and text[start - 1] in " \t":
        start -= 1
    if text[end : end + 1] == "\n":
        end += 1
    return text[:start] + text[end:]


def relocate_source_label(
    text: str, label: SourceLabel, x: float, y: float, rotation: float
) -> str:
    """Move one label block, keeping its kind, styling, uuid and fields untouched.

    Only the coordinates are rewritten: the anchor takes the new position outright, and
    any follower coordinate such as a global label's intersheet reference keeps its
    offset from the anchor.
    """
    block = text[label.start : label.end]
    delta_x, delta_y = x - label.x, y - label.y
    pieces: list[str] = []
    cursor = 0
    for index, (start, end, numbers) in enumerate(_at_spans(block)):
        moved = (x, y) if index == 0 else (numbers[0] + delta_x, numbers[1] + delta_y)
        pieces.append(block[cursor:start])
        pieces.append(
            f"(at {_millimetres(moved[0])} {_millimetres(moved[1])} {_millimetres(rotation)})"
        )
        cursor = end
    pieces.append(block[cursor:])
    return text[: label.start] + "".join(pieces) + text[label.end :]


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
    saved = _restore_reescaped_properties(saved, original)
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
