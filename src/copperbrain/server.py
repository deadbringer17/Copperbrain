"""Thin FastMCP transport layer."""

from __future__ import annotations

import functools
import hashlib
import json
import urllib.parse
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Annotated, Any, Literal, ParamSpec, TypeVar

import anyio
import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools.base import Tool
from mcp.types import ToolAnnotations
from pydantic import Field, TypeAdapter, ValidationError

from copperbrain.adapters.downloads import DownloadAdapter
from copperbrain.adapters.jlc_catalog import configured_catalog
from copperbrain.adapters.kicad_detection import detect_kicad as detect_kicad_service
from copperbrain.adapters.kicad_routing_tools import KiCadRoutingToolsAdapter
from copperbrain.config import Settings
from copperbrain.errors import CopperbrainError
from copperbrain.models import (
    BomLine,
    ChangeOperation,
    ComponentAssetBundle,
    ComponentCandidate,
    ErrorCode,
    GroundingRequest,
    ManufacturingProfile,
    NetRuleRequirement,
    PcbLayoutPlan,
    PcbPhaseRequest,
    PcbRuleSet,
    PlacementOperation,
    PlacementRequest,
    ProjectCreationSpec,
    RequirementSet,
    RoutingPlan,
    RoutingRequest,
    SymbolScaffoldRequest,
)
from copperbrain.services import engineering, evidence, intent
from copperbrain.services.assets import AssetService
from copperbrain.services.bom import enrich_bom, export_bom
from copperbrain.services.bom import estimate_bom_cost as estimate_bom
from copperbrain.services.bom import generate_bom as generate_bom_lines
from copperbrain.services.changes import ChangeService
from copperbrain.services.outputs import output_path
from copperbrain.services.pcb_design import PcbDesignService
from copperbrain.services.pcb_finalization import PcbFinalizationService
from copperbrain.services.pcb_grounding import PcbGroundingService
from copperbrain.services.pcb_layout import PcbLayoutService
from copperbrain.services.pcb_phase import PcbPhaseService
from copperbrain.services.pcb_routing import PcbRoutingService
from copperbrain.services.pcb_rules import PcbRuleService
from copperbrain.services.project_creation import ProjectCreationService
from copperbrain.services.projects import ProjectService, aggregate_hash
from copperbrain.services.sourcing import (
    CatalogCache,
    SourcingService,
)
from copperbrain.services.sourcing import (
    estimate_component_cost as estimate_one_component,
)
from copperbrain.services.symbol_scaffold import SymbolScaffoldService

INSTRUCTIONS = """\
Copperbrain performs safe, evidence-backed KiCad 10 work on a local project.

Workflow: open_project first for existing-project work and reuse its session_id. Project creation,
creation-status lookup, integration detection, and private symbol scaffolding do not need a project
session. Inspect and analyze before proposing anything. Mutations always follow prepare -> review
the returned preview and risks -> validate -> accept.

There are exactly three acceptance gates, and each one needs explicit user consent for
`confirmed`: accept_schematic (scaffold or schematic), accept_design_rules (widths, clearances,
vias, netclasses), and accept_pcb (one aggregate change set built by prepare_pcb_acceptance from
optional layout, placement, grounding, and routing stages). A newly created project has an empty
board: its first prepare_pcb_acceptance needs a `layout` stage.

rollback_accepted_phase is an explicit recovery command, not a fourth gate.

Costs are component-only: they exclude PCB, assembly, stencil, shipping, taxes, and duties. A
DRC-clean, fully connected board is not a production-ready board; assess_pcb_readiness lists the
engineering gates that remain unassessed.
"""

mcp = FastMCP("Copperbrain", instructions=INSTRUCTIONS)
settings = Settings.from_environment()
projects = ProjectService(session_dir=settings.data_dir / "sessions")
project_creation = ProjectCreationService(settings.data_dir)
assets = AssetService()
symbol_scaffolds = SymbolScaffoldService(settings.data_dir)
sourcing = SourcingService(
    configured_catalog(), CatalogCache(settings.cache_dir / "catalog.sqlite")
)
changes = ChangeService(projects, settings.data_dir)
pcb_rules = PcbRuleService(projects, settings.data_dir)
routing_backend = KiCadRoutingToolsAdapter.discover(
    settings.data_dir,
    explicit_root=settings.kicad_routing_tools_root,
    explicit_python=settings.kicad_routing_tools_python,
    timeout_seconds=settings.routing_timeout_seconds,
    stall_seconds=settings.routing_stall_seconds,
)
pcb_design = PcbDesignService(
    projects, settings.data_dir, zone_refiller=routing_backend.refill_zones
)
pcb_grounding = PcbGroundingService(projects, pcb_design, settings.data_dir)
pcb_layout = PcbLayoutService(projects, settings.data_dir)
pcb_routing = PcbRoutingService(projects, settings.data_dir, routing_backend=routing_backend)
pcb_finalization = PcbFinalizationService(projects, pcb_design, pcb_routing)
pcb_phase = PcbPhaseService(projects, settings.data_dir, routing_backend)
downloads = DownloadAdapter(
    settings.allowed_download_hosts,
    timeout=settings.connect_timeout_seconds + settings.read_timeout_seconds,
    max_bytes=settings.max_download_bytes,
)

_ASSET_DOWNLOADS = {
    "symbol": ({".kicad_sym"}, ("application/octet-stream", "text/plain")),
    "footprint": ({".kicad_mod"}, ("application/octet-stream", "text/plain")),
    "model_3d": ({".step", ".stp", ".wrl"}, ("application/octet-stream", "model/step")),
    "datasheet": ({".pdf"}, ("application/pdf",)),
}

_Parameters = ParamSpec("_Parameters")
_Result = TypeVar("_Result")

#: KiCad CLI runs, routing backends, and catalog downloads block for minutes. They are executed on
#: a worker thread so the stdio loop keeps answering pings, and serialized through one token so
#: shared sessions and change-set workspaces keep their current semantics. A running handler is
#: not cancellable: the thread holds the token until the underlying subprocess returns.
_HANDLER_LIMITER = anyio.CapacityLimiter(1)

Quantity = Annotated[int, Field(ge=1, description="Board or component quantity")]
BomFormat = Literal["json", "csv", "markdown"]
SchematicChangeKind = Literal["project_creation", "schematic"]
AcceptedPhase = Literal["project_creation", "schematic", "design_rules", "pcb"]
ResponseVerbosity = Literal["summary", "full"]
SchematicDetailSection = Literal[
    "operations", "semantic_diff", "validation_messages", "erc_violations"
]
AcceptedChangeSetId = Annotated[
    str,
    Field(
        description=(
            "Exact change_set_id returned by the successful acceptance of the selected phase"
        )
    ),
]


