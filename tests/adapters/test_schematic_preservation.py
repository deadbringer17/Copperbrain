"""Regression tests for constructs kicad-sch-api cannot round-trip."""

from __future__ import annotations

import pytest

from copperbrain.adapters.schematic_preservation import (
    _find_blocks,
    _lib_symbol_entries,
    _only_gained_backslashes,
    restore_dropped_constructs,
)
from copperbrain.errors import CopperbrainError

ORIGINAL = """(kicad_sch
\t(lib_symbols
\t\t(symbol "Device:R" (pin_numbers hide) (symbol "R_0_1" (rectangle)))
\t\t(symbol "Custom:PART" (property "x" "y"))
\t)
\t(wire (pts (xy 0 0) (xy 1 1)))
\t(global_label "VBUS" (shape input) (at 10 20 0))
\t(global_label "GND" (shape input) (at 30 40 0))
\t(hierarchical_label "SDA" (shape bidirectional) (at 50 60 0))
)
"""

# What the upstream parser produces: both label kinds and the unresolved symbol vanish.
SAVED = """(kicad_sch
\t(lib_symbols
\t\t(symbol "Device:R" (pin_numbers hide) (symbol "R_0_1" (rectangle)))
\t)
\t(wire (pts (xy 0 0) (xy 1 1)))
)
"""


def _write(tmp_path, text):
    path = tmp_path / "sheet.kicad_sch"
    path.write_text(text, encoding="utf-8")
    return path


def test_find_blocks_ignores_similarly_prefixed_keywords():
    text = '(label "A" (at 0 0))(label_extra "B")'
    assert _find_blocks(text, "label") == ['(label "A" (at 0 0))']


def test_find_blocks_tolerates_parentheses_inside_strings():
    text = '(global_label "NET(1)" (at 0 0))'
    assert _find_blocks(text, "global_label") == [text]


def test_lib_symbol_entries_skips_nested_subunits():
    entries = _lib_symbol_entries(ORIGINAL)
    assert set(entries) == {"Device:R", "Custom:PART"}


def test_restore_reinjects_labels_and_missing_symbols(tmp_path):
    path = _write(tmp_path, SAVED)

    restored = restore_dropped_constructs(path, ORIGINAL)

    assert restored == {"global_label": 2, "hierarchical_label": 1}
    result = path.read_text(encoding="utf-8")
    assert len(_find_blocks(result, "global_label")) == 2
    assert len(_find_blocks(result, "hierarchical_label")) == 1
    assert set(_lib_symbol_entries(result)) == {"Device:R", "Custom:PART"}
    assert result.count("(wire") == 1


def test_restore_is_a_no_op_when_nothing_was_dropped(tmp_path):
    path = _write(tmp_path, ORIGINAL)

    assert restore_dropped_constructs(path, ORIGINAL) == {}
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_restore_raises_when_guarded_constructs_are_still_lost(tmp_path):
    # Wires are guarded but never re-injected, so their loss must fail loudly.
    path = _write(tmp_path, "(kicad_sch\n)\n")

    with pytest.raises(CopperbrainError) as excinfo:
        restore_dropped_constructs(path, ORIGINAL)

    assert excinfo.value.error.details["lost"]["wire"] == 1


# A pin corrected to ``power_out`` in the schematic; the on-disk library still says ``output``.
ORIGINAL_WITH_CORRECTED_PIN = """(kicad_sch
  (lib_symbols
    (symbol "Device:R" (pin_numbers hide))
    (symbol "Board:MODULE"
      (symbol "MODULE_1_1"
        (pin power_out line (at 0 0 0) (name "3V3") (number "1"))
      )
    )
  )
  (wire (pts (xy 0 0) (xy 1 1)))
)
"""

# What the upstream parser writes back: the definition is rebuilt from the library.
SAVED_WITH_LIBRARY_PIN = """(kicad_sch
  (lib_symbols
    (symbol "Board:MODULE"
      (symbol "MODULE_1_1"
        (pin output line (at 0 0 0) (name "3V3") (number "1"))
      )
    )
    (symbol "Device:R" (pin_numbers hide))
  )
  (wire (pts (xy 0 0) (xy 1 1)))
)
"""


