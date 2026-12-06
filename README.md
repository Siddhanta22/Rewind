# Rewind

Let an LLM work out a web app once, then let any agent replay that work without the LLM.

## What this is

Plenty of useful software only has a screen. A legacy admin console, an old servicing tool, a vendor portal: no API, no webhooks, just forms and buttons. If you want an AI agent to use one of those, the usual answer is to hand it a browser and let it figure the page out on every request. That works, but each call is slow, costs tokens, can go differently from one run to the next, and pushes whatever is on the screen (account numbers, balances) through a model.

Rewind takes the other route. Claude explores the app one time, and the successful run is saved as a typed recipe called an artifact. After that, a plain replay engine follows the recipe with different input values and no LLM at all. An MCP server then publishes each recipe as a tool, so an agent just calls `request_loan(...)` and never touches a browser.

I built and tested it against [ParaBank](https://parabank.parasoft.com), a banking demo app from Parasoft. ParaBank is a customer facing site, so inside it Rewind does what any logged in customer can do. The point is the technique, which doesn't care whether the screen belongs to a customer portal or an internal tool.

Three workflows are recorded so far: `login`, `request_loan` and `get_account_overview`.

## The idea, in two phases

**Recording (discovery).** An operator, not the agent, gives Claude a goal such as "submit a loan request" along with example values. Claude works through the page one action at a time. It looks at the page, picks one action, Playwright performs it, and the new page state goes back to Claude. When Claude decides the goal is met, it says so and describes what the final page showed. The whole run is then compiled into an artifact.

**Replay.** To run the workflow again, the replay engine loads the artifact, drops the real values into its placeholders, and has Playwright carry out each step. Nothing in this loop makes a decision. It checks the final page against what the recording expected, reads the outputs off the page, and returns a structured result.

So the thinking is paid for once. Recording is the slow, costly and flexible part. Replay is the fast, free and repeatable part.

Agents can only replay. They can't trigger a recording, which keeps costs predictable and means a person has looked at every workflow before it runs unattended.

## What each piece is for

| Piece | What it does here |
|---|---|
| Claude (Anthropic API) | The decision maker, during recording only. It reads the page, chooses the next action and says when the goal is reached. Each turn resends the conversation so far, so recording uses prompt caching to read the earlier turns cheaply instead of paying for them again. It plays no part in replay. |
| Playwright | Drives a real Chromium browser. It is Claude's eyes, because it turns each page into an accessibility tree (a short list of roles and names that works even on old markup with no test ids), and its hands, because it does the clicking, typing and dropdown picking. Replay uses it too, with nobody steering. |
| Pydantic | Defines the artifact as a typed, versioned schema, so a recording is data you can validate, diff and review, not a chat transcript. |
| Replay engine | Plain Python. It swaps placeholders for real values, finds each element using the locator saved at recording time (with a fallback), waits for the expected end state, reads the outputs and labels the result as success, known outcome or hard failure. |
| Self repair | Optional, terminal only. When a step's locator finds no element, or now finds several, one Claude call proposes a new locator for that step alone. The fix is saved as the next version of the artifact and only used for good once a person approves it. |
| MCP server | Turns each artifact into a tool an agent can call. It validates the arguments, applies the safety rules, runs the replay and sends back a small JSON reply. |
| Docker | Runs ParaBank locally, so tests don't depend on a public demo that wipes its own data. |

## How a call flows

```mermaid
flowchart LR
    subgraph record["Recording: once, by the operator"]
        goal["Goal and example values"] --> loop["Claude and Playwright explore the app"]
        loop --> compile["Compile the successful run"]
        compile --> artifact[("Artifact, JSON")]
    end
    subgraph run["Running: every time, no LLM"]
        agent["Agent calls a tool"] --> server["MCP server: validate and check safety rules"]
        server --> replay["Replay engine and Playwright"]
        replay --> result["success, known outcome or hard failure"]
    end
    artifact --> server
```

Here is one loan request followed all the way through:

1. You tell an MCP connected agent: "request a loan of 200 with 20 down from account 12900."
2. The agent already has the tool list, which the server built from the artifacts when the session started. It matches your sentence to `request_loan` and sends the tool name and the values. Matching is the agent's job. The server never sees your words.
3. The server checks that the tool exists, that the values have the right types and are not negative, and that the amount is under the approval limit.
4. It opens a headless browser and replays `login` with credentials from its own `.env`, then replays `request_loan`: type the amount, type the down payment, pick the account from the dropdown, click Apply Now.
5. It waits for the "Loan Request Processed" page, reads the status and the new account number off it, and replies with JSON.
6. The agent turns that reply into a sentence for you.

A denied loan comes back as a normal result with `status: Denied`, because the workflow worked and the answer was no. A hard failure is reserved for something actually breaking, like a missing button, and it names the step that failed.

## Results

Measured on `request_loan` with `python -m src.benchmark` on 2026-12-06, headless Chromium, `claude-sonnet-5`, anthropic SDK 2.17, Playwright 1.65, against a local ParaBank in Docker.

| | Discovery (LLM loop) | Replay (no LLM) |
|---|---|---|
| Runs | 3 | 20 |
| Success rate | 100% | 100% |
| Time for the loan step, median | 17.1 s (range 15.7 to 18.4) | 0.34 s (range 0.23 to 1.29) |
| Time including login, median | n/a | 0.71 s (p95 1.59) |
| LLM API calls per run | 6.7 | 0 |
| Input tokens per run | about 45,600, of which 36,700 read from cache | 0 |
| Output tokens per run | about 1,300 | 0 |
| Estimated cost per run | about $0.043 | $0 |

Replay is roughly 50 times faster for the same step. The zero is measured: the benchmark wraps the Anthropic client during replay and counts calls. Cost uses Claude Sonnet 5 list pricing of $2 per million input tokens and $10 per million output tokens, with cache reads at a tenth of that input price and cache writes at 1.25 times.

Prompt caching roughly halved the cost of a recording. Each turn resends the whole conversation so far, so recording now caches it and the next turn reads it back instead of paying full price. Before caching, the same benchmark measured about 34,100 input tokens and $0.08 per recording; now about 80% of the input is read from cache and a recording costs about $0.043, even though this run averaged slightly more calls.

Replay's tail is from a cold server: ParaBank had been restarted three minutes before. A second run of 20 replays straight after measured a 0.25 s median for the loan step (0.58 s with login), close to the 0.21 s measured earlier on a server that had been up longer.

The benchmark also caught a slowdown in my own code. Replay used to sleep for a fixed second after every step, which made the loan step take 3.7 s. Swapping that for a wait on the page state replay actually needs brought it down to a fraction of a second.

Take the numbers with some salt. Discovery was only run 3 times, and its time is mostly waiting on the model, which varies from day to day (12.5 s median in an earlier run), and a local instance has no network latency, which flatters replay more than discovery (discovery's time is mostly waiting on the model). An earlier run against the public demo site, over the internet and with the older 3-step loan workflow, measured 0.41 s against 13.1 s, about 32 times. Raw data is in [`benchmarks/results.json`](benchmarks/results.json).

## Robustness: what happens when the page changes

A recording is only useful while the page still looks like it did. To measure how much change `request_loan` can take, `python -m src.robustness` replays the real artifact against a copy of ParaBank's loan form, once as recorded and once for each of 11 changes a real app might ship. The live ParaBank can't be edited, which is why the form is a local copy. A case only counts if the form actually received the right values, not just if the page said "processed", so a run that typed the amount into the wrong box would show up as silently wrong.

| Change to the page | Replay as recorded | With self repair |
|---|---|---|
| None | ok | ok |
| The amount box's id changes | fails at step 1 | ok, 1 step repaired |
| Every field's id changes | fails at step 1 | ok, 3 repaired |
| Fields lose their ids, keep name attributes | fails at step 1 | ok, 3 repaired |
| The submit button's label changes | fails at step 4 | ok, 1 repaired |
| The submit input becomes a `<button>` | ok | ok |
| The form is wrapped in new layout markup | ok | ok |
| Down payment moves above the amount | ok | ok |
| A new optional field appears | ok | ok |
| The amount id and submit label both change | fails at step 1 | ok, 2 repaired |
| A promo with its own "Apply Now" button appears first | fails at step 4, nothing clicked | fails at step 4, repair rejected (see below) |
| The confirmation heading is reworded | fails | fails |
| **Survived** | **5 of 12** | **10 of 12**, none silently wrong |

Measured 2026-12-06 with `claude-sonnet-5` and anthropic SDK 2.17. Repair made 11 API calls, about 1,400 input and 350 output tokens each, so roughly $0.006 per call against about $0.043 to record the workflow again. A repaired case took 5 to 20 s depending on how many steps needed fixing: each repair is a 3 s wait before replay decides an element is gone, plus the Claude call. An earlier run of the same benchmark repaired the promo case too, for 11 of 12. Raw data is in [`benchmarks/robustness.json`](benchmarks/robustness.json).

The promo case is the subtle one. The saved locator, "the button named Apply Now", still finds a button, but now finds two, and the promo comes first. Replay used to press the first match, so it clicked the promo. Now a locator has to match exactly one visible element, during recording as well as replay, so two matches stops the step before anything is clicked and hands it to repair. Claude is told the locator matches two elements, not that it matches none, and usually anchors the button to the loan form's own table. When it was first told "no longer matches", it proposed another locator that still matched both, which the checks rejected.

This case is the least reliable one. Repair gets one Claude call, and the proposal is checked before it is used. In the benchmark run above, Claude proposed `tr:has-text("Apply Now") button`, but the real submit is an `<input>`, not a `<button>`, so the locator matched nothing. The check rejected it and the run stopped with nothing submitted. Run 5 more times on its own, the case was repaired 4 times, each with a locator scoped to the loan form, and failed safely once the same way. Counting the benchmark run, that is 4 repairs out of 6 attempts, and never a wrong click.

The one remaining failure is outside what repair is for: when the confirmation heading is reworded, every step works and only the final check fails. It fails loudly rather than reporting a false success, and needs a new recording.

How a repair is kept safe:

- It only runs when a step's locator doesn't point at exactly one visible element, never for a refused navigation, a wrong dropdown value or a failed final check.
- The proposed locator must match exactly one visible element, of a kind that fits the action (a text box for typing, a dropdown for picking, a button or link for clicking), that no other step already uses. Otherwise the step fails as it would have without repair.
- The submit a person approved is never repaired, because that would be a click nobody approved.
- A repair is recorded only once the repaired step has worked, and not at all if a person had to finish the run by hand.
- The artifact on disk doesn't change. The fix is saved as the next version in `artifacts/candidates/`, which the MCP server doesn't read, and `python -m src.repair.review` shows each changed step (old locator, new locator, Claude's reasoning) and asks. Approving keeps the old locator as the new one's fallback.

## Guardrails

These rules are enforced in the code that performs each action, not in anything the model is asked to remember, so they hold whether Claude or a saved artifact is the one asking.

**Where it can go.** An allowlist of domains, routes and action types. Any navigation that would leave the allowed site is refused, whether a step asked for it directly or a click on a link caused it.

**What it can do without asking.** Risky steps need approval when a parameter is over its limit. The limits live in `approval_thresholds` in `src/safety/config.py`, and the default is a `loan_amount` of 5000. In the terminal, the run stops on the pre filled form and waits for you: type `approve` to submit, or anything else to cancel, which ends the run with status `approval_denied`. If the form was edited during the pause it is not submitted. Where nobody can be asked, which means the MCP server or `--no-escalation`, the request is refused instead of run. A value that can't be read as a number counts as over the limit, and amounts below zero are rejected before anything runs.

**What it never writes down.** Passwords and other secrets are redacted from everything written to the run logs, which go to the git-ignored `runs/` folder. This exists because I once found a real password in six log files.

**Who holds the keys.** The login stays in the server's `.env`. The agent supplies only the workflow's own inputs and never sees a credential.

**When something breaks.** In the terminal, a stuck recording or a failed replay step pauses on the same live browser. You fix it by hand, press Enter, and the run picks up from there.

## Run it yourself

You need Python 3.10 or newer and Docker. An Anthropic API key is only needed if you want to record new workflows.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

Start ParaBank locally. The public demo wipes its database every so often, which deletes any account you register and makes runs flaky. The official image gives you a stable copy with a seeded user:

```bash
docker run -d --name parabank --platform linux/amd64 -p 8080:8080 parasoft/parabank
```

The first request builds the demo data, which can take a few minutes, especially on Apple Silicon where the image runs under emulation. Then create a `.env` file in the repo root (it's git-ignored):

```
ANTHROPIC_API_KEY=            # only for recording and the benchmark's discovery runs
PARABANK_BASE_URL=http://localhost:8080/parabank
PARABANK_USERNAME=john
PARABANK_PASSWORD=demo
PARABANK_ACCOUNT_ID=12345
```

To use the public demo instead, leave `PARABANK_BASE_URL` empty and register a throwaway account at `https://parabank.parasoft.com/parabank/register.htm`, with fake data only. Artifacts always store the public URL and get pointed at whichever instance you configured when they run, so the same files work with either.

**Replay a workflow from the terminal (no API key):**

```bash
python -m src.replay.run --capability get_account_overview

python -m src.replay.run --capability request_loan \
    --param loan_amount=100 --param down_payment=10 --param from_account_id=12345
```

Each command logs in with the `login` artifact and then runs the one you named in the same browser session. You get something like:

```
call 0 (login): status=success outputs={} outcome_id=None
call 1 (request_loan): status=success outputs={'status': 'Approved', 'new_account_number': '14121'} outcome_id=None
```

A missing or malformed `--param` is rejected before any browser opens.

Add `--repair` (needs the API key) to let Claude fix a step whose element has moved. A repaired run prints which steps it fixed and saves the next version for review:

```bash
python -m src.repair.review --capability request_loan
```

It shows each changed step and waits: type `approve` to use the new version from then on, or anything else to keep the current one. The window is visible by default so you can step in during a handoff. Add `--headless` to hide it, or `--no-escalation` to never pause for a person, which also means anything needing approval is refused.

**Record a new workflow (needs the API key, costs a few cents):** add a task to `src/discovery/tasks.py` with the goal, example inputs and, for outputs, where on the page to read them, then run:

```bash
python -m src.discovery.run --capability <name>
```

Claude explores the page, and on success the artifact is written to `artifacts/<name>.json`.

**Let an agent call it through MCP.** `src/mcp_server.py` publishes every artifact in `artifacts/` as a typed tool, so recording a workflow adds a tool with no server changes. To connect it to Claude Code, from the repo root:

```bash
claude mcp add rewind -- .venv/bin/python -m src.mcp_server
```

Then start a new session in that folder. The tool list loads when the session starts, so restart it after recording something new. Any other MCP client can run `python -m src.mcp_server` from the repo root over stdio. If Claude Code has the repo open it may run the terminal commands itself instead of using the tools, so ask it to "use the rewind tool", or open a session in an empty folder to see the MCP path on its own. A call that fails comes back with the failing step and what was expected, while the page text stays in local logs under `runs/` because it can contain customer data.

**Benchmarks and tests:**

```bash
python -m src.benchmark --discoveries 3 --replays 20
python -m src.robustness --repair      # leave out --repair to run with no API key
python -m pytest tests/ -q
```

The tests run against local pages and need no network or API key.

## Project layout

```
src/
  schema.py            the artifact schema: Artifact, Step, Locator, Condition, Extract
  discovery/           Claude loop, browser tools, task definitions, compile step
  replay/              locators, checkpoint, output extraction, validation, engine
  safety/              allowlist, approval rules, redaction
  repair/              self repair: the Claude repairer, versioning, the review command
  escalation/          human handoff
  observability/       run logs and screenshots
  config.py            which ParaBank instance to drive
  mcp_server.py        the MCP server
  benchmark.py         discovery against replay
  robustness.py        replay, with and without repair, against a changed page
artifacts/             recorded workflows, as JSON
benchmarks/            benchmark results
tests/                 unit tests
```

## Where it falls short

- It has only been tried on ParaBank, with three workflows, and ParaBank is a customer site. I haven't pointed it at anything internal.
- There is no retry. A transient failure, like a rate limit, is an immediate hard failure with diagnostics.
- The MCP server has no authentication and logs in as one shared user. That is fine for a local server on your own machine. A real deployment would need callers to identify themselves, a secrets manager instead of a `.env` file, and per user credentials only with consent.
- Through MCP there is no live approval. A risky request is refused, and nobody can approve it on the spot.
- Where an output sits on the page is written by hand as an `extract` rule (a regex or a table). Claude doesn't discover it, and `request_loan` still reads its outputs through a small code registry.
- Self repair only works in the terminal. Through MCP a changed page is still a hard failure naming the step, and an operator has to run the workflow with `--repair` and approve the fix.
- A locator that matches one element can still be the wrong one, if a change removes the right element and something else takes over its name. Replay only knows a locator stopped pointing at exactly one thing, not what that thing is for.
- The robustness benchmark uses a copy of the loan form with changes I chose. It shows the kinds of change repair handles, not how often real apps make them.
- `get_account_overview` returns every account, which is a large reply for a customer with many. There is no paging.
- Secrets are redacted by guessing from field names like `password`. The schema has no per field flag yet.

## Where it could go

- Retry with backoff for transient failures.
- A second repair attempt that tells Claude why its first proposal was rejected, for cases like the promo button where one call sometimes misses.
- CI on GitHub that starts the ParaBank container and runs the tests and a real replay.
- An approval queue for the MCP path, so a person can approve a held request instead of it being refused, plus an audit log of every tool call.
- Authentication on the server and per user credentials.
- Let the MCP server flag "element not found" failures so an agent can tell an operator a repair is needed.
- Having Claude propose the `extract` rules and moving `request_loan` off the code registry.
- Let recording reuse recordings. Recordings can already be chained at replay time (the MCP server runs `login` before every tool), but discovery can't use them: a new workflow that starts by logging in has Claude work the login out again. Giving Claude a tool per saved artifact would let it replay a known part instead of exploring it, making recording cheaper, and the new artifact could reference `login` rather than copy its steps, so a repair to one carries into the other.
- More workflows, starting with transfer funds, find transactions and bill pay, and a second app to show one recording approach working across different systems.
- A small web console for run history, screenshots and approvals.
