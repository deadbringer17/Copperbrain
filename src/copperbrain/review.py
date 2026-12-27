"""Offline KiCad 10 review. This module is also shipped verbatim in the skill."""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

Record = dict[str, Any]
LIMIT = 8 * 1024 * 1024
CHECKS = [
    "Confirm source revision, enabled checks, exclusions and population variant.",
    "Review electrical ratings, protection, isolation and component substitutions.",
    "Inspect placement, return paths, stackup, impedance, SI/PI, EMC and thermals.",
    "Confirm fabrication and assembly DFM, polarity, test access and compliance.",
]


def require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)


def unique(pairs: list[tuple[str, Any]]) -> Record:
    result: Record = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def field(row: Record, name: str) -> str:
    value = row.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid {name}")
    return value


def entries(row: Record, name: str) -> list[Record]:
    data = row.get(name)
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise ValueError(f"missing or invalid {name}")
    return data


def electrical(kind: str, raw: str, meta: Record, findings: list[Record]) -> None:
    doc = json.loads(raw, object_pairs_hook=unique)
    canonical(doc)
    json.dumps(doc, ensure_ascii=False).encode("utf-8")
    require(isinstance(doc, dict), "expected JSON object")
    require(doc.get("$schema") == f"https://schemas.kicad.org/{kind}.v1.json", "unsupported schema")
    require(re.fullmatch(r"10\.\d+\.\d+", field(doc, "kicad_version")), "unsupported KiCad version")
    source = field(doc, "source")
    require(source.endswith(".kicad_sch" if kind == "erc" else ".kicad_pcb"), "unexpected source")
    meta.update(
        project=Path(source.replace("\\", "/")).stem,
        version=doc["kicad_version"],
        date=field(doc, "date"),
        revision=field(doc, "revision") if "revision" in doc else None,
    )
    ignored = entries(doc, "ignored_checks")
    for item in ignored:
        field(item, "key")
    meta["ignored_checks"] = ignored
    included = doc.get("included_severities")
    require(
        isinstance(included, list) and all(isinstance(v, str) for v in included),
        "severity coverage",
    )
    meta["included_severities"] = included
    problems = []
    if not {"error", "warning", "exclusion"}.issubset(included):
        problems.append("filtered severity coverage")
    known = {
        "$schema",
        "source",
        "date",
        "revision",
        "ignored_checks",
        "included_severities",
        "coordinate_units",
        "kicad_version",
    }
    groups: list[tuple[str, str, str, list[Record]]] = []
    if kind == "erc":
        known.add("sheets")
        sheets = entries(doc, "sheets")
        require(sheets, "no sheets")
        for i, sheet in enumerate(sheets):
            if set(sheet) - {"path", "uuid_path", "violations"}:
                problems.append("unsupported sheet fields")
            groups.append(
                (
                    f"/sheets/{i}/violations",
                    field(sheet, "path"),
                    field(sheet, "uuid_path"),
                    entries(sheet, "violations"),
                )
            )
    else:
        for section in ("violations", "unconnected_items", "schematic_parity"):
            known.add(section)
            if section not in doc:
                problems.append(f"missing {section}")
                continue
            groups.append(("/" + section, "", "", entries(doc, section)))
    if extra := sorted(set(doc) - known):
        problems.append("unsupported sections " + ", ".join(extra))
    seen: dict[str, Record] = {}
    for pointer, sheet_path, uid, rows in groups:
        section = pointer.split("/")[-1]
        for index, row in enumerate(rows):
            severity = field(row, "severity")
            field(row, "description")
            field(row, "type")
            for item in entries(row, "items"):
                field(item, "description")
                if "uuid" in item:
                    field(item, "uuid")
            if severity not in {"error", "warning", "exclusion", "info"}:
                problems.append("unknown severity")
            location = f"{pointer}/{index}"
            require(len(findings) < 25000, "too many findings")
            key = canonical([uid, row])
            if key in seen:
                entry = seen[key]
                entry["locations"].append(location)
                if section == "unconnected_items":
                    entry["section"] = section
                continue
            entry = {
                "source": kind,
                "section": section,
                "sheet": sheet_path,
                "uuid_path": uid,
                "locations": [location],
                "evidence": row,
                "severity": severity,
                "description": row["description"],
                "type": row["type"],
            }
            seen[key] = entry
            findings.append(entry)
    if problems:
        raise ValueError(", ".join(sorted(set(problems))))


