import errno
import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from copperbrain.adapters.kicad_detection import detect_kicad
from copperbrain.adapters.project_scaffold import ProjectScaffoldAdapter
from copperbrain.adapters.routing_backend import RoutingBackend
from copperbrain.adapters.schematic_api import SchematicApiAdapter
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    ChangeOperation,
    ChangeStatus,
    DrcReport,
    DrcViolation,
    ErcReport,
    ErrorCode,
    PcbLayoutChangeSet,
    PcbLayoutPlan,
    PcbPhaseChangeSet,
    PcbPhaseRequest,
    PlacementAnalysis,
    PlacementOperation,
    ProjectCreationSpec,
    ProjectSession,
    RectangularBoardOutline,
    RoutingRequest,
    ValidationReport,
)
from copperbrain.services import pcb_phase
from copperbrain.services.outputs import publish_preview
from copperbrain.services.pcb_layout import PcbLayoutService
from copperbrain.services.pcb_phase import PcbPhaseService, _PreparedPcbPhase
from copperbrain.services.pcb_routing import PcbRoutingService
from copperbrain.services.projects import ProjectService, aggregate_hash

FIXTURE = Path(__file__).parents[1] / "fixtures" / "kicad10_placement"
PROJECT_METADATA = Path(__file__).parents[1] / "fixtures" / "kicad10_minimal" / "demo.kicad_pro"
SCHEMATIC = Path(__file__).parents[1] / "fixtures" / "kicad10_minimal" / "demo.kicad_sch"


class _StubRoutingBackend:
    """Satisfies the constructor wiring; only refill_zones is ever reachable here."""

    def refill_zones(self, pcb: Path) -> None:
        pass


@pytest.fixture
def scaffolded_project_session(
    tmp_path: Path, kicad_symbol_libraries: None
) -> tuple[PcbPhaseService, ProjectSession]:
    """A freshly created project: an empty board plus two footprinted resistors.

    This is exactly the state ``prepare_project_creation`` leaves behind once the
    schematic gate has accepted some components — no footprints and no Edge.Cuts on
    the board — which is the only state the layout stage is allowed to run against.
    """
    destination = tmp_path / "bench"
    _project, schematic, _pcb = ProjectScaffoldAdapter().create(
        destination, ProjectCreationSpec(name="bench", copper_layers=2)
    )
    SchematicApiAdapter().apply(
        schematic,
        tuple(
            ChangeOperation(
                kind="add_component",
                target=reference,
                parameters={
                    "lib_id": "Device:R",
                    "value": "10k",
                    "x": x_mm,
                    "y": 50.0,
                    "footprint": "Resistor_SMD:R_0603_1608Metric",
                },
            )
            for reference, x_mm in (("R1", 50.0), ("R2", 70.0))
        ),
    )
    projects = ProjectService()
    session = projects.open_project(destination)
    service = PcbPhaseService(
        projects, tmp_path / "private", cast(RoutingBackend, _StubRoutingBackend())
    )
    return service, session


@pytest.mark.skipif(detect_kicad().selected_cli is None, reason="KiCad CLI is not installed")
def test_layout_stage_populates_an_empty_board(
    scaffolded_project_session: tuple[PcbPhaseService, ProjectSession],
) -> None:
    """The PCB gate must be reachable from a freshly created project.

    Without the layout stage every other stage is a dead end: placement iterates an
    empty footprint list and grounding refuses a board with no closed Edge.Cuts.
    """
    service, session = scaffolded_project_session
    request = PcbPhaseRequest(
        layout=PcbLayoutPlan(
            outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
            placements=(
                PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),
                PlacementOperation(reference="R2", x_mm=110.0, y_mm=100.0),
            ),
        ),
        require_board_complete=False,
    )

    change_set = service.prepare(session.id, request)

    assert "initialize rectangular PCB" in " ".join(change_set.semantic_diff)
    assert change_set.status is ChangeStatus.VALIDATED
    assert change_set.affected_files == (session.pcb_file,)
    assert len(change_set.child_change_set_ids) == 1

    assert session.pcb_file is not None
    board = service.adapter.summary(
        service._get(change_set.id).workspace / session.pcb_file.relative_to(session.root),
        session.id,
    )
    assert sorted(item.reference for item in board.footprints) == ["R1", "R2"]


