---
name: piloop-setup
description: Set up or re-configure a piloop autoresearch campaign in the current repo, from any harness with a shell (Claude Code, Codex, pi, Gemini CLI, Cursor). Use when the human asks to set up, start, bootstrap or change a piloop campaign, or to use piloop to improve something ("use piloop to make X faster"); do not use it in an agent that piloop launched (PILOOP_ACTOR is set).
---

# Set up a piloop campaign

You do the setup. The human answers an interview and logs in where a CLI needs a browser.

- Work in the repo of this session, or in the repo that the human names.
- Run every command yourself.
- After each step, report the result in one line.
- To try a bundled example, run `piloop init --example enwik8 <dir>` (or `titanic-tracks`). It registers the campaign, so
  skip steps 2 to 4: fit `[plugins.harness] use` in `<dir>/piloop.toml` to step 1, run `piloop init <dir>` again, and
  go on at step 5.

## 1. Check the machine

Run each check yourself:

- `piloop --help`. If piloop is missing, install it with
  `curl -fsSL https://raw.githubusercontent.com/hiloopai/piloop/main/install.sh | sh`, then retry.
- `git config user.email`. The baseline commit needs a git identity.
- `uv --version`.
- For each harness the human wants, check the version and the login:
  - Claude Code: `claude --version` and `claude auth status`.
  - Codex: `codex --version` and `codex login status`.
  - pi (opt-in): `pi --version`, and look at `~/.pi/agent/auth.json`.

Fix what you can. A broken environment is yours to debug: read the error, fix the cause, check again.
The only fixes you give to the human are logins: `claude auth login`, `codex login`, `pi` then `/login`.
Ask for all of them once, together.

## 2. Interview the human

The interview is a gate. Write no file before the human answers the interview or explicitly skips it.

1. Read the repo first: the README, the data layout, the training and evaluation scripts, `git log`, the dependency
   files.
2. Form a view of the problem. A Kaggle competition, an LLM eval, a latency benchmark and a research codebase need
   different questions.
3. Choose the questions for this problem and this person. The topics below are a checklist, not a script:
   - Skip what the repo already answers. Say what you read, so that the human can object.
   - Merge, reorder and add questions that fit the problem.
   - Stop when you have enough to write the brief.
   - Do not take answers from an example campaign. The blank template gives the shape, not the content.

Topics to cover:

- **Objective.** The one primary metric, its direction, and what "done" is (a target value, a leaderboard position, a
  deadline).
  - Several objectives for one artifact are *tracks* of one campaign, not several campaigns. An example is the
    accuracy and the serving cost of one model.
  - Each track has its own primary metric, a `margin` and an optional `floor` that bind the candidates of the other
    tracks.
  - A yardstick (a validation dataset, the speed of the evaluator) is never a track. It changes only through a new
    evaluator version that a human approves.
- **Measurement.** The evaluate command. How long one measurement takes. Is it deterministic (fixed seeds and
  splits)? How noisy is it between identical runs? Which split is the holdout? Is there a hidden test set?
- **Guardrails.** What must not regress (latency, model size, cost). Each one becomes one more `[[metrics]]` table,
  with its direction.
- **Editable surface and forbidden moves.** The files an implementer may change. The frozen files (data preparation, the
  evaluator, the tokenizer). Forbidden dependencies and techniques (no external data, no pretrained model X).
- **Hours and money.** Always ask the campaign's hours (suggest 6) and its cap in USD of model tokens.
- **Width.** Ask it in budget terms, and check that the machine fits it. Offer 2 (the default) or 10. A 6-hour
  compression benchmark on Codex measured (holdout score, median of 3):

  | Implementers | Score | Model USD per campaign |
  |---|---|---|
  | None: one plain Codex agent | .466 | 13.5 |
  | 1 | .461 | 13.5 |
  | 2 | .542 | 30 |
  | 10 | .660 | 133 |

  One run with 20 implementers scored .622, below 10. https://piloop.autoresearch.inc/guides/choose-a-setup has the
  rest of the measurements.
- **Prior art and beliefs.** What the human tried, what they believe works, what result would surprise them.
- **Harnesses and models.** Which ones are installed and logged in (from step 1), and which ones run implementers.
- **Escalation policy.** What the human wants to be asked about (a new dependency, data changes, a cost above X), and
  what implementers decide alone.

How to ask:

- Use the question tool of your harness when it has one (Claude Code: `AskUserQuestion`). pi has none built in, but
  an extension can add one.
