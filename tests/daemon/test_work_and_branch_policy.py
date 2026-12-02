"""The work policy and the branch policy: how many runs a campaign starts, and where each starts, each on its own."""

from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from pytest_mock import MockerFixture
from sqlalchemy import select

from piloop.actor import Agent, System
from piloop.campaign.stop import CampaignReopened
from piloop.config import ConfigError, load_campaign_config
from piloop.daemon.scheduler import Scheduler
from piloop.db.events import emit, has
from piloop.db.models import Campaign, Event, utcnow
from piloop.db.session import Database
from piloop.ids import RoleName, TargetKind, TargetRef
from piloop.plugins.campaign_type.accumulating import Accumulating
from piloop.plugins.campaign_type.accumulating.trunk import head
from piloop.plugins.campaign_type.contract import CAMPAIGN_TYPES
from piloop.plugins.campaign_type.kit.backlog.ops import BaseMoved
from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId, Origin
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.tables import Measurement
from piloop.plugins.campaign_type.kit.pool.pool import Pool
from piloop.plugins.campaign_type.kit.runs.branch_policy.contract import (
    BRANCH_POLICIES,
    BranchCase,
    BranchPolicy,
    picked,
)
from piloop.plugins.campaign_type.kit.runs.branch_policy.incumbent import Incumbent
from piloop.plugins.campaign_type.kit.runs.branch_policy.lines import BestLines
from piloop.plugins.campaign_type.kit.runs.ids import ATTEMPTS, IMPLEMENTER, RunEnd, RunId, RunStatus
from piloop.plugins.campaign_type.kit.runs.parents import parent_of, pick
from piloop.plugins.campaign_type.kit.runs.tables import Run, latest_agent_session
from piloop.plugins.campaign_type.optimization import Optimization, planner as planner_module
from piloop.plugins.fact_source.facts import HOURS, RUNS, Facts
from piloop.plugins.host import ContractBroken, data_errors
from piloop.plugins.role.contract import Continuity
from piloop.plugins.work_policy.contract import WORK_POLICIES, RoleSlots, WorkCase, WorkPolicy, planned
from piloop.plugins.work_policy.slots import Slots
from tests.conftest import PLUGIN, ScriptRuntime, campaigns_of, install_plugins, judged
from tests.daemon.test_accumulating_model import fresh
from tests.daemon.test_run_controller import controller
from tests.daemon.test_scheduler import add_ideas, claim_for_queued, make_scheduler, queued_runs, set_config
from tests.fixtures.plugin import Pinned

FIXER = RoleName('fixer')


def test_both_contracts_are_data_in_data_out() -> None:
    assert data_errors(WorkPolicy) == [] and data_errors(BranchPolicy) == []


def test_the_defaults_fill_every_free_slot_from_the_campaign_types_base() -> None:
    """The defaults are the run queue of before: what a campaign without the tables does."""
    assert WORK_POLICIES.selected({}) == Slots(refill=True)
    assert isinstance(BRANCH_POLICIES.selected({}), Incumbent)


def test_slots_fills_each_free_slot_and_with_refill_off_runs_each_slot_once() -> None:
    case = WorkCase(
        roles=(
            RoleSlots(role=IMPLEMENTER, slots=3, open=1, attempts=4),
            RoleSlots(role=FIXER, slots=2, open=0, attempts=1),
        )
    )
    assert Slots().plan(case) == {IMPLEMENTER: 2, FIXER: 2}
    assert Slots(refill=False).plan(case) == {IMPLEMENTER: 0, FIXER: 1}, 'each slot of a role runs one attempt'
    assert RoleSlots(role=IMPLEMENTER, slots=1, open=2, attempts=2).free == 0, 'a smaller max_concurrent frees none'


class Greedy(WorkPolicy):
    """For tests only: plans ``more`` runs past each role's free slots, for ``role`` when it names one."""

    more: int = 1
    role: str | None = None

    def plan(self, case: WorkCase) -> dict[RoleName, int]:
        return {RoleName(self.role or r.role): r.free + self.more for r in case.roles}


