"""Resolves a Step's Locator against a live page during replay - tries the
primary strategy, falls back through the chain if needed. Uses the same
build_selector as discovery's BrowserTools, so a locator discovery
validated resolves identically here.

A locator must match exactly one visible element. Discovery only saves
locators that did (see BrowserTools), so two matches means the page has
changed, e.g. a promo with its own "Apply Now" button above the form.
Acting on the first match would press whichever came first; treating it as
not found instead stops the step, and lets self-repair pick the right one.
Hidden copies (templates, closed menus) don't count.
"""

from playwright.sync_api import Locator as PWLocator
from playwright.sync_api import Page

from src.locator_utils import build_selector
from src.schema import Locator


class LocatorResolutionError(Exception):
    def __init__(self, locator: Locator, attempts: list[str]):
        self.locator = locator
        self.attempts = attempts
        super().__init__(f"Could not resolve locator - tried: {attempts}")


def visible_matches(page: Page, locator: Locator) -> PWLocator:
    """Every visible element `locator`'s own strategy matches (no fallback)."""
    return page.locator(build_selector(locator.strategy, locator.value)).filter(visible=True)


def resolve_locator(page: Page, locator: Locator, timeout_ms: int = 3000, *, unique: bool = True) -> PWLocator:
    """The element `locator` points at, waiting up to timeout_ms per strategy
    for it to appear. With unique=False (for "is something like this
    visible?" checks) several matches are fine and the first is returned."""
    attempts: list[str] = []
    current: Locator | None = locator
    while current is not None:
        matches = visible_matches(page, current)
        attempt = f"{current.strategy}:{current.value}"
        try:
            matches.first.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            attempts.append(attempt)
            current = current.fallback
            continue
        count = matches.count()
        if not unique:
            return matches.first
        if count == 1:
            # Not .first: Playwright then refuses to act if a duplicate has
            # appeared between this count and the action.
            return matches
        attempts.append(f"{attempt} (matched {count} visible elements, expected 1)")
        current = current.fallback
    raise LocatorResolutionError(locator, attempts)
