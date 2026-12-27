# Copperbrain Workspace Wiki

This wiki is the concise navigation map for the Copperbrain repository. Update it in the same change set whenever code, configuration, tests, or repository structure changes.

For product scope and public contracts, read [`README.md`](../README.md). For agent operating rules, read [`AGENTS.md`](../AGENTS.md).

## Engineering suite

- `docs/ENGINEERING.md` and `docs/examples/` describe the MCP/CLI contracts and synthetic payloads.
- `src/copperbrain/review.py` is the stdlib ERC/DRC/BOM reader. `skills/pcb-review/` holds
  standalone instructions and synthetic golden files. `scripts/build_review.py` and
  `scripts/verify_review.py` verify the extracted ZIP and isolated buyer workflow in `.github/workflows/review.yml`.
  See `docs/PCB_REVIEW_SMOKE.md` for native KiCad snapshots, commands and observed limits.
  See `tests/test_offline_review.py` for provenance checks. `docs/REVIEW_DISTRIBUTION.md` tracks marketplace licensing and delivery questions. Preserve LF for golden hashes via `.gitattributes`.
- `src/copperbrain/services/intent.py` maps requirements and logical blocks to typed schematic
  operations. `services/evidence.py` checks process limits and timestamped price tiers.
  `services/engineering.py` stages immutable inputs, runs `adapters/engineering.py` recipes,
  records validation metrics, compares revisions and publishes under `copperbrain-output/engineering`.
  The `models.py` connectivity operation discriminator includes engineering reviews.
- `src/copperbrain/adapters/project_scaffold.py` and `services/project_creation.py` build and
  validate optional child sheets. `adapters/schematic_api.py` binds hierarchical instances.
  `services/changes.py` keeps child-only targets and root-level ERC/PDF through the existing gate.
- `src/copperbrain/cli.py` dispatches plan and engineering tasks. `server.py` adds session-bound
  MCP tools. See `tests/test_engineering.py`, `tests/test_server.py` and
  `tests/integration/test_block_preview.py` for service, schema and preview checks.

## Repository Map