@pytest.mark.skipif(detect_kicad().selected_cli is None, reason="KiCad CLI is not installed")
def test_layout_stage_reports_the_live_rule_file_it_migrated(
    scaffolded_project_session: tuple[PcbPhaseService, ProjectSession],
) -> None:
    """A migrated .kicad_dru must land in affected_files as a LIVE path, not a workspace one.

    The layout stage reports paths inside the aggregate's private workspace; mixing the
    two path spaces would make apply() copy over the wrong file or crash on relative_to.
    """
    service, session = scaffolded_project_session
    rules = session.root / "bench.kicad_dru"
    rules.write_text(
        """(version 1)
# BEGIN COPPERBRAIN MANAGED RULES
(rule "Copperbrain_HV"
  (condition "A.hasNetclass('HV')")
  (constraint clearance (min 0.6mm))
)
# END COPPERBRAIN MANAGED RULES
""",
        encoding="utf-8",
    )
    original_rules = rules.read_bytes()
    # The rule file has to be part of the session's hashes or prepare() reports a conflict.
    session = service.projects.open_project(session.root)
    request = PcbPhaseRequest(
        layout=PcbLayoutPlan(
            outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
            placements=(
                PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),
                PlacementOperation(reference="R2", x_mm=110.0, y_mm=100.0),
            ),
        ),
        require_board_complete=False,
    )

    change_set = service.prepare(session.id, request)

    assert change_set.affected_files == (session.pcb_file, rules)
    assert "managed pair rules" in " ".join(change_set.semantic_diff)
    # prepare() is non-destructive: the live rule file is only touched by apply().
    assert rules.read_bytes() == original_rules


def test_aggregate_pcb_acceptance_is_atomic_persistent_and_reversible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None
    original = session.pcb_file.read_bytes()

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)
    workspace_pcb = workspace / session.pcb_file.relative_to(session.root)
    workspace_pcb.write_bytes(original + b"\n")

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=PcbPhaseRequest(
            routing_batches=(RoutingRequest(nets=("/SIG",), require_complete=False),),
            require_board_complete=False,
        ),
        affected_files=(session.pcb_file,),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        metrics_run_ids=(uuid.uuid4().hex,),
        semantic_diff=("Composed grounding and one routing batch",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)
    publish_preview(workspace, project_root, identifier, phase="pcb")

    with pytest.raises(CopperbrainError, match="acceptance"):
        service.apply(identifier, confirmed=False, editor_closed=True)
    assert session.pcb_file.read_bytes() == original

    monkeypatch.setattr(service, "validate", lambda _identifier: ValidationReport(valid=True))
    applied = service.apply(identifier, confirmed=True, editor_closed=True)
    assert applied.status is ChangeStatus.APPLIED
    assert session.pcb_file.read_bytes() == original + b"\n"

    restarted_projects = ProjectService()
    restarted = PcbPhaseService(restarted_projects, data_dir, backend)
    rolled_back = restarted.rollback(identifier, confirmed=True, editor_closed=True)
    assert rolled_back.status is ChangeStatus.ROLLED_BACK
    assert session.pcb_file.read_bytes() == original


