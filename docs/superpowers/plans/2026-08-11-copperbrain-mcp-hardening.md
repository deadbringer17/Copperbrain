# Copperbrain MCP Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Copperbrain MCP surface completable by an LLM agent without trial-and-error: reachable end-to-end workflow, self-describing schemas, and diagnosable errors.

**Architecture:** Three layers change, in this order. (1) The **error/diagnostic layer** — every refusal gains an actionable hint and an operation index, so a wrong call tells the agent how to fix itself. (2) The **schema layer** — `ChangeOperation` publishes a per-kind contract that survives client schema flattening. (3) The **workflow layer** — headless PCB layout moves inside `prepare_pcb_acceptance` as an optional stage, `validate_*` promotes change-set status, and grounding becomes skippable, so the documented gate sequence is actually reachable from a freshly created project.

The three-acceptance-gate invariant (`accept_schematic`, `accept_design_rules`, `accept_pcb`) is preserved throughout. No new acceptance tool is added.

**Tech Stack:** Python 3.11+, Pydantic v2 (strict mypy), FastMCP (`mcp>=1.12,<2`), pytest, ruff, KiCad 10 CLI + `kicad-sch-api` 0.5.6.

## Global Constraints

- `requires-python = ">=3.11"`; `target-version = "py311"`; ruff `line-length = 100`; ruff lint set `E, F, I, UP, B, SIM, RUF`.
- `mypy` runs in `strict = true` over `packages = ["copperbrain"]`. Every new function needs full annotations. No new `# type: ignore` without an inline reason comment.
- `pytest` runs with `-q --strict-markers`; coverage gate `fail_under = 85`. Tests needing a real KiCad install use the existing `kicad_symbol_libraries` fixture or `pytest.skip`.
- Domain models live in `src/copperbrain/models.py` and inherit `FrozenModel` (`frozen=True, extra="forbid"`). Never relax `extra="forbid"`.
- Every refusal is a `CopperbrainError(ErrorCode.X, message, actionable_hint=..., details=...)`. Never raise bare `ValueError`/`RuntimeError` across a service boundary.
- Public MCP tools are declared **only** via the `@tool(...)` decorator in `src/copperbrain/server.py`. Adding a `@tool` is a public API change and must be justified against the three-gate invariant.
- Exactly three tools may accept a mutation: `accept_schematic`, `accept_design_rules`, `accept_pcb`. This plan adds none.
- After every task: `./.venv/Scripts/python.exe -m pytest -q` and `./.venv/Scripts/python.exe -m ruff check .` and `./.venv/Scripts/python.exe -m mypy src` must all pass before committing.

