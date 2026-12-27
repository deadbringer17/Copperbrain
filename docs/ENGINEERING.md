# Engineering suite

## Start with a saved design

Run from the checkout after `uv sync --all-extras`. The project runtime needs KiCad 10.
Use an explicit .kicad_pro when multiple designs occupy the same directory.
Save any editor changes first. Inspections work on disk snapshots.

```powershell
uv run copperbrain plan docs/examples/design-spec.json
uv run copperbrain engineering review .\demo.kicad_pro
uv run copperbrain engineering stats .\demo.kicad_pro --profile docs/examples/fabrication.json
uv run copperbrain engineering documentation .\demo.kicad_pro
uv run copperbrain engineering compare .\A\demo.kicad_pro --other .\B\demo.kicad_pro
```

All examples are synthetic. Replace process limits and quotes with dated evidence.
CLI records go to stdout as JSON. Exit 2 indicates an invocation or execution failure,
3 a blocked review or invalid plan, 4 incomplete evidence. Exit 0 still requires
engineering review. Read the status and limitations.

### Agent workflow

1. Translate the brief into explicit constraints. Use [the design example](examples/design-spec.json)
   with `validate_design_spec` and `generate_design_plan`. A missing constraint is a question for
   the designer. The power budget sums declared loads, including no inferred conversion losses.
   The supply edges and pin map connect the block diagram to requirement IDs.
2. Open the saved project with `open_project`, or preview a new scaffold with
   `prepare_project_creation` and obtain approval through `accept_schematic`.
   `create_design_spec` saves JSON syntax valid as YAML 1.2 and a supplies.svg load diagram. Pass the same explicit spec to
   `check_requirements` to compare exact references, values, footprint IDs, MPNs, pin nets
   and optional footprint-origin distances. Use the complete net name from KiCad.
3. Use `list_circuit_blocks` and explicitly select each symbol, footprint, datasheet,
   pin mapping and net. Choose positions or omit both x and y to preview a fixed grid
   on an empty sheet. Review clearances to existing symbols. Optional mpn and lcsc
   fields are carried through as hidden symbol properties. Pass [the divider example](examples/divider.json) as
   `block` to `prepare_circuit_block` with an open session. This stages ordinary typed
   operations. Review the PDF and semantic changes, run `validate_change`, then use
   `accept_schematic` only with explicit change-set approval. Templates are partial logical
   fragments. Check omitted pins, power units, passives, component ratings and datasheets.
   Equal net labels intentionally connect on the same sheet. Check for name collisions.
   Multi-sheet review reads KiCad hierarchy. The block builder targets the root sheet by default. To create a hierarchy, use
   `{"name":"Controller","sheets":["Power","Control"]}` as the creation spec. Up to 12
   distinct direct child sheets are supported. Pass `sheet="Power"` to stage a fragment
   in that child. The file must have exactly one direct instance. The PDF and ERC cover
   the whole hierarchy. Sheet pins and cross-sheet wiring still need explicit design.
4. Reopen after mutation. Use the existing sourcing, design-rule, placement, grounding
   and routing tools described in the README. Compare candidate evaluations by DRC,
   residual opens, vias, length and measured improvement. Keep specialist nets outside
   ordinary routing. Use `accept_design_rules` and `accept_pcb` for their respective changes.
5. Call `run_engineering_review` and inspect the JSON and Markdown before preparing exports.
   `check_schematic_parity` and `audit_bom` run fresh checks. Provide optional
   [quotes](examples/quotes.json) to audit and compare component costs. Unknown MPNs
   or absent price tiers prevent a complete total. Quantities use one selected variant.
   Existing optional catalog tools remain separate from this offline calculation.
6. Use `get_board_statistics` with an optional [profile](examples/fabrication.json)
   for process checks. Select JLCPCB, PCBWay or other and specify actual limits, source,
   revision and timestamp. No vendor limits are assumed. Outline-box margins are prompts
   for visual inspection and cannot measure cutouts. DRC checks actual configured rules.
7. `render_board`, `inspect_board_layers` and `generate_project_documentation` produce
   PNG views, individual SVGs including inner copper, PDF and review evidence.
   Inspect visibility, silkscreen, orientation and connector access. Missing local models
   can leave renders incomplete. The mechanical CLI task requests assembled STEP, GLB,
   STL and outline DXF. It fails on KiCad model export errors.
8. `compare_revisions` takes two sessions with the same project stem. It re-exports
   both designs and records changes in populated parts, pins, footprint positions,
   per-net segment and via fingerprints, routing metrics, drills, findings and optional
   quote-based component costs. Review changes.json, changes.md and placement.svg
   under the second project. Coordinates use board origins. A translated origin moves
   the entire plot. Verify ancestry independently. Words, localization and UUIDs affect IDs.

### Revision-bound evidence