def test_rollback_deletes_files_the_change_created_and_restores_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The layout stage can add a file the live project never had (a .kicad_dru).

    Snapshotting must tolerate its absence, and rollback must delete it rather than
    look for it in a snapshot that never contained it — otherwise a rolled-back
    project keeps a file the user never accepted.
    """
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None
    original = session.pcb_file.read_bytes()

    rules = project_root / "placement.kicad_dru"
    assert not rules.exists()

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)
    workspace_pcb = workspace / session.pcb_file.relative_to(session.root)
    workspace_pcb.write_bytes(original + b"\n")
    (workspace / "placement.kicad_dru").write_text("(version 1)\n", encoding="utf-8")

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=PcbPhaseRequest(
            layout=PcbLayoutPlan(
                outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
                placements=(PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),),
            ),
            require_board_complete=False,
        ),
        affected_files=(session.pcb_file, rules),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        semantic_diff=("initialize rectangular PCB 60 x 40 mm",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)
    publish_preview(workspace, project_root, identifier, phase="pcb")

    monkeypatch.setattr(service, "validate", lambda _identifier: ValidationReport(valid=True))
    service.apply(identifier, confirmed=True, editor_closed=True)
    assert session.pcb_file.read_bytes() == original + b"\n"
    assert rules.read_text(encoding="utf-8") == "(version 1)\n"

    # Rolling back from a cold service proves created_files survived _persist/_load.
    restarted = PcbPhaseService(ProjectService(), data_dir, backend)
    rolled_back = restarted.rollback(identifier, confirmed=True, editor_closed=True)

    assert rolled_back.status is ChangeStatus.ROLLED_BACK
    assert session.pcb_file.read_bytes() == original
    assert not rules.exists()


def test_apply_refuses_a_file_expected_to_remain_absent_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file created after preview is stale input, not permission to overwrite it."""
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None
    original = session.pcb_file.read_bytes()

    rules = project_root / "placement.kicad_dru"
    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)
    (workspace / "placement.kicad_dru").write_text("prepared rules\n", encoding="utf-8")

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=PcbPhaseRequest(
            layout=PcbLayoutPlan(
                outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
                placements=(PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),),
            ),
            require_board_complete=False,
        ),
        affected_files=(session.pcb_file, rules),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        semantic_diff=("initialize rectangular PCB 60 x 40 mm",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(
        change_set=change_set,
        workspace=workspace,
        expected_absent_files=(rules,),
    )
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)
    publish_preview(workspace, project_root, identifier, phase="pcb")

    restarted = PcbPhaseService(ProjectService(), data_dir, backend)
    # Load the persisted precondition first. The real race is a file created while this
    # recovered session remains active; a fresh open after creation also catches it in hashes.
    assert restarted._get(identifier).expected_absent_files == (rules,)
    rules.write_text("user rules\n", encoding="utf-8")
    monkeypatch.setattr(restarted, "validate", lambda _identifier: ValidationReport(valid=True))

    with pytest.raises(CopperbrainError, match="change set is stale") as caught:
        restarted.apply(identifier, confirmed=True, editor_closed=True)

    assert caught.value.error.code is ErrorCode.CONFLICT
    assert restarted._get(identifier).change_set.status is ChangeStatus.STALE
    assert rules.read_text(encoding="utf-8") == "user rules\n"
    assert session.pcb_file.read_bytes() == original


