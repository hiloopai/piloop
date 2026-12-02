import errno
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import cyclopts
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from covalence import Cid
from dirty_equals import IsStr
from git import Repo
from inline_snapshot import snapshot
from pydantic import SecretStr
from pytest_mock import MockerFixture
from rich.console import Console
from rich.table import Table
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from piloop.actor import System
from piloop.agents.results import PromptOutcome
from piloop.api.client import Client, NoDaemon
from piloop.api.contract import SecretCredential, Selection, SyncBody, TokenCredential
from piloop.campaign import campaigns as campaign_module, inbox
from piloop.campaign.campaigns import CampaignAdded
from piloop.campaign.stop import CampaignReopened, CancelRequested, StopRequested
from piloop.cli import (
    agents as agents_cli,
    campaign as campaign_cli,
    common,
    daemon as daemon_cli,
    install,
    local,
    main as cli,
    views,
)
from piloop.config import ConfigError
from piloop.daemon.main import Daemon
from piloop.daemon.serve import LOCK_ENV, acquire, running_pid
from piloop.db import feed as db_feed, session, sql
from piloop.db.events import emit, has
from piloop.db.models import ENDED, AgentSession, AgentSessionState, Campaign, Comment, Event, utcnow
from piloop.db.schema import CORE
from piloop.db.session import Database, alembic_config, described, heads, migrate, stamps
from piloop.db.triggers.changelog import CampaignConfigChanged, CampaignStatusChanged
from piloop.ids import CampaignId, CampaignStatus, CommentId, CommentKind, Ending, TargetKind, TargetRef
from piloop.plugins import host
from piloop.plugins.campaign_type.kit.backlog.ids import IdeaStatus
from piloop.plugins.campaign_type.kit.backlog.ops import BaseChosen
from piloop.plugins.campaign_type.kit.backlog.tables import Idea
from piloop.plugins.campaign_type.kit.candidates.ids import CANDIDATE, CandidateId, Origin
from piloop.plugins.campaign_type.kit.candidates.references import CandidateImported
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.ids import RungName
from piloop.plugins.campaign_type.kit.evaluation.measure import RemeasureRequested
from piloop.plugins.campaign_type.kit.evaluation.tables import Evaluation, Evaluator, Measurement
from piloop.plugins.campaign_type.kit.pool.pool import Pool, track_of
from piloop.plugins.campaign_type.kit.pool.scored import record_scored
from piloop.plugins.campaign_type.kit.runs.ids import IMPLEMENTER, RUN, RunId, RunStatus
from piloop.plugins.campaign_type.kit.runs.tables import Run, RunClaim, working_on
from piloop.plugins.cas.disk import DiskCas
from piloop.plugins.executor.kit.capacity import GB, HostSample
from piloop.plugins.executor.kit.leases import Leases
from piloop.plugins.executor.kit.tables import InstanceEnd, WorkerInstance, WorkerInstanceState
from piloop.plugins.runtime.kit import tags
from piloop.settings import Settings
from piloop.store.chunks import Chunked
from piloop.version import direct_url, installed
from piloop.watch.app import Watch
from tests.conftest import (
    AUDITOR,
    at_head,
    disk,
    example,
    hold_lock,
    judged,
    launched,
    measuring,
    reports_py,
    serving_api,
    wait_until,
)
from tests.daemon.test_run_controller import set_config
from tests.daemon.test_serve import alive, piloop as serve_piloop
from tests.daemon.test_submissions import commit, running, worktree
from tests.db.test_migrations import FLOOR_CHAIN, FLOOR_HEAD, TOO_OLD, alembic, at_floor
from tests.test_lease import Recorder
from tests.usage.test_usage import SAID_SESSIONS

HEAD = ScriptDirectory.from_config(alembic(Path('unused.db'))).get_current_head()
"""Core's revision that every command migrates to; the migrations, not this file, say which."""
HEADS = described(heads())
"""Every chain's revision that every command migrates to, as the commands print them."""
PLUGINS = {name: head for name, head in heads().items() if name != CORE}
FLOOR = f'{FLOOR_CHAIN} {FLOOR_HEAD}'
"""The chain that ``at_floor`` takes back, at the floor's head, as the commands print it: core's head is the floor's."""
MIGRATED = f'{FLOOR} → {heads()[FLOOR_CHAIN]}'
"""What ``piloop migrate`` prints that it moved, from ``at_floor``."""
FIRST = ', '.join(f'{name} none → {head}' for name, head in PLUGINS.items())
"""The first migration of every plugin's chain, as ``piloop migrate`` prints it. A database that a test downgrades
keeps the plugins at their heads."""


def run_cli(tokens: list[str]) -> None:
    with cli.answered():
        cli.app(tokens, result_action='return_value', exit_on_error=False)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, schema: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Console]:
    """The test's home. Once the test ends, pass or fail, every process of the home is killed.

    A test stops the daemon that it started (``serve --detach``) only on its last line.
    """
    at_head(schema, tmp_path / 'piloop.db')
    monkeypatch.setattr(
        common,
        'settings',
        Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools'),
    )
    monkeypatch.setattr(campaign_module, 'settings', common.settings)
    console = Console(record=True, width=200, force_terminal=False)
    monkeypatch.setattr(common, 'console', console)
    yield console
    tags.kill_tagged(f'PILOOP_HOME={tmp_path}')


@pytest.fixture
def no_database(isolated_home: Console) -> None:
    """A home that no client has opened yet: ``isolated_home`` starts at head, and these tests watch the schema appear."""
    (common.settings.home / 'piloop.db').unlink()


@pytest.fixture
def out(isolated_home: Console):
    def read() -> str:
        return isolated_home.export_text(clear=True)

    return read


