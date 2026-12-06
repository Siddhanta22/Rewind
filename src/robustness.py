"""Robustness benchmark: how much page change can a recorded workflow take?

    python -m src.robustness             # replay only, no API key
    python -m src.robustness --repair    # also with Claude self-repair

Replays the real request_loan artifact against a fake loan form modelled on
ParaBank's, first as recorded and then once per mutation: the kinds of
change a real app ships (renamed ids, new labels, extra markup, a second
button with the same name). The live ParaBank can't be edited, which is why
the form is served by Playwright instead.

A case only counts as survived if the form really received the right
values. The fake bank processes anything, like a lenient real one would,
so "success" alone can hide a run that typed the amount into the wrong box;
the page records what each real field held at submit time, and that is
compared with the inputs. Such runs are reported as silently wrong.
"""

import argparse
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import Browser, sync_playwright
from pydantic import BaseModel

from src.observability.logger import EvidenceLogger
from src.replay.engine import Repairer, replay
from src.safety.config import SafetyConfig
from src.schema import Artifact

ROOT = Path(__file__).resolve().parents[1]
PARAMS = {"loan_amount": "1000", "down_payment": "100", "from_account_id": "13344"}

# data-field marks each real field so the page knows which element is which
# however a mutation renames it; the script removes the marks on load, so
# neither replay nor Claude can use them as locators.
LOAN_PAGE = """<!DOCTYPE html>
<html><head><title>ParaBank | Loan Request</title></head><body>
<div id="leftPanel"><h2>Account Services</h2>
  <ul><li><a href="#">Open New Account</a></li><li><a href="#">Request Loan</a></li></ul></div>
<div id="rightPanel">
<div id="requestLoanForm">
<h1 class="title">Apply for a Loan</h1>
<form>
<table class="form2">
<tr><td align="right">Loan Amount: $</td><td><input id="amount" class="input" data-field="loan_amount"></td></tr>
<tr><td align="right">Down Payment: $</td><td><input id="downPayment" class="input" data-field="down_payment"></td></tr>
<tr><td align="right">From account #:</td><td><select id="fromAccountId" class="input" data-field="from_account_id">
  <option value="12345">12345</option><option value="13344">13344</option></select></td></tr>
<tr><td></td><td><input type="button" class="button" value="Apply Now" data-field="submit"></td></tr>
</table>
</form>
</div>
<div id="requestLoanResult" style="display:none">
<h1 class="title">Loan Request Processed</h1>
<p>Status: Approved</p>
<p>Your new account number: <a href="#">77777</a></p>
</div>
</div>
<script>
const fields = {};
for (const el of document.querySelectorAll('[data-field]')) {
  fields[el.dataset.field] = el;
  el.removeAttribute('data-field');
}
fields.submit.addEventListener('click', () => {
  window.submittedValues = {
    loan_amount: fields.loan_amount.value,
    down_payment: fields.down_payment.value,
    from_account_id: fields.from_account_id.value,
  };
  document.getElementById('requestLoanForm').style.display = 'none';
  document.getElementById('requestLoanResult').style.display = 'block';
});
</script>
</body></html>
"""

AMOUNT_ROW = ('<tr><td align="right">Loan Amount: $</td><td><input id="amount" class="input" '
              'data-field="loan_amount"></td></tr>')
DOWN_ROW = ('<tr><td align="right">Down Payment: $</td><td><input id="downPayment" class="input" '
            'data-field="down_payment"></td></tr>')
SUBMIT = '<input type="button" class="button" value="Apply Now" data-field="submit">'


class Mutation(BaseModel):
    description: str
    edits: list[tuple[str, str]]

    def apply(self, html: str) -> str:
        for old, new in self.edits:
            if old not in html:
                raise ValueError(f"mutation edit does not match the page: {old[:60]!r}")
            html = html.replace(old, new)
        return html


MUTATIONS: dict[str, Mutation] = {
    "rename_amount_id": Mutation(
        description="The amount box's id changes",
        edits=[('id="amount"', 'id="loanAmount"')]),
    "rename_all_ids": Mutation(
        description="Every field's id changes in a redesign",
        edits=[('id="amount"', 'id="loanAmount"'), ('id="downPayment"', 'id="downPaymentAmount"'),
               ('id="fromAccountId"', 'id="sourceAccount"')]),
    "ids_replaced_by_names": Mutation(
        description="Fields lose their ids and keep only name attributes",
        edits=[('id="amount"', 'name="amount"'), ('id="downPayment"', 'name="downPayment"'),
               ('id="fromAccountId"', 'name="fromAccountId"')]),
    "relabel_submit": Mutation(
        description="The submit button's label changes",
        edits=[('value="Apply Now"', 'value="Submit Application"')]),
    "submit_as_button_element": Mutation(
        description="The submit input becomes a <button> with the same label",
        edits=[(SUBMIT, '<button type="button" class="button" data-field="submit">Apply Now</button>')]),
    "wrapped_in_divs": Mutation(
        description="The form gets wrapped in new layout markup",
        edits=[("<form>", '<div class="card"><div class="card-body"><form>'),
               ("</form>", "</form></div></div>")]),
    "reordered_fields": Mutation(
        description="Down payment moves above the amount",
        edits=[(AMOUNT_ROW + "\n" + DOWN_ROW, DOWN_ROW + "\n" + AMOUNT_ROW)]),
    "extra_field": Mutation(
        description="A new optional field appears above the amount",
        edits=[(AMOUNT_ROW, '<tr><td align="right">Loan purpose:</td><td><input id="purpose" class="input">'
                            "</td></tr>\n" + AMOUNT_ROW)]),
    "promo_button_with_same_label": Mutation(
        description="A promo with its own 'Apply Now' button appears before the form",
        edits=[("<h2>Account Services</h2>",
                ('<h2>Account Services</h2><div class="promo">Credit card offer '
                 '<input type="button" value="Apply Now" onclick="window.promoClicked = 1"></div>'))]),
    "rename_and_relabel": Mutation(
        description="The amount id and the submit label both change",
        edits=[('id="amount"', 'id="loanAmount"'), ('value="Apply Now"', 'value="Submit Application"')]),
    "result_heading_changed": Mutation(
        description="The confirmation page's heading is reworded",
        edits=[("Loan Request Processed", "Loan Application Received")]),
}


