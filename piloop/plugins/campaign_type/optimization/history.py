"""The campaign history, rendered as markdown for an agent's brief and as tables for ``piloop history``.

The history has four parts:

- The ideas: who proposed each one, its outcome, and its links to other ideas. Their hypotheses and the
  implementers' notes on them are a query away (``ideas_fts``, ``comments``), so the table leaves them out.
- The new bests: the baseline, then each candidate that became the best when it was scored, with its gain over its
  parent, its gain over the best just before it when it was scored and whether that is within the noise (under the
  current evaluator only), its idea,
  its commit, and the tokens that the session that made it used. An agent can run ``git show`` on the commit.
- The starting points: imported references that a run can start from.
- The latest notes, newest first, by id, author, target and first line.

The caller bounds the size: it picks the ideas, the notes and how many of the newest bests it shows. An idea row is
about 250 characters, a note up to about 250, and each new best adds one line of about 200.
"""

import io
from collections.abc import Sequence
from datetime import datetime

from rich import box
from rich.console import Console, Group, RenderableType
from rich.table import Table
from rich.text import Text
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from piloop.campaign.inbox import campaign_of
from piloop.config import CampaignConfig
from piloop.db.models import Campaign, Comment, count
from piloop.db.triggers import DAEMON_ACTOR
from piloop.ids import CommentKind, TargetKind, TargetRef
from piloop.plugins.campaign_type.kit.backlog.ideas import links
from piloop.plugins.campaign_type.kit.backlog.tables import Idea
from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId
from piloop.plugins.campaign_type.kit.candidates.references import references
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.config import Metric
from piloop.plugins.campaign_type.kit.evaluation.ids import EvaluatorId, Measured
from piloop.plugins.campaign_type.kit.evaluation.measure import score, status
from piloop.plugins.campaign_type.kit.evaluation.submissions import ideas_of, submissions_of
from piloop.plugins.campaign_type.kit.pool.pool import baseline, fallback_track, track_of
from piloop.plugins.campaign_type.kit.pool.scored import CandidateScored, new_bests
from piloop.plugins.campaign_type.kit.runs.sessions import session_tokens
from piloop.plugins.campaign_type.kit.runs.tables import Run
from piloop.text import NONE, cell, metric
from piloop.usage import human

FIRST_LINE_CHARS = 200
"""How much of a comment's first line a brief shows. The rest is a query away: ``comment#<id>`` names the row."""
BRIEF_WIDTH = 1000
"""Wide enough that no bounded cell wraps. A wrapped cell breaks the markdown table."""
SHORT_REVISION = 7
"""Enough of a revision to name it: a short commit SHA under ``git``."""


def newest(s: Session, campaign: Campaign, count: int) -> list[Idea]:
    """The campaign's ``count`` newest ideas, oldest first."""
    found = s.scalars(select(Idea).where(Idea.campaign_id == campaign.id).order_by(Idea.id.desc()).limit(count))
    return list(found)[::-1]


def campaign_notes(s: Session, campaign: Campaign, count: int) -> list[Comment]:
    """The ``count`` latest notes of agents on the campaign itself, newest first."""
    return list(
        s.scalars(
            select(Comment)
            .where(Comment.target == TargetRef(TargetKind.CAMPAIGN, campaign.id))
            .where(Comment.kind == CommentKind.NOTE, Comment.author.like('%#%'))
            .order_by(Comment.id.desc())
            .limit(count)
        )
    )


def latest_notes(s: Session, campaign: Campaign, count: int) -> list[Comment]:
    """The ``count`` latest notes on the campaign, its ideas and its runs, newest first.

    They are the agents' notes, which workers write on their idea or their run, and the daemon's, which say how a run
    ended. The orchestrator's and the human's are decisions and digests, which reach the agents as messages.
    """
    return list(
        s.scalars(
            select(Comment)
            .where(campaign_of(Comment.target_kind, Comment.target_id) == campaign.id)
            .where(Comment.kind == CommentKind.NOTE)
            .where(or_(Comment.author.like('%#%'), Comment.author == DAEMON_ACTOR))
            .order_by(Comment.id.desc())
            .limit(count)
        )
    )


def history(
    s: Session,
    campaign: Campaign,
    cfg: CampaignConfig,
    *,
    ideas: Sequence[Idea],
    notes: Sequence[Comment],
    bests: int | None = None,
    chosen: str = '',
) -> str:
    """Render the history as markdown for an agent's brief, with markdown tables and no colour."""
    out = io.StringIO()
    console = Console(file=out, width=BRIEF_WIDTH, color_system=None, force_terminal=False, legacy_windows=False)
    parts = renderables(
        s,
        campaign,
        cfg,
        table_box=box.MARKDOWN,
        heading='### ',
        ideas=ideas,
        notes=notes,
        newest_bests=bests,
        chosen=chosen,
    )
    console.print(Group(*parts))
    text = out.getvalue()
    return '\n'.join(line.rstrip() for line in text.splitlines()).strip() + '\n'


