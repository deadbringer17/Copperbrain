"""Shared, actionable KiCad editor-lock safety checks."""

from __future__ import annotations

from pathlib import Path

from copperbrain.errors import CopperbrainError
from copperbrain.models import ErrorCode


def editor_lock_files(root: Path, *, pcb_only: bool = False) -> tuple[Path, ...]:
    """Return deterministic project-local KiCad lock evidence."""
    patterns = ("*.kicad_pcb.lck", ".*.kicad_pcb.lck") if pcb_only else ("*.lck", ".*.lck")
    return tuple(sorted({item.resolve() for pattern in patterns for item in root.glob(pattern)}))


def require_editor_closed(
    root: Path,
    *,
    attested_closed: bool,
    editor_name: str,
    pcb_only: bool = False,
) -> None:
    """Require both caller attestation and absence of a real KiCad document lock."""
    locks = editor_lock_files(root, pcb_only=pcb_only)
    if attested_closed and not locks:
        return
    if locks:
        message = f"KiCad editor state is not safely closed: project open in {editor_name}"
        hint = f"Save and close {editor_name}, wait for its lock file to disappear, then retry."
    else:
        message = f"KiCad editor state is not safely closed: {editor_name} closure not confirmed"
        hint = f"Save and close {editor_name}, then retry with editor_closed=true."
    raise CopperbrainError(
        ErrorCode.UNSAFE_EDITOR_STATE,
        message,
        actionable_hint=hint,
        details={
            "editor": editor_name,
            "editor_closed_attested": attested_closed,
            "lock_files": [str(item) for item in locks],
        },
    )
