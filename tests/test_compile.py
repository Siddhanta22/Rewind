"""compile_artifact turns a successful recording's raw log into the artifact
replay follows. It must keep every real step, drop only corrected typing,
and must not bake the recording's example values into step text. No network
or API key needed."""

from src.discovery.compile import compile_artifact
from src.discovery.raw_log import RawActionLog, RawLogEntry
from src.discovery.task import DiscoveryInput, DiscoveryTask

TASK = DiscoveryTask(
    capability_id="demo",
    description="demo",
    target_url="https://parabank.parasoft.com/parabank/a.htm",
    goal_prompt="demo",
    inputs=[
        DiscoveryInput(name="loan_amount", value="1000", param_type="number"),
        DiscoveryInput(name="from_account_id", value="12345", param_type="string"),
    ],
)
FINISH = {"checkpoint_conditions": [{"kind": "text_present", "text": "Done", "description": "done"}]}


def _log(*actions):
    entries = []
    for i, (tool, args) in enumerate(actions, start=1):
        entries.append(
            RawLogEntry(index=i, tool=tool, args=args, reasoning=args.get("reasoning", ""), ok=True, observation="")
        )
    return RawActionLog(entries=entries)


def _steps(*actions):
    artifact = compile_artifact(_log(*actions), TASK, FINISH, run_id="r")
    return [(s.action, s.value or (s.locator.value if s.locator else None)) for s in artifact.steps]


def _go(url):
    return ("navigate", {"url": f"https://parabank.parasoft.com/parabank/{url}"})


def _click(selector):
    return ("click", {"strategy": "css", "value": selector})


def _fill(selector, text):
    return ("fill", {"strategy": "css", "value": selector, "text": text})


def test_two_page_visits_are_both_kept_in_order():
    assert _steps(_go("a.htm"), _click("#next"), _go("b.htm")) == [
        ("navigate", "https://parabank.parasoft.com/parabank/a.htm"),
        ("click", "#next"),
        ("navigate", "https://parabank.parasoft.com/parabank/b.htm"),
    ]


def test_the_same_button_pressed_on_two_pages_is_two_steps():
    assert _steps(_fill("#name", "x"), _click("#next"), _fill("#city", "y"), _click("#next")) == [
        ("fill", "x"),
        ("click", "#next"),
        ("fill", "y"),
        ("click", "#next"),
    ]


def test_corrected_typing_keeps_only_the_final_value():
    assert _steps(_fill("#amount", "100"), _fill("#amount", "1000"), _click("#apply")) == [
        ("fill", "{loan_amount}"),
        ("click", "#apply"),
    ]


def test_step_text_does_not_keep_the_recording_example_values():
    pick = (
        "select_option",
        {"strategy": "id_attribute", "value": "fromAccountId", "option": "12345",
         "reasoning": "Dropdown has id fromAccountId; select the specified account 12345"},
    )
    step = compile_artifact(_log(pick), TASK, FINISH, run_id="r").steps[0]
    assert step.value == "{from_account_id}"
    assert "12345" not in step.description and "12345" not in step.locator.reasoning
    assert "{from_account_id}" in step.description


def test_a_click_repeated_straight_away_is_one_step():
    # Claude pressed Apply Now again while the result was slow to render
    assert _steps(_fill("#amount", "1000"), _click("#apply"), _click("#apply")) == [
        ("fill", "{loan_amount}"),
        ("click", "#apply"),
    ]


def test_short_example_values_are_not_scrubbed_from_step_text():
    task = TASK.model_copy(update={"inputs": [DiscoveryInput(name="term", value="1", param_type="number")]})
    entry = _log(("click", {"strategy": "css", "value": "#go", "reasoning": "Click step 1 of the form"}))
    assert compile_artifact(entry, task, FINISH, run_id="r").steps[0].description == "Click step 1 of the form"


def _with_meta(entry_args, meta):
    log = _log(entry_args)
    log.entries[0].resolved_element_meta = meta
    return compile_artifact(log, TASK, FINISH, run_id="r").steps[0].locator


def test_a_fallback_is_only_built_from_an_id_or_name_that_is_unique():
    click = _click("#a")
    shared = {"tag": "INPUT", "id": None, "name": "kind", "unique_id": False, "unique_name": False}
    assert _with_meta(click, shared).fallback is None
    own = {**shared, "unique_name": True}
    assert _with_meta(click, own).fallback.value == 'input[name="kind"]'
