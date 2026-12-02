import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from importlib.metadata import EntryPoints
from pathlib import Path
from unittest.mock import call

import pytest
from dirty_equals import IsStr
from git import Repo
from inline_snapshot import snapshot
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pytest_mock import MockerFixture
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

from piloop import proc
from piloop.actor import Agent, System
from piloop.agents.results import (
    AgentEnded,
    AgentSessionFinished,
    AgentSessionRunning,
    CampaignResults,
    PromptOutcome,
    StartupAnomaly,
    WrapUp,
    extend,
)
from piloop.agents.roles import PILOOP_HINT, compose_brief
from piloop.campaign import campaigns, inbox, ops
from piloop.campaign.campaigns import sync
from piloop.campaign.stop import CancelRequested, left, request_cancel, request_stop
from piloop.config import CampaignConfig, load_campaign_config
from piloop.daemon.loop import Soonest, Turn
from piloop.daemon.scheduler import Scheduler
from piloop.db import sql
from piloop.db.events import emit, has, in_order, latest, payload_of
from piloop.db.models import (
    ENDED,
    OPTIMIZATION,
    AgentSession,
    AgentSessionState,
    Campaign,
    Comment,
    Event,
    EventModel,
    Lease,
    LeaseState,
    Pause,
    PydanticJSON,
    utcnow,
)
from piloop.db.requests import answer, pending
from piloop.db.session import Database
from piloop.db.triggers import DAEMON_ACTOR
from piloop.ids import (
    AgentSessionId,
    CampaignId,
    CampaignStatus,
    CommentId,
    Ending,
    Revision,
    RoleName,
    TargetKind,
    TargetRef,
)
from piloop.otel import Tracer
from piloop.plugins import host as plugins
from piloop.plugins.campaign_type.consumers import BREAKER_HOLDS
from piloop.plugins.campaign_type.contract import CAMPAIGNS, Take
from piloop.plugins.campaign_type.kit.backlog import ops as backlog_ops
from piloop.plugins.campaign_type.kit.backlog.ideas import claimable
from piloop.plugins.campaign_type.kit.backlog.ids import IDEA, IdeaId, IdeaStatus, LinkKind
from piloop.plugins.campaign_type.kit.backlog.tables import Idea, IdeaLink
from piloop.plugins.campaign_type.kit.candidates.ids import CANDIDATE, CandidateId, Origin
from piloop.plugins.campaign_type.kit.candidates.references import import_reference
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.jobs import EVALUATION
from piloop.plugins.campaign_type.kit.evaluation.measure import RemeasureRequested, current_evaluator, request_remeasure
from piloop.plugins.campaign_type.kit.evaluation.submissions import record, submit, submitted
from piloop.plugins.campaign_type.kit.evaluation.tables import Evaluation, Measurement
from piloop.plugins.campaign_type.kit.pool import judging
from piloop.plugins.campaign_type.kit.pool.due import due
from piloop.plugins.campaign_type.kit.pool.pool import best_of
from piloop.plugins.campaign_type.kit.pool.scored import CandidateScored
from piloop.plugins.campaign_type.kit.runs.controller import RunController, close_run, wrap_up_lead
from piloop.plugins.campaign_type.kit.runs.ids import IMPLEMENTER, RUN, RunEnd, RunEnding, RunId, RunStatus
from piloop.plugins.campaign_type.kit.runs.ops import RunEndRequested, end_run, run_of_actor
from piloop.plugins.campaign_type.kit.runs.stop import runs, settle_claims
from piloop.plugins.campaign_type.kit.runs.tables import Run, RunClaim, latest_agent_session, run_of
from piloop.plugins.campaign_type.optimization.planner import OptimizationPlanner, RunQueued
from piloop.plugins.cas.contract import Cas
from piloop.plugins.contribution import Leaving
from piloop.plugins.executor.contract import AGENT, AgentKey, Capacity, Prompt
from piloop.plugins.executor.workers import Workers
from piloop.plugins.fact_source.facts import HOURS, Facts
from piloop.plugins.host import Plugins
from piloop.plugins.launch_policy.fewest_live import FewestLive
from piloop.plugins.role.consumers import Agents
from piloop.plugins.role.contract import ImplementerRole
from piloop.plugins.runtime.contract import Handle
from piloop.plugins.vcs.git import PILOOP, UNCOMMITTED, GitRepository, commands as git
from piloop.settings import AgentSettings, DaemonSettings
from tests.conftest import (
    AUDITOR,
    END_RUN,
    EVALUATE,
    HARNESS_APPEND,
    HARNESS_SLEEPS,
    HARNESS_TWO_COMMITS,
    SETTLE,
    Gate,
    ScriptRuntime,
    active,
    campaigns_of,
    details,
    disk,
    elsewhere,
    escalation_sql,
    events,
    factory,
    home_cas,
    judged,
    live_limit,
    pinned,
    reconfigured,
    register,
    reports,
    run_all,
    score_waiting,
    serving,
    settle,
    span_named,
    store_config,
    wait_for_agent_session_handle,
    wait_until,
    write_toml,
)
from tests.test_actor import ACTORS
from tests.usage.test_usage import PI_ID, store

pytestmark = pytest.mark.usefixtures('auditor')
"""Its agents without a run are an ``AUDITOR``'s."""


def scored(s: Session, candidate: CandidateId) -> bool:
    """Whether the daemon scored ``candidate`` into the pool (``candidate.scored``)."""
    return latest(s, CandidateScored, Event.target == TargetRef(CANDIDATE, candidate)) is not None


def scoring_until(scheduler: Scheduler, db: Database, done: Callable[[], bool]) -> None:
    """Start scoring each submission that waits, as the daemon's pass does (``Planner.remeasure``), until ``done``.

    Unlike ``settle``, it waits for nothing in flight, and it starts no run either.
    """

    def scored_or_done() -> bool:
        score_waiting(scheduler, db)
        return done()

    wait_until(scored_or_done)


def make_scheduler(
    db: Database,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer | None = None,
    plugins: Plugins | None = None,
    *,
    claims: bool = True,
) -> Scheduler:
    """A scheduler whose workers each claim the most urgent claimable idea as their run is queued (``claims``).

    The fake harnesses claim nothing themselves, so ``claims`` stands in for their ``piloop idea claim``.
    """
    tracer = tracer or Tracer(None)
    controller = serving(RunController(db, tracer, tmp_path, factory(runtime), executor=Workers()))
    scheduler = Scheduler(db, controller, tracer, tmp_path, factory(runtime), plugins=plugins)
    if claims:
        planner = campaigns_of(scheduler)._types[OPTIMIZATION]
        object.__setattr__(planner, 'queue', ClaimingQueue(planner.queue))
    return scheduler


@dataclass(frozen=True)
class ClaimingQueue:
    """A planner's ``queue``, then each queued run's worker claims the most urgent claimable idea, as it would."""

    queue: Callable[[Session, Campaign, Facts], None]

    def __call__(self, s: Session, campaign: Campaign, left: Facts) -> None:
        self.queue(s, campaign, left)
        claim_for_queued(s, campaign)


def claim_for_queued(s: Session, campaign: Campaign) -> list[tuple[RunId, int]]:
    """Each queued run of ``campaign`` that claimed nothing claims the most urgent claimable idea, as its worker.

    Returns the runs and the ideas that they claimed, oldest run first.
    """
    claimed: list[tuple[RunId, int]] = []
    unclaimed = select(Run).where(Run.campaign_id == campaign.id, Run.status == RunStatus.QUEUED, ~Run.claims.any())
    for run in s.scalars(unclaimed.order_by(Run.id)).all():
        board = select(Idea).where(Idea.campaign_id == campaign.id, claimable()).order_by(Idea.priority, Idea.id)
        idea, worker = s.scalars(board.limit(1)).first(), latest_agent_session(s, run.id)
        if idea is None or worker is None:
            break
        backlog_ops.claim(s, idea.id, actor=Agent(role=worker.kind, session=worker.id))
        claimed.append((run.id, idea.id))
    return claimed


def request_auditor(db: Database, campaign: Campaign) -> AgentSessionId:
    """Request an agent of ``AUDITOR`` by hand: the test must have installed it (``auditor``)."""
    with db.session() as s:
        agent_session = AgentSession(kind=AUDITOR, campaign_id=campaign.id, reason='by hand')
        s.add(agent_session)
        s.commit()
        return agent_session.id


def add_ideas(
    db: Database,
    campaign: Campaign,
    *titles: str,
    priority: int = 2,
    status: IdeaStatus = IdeaStatus.OPEN,
    after: tuple[int, ...] = (),
    track: str = 'score',
) -> list[int]:
    with db.session() as s:
        ideas = [
            Idea(
                track=track,
                campaign_id=campaign.id,
                title=t,
                hypothesis=t,
                priority=priority,
                status=status,
                created_by='test',
                links=[IdeaLink(target_id=a, kind=LinkKind.AFTER) for a in after],
            )
            for t in titles
        ]
        s.add_all(ideas)
        s.commit()
        return [i.id for i in ideas]


def occupy_the_run_slot(db: Database, campaign: Campaign) -> RunId:
    """A running run of no agent that this daemon knows: it holds the one implementer slot, so no fresh run starts."""
    with db.session() as s:
        run = Run(
            campaign_id=campaign.id,
            base_candidate_id=CandidateId(1),
            harness='script',
            model='m',
            status=RunStatus.RUNNING,
        )
        s.add(run)
        s.commit()
        return run.id


def statuses(db: Database) -> list[IdeaStatus]:
    with db.session() as s:
        return [i.status for i in s.scalars(select(Idea).order_by(Idea.id))]


def timings(db: Database, campaign: Campaign, **seconds: float) -> None:
    """Set the campaign's ``[agents]`` timings, in seconds, over its stored config."""
    with db.session() as s:
        stored = s.get_one(Campaign, campaign.id)
        stored.config = reconfigured(stored.config, agents=seconds)
        s.commit()


def set_config(db: Database, campaign: Campaign, **overrides: object) -> None:
    with db.session() as s:
        s.get_one(Campaign, campaign.id).config = load_campaign_config(Path(campaign.path), **overrides)
        s.commit()