- Ask one question, or a few related ones, per call. Never put the whole checklist in one form.
- Pre-fill the options from what the repo suggests. Put your best guess first. Allow a free-form answer.
- Without a question tool, ask the same questions in the chat, a few at a time.

Close the interview: read your understanding back in a few lines.
The human's confirmation is the contract for the rest of the setup.
When a later choice depends on an answer, quote that answer.

## 3. Write the files

Run `piloop init .`. When there is no `piloop.toml`, it writes `piloop.toml`, `brief.md` and an `evaluate.py` stub.

- It keeps existing files.
- It runs `git init` and commits when necessary.
- It stops while `evaluate.py` is the untouched stub.

Then edit the files. Put each answer in one place only.

### brief.md

- Fill the template's headings from the interview: the goal, how to work, the hard rules, the prior work.
- Write the rules to the implementer: "you may edit…", "never touch…". Every role reads it, so do not tell the
  reader that it is an implementer.
- The editable surface, the prior art and the escalation policy go only here. The budget, the harnesses and the
  guardrails go in `piloop.toml`.
- Keep it under 400 words (`[agents] brief_words`). `piloop init` and `piloop doctor` warn past it.
- Say that a scored version comes early and that the evaluator is the check. Write no rule that lets an implementer
  end without a scored version, and no gate before the first one.

### piloop.toml

Map each answer to its keys:

- `name`.
- **Objective and guardrails → `[[metrics]]`**, one table for each metric.
  - The objective: `role = "primary"`.
  - Each guardrail: `role = "guardrail"` with a `margin` and an optional hard `floor`. The `margin` is the regression
    from the baseline that the human accepts, in the units of the metric.
  - The daemon enforces margins and floors. Never write them only in `brief.md`.
  - A score that changes between identical runs: `[evaluator] noise_runs` (3 by default) evaluations confirm a
    candidate whose first score beats the best, so one lucky evaluation never makes the best. Prefer CPU time to
    wall-clock time, and put a `floor` only on a metric that load does not inflate.
- **Several tracks:**
  - Each primary metric names its `track`.
  - Each primary has a `margin`: how much worse than the baseline a candidate of another track may make it.
  - Each primary may have a `floor`: a value it never goes past. Only an edit to `piloop.toml` moves it.
  - A track may have a `[tracks.<name>]` table with an `addendum`: a brief file that a worker gets when it claims an
    idea of the track.
  - piloop refuses a `target` in `[plugins.stop_rule]` when there are several tracks.
- **Measurement → `evaluate`, `evaluate_timeout`.**
- **Width → `[plugins.role.implementer] max_concurrent`.** Keep `timeout` at 3600 unless evaluations are slow.
- **Refill and branching → `[plugins.work_policy] refill` and `[plugins.branch_policy]`.** Keep the defaults unless the
  human asks for one wave of runs (`refill = false`) or for runs spread over the best lines (`provider = "lines"`):
  https://piloop.autoresearch.inc/plugins/rules#work-policies.
- **Compute on other machines (a GPU box) → a pool in `config.toml`, and `piloop worker` there:**
  https://piloop.autoresearch.inc/guides/workers.
- **Prior art → `context`** (a top-level key). List the error analyses and evaluation reports of the repo (where the
  current system loses to a reference). `piloop history` lists them first.
- **Harnesses → `[plugins.harness] use`, and `model` in each `[plugins.harness.<name>]`.** Remove the harnesses that the human does
  not have. Add pi only on request: on a Claude subscription, Anthropic refuses pi unless extra usage is on.
- **`link`:** gitignored data or virtualenvs that the evaluate command needs inside a worktree.
- **Hours and money → `[plugins.stop_rule]` `max_hours` and `hold_at = { models_usd = <usd> }`**, with `"models"`
  in `[plugins.fact_source] use`. Add `target` when the human names one. Never write `[stop]`: piloop refuses it.
- **Money spent outside piloop (a GPU cloud, a paid API) → a `[plugins.fact_source.billing]` table with
  `provider = "command"`, `[plugins.fact_source.spend] facts = ["billing_usd"]`, and
  `[plugins.fact_source] use = ["campaign", "optimization", "billing", "spend"]`:**
  - `command` writes `{"metrics": {"billing_usd": <usd>}}` to `$PILOOP_RESULT_FILE`, as the evaluate command does;
    `metrics = ["billing_usd"]` names it. GPU hours or any other budget is one more name.
  - `spend` is the sum of the facts that `[plugins.fact_source.spend] facts` names. Add `"compute_usd"` and
    `"models_usd"` with the `leases` and `models` sources for piloop's own workers and tokens.
  - `notices = { billing_usd = [...] }` are thresholds that post a note.
  - `hold_at = { spend = <usd> }` in `[plugins.stop_rule]` is hard: at it the daemon stops launches. Never write the
    budget only in a brief.
  - Put the secrets of the command in the environment of the daemon, never in the repo.

