"""The actual replay orchestrator: walks an artifact's steps with real
Playwright execution, no LLM, then classifies the result into exactly one
of success / known_outcome / hard_failure.
"""

import time
from collections.abc import Callable

from playwright.sync_api import Page

from src.config import rebase
from src.escalation.handoff import (
    InterventionContext,
    request_approval,
    request_intervention,
)
from src.observability.logger import EvidenceLogger
from src.page_utils import safe_text_snippet
from src.safety.config import SafetyConfig
from src.safety.enforcement import (
    ApprovalRequired,
    NavigationGuard,
    SafetyViolation,
    artifact_needs_approval,
    check_action_allowed,
    check_url_allowed,
    requires_human_confirmation,
)
from src.schema import Artifact, Locator, Step

from .checkpoint import evaluate_condition
from .extractors import extract_outputs
from .locators import LocatorResolutionError, resolve_locator, visible_matches
from .result import FailureDetail, Repair, ReplayResult
from .substitution import substitute

END_STATE_TIMEOUT_MS = 5000
POLL_INTERVAL_MS = 100
POLL_CONDITION_TIMEOUT_MS = 200

# Given the live page and a step whose element can't be found, proposes a
# new locator for it, or None. See src/repair/ for the Claude-backed one.
Repairer = Callable[[Page, Step], "Locator | None"]


def replay(
    page: Page,
    artifact: Artifact,
    params: dict,
    *,
    safety: SafetyConfig,
    evidence: EvidenceLogger,
    enable_escalation: bool = False,
    repairer: Repairer | None = None,
) -> ReplayResult:
    target_url = rebase(artifact.target.base_url)
    check_url_allowed(target_url, safety)
    # Register secret-looking param VALUES (by field name, e.g. "password")
    # so evidence scrubs them everywhere - deliberately not all params, so
    # legitimate business data (loan_amount, etc.) stays visible and useful
    # in evidence. ParamSpec has no per-field secret flag today (a
    # documented schema gap), so this infers from the name, as redact_dict does.
    for key, value in params.items():
        if safety.is_secret_name(key):
            evidence.add_secret(str(value))
    # Fail closed: with escalation off there is no one to ask, so a call that
    # needs approval is refused up front, before the browser is touched.
    if not enable_escalation and artifact_needs_approval(artifact, params, safety):
        evidence.log_event("approval_refused", capability_id=artifact.capability_id, params=params)
        raise ApprovalRequired(
            f"{artifact.capability_id} needs human approval for these parameters, "
            "and escalation is off, so there is no one to ask"
        )
    evidence.log_event("replay_start", capability_id=artifact.capability_id, params=params)
    # Every navigation, not just navigate steps, must stay on the allowlist:
    # a click on an off-site link is refused here too.
    with NavigationGuard(page, safety) as guard:
        return _run_steps(page, artifact, params, target_url, guard, safety=safety, evidence=evidence,
                          enable_escalation=enable_escalation, repairer=repairer)


