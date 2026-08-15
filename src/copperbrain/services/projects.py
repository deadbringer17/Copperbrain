"""Project sessions and read-only schematic analysis."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from copperbrain.adapters.kicad_cli import export_netlist, run_drc, run_erc
from copperbrain.adapters.kicad_detection import detect_kicad
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    DrcReport,
    ErcReport,
    ErrorCode,
    Net,
    ProjectSession,
    ProjectSummary,
)
from copperbrain.services.outputs import OUTPUT_DIRECTORY, require_source_project_root

_IGNORED_PROJECT_DIRECTORIES = {OUTPUT_DIRECTORY, ".git", ".history"}


def _is_source_schematic(path: Path, root: Path) -> bool:
    """Reject generated, backup, history, VCS, and editor-lock schematic copies."""
    relative = path.relative_to(root)
    if any(
        part in _IGNORED_PROJECT_DIRECTORIES or part.endswith("-backups")
        for part in relative.parts[:-1]
    ):
        return False
    return not (
        path.name.startswith("~")
        or path.name.endswith(".lck")
        or (path.name.startswith(".") and path.name.endswith(".lck"))
    )


def hash_file(path: Path) -> str:
    """Calculate a streaming SHA-256 digest."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def aggregate_hash(hashes: dict[str, str]) -> str:
    """Create a deterministic project digest from relative paths and hashes."""
    payload = "\n".join(f"{path}\0{digest}" for path, digest in sorted(hashes.items()))
    return hashlib.sha256(payload.encode()).hexdigest()


def _select_primary(candidates: tuple[Path, ...], preferred_stem: str) -> Path:
    """Prefer the candidate whose stem matches the project; else the alphabetically-first one.

    `candidates` must already be sorted; the fallback preserves prior behaviour exactly.
    """
    for candidate in candidates:
        if candidate.stem == preferred_stem:
            return candidate
    return candidates[0]


