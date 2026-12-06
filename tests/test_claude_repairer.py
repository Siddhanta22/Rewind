"""ClaudeRepairer: one Claude call turns 'this step's element is gone' into a
proposed locator. The Anthropic client is faked (it is the external
boundary); the page is real, so the snapshot Claude would see is real."""

from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from src.repair.claude_repairer import ClaudeRepairer

from .test_replay_engine import LOAN_FORM, WITH_PROMO
from .test_safety_gate import LOAN

RENAMED = LOAN_FORM.replace('id="amount"', 'id="loanAmount"')


class FakeClient:
    def __init__(self, *content):
        self.requests = []
        self.content = list(content)
        self.messages = self

    def create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(content=self.content, stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=1200, output_tokens=80))


def _tool(**args):
    return SimpleNamespace(type="tool_use", name="propose_locator", id="t1", input=args)


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(RENAMED)
        yield page
        browser.close()


def test_a_tool_call_becomes_the_proposed_locator(page):
    client = FakeClient(_tool(strategy="id_attribute", value="loanAmount", reasoning="the amount box"))
    repairer = ClaudeRepairer(client)
    proposed = repairer(page, LOAN.steps[0])

    assert (proposed.strategy, proposed.value) == ("id_attribute", "loanAmount")
    request = client.requests[0]
    prompt = request["messages"][0]["content"]
    assert LOAN.steps[0].description in prompt  # what the step was for
    assert "amount" in prompt  # the locator that stopped working
    assert 'id="loanAmount"' in prompt  # the page as it is now
    assert [t["name"] for t in request["tools"]] == ["propose_locator"]
    assert (repairer.usage.api_calls, repairer.usage.input_tokens) == (1, 1200)


def test_no_tool_call_means_no_proposal(page):
    text = SimpleNamespace(type="text", text="Nothing on this page enters a loan amount.")
    assert ClaudeRepairer(FakeClient(text))(page, LOAN.steps[0]) is None


def test_a_malformed_tool_call_means_no_proposal(page):
    bad = _tool(strategy="telepathy", value="x", reasoning="?")
    assert ClaudeRepairer(FakeClient(bad))(page, LOAN.steps[0]) is None


def test_claude_is_told_when_the_problem_is_two_matches_not_none(page):
    # Saying "no longer matches" here made Claude propose another locator
    # that also matched both buttons. It needs to know what actually broke.
    page.set_content(WITH_PROMO)
    client = FakeClient()
    ClaudeRepairer(client)(page, LOAN.steps[3])
    prompt = client.requests[0]["messages"][0]["content"]
    assert "matches 2 visible elements" in prompt
    page.set_content(RENAMED)
    ClaudeRepairer(client)(page, LOAN.steps[0])
    assert "matches nothing" in client.requests[1]["messages"][0]["content"]
