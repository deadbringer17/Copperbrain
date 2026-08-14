"""Aggregate layout, placement, grounding, and routing behind one PCB acceptance gate."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from copperbrain.adapters.kicad_cli import export_pcb_pdf, run_drc
from copperbrain.adapters.kicad_detection import detect_kicad
from copperbrain.adapters.pcb_design import PcbFileAdapter
from copperbrain.adapters.routing_backend import RoutingBackend
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    ChangeStatus,
    DrcReport,
    ErrorCode,
    PcbPhaseChangeRecord,
    PcbPhaseChangeSet,
    PcbPhaseRequest,
    ProjectSession,
    ValidationReport,
)
from copperbrain.services.editor_state import require_editor_closed
from copperbrain.services.outputs import (
    PROJECT_COPY_IGNORE,
    publish_preview,
    require_current_preview,
)
from copperbrain.services.pcb_design import PcbDesignService
from copperbrain.services.pcb_grounding import PcbGroundingService
from copperbrain.services.pcb_layout import PcbLayoutService
from copperbrain.services.pcb_routing import PcbRoutingService
from copperbrain.services.projects import ProjectService, aggregate_hash, hash_file


@dataclass
class _PreparedPcbPhase:
    change_set: PcbPhaseChangeSet
    workspace: Path
    snapshot: Path | None = None
    #: Files proven absent at prepare time. ``None`` preserves legacy-record behavior.
    expected_absent_files: tuple[Path, ...] | None = None
    #: Affected files that were absent from the live project when apply() ran.
    created_files: tuple[Path, ...] = ()


def _is_absent(path: Path) -> bool:
    """Report whether a path is genuinely missing rather than merely unreadable.

    ``Path.is_file()`` answers ``False`` for a whole family of stat failures it
    deems ignorable -- a stale descriptor, a not-ready or unresolvable network
    share -- so a file that exists but cannot be stat'd would be mistaken for one
    this change created, and rollback would delete a file the user actually had.
    Only a real absence counts here; every other error propagates and aborts the
    apply before anything is written.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def _atomic_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(descriptor)
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _atomic_create(source: Path, destination: Path) -> None:
    """Publish a complete file atomically, refusing to replace an existing path."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(descriptor)
    linked = False
    try:
        shutil.copy2(source, temporary)
        # A same-directory hard link atomically exposes the fully written file and fails
        # if another process created the destination after our absence check.
        os.link(temporary, destination)
        linked = True
    finally:
        try:
            Path(temporary).unlink(missing_ok=True)
        except OSError:
            # Once linked, the complete destination is already committed. A failure to remove
            # only the private temporary name must not make the caller roll back that file as if
            # publication had failed.
            if not linked:
                raise


class PcbPhaseService:
    """Compose all post-rule PCB mutations and expose one final atomic apply."""

    def __init__(
        self,
        projects: ProjectService,
        data_dir: Path,
        routing_backend: RoutingBackend,
    ) -> None:
        self.projects = projects
        self.data_dir = data_dir
        self.routing_backend = routing_backend
        self.adapter = PcbFileAdapter()
        self._changes: dict[str, _PreparedPcbPhase] = {}

    @property
    def _records_dir(self) -> Path:
        return self.data_dir / "pcb-phase-changes"

    def _record_path(self, change_set_id: str) -> Path:
        if re.fullmatch(r"[0-9a-f]{32}", change_set_id) is None:
            raise CopperbrainError(ErrorCode.INVALID_INPUT, "PCB phase identifier is invalid")
        return self._records_dir / f"{change_set_id}.json"

    @staticmethod
    def _current_hashes(session: ProjectSession) -> dict[str, str]:
        relative_paths = set(session.hashes)
        # Detect source files created after open_project as well as edits/deletions of the
        # original set. In particular, a newly introduced design-rules file must make a
        # prepared layout stale instead of being silently adopted as an apply target.
        for pattern in ("*.kicad_pro", "*.pro", "*.kicad_sch", "*.kicad_pcb", "*.kicad_dru"):
            relative_paths.update(
                str(path.relative_to(session.root)) for path in session.root.glob(pattern)
            )
        return {
            relative: hash_file(session.root / relative)
            for relative in sorted(relative_paths)
            if (session.root / relative).is_file()
        }

    def _persist(self, prepared: _PreparedPcbPhase, project_root: Path) -> None:
        root = project_root.resolve()
        record = PcbPhaseChangeRecord(
            project_root=root,
            workspace=prepared.workspace.resolve(),
            affected_relative_files=tuple(
                path.resolve().relative_to(root) for path in prepared.change_set.affected_files
            ),
            expected_absent_relative_files=(
                tuple(path.resolve().relative_to(root) for path in prepared.expected_absent_files)
                if prepared.expected_absent_files is not None
                else None
            ),
            created_relative_files=tuple(
                path.resolve().relative_to(root) for path in prepared.created_files
            ),
            change_set=prepared.change_set,
            snapshot=prepared.snapshot.resolve() if prepared.snapshot is not None else None,
        )
        path = self._record_path(prepared.change_set.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(record.model_dump_json(indent=2))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _load(self, change_set_id: str) -> _PreparedPcbPhase:
        try:
            record = PcbPhaseChangeRecord.model_validate_json(
                self._record_path(change_set_id).read_text(encoding="utf-8")
            )
        except FileNotFoundError as exc:
            raise CopperbrainError(
                ErrorCode.NOT_FOUND, "PCB phase change set was not found"
            ) from exc
        except (OSError, ValueError) as exc:
            raise CopperbrainError(
                ErrorCode.VALIDATION_FAILED,
                "Persisted PCB phase change set is invalid",
                details={"reason": str(exc)},
            ) from exc
        workspace = record.workspace.resolve()
        private_root = (self.data_dir / "workspaces").resolve()
        if not workspace.is_relative_to(private_root) or not workspace.is_dir():
            raise CopperbrainError(ErrorCode.CONFLICT, "PCB phase workspace is unavailable")
        session = self.projects.open_project(record.project_root)
        affected = tuple(session.root / path for path in record.affected_relative_files)
        prepared = _PreparedPcbPhase(
            change_set=record.change_set.model_copy(
                update={"session_id": session.id, "affected_files": affected}
            ),
            workspace=workspace,
            snapshot=record.snapshot.resolve() if record.snapshot is not None else None,
            expected_absent_files=(
                tuple(session.root / path for path in record.expected_absent_relative_files)
                if record.expected_absent_relative_files is not None
                else None
            ),
            created_files=tuple(session.root / path for path in record.created_relative_files),
        )
        self._changes[change_set_id] = prepared
        return prepared

    def _get(self, change_set_id: str) -> _PreparedPcbPhase:
        try:
            return self._changes[change_set_id]
        except KeyError:
            return self._load(change_set_id)

    @staticmethod
    def _restore(
        project_root: Path,
        snapshot: Path,
        affected_files: tuple[Path, ...],
        created_files: tuple[Path, ...],
    ) -> None:
        """Undo an apply: restore what existed before and delete what it created."""
        for affected in affected_files:
            if affected in created_files:
                affected.unlink(missing_ok=True)
            else:
                _atomic_copy(snapshot / affected.relative_to(project_root), affected)

    @staticmethod
    def _new_errors(before: DrcReport, after: DrcReport) -> Counter[tuple[str | None, str]]:
        baseline = Counter(
            (item.code, item.message) for item in before.violations if item.severity == "error"
        )
        generated = Counter(
            (item.code, item.message) for item in after.violations if item.severity == "error"
        )
        return generated - baseline

    def prepare(self, session_id: str, request: PcbPhaseRequest) -> PcbPhaseChangeSet:
        """Build the complete post-rule PCB in one private, restart-safe workspace."""
        session = self.projects.get_session(session_id)
        if session.pcb_file is None or not session.pcb_file.is_file():
            raise CopperbrainError(ErrorCode.NOT_FOUND, "PCB acceptance requires an existing PCB")
        current = self._current_hashes(session)
        if current != session.hashes:
            raise CopperbrainError(
                ErrorCode.CONFLICT,
                "Project changed after the session was opened",
                actionable_hint="Open the project again before preparing PCB acceptance.",
            )
        identifier = uuid.uuid4().hex
        workspace = self.data_dir / "workspaces" / identifier
        workspace.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(session.root, workspace, ignore=PROJECT_COPY_IGNORE)
        child_data = self.data_dir / "pcb-phase-child-state" / identifier
        child_ids: list[str] = []
        metrics_run_ids: list[str] = []
        semantic_diff: list[str] = []

        workspace_projects = ProjectService()
        workspace_session = workspace_projects.open_project(workspace)
        # open_project resolves its argument, so child change sets report paths under
        # this root rather than under `workspace` verbatim. Keep it for the one
        # translation back into live-project paths that the layout stage needs.
        workspace_root = workspace_session.root
        design = PcbDesignService(
            workspace_projects,
            child_data,
            zone_refiller=self.routing_backend.refill_zones,
            publish_artifacts=False,
        )
        grounding = PcbGroundingService(
            workspace_projects, design, child_data, publish_artifacts=False
        )
        routing = PcbRoutingService(
            workspace_projects,
            self.data_dir,
            routing_backend=self.routing_backend,
            publish_artifacts=False,
        )
        layout = PcbLayoutService(
            workspace_projects,
            child_data,
            publish_artifacts=False,
            require_placement_score=False,
        )

        # Layout runs first: it is the only stage that can turn a freshly created,
        # footprint-free board into something the later stages can operate on.
        extra_affected: list[Path] = []
        if request.layout is not None:
            layout_change = layout.prepare(workspace_session.id, request.layout)
            if layout_change.status is not ChangeStatus.VALIDATED:
                raise CopperbrainError(
                    ErrorCode.VALIDATION_FAILED,
                    "Aggregate PCB layout did not validate",
                    actionable_hint=(
                        "Review validation_report.messages: every schematic footprint needs "
                        "exactly one placement inside the outline."
                    ),
                    details={
                        "change_set_id": layout_change.id,
                        "messages": layout_change.validation_report.messages,
                    },
                )
            # A child stage's affected_files declares what must reach the live project
            # for the change to be coherent. Refuse anything this gate cannot carry
            # rather than dropping it, which would leave the live project silently
            # different from the workspace that was DRC'd, previewed, and approved.
            # These are workspace paths; prepare() translates them to live paths below.
            for workspace_file in layout_change.affected_files:
                if workspace_file.suffix == ".kicad_pcb":
                    continue  # already carried by live_pcb
                if workspace_file.suffix == ".kicad_dru":
                    extra_affected.append(workspace_file)
                    continue
                raise CopperbrainError(
                    ErrorCode.CONFLICT,
                    "Layout stage reported a file the PCB gate cannot apply",
                    actionable_hint=(
                        "Schematic-affecting changes belong to prepare_schematic_change, "
                        "not the PCB acceptance gate."
                    ),
                    details={
                        "change_set_id": layout_change.id,
                        "file": workspace_file.name,
                    },
                )
            layout.apply(layout_change.id, confirmed=True, editor_closed=True)
            child_ids.append(layout_change.id)
            semantic_diff.extend(layout_change.semantic_diff)
            workspace_session = workspace_projects.open_project(workspace)

        if request.placement_operations:
            placement_change = design.prepare(workspace_session.id, request.placement_operations)
            if placement_change.status is not ChangeStatus.VALIDATED:
                raise CopperbrainError(
                    ErrorCode.VALIDATION_FAILED,
                    "Aggregate PCB placement did not validate",
                    details={"change_set_id": placement_change.id},
                )
            design.apply(placement_change.id, confirmed=True, editor_closed=True)
            child_ids.append(placement_change.id)
            semantic_diff.extend(placement_change.semantic_diff)
            workspace_session = workspace_projects.open_project(workspace)

        reviewed_ground_planes: tuple[str, ...] = ()
        if request.grounding is not None:
            grounding_change = grounding.prepare(workspace_session.id, request.grounding)
            if grounding_change.status is not ChangeStatus.VALIDATED:
                raise CopperbrainError(
                    ErrorCode.VALIDATION_FAILED,
                    "Aggregate PCB grounding did not validate",
                    details={"change_set_id": grounding_change.id},
                )
            grounding.apply(grounding_change.id, confirmed=True, editor_closed=True)
            child_ids.append(grounding_change.id)
            semantic_diff.extend(grounding_change.semantic_diff)
            workspace_session = workspace_projects.open_project(workspace)
            reviewed_ground_planes = tuple(
                sorted(
                    domain.net_name
                    for domain in grounding_change.plan.domains
                    if domain.plane_layers
                )
            )

        if request.grounding is None:
            workspace_pcb = workspace_session.pcb_file
            assert workspace_pcb is not None
            reviewed_ground_planes = self.adapter.zone_net_names(workspace_pcb)

        for batch in request.routing_batches:
            routing_batch = batch.model_copy(
                update={
                    "excluded_plane_nets": tuple(
                        sorted(set(batch.excluded_plane_nets) | set(reviewed_ground_planes))
                    )
                }
            )
            plan = routing.propose(workspace_session.id, routing_batch)
            if plan.metrics_run_id is not None:
                metrics_run_ids.append(plan.metrics_run_id)
            routing_change = routing.prepare(workspace_session.id, plan)
            if routing_change.status is not ChangeStatus.VALIDATED:
                raise CopperbrainError(
                    ErrorCode.VALIDATION_FAILED,
                    "Aggregate PCB routing batch did not validate",
                    details={
                        "change_set_id": routing_change.id,
                        "target_nets": routing_change.plan.target_nets,
                    },
                )
            routing.apply(routing_change.id, confirmed=True, editor_closed=True)
            child_ids.append(routing_change.id)
            semantic_diff.extend(routing_change.semantic_diff)
            workspace_session = workspace_projects.open_project(workspace)

        temporary_pcb = workspace_session.pcb_file
        assert temporary_pcb is not None
        structural = self.adapter.validate(temporary_pcb)
        routing_analysis = self.adapter.analyze_routing(temporary_pcb, workspace_session.id)
        before_drc = run_drc(detect_kicad().selected_cli, session.pcb_file)
        after_drc = run_drc(detect_kicad().selected_cli, temporary_pcb)
        new_errors = self._new_errors(before_drc, after_drc)
        complete_ok = routing_analysis.complete or not request.require_board_complete
        validation = ValidationReport(
            valid=(
                structural.valid
                and after_drc.available
                and after_drc.error is None
                and not new_errors
                and complete_ok
            ),
            checks={
                **structural.checks,
                "drc_available": after_drc.available,
                "drc_command_ok": after_drc.error is None,
                "drc_no_new_errors": not new_errors,
                "board_routing_complete": routing_analysis.complete,
                "board_completion_required": request.require_board_complete,
            },
            messages=(
                *structural.messages,
                *(
                    (
                        f"Aggregate PCB leaves {routing_analysis.unrouted_connection_count} "
                        "connection(s) open",
                    )
                    if not complete_ok
                    else ()
                ),
                *(
                    f"New DRC error: {code or 'unknown'}: {message} (x{count})"
                    for (code, message), count in new_errors.items()
                ),
            ),
        )
        pdf = export_pcb_pdf(
            detect_kicad().selected_cli,
            temporary_pcb,
            workspace / "Copperbrain-PCB-acceptance-preview.pdf",
        )
        preview = publish_preview(workspace, session.root, identifier, phase="pcb")
        live_pcb = session.pcb_file
        affected_files: tuple[Path, ...] = (live_pcb,)
        for workspace_file in extra_affected:
            live_file = session.root / workspace_file.relative_to(workspace_root)
            if live_file not in affected_files:
                affected_files = (*affected_files, live_file)
        change_set = PcbPhaseChangeSet(
            id=identifier,
            session_id=session.id,
            project_hash=aggregate_hash(current),
            request=request,
            affected_files=affected_files,
            source_hashes=current,
            child_change_set_ids=tuple(child_ids),
            metrics_run_ids=tuple(metrics_run_ids),
            semantic_diff=tuple(semantic_diff),
            risks=(
                "One approval applies every supplied layout, placement, grounding, and "
                "routing stage",
                "A clean DRC does not certify SI, PI, EMC, thermal, impedance, or DFM behavior",
                "KiCad must be saved and closed before the aggregate apply",
            ),
            validation_report=validation,
            drc=after_drc,
            routing_analysis=routing_analysis,
            preview_directory=preview,
            preview_pdf=preview / pdf.relative_to(workspace),
            status=ChangeStatus.VALIDATED if validation.valid else ChangeStatus.PREPARED,
        )
        expected_absent_files = tuple(
            affected
            for affected in affected_files
            if str(affected.relative_to(session.root)) not in current
        )
        prepared = _PreparedPcbPhase(
            change_set=change_set,
            workspace=workspace,
            expected_absent_files=expected_absent_files,
        )
        self._changes[identifier] = prepared
        self._persist(prepared, session.root)
        return change_set

    def validate(self, change_set_id: str) -> ValidationReport:
        prepared = self._get(change_set_id)
        session = self.projects.get_session(prepared.change_set.session_id)
        if session.pcb_file is None:
            raise CopperbrainError(ErrorCode.NOT_FOUND, "PCB phase source board is unavailable")
        pcb = prepared.workspace / session.pcb_file.relative_to(session.root)
        structural = self.adapter.validate(pcb)
        routing = self.adapter.analyze_routing(pcb, session.id)
        baseline_drc = run_drc(detect_kicad().selected_cli, session.pcb_file)
        drc = run_drc(detect_kicad().selected_cli, pcb)
        new_errors = self._new_errors(baseline_drc, drc)
        complete_ok = routing.complete or not prepared.change_set.request.require_board_complete
        report = ValidationReport(
            valid=(
                structural.valid
                and drc.available
                and drc.error is None
                and not new_errors
                and complete_ok
            ),
            checks={
                **structural.checks,
                "drc_available": drc.available,
                "drc_command_ok": drc.error is None,
                "drc_no_new_errors": not new_errors,
                "board_routing_complete": routing.complete,
                "board_completion_required": prepared.change_set.request.require_board_complete,
            },
            messages=(
                *structural.messages,
                *(
                    (
                        f"Aggregate PCB leaves {routing.unrouted_connection_count} "
                        "connection(s) open",
                    )
                    if not complete_ok
                    else ()
                ),
                *(
                    f"New DRC error: {code or 'unknown'}: {message} (x{count})"
                    for (code, message), count in new_errors.items()
                ),
            ),
        )
        if prepared.change_set.status in {ChangeStatus.PREPARED, ChangeStatus.VALIDATED}:
            prepared.change_set = prepared.change_set.model_copy(
                update={
                    "status": (ChangeStatus.VALIDATED if report.valid else ChangeStatus.PREPARED),
                    "validation_report": report,
                }
            )
            self._persist(prepared, session.root)
        return report

    def apply(
        self, change_set_id: str, *, confirmed: bool, editor_closed: bool
    ) -> PcbPhaseChangeSet:
        """Apply the complete PCB workspace after the one allowed PCB acceptance."""
        if not confirmed:
            raise CopperbrainError(
                ErrorCode.CONFIRMATION_REQUIRED,
                "Final PCB acceptance is required",
            )
        prepared = self._get(change_set_id)
        change_set = prepared.change_set
        if change_set.status is not ChangeStatus.VALIDATED:
            raise CopperbrainError(ErrorCode.VALIDATION_FAILED, "PCB phase is not validated")
        require_current_preview(change_set.preview_directory, change_set.id)
        session = self.projects.get_session(change_set.session_id)
        require_editor_closed(
            session.root,
            attested_closed=editor_closed,
            editor_name="PCB Editor",
            pcb_only=True,
        )
        if self._current_hashes(session) != change_set.source_hashes:
            prepared.change_set = change_set.model_copy(update={"status": ChangeStatus.STALE})
            self._persist(prepared, session.root)
            raise CopperbrainError(ErrorCode.CONFLICT, "PCB phase change set is stale")
        if prepared.expected_absent_files is not None:
            unexpectedly_present = tuple(
                path for path in prepared.expected_absent_files if not _is_absent(path)
            )
            if unexpectedly_present:
                prepared.change_set = change_set.model_copy(update={"status": ChangeStatus.STALE})
                self._persist(prepared, session.root)
                raise CopperbrainError(
                    ErrorCode.CONFLICT,
                    "PCB phase change set is stale because a new target file now exists",
                    actionable_hint=(
                        "Open the project again and prepare a new PCB acceptance so the existing "
                        "file is included in the reviewed baseline."
                    ),
                    details={
                        "files": tuple(
                            str(path.relative_to(session.root)) for path in unexpectedly_present
                        )
                    },
                )
        validation = self.validate(change_set_id)
        if not validation.valid:
            raise CopperbrainError(ErrorCode.VALIDATION_FAILED, "PCB phase revalidation failed")
        snapshot_id = uuid.uuid4().hex
        snapshot = self.data_dir / "snapshots" / snapshot_id
        snapshot.mkdir(parents=True, exist_ok=False)
        # A layout stage can introduce a file the live project never had. It has no
        # snapshot entry, so record it now: rollback deletes it instead of restoring.
        created = (
            prepared.expected_absent_files
            if prepared.expected_absent_files is not None
            else tuple(affected for affected in change_set.affected_files if _is_absent(affected))
        )
        for affected in change_set.affected_files:
            relative = affected.relative_to(session.root)
            destination = snapshot / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Driven by `created` rather than a second probe: the snapshot and the
            # delete-on-rollback set must never disagree about a single file.
            if affected not in created:
                shutil.copy2(affected, destination)
        written_created: list[Path] = []
        active_affected: Path | None = None
        try:
            for affected in change_set.affected_files:
                active_affected = affected
                relative = affected.relative_to(session.root)
                if affected in created:
                    _atomic_create(prepared.workspace / relative, affected)
                    written_created.append(affected)
                else:
                    _atomic_copy(prepared.workspace / relative, affected)
        except Exception as exc:
            restore_targets = tuple(
                affected
                for affected in change_set.affected_files
                if affected not in created or affected in written_created
            )
            self._restore(session.root, snapshot, restore_targets, tuple(written_created))
            if isinstance(exc, FileExistsError):
                prepared.change_set = change_set.model_copy(update={"status": ChangeStatus.STALE})
                self._persist(prepared, session.root)
                raise CopperbrainError(
                    ErrorCode.CONFLICT,
                    "PCB phase change set became stale while creating a new target file",
                    actionable_hint=(
                        "Open the project again and prepare a new PCB acceptance so the existing "
                        "file is included in the reviewed baseline."
                    ),
                    details={
                        "file": (
                            str(active_affected.relative_to(session.root))
                            if active_affected is not None
                            else None
                        )
                    },
                ) from exc
            raise
        prepared.snapshot = snapshot
        prepared.created_files = created
        prepared.change_set = change_set.model_copy(
            update={"status": ChangeStatus.APPLIED, "snapshot_id": snapshot_id}
        )
        self._persist(prepared, session.root)
        return prepared.change_set

    def rollback(
        self, change_set_id: str, *, confirmed: bool, editor_closed: bool
    ) -> PcbPhaseChangeSet:
        """Restore the one aggregate PCB snapshot after an explicit rollback request."""
        if not confirmed:
            raise CopperbrainError(
                ErrorCode.CONFIRMATION_REQUIRED, "Rollback confirmation required"
            )
        prepared = self._get(change_set_id)
        if prepared.change_set.status is not ChangeStatus.APPLIED or prepared.snapshot is None:
            raise CopperbrainError(ErrorCode.CONFLICT, "Only an applied PCB phase can roll back")
        session = self.projects.get_session(prepared.change_set.session_id)
        require_editor_closed(
            session.root,
            attested_closed=editor_closed,
            editor_name="PCB Editor",
            pcb_only=True,
        )
        self._restore(
            session.root,
            prepared.snapshot,
            prepared.change_set.affected_files,
            prepared.created_files,
        )
        prepared.change_set = prepared.change_set.model_copy(
            update={"status": ChangeStatus.ROLLED_BACK}
        )
        self._persist(prepared, session.root)
        return prepared.change_set