def test_restore_keeps_the_schematic_pin_type_over_the_library_revision(tmp_path):
    # Reverting power_out to output detaches the rail's only source and breaks ERC.
    path = _write(tmp_path, SAVED_WITH_LIBRARY_PIN)

    restore_dropped_constructs(path, ORIGINAL_WITH_CORRECTED_PIN)

    result = path.read_text(encoding="utf-8")
    assert "(pin power_out line" in result
    assert "(pin output line" not in result
    assert set(_lib_symbol_entries(result)) == {"Device:R", "Board:MODULE"}


def test_restore_keeps_definitions_an_operation_introduced(tmp_path):
    saved = SAVED_WITH_LIBRARY_PIN.replace(
        '    (symbol "Device:R" (pin_numbers hide))',
        '    (symbol "Device:R" (pin_numbers hide))\n    (symbol "Device:C" (pin_numbers hide))',
    )
    path = _write(tmp_path, saved)

    restore_dropped_constructs(path, ORIGINAL_WITH_CORRECTED_PIN)

    result = path.read_text(encoding="utf-8")
    assert set(_lib_symbol_entries(result)) == {"Device:R", "Device:C", "Board:MODULE"}
    assert "(pin power_out line" in result


# Spelled out rather than escaped inline: the point of these cases is the backslash count.
BACKSLASH = chr(92)
ESCAPED_QUOTE = BACKSLASH + '"'
RE_ESCAPED_QUOTE = BACKSLASH * 3 + '"'

# The description holds an escaped quote; the serializer escapes its backslash again.
ORIGINAL_WITH_ESCAPED_PROPERTY = (
    "(kicad_sch\n"
    "  (lib_symbols\n"
    '    (symbol "power:VCC" (pin_numbers hide))\n'
    "  )\n"
    "  (symbol\n"
    '    (lib_id "power:VCC")\n'
    '    (property "Reference" "#PWR01")\n'
    f'    (property "Description" "creates a label named {ESCAPED_QUOTE}VCC{ESCAPED_QUOTE}")\n'
    "  )\n"
    "  (wire (pts (xy 0 0) (xy 1 1)))\n"
    ")\n"
)

SAVED_WITH_DOUBLED_ESCAPES = ORIGINAL_WITH_ESCAPED_PROPERTY.replace(ESCAPED_QUOTE, RE_ESCAPED_QUOTE)


@pytest.mark.parametrize(
    ("saved", "original", "expected"),
    [
        (f"a {RE_ESCAPED_QUOTE}b", f"a {ESCAPED_QUOTE}b", True),
        (f"a {ESCAPED_QUOTE}b", f"a {ESCAPED_QUOTE}b", False),
        (f"a {ESCAPED_QUOTE}b", f"a {RE_ESCAPED_QUOTE}b", False),
        ("rewritten by an operation", f"a {ESCAPED_QUOTE}b", False),
    ],
)
def test_only_gained_backslashes(saved, original, expected):
    assert _only_gained_backslashes(saved, original) is expected


def test_restore_reverts_property_values_the_serializer_re_escaped(tmp_path):
    path = _write(tmp_path, SAVED_WITH_DOUBLED_ESCAPES)

    restore_dropped_constructs(path, ORIGINAL_WITH_ESCAPED_PROPERTY)

    assert path.read_text(encoding="utf-8") == ORIGINAL_WITH_ESCAPED_PROPERTY


def test_restore_keeps_a_property_value_an_operation_changed(tmp_path):
    # update_property produces a genuinely different string, not a re-escaped one.
    saved = SAVED_WITH_DOUBLED_ESCAPES.replace(
        f'"creates a label named {RE_ESCAPED_QUOTE}VCC{RE_ESCAPED_QUOTE}"', '"bench supply rail"'
    )
    path = _write(tmp_path, saved)

    restore_dropped_constructs(path, ORIGINAL_WITH_ESCAPED_PROPERTY)

    assert '"bench supply rail"' in path.read_text(encoding="utf-8")