@pytest.mark.usefixtures('api')
def test_campaign_and_idea_lifecycle(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    assert out().splitlines()[:2] == [
        'campaign demo #1 registered; measuring baseline candidate#1 (`piloop eval queue` shows it; Ctrl-C stops only'
        ' the wait)',
        'baseline candidate#1: score 1, size 5',
    ], 'a hand-made campaign: nothing to write; what init waits for comes before the wait'

    run_cli(['idea', 'add', 'demo', 'more lines', '--hypothesis', 'lines help', '--priority', '1'])
    run_cli(['idea', 'add', str(campaign_path), 'later'])
    run_cli(['idea', 'add', 'demo', 'even more lines', '--after', '1', '--after', '2'])
    assert out().splitlines() == [
        'idea#1 open p1: more lines',
        'idea#2 open p2: later',
        'idea#3 open p2: even more lines',
    ]

    run_cli(['history', 'demo'])
    text = out()
    assert 'History: ideas (3 of 3)' in text and 'History: new bests' in text
    assert 'Research pack: metrics' in text and 'Research pack: orchestrator and human digests' in text, 'the pack'
    assert 'more lines' in text and 'held by idea#1 (open), idea#2 (open)' in text
    assert '  id   status ' in text and '## ' not in text, 'a terminal table, not the brief markdown'

    run_cli(['status'])
    text = re.sub(r'\b\d+s (old|ago)\b', r'Ns \1', out())  # the second may tick over since init
    assert 'best: candidate#1 · score: 1 · may be best on score: 1 · candidates: 1 · evaluator: #1, Ns old' in text
    assert '- Ideas: 2 open, 1 held (idea#3 on idea#1 (open), idea#2 (open));' in text
    assert '  - idea#1 p1 "more lines" by human, Ns ago\n  - idea#2 p2 "later" by human, Ns ago\n\n## Agents' in text
    assert '### Tools' not in text, 'the cheat sheet is for agents'

    run_cli(['init', str(campaign_path)])
    assert out().strip() == 'campaign demo #1 already registered; config re-read from piloop.toml'

    (campaign_path / 'brief.md').write_text('rule ' * 401)
    run_cli(['init', str(campaign_path)])
    assert out().strip().splitlines()[0] == (
        f'warning: {campaign_path}/brief.md has 401 words, over the budget of 400 ([agents] brief_words): rewrite it'
        ' to the budget, never append. Say what to improve, how to work, and that the evaluator is the check.'
    )


@pytest.mark.usefixtures('api')
def test_a_worker_claims_or_proposes_an_idea_and_ends_its_run_through_the_api_signed_as_itself(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``piloop idea claim``, ``piloop idea propose``, ``piloop submit`` and ``piloop run end`` act for the caller's run,
    signed by it. A run ends as submitted only once it submitted a version."""
    run_cli(['init', str(campaign_path)])
    run_cli(['idea', 'add', 'demo', 'try a cache', '--hypothesis', 'decoding repeats', '--plan', 'memoize decode()'])
    db = Database(common.settings.database_url, actor=System.DAEMON)
    with db.session() as s:
        for _ in range(2):
            run = Run(campaign_id=1, base_candidate_id=1, harness='script', model='m', status=RunStatus.RUNNING)
            s.add(run)
            s.flush()
            s.add(AgentSession(kind=IMPLEMENTER, campaign_id=1, subject=TargetRef(RUN, run.id), reason='a free slot'))
        s.commit()
    out()

    def as_(actor: str, *argv: str) -> None:
        settings = Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools', actor=actor)
        monkeypatch.setattr(common, 'settings', settings.model_copy(update=launched(tmp_path, actor)))
        run_cli(list(argv))

    as_('implementer#1', 'idea', 'claim', '1')
    as_('implementer#2', 'idea', 'propose', 'halve the window', '--hypothesis', 'fewer misses')
    assert out().splitlines() == [
        'idea#1 claimed: try a cache',
        'Hypothesis: decoding repeats',
        'Plan: memoize decode()',
        'idea#2 claimed: halve the window',
    ], 'a worker that claims an idea gets what the board does not show: its hypothesis and its plan'
    with pytest.raises(SystemExit, match='idea#2 is claimed: claim an open idea'):
        as_('implementer#1', 'idea', 'claim', '2')
    with db.session() as s:
        assert [(r.id, r.claims[0].idea_id, r.claims[0].attempt) for r in s.scalars(select(Run).order_by(Run.id))] == [
            (1, 1, 1),
            (2, 2, 1),
        ]
        claims = s.scalars(select(Event).where(Event.kind == 'idea.status').order_by(Event.id)).all()
        assert [(e.target_id, e.actor) for e in claims] == [(1, 'implementer#1'), (2, 'implementer#2')], (
            'each claim is signed by its worker'
        )
        assert s.get_one(Idea, 2).created_by == 'implementer#2'
        s.execute(update(AgentSession).values(state=AgentSessionState.RUNNING))
        s.commit()
    with pytest.raises(SystemExit, match='run#1 submitted nothing: `piloop submit` first'):
        as_('implementer#1', 'run', 'end', 'submitted')
    checkout = worktree(db_campaign(db), tmp_path)
    commit(checkout, 'base\na cached line\n')
    monkeypatch.chdir(checkout)
    as_('implementer#1', 'submit')
    as_('implementer#1', 'run', 'end', 'submitted')
    as_('implementer#2', 'run', 'end', 'gave_up', '--reason', 'the cache never warms')
    assert out().splitlines() == [
        'candidate#2 is queued: where it stands comes as a [piloop] message',
        'run#1 ended as submitted: the daemon ends this session in a moment',
        'run#2 ended as gave_up: the daemon ends this session in a moment',
    ]
    with pytest.raises(SystemExit, match='run#1 was ended already: submitted'):
        as_('implementer#1', 'run', 'end', 'gave_up', '--reason', 'second thoughts')
    with db.session() as s:
        ends = s.scalars(select(Event).where(Event.kind == 'run.end_requested').order_by(Event.id)).all()
        assert [(e.target_id, e.actor) for e in ends] == [(1, 'implementer#1'), (2, 'implementer#2')]
    db.close()


@pytest.mark.usefixtures('api')
def test_a_claim_or_a_proposal_with_a_base_starts_the_run_from_that_candidate_and_moves_the_checkout_to_it(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    repo = Repo(campaign_path)
    baseline = repo.head.commit.hexsha
    repo.git.checkout('-qb', 'elsewhere')
    (campaign_path / 'solve.txt').write_text('')
    repo.git.commit('-qam', 'an empty solution')
    elsewhere = repo.head.commit.hexsha
    repo.git.checkout('-q', 'main')
    run_cli(['candidate', 'import', 'demo', 'elsewhere'])
    run_cli(['idea', 'add', 'demo', 'try a cache'])
    db = Database(common.settings.database_url, actor=System.DAEMON)
    with db.session() as s:
        for _ in range(3):
            run = Run(campaign_id=1, base_candidate_id=1, harness='script', model='m', status=RunStatus.RUNNING)
            s.add(run)
            s.flush()
            s.add(AgentSession(kind=IMPLEMENTER, campaign_id=1, subject=TargetRef(RUN, run.id), reason='a free slot'))
        s.commit()
    checkout = tmp_path / 'checkout'
    repo.git.worktree('add', '-q', '--detach', str(checkout), baseline)
    monkeypatch.chdir(checkout)
    out()

    def as_(actor: str, *argv: str) -> None:
        settings = Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools', actor=actor)
        monkeypatch.setattr(common, 'settings', settings.model_copy(update=launched(tmp_path, actor)))
        run_cli(list(argv))

    with pytest.raises(SystemExit, match='no candidate#99'):
        as_('implementer#1', 'idea', 'claim', '1', '--base', '99')
    as_('implementer#1', 'idea', 'claim', '1', '--base', '2')
    assert out().splitlines() == [
        'idea#1 claimed: try a cache',
        f'your checkout is at candidate#2 ({elsewhere[:12]})',
    ]
    assert Repo(checkout).head.commit.hexsha == elsewhere, 'the checkout of the caller moved'
    as_('implementer#2', 'idea', 'propose', 'halve the window', '--base', '1')
    assert out().splitlines() == [
        'idea#2 claimed: halve the window',
        f'your checkout is at candidate#1 ({baseline[:12]})',
    ]
    assert Repo(checkout).head.commit.hexsha == baseline
    (checkout / 'solve.txt').write_text('a change of my own\n')
    with pytest.raises(
        SystemExit,
        match=rf'(?s)^your run starts from candidate#2, but your checkout did not move: .*solve.txt.*Move it to'
        rf' {elsewhere} before'
        r' you commit\.$',
    ):
        as_('implementer#3', 'idea', 'propose', 'from the solution', '--base', '2')
    with db.session() as s:
        assert [r.base_candidate_id for r in s.scalars(select(Run).order_by(Run.id))] == [2, 1, 2], (
            'the daemon starts the run from its base also when the checkout cannot move'
        )
        chosen = s.scalars(select(Event).where(Event.kind == 'run.base_chosen').order_by(Event.id)).all()
        assert [(e.target_id, e.actor, e.payload) for e in chosen] == [
            (1, 'implementer#1', BaseChosen(candidate=CandidateId(2), was=CandidateId(1))),
            (2, 'implementer#2', BaseChosen(candidate=CandidateId(1), was=CandidateId(1))),
            (3, 'implementer#3', BaseChosen(candidate=CandidateId(2), was=CandidateId(1))),
        ]
    db.close()


@pytest.mark.usefixtures('auditor', 'api')
def test_a_role_that_does_no_runs_the_orchestrator_and_humans_add_ideas_and_a_role_that_does_runs_files_none(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])

    def as_(actor: str, *argv: str) -> None:
        settings = Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools', actor=actor)
        if '#' in actor:
            settings = settings.model_copy(update=launched(tmp_path, actor))
        monkeypatch.setattr(common, 'settings', settings)
        run_cli(list(argv))

    out()
    as_('auditor#7', 'idea', 'add', 'demo', 'longer lines', '--from', 'l.md', '--plan', 'one line more')
    as_('orchestrator', 'idea', 'add', 'demo', 'from the digest')
    as_('human', 'idea', 'add', 'demo', 'just try it')
    assert out().splitlines() == [
        'idea#1 open p2: longer lines',
        'idea#2 open p2: from the digest',
        'idea#3 open p2: just try it',
    ], 'every idea is open on the board'
    with pytest.raises(SystemExit, match='implementer#3 files no ideas for others: a worker tries one of its own'):
        as_('implementer#3', 'idea', 'add', 'demo', 'just do it')
    as_('auditor#7', 'idea', 'add', 'demo', 'a long plan', '--plan', ' '.join(['step'] * 151))
    assert out().splitlines() == ['idea#4 open p2: a long plan'], "no cap on the plan of an auditor's idea"

    db = Database(common.settings.database_url, actor=System.HUMAN)
    with db.session() as s:
        rows = [(i.created_by, i.provenance) for i in s.scalars(select(Idea))]
        assert rows == [('auditor#7', 'l.md'), ('orchestrator', None), ('human', None), ('auditor#7', None)]
        assert [e.actor for e in s.scalars(select(Event).where(Event.kind == 'idea.created'))] == [
            'auditor#7',
            'orchestrator',
            'human',
            'auditor#7',
        ]
    db.close()


@pytest.mark.usefixtures('api')
def test_status_shows_why_a_campaign_stopped_and_init_resumes_it_when_the_stop_table_changes(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)

    def stop(reason: str) -> None:
        with db.session() as s:
            campaign = s.get_one(Campaign, 1)
            campaign.status, campaign.stopped_reason = CampaignStatus.STOPPED, reason
            s.commit()

    def state() -> tuple[CampaignStatus, str | None]:
        with db.session() as s:
            campaign = s.get_one(Campaign, 1)
            return campaign.status, campaign.stopped_reason

    stop('target: score 3.0000 ≥ 3')
    out()
    run_cli(['status', 'demo'])
    lines = out().splitlines()
    assert f' demo #1  {campaign_path} ' in lines[1] and lines[4].endswith(
        ' · stopped because: target: score 3.0000 ≥ 3'
    ), 'in the headline'
    run_cli(['init', str(campaign_path)])
    assert out().strip() == 'campaign demo #1 already registered; config re-read from piloop.toml'
    assert state() == (CampaignStatus.STOPPED, 'target: score 3.0000 ≥ 3'), 'the same conditions: still stopped'

    toml = campaign_path / 'piloop.toml'
    toml.write_text(toml.read_text() + '\n[plugins.stop_rule]\ntarget = 4\n')
    run_cli(['init', str(campaign_path)])
    assert out().strip() == (
        'campaign demo #1 already registered; config re-read from piloop.toml; reopened: its stop rule changed, and its'
        ' limits count from now'
    )
    assert state() == (CampaignStatus.ACTIVE, None)
    run_cli(['status', 'demo'])
    assert 'stopped' not in out()
    with db.session() as s:
        logged = [
            (e.kind, e.actor, e.payload)
            for e in s.scalars(select(Event).where(Event.target_kind == TargetKind.CAMPAIGN))
        ]
        assert [e for e in logged if e[0] == 'campaign.config'] == [
            ('campaign.config', 'human', CampaignConfigChanged())
        ], 'the [stop] table that init read changed the stored config, once'
        assert [e for e in logged if e[0] != 'campaign.config'] == [
            ('campaign.added', 'human', CampaignAdded(baseline=CandidateId(1))),
            (
                'campaign.status',
                'human',
                CampaignStatusChanged(
                    old=CampaignStatus.ACTIVE, new=CampaignStatus.STOPPED, stopped_reason='target: score 3.0000 ≥ 3'
                ),
            ),
            (
                'campaign.status',
                'human',
                CampaignStatusChanged(old=CampaignStatus.STOPPED, new=CampaignStatus.ACTIVE, stopped_reason=None),
            ),
            ('campaign.reopened', 'human', CampaignReopened(reason='its stop rule changed in piloop.toml')),
        ], 'the stop and the reopen are the same change-log event, whoever wrote the row; init reopens as `reopen` does'
    db.close()


@pytest.mark.usefixtures('api')
def test_init_says_why_a_stopped_campaign_whose_stop_rule_changed_stays_stopped(campaign_path: Path, out) -> None:
    """``piloop init`` reopens only as ``piloop campaign reopen`` would: one that still winds down stays stopped."""
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        row = s.get_one(Campaign, 1)
        row.status, row.stopped_reason = CampaignStatus.STOPPED, 'max_runs: 2 runs'
        s.add(AgentSession(kind=IMPLEMENTER, campaign_id=1, state=AgentSessionState.RUNNING))
        s.commit()
    toml = campaign_path / 'piloop.toml'
    toml.write_text(toml.read_text() + '\n[plugins.stop_rule]\nmax_runs = 5\n')
    out()
    run_cli(['init', str(campaign_path)])
    assert out().strip() == (
        'campaign demo #1 already registered; config re-read from piloop.toml; its stop rule changed, but it stays'
        ' stopped: demo is still stopping; agents #1 are not over: try again once it is closed and its runs are over'
        ' (`piloop campaign reopen demo`)'
    )
    db.close()


@pytest.mark.usefixtures('api')
def test_a_subdirectory_or_worktree_of_a_campaign_resolves_to_it(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    sub = campaign_path / 'src' / 'deep'
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    run_cli(['status'])
    assert f' demo #1  {campaign_path} ' in out(), 'cwd in a subdirectory'
    monkeypatch.chdir(tmp_path)
    run_cli(['status', str(sub)])
    assert f' demo #1  {campaign_path} ' in out(), 'a path ref inside the repo'
    worktree = tmp_path / 'worktree'
    Repo(campaign_path).git.worktree('add', '--detach', '--quiet', str(worktree), 'HEAD')
    monkeypatch.chdir(worktree)
    run_cli(['history'])
    assert f' demo #1  {campaign_path} ' in out(), 'cwd in a linked worktree outside the repo'


@pytest.mark.usefixtures('api')
def test_outside_every_campaign_the_only_active_one_is_meant_else_all_of_them(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    monkeypatch.chdir(tmp_path)
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        campaign = s.get_one(Campaign, 1)
        s.add(
            Campaign(
                name='other', path='/other', config=campaign.config, status=CampaignStatus.STOPPED, stopped_reason='r'
            )
        )
        s.add(
            Campaign(
                name='third',
                path='/third',
                config=campaign.config,
                status=CampaignStatus.STOPPED,
                stopped_reason='max_runs: 2 runs',
            )
        )
        s.commit()
    run_cli(['status'])
    text = out()
    assert f' demo #1  {campaign_path} ' in text and 'other' not in text, 'one active campaign: that one'

    with db.session() as s:
        other = s.get_one(Campaign, 2)
        other.status, other.stopped_reason = CampaignStatus.ACTIVE, None
        s.commit()
    run_cli(['status'])
    text = out()
    assert ' demo #1 ' in text and ' other #2 ' in text and ' third #3 ' in text, 'several active: every campaign'

    with db.session() as s:
        for campaign in s.scalars(select(Campaign)):
            campaign.status, campaign.stopped_reason = CampaignStatus.STOPPED, 'by the test'
        s.commit()
    run_cli(['status'])
    text = out()
    assert ' demo #1 ' in text and ' other #2 ' in text and ' third #3 ' in text, 'none active: every campaign'
    db.close()


@pytest.mark.usefixtures('api')
def test_init_blank_then_register_then_reread(tmp_path: Path, out) -> None:
    path = tmp_path / 'fresh'
    run_cli(['init', str(path)])
    text = out()
    assert text.startswith('wrote .gitignore\nwrote brief.md\nwrote evaluate.py\nwrote piloop.toml\n')
    assert 'The evaluate command is the referee' in text and 'still the template stub' in text
    assert Repo(path).head.commit.summary == 'campaign: baseline'
    (path / 'evaluate.py').write_text(reports_py(score=2))
    run_cli(['init', str(path)])
    text = out()
    assert 'campaign fresh #1 registered; measuring baseline candidate#1' in text and 'wrote' not in text
    assert 'baseline candidate#1: score 2\n' in text
    assert 'next: add ideas: `piloop idea add fresh' in text
    assert Repo(path).head.commit.summary == 'piloop init: evaluate.py' and not Repo(path).is_dirty(), (
        'the edit was committed'
    )
    run_cli(['init', str(path)])
    assert 'campaign fresh #1 already registered; config re-read' in out()


@pytest.mark.usefixtures('api')
def test_init_names_the_campaign_once(tmp_path: Path, out) -> None:
    path = tmp_path / '2024'
    run_cli(['init', str(path)])
    assert 'name = "campaign-2024"' in (path / 'piloop.toml').read_text(), 'a name of digits would be an id'
    (path / 'evaluate.py').write_text(reports_py(score=2))
    with pytest.raises(SystemExit, match="^'7' is no campaign name: a reference of digits names a campaign by its id$"):
        run_cli(['init', '--name', '7', str(path)])
    with pytest.raises(SystemExit, match=r"""^'a b' is no campaign name: use letters, digits, "\.", "_" and "-"$"""):
        run_cli(['init', '--name', 'a b', str(path)])
    run_cli(['init', '--name', 'chosen', str(path)])
    assert 'campaign chosen #1 registered' in out()
    with pytest.raises(SystemExit, match=f'^{path} is campaign chosen #1 already: a campaign keeps its name$'):
        run_cli(['init', '--name', 'other', str(path)])
    run_cli(['init', '--name', 'chosen', str(path)])
    assert 'campaign chosen #1 already registered' in out()


@pytest.mark.usefixtures('api')
def test_init_example(tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch) -> None:
    template = tmp_path / 'templates' / 'demo'
    template.mkdir(parents=True)
    (template / 'piloop.toml').write_text(
        "name = \"demo\"\nevaluate = [\"python3\", \"-c\", \"import json, os; open(os.environ['PILOOP_RESULT_FILE'], 'a').write(json.dumps({'status': 'ok', 'score': 3, 'direction': 'higher'}) + chr(10))\"]\n"
        '[[metrics]]\nname = "score"\ndirection = "higher"\nrole = "primary"\n[plugins.harness.claude]\nmodel = "m"\n[plugins.harness.codex]\nmodel = "m"\n'
    )
    monkeypatch.setattr(campaign_cli, 'TEMPLATES', tmp_path / 'templates')
    monkeypatch.setattr(campaign_cli, 'EXAMPLE_DATA', {'demo': {}})
    with pytest.raises(SystemExit, match='no example'):
        run_cli(['init', '--example', 'missing', str(tmp_path / 'x')])
    run_cli(['init', '--example', 'demo', str(tmp_path / 'd')])
    assert 'baseline candidate#1: score 3\n' in out()
    with pytest.raises(SystemExit, match="name 'demo' is already used by"):
        run_cli(['init', '--example', 'demo', str(tmp_path / 'e')])
    toml = template / 'piloop.toml'
    toml.write_text(toml.read_text().replace('"python3"', '"false"').replace('"demo"', '"broken"'))
    with pytest.raises(SystemExit, match='^the baseline failed to evaluate'):
        run_cli(['init', '--example', 'demo', str(tmp_path / 'broken')])


@pytest.mark.usefixtures('api')
def test_init_names_a_ratio_primary_in_the_baseline_line(tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch) -> None:
    template = tmp_path / 'templates' / 'ratio'
    template.mkdir(parents=True)
    (template / 'piloop.toml').write_text(
        "name = \"ratio\"\nevaluate = [\"python3\", \"-c\", \"import json, os; open(os.environ['PILOOP_RESULT_FILE'], 'a').write(json.dumps({'status': 'ok', 'score': 256, 'direction': 'higher', 'metrics': {'tokens': 512, 'seconds': 2}}) + chr(10))\"]\n"
        '[[metrics]]\nname = "tokens_per_s"\ndirection = "higher"\nrole = "primary"\n'
        'ratio = { numerator = "tokens", denominator = "seconds" }\n'
        '[[metrics]]\nname = "tokens"\ndirection = "higher"\n'
        '[[metrics]]\nname = "seconds"\ndirection = "lower"\n[plugins.harness.claude]\nmodel = "m"\n[plugins.harness.codex]\nmodel = "m"\n'
    )
    monkeypatch.setattr(campaign_cli, 'TEMPLATES', tmp_path / 'templates')
    monkeypatch.setattr(campaign_cli, 'EXAMPLE_DATA', {'ratio': {}})
    run_cli(['init', '--example', 'ratio', str(tmp_path / 'r')])
    assert 'baseline candidate#1: tokens_per_s 256, tokens 512, seconds 2\n' in out()


@pytest.mark.usefixtures('api')
def test_sql_and_status_while_another_client_holds_the_write_lock(
    writer: subprocess.Popen[str], monkeypatch: pytest.MonkeyPatch, out
) -> None:
    """Reads succeed without a wait, and a write fails with the name of the lock holder."""
    monkeypatch.setattr(sql, 'CONNECTION_PRAGMAS', ('busy_timeout=0', *sql.CONNECTION_PRAGMAS[1:]))
    run_cli(['sql', 'SELECT count(*) FROM campaigns'])
    run_cli(['status'])
    assert re.search(r'│ 0        │\n└──────────┘\ndaemon: pid \d+, up 0:00:\d\d\n$', out())
    holder = rf' \(pid {writer.pid} holds the write lock: ' if sys.platform == 'linux' else ''  # from /proc/locks
    with pytest.raises(SystemExit, match=rf'^sql error: database is locked{holder}'):
        run_cli(['sql', "UPDATE campaigns SET name = 'x'"])


@pytest.mark.usefixtures('api')
def test_sql(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['sql', 'SELECT id, name FROM campaigns'])
    text = out()
    assert 'id' in text and 'demo' in text
    with pytest.raises(SystemExit, match='^sql error: no such table: nope$'):
        run_cli(['sql', 'SELECT id FROM nope'])
    with pytest.raises(SystemExit, match=r'^sql error: \.tables is a command of the sqlite3 shell, not SQL: '):
        run_cli(['sql', ' .tables'])
    run_cli(['sql', 'PRAGMA table_list'])
    assert 'campaigns' in out(), 'what the error points to works for an agent'
    many = (
        'WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 501) '
        'INSERT INTO comments (target_kind, target_id, author, kind, body, created_at) '
        "SELECT 'idea', 1, 'a', 'note', i, '2026' FROM n"
    )
    run_cli(['sql', many])
    out()
    run_cli(['sql', 'SELECT id FROM comments'])
    assert 'truncated to 500 rows' in out()
    run_cli(['sql', "UPDATE campaigns SET name='renamed'"])
    assert out().strip() == '1 row(s) changed, last insert id 0'
    with pytest.raises(SystemExit, match='not authorized'):
        run_cli(['sql', 'DROP TABLE campaigns'])
    with pytest.raises(SystemExit, match=r'^sql error: CHECK constraint failed: comments\.body must be a text value$'):
        run_cli(['sql', "INSERT INTO comments (target_kind, target_id, author, body) VALUES ('idea', 1, 'a', x'00')"])
    run_cli(['sql', 'SELECT updated_by, updated_at > created_at FROM campaigns'])
    assert 'human' in out(), 'the CLI without PILOOP_ACTOR is the human'
    run_cli(
        [
            'sql',
            "INSERT INTO ideas (track, campaign_id, title, hypothesis, created_by) VALUES ('score', 1, '[wip] Soft voting', 'h', 'me')",
        ]
    )
    out()
    run_cli(
        ['sql', "SELECT snippet(ideas_fts, 0, '[', ']', '…', 8) AS hit FROM ideas_fts WHERE ideas_fts MATCH 'vote'"]
    )
    assert '[wip] Soft [voting]' in out(), 'cells are data: brackets are printed, not read as rich markup'


PROSE = 'run `touch ran` or $(touch ran), with $HOME; it\'s "quoted" \\ and\n  indented\n'
"""An agent's Markdown: what a shell runs or expands in a double-quoted argument, then a quote, a backslash, a line."""


def test_text_piped_into_sql_from_a_quoted_heredoc_reaches_the_database_byte_for_byte(tmp_path: Path) -> None:
    """The way the briefs write text: `piloop sql -` reads the statement from stdin, and a quoted heredoc expands
    nothing on the way."""
    literal = PROSE.replace("'", "''")
    script = (
        f'"$PILOOP_BIN" sql - <<\'EOF\'\n'
        f"INSERT INTO comments (target_kind, target_id, author, kind, body) VALUES ('campaign', 1, 'a', 'note', '{literal}')\n"
        'EOF\n'
    )
    env = {**os.environ, 'PILOOP_HOME': str(tmp_path), 'PILOOP_BIN': str(Path(sys.executable).parent / 'piloop')}
    subprocess.run(['sh', '-c', script], cwd=tmp_path, env=env, check=True, capture_output=True)
    assert not (tmp_path / 'ran').exists()
    with closing(sqlite3.connect(tmp_path / 'piloop.db')) as con:
        assert con.execute('SELECT body FROM comments').fetchall() == [(PROSE,)]


def test_sql_dash_reads_the_statement_from_stdin_and_never_waits_on_a_terminal(
    out, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, 'stdin', io.StringIO("SELECT 'a `b` $c'\n"))
    run_cli(['sql', '-'])
    assert 'a `b` $c' in out()
    monkeypatch.setattr(sys, 'stdin', io.StringIO(' \n'))
    with pytest.raises(SystemExit, match='read no statement from stdin'):
        run_cli(['sql', '-'])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    with pytest.raises(SystemExit, match='pipe it in with a quoted heredoc'):
        run_cli(['sql', '-'])


@pytest.mark.usefixtures('api')
def test_init_names_the_repo(campaign_path: Path, out) -> None:
    Repo(campaign_path).create_remote('origin', 'https://github.com/hiloopai/demo.git')
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['sql', "SELECT 'repo: ' || repo FROM campaigns"])
    assert 'repo: github.com/hiloopai/demo' in out()


@pytest.mark.usefixtures('api')
def test_inbox_lists_what_waits_shows_one_with_its_thread_and_acknowledges(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    other = shutil.copytree(campaign_path, campaign_path.parent / 'other')
    toml = other / 'piloop.toml'
    toml.write_text(re.sub(r'(?m)^name = .*$', 'name = "other"', toml.read_text(), count=1))
    run_cli(['init', str(other)])
    now = datetime(2026, 10, 7, 12, tzinfo=UTC)
    monkeypatch.setattr(views, 'clock', lambda: now)  # what the ages count from
    monkeypatch.setattr(inbox, 'utcnow', lambda: now)  # when an item is acknowledged
    insert = 'INSERT INTO comments (target_kind, target_id, author, kind, body, priority, created_at) VALUES '
    at = f"'{now:%Y-%m-%d %H:%M:%S}'"
    run_cli(
        [
            'sql',
            insert + f"('campaign', 1, 'pi', 'decision', 'requeued idea#4, re comment#2\nRevert: park it', 3, {at}),"
            f"('campaign', 1, 'auditor#2', 'escalation', 'SSO expired; log in?', 1, {at}),"
            f"('campaign', 2, 'pi', 'decision', '[goalpost, reversible] floor 2713 → 2687', 0, {at}),"
            f"('campaign', 1, 'research#3', 'note', 'the forum, not the inbox', NULL, {at}),"
            f"('comment', 2, 'pi', 'note', 'asked the team in chat', NULL, {at})",
        ]
    )
    out()
    run_cli(['inbox'])
    listing = out()
    assert [line.split()[:4] for line in listing.splitlines()[3:6]] == [
        ['│', '3', '│', '0'],
        ['│', '2', '│', '1'],
        ['│', '1', '│', '3'],
    ], 'most urgent first, every campaign'
    assert 'other' in listing and 'the forum' not in listing
    assert listing.splitlines()[-1] == '3 item(s) unacknowledged; `piloop inbox show <id>`, `piloop inbox ack <id>`'
    run_cli(['inbox', 'demo', '--kind', 'decision'])
    assert 'requeued idea#4' in (text := out()) and 'SSO' not in text and 'floor' not in text
    run_cli(['inbox', 'show', '2'])
    assert out().splitlines() == [
        'comment#2 escalation on campaign#1 by auditor#2, 0s ago · p1, unacknowledged',
        'SSO expired; log in?',
        '',
        '- comment#5 note by pi, 0s ago, a reply: asked the team in chat',
        '- comment#1 decision by pi, 0s ago, cites it: requeued idea#4, re comment#2',
        '  Revert: park it',
    ]
    run_cli(['inbox', 'ack', '2', '4'])
    assert out().splitlines() == ['comment#2 acknowledged', 'comment#4 is not in the inbox']
    run_cli(['inbox', 'show', '4'])
    assert out().splitlines()[0].endswith('· not in the inbox')
    run_cli(['inbox', 'ack', '--up-to', '3', '--campaign', 'other'])
    assert out().splitlines() == ['comment#3 acknowledged']
    run_cli(['inbox', 'show', '3'])
    assert out().splitlines()[0].endswith('· p0, acknowledged by human 0s ago')
    run_cli(['inbox', 'ack', '--up-to', '3', '--kind', 'escalation'])
    assert out().strip() == 'nothing to acknowledge'
    run_cli(['inbox', '--all'])
    assert 'human, 0s ago' in (text := out()) and text.splitlines()[-1].startswith('3 item(s);')
    run_cli(['inbox', 'ack', '--up-to', '9'])
    run_cli(['inbox'])
    assert out().splitlines() == [
        'comment#1 acknowledged',
        '0 item(s) unacknowledged; `piloop inbox show <id>`, `piloop inbox ack <id>`',
    ]
    with pytest.raises(SystemExit, match='name the ids to acknowledge, or --up-to <id>'):
        run_cli(['inbox', 'ack'])
    with pytest.raises(SystemExit, match='name the ids to acknowledge, or --up-to <id>'):
        run_cli(['inbox', 'ack', '1', '--up-to', '3'])
    for narrow in (['--kind', 'note'], ['--campaign', 'demo']):
        with pytest.raises(SystemExit, match='--campaign and --kind work only with --up-to <id>'):
            run_cli(['inbox', 'ack', '1', *narrow])
    with pytest.raises(SystemExit, match='no comment#99'):
        run_cli(['inbox', 'show', '99'])
    run_cli(['inbox', 'reply', '5', 'park it', '--priority', '1'])
    assert out().strip() == 'comment#6 decision on comment#2', 'the answer goes on the root of the thread'
    with pytest.raises(SystemExit, match="^no campaign 'nope'"):
        run_cli(['campaign', 'parent', 'nope', '--clear'])


@pytest.mark.usefixtures('api')
def test_inbox_wait_blocks_until_an_item_lands_and_hands_over_a_cursor_that_misses_nothing(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    monkeypatch.setattr(views, 'MAX_POLL_SECONDS', 0.1)
    run_cli(['inbox', 'wait', '--timeout', '0.3'])  # it asks again after each long-poll, until its own timeout
    out()
    run_cli(['inbox', 'wait', '--timeout', '0'])
    quiet, again = out().splitlines()
    assert quiet == 'nothing new in 0:00:00' and re.fullmatch(r'next: piloop inbox wait --after \d+', again)
    cursor = again.split()[-1]
    escalate = "INSERT INTO comments (target_kind, target_id, author, kind, priority, body) VALUES ('campaign', 1, 'auditor#2', 'escalation', 1, 'SSO expired')"
    writer = threading.Timer(0.3, run_cli, [['sql', escalate]])
    newest = db_feed.newest

    def then_write(s: Session) -> int:  # a row that lands before the wait takes its cursor is not new to it
        cursor = newest(s)
        if writer.ident is None:
            writer.start()
        return cursor

    monkeypatch.setattr(db_feed, 'newest', then_write)
    run_cli(['inbox', 'wait', 'demo', '--timeout', '30'])
    writer.join(10)
    lines = out().splitlines()
    wrote = '1 row(s) changed, last insert id 1'
    assert wrote in lines, 'the writer, from the other thread: it prints after its commit, so before or after the item'
    item, after = [line for line in lines if line != wrote]
    assert item == 'comment#1 escalation p1 on campaign#1 (demo) by auditor#2: SSO expired'
    assert re.fullmatch(r'next: piloop inbox wait demo --after \d+', after) and after.split()[-1] != cursor
    run_cli(['inbox', 'wait', '--after', cursor, '--timeout', '30'])
    assert out().splitlines()[0].startswith('comment#1 escalation'), 'from an old cursor: what landed in between'
    run_cli(['inbox', 'wait', '--after', after.split()[-1], '--timeout', '0'])
    quiet, reminder, _ = out().splitlines()
    assert quiet == 'nothing new in 0:00:00' and re.fullmatch(
        r'1 escalation waits unacknowledged: comment#1 \(\d+s old\)', reminder
    ), 'nothing ended the wait, and the escalation is still unacknowledged'


@pytest.mark.usefixtures('api')
def test_a_message_reaches_the_orchestrator_s_wait_and_its_reply_the_sender_s_inbox(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['inbox', 'wait', '--timeout', '0'])
    cursor = out().splitlines()[-1].split()[-1]
    run_cli(['message', str(campaign_path), 'what next?', '--priority', '1'])
    assert out().strip() == 'comment#1 message on campaign#1', 'a path names the campaign too'
    as_human = common.settings
    monkeypatch.setattr(common, 'settings', Settings(home=as_human.home, actor='orchestrator'))
    run_cli(['inbox', 'wait', '--after', cursor, '--timeout', '30'])
    assert out().splitlines()[0] == 'comment#1 message p1 on campaign#1 (demo) by human: what next?'
    run_cli(['inbox', 'reply', '1', 'a cache: idea#3'])
    assert out().strip() == 'comment#2 decision on comment#1'
    monkeypatch.setattr(common, 'settings', as_human)
    run_cli(['inbox', 'show', '2'])
    title, *lines = out().splitlines()
    assert title.startswith('comment#1 message on campaign#1 by human, ') and title.endswith(
        ' · p1, answered by comment#2'
    )
    assert lines == [
        'what next?',
        '',
        IsStr(regex=r'- comment#2 decision by orchestrator, \d+s ago, answers comment#1: a cache: idea#3'),
    ], 'a reply shows the thread of its root'
    with pytest.raises(SystemExit, match="^no campaign 'nope'"):
        run_cli(['message', 'nope', 'hello?'])


@pytest.mark.usefixtures('auditor', 'api')
def test_cli_writes_as_the_actor_from_the_environment(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    agent = launched(tmp_path, 'auditor#4')
    assert isinstance(agent['agent_token'], SecretStr)
    monkeypatch.setenv('PILOOP_ACTOR', 'auditor#4')
    monkeypatch.setenv('PILOOP_AGENT_TOKEN', agent['agent_token'].get_secret_value())
    monkeypatch.setattr(common, 'settings', Settings(home=tmp_path))
    run_cli(['sql', "UPDATE campaigns SET name='renamed'"])
    out()
    run_cli(['sql', 'SELECT updated_by FROM campaigns'])
    assert 'auditor#4' in out()
    run_cli(['sql', 'UPDATE campaigns SET updated_by = NULL'])
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['sql', 'SELECT updated_by FROM campaigns'])
    assert 'auditor#4' in out(), 'ORM writes carry the same actor'
    monkeypatch.setattr(common, 'settings', Settings(home=tmp_path, actor=System.ORCHESTRATOR))
    with pytest.raises(SystemExit, match='^sql error: auditor#4 acts only as itself, not as orchestrator$'):
        run_cli(['sql', "UPDATE campaigns SET name='posing'"])
    with closing(Database(common.settings.database_url, actor=System.DAEMON)) as db, db.session() as s:
        ended = s.get_one(AgentSession, 4)
        ended.state, ended.ended_at = AgentSessionState.EXITED, utcnow()
        s.commit()
    with pytest.raises(SystemExit, match='^sql error: PILOOP_AGENT_TOKEN is unknown, or its agent ended$'):
        run_cli(['sql', 'SELECT 1'])


@pytest.mark.usefixtures('api')
def test_sql_attaches_the_team_tables_of_the_caller_s_campaign_and_a_fork_starts_without_them(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    run_cli(['campaign', 'fork', 'demo'])
    create = 'CREATE TABLE team.crews (name TEXT, by TEXT NOT NULL DEFAULT (actor()))'
    with pytest.raises(SystemExit, match=r"^sql error: unknown database team \(no campaign's team tables are attached"):
        run_cli(['sql', create])  # two active campaigns, and the cwd is in neither
    run_cli(['sql', '--campaign', 'demo', create])
    assert (tmp_path / 'projects' / '1' / 'team.db').is_file()
    monkeypatch.chdir(campaign_path)
    run_cli(['sql', "INSERT INTO team.crews (name) VALUES ('lemmas')"])
    out()
    run_cli(['sql', 'SELECT name, by FROM team.crews'])
    assert 'lemmas' in (text := out()) and 'human' in text
    with pytest.raises(SystemExit, match=r'^sql error: no such table: team\.crews$'):
        run_cli(['sql', '--campaign', 'demo-2', 'SELECT * FROM team.crews'])
    now = iter(range(0, 1000, 3))
    monkeypatch.setattr(sql, 'clock', lambda: next(now))  # 3 s on at each check
    with pytest.raises(
        SystemExit, match=r'^sql error: interrupted: the statement ran past 5 s \(\[sql\] statement_seconds\)$'
    ):
        run_cli(['sql', 'WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT count(*) FROM n'])
    monkeypatch.setattr(sql, 'clock', lambda: 0)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update=launched(tmp_path, 'implementer#4')))
    run_cli(['sql', "INSERT INTO team.crews (name) VALUES ('rings')"])
    out()
    run_cli(['sql', "SELECT by FROM team.crews WHERE name = 'rings'"])
    assert 'implementer#4' in out(), 'the token finds its campaign, wherever the cwd is'
    with pytest.raises(
        SystemExit, match=r'^sql error: implementer#4 reaches only the team tables of its own campaign$'
    ):
        run_cli(['sql', '--campaign', 'demo-2', 'SELECT 1'])


@pytest.mark.usefixtures('api')
def test_candidate_import_registers_a_reference_shown_apart_and_refuses_a_bad_ref_or_a_known_tree(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    repo = Repo(campaign_path)
    repo.git.checkout('-qb', 'elsewhere')
    (campaign_path / 'solve.txt').write_text('')
    repo.git.commit('-qam', 'an empty solution')
    sha = repo.head.commit.hexsha
    repo.git.checkout('-q', 'main')

    run_cli(['candidate', 'import', 'demo', 'elsewhere', '--summary', 'from another campaign'])
    assert out().strip() == (
        'candidate#2 reference: from another campaign; the daemon measures it; start a run from it with'
        ' `piloop idea claim <id> --base 2`'
    )
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        c = s.get_one(Candidate, 2)
        assert (c.origin, c.summary) == (Origin.REFERENCE, 'from another campaign')
        assert (c.run_id, c.parent_id, c.revision, c.measurements) == (None, None, sha, [])
        [event] = s.scalars(select(Event).where(Event.kind == 'candidate.imported')).all()
        assert (event.actor, event.target_id, event.payload) == (
            'human',
            2,
            CandidateImported(ref='elsewhere', revision=sha),
        )
    repo.git.branch('-qD', 'elsewhere')
    assert repo.git.rev_parse('refs/piloop/demo/reference/2') == sha, 'pinned: it outlives its branch'

    run_cli(['status'])
    text = out()
    assert 'best: candidate#1 · score: 1 · may be best on score: 1 · candidates: 1 · starting points: 1 ·' in text
    assert '## Recent candidates (1 of 1; score)' in text, 'a starting point is no candidate of the campaign'
    run_cli(['history'])
    text = out()
    assert 'History: starting points (start a run from one with --base)' in text
    assert re.search(rf'#2 +{sha[:7]} +— +from another campaign', text), 'unmeasured yet'

    with pytest.raises(
        SystemExit, match=r"the tree of 'refs/piloop/demo/reference/2' already is candidate#2 \(reference\)"
    ):
        run_cli(['candidate', 'import', 'demo', 'refs/piloop/demo/reference/2'])
    with pytest.raises(SystemExit, match=r"the tree of 'main' already is candidate#1 \(baseline\)"):
        run_cli(['candidate', 'import', 'demo', 'main'])
    with pytest.raises(SystemExit, match=r"^'nope' names no commit in "):
        run_cli(['candidate', 'import', 'demo', 'nope'])


@pytest.mark.usefixtures('api')
def test_candidate_remeasure_asks_the_daemon_to_evaluate_a_candidate_again_and_says_what_holds_it(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['candidate', 'remeasure', '1'])
    assert out().strip() == 'candidate#1: the daemon evaluates it 3 more times'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        [event] = s.scalars(select(Event).where(has(RemeasureRequested))).all()
        assert (event.actor, event.target_kind, event.target_id, event.payload) == (
            'human',
            CANDIDATE,
            1,
            RemeasureRequested(repeats=3),
        )
        s.add(Candidate(campaign_id=1, revision='0' * 40, tree_sha='1' * 40, parent_id=1, origin=Origin.SKIPPED))
        s.commit()
    run_cli(['candidate', 'remeasure', '2', '--repeats', '5'])
    assert out().strip() == 'candidate#2: the daemon evaluates it 5 more times', 'a skipped commit gets its first'
    with pytest.raises(cyclopts.ValidationError, match='Must be >= 1'):
        run_cli(['candidate', 'remeasure', '2', '--repeats', '0'])
    run_cli(['pause', 'demo', '--evals', '--reason', 'review'])
    out()
    run_cli(['candidate', 'remeasure', '1'])
    assert out().strip() == (
        'candidate#1: the daemon evaluates it 3 more times once campaign demo is resumed (its evaluations are paused)'
    )
    with pytest.raises(SystemExit, match='no candidate#99'):
        run_cli(['candidate', 'remeasure', '99'])


@pytest.mark.usefixtures('api')
def test_worker_list_shows_each_worker_its_sample_its_jobs_and_why_it_got_no_lease(out) -> None:
    run_cli(['worker', 'list'])
    assert out().strip() == 'no worker yet: `piloop serve` starts one'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db:
        leases = Leases(db, Recorder(db), disk(common.settings.home))
        host = HostSample(at=utcnow(), cpus=4, load1=2.0, memory_available=8 * GB, disk_free=100 * GB)
        leases.register('serve', 'serve', '0.2.0', ['process'], host)
        leases.acquire('serve', uuid4().hex, host)
    run_cli(['worker', 'list'])
    lines = out().splitlines()
    assert lines[0].split() == [
        'worker',
        'pool',
        'seen',
        'load',
        'memory',
        'disk',
        'agents',
        'evaluation',
        'no',
        'lease',
    ]
    assert re.fullmatch(r'serve serve \d+s ago 2\.0/4 8\.0 GB 100\.0 GB 0 0 nothing', ' '.join(lines[1].split()))
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        s.add(WorkerInstance(name='gpu-0123abcd', pool='gpu'))
        s.add(WorkerInstance(name='gpu-ended', pool='gpu', state=WorkerInstanceState.ENDED, end=InstanceEnd.GONE))
        s.commit()
    run_cli(['worker', 'list'])
    started = [' '.join(line.split()) for line in out().splitlines()[2:]]
    assert started[0] == 'instance pool state asked' and re.fullmatch(r'gpu-0123abcd gpu starting \d+s ago', started[1])
    assert len(started) == 2, 'an ended one is not listed'


@pytest.mark.usefixtures('api')
def test_worker_list_says_when_another_executor_is_selected(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    home = common.settings.home
    example(home / 'site', 'inline-executor')
    monkeypatch.syspath_prepend(home / 'site')
    host.close()
    (home / 'config.toml').write_text('[plugins.executor]\nprovider = "inline"\n')
    monkeypatch.setattr(common, 'settings', Settings(home=home))
    try:
        run_cli(['worker', 'list'])
    finally:
        host.close()
    assert out().splitlines()[0] == 'the executor is inline, not workers: these workers take no job'


@pytest.mark.usefixtures('api')
def test_limits_set_a_live_key_that_status_shows_with_its_source_and_unset_removes_it(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['limits'])
    assert 'executor.pools.serve.slots.evaluation = 2  (default)' in out().splitlines()
    run_cli(['limits', 'set', 'executor.pools.serve.slots.evaluation=1', '--reason', 'the GPU is busy'])
    assert out().strip() == 'executor.pools.serve.slots.evaluation = 1: the daemon applies it at once'
    with pytest.raises(SystemExit, match='executor.renew_seconds is not a live key'):
        run_cli(['limits', 'set', 'executor.renew_seconds=5', '--reason', 'r'])
    with pytest.raises(SystemExit, match='write KEY=VALUE'):
        run_cli(['limits', 'set', 'executor.pools.serve.slots.evaluation', '--reason', 'r'])
    run_cli(['status'])
    assert 'limit: executor.pools.serve.slots.evaluation = 1  (limit by human: the GPU is busy)' in out().splitlines()
    with pytest.raises(SystemExit, match=r"max_load = 'high': Input should be a valid number"):
        run_cli(['limits', 'set', 'executor.pools.serve.max_load=high', '--reason', 'not JSON: the text, refused'])
    run_cli(['limits', 'unset', 'executor.pools.serve.slots.evaluation'])
    assert out().strip() == 'executor.pools.serve.slots.evaluation: the limit is gone'
    with pytest.raises(SystemExit, match='has no limit'):
        run_cli(['limits', 'unset', 'executor.pools.serve.slots.evaluation'])


@pytest.mark.usefixtures('api')
def test_eval_queue_lists_the_running_then_the_waiting_evaluations_and_eval_cancel_cancels_one(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['eval', 'queue'])
    assert out().strip() == '0 running, 0 waiting; `piloop eval cancel <candidate>`'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        s.add(Candidate(campaign_id=1, tree_sha='t', revision='c', summary='a newer commit'))
        s.add(Candidate(campaign_id=1, tree_sha='u', revision='d', summary='an older commit'))
        s.add(Candidate(campaign_id=1, tree_sha='v', revision='e', summary='a merge'))
        s.flush()
        # 2 hours ago: the ages print as 2h however slow the CLI calls below are on a loaded runner
        then = utcnow() - timedelta(hours=2)
        s.add(Evaluation(candidate_id=4, evaluator_id=1, created_at=then, started_at=then))
        s.add(Evaluation(candidate_id=2, evaluator_id=1, created_at=then))
        s.add(Evaluation(candidate_id=3, evaluator_id=1, created_at=then))
        s.add(Evaluation(candidate_id=1, evaluator_id=1, created_at=then, started_at=then))
        s.commit()
    run_cli(['eval', 'cancel', '2'])
    run_cli(['eval', 'cancel', '1'])
    assert out().splitlines() == [
        'candidate#2: its evaluation is cancelled',
        'candidate#1: its evaluation is cancelled',
    ]
    run_cli(['eval', 'queue'])
    *table, summary = out().splitlines()
    assert [line.split()[:6] for line in table] == [
        ['candidate', 'campaign', 'evaluator', 'state', 'summary'],
        ['candidate#4', 'demo', 'evaluator#1', 'running', '2h', 'a'],
        ['candidate#1', 'demo', 'evaluator#1', 'cancelled', 'by', 'human'],
        ['candidate#3', 'demo', 'evaluator#1', 'waiting', '2h', 'an'],
    ]
    assert summary == '2 running, 1 waiting; `piloop eval cancel <candidate>`'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        cancelled = s.get_one(Candidate, 2)
        assert (cancelled.measurements, cancelled.origin) == ([], Origin.RUN), 'a cancel keeps the origin'
        assert [c.evaluator_id for c in cancelled.cancels] == [1]
    run_cli(['candidate', 'remeasure', '1'])
    out()
    run_cli(['eval', 'queue'])
    *table, summary = out().splitlines()
    rows = [line.split()[:5] for line in table[1:]]
    assert rows[:3] == [
        ['candidate#4', 'demo', 'evaluator#1', 'running', '2h'],
        ['candidate#1', 'demo', 'evaluator#1', 'cancelled', 'by'],
        ['candidate#3', 'demo', 'evaluator#1', 'waiting', '2h'],
    ]
    assert rows[3][:4] == ['candidate#1', 'demo', 'evaluator#1', 'waiting'], (
        'a remeasure shows as soon as it is accepted, also while its cancelled evaluation stops'
    )
    assert re.fullmatch(r'\d+s', rows[3][4]), 'the request is seconds old: asked by the remeasure just above'
    assert summary == '2 running, 2 waiting; `piloop eval cancel <candidate>`'
    with pytest.raises(SystemExit, match=r'candidate#2 has no evaluation that waits or runs'):
        run_cli(['eval', 'cancel', '2'])
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        new = Evaluator(campaign_id=1, key='new', definition={'evaluate': ['new']})
        s.add(new)
        s.flush()
        s.get_one(Campaign, 1).evaluator_id = new.id
        s.commit()
    run_cli(['eval', 'queue'])
    assert out().splitlines()[1].split()[:4] == ['candidate#4', 'demo', 'evaluator#1', '(retired)'], (
        'it runs on under the evaluator that a new one replaced'
    )


@pytest.mark.usefixtures('api')
def test_candidate_show_prints_its_metrics_beside_its_parents_and_each_rung_of_its_climb(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    stop = 'score 2 vs 3 (-1; margin 0.5)'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        c = Candidate(campaign_id=1, parent_id=1, tree_sha='t', revision='0123456789abcdef', summary='screened')
        s.add(c)
        s.flush()
        s.add_all(
            [
                Measurement(candidate_id=c.id, evaluator_id=1, rung=RungName('smoke'), metrics={'score': 1.0}),
                Measurement(
                    candidate_id=c.id, evaluator_id=1, rung=RungName('screen'), metrics={'score': 2.0}, seconds=3.0
                ),
                Measurement(
                    candidate_id=c.id,
                    evaluator_id=1,
                    rung=RungName('screen'),
                    metrics={'score': 2.0, 'size': 4.0},
                    seconds=1.5,
                    stopped=stop,
                ),
                Measurement(candidate_id=c.id, evaluator_id=1, metrics={'score': 2.0, 'size': 4.0}),
            ]
        )
        s.commit()
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db:
        judged(db, CampaignId(1))  # the daemon's pass, after rows by hand
    run_cli(['candidate', 'show', '2'])
    assert out().splitlines() == snapshot(
        [
            'candidate#2 run: score 2 over 1 eval: the best of the score track now, rank 1 of 2; vs parent +1',
            'screened',
            'parent candidate#1 · run — · revision 0123456789ab · evaluator#1',
            'full panel (vs parent): score 2 (+1), size 4 (-1)',
            'rung smoke: score 1',
            'rung screen: score 2, size 4 · 2.25s · 2 measurements · stopped: score 2 vs 3 (-1; margin 0.5)',
        ]
    )
    run_cli(['candidate', 'show', '1'])
    first, summary, where, full = out().splitlines()
    assert (first, summary, full) == (
        'candidate#1 baseline: score 1 over 1 eval: rank 2 of 2; vs best candidate#2 -1',
        'baseline',
        'full panel (vs parent): score 1, size 5',
    )
    assert re.fullmatch(r'parent — · run — · revision [0-9a-f]{12} · evaluator#1', where), 'no parent, no rung'


@pytest.mark.usefixtures('api')
def test_candidate_note_comments_on_a_candidate_with_follow_ups_pinned_to_it(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    run_cli(['idea', 'add', 'demo', 'try again'])
    out()
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        c = Candidate(campaign_id=1, parent_id=1, tree_sha='worse', revision='worse', summary='worse')
        s.add(c)
        s.flush()
        s.add(Measurement(candidate_id=c.id, evaluator_id=1, metrics={'score': 0.0, 'size': 0.0}))
        s.commit()

    run_cli(['candidate', 'note', '2', 'halves the eval time', '--follow-up', 'try again', '--follow-up', 'cache it'])
    assert out().splitlines() == [
        'candidate#2: noted',
        'idea#2 open, about candidate#2: try again (from candidate#2)',
        'idea#3 open, about candidate#2: cache it',
    ]
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        [note] = s.scalars(select(Comment).where(Comment.target == TargetRef(CANDIDATE, 2))).all()
        assert (note.author, note.kind, note.body) == ('human', CommentKind.NOTE, 'halves the eval time')
        idea = s.get_one(Idea, 3)
        assert (idea.status, idea.created_by, idea.track, idea.provenance, idea.hypothesis) == (
            IdeaStatus.OPEN,
            'human',
            'score',
            'candidate#2',
            'Follow-up of candidate#2 (worse): halves the eval time',
        )
        assert s.get_one(Candidate, 2).excluded_reason is None, 'a note changes no standing'
    run_cli(['candidate', 'note', '2', 'and more', '--follow-up', 'try again'])
    assert out().splitlines() == ['candidate#2: noted'], (
        'a follow-up already filed from this candidate is not filed twice'
    )
    run_cli(['candidate', 'note', '1', 'the baseline is worth a fresh start'])
    assert out().splitlines() == ['candidate#1: noted'], 'any candidate takes a note'

    with pytest.raises(SystemExit, match='a reason is required'):
        run_cli(['candidate', 'note', '2', ' '])
    with pytest.raises(SystemExit, match='no candidate#99'):
        run_cli(['candidate', 'note', '99', 'why'])
    with pytest.raises(SystemExit, match="no track 'nope'"):
        run_cli(['candidate', 'note', '2', 'why', '--follow-up', 'x', '--track', 'nope'])
    monkeypatch.setattr(
        common, 'settings', common.settings.model_copy(update=launched(common.settings.home, 'implementer#3'))
    )
    with pytest.raises(SystemExit, match='implementer#3 files no ideas'):
        run_cli(['candidate', 'note', '2', 'worth a look', '--follow-up', 'a hunch'])
    run_cli(['candidate', 'note', '2', 'worth a look'])
    assert out().splitlines() == ['candidate#2: noted'], 'an implementer notes without follow-ups'


@pytest.mark.usefixtures('api')
def test_candidate_exclude_takes_a_candidate_out_of_the_race_for_the_best_with_the_reason(
    campaign_path: Path, out
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        c = Candidate(campaign_id=1, parent_id=1, tree_sha='gamed', revision='0123456789abcdef', summary='gamed')
        s.add(c)
        s.flush()
        s.add(Measurement(candidate_id=c.id, evaluator_id=1, metrics={'score': 9.0, 'size': 5.0}))
        s.commit()
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db:
        judged(db, CampaignId(1))  # the daemon's pass, after rows by hand
    run_cli(['candidate', 'show', '2'])
    assert out().splitlines()[0] == (
        'candidate#2 run: score 9 over 1 eval: the best of the score track now, rank 1 of 2; vs parent +8'
    )

    run_cli(['candidate', 'exclude', '2', '--reason', 'reads the answers from comment#4'])
    assert out().strip() == 'candidate#2 excluded: reads the answers from comment#4'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        c = s.get_one(Candidate, 2)
        assert (c.excluded_reason, c.excluded_by) == ('reads the answers from comment#4', 'human')
        [event] = s.scalars(select(Event).where(Event.kind == 'candidate.excluded_reason')).all()
        assert (event.actor, event.target_id) == ('human', 2)
    run_cli(['candidate', 'show', '2'])
    first, excluded, *_ = out().splitlines()
    assert (first, excluded) == (
        'candidate#2 run: score 9 over 1 eval: excluded (reads the answers from comment#4); vs parent +8,'
        ' vs best candidate#1 +8',
        'excluded: reads the answers from comment#4',
    ), 'its scores stay; the baseline is the best again'
    run_cli(['status'])
    assert 'best: candidate#1 · score: 1 · may be best on score: 1 ·' in out()

    with pytest.raises(SystemExit, match='candidate#1 is the baseline, which may always be best'):
        run_cli(['candidate', 'exclude', '1', '--reason', 'why'])
    with pytest.raises(SystemExit, match='a reason is required'):
        run_cli(['candidate', 'exclude', '2', '--reason', ' '])
    with pytest.raises(SystemExit, match='no candidate#99'):
        run_cli(['candidate', 'exclude', '99', '--reason', 'why'])


@pytest.mark.usefixtures('api')
def test_a_baseline_that_fails_to_evaluate_pauses_the_campaign_and_init_exits_with_why(campaign_path: Path) -> None:
    (campaign_path / 'piloop.toml').write_text(
        (campaign_path / 'piloop.toml').read_text().replace('"sh", "-c"', '"false", "-c"')
    )
    logs = common.settings.home / 'projects' / '1' / 'measure' / '1-e1'
    with pytest.raises(
        SystemExit,
        match=rf'^the baseline failed to evaluate: evaluate exit 1: ; its logs are in {logs}; fix it, then'
        r' `piloop candidate remeasure 1` and `piloop resume demo`$',
    ):
        run_cli(['init', str(campaign_path)])
    with local.session() as s:
        assert [c.name for c in s.scalars(select(Campaign))] == ['demo'], 'it stays registered'


def test_init_waits_for_the_baseline_until_the_campaign_stops(
    campaign_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop that no request asked for, such as the stop rule's, ends the wait too."""
    monkeypatch.setattr(campaign_cli, 'MAX_POLL_SECONDS', 0)
    polls = mocker.spy(Client, 'events')

    def stop() -> None:
        wait_until(lambda: polls.call_count >= 2)  # one read found nothing yet
        with local.session() as s:
            s.execute(update(Campaign).values(status=CampaignStatus.STOPPED, stopped_reason='max_hours reached'))
            s.commit()

    stopping = threading.Thread(target=stop)
    with serving_api(common.settings):
        stopping.start()
        with pytest.raises(SystemExit, match='^max_hours reached$'):
            run_cli(['init', str(campaign_path)])
    stopping.join()


@pytest.mark.usefixtures('auditor', 'api')
def test_attach_prints_the_last_lines_that_an_agent_wrote(campaign_path: Path, out, tmp_path: Path) -> None:
    """A running agent's output, an ended agent's transcript, and why there is nothing to print."""
    run_cli(['init', str(campaign_path)])
    live, ended, silent = tmp_path / 'live', tmp_path / 'ended', tmp_path / 'silent'
    for log_dir in (live, ended, silent):
        log_dir.mkdir()
    (live / 'agent_session.stdout').write_text(''.join(f'line {i}\n' for i in range(50)))
    (ended / 'transcript.txt').write_text('done\n')
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        for state, log_dir in (
            (AgentSessionState.RUNNING, live),
            (AgentSessionState.EXITED, ended),
            (AgentSessionState.RUNNING, silent),
        ):
            s.add(
                AgentSession(
                    kind=AUDITOR,
                    campaign_id=1,
                    harness='pi',
                    model='m',
                    runtime='subprocess',
                    handle={'pid': 1, 'pgid': 1, 'start_time': 0, 'started_at': 0, 'log_dir': str(log_dir)},
                    state=state,
                    ended_at=utcnow() if state in ENDED else None,
                    log_dir=str(log_dir),
                )
            )
        s.commit()
    db.close()
    out()
    run_cli(['attach', '1'])
    assert out().splitlines() == [f'line {i}' for i in range(10, 50)]
    run_cli(['attach', '2'])
    assert out() == 'done\n'
    with pytest.raises(SystemExit, match='^agent_session#3 is running and has written nothing yet$'):
        run_cli(['attach', '3'])
    with pytest.raises(SystemExit, match='^no agent_session#4$'):
        run_cli(['attach', '4'])


def test_agent_messages_takes_the_queue_as_the_hook_of_the_harness_reads_it(
    tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Claude agent's ``PostToolUse`` hook runs it, so the messages reach the turn in progress."""
    queue = tmp_path / 'logs' / 'queued-messages'
    queue.parent.mkdir()
    queue.write_text('"[piloop] stop after this commit"\n"and say so"\n')
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'messages': queue}))
    out()
    run_cli(['agent', 'messages'])
    assert out() == '[piloop] stop after this commit\nand say so\n'
    queue.write_text('"[piloop] stop after this commit"\n"and say so"\n')
    run_cli(['agent', 'messages', '--harness', 'claude'])
    hook = {
        'hookSpecificOutput': {
            'hookEventName': 'PostToolUse',
            'additionalContext': '[piloop] stop after this commit\nand say so',
        }
    }
    assert json.loads(out()) == hook
    queue.write_text('"two"\n')
    with pytest.raises(ValueError, match="unknown harness provider 'nope'"):
        run_cli(['agent', 'messages', '--harness', 'nope'])
    assert queue.read_text() == '"two"\n', 'a wrong name takes nothing'
    run_cli(['agent', 'messages'])
    out()
    assert not queue.exists()
    run_cli(['agent', 'messages'])
    assert out() == '', 'nothing to say: no output'
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'messages': None}))
    with pytest.raises(SystemExit, match='PILOOP_MESSAGES'):
        run_cli(['agent', 'messages'])


@pytest.mark.usefixtures('auditor', 'api')
def test_prompt_is_a_message_to_the_agent_and_says_whether_it_arrived(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon delivers the note (``Executor.prompt``): the command waits for its outcome, and says it."""
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        idea = Idea(track='score', campaign_id=1, title='x', hypothesis='x', created_by='t', status=IdeaStatus.CLAIMED)
        s.add(idea)
        s.flush()
        s.add(
            Run(
                campaign_id=idea.campaign_id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea.id, attempt=1)],
            )
        )
        s.flush()  # the run first: the unit of work orders unrelated mappers by name
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=1,
                subject=TargetRef(RUN, 1),
                harness='script',
                model='m',
                runtime='subprocess',
                handle={'pid': 1, 'pgid': 1, 'start_time': 0, 'started_at': 0, 'log_dir': 'x'},
                state=AgentSessionState.RUNNING,
                log_dir='x',
            )
        )
        s.commit()
        answers = (  # the daemon's answers to the next notes
            PromptOutcome(kind='comment.queued', comment=CommentId(2)),
            PromptOutcome(kind='comment.undelivered', comment=CommentId(3), error='the agent has ended'),
            PromptOutcome(kind='comment.delivered', comment=CommentId(4)),
        )
        for answer in answers:
            emit(s, answer, TargetRef(TargetKind.AGENT_SESSION, 1), System.DAEMON)
        s.commit()
    db.close()
    monkeypatch.setattr(agents_cli, 'DELIVERY_WAIT', 0.1)
    out()
    run_cli(['prompt', '1', 'no answer'])
    assert out().strip() == 'comment#1: the daemon queues it for agent_session#1 once it runs'
    run_cli(['prompt', '1', 'try harder'])
    assert out().strip() == 'queued comment#2 for agent_session#1: it reads it at its next piloop command'
    with pytest.raises(SystemExit, match='agent_session#1 did not get comment#3: the agent has ended'):
        run_cli(['prompt', '1', 'x'])
    run_cli(['prompt', '1', 'quick'])
    assert out().strip() == 'agent_session#1 read comment#4'
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        note = s.get_one(Comment, 1)
        assert (note.target_kind, note.target_id, note.kind, note.author, note.body) == (
            TargetKind.AGENT_SESSION,
            1,
            CommentKind.MESSAGE,
            'human',
            'no answer',
        )
        s.add(AgentSession(kind=AUDITOR, campaign_id=1, state=AgentSessionState.EXITED, ended_at=utcnow()))
        s.get_one(AgentSession, 1).harness = 'codex'
        s.commit()
    with pytest.raises(SystemExit, match='^agent_session#2 is not running$'):
        run_cli(['prompt', '2', 'x'])
    with pytest.raises(SystemExit, match='^no agent_session#3$'):
        run_cli(['prompt', '3', 'x'])
    run_cli(['prompt', '1', 'end your run now'])
    assert out().strip() == 'comment#5: the daemon queues it for agent_session#1 once it runs', (
        'a Codex agent reads it at its next piloop call'
    )


@pytest.mark.usefixtures('auditor', 'api')
def test_campaign_stop_and_cancels_are_requests_that_the_daemon_acts_on(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        idea = Idea(track='score', campaign_id=1, title='x', hypothesis='x', created_by='t', status=IdeaStatus.CLAIMED)
        s.add(idea)
        s.flush()
        s.add(
            Run(
                campaign_id=idea.campaign_id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea.id, attempt=1)],
            )
        )
        s.flush()
        s.add_all(
            [
                AgentSession(
                    kind='implementer', campaign_id=1, subject=TargetRef(RUN, 1), state=AgentSessionState.RUNNING
                ),
                AgentSession(
                    kind='implementer',
                    campaign_id=1,
                    subject=TargetRef(RUN, 1),
                    state=AgentSessionState.EXITED,
                    ended_at=utcnow(),
                ),
                AgentSession(kind=AUDITOR, campaign_id=1, state=AgentSessionState.RUNNING),
            ]
        )
        s.commit()
    out()
    run_cli(['run', 'cancel', '1', '--wrap-up'])
    run_cli(['agent', 'cancel', '3'])
    run_cli(['agent', 'cancel', '1', '--wrap-up'])
    run_cli(['campaign', 'stop', 'demo', '--reason', 'machine needed'])
    assert out().splitlines() == [
        'cancel requested for run#1: the daemon acts at once',
        'cancel requested for agent_session#3: the daemon acts at once',
        'cancel requested for agent_session#1: the daemon acts at once',
        'stop requested for demo: the daemon tells its implementers to save their work and stop',
    ]
    with pytest.raises(SystemExit, match='^no run#9$'):
        run_cli(['run', 'cancel', '9'])
    with pytest.raises(SystemExit, match='agent_session#2 is not requested, starting or running'):
        run_cli(['agent', 'cancel', '2'])
    with db.session() as s:
        requests = [(e.kind, e.target_id, e.actor, e.payload) for e in s.scalars(select(Event).where(Event.id > 0))]
        assert [r for r in requests if r[0].endswith('_requested')] == [
            ('run.cancel_requested', 1, 'human', CancelRequested(kind='run.cancel_requested', ending=Ending.WRAP_UP)),
            (
                'agent_session.cancel_requested',
                3,
                'human',
                CancelRequested(kind='agent_session.cancel_requested', ending=Ending.NOW),
            ),
            (
                'agent_session.cancel_requested',
                1,
                'human',
                CancelRequested(kind='agent_session.cancel_requested', ending=Ending.WRAP_UP),
            ),
            ('campaign.stop_requested', 1, 'human', StopRequested(reason='machine needed', ending=Ending.WRAP_UP)),
        ]
        s.get_one(Campaign, 1).status, s.get_one(Campaign, 1).stopped_reason = CampaignStatus.STOPPED, 'by hand'
        s.commit()
    db.close()
    with pytest.raises(
        SystemExit,
        match=r'demo is stopped already \(by hand\); `piloop campaign stop --kill` ends its implementers at once',
    ):
        run_cli(['campaign', 'stop', 'demo'])
    run_cli(['campaign', 'stop', 'demo', '--kill'])
    assert out().strip() == 'stop requested for demo: the daemon ends its implementers now'


@pytest.mark.usefixtures('api')
def test_run_extend_gives_the_running_implementer_more_time_and_says_how_much_in_all(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        idea = Idea(track='score', campaign_id=1, title='x', hypothesis='x', created_by='t', status=IdeaStatus.CLAIMED)
        s.add(idea)
        s.flush()
        s.add(
            Run(
                campaign_id=idea.campaign_id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                claims=[RunClaim(idea_id=idea.id, attempt=1)],
            )
        )
        s.flush()
        s.add(
            AgentSession(kind='implementer', campaign_id=1, subject=TargetRef(RUN, 1), state=AgentSessionState.RUNNING)
        )
        s.commit()
    db.close()
    out()
    run_cli(['run', 'extend', '1', '--by', '1h'])
    run_cli(['run', 'extend', '1', '--by', '90m'])
    assert out().splitlines() == [
        'run#1: agent_session#1 may run 1:00:00 past its timeout',
        'run#1: agent_session#1 may run 2:30:00 past its timeout',
    ]


@pytest.mark.usefixtures('api')
def test_campaign_reopen_and_retire_a_stopped_campaign(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)

    def stop_by_hand() -> None:
        with db.session() as s:
            s.get_one(Campaign, 1).status, s.get_one(Campaign, 1).stopped_reason = CampaignStatus.STOPPED, 'by hand'
            s.commit()

    stop_by_hand()
    out()
    run_cli(['campaign', 'reopen', 'demo', '--reason', 'one more round'])
    assert out() == 'campaign demo #1 reopened: its limits count from now\n'
    stop_by_hand()
    db.close()
    run_cli(['campaign', 'retire', 'demo', '--reason', 'tried enough'])
    assert out() == 'campaign demo #1 retired: its name is free\n'
    run_cli(['status', '--json'])
    assert json.loads(out())['campaigns'] == []
    run_cli(['status', '--status', 'retired'])
    assert ' demo #1 ' in out()
    with pytest.raises(SystemExit, match=r'^campaign #1 \(demo\) is retired$'):
        run_cli(['pause', '1', '--reason', 'no'])


@pytest.mark.usefixtures('api')
def test_campaign_fork_makes_a_campaign_from_the_head_of_another(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    with pytest.raises(SystemExit, match="^'7' is no campaign name"):
        run_cli(['campaign', 'fork', 'demo', '--name', '7'])
    run_cli(['campaign', 'fork', 'demo'])
    assert (
        out().splitlines()[-1] == 'campaign demo-2 #2 forked from demo #1; baseline candidate#2: the daemon measures it'
    )
    run_cli(['campaign', 'sync', 'demo'])
    assert out() == 'campaign demo #1: config re-read\n'


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.usefixtures('api')
def test_campaign_sync_takes_a_token_from_stdin_or_a_secret_s_name_but_not_both(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> None:
    """The sync reaches the daemon with the credential, which refuses one for a campaign registered by path."""
    run_cli(['init', str(campaign_path)])
    out()
    sent = mocker.spy(Client, 'sync_campaign')
    refused = '^campaign demo is a checkout of .*: a credential is for a cloned campaign'
    for argv, stdin, credential in (
        (['--token-stdin'], io.StringIO('  tok\n'), TokenCredential(token=SecretStr('tok'))),
        (['--token-stdin'], io.StringIO('tok'), TokenCredential(token=SecretStr('tok'))),
        (['--secret', 'TOKEN'], io.StringIO(), SecretCredential(secret='TOKEN')),
    ):
        monkeypatch.setattr(sys, 'stdin', stdin)
        with pytest.raises(SystemExit, match=refused):
            run_cli(['campaign', 'sync', 'demo', *argv])
        assert sent.call_args.args[2] == SyncBody(credential=credential)
    calls = sent.call_count
    for argv, stdin, why in (
        (['--token-stdin', '--secret', 'TOKEN'], io.StringIO('tok'), '^--secret and --token-stdin each give'),
        (['--token-stdin'], io.StringIO(' \n'), '^--token-stdin read no token from stdin$'),
        (['--token-stdin'], _Terminal(), '^--token-stdin reads the token from stdin: pipe it in$'),
    ):
        monkeypatch.setattr(sys, 'stdin', stdin)
        with pytest.raises(SystemExit, match=why):
            run_cli(['campaign', 'sync', 'demo', *argv])
    assert sent.call_count == calls, 'none of them reached the daemon'


@pytest.mark.usefixtures('auditor', 'api')
def test_launch_requests_an_agent_of_a_role_that_starts_its_agents(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['launch', 'demo', 'auditor'])
    run_cli(['launch', str(campaign_path), 'auditor', '--harness', 'pi', '--model', 'opus', '--reason', 'eyeball it'])
    assert out().splitlines() == [
        'agent_session#1 auditor requested for demo: requested from the CLI',
        'agent_session#2 auditor requested for demo: eyeball it',
    ]
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        rows = [
            (w.kind, w.state, w.harness, w.model, w.reason)
            for w in s.scalars(select(AgentSession).order_by(AgentSession.id))
        ]
    db.close()
    assert rows == [
        (AUDITOR, AgentSessionState.REQUESTED, None, None, 'requested from the CLI'),
        (AUDITOR, AgentSessionState.REQUESTED, 'pi', 'opus', 'eyeball it'),
    ]
    run_cli(['status', 'demo'])
    assert '- Agents live: none; requested: auditor#1, auditor#2' in out(), (
        'a request is not an agent until the daemon launches it'
    )
    with pytest.raises(SystemExit, match="demo has no role 'janitor' to launch; it has auditor.$"):
        run_cli(['launch', 'demo', 'janitor'])
    with pytest.raises(SystemExit, match='The daemon launches implementers by itself, one for each queued run'):
        run_cli(['launch', 'demo', 'implementer'])


@pytest.mark.usefixtures('api')
def test_launch_refuses_a_campaign_whose_roles_all_do_runs(campaign_path: Path) -> None:
    run_cli(['init', str(campaign_path)])
    with pytest.raises(SystemExit, match="^demo has no role 'auditor' to launch; it has none.$"):
        run_cli(['launch', 'demo', 'auditor'])


def test_serve_builds_a_daemon(mocker: MockerFixture) -> None:
    daemon = mocker.patch('piloop.cli.daemon.Daemon')
    run_cli(['serve'])
    assert daemon.call_args.args[0] is common.settings and daemon.return_value.serve.called


@pytest.mark.parametrize(
    ('error', 'debug', 'said'),
    [
        (
            RuntimeError('database is locked'),
            False,
            'piloop: RuntimeError: database is locked\nrun with PILOOP_DEBUG=1',
        ),
        (SystemExit('the daemon gave its term up: lost'), False, 'the daemon gave its term up: lost\n'),
        (RuntimeError('database is locked'), True, 'Traceback (most recent call last):'),
    ],
    ids=['error', 'exit', 'debug'],
)
def test_a_daemon_whose_serve_fails_ends_its_process_at_once_and_says_why(
    error: BaseException,
    debug: bool,
    said: str,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A loop or a stop that failed leaves the daemon's threads running: a normal exit waited for them for two hours,
    with every new evaluation refused (``cannot schedule new futures after interpreter shutdown``)."""
    monkeypatch.setattr(common, 'settings', Settings(debug=debug))
    mocker.patch('piloop.cli.daemon.Daemon').return_value.serve.side_effect = error
    ended = mocker.patch('piloop.cli.daemon.os._exit', side_effect=SystemExit)
    with pytest.raises(SystemExit):
        run_cli(['serve'])
    ended.assert_called_once_with(1)
    assert said in capsys.readouterr().err


def test_a_daemon_whose_serve_fails_ends_its_process_even_when_it_cannot_say_why(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Full(io.StringIO):
        def write(self, s: str) -> int:
            raise OSError(errno.ENOSPC, 'No space left on device')

    monkeypatch.setattr(sys, 'stderr', Full())
    mocker.patch('piloop.cli.daemon.Daemon').return_value.serve.side_effect = RuntimeError('database is locked')
    ended = mocker.patch('piloop.cli.daemon.os._exit', side_effect=SystemExit)
    with pytest.raises(SystemExit):
        run_cli(['serve'])
    ended.assert_called_once_with(1)


def test_serve_detach_status_stop(out, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(
        SystemExit, match=rf'^no daemon listens on {re.escape(str(common.settings.socket_file))}: start it with'
    ):
        run_cli(['status'])
    run_cli(['serve', '--detach'])
    text = out().strip()
    match = re.fullmatch(rf'daemon started: pid (\d+), log {re.escape(str(common.settings.log_file))}', text)
    assert match is not None, text
    pid = int(match.group(1))
    wait_until(common.settings.pid_file.is_file)
    assert int(common.settings.pid_file.read_text()) == pid
    with pytest.raises(SystemExit, match=f'already running \\(pid {pid}'):
        run_cli(['serve', '--detach'])
    with pytest.raises(SystemExit, match=f'already running \\(pid {pid}'):
        Daemon(common.settings).serve()
    run_cli(['status'])  # at once: `serve --detach` returns once the daemon answers
    # a loaded host can take 10 s to get here; the loop's first turn can still run
    assert re.match(rf'daemon: pid {pid}, up 0:\d\d:\d\d(, loop \d+s ago)?\n', out())

    reaper = threading.Thread(target=os.waitpid, args=(pid, 0))
    reaper.start()  # this process is the daemon's parent: reap it, or its zombie keeps looking alive to `stop`
    run_cli(['stop'])
    reaper.join()
    assert out().strip() == f'daemon pid {pid} stopped'
    assert not alive(pid) and not common.settings.pid_file.exists() and not common.settings.socket_file.exists()
    with pytest.raises(SystemExit, match='no daemon is running'):
        run_cli(['stop'])


def test_status_shows_where_the_daemon_listens_and_a_restart_keeps_a_free_port(
    out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['serve', '--detach', '--listen', '127.0.0.1:0'])
    pid = int(out().split()[3].rstrip(','))
    reaper = threading.Thread(target=os.waitpid, args=(pid, 0))
    reaper.start()
    wait_until(lambda: running_pid(common.settings) == pid and listening() is not None)
    url = listening()
    assert url is not None and re.fullmatch(r'http://127\.0\.0\.1:\d+', url) and not url.endswith(':0')
    run_cli(['status'])
    assert out().splitlines()[0].endswith(f', listening on {url}')
    run_cli(['status', '--json'])
    daemon = json.loads(out())['daemon'] | {'started': None, 'loop': None, 'heard': None}  # tests/cli/test_events.py
    assert daemon == {'pid': pid, 'epoch': 1, 'started': None, 'listen': url, 'loop': None, 'heard': None}
    run_cli(['restart', '--timeout', '300'])  # the suite loads the host: a restart takes longer than 30 s there
    out()
    wait_until(lambda: listening() is not None)
    assert listening() == url, 'the port that :0 took'
    run_cli(['stop'])
    reaper.join()
    assert listening() is None and not common.settings.socket_file.exists()


def listening() -> str | None:
    """The URL that the home's daemon serves other machines on, or None when no daemon answers or it serves none."""
    try:
        with Client.on(common.settings.socket_file, System.HUMAN) as client:
            return client.status(Selection()).daemon.listen
    except NoDaemon:
        return None


@pytest.mark.usefixtures('no_database')
def test_serve_detach_reports_a_child_that_dies_before_claiming(out) -> None:
    (common.settings.home / 'piloop.db').mkdir()
    with pytest.raises(SystemExit, match='exited with 1 before it served'):
        run_cli(['serve', '--detach'])
    assert (
        not common.settings.pid_file.exists() and 'unable to open database file' in common.settings.log_file.read_text()
    )


def test_stop_reports_a_daemon_that_will_not_die(out) -> None:
    for stubborn in hold_lock(common.settings.pid_file, 'stubborn'):
        with pytest.raises(SystemExit, match=f'daemon pid {stubborn.pid} did not exit within 0.3s'):
            run_cli(['stop', '--timeout', '0.3'])


def test_restart_reports_a_daemon_that_does_not_come_back_and_needs_one(out) -> None:
    with pytest.raises(SystemExit, match='no daemon is running'):
        run_cli(['restart'])
    for stubborn in hold_lock(common.settings.pid_file, 'stubborn'):
        with pytest.raises(SystemExit, match=f'daemon pid {stubborn.pid} did not restart within 0.3s'):
            run_cli(['restart', '--timeout', '0.3'])


def test_stop_and_status_do_not_mistake_a_reused_pid_for_the_daemon(out) -> None:
    sleeper = subprocess.Popen(['sleep', '60'])
    common.settings.pid_file.parent.mkdir(parents=True, exist_ok=True)
    common.settings.pid_file.write_text(str(sleeper.pid))
    try:
        with pytest.raises(SystemExit, match='^no daemon listens on'):
            run_cli(['status'])
        with pytest.raises(SystemExit, match='no daemon is running'):
            run_cli(['stop'])
        assert sleeper.poll() is None, 'the lock is free: nothing is ours to signal'
    finally:
        sleeper.kill()
        sleeper.wait()


@pytest.mark.skipif(sys.platform != 'linux', reason='macOS gets a launchd plist; tests/daemon/test_serve.py checks it')
def test_service_unit_prints_a_systemd_unit_on_linux(tmp_path: Path, out) -> None:
    run_cli(['service-unit'])
    text = out()
    assert text.startswith('[Unit]\n') and text.endswith('WantedBy=default.target\n')
    assert (
        f'ExecStart={sys.executable} -P -m piloop serve\nRestart=on-failure\nEnvironment="PILOOP_HOME={common.settings.home}"\n'
        in text
    )
    assert f'Environment="CLAUDE_CONFIG_DIR={tmp_path / "harnesses" / "claude"}"\n' in text, (
        'a setting of the shell reaches the daemon under the service manager'
    )


@pytest.mark.usefixtures('api')
def test_the_service_unit_carries_what_the_homes_of_a_campaigns_harnesses_name(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml = campaign_path / 'piloop.toml'
    toml.write_text(
        toml.read_text().replace(
            '[plugins.harness.script]', '[plugins.harness.script]\nhome = "{env:SCRIPT_HOME:~/.script}"'
        )
    )
    run_cli(['init', str(campaign_path)])
    monkeypatch.setenv('SCRIPT_HOME', '/somewhere/script')
    out()
    run_cli(['service-unit'])
    unit = out()  # a systemd unit, or a launchd plist on macOS
    assert 'SCRIPT_HOME' in unit and '/somewhere/script' in unit, 'a harness of a registered campaign'


@pytest.mark.usefixtures('api')
def test_status_without_results(campaign_path: Path, out, mocker: MockerFixture) -> None:
    run_cli(['init', str(campaign_path)])
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        for m in s.scalars(select(Measurement)):
            s.delete(m)
        idea = Idea(track='score', campaign_id=1, title='x', hypothesis='x', created_by='t', status=IdeaStatus.CLAIMED)
        s.add(idea)
        s.flush()
        s.add(
            Run(
                campaign_id=idea.campaign_id,
                base_candidate_id=1,
                harness='script',
                model='m',
                status=RunStatus.RUNNING,
                started_at=utcnow() - timedelta(hours=2),  # quiet long enough that status asks for its jobs
                claims=[RunClaim(idea_id=idea.id, attempt=1)],
            )
        )
        s.flush()  # the run first: the unit of work orders unrelated mappers by name
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=1,
                subject=TargetRef(RUN, 1),
                harness='script',
                model='m',
                runtime='subprocess',
                handle={'pid': 1, 'pgid': 1, 'start_time': 0, 'started_at': 0, 'log_dir': '/tmp/x'},
                state=AgentSessionState.RUNNING,
                log_dir='x',
            )
        )
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=1,
                subject=TargetRef(RUN, 1),
                harness='script',
                state=AgentSessionState.RUNNING,
            )
        )
        s.commit()
    db.close()
    out()
    run_cli(['status', 'demo'])
    text = out()
    assert 'best: candidate#1 · score: — · may be best on score: 0 · candidates: 1' in text, 'an unmeasured baseline'
    assert '- Baseline candidate#1, best candidate#1: score unmeasured; 0 new bests.' in text
    # the agent's age is wall-clock time since its row was added: 0s, or 1s on a loaded machine
    assert re.search(r'^  - implementer#1 script/m \ds, on idea#1 x: —$', text, re.M), 'a headless agent has no tab'
    assert 'silent' not in text, 'a one-shot process tracks no jobs; a row not launched yet has no runtime to ask'


FAKE_BIN = Path(__file__).parent.parent / 'fixtures' / 'fake_bin.py'
GIT_RECEIPT = """[tool]
requirements = [{ name = "piloop", git = "https://github.com/hiloopai/piloop" }]
entrypoints = [{ name = "piloop", install-path = "/home/me/.local/bin/piloop", from = "piloop" }]
"""


def write_receipt(text: str) -> None:
    receipt = common.settings.uv_tool_dir / 'piloop' / 'uv-receipt.toml'
    receipt.parent.mkdir(parents=True)
    receipt.write_text(text)


@pytest.fixture
def fake_bins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Put fake CLIs first on PATH, only those named, and return a reader of their argv log."""
    log = tmp_path / 'bins.log'
    monkeypatch.setenv('FAKE_BIN_LOG', str(log))

    def install(*names: str) -> Callable[[], list[list[str]]]:
        bin_dir = tmp_path / 'fake-bin'
        bin_dir.mkdir()
        for name in names:
            (bin_dir / name).symlink_to(FAKE_BIN)
            assert os.access(bin_dir / name, os.X_OK), 'a dangling fake would let the real tool run'
        # the fakes, git (GitPython needs it) and the venv: the real uv and pi are unreachable whatever the fakes do
        (bin_dir / 'git').symlink_to(shutil.which('git') or 'git')
        monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{Path(sys.executable).parent}')
        return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return install


@pytest.mark.usefixtures('no_database')
def test_migrate_reports_the_schema_change_and_a_newer_database_is_refused(out) -> None:
    run_cli(['migrate'])
    assert out().strip() == f'schema: core none → {HEAD}, {FIRST}', 'a new database, brought to head'
    run_cli(['migrate'])
    assert out().strip() == f'schema: {HEADS}, current'
    with closing(sqlite3.connect(common.settings.home / 'piloop.db')) as con:
        con.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
        con.commit()
    with pytest.raises(SystemExit, match='revision 9999_from_the_future.*`piloop upgrade`'):
        run_cli(['campaign', 'tree'])
    with pytest.raises(SystemExit, match='revision 9999_from_the_future.*`piloop upgrade`'):
        run_cli(['serve'])
    assert running_pid(common.settings) is None, 'the daemon refused before taking the pid file'


@pytest.mark.parametrize(
    'argv',
    [
        ['history'],
        ['attach', '1'],
        ['worker', 'list'],
        ['sql', 'SELECT 1'],
        ['campaign', 'tree'],
        ['campaign', 'parent', 'demo', '--clear'],
        ['migrate'],
        ['store', 'status'],
        ['service-unit'],
        ['cas', 'serve', '--listen', '127.0.0.1:0'],
    ],
    ids=lambda argv: ' '.join(argv),
)
def test_a_command_that_reads_the_home_s_database_refuses_while_piloop_server_names_another(
    argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would show this machine's home as if it were the server's: it says so, and opens nothing."""
    server = 'https://piloop.example.com'
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'server': server}))
    database = common.settings.home / 'piloop.db'
    before = database.stat().st_mtime_ns
    refused = (
        f'this command reads the database of the home on this machine, not the server of PILOOP_SERVER ({server}):'
        ' run it on the server, or unset PILOOP_SERVER'
    )
    with pytest.raises(SystemExit, match=f'^{re.escape(refused)}$'):
        run_cli(argv)
    assert database.stat().st_mtime_ns == before