def bom(raw: str, meta: Record, findings: list[Record]) -> None:
    reader = csv.reader(io.StringIO(raw, newline=""), strict=True)
    names = next(reader, [])
    required = {"Refs", "Value", "Footprint", "Qty", "DNP"}
    optional = {"MPN", "LCSC", "Excluded", "Nonphysical", "Project", "Revision", "Variant"}
    require(
        required <= set(names) <= required | optional and len(names) == len(set(names)),
        "unsupported BOM columns",
    )
    seen: dict[str, Record] = {}
    parts: list[Record] = []
    meta["parts"] = parts
    meta["excluded"] = []
    invalid = False
    expanded = 0
    for i, values in enumerate(reader, 2):
        require(len(values) == len(names), "wrong column count")
        row = dict(zip(names, (v.strip() for v in values), strict=True))
        for key in ("Project", "Revision", "Variant"):
            if key in row:
                require(
                    row[key] and meta.setdefault(key.lower(), row[key]) == row[key],
                    f"inconsistent {key}",
                )
        refs = [r.strip() for r in row["Refs"].split(",")]
        expanded += sum(map(len, values)) * len(refs)
        require(expanded <= LIMIT and len(seen) + len(refs) <= 25000, "expanded BOM too large")
        require(
            all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]*\d", r) for r in refs),
            "expected expanded references",
        )
        require(
            re.fullmatch("[1-9][0-9]{0,6}", row["Qty"]) and int(row["Qty"]) == len(refs),
            f"quantity mismatch at record {i}",
        )
        flags = {row.get(k, "").lower() for k in ("DNP", "Excluded", "Nonphysical")}
        require(flags <= {"", "0", "1", "yes", "no", "true", "false", "dnp", "x"}, "unknown flag")
        excluded = bool(flags & {"1", "yes", "true", "dnp", "x"})
        for ref in refs:
            part = {
                "ref": ref,
                **{k: row.get(k, "") for k in ("Value", "Footprint", "MPN", "LCSC")},
                "excluded": excluded,
            }
            problems = []
            if ref in seen:
                problems.append("duplicate" if seen[ref] == part else "conflict")
                invalid = True
            else:
                seen[ref] = part
                if excluded:
                    meta["excluded"].append(ref)
                else:
                    parts.append(part)
            if not excluded:
                problems.extend(k for k in ("Value", "Footprint") if not part[k])
                if not part["MPN"] and not part["LCSC"]:
                    problems.append("identifier")
            for problem in problems:
                findings.append(
                    dict(
                        source="bom",
                        section="components",
                        locations=[f"record {i}"],
                        evidence=part,
                        type=problem,
                        severity="error" if problem == "conflict" else "warning",
                        description=f"{ref} {problem}"
                        if problem in ("duplicate", "conflict")
                        else f"{ref} missing {problem}",
                    )
                )
    require(seen, "empty BOM")
    require(not invalid, "repeated references")
    meta["quantity"] = len(parts)


def bind_exports(coverage: Record, project: str, revision: str) -> Record:
    """Bind the exact reviewed bytes to an explicit, unsigned declaration."""
    for key, value in (("project", project), ("revision", revision)):
        require(
            0 < len(value) <= 128 and value.strip() == value and value.isprintable(),
            f"invalid {key}",
        )
        for kind, meta in coverage.items():
            require(meta["complete"], f"incomplete {kind}")
            require(not meta.get(key) or meta[key] == value, f"{kind} {key} mismatch")
    return {
        "schema": "copperbrain.exports.v1",
        "project": project,
        "revision": revision,
        "files": {
            kind: {"file": meta["file"], "sha256": meta["sha256"]}
            for kind, meta in coverage.items()
        },
    }