@pytest.mark.parametrize(
    ('policy', 'error'),
    [
        (Greedy(), "planned 3 runs for 'implementer', which has 2 free slots"),
        (Greedy(more=-3), "planned -1 runs for 'implementer', which has 2 free slots"),
        (Greedy(more=0, role='nobody'), "planned 2 runs for 'nobody', which has no role of this pass"),
    ],
)
def test_a_work_policy_never_plans_past_a_roles_free_slots(policy: WorkPolicy, error: str) -> None:
    case = WorkCase(roles=(RoleSlots(role=IMPLEMENTER, slots=2, open=0, attempts=0),))
    with pytest.raises(ContractBroken, match=error):
        planned(policy, case)
    assert planned(Slots(), case) == {IMPLEMENTER: 2}
    assert planned(Greedy(more=0, role=IMPLEMENTER), WorkCase(roles=())) == {}, 'a pass of no role plans nothing'


def test_incumbent_starts_from_the_base_and_lines_takes_the_best_lines_in_turn() -> None:
    def case(turn: int, *offered: int) -> BranchCase:
        return BranchCase(role=IMPLEMENTER, turn=turn, offered=tuple(CandidateId(c) for c in offered))

    assert [Incumbent().parent(case(n, 7, 8, 9)) for n in range(3)] == [7, 7, 7]
    assert [BestLines().parent(case(n, 7, 8, 9)) for n in range(4)] == [7, 8, 7, 8], 'the 2 best lines by default'
    assert [BestLines(width=5).parent(case(n, 7, 8, 9)) for n in range(4)] == [7, 8, 9, 7], 'only 3 are offered'
    assert [BestLines(width=1).parent(case(n, 7, 8)) for n in range(2)] == [7, 7], 'width 1 is incumbent'
    assert BestLines().parent(case(1, 7)) == 7, 'one candidate offered: every policy starts there'


def test_a_branch_policy_must_pick_an_offered_candidate() -> None:
    class Outside(BranchPolicy):
        def parent(self, case: BranchCase) -> CandidateId:
            return CandidateId(99)

    case = BranchCase(role=IMPLEMENTER, turn=0, offered=(CandidateId(1), CandidateId(2)))
    with pytest.raises(ContractBroken, match=r'branch policy Outside picked candidate#99, which is not one of'):
        picked(Outside(), case)
    reaches = [policy.reach() for policy in (Outside(), Incumbent(), BestLines(width=3))]
    assert reaches == [None, 1, 3], 'a policy that does not say is offered every candidate; incumbent the base alone'


def test_the_policies_are_keys_of_piloop_toml_that_validate_on_their_own_beside_the_roles_sections(
    campaign: Campaign,
) -> None:
    """Refill, the branch and what a run's agent sees are three tables: setting one leaves the others as they were."""
    path = Path(campaign.path)
    sections = ['context', 'queue', 'runs']
    each = {
        'work': {'work_policy': {'refill': False}},
        'branch': {'branch_policy': {'provider': 'lines', 'width': 3}},
        'context': {'role': {'implementer': {'sections': sections, 'continuity': 'resume'}}},
    }
    default = load_campaign_config(path)
    for name, plugins in each.items():
        cfg = load_campaign_config(path, plugins=plugins)
        work, branch = WORK_POLICIES.selected(cfg.plugins), BRANCH_POLICIES.selected(cfg.plugins)
        assert work == (Slots(refill=False) if name == 'work' else Slots()), name
        assert branch == (BestLines(width=3) if name == 'branch' else Incumbent()), name
        seen = (cfg.role(IMPLEMENTER).shown(), cfg.role(IMPLEMENTER).continuity)
        mine = (sections, Continuity.RESUME) if name == 'context' else None
        assert seen == (mine or (default.role(IMPLEMENTER).shown(), default.role(IMPLEMENTER).continuity)), name
    with pytest.raises(ConfigError, match='refill'):
        load_campaign_config(path, plugins={'work_policy': {'refill': 'sometimes'}})
    with pytest.raises(ConfigError, match='width'):
        load_campaign_config(path, plugins={'branch_policy': {'provider': 'lines', 'width': 0}})
    with pytest.raises(ConfigError, match='round_robin'):
        load_campaign_config(path, plugins={'branch_policy': {'provider': 'round_robin'}})