def structured_message(error: CopperbrainError) -> str:
    """Flatten a structured error into one line so MCP clients keep code, hint, and details."""
    payload = error.error
    parts = [f"{payload.code.value}: {payload.message}"]
    if payload.actionable_hint:
        parts.append(f"next step: {payload.actionable_hint}")
    if payload.details:
        parts.append(f"details: {json.dumps(payload.details, sort_keys=True, default=str)}")
    return " | ".join(parts)


def _guarded(call: Callable[[], _Result]) -> _Result:
    try:
        return call()
    except CopperbrainError as exc:
        raise ToolError(structured_message(exc)) from exc


def _validation_message(error: ValidationError) -> str:
    """Render stable caller-facing input diagnostics without Pydantic implementation details."""
    issues: list[dict[str, object]] = []
    schematic_operation_issue = False
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        location = ".".join(str(part) for part in item.get("loc", ())) or "request"
        message = str(item.get("msg", "Invalid value"))
        issue: dict[str, object] = {"field": location, "message": message}
        if item.get("type") == "extra_forbidden" and location.startswith("operations."):
            issue["accepted_container"] = "operations[].parameters"
            schematic_operation_issue = True
        issues.append(issue)
    hint = (
        "Place kind-specific fields inside operations[].parameters; the accepted names for each "
        "kind are listed in the operations item description."
        if schematic_operation_issue
        else "Correct the listed fields against the tool's published JSON Schema."
    )
    return structured_message(
        CopperbrainError(
            ErrorCode.INVALID_INPUT,
            "Tool arguments do not match the published schema",
            actionable_hint=hint,
            details={"issues": issues},
        )
    )


class _CopperbrainTool(Tool):
    """FastMCP tool that preserves application errors and normalizes boundary validation."""

    async def run(
        self,
        arguments: dict[str, Any],
        context: Any = None,
        convert_result: bool = False,
    ) -> Any:
        try:
            return await super().run(arguments, context, convert_result)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, ValidationError):
                raise ToolError(_validation_message(cause)) from None
            if isinstance(cause, ToolError):
                raise cause from None
            raise


def _erc_summary(report: Any) -> dict[str, object]:
    erc = getattr(report, "erc", None)
    violations = tuple(getattr(erc, "violations", ())) if erc is not None else ()
    severities = {"error": 0, "warning": 0, "info": 0, "unknown": 0}
    for violation in violations:
        severity = str(getattr(violation, "severity", "unknown"))
        severities[severity if severity in severities else "unknown"] += 1
    return {
        "available": bool(getattr(erc, "available", False)),
        **{f"{name}_count": count for name, count in severities.items()},
    }


def _schematic_change_response(change: Any, verbosity: ResponseVerbosity) -> dict[str, object]:
    if verbosity == "full":
        return dict(change.model_dump(mode="json"))
    validation = change.validation_report
    readability = getattr(change, "readability_report", None)
    response: dict[str, object] = {
        "change_set_id": change.id,
        "session_id": change.session_id,
        "status": change.status.value,
        "valid": validation.valid,
        "preview_directory": str(change.preview_directory),
        "operation_count": len(change.operations),
        "affected_file_count": len(change.affected_files),
        "semantic_diff_count": len(change.semantic_diff),
        "validation_message_count": len(validation.messages),
        "erc_summary": _erc_summary(validation),
        "risks": list(change.risks),
        "details_tool": "get_schematic_change_details",
    }
    if readability is not None:
        response["readability"] = {
            "mode": readability.mode,
            "applicable": readability.applicable,
            "valid": readability.valid,
            "score": readability.readability_score,
            "component_count": readability.component_count,
            "label_count": readability.label_count,
            "wire_count": readability.wire_count,
        }
    return response


def tool(
    *,
    title: str,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = False,
    serialized: bool = True,
) -> Callable[
    [Callable[_Parameters, _Result]], Callable[_Parameters, Coroutine[Any, Any, _Result]]
]:
    """Publish a blocking handler as an async MCP tool with explicit client-side hints."""

    def decorator(
        handler: Callable[_Parameters, _Result],
    ) -> Callable[_Parameters, Coroutine[Any, Any, _Result]]:
        @functools.wraps(handler)
        async def dispatch(*args: _Parameters.args, **kwargs: _Parameters.kwargs) -> _Result:
            call = functools.partial(_guarded, functools.partial(handler, *args, **kwargs))
            limiter = _HANDLER_LIMITER if serialized else None
            return await anyio.to_thread.run_sync(call, limiter=limiter)

        mcp.add_tool(
            dispatch,
            title=title,
            annotations=ToolAnnotations(
                title=title,
                readOnlyHint=read_only,
                destructiveHint=destructive,
                idempotentHint=idempotent,
                openWorldHint=open_world,
            ),
        )
        registered = mcp._tool_manager._tools[handler.__name__]
        mcp._tool_manager._tools[handler.__name__] = _CopperbrainTool(
            **{name: getattr(registered, name) for name in type(registered).model_fields}
        )
        return dispatch

    return decorator


def _resolve_asset(value: str, kind: str) -> Path:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        return Path(value)
    extensions, content_types = _ASSET_DOWNLOADS[kind]
    suffix = Path(urllib.parse.unquote(parsed.path)).suffix.casefold()
    if suffix not in extensions:
        raise CopperbrainError(ErrorCode.INVALID_INPUT, "Asset URL has an unsupported extension")
    identifier = hashlib.sha256(value.encode()).hexdigest()
    destination = settings.cache_dir / "downloads" / f"{identifier}{suffix}"
    if _is_usable_cache_entry(destination):
        return destination
    return downloads.download(value, destination, allowed_content_types=content_types)


def _is_usable_cache_entry(path: Path) -> bool:
    """Reject a truncated or unreadable cache entry so the asset is fetched again.

    Downloads land through an atomic replace, so a readable non-empty file is complete; anything
    else is leftover state that must not be handed to the importer as a valid asset.
    """
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


