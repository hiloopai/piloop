"""What the ``optimization`` campaign type does in the daemon's campaigns' pass (``Planner``).

Its run queue, its runs' ends and its measurements.
"""

from collections.abc import Collection
from concurrent.futures import Future
from datetime import datetime
from functools import partial
from typing import ClassVar, Literal

from sqlalchemy import Boolean, ColumnElement, func, select
from sqlalchemy.orm import Session

from piloop.actor import System
from piloop.campaign.launches import choose_harness, full_harnesses, remove_checkouts, resumed_on
from piloop.db.events import emit, latest
from piloop.db.models import LIVE, AgentSession, Campaign, Event, EventModel, ReadBy, count
from piloop.ids import AgentSessionId, CampaignId, RoleName, TargetKind, TargetRef
from piloop.plugins.campaign_type.contract import CAMPAIGN_TYPES, CampaignType, CannotLaunch, Steering, Take, TypeHost
from piloop.plugins.campaign_type.kit.backlog.ids import IDEA
from piloop.plugins.campaign_type.kit.candidates.ids import CANDIDATE
from piloop.plugins.campaign_type.kit.evaluation import submissions, task_holds
from piloop.plugins.campaign_type.kit.evaluation.measure import status
from piloop.plugins.campaign_type.kit.evaluation.ops import hold_if_exhausted
from piloop.plugins.campaign_type.kit.pool.due import due, firsts
from piloop.plugins.campaign_type.kit.pool.judging import waiting
from piloop.plugins.campaign_type.kit.runs.controller import RUNS, close_run, handed_off, wrap_up_lead
from piloop.plugins.campaign_type.kit.runs.ids import OPEN_RUNS, RUN, RunEnd, RunStatus
from piloop.plugins.campaign_type.kit.runs.ops import RunEndRequested, end_requested
from piloop.plugins.campaign_type.kit.runs.parents import offered, pick
from piloop.plugins.campaign_type.kit.runs.stop import attempt, settle_claims, since_reopen
from piloop.plugins.campaign_type.kit.runs.tables import Run, campaign_runs, run_of
from piloop.plugins.fact_source import facts
from piloop.plugins.fact_source.facts import Facts
from piloop.plugins.work_policy.contract import WORK_POLICIES, RoleSlots, WorkCase, planned

NO_RUN_ERROR = 'an implementer needs a run; the scheduler requests them for free slots'


class RunQueued(EventModel):
    """The daemon queued a fresh run, on the next harness of the rotation. Its worker claims its idea."""

    READ_BY: ClassVar[ReadBy] = ReadBy.READERS
    kind: Literal['run.queued'] = 'run.queued'
    harness: str


EventModel.retire('run.rerouted')  # 0.5 moved a queued run to another harness; a run keeps the one it was queued on


def done_by(role: RoleName) -> ColumnElement[bool]:
    """Select the runs of ``role``.

    ``likely()`` tells SQLite that most runs match, as most runs are the implementer's. Without it, SQLite drives a join
    with ``ideas`` from ``runs`` and scans every run of every campaign.
    """
    return func.likely(Run.role == role, type_=Boolean)