| Path | Responsibility | Change here when |
|---|---|---|
| `AGENTS.md` | Real-project workflow, architecture, safety, mandatory connectivity/routing metrics, testing, Git, and documentation rules | The operational workflow or agent guardrails change |
| `docs/WORKSPACE_WIKI.md` | Fast path-oriented map of the workspace | Any relevant file, responsibility, entry point, relationship, or test location changes |
| `pyproject.toml` | Package metadata, runtime/dev dependencies, and validation tool configuration | Dependencies, entry points, or validation policy changes |
| `src/copperbrain/cli.py` | Default MCP-server launch with actionable stderr-only startup refusals, plus explicit maintenance commands such as the guarded source updater | CLI dispatch, startup diagnostics, or maintenance command behavior changes |
| `README.md` | Installation, server launch, and user-facing workflow | Setup or public usage changes |
| `assets/copperbrain-mcp-icon*.png` | Square Copperbrain MCP icons combining a protected shield, brain, and PCB traces; the `kicad-style` variant adds blue EDA styling | MCP branding or icon artwork changes |
| `.gitignore` | Excludes virtual environments, developer scratch trees, caches, runtime databases, locks, and generated fabrication outputs | Generated/local artifact policy changes |
| `src/copperbrain/models.py` | Immutable Pydantic domain and boundary contracts | Public data contracts or shared domain values change |
| `src/copperbrain/errors.py` | Stable actionable application errors | Error taxonomy or mapping changes |
| `src/copperbrain/config.py` | Explicit environment-backed runtime settings | Cache, data, download, or timeout configuration changes |
| `src/copperbrain/adapters/kicad_detection.py` | Dynamic PATH/environment/Windows-registry KiCad CLI discovery, numeric newest-version selection, user-data, and optional JLC plugin discovery | Installation/plugin discovery changes |
| `src/copperbrain/adapters/repository_updates.py` | Fixed-command Git boundary for official-origin fetch, revision checks, and fast-forward-only source updates | Source-update Git operations, timeouts, or command policy changes |
| `src/copperbrain/adapters/kicad_cli.py` | Fixed-command KiCad netlist/ERC/DRC/PDF operations with byte-exact restoration of incidental `.kicad_prl` and `.kicad_pro` writes, plus footprint parsing validation | CLI invocation, side-effect containment, or KiCad output formats change |
| `src/copperbrain/adapters/kicad_board_worker.py` | Fixed-action worker executed by KiCad's bundled Python for post-route zone refill | Routed-zone behavior changes |
| `src/copperbrain/adapters/kicad_project_worker.py` | Fixed-action worker using KiCad's bundled Python to create/relayer boards, apply validated footprint transforms, and fill typed clipped ground regions/fanouts/vias | Empty-board API creation, layer policy, placement transforms, or grounding execution changes |
| `src/copperbrain/adapters/project_scaffold.py` | Typed empty-project composer using `kicad-sch-api`, JSON project metadata, and the KiCad board worker | New-project scaffold behavior changes |
| `src/copperbrain/adapters/routing_backend.py` | Backend-neutral fixed-command contract, typed candidate result, and bounded strategy identifiers | Router service/adapter boundary changes |
| `src/copperbrain/adapters/kicad_routing_tools.py` | Managed KiCadRoutingTools discovery and runtime re-discovery, platform Rust-core readiness, exact-net fixed CLI construction, `mps`/`inside_out`/`original` strategies, bounded sanitized output, attempt metrics, timeout/stall watchdog, process-tree cleanup, and routed-board zone refill | Autorouter discovery, routing scope, attempt configuration, telemetry, watchdog, timeout, or runtime contract changes |
| `src/copperbrain/adapters/footprint_geometry.py` | Resolves footprint libraries, measures rotated/custom/same-net-aware pad geometry, and atomically generates missing project-local courtyards | Fanout analysis or footprint-scope generation changes |
| `src/copperbrain/adapters/pcb_rules.py` | Typed KiCad 10 netclass writer, explicit managed net-role and preferred/fanout-width metadata, private router-project staging, same-parent-safe pair constraints, and managed `.kicad_dru` migration preserving user rules | PCB rule serialization, role metadata, router staging, migration, or structural validation changes |
| `src/copperbrain/adapters/pcb_design.py` | Typed KiCad 9/10 PCB parser with copper-shape-aware pad/track/via/zone connectivity, zone net-name discovery, placement and board-layer-validated segment/via writers, plus project-path-verified official KiCad IPC transactions | PCB geometry, connectivity, layer/net-format compatibility, placement/routing serialization, or live IPC behavior changes |
| `src/copperbrain/adapters/pcb_placement.py` | Fixed-command wrapper around KiCad's bundled Python worker for coordinated move/rotate/side changes in a private PCB copy | Footprint flip execution, KiCad runtime detection, or worker failure handling changes |
| `src/copperbrain/adapters/pcb_grounding.py` | Fixed-command wrapper around KiCad's bundled Python worker for target stackup, typed board/local regions, pad fanouts, through vias, and reviewed replacement | Ground-domain manifest, KiCad execution, or worker failure handling changes |
| `src/copperbrain/adapters/pcb_layout.py` | Typed empty-board composer resolving physical footprint templates, schematic nets, rectangular Edge.Cuts, complete placement, and fixed M3 holes while excluding nonphysical power symbols | Headless PCB initialization primitives change |
| `src/copperbrain/adapters/jlc_catalog.py` | Read-only installed JLCPCB Tools FTS5 adapter, recorded responses, and unavailable fallback | JLC integration boundary or schema normalization changes |
| `src/copperbrain/adapters/downloads.py` | HTTPS allowlist, redirect/type/size validation, and atomic downloads | External asset download policy changes |
| `src/copperbrain/adapters/library_tables.py` | Validated atomic `sym-lib-table`/`fp-lib-table` entries | Project library registration changes |
| `src/copperbrain/adapters/schematic_api.py` | Allowlisted semantic operations through pinned `kicad-sch-api`, including geometry-derived outward label stubs, project-library registration, guarded unsupported-construct restoration, KiCad-private-property compatibility, standard-field-aware properties, and allowlisted paper sizes | Add/replace/property/wire/label/no-connect/paper mutation, local-library resolution, or preservation integration changes |
| `src/copperbrain/adapters/schematic_preservation.py` | Balanced-expression preservation and post-write loss detection for global/hierarchical labels, embedded symbol definitions, wires, junctions, and buses unsupported by the pinned schematic parser | Unsupported KiCad construct coverage or guarded round-trip policy changes |
| `src/copperbrain/adapters/schematic_readability.py` | Read-only wired/mixed/label-based/empty mode detection, label-to-wire endpoint attachment, pin attachment, overlap, duplicate-position, component-spacing, occupied-area, and mode-aware readability scoring | Schematic presentation metrics or readability gates change |
| `src/copperbrain/adapters/symbol_scaffold.py` | Typed, atomic KiCad symbol-library serializer and parser-backed validation for custom pinout scaffolds; accepts no raw S-expression | Custom-symbol syntax, pin geometry, or scaffold validation changes |
| `src/copperbrain/services/projects.py` | Restart-safe read-only project sessions, generated-output source refusal, root-sheet/project-board selection with ambiguity warnings, history/backup-excluding discovery and hashes, summary, trace, analysis, and ERC orchestration | Project session persistence, analysis, or discovery behavior changes |
| `src/copperbrain/services/updates.py` | Deterministic clean-main, official-origin, fast-forward-only source-update policy and actionable refusals | Update safety gates or outcomes change |
| `src/copperbrain/services/project_creation.py` | Preview-first, restart-safe empty-project creation with private manifests, durable caller idempotency keys/status, validation, confirmation, atomic apply, hash-guarded rollback, and nonempty-target refusal | New-project lifecycle, timeout recovery, or idempotency changes |
| `src/copperbrain/services/sourcing.py` | SQLite evidence cache, hard filters, deterministic scoring, ranking, and comparison | Sourcing rules or pricing selection changes |
| `src/copperbrain/services/assets.py` | Extension/root/pin-pad validated, atomic, idempotent local asset installation | Asset layout or import validation changes |
| `src/copperbrain/services/symbol_scaffold.py` | Content-addressed private custom-symbol generation for later reviewed asset import | Custom-symbol scaffold lifecycle changes |
| `src/copperbrain/services/editor_state.py` | Shared apply/rollback editor attestation and deterministic project-lock evidence with actionable diagnostics | Public mutation lock policy or diagnostics change |
| `src/copperbrain/services/changes.py` | Private workspaces, restart-safe private change records, project-local preview/PDF publication, parser/ERC gates, mandatory readability gates for layout operations, stale checks, snapshots, atomic apply, and rollback | Schematic mutation safety, readability validation, persistence, or preview workflow changes |
| `src/copperbrain/services/pcb_rules.py` | Net classification, fabrication-minimum versus preferred-width policy, net-aware footprint track/clearance fanout proposal including one-net footprints, temporary DRC, restart-safe preview/apply state, safe apply, and rollback | PCB constraint policy, persistence, or mutation workflow changes |
| `src/copperbrain/services/pcb_design.py` | PCB summary/net inspection, outline/empty-board-aware placement scoring/proposal, restart-safe PDF preview/apply state, DRC-gated apply, and byte-exact rollback | PCB placement policy, persistence, or workflow changes |
| `src/copperbrain/services/placement_optimizer.py` | Deterministic pad-connectivity placement optimizer for orthogonal rotation, guarded top/bottom selection, routing corridors, edge affinity, compactness, opt-in `routing_coherent` power/critical-net clustering, global MST high-current corridor reservation, obstruction penalties, and existing-copper anchor detection | Placement cost model, side eligibility, or pre-routing metrics change |
| `src/copperbrain/services/pcb_grounding.py` | Restart-safe post-placement single/multi-domain selection, domain-scoped layer normalization, two-layer shaped-region planning, opt-in four-layer assignment, bridge validation, fanout/vias, DRC, preview, apply, and rollback | Ground-domain/stackup policy, persistence, region/fanout/via planning, bridge validation, or mutation workflow changes |
| `src/copperbrain/services/pcb_layout.py` | Restart-safe empty-board schematic synchronization, typed composition, comparative ERC/DRC, placement gate, preview, safe apply, and multi-file rollback | Headless PCB initialization workflow changes |
| `src/copperbrain/services/connectivity_metrics.py` | Atomic private schema-5 JSON persistence with legacy schema-2/3/4 read compatibility, parent/child lifecycle correlation, same-baseline batch comparison, throughput summaries, and historical pass-budget advice | Connectivity metric storage, compatibility, corpus advice, durability, or MCP readback changes |
| `src/copperbrain/services/pcb_routing.py` | KiCadRoutingTools orchestration, rule-first net roles, single-candidate default (up to three orderings on request) ranking and best-only prepared-PCB application, zone-derived default plane-net exclusion, opt-in geometry-derived fine-pitch stubs and opposite-layer dogbones, local routing-hotspot detection, diagnostic-only partial candidates, safe scoped copper deltas, candidate/lifecycle metrics, compact review, preview, restart-safe apply/rollback, and snapshot recovery | PCB routing scope gates, attempt cap, plane-exclusion defaults, escape policy, role policy, hotspot/placement evidence, metrics, ranking, persistence, recovery, or workflow changes |
| `src/copperbrain/services/pcb_finalization.py` | Compact routing-finalization orchestration and deterministic readiness audit separating electrical gates from unassessed production engineering | Finalization workflow, readiness gates, or report changes |
| `src/copperbrain/services/pcb_phase.py` | Restart-safe aggregate layout, placement, optional grounding, and reviewed routing workspace behind the single final PCB acceptance; preserves reviewed/existing plane exclusions, persists absent-file preconditions, then previews, revalidates, applies atomically without clobbering newly created targets, and rolls back | Three-gate orchestration, layout composition, router plane policy, stale checks, or final PCB acceptance changes |
| `src/copperbrain/services/outputs.py` | Enforces `copperbrain-output/`, rejects recursive output roots, validates filenames, strips VCS/history/backups/preferences/locks, removes read-only generated trees safely on Windows, and atomically maintains the bounded schematic/design-rules/PCB preview slots | Project-local output layout or publication rules change |
| `src/copperbrain/services/bom.py` | BOM grouping, catalog enrichment, component-only estimates, and atomic JSON/CSV/Markdown rendering | BOM fields, cost assumptions, or export formats change |
| `src/copperbrain/services/reference_design.py` | Bounded LM2596/LM5576 sections, 12→48 V LT3757A boost benchmark, brushed-motor benchmark, and compact DRV8311S BLDC benchmark, all expressed as typed operations/models | Reference topology, assumptions, placement, rules, or metadata changes |
| `src/copperbrain/server.py` | Thin FastMCP stdio entry point exposing 43 tools, persisted project sessions, three preview phases, and exactly three explicit acceptance gates; publishes per-kind schematic schemas, optional aggregate PCB stages, required editor attestations, sanitized boundary errors, compact/paginated responses, timeout status, refreshed rollback sessions, client hints, and structured application errors. Blocking mutations use a single-token worker while safe creation-status reads bypass that token | MCP tools, argument schemas, response bounds, session wiring, client hints, error serialization, preview/gate count, or transport dispatch change |
| `tests/` | Offline unit and adapter tests mirroring package responsibilities | Any tested behavior changes |
| `tests/test_server.py` | MCP contract surface: tool set, gate/preview counts, typed argument schemas without free-form `object` parameters, client hints, off-loop dispatch, structured error text, reported catalog failures, bounded substitution reports, asset-cache validation, and transport serialization | MCP tools, schemas, hints, or transport behavior change |
| `tests/conftest.py` | Shared skip guards for standard KiCad symbol libraries and the optional generated BLDC benchmark project | A test needs a new installed-KiCad or generated-project precondition |
| `tests/test_cli.py` | Server launch dispatch and actionable stderr-only startup refusals | CLI dispatch or startup diagnostics change |
| `tests/services/test_updates.py` and `tests/adapters/test_repository_updates.py` | Source-update policy refusals, outcomes, and fixed Git command coverage | Updater behavior or Git adapter operations change |
| `tests/fixtures/kicad10_minimal/` | Small unmodified KiCad 10 demo project copied from the KiCad distribution | Parser/mutation compatibility fixtures change |
| `tests/fixtures/kicad10_placement/` | Minimal KiCad PCB with outline, footprints, pads, track, and via for deterministic placement tests | PCB placement fixture coverage changes |
| `tests/fixtures/jlc_catalog.json` | Timestamped recorded component evidence for deterministic offline tests | Catalog normalization examples change |
| `tests/services/test_schematic_readability.py` | Readability metric and guarded private-copy coverage; benchmark-specific cases skip when an external benchmark fixture is absent | Schematic readability policy or fixture coverage changes |
| `tests/services/test_symbol_scaffold.py` | Custom-symbol parser compatibility, pin preservation, and content-addressed idempotency | Symbol scaffold generation changes |
| `tests/adapters/test_schematic_preservation.py` | Regression coverage for unsupported-label and embedded-symbol restoration plus guarded connectivity-loss refusal | Schematic preservation policy changes |
| `tests/integration/` | Real KiCad CLI/parser integration and byte-exact rollback | KiCad adapter behavior changes |
| `tests/integration/test_grounding_integration.py` | Real KiCad 10 single/multi-domain zone fill, fanout/via, bridge, and zone-aware connectivity verification | Grounding worker or zone-connectivity behavior changes |
| `tests/integration/test_project_scaffold_integration.py` | Real KiCad API creation of a parseable four-layer empty project | Project scaffold integration changes |
| `tests/e2e/` | Reference flow from project analysis through sourcing, mutation, BOM, and rollback | Demo workflow changes |
| `scripts/run_demo.py` | Non-destructive executable reference workflow using temporary copies | Demo sequence changes |
| `scripts/setup_dependencies.py` | Explicit, checksum-verified installer for the managed KiCadRoutingTools PCM release/platform Rust core plus optional JLC plugins from official sources only; never runs silently or through MCP | Dependency sources, checksum policy, target directories, platform-core selection, or CLI flags change |
| `tests/adapters/test_kicad_routing_tools.py` | Managed-runtime discovery/status, exact bounded command scope, log sanitization, structured failure metrics, and strategy-cap tests | KiCadRoutingTools adapter or provisioning contract changes |
| `docs/INSTALLATION.md` | Windows/uv setup, MCP stdio configuration, environment, and mutation safety | Installation or configuration changes |
| `docs/DEMO.md` | Offline and interactive demo procedure | Demo contract or expected output changes |
| `docs/ACCEPTANCE.md` | Acceptance-criterion-to-test traceability and final validation gate | Acceptance criteria or evidence changes |