def end_runs(db: Database, end: RunEnd, *run_ids: int) -> None:
    """End the runs as ``end``, as their runs would."""
    with db.session() as s:
        for run_id in run_ids:
            run = s.get_one(Run, run_id)
            run.status, run.end, run.finished_at = end.status, end, utcnow()
        s.commit()


@pytest.mark.parametrize('refill', [True, False])
def test_refill_alone_decides_whether_a_slot_whose_run_ended_starts_another(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, refill: bool
) -> None:
    """Two slots. Both start a run at once either way. Once those ended, only refill starts two more; without it, a slot
    whose run was no attempt starts one again, and a reopen gives each slot its run again."""
    set_config(
        db, campaign, plugins={'role': {'implementer': {'max_concurrent': 2}}, 'work_policy': {'refill': refill}}
    )
    add_ideas(db, campaign, 'a', 'b', 'c')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    first = queued_runs(db, scheduler, campaign)
    assert [(r.status, r.base_candidate_id) for r in first] == [(RunStatus.QUEUED, 1)] * 2, 'the same start'
    assert len(queued_runs(db, scheduler, campaign)) == 2, 'both slots hold a run'
    end_runs(db, RunEnd.FINISHED, *(r.id for r in first))
    second = queued_runs(db, scheduler, campaign)
    assert len(second) == (4 if refill else 2)
    if refill:
        return
    end_runs(db, RunEnd.NOT_STARTED, first[1].id)
    assert len(queued_runs(db, scheduler, campaign)) == 3, 'a run that was no attempt frees its slot'
    end_runs(db, RunEnd.FINISHED, 3)
    with db.session() as s:
        emit(s, CampaignReopened(reason='more'), TargetRef(TargetKind.CAMPAIGN, campaign.id), System.HUMAN)
        s.commit()
    assert len(queued_runs(db, scheduler, campaign)) == 5, 'a reopened campaign runs each slot again'
    scheduler.stop(timeout=5)


def queue(db: Database, scheduler: Scheduler, campaign: Campaign, left: Facts) -> int:
    """Run one ``queue`` of the campaign's planner with what the stop rule leaves, and count the open runs."""
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        campaigns_of(scheduler)._planner(row).queue(s, row, left)
        s.commit()
        return len(s.scalars(select(Run).where(Run.status == RunStatus.QUEUED)).all())


@pytest.mark.parametrize('refill', [True, False])
def test_the_stop_rule_and_the_wrap_up_lead_bound_every_work_policy(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, refill: bool
) -> None:
    """Three free slots: what the stop rule leaves bounds the plan, whatever the policy."""
    plugins = {'role': {'implementer': {'max_concurrent': 3}}, 'work_policy': {'refill': refill}}
    set_config(db, campaign, plugins=plugins)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert queue(db, scheduler, campaign, Facts({RUNS.name: 0})) == 0, 'no run left'
    assert queue(db, scheduler, campaign, Facts({HOURS.name: 1 / 3600})) == 0, 'the stop is within the wrap-up lead'
    assert queue(db, scheduler, campaign, Facts({RUNS.name: 1})) == 1, 'one run left of three free slots'
    assert queue(db, scheduler, campaign, Facts({})) == 3, 'no limit: the free slots'
    scheduler.stop(timeout=5)


def line(
    db: Database, campaign: Campaign, name: str, parent: CandidateId, score: float, size: float | None = 1
) -> CandidateId:
    """A measured candidate ``name`` that a run made from ``parent``, judged as the daemon would. No ``size``: None."""
    with db.session() as s:
        c = Candidate(
            campaign_id=campaign.id, parent_id=parent, tree_sha=name, revision=name, summary=name, origin=Origin.RUN
        )
        s.add(c)
        s.flush()
        metrics = {'score': score} | ({} if size is None else {'size': size})
        evaluator = s.get_one(Campaign, campaign.id).evaluator_id
        s.add(Measurement(candidate_id=c.id, evaluator_id=evaluator, metrics=metrics))
        s.commit()
    judged(db, campaign.id)
    return c.id


