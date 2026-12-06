"""CLI entrypoint for replay. Just wiring - loads the saved artifact(s),
runs them deterministically via run_chain, prints the structured result.
No LLM/API key is needed here at all, which is the whole point.

Usage:
    python -m src.replay.run --capability login
    python -m src.replay.run --capability request_loan \\
        --param loan_amount=1000 --param down_payment=500 --param from_account_id=13455

Add --repair to let Claude fix a step whose element has moved (one API call
per broken step). Any fix is saved as a new version for review with
python -m src.repair.review; the artifact itself is not changed.
"""

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

from src.observability.logger import EvidenceLogger
from src.repair.versioning import apply_repairs, save_candidate
from src.safety.config import SafetyConfig
from src.safety.enforcement import artifact_needs_approval
from src.schema import Artifact

from .engine import run_chain
from .validation import validate_params

ARTIFACTS = Path(__file__).resolve().parents[2] / "artifacts"


def _load(capability: str) -> Artifact:
    return Artifact.model_validate_json((ARTIFACTS / f"{capability}.json").read_text())


def _parse_params(raw: list[str]) -> dict[str, str]:
    params = {}
    for item in raw or []:
        key, _, value = item.partition("=")
        params[key] = value
    return params


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Replay a saved capability artifact")
    parser.add_argument("--capability", required=True)
    parser.add_argument("--param", action="append", help="key=value, repeatable")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-escalation", action="store_true")
    parser.add_argument("--repair", action="store_true",
                        help="let Claude fix a step whose element can't be found (needs an API key)")
    args = parser.parse_args()
    params = _parse_params(args.param)

    available = sorted(p.stem for p in ARTIFACTS.glob("*.json"))
    if args.capability not in available:
        parser.error(f"no recorded capability named {args.capability!r}. Available: {available}")

    login_artifact = _load("login")
    target_artifact = None
    safety = SafetyConfig()
    if args.capability != "login":
        target_artifact = _load(args.capability)
        # Before the run log or the browser exist: a bad call should cost nothing
        if problem := validate_params(target_artifact, params):
            parser.error(f"{problem} Declared inputs: {[p.name for p in target_artifact.inputs]}")
        if args.no_escalation and artifact_needs_approval(target_artifact, params, safety):
            parser.exit(
                3,
                f"refused: {args.capability} needs human approval for these values, and "
                "--no-escalation means there is no one to ask. Run without it to approve in the browser.\n",
            )

    run_id = f"replay_{args.capability}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
    evidence = EvidenceLogger(run_id=run_id, run_type="replay", safety=safety)

    login_params = {"username": os.environ["PARABANK_USERNAME"], "password": os.environ["PARABANK_PASSWORD"]}
    if target_artifact is None:
        calls = [(login_artifact, login_params)]
    else:
        calls = [(login_artifact, login_params), (target_artifact, params)]

    repairer = None
    if args.repair:
        import anthropic

        from src.repair.claude_repairer import ClaudeRepairer

        repairer = ClaudeRepairer(anthropic.Anthropic())

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        page = browser.new_page()
        results = run_chain(
            page, calls, safety=safety, evidence=evidence, enable_escalation=not args.no_escalation,
            repairer=repairer,
        )
        browser.close()

    for i, r in enumerate(results):
        print(f"call {i} ({calls[i][0].capability_id}): status={r.status} outputs={r.outputs} "
              f"outcome_id={r.outcome_id}")
        if r.failure_detail:
            print(f"  failure_detail: {r.failure_detail}")
        if r.repairs and r.escalated:
            print("  repairs not saved: a person finished this run by hand, so they weren't proven to work.")
        elif r.repairs and r.status == "success":
            candidate = apply_repairs(calls[i][0], r.repairs, run_id=run_id)
            path = save_candidate(candidate, ARTIFACTS)
            fixed = ", ".join(f"step {x.step_index}" for x in r.repairs)
            print(f"  repaired {fixed}. Saved version {candidate.version} for review: {path}\n"
                  f"  Approve it with: python -m src.repair.review --capability {candidate.capability_id}")

    evidence.finalize({"results": [r.model_dump() for r in results]})


if __name__ == "__main__":
    main()