def test_atomic_create_race_preserves_the_external_file_and_unwinds_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-clobber publication also closes the race after the stale check."""
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None
    original = session.pcb_file.read_bytes()

    rules = project_root / "placement.kicad_dru"
    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)
    workspace_pcb = workspace / session.pcb_file.relative_to(session.root)
    workspace_pcb.write_bytes(original + b"\n")
    (workspace / "placement.kicad_dru").write_text("prepared rules\n", encoding="utf-8")

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=PcbPhaseRequest(
            layout=PcbLayoutPlan(
                outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
                placements=(PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),),
            ),
            require_board_complete=False,
        ),
        affected_files=(session.pcb_file, rules),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        semantic_diff=("initialize rectangular PCB 60 x 40 mm",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(
        change_set=change_set,
        workspace=workspace,
        expected_absent_files=(rules,),
    )
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)
    publish_preview(workspace, project_root, identifier, phase="pcb")
    monkeypatch.setattr(service, "validate", lambda _identifier: ValidationReport(valid=True))

    real_link = pcb_phase.os.link

    def racing_link(source: str | Path, destination: str | Path) -> None:
        Path(destination).write_text("external rules\n", encoding="utf-8")
        real_link(source, destination)

    monkeypatch.setattr(pcb_phase.os, "link", racing_link)

    with pytest.raises(CopperbrainError, match="became stale") as caught:
        service.apply(identifier, confirmed=True, editor_closed=True)

    assert caught.value.error.code is ErrorCode.CONFLICT
    assert caught.value.error.details["file"] == "placement.kicad_dru"
    assert rules.read_text(encoding="utf-8") == "external rules\n"
    assert session.pcb_file.read_bytes() == original
    assert service._get(identifier).change_set.status is ChangeStatus.STALE


def test_layout_stage_refuses_a_file_the_pcb_gate_cannot_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrecognised affected file must refuse, not be silently dropped.

    A child stage's affected_files is its declaration of what has to reach the live
    project. Dropping an entry would leave the live project differing from the very
    workspace that was DRC'd, previewed, and approved -- the exact failure this gate
    exists to prevent -- so the allowlist refuses by construction instead of relying
    on a validator in another module.
    """
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)

    plan = PcbLayoutPlan(
        outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
        placements=(PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),),
    )

    def fake_prepare(
        self: PcbLayoutService, session_id: str, layout_plan: PcbLayoutPlan
    ) -> PcbLayoutChangeSet:
        layout_session = self.projects.get_session(session_id)
        assert layout_session.pcb_file is not None
        return PcbLayoutChangeSet(
            id=uuid.uuid4().hex,
            session_id=session_id,
            project_hash=aggregate_hash(layout_session.hashes),
            plan=layout_plan,
            # A stage that grew a schematic-affecting output: the PCB gate cannot
            # carry a .kicad_sch, so it must refuse the whole change set.
            affected_files=(layout_session.pcb_file, layout_session.schematic_files[0]),
            source_hashes=layout_session.hashes,
            semantic_diff=("initialize rectangular PCB 60 x 40 mm",),
            risks=("The generated PCB is intentionally unrouted",),
            validation_report=ValidationReport(valid=True),
            erc=ErcReport(available=True),
            drc=DrcReport(available=True),
            placement_analysis=PlacementAnalysis(session_id=session_id, score=100),
            preview_directory=tmp_path / "preview",
            status=ChangeStatus.VALIDATED,
        )

    applied: list[str] = []

    def fail_if_applied(
        self: PcbLayoutService, change_set_id: str, *, confirmed: bool, editor_closed: bool
    ) -> PcbLayoutChangeSet:
        applied.append(change_set_id)
        raise AssertionError("the refusal must happen before the workspace is mutated")

    monkeypatch.setattr(PcbLayoutService, "prepare", fake_prepare)
    monkeypatch.setattr(PcbLayoutService, "apply", fail_if_applied)

    service = PcbPhaseService(
        projects, tmp_path / "private", cast(RoutingBackend, _StubRoutingBackend())
    )
    request = PcbPhaseRequest(layout=plan, require_board_complete=False)

    with pytest.raises(CopperbrainError, match="cannot apply") as caught:
        service.prepare(session.id, request)

    assert caught.value.error.code is ErrorCode.CONFLICT
    assert caught.value.error.details["file"] == "placement.kicad_sch"
    assert not applied


def test_is_absent_never_calls_an_unreadable_file_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a real absence may classify a file as created.

    Misclassifying an existing-but-unreadable file would make rollback unlink a file
    the user actually had, with no snapshot entry to restore it from. This is the
    single route by which a pre-existing file can reach a delete, so it must fail
    loudly instead of guessing.
    """
    present = tmp_path / "present.kicad_dru"
    present.write_text("(version 1)\n", encoding="utf-8")

    assert pcb_phase._is_absent(tmp_path / "missing.kicad_dru") is True
    assert pcb_phase._is_absent(present) is False

    def unstattable(self: Path, *args: object, **kwargs: object) -> object:
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(Path, "stat", unstattable)

    # This is the trap: for the errors pathlib deliberately ignores -- a stale
    # descriptor, a not-ready network share -- is_file() answers "missing" for a
    # file that is really there. _is_absent must propagate instead.
    assert present.is_file() is False
    with pytest.raises(OSError, match="bad file descriptor"):
        pcb_phase._is_absent(present)


def test_apply_unwinds_a_partial_copy_and_leaves_no_created_file_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mid-loop copy failure must restore what existed and remove what it created."""
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None
    original = session.pcb_file.read_bytes()

    rules = project_root / "placement.kicad_dru"
    assert not rules.exists()

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)
    workspace_pcb = workspace / session.pcb_file.relative_to(session.root)
    workspace_pcb.write_bytes(original + b"\n")
    (workspace / "placement.kicad_dru").write_text("(version 1)\n", encoding="utf-8")

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=PcbPhaseRequest(
            layout=PcbLayoutPlan(
                outline=RectangularBoardOutline(width_mm=60.0, height_mm=40.0),
                placements=(PlacementOperation(reference="R1", x_mm=100.0, y_mm=100.0),),
            ),
            require_board_complete=False,
        ),
        affected_files=(session.pcb_file, rules),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        semantic_diff=("initialize rectangular PCB 60 x 40 mm",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)
    publish_preview(workspace, project_root, identifier, phase="pcb")
    monkeypatch.setattr(service, "validate", lambda _identifier: ValidationReport(valid=True))

    real_atomic_copy = pcb_phase._atomic_copy

    def failing_create(source: Path, destination: Path) -> None:
        if destination == rules:
            raise OSError("simulated copy failure")
        real_atomic_copy(source, destination)

    monkeypatch.setattr(pcb_phase, "_atomic_create", failing_create)

    with pytest.raises(OSError, match="simulated copy failure"):
        service.apply(identifier, confirmed=True, editor_closed=True)

    assert session.pcb_file.read_bytes() == original
    assert not rules.exists()
    assert service._get(identifier).change_set.status is ChangeStatus.VALIDATED