@pytest.mark.parametrize('provider', ['incumbent', 'lines'])
def test_the_branch_policy_alone_decides_where_each_run_starts_and_a_claim_follows_its_pick(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, provider: str
) -> None:
    """Two lines from the baseline: ``a`` is the best, and ``b`` the best of the other line. ``lines`` starts the runs
    on both in turn; when ``b`` gets a better child, the run that it started there moves to the child as it claims."""
    a = line(db, campaign, 'a', CandidateId(1), 9)
    b = line(db, campaign, 'b', CandidateId(1), 8)
    plugins = {'role': {'implementer': {'max_concurrent': 3}}, 'branch_policy': {'provider': provider}}
    set_config(db, campaign, plugins=plugins)
    add_ideas(db, campaign, 'x', 'y', 'z')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    runs = queued_runs(db, scheduler, campaign)
    starts = [a, b, a] if provider == 'lines' else [a, a, a]
    assert [r.base_candidate_id for r in runs] == starts
    b2 = line(db, campaign, 'b2', b, 8.5)
    ex = controller(db, runtime, tmp_path)
    with db.session() as s:
        claim_for_queued(s, s.get_one(Campaign, campaign.id))
        s.commit()
        assert [s.get_one(Run, r.id).base_candidate_id for r in runs] == ([a, b2, a] if provider == 'lines' else starts)
        moved = s.scalars(select(Event).where(has(BaseMoved))).all()
        assert [e.target_id for e in moved] == ([runs[1].id] if provider == 'lines' else [])
        run, worker = s.get_one(Run, runs[1].id), latest_agent_session(s, runs[1].id)
        assert worker is not None
        agent = Agent(role=IMPLEMENTER, session=worker.id)
        context = ex._context(s, run.campaign.config, run, run.base, agent, 600)
    expected = (
        f'- Starting from candidate#{b2}, not the best (candidate#{a})'
        if provider == 'lines'
        else f'- Starting from candidate#{a}, the best'
    )
    assert any(text.startswith(expected) for text in context), context
    scheduler.stop(timeout=5)


def test_an_accumulating_campaign_offers_the_trunk_alone_so_every_branch_policy_starts_there(
    db: Database, tmp_path: Path
) -> None:
    campaign = fresh(db, tmp_path, 'type')
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        trunk = head(s, row)
        assert trunk is not None
        other = Candidate(campaign_id=row.id, parent_id=trunk.id, tree_sha='o', revision='o', origin=Origin.RUN)
        s.add(other)
        s.flush()
        s.add(Measurement(candidate_id=other.id, evaluator_id=row.evaluator_id, metrics={'score': 99, 'size': 1}))
        s.flush()
        parents = Accumulating().parents(s, row)
        assert parents == [trunk]
        row.config = load_campaign_config(Path(row.path), plugins={'branch_policy': {'provider': 'lines', 'width': 4}})
        assert [pick(row, IMPLEMENTER, n, parents).id for n in range(3)] == [trunk.id] * 3
        s.rollback()


def test_a_campaign_without_a_base_offers_nothing_and_a_run_of_it_has_no_pick(db: Database, campaign: Campaign) -> None:
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        bare = Campaign(name='bare', path=row.path, config=row.config, type=row.type)
        s.add(bare)
        s.flush()
        run = Run(campaign_id=bare.id, base_candidate_id=CandidateId(1), harness='script', model='m')
        s.add(run)
        s.flush()
        assert Optimization().parents(s, bare) == []
        assert parent_of(s, run) is None
        s.rollback()


def told(db: Database, runtime: ScriptRuntime, tmp_path: Path, run_id: RunId) -> str:
    """The line of the brief of run ``run_id`` that says where it starts, as its launch renders it."""
    ex = controller(db, runtime, tmp_path)
    with db.session() as s:
        run, worker = s.get_one(Run, run_id), latest_agent_session(s, run_id)
        assert worker is not None
        agent = Agent(role=IMPLEMENTER, session=worker.id)
        context = ex._context(s, run.campaign.config, run, run.base, agent, 600)
    return next(text for text in context if text.startswith('- Starting from'))


