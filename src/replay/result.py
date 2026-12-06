"""The shape of what replay hands back to the calling agent - the concrete
three-way split (success / known_outcome / hard_failure) we designed
early on, made real. No logic here - engine.py fills these in.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field

from src.schema import Locator


class FailureDetail(BaseModel):
    step_index: int | None = None
    expected: str
    observed_url: str
    observed_text_snippet: str


# approval_denied: a person at the terminal declined a step that needed
# their approval. Nothing broke; the run stopped before that step.
ReplayStatus = Literal["success", "known_outcome", "hard_failure", "approval_denied"]


class Repair(BaseModel):
    """One step whose saved locator no longer matched, and the locator a
    repairer proposed instead. The run used `new`; the artifact on disk
    still has `old` until a person approves the change."""

    step_index: int
    old: Locator
    new: Locator


class ReplayResult(BaseModel):
    status: ReplayStatus
    outputs: dict[str, Any] = Field(default_factory=dict)
    outcome_id: str | None = None
    failure_detail: FailureDetail | None = None
    # Steps fixed during this run. Non-empty means it succeeded on a locator
    # nobody has reviewed yet, so the caller should offer the new version.
    repairs: list[Repair] = Field(default_factory=list)
    # A person took over partway (terminal only). The end state was checked,
    # but the steps after the takeover weren't done by replay.
    escalated: bool = False
