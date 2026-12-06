"""The review command: a person sees what a repair changed and decides.
Only 'approve' replaces the artifact replay and the MCP server use."""

import builtins
import json

import pytest

from src.repair import review
from src.repair.versioning import apply_repairs, save_candidate
from src.replay.result import Repair
from src.schema import Artifact, Locator

from .test_safety_gate import LOAN

NEW = Locator(strategy="id_attribute", value="loanAmount", reasoning="renamed in the redesign")


@pytest.fixture
def artifacts(tmp_path, monkeypatch):
    (tmp_path / "request_loan.json").write_text(LOAN.model_dump_json(indent=2))
    monkeypatch.setattr(review, "ARTIFACTS", tmp_path)
    candidate = apply_repairs(LOAN, [Repair(step_index=1, old=LOAN.steps[0].locator, new=NEW)], run_id="r")
    save_candidate(candidate, tmp_path)
    return tmp_path


def _answer(monkeypatch, reply):
    monkeypatch.setattr(builtins, "input", lambda prompt="": reply)


def _live(artifacts):
    return Artifact.model_validate_json((artifacts / "request_loan.json").read_text())


def test_approving_replaces_the_artifact_and_clears_the_candidate(artifacts, monkeypatch, capsys):
    _answer(monkeypatch, "approve")
    review.main(["--capability", "request_loan"])
    live = _live(artifacts)
    assert (live.version, live.steps[0].locator.value) == (LOAN.version + 1, "loanAmount")
    assert not (artifacts / "candidates" / "request_loan.json").exists()
    shown = capsys.readouterr().out
    assert "amount" in shown and "loanAmount" in shown and "renamed in the redesign" in shown


def test_anything_else_keeps_the_original(artifacts, monkeypatch):
    _answer(monkeypatch, "no")
    review.main(["--capability", "request_loan"])
    assert _live(artifacts) == LOAN
    assert (artifacts / "candidates" / "request_loan.json").exists()


def test_a_candidate_for_an_older_version_is_refused(artifacts, monkeypatch):
    # The artifact was re-recorded after the repair was proposed
    newer = LOAN.model_copy(update={"version": LOAN.version + 1})
    (artifacts / "request_loan.json").write_text(json.dumps(newer.model_dump()))
    _answer(monkeypatch, "approve")
    with pytest.raises(SystemExit):
        review.main(["--capability", "request_loan"])
    assert _live(artifacts) == newer


def test_no_candidate_is_reported_plainly(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "ARTIFACTS", tmp_path)
    with pytest.raises(SystemExit):
        review.main(["--capability", "request_loan"])


def test_a_candidate_from_before_a_re_recording_is_refused(artifacts, monkeypatch):
    # Discovery writes version 1 every time, so the version alone can't tell
    # that the live file was recorded again after the repair was proposed.
    rerecorded = LOAN.model_copy(update={"steps": LOAN.steps[:3], "created_from_run": "discovery_new"})
    (artifacts / "request_loan.json").write_text(rerecorded.model_dump_json())
    _answer(monkeypatch, "approve")
    with pytest.raises(SystemExit):
        review.main(["--capability", "request_loan"])
    assert _live(artifacts) == rerecorded


def test_a_candidate_whose_artifact_is_gone_is_reported_plainly(artifacts):
    (artifacts / "request_loan.json").unlink()
    with pytest.raises(SystemExit):
        review.main(["--capability", "request_loan"])