def test_migrate_backs_up_the_database_first_and_says_where(out, monkeypatch: pytest.MonkeyPatch) -> None:
    """``piloop migrate`` names the copy it wrote before it migrated, and the newest one when there is nothing to do.
    ``migration_backups`` in config.toml (here its variable) sets how many it keeps."""
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    run_cli(['migrate'])
    [backup] = database.parent.glob(f'piloop.db.bak-{HEAD}-*')
    assert out().strip() == f'schema: {MIGRATED}; backup of core {HEAD}: {backup}'
    run_cli(['migrate'])
    assert out().strip() == f'schema: {HEADS}, current; the newest backup: {backup}'
    at_floor(database)
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'migration_backups': 0}))
    run_cli(['migrate'])
    assert out().strip() == f'schema: {MIGRATED}; no backup (migration_backups = 0)'


def test_migrate_prints_a_backup_path_wider_than_the_console_on_one_line(out, monkeypatch: pytest.MonkeyPatch) -> None:
    """A home deeper than the console is wide (macOS's /private/var/folders/… temp dirs) is printed whole, not wrapped:
    a path split across lines is no longer a path to copy."""
    home = common.settings.home / ('deep' * 55)
    home.mkdir()
    (common.settings.home / 'piloop.db').rename(home / 'piloop.db')
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'home': home}))
    at_floor(home / 'piloop.db')
    run_cli(['migrate'])
    [backup] = home.glob(f'piloop.db.bak-{HEAD}-*')
    assert out().strip() == f'schema: {MIGRATED}; backup of core {HEAD}: {backup}'
    run_cli(['migrate'])
    assert out().strip() == f'schema: {HEADS}, current; the newest backup: {backup}'