def _run_steps(
    page: Page,
    artifact: Artifact,
    params: dict,
    target_url: str,
    guard: NavigationGuard,
    *,
    safety: SafetyConfig,
    evidence: EvidenceLogger,
    enable_escalation: bool,
    repairer: Repairer | None,
) -> ReplayResult:
    # Deterministic bootstrap, mirroring discovery: the artifact's steps
    # assume the page is already at the target - nothing else establishes
    # that, so replay must navigate there first, same as discovery does
    # before Claude's loop starts. Found missing via live testing.
    try:
        page.goto(target_url)
    except Exception as e:
        return _blocked_failure(page, guard, evidence, None) or _hard_failure(
            page, None, f"The target page to open: {type(e).__name__}"
        )

    # Gives a human exactly one chance to recover, from either trigger
    # point below (a failed step, or a failed checkpoint) - never both,
    # so a replay can't pause-and-wait forever.
    escalated = False
    # Approval is asked once, before the final click (the submit), so the
    # person sees the whole form filled in, on every page, before it is sent.
    clicks = [s.index for s in artifact.steps if s.action == "click"]
    approval_step = clicks[-1] if clicks and requires_human_confirmation("click", params, safety) else None
    # The steps as this run is actually doing them: a repaired step replaces
    # the saved one, so later checks (e.g. the approval re-check) use it too.
    steps = list(artifact.steps)
    repairs: list[Repair] = []

    for position, step in enumerate(steps):
        if enable_escalation and step.index == approval_step:
            if not _ask_approval(page, evidence, artifact.capability_id, step, params):
                return ReplayResult(status="approval_denied")
            if changed := _form_changes(page, steps, step, params):
                evidence.log_event("form_changed_during_approval", step_index=step.index, steps=changed)
                return _hard_failure(
                    page, step.index, f"The form to stay as approved, but steps {changed} changed during the pause"
                )
        try:
            try:
                _execute_step(page, step, params, safety)
            except LocatorResolutionError:
                # Never on the approved submit: the person approved a click on
                # the saved button, not on whatever a repair would find instead.
                allowed = None if step.index == approval_step else repairer
                if not (repair := _repair(page, step, steps, allowed, evidence)):
                    raise
                repaired = step.model_copy(update={"locator": repair.new})
                _execute_step(page, repaired, params, safety)
                # Kept only once the repaired step has actually worked
                step = steps[position] = repaired
                repairs.append(repair)
            if guard.blocked:
                raise SafetyViolation("navigation blocked")
        except Exception as exc:
            error: Exception = exc
            if guard.blocked:  # the action itself may also have raised on the aborted navigation
                evidence.log_event("navigation_blocked", step_index=step.index, url=guard.blocked[0])
                error = SafetyViolation(f"Navigation off the allowlist was blocked: {guard.blocked[0]!r}")
                guard.blocked.clear()
            evidence.log_event("step_failed", step_index=step.index, error=str(error))
            evidence.save_screenshot(page, f"hard_failure_step_{step.index}")
            if enable_escalation and not escalated:
                _escalate(
                    page,
                    evidence,
                    artifact.capability_id,
                    reason=f"Step {step.index} ({step.action}) failed: {error}",
                    step_index=step.index,
                )
                escalated = True
                break  # human may have completed the rest manually - skip
                # remaining automated steps, go straight to the final check
            return _hard_failure(page, step.index, f"{step.action} step: {step.description}")
        evidence.log_event("step_ok", step_index=step.index, action=step.action)

    if not escalated:
        _wait_for_end_state(page, artifact)
    if blocked := _blocked_failure(page, guard, evidence, None):
        return blocked  # e.g. the last click's result page redirected off-site

    # Known outcomes checked before the checkpoint - a loose checkpoint
    # match could otherwise coincidentally overlap with a known-outcome page.
    for rule in artifact.known_outcomes:
        if evaluate_condition(page, rule.when):
            evidence.log_event("known_outcome", outcome_id=rule.outcome_id)
            return ReplayResult(status="known_outcome", outcome_id=rule.outcome_id)

    checkpoint_ok = all(evaluate_condition(page, c) for c in artifact.checkpoint)
    if not checkpoint_ok:
        if enable_escalation and not escalated:
            _escalate(
                page,
                evidence,
                artifact.capability_id,
                reason="Checkpoint not satisfied after all steps completed",
                step_index=None,
            )
            escalated = True
            checkpoint_ok = all(evaluate_condition(page, c) for c in artifact.checkpoint)

        if not checkpoint_ok:
            evidence.log_event("checkpoint_failed", escalated=escalated)
            evidence.save_screenshot(page, "checkpoint_failed")
            return _hard_failure(page, None, "; ".join(c.description for c in artifact.checkpoint))

    try:
        outputs = extract_outputs(artifact.capability_id, page, artifact.outputs)
    except ValueError as e:
        evidence.log_event("output_extraction_failed", error=str(e))
        return _hard_failure(page, None, str(e))

    evidence.log_event("replay_success", outputs=outputs, escalated=escalated, repaired_steps=len(repairs))
    return ReplayResult(status="success", outputs=outputs, repairs=repairs, escalated=escalated)


