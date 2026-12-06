"""The MCP server's contract with an agent: which tools it advertises, how it
rejects bad calls, and what it refuses to run or return. The browser run itself
is stubbed, so nothing here touches the network."""

import asyncio
import json
from typing import get_args

import pytest
from mcp import Client

from src import mcp_server
from src.replay import engine
from src.replay.result import FailureDetail, ReplayResult, ReplayStatus
from src.schema import ParamSpec


def call(tool: str, arguments: dict):
    async def go():
        async with Client(mcp_server.build_server()) as client:
            return await client.call_tool(tool, arguments)

    result = asyncio.run(go())
    return result, json.loads(result.content[0].text)


@pytest.fixture
def browser_runs(monkeypatch):
    """Replace the real browser run; records what it was asked to do."""
    runs = []

    def fake(artifacts, artifact, arguments):
        runs.append((artifact.capability_id, arguments))
        return {"status": "success", "run_id": "test", "outputs": {"status": "Approved"}}

    monkeypatch.setattr(mcp_server, "run_capability", fake)
    return runs


def test_advertises_capabilities_but_not_login():
    async def go():
        async with Client(mcp_server.build_server()) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(go()).tools}
    assert set(tools) == {"request_loan", "get_account_overview"}
    schema = tools["request_loan"].input_schema
    assert schema["properties"]["loan_amount"]["type"] == "number"
    assert "loan_amount" in schema["required"]
    overview = tools["get_account_overview"].input_schema
    assert overview["properties"] == {} and overview["required"] == []


def test_valid_call_runs_the_capability(browser_runs):
    result, payload = call(
        "request_loan", {"loan_amount": 100, "down_payment": 10, "from_account_id": "1"}
    )
    assert payload["status"] == "success"
    assert payload["outputs"] == {"status": "Approved"}
    assert not result.is_error
    assert browser_runs == [
        ("request_loan", {"loan_amount": 100, "down_payment": 10, "from_account_id": "1"})
    ]


def test_login_cannot_be_called_directly(browser_runs):
    result, payload = call("login", {"username": "a", "password": "b"})
    assert payload["status"] == "invalid_request"
    assert result.is_error
    assert browser_runs == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"down_payment": 10, "from_account_id": "1"},  # missing loan_amount
        {"loan_amount": "lots", "down_payment": 10, "from_account_id": "1"},  # not a number
        {"loan_amount": 100, "down_payment": 10, "from_account_id": "1", "note": "x"},  # unknown
    ],
)
def test_bad_arguments_are_rejected_before_any_browser_run(browser_runs, arguments):
    result, payload = call("request_loan", arguments)
    assert payload["status"] == "invalid_request"
    assert result.is_error
    assert browser_runs == []


def test_large_loan_is_refused_not_run(browser_runs):
    result, payload = call(
        "request_loan", {"loan_amount": 50000, "down_payment": 500, "from_account_id": "1"}
    )
    assert payload["status"] == "needs_human_approval"
    assert browser_runs == []


def test_failure_payload_names_the_step_but_leaks_no_page_text():
    failure = ReplayResult(
        status="hard_failure",
        failure_detail=FailureDetail(
            step_index=2,
            expected="text_present: Loan Request Processed",
            observed_url="https://example.test/private",
            observed_text_snippet="Account 12345 balance $9,999",
        ),
    )
    payload = mcp_server._payload(failure, "request_loan", "run1")
    assert payload["failed_at"] == {
        "capability": "request_loan",
        "step_index": 2,
        "expected": "text_present: Loan Request Processed",
    }
    assert "12345" not in json.dumps(payload)


def test_amount_schemas_advertise_a_minimum_of_zero():
    async def go():
        async with Client(mcp_server.build_server()) as client:
            return await client.list_tools()

    props = {t.name: t for t in asyncio.run(go()).tools}["request_loan"].input_schema["properties"]
    assert props["loan_amount"]["minimum"] == 0
    assert props["down_payment"]["minimum"] == 0
    assert "minimum" not in props["from_account_id"]


def test_negative_loan_is_rejected_before_any_browser_run(browser_runs):
    _, payload = call(
        "request_loan", {"loan_amount": -100000, "down_payment": -10, "from_account_id": "1"}
    )
    assert payload["status"] == "invalid_request"
    assert browser_runs == []


def test_an_unexpected_error_comes_back_as_a_server_error_without_its_text(monkeypatch, tmp_path):
    """The real run_capability, with replay failing the way a down site or a
    timed-out navigation would. The agent gets a status, not a protocol error."""

    def site_down(*args, **kwargs):
        raise RuntimeError("net::ERR_CONNECTION_REFUSED at http://localhost:8080/parabank/secret.htm")

    monkeypatch.setenv("PARABANK_USERNAME", "u")
    monkeypatch.setenv("PARABANK_PASSWORD", "p")
    monkeypatch.setattr(mcp_server, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(engine, "replay", site_down)

    result, payload = call("get_account_overview", {})
    assert payload["status"] == "server_error"
    assert payload["failed_at"] == {"capability": "login"}
    assert result.is_error
    assert "secret.htm" not in json.dumps(payload)
    log = next(tmp_path.rglob("log.jsonl")).read_text()
    assert "ERR_CONNECTION_REFUSED" in log  # the details stay in the local run log


def test_instructions_name_every_status_a_call_can_return():
    replay_statuses = set(get_args(ReplayStatus))
    assert replay_statuses <= mcp_server.STATUSES.keys()
    for status in mcp_server.STATUSES:
        assert status in mcp_server.INSTRUCTIONS
    assert mcp_server.ERROR_STATUSES == {"hard_failure", "invalid_request", "server_error"}


def test_a_failure_after_login_names_the_capability_that_failed(monkeypatch, tmp_path):
    def login_ok_then_fail(page, artifact, params, **kwargs):
        if artifact.capability_id == "login":
            return ReplayResult(status="success")
        return ReplayResult(status="hard_failure")

    monkeypatch.setenv("PARABANK_USERNAME", "u")
    monkeypatch.setenv("PARABANK_PASSWORD", "p")
    monkeypatch.setattr(mcp_server, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(engine, "replay", login_ok_then_fail)

    _, payload = call("get_account_overview", {})
    assert payload["status"] == "hard_failure"
    assert payload["failed_at"]["capability"] == "get_account_overview"


def test_every_param_type_has_an_input_schema():
    for kind in get_args(ParamSpec.model_fields["type"].annotation):
        assert mcp_server._input_schema(ParamSpec(name="x", type=kind))["type"] == kind
