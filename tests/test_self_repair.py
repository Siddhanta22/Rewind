"""Self-repair inside replay(): when a step's element can't be found, a
repairer proposes a new locator for that one step. Driven with a stand-in
repairer, so no API key or network is needed."""

import builtins

import pytest
from playwright.sync_api import sync_playwright

from src.observability.logger import EvidenceLogger
from src.replay.engine import replay
from src.safety.config import SafetyConfig
from src.schema import Locator, TargetInfo

from .test_replay_engine import LARGE, LOAN_FORM, SMALL, WITH_HIDDEN_COPY, WITH_PROMO
from .test_safety_gate import LOAN

SAFETY = SafetyConfig()
RENAMED = LOAN_FORM.replace('id="amount"', 'id="loanAmount"')
ON_RENAMED = LOAN.model_copy(
    update={"target": TargetInfo(base_url="https://parabank.parasoft.com/parabank/renamed.htm")}
)


@pytest.fixture
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/requestloan.htm", lambda r: r.fulfill(content_type="text/html", body=LOAN_FORM))
        page.route("**/renamed.htm", lambda r: r.fulfill(content_type="text/html", body=RENAMED))
        page.route("**/promo.htm", lambda r: r.fulfill(content_type="text/html", body=WITH_PROMO))
        page.route("**/hiddencopy.htm", lambda r: r.fulfill(content_type="text/html", body=WITH_HIDDEN_COPY))
        yield page
        browser.close()


@pytest.fixture
def evidence(tmp_path):
    return EvidenceLogger("t", "replay", SAFETY, evidence_root=tmp_path)


def _proposes(strategy, value):
    calls = []

    def repairer(page, step):
        calls.append(step.index)
        return Locator(strategy=strategy, value=value, reasoning="the amount box was renamed")

    repairer.calls = calls
    return repairer


def test_a_renamed_field_is_repaired_and_the_run_succeeds(page, evidence):
    repairer = _proposes("id_attribute", "loanAmount")
    result = replay(page, ON_RENAMED, SMALL, safety=SAFETY, evidence=evidence, repairer=repairer)
    assert result.status == "success"
    assert page.input_value("#loanAmount") == "100"
    assert page.evaluate("window.submitted") == 1
    assert repairer.calls == [1]
    assert [(r.step_index, r.old.value, r.new.value) for r in result.repairs] == [(1, "amount", "loanAmount")]


@pytest.mark.parametrize("value", ["#nothingHere", "input"], ids=["matches nothing", "matches several"])
def test_a_proposal_that_does_not_point_at_one_element_is_rejected(page, evidence, value):
    result = replay(page, ON_RENAMED, SMALL, safety=SAFETY, evidence=evidence,
                    repairer=_proposes("css", value))
    assert result.status == "hard_failure"
    assert result.failure_detail.step_index == 1
    assert result.repairs == []
    assert page.evaluate("window.submitted") is None


def test_a_repairer_that_crashes_leaves_an_ordinary_failure(page, evidence):
    def broken(page, step):
        raise RuntimeError("API down")

    result = replay(page, ON_RENAMED, SMALL, safety=SAFETY, evidence=evidence, repairer=broken)
    assert result.status == "hard_failure"
    assert result.failure_detail.step_index == 1


def test_a_run_that_needs_no_repair_never_asks(page, evidence):
    repairer = _proposes("id_attribute", "loanAmount")
    result = replay(page, LOAN, SMALL, safety=SAFETY, evidence=evidence, repairer=repairer)
    assert result.status == "success"
    assert repairer.calls == []
    assert result.repairs == []


def test_a_wrong_dropdown_value_is_not_a_repair_case(page, evidence):
    # The account dropdown is found; only the value is wrong. Repair is for a
    # missing element, never for a step that failed for another reason.
    repairer = _proposes("id_attribute", "fromAccountId")
    result = replay(page, LOAN, {**SMALL, "from_account_id": "99999"}, safety=SAFETY, evidence=evidence,
                    repairer=repairer)
    assert result.status == "hard_failure"
    assert repairer.calls == []


def test_an_approved_run_with_a_repaired_field_is_submitted(page, evidence, monkeypatch):
    # The approval re-check reads the amount back through the repaired
    # locator. Reading it through the dead one would look like an edit.
    monkeypatch.setattr(builtins, "input", lambda prompt="": "approve")
    result = replay(page, ON_RENAMED, LARGE, safety=SAFETY, evidence=evidence, enable_escalation=True,
                    repairer=_proposes("id_attribute", "loanAmount"))
    assert result.status == "success"
    assert page.evaluate("window.submitted") == 1