def _repair(
    page: Page, step: Step, steps: list[Step], repairer: Repairer | None, evidence: EvidenceLogger
) -> Repair | None:
    """Ask the repairer for a new locator for a step whose element is gone,
    and keep it only if it points at exactly one visible element of the
    right kind that no other step uses. A guess that fails these checks is
    rejected and the step fails as it would have without repair."""
    if repairer is None or step.locator is None:
        return None
    try:
        proposed = repairer(page, step)
    except Exception as e:
        evidence.log_event("repair_failed", step_index=step.index, error=f"{type(e).__name__}: {e}")
        return None
    if proposed is None:
        evidence.log_event("repair_failed", step_index=step.index, error="no proposal")
        return None
    problem = _repair_problem(page, step, steps, proposed)
    if problem:
        evidence.log_event("repair_rejected", step_index=step.index, proposed=proposed.model_dump(), reason=problem)
        return None
    evidence.log_event("step_repaired", step_index=step.index, old=step.locator.model_dump(),
                       new=proposed.model_dump())
    return Repair(step_index=step.index, old=step.locator, new=proposed)


# What each action can act on: a field for fill, a dropdown for
# select_option, something pressable for click.
_FITS_ACTION = """([el, action]) => {
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || 'text').toLowerCase();
  const pressable = ['button', 'submit', 'reset', 'image'];
  if (action === 'fill') return tag === 'textarea' || (tag === 'input' && !pressable.includes(type)
    && !['checkbox', 'radio', 'file', 'hidden'].includes(type));
  if (action === 'select_option') return tag === 'select';
  return tag === 'button' || tag === 'a' || el.getAttribute('role') === 'button'
    || (tag === 'input' && pressable.includes(type));
}"""


def _repair_problem(page: Page, step: Step, steps: list[Step], proposed: Locator) -> str | None:
    try:
        matches = visible_matches(page, proposed)  # the same rule replay applies to saved locators
        found = matches.count()
        if found != 1:
            return f"matches {found} visible elements, not exactly one"
        element = matches.first.element_handle(timeout=1000)
        if not page.evaluate(_FITS_ACTION, [element, step.action]):
            return f"the element can't take a {step.action} action"
        for other in steps:
            if other.index == step.index or other.locator is None:
                continue
            theirs = visible_matches(page, other.locator)
            if theirs.count() and page.evaluate("([a, b]) => a === b", [element, theirs.first.element_handle(timeout=1000)]):
                return f"step {other.index} already uses that element"
    except Exception as e:
        return f"could not check it: {type(e).__name__}"
    return None


def _blocked_failure(
    page: Page, guard: NavigationGuard, evidence: EvidenceLogger, step_index: int | None
) -> ReplayResult | None:
    if not guard.blocked:
        return None
    url = guard.blocked[0]
    guard.blocked.clear()
    evidence.log_event("navigation_blocked", step_index=step_index, url=url)
    return _hard_failure(page, step_index, f"The page to stay on the allowed site, but it tried to open {url}")


def _hard_failure(page: Page, step_index: int | None, expected: str) -> ReplayResult:
    return ReplayResult(
        status="hard_failure",
        failure_detail=FailureDetail(
            step_index=step_index,
            expected=expected,
            observed_url=page.url,
            observed_text_snippet=safe_text_snippet(page, max_chars=300),
        ),
    )


def _ask_approval(page: Page, evidence: EvidenceLogger, capability_id: str, step: Step, params: dict) -> bool:
    context = InterventionContext(
        run_id=evidence.run_id,
        capability_id=capability_id,
        mode="replay",
        reason=f"Step {step.index} ({step.description}) needs approval for these values: {params}",
        step_index=step.index,
        current_url=page.url,
        text_snippet=safe_text_snippet(page, max_chars=300),
    )
    return request_approval(page, context, evidence)


