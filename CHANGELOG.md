# Changelog

All notable changes to piloop are in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and piloop follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, a minor release may contain breaking changes.
A deprecated configuration key shows a warning for at least one minor release before it is removed.

## [0.9.0](https://github.com/hiloopai/piloop/compare/v0.8.0...v0.9.0) - 2026-12-02

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.8.0 or newer only. A 0.7 database upgrades through 0.8 first.

### Added

- A run claims any number of ideas: `piloop idea claim` and `piloop idea propose` run as often as its implementer
  wants, and `piloop submit --idea <id>` names the claim that a version is for, by default the run's newest. The table
  `submissions` holds each submission, and `candidates.idea_id` names the claim that a candidate was made for.
- `persistent = true` on a role that does runs keeps each implementer working until its `timeout`: it picks its own
  work, and the next run of its slot starts from the best. It is off by default.
- A liveness policy ends a stuck agent: `[plugins.liveness]`, by default `probes` (`start_within`, `quiet_for`,
  `escalate_at`). The run of an agent that it ended ends `stalled`, which is not an attempt, and its ideas go back to
  `open` with a note.
- The best rule can be any program that the campaign supplies: `[plugins.best_rule] provider = "command"`, with
  `command`, `timeout` and an optional `version`. piloop writes the case as JSON to `$PILOOP_CASE_FILE`, and the program
  answers keep or refuse, with a reason, on `$PILOOP_RESULT_FILE`. With `ask = "every"`, piloop asks it about every
  ready candidate, not only one that beats the best. The table `judgements` stores each answer of the rule.
- `[plugins.work_policy]` says how many fresh runs each role starts: `slots`, the default, fills every free slot, and
  `refill = false` runs each slot once. `[plugins.branch_policy]` says where each fresh run starts: `incumbent`, the
  default, from the best, and `lines` from the `width` best lines in turn.
- A new best says how much it beat the best that it replaced, and whether the noise of the best's evaluations can
  explain the gain: the worker hears it, the history shows it, and `candidate.scored` carries it (`previous_best`,
  `previous_delta`, `previous_within`).
- `piloop status` shows the daemon loop's last turn, and warns about a silent loop or worker.
- `[daemon] busy_retry` (2 s): how soon a job of the daemon's loop that found the database locked runs again.

### Changed

- **Breaking:** The worker protocol changes from 18 to 19. The machine that runs an evaluation puts its per-unit
  results into the CAS and sends their CID, so applying its report writes no blob under the write lock. A server and
  every remote `piloop worker` must run the same release: a mismatch is refused with HTTP 426. Plugin API: `Site` has
  `cas`, and `Sample.units` holds a `BlobAddress` or None.
- **Breaking:** `run_claims` replaces `runs.idea_id` and `runs.attempt`, and the upgrade moves each run's claim there.
  A query that joined a run to its idea joins its claims. Each claim settles on its own: its idea is `done` once a
  submission for it has a score, whatever the run's end. Plugin API: `CampaignType.settle(s, claim, end, submissions)`
  settles one claim, in place of `settle(s, run, end, last)`.
- **Breaking:** The daemon ends an agent that does not run within 15 minutes of a worker taking its job, or whose
  session writes nothing for 20 minutes, where 0.8 let it run until its `timeout`. A long tool call writes nothing until
  it returns: set `[plugins.liveness] quiet_for` above the longest one. `runs.end` has the new value `stalled`.
- The best of a track is the last candidate that the best rule kept, in the order in which the candidates became ready.
  With the default rule, the best stays the same, but on an exact tie of the mean, where the candidate that became ready
  first wins. A plugin's best rule defines `judge(case) -> Keep | Refuse | Unanswered`, and `Case` has the track, every
  metric, the best that the candidate would replace (`incumbent`), the parent and every sample.
- Spend limits see the tokens of running agents as they spend them, so `max_tokens` and `hold_at` no longer wait for
  an agent's end. A stop limit stops a held campaign, and a hold stops launches but not the scoring of what was
  submitted.
- `piloop sql` writes `terms`, `repo_transfers`, `workspace_snapshots` and `job_files`, which 0.8.0 protected. Only
  `tokens` and `migrations` stay protected.
- A key that 0.8.0 removed fails as an unknown key of its file, without the line that named the release.

### Deprecated

- A best rule that defines `refuse(case)` and not `judge(case)` works, with a `PiloopDeprecationWarning`, until
  0.10.0.
- An evaluation report that a 0.8 worker spooled with inline per-unit results is accepted until 0.10.0.

### Fixed

- No run starts from a best that the best rule is about to replace: the queue waits for the rule's answer.
- Queued implementers no longer count against the harness cap that they wait for, so they launch up to it.
- A run that reaches its timeout after it submitted ends `finished`, not `timed_out`, and its idea is done once a
  submission scores, instead of going back to `open`.
- With `[evaluator] sealed`, the sealed split scores the baseline alongside its visible evaluations. Before, it scored
  the baseline only after a candidate beat it, and refused every candidate until then.
- A fact source counts only the readings of its own command, so a changed command reads at once.
- A report writes no file and no blob under the write lock, and a job's files leave out every checkout under its
  place. A job of the daemon's loop that finds the database locked runs again instead of ending the daemon, and a
  daemon whose loop fails exits at once, so a service manager starts it again.
- `piloop init` refuses a role's prompt or addendum, or a track's addendum, that is not a readable file. A launch that
  fails before its job trips the startup breaker, and the daemon ends a queued run that no agent works on.
- A wind-down pass no longer fails when an implementer starts running during it.
- Under `bucket`, a daemon releases the home only once the replica holds its last write.

## [0.8.0](https://github.com/hiloopai/piloop/compare/v0.7.0...v0.8.0) - 2026-11-13

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.7.0 or newer only. A 0.6 database upgrades through 0.7 first.

### Added

- The daemon scales to hundreds of agents on one home. `[daemon] api_processes` serves the API from processes beside
  the daemon, on its sockets. Its default, `auto`, starts half the cores, up to 8, on Linux, and none elsewhere.
  `api_start`, `api_respawn` and `api_respawns` bound their start and their restarts.
- The `accumulating` campaign type, for work that adds up, such as proofs of separate lemmas: set
  `type = "accumulating"` in `piloop.toml`. Each accepted submission merges into a trunk that every new run starts
  from. Only the merge is measured, and a conflict is refused with the trunk's revision to merge. `type` defaults to
  `optimization`, which keeps the best version as before.
- Team tables. `piloop sql` attaches a schema `team` for each campaign, where agents create, alter and drop tables,
  indexes and views of their own. `[sql] statement_seconds` (5) and `team_mb` (256) bound each statement and the file.
- Several orchestrators on one campaign: `piloop orchestrate <seat> -- <command>` runs each with its own inbox and
  wait cursor, and `piloop message --seat <n>` reaches one. The first answer to an escalation settles it for all.
- A `leader` capability: one daemon writes a home at a time across hosts. `local`, the default, is the one-host lock of
  before. `bucket` keeps the home's term in an S3 object, replicates the database with Litestream (0.5) and restores
  it on the next host. A standby forwards each request to the holder (`[daemon] advertise_url`, `forward_refresh`,
  `forward_connect`), `piloop cas serve` on a standby forwards to the holder's CAS server, and `GET /v1/ready` says
  whether a daemon is the holder or a standby. Under `bucket`, a campaign with a checkout of its own and a CAS that
  only one host reaches are refused.
- A failure of the evaluation's infrastructure counts per task: commit a one-line `TASK` file with each submission, and
  `stop_after_tries` failures in a row hold only that task's evaluations; `piloop candidate remeasure` releases them.
  `TASKS.txt` lists a campaign's tasks, and a fact source may report `available_eval_images`: the campaign pauses when
  no task or no image is left.
- `[daemon] token_trust` (10 s): how long a server trusts a token that it verified. A revoke through the server's own
  API stops a token at once.
- `[plugins.executor] relayed_calls` (8): how many calls of agents on other machines the server runs at once.
  `slack_seconds` (60): how long a heartbeat that changes nothing leaves the worker's row unwritten.
