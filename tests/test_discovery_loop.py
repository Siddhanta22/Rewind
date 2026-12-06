"""The discovery loop's requests to Claude. The Anthropic client is faked (it
is the external boundary); the page and browser tools are real."""

from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from src.discovery.claude_loop import run_tool_loop
from src.discovery.raw_log import RawActionLog
from src.discovery.task import DiscoveryTask
from src.observability.logger import EvidenceLogger
from src.safety.config import SafetyConfig

TASK = DiscoveryTask(capability_id="t", description="t", target_url="about:blank", goal_prompt="Read the page")


def _tool(name, id, **args):
    return SimpleNamespace(type="tool_use", name=name, id=id, input=args)


class FakeClient:
    """Replies with one scripted turn per request: read_state, then finish."""

    def __init__(self):
        self.requests = []
        self.turns = [[_tool("read_state", "t1")], [_tool("finish", "t2", status="success", summary="done")]]
        self.messages = self

    def create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(
            content=self.turns[len(self.requests) - 1],
            usage=SimpleNamespace(input_tokens=100, output_tokens=20,
                                  cache_read_input_tokens=900, cache_creation_input_tokens=300),
        )


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<h1>Accounts Overview</h1>")
        yield page
        browser.close()


def _run(page, tmp_path, client):
    safety = SafetyConfig()
    evidence = EvidenceLogger("loop_test", "discovery", safety, evidence_root=tmp_path)
    return run_tool_loop(page, TASK, client, RawActionLog(), evidence, safety)


def test_every_turn_asks_the_api_to_cache_the_conversation_so_far(page, tmp_path):
    # Each turn resends tools, system prompt and every earlier turn, so
    # caching lets the next request read all of that instead of paying for it.
    client = FakeClient()
    _run(page, tmp_path, client)
    assert len(client.requests) == 2
    assert all(r.get("cache_control") == {"type": "ephemeral"} for r in client.requests)


def test_usage_counts_cached_input_separately(page, tmp_path):
    result = _run(page, tmp_path, FakeClient())
    assert (result.usage.input_tokens, result.usage.cache_read_tokens, result.usage.cache_write_tokens) == (
        200, 1800, 600)