def renderables(
    s: Session,
    campaign: Campaign,
    cfg: CampaignConfig,
    *,
    table_box: box.Box,
    heading: str = '',
    ideas: Sequence[Idea],
    notes: Sequence[Comment],
    newest_bests: int | None = None,
    chosen: str = '',
) -> list[RenderableType]:
    """Build the table of ``ideas``, the new bests, the starting points and ``notes``.

    ``ideas`` are in the order to show. ``chosen`` says how they were picked, in the table's title; empty: the newest.
    The new bests are the ``newest_bests`` newest, and the title counts the rest; None: every one. ``notes``
    are in the order to show, each by its id, its author, its target and its first line.

    The agent brief (``history``, with ``heading='### '``) and ``piloop history`` use the same renderables. The
    ``links`` column shows what holds an idea.
    """
    tracks = cfg.all_tracks
    total = count(s, select(Idea).where(Idea.campaign_id == campaign.id))
    evaluator_id = campaign.evaluator_id
    first = baseline(s, campaign)
    bests = [(s.get_one(Candidate, e.target_id), scored) for e, scored in new_bests(s, campaign)]
    every: list[tuple[Candidate, CandidateScored | None]] = [*([(first, None)] if first is not None else []), *bests]
    kept = every if newest_bests is None else every[len(every) - newest_bests :]
    older = chosen or (f'; {total - len(ideas)} older omitted' if total > len(ideas) else '')
    track_column = ['track'] if cfg.multitrack else []
    on = "its track's primary" if cfg.multitrack else tracks[0].primary.name
    ideas_table = titled_table(
        f'{heading}History: ideas ({len(ideas)} of {total}{older})',
        [
            'id',
            'status',
            *track_column,
            'by',
            'links',
            'prio',
            'title',
            f'best candidate ({on})',
        ],
        table_box,
    )
    for i in ideas:
        ideas_table.add_row(
            str(i.id),
            str(i.status),
            *([i.track] if cfg.multitrack else []),
            i.created_by,
            links(i),
            str(i.priority),
            cell(i.title),
            _outcome(s, i, fallback_track(cfg, i.track).primary, evaluator_id),
        )
    cut = f' (newest {len(kept)} of {len(every)})' if len(kept) < len(every) else ''
    lineage = titled_table(
        f'{heading}History: new bests{cut}',
        [
            'candidate',
            'parent',
            *track_column,
            *(t.primary.name for t in tracks),
            "vs parent (its track's primary)" if cfg.multitrack else 'vs parent',
            'previous best',
            'idea (by)',
            'revision',
            'tokens',
            'summary',
        ],
        table_box,
    )
    for c, scored in kept:
        tokens = session_tokens(s, c)
        track = track_of(cfg, c)
        lineage.add_row(
            f'#{c.id}',
            f'#{c.parent_id}' if c.parent_id else NONE,
            *([track.name] if cfg.multitrack else []),
            *(_value(c, t.primary, evaluator_id) for t in tracks),
            _delta(c, track.primary, evaluator_id),
            _previous(scored, evaluator_id),
            f'idea#{c.idea.id} ({c.idea.created_by})' if c.idea is not None else NONE,
            c.revision[:SHORT_REVISION],
            human(tokens) if tokens is not None else NONE,
            cell(c.summary or NONE),
        )
    title = Text(f'{heading}History: latest notes (newest first)', style='bold')
    bodies = [comment_line(c, f'{c.author} on {c.target}') for c in notes]
    starts = _starting_points(s, campaign, cfg, table_box, heading)
    return [ideas_table, Text(), lineage, Text(), *starts, title, *bodies]


def _starting_points(
    s: Session, campaign: Campaign, cfg: CampaignConfig, table_box: box.Box, heading: str
) -> list[RenderableType]:
    """List the imported references whose changes a worker can take, with their deciding metrics."""
    found = references(s, campaign)
    if not found:
        return []
    deciding = [*(t.primary for t in cfg.all_tracks), *cfg.guardrails]
    table = titled_table(
        f'{heading}History: starting points (start a run from one with --base)',
        ['candidate', 'revision', *(m.name for m in deciding), 'summary'],
        table_box,
    )
    evaluator_id = campaign.evaluator_id
    for c in found:
        table.add_row(
            f'#{c.id}',
            c.revision[:SHORT_REVISION],
            *(_value(c, m, evaluator_id) for m in deciding),
            cell(c.summary or NONE),
        )
    return [table, Text()]