## Operational Workflow

Real-project work follows the engineering sequence documented in `AGENTS.md`: intake/baseline,
schematic and sourcing, PCB rules, placement, grounding/power structure, routing by explicit
net class and bounded batch, then final validation/readiness. The public MCP has exactly three
explicit acceptances: `accept_schematic`, `accept_design_rules`, and `accept_pcb`. Published
previews are bounded to the stable `schematic`, `design-rules`, and `pcb` slots. Granular PCB
operations are composed without intermediate preview artifacts and validated in private workspaces;
source hashes, preview, editor-state checks, snapshots, atomic replacement, and recovery remain.

Every connectivity analysis, grounding check, router candidate, routing validation, and applicable
test must emit a versioned structured metrics record under the configured private data directory's
`metrics/connectivity/` tree (or a test temporary directory). Records correlate phases with run IDs
and capture runtime, backend/configuration, connectivity deltas, DRC deltas, routing geometry,
board-wide versus queued per-pass work, copper per second, connections resolved per pass, and failure evidence without storing sensitive project contents. Schema 5 correlates prepare, validate, apply, and rollback through `parent_run_id`, and compares bounded batches sharing the same baseline fingerprint; the reader remains compatible with schema 2–4 records. The read-only
`get_connectivity_metrics` contract returns bounded optimization and historical pass-budget signals by run ID without exposing paths or raw backend artifacts. Future metrics code should
sit at the application-service boundary; backend adapters provide raw observations, and MCP handlers
only validate requests and serialize typed results.

User-facing artifacts are rooted at `<opened-project>/copperbrain-output/`. Project discovery and
hashing exclude that tree; private workspaces, metrics, caches, and rollback snapshots remain under
the configured Copperbrain data directory.

## Navigation Rules

- Start here to locate likely files, then confirm the information against the current repository.
- Describe responsibilities and relationships; do not duplicate implementation details or public contract documentation.
- Prefer repository-relative paths in backticks.
- Keep entries short enough to scan quickly.
- Remove stale entries in the same change that removes or moves their targets.
