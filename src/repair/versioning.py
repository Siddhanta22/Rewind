"""Turning a run's repairs into the next version of an artifact.

The candidate is only ever a proposal: src/repair/review.py shows it to a
person, and only their approval replaces the artifact replay uses.
"""

from pathlib import Path

from src.replay.result import Repair
from src.schema import Artifact


def apply_repairs(artifact: Artifact, repairs: list[Repair], *, run_id: str) -> Artifact:
    """The next version of `artifact` with each repaired step's locator
    replaced. The old locator is kept as the new one's fallback, one level
    deep: if the page ever changes back it still works, and repeated repairs
    don't build an ever longer chain of dead locators to wait on."""
    by_step = {r.step_index: r for r in repairs}
    steps = []
    for step in artifact.steps:
        repair = by_step.get(step.index)
        if repair is not None:
            new = repair.new.model_copy(update={"fallback": repair.old.model_copy(update={"fallback": None})})
            step = step.model_copy(update={"locator": new})
        steps.append(step)
    return artifact.model_copy(
        update={"version": artifact.version + 1, "steps": steps, "created_from_run": run_id}, deep=True
    )


def candidate_path(capability_id: str, artifacts_dir: Path) -> Path:
    """Where a proposed version waits for review. A subfolder, because the
    MCP server serves every artifacts/*.json (not recursive) as a tool."""
    return artifacts_dir / "candidates" / f"{capability_id}.json"


def save_candidate(candidate: Artifact, artifacts_dir: Path) -> Path:
    """Write the proposal for review. One pending candidate per capability:
    a newer run's repairs replace an older proposal."""
    path = candidate_path(candidate.capability_id, artifacts_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(candidate.model_dump_json(indent=2) + "\n")
    return path