def cli_check() -> str:
    """The doctor's line on the CLI of this checkout, which the test venv installs from its directory."""
    checkout = json.loads(direct_url() or '{}')['url']
    return f'ok    cli: {installed()}; not checked for a newer one: installed from {checkout}: update that checkout'


def git_check() -> str:
    """The doctor's line on the git of this machine, which every test PATH keeps."""
    return (
        f'ok    git: {subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout.strip()}'
    )


@pytest.mark.usefixtures('no_database')
def test_upgrade_refuses_a_checkout_that_is_not_a_uv_tool(fake_bins) -> None:
    calls = fake_bins('uv', 'pi')
    with pytest.raises(
        SystemExit, match='piloop is not installed as a uv tool \\(no .*uv-receipt.toml\\); upgrade the checkout'
    ):
        run_cli(['upgrade'])
    assert calls() == [] and not common.settings.home.joinpath('piloop.db').exists(), 'nothing was touched'


def test_upgrade_reinstalls_migrates_and_restarts_the_daemon(
    fake_bins, out, monkeypatch: pytest.MonkeyPatch, capfd
) -> None:
    write_receipt(GIT_RECEIPT)
    calls = fake_bins('uv', 'pi')
    run_cli(['serve', '--detach'])
    pid = int(common.settings.pid_file.read_text())
    out()
    version = installed().removeprefix('piloop ')

    run_cli(['upgrade'])

    text = out()
    assert int(common.settings.pid_file.read_text()) == pid and alive(pid), 'restarted in place'
    assert text.splitlines() == [
        f'CLI: {version}, installed by uv from https://github.com/hiloopai/piloop',
        '$ uv tool upgrade --reinstall-package piloop piloop',
        f'CLI: {version} → {version}',
        f'skills: piloop-operate, piloop-review, piloop-setup → {common.settings.agent_skills_dir} (pi)',
        f'daemon: restarting pid {pid}; its running agents keep going and the new code re-attaches',
        f'daemon: pid {pid} runs the new code',
        f'schema: {HEADS}, current',
        cli_check(),
        f'ok    daemon: pid {pid} runs the installed {installed()}',
        f'ok    database: {common.settings.home}/piloop.db at schema {HEADS}, current',
        IsStr(regex=r'ok    plugins: (\d+ [\w ]+, )*\d+ [\w ]+; all built in'),
        f'ok    skills (pi): current in {common.settings.agent_skills_dir}',
    ], 'the new code checks the install last'
    assert calls() == [['uv', 'tool', 'upgrade', '--reinstall-package', 'piloop', 'piloop']]
    terminal = capfd.readouterr().out.splitlines()
    assert 'uv: ok' in terminal, 'the tools speak for themselves, on the terminal'
    reaper = threading.Thread(target=os.waitpid, args=(pid, 0))
    reaper.start()
    run_cli(['stop'])
    reaper.join()