def _form_changes(page: Page, steps: list[Step], before: Step, params: dict) -> list[int]:
    """Indices of the fill/select steps on the current page (after the last
    click or navigation before `before`) whose field no longer holds what
    replay put there. What was approved is what gets submitted. Fields on
    earlier pages are gone by now, which is not a change."""
    earlier = [s for s in steps if s.index < before.index]
    last_move = max((s.index for s in earlier if s.action in ("click", "navigate")), default=0)
    changed = []
    for step in earlier:
        if step.index <= last_move or step.action not in ("fill", "select_option") or step.locator is None:
            continue
        try:
            current = resolve_locator(page, step.locator).input_value(timeout=1000)
        except Exception:
            current = None
        if current != substitute(step.value, params):
            changed.append(step.index)
    return changed


def _escalate(
    page: Page, evidence: EvidenceLogger, capability_id: str, *, reason: str, step_index: int | None
) -> None:
    context = InterventionContext(
        run_id=evidence.run_id,
        capability_id=capability_id,
        mode="replay",
        reason=reason,
        step_index=step_index,
        current_url=page.url,
        text_snippet=safe_text_snippet(page, max_chars=300),
    )
    request_intervention(page, context, evidence)


class ChainError(Exception):
    """A call in run_chain raised; the original error is __cause__."""

    def __init__(self, capability_id: str):
        super().__init__(f"{capability_id} raised")
        self.capability_id = capability_id


def run_chain(
    page: Page,
    calls: list[tuple[Artifact, dict]],
    *,
    safety: SafetyConfig,
    evidence: EvidenceLogger,
    enable_escalation: bool = False,
    repairer: Repairer | None = None,
) -> list[ReplayResult]:
    """The composition mechanism for login -> request_loan: a loop over
    (artifact, params) pairs sharing one page, short-circuiting if any
    non-final call doesn't succeed. The last result belongs to
    calls[len(results) - 1]. If a call raises, ChainError names it."""
    results = []
    for artifact, params in calls:
        try:
            result = replay(page, artifact, params, safety=safety, evidence=evidence,
                            enable_escalation=enable_escalation, repairer=repairer)
        except Exception as e:
            raise ChainError(artifact.capability_id) from e
        results.append(result)
        if result.status != "success":
            break
    return results


def _execute_step(page: Page, step: Step, params: dict, safety: SafetyConfig) -> None:
    if step.action == "navigate":
        url = rebase(substitute(step.value, params))
        check_url_allowed(url, safety)
        page.goto(url)
        return

    if step.locator is None:
        raise ValueError(f"Step {step.index} ({step.action}) has no locator")
    pw_locator = resolve_locator(page, step.locator)

    if step.action == "click":
        check_action_allowed("click", safety)
        pw_locator.click(timeout=3000)
    elif step.action == "fill":
        check_action_allowed("fill", safety)
        pw_locator.fill(substitute(step.value, params), timeout=3000)
    elif step.action == "select_option":
        check_action_allowed("select_option", safety)
        pw_locator.select_option(substitute(step.value, params), timeout=3000)
    else:
        raise ValueError(f"Unknown step action: {step.action}")


def _wait_for_end_state(
    page: Page, artifact: Artifact, timeout_ms: int = END_STATE_TIMEOUT_MS
) -> bool:
    """Poll until the page shows something replay can classify: a known
    outcome, or every checkpoint condition. True if it got there in time.

    This replaces a fixed sleep. networkidle can return before an AJAX-driven
    update (e.g. ParaBank's "Apply Now") finishes rendering, and discovery
    never hit that because Claude's next API call added enough delay. Between
    steps no wait is needed: each step's locator waits for its own element.
    If the state never appears, the normal checks in replay() report the
    failure."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        outcome_seen = any(
            evaluate_condition(page, rule.when, timeout_ms=POLL_CONDITION_TIMEOUT_MS)
            for rule in artifact.known_outcomes
        )
        checkpoint_seen = all(
            evaluate_condition(page, c, timeout_ms=POLL_CONDITION_TIMEOUT_MS)
            for c in artifact.checkpoint
        )
        if outcome_seen or checkpoint_seen:
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(POLL_INTERVAL_MS)
