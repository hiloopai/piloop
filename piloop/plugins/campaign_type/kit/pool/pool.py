"""The pool: every scored candidate of a campaign, and the best of each track, read from the measurements.

A candidate enters the pool with its first evaluation. It is **confirmed** once it has ``[evaluator] noise_runs``
successful evaluations of the full panel (one with a deterministic evaluator). It is **ready** once it is confirmed,
not excluded, and, with a sealed split, once the split answered it. The **best** of a track is a fold over the ready
candidates, in the order in which they became ready, from the baseline: a candidate whose mean of the track's primary
beats the best so far, or any candidate when the rule asks ``Ask.EVERY``, replaces it when the best rule keeps it
(``Pool.fold``). It is a query of the measurements and of the rule's stored answers (``Judgement``): nothing stores the
best.
"""

import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from functools import cached_property
from math import sqrt
from statistics import fmean, stdev
from typing import assert_never

from sqlalchemy import Select, and_, func, select
from sqlalchemy.orm import Session

from piloop.config import CampaignConfig
from piloop.db.models import Campaign
from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId, Origin
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.config import Metric, Track
from piloop.plugins.campaign_type.kit.evaluation.ids import (
    EvaluatorId,
    Measured,
    MeasurementId,
    Reading,
    RungName,
    TrackName,
)
from piloop.plugins.campaign_type.kit.evaluation.measure import (
    Split,
    Status,
    derive,
    means,
    ratios,
    sealed_of,
    split_of,
    status,
)
from piloop.plugins.campaign_type.kit.evaluation.tables import Cancel, Evaluator, Measurement, read
from piloop.plugins.campaign_type.kit.pool.best_rule.baseline import Baseline
from piloop.plugins.campaign_type.kit.pool.best_rule.contract import BEST_RULES, Ask, BestRule, Criterion
from piloop.plugins.campaign_type.kit.pool.tables import Answer, Judgement
from piloop.plugins.metric import MetricRole, number

UNSCORED = frozenset({Origin.RECOVERED, Origin.SKIPPED})
"""The origins of the candidates that never enter the pool: the daemon does not measure them."""
WITHIN = 2
"""How many standard deviations of a difference a delta must exceed to be more than noise, in what a worker hears."""


@dataclass(frozen=True)
class Ids:
    """The ids of one candidate's measurements under one evaluator and its sealed split, oldest first."""

    scored: tuple[MeasurementId, ...] = ()
    """Its evaluations of the full panel that scored: the ``confirm``-th confirmed it."""
    samples: tuple[MeasurementId, ...] = ()
    """Its successful evaluations, every rung included."""
    sealed: tuple[MeasurementId, ...] = ()
    """Its successful evaluations by the sealed split."""
    seal: MeasurementId | None = None
    """The sealed split's first answer, a score or a crash, or None."""
    content: tuple[str, ...] = ()
    """What each of ``samples``, then of ``sealed``, says: its id, metrics, rung and per-unit results. A correction of a
    row by hand (``piloop sql``) changes it, so the case is asked again."""


@dataclass(frozen=True)
class Entry:
    """One candidate of the pool under one evaluator, as read from its measurements."""

    id: CandidateId
    parent: CandidateId | None
    origin: Origin
    excluded: str | None
    """Why someone excluded it (``piloop candidate exclude``), or None."""
    status: Status
    """What the evaluator measured of it."""
    means: dict[str, float]
    """The mean of each metric over the evaluations that scored (``Status.scores``), ratios included."""
    samples: dict[str, list[float]]
    """Each metric's value in each evaluation that scored."""
    seal: Status
    """What the sealed split measured of it: nothing without one."""
    sealed: float | None
    """Its score on the sealed split, or None."""
    ids: Ids = field(default_factory=lambda: Ids())
    """The ids of its measurements: what names its side of a case, and when it became ready."""

    @property
    def name(self) -> str:
        return f'candidate#{self.id}'


def criterion(m: Metric) -> Criterion:
    """Return what a best rule reads of a metric of ``piloop.toml``."""
    track = m.track_name if m.role is MetricRole.PRIMARY else None
    return Criterion(m.name, m.direction, m.margin, m.floor, m.fraction, m.role, track)


def best_rule(cfg: CampaignConfig) -> BestRule:
    """Return the campaign's best rule: ``[plugins.best_rule]``, else ``baseline``."""
    return BEST_RULES.selected(cfg.plugins)


