"""apply_repairs turns the repairs from one run into the next version of an
artifact, for a person to review. The original stays reachable as a
fallback, so approving a bad repair can't make things worse than before."""

from src.repair.versioning import apply_repairs
from src.replay.result import Repair
from src.schema import Locator

from .test_safety_gate import LOAN

NEW = Locator(strategy="id_attribute", value="loanAmount", reasoning="renamed")


def test_a_repair_makes_the_next_version_with_the_old_locator_as_fallback():
    old = LOAN.steps[0].locator
    candidate = apply_repairs(LOAN, [Repair(step_index=1, old=old, new=NEW)], run_id="replay_x")

    assert candidate.version == LOAN.version + 1
    step = candidate.steps[0]
    assert (step.locator.strategy, step.locator.value) == ("id_attribute", "loanAmount")
    assert step.locator.fallback == old
    assert candidate.steps[1:] == LOAN.steps[1:]
    assert candidate.created_from_run == "replay_x"
    assert LOAN.steps[0].locator == old  # the loaded artifact itself is untouched
