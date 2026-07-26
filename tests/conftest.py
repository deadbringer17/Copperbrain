"""Shared skip guards for tests that need an installed KiCad distribution."""

import functools
from pathlib import Path

import kicad_sch_api
import pytest
from kicad_sch_api.core.exceptions import LibraryError

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

#: Every symbol the suite instantiates from KiCad's own distribution rather than a fixture.
_PROBE_SYMBOLS = ("Device:R", "Device:C", "Connector_Generic:Conn_01x02")


@functools.lru_cache(maxsize=1)
def _missing_standard_symbol() -> str | None:
    """Report the first standard symbol KiCad cannot resolve on this machine."""
    schematic = kicad_sch_api.create_schematic("copperbrain-probe")
    for index, lib_id in enumerate(_PROBE_SYMBOLS):
        try:
            schematic.components.add(lib_id, reference=f"X{index}", value="", position=(10, 10))
        except LibraryError:
            return lib_id
    return None


@pytest.fixture
def kicad_symbol_libraries() -> None:
    """Skip a test that instantiates standard KiCad symbols when they are not installed."""
    missing = _missing_standard_symbol()
    if missing is not None:
        pytest.skip(f"KiCad standard symbol libraries are not installed ({missing} is unresolved)")


@pytest.fixture
def bldc_benchmark_schematic() -> Path:
    """Skip a benchmark regression when its generated project is not present in the checkout."""
    path = REPOSITORY_ROOT / "benchmark_bldc_drv8311" / "benchmark_bldc_drv8311.kicad_sch"
    if not path.is_file():
        pytest.skip("The generated benchmark_bldc_drv8311 project is not present in this checkout")
    return path