def test_validate_promotes_a_recovered_change_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)

    # Stub DRC so this test exercises the promotion logic deterministically without
    # spawning the real KiCad CLI. The workspace PCB is byte-identical to the live
    # board, so a real DRC comparison would report no new errors either way.
    monkeypatch.setattr(
        pcb_phase, "detect_kicad", lambda: SimpleNamespace(selected_cli=Path("kicad-cli"))
    )
    monkeypatch.setattr(pcb_phase, "run_drc", lambda cli, pcb: DrcReport(available=True))

    request = PcbPhaseRequest(
        routing_batches=(RoutingRequest(nets=("/SIG",), require_complete=False),),
        require_board_complete=False,
    )
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=request,
        affected_files=(session.pcb_file,),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        metrics_run_ids=(),
        semantic_diff=("Composed grounding and one routing batch",),
        risks=("Engineering review remains required",),
        # This is what prepare() would have recorded for a transient failure: a
        # failing report and a PREPARED status, even though the workspace itself
        # (copied byte-for-byte from the live board) is actually fine.
        validation_report=ValidationReport(valid=False),
        drc=DrcReport(available=False),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.PREPARED,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)

    assert service._get(identifier).change_set.status is ChangeStatus.PREPARED

    report = service.validate(identifier)

    assert report.valid is True
    assert service._get(identifier).change_set.status is ChangeStatus.VALIDATED

    # The promotion must survive an MCP restart, not just live in the in-memory cache.
    restarted = PcbPhaseService(ProjectService(), data_dir, backend)
    assert restarted._get(identifier).change_set.status is ChangeStatus.VALIDATED


def test_validate_demotes_a_change_set_that_stops_validating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)

    monkeypatch.setattr(
        pcb_phase, "detect_kicad", lambda: SimpleNamespace(selected_cli=Path("kicad-cli"))
    )

    # The baseline (live) board comes back clean; the workspace copy reports a new
    # blocking DRC error, so the re-validation must find a regression and fail.
    def run_drc_stub(cli: Path, pcb: Path | None) -> DrcReport:
        if pcb == session.pcb_file:
            return DrcReport(available=True)
        return DrcReport(
            available=True,
            violations=(
                DrcViolation(code="clearance", message="Clearance violation", severity="error"),
            ),
        )

    monkeypatch.setattr(pcb_phase, "run_drc", run_drc_stub)

    request = PcbPhaseRequest(
        routing_batches=(RoutingRequest(nets=("/SIG",), require_complete=False),),
        require_board_complete=False,
    )
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=request,
        affected_files=(session.pcb_file,),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        metrics_run_ids=(),
        semantic_diff=("Composed grounding and one routing batch",),
        risks=("Engineering review remains required",),
        # This is what prepare() recorded when the workspace last validated cleanly.
        # A DRC regression discovered on re-validation must demote this back to
        # PREPARED rather than leaving it (wrongly) VALIDATED for apply() to accept.
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.VALIDATED,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)

    assert service._get(identifier).change_set.status is ChangeStatus.VALIDATED

    report = service.validate(identifier)

    assert report.valid is False
    assert service._get(identifier).change_set.status is ChangeStatus.PREPARED

    # The demotion must survive an MCP restart, not just live in the in-memory cache.
    restarted = PcbPhaseService(ProjectService(), data_dir, backend)
    assert restarted._get(identifier).change_set.status is ChangeStatus.PREPARED