- `[daemon] agent_reread` (60 s): how often the daemon reads an agent's row again while it waits for its end.
- Each write span (`piloop.db.write`) names its writer: the request's route, the loop's consumer or the thread.

### Changed

- **Breaking:** Submissions without a `TASK` file share one count of infrastructure failures, and at
  `stop_after_tries` the campaign pauses, not only its measurements. `piloop resume` starts it again.
- **Breaking:** `piloop sql` interrupts a statement that runs longer than `[sql] statement_seconds`, 5 s by default.
- **Breaking:** Plugin API. A provider's routes come from `Serves.routes(host) -> Routes`, built in each process that
  serves the API: `Contribution.router` and `Executor.configure` are gone, and `LineageProvider.routes` replaces its
  `contribution`. A network binds with `Network.bind()` and serves with `Network.listener(sock)`. A VCS provider
  implements `Repository.merge`, and a CAS provider may say `shared()`.
- A measurement's per-unit results live in the CAS, not in `<home>/units`, and the server's owner id lives in the
  database, not in `<home>/owner`. The upgrade copies both, and leaves the old files, which nothing reads.
- An id that leaves the database is never used again (`AUTOINCREMENT` on events, comments, runs, candidates, ideas and
  measurements). The upgrade rebuilds those tables.
- Faster under load. A long-poll wakes only for the events of its topics, and the inbox long-polls that one change
  wakes share one read of it. A worker's idle poll, a heartbeat or an acquire that changes nothing takes no write lock,
  and a queued lease wakes one worker that can run it. On Linux, each relayed call is a process forked from one warm
  template, and loads no web server. In load tests at 100 agents, each step measured against the one before, an
  agent's call p95 went from 9.0 s to 0.6 s, and `GET /v1/status` p95 from 20 s to 0.3 s.
- `piloop stop` revokes the leases of live agents on other machines, and the shutdown's waits share one 20 s deadline.
- After a restore, `GET /v1/inbox/news` answers 409 `cursor_ahead` to a cursor past the feed, as `/v1/events` does.
- The daemon raises its soft open-file limit to the hard limit at start, and logs both.
- The WAL file is truncated to 64 MiB each time a checkpoint resets it.

### Removed

- **Breaking:** The keys that 0.7 bridged with a warning until 0.8.0 now fail: `[evaluator] scoring`,
  `[plugins.memory]`, the `lessons` section and `[agents] wake_budget` of `config.toml`. One line names each key, its
  line and what to do. The database's copies need nothing.

### Fixed

- A `config.toml` that does not load, or a `PILOOP_*` variable, ends a command with one message that names each bad
  key, not a traceback, and `piloop --version` still answers.
- A resent acquire renews a due lease, and a restarted worker's register renews each live lease that it returns, so a
  lease no longer expires under the job that the worker then starts.
- The server's keep-alive outlasts the client's, so a connection is never closed under a request that reuses it. A
  client that disconnects logs one line, not a traceback.
- The database setup creates SQLite's statistics table, so a concurrent insert no longer fails with
  `no such table: comments`.

## [0.7.0](https://github.com/hiloopai/piloop/compare/v0.6.0...v0.7.0) - 2026-11-09

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.6.0 or newer only. A 0.5 database upgrades through 0.6 first.

### Added

