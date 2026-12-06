"""replay() end to end against fake ParaBank pages that Playwright serves
itself, so the real artifacts run with no network and no ParaBank. Covers
what only shows up when the engine drives a page: where failures point,
navigation off the allowlist, and the terminal approval step."""

import builtins
import json

import pytest
from playwright.sync_api import sync_playwright

from src.observability.logger import EvidenceLogger
from src.replay.engine import replay
from src.safety.config import SafetyConfig
from src.schema import Artifact, Condition, Locator, Step, TargetInfo

from .test_safety_gate import LOAN

SAFETY = SafetyConfig()

LOAN_FORM = """
<body><div id="form"><h1>Apply for a Loan</h1>
  <input id="amount"> <input id="downPayment">
  <select id="fromAccountId"><option value="12345">12345</option><option value="13344">13344</option></select>
  <input type="button" value="Apply Now" onclick="
    document.getElementById('form').style.display = 'none';
    document.getElementById('result').style.display = 'block';
    window.submitted = (window.submitted || 0) + 1;">
</div>
<div id="result" style="display:none"><h1>Loan Request Processed</h1>
  <p>Status: Approved</p><p>Your new account number: 77777</p></div></body>
"""

HOME_WITH_OFFSITE_LINK = '<body><a id="out" href="https://evil.test/steal">Rates</a></body>'
OFFSITE = Artifact(
    capability_id="follow_link",
    target=TargetInfo(base_url="https://parabank.parasoft.com/parabank/home.htm"),
    steps=[Step(index=1, action="click", locator=Locator(strategy="css", value="#out", reasoning="r"),
                description="Open the rates link")],
)

SMALL = {"loan_amount": "100", "down_payment": "10", "from_account_id": "13344"}
LARGE = {**SMALL, "loan_amount": "9000"}


TWO_PAGE_FORM = """
<body><div id="page"><input id="name"><input type="button" id="next" value="Next" onclick="
  document.getElementById('page').innerHTML =
    '<input id=amount><input type=button id=submit value=Submit onclick=window.submitted=1>';"></div></body>
"""
TWO_PAGES = Artifact(
    capability_id="two_pages",
    target=TargetInfo(base_url="https://parabank.parasoft.com/parabank/twopage.htm"),
    inputs=LOAN.inputs[:1],
    steps=[
        Step(index=1, action="fill", locator=Locator(strategy="css", value="#name", reasoning="r"),
             value="Ada", description="name"),
        Step(index=2, action="click", locator=Locator(strategy="css", value="#next", reasoning="r"),
             description="next page"),
        Step(index=3, action="fill", locator=Locator(strategy="css", value="#amount", reasoning="r"),
             value="{loan_amount}", description="amount"),
        Step(index=4, action="click", locator=Locator(strategy="css", value="#submit", reasoning="r"),
             description="submit"),
    ],
)


PROMO = '<div class="promo">Card offer <input type="button" value="Apply Now" onclick="window.promoClicked = 1"></div>'
WITH_PROMO = LOAN_FORM.replace('<body>', '<body>' + PROMO)
WITH_HIDDEN_COPY = LOAN_FORM.replace('<body>', '<body><div style="display:none">' + PROMO + '</div>')


def _loan_at(path):
    return LOAN.model_copy(update={"target": TargetInfo(base_url=f"https://parabank.parasoft.com/parabank/{path}")})


def _page_artifact(path):
    return Artifact(capability_id="page", target=TargetInfo(base_url=f"https://parabank.parasoft.com/parabank/{path}"))


@pytest.fixture
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/requestloan.htm", lambda r: r.fulfill(content_type="text/html", body=LOAN_FORM))
        page.route("**/home.htm", lambda r: r.fulfill(content_type="text/html", body=HOME_WITH_OFFSITE_LINK))
        page.route("**/twopage.htm", lambda r: r.fulfill(content_type="text/html", body=TWO_PAGE_FORM))
        page.route("**/redirects.htm", lambda r: r.fulfill(
            content_type="text/html", body="<script>location.href = 'https://evil.test/away'</script>"))
        page.route("**/framed.htm", lambda r: r.fulfill(
            content_type="text/html", body='<body>Home<iframe src="https://evil.test/widget"></iframe></body>'))
        page.route("**/promo.htm", lambda r: r.fulfill(content_type="text/html", body=WITH_PROMO))
        page.route("**/hiddencopy.htm", lambda r: r.fulfill(content_type="text/html", body=WITH_HIDDEN_COPY))
        page.route("https://evil.test/**", lambda r: r.fulfill(content_type="text/html", body="<body>evil</body>"))
        yield page
        browser.close()


@pytest.fixture
def evidence(tmp_path):
    return EvidenceLogger("t", "replay", SAFETY, evidence_root=tmp_path)


def _events(evidence):
    return [json.loads(line)["event"] for line in (evidence.dir / "log.jsonl").read_text().splitlines()]


def _answer(monkeypatch, reply, before=None):
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        if before:
            before()
        return reply

    monkeypatch.setattr(builtins, "input", fake_input)
    return prompts