@pytest.mark.usefixtures('no_database')
def test_upgrade_of_a_checkout_install_without_a_daemon_creates_the_schema(fake_bins, out, tmp_path: Path) -> None:
    write_receipt(f'[tool]\nrequirements = [{{ name = "piloop", directory = "{tmp_path}/src" }}]\n')
    calls = fake_bins('uv')
    run_cli(['upgrade'])
    lines = out().splitlines()
    assert lines[0].endswith(f', installed by uv from {tmp_path}/src') and lines[3:] == [
        f'skills: piloop-operate, piloop-review, piloop-setup → {common.settings.agent_skills_dir} (Agent Skills)',
        f'schema: core none → {HEAD}, {FIRST}',
        'daemon: not running, left stopped',
        cli_check(),
        'ok    daemon: not running',
        f'ok    database: {common.settings.home}/piloop.db at schema {HEADS}, current',
        IsStr(regex=r'ok    plugins: (\d+ [\w ]+, )*\d+ [\w ]+; all built in'),
        f'ok    skills (Agent Skills): current in {common.settings.agent_skills_dir}',
    ]
    assert (
        calls() == [['uv', 'tool', 'upgrade', '--reinstall-package', 'piloop', 'piloop']]
        and common.settings.home.joinpath('piloop.db').is_file()
    )

    with closing(sqlite3.connect(common.settings.home / 'piloop.db')) as con:
        con.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
        con.commit()
    with pytest.raises(
        SystemExit,
        match='piloop migrate on the new code failed with exit 1: .*revision 9999_from_the_future.*`piloop upgrade`',
    ):
        run_cli(['upgrade'])