**Full verification command** (used in every task's final step):

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

---

## File Structure

| File | Responsibility | Phase |
|---|---|---|
| `src/copperbrain/services/projects.py` | Session store; gains disk persistence + actionable not-found hint + multi-sheet/multi-PCB warnings | 1, 4 |
| `src/copperbrain/server.py` | Transport only; gains contextual validation hints, `layout` plumbing, dead-code removal | 1, 3, 6 |
| `src/copperbrain/adapters/schematic_api.py` | Applies schematic operations; gains per-operation error context | 1 |
| `src/copperbrain/models.py` | `ChangeOperation` schema/validator alignment; `PcbPhaseRequest.layout`; `GroundingRequest` opt-out | 2, 3 |
| `src/copperbrain/services/pcb_phase.py` | Aggregate PCB stage; gains layout stage, status promotion, dynamic affected files, workspace cleanup | 3, 5 |
| `src/copperbrain/services/pcb_layout.py` | Headless layout; gains `publish_artifacts` + `require_placement_score` flags | 3 |
| `src/copperbrain/services/pcb_grounding.py` | Grounding; gains explicit-net override for the ground-name heuristic | 3 |
| `src/copperbrain/services/pcb_rules.py` | Rule change set; gains status promotion in `validate()` | 3 |
| `src/copperbrain/adapters/kicad_detection.py` | Detection; gains TTL cache + test reset hook | 5 |
| `tests/…` | Mirrors the source tree one-to-one | all |

---

# Phase 1 — Diagnostics

Cheapest, highest-yield. An agent that can read the error stops guessing.

---

### Task 1: Persist project sessions across MCP restarts

An MCP restart currently invalidates every `session_id` with a bare `not_found: Project session was not found` and no hint. Change sets are already restart-safe; sessions are not. Reloading a stale session is safe because every `prepare` independently re-hashes and raises `CONFLICT` on drift.

**Files:**
- Modify: `src/copperbrain/services/projects.py:65-120`
- Modify: `src/copperbrain/server.py:94`
- Test: `tests/services/test_projects.py`

**Interfaces:**
- Consumes: `ProjectSession`, `CopperbrainError`, `ErrorCode` from `copperbrain.models` / `copperbrain.errors`.
- Produces: `ProjectService(session_dir: Path | None = None)`. `open_project` writes `<session_dir>/<id>.json`; `get_session` falls back to that file. Every other service keeps calling `ProjectService()` with no argument and gets the current in-memory-only behaviour.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_projects.py`:

```python
def test_session_survives_a_new_service_instance(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    sessions = tmp_path / "sessions"
    opened = ProjectService(session_dir=sessions).open_project(root)

    restarted = ProjectService(session_dir=sessions)
    recovered = restarted.get_session(opened.id)

    assert recovered.id == opened.id
    assert recovered.root == opened.root
    assert recovered.hashes == opened.hashes


def test_unknown_session_names_the_recovery_tool(tmp_path: Path) -> None:
    service = ProjectService(session_dir=tmp_path / "sessions")

    with pytest.raises(CopperbrainError) as failure:
        service.get_session("0" * 32)

    assert failure.value.error.code is ErrorCode.NOT_FOUND
    assert "open_project" in (failure.value.error.actionable_hint or "")
```

If `_minimal_project` does not already exist in that module, add it:

```python
def _minimal_project(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    root.mkdir()
    (root / "demo.kicad_pro").write_text('{"meta": {"version": 3}}\n', encoding="utf-8")
    (root / "demo.kicad_sch").write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")
    return root
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_projects.py -k "survives or recovery_tool" -v`
Expected: FAIL — `TypeError: ProjectService() got an unexpected keyword argument 'session_dir'`.

- [ ] **Step 3: Implement persistence**

In `src/copperbrain/services/projects.py`, replace `ProjectService.__init__` and `get_session`, and append the store to `open_project`:

```python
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
                "Session identifiers do not survive an MCP restart. Call open_project on the "
                "project directory again and use the session_id it returns."
            ),
            details={"session_id": session_id},
        )
```

Add `import os`, `import re`, `import tempfile` to the module imports (keep them alphabetically ordered — ruff `I` enforces this).

In `open_project`, immediately after `self._sessions[session.id] = session`, add:

```python
        self._store(session)
```

- [ ] **Step 4: Wire the server's shared service to a session directory**

In `src/copperbrain/server.py:94` replace:

```python
projects = ProjectService()
```

with:

```python
projects = ProjectService(session_dir=settings.data_dir / "sessions")
```

Leave every `ProjectService()` inside `pcb_phase.py` untouched — aggregate workspace sessions are deliberately ephemeral.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_projects.py -v`
Expected: PASS.

- [ ] **Step 6: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/services/projects.py src/copperbrain/server.py tests/services/test_projects.py
git commit -m "fix: persist project sessions across MCP restarts"
```

---

### Task 2: Make the boundary validation hint contextual

`_validation_message` appends the schematic-operations hint to **every** input error on **every** tool. A `routing_batches` length error currently tells the caller to move fields into `operations[].parameters`.

**Files:**
- Modify: `src/copperbrain/server.py:175-195`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `ValidationError` from Pydantic, `structured_message`.
- Produces: `_validation_message(error: ValidationError) -> str` — unchanged signature, hint now derived from the failing field locations.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_server.py`:

```python
def test_non_schematic_validation_error_omits_the_operations_hint() -> None:
    with pytest.raises(ValidationError) as raised:
        PcbPhaseRequest.model_validate({"routing_batches": []})

    message = server._validation_message(raised.value)

    assert "routing_batches" in message
    assert "operations[].parameters" not in message


def test_schematic_validation_error_keeps_the_operations_hint() -> None:
    with pytest.raises(ValidationError) as raised:
        TypeAdapter(list[ChangeOperation]).validate_python(
            [{"kind": "add_component", "target": "R1", "lib_id": "Device:R", "x": 1, "y": 2}]
        )

    message = server._validation_message(raised.value)

    assert "operations[].parameters" in message
```

Ensure the module imports `pytest`, `ValidationError`, `TypeAdapter`, `ChangeOperation`, `PcbPhaseRequest`, and `server`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -k validation_error -v`
Expected: FAIL on `test_non_schematic_validation_error_omits_the_operations_hint` — the hint is present unconditionally.

- [ ] **Step 3: Implement the contextual hint**

Replace the body of `_validation_message` in `src/copperbrain/server.py`:

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -v`
Expected: PASS.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/server.py tests/test_server.py
git commit -m "fix: derive the boundary validation hint from the failing fields"
```

---

### Task 3: Report which schematic operation failed

`SchematicApiAdapter.apply` iterates operations and raises without naming the index. On a 40-operation batch the agent cannot tell which one to fix.

**Files:**
- Modify: `src/copperbrain/adapters/schematic_api.py:58-327`
- Test: `tests/adapters/test_schematic_api.py`

**Interfaces:**
- Consumes: `ChangeOperation`, `CopperbrainError`.
- Produces: unchanged `apply(schematic_path, operations) -> None`, but every `CopperbrainError` escaping it carries `details["operation_index"]` (0-based) and `details["operation_kind"]`.

- [ ] **Step 1: Write the failing test**

Add to `tests/adapters/test_schematic_api.py`:

```python
def test_failed_operation_reports_its_batch_position(tmp_path: Path) -> None:
    schematic = tmp_path / "demo.kicad_sch"
    kicad_sch_api.create_schematic("demo").save(schematic)
    operations = (
        ChangeOperation(kind="set_paper_size", target="sheet", parameters={"paper": "A3"}),
        ChangeOperation(
            kind="update_property",
            target="R404",
            parameters={"name": "Value", "value": "10k"},
        ),
    )

    with pytest.raises(CopperbrainError) as failure:
        SchematicApiAdapter().apply(schematic, operations)

    assert failure.value.error.details["operation_index"] == 1
    assert failure.value.error.details["operation_kind"] == "update_property"
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_schematic_api.py -k batch_position -v`
Expected: FAIL — `KeyError: 'operation_index'`.

- [ ] **Step 3: Implement the index wrapper**

In `src/copperbrain/adapters/schematic_api.py`, add this helper above the class:

```python
def _with_operation_context(
    error: CopperbrainError, index: int, operation: ChangeOperation
) -> CopperbrainError:
    """Re-raise an operation failure with the batch position the caller has to fix."""
    payload = error.error
    return CopperbrainError(
        payload.code,
        payload.message,
        actionable_hint=payload.actionable_hint,
        details={
            **payload.details,
            "operation_index": index,
            "operation_kind": operation.kind,
            "operation_target": operation.target,
        },
    )
```

Then extract the per-operation body into its own method. Concretely:

1. Cut the entire `if operation.kind == "add_component": … else: raise CopperbrainError(...)` chain — currently `schematic_api.py:69-326` — out of `apply`.
2. Paste it as the body of a new method `_apply_one`, dedented by four spaces so its `if` sits at method-body level.
3. Leave `schematic.save(schematic_path, preserve_format=True)` behind in `apply`; it must run once after the loop, not once per operation.

The two method headers end up as:

```python
    def _apply_one(self, schematic: Any, operation: ChangeOperation) -> None:
        """Apply one validated operation to an already-loaded schematic."""
        parameters = operation.parameters
        if operation.kind == "add_component":
            ...  # the moved chain, verbatim and dedented
```

```python
        for index, operation in enumerate(operations):
            try:
                self._apply_one(schematic, operation)
            except CopperbrainError as exc:
                raise _with_operation_context(exc, index, operation) from exc
        schematic.save(schematic_path, preserve_format=True)
```

`kicad-sch-api` 0.5.6 exports no public `Schematic` type, so `schematic` is annotated `Any` — add `from typing import Any` to the imports. Under `mypy --strict` an `Any` parameter is accepted; the existing `# type: ignore[arg-type]` comments inside the moved chain travel with it unchanged.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_schematic_api.py -v`
Expected: PASS.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/adapters/schematic_api.py tests/adapters/test_schematic_api.py
git commit -m "fix: name the failing operation index in schematic batch errors"
```

---

# Phase 2 — Schema contract

---

### Task 4: Align the `ChangeOperation` validator with its published schema

Today `{"text", "reference", "pin", "x", "y"}` is accepted by Pydantic but rejected by the published `oneOf` (it matches two variants). `connect` with `{x1,y1,x2,y2,reference,pin}` is accepted by Pydantic, then crashes inside the adapter with `Operation requires numeric x` because the dispatch cascade picks the `reference` branch. Make the runtime as strict as the schema: exactly one variant.

**Files:**
- Modify: `src/copperbrain/models.py:245-303`
- Test: `tests/test_models.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `ChangeOperation.VARIANTS: ClassVar[dict[str, tuple[frozenset[str], ...]]]` — for `connect` and `label`, the mutually exclusive required-field sets. Task 5 reads this same constant when emitting the JSON Schema.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_models.py`:

```python
@pytest.mark.parametrize(
    "parameters",
    [
        {"text": "VCC", "reference": "U1", "pin": "1", "x": 10.0, "y": 10.0},
        {"text": "VCC"},
    ],
)
def test_label_rejects_ambiguous_or_incomplete_parameters(parameters: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChangeOperation(kind="label", target="sheet", parameters=parameters)


def test_connect_rejects_mixed_variants() -> None:
    with pytest.raises(ValidationError):
        ChangeOperation(
            kind="connect",
            target="sheet",
            parameters={"x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0, "reference": "U1", "pin": "1"},
        )


@pytest.mark.parametrize(
    "parameters",
    [
        {"from_reference": "U1", "from_pin": "1", "to_reference": "U2", "to_pin": "2"},
        {"reference": "U1", "pin": "1", "x": 10.0, "y": 10.0},
        {"x1": 1.0, "y1": 2.0, "x2": 3.0, "y2": 4.0},
    ],
)
def test_connect_accepts_each_single_variant(parameters: dict[str, object]) -> None:
    assert ChangeOperation(kind="connect", target="sheet", parameters=parameters)
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_models.py -k "ambiguous or mixed_variants" -v`
Expected: FAIL — both ambiguous cases are currently accepted.

- [ ] **Step 3: Implement exactly-one-variant validation**

In `src/copperbrain/models.py`, add a class constant to `ChangeOperation` directly below `BOOLEAN_PARAMETERS`:

```python
    VARIANTS: ClassVar[dict[str, tuple[frozenset[str], ...]]] = {
        "connect": (
            frozenset({"from_reference", "from_pin", "to_reference", "to_pin"}),
            frozenset({"reference", "pin", "x", "y"}),
            frozenset({"x1", "y1", "x2", "y2"}),
        ),
        "label": (
            frozenset({"text", "reference", "pin"}),
            frozenset({"text", "x", "y"}),
        ),
    }
```

Replace the `if self.kind == "connect": … elif self.kind == "label": …` block inside `validate_parameter_contract` with:

```python
        variants = self.VARIANTS.get(self.kind)
        if variants is not None:
            matched = [variant for variant in variants if variant <= supplied]
            if len(matched) != 1:
                readable = "; ".join("/".join(sorted(variant)) for variant in variants)
                problem = "matches no variant" if not matched else "matches more than one variant"
                raise ValueError(
                    f"{self.kind} parameters {problem}; supply exactly one of: {readable}"
                )
            extra = sorted(supplied - matched[0])
```

Note the final line: for variant kinds, `extra` is now measured against the **matched variant**, not against the union `accepted`. This is what turns "extra fields silently ignored by the adapter" into a boundary refusal. Leave the `missing`/`extra` reporting block below it unchanged so it still renders the failure.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_models.py -v`
Expected: PASS. If any existing test in `tests/services/test_changes.py` or `tests/services/test_reference_design.py` sends a mixed `connect`/`label`, that test was asserting the buggy behaviour — correct the fixture to a single variant rather than relaxing the validator.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/models.py tests/test_models.py
git commit -m "fix: require exactly one connect/label parameter variant"
```

---

### Task 5: Publish a per-kind contract that survives schema flattening

Many MCP clients drop or flatten `oneOf`, leaving the model with only the generic `parameters` object and no field list — the direct cause of guessed parameter names. Emit `anyOf` (correct now that Task 4 guarantees exactly one match), and additionally encode the whole contract in the `parameters` **description**, which no client strips. Also document `target`, whose meaning is per-kind and currently undocumented.

**Files:**
- Modify: `src/copperbrain/models.py:239-364`
- Test: `tests/test_models.py`

**Interfaces:**
- Consumes: `ChangeOperation.PARAMETER_CONTRACTS`, `ChangeOperation.VARIANTS` (Task 4).
- Produces: `ChangeOperation.TARGET_CONTRACTS: ClassVar[dict[str, str]]` mapping each kind to its `target` meaning.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_models.py`:

```python
def test_operation_schema_uses_anyof_and_self_describes_parameters() -> None:
    schema = TypeAdapter(ChangeOperation).json_schema()

    assert "anyOf" in schema
    assert "oneOf" not in schema
    description = schema["properties"]["parameters"]["description"]
    for kind in ChangeOperation.PARAMETER_CONTRACTS:
        assert kind in description
    assert "lib_id" in description
    assert "stub_length_mm" in description


def test_operation_schema_documents_target_per_kind() -> None:
    schema = TypeAdapter(ChangeOperation).json_schema()

    description = schema["properties"]["target"]["description"]
    assert "set_paper_size" in description
    assert "ignored" in description.casefold()
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_models.py -k schema -v`
Expected: FAIL — `assert "anyOf" in schema`.

- [ ] **Step 3: Add the target contract constant**

In `ChangeOperation`, below `VARIANTS`:

```python
    TARGET_CONTRACTS: ClassVar[dict[str, str]] = {
        "add_component": "reference designator to create, for example R12",
        "replace_component": "reference designator of the existing component to replace",
        "update_property": "reference designator whose property changes",
        "move_component": "reference designator to move",
        "relayout_pin_label": "ignored; the component comes from parameters.reference",
        "connect": "ignored; pass an empty string",
        "label": "ignored; pass an empty string",
        "no_connect": "ignored; the pin comes from parameters.reference and parameters.pin",
        "set_paper_size": "ignored; pass an empty string",
    }
```

- [ ] **Step 4: Emit the self-describing schema**

In `__get_pydantic_json_schema__`, replace the final `schema["oneOf"] = variants` / `return schema` with:

```python
        schema["anyOf"] = variants
        contract_lines = []
        for kind, (required, accepted) in cls.PARAMETER_CONTRACTS.items():
            alternatives = cls.VARIANTS.get(kind)
            if alternatives is not None:
                shapes = " OR ".join(
                    "+".join(sorted(alternative)) for alternative in alternatives
                )
                contract_lines.append(f"{kind}: exactly one of {shapes}")
            else:
                optional = sorted(accepted - required)
                suffix = f" (optional: {', '.join(optional)})" if optional else ""
                contract_lines.append(f"{kind}: {', '.join(sorted(required)) or 'none'}{suffix}")
        schema["properties"]["parameters"]["description"] = (
            "Kind-specific parameters. Required fields per kind — "
            + "; ".join(contract_lines)
            + ". Numeric fields: "
            + ", ".join(sorted(cls.NUMERIC_PARAMETERS))
            + ". Boolean fields: "
            + ", ".join(sorted(cls.BOOLEAN_PARAMETERS))
            + ". Every other field is a string. No field may be placed outside parameters."
        )
        schema["properties"]["target"]["description"] = "Per kind — " + "; ".join(
            f"{kind}: {meaning}" for kind, meaning in cls.TARGET_CONTRACTS.items()
        )
        return schema
```

Inside the per-kind variant loop, also change the inner `parameter_schema["oneOf"] = [...]` assignments for `connect` and `label` to `parameter_schema["anyOf"] = [...]`, and derive them from `cls.VARIANTS` so the two sources cannot drift:

```python
            alternatives = cls.VARIANTS.get(kind)
            if alternatives is not None:
                parameter_schema["anyOf"] = [
                    {"required": sorted(alternative)} for alternative in alternatives
                ]
```

Delete the now-dead `if kind == "connect": … elif kind == "label": …` branches that previously set `oneOf`, keeping the `set_paper_size` and `relayout_pin_label` property refinements.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_models.py -v`
Expected: PASS.

- [ ] **Step 6: Eyeball the published schema**

Run:

```bash
./.venv/Scripts/python.exe -c "import json;from pydantic import TypeAdapter;from copperbrain.models import ChangeOperation;s=TypeAdapter(ChangeOperation).json_schema();print(s['properties']['parameters']['description']);print();print(s['properties']['target']['description'])"
```

Expected: two readable paragraphs listing all nine kinds. Confirm no kind is missing.

- [ ] **Step 7: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/models.py tests/test_models.py
git commit -m "feat: publish a flattening-proof per-kind operation contract"
```

---

# Phase 3 — Workflow reachability

The core of the plan. After this phase a freshly created project can reach an accepted PCB without GUI work.

---

### Task 6: Let `validate_*` promote a prepared change set

`pcb_phase.validate()` and `pcb_rules.validate()` return a report but never update `change_set.status`, while `apply()` requires `VALIDATED`. A prepare whose validation failed for a transient reason is permanently unacceptable. `changes.validate()` already does this correctly — copy its pattern.

**Files:**
- Modify: `src/copperbrain/services/pcb_phase.py:333-367`
- Modify: `src/copperbrain/services/pcb_rules.py:702-713`
- Test: `tests/services/test_pcb_phase.py`, `tests/services/test_pcb_rule_service.py`

**Interfaces:**
- Consumes: `ChangeStatus`, existing `_persist`.
- Produces: `PcbPhaseService.validate` and `PcbRuleService.validate` keep their return types; both now mutate `prepared.change_set.status` to `VALIDATED` or `PREPARED` and persist.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_pcb_phase.py` (adapt the fixture names to those already used in that module):

```python
def test_validate_promotes_a_recovered_change_set(prepared_phase_that_failed_validation) -> None:
    service, change_set_id = prepared_phase_that_failed_validation

    assert service._get(change_set_id).change_set.status is ChangeStatus.PREPARED

    report = service.validate(change_set_id)

    assert report.valid is True
    assert service._get(change_set_id).change_set.status is ChangeStatus.VALIDATED
```

Build `prepared_phase_that_failed_validation` by preparing a phase whose DRC baseline makes `validation.valid` false, then removing the cause before calling `validate`. If the existing module already has a helper that fabricates a `_PreparedPcbPhase`, reuse it and set `status=ChangeStatus.PREPARED` directly — the assertion that matters is the transition.

Add the mirror test to `tests/services/test_pcb_rule_service.py`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py tests/services/test_pcb_rule_service.py -k promotes -v`
Expected: FAIL — status stays `PREPARED`.

- [ ] **Step 3: Implement promotion in `pcb_phase`**

In `src/copperbrain/services/pcb_phase.py`, change the tail of `validate()` from `return ValidationReport(...)` to:

```python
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
                    "status": (
                        ChangeStatus.VALIDATED if report.valid else ChangeStatus.PREPARED
                    ),
                    "validation_report": report,
                }
            )
            self._persist(prepared, session.root)
        return report
```

This also closes the two reporting gaps found in review: `validate()` now emits `board_completion_required` and the open-connection message, matching `prepare()`.

Guard against re-entrancy: `apply()` calls `self.validate(change_set_id)` after its own status check, and the `status in {PREPARED, VALIDATED}` condition keeps `APPLIED`/`ROLLED_BACK`/`STALE` untouched.

- [ ] **Step 4: Implement promotion in `pcb_rules`**

In `src/copperbrain/services/pcb_rules.py`, change the tail of `validate()` from:

```python
        return self._validate_workspace(session, project, rule, pcb, prepared.change_set.rule_set)
```

to:

```python
        validation, drc = self._validate_workspace(
            session, project, rule, pcb, prepared.change_set.rule_set
        )
        if prepared.change_set.status in {ChangeStatus.PREPARED, ChangeStatus.VALIDATED}:
            prepared.change_set = prepared.change_set.model_copy(
                update={
                    "status": (
                        ChangeStatus.VALIDATED if validation.valid else ChangeStatus.PREPARED
                    ),
                    "validation_report": validation,
                    "drc": drc,
                }
            )
            self._persist(prepared, session.root)
        return validation, drc
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py tests/services/test_pcb_rule_service.py -v`
Expected: PASS.

- [ ] **Step 6: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/services/pcb_phase.py src/copperbrain/services/pcb_rules.py tests/services/test_pcb_phase.py tests/services/test_pcb_rule_service.py
git commit -m "fix: let PCB and rule validation promote a recovered change set"
```

---

### Task 7: Make grounding skippable and honour an explicit ground net

Two blockers. `PcbPhaseRequest.grounding` has a `default_factory`, so grounding runs unconditionally — a second `prepare_pcb_acceptance` on an already-grounded board fails with `CONFLICT: Selected ground domains already contain zones`. And `_target_nets` re-checks an explicitly named `net_name` against the hardcoded `_is_ground_net` allowlist, so a board whose return net is `GROUND`, `RETURN`, `COM`, or `VEE` can never be grounded.

**Files:**
- Modify: `src/copperbrain/models.py:1496-1502`
- Modify: `src/copperbrain/services/pcb_grounding.py:332-346`
- Modify: `src/copperbrain/services/pcb_phase.py:216-231`
- Test: `tests/services/test_pcb_grounding.py`, `tests/services/test_pcb_phase.py`

**Interfaces:**
- Consumes: `GroundingRequest`, `PcbPhaseRequest`.
- Produces: `PcbPhaseRequest.grounding: GroundingRequest | None = None` — `None` means "leave the existing copper alone". `PcbGroundingService._target_nets(request, candidates)` accepts any explicitly named net or domain, and only falls back to the `_is_ground_net` heuristic when the caller named nothing.

- [ ] **Step 1: Write the failing tests**

Add to `tests/services/test_pcb_grounding.py`:

```python
def test_explicitly_named_net_bypasses_the_name_heuristic() -> None:
    request = GroundingRequest(net_name="RETURN")

    assert PcbGroundingService._target_nets(request, ("RETURN", "VCC")) == ("RETURN",)


def test_explicitly_named_net_must_still_exist_on_the_board() -> None:
    request = GroundingRequest(net_name="RETURN")

    with pytest.raises(CopperbrainError) as failure:
        PcbGroundingService._target_nets(request, ("GND",))

    assert failure.value.error.code is ErrorCode.NOT_FOUND
    assert failure.value.error.details["nets"] == ("RETURN",)
```

Add to `tests/services/test_pcb_phase.py`:

```python
def test_grounding_is_omitted_when_the_request_leaves_it_unset() -> None:
    request = PcbPhaseRequest(routing_batches=(RoutingRequest(nets=("SIG",)),))

    assert request.grounding is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_grounding.py tests/services/test_pcb_phase.py -k "heuristic or unset" -v`
Expected: FAIL — `_target_nets` raises for `RETURN`, and `request.grounding` is a `GroundingRequest`.

- [ ] **Step 3: Make grounding optional in the request model**

In `src/copperbrain/models.py`, change `PcbPhaseRequest`:

```python
class PcbPhaseRequest(FrozenModel):
    """One aggregate PCB recipe covered by the final PCB acceptance gate."""

    layout: PcbLayoutPlan | None = Field(
        default=None,
        description=(
            "Headless board initialization for a board that has no footprints yet: rectangular "
            "outline, one placement per physical schematic footprint, optional M3 holes. Omit "
            "for a board that already carries footprints."
        ),
    )
    placement_operations: tuple[PlacementOperation, ...] = ()
    grounding: GroundingRequest | None = Field(
        default=None,
        description=(
            "Reviewed ground-plane intent. Omit to leave existing copper untouched; a board "
            "that already has ground zones needs replace_existing_planes=true to re-pour."
        ),
    )
    routing_batches: tuple[RoutingRequest, ...] = Field(
        default=(),
        description=(
            "Small homogeneous net batches. Keep high-current, high-voltage, differential, and "
            "timing-critical nets out of generic batches. May be empty for a placement-only or "
            "layout-only change set."
        ),
    )
    require_board_complete: bool = True

    @model_validator(mode="after")
    def at_least_one_stage(self) -> PcbPhaseRequest:
        if not (
            self.layout is not None
            or self.placement_operations
            or self.grounding is not None
            or self.routing_batches
        ):
            raise ValueError(
                "a PCB change set needs at least one of: layout, placement_operations, "
                "grounding, routing_batches"
            )
        if self.layout is not None and self.layout.footprint_overrides:
            raise ValueError(
                "footprint_overrides change the schematic and belong to prepare_schematic_change "
                "as update_property operations, not to the PCB acceptance gate"
            )
        return self
```

This lifts the `routing_batches` `min_length=1` that made placement-only and grounding-only change sets impossible. `PcbLayoutPlan` is declared later in the file than `PcbPhaseRequest`; because the module has `from __future__ import annotations`, the forward reference resolves — no reordering needed. Verify with the schema dump in Step 7.

- [ ] **Step 4: Honour the explicit ground net**

In `src/copperbrain/services/pcb_grounding.py`, replace `_target_nets`:

```python
    @staticmethod
    def _target_nets(request: GroundingRequest, candidates: tuple[str, ...]) -> tuple[str, ...]:
        """Prefer the caller's reviewed ground nets; fall back to the name heuristic only."""
        if request.domains:
            return tuple(item.net_name for item in request.domains)
        if request.net_name is not None:
            return (request.net_name,)
        if not candidates:
            raise CopperbrainError(
                ErrorCode.NOT_FOUND,
                "No component ground net was detected",
                actionable_hint=(
                    "Ground nets are auto-detected only by name (GND, AGND, PGND, VSS, 0V, "
                    "GND_*, *_GND). Pass grounding.net_name explicitly for any other name."
                ),
            )
        return candidates
```

The existence check that follows in `prepare` must now run against every named net, not only the heuristic candidates. In `prepare`, replace the `candidates = tuple(sorted(...))` / `target_nets = self._target_nets(...)` pair with:

```python
        candidates = tuple(
            sorted(
                name
                for name, item in parsed.nets.items()
                if item.pad_count and _is_ground_net(name)
            )
        )
        target_nets = self._target_nets(request, candidates)
        on_board = {name for name, item in parsed.nets.items() if item.pad_count}
        missing = tuple(item for item in target_nets if item not in on_board)
        if missing:
            raise CopperbrainError(
                ErrorCode.NOT_FOUND,
                "Requested ground nets are not present on the board",
                actionable_hint="Take net names verbatim from get_pcb_summary.",
                details={
                    "nets": missing,
                    "detected_ground_nets": candidates,
                    "board_nets_with_pads": tuple(sorted(on_board)),
                },
            )
```

Delete the old `missing = tuple(item for item in selected if item not in candidates)` block that lived inside `_target_nets` — that check has moved and widened.

- [ ] **Step 5: Skip the grounding stage when unset**

In `src/copperbrain/services/pcb_phase.py`, wrap the grounding stage:

```python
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
```

When grounding is skipped, existing ground zones on the board must still be excluded from routing. Immediately after the block, add:

```python
        if request.grounding is None:
            reviewed_ground_planes = self.adapter.zone_net_names(workspace_session.pcb_file)
```

If `PcbFileAdapter` has no `zone_net_names`, add it in `src/copperbrain/adapters/pcb_design.py` next to `ground_plane_layers`, returning the sorted distinct net names of every zone on the board. Write its unit test in `tests/adapters/test_pcb_design_adapter.py` in the same commit.

- [ ] **Step 6: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_grounding.py tests/services/test_pcb_phase.py tests/adapters/test_pcb_design_adapter.py -v`
Expected: PASS.

- [ ] **Step 7: Confirm the published schema**

Run:

```bash
./.venv/Scripts/python.exe -c "import json;from pydantic import TypeAdapter;from copperbrain.models import PcbPhaseRequest;print(json.dumps(TypeAdapter(PcbPhaseRequest).json_schema()['properties'],indent=1))"
```

Expected: `layout`, `grounding` and `routing_batches` each carry the description text written in Step 3, and `required` no longer lists `routing_batches`.

- [ ] **Step 8: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/models.py src/copperbrain/services/pcb_grounding.py src/copperbrain/services/pcb_phase.py src/copperbrain/adapters/pcb_design.py tests/
git commit -m "feat: make grounding optional and honour an explicitly named ground net"
```

---

### Task 8: Give `PcbLayoutService` the aggregate-workspace flags

Before layout can run inside the PCB gate it must stop publishing its own preview and stop enforcing a perfect placement score — the aggregate has its own final placement and DRC gate, and the placement stage that follows layout is what optimizes coordinates.

**Files:**
- Modify: `src/copperbrain/services/pcb_layout.py:67-76, 166-206, 246-249`
- Test: `tests/services/test_pcb_layout_service.py`

**Interfaces:**
- Consumes: `publish_preview`.
- Produces: `PcbLayoutService(projects, data_dir, *, publish_artifacts: bool = True, require_placement_score: bool = True)`. Matches the flag name already used by `PcbDesignService`, `PcbGroundingService`, and `PcbRoutingService`.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_pcb_layout_service.py`:

```python
def test_layout_service_defaults_match_the_standalone_contract(tmp_path: Path) -> None:
    service = PcbLayoutService(ProjectService(), tmp_path)

    assert service.publish_artifacts is True
    assert service.require_placement_score is True


def test_aggregate_flags_disable_publication_and_the_score_gate(tmp_path: Path) -> None:
    service = PcbLayoutService(
        ProjectService(), tmp_path, publish_artifacts=False, require_placement_score=False
    )

    assert service.publish_artifacts is False
    assert service.require_placement_score is False


def test_score_gate_is_absent_from_the_checks_when_disabled(layout_workspace) -> None:
    """A layout the aggregate will optimize afterwards must not be failed on its score."""
    session, schematic, pcb = layout_workspace
    service = PcbLayoutService(ProjectService(), pcb.parent, require_placement_score=False)

    validation, _erc, _drc, analysis = service._validate_workspace(session, schematic, pcb)

    assert analysis.score < 100
    assert "placement_score_100" not in validation.checks
```

`layout_workspace` yields a prepared workspace whose placement deliberately overlaps two
footprints, so `analysis.score` is below 100. Build it from the fixtures already used elsewhere in
`tests/services/test_pcb_layout_service.py`; skip it when `detect_kicad().selected_cli is None`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_layout_service.py -k "aggregate_mode or score_gate" -v`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'publish_artifacts'`.

- [ ] **Step 3: Add the flags**

Replace `PcbLayoutService.__init__`:

```python
    def __init__(
        self,
        projects: ProjectService,
        data_dir: Path,
        *,
        publish_artifacts: bool = True,
        require_placement_score: bool = True,
    ) -> None:
        self.projects = projects
        self.data_dir = data_dir
        self.publish_artifacts = publish_artifacts
        self.require_placement_score = require_placement_score
        self.layout_adapter = PcbLayoutAdapter()
        self.pcb_adapter = PcbFileAdapter()
        self.schematic_adapter = SchematicApiAdapter()
        self._changes: dict[str, _PreparedLayout] = {}
```

In `_validate_workspace`, make the score check conditional:

```python
        checks = {
            **parser.checks,
            **{f"pcb_{key}": value for key, value in pcb_parser.checks.items()},
            "erc_available": erc_after.available and erc_after.error is None,
            "erc_no_new_errors": not erc_new,
            "drc_available": drc_after.available and drc_after.error is None,
            "drc_no_new_errors": not drc_new,
        }
        if self.require_placement_score:
            checks["placement_score_100"] = analysis.score == 100
```

In `prepare`, make publication conditional:

```python
        if self.publish_artifacts:
            preview_directory = publish_preview(workspace, session.root, identifier)
            preview_pdf: Path | None = preview_directory / pdf.relative_to(workspace)
        else:
            preview_directory = workspace
            preview_pdf = None
```

Keep the subsequent `PcbLayoutChangeSet(...)` construction, passing `preview_directory=preview_directory` and `preview_pdf=preview_pdf`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_layout_service.py -v`
Expected: PASS.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/services/pcb_layout.py tests/services/test_pcb_layout_service.py
git commit -m "feat: add aggregate-workspace flags to the layout service"
```

---

### Task 9: Run headless layout as the first stage of `prepare_pcb_acceptance`

This is the task that closes the workflow hole. It makes the README's existing claim true and keeps the gate count at three.

**Files:**
- Modify: `src/copperbrain/services/pcb_phase.py:164-331`
- Test: `tests/services/test_pcb_phase.py`, `tests/integration/test_kicad_workflow.py`

**Interfaces:**
- Consumes: `PcbPhaseRequest.layout` (Task 7), `PcbLayoutService(..., publish_artifacts=False, require_placement_score=False)` (Task 8).
- Produces: `PcbPhaseChangeSet.affected_files` is now derived from the stages that ran — `(pcb,)`, or `(pcb, project.kicad_dru)` when the layout stage migrated managed pair rules.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_pcb_phase.py`:

```python
def test_layout_stage_populates_an_empty_board(scaffolded_project_session) -> None:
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
```

`scaffolded_project_session` must yield a `PcbPhaseService` plus a session for a project whose `.kicad_pcb` is empty and whose schematic has exactly `R1` and `R2` with footprints. Build it from `ProjectScaffoldAdapter` plus two `add_component` operations, and gate it on the existing `kicad_symbol_libraries` fixture — mark it `@pytest.mark.skipif` when `detect_kicad().selected_cli is None`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py -k layout_stage -v`
Expected: FAIL — no `initialize rectangular PCB` entry; `prepare` never touches layout.

- [ ] **Step 3: Import and instantiate the layout service**

In `src/copperbrain/services/pcb_phase.py`, add to the imports:

```python
from copperbrain.services.pcb_layout import PcbLayoutService
```

Inside `prepare`, alongside the other child services:

```python
        layout = PcbLayoutService(
            workspace_projects,
            child_data,
            publish_artifacts=False,
            require_placement_score=False,
        )
```

- [ ] **Step 4: Run the layout stage before placement**

Insert directly above the `if request.placement_operations:` block:

```python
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
            layout.apply(layout_change.id, confirmed=True, editor_closed=True)
            child_ids.append(layout_change.id)
            semantic_diff.extend(layout_change.semantic_diff)
            extra_affected.extend(
                workspace_relative
                for workspace_relative in layout_change.affected_files
                if workspace_relative.suffix == ".kicad_dru"
            )
            workspace_session = workspace_projects.open_project(workspace)
```

- [ ] **Step 5: Derive `affected_files` from the stages that ran**

Replace the hardcoded `affected_files=(live_pcb,)` in the `PcbPhaseChangeSet(...)` construction. Above it, add:

```python
        live_pcb = session.pcb_file
        affected_files: tuple[Path, ...] = (live_pcb,)
        for workspace_file in extra_affected:
            live_file = session.root / workspace_file.relative_to(workspace)
            if live_file not in affected_files:
                affected_files = (*affected_files, live_file)
```

and pass `affected_files=affected_files`.

`apply()` already loops `change_set.affected_files` for both the snapshot and the atomic copy, so rollback covers the extra file with no further change. One caveat to handle: `_atomic_copy(prepared.workspace / relative, affected)` fails if the live file does not exist yet but the workspace one does. Guard the snapshot loop in `apply()`:

```python
        for affected in change_set.affected_files:
            relative = affected.relative_to(session.root)
            destination = snapshot / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if affected.is_file():
                shutil.copy2(affected, destination)
```

and record which files were absent so `rollback` deletes rather than restores them:

```python
        created = tuple(
            affected for affected in change_set.affected_files if not affected.is_file()
        )
```

Store `created` on `_PreparedPcbPhase` as a new field `created_files: tuple[Path, ...] = ()` and, in `rollback`, unlink each of them instead of copying from the snapshot:

```python
        for affected in prepared.change_set.affected_files:
            relative = affected.relative_to(session.root)
            if affected in prepared.created_files:
                affected.unlink(missing_ok=True)
            else:
                _atomic_copy(prepared.snapshot / relative, affected)
```

Add `created_files` to `PcbPhaseChangeRecord` in `models.py` as `created_relative_files: tuple[Path, ...] = ()` and round-trip it in `_persist`/`_load` so rollback survives a restart.

- [ ] **Step 6: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py tests/integration/test_kicad_workflow.py -v`
Expected: PASS.

- [ ] **Step 7: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/services/pcb_phase.py src/copperbrain/models.py tests/
git commit -m "feat: run headless PCB layout as the first aggregate stage"
```

---

### Task 10: Document the layout stage on the MCP boundary

`prepare_pcb_acceptance`'s docstring is what an agent reads before calling it. It must now name the layout stage and say when to use it.

**Files:**
- Modify: `src/copperbrain/server.py:379-392`
- Modify: `src/copperbrain/server.py:71-90` (INSTRUCTIONS)
- Modify: `README.md:274-281`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: nothing.
- Produces: no signature change.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_server.py`:

```python
@pytest.mark.anyio
async def test_pcb_acceptance_documents_the_layout_stage() -> None:
    tools = {tool.name: tool for tool in await server.mcp.list_tools()}

    description = tools["prepare_pcb_acceptance"].description or ""

    assert "layout" in description
    assert "footprint" in description
```

Follow the async-test convention already used in `tests/test_server.py`; if that module has no async tests yet, call `anyio.run(...)` from a synchronous test instead of adding a plugin dependency.

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -k documents_the_layout -v`
Expected: FAIL.

- [ ] **Step 3: Rewrite the docstring**

```python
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
```

- [ ] **Step 4: Update the server instructions**

In `INSTRUCTIONS`, replace the third paragraph's opening sentence so the aggregate stage list is discoverable before any tool call:

```
There are exactly three acceptance gates, and each one needs explicit user consent for
`confirmed`: accept_schematic (scaffold or schematic), accept_design_rules (widths, clearances,
vias, netclasses), and accept_pcb (one aggregate change set built by prepare_pcb_acceptance from
optional layout, placement, grounding, and routing stages). A newly created project has an empty
board: its first prepare_pcb_acceptance needs a `layout` stage.
```

- [ ] **Step 5: Correct the README**

In `README.md`, replace the "Headless PCB initialization via MCP" opening paragraph, which currently describes an unreachable internal composer, with:

```markdown
For an empty board, `prepare_pcb_acceptance` accepts an optional `layout` stage: a typed
rectangular outline, one placement for every physical schematic footprint, and optional fixed M3
mounting holes. It synchronizes footprints, builds the unrouted PCB, and runs comparative ERC/DRC
inside the aggregate workspace. There is no separate layout preview or acceptance — it is covered
by the single PCB gate. Footprint substitutions are a schematic change: send them to
`prepare_schematic_change` as `update_property` operations before preparing the PCB.
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -v`
Expected: PASS.

- [ ] **Step 7: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/server.py README.md tests/test_server.py
git commit -m "docs: describe the layout stage on the PCB acceptance boundary"
```

---

# Phase 4 — Project correctness

---

### Task 11: Stop silently analysing the wrong sheet or the wrong board

`summary`, `analyze`, `trace_net`, and `run_erc` all use `schematic_files[0]` — alphabetically first, which on a hierarchical project is usually a sub-sheet, not the root. `pcb_file` is `pcb_candidates[0]` with no check at all, while two `.kicad_pro` files are correctly refused. Both failures are silent and produce plausible-looking wrong output.

**Files:**
- Modify: `src/copperbrain/services/projects.py:93-157`
- Test: `tests/services/test_projects.py`

**Interfaces:**
- Consumes: `ProjectSummary.warnings` (declared but never populated today).
- Produces: `ProjectSession.root_schematic: Path` — the sheet matching the project stem when present, else the alphabetically first. Existing `schematic_files` is unchanged. `ProjectSummary.warnings` is populated.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_projects.py`:

```python
def test_root_schematic_matches_the_project_stem(tmp_path: Path) -> None:
    root = tmp_path / "board"
    root.mkdir()
    (root / "board.kicad_pro").write_text('{"meta": {"version": 3}}\n', encoding="utf-8")
    for name in ("amp.kicad_sch", "board.kicad_sch", "psu.kicad_sch"):
        (root / name).write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")

    session = ProjectService().open_project(root)

    assert session.root_schematic.name == "board.kicad_sch"
    assert len(session.schematic_files) == 3


def test_multiple_boards_are_reported_as_a_warning(tmp_path: Path) -> None:
    root = tmp_path / "board"
    root.mkdir()
    (root / "board.kicad_pro").write_text('{"meta": {"version": 3}}\n', encoding="utf-8")
    (root / "board.kicad_sch").write_text("(kicad_sch (version 20250114))\n", encoding="utf-8")
    (root / "board.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
    (root / "alternate.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")

    session = ProjectService().open_project(root)

    assert session.pcb_file is not None
    assert session.pcb_file.name == "board.kicad_pcb"
    assert any("alternate.kicad_pcb" in item for item in session.warnings)
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_projects.py -k "root_schematic or multiple_boards" -v`
Expected: FAIL — `AttributeError: 'ProjectSession' object has no attribute 'root_schematic'`.

- [ ] **Step 3: Extend the session model**

In `src/copperbrain/models.py`, add two fields to `ProjectSession`, after `schematic_files`:

```python
    root_schematic: Path
    warnings: tuple[str, ...] = ()
```

`root_schematic` is required, so every construction site must supply it. There is exactly one: `ProjectService.open_project`.

- [ ] **Step 4: Select the root sheet and the matching board**

In `src/copperbrain/services/projects.py`, replace the selection block inside `open_project`:

```python
        stem = project_file.stem
        root_schematic = next(
            (item for item in schematics if item.stem == stem),
            schematics[0],
        )
        pcb_file = next(
            (item for item in pcb_candidates if item.stem == stem),
            pcb_candidates[0] if pcb_candidates else None,
        )
        warnings: list[str] = []
        if len(schematics) > 1 and root_schematic is schematics[0] and schematics[0].stem != stem:
            warnings.append(
                f"No sheet is named {stem}.kicad_sch; netlist and ERC use "
                f"{root_schematic.name}, which may not be the root sheet."
            )
        if len(pcb_candidates) > 1:
            others = ", ".join(item.name for item in pcb_candidates if item != pcb_file)
            warnings.append(
                f"The project directory holds more than one board; using "
                f"{pcb_file.name if pcb_file else 'none'} and ignoring {others}."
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
```

- [ ] **Step 5: Route every consumer to the root sheet**

Replace `session.schematic_files[0]` with `session.root_schematic` in:

- `src/copperbrain/services/projects.py` — `summary` (netlist export) and `run_erc`
- `src/copperbrain/services/pcb_layout.py:172, 223, 252` — ERC baseline, `relative_schematic`, `affected`
- Any other hit. Find them all with:

```bash
./.venv/Scripts/python.exe -m ruff check --select F . && grep -rn "schematic_files\[0\]" src/
```

Expected after the edit: `grep` returns nothing.

- [ ] **Step 6: Surface the warnings in the summary**

In `ProjectService.summary`, pass them through:

```python
        return ProjectSummary(
            session_id=session.id,
            sheets=tuple(str(item.relative_to(session.root)) for item in session.schematic_files),
            components=components,
            nets=nets,
            power_symbols=powers,
            warnings=session.warnings,
        )
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest -q`
Expected: PASS. Sessions persisted by Task 1 before this change lack `root_schematic`; `get_session` already swallows `ValueError` from `model_validate_json` and falls through to the not-found hint, so a stale session file degrades to "call open_project again" rather than crashing. Confirm this by hand:

```bash
./.venv/Scripts/python.exe -c "from copperbrain.models import ProjectSession; ProjectSession.model_validate_json('{}')" 2>&1 | tail -2
```

- [ ] **Step 8: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/models.py src/copperbrain/services/projects.py src/copperbrain/services/pcb_layout.py tests/services/test_projects.py
git commit -m "fix: select the root sheet and the matching board, and report ambiguity"
```

---

### Task 12: Require `editor_closed` consistently across the acceptance gates

`accept_schematic` and `rollback_accepted_phase` default `editor_closed=True`, so an agent that omits it attests something the server instructions say requires user action. `accept_design_rules` and `accept_pcb` require it explicitly. Note the real risk is bounded — `require_editor_closed` independently refuses when a `.lck` file exists — so this is a contract-consistency fix, not a data-safety fix.

**Files:**
- Modify: `src/copperbrain/server.py:332-345, 423-435`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `accept_schematic(change_set_id, change_kind, confirmed, editor_closed, verbosity="summary")` — `editor_closed` becomes required and moves before the defaulted `verbosity`. `rollback_accepted_phase(phase, change_set_id, editor_closed)` — required.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_server.py`:

```python
def test_every_acceptance_gate_requires_an_editor_attestation() -> None:
    for name in ("accept_schematic", "accept_design_rules", "accept_pcb"):
        schema = server.mcp._tool_manager._tools[name].parameters
        assert "editor_closed" in schema["required"], name
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -k editor_attestation -v`
Expected: FAIL on `accept_schematic`.

- [ ] **Step 3: Make the parameter required**

In `src/copperbrain/server.py`, change the two signatures:

```python
def accept_schematic(
    change_set_id: str,
    change_kind: SchematicChangeKind,
    confirmed: bool,
    editor_closed: bool,
    verbosity: ResponseVerbosity = "summary",
) -> dict[str, object]:
```

```python
def rollback_accepted_phase(
    phase: AcceptedPhase,
    change_set_id: AcceptedChangeSetId,
    editor_closed: bool,
) -> dict[str, object]:
```

Add to the `accept_schematic` docstring, after the existing text:

```
    editor_closed is ignored for change_kind="project_creation": that phase creates files in a
    directory KiCad has never opened.
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -v`
Expected: PASS. Existing tests that call `accept_schematic` without `editor_closed` now fail with a validation error — add `editor_closed=True` to each call site rather than restoring the default.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/server.py tests/
git commit -m "fix: require an explicit editor attestation on every acceptance gate"
```

---

# Phase 5 — Performance and resources

---

### Task 13: Cache KiCad detection behind a TTL

`detect_kicad()` has 30 call sites and no cache. Each call enumerates both Windows registry Uninstall views, globs install roots, spawns `kicad-cli --version` (5 s timeout), and runs two recursive `rglob("*")` walks that only terminate early when a JLC plugin is actually found. Measured at 0.22 s on a clean machine — `pcb_phase.prepare` alone pays it five times, plus every nested service call.

**Files:**
- Modify: `src/copperbrain/adapters/kicad_detection.py:137-147`
- Test: `tests/adapters/test_kicad_detection.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `detect_kicad(*, refresh: bool = False) -> KicadDetection` and `reset_detection_cache() -> None`. The `detect_kicad` MCP tool passes `refresh=True`; every internal caller keeps the zero-argument form and gets the cached value.

- [ ] **Step 1: Write the failing test**

Add to `tests/adapters/test_kicad_detection.py`:

```python
def test_detection_is_cached_between_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    kicad_detection.reset_detection_cache()
    calls = 0

    def counting_installations() -> tuple[IntegrationStatus, ...]:
        nonlocal calls
        calls += 1
        return ()

    monkeypatch.setattr(kicad_detection, "_find_installations", counting_installations)
    monkeypatch.setattr(kicad_detection, "_user_data_directories", lambda: ())
    monkeypatch.setattr(kicad_detection, "_detect_plugins", lambda _dirs: ())

    kicad_detection.detect_kicad()
    kicad_detection.detect_kicad()

    assert calls == 1

    kicad_detection.detect_kicad(refresh=True)

    assert calls == 2
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_kicad_detection.py -k cached -v`
Expected: FAIL — `AttributeError: module has no attribute 'reset_detection_cache'`.

- [ ] **Step 3: Implement the TTL cache**

In `src/copperbrain/adapters/kicad_detection.py`, add `import threading` and `import time` to the imports, then replace `detect_kicad`:

```python
#: A KiCad installation does not appear or vanish mid-operation; re-probing the registry, the
#: CLI subprocess, and two recursive plugin walks on each of thirty call sites is pure latency.
_DETECTION_TTL_SECONDS = 60.0
_detection_lock = threading.Lock()
_detection_cache: tuple[float, KicadDetection] | None = None


def reset_detection_cache() -> None:
    """Drop the memoized detection so a test or an explicit refresh re-probes the machine."""
    global _detection_cache
    with _detection_lock:
        _detection_cache = None


def detect_kicad(*, refresh: bool = False) -> KicadDetection:
    """Detect supported KiCad installations and optional plugins without fixed paths."""
    global _detection_cache
    with _detection_lock:
        cached = _detection_cache
        if not refresh and cached is not None:
            stamped, detection = cached
            if time.monotonic() - stamped < _DETECTION_TTL_SECONDS:
                return detection
        installations = _find_installations()
        data_dirs = _user_data_directories()
        detection = KicadDetection(
            installations=installations,
            selected_cli=installations[0].path if installations else None,
            user_data_directories=data_dirs,
            plugins=_detect_plugins(data_dirs),
        )
        _detection_cache = (time.monotonic(), detection)
        return detection
```

Holding the lock across the probe is deliberate: handlers are already serialized through `_HANDLER_LIMITER`, so there is no contention to lose, and it guarantees the expensive walk runs once.

- [ ] **Step 4: Make the MCP tool bypass the cache**

In `src/copperbrain/server.py`, the `detect_kicad` tool exists so a user can confirm a fresh install:

```python
@tool(title="Detect KiCad installation", read_only=True, idempotent=True)
def detect_kicad() -> dict[str, object]:
    """Detect KiCad versions, CLI paths, user data directories, and JLC plugins.

    Call this before any project work to confirm which capabilities are actually available.
    Results are re-probed on every call, so it also refreshes Copperbrain's internal cache after
    you install or upgrade KiCad.
    """
    return detect_kicad_service(refresh=True).model_dump(mode="json")
```

- [ ] **Step 5: Run the tests and measure**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_kicad_detection.py -v`
Expected: PASS.

Then confirm the win:

```bash
./.venv/Scripts/python.exe -c "import time;from copperbrain.adapters.kicad_detection import detect_kicad;detect_kicad(refresh=True);t=time.perf_counter();[detect_kicad() for _ in range(30)];print('30 cached calls:',round(time.perf_counter()-t,4),'s')"
```

Expected: well under 0.01 s total, against roughly 6.6 s before.

- [ ] **Step 6: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/adapters/kicad_detection.py src/copperbrain/server.py tests/adapters/test_kicad_detection.py
git commit -m "perf: memoize KiCad detection behind a short TTL"
```

---

### Task 14: Re-discover the routing backend instead of freezing it at import

`KiCadRoutingToolsAdapter.discover()` runs once at module import. A backend installed after the server started stays invisible until the client restarts the server, while `detect_kicad()` re-probes. Make `get_routing_backend_status` re-discover.

**Files:**
- Modify: `src/copperbrain/adapters/kicad_routing_tools.py:150-173`
- Modify: `src/copperbrain/server.py:776-782`
- Test: `tests/adapters/test_kicad_routing_tools.py`

**Interfaces:**
- Consumes: `KiCadRoutingToolsAdapter.discover`.
- Produces: `KiCadRoutingToolsAdapter.rediscover() -> None` — re-runs root discovery in place, so every service holding a reference to the shared adapter sees the new runtime without re-instantiation.

- [ ] **Step 1: Write the failing test**

Add to `tests/adapters/test_kicad_routing_tools.py`:

```python
def test_rediscover_picks_up_a_late_installation(tmp_path: Path) -> None:
    adapter = KiCadRoutingToolsAdapter.discover(tmp_path)

    assert adapter.runtime_root is None

    runtime = tmp_path / "integrations" / "kicad-routing-tools" / "1.2.0"
    runtime.mkdir(parents=True)
    (runtime / "route.py").write_text("", encoding="utf-8")
    (runtime / "VERSION").write_text("1.2.0\n", encoding="utf-8")

    adapter.rediscover()

    assert adapter.runtime_root == runtime.resolve()
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_kicad_routing_tools.py -k rediscover -v`
Expected: FAIL — `AttributeError: 'KiCadRoutingToolsAdapter' object has no attribute 'rediscover'`.

- [ ] **Step 3: Implement `rediscover`**

`discover` currently discards the arguments it needs to repeat the search. Store them in `__init__` and add the method:

In `__init__`, after the existing assignments:

```python
        self.data_dir: Path | None = None
        self.explicit_root: Path | None = None
```

In `discover`, before returning:

```python
        adapter = cls(
            runtime_root=roots[0] if roots else None,
            python_path=explicit_python,
            kicad_python_path=_kicad_python(),
            timeout_seconds=timeout_seconds,
            stall_seconds=stall_seconds,
        )
        adapter.data_dir = data_dir
        adapter.explicit_root = explicit_root
        return adapter
```

Then:

```python
    def rediscover(self) -> None:
        """Re-probe for a runtime installed after this adapter was constructed."""
        if self.data_dir is None:
            return
        roots = _candidate_roots(self.data_dir, self.explicit_root)
        self.runtime_root = roots[0].resolve() if roots else None
        self.kicad_python_path = _kicad_python()
```

- [ ] **Step 4: Re-discover from the status tool**

In `src/copperbrain/server.py`:

```python
@tool(title="Get routing backend status", read_only=True, idempotent=True)
def get_routing_backend_status() -> dict[str, object]:
    """Report managed KiCadRoutingTools, Rust core, and KiCad bridge availability.

    Check this before planning routing: when the backend is unavailable there is no fallback.
    Each call re-probes, so it also picks up a backend installed after the server started.
    """
    routing_backend.rediscover()
    return pcb_routing.backend_status().model_dump(mode="json")
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/adapters/test_kicad_routing_tools.py -v`
Expected: PASS.

- [ ] **Step 6: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/adapters/kicad_routing_tools.py src/copperbrain/server.py tests/adapters/test_kicad_routing_tools.py
git commit -m "fix: re-discover the routing backend on status requests"
```

---

### Task 15: Reclaim aggregate workspaces and unify child state

`prepare_pcb_acceptance` copies the whole project into `workspaces/<id>` and writes child state into `pcb-phase-child-state/<id>`; neither is ever removed, including when a routing batch raises midway. Separately, the routing child service is constructed with `self.data_dir` while placement and grounding get `child_data`, so internal routing change-set records land in the top-level store.

**Files:**
- Modify: `src/copperbrain/services/pcb_phase.py:164-331, 421-446`
- Test: `tests/services/test_pcb_phase.py`

**Interfaces:**
- Consumes: `_remove_tree` from `copperbrain.services.outputs`.
- Produces: `PcbPhaseService._discard_workspace(identifier: str) -> None`.

- [ ] **Step 1: Write the failing test**

Add to `tests/services/test_pcb_phase.py`:

```python
def test_failed_prepare_leaves_no_workspace(tmp_path: Path, failing_phase_service) -> None:
    service, session, request = failing_phase_service

    with pytest.raises(CopperbrainError):
        service.prepare(session.id, request)

    assert list((service.data_dir / "workspaces").glob("*")) == []
    assert list((service.data_dir / "pcb-phase-child-state").glob("*")) == []


def test_rollback_reclaims_the_workspace(applied_phase) -> None:
    service, change_set_id = applied_phase

    service.rollback(change_set_id, confirmed=True, editor_closed=True)

    assert list((service.data_dir / "workspaces").glob("*")) == []
```

Build `failing_phase_service` around a request whose routing batch names a net that does not exist on the board, which makes `routing.propose` raise.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py -k "leaves_no_workspace or reclaims" -v`
Expected: FAIL — both directories survive.

- [ ] **Step 3: Route routing child state to the child directory**

In `prepare`, change the routing service construction:

```python
        routing = PcbRoutingService(
            workspace_projects,
            child_data,
            routing_backend=self.routing_backend,
            publish_artifacts=False,
        )
```

Connectivity metrics must stay reachable through `get_connectivity_metrics`, so after the batch loop copy the run records up to the shared store:

```python
        child_metrics = child_data / "connectivity-metrics"
        if child_metrics.is_dir():
            shared_metrics = self.data_dir / "connectivity-metrics"
            shared_metrics.mkdir(parents=True, exist_ok=True)
            for record in child_metrics.glob("*.json"):
                _atomic_copy(record, shared_metrics / record.name)
```

Confirm the directory name first — read it from `PcbRoutingService._records_dir` or its metrics equivalent in `src/copperbrain/services/pcb_routing.py` and use the real constant rather than the literal above if it differs.

- [ ] **Step 4: Promote the tree-removal helper, then add cleanup**

`outputs.py` names its recursive delete `_remove_tree` — private, and `pcb_phase` now needs it. First rename the definition (`outputs.py:33`) and its four in-module call sites (`outputs.py:116, 124, 131, 133`) to `remove_tree`. No other module references it:

```bash
./.venv/Scripts/python.exe -m ruff check . && grep -rn "_remove_tree" src/
```

Expected after the rename: `grep` returns nothing.

Then in `pcb_phase.py` extend the existing outputs import to:

```python
from copperbrain.services.outputs import (
    PROJECT_COPY_IGNORE,
    publish_preview,
    remove_tree,
    require_current_preview,
)
```

and add the helper:

```python
    def _discard_workspace(self, identifier: str) -> None:
        """Reclaim the private aggregate copy; a change set never reads it after apply."""
        for path in (
            self.data_dir / "workspaces" / identifier,
            self.data_dir / "pcb-phase-child-state" / identifier,
        ):
            if path.is_dir():
                remove_tree(path)
```

Wrap the staged body of `prepare` in `try/except` so a mid-batch failure cleans up:

```python
        try:
            ...  # every stage, validation, preview, and change-set construction
        except Exception:
            self._discard_workspace(identifier)
            raise
```

The workspace must survive a successful `prepare`, because `validate` and `apply` both read from it. Reclaim it at the two terminal states instead — at the end of `apply`, after `self._persist(prepared, session.root)`:

```python
        self._discard_workspace(change_set_id)
```

and at the end of `rollback`, after its `self._persist(...)`:

```python
        self._discard_workspace(change_set_id)
```

`apply` already copied every affected file out of the workspace and into the snapshot, so nothing downstream needs it. `_load` refuses a change set whose workspace is gone with `CONFLICT: PCB phase workspace is unavailable` — correct for an already-applied set, whose only remaining legal operation is `rollback` from the snapshot. Adjust `_load` so it tolerates a missing workspace when `record.change_set.status` is `APPLIED` or `ROLLED_BACK`:

```python
        workspace = record.workspace.resolve()
        private_root = (self.data_dir / "workspaces").resolve()
        terminal = record.change_set.status in {ChangeStatus.APPLIED, ChangeStatus.ROLLED_BACK}
        if not workspace.is_relative_to(private_root) or (not workspace.is_dir() and not terminal):
            raise CopperbrainError(ErrorCode.CONFLICT, "PCB phase workspace is unavailable")
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/services/test_pcb_phase.py tests/services/test_outputs.py -v`
Expected: PASS.

- [ ] **Step 6: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/services/pcb_phase.py src/copperbrain/services/outputs.py tests/
git commit -m "fix: reclaim aggregate PCB workspaces and isolate child routing state"
```

---

### Task 16: Correct the concurrency claim in the README

Handlers run on a worker thread through `anyio.to_thread.run_sync` with a single-token `CapacityLimiter`. A thread cannot be cancelled, so a client cancellation during a 900 s routing run neither stops the subprocess nor releases the token — the next tool call blocks for the full duration. The README currently promises otherwise. This is a documentation fix; changing the execution model is out of scope for this plan.

**Files:**
- Modify: `README.md:108-113`
- Modify: `src/copperbrain/server.py:134-137`

**Interfaces:** none.

- [ ] **Step 1: Correct the README paragraph**

Replace the "Handlers are dispatched onto a worker thread…" paragraph with:

```markdown
Handlers are dispatched onto a worker thread and serialized through a single token, so shared
sessions and change-set workspaces are touched by one operation at a time. The stdio loop keeps
answering pings for the whole run. Note that a long KiCad CLI run, routing candidate, or catalog
download cannot be interrupted once started: the worker thread runs to completion, holds the
token, and a cancellation is only observed after it finishes. Size routing batches accordingly —
`COPPERBRAIN_ROUTING_TIMEOUT_SECONDS` (default 900) bounds a single run. `get_project_creation_status`
is the one tool that bypasses the token, so an in-flight project creation stays observable.
```

- [ ] **Step 2: Correct the code comment**

```python
#: KiCad CLI runs, routing backends, and catalog downloads block for minutes. They are executed on
#: a worker thread so the stdio loop keeps answering pings, and serialized through one token so
#: shared sessions and change-set workspaces keep their current semantics. A running handler is
#: not cancellable: the thread holds the token until the underlying subprocess returns.
_HANDLER_LIMITER = anyio.CapacityLimiter(1)
```

- [ ] **Step 3: Verify and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add README.md src/copperbrain/server.py
git commit -m "docs: state that a running handler is not cancellable"
```

---

# Phase 6 — Cleanup

---

### Task 17: Delete the unreachable server functions

Twenty-nine module-level functions in `server.py` carry no `@tool` decorator and no caller. They are not MCP tools and not internal helpers — they are the residue of an earlier granular API. They inflate the file, and a reader (human or agent) reasonably assumes they are reachable.

**Files:**
- Modify: `src/copperbrain/server.py:539-546, 641-660, 702-773, 816-941, 1132-1151`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: nothing.
- Produces: nothing. Pure deletion, plus a regression test that pins the public surface.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_server.py`:

```python
EXPECTED_TOOLS = frozenset({
    "accept_design_rules", "accept_pcb", "accept_schematic", "analyze_pcb_constraints",
    "analyze_placement", "analyze_schematic", "analyze_unrouted_nets", "assess_pcb_readiness",
    "compare_components", "detect_kicad", "estimate_bom_cost", "estimate_component_cost",
    "find_alternatives", "generate_bom", "generate_symbol_from_pinout", "get_component_details",
    "get_connectivity_metrics", "get_footprint_placement", "get_pcb_summary",
    "get_project_creation_status", "get_project_summary", "get_routing_backend_status",
    "get_schematic_change_details", "import_component_assets", "inspect_pcb_net", "open_project",
    "prepare_pcb_acceptance", "prepare_pcb_rule_change", "prepare_project_creation",
    "prepare_schematic_change", "propose_component_placement", "propose_design_rules",
    "propose_pcb_routing", "rollback_accepted_phase", "run_drc", "run_erc", "search_components",
    "suggest_bom_substitutions", "trace_net", "validate_change", "validate_pcb_acceptance",
    "validate_pcb_rule_change", "validate_project_creation",
})


def test_published_tool_surface_is_pinned() -> None:
    assert frozenset(server.mcp._tool_manager._tools) == EXPECTED_TOOLS


def test_no_undecorated_handlers_remain() -> None:
    source = Path(server.__file__).read_text(encoding="utf-8")
    documented = {
        line.split("def ", 1)[1].split("(", 1)[0]
        for line in source.splitlines()
        if line.startswith("def ") and not line.startswith("def _")
    }
    assert documented - EXPECTED_TOOLS == {"main", "tool", "structured_message"}
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -k "pinned or undecorated" -v`
Expected: `test_published_tool_surface_is_pinned` passes; `test_no_undecorated_handlers_remain` fails, listing the 29 orphans.

- [ ] **Step 3: Delete the orphans**

Remove these functions and no others. All are top-level, undecorated, and uncalled:

`apply_project_creation`, `rollback_project_creation`, `apply_pcb_rule_change`,
`rollback_pcb_rule_change`, `prepare_placement_change`, `validate_placement_change`,
`apply_placement_change`, `rollback_placement_change`, `grounding_pcb`, `validate_grounding_pcb`,
`apply_grounding_pcb`, `rollback_grounding_pcb`, `export_pcb_preview`, `prepare_routing_change`,
`validate_routing_change`, `apply_routing_change`, `rollback_routing_change`,
`restore_routing_snapshot`, `get_routing_change_summary`, `prepare_pcb_finalization`,
`validate_pcb_finalization`, `apply_pcb_finalization`, `get_pcb_finalization_report`,
`prepare_pcb_layout_change`, `validate_pcb_layout_change`, `apply_pcb_layout_change`,
`rollback_pcb_layout_change`, `apply_change`, `rollback_change`.

The services behind them stay: `PcbLayoutService` is now reached through `pcb_phase` (Task 9); `PcbDesignService`, `PcbGroundingService`, and `PcbRoutingService` are reached the same way; `PcbFinalizationService` is reached through `assess_pcb_readiness`.

Then drop the imports and module-level instances that go unused. Let the tools tell you which:

```bash
./.venv/Scripts/python.exe -m ruff check --select F401,F841 src/copperbrain/server.py
```

Expected: `pcb_layout` at `server.py:114` is now unused — delete both the instance and the `PcbLayoutService` import, since `pcb_phase` constructs its own. Keep `GroundingRequest`, `PlacementOperation`, `RoutingPlan`, `PcbLayoutPlan` imports only if still referenced.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -v`
Expected: PASS. The tool count stays at 43 — this task removes no capability.

- [ ] **Step 5: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/server.py tests/test_server.py
git commit -m "refactor: delete the unreachable granular server handlers"
```

---

### Task 18: Pin the FastMCP integration against SDK drift

`tool()` reaches into `mcp._tool_manager._tools` and `_CopperbrainTool` overrides `Tool.run` with a positional signature. Both are private FastMCP surfaces and have already broken twice (`f2cec61`, `c7dbe74`). Deletion is not an option — the structured-error passthrough depends on them — so add a test that fails loudly on the next `mcp` bump instead of failing silently at runtime.

**Files:**
- Modify: `src/copperbrain/server.py:198-215, 285-302`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `mcp.server.fastmcp.tools.base.Tool`.
- Produces: nothing new.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_server.py`:

```python
def test_fastmcp_private_surface_is_still_shaped_as_expected() -> None:
    manager = server.mcp._tool_manager
    assert isinstance(manager._tools, dict), "FastMCP moved its tool registry"

    signature = inspect.signature(Tool.run)
    assert list(signature.parameters) == ["self", "arguments", "context", "convert_result"], (
        "FastMCP changed Tool.run; update _CopperbrainTool.run to match"
    )
    assert "model_fields" in dir(Tool), "FastMCP Tool is no longer a Pydantic model"


@pytest.mark.parametrize(
    ("arguments", "expected_code"),
    [
        ({"path": "/definitely/not/a/project"}, "not_found"),
        ({}, "invalid_input"),
    ],
)
def test_structured_errors_survive_the_transport(
    arguments: dict[str, object], expected_code: str
) -> None:
    with pytest.raises(ToolError) as failure:
        anyio.run(lambda: server.mcp.call_tool("open_project", arguments))

    assert str(failure.value).startswith(expected_code)
```

Import `inspect`, `anyio`, `Tool`, and `ToolError` in the test module.

- [ ] **Step 2: Run the test to verify it passes today**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_server.py -k "private_surface or survive_the_transport" -v`
Expected: PASS against the pinned `mcp>=1.12,<2`. This test is a tripwire, not a red-green cycle — its value is failing on the next bump with a message naming the fix.

- [ ] **Step 3: Document the coupling in the code**

Above `_CopperbrainTool`:

```python
class _CopperbrainTool(Tool):
    """FastMCP tool that preserves application errors and normalizes boundary validation.

    Couples to two private FastMCP surfaces: `Tool.run`'s signature and
    `FastMCP._tool_manager._tools`. `tests/test_server.py::test_fastmcp_private_surface_is_still_
    shaped_as_expected` fails on an incompatible `mcp` bump — read it before widening the pin in
    pyproject.toml.
    """
```

- [ ] **Step 4: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add src/copperbrain/server.py tests/test_server.py
git commit -m "test: pin the private FastMCP surfaces the transport depends on"
```

---

### Task 19: End-to-end regression for the reachable workflow

Every prior task is verified in isolation. This one proves the headline claim: a project created from nothing reaches an accepted PCB using only published MCP tools.

**Files:**
- Create: `tests/integration/test_reachable_workflow.py`
- Test: itself

**Interfaces:**
- Consumes: the published tool surface pinned in Task 17.
- Produces: nothing.

- [ ] **Step 1: Write the test**

```python
"""The documented gate sequence must be reachable using published MCP tools only."""

from __future__ import annotations

import anyio
import pytest

from copperbrain import server
from copperbrain.adapters.kicad_detection import detect_kicad

pytestmark = pytest.mark.skipif(
    detect_kicad().selected_cli is None, reason="KiCad CLI is not installed"
)


def _call(name: str, arguments: dict[str, object]) -> object:
    return anyio.run(lambda: server.mcp.call_tool(name, arguments))


def test_created_project_reaches_an_accepted_pcb(tmp_path, kicad_symbol_libraries) -> None:
    creation = _call(
        "prepare_project_creation",
        {"parent": str(tmp_path), "spec": {"name": "reachable"}, "request_id": "reach-0001"},
    )
    _call(
        "accept_schematic",
        {
            "change_set_id": creation["id"],
            "change_kind": "project_creation",
            "confirmed": True,
            "editor_closed": True,
        },
    )

    session = _call("open_project", {"path": str(tmp_path / "reachable")})
    schematic = _call(
        "prepare_schematic_change",
        {
            "session_id": session["id"],
            "operations": [
                {
                    "kind": "add_component",
                    "target": "R1",
                    "parameters": {
                        "lib_id": "Device:R",
                        "x": 100.0,
                        "y": 100.0,
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0603_1608Metric",
                    },
                },
                {
                    "kind": "add_component",
                    "target": "R2",
                    "parameters": {
                        "lib_id": "Device:R",
                        "x": 120.0,
                        "y": 100.0,
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0603_1608Metric",
                    },
                },
                {
                    "kind": "connect",
                    "target": "",
                    "parameters": {
                        "from_reference": "R1",
                        "from_pin": "2",
                        "to_reference": "R2",
                        "to_pin": "1",
                    },
                },
            ],
        },
    )
    _call(
        "accept_schematic",
        {
            "change_set_id": schematic["change_set_id"],
            "change_kind": "schematic",
            "confirmed": True,
            "editor_closed": True,
        },
    )

    session = _call("open_project", {"path": str(tmp_path / "reachable")})
    phase = _call(
        "prepare_pcb_acceptance",
        {
            "session_id": session["id"],
            "request": {
                "layout": {
                    "outline": {"width_mm": 40.0, "height_mm": 30.0},
                    "placements": [
                        {"reference": "R1", "x_mm": 90.0, "y_mm": 90.0},
                        {"reference": "R2", "x_mm": 100.0, "y_mm": 90.0},
                    ],
                },
                "routing_batches": [{"nets": ["/Net-(R1-Pad2)"]}],
                "require_board_complete": False,
            },
        },
    )

    assert phase["status"] == "validated"

    _call("validate_pcb_acceptance", {"change_set_id": phase["id"]})
    applied = _call(
        "accept_pcb",
        {"change_set_id": phase["id"], "confirmed": True, "editor_closed": True},
    )

    assert applied["status"] == "applied"
```

The net name in `routing_batches` is a guess. Before asserting, run the test once and print `_call("get_pcb_summary", {"session_id": session["id"]})` to read the real name KiCad assigns, then substitute it. Do not leave the guessed literal in the committed test.

- [ ] **Step 2: Run the test**

Run: `./.venv/Scripts/python.exe -m pytest tests/integration/test_reachable_workflow.py -v -s`
Expected: PASS on a machine with KiCad 10 and its standard symbol/footprint libraries; SKIP elsewhere.

If it fails, the failure is the point — it is the remaining hole in the workflow. Fix it in the service layer, not by weakening the test.

- [ ] **Step 3: Full verification and commit**

```bash
./.venv/Scripts/python.exe -m pytest -q && ./.venv/Scripts/python.exe -m ruff check . && ./.venv/Scripts/python.exe -m mypy src
```

```bash
git add tests/integration/test_reachable_workflow.py
git commit -m "test: prove the documented gate sequence is reachable end to end"
```

---

## Coverage against the findings

| # | Finding | Task |
|---|---|---|
| 1 | Layout unreachable over MCP | 8, 9, 10 |
| 2 | 29 dead functions in `server.py` | 17 |
| 3 | `validate` never promotes to `VALIDATED` | 6 |
| 4 | `prepare_pcb_acceptance` not re-runnable | 7 |
| 5 | `routing_batches` `minItems: 1` | 7 |
| 6 | Hardcoded ground-net heuristic | 7 |
| 7 | Self-contradictory `ChangeOperation` schema | 5 |
| 8 | Schema/runtime divergence | 4 |
| 9 | Silent `connect`/`label` branches | 4 |
| 10 | Undocumented `target` | 5 |
| 11 | No operation index in errors | 3 |
| 12 | `Project session was not found` without hint | 1 |
| 13 | Wrong validation hint on every tool | 2 |
| 14 | `grounding` `$ref` without default | 7 |
| 15 | Single preview slot per phase | 2 (hint), otherwise by design |
| 16 | `schematic_files[0]` | 11 |
| 17 | `pcb_candidates[0]` | 11 |
| 18 | `editor_closed` inconsistency | 12 |
| 19 | Routing child state in the shared store | 15 |
| 20 | Workspace disk leak | 15 |
| 21 | `validate` omits `board_completion_required` | 6 |
| 22 | Routing backend frozen at import | 14 |
| 23 | Total serialization, cancellation ineffective | 16 (documented; execution model unchanged) |
| 24 | `detect_kicad()` uncached | 13 |
| 25 | Private FastMCP APIs | 18 |

Finding 15 is intentional behaviour — one live preview per phase is what makes `require_current_preview` meaningful. Task 2 improves the diagnostics around it; changing the slot model is out of scope. Finding 23 is documented rather than fixed: making handlers cancellable means moving KiCad subprocesses off `anyio.to_thread` onto `anyio.open_process` with explicit cancel scopes, which is a separate project.

## Suggested delivery cut

Phases 1–3 (Tasks 1–10) are the shippable core: they turn a workflow an agent cannot complete into one it can, and they are independently valuable. Phases 4–6 are correctness and hygiene and can follow in a second pass.