The file lists every key. A key that is set shows its default, unless its comment says otherwise, and the optional keys
are comments. https://piloop.autoresearch.inc/reference/configuration documents every key, and
https://piloop.autoresearch.inc/concepts/roles documents the `[plugins.role.*]` tables.

### The evaluate command

Wire the existing measurement, or write `evaluate.py`. The contract:

- It runs from the repo root of a clean worktree.
- It appends one JSON line to `$PILOOP_RESULT_FILE`: `{"status": "ok", "score": <primary>, "direction": "<higher|lower>",
  "metrics": {"<guardrail or watch>": <number>}, "feedback": "<one line>"}`, plus `units` when a metric is a sum over
  units. A name that `piloop.toml` lacks is a crash. When the variable is unset (a human or an implementer runs it), it
  prints the line instead.
- The evaluator, not the brief, checks the ceremony (manifests, size caps, inputs) and says what failed in `feedback`.
- `status` is `crash` or `timeout` when the candidate failed, and `infra_error` for a fault that is not the candidate's
  (a rate limit, a missing input): piloop runs it again later and never scores on it. After `ok` it exits 0.
- A fast `[evaluator] dev` command lets implementers check a change themselves.
- It is deterministic: fixed seeds and splits.
- When an evaluation costs money, it reports `eval_cost_usd` as a watch metric, also when it fails.
- When the full panel is expensive, a `[[ladder]]` rung that it reports first can stop a bad commit early:
  https://piloop.autoresearch.inc/concepts/campaigns#the-evaluation-ladder
- In `brief.md`, tell implementers to compare a local check with the best's stored scores, not to measure the best
  again.

Audit the evaluator end to end before the launch: read it, and check its output on a sample of the baseline's units.
Run it once now. Compare the result line and the duration with what the human said about measurement.

Show both files to the human. Ask once more before you register.

## 4. Register

Run `piloop init .` again. It commits your edits, starts the daemon unless one runs, registers the campaign, and waits
while the daemon measures HEAD as the baseline. A baseline that fails to evaluate pauses the campaign, and `init` exits
with why. The daemon's log is at `$PILOOP_HOME/serve.log`. `piloop stop` stops the daemon, not the
campaign: the campaign stays active, and the next `piloop serve --detach` continues it.

Tell the human the baseline value in one line. A surprising value means that the evaluate command is wrong.

## 5. Start the backlog

The workers propose their own ideas, so the board may start empty. To start from the human's: add two or three with
them, `piloop idea add <name> '<title>' --hypothesis '…' --priority 1`.

## 6. Choose the orchestrator

While the campaign runs, someone must answer escalations and record decisions. That is you: follow the
`piloop-operate` skill and its loop on `piloop inbox wait`. Ask the human, in one question, whether to run the loop in
this session or in a background subagent that leaves this session free.

## Re-configure an existing campaign

1. Run the same interview, but pre-fill it from the current `brief.md` and `piloop.toml`, not from guesses. The first
   option you offer is always what the campaign says now.
2. Ask only about what the human wants to change.
3. Apply the change to both files and show them. Rewrite `brief.md` to its budget as a whole: never append a rule.
   Fold the change in, and drop what no longer holds.
4. Run `piloop init .` again. It reads the config again.

A changed evaluate command or metric set makes a new evaluator. Scores from the old evaluator are never compared with
scores from the new one.

## What happens next

- `piloop status` prints the best, the running agents, the last candidates and the items in the human's inbox.
- `piloop watch` shows the same, live, in the human's terminal.
- `piloop sql -` runs the SQL statement piped in from a quoted heredoc (`<<'EOF'`).
- Agents run as background processes. `piloop attach <agent_session_id>` prints the last lines that one wrote.
- Every commit that an implementer submits (`piloop submit`) becomes a candidate, and the daemon scores it into the
  campaign's pool. The best of the pool is the campaign's result.
- Escalations go to the human's inbox. The orchestrator (any harness that runs `piloop-operate` and wakes on
  `piloop inbox wait`) decides them, with the human when they are present. It records every decision that it takes
  for the human in the inbox.