@pytest.mark.usefixtures('api')
def test_upgrade_fails_on_what_doctor_finds_after_it(fake_bins, out, campaign_path: Path) -> None:
    run_cli(['init', str(campaign_path)])
    shutil.rmtree(campaign_path)
    write_receipt(GIT_RECEIPT)
    fake_bins('uv')
    out()
    with pytest.raises(SystemExit, match='piloop doctor found problems after the upgrade'):
        run_cli(['upgrade'])
    assert f'FAIL  campaign demo: no piloop.toml in {campaign_path}' in out()


@pytest.mark.usefixtures('no_database')
def test_doctor_exits_non_zero_on_a_failed_check_and_writes_nothing(fake_bins, out) -> None:
    fake_bins()  # no pi on PATH
    with pytest.raises(SystemExit) as exited:
        run_cli(['doctor'])
    assert exited.value.code == 1
    assert out().splitlines()[1:3] == [
        'ok    daemon: not running',
        f'FAIL  database: {common.settings.home}/piloop.db does not exist',
    ]
    assert not common.settings.home.joinpath('piloop.db').exists(), 'no database appears'
    run_cli(['migrate'])
    out()
    run_cli(['doctor'])
    assert 'FAIL' not in out()


@pytest.mark.usefixtures('no_database')
def test_upgrade_stops_when_uv_fails_or_is_missing_or_the_daemon_does_not_come_back(
    fake_bins, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_receipt(GIT_RECEIPT)
    calls = fake_bins('uv', 'pi')
    monkeypatch.setenv('FAKE_BIN_FAIL', 'uv')
    with pytest.raises(SystemExit, match='uv tool upgrade --reinstall-package piloop piloop failed with exit 1'):
        run_cli(['upgrade'])
    assert calls() == [['uv', 'tool', 'upgrade', '--reinstall-package', 'piloop', 'piloop']], (
        'pi is not touched after a failed CLI upgrade'
    )
    monkeypatch.setenv('FAKE_BIN_FAIL', 'none')
    for stubborn in hold_lock(common.settings.pid_file, 'stubborn'):
        with pytest.raises(SystemExit, match=f'daemon pid {stubborn.pid} did not restart within 0.3s'):
            run_cli(['upgrade', '--timeout', '0.3'])
    assert not common.settings.home.joinpath('piloop.db').exists(), 'no migration while the daemon is not back'
    monkeypatch.setenv('PATH', str(common.settings.home))
    with pytest.raises(SystemExit, match='uv is not on PATH'):
        run_cli(['upgrade'])


def test_main(mocker: MockerFixture) -> None:
    app = mocker.patch.object(cli, 'app')
    cli.main()
    assert app.called


def test_an_agents_piloop_call_first_prints_the_messages_that_wait_for_it_on_stderr(
    tmp_path: Path, mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any call of the agent delivers them, whatever its harness: one a line, oldest first, once. stdout stays the
    command's, so `piloop sql ... | jq` still parses."""
    queue = tmp_path / 'logs' / 'queued-messages'
    queue.parent.mkdir()
    queue.write_text('"[piloop] candidate#41 (3f2c9a1b7d04): score 0.83, rank 2 of 23"\n"and say so"\n')
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'messages': queue}))
    app = mocker.patch.object(cli, 'app', side_effect=lambda: print('1 row(s) changed'))
    monkeypatch.setattr(sys, 'argv', ['piloop', 'sql', 'INSERT INTO comments ...'])
    cli.main()
    assert capsys.readouterr() == (
        '1 row(s) changed\n',
        '[piloop] candidate#41 (3f2c9a1b7d04): score 0.83, rank 2 of 23\nand say so\n',
    )
    assert not queue.exists() and (queue.parent / 'read-messages').read_text().count('\n') == 2, 'delivered'
    cli.main()
    assert capsys.readouterr().err == '', 'once'
    queue.write_text('"try lzma"\n')
    monkeypatch.setattr(sys, 'argv', ['piloop', 'agent', 'messages', '--harness', 'claude'])
    cli.main()
    assert capsys.readouterr().err == '' and queue.exists(), 'the hook takes them itself, in its own format'
    monkeypatch.setattr(common, 'settings', common.settings.model_copy(update={'messages': None}))
    monkeypatch.setattr(sys, 'argv', ['piloop', 'status'])
    cli.main()
    assert capsys.readouterr().err == '' and app.call_count == 4, 'not an agent: nothing to deliver'