@pytest.mark.parametrize('provider', ['incumbent', 'lines'])
def test_the_brief_names_where_the_run_was_queued_and_the_best_at_its_launch_whatever_the_ranks_since(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, provider: str
) -> None:
    """The ranks change between a run's queue and its launch: a third line takes the second place, which ``lines``
    would give the second run now, and then a new best comes. The brief says where each run was queued, and whether
    that is the best now, not where the policy would pick now."""
    a = line(db, campaign, 'a', CandidateId(1), 9)
    b = line(db, campaign, 'b', CandidateId(1), 8)
    plugins = {'role': {'implementer': {'max_concurrent': 2}}, 'branch_policy': {'provider': provider}}
    set_config(db, campaign, plugins=plugins)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    first, second = queued_runs(db, scheduler, campaign)
    assert [first.base_candidate_id, second.base_candidate_id] == ([a, b] if provider == 'lines' else [a, a])
    line(db, campaign, 'c', CandidateId(1), 8.5)
    which = f'not the best (candidate#{a})' if provider == 'lines' else 'the best'
    assert told(db, runtime, tmp_path, second.id).startswith(
        f'- Starting from candidate#{second.base_candidate_id}, {which}: score='
    )
    d = line(db, campaign, 'd', a, 9.5)
    assert told(db, runtime, tmp_path, first.id).startswith(
        f'- Starting from candidate#{a}, not the best (candidate#{d}):'
    )
    scheduler.stop(timeout=5)


