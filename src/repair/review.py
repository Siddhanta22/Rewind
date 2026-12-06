"""Review a repaired version of an artifact and approve or reject it.

    python -m src.repair.review --capability request_loan

Shows each step whose locator changed (old, new, and Claude's reasoning),
then asks. Typing 'approve' replaces artifacts/<capability>.json, which
replay and the MCP server use from then on; anything else leaves both files
as they are.
"""

import argparse
import sys

from src.artifacts import ARTIFACTS_DIR
from src.schema import Artifact, Locator

from .versioning import candidate_path

ARTIFACTS = ARTIFACTS_DIR  # a module name, so tests can point review at a scratch folder


def _show(loc: Locator | None) -> str:
    return f"{loc.strategy}: {loc.value}" if loc else "none"


def _built_from(candidate: Artifact, live: Artifact) -> bool:
    """Whether `candidate` is `live` plus repairs, as apply_repairs makes it:
    the next version number, nothing changed but locators, and every
    changed locator keeping the live one as its fallback. The version alone
    isn't enough, because discovery writes version 1 every time."""
    fixed = {"version", "steps", "created_from_run"}
    if candidate.version != live.version + 1 or candidate.model_dump(exclude=fixed) != live.model_dump(exclude=fixed):
        return False
    if len(candidate.steps) != len(live.steps):
        return False
    for old, new in zip(live.steps, candidate.steps):
        if old.model_dump(exclude={"locator"}) != new.model_dump(exclude={"locator"}):
            return False
        if old.locator != new.locator:
            if old.locator is None or new.locator is None or new.locator.fallback is None:
                return False
            if new.locator.fallback != old.locator.model_copy(update={"fallback": None}):
                return False
    return True


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Approve or reject a repaired artifact version")
    parser.add_argument("--capability", required=True)
    args = parser.parse_args(argv)

    live_path = ARTIFACTS / f"{args.capability}.json"
    pending = candidate_path(args.capability, ARTIFACTS)
    if not pending.exists():
        parser.exit(1, f"No repaired version of {args.capability} is waiting for review.\n")
    if not live_path.exists():
        parser.exit(1, f"{live_path} no longer exists, so there is nothing to apply {pending.name} to.\n")
    live = Artifact.model_validate_json(live_path.read_text())
    candidate = Artifact.model_validate_json(pending.read_text())
    if not _built_from(candidate, live):
        parser.exit(1, f"{live_path.name} has changed since this repair was proposed (it was re-recorded or "
                       "edited), so the candidate no longer applies. Re-run with --repair if it still breaks.\n")

    print(f"{args.capability}: version {live.version} -> {candidate.version} (from run {candidate.created_from_run})")
    for old, new in zip(live.steps, candidate.steps):
        if old.locator != new.locator:
            print(f"\n  step {new.index} ({new.action}): {new.description}")
            print(f"    was:  {_show(old.locator)}")
            print(f"    now:  {_show(new.locator)}")
            print(f"    why:  {new.locator.reasoning if new.locator else '-'}")
    print()
    if input("Type 'approve' to use the new version, or anything else to keep the current one: ").strip() != "approve":
        print(f"Kept version {live.version}. The candidate stays at {pending} for later.")
        return
    live_path.write_text(candidate.model_dump_json(indent=2) + "\n")
    pending.unlink()
    print(f"Approved: {live_path.name} is now version {candidate.version}.")


if __name__ == "__main__":
    main(sys.argv[1:])