def test_the_real_loan_artifact_runs_against_the_fake_form(page, evidence):
    result = replay(page, LOAN, SMALL, safety=SAFETY, evidence=evidence)
    assert result.status == "success"
    assert result.outputs == {"status": "Approved", "new_account_number": "77777"}
    assert page.evaluate("window.submitted") == 1


def test_a_failure_names_the_step_but_not_the_recording_account(page, evidence):
    result = replay(page, LOAN, {**SMALL, "from_account_id": "99999"}, safety=SAFETY, evidence=evidence)
    assert result.status == "hard_failure"
    assert result.failure_detail.step_index == 3
    assert "select_option" in result.failure_detail.expected
    assert "12345" not in result.failure_detail.expected


def test_a_click_that_leaves_the_allowlist_is_blocked(page, evidence):
    result = replay(page, OFFSITE, {}, safety=SAFETY, evidence=evidence)
    assert result.status == "hard_failure"
    assert result.failure_detail.step_index == 1
    assert "evil.test" not in page.url
    assert "navigation_blocked" in _events(evidence)


def test_the_guard_is_gone_after_replay(page, evidence):
    replay(page, LOAN, SMALL, safety=SAFETY, evidence=evidence)
    page.goto("https://evil.test/after")  # replay no longer owns the page
    assert page.url == "https://evil.test/after"


def test_a_person_can_deny_a_large_loan(page, evidence, monkeypatch):
    prompts = _answer(monkeypatch, "deny")
    result = replay(page, LOAN, LARGE, safety=SAFETY, evidence=evidence, enable_escalation=True)
    assert result.status == "approval_denied"
    assert len(prompts) == 1
    assert page.evaluate("window.submitted") is None
    assert "approval_denied" in _events(evidence)


def test_an_approved_large_loan_is_submitted_once(page, evidence, monkeypatch):
    prompts = _answer(monkeypatch, "approve")
    result = replay(page, LOAN, LARGE, safety=SAFETY, evidence=evidence, enable_escalation=True)
    assert result.status == "success"
    assert len(prompts) == 1
    assert page.evaluate("window.submitted") == 1


def test_a_form_changed_during_the_approval_pause_is_not_submitted(page, evidence, monkeypatch):
    _answer(monkeypatch, "approve", before=lambda: page.fill("#amount", "900000"))
    result = replay(page, LOAN, LARGE, safety=SAFETY, evidence=evidence, enable_escalation=True)
    assert result.status == "hard_failure"
    assert "changed" in result.failure_detail.expected
    assert page.evaluate("window.submitted") is None



def test_approval_comes_at_the_final_submit_with_the_whole_form_filled(page, evidence, monkeypatch):
    seen = {}
    _answer(monkeypatch, "approve", before=lambda: seen.update(amount=page.input_value("#amount")))
    result = replay(page, TWO_PAGES, {"loan_amount": "9000"}, safety=SAFETY, evidence=evidence,
                    enable_escalation=True)
    assert seen == {"amount": "9000"}  # asked on page 2, after the amount was typed
    assert result.status == "success"  # page 1's field being gone is not "a change"
    assert page.evaluate("window.submitted") == 1


def test_a_redirect_off_the_allowlist_is_reported_as_blocked(page, evidence):
    result = replay(page, _page_artifact("redirects.htm"), {}, safety=SAFETY, evidence=evidence)
    assert result.status == "hard_failure"
    assert "evil.test" not in page.url
    assert "navigation_blocked" in _events(evidence)


def test_an_off_site_iframe_does_not_fail_the_run(page, evidence):
    artifact = _page_artifact("framed.htm").model_copy(
        update={"checkpoint": [Condition(kind="text_present", text="Home")]}
    )
    assert replay(page, artifact, {}, safety=SAFETY, evidence=evidence).status == "success"


def test_a_locator_that_now_matches_two_buttons_is_not_clicked(page, evidence):
    # A promo with its own "Apply Now" appears above the form. Clicking the
    # first match would press the promo; replay stops at that step instead.
    result = replay(page, _loan_at("promo.htm"), SMALL, safety=SAFETY, evidence=evidence)
    assert (result.status, result.failure_detail.step_index) == ("hard_failure", 4)
    assert page.evaluate("window.promoClicked") is None
    assert page.evaluate("window.submitted") is None


def test_a_hidden_copy_of_the_element_does_not_count(page, evidence):
    result = replay(page, _loan_at("hiddencopy.htm"), SMALL, safety=SAFETY, evidence=evidence)
    assert result.status == "success"
    assert page.evaluate("window.submitted") == 1


def test_a_visible_element_check_is_happy_with_several_matches(page, evidence):
    # "Is there an Apply Now button?" is true when there are two
    artifact = _page_artifact("promo.htm").model_copy(update={"checkpoint": [Condition(
        kind="element_visible", locator=Locator(strategy="css", value='input[value="Apply Now"]', reasoning="r"))]})
    assert replay(page, artifact, {}, safety=SAFETY, evidence=evidence).status == "success"