def verify_manifest(path: Path, coverage: Record) -> Record:
    require(path.is_file() and not path.is_symlink(), "expected regular manifest")
    with path.open("rb") as stream:
        raw = stream.read(16385)
    require(len(raw) <= 16384, "manifest exceeds 16 KiB")
    obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    require(isinstance(obj, dict), "expected manifest object")
    expected = bind_exports(coverage, field(obj, "project"), field(obj, "revision"))
    require(obj == expected, "schema, filenames or SHA-256 mismatch")
    return expected


def review(
    erc: Path,
    drc: Path,
    bom_file: Path,
    *,
    manifest: Path | None = None,
    declaration: tuple[str, str] | None = None,
) -> Record:
    coverage: Record = {}
    findings: list[Record] = []
    gaps = []
    for kind, path in (("erc", erc), ("drc", drc), ("bom", bom_file)):
        meta: Record = {"file": path.name, "complete": False}
        coverage[kind] = meta
        try:
            require(path.is_file() and not path.is_symlink(), "expected regular input file")
            with path.open("rb") as stream:
                data = stream.read(LIMIT + 1)
            require(len(data) <= LIMIT, "input exceeds 8 MiB")
            meta["sha256"] = hashlib.sha256(data).hexdigest()
            raw = data.decode("utf-8-sig")
            require("\x00" not in raw, "NUL in input")
            if kind == "bom":
                bom(raw, meta, findings)
            else:
                electrical(kind, raw, meta, findings)
            meta["complete"] = True
        except (ValueError, OSError, RecursionError, csv.Error) as exc:
            gaps.append(
                f"{kind} - {type(exc).__name__ if isinstance(exc, OSError) else str(exc)[:240]}"
            )
    binding = None
    if manifest is not None:
        require(declaration is None, "choose manifest or declaration")
        try:
            binding = verify_manifest(manifest, coverage)
        except (ValueError, OSError, RecursionError) as exc:
            reason = type(exc).__name__ if isinstance(exc, OSError) else str(exc)[:240]
            gaps.append("manifest - " + reason)
    elif declaration is not None:
        binding = bind_exports(coverage, *declaration)
    for key in ("project", "revision"):
        values = {v[key] for v in coverage.values() if v.get(key)}
        if len(values) > 1:
            gaps.append(f"{key} mismatch")
        if binding is None and not all(v.get(key) for v in coverage.values()):
            gaps.append(f"{key} unverifiable across all inputs")
    for f in findings:
        identity = {k: v for k, v in f.items() if k != "locations"}
        f["id"] = (
            f["source"].upper()
            + "-"
            + hashlib.sha256(canonical(identity).encode()).hexdigest()[:16]
        )
        f["blocking"] = f["severity"] == "error" or (
            f["section"] == "unconnected_items" and f["severity"] != "exclusion"
        )
    findings.sort(
        key=lambda f: (not f["blocking"], f["severity"] != "warning", f["id"], f["locations"])
    )
    blockers = sorted({f["id"] for f in findings if f["blocking"]})
    return dict(
        schema_version=1,
        **({"declared_provenance": binding} if binding else {}),
        coverage=coverage,
        findings=findings,
        missing_evidence=gaps,
        blocking=blockers,
        severity_counts=dict(Counter(f["severity"] for f in findings)),
        manual_checks=CHECKS,
        status="blocked" if blockers else "incomplete" if gaps else "review_required",
    )


def safe(value: object) -> str:
    return re.sub(r"([^\w ,./:-])", r"\\\1", html.escape(" ".join(str(value).split()), quote=False))