def test_the_candidate_version_replays_on_both_pages_with_no_repairer(page, evidence, tmp_path):
    from src.repair.versioning import apply_repairs

    first = replay(page, ON_RENAMED, SMALL, safety=SAFETY, evidence=evidence,
                   repairer=_proposes("id_attribute", "loanAmount"))
    candidate = apply_repairs(ON_RENAMED, first.repairs, run_id="r")

    assert replay(page, candidate, SMALL, safety=SAFETY, evidence=evidence).status == "success"
    on_original = candidate.model_copy(update={"target": LOAN.target})
    assert replay(page, on_original, SMALL, safety=SAFETY, evidence=evidence).status == "success"


def test_the_approved_submit_is_never_repaired(page, evidence, monkeypatch):
    # The person approved a click on the saved button. If that button is gone,
    # clicking whatever Claude finds instead would be a click nobody approved.
    relabelled = LOAN.model_copy(update={"target": TargetInfo(
        base_url="https://parabank.parasoft.com/parabank/relabelled.htm")})
    page.route("**/relabelled.htm", lambda r: r.fulfill(
        content_type="text/html", body=LOAN_FORM.replace('value="Apply Now"', 'value="Submit"')))
    monkeypatch.setattr(builtins, "input", lambda prompt="": "approve")
    repairer = _proposes("css", 'input[value="Submit"]')
    result = replay(page, relabelled, LARGE, safety=SAFETY, evidence=evidence, enable_escalation=True,
                    repairer=repairer)
    assert result.status != "success"
    assert repairer.calls == []
    assert page.evaluate("window.submitted") is None


@pytest.mark.parametrize("value", ["#downPayment", 'input[type="button"]'],
                         ids=["another step's field", "a button for a fill step"])
def test_a_unique_element_that_cannot_be_this_step_is_rejected(page, evidence, value):
    result = replay(page, ON_RENAMED, SMALL, safety=SAFETY, evidence=evidence, repairer=_proposes("css", value))
    assert (result.status, result.failure_detail.step_index) == ("hard_failure", 1)
    assert page.evaluate("window.submitted") is None


def test_a_repair_that_still_fails_is_not_kept_even_if_a_person_finishes(page, evidence, monkeypatch):
    page.route("**/readonly.htm", lambda r: r.fulfill(
        content_type="text/html", body=RENAMED.replace("<h1>", '<input id="note" readonly value="memo"><h1>')))
    artifact = LOAN.model_copy(update={"target": TargetInfo(
        base_url="https://parabank.parasoft.com/parabank/readonly.htm")})

    def person_finishes(prompt=""):
        page.fill("#loanAmount", "100")
        page.fill("#downPayment", "10")
        page.select_option("#fromAccountId", "13344")
        page.click('input[value="Apply Now"]')
        return ""

    monkeypatch.setattr(builtins, "input", person_finishes)
    result = replay(page, artifact, SMALL, safety=SAFETY, evidence=evidence, enable_escalation=True,
                    repairer=_proposes("id_attribute", "note"))  # an input, but read-only: fill fails
    assert (result.status, result.escalated) == ("success", True)
    assert result.repairs == []



def _at(artifact, path):
    return artifact.model_copy(update={"target": TargetInfo(base_url=f"https://parabank.parasoft.com/parabank/{path}")})


def test_a_button_that_became_ambiguous_is_repaired_to_the_right_one(page, evidence):
    repairer = _proposes("css", '#form input[value="Apply Now"]')
    result = replay(page, _at(LOAN, "promo.htm"), SMALL, safety=SAFETY, evidence=evidence, repairer=repairer)
    assert result.status == "success"
    assert repairer.calls == [4]
    assert page.evaluate("window.promoClicked") is None
    assert page.evaluate("window.submitted") == 1


def test_a_proposal_with_a_hidden_copy_counts_only_the_visible_one(page, evidence):
    broken = LOAN.model_copy(deep=True)
    broken.steps[3].locator.value = 'role=button[name="Apply"]'
    result = replay(page, _at(broken, "hiddencopy.htm"), SMALL, safety=SAFETY, evidence=evidence,
                    repairer=_proposes("css", 'input[value="Apply Now"]'))
    assert result.status == "success"
    assert page.evaluate("window.submitted") == 1