def test_validate_leaves_an_applied_change_set_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")
    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None

    data_dir = tmp_path / "private"
    identifier = uuid.uuid4().hex
    workspace = data_dir / "workspaces" / identifier
    shutil.copytree(project_root, workspace)

    backend = cast(RoutingBackend, object())
    service = PcbPhaseService(projects, data_dir, backend)

    monkeypatch.setattr(
        pcb_phase, "detect_kicad", lambda: SimpleNamespace(selected_cli=Path("kicad-cli"))
    )
    monkeypatch.setattr(pcb_phase, "run_drc", lambda cli, pcb: DrcReport(available=True))

    request = PcbPhaseRequest(
        routing_batches=(RoutingRequest(nets=("/SIG",), require_complete=False),),
        require_board_complete=False,
    )
    change_set = PcbPhaseChangeSet(
        id=identifier,
        session_id=session.id,
        project_hash=aggregate_hash(session.hashes),
        request=request,
        affected_files=(session.pcb_file,),
        source_hashes=session.hashes,
        child_change_set_ids=(uuid.uuid4().hex,),
        metrics_run_ids=(),
        semantic_diff=("Composed grounding and one routing batch",),
        risks=("Engineering review remains required",),
        validation_report=ValidationReport(valid=True),
        drc=DrcReport(available=True),
        routing_analysis=service.adapter.analyze_routing(session.pcb_file, session.id),
        preview_directory=project_root / "copperbrain-output" / "previews" / "pcb",
        status=ChangeStatus.APPLIED,
        snapshot_id=uuid.uuid4().hex,
    )
    prepared = _PreparedPcbPhase(change_set=change_set, workspace=workspace)
    service._changes[identifier] = prepared
    service._persist(prepared, project_root)

    # apply() calls validate() internally after its own status check; an unguarded
    # promotion here would corrupt an APPLIED change set mid-apply.
    report = service.validate(identifier)

    assert report.valid is True
    assert service._get(identifier).change_set.status is ChangeStatus.APPLIED


def test_grounding_is_omitted_when_the_request_leaves_it_unset() -> None:
    request = PcbPhaseRequest(routing_batches=(RoutingRequest(nets=("SIG",)),))

    assert request.grounding is None


def test_prepare_excludes_existing_zone_nets_when_grounding_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping grounding on a board that already has copper zones must still keep
    the router off those nets: their zone nets have to reach every routing batch's
    excluded_plane_nets, or the router will try to route straight through a pour."""
    project_root = tmp_path / "live"
    shutil.copytree(FIXTURE, project_root)
    shutil.copy2(PROJECT_METADATA, project_root / "placement.kicad_pro")
    shutil.copy2(SCHEMATIC, project_root / "placement.kicad_sch")

    # The shared fixture board has zero zones and only a "GND" net. Inject a
    # pre-existing GND copper zone directly into the live board, the way a prior
    # prepare_pcb_acceptance (or a hand-drawn pour) would have left it.
    pcb = project_root / "placement.kicad_pcb"
    text = pcb.read_text(encoding="utf-8-sig")
    zone = (
        '  (zone (net 1) (net_name "GND") (layer "F.Cu") '
        "(polygon (pts (xy 0.5 0.5) (xy 39.5 0.5) (xy 39.5 29.5) (xy 0.5 29.5))))"
    )
    closing = text.rfind(")")
    pcb.write_text(text[:closing].rstrip() + "\n" + zone + "\n)\n", encoding="utf-8")

    projects = ProjectService()
    session = projects.open_project(project_root)
    assert session.pcb_file is not None

    data_dir = tmp_path / "private"

    # Only refill_zones is touched before the monkeypatched propose() short-circuits.
    backend = cast(RoutingBackend, _StubRoutingBackend())
    service = PcbPhaseService(projects, data_dir, backend)

    captured: list[RoutingRequest] = []

    class _StopAfterCapture(Exception):
        pass

    def fake_propose(self: PcbRoutingService, session_id: str, request: RoutingRequest) -> object:
        captured.append(request)
        raise _StopAfterCapture

    monkeypatch.setattr(PcbRoutingService, "propose", fake_propose)

    request = PcbPhaseRequest(
        routing_batches=(RoutingRequest(nets=("/SIG",), require_complete=False),),
        require_board_complete=False,
    )

    with pytest.raises(_StopAfterCapture):
        service.prepare(session.id, request)

    assert len(captured) == 1
    assert "GND" in captured[0].excluded_plane_nets
