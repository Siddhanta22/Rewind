"""The four actions Claude's tool calls map to: navigate, click, fill,
select_option, plus read_state. Every method enforces safety first, then
executes via Playwright, then returns the new accessibility-tree snapshot
so the caller (the Claude loop) has its next observation.
"""

from dataclasses import dataclass
from typing import Any

from playwright.sync_api import Locator as PWLocator
from playwright.sync_api import Page

from src.locator_utils import build_selector
from src.safety.config import SafetyConfig
from src.safety.enforcement import (
    NavigationGuard,
    check_action_allowed,
    check_url_allowed,
)

from .accessibility import snapshot_text


@dataclass
class ToolResult:
    ok: bool
    observation: str
    resolved_element_meta: dict[str, Any] | None = None


def _wait_for_settle(page: Page, timeout_ms: int = 5000) -> None:
    """Click/fill/select_option don't auto-wait for a resulting page
    navigation the way page.goto() does - without this, an observation
    taken right after a form-submitting click can capture a stale,
    mid-navigation page. Found via live testing: this caused Claude to
    wrongly conclude a successful login had failed and retry it twice."""
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass  # not every action triggers navigation - timing out here is fine


# unique_id / unique_name: whether that id, or tag + name, picks out only this
# element among visible ones. compile builds the fallback locator from them,
# and replay requires a fallback to match exactly one element as well.
_META_JS = """el => {
  const shown = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const count = sel => [...document.querySelectorAll(sel)].filter(shown).length;
  const tag = el.tagName, id = el.id || null, name = el.getAttribute('name');
  return {
    tag, id, name,
    unique_id: id ? count('#' + CSS.escape(id)) === 1 : false,
    unique_name: name ? count(tag.toLowerCase() + '[name="' + CSS.escape(name) + '"]') === 1 : false,
  };
}"""


def _resolved_element_meta(element: PWLocator) -> dict[str, Any] | None:
    """Captured from the live DOM at execution time - not guessed by Claude.
    Used later by compile.py to build a deterministic locator fallback.
    Read before the action: afterwards the element may be gone or hidden
    (e.g. a submitted form), and waiting for it would stall the run."""
    try:
        return element.evaluate(_META_JS, timeout=1000)
    except Exception:
        return None


class AmbiguousLocator(Exception):
    def __init__(self, count: int):
        super().__init__(
            f"that locator matches {count} visible elements, and a saved step has to point at exactly one. "
            "Use a more specific locator for the element you mean, e.g. scoped to its form or by its id"
        )


class BrowserTools:
    def __init__(self, page: Page, secrets: dict[str, str], safety: SafetyConfig):
        self.page = page
        self.secrets = secrets
        self.safety = safety
        # Stays on for the whole recording: a click Claude chooses must not
        # take the browser off the allowlist any more than a navigate can.
        self.guard = NavigationGuard(page, safety).__enter__()

    def _blocked(self) -> ToolResult | None:
        if not self.guard.blocked:
            return None
        url = self.guard.blocked[0]
        self.guard.blocked.clear()
        return ToolResult(ok=False, observation=f"blocked: that action tried to leave the allowed site ({url})")

    def _one(self, selector: str):
        """The single visible element `selector` matches. Replay refuses a
        locator that matches several (src/replay/locators.py), so recording
        does too: a step saved here must still mean one element there."""
        matches = self.page.locator(selector).filter(visible=True)
        matches.first.wait_for(state="visible", timeout=3000)
        count = matches.count()
        if count != 1:
            raise AmbiguousLocator(count)
        # Not .first: Playwright refuses to act on a locator that matches
        # several elements at the moment of acting, so a duplicate that
        # renders after the count above still can't be clicked by mistake.
        return matches

    def _resolve_value(self, raw: str) -> str:
        # Secret tokens arrive as "{username}"/"{password}"; the real value
        # is substituted only here, at the last possible moment - it is
        # never sent back to Claude or logged. See src/safety/redact.py.
        if raw.startswith("{") and raw.endswith("}"):
            key = raw[1:-1]
            if key in self.secrets:
                return self.secrets[key]
        return raw

    def navigate(self, url: str) -> ToolResult:
        # A blocked or failed navigation must degrade gracefully like every
        # other tool method, not crash the run - a guardrail that crashes
        # the program instead of saying "no, try something else" defeats
        # its own purpose. Found via live testing (an uncaught
        # SafetyViolation crashed a real discovery run).
        try:
            check_url_allowed(url, self.safety)
            check_action_allowed("navigate", self.safety)
            self.page.goto(url)
        except Exception as e:
            return self._blocked() or ToolResult(ok=False, observation=f"navigate blocked or failed: {e}")
        if blocked := self._blocked():  # an allowed URL that redirected off-site
            return blocked
        return ToolResult(ok=True, observation=snapshot_text(self.page))

    def click(self, strategy: str, value: str, reasoning: str = "") -> ToolResult:
        check_action_allowed("click", self.safety)
        selector = build_selector(strategy, value)
        try:
            element = self._one(selector)
            meta = _resolved_element_meta(element)
            element.click(timeout=3000)
        except AmbiguousLocator as e:
            return ToolResult(ok=False, observation=f"click refused: {e}")
        except Exception as e:
            return self._blocked() or ToolResult(ok=False, observation=f"click failed: {e}")
        _wait_for_settle(self.page)
        if blocked := self._blocked():
            return blocked
        return ToolResult(
            ok=True,
            observation=snapshot_text(self.page),
            resolved_element_meta=meta,
        )

    def fill(self, strategy: str, value: str, text: str, reasoning: str = "") -> ToolResult:
        check_action_allowed("fill", self.safety)
        selector = build_selector(strategy, value)
        resolved_text = self._resolve_value(text)
        try:
            element = self._one(selector)
            meta = _resolved_element_meta(element)
            element.fill(resolved_text, timeout=3000)
        except AmbiguousLocator as e:
            return ToolResult(ok=False, observation=f"fill refused: {e}")
        except Exception as e:
            return self._blocked() or ToolResult(ok=False, observation=f"fill failed: {e}")
        _wait_for_settle(self.page)
        if blocked := self._blocked():
            return blocked
        return ToolResult(
            ok=True,
            observation=snapshot_text(self.page),
            resolved_element_meta=meta,
        )

    def select_option(self, strategy: str, value: str, option: str, reasoning: str = "") -> ToolResult:
        check_action_allowed("select_option", self.safety)
        selector = build_selector(strategy, value)
        try:
            element = self._one(selector)
            meta = _resolved_element_meta(element)
            element.select_option(option, timeout=3000)
        except AmbiguousLocator as e:
            return ToolResult(ok=False, observation=f"select_option refused: {e}")
        except Exception as e:
            return self._blocked() or ToolResult(ok=False, observation=f"select_option failed: {e}")
        _wait_for_settle(self.page)
        if blocked := self._blocked():
            return blocked
        return ToolResult(
            ok=True,
            observation=snapshot_text(self.page),
            resolved_element_meta=meta,
        )

    def read_state(self) -> ToolResult:
        return ToolResult(ok=True, observation=snapshot_text(self.page))
