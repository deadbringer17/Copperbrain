"""Idempotent private custom-symbol scaffold generation."""

from __future__ import annotations

import hashlib
from pathlib import Path

from copperbrain.adapters.symbol_scaffold import render_symbol_library, write_symbol_library
from copperbrain.models import SymbolScaffoldRequest, SymbolScaffoldResult


class SymbolScaffoldService:
    """Generate typed symbol assets outside source projects for later reviewed import."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def generate(self, request: SymbolScaffoldRequest) -> SymbolScaffoldResult:
        content = render_symbol_library(request)
        identifier = hashlib.sha256(content.encode("utf-8")).hexdigest()[:32]
        symbol_file = (
            self.data_dir / "symbol-scaffolds" / identifier / f"{request.nickname}.kicad_sym"
        )
        existed = symbol_file.is_file() and symbol_file.read_text(encoding="utf-8") == content
        validation = write_symbol_library(symbol_file, request)
        return SymbolScaffoldResult(
            id=identifier,
            symbol_file=symbol_file,
            lib_id=f"{request.nickname}:{request.symbol_name}",
            pin_count=len(request.pins),
            idempotent=existed,
            validation=validation,
        )