def test_agents_launch_across_campaigns_within_the_executors_agent_slots_fewest_live_first(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Two campaigns of four implementers each, and three agent slots: two go to one campaign, one to the other.

    The slots are free slots: core subtracts only what it took and has not submitted yet, never what the executor runs.
    """
    other_path = tmp_path / 'other' / 'campaign'
    shutil.copytree(campaign.path, other_path)
    for path in (Path(campaign.path), other_path):
        write_toml(path, HARNESS_SLEEPS, max_implementers=4)
    toml = other_path / 'piloop.toml'
    toml.write_text(toml.read_text().replace('name = "demo"', 'name = "other"'))
    Repo(other_path).git.commit('-qam', 'other')
    other = register(db, other_path)
    set_config(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path)
    live_limit(db, 'executor.pools.serve.agents', 3)
    add_ideas(db, campaign, 'a1', 'a2', 'a3')
    add_ideas(db, other, 'b1', 'b2', 'b3')

    launched = run_all(scheduler)
    with db.session() as s:
        by = Counter(s.get_one(AgentSession, i).campaign_id for i in launched)
    assert sorted(by.values()) == [1, 2], by
    assert run_all(scheduler) == [], 'every slot is taken, by agents not submitted yet or by their leases'
    wait_until(lambda: not scheduler._controller.launcher.unsubmitted)
    assert run_all(scheduler) == [], 'the executor counts them once submitted'
    mocker.patch.object(
        scheduler._controller.executor, 'capacity', return_value=Capacity(agents=1, slots={EVALUATION: None})
    )
    assert len(run_all(scheduler)) == 1, 'one free slot: core subtracts nothing that the executor counts'
    scheduler.stop(timeout=5)


def test_a_job_submitted_while_the_scheduler_counts_its_slots_still_takes_one(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """The job leaves core's count as the executor counts it: between the two reads, it must not be in neither."""
    scheduler = make_scheduler(db, runtime, tmp_path)
    unsubmitted = scheduler._controller.launcher.unsubmitted
    unsubmitted.add(AgentSessionId(99))  # an agent that a launch thread is about to submit
    add_ideas(db, campaign, 'a1')

    def submitted_meanwhile() -> Capacity:
        if any(frame.name == '_launch' for frame in traceback.extract_stack()):  # the agents' count, not evaluations'
            unsubmitted.discard(AgentSessionId(99))  # its submit lands after the executor's read: no lease of it there
        return Capacity(agents=1, slots={EVALUATION: None})

    mocker.patch.object(scheduler._controller.executor, 'capacity', side_effect=submitted_meanwhile)
    assert run_all(scheduler) == [], 'its one slot is taken'
    scheduler.stop(timeout=5)


@pytest.mark.usefixtures('submitting')
def test_the_workers_of_free_slots_take_the_open_ideas_most_urgent_first(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    scheduler = make_scheduler(db, runtime, tmp_path)
    (low,) = add_ideas(db, campaign, 'low', priority=3)
    (high,) = add_ideas(db, campaign, 'high', priority=0)

    assert run_all(scheduler) == [1]
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.claims[0].idea_id, run.claims[0].attempt, run.harness, run.model) == (
            high,
            1,
            'script',
            'test-model',
        )
        assert s.get_one(Idea, high).status is IdeaStatus.CLAIMED
        agent_session = s.get_one(AgentSession, 1)
        assert (
            agent_session.kind,
            run_of(agent_session),
            agent_session.harness,
            agent_session.model,
            agent_session.reason,
        ) == (
            IMPLEMENTER,
            1,
            'script',
            'test-model',
            'a free slot',
        )
    assert run_all(scheduler) == [], 'max_concurrent=1: the second idea waits'
    settle(scheduler, db)

    assert run_all(scheduler) == [2]
    settle(scheduler, db)
    scheduler.stop(timeout=1)
    with db.session() as s:
        assert [(i.id, i.status) for i in s.scalars(select(Idea).order_by(Idea.id))] == [
            (low, IdeaStatus.DONE),
            (high, IdeaStatus.DONE),
        ]
        assert [m.metrics['score'] for m in s.scalars(select(Measurement).order_by(Measurement.id))] == [1.0, 2.0, 3.0]
        second = s.get_one(Run, 2)
        assert second.base_candidate_id == 2, 'the second run builds on the best, the first result'
    assert active(scheduler) == []


def queued_runs(db: Database, scheduler: Scheduler, campaign: Campaign) -> list[Run]:
    """Run one ``queue`` of the campaign's planner, and return every run, oldest first."""
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        campaigns_of(scheduler)._planner(p).queue(s, p, left(s, p, p.config))
        s.commit()
    with db.session() as s:
        found = s.scalars(select(Run).options(selectinload(Run.claims)).order_by(Run.id)).all()
        s.expunge_all()
        return list(found)


def test_free_slots_start_fresh_runs_from_the_best_on_the_rotation_within_the_limits_and_leave_the_board(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """The scheduler assigns no idea: each free slot gets a run with none, from the best, whose worker claims one."""
    set_config(
        db,
        campaign,
        plugins={
            'harness': {'use': ['script', 'pi'], 'script': {'model': 'm'}, 'pi': {'model': 'p'}},
            'role': {'implementer': {'max_concurrent': 3}},
            'stop_rule': {'max_runs': 2},
        },
    )
    ideas = add_ideas(db, campaign, 'a', 'b', 'c')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    runs = queued_runs(db, scheduler, campaign)
    assert [(r.claims, r.base_candidate_id, r.harness, r.model) for r in runs] == [
        ([], 1, 'script', 'm'),
        ([], 1, 'pi', 'p'),
    ], 'three free slots, but [stop] max_runs leaves two runs'
    with db.session() as s:
        queued = s.scalars(select(Event).where(has(RunQueued)).order_by(Event.id)).all()
        assert [(e.target_id, payload_of(e, RunQueued)) for e in queued] == [
            (runs[0].id, RunQueued(harness='script')),
            (runs[1].id, RunQueued(harness='pi')),
        ]
        workers = s.scalars(select(AgentSession).order_by(AgentSession.id)).all()
        assert [(run_of(w), w.state, w.harness, w.reason) for w in workers] == [
            (runs[0].id, AgentSessionState.REQUESTED, 'script', 'a free slot'),
            (runs[1].id, AgentSessionState.REQUESTED, 'pi', 'a free slot'),
        ]
        assert [s.get_one(Idea, i).status for i in ideas] == [IdeaStatus.OPEN] * 3, 'the board is untouched'
    assert len(queued_runs(db, scheduler, campaign)) == 2, 'the stop rule leaves no more runs: nothing more'


def test_no_run_starts_while_the_baseline_waits_for_a_measurement_by_a_new_evaluator(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    add_ideas(db, campaign, 'an idea')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        cfg = load_campaign_config(Path(campaign.path), evaluate=['sh', '-c', reports(score='5', size='1')])
        p.config = cfg
        evaluator = current_evaluator(s, p, cfg)
        s.commit()
    assert queued_runs(db, scheduler, campaign) == [], 'the baseline has no score from the new evaluator yet'
    with db.session() as s:
        s.add(Measurement(candidate_id=1, evaluator_id=evaluator.id, metrics={'score': 5, 'size': 1}))
        s.commit()
    [run] = queued_runs(db, scheduler, campaign)
    assert (run.claims, run.base_candidate_id) == ([], 1)


def test_a_run_that_claimed_nothing_ends_and_settles_no_idea(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Its worker committed without a claim, so it submitted nothing: its version is skipped, and no idea changes."""
    (idea,) = add_ideas(db, campaign, 'never claimed')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert run_all(scheduler) == [1]
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=5)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.claims, run.end, run.scoring) == ([], RunEnd.GAVE_UP, False)
        made = s.scalars(select(Candidate).where(Candidate.run_id == 1)).all()
        assert [(c.origin, scored(s, c.id), c.measurements) for c in made] == [(Origin.SKIPPED, False, [])]
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN
        assert s.scalars(select(Comment)).all() == [], 'nothing to settle, so nothing to say'


@pytest.mark.parametrize(
    ('end', 'error', 'made', 'after', 'note'),
    [
        (RunEnd.FINISHED, None, 'scored', IdeaStatus.DONE, None),
        (
            RunEnd.FINISHED,
            None,
            'unscored',
            IdeaStatus.OPEN,
            'open: run#{run} gave the idea back; nothing that it submitted for it has a score; it ended finished',
        ),
        (RunEnd.FAILED, 'exit 1', 'scored', IdeaStatus.DONE, None),
        (RunEnd.FAILED, 'exit 1', None, IdeaStatus.OPEN, 'open: run#{run} gave the idea back; it ended failed: exit 1'),
        (RunEnd.TIMED_OUT, None, None, IdeaStatus.OPEN, 'open: run#{run} gave the idea back; it ended timed_out'),
        (RunEnd.GAVE_UP, 'the window does not fit in memory', 'scored', IdeaStatus.DONE, None),
        (
            RunEnd.GAVE_UP,
            'the window does not fit in memory',
            None,
            IdeaStatus.OPEN,
            'open: run#{run} gave the idea back; it ended gave_up: the window does not fit in memory',
        ),
        (
            RunEnd.DAEMON_STOPPED,
            None,
            None,
            IdeaStatus.OPEN,
            'open: run#{run} gave the idea back; it ended daemon_stopped',
        ),
        (RunEnd.CANCELLED, None, 'scored', IdeaStatus.DONE, None),
        (
            RunEnd.CANCELLED,
            None,
            'unscored',
            IdeaStatus.OPEN,
            'open: run#{run} was cancelled; drop the idea to take it off the board',
        ),
    ],
    ids=[
        'finished',
        'finished-unscored',
        'failed-scored',
        'failed',
        'timed-out',
        'gave-up-scored',
        'gave-up',
        'stopped',
        'cancelled-scored',
        'cancelled',
    ],
)
def test_a_claim_settles_on_its_own_submissions_whatever_the_end_of_its_run(
    db: Database,
    campaign: Campaign,
    end: RunEnd,
    error: str | None,
    made: str | None,
    after: IdeaStatus,
    note: str | None,
) -> None:
    """A claim with a submission that has a score makes its idea done. Else the idea opens again for another worker, and
    a note on the idea says why. A submission for another claim of the run counts for that one only."""
    first, other = add_ideas(db, campaign, 'claimed', 'claimed next')
    with db.session() as s:
        run = Run(campaign_id=campaign.id, base_candidate_id=CandidateId(1), harness='script', model='m')
        s.add(run)
        s.flush()
        worker = AgentSession(kind=IMPLEMENTER, campaign_id=campaign.id, subject=TargetRef(RUN, run.id))
        s.add(worker)
        s.flush()
        me = Agent(role=IMPLEMENTER, session=worker.id)
        backlog_ops.claim(s, IdeaId(first), actor=me)
        backlog_ops.claim(s, IdeaId(other), actor=me)
        assert [c.idea_id for c in run.claims] == [first, other]
        for n, idea in enumerate((first, other) if made is not None else (other,)):
            candidate = Candidate(campaign_id=campaign.id, run_id=run.id, idea_id=idea, tree_sha=f't{n}', revision='r')
            s.add(candidate)
            s.flush()
            record(s, run.id, candidate.id, Revision('r'), IdeaId(idea), me)
            if made == 'scored' or idea == other:
                scored = CandidateScored(track='score', score=1.0, measured=1, best=None, rank=None, told='1.0')
                emit(s, scored, TargetRef(CANDIDATE, candidate.id), System.DAEMON)
        settle_claims(s, close_run(s, run, end, error), end)
        s.commit()
        assert (s.get_one(Idea, first).status, s.get_one(Idea, other).status) == (after, IdeaStatus.DONE)
        notes = [c.body for c in s.scalars(select(Comment).where(Comment.target_id == first))]
        assert notes == ([] if note is None else [note.format(run=run.id)])
        settle_claims(s, run, end)
        assert s.get_one(Idea, first).status is after, 'an idea that the run no longer holds stays as it is'


@pytest.mark.usefixtures('submitting')
def test_an_agent_without_a_run_checks_out_the_best(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    scheduler = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'more')
    assert run_all(scheduler) == [1]
    settle(scheduler, db)
    with db.session() as s:
        best = s.get_one(Candidate, 2)
        found = best_of(s, s.get_one(Campaign, campaign.id))
        assert found is not None and found.id == 2 and best.revision != s.get_one(Candidate, 1).revision
        best_sha = best.revision
    write_toml(Path(campaign.path), '#!/bin/sh\ngit rev-parse HEAD > workspace/head.txt\n')
    set_config(db, campaign)
    agent_session_id = request_auditor(db, campaign)
    assert agent_session_id in run_all(scheduler), 'beside a fresh run in the free implementer slot'
    scheduler.wait(SETTLE)
    head = tmp_path / 'projects' / str(campaign.id) / 'workspace' / 'head.txt'
    assert head.read_text().strip() == best_sha
    assert (
        'checkout of candidate#2, the best.'
        in (tmp_path / 'agent_sessions' / str(agent_session_id) / 'brief.md').read_text()
    )
    # the executor removes it once the agent's result is in, after what waits for the agent returned
    wait_until(lambda: git.worktrees_under(Repo(campaign.path), tmp_path / 'agent_sessions') == [])
    scheduler.stop(timeout=1)


def test_runs_start_on_the_harnesses_of_the_rotation_in_turn(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    write_toml(Path(campaign.path), '#!/bin/sh\ntrue\n')
    cfg = load_campaign_config(
        Path(campaign.path),
        plugins={
            'harness': {'use': ['script', 'pi'], 'script': {'model': 'm'}, 'pi': {'model': 'p'}},
            'role': {'implementer': {'max_concurrent': 3}},
        },
    )
    with db.session() as s:
        s.get_one(Campaign, campaign.id).config = cfg
        s.commit()
    add_ideas(db, campaign, 'a', 'b', 'c')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1, 2, 3]
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=1)
    with db.session() as s:
        assert [(r.harness, r.model) for r in s.scalars(select(Run).order_by(Run.id))] == snapshot(
            [('script', 'm'), ('pi', 'p'), ('script', 'm')]
        )


def test_a_run_of_a_resuming_role_starts_on_the_harness_of_the_roles_last_saved_session(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """With ``continuity = "resume"``, the next run goes to the harness whose session it continues, not the next turn."""
    set_config(
        db,
        campaign,
        plugins={
            'harness': {'use': ['script', 'pi'], 'script': {'model': 'm'}, 'pi': {'model': 'p'}},
            'role': {'implementer': {'max_concurrent': 1, 'continuity': 'resume'}},
        },
    )
    with db.session() as s:
        s.add(
            AgentSession(
                kind=IMPLEMENTER,
                campaign_id=campaign.id,
                harness='pi',
                state=AgentSessionState.EXITED,
                ended_at=utcnow(),
                session_file=home_cas(db).put(b'{}'),
            )
        )
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        campaigns_of(scheduler)._planner(p).queue(s, p, left(s, p, p.config))
        s.commit()
    with db.session() as s:
        assert [r.harness for r in s.scalars(select(Run))] == ['pi'], 'the turn would have been script'


def test_a_harness_at_its_cap_passes_its_turn(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A harness at its ``max_concurrent`` cap passes its turn.

    ``max_concurrent = {claude = N}`` limits a campaign to N Claude agents while other harnesses fill the free slots.
    """
    set_config(
        db,
        campaign,
        plugins={
            'harness': {
                'use': ['script', 'pi'],
                'script': {'model': 'm', 'max_concurrent': 1},
                'pi': {'model': 'p', 'max_concurrent': 2},
            },
            'role': {'implementer': {'max_concurrent': 5}},
        },
    )
    a, b, c, d = add_ideas(db, campaign, 'a', 'b', 'c', 'd')
    with db.session() as s:
        s.add(
            AgentSession(kind=IMPLEMENTER, campaign_id=campaign.id, harness='script', state=AgentSessionState.RUNNING)
        )
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        campaigns_of(scheduler)._planner(p).queue(s, p, left(s, p, p.config))
        s.commit()
    with db.session() as s:
        assert [(r.claims[0].idea_id, r.harness) for r in s.scalars(select(Run).order_by(Run.id))] == [
            (a, 'pi'),
            (b, 'pi'),
        ], "script's turn went to pi; once pi was full too nothing more was queued"
        assert [s.get_one(Idea, i).status for i in (c, d)] == [IdeaStatus.OPEN] * 2


def test_a_requested_worker_whose_harness_reached_its_cap_since_its_run_was_queued_waits(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    set_config(db, campaign, plugins={'harness': {'use': ['script'], 'script': {'model': 'm', 'max_concurrent': 1}}})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    (run,) = queued_runs(db, scheduler, campaign)
    with db.session() as s:
        s.add(AgentSession(kind=AUDITOR, campaign_id=campaign.id, harness='script', state=AgentSessionState.RUNNING))
        s.commit()
    assert run_all(scheduler) == [], 'the auditor took the last script slot first'
    with db.session() as s:
        assert s.get_one(Run, run.id).status is RunStatus.QUEUED
        [worker] = s.scalars(select(AgentSession).where(AgentSession.subject_id == run.id)).all()
        assert worker.state is AgentSessionState.REQUESTED
        assert campaigns_of(scheduler)._planner(s.get_one(Campaign, campaign.id)).take(s, worker, set()) is Take.LAUNCH


def taken(db: Database, scheduler: Scheduler, campaign: Campaign) -> list[AgentSessionId]:
    """Take the campaign's requested agents, as the pass's launches do (``_take``), and return those it took."""
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        found = campaigns_of(scheduler)._take(s, p, CampaignConfig.model_validate(p.config), utcnow())
        s.commit()
    return [w for w, _ in found]


@pytest.mark.parametrize(('cap', 'slots'), [(1, 1), (2, 4), (4, 4)])
def test_the_queued_runs_of_a_capped_harness_launch_up_to_its_cap(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, cap: int, slots: int
) -> None:
    """A queued run's implementer holds its harness's place, but does not count against the cap that it waits on."""
    harness = {'use': ['script'], 'script': {'model': 'm', 'max_concurrent': cap}}
    set_config(db, campaign, plugins={'harness': harness, 'role': {'implementer': {'max_concurrent': slots}}})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert len(queued_runs(db, scheduler, campaign)) == cap, 'the harness is at its cap: no more runs queue'
    assert taken(db, scheduler, campaign) == list(range(1, cap + 1)), 'each queued run launches'
    assert len(queued_runs(db, scheduler, campaign)) == cap, 'the live agents fill the cap: no more runs queue'
    assert taken(db, scheduler, campaign) == []


def test_runs_queued_beyond_a_lowered_cap_launch_up_to_it_and_the_rest_wait_their_turn_before_a_sweep(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Live agents fill the cap, and the queued runs keep their places, oldest first: a sweep waits behind them."""
    implementers = {'implementer': {'max_concurrent': 4}}
    set_config(db, campaign, plugins={'harness': {'use': ['script'], 'script': {'model': 'm'}}, 'role': implementers})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert len(queued_runs(db, scheduler, campaign)) == 4
    capped = {'use': ['script'], 'script': {'model': 'm', 'max_concurrent': 2}}
    set_config(db, campaign, plugins={'harness': capped, 'role': implementers})
    sweep = request_auditor(db, campaign)

    assert taken(db, scheduler, campaign) == [1, 2], 'the oldest two fill the cap'
    assert taken(db, scheduler, campaign) == [], 'the other two wait, and the sweep behind them'

    def end(agent_session_id: int) -> None:
        with db.session() as s:
            ended = s.get_one(AgentSession, agent_session_id)
            ended.state, ended.ended_at = AgentSessionState.EXITED, utcnow()
            s.commit()

    end(1)
    assert taken(db, scheduler, campaign) == [3], 'a free place goes to the next queued run'
    end(2)
    assert taken(db, scheduler, campaign) == [4], 'the last queued run goes first: the sweep waits'
    end(3)
    assert taken(db, scheduler, campaign) == [sweep], 'then the sweep takes the place that is free'
    with db.session() as s:
        assert s.get_one(AgentSession, sweep).harness == 'script'


def test_queued_runs_on_two_capped_harnesses_of_a_rotation_all_launch(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    harness = {
        'use': ['script', 'pi'],
        'script': {'model': 'm', 'max_concurrent': 1},
        'pi': {'model': 'p', 'max_concurrent': 1},
    }
    set_config(db, campaign, plugins={'harness': harness, 'role': {'implementer': {'max_concurrent': 4}}})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert [r.harness for r in queued_runs(db, scheduler, campaign)] == ['script', 'pi']
    assert taken(db, scheduler, campaign) == [1, 2]


def test_a_sweep_passes_over_a_harness_at_its_cap_and_a_pinned_one_stays_requested(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    set_config(
        db,
        campaign,
        plugins={
            'harness': {'use': ['script', 'pi'], 'script': {'model': 'm', 'max_concurrent': 1}, 'pi': {'model': 'p'}},
            'role': {AUDITOR: {'harnesses': ['script', 'pi']}},
        },
    )
    with db.session() as s:
        busy = AgentSession(
            kind=IMPLEMENTER, campaign_id=campaign.id, harness='script', state=AgentSessionState.RUNNING
        )
        s.add_all([busy, AgentSession(kind=AUDITOR, campaign_id=campaign.id, reason='by hand')])
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)

    def take() -> list[AgentSessionId]:
        with db.session() as s:
            p = s.get_one(Campaign, campaign.id)
            taken = campaigns_of(scheduler)._take(s, p, CampaignConfig.model_validate(p.config), utcnow())
            s.commit()
        return [w for w, _ in taken]

    assert take() == [2]
    with db.session() as s:
        assert s.get_one(AgentSession, 2).harness == 'pi', 'script is at its cap: the sweep takes pi'
        ended = s.get_one(AgentSession, 2)
        ended.state, ended.ended_at = AgentSessionState.EXITED, utcnow()
        s.add(AgentSession(kind=AUDITOR, campaign_id=campaign.id, harness='script', reason='pinned'))
        s.commit()
    assert take() == [], 'a sweep pinned to a harness at its cap waits'
    with db.session() as s:
        assert s.get_one(AgentSession, 3).state is AgentSessionState.REQUESTED


def test_a_run_starts_from_the_best_as_of_its_start_not_as_of_the_idea(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A run starts from the best at the time the run starts, not at the time its idea was written."""
    (idea,) = add_ideas(db, campaign, 'written while the baseline was best')
    with db.session() as s:
        s.add(Candidate(campaign_id=campaign.id, tree_sha='b', revision='b'))
        s.flush()
        s.add(Measurement(candidate_id=2, evaluator_id=1, metrics={'score': 9, 'size': 9}))
        s.commit()
    judged(db, campaign.id)
    scheduler = make_scheduler(db, runtime, tmp_path)
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        campaigns_of(scheduler)._planner(p).queue(s, p, left(s, p, p.config))
        s.commit()
    with db.session() as s:
        assert (s.get_one(Run, 1).claims[0].idea_id, s.get_one(Run, 1).base_candidate_id) == (idea, 2)


def remeasured_then_queued(db: Database, scheduler: Scheduler, campaign: Campaign) -> list[tuple[RunId, CandidateId]]:
    """Run the campaign's remeasures, then its queue, in one session as the daemon's pass does; every run and its base."""
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        planner = campaigns_of(scheduler)._planner(p)
        planner.remeasure(s, p)
        planner.queue(s, p, left(s, p, p.config))
        s.commit()
    with db.session() as s:
        return [(r.id, r.base_candidate_id) for r in s.scalars(select(Run).order_by(Run.id))]


def better_by_hand(db: Database, campaign: Campaign) -> CandidateId:
    """Add a candidate that beats the baseline, by hand: the best waits for the best rule's answer."""
    with db.session() as s:
        candidate = Candidate(campaign_id=campaign.id, tree_sha='b', revision='b')
        s.add(candidate)
        s.flush()
        s.add(Measurement(candidate_id=candidate.id, evaluator_id=1, metrics={'score': 9, 'size': 9}))
        s.commit()
        return candidate.id


def test_no_run_queues_on_the_best_before_the_best_rule_judged_a_new_one(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run queued while the judge asks the rule would start from the best before its answer: it waits for the answer.

    The pass that starts the judge queues nothing, and the judge's end wakes the pass that does.
    """
    set_config(db, campaign, plugins={'role': {'implementer': {'max_concurrent': 1}}})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    planner = campaigns_of(scheduler)._types[OPTIMIZATION]
    assert isinstance(planner, OptimizationPlanner)
    controller = planner._controller
    gate = Gate()
    monkeypatch.setattr(controller, 'judge', gate.wrap(controller.judge))
    better = better_by_hand(db, campaign)

    assert remeasured_then_queued(db, scheduler, campaign) == [], 'the rule has not answered: no run starts yet'
    assert gate.entered.wait(SETTLE), 'the pass started the judge'
    gate.release.set()
    scheduler.wait(SETTLE)
    with db.session() as s:
        best = best_of(s, s.get_one(Campaign, campaign.id))
        assert best is not None and best.id == better, 'the rule kept it'
    assert remeasured_then_queued(db, scheduler, campaign) == [(1, better)], 'the run starts from the best it kept'


def test_a_judge_that_fails_holds_the_runs_for_one_pass_and_the_rule_is_asked_again(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A judge that fails leaves its case waiting: the runs start from the best before it, and never wait for ever.

    Each pass asks the rule again, and once a judge ends without a failure, the runs wait for the rule again.
    """
    set_config(db, campaign, plugins={'role': {'implementer': {'max_concurrent': 1}}})
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    planner = campaigns_of(scheduler)._types[OPTIMIZATION]
    assert isinstance(planner, OptimizationPlanner)
    asked: list[CampaignId] = []
    real = judging.judge

    def fails_twice(db: Database, cas: Cas, campaign_id: CampaignId) -> None:
        asked.append(campaign_id)
        if len(asked) > 2:
            return real(db, cas, campaign_id)
        raise OperationalError('judge', {}, Exception('disk I/O error'))

    gate = Gate()
    monkeypatch.setattr(judging, 'judge', gate.wrap(fails_twice))
    better = better_by_hand(db, campaign)

    assert remeasured_then_queued(db, scheduler, campaign) == [], 'the judge has not answered yet'
    gate.release.set()
    scheduler.wait(SETTLE)
    assert remeasured_then_queued(db, scheduler, campaign) == [(1, 1)], 'it failed: the run starts from the baseline'
    scheduler.wait(SETTLE)
    assert campaign.id in planner._failed
    assert remeasured_then_queued(db, scheduler, campaign) == [(1, 1)], 'no free slot'
    scheduler.wait(SETTLE)
    assert asked == [campaign.id] * 3, 'each pass asks the rule again'
    assert campaign.id not in planner._failed, 'it answered: the runs wait for the rule again'
    with db.session() as s:
        best = best_of(s, s.get_one(Campaign, campaign.id))
        assert best is not None and best.id == better


@pytest.mark.usefixtures('submitting')
def test_a_held_idea_waits_for_every_prerequisite_then_starts_from_the_best(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    (first,) = add_ideas(db, campaign, 'first', priority=3)
    (second,) = add_ideas(db, campaign, 'second', priority=4)
    (third,) = add_ideas(db, campaign, 'third', priority=0, after=(first, second))
    scheduler = make_scheduler(db, runtime, tmp_path)

    assert run_all(scheduler) == [1]
    with db.session() as s:
        assert s.get_one(Run, 1).claims[0].idea_id == first, (
            'the urgent idea is held, so the lower priorities run first'
        )
        assert s.get_one(Idea, third).status is IdeaStatus.OPEN, 'skipped, not touched'
    settle(scheduler, db)
    assert run_all(scheduler) == [2]
    with db.session() as s:
        assert s.get_one(Run, 2).claims[0].idea_id == second, 'one prerequisite done is not enough'
        assert s.get_one(Idea, third).status is IdeaStatus.OPEN
    settle(scheduler, db)
    with db.session() as s:
        best = best_of(s, s.get_one(Campaign, campaign.id))
        assert best is not None and best.id == 3, 'scores 2, then 3'
        # a commit outside any run scores best: the best is now candidate#4, which no prerequisite made
        sha = s.get_one(Candidate, 3).revision
        s.add(Candidate(campaign_id=campaign.id, tree_sha='h', revision=sha))
        s.flush()
        s.add(Measurement(candidate_id=4, evaluator_id=1, metrics={'score': 9, 'size': 9}))
        s.commit()
    judged(db, campaign.id)  # as the daemon's pass does after a row by hand: no run starts before the rule's answer

    assert run_all(scheduler) == [3]
    settle(scheduler, db)
    scheduler.stop(timeout=1)
    with db.session() as s:
        run = s.get_one(Run, 3)
        assert (run.claims[0].idea_id, run.base_candidate_id) == (third, 4), 'the best, as of the start of the run'
        assert s.get_one(Idea, third).status is IdeaStatus.DONE


def test_an_after_link_holds_an_idea_until_its_prerequisite_is_done_or_dropped_and_parks_nothing(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A prerequisite that is done, kept or not, or dropped frees its dependents. One that is claimed or open holds
    them, through a chain too. Nothing changes their status."""
    (dropped, nothing, claimed) = add_ideas(db, campaign, 'dropped', 'kept nothing', 'claimed')
    with db.session() as s:
        for idea_id, status in (
            (dropped, IdeaStatus.DROPPED),
            (nothing, IdeaStatus.DONE),
            (claimed, IdeaStatus.CLAIMED),
        ):
            s.get_one(Idea, idea_id).status = status
        s.commit()
    stop_by_hand(tmp_path, campaign)  # bookkeeping happens, nothing launches
    (after_dropped, after_claimed) = add_ideas(db, campaign, 'after dropped', 'after claimed')
    (after_nothing,) = add_ideas(db, campaign, 'after kept nothing', after=(nothing,))
    (chained,) = add_ideas(db, campaign, 'after after dropped', after=(after_dropped,))
    with db.session() as s:
        s.add(IdeaLink(idea_id=after_dropped, target_id=dropped, kind=LinkKind.AFTER))
        s.add(IdeaLink(idea_id=after_claimed, target_id=claimed, kind=LinkKind.AFTER))
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)

    assert run_all(scheduler) == []
    with db.session() as s:
        dependents = (after_dropped, after_claimed, after_nothing, chained)
        assert [s.get_one(Idea, i).status for i in dependents] == [IdeaStatus.OPEN] * 4, 'nothing is parked'
        assert set(s.scalars(select(Idea.id).where(claimable()))) == {after_dropped, after_nothing}, (
            'a dropped or a done prerequisite frees its dependents; a claimed one, or an open one up the chain, holds'
        )
        assert s.scalars(select(Comment)).all() == [], 'and nothing is escalated'


def test_reap(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store(tmp_path, 'pi', PI_ID, cwd=tmp_path / 'agent_sessions' / '2' / 'worktree')
    (idea,) = add_ideas(db, campaign, 'stale')
    repo = Repo(campaign.path)
    with db.session() as s:
        s.add(
            Run(
                campaign_id=campaign.id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea, attempt=1)],
            )
        )
        s.flush()  # the run first: the unit of work orders unrelated mappers by name
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=campaign.id,
                subject=TargetRef(RUN, 1),
                harness='script',
                model='m',
                runtime='subprocess',
                handle={},
                state=AgentSessionState.STARTING,  # mid-start: nothing to re-attach to
                log_dir='x',
                session_id='no-spec-to-read-it-with',
            )
        )
        s.get_one(Idea, idea).status = IdeaStatus.CLAIMED
        evaluator = s.get_one(Campaign, campaign.id).evaluator_id
        assert evaluator is not None
        s.add(Evaluation(candidate_id=1, evaluator_id=evaluator, started_at=utcnow()))
        s.commit()
        s.add(
            AgentSession(
                kind=AUDITOR,
                campaign_id=campaign.id,
                harness='pi',
                model='m',
                runtime='subprocess',
                handle={},
                state=AgentSessionState.STARTING,
                log_dir='y',
                session_id=PI_ID,
            )
        )
        s.add(
            AgentSession(
                kind=AUDITOR,
                campaign_id=campaign.id,
                harness='pi',
                model='m',
                runtime='subprocess',
                handle={},
                state=AgentSessionState.RUNNING,
                log_dir='z',  # running, but its worktree is gone: nothing to re-attach to either
                session_id='a-session-whose-file-is-gone',
            )
        )
        s.commit()
    wt = tmp_path / 'runs' / '1' / 'worktree'
    sweep_wt = tmp_path / 'agent_sessions' / '2' / 'worktree'
    for path in (wt, sweep_wt):
        path.parent.mkdir(parents=True)
        repo.git.worktree('add', '--detach', str(path), 'HEAD')

    make_scheduler(db, runtime, tmp_path).reap()

    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.STALE)
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN, 'a crash is not an attempt: its only one remains'
        assert s.get_one(AgentSession, 1).state is AgentSessionState.KILLED
        sweep = s.get_one(AgentSession, 2)
        assert sweep.state is AgentSessionState.KILLED
        assert sweep.usage is not None and sweep.usage.total == 16478, (
            'a reaped agent spent tokens too: read from its session file as the row closes, so max_tokens sees them'
        )
        gone = s.get_one(AgentSession, 3)
        assert (gone.state, gone.usage) == (AgentSessionState.KILLED, None), (
            'a session file not found leaves usage NULL'
        )
        assert s.scalars(select(Evaluation)).all() == [], (
            'its evaluator died with the daemon: its measurement is asked again'
        )
    assert not wt.exists() and not sweep_wt.exists(), "the run's and the sweep's worktrees are both removed"
    assert len(runtime.killed) == 3, 'the stale implementer processes were asked to stop'


def test_reap_tolerates_a_runtime_that_cannot_kill(
    db: Database,
    runtime: ScriptRuntime,
    tmp_path: Path,
    mocker: MockerFixture,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    with db.session() as s:
        s.add(
            AgentSession(
                kind=AUDITOR,
                harness='pi',
                model='m',
                runtime='subprocess',
                handle={},
                state=AgentSessionState.RUNNING,
                log_dir='x',
            )
        )
        s.commit()
    mocker.patch.object(runtime, 'kill', side_effect=RuntimeError('gone'))
    make_scheduler(db, runtime, tmp_path, tracer).reap()
    assert events(spans, 'agent_session.kill_failed') == [{'agent_session': 1, 'error': 'gone'}]
    assert span_named(spans, 'piloop.reap').events[0].name == 'agent_session.kill_failed', 'attached to the reap span'
    with db.session() as s:
        assert s.get_one(AgentSession, 1).state is AgentSessionState.KILLED


def test_reap_survives_a_deleted_campaign(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    (idea,) = add_ideas(db, campaign, 'stale')
    with db.session() as s:
        s.get_one(Campaign, campaign.id).path = str(tmp_path / 'gone')
        s.add(
            Run(
                campaign_id=campaign.id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea, attempt=1)],
            )
        )
        s.commit()
    make_scheduler(db, runtime, tmp_path, tracer).reap()
    with db.session() as s:
        assert s.get_one(Run, 1).status is RunStatus.FAILED
    assert events(spans, 'worktrees.orphaned') == [
        {'agent_dir': str(tmp_path / 'runs' / '1'), 'campaign_path': str(tmp_path / 'gone')}
    ]


@pytest.mark.usefixtures('no_fresh_runs')  # a free slot's worker would start a process that the stop then kills
def test_serve_stops(db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path) -> None:
    scheduler = make_scheduler(db, runtime, tmp_path)
    t = threading.Thread(target=scheduler.serve)
    t.start()
    scheduler.stop(timeout=5)
    t.join(timeout=5)
    assert not t.is_alive()


@dataclass
class SlowLifecycle:
    """A lifecycle whose stop waits out the whole timeout that it is given, and records it."""

    given: list[float] = field(default_factory=list)

    def start(self) -> None: ...

    def in_flight(self) -> dict[str, Future[None]]:
        return {}

    def stop(self, leaving: Leaving, timeout: float) -> None:
        self.given.append(timeout)
        time.sleep(timeout)


@pytest.mark.usefixtures('no_fresh_runs')
def test_the_waits_of_a_stop_share_its_timeout(db: Database, runtime: ScriptRuntime, tmp_path: Path) -> None:
    """Each wait had the whole timeout: two slow lifecycles made a stop of 30 s take 60, and ``piloop stop`` gave up."""
    scheduler = make_scheduler(db, runtime, tmp_path)
    slow = SlowLifecycle()
    scheduler.contributions = replace(scheduler.contributions, lifecycles=(slow, slow))
    started = time.monotonic()
    scheduler.stop(timeout=0.5)
    assert time.monotonic() - started < 1.0
    assert slow.given[1] < 0.1, slow.given


class HeldEvent(threading.Event):
    """A stop event whose lock its loop holds, as inside ``wait``: setting it would wait for that lock forever."""

    def set(self) -> None:
        raise AssertionError('the lock of the event is held by the thread that the signal interrupted')


def test_a_signal_during_the_loops_wait_ends_it_at_once(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGTERM handler runs on the main thread, also while the loop holds its stop event's lock inside ``wait``.

    ``Event.set`` in the handler then waited for that lock forever, and ``piloop stop`` gave up after 30 s.
    """
    scheduler = make_scheduler(db, runtime, tmp_path)
    monkeypatch.setattr(scheduler, '_stop', HeldEvent())
    previous = signal.signal(signal.SIGUSR2, lambda *_: scheduler.interrupt())
    started = time.monotonic()
    try:
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGUSR2)).start()
        scheduler.serve()
    finally:
        signal.signal(signal.SIGUSR2, previous)
    assert time.monotonic() - started < 10, 'the wait ends at the signal'


def test_the_loop_ends_once_its_home_is_gone(db: Database, runtime: ScriptRuntime, tmp_path: Path) -> None:
    home = tmp_path / 'home'
    home.mkdir()
    controller = RunController(db, Tracer(None), home, factory(runtime), executor=Workers())
    scheduler = Scheduler(db, controller, Tracer(None), home, daemon=DaemonSettings(home_check=timedelta(seconds=0.05)))
    threading.Timer(0.5, shutil.rmtree, (home,)).start()
    try:
        scheduler.serve()
    finally:
        scheduler.stop(timeout=5)
    assert not home.exists(), 'it ran until the home was gone'


def test_a_signal_during_start_up_ends_the_loop_before_its_first_turn(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = make_scheduler(db, runtime, tmp_path)

    def no_turn(_turn: Turn) -> None:
        raise AssertionError('no turn after the signal')

    monkeypatch.setattr(scheduler.loop, 'run_all', no_turn)
    scheduler.interrupt()
    scheduler.serve()


def test_a_dead_thread_is_traced_and_its_row_closed(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
    mocker: MockerFixture,
) -> None:
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    mocker.patch.object(scheduler._controller, 'execute', side_effect=RuntimeError('thread broke'))
    wake = mocker.spy(scheduler.loop, 'wake')
    add_ideas(db, campaign, 'x')
    run_all(scheduler)
    scheduler.wait(SETTLE)
    assert active(scheduler) == []
    wait_until(lambda: call(CAMPAIGNS) in wake.call_args_list, 'the end of its thread wakes the pass to fill its slot')
    died = span_named(spans, 'agent_session.thread_died')
    assert dict(died.attributes or {}) == {'agent_session': 1, 'error': 'thread broke'}, 'no open span: it gets its own'
    with db.session() as s:
        agent_session = s.get_one(AgentSession, 1)
    assert (agent_session.state, agent_session.error) == (AgentSessionState.KILLED, 'RuntimeError: thread broke')


def test_a_tick_reads_no_entry_points(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installed packages do not change while a process runs: a tick reads each campaign's config without a scan."""
    plugins.compose(*plugins.declared())  # what the daemon's preflight loads before it serves
    scheduler = make_scheduler(db, runtime, tmp_path)
    run_all(scheduler)
    scans: list[str] = []
    found = plugins.entry_points

    def entry_points(*, group: str) -> EntryPoints:
        scans.append(group)
        return found(group=group)

    monkeypatch.setattr(plugins, 'entry_points', entry_points)
    run_all(scheduler)
    run_all(scheduler)
    assert scans == []


def test_invalid_campaign_config_is_skipped_not_fatal(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    store_config(db, campaign.id, {})
    assert run_all(make_scheduler(db, runtime, tmp_path, tracer)) == []
    assert dict(span_named(spans, 'campaign.invalid_config').attributes or {})['campaign'] == 'demo'


def test_reap_leaves_a_human_decision_alone(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    (idea,) = add_ideas(db, campaign, 'parked meanwhile')
    with db.session() as s:
        s.add(
            Run(
                campaign_id=campaign.id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea, attempt=1)],
            )
        )
        s.get_one(Idea, idea).status = IdeaStatus.DROPPED
        s.commit()
    make_scheduler(db, runtime, tmp_path).reap()
    with db.session() as s:
        assert s.get_one(Idea, idea).status is IdeaStatus.DROPPED


IMPLEMENTER_TIMEOUT = 60
"""The role timeout of the stop tests' implementers, which a stop must not wait out."""


def test_stop_kills_in_flight_implementers_and_fails_their_runs(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    write_toml(Path(campaign.path), HARNESS_SLEEPS, implementer_timeout=IMPLEMENTER_TIMEOUT)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    assert run_all(scheduler) == [1]
    handle = wait_for_agent_session_handle(db)
    pid_file = tmp_path / 'runs' / '1' / 'child.pid'
    wait_until(lambda: pid_file.is_file() and pid_file.read_text().strip())  # the agent writes it after it starts
    child_pid = int(pid_file.read_text())

    started = time.monotonic()
    scheduler.stop(timeout=10)
    # the contract: stop() kills what runs, it does not wait for the role timeout; how fast it kills depends on the host
    assert time.monotonic() - started < IMPLEMENTER_TIMEOUT, 'stop() does not wait for implementer_timeout'
    assert proc.started(int(str(handle['pid']))) is None and proc.started(child_pid) is None
    assert active(scheduler) == []
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.DAEMON_STOPPED)
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN
        assert (s.get_one(AgentSession, 1).state, s.get_one(AgentSession, 1).error) == (
            AgentSessionState.KILLED,
            RunEnd.DAEMON_STOPPED,
        )
        [(_, finished)] = in_order(s, AgentSessionFinished, Event.target_id == 1)
        assert finished.state is AgentSessionState.KILLED, 'its event says what its row says'
        assert s.scalars(select(Candidate).where(Candidate.run_id == 1)).all() == [], 'no scoring after stop'
    assert not (tmp_path / 'runs' / '1' / 'worktree').exists()
    assert dict(span_named(spans, 'run.aborted').attributes or {}) == {'run': 1, 'end': RunEnd.DAEMON_STOPPED}
    traced = dict(span_named(spans, 'piloop.run').attributes or {})
    assert (traced['status'], traced['end']) == (RunStatus.FAILED, RunEnd.DAEMON_STOPPED), "the row's values"


def test_stop_keeps_the_work_of_the_runs_it_cuts_and_ends_their_claims(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A stop pins the commits and the uncommitted work of the runs it ends, as ``recovered`` candidates.

    The claim ends with the run: the idea is open again, and the next run starts from the best, as every run does.
    """
    harness = (
        '#!/bin/sh\necho step >> solve.txt\ngit commit -qam "step"\necho draft >> solve.txt\n'
        'sleep 30 &\necho $! > ../child.pid\nwait\n'
    )
    write_toml(Path(campaign.path), harness, implementer_timeout=60)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    pid_file = tmp_path / 'runs' / '1' / 'child.pid'
    wait_until(pid_file.exists)
    scheduler.stop(timeout=10)

    repo = Repo(campaign.path)
    step, head = pinned(repo, 'refs/piloop/demo/r1/')
    assert repo.commit(step).summary == 'step'
    recovered = repo.commit(head)
    assert recovered.summary == UNCOMMITTED and recovered.tree['solve.txt'].data_stream.read().endswith(
        b'step\ndraft\n'
    ), 'the uncommitted line is its own recovered commit, as for any run'
    with db.session() as s:
        cut = s.scalars(select(Candidate).where(Candidate.run_id == 1).order_by(Candidate.id)).all()
        assert [(c.revision, c.origin) for c in cut] == [(step, Origin.RECOVERED), (head, Origin.RECOVERED)]
        assert not any(scored(s, c.id) for c in cut)
        assert all(c.measurements == [] for c in cut), 'never measured'
        assert (s.get_one(Run, 1).end, s.get_one(Idea, idea).status) == (RunEnd.DAEMON_STOPPED, IdeaStatus.OPEN)
        assert [c.body for c in s.scalars(select(Comment).where(Comment.author == DAEMON_ACTOR))] == [
            'open: run#1 gave the idea back; it ended daemon_stopped'
        ]

    assert run_all(make_scheduler(db, runtime, tmp_path)) == [2]
    with db.session() as s:
        assert (s.get_one(Run, 2).claims[0].idea_id, s.get_one(Run, 2).base_candidate_id) == (idea, 1), 'from the best'


def test_a_cut_commit_of_a_known_tree_is_that_candidate(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A cut commit of a known tree, here the base's, is that candidate, and the claim ends with the run."""
    harness = '#!/bin/sh\ngit commit -q --allow-empty -m "same tree"\nsleep 30 &\necho $! > ../child.pid\nwait\n'
    write_toml(Path(campaign.path), harness, implementer_timeout=60)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    wait_until((tmp_path / 'runs' / '1' / 'child.pid').exists)
    scheduler.stop(timeout=10)
    with db.session() as s:
        assert s.scalars(select(Candidate).where(Candidate.run_id == 1)).all() == [], 'the base, not a new candidate'
        assert s.get_one(Candidate, 1).origin is Origin.BASELINE
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN


@pytest.mark.usefixtures('daemon_api')
@pytest.mark.parametrize('escalated', [False, True])
def test_a_stop_after_the_implementer_ended_its_run_scores_it_on_the_next_start_and_never_requeues_its_idea(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, escalated: bool
) -> None:
    """An implementer that ended its run has handed it off, even when a job of its own keeps the run open.

    A stop then closes the run as succeeded instead of returning the idea to ``open``, which would start a second run
    of the same work. The commits are pinned and the next daemon scores its submission and settles the idea, as for
    any run whose scoring a stop cut. An escalation that the implementer left open changes none of this.
    """
    note = (
        "INSERT INTO comments (target_kind, target_id, author, kind, body) VALUES ('idea', 1, 'implementer#1', 'note',"
        " 'the handoff is in workspace/HANDOFF.md')"
    )
    ask = escalation_sql('idea', 1, 'implementer#1')
    harness = (
        f'#!/bin/sh\necho step >> solve.txt\ngit commit -qam "step"\n{PILOOP_HINT} sql "{note}"\n'
        + (f'{PILOOP_HINT} sql "{ask}"\n' if escalated else '')
        + END_RUN
        + 'sleep 30 &\necho $! > ../child.pid\nwait\n'
    )
    write_toml(Path(campaign.path), harness, implementer_timeout=60)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    pid_file = tmp_path / 'runs' / '1' / 'child.pid'
    wait_until(pid_file.exists)
    scheduler.stop(timeout=10)

    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.end, run.error, run.scoring) == (RunEnd.FINISHED, None, True)
        assert s.get_one(Idea, idea).status is IdeaStatus.CLAIMED, 'not ready: a second run would redo the work'
        notes = s.scalars(select(Comment).where(Comment.author == DAEMON_ACTOR)).all()
        assert notes == [], 'its commits are scored, so no note sends the next run to them'
    repo = Repo(campaign.path)
    assert [repo.commit(f'refs/piloop/demo/r1/{pin}').summary for pin in ('0', 's0')] == ['step', 'step'], (
        'pinned as the version of the run and as its submission'
    )

    restarted = make_scheduler(db, runtime, tmp_path)
    restarted.reap()
    settle(restarted, db)
    with db.session() as s:
        [candidate] = s.scalars(select(Candidate).where(Candidate.run_id == 1)).all()
        assert (candidate.summary, scored(s, candidate.id)) == ('step', True)
        assert s.get_one(Idea, idea).status is IdeaStatus.DONE
        assert s.get_one(Run, 1).scoring is False


def test_reap_kills_an_agent_that_no_executor_adopts(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A running agent that a previous daemon left with no job (no lease, no worktree) outlives it: the reap kills it."""
    agent = subprocess.Popen(['sleep', '60'], start_new_session=True)
    with db.session() as s:
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=campaign.id,
                harness='pi',
                model='m',
                runtime='subprocess',
                handle={
                    'pid': agent.pid,
                    'start_time': proc.started(agent.pid),
                    'log_dir': str(tmp_path),
                    'token': 't',
                },
                state=AgentSessionState.RUNNING,
                log_dir='x',
            )
        )
        s.commit()
    controller = RunController(db, Tracer(None), tmp_path, factory(runtime), executor=Workers())
    scheduler = Scheduler(db, controller, Tracer(None), tmp_path)
    scheduler.reap()
    scheduler.stop(timeout=5)
    assert agent.wait(timeout=5) == -signal.SIGKILL
    with db.session() as s:
        assert s.get_one(AgentSession, 1).state is AgentSessionState.KILLED


def test_a_hand_over_leaves_a_sweep_running_and_the_next_scheduler_re_attaches_to_it(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """An in-place restart during a sweep keeps the sweep's agent and worktree, and the next daemon closes its row."""
    hold = tmp_path / 'hold'
    hold.touch()
    write_toml(Path(campaign.path), f'#!/bin/sh\necho $$ > ../agent.pid\nwhile [ -f {hold} ]; do sleep 0.05; done\n')
    set_config(db, campaign)
    agent_session_id = request_auditor(db, campaign)
    first = make_scheduler(db, runtime, tmp_path)
    assert agent_session_id in run_all(first)
    sweep_dir = tmp_path / 'agent_sessions' / str(agent_session_id)
    wait_until((sweep_dir / 'agent.pid').exists)
    first.hand_over(timeout=5)
    with db.session() as s:
        assert s.get_one(AgentSession, agent_session_id).state is AgentSessionState.RUNNING
    assert (sweep_dir / 'worktree').is_dir()

    second = make_scheduler(db, ScriptRuntime(), tmp_path)
    second.reap()
    hold.unlink()
    second.wait(SETTLE)
    first.wait(SETTLE)
    with db.session() as s:
        sweep = s.get_one(AgentSession, agent_session_id)
        assert (sweep.state, sweep.error) == (AgentSessionState.EXITED, None)
    wait_until(lambda: not (sweep_dir / 'worktree').exists())  # once its result is in
    second.stop(timeout=5)


def test_a_wait_that_runs_out_names_what_is_still_in_flight(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    monkeypatch.setattr('piloop.plugins.vcs.git.commands.add_worktree', gate.wrap(git.add_worktree))
    scheduler = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'x')
    assert run_all(scheduler) == [1]
    assert gate.entered.wait(10)
    with pytest.raises(TimeoutError, match=r'^still in flight after 0.1 s: agent_session#1$'):
        scheduler.wait(0.1)
    gate.release.set()
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=5)


def test_stop_before_the_implementer_starts_never_starts_it(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = Gate()
    monkeypatch.setattr('piloop.plugins.vcs.git.commands.add_worktree', gate.wrap(git.add_worktree))
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    (idea,) = add_ideas(db, campaign, 'x')
    run_all(scheduler)
    assert gate.entered.wait(10)
    started = time.monotonic()
    scheduler.stop(timeout=0.5)  # the worker makes the worktree, before it starts the agent
    assert time.monotonic() - started < 3
    gate.release.set()
    scheduler.wait(SETTLE)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.DAEMON_STOPPED)
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN
        agent_session = s.get_one(AgentSession, 1)
        assert (agent_session.state, agent_session.error, agent_session.handle) == (
            AgentSessionState.KILLED,
            RunEnd.DAEMON_STOPPED,
            {},
        ), 'closed by stop(); nothing was started'
        assert s.scalars(select(Lease.state)).all() == [LeaseState.CANCELLED], 'no worker reports it'

    wait_until(lambda: not (tmp_path / 'runs' / '1' / 'worktree').exists())  # the worker's, once its start returns
    assert events(spans, 'agent_session.kill_failed') == [], 'a row without a process is not asked to die'
    traced = dict(span_named(spans, 'piloop.run').attributes or {})
    assert (traced['status'], traced['end']) == (RunStatus.FAILED, RunEnd.DAEMON_STOPPED)
    assert dict(span_named(spans, 'piloop.agent').attributes or {})['state'] == 'killed'


def test_stop_waits_for_a_start_in_flight_then_kills_the_implementer(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_toml(Path(campaign.path), HARNESS_SLEEPS, implementer_timeout=60)
    set_config(db, campaign)
    gate = Gate()
    monkeypatch.setattr(runtime, 'start', gate.wrap(runtime.start))
    scheduler = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'long')
    run_all(scheduler)
    assert gate.entered.wait(10)
    stopper = threading.Thread(target=scheduler.stop, args=(10,))
    stopper.start()

    def row() -> tuple[AgentSessionState, object]:
        with db.session() as s:
            agent_session = s.get_one(AgentSession, 1)
            return agent_session.state, agent_session.handle

    # The stop writes the row from its own thread: on a slow machine that takes longer than any fixed wait.
    wait_until(lambda: row()[0] is AgentSessionState.ENDING, 'the stop on the row')
    assert row() == (AgentSessionState.ENDING, {}), 'the stop is on the row before its kill'
    assert stopper.is_alive(), 'stop() waits for the handle to be published'
    gate.release.set()
    stopper.join(10)
    assert not stopper.is_alive()
    with db.session() as s:
        agent_session = s.get_one(AgentSession, 1)
        assert (agent_session.state, agent_session.error) == (AgentSessionState.KILLED, RunEnd.DAEMON_STOPPED)
        assert proc.started(int(str(agent_session.handle['pid']))) is None
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.DAEMON_STOPPED)
    assert active(scheduler) == []


@pytest.mark.usefixtures('daemon_api')
def test_stop_kills_the_evaluator_and_scores_nothing_more(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    pid_file = tmp_path / 'evaluator.pid'
    write_toml(Path(campaign.path), HARNESS_TWO_COMMITS + END_RUN)
    # by a rename: `>` creates the file before echo writes it, and the test would read it empty
    set_config(
        db, campaign, evaluate=['sh', '-c', f'echo $$ > {pid_file}.part; mv {pid_file}.part {pid_file}; exec sleep 30']
    )
    with db.session() as s:  # the new evaluator measured the baseline: what it measures now is the submission
        p = s.get_one(Campaign, campaign.id)
        evaluator = current_evaluator(s, p, p.config)
        s.add(Measurement(candidate_id=1, evaluator_id=evaluator.id, metrics={'score': 1, 'size': 1}))
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    add_ideas(db, campaign, 'two commits')
    run_all(scheduler)
    # the submission is scored while its implementer works on: wait for the run to close too
    scoring_until(scheduler, db, lambda: pid_file.exists() and run_closed(db, RunId(1)))
    pid = int(pid_file.read_text())

    started = time.monotonic()
    scheduler.stop(timeout=10)
    assert time.monotonic() - started < 3, 'stop() does not wait for evaluate_timeout'
    assert proc.started(pid) is None
    assert active(scheduler) == []
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.error) == (RunStatus.SUCCEEDED, None), 'closed when its implementer ended'
        assert s.get_one(Idea, 1).status is IdeaStatus.CLAIMED, (
            'its run finished and only its scoring was cut: the next daemon scores it, the idea is not run again'
        )
        assert s.get_one(AgentSession, 1).state is AgentSessionState.EXITED, (
            'the implementer had finished; only scoring was cut'
        )
        made = s.scalars(select(Candidate).where(Candidate.run_id == 1).order_by(Candidate.id)).all()
        assert [(c.summary, c.origin, scored(s, c.id), c.measurements) for c in made] == [
            ('second', Origin.RUN, False, []),
            ('first', Origin.SKIPPED, False, []),
        ], 'its submission is a candidate first, its other commit is skipped; the measurement was killed'
    measured = [sp for sp in spans.get_finished_spans() if sp.name == 'piloop.measure']
    assert len(measured) == 1, 'the commit that it did not submit is never measured'
    assert dict(measured[0].attributes or {})['status'] == 'cancelled'
    traced = dict(span_named(spans, 'piloop.run').attributes or {})
    assert (traced['status'], traced['end']) == (RunStatus.SUCCEEDED, RunEnd.FINISHED), 'only its scoring was cut'
    assert not (tmp_path / 'runs' / '1' / 'worktree').exists()
    assert list((tmp_path / 'runs' / '1').glob('submission-*/eval/lease-*/worktree')) == []


@pytest.mark.usefixtures('daemon_api')
def test_a_restart_during_an_evaluation_scores_the_run_on_start_and_never_runs_its_idea_again(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """After a restart during an evaluation, the next daemon scores the run's submission and does not run its idea again.

    The next daemon scores the submission that the restart cut, and settles the idea once.
    """
    hold = tmp_path / 'hold'
    hold.touch()
    write_toml(Path(campaign.path), HARNESS_TWO_COMMITS + END_RUN)
    # the baseline, the run's bar under this new evaluator, is measured at once: the cut is in the run's own evaluation
    held = f'[ -f {hold} ] && [ $(wc -l < solve.txt) -gt 1 ]'
    wait_then_score = f'while {held}; do sleep 0.05; done'
    set_config(
        db, campaign, evaluate=['sh', '-c', f'{wait_then_score}; {reports(score="$(wc -l < solve.txt)", size="1")}']
    )
    first = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'two commits')
    run_all(first)
    run_dir = tmp_path / 'runs' / '1'
    # the submission is scored while its implementer works on: wait for the run to close too
    scoring_until(
        first,
        db,
        lambda: (
            bool(list(run_dir.glob('submission-*/eval/lease-*/candidate-0/eval.stdout'))) and run_closed(db, RunId(1))
        ),
    )
    first.stop(timeout=10)
    with db.session() as s:
        assert s.get_one(Idea, 1).status is IdeaStatus.CLAIMED
        assert [scored(s, c.id) for c in s.scalars(select(Candidate).where(Candidate.run_id == 1))] == [False] * 2

    hold.unlink()
    second = make_scheduler(db, runtime, tmp_path)
    second.reap()
    settle(second, db)
    with db.session() as s:
        made = s.scalars(select(Candidate).where(Candidate.run_id == 1).order_by(Candidate.id)).all()
        assert [(c.summary, c.origin, scored(s, c.id), len(c.measurements)) for c in made] == [
            ('second', Origin.RUN, True, 1),
            ('first', Origin.SKIPPED, False, 0),
        ], 'the cut submission is measured and scored; the commit that it did not submit is not'
        assert s.get_one(Idea, 1).status is IdeaStatus.DONE, 'settled by its one finished run'
    run_all(second)  # the passes that scored the submission measured the baseline under the new evaluator too
    second.wait(SETTLE)
    with db.session() as s:
        assert [[c.idea_id for c in r.claims] for r in s.scalars(select(Run).order_by(Run.id))] == [[1], []], (
            'the idea was never claimed again: the fresh run of the free slot found no open idea'
        )
    second.stop(timeout=5)


@pytest.mark.parametrize(('before', 'after'), [(IdeaStatus.CLAIMED, IdeaStatus.OPEN), (IdeaStatus.DROPPED, None)])
def test_a_run_whose_scoring_cannot_resume_returns_its_idea_to_the_queue(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
    before: IdeaStatus,
    after: IdeaStatus | None,
) -> None:
    """``reap`` resumes every run that a stopped daemon was scoring, whatever its idea's status, and the run settles.

    A human may have parked the idea meanwhile: it stays parked, and the run gives back its place under ``max_runs``.
    """
    (idea,) = add_ideas(db, campaign, 'orphan')
    with db.session() as s:
        s.add(
            Run(
                campaign_id=campaign.id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.SUCCEEDED,
                end=RunEnd.FINISHED,
                scoring=True,
                claims=[RunClaim(idea_id=idea, attempt=1)],
            )
        )
        s.get_one(Idea, idea).status = before
        s.get_one(Campaign, campaign.id).path = str(tmp_path / 'gone')
        s.commit()
    sched = make_scheduler(db, runtime, tmp_path, tracer)
    sched.reap()
    sched.wait(SETTLE)
    with db.session() as s:
        assert s.get_one(Idea, idea).status is (after or before), 'attempts remain; a parked idea stays parked'
        assert s.scalar(select(Run.scoring)) is False
    assert span_named(spans, 'piloop.resume').status.status_code is StatusCode.ERROR


def measured_by(db: Database, candidate_id: CandidateId) -> list[tuple[int, float | None, str | None]]:
    with db.session() as s:
        rows = s.get_one(Candidate, candidate_id).measurements
        return [(m.evaluator_id, m.metrics.get('score'), m.error) for m in rows]


def test_the_next_pass_measures_a_registered_baseline_with_its_links_and_unpinned_runs_wait_for_it(
    db: Database, campaign_path: Path, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Registering measures nothing. The daemon's next pass does, also the first pass of a daemon that restarted."""
    write_toml(campaign_path, HARNESS_APPEND, evaluate=['sh', '-c', reports(score='$(cat data/x.csv)', size='1')])
    with db.session() as s:
        campaign, baseline = campaigns.register(s, campaign_path, System.HUMAN)
        s.commit()
        assert baseline.measurements == []
    add_ideas(db, campaign, 'one more line')
    sched = make_scheduler(db, runtime, tmp_path)
    assert run_all(sched) == [], 'the run waits for the baseline'
    sched.wait(SETTLE)
    assert measured_by(db, baseline.id) == [(1, 1.0, None)], 'the linked data/x.csv is in its checkout'
    assert run_all(sched) == [1]


def test_a_baseline_that_fails_to_evaluate_pauses_its_campaign_and_one_measured_before_does_not(
    db: Database, campaign_path: Path, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    write_toml(campaign_path, HARNESS_APPEND, evaluate=['false'])
    with db.session() as s:
        campaign, baseline = campaigns.register(s, campaign_path, System.HUMAN)
        s.commit()
    sched = make_scheduler(db, runtime, tmp_path)

    def evaluated(evaluate: list[str] = EVALUATE) -> Campaign:
        """The campaign once the daemon measured its baseline with ``evaluate``, and acted on what that did."""
        write_toml(campaign_path, HARNESS_APPEND, evaluate=evaluate)
        with db.session() as s:
            sync(s, s.get_one(Campaign, campaign.id))
            s.commit()
        run_all(sched)
        sched.wait(SETTLE)
        run_all(sched)
        with db.session() as s:
            return s.get_one(Campaign, campaign.id)

    logs = tmp_path / 'projects' / str(campaign.id) / 'measure' / f'{baseline.id}-e1'
    held = evaluated(['false'])
    assert (held.status, held.paused, held.paused_reason) == (
        CampaignStatus.ACTIVE,
        Pause.LAUNCHES,
        f'the baseline failed to evaluate: evaluate exit 1: ; its logs are in {logs}; fix it, then'
        f' `piloop candidate remeasure {baseline.id}` and `piloop resume demo`',
    )
    assert evaluated().paused is Pause.LAUNCHES, 'the pause still measures: a fixed evaluate command measures it'
    with db.session() as s:  # the human resumes it
        ops.resume(s, campaign.id)
        s.commit()
    assert evaluated(['false', 'again']).paused is None, 'an older evaluator measured the baseline'
    assert [error is None for _, _, error in measured_by(db, baseline.id)] == [False, True, False]


@pytest.mark.usefixtures('daemon_api')
def test_a_new_evaluator_measures_the_baseline_and_the_carried_best_and_runs_wait_for_them(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A new evaluator measures the baseline and the best of the old one again, and unpinned runs wait for them.

    Without their scores, new runs cannot be compared with what the campaign found. Anything else is measured again
    only when someone asks.
    """
    write_toml(Path(campaign.path), HARNESS_APPEND + END_RUN)
    set_config(db, campaign)
    sched = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'one more line')
    run_all(sched)
    settle(sched, db)
    with db.session() as s:
        old = s.get_one(Campaign, campaign.id).evaluator_id
        kept = s.scalars(select(Candidate).where(Candidate.run_id == 1)).one()
        assert best_of(s, s.get_one(Campaign, campaign.id)) == kept
    doubled = ['sh', '-c', reports(score='$(( 2 * $(wc -l < solve.txt) ))', size='1')]
    write_toml(Path(campaign.path), HARNESS_APPEND + END_RUN, evaluate=doubled)
    with db.session() as s:
        proj = s.get_one(Campaign, campaign.id)
        sync(s, proj)
        s.commit()
        new = proj.evaluator_id
    assert new != old
    add_ideas(db, campaign, 'another line')

    assert run_all(sched) == [], 'nothing has a score under the new evaluator: the run waits instead of being parked'
    assert statuses(db) == [IdeaStatus.DONE, IdeaStatus.OPEN]
    sched.wait(SETTLE)
    assert measured_by(db, kept.id) == [(old, 2.0, None), (new, 4.0, None)], 'the best of the old evaluator first'
    assert measured_by(db, CandidateId(1)) == [(old, 1.0, None)], 'one at a time'
    assert run_all(sched) == [], 'the baseline has no score under the new evaluator yet'
    sched.wait(SETTLE)
    assert measured_by(db, CandidateId(1)) == [(old, 1.0, None), (new, 2.0, None)], 'then the baseline'

    assert run_all(sched) == [2], 'both have a score: the run starts from the best'
    settle(sched, db)
    with db.session() as s:
        assert s.get_one(Run, 2).base_candidate_id == kept.id
        request_remeasure(s, s.get_one(Candidate, kept.id), System.HUMAN, repeats=1)
        s.commit()
    run_all(sched)
    sched.wait(SETTLE)
    assert measured_by(db, kept.id) == [(old, 2.0, None), (new, 4.0, None), (new, 4.0, None)], 'measured when asked'


@pytest.mark.usefixtures('daemon_api')
def test_after_a_new_evaluator_runs_start_once_the_baseline_and_the_carried_best_alone_are_measured(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Implementer slots sat idle while older candidates, neither base nor best, were measured again one at a time.
    A run starts from the best once the baseline and the best of the old evaluator have scores."""
    write_toml(Path(campaign.path), HARNESS_APPEND + END_RUN)
    set_config(db, campaign)
    sched = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'first line')
    run_all(sched)
    settle(sched, db)
    add_ideas(db, campaign, 'second line')
    run_all(sched)
    settle(sched, db)
    with db.session() as s:
        older, newer = (s.scalars(select(Candidate).where(Candidate.run_id == r)).one().id for r in (1, 2))
    doubled = ['sh', '-c', reports(score='$(( 2 * $(wc -l < solve.txt) ))', size='1')]
    write_toml(Path(campaign.path), HARNESS_APPEND + END_RUN, evaluate=doubled)
    with db.session() as s:
        proj = s.get_one(Campaign, campaign.id)
        sync(s, proj)
        new = proj.evaluator_id
        assert new is not None
        for candidate, value in ((1, 2.0), (newer, 6.0)):
            s.add(Measurement(candidate_id=candidate, evaluator_id=new, metrics={'score': value, 'size': 1.0}))
        s.commit()
        assert due(s, proj) == [], 'the baseline and the carried best have scores: the older one waits for an ask'
    judged(db, campaign.id)  # as the daemon's pass does after a row by hand: no run starts before the rule's answer
    (free,) = add_ideas(db, campaign, 'free')
    assert run_all(sched) == [3], 'the baseline and the carried best have scores'
    with db.session() as s:
        assert (s.get_one(Run, 3).claims[0].idea_id, s.get_one(Run, 3).base_candidate_id) == (free, newer)
    settle(sched, db)
    sched.stop(timeout=5)


@pytest.mark.usefixtures('daemon_api')
def test_after_a_new_evaluator_no_run_starts_until_the_best_of_the_old_one_is_measured(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """After a new evaluator, no run starts until the best of the old evaluator is measured again.

    If the queue opened when an older candidate had a score, runs would start from it, because the best of the old
    evaluator has no score yet.
    """
    write_toml(Path(campaign.path), HARNESS_APPEND + END_RUN)
    set_config(db, campaign)
    sched = make_scheduler(db, runtime, tmp_path)
    add_ideas(db, campaign, 'first line')
    run_all(sched)
    settle(sched, db)
    (second,) = add_ideas(db, campaign, 'second line')
    run_all(sched)
    settle(sched, db)
    with db.session() as s:
        older, newer = (s.scalars(select(Candidate).where(Candidate.run_id == r)).one().id for r in (1, 2))
        assert best_of(s, s.get_one(Campaign, campaign.id)) == s.get_one(Candidate, newer)
    doubled = ['sh', '-c', reports(score='$(( 2 * $(wc -l < solve.txt) ))', size='1')]
    write_toml(Path(campaign.path), HARNESS_APPEND, max_implementers=2, evaluate=doubled)
    with db.session() as s:
        proj = s.get_one(Campaign, campaign.id)
        sync(s, proj)
        new = proj.evaluator_id
        assert new is not None
        for candidate, value in ((1, 2.0), (older, 4.0)):  # the best of the old evaluator is not measured yet
            s.add(Measurement(candidate_id=candidate, evaluator_id=new, metrics={'score': value, 'size': 1.0}))
        s.commit()
    (chained,) = add_ideas(db, campaign, 'chained', after=(second,))
    (free,) = add_ideas(db, campaign, 'free')

    assert run_all(sched) == [], 'the best of the old evaluator has no score: no base is known to be the best'
    sched.wait(SETTLE)
    assert measured_by(db, newer)[-1] == (new, 6.0, None)
    assert sorted(run_all(sched)) == [3, 4]
    with db.session() as s:
        assert {s.get_one(Run, r).claims[0].idea_id: s.get_one(Run, r).base_candidate_id for r in (3, 4)} == {
            chained: newer,
            free: newer,
        }
    sched.stop(timeout=5)
    sched.stop(timeout=5)


def test_an_imported_reference_is_measured_by_the_daemon_and_stays_a_reference(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    repo = Repo(campaign.path)
    repo.git.checkout('-qb', 'elsewhere')
    (Path(campaign.path) / 'solve.txt').write_text('a\nb\nc\n')
    repo.git.commit('-qam', 'three lines')
    repo.git.checkout('-q', 'main')
    with db.session() as s:
        proj = s.get_one(Campaign, campaign.id)
        reference = import_reference(
            s, proj, GitRepository(repo, PILOOP), 'elsewhere', summary=None, actor=System.ORCHESTRATOR
        ).id
        evaluator = proj.evaluator_id
        s.commit()
    write_toml(Path(campaign.path), '#!/bin/sh\ntrue\n')  # the fresh run of the free slot changes nothing
    set_config(db, campaign)
    sched = make_scheduler(db, runtime, tmp_path)
    run_all(sched)
    sched.wait(SETTLE)
    assert measured_by(db, reference) == [(evaluator, 3.0, None)]
    with db.session() as s:
        assert s.get_one(Candidate, reference).origin is Origin.REFERENCE
        assert not scored(s, reference), 'no run: no worker hears its score'
        best = best_of(s, s.get_one(Campaign, campaign.id))
        assert best is not None and best.id == reference, "it scores 3 to the baseline's 1: it is in the pool"
    sched.stop(timeout=5)


def test_a_reference_that_cannot_be_checked_out_is_measured_as_a_crash_once(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    with db.session() as s:
        s.add(
            Candidate(
                campaign_id=campaign.id,
                tree_sha='0' * 40,
                revision='0' * 40,
                origin=Origin.REFERENCE,
            )
        )
        s.commit()
    sched = make_scheduler(db, runtime, tmp_path)
    run_all(sched)
    sched.wait(SETTLE)
    [(_, score, error)] = measured_by(db, CandidateId(2))
    assert score is None and error is not None and error.endswith('names no commit in ' + campaign.path), error
    run_all(sched)
    sched.wait(SETTLE)
    assert len(measured_by(db, CandidateId(2))) == 1, 'a crash is an answer: not measured again'
    sched.stop(timeout=5)


def test_stop_before_a_sweep_starts_never_starts_it(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    monkeypatch.setattr('tests.fixtures.plugin.compose_brief', gate.wrap(compose_brief))
    occupy_the_run_slot(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path)
    agent_session_id = request_auditor(db, campaign)
    assert run_all(scheduler) == [agent_session_id]
    assert gate.entered.wait(10)
    started = time.monotonic()
    scheduler.stop(timeout=0.5)  # the sweep thread is composing its brief, before its start window
    assert time.monotonic() - started < 3
    gate.release.set()
    scheduler.wait(SETTLE)
    with db.session() as s:
        agent_session = s.get_one(AgentSession, agent_session_id)
        assert (agent_session.state, agent_session.error, agent_session.harness, agent_session.handle) == (
            AgentSessionState.KILLED,
            RunEnd.DAEMON_STOPPED,
            'script',
            {},
        )
        assert s.scalars(select(Event).where(Event.kind == 'agent_session.started')).all() == []
    assert not (tmp_path / 'agent_sessions' / str(agent_session_id)).exists(), 'nothing was started'


def test_stop_waits_for_a_sweep_start_in_flight_then_kills_it(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_toml(Path(campaign.path), HARNESS_SLEEPS)
    set_config(db, campaign)
    gate = Gate()
    monkeypatch.setattr(runtime, 'start', gate.wrap(runtime.start))
    occupy_the_run_slot(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path)
    agent_session_id = request_auditor(db, campaign)
    assert run_all(scheduler) == [agent_session_id]
    assert gate.entered.wait(10)
    stopper = threading.Thread(target=scheduler.stop, args=(10,))
    stopper.start()

    def row() -> tuple[AgentSessionState, str | None, object]:
        with db.session() as s:
            agent_session = s.get_one(AgentSession, agent_session_id)
            return agent_session.state, agent_session.harness, agent_session.handle

    # The stop writes the row from its own thread: on a slow machine that takes longer than any fixed wait.
    wait_until(lambda: row()[0] is AgentSessionState.ENDING, 'the stop on the row')
    assert row() == (AgentSessionState.ENDING, 'script', {}), 'the stop is on the row before its kill'
    assert stopper.is_alive(), 'stop() waits for the handle to be published'
    gate.release.set()
    stopper.join(10)
    assert not stopper.is_alive()
    with db.session() as s:
        agent_session = s.get_one(AgentSession, agent_session_id)
        assert (agent_session.state, agent_session.error) == (AgentSessionState.KILLED, RunEnd.DAEMON_STOPPED)
        assert proc.started(int(str(agent_session.handle['pid']))) is None
    assert active(scheduler) == []


class PromptingRuntime(ScriptRuntime):
    """A subprocess runtime with a prompt channel that records what the daemon sends."""

    def __init__(self) -> None:
        super().__init__()
        self.prompts: list[tuple[str, str]] = []

    def prompt(self, handle: Handle, text: str) -> None:
        self.prompts.append((str(handle.data['agent']), text))


def running_agent_session(
    db: Database, campaign: Campaign, title: str, *, state: AgentSessionState = AgentSessionState.RUNNING
) -> int:
    """Add an idea with one run that started now and its agent session row in ``state``.

    The idea, the run and the implementer have the same id.
    """
    (idea,) = add_ideas(db, campaign, title)
    with db.session() as s:
        s.get_one(Idea, idea).status = IdeaStatus.CLAIMED
        run = Run(
            campaign_id=campaign.id,
            base_candidate_id=1,
            harness='script',
            model='m',
            status=RunStatus.RUNNING,
            started_at=utcnow(),
            claims=[RunClaim(idea_id=idea, attempt=1)],
        )
        s.add(run)
        s.flush()
        s.add(
            AgentSession(
                kind=IMPLEMENTER,
                campaign_id=campaign.id,
                subject=TargetRef(RUN, run.id),
                harness='script',
                model='m',
                runtime='subprocess',
                handle={'agent': f'implementer-{run.id}', 'pid': 4242},
                state=state,
                ended_at=utcnow() if state in ENDED else None,
                log_dir='x',
            )
        )
        s.commit()
    return idea


def lease_running(db: Database) -> None:
    """Put each running agent session on a live lease of a worker elsewhere, as the daemon's are."""
    with db.session() as s:
        leased = select(Lease.agent_session_id).where(Lease.agent_session_id.is_not(None))
        rows = s.scalars(
            select(AgentSession).where(AgentSession.state == AgentSessionState.RUNNING, AgentSession.id.not_in(leased))
        ).all()
        for w in rows:
            now = utcnow()
            job = home_cas(db).put(json.dumps({'kind': 'agent', 'agent_session': w.id}).encode())
            handle: dict[str, object] = {'runtime': w.runtime, 'data': w.handle}
            s.add(
                Lease(
                    kind=AGENT,
                    agent_session_id=w.id,
                    state=LeaseState.RUNNING,
                    worker='elsewhere',
                    job_cid=job,
                    handle=handle,
                    acquired_at=now,
                    started_at=now,
                    renewed_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
        s.commit()


def revoked(db: Database) -> list[object]:
    """The agents whose leases the daemon revoked: what it asked their workers to kill."""
    with db.session() as s:
        leases = s.scalars(select(Lease).where(Lease.revoked_at.is_not(None)).order_by(Lease.id)).all()
        handles = [lease.handle['data'] for lease in leases]
        return [data['agent'] for data in handles if isinstance(data, dict)]


def comment(
    db: Database, kind: str, target_kind: str, target_id: int, body: str, *, author: str = 'human', priority: int = 2
) -> CommentId:
    """Add a comment through the raw SQL path that agents use. ``created_at`` is CURRENT_TIMESTAMP, to the second.

    Each comment is addressed to the human at ``priority``. An escalation must have this, and other kinds may. The
    push to the implementer ignores it.
    """
    with closing(sql.connect(Path(db.engine.url.database or ''), actor=ACTORS.validate_python(author))) as con:
        return CommentId(
            sql.run(
                con,
                f"INSERT INTO comments (target_kind, target_id, author, kind, body, priority) VALUES ('{target_kind}',"
                f" {target_id}, '{author}', '{kind}', '{body}', {priority})",
            ).last_insert_rowid
        )


def settled(db: Database, kind: str) -> list[tuple[int, EventModel]]:
    with db.session() as s:
        return [(e.target_id, e.payload) for e in s.scalars(select(Event).where(Event.kind == kind))]


@dataclass
class Prompted:
    """``Executor.prompt`` that records each prompt and, when ``answers``, records it queued at once."""

    results: CampaignResults
    answers: bool = True
    prompts: list[tuple[int, Prompt]] = field(default_factory=list)

    def __call__(self, key: AgentKey, prompt: Prompt) -> None:
        self.prompts.append((key.agent_session, prompt))
        if self.answers:
            self.results.queued(key, prompt.id, None)


def prompted(db: Database, scheduler: Scheduler, mocker: MockerFixture, *, answers: bool = True) -> Prompted:
    """Replace the executor's ``prompt`` of ``scheduler`` with a ``Prompted``."""
    fake = Prompted(
        CampaignResults(db, Tracer(None), campaigns_of(scheduler)._home, disk(campaigns_of(scheduler)._home)),
        answers,
    )
    mocker.patch.object(scheduler._controller.executor, 'prompt', side_effect=fake)
    return fake


def test_messages_for_a_running_agent_go_to_its_executor_once_each_until_they_have_an_outcome_and_notes_never_do(
    db: Database, campaign: Campaign, tmp_path: Path, tracer: Tracer, spans: InMemorySpanExporter, mocker: MockerFixture
) -> None:
    runtime = PromptingRuntime()
    idea = running_agent_session(db, campaign, 'live')
    coming_up = running_agent_session(db, campaign, 'coming up', state=AgentSessionState.STARTING)
    with db.session() as s:
        before = utcnow() - timedelta(minutes=5)
        s.add(
            Comment(
                target=TargetRef(IDEA, idea), author='human', kind='message', body='in the brief', created_at=before
            )
        )
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    executor = prompted(db, scheduler, mocker)
    assert run_all(scheduler) == [] and executor.prompts == [], 'a message from before the run started is in its brief'

    steer = comment(db, 'message', 'idea', idea, 'keep solve.py under 120 lines\nthe rest is detail')
    on_run = comment(db, 'message', 'run', 1, 'x' * 250, author='orchestrator')
    comment(db, 'note', 'run', 1, 'on the board: for whoever reads the run', author='orchestrator')
    comment(db, 'decision', 'idea', idea, 'for the human, not the pane')
    comment(db, 'note', 'campaign', campaign.id, 'not for any implementer')
    waiting = comment(db, 'message', 'idea', coming_up, 'its implementer is starting: waits for its pane')
    comment(db, 'escalation', 'idea', idea, 'for the human, not the pane')
    direct = comment(db, 'message', 'agent_session', 1, 'piloop prompt: the text as written\nall of it')
    run_all(scheduler)
    assert executor.prompts == [
        (
            1,
            Prompt(
                steer,
                '[piloop] message on idea#1 by human: keep solve.py under 120 lines — full text: SELECT body FROM'
                f' comments WHERE id={steer}',
            ),
        ),
        (
            1,
            Prompt(
                on_run,
                f'[piloop] message on run#1 by orchestrator: {"x" * 199}… — full text: SELECT body FROM comments'
                f' WHERE id={on_run}',
            ),
        ),
        (1, Prompt(direct, 'piloop prompt: the text as written\nall of it')),
    ], 'notes, a decision and an escalation are on the board, and only a message is sent'
    assert settled(db, 'comment.queued') == [
        (1, PromptOutcome(kind='comment.queued', comment=c)) for c in (steer, on_run, direct)
    ]
    assert events(spans, 'comment.queued') == [{'comment': c, 'agent_session': 1} for c in (steer, on_run, direct)]
    run_all(scheduler)
    assert len(executor.prompts) == 3, 'settled by the events: nothing is sent twice'

    with db.session() as s:  # as its executor's start does (``CampaignResults.started``)
        s.get_one(AgentSession, 2).state = AgentSessionState.RUNNING
        emit(s, AgentSessionRunning(machine=None), TargetRef(TargetKind.AGENT_SESSION, 2), System.DAEMON)
        s.commit()
    run_all(scheduler)
    assert executor.prompts[-1][0] == 2 and executor.prompts[-1][1].id == waiting, (
        'a comment that landed while the pane was coming up is sent once the implementer runs'
    )

    restarted = make_scheduler(db, runtime, tmp_path)
    executor = prompted(db, restarted, mocker, answers=False)
    run_all(restarted)
    assert executor.prompts == [], 'a new daemon replays nothing that has an outcome: the record is in the database'
    later = comment(db, 'message', 'run', 1, 'and stop after the next commit')
    run_all(restarted)
    run_all(restarted)
    assert [p.id for _, p in executor.prompts] == [later], 'once per daemon process, also without an outcome yet'
    again = make_scheduler(db, runtime, tmp_path, tracer)
    executor = prompted(db, again, mocker)
    run_all(again)
    assert [p.id for _, p in executor.prompts] == [later], 'the next daemon sends what has no outcome again'
    refused = comment(db, 'message', 'run', 1, 'the executor fails to take it once')
    locked = OperationalError('SELECT', {}, Exception('locked'))
    taking = mocker.patch.object(again._controller.executor, 'prompt', side_effect=[locked, None])
    run_all(again)
    run_all(again)
    assert [c.args[1].id for c in taking.call_args_list] == [refused, refused], 'the next tick sends it again'


def test_an_implementers_own_messages_are_not_echoed_back(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    idea = running_agent_session(db, campaign, 'live')
    scheduler = make_scheduler(db, PromptingRuntime(), tmp_path)
    executor = prompted(db, scheduler, mocker)
    comment(db, 'message', 'idea', idea, 'what I tried', author='implementer#1')
    comment(db, 'message', 'run', 1, 'signed the other documented way', author='run#1')
    run_all(scheduler)
    assert executor.prompts == [] and settled(db, 'comment.queued') == []
    comment(db, 'message', 'idea', idea, 'a sibling implementer is not the author', author='implementer#2')
    run_all(scheduler)
    assert [p.text.split(' — ')[0] for _, p in executor.prompts] == [
        '[piloop] message on idea#1 by implementer#2: a sibling implementer is not the author'
    ]


def test_a_message_to_an_agent_without_a_hook_goes_to_its_queue_as_any_other(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Its harness has no hook in its turn, as Codex: its next piloop call, or the end of its turn, reads the queue."""
    idea = running_agent_session(db, campaign, 'one long turn')
    scheduler = make_scheduler(db, PromptingRuntime(), tmp_path)
    executor = prompted(db, scheduler, mocker)
    sent = comment(db, 'message', 'idea', idea, 'end run#1 normally now')
    run_all(scheduler)
    assert [(agent, p.id) for agent, p in executor.prompts] == [(1, sent)]
    assert settled(db, 'comment.undelivered') == []


def test_a_message_that_cannot_be_delivered_is_settled_as_undelivered_and_never_fails_the_tick(
    db: Database,
    campaign: Campaign,
    runtime: ScriptRuntime,
    tmp_path: Path,
    tracer: Tracer,
    spans: InMemorySpanExporter,
) -> None:
    """A message that cannot reach the implementer is settled as undelivered, and the tick does not fail.

    Here the row runs without a lease, so ``workers`` says why at once. The tick does not try again.
    """
    idea = running_agent_session(db, campaign, 'headless')
    scheduler = make_scheduler(db, runtime, tmp_path, tracer)
    stuck = comment(db, 'message', 'idea', idea, 'a headless implementer has no input channel')
    assert run_all(scheduler) == []
    error = 'the agent has no live lease'
    assert settled(db, 'comment.queued') == []
    assert settled(db, 'comment.undelivered') == [
        (1, PromptOutcome(kind='comment.undelivered', comment=stuck, error=error))
    ]
    assert events(spans, 'comment.undelivered') == [{'comment': stuck, 'agent_session': 1, 'error': error}]
    run_all(scheduler)
    assert len(settled(db, 'comment.undelivered')) == 1 and len(events(spans, 'comment.undelivered')) == 1, (
        'settled: the next brief carries the comment, retrying would fail the same way'
    )


@pytest.mark.usefixtures('daemon_api')
def test_a_run_frees_its_slot_when_its_implementer_ends_and_its_idea_settles_once_scored(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A run frees its implementer slot when its implementer ends, and its idea settles only once its submission is
    scored."""
    # each worker signs its line: the second run starts from the baseline too, and submits a tree of its own
    write_toml(Path(campaign.path), '#!/bin/sh\necho "$PILOOP_ACTOR" >> solve.txt\ngit commit -qam "sign"\n' + END_RUN)
    go = tmp_path / 'go'
    gated = f'while [ ! -f {go} ]; do sleep 0.05; done; {reports(score="$(wc -l < solve.txt)", size="1")}'
    set_config(db, campaign, evaluate=['sh', '-c', gated])
    first, second = add_ideas(db, campaign, 'first', 'second')
    with db.session() as s:  # the new evaluator measured the baseline, so runs start from it
        p = s.get_one(Campaign, campaign.id)
        evaluator = current_evaluator(s, p, p.config)
        s.add(Measurement(candidate_id=1, evaluator_id=evaluator.id, metrics={'score': 1, 'size': 1}))
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    # its commit became a candidate when it submitted it, before the run closed: the evaluation is gated
    wait_until(lambda: run_closed(db, RunId(1)))
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.finished_at is not None) == (RunStatus.SUCCEEDED, True), 'closed: its implementer ended'
        assert s.get_one(Idea, first).status is IdeaStatus.CLAIMED, 'its commit is not scored yet'
        assert not scored(s, s.scalars(select(Candidate.id).where(Candidate.run_id == 1)).one())
    assert run_all(scheduler) == [2], 'the one slot is free while run#1 is scored'
    go.touch()
    settle(scheduler, db)
    assert statuses(db) == [IdeaStatus.DONE, IdeaStatus.DONE]
    with db.session() as s:
        assert scored(s, s.scalars(select(Candidate.id).where(Candidate.run_id == 1)).one())
        assert s.get_one(Idea, second).status is IdeaStatus.DONE


def submissions_of(db: Database, run_id: RunId) -> list[CandidateId]:
    with db.session() as s:
        return submitted(s, run_id)


def run_closed(db: Database, run_id: RunId) -> bool:
    with db.session() as s:
        return s.get_one(Run, run_id).finished_at is not None


def stop_by_hand(tmp_path: Path, campaign: Campaign) -> None:
    """Stop the campaign as a person's UPDATE does: not the daemon's stop, so the daemon does not close it."""
    with closing(sql.connect(tmp_path / 'piloop.db', actor=System.HUMAN)) as con:
        sql.run(
            con, f"UPDATE campaigns SET status = 'stopped', stopped_reason = 'by the test' WHERE id = {campaign.id}"
        )


def stop_campaign(db: Database, campaign: Campaign, reason: str) -> None:
    with db.session() as s:
        p = s.get_one(Campaign, campaign.id)
        p.status, p.stopped_reason = CampaignStatus.STOPPED, reason
        s.commit()


def test_implementers_of_a_stopped_campaign_are_told_to_wrap_up_then_ended_after_the_grace(
    db: Database, campaign: Campaign, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """When a campaign stops, its implementers are told to wrap up, and they are ended after the grace period."""
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'in flight')
    with db.session() as s:
        s.add(
            AgentSession(
                kind=AUDITOR,
                campaign_id=campaign.id,
                runtime='subprocess',
                handle={'agent': 'research-2', 'pid': 4243},
                state=AgentSessionState.RUNNING,
            )
        )
        s.commit()
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    run_all(scheduler)
    assert fake.prompts == [], 'an active campaign is left alone'

    stop_campaign(db, campaign, 'max_runs: 2 runs')
    run_all(scheduler)
    run_all(scheduler)
    assert [(agent, p.text) for agent, p in fake.prompts] == snapshot(
        [
            (
                1,
                '[piloop] The campaign stopped (max_runs: 2 runs). Save what you have now, with a summary that says where it stands. Leave a note on what you did, then stop. This session ends in 10 minutes.',
            )
        ]
    ), 'a sweep is bounded by its timeout: only implementers are wound down'
    assert settled(db, 'agent_session.wrap_up') == [(1, WrapUp(reason='max_runs: 2 runs', comment=1))]
    assert runtime.prompts == [], 'a note that its executor delivers, never straight to the runtime'
    run_all(scheduler)
    assert (len(fake.prompts), revoked(db)) == (1, []), 'told once; ended only when the grace is over'

    timings(db, campaign, wrap_up_grace=0)
    run_all(scheduler)
    assert revoked(db) == ['implementer-1']


@pytest.mark.usefixtures('daemon_api')
def test_an_implementer_that_the_stop_ends_mid_turn_closes_its_run_as_cut_by_the_campaign_stop(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An implementer in the middle of a turn takes a message only when the turn ends, so the wrap-up prompt
    may never reach it before the grace period ends. The run then closed as "implementer produced no commits" or with the
    kill's exit status, and nothing named the stop.

    The run closes with ``campaign stopped``: not an attempt at its idea, and not counted toward a run limit. What
    the implementer submitted is still scored, and settles its idea, and what it left uncommitted is kept.
    """
    harness = (
        '#!/bin/sh\necho step >> solve.txt\ngit commit -qam "step"\n"$PILOOP_BIN" submit > /dev/null\n'
        'echo draft >> solve.txt\nexec sleep 30\n'
    )
    write_toml(Path(campaign.path), harness, implementer_timeout=60)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    wait_for_agent_session_handle(db)
    deadline = time.monotonic() + 10
    while 'draft' not in (tmp_path / 'runs' / '1' / 'worktree' / 'solve.txt').read_text():
        assert time.monotonic() < deadline
        time.sleep(0.05)

    stop_campaign(db, campaign, 'plateau: 5 runs without a new best')
    run_all(scheduler)
    assert [kind for kind, _ in settled(db, 'agent_session.wrap_up')] == [1], 'told, but the turn goes on'
    timings(db, campaign, wrap_up_grace=0)
    run_all(scheduler)
    settle(scheduler, db)
    scheduler.stop(timeout=5)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.CAMPAIGN_STOPPED)
        [ended] = s.scalars(select(Event).where(Event.kind == 'agent_session.stop_ended')).all()
        assert (ended.target_id, ended.payload) == (
            1,
            AgentEnded(reason='plateau: 5 runs without a new best', end=RunEnd.CAMPAIGN_STOPPED),
        )
        made = s.scalars(select(Candidate).where(Candidate.run_id == 1).order_by(Candidate.id))
        assert [(c.origin, scored(s, c.id)) for c in made] == [(Origin.RUN, True), (Origin.SKIPPED, False)], (
            'its submission is scored; its draft, saved by its worker, is kept unsubmitted'
        )
        assert s.get_one(Idea, idea).status is IdeaStatus.DONE, 'the stop cut its run, not the result of its idea'
        assert runs(s, s.get_one(Campaign, campaign.id)) == 0, 'cut by the stop: no run limit counts it'


def test_a_stop_with_kill_ends_the_implementers_at_once_and_a_graceful_one_can_be_made_one(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    """``piloop campaign stop --kill``: no wrap-up prompt and no grace. A sweep keeps its timeout."""
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'in flight')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    with db.session() as s:
        request_stop(s, s.get_one(Campaign, campaign.id), System.HUMAN, reason='machine needed', ending=Ending.WRAP_UP)
        s.commit()
    run_all(scheduler)  # stops the campaign; its implementers wind down from the next tick, as for a [stop] condition
    run_all(scheduler)
    run_all(scheduler)
    assert (len(fake.prompts), revoked(db)) == (1, []), 'graceful: told, and the grace runs'
    with db.session() as s:
        request_stop(s, s.get_one(Campaign, campaign.id), System.HUMAN, reason='now', ending=Ending.NOW)
        s.commit()
    run_all(scheduler)
    assert revoked(db) == ['implementer-1'], 'a stopped campaign can still be killed'
    run_all(scheduler)
    assert settled(db, 'agent_session.stop_ended') == [
        (1, AgentEnded(reason='stopped by human: machine needed', end=RunEnd.CAMPAIGN_STOPPED))
    ], 'one event, however many ticks the kill takes to land'
    scheduler.stop(timeout=5)


def test_a_cancelled_run_is_told_to_wrap_up_and_ended_after_the_grace(
    db: Database, campaign: Campaign, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'redundant')
    running_agent_session(db, campaign, 'useful')
    with db.session() as s:
        sweep = AgentSession(
            kind=AUDITOR,
            campaign_id=campaign.id,
            runtime='subprocess',
            handle={'agent': 'research-3', 'pid': 4243},
            state=AgentSessionState.RUNNING,
            started_at=utcnow(),
        )
        s.add(sweep)
        s.flush()
        request_cancel(s, s.get_one(Run, 1), System.HUMAN, ending=Ending.WRAP_UP)
        request_cancel(s, sweep, System.ORCHESTRATOR, ending=Ending.WRAP_UP)
        s.commit()
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    run_all(scheduler)
    run_all(scheduler)
    assert [(agent, p.text) for agent, p in fake.prompts] == snapshot(
        [
            (
                1,
                '[piloop] Your run was cancelled (by human). Save what you have now, with a summary that says where it stands. Leave a note on what you did, then stop. This session ends in 10 minutes.',
            ),
            (
                3,
                '[piloop] This session was cancelled (by orchestrator). Save what you have now, with a summary that says where it stands. Leave a note on what you did, then stop. This session ends in 10 minutes.',
            ),
        ]
    ), 'only the cancelled run and the cancelled sweep are told'
    run_all(scheduler)
    assert revoked(db) == []
    timings(db, campaign, wrap_up_grace=0)
    run_all(scheduler)
    assert revoked(db) == ['implementer-1', 'research-3']
    assert settled(db, 'agent_session.stop_ended') == [
        (1, AgentEnded(reason='cancelled by human', end=RunEnd.CANCELLED)),
        (3, AgentEnded(reason='cancelled by orchestrator', end=RunEnd.CANCELLED)),
    ]
    scheduler.stop(timeout=5)


def test_an_agent_of_no_campaign_winds_down_on_the_home_s_grace(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    with db.session() as s:
        orphan = AgentSession(
            kind=AUDITOR,
            runtime='subprocess',
            handle={'agent': 'research-1', 'pid': 4243},
            state=AgentSessionState.RUNNING,
            started_at=utcnow(),
            reason='by hand',
        )
        s.add(orphan)
        s.flush()
        request_cancel(s, orphan, System.HUMAN, ending=Ending.WRAP_UP)
        s.commit()
    lease_running(db)
    controller = serving(RunController(db, Tracer(None), tmp_path, executor=Workers()))
    scheduler = Scheduler(db, controller, Tracer(None), tmp_path, agents=AgentSettings(wrap_up_grace=timedelta(0)))
    prompted(db, scheduler, mocker)
    run_all(scheduler)
    run_all(scheduler)
    assert revoked(db) == ['research-1'], 'told, then ended at once: the grace of the home is 0'
    scheduler.stop(timeout=5)


@pytest.mark.usefixtures('daemon_api')
def test_a_cancelled_implementer_closes_its_run_as_cancelled_and_its_scored_submission_settles_its_idea(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """``piloop agent cancel`` stops the run, not the result of its idea: a submission that scored makes the idea done."""
    harness = (
        '#!/bin/sh\necho step >> solve.txt\ngit commit -qam "step"\n"$PILOOP_BIN" submit > /dev/null\nexec sleep 30\n'
    )
    write_toml(Path(campaign.path), harness, implementer_timeout=60)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'redundant')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    wait_for_agent_session_handle(db)
    wait_until(lambda: submissions_of(db, RunId(1)))
    with db.session() as s:
        request_cancel(s, s.get_one(AgentSession, 1), System.HUMAN, ending=Ending.NOW)
        s.commit()
    assert run_all(scheduler) == []
    settle(scheduler, db)
    scheduler.stop(timeout=5)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.CANCELLED)
        made = [scored(s, c.id) for c in s.scalars(select(Candidate).where(Candidate.run_id == 1))]
        assert made == [True], 'what it submitted is scored'
        assert s.get_one(Idea, idea).status is IdeaStatus.DONE
        assert s.scalars(select(Comment).where(Comment.target_kind == IDEA)).all() == [], 'nothing to say'
        assert runs(s, s.get_one(Campaign, campaign.id)) == 0, 'not an attempt: no run limit counts it'


def test_a_run_end_asked_after_a_cancel_ended_the_implementer_is_refused_and_the_run_is_cancelled(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``piloop run end`` in flight when the daemon ends a cancelled implementer would settle the run as succeeded.

    The row is ``ending`` in a commit before the kill, and the end checks the row under the write lock, so the late end
    is refused, whenever it comes after the cancel, and the run closes as cancelled.
    """
    write_toml(Path(campaign.path), '#!/bin/sh\nexec sleep 30\n', implementer_timeout=60)
    set_config(db, campaign)
    add_ideas(db, campaign, 'redundant')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    # the cancel frees run#1's slot, and a fresh run would take it as soon as run#1 closes: the count below is run#1's
    monkeypatch.setattr(OptimizationPlanner, 'queue', lambda _planner, _s, _campaign, _left: None)
    wait_for_agent_session_handle(db)
    with db.session() as s:
        request_cancel(s, s.get_one(Run, 1), System.HUMAN, ending=Ending.NOW)
        s.commit()
    run_all(scheduler)
    # the kill may land before the end: the implementer is ending or ended, or its run failed already
    late = (
        r'^(implementer#1 is (ending|killed|exited): the daemon ended it before its run ended|run#1 is failed already)$'
    )
    with db.session() as s, pytest.raises(ops.Refused, match=late):
        end_run(s, RunEnding.SUBMITTED, None, actor=Agent(role=IMPLEMENTER, session=1))
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=5)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.CANCELLED)
        assert s.get_one(AgentSession, 1).state is AgentSessionState.KILLED


def test_an_implementer_cancelled_before_it_did_anything_is_not_a_failed_start(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent that the daemon ends on request within ``[agents] startup_seconds``, with no commit and no comment, did not
    fail to start: no ``anomaly.startup`` and no count toward the startup breaker. Its row is ``killed``."""
    write_toml(Path(campaign.path), '#!/bin/sh\nexec sleep 30\n', implementer_timeout=60)
    set_config(db, campaign)
    add_ideas(db, campaign, 'unwanted')
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    # the cancel frees run#1's slot, and a fresh run would take it as soon as run#1 closes: the count below is run#1's
    monkeypatch.setattr(OptimizationPlanner, 'queue', lambda _planner, _s, _campaign, _left: None)
    wait_for_agent_session_handle(db)
    with db.session() as s:
        request_cancel(s, s.get_one(Run, 1), System.HUMAN, ending=Ending.NOW)
        s.commit()
    assert run_all(scheduler) == []
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=5)
    with db.session() as s:
        assert s.scalars(select(Event).where(has(StartupAnomaly))).all() == []
        assert s.get_one(AgentSession, 1).state is AgentSessionState.KILLED
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.CANCELLED)
        assert s.scalar(select(func.count()).select_from(AgentSession)) == 1, 'not launched again'


def test_a_cancelled_request_never_launches_and_a_cancelled_sweep_is_ended(
    db: Database, campaign: Campaign, tmp_path: Path
) -> None:
    runtime = PromptingRuntime()
    (idea,) = add_ideas(db, campaign, 'queued')
    with db.session() as s:
        s.get_one(Idea, idea).status = IdeaStatus.CLAIMED
        run = Run(
            campaign_id=campaign.id,
            base_candidate_id=1,
            harness='script',
            model='m',
            claims=[RunClaim(idea_id=idea, attempt=1)],
        )
        s.add(run)
        s.flush()
        queued = AgentSession(
            kind=IMPLEMENTER, campaign_id=campaign.id, subject=TargetRef(RUN, run.id), harness='script', model='m'
        )
        sweep = AgentSession(
            kind=AUDITOR,
            campaign_id=campaign.id,
            runtime='subprocess',
            handle={'agent': 'research-2', 'pid': 4243},
            state=AgentSessionState.RUNNING,
        )
        requested = AgentSession(kind=AUDITOR, campaign_id=campaign.id, reason='low_water')
        s.add_all([queued, sweep, requested])
        s.flush()
        request_cancel(s, queued, System.HUMAN, ending=Ending.WRAP_UP)
        request_cancel(s, sweep, System.HUMAN, ending=Ending.NOW)
        request_cancel(s, requested, System.HUMAN, ending=Ending.NOW)
        s.commit()
    occupy_the_run_slot(db, campaign)  # the cancel frees run#1's slot, which no fresh run takes
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [], 'the queued run is cancelled before it launches'
    assert revoked(db) == ['research-2']
    with db.session() as s:
        w = s.get_one(AgentSession, 1)
        assert (w.state, w.error, s.get_one(Run, 1).end) == (
            AgentSessionState.KILLED,
            'cancelled by human',
            RunEnd.CANCELLED,
        )
        assert (s.get_one(AgentSession, 3).state, s.get_one(AgentSession, 3).error) == (
            AgentSessionState.KILLED,
            'cancelled by human',
        )
        assert s.get_one(Idea, idea).status is IdeaStatus.OPEN, 'a cancel stops the run, not its idea'
    scheduler.stop(timeout=5)


def died_at_startup(db: Database, campaign: Campaign, kind: RoleName, minutes_ago: float = 0) -> AgentSessionId:
    """Add a killed agent row and the launcher's ``anomaly.startup`` event, ``minutes_ago`` minutes ago."""
    with db.session() as s:
        agent_session = AgentSession(
            kind=kind, campaign_id=campaign.id, harness='script', state=AgentSessionState.KILLED, ended_at=utcnow()
        )
        s.add(agent_session)
        s.flush()
        payload = StartupAnomaly(
            role=kind,
            harness='script',
            subject=None,
            seconds=35.0,
            error=f'FileNotFoundError: {kind}-{agent_session.id}: no such harness',
        )
        s.add(
            Event(
                actor='daemon',
                target=TargetRef(TargetKind.AGENT_SESSION, agent_session.id),
                payload=payload,
                at=utcnow() - timedelta(minutes=minutes_ago),
            )
        )
        s.commit()
        return agent_session.id


def pause_escalations(db: Database) -> list[Comment]:
    with db.session() as s:
        query = select(Comment).where(Comment.kind == 'escalation').options(selectinload(Comment.acks))
        return list(s.scalars(query.order_by(Comment.id)))


def test_a_paused_campaign_past_its_stop_limit_launches_a_requested_agent_of_a_role_awake_in_it_once(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """A paused campaign does not stop at a limit (``due``): the pass takes the requested row of a role that wakes
    while it is paused once, and never puts it back.
    """
    set_config(db, campaign, plugins={'role': {AUDITOR: {'awake': ['paused']}}, 'stop_rule': {'max_hours': 0.5}})
    with db.session() as s:
        run = Run(
            campaign_id=campaign.id,
            base_candidate_id=CandidateId(1),
            harness='script',
            model='m',
            status=RunStatus.RUNNING,
            started_at=utcnow() - timedelta(hours=2),
        )
        s.add(run)
        s.flush()
        close_run(s, run, RunEnd.FINISHED, None)
        ops.pause(s, campaign.id, System.HUMAN, evals=False, reason='a review')
        s.commit()
    row = request_auditor(db, campaign)
    sched = make_scheduler(db, runtime, tmp_path, claims=False)
    launched = []
    for _ in range(3):
        launched.append(run_all(sched))
        sched.wait(SETTLE)
    sched.stop(timeout=5)
    assert launched == [[row], [], []], 'launched once, and never put back'
    with db.session() as s:
        assert s.get_one(AgentSession, row).state is not AgentSessionState.REQUESTED
        c = s.get_one(Campaign, campaign.id)
        assert (c.status, c.paused) == (CampaignStatus.ACTIVE, Pause.LAUNCHES), 'paused: no stop at the limit'


def test_startup_deaths_pause_launches_and_escalate_until_they_age_out(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Three startup deaths within the window pause launches, with one escalation that says why.

    Without the pause, each death launches another agent on a host that is already overloaded. Launches resume when
    the deaths age out of the window.
    """
    died_at_startup(db, campaign, IMPLEMENTER, minutes_ago=11)
    for _ in range(2):
        died_at_startup(db, campaign, AUDITOR)
    wanted = request_auditor(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert wanted in run_all(scheduler), 'two recent deaths: launches go on'
    scheduler.wait(SETTLE)

    died = [died_at_startup(db, campaign, AUDITOR) for _ in range(2)]
    request_auditor(db, campaign)
    assert run_all(scheduler) == []
    [escalation] = pause_escalations(db)
    assert (escalation.target_kind, escalation.author, escalation.priority) == (TargetKind.CAMPAIGN, 'daemon', 1)
    assert details(escalation) == IsStr(
        regex=r'Launches paused: 4 agents died at startup in the last 10 minutes\. Load average [\d.]+ / [\d.]+ / [\d.]+'
        rf' on \d+ CPUs when launches paused\..*\n- agent_session#\d+ \(auditor on script\): .*\n- agent_session#{died[0]} \(auditor on script\):'
        rf' FileNotFoundError: auditor-{died[0]}: no such harness\n'
        rf'- agent_session#{died[1]} .*',
        regex_flags=re.DOTALL,
    )
    assert run_all(scheduler) == [] and len(pause_escalations(db)) == 1, 'one escalation while the pause holds'

    with db.session() as s:
        inbox.ack(s, [escalation.id], System.HUMAN)
        s.commit()
    assert run_all(scheduler) == [] and len(pause_escalations(db)) == 1, 'acknowledged means seen: not posted again'

    latest = died_at_startup(db, campaign, AUDITOR)
    assert run_all(scheduler) == []
    [extended] = pause_escalations(db)
    assert extended.id == escalation.id and extended.acks != [], 'the same pause: updated in place'
    assert details(extended).startswith(
        'Launches paused: 5 agents'
    ) and f'- agent_session#{latest} (auditor' in details(extended)

    with db.session() as s:
        for event in s.scalars(select(Event).where(has(StartupAnomaly))):
            event.at -= FewestLive().startup_window
        s.commit()
    assert run_all(scheduler) != [], 'the deaths aged out of the window: launches resume'
    scheduler.wait(SETTLE)

    for _ in range(FewestLive().startup_breaker):
        died_at_startup(db, campaign, AUDITOR)
    request_auditor(db, campaign)
    assert run_all(scheduler) == [] and len(pause_escalations(db)) == 2, 'a new pause: a new escalation'
    with db.session() as s:
        kinds = s.scalars(select(Event.kind).where(Event.kind.like('launch.%')).order_by(Event.id)).all()
    assert kinds == ['launch.paused', 'launch.resumed', 'launch.paused']


def relaunched(db: Database, campaign: Campaign) -> tuple[RunId, AgentSessionId]:
    """A run as ``_relaunch`` leaves it: queued, its implementer ``never_worked``, a new one requested on its harness."""
    with db.session() as s:
        run = Run(campaign_id=campaign.id, base_candidate_id=CandidateId(1), harness='script', model='test-model')
        s.add(run)
        s.flush()
        on_run = {
            'kind': IMPLEMENTER,
            'campaign_id': campaign.id,
            'subject': TargetRef(RUN, run.id),
            'harness': 'script',
        }
        s.add(AgentSession(**on_run, state=AgentSessionState.NEVER_WORKED, ended_at=utcnow(), error='left nothing'))
        relaunch = AgentSession(**on_run, model='test-model', reason='relaunched')
        s.add(relaunch)
        s.commit()
        return run.id, relaunch.id


def left_queued(db: Database, campaign: Campaign) -> RunId:
    """A run as #892 left it: queued, and its only implementer killed before its job, so no agent works on it."""
    with db.session() as s:
        run = Run(campaign_id=campaign.id, base_candidate_id=CandidateId(1), harness='script', model='test-model')
        s.add(run)
        s.flush()
        s.add(
            AgentSession(
                kind=IMPLEMENTER,
                campaign_id=campaign.id,
                subject=TargetRef(RUN, run.id),
                harness='script',
                state=AgentSessionState.KILLED,
                ended_at=utcnow(),
                error="OSError: [Errno 36] File name too long: '## You are on'",
            )
        )
        s.commit()
        return run.id


def test_a_start_ends_a_queued_run_that_no_agent_works_on(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """#892: such a run held a slot of its role for good, so the planner queued no new run, and a restart kept it."""
    stuck = left_queued(db, campaign)
    waiting = relaunched(db, campaign)[0]  # a queued run with a requested implementer waits for its launch
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    scheduler.reap()
    with db.session() as s:
        assert (s.get_one(Run, stuck).status, s.get_one(Run, stuck).end) == (RunStatus.FAILED, RunEnd.NOT_STARTED)
        assert s.get_one(Run, waiting).status is RunStatus.QUEUED
    scheduler.stop(timeout=5)


def test_a_cancel_ends_a_queued_run_that_no_agent_works_on_and_is_answered(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """#892: a cancel acted only on the run's agents, and every one had closed, so the run stayed queued."""
    stuck = left_queued(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    with db.session() as s:
        request_cancel(s, s.get_one(Run, stuck), System.HUMAN, ending=Ending.NOW)
        s.commit()
    run_all(scheduler)
    with db.session() as s:
        assert (s.get_one(Run, stuck).status, s.get_one(Run, stuck).end) == (RunStatus.FAILED, RunEnd.CANCELLED)
        assert pending(s, CancelRequested) == [], 'carried out'
    scheduler.stop(timeout=5)


def test_a_cancel_of_an_agent_of_other_work_ends_no_run_whose_id_its_subject_shares(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """An agent's subject is a kind and an id: an idea's id is no run's."""
    stuck = left_queued(db, campaign)
    with db.session() as s:
        other = AgentSession(kind=AUDITOR, campaign_id=campaign.id, subject=TargetRef(IDEA, stuck), harness='script')
        s.add(other)
        s.flush()
        request_cancel(s, other, System.HUMAN, ending=Ending.NOW)
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    run_all(scheduler)
    with db.session() as s:
        assert s.get_one(Run, stuck).status is RunStatus.QUEUED
    scheduler.stop(timeout=5)


def test_a_launch_whose_thread_died_ends_its_queued_run(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """#892: a launch failed and its thread died on ``database is locked``, after it closed its implementer only."""
    scheduler = make_scheduler(db, runtime, tmp_path)
    mocker.patch.object(scheduler._controller, 'execute', side_effect=RuntimeError('database is locked'))
    add_ideas(db, campaign, 'x')
    run_all(scheduler)
    scheduler.wait(SETTLE)
    run_all(scheduler)  # the pass forgets the thread, and closes what it left
    with db.session() as s:
        run = s.get_one(Run, run_of(s.get_one(AgentSession, 1)))
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.NOT_STARTED)
    scheduler.stop(timeout=5)


def test_a_relaunch_does_not_wait_for_the_startup_breaker_its_run_ends_and_frees_its_slot(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """#736: the breaker tripped as a run's implementer died at startup, and held its relaunch for the window.

    Its run stayed open all that while, so it kept its slot, and its last launch started as the campaign stopped.
    Now the run ends ``not_started``, no attempt, and its idea goes back to the board. A first launch still waits.
    """
    run_id, relaunch = relaunched(db, campaign)
    for _ in range(FewestLive().startup_breaker):
        died_at_startup(db, campaign, IMPLEMENTER)
    first = request_auditor(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert run_all(scheduler) == []
    with db.session() as s:
        run, row = s.get_one(Run, run_id), s.get_one(AgentSession, relaunch)
        assert (run.status, run.end) == (RunStatus.FAILED, RunEnd.NOT_STARTED)
        assert (row.state, row.error) == (AgentSessionState.KILLED, BREAKER_HOLDS)
        assert s.get_one(AgentSession, first).state is AgentSessionState.REQUESTED, 'no run of its own to free'
    scheduler.stop(timeout=5)


def test_the_startup_breaker_acknowledges_its_escalation_once_launches_resume(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """Nothing waits on the escalation once the deaths age out: it would remind the human of a pause that is over."""
    for _ in range(FewestLive().startup_breaker):
        died_at_startup(db, campaign, AUDITOR)
    request_auditor(db, campaign)
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == []
    [escalation] = pause_escalations(db)
    assert escalation.acks == []
    with db.session() as s:
        for event in s.scalars(select(Event).where(has(StartupAnomaly))):
            event.at -= FewestLive().startup_window
        s.commit()
    assert run_all(scheduler) != []
    [resumed] = pause_escalations(db)
    assert [(a.party, a.acked_by) for a in resumed.acks] == [
        ('human', 'daemon'),
        ('orchestrator', 'daemon'),
        ('all orchestrator seats', 'daemon'),
    ], 'withdrawn: it asks nothing any more'
    scheduler.wait(SETTLE)
    scheduler.stop(timeout=5)


def test_an_implementer_is_told_once_to_wrap_up_before_its_timeout(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a warning, the role timeout kills an implementer mid-probe, with its last step uncommitted.

    The wrap-up is a note on the agent, which its executor delivers like any other. The role timeout still ends it.
    """
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'long')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    with db.session() as s:
        timeout = s.get_one(Campaign, campaign.id).config.role(IMPLEMENTER).timeout
    lead = wrap_up_lead(timeout, ImplementerRole().wrap_up_lead)

    def started(ago: float) -> None:
        launched(db, utcnow() - timedelta(seconds=ago), timeout)

    started(timeout - lead - 5)
    run_all(scheduler)
    run_all(scheduler)
    assert fake.prompts == [], 'not yet'
    started(timeout - lead)
    timings(db, campaign, wrap_up_grace=0)
    for _ in range(3):
        run_all(scheduler)
    [(agent, prompt)] = fake.prompts  # once
    assert agent == 1 and prompt.text == IsStr(
        regex=re.escape(
            f'[piloop] Your time is almost up (the role timeout of {timeout:g}s). Save what you have now, with a'
            ' summary that says where it stands. Leave a note on what you did, then stop. This session'
            ' ends in'
        )
        + r' [\d.]+ minutes\.'  # the time left when the tick ran: a loaded host takes seconds of it
    )
    assert revoked(db) == [], 'the role timeout ends it, not the daemon'
    assert [kind for kind, _ in settled(db, 'agent_session.wrap_up')] == [1]
    scheduler.stop(timeout=5)


def launched(db: Database, at: datetime, timeout: float, agent_session_id: int = 1) -> None:
    """The agent's launch was at ``at``, with ``timeout`` seconds to run: its start and its deadline."""
    with db.session() as s:
        agent = s.get_one(AgentSession, agent_session_id)
        agent.started_at, agent.deadline = at, at + timedelta(seconds=timeout)
        s.commit()


def test_an_extension_reaches_the_executor_once_for_each_total_and_an_implementer_told_to_wrap_up_is_told_again(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'long')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    extended = mocker.patch.object(scheduler._controller.executor, 'extend')
    with db.session() as s:
        timeout = s.get_one(Campaign, campaign.id).config.role(IMPLEMENTER).timeout
    lead = wrap_up_lead(timeout, ImplementerRole().wrap_up_lead)
    launched(db, utcnow() - timedelta(seconds=timeout - lead), timeout)
    timings(db, campaign, wrap_up_grace=0)
    for _ in range(2):
        run_all(scheduler)
    [(_, first)] = fake.prompts
    assert first.text.startswith('[piloop] Your time is almost up (the role timeout of')

    def extend_by(hours: float) -> None:
        with db.session() as s:
            extend(s, s.get_one(AgentSession, 1), timedelta(hours=hours), System.ORCHESTRATOR)
            s.commit()

    extended.side_effect = [OperationalError('INSERT', {}, Exception('locked')), None]
    extend_by(1)
    extend_by(1)
    for _ in range(3):
        run_all(scheduler)
    assert extended.call_args_list == [call(AgentKey(AgentSessionId(1)), 7200)] * 2, (
        'the total that it has not handed over: again after the executor refused it, then never'
    )
    assert [p.text[:40] for _, p in fake.prompts[1:]] == ['[piloop] orchestrator gave you 1:00:00 m'] * 2
    launched(db, utcnow() - timedelta(seconds=timeout + 7200 - lead), timeout)
    for _ in range(2):
        run_all(scheduler)
    assert fake.prompts[-1][1].text.startswith(
        f'[piloop] Your time is almost up (your timeout of {timeout + 7200:g}s, with its extensions)'
    ), 'told again at the new deadline'
    scheduler.stop(timeout=5)


@pytest.mark.parametrize(('left', 'starts'), [(timedelta(minutes=3), False), (timedelta(minutes=30), True)])
def test_no_run_starts_whose_session_the_stop_would_end_before_its_wrap_up(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, left: timedelta, starts: bool
) -> None:
    """A session shorter than its wrap-up lead (10 minutes) is told to wrap up as it starts: such a run never starts."""
    set_config(db, campaign, plugins={'role': {'implementer': {'timeout': 3600}}, 'stop_rule': {'max_hours': 1}})
    running_agent_session(db, campaign, 'first')  # the first run: max_hours counts from it
    with db.session() as s:
        first = s.get_one(Run, 1)
        first.started_at = utcnow() - (timedelta(hours=1) - left)
        close_run(s, first, RunEnd.FINISHED, None)
        ended = s.get_one(AgentSession, 1)
        ended.state, ended.ended_at = AgentSessionState.EXITED, utcnow()
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)
    with db.session() as s:
        campaigns_of(scheduler)._planner(s.get_one(Campaign, campaign.id)).queue(
            s, s.get_one(Campaign, campaign.id), Facts({HOURS.name: left.total_seconds() / 3600})
        )
        s.commit()
        queued = s.scalars(select(Run).where(Run.status == RunStatus.QUEUED)).all()
    assert bool(queued) is starts
    scheduler.stop(timeout=5)


def test_an_implementer_is_told_to_wrap_up_before_the_campaign_stops_when_that_comes_before_its_timeout(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that started minutes before a ``max_hours`` stop was cut by the stop, never told to wrap up."""
    set_config(db, campaign, plugins={'role': {'implementer': {'timeout': 3600}}, 'stop_rule': {'max_hours': 0.25}})
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'late')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)

    def started(minutes: float) -> None:
        at = utcnow() - timedelta(minutes=minutes)
        with db.session() as s:
            s.get_one(Run, 1).started_at = at
            s.commit()
        launched(db, at, 900)  # what its launch stored: the stop 15 minutes after the first run started

    started(10)  # the stop in 5 minutes: its timeout is 15 minutes, and the wrap-up comes 3.75 minutes before
    run_all(scheduler)
    run_all(scheduler)
    assert fake.prompts == [], 'not yet'
    started(12)
    timings(db, campaign, wrap_up_grace=0)
    for _ in range(2):  # the wrap-up is a note, which the next tick hands to the executor
        run_all(scheduler)
    [(agent, prompt)] = fake.prompts
    assert agent == 1 and prompt.text.startswith(
        "[piloop] Your time is almost up (the campaign's stop, 900s after you started). Save what you have now"
    )
    scheduler.stop(timeout=5)


def test_an_implementer_is_told_to_wrap_up_before_the_deadline_of_its_launch_when_the_rule_changes_since(
    db: Database, campaign: Campaign, tmp_path: Path, mocker: MockerFixture
) -> None:
    """The stop cut the session at launch, and its executor ends it then. A rule that gives the campaign more hours
    since does not move that deadline, so the wrap-up still comes before it. Before, the wind-down worked out the cut
    again from the rule as it is now, and the agent ran into its end untold."""
    set_config(db, campaign, plugins={'role': {'implementer': {'timeout': 3600}}, 'stop_rule': {'max_hours': 0.25}})
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'late')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    fake = prompted(db, scheduler, mocker)
    at = utcnow() - timedelta(minutes=12)
    with db.session() as s:
        s.get_one(Run, 1).started_at = at
        s.commit()
    launched(db, at, 900)
    set_config(db, campaign, plugins={'role': {'implementer': {'timeout': 3600}}, 'stop_rule': {'max_hours': 10}})
    timings(db, campaign, wrap_up_grace=0)
    for _ in range(2):
        run_all(scheduler)
    [(agent, prompt)] = fake.prompts
    assert agent == 1 and prompt.text.startswith(
        "[piloop] Your time is almost up (the campaign's stop, 900s after you started)."
    )
    scheduler.stop(timeout=5)


def ended_by_its_worker(
    db: Database, agent_session_id: int, how: RunEnding = RunEnding.SUBMITTED, *, ago: timedelta = timedelta(0)
) -> None:
    """The worker of ``agent_session_id`` ends its run as ``how``, ``ago`` before now: ``submitted`` once it submitted a
    version, as a run that submitted nothing cannot end so."""
    worker = Agent(role=IMPLEMENTER, session=agent_session_id)
    if how is RunEnding.SUBMITTED:
        with db.session() as s:
            submit_a_line(s, run_of_actor(s, worker), worker)
            s.commit()
    with db.session() as s:
        run = end_run(s, how, 'too slow', actor=worker)
        s.commit()
    with db.session() as s:
        [event] = s.scalars(select(Event).where(Event.target == TargetRef(RUN, run.id), has(RunEndRequested))).all()
        event.at = utcnow() - ago
        s.commit()


def submit_a_line(s: Session, run: Run, worker: Agent) -> None:
    """``worker`` commits a line of its own in a checkout of the campaign and submits it, as ``piloop submit`` does."""
    campaign = Path(run.campaign.path)
    checkout = campaign.parent / f'checkout-{run.id}'
    Repo(campaign).git.worktree('add', '-q', '--detach', str(checkout), 'HEAD')
    with Repo(checkout) as work:
        (checkout / 'solve.txt').write_text(f'base\n{worker}\n')
        work.git.commit('-qam', 'a line')
        revision = work.head.commit.hexsha
    with closing(GitRepository(Repo(campaign), PILOOP)) as repo:
        submit(s, run, repo.version(revision), repo, worker)


@pytest.mark.parametrize(('how', 'end'), [(RunEnding.SUBMITTED, RunEnd.FINISHED), (RunEnding.GAVE_UP, RunEnd.GAVE_UP)])
def test_an_implementer_is_ended_a_minute_after_it_ended_its_run(
    db: Database, campaign: Campaign, tmp_path: Path, how: RunEnding, end: RunEnd
) -> None:
    """A worker that ended its run is done with it. A job that it left running must not hold its slot.

    The daemon ends it ``end_grace`` after the end, with no prompt, so its last tool call returns first. The run
    closes as its end says (``run_outcome``).
    """
    runtime = PromptingRuntime()
    running_agent_session(db, campaign, 'build')
    lease_running(db)
    scheduler = make_scheduler(db, runtime, tmp_path)
    comment(db, 'note', 'idea', 1, 'done', author='implementer#1')
    run_all(scheduler)
    assert revoked(db) == [], 'a note ends nothing'
    ended_by_its_worker(db, 1, how)
    run_all(scheduler)
    assert revoked(db) == [], 'within the grace: its last tool call returns'
    with db.session() as s:
        [event] = s.scalars(select(Event).where(has(RunEndRequested))).all()
        event.at = utcnow() - timedelta(seconds=61)
        s.commit()
    run_all(scheduler)
    run_all(scheduler)
    assert (revoked(db), runtime.prompts) == (['implementer-1'], [])
    assert settled(db, 'agent_session.stop_ended') == [(1, AgentEnded(reason='ended its run', end=end))]
    scheduler.stop(timeout=5)


@pytest.mark.parametrize('closed', [AgentSessionState.EXITED, AgentSessionState.KILLED])
def test_a_wind_down_that_read_the_implementer_before_its_report_closed_the_row_leaves_it_closed(
    db: Database, campaign: Campaign, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed: AgentSessionState
) -> None:
    """The pass reads the implementer as running, then its report closes the row, then the pass ends it.

    Set ``ending`` again, the row would never close: no report is left to close it, and its run and saved work wait.
    """
    idea = running_agent_session(db, campaign, 'build')
    lease_running(db)
    scheduler = make_scheduler(db, PromptingRuntime(), tmp_path)
    ended_by_its_worker(db, idea, ago=timedelta(seconds=61))
    end = Agents._end

    def reported_first(
        agents: Agents,
        s: Session,
        agent_session: AgentSession,
        reason: str,
        how: RunEnd,
        kills: list[AgentSessionId],
    ) -> None:
        with elsewhere(db) as second, second.session() as other:  # the worker's report, from its own process
            row = other.get_one(AgentSession, agent_session.id)
            row.state, row.ended_at = closed, utcnow()
            other.commit()
        end(agents, s, agent_session, reason, how, kills)

    monkeypatch.setattr(Agents, '_end', reported_first)
    run_all(scheduler)
    with db.session() as s:
        assert s.get_one(AgentSession, idea).state is closed
    assert settled(db, 'agent_session.stop_ended') == []
    scheduler.stop(timeout=5)


def test_a_wind_down_pass_decodes_the_config_of_its_implementers_campaign_once(
    db: Database, campaign: Campaign, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass reads each implementer's role from its campaign's config: one decode per campaign, not per implementer."""
    for title in ('a', 'b', 'c'):
        running_agent_session(db, campaign, title)
    lease_running(db)
    scheduler = make_scheduler(db, PromptingRuntime(), tmp_path)
    [wind_down] = [c for c in scheduler.consumers() if c.name == 'wind_down']
    column = Campaign.__table__.c.config.type
    assert isinstance(column, PydanticJSON)
    validate = column.adapter.validate_python
    decoded: list[CampaignConfig] = []

    def counted(value: object) -> CampaignConfig:
        decoded.append(config := validate(value))
        return config

    monkeypatch.setattr(column.adapter, 'validate_python', counted)
    wind_down.run(Turn(utcnow()))
    assert len(decoded) == 1


def test_an_implementer_that_starts_running_during_a_wind_down_pass_waits_for_the_next_pass(
    db: Database, campaign: Campaign, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its executor sets it running from a thread of its own, after the pass read the implementers and their campaigns.

    The pass is the first of the campaign to see one running: it must not look up a campaign that it did not read.
    """
    starting = running_agent_session(db, campaign, 'build', state=AgentSessionState.STARTING)
    scheduler = make_scheduler(db, PromptingRuntime(), tmp_path)
    [wind_down] = [c for c in scheduler.consumers() if c.name == 'wind_down']
    liveness = Agents._liveness

    def started_meanwhile(
        agents: Agents,
        s: Session,
        agent_sessions: Sequence[AgentSession],
        now: datetime,
        soonest: Soonest,
        kills: list[AgentSessionId],
    ) -> None:
        with elsewhere(db) as second, second.session() as other:  # the executor's start, from its own session
            other.get_one(AgentSession, starting).state = AgentSessionState.RUNNING
            other.commit()
        liveness(agents, s, agent_sessions, now, soonest, kills)

    monkeypatch.setattr(Agents, '_liveness', started_meanwhile)
    wind_down.run(Turn(utcnow()))
    monkeypatch.undo()
    wind_down.run(Turn(utcnow()))
    with db.session() as s:
        assert s.get_one(AgentSession, starting).state is AgentSessionState.RUNNING
    scheduler.stop(timeout=5)


@pytest.mark.usefixtures('daemon_api')
def test_an_implementer_that_left_a_job_running_after_it_ended_its_run_succeeds_and_the_job_is_killed(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless agent whose background job outlives its turn does not exit: it held the slot to the role timeout."""
    note = (
        "INSERT INTO comments (target_kind, target_id, author, kind, body) VALUES ('idea', 1, 'implementer#1', 'note',"
        " 'done')"
    )
    harness = (
        f'#!/bin/sh\necho step >> solve.txt\ngit commit -qam "step"\n{PILOOP_HINT} sql "{note}"\n{END_RUN}'
        'sleep 300 &\necho $! > ../child.pid\nwait\n'
    )
    write_toml(Path(campaign.path), harness, implementer_timeout=300)
    set_config(db, campaign)
    (idea,) = add_ideas(db, campaign, 'long')
    with db.session() as s:
        stored = s.get_one(Campaign, campaign.id)
        stored.config = reconfigured(stored.config, plugins={'role': {'implementer': {'end_grace': 0}}})
        s.commit()
    scheduler = make_scheduler(db, runtime, tmp_path)
    assert run_all(scheduler) == [1]
    pid_file = tmp_path / 'runs' / '1' / 'child.pid'
    wait_until(lambda: pid_file.exists() and pid_file.read_text().strip())
    child = int(pid_file.read_text())
    start = proc.started(child)
    assert start is not None
    run_all(scheduler)
    settle(scheduler, db, timeout=20)
    with db.session() as s:
        run = s.get_one(Run, 1)
        assert (run.status, run.end) == (RunStatus.SUCCEEDED, RunEnd.FINISHED)
        assert s.get_one(Idea, idea).status is IdeaStatus.DONE
    assert not proc.alive(child, start), 'the job it left is killed with it'
    scheduler.stop(timeout=5)


def test_a_stopped_campaign_is_measured_again_only_on_request(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """Measuring a suspicious result again is part of the review after a campaign stops. The baseline and the best
    that runs need are moot then: a new evaluator measures nothing unasked."""
    doubled = ['sh', '-c', reports(score='$(( 2 * $(wc -l < solve.txt) ))', size='1')]
    write_toml(Path(campaign.path), HARNESS_APPEND, evaluate=doubled)
    with db.session() as s:
        sync(s, s.get_one(Campaign, campaign.id))
        s.commit()
    stop_campaign(db, campaign, 'plateau: 5 runs without a new best')
    scheduler = make_scheduler(db, runtime, tmp_path)
    measured = mocker.patch.object(scheduler._controller, 'remeasure')
    run_all(scheduler)
    scheduler.wait(SETTLE)
    measured.assert_not_called()
    with db.session() as s:
        request_remeasure(s, s.get_one(Candidate, 1), System.HUMAN)
        s.commit()
    run_all(scheduler)
    scheduler.wait(SETTLE)
    measured.assert_called_once_with(1)


def test_one_daemon_measures_again_each_time_someone_asks(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """A campaign's re-measure slot frees when its re-measure ends, on the next pass, with no drain in between."""
    scheduler = make_scheduler(db, runtime, tmp_path)

    def answered(candidate_id: CandidateId) -> None:
        with db.session() as s:
            for asked, _ in pending(s, RemeasureRequested):
                answer(s, asked)
            s.commit()

    measured = mocker.patch.object(scheduler._controller, 'remeasure', side_effect=answered)
    for times in (1, 2):
        with db.session() as s:
            request_remeasure(s, s.get_one(Candidate, 1), System.HUMAN)
            s.commit()
        wait_until(lambda n=times: (run_all(scheduler), measured.call_count)[1] == n)
    scheduler.wait(SETTLE)
    assert measured.call_count == 2


def test_the_daemon_measures_a_candidate_again_when_someone_asks(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    """A requested re-measure goes through the queue of re-measures, after the baseline and the best that runs need."""
    scheduler = make_scheduler(db, runtime, tmp_path)
    measured = mocker.patch.object(scheduler._controller, 'remeasure')
    with db.session() as s:
        request_remeasure(s, s.get_one(Candidate, 1), System.ORCHESTRATOR)
        s.commit()
    run_all(scheduler)
    scheduler.wait(SETTLE)
    measured.assert_called_once_with(1)
