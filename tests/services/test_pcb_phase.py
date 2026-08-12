import shutil
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from copperbrain.adapters.routing_backend import RoutingBackend
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    ChangeStatus,
    DrcReport,
    DrcViolation,
    PcbPhaseChangeSet,
    PcbPhaseRequest,
    RoutingRequest,
    ValidationReport,
)
from copperbrain.services import pcb_phase
from copperbrain.services.outputs import publish_preview
from copperbrain.services.pcb_phase import PcbPhaseService, _PreparedPcbPhase
from copperbrain.services.pcb_routing import PcbRoutingService
from copperbrain.services.projects import ProjectService, aggregate_hash

FIXTURE = Path(__file__).parents[1] / "fixtures" / "kicad10_placement"
PROJECT_METADATA = Path(__file__).parents[1] / "fixtures" / "kicad10_minimal" / "demo.kicad_pro"
SCHEMATIC = Path(__file__).parents[1] / "fixtures" / "kicad10_minimal" / "demo.kicad_sch"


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

    class _StubRoutingBackend:
        """Only refill_zones is touched before the monkeypatched propose() short-circuits."""

        def refill_zones(self, pcb: Path) -> None:
            pass

    backend = cast(RoutingBackend, _StubRoutingBackend())
    service = PcbPhaseService(projects, data_dir, backend)

    captured: list[RoutingRequest] = []

    class _StopAfterCapture(Exception):
        pass

    def fake_propose(
        self: PcbRoutingService, session_id: str, request: RoutingRequest
    ) -> object:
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
