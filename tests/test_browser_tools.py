"""BrowserTools during recording: an action on a locator that matches
several visible elements is refused, so every saved artifact starts with
locators that point at exactly one element. No API key needed."""

import pytest
from playwright.sync_api import sync_playwright

from src.discovery.browser_tools import BrowserTools
from src.safety.config import SafetyConfig

from .test_replay_engine import WITH_HIDDEN_COPY, WITH_PROMO


@pytest.fixture
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser.new_page()
        browser.close()


def test_a_click_on_an_ambiguous_locator_is_refused_and_says_why(page):
    page.set_content(WITH_PROMO)
    result = BrowserTools(page, {}, SafetyConfig()).click("css", 'input[value="Apply Now"]')
    assert result.ok is False
    assert "2" in result.observation and "one" in result.observation
    assert page.evaluate("window.promoClicked") is None and page.evaluate("window.submitted") is None


def test_a_specific_locator_on_the_same_page_works(page):
    page.set_content(WITH_PROMO)
    result = BrowserTools(page, {}, SafetyConfig()).click("css", '#form input[value="Apply Now"]')
    assert result.ok is True
    assert page.evaluate("window.submitted") == 1
    # read before the click hid the form, so compile still gets a fallback
    assert result.resolved_element_meta["tag"] == "INPUT"


def test_fill_and_select_are_held_to_the_same_rule(page):
    page.set_content(WITH_PROMO.replace('<body>', '<body><input class="amt"><select class="acct"></select>')
                     .replace('id="amount"', 'id="amount" class="amt"')
                     .replace('<select id="fromAccountId"', '<select id="fromAccountId" class="acct"'))
    tools = BrowserTools(page, {}, SafetyConfig())
    assert tools.fill("css", ".amt", "100").ok is False
    assert tools.select_option("css", ".acct", "13344").ok is False
    assert page.input_value("#amount") == ""


def test_a_hidden_copy_does_not_make_a_locator_ambiguous(page):
    page.set_content(WITH_HIDDEN_COPY)
    assert BrowserTools(page, {}, SafetyConfig()).click("css", 'input[value="Apply Now"]').ok is True


def test_element_details_say_whether_its_id_and_name_are_unique(page):
    # compile builds the fallback locator from these, and replay needs the
    # fallback to match one element too
    page.set_content('<input id="a" name="kind" type="radio"><input id="b" name="kind" type="radio">')
    meta = BrowserTools(page, {}, SafetyConfig()).click("id_attribute", "a").resolved_element_meta
    assert (meta["id"], meta["unique_id"], meta["name"], meta["unique_name"]) == ("a", True, "kind", False)
