"""A call's parameters are checked against the artifact's declared inputs
before any browser opens, on both the MCP and the terminal path. No network
needed."""

import sys
from pathlib import Path

import pytest

from src.replay import run
from src.replay.validation import validate_params
from src.schema import Artifact, ParamSpec, TargetInfo

ROOT = Path(__file__).resolve().parents[1]

ARTIFACT = Artifact(
    capability_id="demo",
    target=TargetInfo(base_url="http://localhost/"),
    inputs=[
        ParamSpec(name="amount", type="number"),
        ParamSpec(name="note", type="string", required=False),
        ParamSpec(name="urgent", type="boolean", required=False),
    ],
)


def test_a_valid_call_passes():
    assert validate_params(ARTIFACT, {"amount": 200, "note": "hi"}) is None


def test_numbers_may_arrive_as_text_from_the_cli():
    assert validate_params(ARTIFACT, {"amount": "200.50"}) is None


def test_optional_inputs_can_be_left_out():
    assert validate_params(ARTIFACT, {"amount": 1}) is None


def test_a_missing_required_parameter_is_named():
    assert "amount" in validate_params(ARTIFACT, {"note": "hi"})


def test_an_unknown_parameter_is_rejected():
    assert "bogus" in validate_params(ARTIFACT, {"amount": 1, "bogus": 2})


@pytest.mark.parametrize("bad", ["lots", "", "nan", "inf", True, None])
def test_a_number_input_rejects_things_that_are_not_finite_numbers(bad):
    assert "must be a number" in validate_params(ARTIFACT, {"amount": bad})


@pytest.mark.parametrize("good", [True, False, "true", "False"])
def test_boolean_input_accepts_real_booleans_and_their_text_form(good):
    assert validate_params(ARTIFACT, {"amount": 1, "urgent": good}) is None


def test_boolean_input_rejects_other_text():
    assert "true or false" in validate_params(ARTIFACT, {"amount": 1, "urgent": "yes"})


def test_the_cli_rejects_a_missing_parameter_before_any_browser_or_log(monkeypatch, capsys):
    def must_not_run(*args, **kwargs):
        raise AssertionError("a bad call must not get as far as the browser or the run log")

    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(run, "sync_playwright", must_not_run)
    monkeypatch.setattr(run, "EvidenceLogger", must_not_run)
    monkeypatch.setattr(
        sys, "argv", ["run", "--capability", "request_loan", "--param", "down_payment=10"]
    )

    with pytest.raises(SystemExit) as exit_info:
        run.main()

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "loan_amount" in err and "Declared inputs" in err


BOUNDED = Artifact(
    capability_id="demo",
    target=TargetInfo(base_url="http://localhost/"),
    inputs=[ParamSpec(name="amount", type="number", minimum=0)],
)


@pytest.mark.parametrize("bad", [-1, "-0.01", "-100000"])
def test_a_number_below_its_minimum_is_rejected(bad):
    assert "at least 0" in validate_params(BOUNDED, {"amount": bad})


@pytest.mark.parametrize("good", [0, "0", 250.5])
def test_a_number_at_or_above_its_minimum_passes(good):
    assert validate_params(BOUNDED, {"amount": good}) is None


def test_loan_amounts_in_the_real_artifact_cannot_be_negative():
    loan = Artifact.model_validate_json((ROOT / "artifacts/request_loan.json").read_text())
    for name in ("loan_amount", "down_payment"):
        call = {"loan_amount": 100, "down_payment": 10, "from_account_id": "1", name: -5}
        assert validate_params(loan, call) is not None, name


def _run_cli(monkeypatch, *args):
    def must_not_run(*a, **k):
        raise AssertionError("a bad call must not get as far as the browser or the run log")

    monkeypatch.setattr(run, "sync_playwright", must_not_run)
    monkeypatch.setattr(run, "EvidenceLogger", must_not_run)
    monkeypatch.setattr(sys, "argv", ["run", *args])
    with pytest.raises(SystemExit) as exit_info:
        run.main()
    return exit_info.value.code


def test_the_cli_finds_its_artifacts_from_any_folder(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert _run_cli(monkeypatch, "--capability", "request_loan", "--param", "down_payment=10") == 2
    assert "loan_amount" in capsys.readouterr().err  # read the real artifact, then rejected the call


def test_an_unknown_capability_is_named_with_the_ones_that_exist(monkeypatch, capsys):
    assert _run_cli(monkeypatch, "--capability", "transfer_funds") == 2
    err = capsys.readouterr().err
    assert "transfer_funds" in err and "request_loan" in err and "get_account_overview" in err