def markdown(report: Record) -> str:
    lines = [
        "# PCB review",
        "",
        f"**{report['status']}** · {len(report['blocking'])} blocking",
        "",
        " · ".join(f"{safe(k)} {v}" for k, v in sorted(report["severity_counts"].items())),
        "",
        "## Coverage",
    ]
    for name, m in report["coverage"].items():
        ignored = ", ".join(i["key"] for i in m.get("ignored_checks", []))
        lines.append(
            f"- {name.upper()} {safe(m['file'])} · "
            f"{'parsed' if m['complete'] else 'incomplete'} · "
            f"{safe(m.get('project', '?'))} rev {safe(m.get('revision') or '?')}"
            + (f" · ignored checks {safe(ignored)}" if ignored else "")
        )
    if binding := report.get("declared_provenance"):
        lines.append(
            f"- Declared project {safe(binding['project'])} · "
            f"revision {safe(binding['revision'])}. SHA-256 binds the files. "
            "Revision and authorship are self-declared."
        )
    if "staged_source_digest" in report:
        lines.append("- Staged source SHA-256 " + report["staged_source_digest"])
        lines.append("- Assembly variant " + safe(report["population_variant"]))
    parts = report["coverage"]["bom"]
    lines.extend(
        [
            "",
            f"Populated quantity {parts.get('quantity', 'unknown')}. "
            f"Excluded references {len(parts.get('excluded', []))}. Costs unassessed.",
            "",
            "## Missing evidence",
        ]
    )
    lines.extend("- " + safe(g) for g in report["missing_evidence"])
    if not report["missing_evidence"]:
        lines.append("No input gaps detected. Confirm engineering assumptions separately.")
    lines.extend(["", "## Observations"])
    for f in report["findings"]:
        lines.append(
            f"- {f['id']} · {safe(f['severity'])} · {safe(f['section'])} "
            f"{safe(f.get('sheet', ''))} · {safe(f['description'])} "
            f"({safe(', '.join(f['locations']))})"
        )
        for item in f["evidence"].get("items", []):
            lines.append(f"  - {safe(item['description'])} {safe(item.get('uuid', ''))}")
    if not report["findings"]:
        lines.append("No observations in parsed entries. Check coverage above.")
    if process := report.get("fabrication"):
        lines.extend(["", "## FABRICATION · " + safe(process["profile"]["manufacturer"])])
        for item in process["measurements"]:
            lines.append(
                f"- {item['check']} · {item['observed_mm']} mm · "
                f"limit {item['limit_mm']} mm · {safe(item['status'])}"
            )
        lines.append(
            "- Layer count "
            + str(process["layer_count"])
            + " · allowed "
            + str(process["profile"]["max_layers"])
        )
        for ref, margin in process["inspect_edge_boxes"].items():
            lines.append(f"- Inspect {safe(ref)} · box margin {margin} mm")
    if design := report.get("design_review"):
        lines.extend(["", "## DESIGN-SPEC · " + safe(design["revision"])])
        for r in design["requirements"]:
            lines.append(
                f"- {safe(r['id'])} · {safe(r['status'])} "
                + safe(", ".join(r["failed"] + r["unassessed"]))
            )
        for m in design["measurements"]:
            lines.append(
                f"- {safe(m['domain'])} · {safe(m['quantity'])} · "
                f"{m['observed']} {safe(m['unit'])} · {safe(m['status'])}"
            )
        lines.extend("- " + safe(s) for s in design["errors"])
    lines.extend(["", "## Manual checks before ordering", ""])
    lines.extend("- [ ] " + item for item in report["manual_checks"])
    return "\n".join(lines) + "\n"


def publish(report: Record, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    for name, body in (
        ("review.json", json.dumps(report, indent=2, sort_keys=True) + "\n"),
        ("review.md", markdown(report)),
    ):
        with (output / name).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("erc", "drc", "bom", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--manifest", type=Path, help="Verify a previously declared export set")
    group.add_argument(
        "--declare",
        nargs=2,
        metavar=("PROJECT", "REVISION"),
        help="Record a known common revision in exports.manifest.json",
    )
    args = parser.parse_args()
    try:
        declaration = (args.declare[0], args.declare[1]) if args.declare else None
        report = review(
            args.erc, args.drc, args.bom, manifest=args.manifest, declaration=declaration
        )
        publish(report, args.output)
        if declaration:
            with (args.output / "exports.manifest.json").open(
                "x", encoding="utf-8", newline="\n"
            ) as out:
                out.write(
                    json.dumps(report["declared_provenance"], sort_keys=True, indent=2) + "\n"
                )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(report["status"])


if __name__ == "__main__":
    main()