def confirm_runs(s: Session, campaign: Campaign, evaluator_id: EvaluatorId | None) -> int:
    """How many successful evaluations confirm a candidate: ``[evaluator] noise_runs``, or 1 when they would agree.

    They agree when ``noise_runs`` is below 2, or when the baseline's evaluations agree on each track's primary: such
    an evaluator gives one score per version, so a second evaluation shows nothing.
    """
    runs = campaign.config.evaluator.noise_runs
    return 1 if runs < 2 or deterministic(s, campaign, evaluator_id) else runs


def deterministic(s: Session, campaign: Campaign, evaluator_id: EvaluatorId | None) -> bool:
    """Whether the baseline has at least two successful evaluations under ``evaluator_id``, all equal on each primary.

    A ratio primary is the ratio of each evaluation's parts.
    """
    first = baseline(s, campaign)
    if first is None:
        return False
    found = ratios(s.get(Evaluator, evaluator_id) if evaluator_id is not None else None)
    rows = [derive(values, found) for values in status(first, evaluator_id).scores]
    return len(rows) >= 2 and all(
        len({row.get(t.primary.name) for row in rows}) == 1 for t in campaign.config.all_tracks
    )


def baseline(s: Session, campaign: Campaign) -> Candidate | None:
    """Return the campaign's first candidate: the repo's HEAD when the campaign was registered.

    None before it has one: a campaign added by hand, with SQL.
    """
    first = select(Candidate).where(Candidate.campaign_id == campaign.id).order_by(Candidate.id).limit(1)
    return s.scalars(first).first()


def track_of(cfg: CampaignConfig, candidate: Candidate) -> Track:
    """Return the track of the candidate's idea, its run's claim that it was made for: the track it is scored on.

    A candidate without one, such as the baseline or a reference, gets the first track (``fallback_track``).
    """
    return fallback_track(cfg, candidate.idea.track if candidate.idea is not None else None)


def fallback_track(cfg: CampaignConfig, name: TrackName | None) -> Track:
    """Return the track called ``name``, else the first track. An idea can name a track that ``piloop.toml`` removed."""
    return next((t for t in cfg.all_tracks if t.name == name), cfg.all_tracks[0])


@dataclass(frozen=True)
class Standing:
    """Where one candidate stands in the pool of its track: what its run's worker hears, and what the views show."""

    candidate: CandidateId
    track: TrackName
    metric: str
    """The track's primary."""
    mean: float | None
    """Its mean of the primary, or None without an evaluation that scored."""
    status: Status
    confirmed: bool
    refused: str | None
    """Why the best rule refuses it, when it is confirmed and the rule decides on it (``Pool.contends``), or None."""
    excluded: str | None
    best: CandidateId | None
    """The best of the track, or None before the campaign has a baseline."""
    rank: int | None
    """Its place among those that may be best, best first, or None when it may not be."""
    of: int
    """How many may be best."""
    vs_parent: float | None
    vs_line: float | None
    """The gain over the best of its line, the candidates on its chain of parents, when that is not its parent, the best
    or ``previous``."""
    vs_best: float | None
    sigma: float | None
    """The standard deviation of the best's own evaluations of the primary, or None with fewer than two."""
    sealed: float | None
    within: tuple[str, ...] = ()
    """The deltas of ``vs_parent``, ``vs_line``, ``vs_best`` and ``vs_previous`` that are within the noise, by name."""
    parent: CandidateId | None = None
    """Its parent."""
    previous: CandidateId | None = None
    """When its scoring made it the best: the best that it replaced then (``best_before``), on its track and under the
    same evaluator. None otherwise, and when the caller does not say."""
    vs_previous: float | None = None
    """The gain over ``previous``."""
    previous_within: bool | None = None
    """Whether ``vs_previous`` is within the noise (``Pool.within``), or None when the noise is unknown
    (``Pool.noise``)."""

    def told(self) -> str:
        """What its run's worker hears, after ``candidate#<id> (<revision>):``."""
        if self.mean is None:  # a score without the primary is none
            match self.status.state:
                case Measured.STOPPED:
                    return f'stopped at a rung of the ladder: {self.status.stopped}'
                case Measured.CRASHED:
                    return 'crash: no evaluation succeeded'
                case Measured.CANCELLED:
                    return 'cancelled: not scored'
                case _:
                    return 'not scored'
        evals = f'{self.status.scored} eval' + ('s' if self.status.scored != 1 else '')
        head = f'{self.metric} {number(self.mean)} over {evals}'
        if self.best == self.candidate:
            return f'{head}: the best of the {self.track} track now, rank 1 of {self.of}{self._deltas(best=False)}'
        if self.excluded is not None:
            return f'{head}: excluded ({self.excluded}){self._deltas()}'
        if self.refused is not None:
            return f'{head}: it may not be best: {self.refused}{self._deltas()}'
        if self.rank is not None:
            return f'{head}: rank {self.rank} of {self.of}{self._deltas()}'
        return f'{head}{self._deltas()}'

    def _deltas(self, *, best: bool = True) -> str:
        parts = [
            f'{label} {number(value, signed=True)}{self._noise(key)}'
            for key, label, value in (
                ('vs_parent', 'vs parent', self.vs_parent),
                ('vs_line', "vs your line's best", self.vs_line),
                ('vs_best', f'vs best candidate#{self.best}', self.vs_best if best else None),
                ('vs_previous', f'vs previous best candidate#{self.previous}', self._vs_previous()),
            )
            if value is not None
        ]
        sigma = f' (σ {number(self.sigma)})' if self.sigma is not None and self.sigma > 0 else ''
        return ('; ' + ', '.join(parts) + sigma) if parts else ''

    def _noise(self, key: str) -> str:
        if key in self.within:
            return ' (within noise)'
        return ' (noise unknown)' if key == 'vs_previous' and self.previous_within is None else ''

    def _vs_previous(self) -> float | None:
        """The gain over the best that it replaced, when that is not its parent: ``vs parent`` gives that one."""
        return self.vs_previous if self.previous is not None and self.previous != self.parent else None