class OptimizationPlanner:
    """The ``optimization`` type at work in one daemon process: the hooks of the campaigns' pass (``TypeHost``)."""

    def __init__(self, host: TypeHost, kind: CampaignType) -> None:
        self._host = host
        self._kind = kind
        """Its campaign type: where new runs start (``CampaignType.base``)."""
        self._tracer = host.tracer
        self._controller = host.controller
        self._scoring: dict[tuple[TargetKind, int], Future[None]] = {}
        """Scoring outside an implementer: a run's resumed scoring by run id, or a campaign's re-measure by campaign id."""
        self._judges: dict[CampaignId, Future[None]] = {}
        """The best rule at work for a campaign (``RunController.judge``), by campaign id."""
        self._failed: set[CampaignId] = set()
        """The campaigns whose last judge failed (``_judge``): their runs do not wait for the best rule."""

    def drain(self, s: Session, campaign: Campaign) -> None:
        """Fail the campaign's queued runs at its stop: their requested implementers are closed by the pass."""
        queued = (Run.campaign_id == campaign.id, Run.status == RunStatus.QUEUED)
        for run in s.scalars(select(Run).where(*queued)):
            self._fail_run(s, run, RunEnd.CAMPAIGN_STOPPED)

    def ended(self, s: Session, agent_session: AgentSession, end: RunEnd) -> None:
        """A requested agent closed without starting, for ``end``: its queued run fails."""
        if run_of(agent_session) is not None:
            self._fail_run(s, s.get_one(Run, run_of(agent_session)), end)

    def take(self, s: Session, agent_session: AgentSession, full: set[str]) -> Take | CannotLaunch:
        """Whether a requested implementer launches now: one without a run is refused, and one at its cap waits.

        ``full`` counts the live agents of each harness alone: the queued implementers do not fill the cap they wait on.
        """
        if run_of(agent_session) is None:
            return CannotLaunch(NO_RUN_ERROR)
        return Take.WAIT if agent_session.harness in full else Take.LAUNCH

    def fail_open(self, s: Session, end: RunEnd, *, reaped: bool, sparing: Collection[AgentSessionId]) -> None:
        """End each run in flight as ``end``, and its claim, but those of the agents of ``sparing``.

        Queued runs are not changed: they are requests. With ``reaped``, their worktrees are removed: a previous daemon
        left them. Otherwise a live run thread removes its own worktrees in its ``finally`` block: removing a worktree
        while an evaluator still runs in it is worse than leaving it a moment longer.
        """
        spared = AgentSession.id.in_(sparing)
        launched = select(AgentSession.subject_id).where(
            AgentSession.state.in_(LIVE), (AgentSession.subject_kind == RUN), ~spared
        )
        kept = select(AgentSession.subject_id).where(spared, (AgentSession.subject_kind == RUN))
        in_flight = (Run.status == RunStatus.RUNNING) & Run.id.not_in(kept)
        for run in s.scalars(select(Run).where(in_flight | Run.id.in_(launched), self._ours())).all():
            self._fail_run(s, run, end)
            if reaped:
                remove_checkouts(self._host.home / RUNS / str(run.id), run.campaign, self._tracer)

    def steered_by(self, s: Session, agent_session: AgentSession) -> Steering | None:
        """An implementer's run, and each idea that it claimed, since the run started: it signs as ``run#<id>`` too."""
        run = s.get(Run, run_of(agent_session)) if run_of(agent_session) is not None else None
        if run is None:
            return None
        targets = (TargetRef(RUN, run.id), *(TargetRef(IDEA, c.idea_id) for c in run.claims))
        since = run.started_at or agent_session.started_at
        assert since is not None, 'a running implementer started'
        return Steering(targets, since, (f'run#{run.id}',))

    def ended_at(self, s: Session, agent_session: AgentSession) -> tuple[datetime, RunEnd] | None:
        """When the implementer ended its run (``piloop run end``), and how the run ends, or None while it did not."""
        run_id = run_of(agent_session)
        assert run_id is not None
        found = latest(s, RunEndRequested, Event.target == TargetRef(RUN, run_id))
        return None if found is None else (found[0].at, handed_off(found[1])[0])

    def resume_unscored(self) -> None:
        """Score each closed run whose commits were not all scored (``runs.scoring``): a previous daemon stopped first."""
        with self._controller.launcher.db.session() as s:
            unscored = s.scalars(select(Run.id).where(Run.scoring, self._ours()).order_by(Run.id)).all()
        for run_id in unscored:
            self._tracer.event('run.unscored', run=run_id)
            self._scoring[RUN, run_id] = self._host.submit(partial(self._controller.resume, run_id))

    def in_flight(self) -> dict[str, Future[None]]:
        """The scoring in flight, by what it scores, after it forgets what ended. Scoring never raises."""
        self._scoring = {key: fut for key, fut in self._scoring.items() if not fut.done()}
        self._judges = {key: fut for key, fut in self._judges.items() if not fut.done()}
        return {f'{kind}#{i}': fut for (kind, i), fut in self._scoring.items()} | {
            f'judge#{i}': fut for i, fut in self._judges.items()
        }

    def _ours(self) -> ColumnElement[bool]:
        """Select the runs of the campaigns of its type: the daemon asks each type's planner about every run."""
        return Run.campaign_id.in_(select(Campaign.id).where(Campaign.type == CAMPAIGN_TYPES.name_of(self._kind)))

    def _fail_run(self, s: Session, run: Run, end: RunEnd) -> None:
        """End ``run`` as ``end``, and its claims (``settle_claims``) once its submissions have their scores.

        A run whose submission still waits keeps its claims, so no other run takes their ideas: the next start scores
        it and settles them (``runs.scoring``, ``resume_unscored``). A running run whose worker ended it is not failed:
        it is handed off (``_hand_off``).
        """
        if run.status is RunStatus.RUNNING and (ending := end_requested(s, run)) is not None:
            self._hand_off(s, run, ending)
            return
        if submissions.all_scored(s, close_run(s, run, end, None).id):
            settle_claims(s, run, end)
        else:
            run.scoring = True
        self._tracer.event('run.aborted', run=run.id, end=end)

    def _hand_off(self, s: Session, run: Run, ending: RunEndRequested) -> None:
        """Close a run whose worker ended it as its end says, and leave its commits to be scored on the next start.

        The worker ended its run. A job of its own may still keep the run open, but the run is not cut: its idea stays
        ``claimed``, so no second run redoes the work. The run thread pins the commits
        (``RunController._keep_cut_work``), and ``reap`` scores them and settles the idea (``runs.scoring``). Its status is
        what the run's end would give (``run_outcome``).
        """
        end, error = handed_off(ending)
        close_run(s, run, end, error).scoring = True
        self._tracer.event('run.handed_off', run=run.id, end=end)

    def remeasure(self, s: Session, campaign: Campaign) -> None:
        """Measure what the current evaluator must measure (``pool.due``), one candidate at a time per campaign.

        Each submission that waits for its score is scored at once, on a thread of its own (``score_submission``). When
        the best of a track waits for the best rule, such as after an exclusion, the rule answers on a thread of its own
        (``RunController.judge``), also for a stopped campaign.

        After an evaluator change, no candidate has a score from the new evaluator. The baseline and the best before
        the change are measured first, and runs wait until both have a score (``queue``). Then the candidates that
        someone asked to measure again.
        """
        held_tasks = task_holds.held_keys(s, campaign.id)
        if hold_if_exhausted(s, campaign, held_tasks):
            return
        self._score_submissions(s, campaign, held_tasks)
        if ((judge := self._judges.get(campaign.id)) is None or judge.done()) and waiting(s, campaign) is not None:
            self._judges[campaign.id] = self._host.submit(partial(self._judge, campaign.id))
        key = (TargetKind.CAMPAIGN, campaign.id)
        if ((busy := self._scoring.get(key)) is not None and not busy.done()) or not (todo := due(s, campaign)):
            return
        self._tracer.event('candidate.remeasure', campaign=campaign.name, candidate=todo[0].id, left=len(todo))
        self._scoring[key] = self._host.submit(partial(self._controller.remeasure, todo[0].id))

    def _judge(self, campaign_id: CampaignId) -> None:
        """Ask the best rule each case that the campaign's folds wait for (``RunController.judge``).

        A judge that fails leaves its case waiting: until a judge ends without a failure, runs do not wait for the rule
        (``_failed``), or a rule that keeps failing would hold every run.
        """
        if self._controller.judge(campaign_id):
            self._failed.discard(campaign_id)
        else:
            self._failed.add(campaign_id)

    def _waits_for_judge(self, s: Session, campaign: Campaign) -> bool:
        """Whether the best that a new run starts from waits for the best rule: then no run is queued.

        A fold of the first track waits at a case that nobody asked the rule yet (``waiting``): a run queued before the
        rule's answer would start from the best before it. ``remeasure`` started a judge for it, and the judge's end
        wakes the next pass. After a judge that failed, no run waits: the runs start from the best before the case,
        while each pass asks the rule again.
        """
        return campaign.id not in self._failed and waiting(s, campaign, first=True) is not None

    def _score_submissions(self, s: Session, campaign: Campaign, held_tasks: Collection[str]) -> None:
        """Score each submission that waits for its score at once, on a thread of its own (``score_submission``)."""
        for submission in submissions.waiting(s, campaign):  # each on its own: an implementer waits for it
            if task_holds.key(submission) in held_tasks:
                continue
            mine = (CANDIDATE, submission.id)
            if (busy := self._scoring.get(mine)) is None or busy.done():
                self._tracer.event('candidate.submission', campaign=campaign.name, candidate=submission.id)
                self._scoring[mine] = self._host.submit(partial(self._controller.score_submission, submission.id))

    def queue(self, s: Session, campaign: Campaign, left: Facts) -> None:
        """Start the fresh runs that the campaign's work policy plans, and request their workers, within the runs ``left``.

        The work policy says how many runs each role that does runs starts (``[plugins.work_policy]``), at most its free
        slots (``max_concurrent``): by default, one in each. A pass with no free slot asks no policy. The roles start
        theirs in the order of ``Roles.doing_runs``, each run on the next harness of its rotation that is not at its
        cap, and never more than the stop rule's ``runs`` leave. A run starts where the branch policy picks among what
        its type offers (``offered``), the best by default, with no idea: its worker claims one from the board, or
        proposes one and claims it, and may start from another candidate then (``--base``). Nothing starts while the
        campaign has no baseline, or while the current evaluator has not measured it, nor the best before an evaluator
        change (``firsts``: ``remeasure`` measures them first), nor while the best waits for the best rule's answer
        (``_waits_for_judge``). Nor does a run whose session the stop rule's ``hours`` would end within its wrap-up
        lead: its worker would be told to wrap up as it starts.
        """
        cfg = campaign.config
        runs_left, hours_left = left.get(facts.RUNS), left.get(facts.HOURS)
        if runs_left is not None and runs_left <= 0:
            return
        if not all(status(c, campaign.evaluator_id).settled for c in firsts(s, campaign)):
            return
        roles = {
            name: role
            for name, role in cfg.roles.doing_runs().items()
            if hours_left is None or hours_left * 3600 > wrap_up_lead(role.timeout, role.wrap_up_lead)
        }
        mine = {name: campaign_runs(campaign.id).where(done_by(name)) for name in roles}
        busy = {name: count(s, mine[name].where(Run.status.in_(OPEN_RUNS))) for name in roles}
        if all(busy[name] >= role.max_concurrent for name, role in roles.items()):
            return  # no free slot: every plan is empty, so neither the attempts nor the pool are read
        if self._waits_for_judge(s, campaign):
            return
        since = since_reopen(s, campaign)
        slots = (
            RoleSlots(
                role=name,
                slots=role.max_concurrent,
                open=busy[name],
                attempts=count(s, mine[name].where(attempt(), *since)),
            )
            for name, role in roles.items()
        )
        plan = planned(WORK_POLICIES.selected(cfg.plugins), WorkCase(roles=tuple(slots)))
        if not any(plan.values()) or not (parents := offered(s, campaign, self._kind)):
            return
        for name, role in roles.items():
            for _ in range(plan[name] if runs_left is None else max(min(plan[name], runs_left), 0)):
                total_runs = count(s, campaign_runs(campaign.id).where(done_by(name)))
                resumes = resumed_on(s, campaign.id, name, role, cfg.role_harnesses(name))
                harness = choose_harness(cfg, name, full_harnesses(s, campaign, cfg), total_runs, resumes)
                if harness is None:
                    break
                model = cfg.role_models(name)[harness]
                base = pick(campaign, name, total_runs, parents)
                run = Run(campaign=campaign, role=name, base_candidate_id=base.id, harness=harness, model=model)
                s.add(run)
                s.flush()
                emit(s, RunQueued(harness=harness), TargetRef(RUN, run.id), System.DAEMON)
                s.add(
                    AgentSession(
                        kind=name,
                        campaign_id=campaign.id,
                        subject=TargetRef(RUN, run.id),
                        harness=harness,
                        model=model,
                        reason='a free slot',
                    )
                )
                runs_left = None if runs_left is None else runs_left - 1