def _project_version(project_file: Path) -> str | None:
    try:
        payload = json.loads(project_file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    version = payload.get("meta", {}).get("version") if isinstance(payload, dict) else None
    return str(version) if version is not None else None


class ProjectService:
    """Own project sessions; never modifies project files."""

    def __init__(self, session_dir: Path | None = None) -> None:
        self._sessions: dict[str, ProjectSession] = {}
        self._session_dir = session_dir

    def _session_path(self, session_id: str) -> Path | None:
        if self._session_dir is None or re.fullmatch(r"[0-9a-f]{32}", session_id) is None:
            return None
        return self._session_dir / f"{session_id}.json"

    def _store(self, session: ProjectSession) -> None:
        path = self._session_path(session.id)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(session.model_dump_json(indent=2))
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def open_project(self, path: Path) -> ProjectSession:
        """Validate a KiCad project, discover its files, and freeze source hashes."""
        resolved = path.expanduser().resolve()
        require_source_project_root(resolved if resolved.is_dir() else resolved.parent)
        if resolved.is_dir():
            projects = sorted(resolved.glob("*.kicad_pro"))
            if len(projects) != 1:
                raise CopperbrainError(
                    ErrorCode.INVALID_INPUT,
                    "Project directory must contain exactly one .kicad_pro file",
                    details={"count": len(projects), "path": str(resolved)},
                )
            project_file = projects[0]
        elif resolved.suffix.lower() == ".kicad_pro" and resolved.is_file():
            project_file = resolved
        else:
            raise CopperbrainError(
                ErrorCode.NOT_FOUND,
                "KiCad project was not found",
                actionable_hint="Pass a .kicad_pro file or its containing directory.",
                details={"path": str(resolved)},
            )
        root = project_file.parent
        schematics = tuple(
            sorted(item for item in root.rglob("*.kicad_sch") if _is_source_schematic(item, root))
        )
        if not schematics:
            raise CopperbrainError(ErrorCode.NOT_FOUND, "Project contains no .kicad_sch files")
        pcb_candidates = sorted(root.glob("*.kicad_pcb"))
        custom_rules = tuple(sorted(root.glob("*.kicad_dru")))
        affected = (project_file, *schematics, *pcb_candidates, *custom_rules)
        hashes = {str(item.relative_to(root)): hash_file(item) for item in affected}

        warnings: list[str] = []
        root_schematic = _select_primary(schematics, project_file.stem)
        if len(schematics) > 1 and root_schematic.stem != project_file.stem:
            others = ", ".join(item.name for item in schematics if item != root_schematic)
            warnings.append(
                f"Multiple schematic sheets were found and none matches the project name "
                f"'{project_file.stem}'; using '{root_schematic.name}' as the root sheet "
                f"(alphabetically first). Other sheets: {others}."
            )
        pcb_file = (
            _select_primary(tuple(pcb_candidates), project_file.stem) if pcb_candidates else None
        )
        if len(pcb_candidates) > 1:
            assert pcb_file is not None
            others = ", ".join(item.name for item in pcb_candidates if item != pcb_file)
            reason = (
                f"its name matches the project name '{project_file.stem}'"
                if pcb_file.stem == project_file.stem
                else "it is alphabetically first and none matches the project name"
            )
            warnings.append(
                f"Multiple PCB files were found; using '{pcb_file.name}' because {reason}. "
                f"Ignored: {others}."
            )

        session = ProjectSession(
            id=uuid.uuid4().hex,
            root=root,
            project_file=project_file,
            schematic_files=schematics,
            root_schematic=root_schematic,
            pcb_file=pcb_file,
            hashes=hashes,
            kicad_version=_project_version(project_file),
            warnings=tuple(warnings),
        )
        self._sessions[session.id] = session
        self._store(session)
        return session

    def get_session(self, session_id: str) -> ProjectSession:
        """Resolve a known session, reloading a persisted one after an MCP restart."""
        cached = self._sessions.get(session_id)
        if cached is not None:
            return cached
        path = self._session_path(session_id)
        if path is not None:
            try:
                session = ProjectSession.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                session = None
            if session is not None:
                self._sessions[session.id] = session
                return session
        raise CopperbrainError(
            ErrorCode.NOT_FOUND,
            "Project session was not found",
            actionable_hint=(
                "The persisted session is missing, unreadable, or incompatible. Call open_project "
                "on the project directory again and use the new session_id it returns."
            ),
            details={"session_id": session_id},
        )

    def summary(self, session_id: str) -> ProjectSummary:
        """Export a normalized summary through KiCad's read-only netlist command."""
        session = self.get_session(session_id)
        detection = detect_kicad()
        if detection.selected_cli is None:
            raise CopperbrainError(
                ErrorCode.INTEGRATION_UNAVAILABLE,
                "KiCad CLI is required to analyze the schematic",
            )
        try:
            components, nets = export_netlist(
                detection.selected_cli,
                session.root_schematic,
            )
        except RuntimeError as exc:
            raise CopperbrainError(
                ErrorCode.VALIDATION_FAILED,
                "KiCad could not export the schematic netlist",
                details={"reason": str(exc)},
            ) from exc
        powers = tuple(
            sorted(
                {
                    component.value
                    for component in components
                    if component.reference.startswith("#PWR")
                }
            )
        )
        return ProjectSummary(
            session_id=session.id,
            sheets=tuple(str(item.relative_to(session.root)) for item in session.schematic_files),
            components=components,
            nets=nets,
            power_symbols=powers,
            warnings=session.warnings,
        )

    def trace_net(self, session_id: str, net_name: str) -> Net:
        """Return a case-sensitive net and every pin reported by KiCad."""
        summary = self.summary(session_id)
        match = next((net for net in summary.nets if net.name == net_name), None)
        if match is None:
            raise CopperbrainError(
                ErrorCode.NOT_FOUND,
                "Net was not found",
                details={"net": net_name},
            )
        return match

    def analyze(self, session_id: str) -> dict[str, object]:
        """Produce deterministic observations without electrical design guesses."""
        summary = self.summary(session_id)
        observations: list[str] = []
        unconnected = [net.name for net in summary.nets if len(net.pins) < 2]
        if unconnected:
            observations.append(f"{len(unconnected)} nets have fewer than two connected pins")
        missing_footprints = [
            item.reference
            for item in summary.components
            if not item.reference.startswith("#") and not item.footprint
        ]
        if missing_footprints:
            observations.append(f"{len(missing_footprints)} components have no footprint")
        return {
            "session_id": session_id,
            "component_count": len(summary.components),
            "net_count": len(summary.nets),
            "observations": observations,
            "evidence": {"unconnected_nets": unconnected, "missing_footprints": missing_footprints},
        }

    def run_erc(self, session_id: str) -> ErcReport:
        """Run ERC against the primary schematic without writing into the project."""
        session = self.get_session(session_id)
        return run_erc(detect_kicad().selected_cli, session.root_schematic)

    def run_drc(self, session_id: str) -> DrcReport:
        """Run PCB DRC without modifying the board or project."""
        session = self.get_session(session_id)
        return run_drc(detect_kicad().selected_cli, session.pcb_file)