def test_main_turns_a_bad_config_and_any_unexpected_error_into_one_message(
    mocker: MockerFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = mocker.patch.object(cli, 'app', side_effect=ConfigError('/p/piloop.toml is not a valid piloop config'))
    with pytest.raises(SystemExit, match='^/p/piloop.toml is not a valid piloop config$'):
        cli.main()
    app.side_effect = KeyError('body')
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == (
        "piloop: KeyError: 'body'\nrun with PILOOP_DEBUG=1 for the traceback; `piloop doctor` checks the install"
    )
    assert isinstance(exited.value.__cause__, KeyError), 'the traceback stays attached'
    monkeypatch.setattr(common, 'settings', Settings(debug=True))
    with pytest.raises(KeyError, match='body'):
        cli.main()


@pytest.mark.usefixtures('api')
def test_watch_needs_a_terminal_and_runs_the_app_as_the_actor(campaign_path: Path, out, mocker: MockerFixture) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    with pytest.raises(
        SystemExit, match='piloop watch reads keys from a terminal; `piloop status` prints the same once'
    ):
        run_cli(['watch'])
    mocker.patch('piloop.cli.views.sys.stdin').isatty.return_value = True
    ran: list[tuple[str | None, str, bool]] = []
    mocker.patch.object(Watch, 'run', lambda app, *, mouse: ran.append((app.ref, app.actor, mouse)))
    run_cli(['watch', 'demo'])
    run_cli(['watch', '--no-mouse'])
    assert ran == [('1', 'human', True), (None, 'human', False)], (
        'a campaign by its id; without one, every campaign; --no-mouse leaves the mouse to the terminal'
    )


@pytest.mark.usefixtures('api')
def test_watch_refuses_a_campaign_that_the_home_does_not_have(campaign_path: Path, mocker: MockerFixture) -> None:
    mocker.patch('piloop.cli.views.sys.stdin').isatty.return_value = True
    home = re.escape(str(common.settings.home))
    with pytest.raises(SystemExit, match=rf'^no campaign at {re.escape(str(campaign_path))} in {home}; is PILOOP_HOME'):
        run_cli(['watch', str(campaign_path)])
    with pytest.raises(SystemExit, match=rf"^no campaign 'demo' in {home}; is PILOOP_HOME right\?"):
        run_cli(['watch', 'demo'])


@pytest.mark.usefixtures('api')
def test_a_command_names_the_home_that_has_no_such_campaign(campaign_path: Path) -> None:
    home = re.escape(str(common.settings.home))
    with pytest.raises(SystemExit, match=rf'^no campaign at {re.escape(str(campaign_path))} in {home}; is PILOOP_HOME'):
        run_cli(['resume', str(campaign_path)])
    for asked in (['status', 'nope'], ['history', 'nope']):  # the daemon, and a command that reads the database
        with pytest.raises(
            SystemExit, match=rf"^no campaign 'nope' in {home}; is PILOOP_HOME right\? `piloop init <path>`"
        ):
            run_cli(asked)


def test_schema_prints_every_guide_and_the_tables_or_only_the_guides_named(out) -> None:
    run_cli(['schema'])
    text = out()
    assert text.startswith('## Working with the piloop database') and 'CREATE TABLE comments (' in text
    assert text.index('## The model') < text.index("## The orchestrator's procedures") < text.index('### Spend')
    run_cli(['schema', 'provenance', 'search'])
    assert out().startswith('## Provenance is automatic'), 'in the order named, without the tables'
    with pytest.raises(SystemExit, match='^no guide nope; the guides are database, concepts'):
        run_cli(['schema', 'nope'])
    assert 'i.campaign_id = <campaign id> ' in text, 'no campaign is chosen'


@pytest.mark.usefixtures('api')
def test_with_several_tracks_every_idea_names_its_track_and_a_claim_says_what_its_track_asks(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    toml = campaign_path / 'piloop.toml'
    text = toml.read_text().replace('role = "primary"', 'role = "primary"\nmargin = 1')
    text = text.replace(
        'name = "size"\ndirection = "lower"', 'name = "size"\ndirection = "lower"\nrole = "primary"\nmargin = 2'
    )
    (campaign_path / 'size.md').write_text('# Size track\nCut bytes, keep every line.\n')
    toml.write_text(text + '\n[tracks.size]\naddendum = "size.md"\n')
    run_cli(['init', str(campaign_path)])
    out()
    with pytest.raises(SystemExit, match='demo has tracks score, size: name one with --track'):
        run_cli(['idea', 'add', 'demo', 'more lines'])
    with pytest.raises(SystemExit, match="demo has tracks score, size: there is no track 'speed'"):
        run_cli(['idea', 'add', 'demo', 'faster', '--track', 'speed'])
    run_cli(['idea', 'add', 'demo', 'shorter lines', '--track', 'size'])
    run_cli(['idea', 'add', 'demo', 'more lines', '--from', 'run#1', '--track', 'score'])
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        worse = Candidate(campaign_id=1, tree_sha='w', revision='w', summary='w')
        s.add(worse)
        s.commit()
    run_cli(['candidate', 'note', '2', 'cheaper', '--follow-up', 'trim it', '--track', 'size'])
    run_cli(['candidate', 'note', '2', 'and', '--follow-up', 'pad it'])
    with closing(Database(common.settings.database_url, actor=System.HUMAN)) as db, db.session() as s:
        rows = [(i.title, i.track) for i in s.scalars(select(Idea).order_by(Idea.id))]
    assert rows == [('shorter lines', 'size'), ('more lines', 'score'), ('trim it', 'size'), ('pad it', 'score')], (
        'a follow-up of a candidate no run made is on the first track unless it says otherwise'
    )
    with closing(Database(common.settings.database_url, actor=System.DAEMON)) as db, db.session() as s:
        run = Run(campaign_id=1, base_candidate_id=1, harness='script', model='m', status=RunStatus.RUNNING)
        s.add(run)
        s.flush()
        s.add(AgentSession(kind=IMPLEMENTER, campaign_id=1, subject=TargetRef(RUN, run.id), reason='a free slot'))
        s.commit()
    out()
    settings = Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools', actor='implementer#1')
    monkeypatch.setattr(common, 'settings', settings.model_copy(update=launched(tmp_path, 'implementer#1')))
    run_cli(['idea', 'claim', '1'])
    assert out().splitlines() == [
        'idea#1 claimed: shorter lines',
        'idea#1 is on track size: its best has the best size (lower is better), and holds score (margin 1)'
        ' against the baseline.',
        '',
        '# Size track',
        'Cut bytes, keep every line.',
    ], 'the brief was written before the claim: the claim gives the track its brief would have had'
    with closing(Database(common.settings.database_url, actor=System.DAEMON)) as db, db.session() as s:
        run = Run(campaign_id=1, base_candidate_id=1, harness='script', model='m', status=RunStatus.RUNNING)
        s.add(run)
        s.flush()
        s.add(AgentSession(kind=IMPLEMENTER, campaign_id=1, subject=TargetRef(RUN, run.id), reason='a free slot'))
        s.commit()
    settings = Settings(home=tmp_path, uv_tool_dir=tmp_path / 'uv-tools', actor='implementer#2')
    monkeypatch.setattr(common, 'settings', settings.model_copy(update=launched(tmp_path, 'implementer#2')))
    run_cli(['idea', 'propose', 'drop a blank line', '--track', 'score'])
    assert out().splitlines()[:2] == [
        'idea#5 claimed: drop a blank line',
        'idea#5 is on track score: its best has the best score (higher is better), and holds size (margin 2)'
        ' against the baseline.',
    ], 'a proposal says it too, and a track without an addendum ends with its rule'


def test_restart_and_upgrade_keep_the_daemon_running_when_the_code_would_not_start_again(
    fake_bins, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-place restart execs `piloop serve`: one that would exit at once would leave the agents without a daemon."""
    write_receipt(GIT_RECEIPT)
    fake_bins('uv')
    run_cli(['serve', '--check'])
    assert out().strip() == 'the daemon can start'
    run_cli(['serve', '--detach'])
    pid = int(common.settings.pid_file.read_text())
    started = common.settings.pid_file.stat().st_mtime_ns
    (common.settings.home / 'config.toml').write_text('[plugins.runtime.gone]\nx = 1\n')
    # each command reads config.toml when it starts
    monkeypatch.setattr(
        common, 'settings', Settings(home=common.settings.home, uv_tool_dir=common.settings.uv_tool_dir)
    )
    cause = (
        f'the daemon cannot start: {common.settings.home}/config.toml: 1 validation error for \\[plugins\\]\\nruntime\\.gone\\n'
        '  Value error, no runtime has that name'
    )
    with pytest.raises(SystemExit, match=f'^{cause}'):
        run_cli(['serve', '--check'])
    with pytest.raises(SystemExit, match=f'^daemon pid {pid} not restarted, and it keeps running: {cause}'):
        run_cli(['restart'])
    with pytest.raises(
        SystemExit,
        match=f'(?s)^daemon: pid {pid} not restarted, and it keeps running the old code: {cause}.*`piloop restart`$',
    ):
        run_cli(['upgrade'])
    assert alive(pid) and common.settings.pid_file.stat().st_mtime_ns == started, 'never signalled'
    (common.settings.home / 'config.toml').unlink()
    reaper = threading.Thread(target=os.waitpid, args=(pid, 0))
    reaper.start()
    run_cli(['stop'])
    reaper.join()


def revision_of(database: Path, chain: str = CORE) -> str:
    return stamps(database)[chain]


def test_an_in_place_restart_holds_the_lock_itself_and_migrates() -> None:
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    fd = acquire(common.settings)
    try:
        migrate(
            create_engine(f'sqlite:///{database}'),
            cas=disk(common.settings.home),
            backups=0,
            daemon=running_pid(common.settings),
        )
    finally:
        os.close(fd)
    assert stamps(database) == heads()


def test_a_daemon_takes_the_lock_before_it_migrates_so_it_never_migrates_under_another() -> None:
    """The migration ran before the lock: a second ``piloop serve`` changed the schema of the daemon that runs."""
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    floor = revision_of(database, FLOOR_CHAIN)
    fd = acquire(common.settings)  # another daemon: a lock on another open file
    try:
        with pytest.raises(SystemExit, match='a daemon is already running'):
            Daemon(common.settings)
    finally:
        os.close(fd)
    assert revision_of(database, FLOOR_CHAIN) == floor


ACQUIRE = (
    'from pathlib import Path; from piloop.daemon.serve import acquire, hand_on; from piloop.settings import Settings'
)
RIVAL = f'import sys; {ACQUIRE}; acquire(Settings(home=Path(sys.argv[1])))'
"""A ``piloop serve`` that another shell starts: it takes the lock or exits."""
NEXT = f"""import os, subprocess, sys; {ACQUIRE}
rival = {{k: v for k, v in os.environ.items() if k != {LOCK_ENV!r}}}
rival = subprocess.run([sys.executable, '-c', sys.argv[2], sys.argv[1]], env=rival, capture_output=True, text=True)
acquire(Settings(home=Path(sys.argv[1])))
print(rival.returncode, rival.stderr.strip())
"""
"""The program that an in-place restart execs: a rival starts before this program takes the lock, then it takes it."""
RESTART = f"""import os, sys; {ACQUIRE}
hand_on(acquire(Settings(home=Path(sys.argv[1]))))
os.execv(sys.executable, [sys.executable, '-c', sys.argv[2], sys.argv[1], sys.argv[3]])
"""


@pytest.mark.parametrize('named', ['closed', 'another file', 'not a number'])
def test_a_lock_variable_that_names_no_lock_of_this_home_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """``PILOOP_DAEMON_LOCK`` left in an environment by mistake: the daemon takes its lock as any start does."""
    other = os.open(tmp_path / 'other', os.O_RDWR | os.O_CREAT, 0o600)
    common.settings.pid_file.touch()
    closed = os.dup(other)
    os.close(closed)
    monkeypatch.setenv(LOCK_ENV, {'closed': str(closed), 'another file': str(other), 'not a number': 'x'}[named])
    fd = acquire(common.settings)
    try:
        assert fd != other and running_pid(common.settings) == os.getpid() and LOCK_ENV not in os.environ
    finally:
        os.close(fd)
        os.close(other)


def test_an_in_place_restart_keeps_the_lock_through_the_exec_so_no_other_daemon_starts_in_between(
    tmp_path: Path,
) -> None:
    """The exec released the lock, and the new program took it again only after its imports: a ``piloop serve``
    started in between won the home (B40)."""
    done = subprocess.run(
        [sys.executable, '-c', RESTART, str(tmp_path), NEXT, RIVAL], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith('1 a daemon is already running'), f'the rival is refused: {done.stdout}'


READERS = (
    ['history'],
    ['sql', 'SELECT 1'],
    ['campaign', 'tree'],
)
"""Commands that open the database and must never migrate it: only serve, migrate and upgrade do."""


def refuse_each(argv_list: tuple[list[str], ...], database: Path, match: str) -> None:
    """Run each command, expect a refusal that ``match``es, and check that the database file did not change."""
    before = database.read_bytes()
    for argv in argv_list:
        with pytest.raises(SystemExit, match=match):
            run_cli(argv)
        assert database.read_bytes() == before, f'piloop {" ".join(argv)} changed the database'


def test_the_commands_that_read_refuse_a_database_behind_this_piloop_and_change_nothing(out) -> None:
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    behind = rf'^{re.escape(str(database))} is at schema {FLOOR}, and this piloop .* knows {HEADS}'
    refuse_each(READERS, database, rf'{behind}: run `piloop migrate`, which backs it up first$')
    for daemon in hold_lock(common.settings.pid_file):  # a daemon of the older piloop, however it was started
        refuse_each(
            READERS,
            database,
            rf'{behind}: the daemon \(pid {daemon.pid}\) runs an older piloop. `piloop restart` restarts it on this'
            ' piloop, which migrates it$',
        )
    assert revision_of(database, FLOOR_CHAIN) == FLOOR_HEAD and not list(database.parent.glob('piloop.db.bak-*'))


def test_an_agent_is_told_to_retry_while_the_daemon_upgrades_and_never_migrates_or_upgrades(
    monkeypatch: pytest.MonkeyPatch, fake_bins
) -> None:
    """An agent acts on what a refusal says to run, so the refusal tells it to wait, and the commands refuse it."""
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    home, tools = common.settings.home, common.settings.uv_tool_dir
    monkeypatch.setattr(common, 'settings', Settings(home=home, uv_tool_dir=tools, actor='implementer#3'))
    behind = rf'^{re.escape(str(database))} is at schema {FLOOR}, and this piloop .* knows {HEADS}'
    retry = rf'{behind}: the daemon is being upgraded; retry in a minute$'
    refuse_each((['sql', 'SELECT 1'], ['history']), database, retry)
    for _ in hold_lock(common.settings.pid_file):
        refuse_each((['sql', 'SELECT 1'],), database, retry)
    calls = fake_bins('uv')
    for verb in ('migrate', 'upgrade'):
        refuse_each(([verb],), database, rf'^`piloop {verb}` is not for agents \(PILOOP_ACTOR=implementer#3\)$')
    assert calls() == [] and revision_of(database, FLOOR_CHAIN) == FLOOR_HEAD
    monkeypatch.setattr(common, 'settings', Settings(home=home, uv_tool_dir=tools, actor='orchestrator'))
    with pytest.raises(SystemExit, match='^piloop is not installed as a uv tool'):
        run_cli(['upgrade'])  # past the refusal of an agent
    run_cli(['migrate'])
    assert stamps(database) == heads(), 'the orchestrator is not a launched agent: it migrates'


def test_the_commands_that_read_refuse_a_database_that_a_newer_piloop_migrated() -> None:
    database = common.settings.home / 'piloop.db'
    with closing(sqlite3.connect(database)) as con:
        con.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
        con.commit()
    refuse_each(
        (*READERS, ['migrate'], ['serve']),
        database,
        rf'was migrated by a different piloop build \(core revision 9999_from_the_future is not in the history of this'
        rf' piloop .*, which knows up to {HEAD}\): install the piloop that migrated it',
    )


def too_old(monkeypatch: pytest.MonkeyPatch, database: Path) -> str:
    """Put ``database`` at 0067 under the releases of a piloop 0.4 (``TOO_OLD``), in this process and in the new code
    that ``piloop upgrade`` runs, and return the start of the refusal."""
    monkeypatch.setattr(session, 'RELEASES', TOO_OLD)
    patched = (
        'import runpy, piloop.db.session as s; from piloop.db.session import Release; from piloop.version import'
        f' Version; s.RELEASES = {TOO_OLD!r}; runpy.run_module("piloop")'
    )
    monkeypatch.setattr(install, 'PILOOP_ARGV', (sys.executable, '-P', '-c', patched))
    for name in [n for n in heads() if n != CORE]:  # a plugin's revisions go first: they change its tables
        command.downgrade(alembic_config(f'sqlite:///{database}', name, disk(database.parent)), 'base')
    at_floor(database, CORE, '0067')
    return (
        rf'{re.escape(str(database))} is from piloop 0\.1 \(schema revision core 0067\), and this piloop .* migrates from'
        r' piloop 0\.3'
    )


def test_every_command_refuses_a_database_older_than_the_previous_release_and_changes_nothing(
    out, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = common.settings.home / 'piloop.db'
    found = too_old(monkeypatch, database)
    fix = (
        r'upgrade one release at a time: install piloop 0\.2 .*, then install this piloop again and run'
        r' `piloop upgrade`'
    )
    commands = (*READERS, ['migrate'], ['serve'])
    refuse_each(commands, database, rf'^{found}.*: {fix}$')
    refuse_each((['serve', '--check'],), database, rf'^the daemon cannot start: {found}.*: {fix}$')
    for daemon in hold_lock(common.settings.pid_file):  # an older daemon: the database is still too old for this one
        refuse_each(READERS, database, rf'^{found}.*: {fix}$')
        assert daemon.poll() is None
    out()
    with pytest.raises(SystemExit):
        run_cli(['doctor'])
    assert re.search(rf'^FAIL  database: {found}.*\n +fix: {fix}$', out(), re.MULTILINE), (
        'doctor reports it the same way'
    )
    assert revision_of(database) == '0067' and not list(database.parent.glob('piloop.db.bak-*'))


def test_upgrade_keeps_the_old_daemon_and_the_database_when_the_database_is_older_than_the_previous_release(
    fake_bins, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``piloop upgrade`` runs ``serve --check`` on the new code before it restarts the daemon in place: a daemon that
    execs code that refuses its database would exit and leave its agents without a daemon."""
    database = common.settings.home / 'piloop.db'
    found = too_old(monkeypatch, database)
    before = database.read_bytes()
    write_receipt(GIT_RECEIPT)
    fake_bins('uv')
    for daemon in hold_lock(common.settings.pid_file):
        with pytest.raises(
            SystemExit,
            match=rf'^daemon: pid {daemon.pid} not restarted, and it keeps running the old code: the daemon cannot'
            rf' start: {found}.*upgrade one release at a time',
        ):
            run_cli(['upgrade'])
        assert daemon.poll() is None and running_pid(common.settings) == daemon.pid, 'the old daemon keeps running'
    with pytest.raises(SystemExit, match=rf'^piloop migrate on the new code failed with exit 1: {found}'):
        run_cli(['upgrade'])
    assert database.read_bytes() == before and not list(database.parent.glob('piloop.db.bak-*'))


@pytest.mark.usefixtures('no_database')
def test_init_starts_the_daemon_which_creates_a_missing_database_and_the_readers_say_so(
    campaign_path: Path, out, mocker: MockerFixture
) -> None:
    database = common.settings.home / 'piloop.db'
    for argv in READERS:
        with pytest.raises(SystemExit, match=rf'^{re.escape(str(database))} does not exist: `piloop init <repo>`'):
            run_cli(argv)
    assert not database.exists(), 'no command but serve and migrate creates it'
    with ExitStack() as daemon:

        def spawned(cfg: Settings, _listen: object = None) -> int:
            """What `piloop serve --detach` starts: it migrates the database, serves the API and measures."""
            with closing(Database(cfg.database_url, actor=System.HUMAN)) as db:
                migrate(db.engine, cas=disk(cfg.home), backups=0, daemon=None)
            daemon.enter_context(serving_api(cfg))
            daemon.enter_context(measuring(cfg))
            return 4242

        mocker.patch.object(daemon_cli, 'spawn_detached', side_effect=spawned)
        run_cli(['init', str(campaign_path)])
        run_cli(['init', str(campaign_path)])
    assert revision_of(database) == HEAD
    lines = out().splitlines()
    assert lines[0] == f'daemon started: pid 4242, log {common.settings.log_file}'
    assert lines[1].startswith('campaign demo #1 registered') and 'daemon started' not in ''.join(lines[2:]), (
        'the second init finds the daemon running'
    )


def test_serve_and_migrate_refuse_under_a_daemon_that_a_service_manager_started(out) -> None:
    """The lock is the daemon's, whoever started it: systemd and launchd run `piloop serve`, which takes it."""
    database = common.settings.home / 'piloop.db'
    at_floor(database)
    for daemon in hold_lock(
        common.settings.pid_file
    ):  # not a child of `serve --detach`: as a service manager starts it
        refuse_each(
            (['migrate'],),
            database,
            rf'^the daemon \(pid {daemon.pid}\) runs an older piloop: the database is at schema {FLOOR}, and'
            rf' this piloop .* would migrate it to {HEADS} under the daemon\. Run `piloop upgrade`',
        )
        # `serve` meets the lock before it would migrate
        refuse_each((['serve'], ['serve', '--detach']), database, rf'a daemon is already running \(pid {daemon.pid}')
    assert revision_of(database, FLOOR_CHAIN) == FLOOR_HEAD and not list(database.parent.glob('piloop.db.bak-*'))
    run_cli(['migrate'])
    [backup] = database.parent.glob(f'piloop.db.bak-{HEAD}-*')
    assert out().strip() == f'schema: {MIGRATED}; backup of core {HEAD}: {backup}', 'without the daemon, it migrates'
    for _ in hold_lock(common.settings.pid_file):
        run_cli(['campaign', 'tree'])  # at head: a daemon of the same piloop is no reason to refuse


@pytest.mark.usefixtures('api')
def test_attach_prints_what_an_agent_on_another_machine_wrote_from_its_stored_session(
    campaign_path: Path, out, mocker: MockerFixture
) -> None:
    """The latest snapshot of its session file is in the CAS, whatever machine runs it."""
    run_cli(['init', str(campaign_path)])
    session = (SAID_SESSIONS / 'pi.jsonl').read_bytes() + b'{"written for this test":1}\n'
    db = Database(common.settings.database_url, actor=common.settings.actor)
    with db.session() as s:
        s.add(
            AgentSession(
                kind='implementer',
                campaign_id=1,
                harness='pi',
                runtime='subprocess',
                state=AgentSessionState.RUNNING,
                log_dir='/tmp/x',
                machine='gpu1',
                session_id='s1',
                session_file=local.cas().put(session),
            )
        )
        s.add(AgentSession(kind='implementer', campaign_id=1, harness='pi', session_file=Cid.of(b'never put')))
        broken = Chunked(chunks=(Cid.of(b'a part never put'),)).put(local.cas())
        s.add(AgentSession(kind='implementer', campaign_id=1, harness='pi', session_file=broken))
        s.commit()
    db.close()
    out()
    read = mocker.spy(DiskCas, 'get')
    for _ in range(2):
        run_cli(['attach', '1'])
        assert out().splitlines()[-1] == "I'll launch sweeps when there's something new to read."
    assert read.call_count == 1, 'a snapshot is read from the CAS once'
    with pytest.raises(SystemExit, match='agent_session#2 is requested and has written nothing yet'):
        run_cli(['attach', '2'])  # a snapshot that the CAS lacks shows nothing
    with pytest.raises(SystemExit, match='agent_session#3 is requested and has written nothing yet'):
        run_cli(['attach', '3'])  # nor does one that lacks a part


def test_a_table_piped_to_a_program_never_wraps_a_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    """An agent reads `piloop inbox` through a pipe, where Rich's default of 80 columns cut its last column to a word."""
    table = Table('id', 'first line')
    line = 'a first line that an orchestrator reads to decide, ' * 10
    table.add_row('1', line.strip())
    monkeypatch.delenv('COLUMNS', raising=False)
    monkeypatch.setattr(sys, 'stdout', piped := io.StringIO())
    monkeypatch.setattr(common, 'console', common.output_console())
    common.console.print(table)
    common.heading('demo #1')
    out = piped.getvalue()
    assert line.strip() in out, 'one line, however long'
    assert out.endswith('\ndemo #1\n'), 'a heading in a pipe is its title: no rule as wide as an unbounded line'
    monkeypatch.setenv('COLUMNS', '60')
    monkeypatch.setattr(sys, 'stdout', narrow := io.StringIO())
    common.output_console().print(table)
    assert line.strip() not in narrow.getvalue(), 'COLUMNS still sets the width'


def test_a_help_loads_the_commands_that_it_lists_for_their_lines(capsys: pytest.CaptureFixture[str]) -> None:
    cli.load_for_help(['status'])
    cli.load_for_help(['inbox', '--help'])
    run_cli(['inbox', '--help'])
    assert 'Acknowledge items to say that you have seen them.' in capsys.readouterr().out
    cli.load_for_help([])
    run_cli(['--help'])
    assert 'Print the last lines that an agent wrote' in capsys.readouterr().out


@pytest.mark.usefixtures('api')
def test_an_escalation_is_filed_with_its_form_shown_by_its_provider_and_answered_with_a_choice(
    campaign_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['escalate', 'campaign#1', '--guide'])
    assert out().startswith('Write an escalation in plain words, as JSON on stdin:')
    form = {
        'ask': 'Do you approve a longer timeout?',
        'why': 'Each run takes 3 hours. The timeout is 1 hour.',
        'options': [
            {'choice': 'Raise it to 4 hours.', 'result': 'Each run costs more.'},
            {'choice': 'Keep it.', 'result': 'The idea stops.'},
        ],
        'recommend': 0,
        'details': 'run#41 timed out.',
    }
    as_human = common.settings
    monkeypatch.setattr(common, 'settings', Settings(home=as_human.home, actor='orchestrator'))
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(form)))
    run_cli(['escalate', 'campaign#1', '--priority', '1'])
    assert out().strip() == 'comment#1 escalation on campaign#1'
    monkeypatch.setattr(common, 'settings', as_human)
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps({**form, 'ask': 'Fix run#41?'})))
    with pytest.raises(
        SystemExit, match=r'the form is refused: ask: an id \(run#41\) goes in details\. `piloop escalate'
    ):
        run_cli(['escalate', 'campaign#1'])
    monkeypatch.setattr('sys.stdin', io.StringIO(json.dumps(form)))
    with pytest.raises(SystemExit, match='instance#1 is in no campaign: escalate on your idea, run or campaign'):
        run_cli(['escalate', 'instance#1'])
    monkeypatch.setattr('sys.stdin', io.StringIO('{'))
    with pytest.raises(SystemExit, match='the form on stdin is not JSON: '):
        run_cli(['escalate', 'campaign#1'])
    run_cli(['inbox', 'show', '1'])
    _, *lines = out().splitlines()
    assert lines == [
        'Do you approve a longer timeout?',
        '',
        'Each run takes 3 hours. The timeout is 1 hour.',
        '',
        'A. Raise it to 4 hours. (recommended) → Each run costs more.',
        'B. Keep it. → The idea stops.',
        'Answer: `piloop inbox choose 1 <A|B>`',
        '',
        'Details:',
        'run#41 timed out.',
    ]
    with pytest.raises(SystemExit, match="comment#1 offers no choice 'C'; it offers A, B"):
        run_cli(['inbox', 'choose', '1', 'C'])
    run_cli(['inbox', 'choose', '1', 'a'])
    assert out().strip() == 'comment#2 decision on comment#1: Chose A: Raise it to 4 hours. → Each run costs more.'
    run_cli(['inbox', 'show', '1'])
    assert '· p1, answered by comment#2' in out().splitlines()[0]
    with pytest.raises(
        SystemExit, match='comment#2 is a decision, not an escalation: answer it with `piloop inbox reply`'
    ):
        run_cli(['inbox', 'choose', '2', 'A'])