def test_a_type_whose_base_is_not_the_best_starts_every_run_and_every_claim_from_its_base(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pinned`` moves its base to the baseline. ``lines`` then has its base alone to pick, at the queue and at a claim
    after a new best; ``optimization`` would offer the best and its other line."""
    install_plugins(monkeypatch, [EntryPoint('pinned', f'{PLUGIN}:Pinned', CAMPAIGN_TYPES.group)])
    a = line(db, campaign, 'a', CandidateId(1), 9)
    b = line(db, campaign, 'b', CandidateId(1), 8)
    with db.session() as s:
        s.get_one(Campaign, campaign.id).type = 'pinned'
        s.commit()
    plugins = {'role': {'implementer': {'max_concurrent': 3}}, 'branch_policy': {'provider': 'lines', 'width': 3}}
    set_config(db, campaign, plugins=plugins)
    add_ideas(db, campaign, 'x', 'y', 'z')
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    runs = queued_runs(db, scheduler, campaign)
    assert [r.base_candidate_id for r in runs] == [1, 1, 1]
    a2 = line(db, campaign, 'a2', a, 9.5)
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        assert [c.id for c in Pinned().parents(s, row)] == [1]
        assert [c.id for c in Optimization().parents(s, row)] == [a2, b]
        claim_for_queued(s, row)
        s.commit()
        assert [s.get_one(Run, r.id).base_candidate_id for r in runs] == [1, 1, 1]
        assert s.scalars(select(Event).where(has(BaseMoved))).all() == []
    assert told(db, runtime, tmp_path, runs[1].id).startswith('- Starting from candidate#1, the best:')
    scheduler.stop(timeout=5)


def test_the_default_pass_reads_no_other_line_and_asks_no_work_policy_without_a_free_slot(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path, mocker: MockerFixture
) -> None:
    a = line(db, campaign, 'a', CandidateId(1), 9)
    line(db, campaign, 'b', CandidateId(1), 8)
    set_config(db, campaign, plugins={'role': {'implementer': {'max_concurrent': 2}}})
    add_ideas(db, campaign, 'x', 'y')
    parents = mocker.spy(Optimization, 'parents')
    policy = mocker.patch.object(planner_module, 'planned', wraps=planned)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert [r.base_candidate_id for r in queued_runs(db, scheduler, campaign)] == [a, a]
    assert policy.call_count == 1
    assert len(queued_runs(db, scheduler, campaign)) == 2, 'both slots hold a run'
    assert policy.call_count == 1, 'no free slot: the policy is not asked, and no attempt is counted'
    with db.session() as s:
        claim_for_queued(s, s.get_one(Campaign, campaign.id))
        s.commit()
    assert parents.call_count == 0, 'incumbent reaches the base alone: no other line is read'
    scheduler.stop(timeout=5)


SIZE_GUARDRAIL = [
    {'name': 'score', 'direction': 'higher', 'role': 'primary'},
    {'name': 'size', 'direction': 'lower', 'role': 'guardrail', 'margin': 1},
]


def test_with_a_guardrail_lines_offers_only_lines_that_the_best_rule_kept(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """``size`` is a guardrail with margin 1. ``b`` was the best before ``a``: the rule kept it, a valid other line.
    ``v`` breaks the guardrail, and ``m`` reports no size. Neither beats ``a``, so the rule never judged them: no run
    starts there unasked, though the brief still names them to the worker."""
    with db.session() as s:
        size = s.scalars(select(Measurement.metrics).where(Measurement.candidate_id == 1)).one()['size']
    plugins = {'role': {'implementer': {'max_concurrent': 4}}, 'branch_policy': {'provider': 'lines', 'width': 4}}
    set_config(db, campaign, metrics=SIZE_GUARDRAIL, plugins=plugins)
    b = line(db, campaign, 'b', CandidateId(1), 7, size)
    a = line(db, campaign, 'a', CandidateId(1), 9, size)
    v = line(db, campaign, 'v', CandidateId(1), 8, 1000)
    m = line(db, campaign, 'm', CandidateId(1), 8.5, None)
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        pool = Pool.of(s, row, row.config.all_tracks[0])
        assert (pool.best(), pool.fold.kept) == (a, {b, a})
        assert [pool.refusal(c) for c in (v, m)] == [None, None], 'never judged: nothing refused them'
        assert pool.worth_branching(3) == [a, m, v, b], 'the lines that the brief names'
        assert [c.id for c in Optimization().parents(s, row)] == [a, b]
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    assert [r.base_candidate_id for r in queued_runs(db, scheduler, campaign)] == [a, b, a, b]
    scheduler.stop(timeout=5)


def test_without_a_guardrail_the_baseline_rule_has_nothing_to_refuse_so_any_line_is_offered(
    db: Database, campaign: Campaign
) -> None:
    a = line(db, campaign, 'a', CandidateId(1), 9)
    b = line(db, campaign, 'b', CandidateId(1), 8)
    with db.session() as s:
        row = s.get_one(Campaign, campaign.id)
        pool = Pool.of(s, row, row.config.all_tracks[0])
        assert pool.fold.kept == {a} and pool.startable(b)
        assert [c.id for c in Optimization().parents(s, row)] == [a, b]


def test_with_refill_off_only_a_run_that_was_no_attempt_frees_its_slot_across_a_restart_and_a_config_change(
    db: Database, campaign: Campaign, runtime: ScriptRuntime, tmp_path: Path
) -> None:
    """One slot for each way that a run ends. The slots whose run was no attempt (a cancel, a lost worker, a daemon
    that stopped or died, ...) start another run; the others stay idle. A new daemon reads the same attempts. A larger
    ``max_concurrent`` adds its slots alone: the attempts count since the campaign last opened, not since the change."""
    ends = list(RunEnd)
    plugins = {'role': {'implementer': {'max_concurrent': len(ends)}}, 'work_policy': {'refill': False}}
    set_config(db, campaign, plugins=plugins)
    scheduler = make_scheduler(db, runtime, tmp_path, claims=False)
    first = queued_runs(db, scheduler, campaign)
    assert len(first) == len(ends)
    for run, end in zip(first, ends, strict=True):
        end_runs(db, end, run.id)
    again = [e for e in ends if e not in ATTEMPTS]
    assert {RunEnd.CANCELLED, RunEnd.WORKER_LOST, RunEnd.DAEMON_STOPPED, RunEnd.STALE} <= set(again)
    second = queued_runs(db, scheduler, campaign)[len(first) :]
    assert len(second) == len(again)
    end_runs(db, RunEnd.FINISHED, *(r.id for r in second))
    assert len(queued_runs(db, scheduler, campaign)) == len(first) + len(second), 'each slot ran one attempt'
    scheduler.stop(timeout=5)
    restarted = make_scheduler(db, runtime, tmp_path, claims=False)
    assert len(queued_runs(db, restarted, campaign)) == len(first) + len(second), 'a restart starts no new wave'
    plugins['role']['implementer']['max_concurrent'] = len(ends) + 1
    set_config(db, campaign, plugins=plugins)
    assert len(queued_runs(db, restarted, campaign)) == len(first) + len(second) + 1, 'the new slot runs once'
    restarted.stop(timeout=5)
