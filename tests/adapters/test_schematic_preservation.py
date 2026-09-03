"""Regression tests for constructs kicad-sch-api cannot round-trip."""

from __future__ import annotations

import pytest

from copperbrain.adapters.schematic_preservation import (
    _find_blocks,
    _lib_symbol_entries,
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