@pytest.mark.usefixtures('api')
def test_submit_queues_the_commit_of_the_checkout_and_returns_before_its_score(
    campaign_path: Path, tmp_path: Path, out, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    with closing(Database(common.settings.database_url, actor=System.DAEMON)) as db:
        campaign = db_campaign(db)
        set_config(db, campaign, evaluator={})
        run_id = running(db, campaign)
        with db.session() as s:
            session = s.scalars(select(AgentSession.id).where(working_on(run_id))).one()
    checkout = worktree(campaign, tmp_path)
    revision = commit(checkout, 'base\na\n')
    agent = launched(tmp_path, f'implementer#{session}')
    monkeypatch.setattr(common, 'settings', Settings(home=tmp_path).model_copy(update=agent))
    monkeypatch.chdir(checkout)
    run_cli(['submit'])
    assert out().strip() == 'candidate#2 is queued: where it stands comes as a [piloop] message', 'no wait'
    run_cli(['submit', revision])
    assert out().strip() == 'candidate#2 is queued: where it stands comes as a [piloop] message', 'not scored yet'
    with closing(Database(f'sqlite:///{tmp_path / "piloop.db"}', actor=System.DAEMON)) as db:
        with db.session() as s:
            candidate = s.get_one(Candidate, run_candidate(db, run_id))
            campaign = s.get_one(Campaign, candidate.campaign_id)
            s.add(Measurement(candidate_id=candidate.id, evaluator_id=campaign.evaluator_id, metrics={'score': 2.0}))
            s.commit()
            campaign_id = campaign.id
        judged(db, campaign_id)  # as the daemon does before it tells where the candidate stands
        with db.session() as s:
            candidate = s.get_one(Candidate, run_candidate(db, run_id))
            campaign = s.get_one(Campaign, candidate.campaign_id)
            record_scored(s, Pool.of(s, campaign, track_of(campaign.config, candidate)), candidate.id)
            s.commit()
    run_cli(['submit', revision])
    assert out().strip() == (
        'candidate#2: score 2 over 1 eval: the best of the score track now, rank 1 of 2; vs parent +1'
    ), 'its own submission again: where it stands, and no submission spent'


def db_campaign(db: Database) -> Campaign:
    with db.session() as s:
        return s.scalars(select(Campaign)).one()


def run_candidate(db: Database, run_id: RunId) -> CandidateId | None:
    with db.session() as s:
        return s.scalar(select(Candidate.id).where(Candidate.run_id == run_id))


@pytest.mark.usefixtures('api')
def test_message_to_numbered_seat(campaign_path: Path, out) -> None:
    run_cli(['init', str(campaign_path)])
    out()
    run_cli(['message', str(campaign_path), 'review this', '--seat', '2'])
    out()
    run_cli(['inbox', 'show', '1'])
    assert '@seat-2 review this' in out()


def test_numbered_orchestrator_executes_the_supplied_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = []
    monkeypatch.setattr('os.execvpe', lambda cmd, argv, env: captured.append((cmd, argv, env)))
    run_cli(['orchestrate', '2', '--', 'agent', '--model', 'test'])
    cmd, argv, env = captured[0]
    assert (cmd, argv) == ('agent', ['agent', '--model', 'test'])
    assert env['PILOOP_SEAT_NUM'] == '2'
    assert env['PILOOP_ACTOR'] == env['PILOOP_INBOX_ID'] == 'orchestrator via service:seat-2'


def test_a_config_toml_that_does_not_load_ends_each_command_with_one_message_and_version_still_answers(
    tmp_path: Path,
) -> None:
    """The command modules load the settings as they import: ``piloop.cli.run`` catches what they raise."""
    (tmp_path / 'config.toml').write_text('[agents\n')
    version = serve_piloop(tmp_path, '--version')
    assert (version.returncode, version.stdout.strip(), version.stderr) == (0, installed(), '')
    for verb in (['status'], ['doctor'], ['serve', '--check']):
        done = serve_piloop(tmp_path, *verb)
        assert done.returncode == 1 and done.stdout == '', verb
        assert re.fullmatch(
            rf'piloop: {re.escape(str(tmp_path / "config.toml"))} is not valid TOML: .+\n', done.stderr
        ), verb
