"""The Claude-backed repairer: one API call per broken step, never a fresh
exploration of the whole workflow.

Claude sees what the step was for, the locator that stopped working and the
page as it is now, and either proposes one new locator or declines. The
replay engine then checks the proposal points at exactly one visible element
before using it (see _repair in src/replay/engine.py), so a wrong guess
fails the run instead of clicking something else.
"""

from typing import Any

from playwright.sync_api import Page
from pydantic import ValidationError

from src.discovery.accessibility import snapshot_text
from src.discovery.claude_loop import MODEL, Usage
from src.discovery.tool_schema import LOCATOR_STRATEGY
from src.replay.locators import visible_matches
from src.schema import Locator, Step

SYSTEM = (
    "You repair one step of a recorded browser workflow. The page has changed since the "
    "recording, and the step's saved locator no longer points at exactly one element: it either "
    "matches nothing, or now matches several (e.g. a new button with the same label). Find the "
    "one element on the current page that does the step's job and call propose_locator with a "
    "locator that matches it and nothing else, for example scoped to its form. "
    "Prefer an id, then a name attribute or accessible name; avoid positions that shift when "
    "the layout changes. If no element on the page does that job, say so in text and do not "
    "call the tool: a wrong element is worse than no repair."
)

PROPOSE_TOOL: dict[str, Any] = {
    "name": "propose_locator",
    "description": "Propose the locator that finds this step's element on the current page.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "strategy": LOCATOR_STRATEGY,
            "value": {"type": "string", "description": "The locator value, in the strategy's format."},
            "reasoning": {"type": "string", "description": "Why this is the same element as before."},
        },
        "required": ["strategy", "value", "reasoning"],
        "additionalProperties": False,
    },
}


class ClaudeRepairer:
    """Callable as a replay Repairer: (page, step) -> Locator | None."""

    def __init__(self, client: Any, model: str = MODEL):
        self.client = client
        self.model = model
        self.usage = Usage()

    def __call__(self, page: Page, step: Step) -> Locator | None:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=16000,
            system=SYSTEM,
            tools=[PROPOSE_TOOL],
            # auto, not a forced tool: newer models reject forcing, and
            # declining in text is a valid answer here
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            messages=[{"role": "user", "content": _prompt(page, step)}],
        )
        self.usage.api_calls += 1
        self.usage.input_tokens += response.usage.input_tokens
        self.usage.output_tokens += response.usage.output_tokens

        calls = [b for b in response.content if b.type == "tool_use" and b.name == "propose_locator"]
        if not calls:
            return None
        try:
            return Locator.model_validate({**calls[0].input, "fallback": None})
        except ValidationError:
            return None


def _what_it_matches(page: Page, locator: Locator | None) -> str:
    """What each locator in the chain (the saved one, then its fallback)
    matches now, so Claude knows whether the element went missing or got a
    look-alike."""
    parts = []
    while locator is not None:
        try:
            count = visible_matches(page, locator).count()
        except Exception:
            count = 0
        what = "matches nothing" if count == 0 else (
            f"matches {count} visible elements, so it is no longer clear which one the step means")
        parts.append(what if not parts else f"its fallback {locator.strategy}: {locator.value} {what}")
        locator = locator.fallback
    return "; ".join(parts) or "matches nothing"


def _prompt(page: Page, step: Step) -> str:
    old = step.locator
    saved = f"{old.strategy}: {old.value}" if old else "none"
    return (
        f"Step {step.index} ({step.action}): {step.description}\n"
        f"Saved locator: {saved}. On the current page it {_what_it_matches(page, old)}.\n"
        f"Why it was chosen at recording time: {old.reasoning if old else '-'}\n\n"
        f"Current page:\n{snapshot_text(page)}"
    )
