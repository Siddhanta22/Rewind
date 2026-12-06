"""Distills a successful discovery run's raw action log into the clean,
typed, reusable Artifact that replay will execute forever after. Read the
raw log exactly once, here, and never touches it again. Filtering is
based on ok=True + dropping corrected typing rather than Claude's
self-reported step indices, which were found ambiguous on a real run.
"""

import re

from src.config import canonicalize
from src.schema import (
    Artifact,
    Condition,
    Locator,
    OutcomeRule,
    ParamSpec,
    Step,
    TargetInfo,
)

from .raw_log import RawActionLog, RawLogEntry
from .task import DiscoveryTask


def compile_artifact(
    raw_log: RawActionLog, task: DiscoveryTask, finish_payload: dict, run_id: str
) -> Artifact:
    entries = _successful_entries(raw_log)
    steps = [_build_step(i + 1, e, task) for i, e in enumerate(entries)]

    checkpoint = [Condition(**c) for c in finish_payload.get("checkpoint_conditions", [])]
    if not checkpoint:
        checkpoint = [
            Condition(
                kind="text_present",
                text=task.capability_id,
                description="Fallback checkpoint - discovery did not report one",
            )
        ]

    known_outcomes = [
        OutcomeRule(
            outcome_id=r["outcome_id"],
            when=Condition(**r["when"]),
            description=r.get("description", ""),
        )
        for r in finish_payload.get("known_outcome_rules", [])
    ]

    inputs = [
        ParamSpec(name=i.name, type=i.param_type, description=i.description, minimum=i.minimum)
        for i in task.inputs
    ]

    return Artifact(
        capability_id=task.capability_id,
        version=1,
        description=task.description,
        target=TargetInfo(base_url=canonicalize(task.target_url), description=task.description),
        inputs=inputs,
        outputs=task.outputs,
        steps=steps,
        checkpoint=checkpoint,
        known_outcomes=known_outcomes,
        created_from_run=run_id,
    )


INPUT_TOOLS = ("fill", "select_option")
MIN_SCRUB_LENGTH = 3


def _successful_entries(raw_log: RawActionLog) -> list[RawLogEntry]:
    """Only entries that actually succeeded, in order. Typing into the same
    field again before the next click or navigation is a correction ("typed
    it wrong, fixed it"), so only the last of those is kept. Clicks and
    navigations are kept: pressing the same "Next" button on two pages, or
    visiting two pages, are two real steps. Only a click repeated straight
    away on the same element is dropped as a retry. Deliberately does not
    use Claude's self-reported successful_step_indices."""
    ok_entries = [e for e in raw_log.entries if e.ok and e.tool != "read_state"]

    def identity(e: RawLogEntry) -> tuple:
        if e.resolved_element_meta:
            meta = e.resolved_element_meta
            return (meta.get("tag"), meta.get("id"), meta.get("name"))
        return (e.args.get("strategy"), e.args.get("value"))

    kept: list[RawLogEntry] = []
    filled_later: set[tuple] = set()  # fields typed into again before the next click/navigate
    for e in reversed(ok_entries):
        if e.tool == "click" and kept and kept[-1].tool == "click" and identity(kept[-1]) == identity(e):
            continue  # the same button pressed again straight away is a retry, not a second step
        if e.tool not in INPUT_TOOLS:
            filled_later.clear()
        elif identity(e) in filled_later:
            continue  # superseded by a later correction on the same field
        else:
            filled_later.add(identity(e))
        kept.append(e)
    return kept[::-1]


def _build_step(index: int, entry: RawLogEntry, task: DiscoveryTask) -> Step:
    locator = None
    value = None

    reasoning = _scrub_examples(entry.reasoning, task)
    if entry.tool in ("click", "fill", "select_option"):
        primary = Locator(
            strategy=entry.args["strategy"],
            value=entry.args["value"],
            reasoning=reasoning or "(no reasoning captured)",
        )
        fallback = _synthesize_fallback(entry, primary)
        if fallback:
            primary.fallback = fallback
        locator = primary

    if entry.tool == "fill":
        value = _parameterize_value(entry.args["text"], task)
    elif entry.tool == "select_option":
        value = _parameterize_value(entry.args["option"], task)
    elif entry.tool == "navigate":
        url = entry.args.get("url")
        value = canonicalize(url) if url else url

    return Step(
        index=index,
        action=entry.tool,
        locator=locator,
        value=value,
        description=reasoning or f"{entry.tool} action",
    )


def _synthesize_fallback(entry: RawLogEntry, primary: Locator) -> Locator | None:
    """Built deterministically from live DOM metadata captured at
    execution time (BrowserTools._resolved_element_meta) - not guessed
    after the fact."""
    meta = entry.resolved_element_meta
    if not meta:
        return None
    # A fallback has to match one element as well (replay refuses one that
    # matches several), so only an id or name unique on the page is used.
    # Logs from before these flags existed count as unique, as they used to.
    if meta.get("id") and meta.get("unique_id", True) and primary.strategy != "id_attribute":
        return Locator(
            strategy="id_attribute",
            value=meta["id"],
            reasoning="Synthesized from the live DOM id attribute captured at discovery time",
        )
    if meta.get("name") and meta.get("unique_name", True):
        css_value = f'{(meta.get("tag") or "*").lower()}[name="{meta["name"]}"]'
        if css_value != primary.value:
            return Locator(
                strategy="css",
                value=css_value,
                reasoning="Synthesized from the live DOM name attribute captured at discovery time",
            )
    return None


def _scrub_examples(text: str, task: DiscoveryTask) -> str:
    """Claude's reasoning mentions the example values it was given ("select
    account 12345"). That text becomes the step's description, which replay
    reports on failure, so a call for another account would be told it
    expected 12345. Swap each example value for its placeholder."""
    for inp in task.inputs:
        # Very short values ("1") also appear in unrelated text ("step 1")
        if len(inp.value) >= MIN_SCRUB_LENGTH and not inp.secret:
            text = re.sub(rf"(?<!\w){re.escape(inp.value)}(?!\w)", f"{{{inp.name}}}", text)
    return text


def _parameterize_value(value: str, task: DiscoveryTask) -> str:
    for inp in task.inputs:
        if inp.secret:
            continue  # secret inputs already arrive as "{name}" tokens
        if value == inp.value:
            return f"{{{inp.name}}}"
    return value