Use `--spec docs/examples/design-spec.json` with review, documentation or production,
or supply `spec` to the MCP review and manufacturing tools. Pass the same spec, profile
and variant when exporting. The optional spec does not persist automatically across calls.
The synthetic controller spec is expected to block unrelated projects.
For externally measured limits, add a `measurements` list to the spec. Each record requires
a domain, quantity, unit, observed value, minimum and/or maximum, evidence source,
time-zone-aware recorded_at and the exact 64-character source digest from the review.
Use the same unit for observed values and thresholds. Unknown revisions stay incomplete.
A measurement outside its stated limits blocks that review. The caller must validate
the measurement method and provenance. This comparison does not simulate the circuit.

### Review and local export

KiCad runs fixed commands on a private copy of session sources and library tables.
Results are published under `copperbrain-output/engineering/<run_id>/`.
Inputs are rechecked before publication. Source digests cover the session's project,
schematics, PCB and design-rule files plus an explicit population variant when selected.
They do not cover external libraries, 3D assets or process settings. Keep these stable.
The manifest inventories file hashes. It carries no digital signature. Keep the approved digest separately.

The review runs all ERC/DRC severities, schematic parity, all track errors and a
temporary zone refill. The result includes original JSON, CSV BOM, XML netlist, statistics,
geometry and a checklist. The staged source digest binds freshly exported data to
the saved project. A package generated by this workflow is still subject to manual review.

After explicit export approval, pass the exact digest from the review to the CLI.
For a named population, add the same `--variant NAME` to review and production.
The variant controls the BOM, netlist and assembly files. Electrical checks cover
the base design. The exchange task accepts the default population only.

```powershell
uv run copperbrain engineering production .\demo.kicad_pro --confirm-digest $digest
uv run copperbrain engineering verify .\demo.kicad_pro --run-id $run
uv run copperbrain engineering exchange .\demo.kicad_pro --confirm-digest $digest
```

MCP equivalents are `prepare_manufacturing_package` with `source_digest` and
`export_authorized=true`, then `validate_manufacturing_package` with the returned run ID.
Production adds Gerber files, drill data, IPC-D-356, placement CSV, populated BOM,
assembly drawing, bare-board STEP and outline DXF. Exchange adds IPC-2581 and ODB++.
Both rerun checks. Blocking electrical findings, malformed evidence, mismatched projects,
stale sources or failed supplied numeric limits stop export. Production also checks the
assembly reference sets, values and footprint names. Nonstandard assembly exclusions
can require manual reconciliation. No uploads or orders are performed.

## Independent skill

Run `python scripts/build_review.py` and `python scripts/verify_review.py`.
The [ZIP instructions](../skills/pcb-review/SKILL.md) define exact columns and schema.
Only Python 3.11+ is needed after export. An isolated subprocess runs the extracted
script and compares both golden outputs and all input hashes. A synthetic blocked
example is expected. CI repeats this on Windows and Ubuntu without a KiCad runtime.

## Evidence still required

The software checks recorded data and explicit limits. Independent review remains
necessary for SI/PI, thermal margins, EMC, isolation, impedance, stackup, mechanical fit,
device ratings, compliance, final DFM, test coverage and hardware qualification.
The design brief is structured by the agent or engineer. There is no implicit selection
of arbitrary circuitry or automatic fabrication approval.

## Local validation record, 2026-12-27

The development checkout started at 1bd4dd9. The following commands ran on Windows
with Python 3.12.14, KiCad CLI 10.0.9 and KiCadRoutingTools 0.18.2. The router was
downloaded using the repository's checksum verification with --skip-jlc-plugins.

- `uv sync --all-extras --locked` completed without changing the lock.
- `uv run pytest -ra --tb=short` collected 349 tests during development. 347 passed.
  The optional JLCPCB Tools database and generated benchmark_bldc_drv8311 project
  were unavailable, so their two checks were skipped.
- After the last additions, `uv run pytest tests/test_engineering.py tests/test_offline_review.py tests/test_server.py tests/test_cli.py tests/services/test_changes.py tests/services/test_project_creation.py tests/integration/test_block_preview.py -ra --tb=short`
  passed all 96 selected tests. This overlaps the preceding run. It includes a real
  hierarchical divider preview, acceptance, netlist check and byte-exact rollback.
- `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy src` passed.
- `uv build --wheel --out-dir dist` produced a local wheel. A separate target installation
  loaded the MCP tools using the environment's installed dependencies.
- `python scripts/build_review.py` and `python scripts/verify_review.py` verified the
  actual archive on Windows with Python 3.11.18 and 3.12.14 and on Ubuntu under WSL
  with Python 3.14.4. The example returned blocked as expected. Nine allowlisted
  files were present and both generated reports matched the golden files byte for byte.
- Temporary copies of KiCad's ECC83 examples exercised review, statistics, netlist,
  BOM, parity, graphics, documentation, production with a synthetic process profile,
  package verification and comparison. A required pin was traced to C1 pad 2 on GND.
  Its footprint identifier mismatch caused the requirement review to block.
  The assembled STEP export reported incompatible or missing legacy VRML models.
  Bare-board STEP worked. No manufacturing order or hardware validation took place.

KiCad 10.0.1 and 10.0.4 were unavailable for this run. Their report compatibility,
non-default assembly variants on real hardware designs and individual qualification of
all 18 logical templates remain unverified. Only the divider was exercised through
KiCad in the new block test. The GitHub workflow is local until published.