@tool(title="Accept schematic phase", destructive=True)
def accept_schematic(
    change_set_id: str,
    change_kind: SchematicChangeKind,
    confirmed: bool,
    editor_closed: bool,
    verbosity: ResponseVerbosity = "summary",
) -> dict[str, object]:
    """First and only schematic-phase acceptance, including optional project creation.

    Applies a change set prepared by prepare_project_creation or prepare_schematic_change after
    the user reviewed its preview. Set confirmed only on explicit user consent, and editor_closed
    only once the user has saved and closed the KiCad schematic editor.

    editor_closed is ignored for change_kind="project_creation": that phase creates files in a
    directory KiCad has never opened.
    """
    if change_kind == "project_creation":
        return project_creation.apply(change_set_id, confirmed=confirmed).model_dump(mode="json")
    if change_kind == "schematic":
        change = changes.apply(
            change_set_id,
            confirmed=confirmed,
            editor_closed=editor_closed,
        )
        return _schematic_change_response(change, verbosity)
    raise CopperbrainError(
        ErrorCode.INVALID_INPUT,
        "Schematic acceptance kind must be project_creation or schematic",
    )


@tool(title="Accept design rules", destructive=True)
def accept_design_rules(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Second and only design-rule acceptance for widths, clearances, vias, and assignments.

    Applies a change set prepared by prepare_pcb_rule_change and rechecked with
    validate_pcb_rule_change. Requires explicit user consent and a saved, closed KiCad editor.
    """
    return pcb_rules.apply(
        change_set_id,
        confirmed=confirmed,
        editor_closed=editor_closed,
    ).model_dump(mode="json")


@tool(title="Prepare aggregate PCB change")
def prepare_pcb_acceptance(
    session_id: str,
    request: PcbPhaseRequest,
) -> dict[str, object]:
    """Compose layout, placement, grounding, and reviewed routing into one PCB preview.

    Supply `layout` when the board has no footprints yet — after project creation the board is
    empty, and this stage synchronizes footprints from the schematic, draws the rectangular
    outline, and adds mounting holes. Omit it for a board that already carries footprints. Every
    other stage is optional too; supply at least one. Mutates only a private workspace and
    republishes the project's pcb preview; the board itself is untouched until accept_pcb. Route
    in small homogeneous batches rather than one whole-board request, and keep high-current,
    high-voltage, differential, and timing-critical nets out of generic batches.
    """
    normalized = PcbPhaseRequest.model_validate(request)
    return pcb_phase.prepare(session_id, normalized).model_dump(mode="json")


@tool(title="Validate aggregate PCB change", read_only=True, idempotent=True)
def validate_pcb_acceptance(change_set_id: str) -> dict[str, object]:
    """Revalidate the complete aggregate PCB workspace before its single acceptance.

    Reparses the private workspace and reruns DRC without touching the project. Call this
    immediately before accept_pcb, especially after an MCP restart.
    """
    return pcb_phase.validate(change_set_id).model_dump(mode="json")


@tool(title="Accept PCB phase", destructive=True)
def accept_pcb(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Third and final acceptance atomically applies the reviewed aggregate PCB stages.

    Requires explicit user consent and a saved, closed KiCad PCB editor. A restorable snapshot is
    kept for rollback_accepted_phase.
    """
    return pcb_phase.apply(
        change_set_id,
        confirmed=confirmed,
        editor_closed=editor_closed,
    ).model_dump(mode="json")


@tool(title="Roll back an accepted phase", destructive=True)
def rollback_accepted_phase(
    phase: AcceptedPhase,
    change_set_id: AcceptedChangeSetId,
    editor_closed: bool,
) -> dict[str, object]:
    """Explicit recovery command; invoking it is the rollback confirmation, not a fourth gate.

    change_set_id is required and must be the exact ID returned by the successful acceptance for
    this same phase; it is not an arbitrary ID. Restores that byte-exact snapshot only when the
    user asked to undo the phase. For an existing project, the response includes a refreshed
    session_id because rollback invalidates the source hashes held by the previous session.

    editor_closed is ignored for phase="project_creation": that rollback removes the created
    project instead of editing files KiCad may have open.
    """
    if phase == "project_creation":
        creation_rollback = project_creation.rollback(change_set_id, confirmed=True)
        return {
            "change_set_id": creation_rollback.id,
            "phase": phase,
            "status": creation_rollback.status.value,
            "session_id": None,
            "next_step": "The created project was removed; prepare or open a project to continue.",
        }
    rolled_back: Any
    if phase == "schematic":
        rolled_back = changes.rollback(
            change_set_id,
            confirmed=True,
            editor_closed=editor_closed,
        )
    elif phase == "design_rules":
        rolled_back = pcb_rules.rollback(
            change_set_id,
            confirmed=True,
            editor_closed=editor_closed,
        )
    elif phase == "pcb":
        rolled_back = pcb_phase.rollback(
            change_set_id,
            confirmed=True,
            editor_closed=editor_closed,
        )
    else:
        raise CopperbrainError(
            ErrorCode.INVALID_INPUT,
            "Rollback phase must be project_creation, schematic, design_rules, or pcb",
        )
    previous = projects.get_session(rolled_back.session_id)
    refreshed = projects.open_project(previous.root)
    return {
        "change_set_id": rolled_back.id,
        "phase": phase,
        "status": rolled_back.status.value,
        "session_id": refreshed.id,
        "previous_session_id": previous.id,
        "next_step": "Use session_id from this response for subsequent project operations.",
    }


@tool(title="Detect KiCad installation", read_only=True, idempotent=True)
def detect_kicad() -> dict[str, object]:
    """Detect KiCad versions, CLI paths, user data directories, and JLC plugins.

    Call this before any project work to confirm which capabilities are actually available.
    """
    return detect_kicad_service().model_dump(mode="json")


@tool(title="Prepare project creation", idempotent=True)
def prepare_project_creation(
    parent: str,
    spec: ProjectCreationSpec,
    request_id: Annotated[
        str,
        Field(
            min_length=8,
            max_length=128,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
            description="Caller-selected idempotency key reused after timeout",
        ),
    ],
) -> dict[str, object]:
    """Create and validate a private empty-project preview without applying source files.

    `parent` must be an existing directory; the new project is only previewed until
    accept_schematic is called with change_kind="project_creation". Supply a stable request_id
    before long work: retrying the same inputs returns the same change set, and
    get_project_creation_status resolves ambiguous client timeouts.
    """
    normalized = ProjectCreationSpec.model_validate(spec)
    return project_creation.prepare(Path(parent), normalized, request_id=request_id).model_dump(
        mode="json"
    )


@tool(
    title="Get project creation status",
    read_only=True,
    idempotent=True,
    serialized=False,
)
def get_project_creation_status(
    request_id: Annotated[
        str,
        Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"),
    ],
) -> dict[str, object]:
    """Resolve completed, in-progress, or failed creation after a timeout using its request_id."""
    return project_creation.request_status(request_id)


@tool(title="Validate project creation", read_only=True, idempotent=True)
def validate_project_creation(change_set_id: str) -> dict[str, object]:
    """Revalidate an empty-project scaffold in its private workspace."""
    return project_creation.validate(change_set_id).model_dump(mode="json")


def apply_project_creation(change_set_id: str, confirmed: bool) -> dict[str, object]:
    """Atomically create project source files after explicit confirmation."""
    return project_creation.apply(change_set_id, confirmed=confirmed).model_dump(mode="json")


def rollback_project_creation(change_set_id: str, confirmed: bool) -> dict[str, object]:
    """Remove unchanged source files created by a confirmed project change set."""
    return project_creation.rollback(change_set_id, confirmed=confirmed).model_dump(mode="json")


@tool(title="Open KiCad project", read_only=True, idempotent=True)
def open_project(path: str) -> dict[str, object]:
    """Open a KiCad project read-only and capture hashes for safe later changes.

    Accepts a project directory containing exactly one .kicad_pro file, or that file itself.
    Returns the session_id every other project tool requires. Generated copperbrain-output copies
    are rejected as source roots.
    """
    return projects.open_project(Path(path)).model_dump(mode="json")


@tool(title="Get project summary", read_only=True, idempotent=True)
def get_project_summary(session_id: str) -> dict[str, object]:
    """Return sheets, components, electrical nets, and power symbols."""
    return projects.summary(session_id).model_dump(mode="json")


@tool(title="Analyze schematic", read_only=True, idempotent=True)
def analyze_schematic(session_id: str) -> dict[str, object]:
    """Return deterministic, evidence-backed schematic observations."""
    return projects.analyze(session_id)


@tool(title="Trace net", read_only=True, idempotent=True)
def trace_net(session_id: str, net_name: str) -> dict[str, object]:
    """Trace every pin KiCad assigns to an exact net name.

    Net names are matched exactly; take them from get_project_summary rather than guessing.
    """
    return projects.trace_net(session_id, net_name).model_dump(mode="json")


@tool(title="Run ERC", read_only=True, idempotent=True)
def run_erc(session_id: str) -> dict[str, object]:
    """Run KiCad ERC and normalize violations without touching project files."""
    return projects.run_erc(session_id).model_dump(mode="json")


@tool(title="Run DRC", read_only=True, idempotent=True)
def run_drc(session_id: str) -> dict[str, object]:
    """Run KiCad PCB DRC read-only and return normalized violations."""
    return projects.run_drc(session_id).model_dump(mode="json")


@tool(title="Analyze PCB constraints", read_only=True, idempotent=True)
def analyze_pcb_constraints(session_id: str) -> dict[str, object]:
    """Inspect existing netclasses and classify nets using deterministic evidence."""
    return pcb_rules.analyze(session_id).model_dump(mode="json")


@tool(title="Propose design rules", read_only=True, idempotent=True)
def propose_design_rules(
    session_id: str,
    manufacturing_profile: ManufacturingProfile,
    net_requirements: list[NetRuleRequirement] | None = None,
) -> dict[str, object]:
    """Propose typed, footprint-aware netclass and local fanout rules.

    Returns a rule set to review and then hand to prepare_pcb_rule_change. High-current rules need
    a current or a reviewed width, and high-voltage rules need a reviewed clearance: roles are
    never inferred from net names alone.
    """
    profile = ManufacturingProfile.model_validate(manufacturing_profile)
    requirements = tuple(
        TypeAdapter(list[NetRuleRequirement]).validate_python(net_requirements or [])
    )
    return pcb_rules.propose(session_id, profile, requirements).model_dump(mode="json")


@tool(title="Prepare PCB rule change")
def prepare_pcb_rule_change(
    session_id: str,
    rule_set: PcbRuleSet,
) -> dict[str, object]:
    """Render typed PCB rules in a private workspace, preview them, and run DRC.

    Raw .kicad_dru text is never accepted. The project is untouched until accept_design_rules.
    """
    normalized = PcbRuleSet.model_validate(rule_set)
    return pcb_rules.prepare(session_id, normalized).model_dump(mode="json")


@tool(title="Validate PCB rule change", read_only=True, idempotent=True)
def validate_pcb_rule_change(change_set_id: str) -> dict[str, object]:
    """Revalidate generated project/rule files and rerun temporary PCB DRC."""
    validation, drc = pcb_rules.validate(change_set_id)
    return {
        "validation": validation.model_dump(mode="json"),
        "drc": drc.model_dump(mode="json"),
    }


def apply_pcb_rule_change(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Apply a validated PCB rule set after explicit confirmation and stale checks."""
    return pcb_rules.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_pcb_rule_change(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Restore the project and custom-rule snapshot after explicit confirmation."""
    return pcb_rules.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


@tool(title="Get PCB summary", read_only=True, idempotent=True)
def get_pcb_summary(session_id: str) -> dict[str, object]:
    """Inspect board outline, footprints, nets, tracks, vias, zones, and IPC availability."""
    return pcb_design.summary(session_id).model_dump(mode="json")


@tool(title="Inspect PCB net", read_only=True, idempotent=True)
def inspect_pcb_net(session_id: str, net_name: str) -> dict[str, object]:
    """Return PCB pads, references, routed length, vias, and layers for one exact net."""
    return pcb_design.inspect_net(session_id, net_name).model_dump(mode="json")


@tool(title="Get footprint placement", read_only=True, idempotent=True)
def get_footprint_placement(session_id: str, reference: str) -> dict[str, object]:
    """Return the exact position, rotation, layer, lock state, and bounds of a footprint."""
    return pcb_design.footprint(session_id, reference).model_dump(mode="json")


@tool(title="Analyze placement", read_only=True, idempotent=True)
def analyze_placement(session_id: str) -> dict[str, object]:
    """Report placement safety, ratsnest, envelope, compactness, and side metrics.

    Run this before routing; a structurally poor placement is worth fixing rather than routing
    around.
    """
    return pcb_design.analyze_placement(session_id).model_dump(mode="json")


@tool(title="Propose component placement", read_only=True, idempotent=True)
def propose_component_placement(session_id: str, request: PlacementRequest) -> dict[str, object]:
    """Propose connectivity-aware compact positions, rotations, and guarded PCB sides.

    Returns placement operations to review and then feed to prepare_pcb_acceptance; nothing is
    written here.
    """
    normalized = PlacementRequest.model_validate(request)
    return pcb_design.propose(session_id, normalized).model_dump(mode="json")


def prepare_placement_change(
    session_id: str, operations: list[dict[str, object]]
) -> dict[str, object]:
    """Apply typed placement operations to a private copy, export PDF, and run DRC."""
    normalized = tuple(TypeAdapter(list[PlacementOperation]).validate_python(operations))
    return pcb_design.prepare(session_id, normalized).model_dump(mode="json")


def validate_placement_change(change_set_id: str) -> dict[str, object]:
    """Reparse and rerun DRC against a prepared placement workspace."""
    validation, drc = pcb_design.validate(change_set_id)
    return {
        "validation": validation.model_dump(mode="json"),
        "drc": drc.model_dump(mode="json"),
    }


def apply_placement_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Atomically apply a validated placement after confirmation and stale checks."""
    return pcb_design.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_placement_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Restore the byte-exact PCB snapshot after explicit confirmation."""
    return pcb_design.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def grounding_pcb(session_id: str, request: dict[str, object] | None = None) -> dict[str, object]:
    """Prepare two-layer-default shaped, bridge-connected ground domains in a private preview."""
    normalized = GroundingRequest.model_validate(request or {})
    return pcb_grounding.prepare(session_id, normalized).model_dump(mode="json")


def validate_grounding_pcb(change_set_id: str) -> dict[str, object]:
    """Reparse, inspect ground connectivity, and rerun DRC on a grounding preview."""
    validation, drc, analysis = pcb_grounding.validate(change_set_id)
    return {
        "validation": validation.model_dump(mode="json"),
        "drc": drc.model_dump(mode="json"),
        "grounding_analysis": analysis.model_dump(mode="json"),
    }


def apply_grounding_pcb(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Atomically apply validated GND planes after explicit confirmation."""
    return pcb_grounding.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_grounding_pcb(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Restore the byte-exact pre-grounding PCB snapshot after confirmation."""
    return pcb_grounding.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def export_pcb_preview(session_id: str) -> dict[str, object]:
    """Export a read-only PCB PDF below copperbrain-output/previews/."""
    return {"preview_pdf": str(pcb_design.export_preview(session_id))}


@tool(title="Get routing backend status", read_only=True, idempotent=True)
def get_routing_backend_status() -> dict[str, object]:
    """Report managed KiCadRoutingTools, Rust core, and KiCad bridge availability.

    Check this before planning routing: when the backend is unavailable there is no fallback.
    Each call re-probes, so it also picks up a backend installed after the server started.
    """
    routing_backend.rediscover()
    return pcb_routing.backend_status().model_dump(mode="json")


@tool(title="Get connectivity metrics", read_only=True, idempotent=True)
def get_connectivity_metrics(run_id: str) -> dict[str, object]:
    """Return a sanitized optimization summary for one private connectivity run.

    Run identifiers come from the prepared change sets; metrics are operational evidence, never
    project input.
    """
    return pcb_routing.metrics_for_run(run_id).model_dump(mode="json")


@tool(title="Analyze unrouted nets", read_only=True, idempotent=True)
def analyze_unrouted_nets(session_id: str, net_names: list[str] | None = None) -> dict[str, object]:
    """Find electrically disconnected pad groups from typed PCB geometry.

    Record this connectivity baseline before every routing attempt. Omit net_names to analyze the
    whole board.
    """
    return pcb_routing.analyze(session_id, tuple(net_names or [])).model_dump(mode="json")


@tool(title="Propose PCB routing", read_only=True, idempotent=True)
def propose_pcb_routing(session_id: str, request: RoutingRequest) -> dict[str, object]:
    """Propose deterministic, netclass-aware track and via operations for open connections.

    Returns a plan to review; nothing is written. Pass an explicit, nonempty, homogeneous set of
    nets rather than routing the whole board at once.
    """
    normalized = RoutingRequest.model_validate(request)
    return pcb_routing.propose(session_id, normalized).model_dump(mode="json")


def prepare_routing_change(session_id: str, plan: dict[str, object]) -> dict[str, object]:
    """Route a private PCB copy, publish a preview, and run comparative DRC."""
    normalized = RoutingPlan.model_validate(plan)
    return pcb_routing.prepare(session_id, normalized).model_dump(mode="json")


def validate_routing_change(change_set_id: str) -> dict[str, object]:
    """Reparse connectivity and rerun DRC against a prepared routing workspace."""
    validation, drc, analysis = pcb_routing.validate(change_set_id)
    return {
        "validation": validation.model_dump(mode="json"),
        "drc": drc.model_dump(mode="json"),
        "routing_analysis": analysis.model_dump(mode="json"),
    }


def apply_routing_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Atomically apply validated tracks and vias after explicit confirmation."""
    return pcb_routing.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_routing_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Restore the byte-exact PCB snapshot after explicit confirmation."""
    return pcb_routing.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def restore_routing_snapshot(
    session_id: str,
    snapshot_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Restore a private PCB routing snapshot after explicit confirmation."""
    return pcb_routing.restore_snapshot(
        session_id,
        snapshot_id,
        confirmed=confirmed,
        editor_closed=editor_closed,
    ).model_dump(mode="json")


def get_routing_change_summary(change_set_id: str) -> dict[str, object]:
    """Resume a routing change if needed and return compact review evidence."""
    return pcb_routing.review(change_set_id).model_dump(mode="json")


@tool(title="Assess PCB readiness", read_only=True, idempotent=True)
def assess_pcb_readiness(session_id: str) -> dict[str, object]:
    """Separate electrical validation from unassessed production engineering gates.

    A connected, DRC-accepted board is not certified for SI, PI, EMC, thermal, impedance,
    stackup, DFM, assembly, or compliance. Report the unassessed gates rather than hiding them.
    """
    return pcb_finalization.assess(session_id).model_dump(mode="json")


def prepare_pcb_finalization(
    session_id: str, routing_request: dict[str, object]
) -> dict[str, object]:
    """Prepare and persist a routed PCB preview with a compact readiness report."""
    request = RoutingRequest.model_validate(routing_request)
    return pcb_finalization.prepare(session_id, request).model_dump(mode="json")


def validate_pcb_finalization(change_set_id: str) -> dict[str, object]:
    """Revalidate a persisted PCB finalization change after any MCP restart."""
    return pcb_finalization.validate(change_set_id).model_dump(mode="json")


def apply_pcb_finalization(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Apply final routing after explicit confirmation, then return readiness evidence."""
    return pcb_finalization.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def get_pcb_finalization_report(change_set_id: str) -> dict[str, object]:
    """Return the current compact report for a persisted finalization change."""
    return pcb_finalization.report(change_set_id).model_dump(mode="json")


def prepare_pcb_layout_change(session_id: str, plan: dict[str, object]) -> dict[str, object]:
    """Headlessly build a typed, unrouted PCB preview from the project schematic."""
    normalized = PcbLayoutPlan.model_validate(plan)
    return pcb_layout.prepare(session_id, normalized).model_dump(mode="json")


def validate_pcb_layout_change(change_set_id: str) -> dict[str, object]:
    """Revalidate schematic, PCB, ERC, DRC, and placement in a prepared workspace."""
    validation, erc, drc, analysis = pcb_layout.validate(change_set_id)
    return {
        "validation": validation.model_dump(mode="json"),
        "erc": erc.model_dump(mode="json"),
        "drc": drc.model_dump(mode="json"),
        "placement_analysis": analysis.model_dump(mode="json"),
    }


def apply_pcb_layout_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Atomically apply a validated PCB layout after explicit confirmation."""
    return pcb_layout.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_pcb_layout_change(
    change_set_id: str, confirmed: bool, editor_closed: bool
) -> dict[str, object]:
    """Restore schematic and PCB snapshots for an applied layout change."""
    return pcb_layout.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


@tool(title="Search components", read_only=True, open_world=True)
def search_components(
    query: str,
    requirements: RequirementSet,
    quantity: Quantity,
    limit: Annotated[int, Field(ge=1, le=5)] = 5,
    refresh: bool = False,
) -> list[dict[str, object]]:
    """Search, hard-filter, and deterministically rank at most five JLC candidates.

    Requirement values are hard filters, not preferences: sourcing.min_stock, sourcing.category,
    sourcing.manufacturer, and mechanical.package exclude non-matching parts outright.
    """
    normalized = RequirementSet.model_validate(requirements)
    return [
        item.model_dump(mode="json")
        for item in sourcing.search(
            query, normalized, quantity=quantity, limit=limit, refresh=refresh
        )
    ]


@tool(title="Get component details", read_only=True, idempotent=True, open_world=True)
def get_component_details(lcsc: str) -> dict[str, object]:
    """Return normalized catalog details with source and retrieval timestamp."""
    return sourcing.details(lcsc).model_dump(mode="json")


@tool(title="Compare components", read_only=True, idempotent=True)
def compare_components(
    candidates: Annotated[list[ComponentCandidate], Field(min_length=1, max_length=5)],
    requirements: RequirementSet,
    quantity: Quantity,
) -> list[dict[str, object]]:
    """Compare up to five candidates using the deterministic scoring matrix.

    Pass candidates returned by search_components or find_alternatives unchanged.
    """
    normalized_candidates = tuple(TypeAdapter(list[ComponentCandidate]).validate_python(candidates))
    normalized_requirements = RequirementSet.model_validate(requirements)
    return list(sourcing.compare(normalized_candidates, normalized_requirements, quantity=quantity))


@tool(title="Find alternatives", read_only=True, open_world=True)
def find_alternatives(
    lcsc: str,
    requirements: RequirementSet,
    quantity: Quantity,
) -> list[dict[str, object]]:
    """Find ranked alternatives and explicitly exclude the source component."""
    normalized = RequirementSet.model_validate(requirements)
    return [
        item.model_dump(mode="json")
        for item in sourcing.alternatives(lcsc, normalized, quantity=quantity)
    ]


@tool(title="Estimate component cost", read_only=True, idempotent=True, open_world=True)
def estimate_component_cost(lcsc: str, quantity: Quantity) -> dict[str, object]:
    """Estimate component-only cost at one requested quantity.

    Excludes PCB, assembly, stencil, shipping, taxes, and duties.
    """
    return estimate_one_component(sourcing.details(lcsc), quantity)


@tool(title="Import component assets", idempotent=True, open_world=True)
def import_component_assets(
    session_id: str,
    lcsc: str,
    nickname: str,
    symbol: str,
    footprint: str,
    model_3d: str | None = None,
    datasheet: str | None = None,
) -> dict[str, object]:
    """Import a resolved local asset bundle atomically and idempotently.

    Each asset is either a local path or an HTTPS URL on the configured host allowlist whose
    extension matches its kind (.kicad_sym, .kicad_mod, .step/.stp/.wrl, .pdf).
    """
    session = projects.get_session(session_id)
    bundle = ComponentAssetBundle(
        lcsc=lcsc,
        nickname=nickname,
        symbol=_resolve_asset(symbol, "symbol"),
        footprint=_resolve_asset(footprint, "footprint"),
        model_3d=_resolve_asset(model_3d, "model_3d") if model_3d else None,
        datasheet=_resolve_asset(datasheet, "datasheet") if datasheet else None,
    )
    return assets.import_bundle(session.root, bundle).model_dump(mode="json")


@tool(title="Generate custom symbol from pinout", idempotent=True)
def generate_symbol_from_pinout(request: SymbolScaffoldRequest) -> dict[str, object]:
    """Generate a deterministic KiCad symbol scaffold from typed pins in private storage.

    The result is not installed into a project and accepts no KiCad S-expression. Review the
    returned symbol_file, pair it with a footprint, then pass both to import_component_assets,
    which validates exact pin-to-pad number correspondence before project installation.
    """
    normalized = SymbolScaffoldRequest.model_validate(request)
    return symbol_scaffolds.generate(normalized).model_dump(mode="json")


@tool(title="Prepare schematic change")
def prepare_schematic_change(
    session_id: str,
    operations: Annotated[list[ChangeOperation], Field(min_length=1)],
    verbosity: ResponseVerbosity = "summary",
) -> dict[str, object]:
    """Prepare semantic operations in a temporary workspace and return preview/risks.

    Never write KiCad S-expressions: only these typed operations are accepted. The project is
    untouched until accept_schematic.
    """
    normalized = tuple(TypeAdapter(list[ChangeOperation]).validate_python(operations))
    return _schematic_change_response(changes.prepare(session_id, normalized), verbosity)


@tool(title="Validate schematic change", read_only=True, idempotent=True)
def validate_change(
    change_set_id: str, verbosity: ResponseVerbosity = "summary"
) -> dict[str, object]:
    """Revalidate a prepared change in its temporary workspace."""
    report = changes.validate(change_set_id)
    if verbosity == "full":
        return report.model_dump(mode="json")
    return _schematic_change_response(changes.get_change_set(change_set_id), verbosity)


@tool(title="Get schematic change details", read_only=True, idempotent=True)
def get_schematic_change_details(
    change_set_id: str,
    section: SchematicDetailSection,
    offset: Annotated[int, Field(ge=0)] = 0,
    limit: Annotated[int, Field(ge=1, le=20)] = 20,
) -> dict[str, object]:
    """Return one bounded page from a prepared schematic change.

    Use the change-set ID returned by prepare_schematic_change or accept_schematic. Sections are
    independently paginated so a large batch never requires one oversized MCP response.
    """
    change = changes.get_change_set(change_set_id)
    if section == "operations":
        values: tuple[object, ...] = tuple(change.operations)
    elif section == "semantic_diff":
        values = tuple(change.semantic_diff)
    elif section == "validation_messages":
        values = tuple(change.validation_report.messages)
    else:
        values = tuple(
            change.validation_report.erc.violations
            if change.validation_report.erc is not None
            else ()
        )
    selected = values[offset : offset + limit]
    content_truncated = False

    def bounded(value: object) -> object:
        nonlocal content_truncated
        if isinstance(value, str) and len(value) > 512:
            content_truncated = True
            return value[:512] + "…"
        if isinstance(value, dict):
            return {str(key): bounded(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            if len(value) > 20:
                content_truncated = True
            return [bounded(item) for item in value[:20]]
        return value

    items = [
        bounded(item.model_dump(mode="json") if hasattr(item, "model_dump") else item)
        for item in selected
    ]
    return {
        "change_set_id": change.id,
        "section": section,
        "offset": offset,
        "limit": limit,
        "total": len(values),
        "items": items,
        "content_truncated": content_truncated,
        "next_offset": offset + len(selected) if offset + len(selected) < len(values) else None,
    }


def apply_change(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Apply only a validated change after explicit confirmation and editor attestation."""
    return changes.apply(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def rollback_change(
    change_set_id: str,
    confirmed: bool,
    editor_closed: bool,
) -> dict[str, object]:
    """Restore the byte-exact snapshot after explicit rollback confirmation."""
    return changes.rollback(
        change_set_id, confirmed=confirmed, editor_closed=editor_closed
    ).model_dump(mode="json")


def _bom_with_catalog(
    session_id: str, quantities: tuple[int, ...]
) -> tuple[tuple[BomLine, ...], tuple[str, ...]]:
    """Enrich BOM lines with catalog evidence and name every lookup the catalog refused.

    An unresolved identifier leaves its line unpriced, so the reason has to travel with the
    result instead of being swallowed here.
    """
    lines = generate_bom_lines(projects.summary(session_id))
    candidates: dict[str, ComponentCandidate] = {}
    failures: list[str] = []
    resolved: set[str] = set()
    for line in lines:
        if not line.lcsc or line.lcsc in resolved:
            continue
        resolved.add(line.lcsc)
        try:
            candidates[line.lcsc] = sourcing.details(line.lcsc)
        except CopperbrainError as exc:
            failures.append(f"{line.lcsc}: {structured_message(exc)}")
    return enrich_bom(lines, candidates, quantities), tuple(failures)


@tool(title="Generate BOM", idempotent=True, open_world=True)
def generate_bom(
    session_id: str,
    output_format: BomFormat | None = None,
    destination: str | None = None,
) -> dict[str, object]:
    """Generate a BOM and always export it below the opened project's output folder.

    Omit output_format to write JSON, CSV, and Markdown at once. `destination` is a bare filename
    below copperbrain-output/bom/, never an external path, and requires a matching output_format.
    `catalog_failures` names every LCSC identifier the catalog refused, which is why its line
    carries no price or stock.
    """
    lines, catalog_failures = _bom_with_catalog(session_id, (1, 10, 100))
    if destination and not output_format:
        raise CopperbrainError(
            ErrorCode.INVALID_INPUT,
            "A destination filename requires an output format",
        )
    formats = (output_format,) if output_format else ("json", "csv", "markdown")
    suffixes = {"json": ".json", "csv": ".csv", "markdown": ".md"}
    session = projects.get_session(session_id)
    exported: list[Path] = []
    for item_format in formats:
        suffix = suffixes.get(item_format)
        if suffix is None:
            raise CopperbrainError(ErrorCode.INVALID_INPUT, "Unsupported BOM output format")
        filename = destination or f"Copperbrain-BOM{suffix}"
        if Path(filename).suffix.casefold() != suffix:
            raise CopperbrainError(
                ErrorCode.INVALID_INPUT,
                "BOM filename suffix does not match output format",
            )
        exported.append(export_bom(lines, output_path(session.root, "bom", filename), item_format))
    return {
        "lines": [line.model_dump(mode="json") for line in lines],
        "exported": [str(item) for item in exported],
        "catalog_failures": list(catalog_failures),
    }


@tool(title="Estimate BOM cost", read_only=True, idempotent=True, open_world=True)
def estimate_bom_cost(
    session_id: str,
    quantities: Annotated[list[Quantity], Field(min_length=1)],
) -> dict[str, object]:
    """Estimate component-only BOM totals for requested board quantities.

    Excludes PCB, assembly, stencil, shipping, taxes, and duties. A line listed in an estimate's
    `missing_prices` is explained by `catalog_failures` whenever its identifier could not be
    resolved at all.
    """
    normalized = tuple(sorted(set(quantities)))
    lines, catalog_failures = _bom_with_catalog(session_id, normalized)
    return {
        "estimates": [
            estimate_bom(lines, quantity).model_dump(mode="json") for quantity in normalized
        ],
        "catalog_failures": list(catalog_failures),
    }


@tool(title="Suggest BOM substitutions", read_only=True, open_world=True)
def suggest_bom_substitutions(
    session_id: str,
    requirements: RequirementSet,
    quantity: Quantity,
    limit: Annotated[int, Field(ge=1, le=25)] = 10,
) -> dict[str, object]:
    """Return catalog alternatives for the first `limit` BOM lines that carry an LCSC identifier.

    One uncached catalog search runs per examined line, so the bound keeps the call from growing
    with the BOM. `truncated` reports whether further sourced lines remain, and `catalog_failures`
    names the lines the catalog refused rather than aborting the whole report.
    """
    normalized = RequirementSet.model_validate(requirements)
    sourced = [
        (line.lcsc, line.references)
        for line in generate_bom_lines(projects.summary(session_id))
        if line.lcsc
    ]
    suggestions: list[dict[str, object]] = []
    failures: list[str] = []
    for lcsc, references in sourced[:limit]:
        try:
            alternatives = sourcing.alternatives(lcsc, normalized, quantity=quantity)
        except CopperbrainError as exc:
            failures.append(f"{lcsc}: {structured_message(exc)}")
            continue
        suggestions.append(
            {
                "references": references,
                "source_lcsc": lcsc,
                "alternatives": [item.model_dump(mode="json") for item in alternatives],
            }
        )
    return {
        "suggestions": suggestions,
        "sourced_line_count": len(sourced),
        "examined_line_count": min(limit, len(sourced)),
        "truncated": len(sourced) > limit,
        "catalog_failures": failures,
    }


@tool(title="Create design specification")
def create_design_spec(session_id: str, spec: intent.Spec) -> dict[str, object]:
    """Save explicit requirements as JSON-compatible YAML below project outputs."""
    return {"file": str(intent.save(projects.get_session(session_id), spec)), **intent.plan(spec)}


@tool(title="Check design constraints", read_only=True, idempotent=True)
def validate_design_spec(spec: intent.Spec) -> dict[str, object]:
    """Check declared power budgets, duplicate IDs, pin conflicts and gaps."""
    return intent.validate(spec)


@tool(title="Plan design", read_only=True, idempotent=True)
def generate_design_plan(spec: intent.Spec) -> dict[str, object]:
    """Group requirements by component and plan gated engineering stages."""
    return intent.plan(spec)


@tool(title="Trace requirements", read_only=True, idempotent=True)
def check_requirements(session_id: str, spec: intent.Spec) -> dict[str, object]:
    """Compare explicit requirements with netlist evidence and physical placement."""
    session = projects.get_session(session_id)
    engineering.current(session)
    result = engineering.trace(
        spec,
        projects.summary(session_id),
        session.pcb_file,
        aggregate_hash(session.hashes),
    )
    engineering.current(session)
    return result


@tool(title="List circuit templates", read_only=True, idempotent=True)
def list_circuit_blocks() -> dict[str, object]:
    """List logical ports only. All templates require engineering review and explicit parts."""
    return {"templates": intent.BLOCKS, "qualification": "unverified logical fragments"}


@tool(title="Prepare a circuit block preview")
def prepare_circuit_block(
    session_id: str, block: intent.Block, sheet: str | None = None
) -> dict[str, object]:
    """Stage selected parts and pin labels through the standard schematic workflow."""
    return _schematic_change_response(
        changes.prepare(session_id, tuple(intent.operations(block)), sheet=sheet), "summary"
    )


def _engineering(session_id: str, task: str, variant: str = "") -> dict[str, Any]:
    return engineering.run(
        projects.get_session(session_id), settings.data_dir, task, variant=variant
    )


@tool(title="Review project")
def run_engineering_review(
    session_id: str,
    variant: str = "",
    spec: intent.Spec | None = None,
    profile: evidence.Profile | None = None,
) -> dict[str, object]:
    """Publish ERC, DRC, parity, BOM, statistics and a manual checklist."""
    result = engineering.run(
        projects.get_session(session_id),
        settings.data_dir,
        "review",
        variant=variant,
        spec=spec,
        profile=profile,
    )
    return {
        k: v
        for k, v in result.items()
        if k not in {"nets", "observations", "bom", "parity", "geometry"}
    }


@tool(title="Check schematic parity")
def check_schematic_parity(session_id: str) -> dict[str, object]:
    """Export a new review and isolate KiCad schematic parity observations."""
    result = _engineering(session_id, "review")
    return {k: result[k] for k in ("directory", "valid_inputs", "parity", "missing_evidence")}


@tool(title="Audit BOM")
def audit_bom(session_id: str, pricing: evidence.Pricing | None = None) -> dict[str, object]:
    """Export a fresh BOM and inspect identifiers and netlist differences offline."""
    result = _engineering(session_id, "review")
    audit = {
        k: result[k] for k in ("directory", "bom", "bom_netlist_difference", "missing_evidence")
    }
    if pricing:
        engineering.check(result["bom"]["complete"], "Incomplete BOM")
        audit["component_cost"] = evidence.estimate(result["bom"]["parts"], pricing)
    return audit


@tool(title="Get board statistics")
def get_board_statistics(
    session_id: str, profile: evidence.Profile | None = None
) -> dict[str, object]:
    """Publish native KiCad board metrics with original units."""
    result = _engineering(session_id, "stats")
    if profile:
        result["fabrication"] = evidence.fabrication(
            profile, result["statistics"], result["geometry"]
        )
    result.pop("geometry")
    return result


@tool(title="Render board")
def render_board(session_id: str) -> dict[str, object]:
    """Render top, bottom and isometric PNG images."""
    return _engineering(session_id, "render")


@tool(title="Inspect board layers")
def inspect_board_layers(session_id: str) -> dict[str, object]:
    """Publish individual copper, mask, silk and outline SVGs."""
    return _engineering(session_id, "layers")


@tool(title="Generate project documentation")
def generate_project_documentation(session_id: str) -> dict[str, object]:
    """Publish review, PDFs, renders and layer views from one snapshot."""
    result = _engineering(session_id, "documentation")
    return {
        k: v
        for k, v in result.items()
        if k not in {"nets", "observations", "bom", "parity", "geometry"}
    }


@tool(title="Compare design revisions")
def compare_revisions(
    before_session_id: str, after_session_id: str, pricing: evidence.Pricing | None = None
) -> dict[str, object]:
    """Compare two saved projects with matching names using fresh exports."""
    return engineering.compare(
        projects.get_session(before_session_id),
        projects.get_session(after_session_id),
        settings.data_dir,
        pricing=pricing,
    )


@tool(title="Prepare manufacturing package")
def prepare_manufacturing_package(
    session_id: str,
    source_digest: str,
    export_authorized: bool = False,
    spec: intent.Spec | None = None,
    variant: str = "",
    package: Literal["production", "exchange"] = "production",
    profile: evidence.Profile | None = None,
) -> dict[str, object]:
    """Require explicit approval of reviewed sources. Export locally without ordering."""
    result = engineering.run(
        projects.get_session(session_id),
        settings.data_dir,
        package,
        confirmed=export_authorized,
        approval=source_digest,
        spec=spec,
        variant=variant,
        profile=profile,
    )
    return {
        k: v
        for k, v in result.items()
        if k not in {"nets", "observations", "bom", "parity", "geometry"}
    }


@tool(title="Verify manufacturing package", read_only=True, idempotent=True)
def validate_manufacturing_package(session_id: str, run_id: str) -> dict[str, object]:
    """Check production file integrity and placement consistency against current sources."""
    return engineering.validate_package(projects.get_session(session_id), run_id)


def main() -> None:
    """Start Copperbrain using local stdio transport."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
