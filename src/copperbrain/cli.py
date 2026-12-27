"""Command-line entry point for Copperbrain server and maintenance commands."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from copperbrain.adapters.repository_updates import (
    GitRepositoryUpdateAdapter,
    RepositoryUpdateAdapterError,
)
from copperbrain.errors import CopperbrainError
from copperbrain.services.updates import RepositoryUpdateService, UpdateRefusal


def _source_checkout_root() -> Path:
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").is_dir() or not (root / "pyproject.toml").is_file():
        raise RepositoryUpdateAdapterError(
            "Copperbrain is not running from a Git source checkout, so it cannot self-update."
        )
    return root


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="copperbrain")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser(
        "update",
        help="Safely fast-forward a clean source checkout from official origin/main.",
    )
    from copperbrain.services.engineering import TASKS

    suite = subparsers.add_parser(
        "engineering", help="Run staged KiCad exports or verify a package."
    )
    suite.add_argument("task", choices=[*TASKS, "compare", "verify"])
    suite.add_argument("project", type=Path)
    suite.add_argument("--other", type=Path)
    suite.add_argument("--profile", type=Path, help="Reviewer-supplied fabrication limits JSON")
    suite.add_argument("--pricing", type=Path, help="Timestamped component quotes JSON")
    design = subparsers.add_parser(
        "plan", help="Validate and plan a design from a JSON specification"
    )
    design.add_argument("spec", type=Path)
    suite.add_argument("--run-id", default="")
    suite.add_argument("--variant", default="")
    suite.add_argument("--spec", type=Path)
    suite.add_argument("--confirm-digest", default="")
    return parser


def _run_update() -> int:
    try:
        backend = GitRepositoryUpdateAdapter(_source_checkout_root())
        result = RepositoryUpdateService(backend).update()
    except UpdateRefusal as exc:
        print(f"Copperbrain update refused [{exc.reason}]: {exc}", file=sys.stderr)
        print(f"Next step: {exc.hint}", file=sys.stderr)
        return 2
    except RepositoryUpdateAdapterError as exc:
        print(f"Copperbrain update failed: {exc}", file=sys.stderr)
        return 1

    previous = result.previous_revision[:12]
    current = result.current_revision[:12]
    if result.outcome == "updated":
        print(f"Copperbrain updated {previous} -> {current}.")
        print("Restart Codex or open a new task to load the updated MCP server.")
    elif result.outcome == "local_ahead":
        print(f"Local main is ahead of origin/main at {current}; no update was applied.")
    else:
        print(f"Copperbrain is already up to date at {current}.")
    return 0


def _load_server() -> Callable[[], None]:
    from copperbrain.server import main as run_server

    return run_server


def _run_server(load: Callable[[], Callable[[], None]] = _load_server) -> int:
    """Report a refused startup as one actionable line instead of an MCP handshake timeout.

    Diagnostics go to stderr only; stdout carries the JSON-RPC stream.
    """
    try:
        run_server = load()
    except CopperbrainError as exc:
        print(
            f"Copperbrain cannot start [{exc.error.code.value}]: {exc.error.message}",
            file=sys.stderr,
        )
        if exc.error.actionable_hint:
            print(f"Next step: {exc.error.actionable_hint}", file=sys.stderr)
        return 1
    run_server()
    return 0


def main() -> None:
    """Run the MCP server by default or an explicit maintenance command."""
    parser = _build_parser()
    args = parser.parse_args()
    if args.command == "plan":
        import json

        from copperbrain.services.intent import Spec, plan

        try:
            design_plan = plan(Spec.model_validate_json(args.spec.read_bytes()))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(design_plan, indent=2))
        raise SystemExit(3 if design_plan["errors"] else 0)
    if args.command == "engineering":
        import json

        from copperbrain.config import Settings
        from copperbrain.services import engineering, evidence, intent
        from copperbrain.services.projects import ProjectService

        projects = ProjectService()
        data = Settings.from_environment().data_dir
        try:
            spec = intent.Spec.model_validate_json(args.spec.read_bytes()) if args.spec else None
            if spec and args.task in ("compare", "verify"):
                parser.error("--spec requires a review or export task")
            profile = (
                evidence.Profile.model_validate_json(args.profile.read_bytes())
                if args.profile
                else None
            )
            pricing = (
                evidence.Pricing.model_validate_json(args.pricing.read_bytes())
                if args.pricing
                else None
            )
            if profile and args.task not in (
                "review",
                "production",
                "documentation",
                "stats",
                "exchange",
            ):
                parser.error("This task cannot evaluate a profile")
            if pricing and args.task not in ("review", "compare"):
                parser.error("Use --pricing with review or compare")
            session = projects.open_project(args.project)
            if args.task == "verify":
                result = engineering.validate_package(session, args.run_id)
            elif args.task == "compare":
                if not args.other:
                    parser.error("compare requires --other")
                result = engineering.compare(
                    session, projects.open_project(args.other), data, pricing=pricing
                )
            else:
                result = engineering.run(
                    session,
                    data,
                    args.task,
                    confirmed=bool(args.confirm_digest),
                    approval=args.confirm_digest,
                    variant=args.variant,
                    profile=profile,
                    spec=spec,
                )
                if pricing and result["bom"]["complete"]:
                    result["component_cost"] = evidence.estimate(result["bom"]["parts"], pricing)
        except (CopperbrainError, OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, indent=2, sort_keys=True))
        raise SystemExit({"blocked": 3, "incomplete": 4}.get(result.get("status", ""), 0))
    if args.command == "update":
        raise SystemExit(_run_update())
    raise SystemExit(_run_server())


if __name__ == "__main__":
    main()
