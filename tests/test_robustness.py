"""The robustness benchmark: replay the real request_loan artifact against a
fake loan form, once as recorded and once per page change, and record what
survived. Runs offline; the repairer here is a stand-in."""

import pytest
from playwright.sync_api import sync_playwright

from src.robustness import LOAN_PAGE, MUTATIONS, PARAMS, run_benchmark, summarize
from src.schema import Locator

from .test_safety_gate import LOAN


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


def _fixes_amount(value):
    def repairer(page, step):
        if step.index == 1:
            return Locator(strategy="id_attribute", value=value, reasoning="r")
        return None
    return repairer


def test_every_mutation_really_changes_the_page():
    for name, mutation in MUTATIONS.items():
        assert mutation.apply(LOAN_PAGE) != LOAN_PAGE, name


def test_the_unchanged_page_replays_correctly(browser):
    [case] = run_benchmark(browser, LOAN, only=["none"])
    assert (case.mutation, case.status, case.correct) == ("none", "success", True)


def test_a_renamed_field_fails_without_repair_and_survives_with_it(browser):
    [plain] = run_benchmark(browser, LOAN, only=["rename_amount_id"])
    [fixed] = run_benchmark(browser, LOAN, only=["rename_amount_id"], repairer=_fixes_amount("loanAmount"))
    assert (plain.status, plain.failed_step) == ("hard_failure", 1)
    assert (fixed.status, fixed.correct, fixed.repaired_steps) == ("success", True, 1)


def test_values_typed_into_the_wrong_boxes_are_not_counted_as_correct(browser):
    # After a redesign renames every field, a bad repair swaps the amount and
    # down payment boxes. Each guess is a unique, empty text box no other
    # step uses, so replay accepts both; the bank page still says
    # "processed", but the submitted values are wrong.
    swapped = {1: "downPaymentAmount", 2: "loanAmount", 3: "sourceAccount"}

    def repairer(page, step):
        return Locator(strategy="id_attribute", value=swapped[step.index], reasoning="r")

    [case] = run_benchmark(browser, LOAN, only=["rename_all_ids"], repairer=repairer)
    assert (case.status, case.repaired_steps) == ("success", 3)
    assert case.correct is False


def test_summary_counts_survivors_by_correctness_not_status(browser):
    cases = run_benchmark(browser, LOAN, only=["none", "rename_amount_id"])
    assert summarize(cases) == {"cases": 2, "survived": 1, "silently_wrong": 0, "repaired_steps": 0}
    assert PARAMS["loan_amount"]  # the benchmark's fixed inputs are exposed for the report
