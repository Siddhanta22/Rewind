"""Shared between replay and escalation - a safe, truncated text snapshot
of the current page for error/context reporting. Was duplicated
byte-for-byte in both places; consolidated for the same reason
build_selector was (src/locator_utils.py): two copies of the same logic
can quietly drift apart.
"""

from playwright.sync_api import Page

from src.config import app_url


def safe_text_snippet(page: Page, max_chars: int = 500) -> str:
    try:
        return page.locator("body").inner_text()[:max_chars]
    except Exception:
        return ""


def login_by_hand(page: Page, creds: dict[str, str]) -> None:
    """Log in without the login artifact, for discovery and the benchmark,
    which need a session before the capability they record or time."""
    page.goto(app_url("index.htm"))
    page.fill('input[name="username"]', creds["username"])
    page.fill('input[name="password"]', creds["password"])
    page.click('input[type="submit"]')
    page.wait_for_load_state("networkidle")