def titled_table(title: str, columns: list[str], table_box: box.Box) -> Table:
    """Make a table with a left-aligned title whose cells fold on a narrow terminal.

    The title never wraps to the width of the table. On a narrow table, a wrapped title splits a markdown heading over
    two lines.
    """
    heading = Text(title, no_wrap=True, overflow='ignore')
    table = Table(*columns, title=heading, title_justify='left', title_style='bold', box=table_box)
    for column in table.columns:
        column.overflow = 'fold'
    return table


def text_row(table: Table, *cells: str, style: str | None = None) -> None:
    """Add a row of plain-text cells, so that text such as ``[wip]`` in a title is not read as Rich markup."""
    table.add_row(*map(Text, cells), style=style)


def comment_line(c: Comment, head: str) -> Text:
    """One line for a comment in a brief: ``- comment#<id> <head>: <first line>``, and how many lines it leaves out."""
    lines = c.body.strip().splitlines() or [NONE]
    more = f' (+{len(lines) - 1} lines)' if len(lines) > 1 else ''
    return Text(f'- comment#{c.id} {head}: {cell(lines[0], FIRST_LINE_CHARS)}{more}')


def _value(c: Candidate, primary: Metric, evaluator_id: EvaluatorId | None) -> str:
    """Format the score as a short number, or ``—`` if the current evaluator did not measure the candidate."""
    value = score(c, evaluator_id, primary)
    return NONE if value is None else metric(value)


def _delta(c: Candidate, primary: Metric, evaluator_id: EvaluatorId | None) -> str:
    """Format the signed gain of the primary metric over the parent, or ``—`` without a parent or a score."""
    value = score(c, evaluator_id, primary)
    base = score(c.parent, evaluator_id, primary) if c.parent is not None else None
    return NONE if value is None or base is None else f'{value - base:+g}'


def _previous(scored: CandidateScored | None, evaluator_id: EvaluatorId | None) -> str:
    """Format the gain over the best that the candidate replaced when it was scored, and whether it is within the noise.

    The other columns are the current evaluator's, so is this one: ``—`` for a score under another evaluator. ``—``
    too for the baseline, and for a score that does not say: one from before piloop recorded it, or of a campaign type
    that does not.
    """
    if scored is None or scored.previous_best is None or scored.previous_delta is None:
        return NONE
    if scored.evaluator is None or scored.evaluator != evaluator_id:
        return NONE
    noise = {True: ' (within noise)', False: '', None: ' (noise unknown)'}[scored.previous_within]
    return f'{scored.previous_delta:+g} vs #{scored.previous_best}{noise}'


def _outcome(s: Session, idea: Idea, primary: Metric, evaluator_id: EvaluatorId | None) -> str:
    """Format the best candidate of the idea with its origin and its delta against the run base."""
    produced = _produced(s, idea)
    if not produced:
        return NONE
    best: tuple[float, Candidate, int] | None = None
    for c, run in produced:
        value = score(c, evaluator_id, primary)
        if value is not None and (best is None or primary.better(value, best[0])):
            best = (value, c, run.base_candidate_id)
    if best is None:  # Every commit crashed in measurement or was skipped (not submitted).
        c, _ = produced[-1]
        now = status(c, evaluator_id)
        where = now.climb()
        crashed = now.state is Measured.CRASHED
        return f'{"crash" if crashed else c.origin}{f", {where}" if where else ""} (candidate#{c.id})'
    value, c, base_id = best
    base = score(s.get_one(Candidate, base_id), evaluator_id, primary)
    delta = f' ({value - base:+g} vs candidate#{base_id})' if base is not None else ''
    return f'{metric(value)}{delta} (candidate#{c.id})'


def _produced(s: Session, idea: Idea) -> list[tuple[Candidate, Run]]:
    """Each candidate for ``idea``, oldest outcome first, with the run against whose base it counts.

    A candidate submitted for the idea counts against the run that submitted it first, whichever run made it, and comes
    at its latest submission. A version that a run of the idea's claims kept for it, and that no run submitted for a
    claim, counts against that run, and comes when it was made.
    """
    outcomes: dict[CandidateId, tuple[datetime, Candidate, Run]] = {}
    for sent in submissions_of(s, ideas=[idea.id]):  # oldest first
        _, made, run = outcomes.get(sent.candidate_id) or (
            None,
            s.get_one(Candidate, sent.candidate_id),
            s.get_one(Run, sent.run_id),
        )
        outcomes[sent.candidate_id] = (sent.submitted_at, made, run)
    kept = [(c, claim.run) for claim in idea.claims for c in claim.run.candidates if c.id not in outcomes]
    unsent = {c for c, ideas in ideas_of(s, {c.id for c, _ in kept}).items() if idea.id in ideas}
    for c, run in kept:
        if c.id in unsent:
            outcomes.setdefault(c.id, (c.created_at, c, run))
    return [(c, run) for _, c, run in sorted(outcomes.values(), key=lambda o: (o[0], o[1].id))]