class CaseResult(BaseModel):
    mutation: str
    description: str
    status: str
    correct: bool  # the form received exactly PARAMS
    failed_step: int | None = None
    repaired_steps: int = 0
    seconds: float


def run_benchmark(
    browser: Browser,
    artifact: Artifact,
    *,
    repairer: Repairer | None = None,
    only: list[str] | None = None,
    safety: SafetyConfig | None = None,
) -> list[CaseResult]:
    """One fresh browser context per case: "none" (the page as recorded),
    then each mutation. `only` picks cases by name."""
    safety = safety or SafetyConfig()
    cases = {"none": ("The page as recorded", LOAN_PAGE)}
    cases.update({name: (m.description, m.apply(LOAN_PAGE)) for name, m in MUTATIONS.items()})
    names = only or list(cases)
    with tempfile.TemporaryDirectory() as tmp:
        return [_run_case(browser, artifact, name, *cases[name], repairer, safety, Path(tmp)) for name in names]


def _run_case(browser: Browser, artifact: Artifact, name: str, description: str, html: str,
              repairer: Repairer | None, safety: SafetyConfig, evidence_root: Path) -> CaseResult:
    context = browser.new_context()
    page = context.new_page()
    page.route("**/requestloan.htm", lambda route: route.fulfill(content_type="text/html", body=html))
    evidence = EvidenceLogger(f"robustness_{name}", "replay", safety, evidence_root=evidence_root)
    start = time.perf_counter()
    try:
        result = replay(page, artifact, PARAMS, safety=safety, evidence=evidence, repairer=repairer)
        submitted = page.evaluate("window.submittedValues || null")
    finally:
        seconds = time.perf_counter() - start
        context.close()
    return CaseResult(
        mutation=name,
        description=description,
        status=result.status,
        correct=submitted == PARAMS,
        failed_step=result.failure_detail.step_index if result.failure_detail else None,
        repaired_steps=len(result.repairs),
        seconds=round(seconds, 2),
    )


def summarize(cases: list[CaseResult]) -> dict:
    return {
        "cases": len(cases),
        "survived": sum(c.status == "success" and c.correct for c in cases),
        "silently_wrong": sum(c.status == "success" and not c.correct for c in cases),
        "repaired_steps": sum(c.repaired_steps for c in cases),
    }


def _print_table(plain: list[CaseResult], repaired: list[CaseResult] | None) -> None:
    def cell(c: CaseResult) -> str:
        if c.status == "success":
            label = "ok" if c.correct else "WRONG VALUES"
            return f"{label} ({c.repaired_steps} repaired)" if c.repaired_steps else label
        return f"{c.status}" + (f" at step {c.failed_step}" if c.failed_step is not None else "")

    header = "| Change | Replay as recorded |" + (" With self-repair |" if repaired else "")
    print("\n" + header)
    print("|---|---|" + ("---|" if repaired else ""))
    for i, case in enumerate(plain):
        row = f"| {case.description} | {cell(case)} |"
        if repaired:
            row += f" {cell(repaired[i])} |"
        print(row)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Replay request_loan against changed versions of its page")
    parser.add_argument("--repair", action="store_true", help="also run with Claude self-repair (needs an API key)")
    parser.add_argument("--out", default=str(ROOT / "benchmarks" / "robustness.json"))
    args = parser.parse_args()

    artifact = Artifact.model_validate_json((ROOT / "artifacts" / "request_loan.json").read_text())
    repairer = None
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        plain = run_benchmark(browser, artifact)
        repaired = None
        if args.repair:
            import anthropic

            from src.repair.claude_repairer import ClaudeRepairer

            repairer = ClaudeRepairer(anthropic.Anthropic())
            repaired = run_benchmark(browser, artifact, repairer=repairer)
        browser.close()

    report: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "artifact": f"{artifact.capability_id} v{artifact.version}",
        "params": PARAMS,
        "replay": {"summary": summarize(plain), "cases": [c.model_dump() for c in plain]},
    }
    if repaired is not None and repairer is not None:
        report["self_repair"] = {
            "model": repairer.model,
            "summary": summarize(repaired),
            "api_calls": repairer.usage.api_calls,
            "input_tokens": repairer.usage.input_tokens,
            "output_tokens": repairer.usage.output_tokens,
            "cases": [c.model_dump() for c in repaired],
        }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    _print_table(plain, repaired)
    print(f"\nreplay as recorded: {summarize(plain)}")
    if repaired is not None:
        print(f"with self-repair:   {summarize(repaired)} using {repairer.usage.api_calls} API calls")
    print(f"saved: {args.out}")


if __name__ == "__main__":
    main()
