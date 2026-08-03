from pathlib import Path

from kicad_sch_api import get_symbol_cache

from copperbrain.models import SymbolPinSpec, SymbolScaffoldRequest
from copperbrain.services.symbol_scaffold import SymbolScaffoldService


def test_symbol_scaffold_is_parseable_typed_and_idempotent(tmp_path: Path) -> None:
    request = SymbolScaffoldRequest(
        symbol_name="DRV8874",
        nickname="MotorDriver",
        reference_prefix="U",
        package="HTSSOP-16 PowerPAD",
        footprint="Package_SO:HTSSOP-16-1EP_4.4x5mm_P0.65mm_EP3.4x5mm",
        pins=(
            SymbolPinSpec(number="1", name="IN1", electrical_type="input"),
            SymbolPinSpec(number="2", name="OUT1", electrical_type="output", side="right"),
        ),
    )
    service = SymbolScaffoldService(tmp_path / "data")

    first = service.generate(request)
    second = service.generate(request)

    assert first.validation.valid
    assert first.pin_count == 2
    assert first.lib_id == "MotorDriver:DRV8874"
    assert not first.idempotent
    assert second.idempotent
    assert second.symbol_file == first.symbol_file
    cache = get_symbol_cache()
    cache.add_library_path(first.symbol_file)
    parsed = cache.get_symbol(first.lib_id)
    assert parsed is not None
    assert {pin.number for pin in parsed.pins} == {"1", "2"}