- A docs page, [Choose a setup](https://piloop.autoresearch.inc/guides/choose-a-setup): how many implementers, how many
  hours and how much money, from what we measured.
- `[agents] startup_turns`, 3 by default: an agent whose harness counted more turns than that worked, however soon it
  ended.
- A pause records its owner (`campaigns.paused_by`), and `piloop resume` and `piloop status` say whose pause it is.
- `agent_sessions.deadline`: when its timeout ends an agent, stored at its launch.

### Changed

- **Breaking:** Each party acknowledges an inbox item for itself: the people, the orchestrator and each role. The
  table `acks` replaces `comments.acked_at` and `acked_by`, and an inbox item and a comment in the API show `acks`. An
  answer takes an item out of every inbox, and an escalation takes one answer: a second one is refused, with the
  first.
- **Breaking:** The result line of the evaluate command must carry `status`. A full-panel line without it is a bad
  result, which is a crash.
- **Breaking:** New CHECKs refuse a `piloop sql` write that leaves a campaign, an agent session or an evaluation in an
  impossible state. The upgrade repairs the rows that an earlier write broke, and logs how many.
- The upgrade rewrites each stored copy of a `piloop.toml`: it takes out the keys that 0.6 deprecated, and a campaign
  that scored at run end scores what its implementers submit.
- A cancel stands under the evaluator that it cancelled until someone asks again, and keeps the candidate's origin:
  `piloop eval cancel` no longer makes a run's candidate `skipped`. The upgrade gives each candidate that 0.6.0 skipped
  for a cancel its origin back.
- `piloop candidate remeasure` gets the evaluations that it asks for. An evaluation that ran when you asked, or
  `piloop measurement add`, no longer ends the request.

### Deprecated

These still load, with a warning, until 0.8.0, and do nothing:

- `[evaluator] scoring`. piloop scores only what an implementer submits.
- `[plugins.memory]`, the `lessons` section and `[agents] wake_budget` of `config.toml`.

### Removed

- **Breaking:** The built-in orchestrator role, with its `news` and `run_failed` triggers, the `incidents`, `reported`
  and `research_commands` sections, `[evaluation] wake_after_tries` and `[plugins.escalation] grace`. Every
  escalation reaches your notifiers at once, and the coding agent that you talk to is the orchestrator, with the
  `piloop-operate` skill.
- **Breaking:** Research memory: the lessons, the documents and the orchestrator's journal, `piloop wake`,
  `piloop journal`, the memory capability and the SQL function `blake3()`. The upgrade drops the `lessons`,
  `documents` and `journal` tables with their rows; the backup that it writes first keeps them.
- **Breaking:** Run-end scoring (`scoring = "run_end"`). A version of a run that its implementer does not submit is
  `skipped`, never measured. piloop no longer reads the `Piloop-Eval: skip` and `Piloop-Note` trailers.
- **Breaking:** Every form that 0.6 bridged with a warning until 0.7.0. The keys of 0.6's removed roles, triggers and
  sections, `[plugins.verdict_rule]`, a role's `follow_head` and `finding_grace`, a metric's `repeats`, the section
  `judging`, `[tracks.<name>] share`, and `[agents] relay_wait` and `relay_deadline` of `config.toml` now fail as
  unknown keys. `piloop submit --wait`, the API's `acked_at` and `acked_by`, and `Surface.SWEEP` are gone.

### Fixed

- A campaign's status has one writer, and one rule says when a stop is due. `piloop init` reopens a stopped campaign
  only when `piloop campaign reopen` would, and says why when it does not. Every limit counts from the same reopen. A
  paused campaign past its limit cuts no agent short.
- A submit that the executor refuses no longer wedges a candidate's measurements: its request retries after its
  backoff. A cancel stands even when the worker that ran the evaluation is lost.
- A crash before the first rung counts, so such a baseline is not due for ever. A crashed sealed evaluation no longer
  starves the candidates behind it.
- A cancelled confirmation or sealed evaluation no longer runs again on the next pass, and a cancel of the best's
  remeasure no longer takes it out of the pool.
- A request that waits to retry after an infra error no longer reads a later infra error as a cancel. A full disk
  while piloop stores a campaign's linked inputs is an infra error, not the candidate's crash.
- An agent session's state has one writer, and its first end stands. A stop or a cancel ends a starting agent at
  once, and the id of a deleted agent session is never used again.
- The wrap-up message and the stop's cut read the agent's stored deadline, so a rule change after the launch no longer
  moves one away from the other. An agent's token ends with its session.
- An implementer that worked and gave up within `startup_seconds` is an attempt, not `never_worked`, and the startup
  breaker no longer counts it.
- A relayed call says only what is known: it did not run, it ran, or it may have run. `piloop submit --help` on a
  worker elsewhere prints the help and submits nothing.
- A child process that exits while piloop asks whether it runs is reaped, so an agent whose process exited then keeps
  its exit code.
- Of two acks that race, one wins, and the other says who acknowledged the item. A person's "seen" no longer hides an
  unanswered escalation from the orchestrator.
- The briefs of the bundled examples say that only a commit submitted with `piloop submit` is scored.

## [0.6.0](https://github.com/hiloopai/piloop/compare/v0.5.0...v0.6.0) - 2026-11-07

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.5.0 or newer only. A 0.4 database upgrades through 0.5 first.

### Added

- The pool. piloop scores every candidate into the campaign's pool, and the best is the confirmed candidate with the
  best mean that the best rule allows (`[plugins.best_rule]`, `baseline` by default). A run starts from the best, or
  from any candidate with `--base`.
- Implementers submit. `piloop submit` scores a version while the run works and returns at once. Where it stands
  reaches the implementer as a message. A run may submit any number of versions; `[evaluator] submissions` sets a cap.
- `[evaluator] noise_runs`, 3 by default, evaluates the baseline and each candidate whose first score beats the best 3
  times. `[evaluator] sealed` scores each confirmed candidate on data outside the repo, and the best must beat the
  baseline there.
- The evaluate command reports a `status`: `ok` with a `score`, `crash` with `feedback`, or `infra_error`, which
  records no score and runs again later. An evaluation that fails for the machine stops after `[evaluation]
  stop_after_tries` tries in a row, 3 by default, pauses the campaign's measurements and escalates.
  `wake_after_tries` tells the orchestrator of the retries before that.
- The board. An idea is `open`, `claimed`, `done` or `dropped`. Each free slot gets a fresh run, and its implementer
  claims an open idea (`piloop idea claim`) or proposes its own (`piloop idea propose`).
- `continuity = "resume"` on a role that does runs: each implementer continues the session of the role's last one.
- A notifier sends only the items as urgent as its `max_priority`: 0 and 1 by default.
- A `daytona` provisioner starts and stops worker sandboxes.
- A `kubernetes` provisioner runs each worker as a Kubernetes Job, queued by Kueue when `queue` is set and dispatched
  by MultiKueue when `managed_by` is set.
- `serve.log` shows when the Slack socket opens and each time it reconnects.
- The setup skill asks for the hours, a USD cap and the number of implementers. The piloop-review skill answers six
  fixed questions, each with the command behind its number.

### Changed

- **Breaking:** Two implementers by default, an hour each: `[plugins.role.implementer] max_concurrent` defaults to 2,
  not 4, and `timeout` to 3600 seconds, not 1800.
- **Breaking:** Claude Code and Codex are the default harnesses: `[plugins.harness] use` defaults to
  `["claude", "codex"]`, not `["pi"]`. pi is opt-in: set `use = ["pi"]` to keep it.
- **Breaking:** A new campaign scores what its implementers submit (`scoring = "submit"`, `noise_runs = 3`). A
  campaign that 0.5 made keeps 0.5's values until `piloop campaign sync`.
- **Breaking:** A candidate gets no verdict. There is no head, no bar, no trunk and no rebase. The facts, the API
  fields and the events of verdicts and heads are renamed or retired: `head` is `best`, `keeps` is `new_bests`.
- **Breaking:** The upgrade renames the status of each idea: `seed`, `proposed` and `ready` are `open`, `scheduled` is
  `claimed`, `parked` and `rejected` are `dropped`. `piloop idea seed`, `develop` and `base`, `supersedes` links and
  families are removed.
- **Breaking:** An implementer's clean exit ends its run: `finished` when it submitted, `gave_up` otherwise. A worker
  reports in a `note`, and only a `message` reaches a running agent. An escalation holds no run.
- **Breaking:** The orchestrator wakes only for a decision (`news`) and for a failed run (`run_failed`). With the
  orchestrator off, an agent's escalation reaches your notifiers at once. Only a stop rule or a person stops a
  campaign.
- **Breaking:** A plugin's role is a subclass of `ImplementerRole` or of `StartsItsAgents`. `SweepRole`, `Sweep`,
  `Files`, `VerdictRule` and the other verdict types are removed from `piloop.capabilities`.
- **Breaking:** An agent whose job did not start, or that ended within `startup_seconds` and left nothing, ends
  `never_worked`, not `exited` or `killed`, and its run frees its slot instead of waiting. The upgrade rebuilds
  `agent_sessions`; rows that ended before it keep their state.
- An implementer puts what a run can make again in `scratch/` in its checkout. It is in no version, and piloop deletes
  it when the run ends.
- `piloop eval cancel` records no measurement.
- The implementer's brief is shorter: 527 words, not 935.
- The CLI reference is generated from each command's help.

### Deprecated

These still load, with a warning, until 0.7.0:

- The keys of the removed roles, triggers and sections below. They do nothing.
- `[evaluator] scoring = "run_end"`, and a result line without `status`, which reads as `ok`.
- A role's `finding_grace`: write `end_grace`.
- `[plugins.verdict_rule]`, `[[metrics]] repeats`, a role's `follow_head` and `[tracks.<name>] share`. The section
  `judging` is `scoring`.
- `piloop submit --wait`, and `[agents] relay_wait` and `relay_deadline` of `config.toml`.
- The orchestrator's other triggers, `[plugins.trigger.news] routine_every`, and its `files`, `plan_words` and
  `max_ideas`.
- `Surface.SWEEP`: a plugin writes `Surface.ORCHESTRATOR`.

### Removed

- **Breaking:** The scout, research and watchdog roles, and sweeps of your own: the orchestrator is the one role that
  does no runs. Their sessions and tables stay readable.
- **Breaking:** Every trigger but the orchestrator's `news` and `run_failed`, and the `[plugins.trigger.<name>]`
  tables.
- **Breaking:** Seeds, ideas that implementers file for other runs, and the rules that gave ideas to runs (`takes`,
  `explore_every`, `recovery_requeues`, `idle_alert`).
- **Breaking:** The closing review at the stop, the `## Yield` and `idle_queue` sections, and the route
  `GET /v1/submissions/{candidate}`.
- **Breaking:** Every form that 0.5 bridged with a warning until 0.6.0: `[daemon] startup_relaunches` and
  `[agents] finding_grace` and `wrap_up_lead` of `config.toml` and their variables, `[agents] finding_grace` of
  `piloop.toml` and its variable, a job that piloop 0.4 queued, and the notifiers of `config.toml` for a campaign that
  0.4 stored.

### Fixed

- An evaluation that waits under a retired evaluator moves to the current one, and `piloop eval queue` names each
  evaluation's evaluator.
- A large workspace merge, a racing prune and a late report at a stop no longer lose runs or work.
- A database checkout waits out a disk stall instead of failing the runs, the evaluations and the daemon. No request or
  thread holds two database connections.
- No run starts within its wrap-up lead of the campaign's stop, and a run that the stop cuts short is no attempt.
- A message to a running agent whose harness reads messages only between turns is refused, never queued. Every piloop
  call of an agent first prints the messages that wait for it, so a Codex worker hears its scores.
- A worker elsewhere takes the candidates submitted since its agent's checkout was made, and a worker heard again
  after a silence wakes the evaluations that wait for its slots. A worker that a drain deleted is dismissed, not
  answered 500.
- Staging an agent's workspace files closes each temporary file's descriptor.
- `piloop idea claim` prints the idea's hypothesis and plan.
- A relayed call or Codex's `mcp list` that times out ends every process it started, not only its direct child.
- A worker elsewhere whose report fails keeps its other jobs, and a slot frees as soon as nothing holds its lease. A
  report that the server refuses `[plugins.executor] report_tries` times, 30 by default, ends its job as a crash.
- A run closes once, and its first end stands: a run that a stop closed never starts. `run_failed` also wakes the
  orchestrator for a run whose worker was lost or that went stale.
- A stopped evaluation's group dies with its command, so a process that ignored or missed the SIGTERM does not run
  on.
- On macOS, a process that exits while piloop reads the process table no longer stops piloop ending an agent.
- A second `piloop worker` on a home is refused, instead of taking the first one's agents' calls. A daemon never
  migrates the database under another one, and `piloop restart` and `piloop upgrade` keep the daemon's lock.
- A lease that ended never moves again, and every move of a lease is an event. The upgrade adds CHECKs on
  `leases`, so a `piloop sql` write that leaves a lease without its worker or its times is refused.

## [0.5.0](https://github.com/hiloopai/piloop/compare/v0.4.0...v0.5.0) - 2026-10-29

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.4.0 or newer only. A 0.3 database upgrades through 0.4 first. Upgrade
`piloop worker` on every machine with the server: the worker protocol is 17, and the server refuses another.

### Added

- Escalations are a plugin. An agent files one with `piloop escalate` and a typed form: one ask in plain words, a short
  why, options with their results, and the details. A human answers it with `piloop inbox choose`, or with a button
  in Slack, signed as the person who clicks.
- A campaign picks its notifiers and their secrets in `piloop.toml`, over the defaults of `config.toml`. One
  `slack_app` socket serves each app token.
- A `docker` runtime runs each agent in a container that sees only its own files and the hosts that you allow.
- Plugins declare the kinds that events and comments point at (`target_kinds`) and their own kinds of comments
  (`comment_kinds`).
- A package adds a kind of job: a lease names its job by kind, and a pool has `slots` for each kind.
- Launch fairness and harness choice are capabilities: `launch_policy` and `harness_choice`.
- Plugins add to or replace the orchestrator skills.
- `piloop doctor` runs the checks of each provider in use.
- A brief's context is a section, and each role sets its first message.

### Changed

- **Breaking:** An agent session works on a subject (`agent_sessions.subject_kind`, `subject_id`) in place of
  `run_id`. `agent_session.identified` carries `subject`, `groups` and `parent`, and `anomaly.startup` carries
  `subject`. The upgrade rewrites the stored events.
- **Breaking:** The worker protocol is 17: upgrade every worker with the server.
- **Breaking:** `evaluations` of a pool is `slots = { evaluation = n }`.
- **Breaking:** A campaign's notifiers are its own. A notifier plugin's `send`, `Inbound` and `Listens` change.
- **Breaking:** `comments.kind` and the target kinds are foreign keys, and the upgrade rebuilds `events` and
  `comments` once.
- **Breaking:** The state of a campaign has no `tokens`: read the `tokens` fact.
- **Breaking:** `startup_relaunches`, `finding_grace` and `wrap_up_lead` are keys of the implementer role.
  `startup_breaker` and `startup_window` are keys of `[plugins.launch_policy]`.
- **Breaking:** An agent's escalation without a form is refused: file it with `piloop escalate`.
- **Breaking:** The plugin API for executors and vcs: `submit(Job)`, `Capacity(agents, slots)`, `JobKey(kind, id)`,
  `Repository.capture(..., by, ...)` and `Repository.keep(revision, Pin)`.
- **Breaking:** A role's `sections` list shows the context only where it names `context`.

### Deprecated

These still load until 0.6.0:

- A job that piloop 0.4 queued, which names its run by id: an agent of 0.4 that runs at the upgrade keeps its run.
- `[daemon] startup_relaunches` and `[agents] finding_grace` and `wrap_up_lead`: write them in
  `[plugins.role.implementer]`.
- The notifiers of `config.toml` for a campaign that 0.4 stored, until its next `piloop init`.

### Removed

- Every form that 0.4 bridged with a warning until 0.5.0:
  - the 0.3 tables and lists of `piloop.toml`: `[harness.<name>]`, `[roles.<name>]`, `harnesses`, `runtime`,
    `[model]`, `[max_concurrent]`, `[mcp.<name>]`, inline triggers, sections and `[[facts]]`, and `[status] sections`;
  - `[runtimes.<name>]` of `config.toml`;
  - `[spend]`, `max_spend`, `[memory] documents`, `wake_budget`, the `mcp` and `usage` of a harness table, the
    `anomaly` trigger, `name_claim` and the pool's `evaluations`;
  - `METRIC` lines and `PILOOP_UNITS_FILE`: the evaluate command writes its result line;
  - `PILOOP_SECRETS_COMMAND` and `secrets_command`: keep the secrets with `piloop secret set`;
  - a Claude login in `~/.claude/settings.json` that reached the agents: set it in the harness's `env`;
  - `piloop agent messages --format`;
  - the 0.3.1 names of the plugin API: `Campaign.ideas`, `Campaign.evaluator`, the research tables of
    `piloop.db.models`, `EvaluationKey`, `Capacity(evaluations=)`, `RunVersion`, `RebaseVersion`, `ReferenceVersion`
    and `Keep`.

  Each one now fails as an unknown key, or with a message.
- The migrations before 0.4's heads, squashed into one baseline for each chain.

### Fixed

- An agent that survives `piloop restart` can still be steered.
- A campaign retired mid-pass no longer ends the daemon, and configs that 0.4.0 stored load again.
- A stopped campaign's escalations stop reminding.
- An inbox item that lands while the news is read is never passed.
- git that reaches a remote asks no askpass helper of the daemon's environment.
- A Slack listener's stop no longer waits forever on a reconnect.

## [0.4.0](https://github.com/hiloopai/piloop/compare/v0.3.1...v0.4.0) - 2026-10-28

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database from 0.3.0 or newer only. A 0.2 database upgrades through 0.3 first. Upgrade
`piloop worker` on every machine with the server: the worker protocol is 16, and the server refuses another.

### Added

- piloop launches a campaign's orchestrator, which resumes its session on each wake and gets the news that arrives
  while it works as notes. `piloop message` writes to it.
- Retire a stopped campaign, whose files then leave the disk for the CAS, reopen it, and fork a campaign from a
  version of another. Register one URL as several campaigns. A sync updates a cloned campaign.
- A clone or a sync takes a credential: a home secret, or a token for that one call (`--token-stdin`).
- An evaluation ladder, one tolerance for guardrails and its stops, as a fraction of the bar, and ratio metrics.
- Fact sources: a `command` source reads any fact, such as an outside cost. The `spend` source sums the facts that it
  names, by default the compute of the leases and the models' tokens, priced in USD:
  `GET /v1/campaigns/{campaign}/spend`.
- The lineage capability: a campaign as a typed graph, at `GET /v1/campaigns/{campaign}/lineage`.
- A notifier capability posts escalations and P0 items to Slack, once, with reminders, and takes answers from the
  thread.
- `piloop run extend` gives a running implementer more time, also on a worker elsewhere.
- `piloop candidate show` and `GET /v1/candidates/{candidate}` give each rung's values and time.
- `piloop watch` is a client of the API, so it works with `PILOOP_SERVER`. The API has the reads that a UI needs.
- `[daemon]` and `[agents]` in `config.toml` hold the daemon's timings, and a campaign's `[agents]` sets its graces.
- A reply records what it answers, and a comment shows its whole thread.
- Free implementer slots behind proposed ideas raise one escalation.
- The funnel and cost sections, and the `leaking_funnel` trigger.
- `act` sets a campaign's secrets, and codex takes a config table.
- A low yield wakes the watchdog and raises one P1 escalation: the `low_yield` trigger fires when few of the last
  runs scored, or none of the scored ones was kept. `piloop status` has a `## Yield` section.

### Changed

- **Breaking:** The evaluate command writes one JSON result line to `$PILOOP_RESULT_FILE`, with its per-unit results.
- **Breaking:** A capability of several instances is `[plugins.<capability>.<name>]`: harnesses, roles, runtimes,
  triggers, sections, fact sources and MCP servers, and lists name them. The upgrade rewrites the stored configs.
- **Breaking:** `[spend]` is a `command` fact source, `max_spend` is `hold_at = { spend = ... }`, and `closing_review`
  is `while_held`. A stop rule answers what is left of each fact.
- **Breaking:** Agents ignore your own harness setup (instructions, skills, plugins, hooks) unless the harness sets
  `user_config = "load"`.
- **Breaking:** Each agent signs with its own token, minted at its launch, and agents cannot write secrets.
- **Breaking:** Agent sessions are in the CAS, and `usage.source` is gone.
- **Breaking:** An agent's commits are by the agent. piloop's own commits are by `piloop <piloop@localhost>`.
- **Breaking:** The `anomaly` trigger is `run_failed` and `dead_at_startup`.
- **Breaking:** The journal is per campaign: `piloop journal --campaign` names one when several could match.
- **Breaking:** A campaign with `plateau` gets a stall mark of two rounds of its run slots: set `every` on the
  `stalled` trigger to keep the old one.
- **Breaking:** `piloop init` starts the daemon, and every write command asks it.
- **Breaking:** A person signs as `human:<name>`, and a network plugin implements `actor(headers)`.
- **Breaking:** A ladder's rungs are measurements: SQL that averages `measurements.metrics` adds `rung IS NULL`.
- **Breaking:** Archives are of subjects: `archives.subject_kind` and `subject_id` replace `idea_id`.
- **Breaking:** The plugin API: an executor implements `contribution()`, `Vcs.clone` is `Vcs.replica`, `piloop.schemas`
  replaces `piloop.tables`, `Runtime.wait` takes a deadline, and optimization's code moved. Import from
  `piloop.capabilities`.
- **Breaking:** The comments on an idea are the `idea_comments` section: a role whose `sections` you set lists it to
  keep them.
- **Breaking:** `plateau` counts every finished run without a keep, scored or not.
- Ship-first briefs: the role prompts are a third of their size, each role's brief has only the guides that it uses,
  an idea's `--check` says what the evaluator should show instead of a gate, and plans and an idea's comments are
  capped. `piloop init` and `piloop doctor` warn when `brief.md` passes `[agents] brief_words` (400 by default). A
  research sweep defines up to 3 ideas by default.

### Deprecated

These still load, with a warning, until 0.5.0:

- `METRIC` lines and `PILOOP_UNITS_FILE`: write the result line.
- `[harness.<name>]`, `[roles.<name>]`, `harnesses`, `runtime`, `[model]`, `[max_concurrent]`, `[mcp.<name>]`,
  `[runtimes.<name>]` of `config.toml`, the lists of inline triggers, sections and `[[facts]]`, and `[status] sections`:
  write the `[plugins]` tables.
- `[spend]` and `max_spend`, `[memory] documents`, the `mcp` and `usage` of a harness table, the `anomaly` trigger,
  and `name_claim` of the proxy network.
- A Claude login in `~/.claude/settings.json` still reaches the agents: move it to the harness's `env`.

### Removed

- The keys that 0.3.0 deprecated: `[stop]`, `[spend] limit`, `confidence` and their variables, a trigger's `kind`,
  `[storage.backend]`, `max_evaluations`, `PILOOP_MAX_EVALUATIONS` and `tick_seconds`. Each fails as an unknown key.
- A clone's `secret` beside its `credential`.
- The compat code for 0.2: its agents and runs, its JSON archive manifests, and the messages of the keys that 0.3.0
  removed.

### Fixed

- An upgrade keeps the backups that it did not write, and `status` lists a campaign whose stored config no longer
  validates.
- Candidates are scored under the evaluator of the moment, an override cancels stale runs, and every track judges.
- An agent whose launch the stop rule stops never starts, and a prompt right after an agent starts is queued.
- A retire refuses while an agent of its campaign is open.
- `piloop init` refuses a config that strands ideas on a dropped track.
- A hung first transfer fails at a deadline, and a slow server orphans no worker.
- Pi agents resume their session from the CAS, on any worker.
- The API refuses with a typed answer instead of a 500.
- The orchestrator is reminded of unacked escalations.
- Every git repo that piloop opens is closed.
- An agent that the daemon ends after its report closed its row stays closed, instead of holding a slot as `ending`
  until a restart.
- A campaign is measured again each time someone asks, not once per daemon.
- A run that is being scored when the evaluator changes judges each commit and its bar under the new evaluator.
- The save of a run's unsaved work never stages an excluded path, so a workspace file written meanwhile no longer
  loses the run's work.
- A daemon stop is recorded on each agent, so a report read after a restart still closes the run as stopped.
- A resumed agent counts only its own tokens, and a Codex resume continues the rollout that Codex writes.
- `piloop watch` retries its start until the server answers, and reads again what a stalled server made fail.
  `[watch] notice` in `config.toml` sets how long a note stays.

## [0.3.1](https://github.com/hiloopai/piloop/compare/v0.3.0...v0.3.1) - 2026-10-25

0.3.0 was tagged but never published: its release checks failed on macOS. 0.3.1 is 0.3.0 plus this fix.

### Fixed

- On macOS, an evaluator that exited before its stale lease killed it no longer fails the job, and is reaped.

## [0.3.0](https://github.com/hiloopai/piloop/compare/v0.2.1...v0.3.0) - 2026-10-25

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade: upgrade to 0.2.1 first, and move
every active campaign off the herdr runtime with piloop 0.2, or the upgrade refuses.

The upgrade migrates the database from 0.2.0 or newer only. A 0.1.0 database upgrades through 0.2 first.

piloop 0.3.0 pins `covalence==0.1.0.dev6`, a pre-release of the library that computes the blob addresses. It has no
prebuilt wheel for Intel macOS, where the install builds it from source with a Rust toolchain.

### Added

- Remote workers. `piloop serve --listen` serves leases over HTTPS, with bearer tokens (`piloop token create`), and
  `piloop worker --server` takes them on another machine. `piloop cas serve` shares the home's CAS with it, and
  implementers run there, with the workspace through the CAS. A proxy network trusts what an authenticating proxy
  stamps.
- A pool's provisioner starts its workers on demand; `modal` is the first.
- The executor capability: dispatch is a provider, and `workers` is the built-in one. Pools bound the agents and the
  evaluations of each worker, `piloop worker list` shows why one got no lease, and `piloop limits` changes a live key.
- The CAS capability: `[plugins.cas]` in `config.toml` selects `disk`, `cached`, `s3` or `gcs`.
- The vcs capability: `[plugins.vcs]` selects how a campaign saves versions; `git` is the default and only provider.
- Secrets for agents: `piloop secret`, and secret references in `[harness.<name>] env`.
- The daemon serves an HTTP API on its Unix socket. `piloop status`, `inbox` and `events` are its clients.
- `piloop prompt` leaves a note that the daemon delivers through the executor.
- A remeasure, and a metric with repeats, judge on pairs of the candidate and its bar.
- An `agent_session.identified` event once an agent's harness session is known.
- Each role sets its reasoning effort. Research defaults to Opus 5.5 and GPT-6.1-Sol.
- `piloop.capabilities` is the one module that a plugin imports, and every role is a provider: a plugin role ships its
  prompt.
- `piloop status`, the API's overview and the briefs are made of sections, which `[status] sections` and
  `[roles.<name>] sections` list, and which a plugin can add. The watchdog's brief has the lessons too.

### Changed

- **Breaking:** The herdr runtime is removed. Agents run on `subprocess`, and the upgrade refuses an active campaign
  or a live agent on herdr.
- **Breaking:** `[roles.<name>] workdir` is removed: every agent works in a worktree of its own.
- **Breaking:** `./workspace/` is a read-only copy of the shared workspace as of the agent's start; its writes and
  removals land when it ends, and the evaluate command gets none. Linked inputs are read-only too.
- **Breaking:** Entire is removed: `entire_agent`, `entire_attach_timeout_seconds`, `agent_sessions.checkpoint_id` and
  the kept lineage's `checkpoint`. piloop finds each session by its session id.
- **Breaking:** `runs.end` says how a run ended. Compare it, not `runs.error`.
- **Breaking:** A candidate's verdict is only a judgement. `pending`, `reference`, `unmeasured` and `recovered` are
  `origin` and `cause` now, and the CLI says `skipped` for `unmeasured`.
- **Breaking:** `candidates.commit_sha` is `candidates.revision`, and `documents.commit_sha` is gone.
- **Breaking:** A run's brief is in the CAS: `runs.brief` is `runs.brief_cid`, and the brief is in
  `<runs.log_dir>/brief.md`.
- **Breaking:** Event payloads are typed and hold their `kind`. The upgrade rewrites the old events, and `piloop sql`
  refuses an `INSERT INTO events`. `comment.delivered` means the agent read the prompt; what it meant before is
  `comment.queued`.
- **Breaking:** Blob addresses are CIDs, and archive manifests are DASL values. The upgrade stores each manifest again.
- **Breaking:** `piloop status`, `inbox` and `events` need a running daemon.
- **Breaking:** A `[harness.<built-in>]` table merges over the built-in's keys. A full override takes a name of its own.
- **Breaking:** Every plugin contract changed: a provider is its own parameters, and its class subclasses its
  capability's contract. Runtimes, triggers, stop rules, verdict rules, roles and executors change shape.
- **Breaking:** A watch metric is not part of an evaluator's identity. Adding, removing or changing one measures
  nothing again, and making one a guardrail or a primary, or the reverse, makes a new evaluator. The upgrade gives
  each campaign's current evaluator its new key.
- The daemon wakes on the event feed and on the times its rules name, not on a 2-second tick.
- A database upgrades one minor release at a time.

### Deprecated

These still load, with a warning, until 0.4.0:

- `[stop]`, `[spend] limit` and `confidence`: write them in `[plugins.stop_rule]` (`max_spend`) and
  `[plugins.verdict_rule]`. `PILOOP_CAMPAIGN_SPEND__LIMIT` is not bridged.
- `kind` in a trigger entry: write `provider`.
- `[storage.backend]` in `config.toml`: write `[plugins.cas] provider = "cached"`.
- `max_evaluations` and `PILOOP_MAX_EVALUATIONS`: write `evaluations` in `[plugins.executor.pools.serve]`.
- `tick_seconds` in `config.toml`: delete it.

Until 0.5.0:

- `PILOOP_SECRETS_COMMAND`: keep the secrets with `piloop secret set`.
- `[memory] wake_budget` and `[roles.<name>] wake_budget`: write the `budget` of the `lessons` entry of the role's
  `sections`.

### Removed

- The keys that 0.2.0 deprecated: `[roles.worker]`, `[roles.research.scout]`, the `scout` trigger,
  `[roles.research] buffer` and `context`, `{claude_config_dir}` and `{codex_home}`, `[storage.remote]` and
  `PILOOP_PROJECT_<KEY>`. Each fails with a link to the upgrading guide.
- The compat code for agents that 0.1.0 started.

### Fixed

- Runs end cleanly: a finding ends the run, the brief states the deadline with a wrap-up, Claude reads messages
  mid-turn, and a failed run retries from its last commit. A run's deadline stops at `max_hours`.
- An agent that the daemon ended can no longer leave a finding, and an answer to an escalation is no longer lost.
- The closing review waits for the stopped campaign's last commits.
- Research may add its own idea when the campaign has stalled, even with a full backlog.
- A hand keep off the head is rebased, and a skipped commit is measured on request.
- `piloop doctor` warns, and does not fail, on the `piloop.toml` and the missing secrets of a stopped campaign.
- A home whose socket path is too long for the system, as a deep `PILOOP_HOME` on macOS is, serves its API on a
  short path in `/tmp/piloop-<uid>/`.
- A failed evaluation's measurement keeps the `METRIC` lines that it printed.
- `piloop sql` explains a sqlite3 dot-command, and event times have one format.
- A database that another piloop build migrated is refused, even at a revision id that this build also has.
- `piloop watch <campaign>` refuses a home without that campaign before it opens the database.
- Linked inputs keep their modification times, so a linked venv's bytecode stays current.
- The examples measure time that load does not inflate.
- The database closes every connection that it handed out.

## [0.2.1](https://github.com/hiloopai/piloop/compare/v0.2.0...v0.2.1) - 2026-10-24

Upgrade to 0.2.1 before you upgrade to 0.3.0: `uv tool install 'piloop==0.2.1'`, then `piloop restart`. The running
agents keep going.

### Fixed

- The daemon reads the installed entry points once per process, not on every tick. A 0.2.0 daemon reads them while
  `piloop upgrade` installs 0.3.0, loads the plugins of 0.3.0 into its own code, and stops, with its agents.

## [0.2.0](https://github.com/hiloopai/piloop/compare/v0.1.0...v0.2.0) - 2026-10-21

This release has breaking changes, marked **Breaking** below. Read
[Upgrading](https://piloop.autoresearch.inc/guides/upgrading) before you upgrade.

The upgrade migrates the database. piloop backs up the database before it migrates it, and the upgrading guide says
how to go back to 0.1.0 from that copy.

### Added

- Campaign control from the CLI, each change validated and logged:
  - `piloop campaign stop <campaign> [--kill] [--reason "…"]` stops a campaign by hand, as a `[stop]` condition does,
    also while a pause or the `[spend]` limit holds it. The daemon drops the queued work, tells the running
    implementers to commit and stop, ends them 10 minutes later, scores their commits and runs the closing review.
    `--kill` ends them at once. `[spend] closing_review` (`run`, `skip` or `wait`) decides the closing review of a
    campaign that stops at its spend limit.
  - `piloop pause <campaign> --reason "…"` and `piloop resume <campaign>`. During a pause nothing launches, no run is
    queued and no role is requested, while running work finishes and is scored. A pause raises no escalation, and
    paused time does not count toward `[stop] max_hours`. `--evals` also holds the measurements of a new evaluator.
  - `piloop run cancel <run> [--wrap-up]` and `piloop agent cancel <agent> [--wrap-up]` end one run or one agent of any
    role, also an agent that 0.1.0 started, with the processes of its tool calls. A cancelled run closes as
    `cancelled`, counts toward no run limit, parks its idea, and its commits are scored. `--wrap-up` tells the agent
    to commit and stop first.
  - `piloop candidate remeasure <id>` measures a candidate again with the current evaluator, for a measurement that a
    fault of the host spoiled or for one more repeat. A stopped campaign is measured only on request.
  - `piloop candidate verdict <id> keep|interesting|discard|crash --reason "…"` overrides a verdict, and
    `piloop measurement add <id> --report <file>` records a measurement made by hand. The daemon then judges again a
    verdict that it set.
  - `piloop idea status`, `link`, `unlink`, `base` and `track` change an idea, with the reason in a note. A link that
    closes a cycle is refused, and so is a change that conflicts with an open run. `piloop idea develop` takes
    `--after` and `--supersedes`, like `piloop idea add`.
- Campaign types and a tree of campaigns. Each campaign has a type (`campaigns.type`; `optimization` is the only type
  for now) and an optional parent. `piloop campaign parent` sets the parent, and `piloop campaign tree` prints the
  tree. The database refuses a cycle of parents. Each evaluator records its runner, `evaluators.runner`; the only
  runner is `process`.
- The evaluation queue. The daemon runs at most `max_evaluations` evaluate commands at the same time, across all
  campaigns (2 by default; `config.toml` or `PILOOP_MAX_EVALUATIONS`). A free slot goes to the campaign with the
  fewest running evaluations, and there to its head first, then to the oldest request. Two runs that reach one tree
  share one evaluation. `piloop eval queue` lists the evaluations that run or wait, and `piloop eval cancel
  <candidate>` cancels one.
- An event feed for programs. `piloop status --json` and `piloop inbox --json` print one JSON document with the
  cursor they were read at, and `piloop events --after <cursor> [--campaign] [--kind] [--limit] [--follow] --json`
  prints the events after it, in one versioned envelope. A program reads a snapshot, then follows it, and misses no
  event. See the [event feed](https://piloop.autoresearch.inc/reference/event-feed) page.
- Roles are configuration. A `[roles.<name>]` table with a new name defines a role: its prompt, its triggers, its
  runtime, its working copy (`workdir`), its harnesses and limits, and what it may file (`files`). The built-in roles
  are the same tables with defaults, and each accepts every key. A role that you define can do runs
  (`runs = true`): it takes the ideas that its `takes` query selects, and its commits are scored and judged.
  `runs.role` records the role of each run. `piloop launch <campaign> <role>` takes any sweeping role.
- Triggers start the sweeping roles: `anomaly`, `cron`, `seed`, `low_water`, `stopped` (the closing review, in the
  watchdog's defaults) and `sql`, a query on the piloop database. Any sweeping role can use any trigger, and any
  sweeping role can fill the backlog: `max_ideas` is a key of every sweeping role, and `buffer` a parameter of
  `low_water`. `incident_prompt` and `routine_prompt` add a prompt file to an incident sweep and to every other
  sweep.
- Plugins. One plugin host loads every capability, and `piloop plugins` shows each capability, its providers and the
  package of each. A package adds runtimes, storage backends, triggers, roles, verdict rules and stop rules through
  entry points, and can declare a capability of its own for other packages to extend. `[plugins.verdict_rule]` and
  `[plugins.stop_rule]` select the rule that judges a candidate and the rule that decides whether a campaign goes,
  holds or stops; the built-in rules keep 0.1.0's behavior. With `[spend]` set, a stop rule must read the spend.
  `examples/plugins/` has a runtime, a storage backend, verdict rules and a stop rule. See the
  [extension points](https://piloop.autoresearch.inc/architecture/extension-points) page.
- The runtime contract: `focus`, `attach`, `view` and `checks`. `piloop attach`, `piloop prompt`, `enter` in
  `piloop watch`, the place of an agent in `piloop status` and the runtime checks of `piloop doctor` ask the runtime
  of the agent, so a runtime that a package adds works with all of them.
- Research memory, which every agent can query with SQL, across every campaign on the same repository:
  - The `lessons` table: the standing conclusion about one mechanism family, with its status (`dead`, `promising` or
    `untested`), the best effect and its metric. A new conclusion is a new row. The closing watchdog writes one for
    each family that the campaign tried.
  - The `documents` table holds reports, logs and design notes, searchable with `documents_fts`. `piloop init` and
    the stop of a campaign copy in the files that `[memory] documents` globs match.
  - `campaigns.repo` names the repository, whatever the clone.
  - The briefs of implementers and research sweeps open with the current lessons of the repository, in
    `[memory] wake_budget` tokens (`wake_budget` of a role; 0 turns it off).
- The orchestrator's journal. `piloop journal "<line>"` appends one line, and `piloop wake` prints a bounded overview
  for a new orchestrator session: the latest journal lines, the open inbox, the heads of the active campaigns and the
  current lessons.
- The artifact store. The daemon archives the shared workspace in the background: the entries of a done idea
  (`workspace/idea<id>…`) once its last run is judged, and what a stopped campaign left. Files go into one
  content-addressed store per `PILOOP_HOME` (`$PILOOP_HOME/store`, zstd at rest), and the `archives` table records
  each manifest. The daemon removes the local copies 7 days after their archiving, or sooner while the disk has less
  than `[storage] min_free_gb` (20 GB) free. `piloop restore <campaign> [<idea>|<path>]` writes files back, and
  `piloop store status|evict|verify` show the store and check it. The new settings file `$PILOOP_HOME/config.toml`
  holds `[storage]`: `[storage.backend]` mirrors the store to `s3` or, with the `piloop[gcs]` extra, `gcs`. The first
  daemon start after the upgrade archives every done idea and stopped campaign that is already there.
- piloop backs up the database before it migrates it: `$PILOOP_HOME/piloop.db.bak-<revision>-<UTC time>`, made with
  SQLite's `VACUUM INTO`. `piloop migrate`, `piloop upgrade` and the daemon's log say where the copy is. piloop
  keeps the newest 3; `migration_backups` in `config.toml` sets how many, and 0 turns backups off. When the copy
  cannot be written, nothing is migrated.
- Run `main` next to a release on one machine, each with its own home: see "Run main next to a release" in
  CONTRIBUTING.md. Agents run their daemon's own piloop (`PILOOP_BIN`), and every piloop that piloop starts runs
  with `python -P`, so a file in a worktree cannot shadow piloop's imports. `PILOOP_CLAUDE_SKILLS_DIR` keeps the
  Claude Code skills of a second install apart, and `PILOOP_CLI` names the command that `piloop doctor` prints.
- `piloop doctor` notes a newer piloop at the source that you installed from. The orchestrator then asks you before
  it upgrades, unless `PILOOP_AUTO_UPGRADE=1` is set. `piloop doctor` also checks that git is 2.40 or later.
- `piloop sql -` reads the statement from stdin. The briefs and skills write free text this way, in a quoted
  heredoc, so the agent's shell never expands it.
- Harness keys: `busy_screens`, `failed_turn_screens`, `queue_key` and `composer` (what the Herdr runtime reads on the
  screen of an agent, and how it queues a message), and `resume` (how piloop continues a session). The built-in
  harnesses set them, and a definition that leaves one unset takes it from the built-in harness with the same
  `executable`.
- A usage glob reads an environment variable with `{env:NAME:default}`. The built-in Claude Code and Codex globs read
  `CLAUDE_CONFIG_DIR` and `CODEX_HOME` this way.
- Under the Herdr runtime, an implementer that left its finding and went idle while jobs that it started still run
  is told once which jobs keep its run open.
- The docs have a [Runtimes](https://piloop.autoresearch.inc/concepts/runtimes) page. The tables of the built-in
  runtimes, triggers, harnesses and role defaults, the `[stop]` keys and the environment variables are generated
  from the code.

### Changed

- **Breaking:** A project is a campaign. The `projects` table is `campaigns`, and every `project_id` column is
  `campaign_id`. The target kind `project` is `campaign`, and the `project.*` events are `campaign.*`. The upgrade
  migrates the database and the queries of the stored configs. Change the SQL in your `piloop.toml`, your prompt
  files and your scripts: a query with an old table or column name fails and names the new one. A query on an old
  value, such as `kind = 'project.status'`, finds nothing.
- **Breaking:** The worker role is the implementer, and the `workers` table, which has one row for each agent session
  of any role, is `agent_sessions`. Every `worker_id` column is `agent_session_id`. The role value `worker` is
  `implementer` (in `agent_sessions.kind` and `runs.role`), and the signature `worker#<id>` is `implementer#<id>`.
  The target kind `worker` is `agent_session`, `worker.wrap_up` is `agent_session.wrap_up`, and `worker.started` and
  `worker.finished` are `implementer.started` and `implementer.finished`. Restart the running agents after the
  upgrade, so that they read the new names.
- **Breaking:** The environment variable that tags every process of an agent is `PILOOP_PROCESS_TAG`, not
  `PILOOP_WORKER_TOKEN`. piloop still finds the processes of an agent that 0.1.0 started.
- **Breaking:** Only `piloop serve` (when the daemon starts), `piloop migrate` and `piloop upgrade` migrate the
  database. Every other command, such as `status`, `sql`, `inbox` and `watch`, refuses a database at another schema
  revision, changes nothing, and says what to run: `piloop migrate`, `piloop restart` when the daemon of an older
  piloop runs, or a newer piloop when a newer one migrated it. `piloop init` still creates a missing database. After
  you install a piloop that changes the schema, run `piloop upgrade` or `piloop migrate` before any other command.
- piloop needs git 2.40 or later (0.1.0 needed 2.38). `piloop doctor` checks it.
- While the daemon of an older piloop runs, whoever started it, `piloop migrate` and `piloop serve` do not migrate
  the database: they exit and say what to run. All pending migrations run in one transaction, so an interrupted
  upgrade leaves the database as it was.
- The scout is a built-in role, `[roles.scout]`, instead of a mode of research. It is off until you set its
  `interval`, and it has its own `max_concurrent`, so a scout sweep and a research sweep can run at the same time.
  Its agents still sign `scout#<id>`. The upgrade makes the earlier scout sweeps `scout` rows.
- Events are append-only for every piloop connection, `piloop sql` included: an UPDATE or a DELETE of `events` is
  refused, and so is an insert that sets its own id or a value of the wrong type.
- A commit marked `Piloop-Eval: skip` gets the new verdict `unmeasured` instead of `discard`, so scaffolding no longer
  counts as a dead end. The upgrade converts the existing skip discards.
- The reason of every verdict names each guardrail past its floor or beyond its margin, also on a `discard` for the
  primary metric, so a large regression of another metric is no longer hidden.
- A run whose implementer stops while its own escalation waits for an answer fails with `blocked on escalation
  comment#<id>`, and its idea is `parked` with a note. It is not an anomaly: the escalation is in the inbox already.
- The `input` of `agent_sessions.usage` is the uncached input for every harness. For Codex it included the cache
  reads; the upgrade corrects the stored rows.
- The history shows the findings of every role on the campaign. The overview no longer lists the watchdog's findings:
  its section is the inbox, the decisions and the escalations.
- The implementer's brief names its worktree as the place for every edit, evaluation and commit, and the campaign
  repo as read-only. It asks for output under `workspace/idea<id>/`, for an escalation when the implementer needs
  what it cannot do itself, and for a wait on a job by its process id.
- The service unit (`piloop service-unit`) carries the variables that the usage globs of the harnesses name, instead
  of a fixed `CLAUDE_CONFIG_DIR` and `CODEX_HOME`.
- After an evaluator change, the daemon measures again only the head, the bar of each open run and of each `ready`
  pinned idea, and the candidates that you ask for. Unpinned runs wait only for the head's new score. Before, every
  keep and reference was measured again, one at a time, and runs waited for all of them.

### Deprecated

These keep working, with a `PiloopDeprecationWarning`, and are removed in 0.3.0.

- `[roles.worker]`: write `[roles.implementer]`.
- `PILOOP_PROJECT_<KEY>`: set `PILOOP_CAMPAIGN_<KEY>`. When both are set, `PILOOP_CAMPAIGN_<KEY>` wins.
- `[roles.research.scout]`: write `[roles.scout]`. The keys of `[roles.research]` that the scout used (`runtime`,
  `harnesses`, `model`, `timeout`, `mcp`, `addendum`, `workdir`) move with it.
- `[roles.research] buffer`: write `buffer` on research's `low_water` trigger.
- `[roles.research] context`: write the top-level `context`.
- `{claude_config_dir}` and `{codex_home}` in `[harness.<name>.usage] file`: write `{env:CLAUDE_CONFIG_DIR:~/.claude}`
  and `{env:CODEX_HOME:~/.codex}`.
- An agent that 0.1.0 started and that runs on after the upgrade still signs `worker#<id>`. piloop counts its rows as
  the implementer's.
- If you ran piloop from `main` after 0.1.0: `{ kind = "scout" }` in `[roles.research] triggers` (delete it),
  `herdr_<key>` in `config.toml` (write `<key>` in `[runtimes.herdr]`) and `[storage.remote]` (write
  `[storage.backend]`). The upgrading guide lists the names of `main` that changed with no alias.

### Removed

- **Breaking:** `piloop launch <campaign> research --scout`. Run `piloop launch <campaign> scout`.

### Fixed

- Ending an agent under the subprocess runtime (its timeout, a stop, the end of its run) also ends what it started in
  sessions of its own, such as Claude Code's Bash calls and the builds they run. Before, those processes ran on for
  hours. Under both runtimes, the processes are stopped before they are killed, so a build that forks meanwhile
  leaves no children.
- What piloop starts from an agent's shell no longer carries the agent's process tag or `PILOOP_ACTOR`: a daemon
  started with `piloop serve --detach` from an agent signed as that agent and died with it.
- An agent whose start failed after its process was spawned is stopped and waited for, instead of running on with
  nothing that watched it.
- An agent whose worktree could not be made (a full disk) no longer stays `starting` and holds a slot forever. It is a
  failed start: the row is closed with the error, and the run is launched again. A run whose every agent failed to
  start is not an attempt at its idea: the idea is `parked`.
- An implementer that ends within two minutes without a commit, an uncommitted change or a comment did not start to
  work, whatever its harness. Before, such a run counted as an attempt and could set its idea `done`.
- What an implementer leaves uncommitted is a `recovered` candidate: committed on its own with a
  `Piloop-Recovered: run#<id>` trailer, never measured, never kept. Before, it was scored and could become the head.
  When the run did not succeed, the idea goes back to the queue with that candidate as its base, up to
  `recovery_requeues` times (2), so a new implementer finishes the work.
- A run whose implementer left its finding is finished, however its process then ends: a timeout, an error exit, a
  cancel or a stop no longer sends its idea back to the queue, and a daemon stop no longer starts the same work
  again.
- A message to an agent (a pushed comment, `piloop prompt`, the wrap-up) waits for the agent's turn to end, under both
  runtimes. Under the `subprocess` runtime it was refused. A message to a Codex agent no longer ends its turn with
  `400 unsupported websocket request type`.
- A Herdr server that does not answer for a moment no longer ends the agents that the daemon watches: reads are
  retried for `PILOOP_HERDR_UNAVAILABLE_SECONDS` (300) before they fail.
- A Herdr agent has a startup grace for its first turn (`PILOOP_HERDR_STARTUP_GRACE_SECONDS`, 60 s, instead of 5 s).
  On a loaded host, a Codex that had started its turn was closed as `prompt_lost` or as idle. A first prompt that
  stays typed in the composer is submitted with Enter, at most twice.
- The daemon reaps the child processes that an in-place restart (`piloop restart`, `piloop upgrade`) hands over.
  Before, each became a zombie when it exited.
- The subprocess runtime no longer fails the start of an agent that exits at once on macOS.
- `[stop] max_runs` and `[stop] plateau` count the same runs: a run counts when it reached the evaluator with a
  candidate. A run that ended before it committed, or with only `Piloop-Eval: skip` commits, counts toward neither,
  so a stream of failed launches no longer stops a campaign. `max_runs` stops the campaign only when no counted run
  runs or is being scored, so the last run is no longer cut short. A campaign set `active` again after a stop starts
  a fresh `plateau` window.
- `piloop init` in an existing repo commits only the files that it wrote, never another agent's uncommitted work, and
  it validates `piloop.toml` before it commits it.
- `Piloop-Eval` and `Piloop-Note` trailers count on any line after the subject. A harness's own trailers
  (`Co-Authored-By`) hid them, so skipped commits were evaluated and notes were lost.
- A trunk run that merges a branch keep onto the head is judged against the head, not against the branch keep.
- Every commit of a run is a `pending` candidate as soon as the run ends, instead of after the commits before it were
  measured.
- The daemon sets a verdict only on a pending candidate or on its own earlier non-keep verdict, in the transaction
  that writes it: another track's run no longer overwrites a keep. A run's commits are its first-parent history, so
  the line that a merge brings in is not scored again.
- Two runs that reach the same tree share one candidate, instead of failing. A rebase merges by tree, so only the real
  changes on each side merge. A rejected compose seed stays rejected.
- An evaluation that another process kills names the signal in its error, and the daemon runs it once more in a fresh
  worktree.
- An implementer of a stopped campaign that the daemon ends after the grace period closes its run as `campaign
  stopped`, with an `agent_session.stop_ended` event, instead of counting as an attempt at its idea. Its commits are
  still scored. A stopped campaign no longer files compose seeds when a merge onto the head conflicts.
- An idea that a sweep adds while its role's `max_ideas` is 0 is `proposed`, not `ready`.
- An agent's free text (a comment, a note) that holds backticks, `$(…)` or `$VAR` is no longer expanded by the
  agent's shell.

## [0.1.0] - 2026-10-13

Initial public release.

### Added

- `piloop init`: makes a git repo a project, measures the baseline and registers it. Two bundled examples:
  `enwik8` (compress Wikipedia text) and `titanic-tracks` (accuracy and CPU cost on Kaggle's Titanic data).
- The daemon, `piloop serve`: starts coding agents (Claude Code, Codex or pi) in git worktrees, scores every commit
  with the project's evaluate command, and keeps what beats the head.
- The verdict: one primary metric that must improve with confidence, guardrail metrics with margins and floors, and
  a paired bootstrap over per-unit results.
- Three agent roles: the worker, the watchdog and the research agent, with a scout mode for outside techniques.
- Ideas, seeds, links between ideas, branch runs from pinned starting points, notes on regressed results, and
  imported reference candidates.
- Tracks: several objectives for one project, on one trunk.
- The orchestrator skills (setup, operate, review) for Claude Code, Codex, pi, Gemini CLI and Cursor, and the inbox
  where the orchestrator records its decisions.
- `piloop watch`: the campaign on one screen, with keys to act on it.
- Stop conditions, token accounting for every agent, and a hard spend limit in USD.
- Session capture of every agent with Entire.
- MCP servers for the agents of a role, defined once for every harness, with keys from the daemon's environment or
  `PILOOP_SECRETS_COMMAND`.
- `piloop restart`, `piloop upgrade`, `piloop doctor` and `piloop service-unit` for campaigns that run for days.

[0.1.0]: https://github.com/hiloopai/piloop/releases/tag/v0.1.0