@dataclass(frozen=True)
class Step:
    """One step of the fold that needs the best rule: may ``candidate`` replace ``incumbent``, under ``key``."""

    candidate: CandidateId
    incumbent: CandidateId
    key: str
    """Names the case (``Pool.key``)."""


@dataclass(frozen=True)
class Fold:
    """The best of a track, and what the best rule said on the way to it (``Pool.fold``)."""

    best: CandidateId | None
    """None before the campaign has a baseline."""
    refused: dict[CandidateId, str]
    """The candidates that the rule refused on the way, with its reasons."""
    waiting: Step | None = None
    """The step where the fold stops: the rule has not answered it. None when the fold reached the end."""
    error: str | None = None
    """Why the rule could not answer ``waiting`` (``Answer.UNANSWERED``), or None while nobody asked it yet."""
    kept: frozenset[CandidateId] = frozenset()
    """The candidates that the rule kept on the way: each was the best for a step of the fold."""


@dataclass(frozen=True)
class Pool:
    """The pool of one track under one evaluator: each scored candidate, the baseline, and the rule that judges them."""

    track: Track
    cfg: CampaignConfig
    entries: dict[CandidateId, Entry]
    baseline: CandidateId | None
    confirm: int
    rule: BestRule
    sealed: bool
    evaluator: EvaluatorId | None = None
    answers: dict[tuple[CandidateId, str], tuple[Answer, str | None]] = field(default_factory=dict)
    """The rule's stored answers under ``evaluator``, by candidate and key (``Judgement``)."""

    @classmethod
    def of(
        cls,
        s: Session,
        campaign: Campaign,
        track: Track,
        evaluator_id: EvaluatorId | None = None,
        *,
        as_of: tuple[CandidateId, MeasurementId | None] | None = None,
    ) -> Pool:
        """Return the pool of ``track``, under ``evaluator_id``, by default the campaign's current evaluator.

        With ``as_of``, a candidate and a measurement id, it reads that candidate's measurements up to that id only, or
        none of them with None: the pool as it stood before the candidate's later measurements, every other candidate
        as it stands now. It reads columns, not rows: a campaign can have thousands of candidates.
        """
        cfg = campaign.config
        ev = campaign.evaluator_id if evaluator_id is None else evaluator_id
        hidden = sealed_of(s, campaign, cfg)
        first = baseline(s, campaign)
        found = ratios(s.get(Evaluator, ev) if ev is not None else None)
        rows = s.execute(
            select(Candidate.id, Candidate.parent_id, Candidate.origin, Candidate.excluded_reason).where(
                Candidate.campaign_id == campaign.id, Candidate.origin.not_in(UNSCORED)
            )
        ).all()
        ours = select(Candidate.id).where(Candidate.campaign_id == campaign.id)
        visible = _statuses(s, ours, ev, as_of)
        split = _statuses(s, ours, hidden.id, as_of) if hidden is not None else {}
        name, none = cfg.all_tracks[0].primary.name, (Status(), ())
        entries = {
            c: Entry(
                id=c,
                parent=parent,
                origin=origin,
                excluded=excluded,
                status=(mine := (shown := visible.get(c, none))[0]),
                means=derive(means(mine.scores), found),
                samples=_samples(mine.scores),
                seal=(seal := (hid := split.get(c, none))[0]),
                # the sealed command reports the score, or its result is refused
                sealed=fmean(v[name] for v in seal.scores) if seal.scores else None,
                ids=Ids(
                    scored=tuple(i for i, reading, _ in shown[1] if reading is Reading.SCORE),
                    samples=tuple(i for i, reading, _ in shown[1] if reading is not Reading.CRASH),
                    sealed=tuple(i for i, reading, _ in hid[1] if reading is not Reading.CRASH),
                    seal=next((i for i, _, _ in hid[1]), None),
                    content=tuple(said for _, reading, said in (*shown[1], *hid[1]) if reading is not Reading.CRASH),
                ),
            )
            for c, parent, origin, excluded in rows
        }
        stored = select(Judgement.candidate_id, Judgement.key, Judgement.answer, Judgement.reason).where(
            Judgement.evaluator_id == ev, Judgement.candidate_id.in_(ours)
        )
        return cls(
            track=track,
            cfg=cfg,
            entries=entries,
            baseline=first.id if first is not None else None,
            confirm=confirm_runs(s, campaign, ev),
            rule=best_rule(cfg),
            sealed=cfg.evaluator.sealed is not None,
            evaluator=ev,
            answers={(c, key): (answer, reason) for c, key, answer, reason in s.execute(stored)},
        )

    @property
    def primary(self) -> Metric:
        return self.track.primary

    def mean(self, c: CandidateId | None) -> float | None:
        """The mean of the primary of ``c``, or None."""
        return None if c is None or c not in self.entries else self.entries[c].means.get(self.primary.name)

    def confirmed(self, c: CandidateId) -> bool:
        """Whether ``c`` has the evaluations that confirm it."""
        return self.entries[c].status.scored >= self.confirm

    def refusal(self, c: CandidateId) -> str | None:
        """Why ``c`` may not be best, or None. The baseline may always be best.

        A ready candidate has a reason only when the fold reached it: the best rule refused it, has not judged it
        yet, or failed.
        """
        entry = self.entries[c]
        if c == self.baseline:
            return None
        if entry.excluded is not None:
            return f'excluded: {entry.excluded}'
        if self.mean(c) is None:
            return 'no successful evaluation'
        if not self.confirmed(c):
            return f'{entry.status.scored} of the {self.confirm} evaluations that confirm it'
        if self.sealed and not entry.seal.settled:
            return 'the sealed split has not scored it yet'
        fold = self.fold
        if c in fold.refused:
            return fold.refused[c]
        if fold.waiting is not None and fold.waiting.candidate == c:
            return (
                'the best rule has not judged it yet' if fold.error is None else f'the best rule failed: {fold.error}'
            )
        return None

    def criteria(self) -> tuple[Criterion, tuple[Criterion, ...], Criterion | None, tuple[Criterion, ...]]:
        """What a case says of the metrics: the primary, the guardrails, the sealed split's metric, and every metric."""
        sealed = criterion(self.cfg.all_tracks[0].primary) if self.sealed else None
        everything = tuple(map(criterion, self.cfg.metrics))
        return criterion(self.primary), tuple(map(criterion, self.track.guardrails)), sealed, everything

    def ready(self) -> list[CandidateId]:
        """The ready candidates, in the order in which they became ready: by the id of the measurement that made it.

        That is the evaluation that confirmed it, or the sealed split's first answer when that came later. Measurement
        ids only grow, so a new candidate goes at the end.
        """
        place: dict[CandidateId, MeasurementId] = {}
        for c, entry in self.entries.items():
            if c == self.baseline or entry.excluded is not None or self.mean(c) is None or not self.confirmed(c):
                continue
            if self.sealed and not entry.seal.settled:
                continue
            at = entry.ids.scored[self.confirm - 1]
            place[c] = max(at, entry.ids.seal) if entry.ids.seal is not None else at
        return sorted(place, key=lambda c: (place[c], c))

    def key(self, c: CandidateId, incumbent: CandidateId) -> str:
        """Name the case of ``c`` against ``incumbent``: a hash of the rule's table, the metrics, and each side.

        A side is its candidate, its parent and the ids of its measurements, which never change: the case that it names
        is always the same. A remeasure, an exclusion that moves the incumbent, or another table makes a new key.
        """
        parent = self.entries[c].parent
        sides = {
            'candidate': c,
            'incumbent': incumbent,
            'baseline': self.baseline,
            'parent': parent if parent in self.entries else None,
        }
        primary, guardrails, sealed, everything = self.criteria()
        case = {
            'track': self.track.name,
            'metrics': [asdict(m) for m in (primary, *guardrails, *everything)],
            'sealed': asdict(sealed) if sealed is not None else None,
            'sides': {role: self._side(x) for role, x in sides.items()},
        }
        rule = [type(self.rule).__module__, type(self.rule).__qualname__, self.rule.model_dump(mode='json')]
        text = json.dumps({'rule': rule, 'case': case}, sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()

    def _side(self, c: CandidateId | None) -> list[object] | None:
        if c is None:
            return None
        entry = self.entries[c]
        return [c, entry.parent, list(entry.ids.samples), list(entry.ids.sealed), list(entry.ids.content)]

    @cached_property
    def fold(self) -> Fold:
        """Walk the ready candidates in order from the baseline: each that the rule decides on asks it (``_asked``).

        A ``keep`` makes the candidate the best, and a ``refuse`` passes over it. The fold stops at a step that the rule
        has not answered: the candidates after it wait. For a rule that does not read the incumbent, such as
        ``baseline``, the best is the best mean among those that it keeps.
        """
        best: CandidateId | None = self.baseline
        refused: dict[CandidateId, str] = {}
        kept: set[CandidateId] = set()
        for c in self.ready():
            if not self._asked(c, best):
                continue
            assert best is not None  # a ready candidate's campaign has a baseline
            step = Step(c, best, self.key(c, best))
            if (found := self.answers.get((c, step.key))) is None:
                return Fold(best, refused, step, kept=frozenset(kept))
            answer, reason = found
            match answer:
                case Answer.KEEP:
                    best = c
                    kept.add(c)
                case Answer.REFUSE:
                    refused[c] = reason or 'refused'
                case Answer.UNANSWERED:
                    return Fold(best, refused, step, reason or 'no error', frozenset(kept))
                case never:
                    assert_never(never)
        return Fold(best, refused, kept=frozenset(kept))

    def _asked(self, c: CandidateId, best: CandidateId | None) -> bool:
        """Whether the rule decides if ``c``, which has a mean, may replace ``best``.

        Always when the rule asks ``Ask.EVERY``, else when the mean of ``c`` strictly beats the best's: on a tie the
        best stays.
        """
        match self.rule.asks():
            case Ask.EVERY:
                return True
            case Ask.BETTER:
                mine, theirs = self.mean(c), self.mean(best)
                assert mine is not None  # the caller checked
                return theirs is None or self.primary.direction.better(mine, theirs)
            case never:
                assert_never(never)

    @cached_property
    def ranked(self) -> list[CandidateId]:
        """Those that may be best and have a mean: the best first, then by mean; the older first on a tie."""
        direction = self.primary.direction
        may = [c for c in self.entries if self.mean(c) is not None and self.refusal(c) is None]
        ordered = sorted(may)
        ordered.sort(key=lambda c: self.mean(c) or 0.0, reverse=direction.better(1.0, 0.0))
        best = self.best()
        ordered.sort(key=lambda c: c != best)
        return ordered

    def ranked_all(self) -> list[CandidateId]:
        """Every candidate with a mean, best first, whether it may be best or not; the older first on a tie."""
        ordered = sorted(c for c in self.entries if self.mean(c) is not None)
        ordered.sort(key=lambda c: self.mean(c) or 0.0, reverse=self.primary.direction.better(1.0, 0.0))
        return ordered

    def best(self) -> CandidateId | None:
        """The best: the result of the ``fold``, or None before the campaign has a baseline."""
        return self.fold.best

    def line(self, c: CandidateId) -> Iterator[CandidateId]:
        """The candidates on the chain of parents of ``c``, its parent first."""
        seen = {c}
        at = self.entries[c].parent if c in self.entries else None
        while at is not None and at in self.entries and at not in seen:
            seen.add(at)
            yield at
            at = self.entries[at].parent

    def line_best(self, c: CandidateId) -> CandidateId | None:
        """The best of the line of ``c``: the first of ``ranked`` on its chain of parents, or None."""
        mine = set(self.line(c))
        return next((r for r in self.ranked if r in mine), None)

    def confirm_due(self, c: CandidateId) -> bool:
        """Whether ``c`` is to be confirmed: the rule is to decide on it (``contends``), and it needs more evaluations.

        It needs none once it is confirmed, once its crashes reach the count, or once someone cancelled its evaluation
        (``Status.needs``). Until then piloop evaluates it.
        """
        return self.contends(c) and self.entries[c].status.needs(self.confirm) > 0

    def seal_due(self, c: CandidateId) -> bool:
        """Whether the sealed split is to score ``c``: there is one, it has not, and ``c`` is the baseline or contends.

        The baseline is due from the start: the best rule compares every candidate with it there. A crash of the sealed
        command is the split's answer too, and a cancel stands (``Status.settled``): only a new sealed command, or an
        ask, runs it again. A confirmed candidate is due too, so a new sealed command scores the one that would be best.
        """
        return self.sealed and not self.entries[c].seal.settled and (c == self.baseline or self.contends(c))

    def contends(self, c: CandidateId) -> bool:
        """Whether the rule is to decide if ``c`` may replace the best (``_asked``).

        ``c`` has a mean, and is not excluded, the baseline or the best.
        """
        best = self.best()
        if self.mean(c) is None or self.entries[c].excluded is not None or c in (self.baseline, best):
            return False
        return self._asked(c, best)

    def sigma(self) -> float | None:
        """The standard deviation of the best's evaluations of the primary: 0 for an evaluator whose runs agree."""
        return 0.0 if self.confirm == 1 else self._spread()

    def _spread(self) -> float | None:
        """The standard deviation of the best's evaluations of the primary, or None with fewer than two."""
        best = self.best()
        values = (
            [] if best is None or best not in self.entries else self.entries[best].samples.get(self.primary.name, [])
        )
        return stdev(values) if len(values) >= 2 else None

    def noise(self) -> float | None:
        """The noise that a gain of the best is judged against (``within``): ``sigma``, or None when it is unknown.

        ``sigma`` is 0 when one evaluation confirms. That is known only when the baseline's evaluations agree
        (``confirm_runs``): with ``[evaluator] noise_runs`` below 2 it is the spread of the best's own evaluations, and
        None without two.
        """
        if self.confirm == 1 and self.cfg.evaluator.noise_runs < 2:
            return self._spread()
        return self.sigma()

    def within(self, c: CandidateId, other: CandidateId | None, sigma: float | None) -> bool | None:
        """Whether the gain of ``c`` over ``other`` is within ``WITHIN`` standard deviations of their difference.

        ``sigma`` is the noise of one evaluation. None when either has no mean, or the noise is unknown.
        """
        gain = self.gain(c, other)
        if gain is None or sigma is None or other is None:
            return None
        return abs(gain) <= WITHIN * sigma * sqrt(1 / max(self._n(c), 1) + 1 / max(self._n(other), 1))

    def gain(self, c: CandidateId, other: CandidateId | None) -> float | None:
        """How much better the primary of ``c`` is than ``other``'s: positive when better."""
        mine, theirs = self.mean(c), self.mean(other)
        if mine is None or theirs is None or other == c:
            return None
        return self.primary.direction.gain(mine, theirs)

    def standing(self, c: CandidateId, replaced: CandidateId | None = None) -> Standing:
        """Where ``c`` stands. ``c`` must be in the pool.

        ``replaced`` is the best before ``c`` was scored (``best_before``): when ``c`` is the best now and was not, its
        gain over it is ``vs_previous``.
        """
        entry, best, ranked = self.entries[c], self.best(), self.ranked
        previous = replaced if c == best and replaced != c else None
        line, sigma = self.line_best(c), self.sigma()
        line = None if line in (best, entry.parent, previous) else line  # another delta gives its gain
        deltas = {'vs_parent': entry.parent, 'vs_line': line, 'vs_best': best}
        within = tuple(key for key, other in deltas.items() if self.within(c, other, sigma))
        previous_within = self.within(c, previous, self.noise())
        confirmed = self.confirmed(c)
        return Standing(
            candidate=c,
            track=self.track.name,
            metric=self.primary.name,
            mean=self.mean(c),
            status=entry.status,
            confirmed=confirmed,
            refused=self.refusal(c) if self._would_be_best(c) else None,
            excluded=entry.excluded,
            best=best,
            rank=ranked.index(c) + 1 if c in ranked else (1 if c == best else None),
            of=max(len(ranked), 1),
            vs_parent=self.gain(c, entry.parent),
            vs_line=self.gain(c, line),
            vs_best=self.gain(c, best),
            sigma=sigma,
            sealed=entry.sealed if confirmed else None,
            within=(*within, 'vs_previous') if previous_within else within,
            parent=entry.parent,
            previous=previous,
            vs_previous=self.gain(c, previous),
            previous_within=previous_within,
        )

    def startable(self, c: CandidateId) -> bool:
        """Whether a run may start from ``c`` without anyone naming it: a branch policy may pick it.

        ``ranked`` holds every candidate that nothing refused yet, and the rule asks ``Ask.BETTER`` only about one that
        beats the best: one that does not was never judged, and may break a guardrail. So ``c`` must be one that the
        rule kept in the fold, under the current evaluator and table. Or the rule is the built-in ``baseline`` with
        nothing to refuse on: no guardrail, no floor on the primary and no sealed split. piloop asks no rule here.
        """
        if c in self.fold.kept:
            return True
        primary, guardrails, sealed, _ = self.criteria()
        return type(self.rule) is Baseline and not guardrails and primary.floor is None and sealed is None

    def _would_be_best(self, c: CandidateId) -> bool:
        """Whether ``c`` contends and is confirmed: only the best rule keeps it from the best."""
        return self.contends(c) and self.confirmed(c)

    def _n(self, c: CandidateId) -> int:
        return self.entries[c].status.scored if c in self.entries else 0

    def worth_branching(self, k: int = 3, *, unasked: bool = False) -> list[CandidateId]:
        """The best, then the ``k`` best of ``ranked`` on other lines than the best's, one per line.

        Two candidates share a line when one is an ancestor of the other. With ``unasked``, only those that a run may
        start from without anyone naming them (``startable``): what a branch policy is offered.
        """
        best = self.best()
        if best is None:
            return []
        taken = [best]
        for c in self.ranked:
            if len(taken) > k:
                break
            if unasked and not self.startable(c):
                continue
            mine = {c, *self.line(c)}
            if not any(t in mine or c in set(self.line(t)) for t in taken):
                taken.append(c)
        return taken


type _Read = tuple[MeasurementId, Reading, str]
"""A measurement's id, its reading, and what it says, as JSON (``Ids.content``)."""


def _statuses(
    s: Session,
    ours: Select[CandidateId],
    evaluator_id: EvaluatorId | None,
    as_of: tuple[CandidateId, MeasurementId | None] | None = None,
) -> dict[CandidateId, tuple[Status, tuple[_Read, ...]]]:
    """The ``Status`` under ``evaluator_id`` of each candidate of ``ours`` that it measured or that a cancel holds.

    With it, the id and the reading of each of its measurements, oldest first. ``as_of`` leaves out one candidate's
    measurements after an id (``Pool.of``).
    """
    rows: dict[CandidateId, list[tuple[dict[str, float], str | None, RungName | None, str | None]]] = {}
    reads: dict[CandidateId, list[_Read]] = {}
    evaluated = (
        select(
            Measurement.candidate_id,
            Measurement.id,
            Measurement.metrics,
            Measurement.error,
            Measurement.rung,
            Measurement.stopped,
            Measurement.units,
        )
        .where(Measurement.candidate_id.in_(ours), Measurement.evaluator_id == evaluator_id)
        .order_by(Measurement.id)
    )
    if as_of is not None:
        candidate, upto = as_of
        later = Measurement.candidate_id == candidate
        evaluated = evaluated.where(~(later if upto is None else and_(later, Measurement.id > upto)))
    for c, i, values, error, rung, stopped, units in s.execute(evaluated):
        rows.setdefault(c, []).append((values, error, rung, stopped))
        said = json.dumps([i, values, rung, str(units) if units is not None else None], sort_keys=True)
        reads.setdefault(c, []).append((i, read(error, rung, stopped), said))
    held = select(Cancel.candidate_id).where(Cancel.candidate_id.in_(ours), Cancel.evaluator_id == evaluator_id)
    cancelled = set(s.scalars(held))
    return {
        c: (Status.of(rows.get(c, ()), cancelled=c in cancelled), tuple(reads.get(c, ())))
        for c in rows.keys() | cancelled
    }


def _samples(rows: Sequence[dict[str, float]]) -> dict[str, list[float]]:
    found: dict[str, list[float]] = {}
    for row in rows:
        for name, value in row.items():
            found.setdefault(name, []).append(value)
    return found


def best_of(s: Session, campaign: Campaign, track: Track | None = None) -> Candidate | None:
    """Return the best of ``track``, by default the first track, or None before the campaign has a baseline.

    Right after an evaluator change, while the current one has scored nothing but the baseline, the best of the first
    track is the one before the change (``carried``): the best stays where it was until the new scores say otherwise.
    """
    pool = Pool.of(s, campaign, track or campaign.config.all_tracks[0])
    found = pool.best()
    before = carried(s, campaign) if track is None and found == pool.baseline else None
    if before is not None and pool.mean(before.id) is None:
        return before
    return s.get_one(Candidate, found) if found is not None else None


def last_measured(s: Session, c: CandidateId) -> MeasurementId | None:
    """The id of the newest measurement of ``c``, under any evaluator, or None: where a scoring of it starts."""
    return s.scalar(select(func.max(Measurement.id)).where(Measurement.candidate_id == c))


def best_before(
    s: Session, campaign: Campaign, pool: Pool, c: CandidateId, upto: MeasurementId | None
) -> CandidateId | None:
    """The best of ``pool``'s track before the measurements of ``c`` after ``upto`` (``last_measured``), or None.

    It is the pool under ``pool``'s evaluator with those measurements left out, and every other candidate as it stands
    now: the best that a scoring of ``c`` replaced, when ``c`` is the best after it. On the first track, the best
    carried over an evaluator change stands in for the baseline, as in ``best_of``: a measurement of the carried best
    under the new evaluator replaces nothing.
    """
    before = Pool.of(s, campaign, pool.track, pool.evaluator, as_of=(c, upto))
    found = before.best()
    if found is not None and found == before.baseline and pool.track.name == campaign.config.all_tracks[0].name:
        old = carried(s, campaign)
        if old is not None and before.mean(old.id) is None:
            return old.id
    return found


BRANCHING = 3
"""How many other lines than the best's a worker's brief names, and a campaign offers a branch policy."""


def branching(s: Session, campaign: Campaign, k: int = BRANCHING) -> list[str]:
    """The lines of a worker's brief that name what is worth branching from, beside the best (``worth_branching``)."""
    pool = Pool.of(s, campaign, campaign.config.all_tracks[0])
    found = pool.worth_branching(k)[1:]
    if not found:
        return []
    lines = ['- Other lines worth branching from, with `piloop idea claim <id> --base <candidate>`:']
    for c in found:
        entry, gain = pool.entries[c], pool.gain(c, pool.best())
        versus = '' if gain is None else f', {number(gain, signed=True)} vs the best'
        summary = s.get_one(Candidate, c).summary or 'no summary'
        mean = pool.mean(c)
        assert mean is not None  # ranked: it has a mean
        evals = f'{entry.status.scored} eval' + ('s' if entry.status.scored != 1 else '')
        lines.append(f'  - candidate#{c}: {pool.primary.name} {number(mean)} over {evals}{versus} — {summary}')
    return lines


@dataclass(frozen=True)
class BestScore:
    """The best of one track, its primary's score, and its gain over the baseline's."""

    track: Track
    candidate: CandidateId | None
    """None before the campaign has a baseline."""
    value: float | None
    """None when the current evaluator has not measured it."""
    delta: float | None
    """None when the best is the baseline, or either is not measured."""


def best_scores(s: Session, campaign: Campaign) -> list[BestScore]:
    """Return the best of each track of ``campaign``, with its score and its gain over the baseline."""
    found = []
    for track in campaign.config.all_tracks:
        pool = Pool.of(s, campaign, track)
        best = pool.best()
        gain = pool.gain(best, pool.baseline) if best is not None else None
        found.append(BestScore(track, best, pool.mean(best), gain))
    return found


def before(s: Session, campaign: Campaign) -> EvaluatorId | None:
    """The visible evaluator before the current one: the newest other one that measured a candidate, or None."""
    visible = select(Measurement.evaluator_id).where(
        Measurement.candidate_id.in_(select(Candidate.id).where(Candidate.campaign_id == campaign.id)),
        Measurement.evaluator_id != campaign.evaluator_id,
    )
    hidden = {
        e.id
        for e in s.scalars(select(Evaluator).where(Evaluator.campaign_id == campaign.id))
        if split_of(e) is Split.SEALED
    }
    return max((e for e in s.scalars(visible.distinct()) if e not in hidden), default=None)


def carried(s: Session, campaign: Campaign) -> Candidate | None:
    """The best of the first track under the evaluator before the current one, when it is not the baseline.

    After an evaluator change no candidate has a score: the daemon measures this one, so that the best stays where it
    was until the new scores say otherwise.
    """
    first, old = baseline(s, campaign), before(s, campaign)
    if old is None or first is None:
        return None
    best = Pool.of(s, campaign, campaign.config.all_tracks[0], old).best()
    return None if best is None or best == first.id else s.get_one(Candidate, best)
