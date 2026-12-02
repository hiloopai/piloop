"""The operations on the backlog that the API and the CLI run: ideas, claims, links, tracks and statuses."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from piloop.actor import Actor
from piloop.agents.roles import files_ideas
from piloop.campaign.ops import Refused, existing, required_reason
from piloop.db.events import emit
from piloop.db.models import Campaign, Comment, EventModel, ReadBy
from piloop.db.session import write_lock
from piloop.ids import CampaignId, CommentKind, TargetRef
from piloop.plugins.campaign_type.kit.backlog.ideas import holders
from piloop.plugins.campaign_type.kit.backlog.ids import IDEA, IdeaId, IdeaStatus, LinkKind
from piloop.plugins.campaign_type.kit.backlog.tables import Idea, IdeaLink
from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.evaluation.ids import TrackName
from piloop.plugins.campaign_type.kit.evaluation.submissions import submitted
from piloop.plugins.campaign_type.kit.runs.ids import OPEN_RUNS, RUN
from piloop.plugins.campaign_type.kit.runs.ops import run_of_actor
from piloop.plugins.campaign_type.kit.runs.parents import parent_of
from piloop.plugins.campaign_type.kit.runs.tables import Run, RunClaim


def files(campaign: Campaign, actor: Actor) -> None:
    """Refuse an idea from ``actor`` when it adds none for others (``files_ideas``): a worker proposes its own.

    Raises:
        Refused: the actor is an agent of a role that does runs, or of a role that ``piloop.toml`` no longer has.
    """
    if not files_ideas(campaign.config, actor):
        raise Refused(
            f"{actor} files no ideas for others: a worker tries one of its own with `piloop idea propose '<title>'`"
        )


def add_idea(
    s: Session,
    campaign_id: CampaignId,
    title: str,
    *,
    actor: Actor,
    hypothesis: str = '',
    plan: str | None = None,
    provenance: str | None = None,
    priority: int = 2,
    track: TrackName | None = None,
    after: Sequence[IdeaId] = (),
) -> Idea:
    """Add an ``open`` idea, with its links, and return it.

    The idea and its links are written in the caller's transaction, so the daemon never sees the idea without them.
    Emits ``idea.created``.

    Raises:
        Refused: the actor files nothing, the track is not the campaign's, or a link is refused (``link``).
    """
    campaign = existing(s, Campaign, campaign_id, 'campaign')
    files(campaign, actor)
    return _added(s, campaign, title, actor, hypothesis, plan, provenance, priority, track, after)


def _added(
    s: Session,
    campaign: Campaign,
    title: str,
    actor: Actor,
    hypothesis: str,
    plan: str | None,
    provenance: str | None,
    priority: int,
    track: TrackName | None,
    after: Sequence[IdeaId],
) -> Idea:
    idea = Idea(
        campaign_id=campaign.id,
        track=track_for(campaign, track),
        title=title,
        hypothesis=hypothesis or title,
        plan=plan,
        provenance=provenance,
        priority=priority,
        status=IdeaStatus.OPEN,
        created_by=actor.signature,
    )
    s.add(idea)
    s.flush()
    for target in after:
        _link(s, idea, LinkKind.AFTER, target)
    return idea


@dataclass(frozen=True)
class Claim:
    """What a claim did: the idea that the run claimed, and the candidate that the run's checkout moves to, if any."""

    idea: Idea
    base: CandidateId | None


def claim(s: Session, idea_id: IdeaId, *, actor: Actor, base: CandidateId | None = None) -> Claim:
    """Claim the open idea for the actor's run: the run works on it, and the idea is ``claimed``. The caller commits.

    With ``base``, the run starts from that candidate instead of where its campaign's branch policy starts it
    (``_based``). Without, a run whose pick moved since it was queued moves there (``_moved``). Either only before its
    first submission.

    A run claims any number of ideas, and its claims end with the run: its campaign type settles each one
    (``CampaignType.settle``). The checks and the write are one write transaction, so two runs never claim one idea,
    and no claim lands after its run ended. The ``idea.status`` event, the trigger's, is signed by the worker.

    Raises:
        Refused: ``run_of_actor`` refuses, or ``_claim`` does.
    """
    write_lock(s)
    run = run_of_actor(s, actor)
    _based(s, run, base, actor)
    idea = _claim(s, run, idea_id)
    return Claim(idea, base if base is not None else _moved(s, run, actor))


class BaseMoved(EventModel):
    """A run's claim moved it to where its campaign's branch policy starts it, which moved since the run was queued.

    With the default policy, that is its campaign type's base (``_moved``).
    """

    READ_BY: ClassVar[ReadBy] = ReadBy.READERS
    kind: Literal['run.base_moved'] = 'run.base_moved'
    candidate: CandidateId
    was: CandidateId
    """The candidate that the run was queued on."""


def _moved(s: Session, run: Run, actor: Actor) -> CandidateId | None:
    """Move ``run``, which claimed with no base of its own, to where the branch policy starts it now, if that moved.

    The pick moves while a run waits to start or to claim: a new best, a new trunk, a new best of a line. Only before
    the run's first submission, which is a child of its base. Its checkout moves too: a checkout that has commits of its
    own refuses to move (``Repository.switch``). Returns the candidate that it moved to.
    """
    if submitted(s, run.id):
        return None
    found = parent_of(s, run)
    if found is None or found.id == run.base_candidate_id:
        return None
    was, run.base_candidate_id = run.base_candidate_id, found.id
    emit(s, BaseMoved(candidate=found.id, was=was), TargetRef(RUN, run.id), actor)
    return found.id


class BaseChosen(EventModel):
    """A run's worker chose the candidate that the run starts from, instead of its branch policy's pick (``--base``)."""

    READ_BY: ClassVar[ReadBy] = ReadBy.READERS
    kind: Literal['run.base_chosen'] = 'run.base_chosen'
    candidate: CandidateId
    was: CandidateId
    """The candidate that the run started from: the best when it was queued, with the default branch policy."""


def _based(s: Session, run: Run, base: CandidateId | None, actor: Actor) -> None:
    """Start ``run`` from ``base``, any candidate of its campaign, when one is given. Every candidate has a version.

    A run chooses its base with a claim, before its first submission: a submission is a child of its run's base.

    Raises:
        Refused: the candidate is missing or of another campaign, or the run submitted already.
    """
    if base is None:
        return
    candidate = existing(s, Candidate, base, 'candidate')
    if candidate.campaign_id != run.campaign_id:
        raise Refused(f'candidate#{candidate.id} is in another campaign than run#{run.id}')
    if made := submitted(s, run.id):
        raise Refused(
            f'run#{run.id} submitted candidate#{made[0]} already: a run chooses its base before its first submission'
        )
    was, run.base_candidate_id = run.base_candidate_id, candidate.id
    emit(s, BaseChosen(candidate=candidate.id, was=was), TargetRef(RUN, run.id), actor)


def _claim(s: Session, run: Run, idea_id: IdeaId) -> Idea:
    """Claim ``idea_id`` for ``run``, under the write lock that the caller took.

    Raises:
        Refused: the idea is missing, in another campaign or not open, its track is not in ``piloop.toml``, or an
            ``after`` link holds it (``holders``).
    """
    idea = existing(s, Idea, idea_id, 'idea')
    if idea.campaign_id != run.campaign_id:
        raise Refused(f'idea#{idea.id} is in another campaign than run#{run.id}')
    if idea.status is not IdeaStatus.OPEN:
        raise Refused(f'idea#{idea.id} is {idea.status}: claim an open idea')
    if holding := holders(idea):
        raise Refused(f'idea#{idea.id} is held by {", ".join(f"idea#{t.id} ({t.status})" for t in holding)}')
    if idea.track not in (tracks := [t.name for t in idea.campaign.config.all_tracks]):
        raise Refused(
            f'idea#{idea.id} is on track {idea.track!r}, which piloop.toml does not have: {", ".join(tracks)}'
        )
    run.claims.append(RunClaim(idea=idea, attempt=len(idea.claims) + 1))
    idea.status = IdeaStatus.CLAIMED
    s.flush()
    return idea


def propose(
    s: Session,
    title: str,
    *,
    actor: Actor,
    hypothesis: str = '',
    plan: str | None = None,
    provenance: str | None = None,
    track: TrackName | None = None,
    base: CandidateId | None = None,
) -> Claim:
    """Add an open idea to the board of the actor's run and claim it for the run, in one write transaction.

    A worker's own idea: it files no idea for others (``files``), but it may try one of its own. The base moves as for
    ``claim``.

    Raises:
        Refused: ``run_of_actor`` or ``_claim`` refuses, or the track is not the campaign's.
    """
    write_lock(s)
    run = run_of_actor(s, actor)
    _based(s, run, base, actor)
    idea = _added(s, run.campaign, title, actor, hypothesis, plan, provenance, 2, track, ())
    _claim(s, run, idea.id)
    return Claim(idea, base if base is not None else _moved(s, run, actor))


SETTABLE = (IdeaStatus.OPEN, IdeaStatus.DROPPED)
"""The statuses that ``set_idea_status`` sets. ``claimed`` and ``done`` are a run's: a done idea has the result of
its run."""


def open_run(idea: Idea) -> Run | None:
    """Return the run of a claim of the idea that is queued, running or being scored, or None.

    While it is open, the daemon still owns the idea: it settles the idea's status when the run's commits are scored,
    and it scores them on the idea's track. So only dropping the idea is safe meanwhile.
    """
    return next((c.run for c in idea.claims if c.run.status in OPEN_RUNS or c.run.scoring), None)


def check_status(idea: Idea, status: IdeaStatus) -> None:
    """Refuse a status that ``set_idea_status`` would refuse, before a client asks for the reason.

    Raises:
        Refused: ``status`` is the idea's already, or not one of ``SETTABLE``. An idea that is claimed or has an open
            run (``open_run``) can only be dropped: ``open`` would let a second run claim it.
    """
    if idea.status is status:
        raise Refused(f'idea#{idea.id} is {status} already')
    if status not in SETTABLE:
        raise Refused(f'{status} is not set by hand: give {", ".join(SETTABLE)}')
    if status is not IdeaStatus.DROPPED and (busy := _busy(idea)) is not None:
        raise Refused(f'idea#{idea.id} {busy}; drop it, or wait for the run to end')


def _busy(idea: Idea) -> str | None:
    """Say why the daemon still owns the idea (``open_run``), or None."""
    if (run := open_run(idea)) is not None:
        return f'has an open run: run#{run.id} is {"being scored" if run.scoring else run.status}'
    if idea.status is IdeaStatus.CLAIMED:
        return 'is claimed: its run is open'
    return None


def set_idea_status(s: Session, idea_id: IdeaId, status: IdeaStatus, *, reason: str, actor: Actor) -> IdeaStatus:
    """Set the idea's status, with a ``note`` on it that says why, and return the status it had.

    The ``idea.status`` event is the trigger's. Dropping an idea with an open run lets the run finish; the daemon then
    leaves the idea as it is.

    Raises:
        Refused: the reason is blank, or ``check_status`` refuses.
    """
    idea = existing(s, Idea, idea_id, 'idea')
    why = required_reason(reason)
    check_status(idea, status)
    old = idea.status
    _note(s, idea, f'{old} → {status}: {why}', actor)
    idea.status = status
    return old


def link(s: Session, idea_id: IdeaId, kind: LinkKind, target_id: IdeaId, *, reason: str, actor: Actor) -> None:
    """Link the idea to ``target``: it waits until ``target`` is done, with a ``note`` that says why.

    The link is written in the caller's transaction, so a worker claims the idea before it or never in between.
    The ``idea.linked`` event is the trigger's.

    Raises:
        Refused: the reason is blank, or ``_link`` refuses.
    """
    idea = existing(s, Idea, idea_id, 'idea')
    why = required_reason(reason)
    _link(s, idea, kind, target_id)
    _note(s, idea, f'{kind} idea#{target_id}: {why}', actor)


def _link(s: Session, idea: Idea, kind: LinkKind, target_id: IdeaId) -> None:
    """Add the link from ``idea``: every way to link ideas goes through here.

    Raises:
        Refused: the target is missing, the two are one idea or in two campaigns, the link exists, the idea is
            claimed or has an open run (an ``after`` link comes too late for its run), or the link closes a cycle.
    """
    target = existing(s, Idea, target_id, 'idea')
    if idea.id == target.id:
        raise Refused(f'idea#{idea.id} cannot link to itself')
    if idea.campaign_id != target.campaign_id:
        raise Refused(f'idea#{target.id} is in another campaign than idea#{idea.id}')
    if any(lk.kind is kind and lk.target_id == target.id for lk in idea.links):
        raise Refused(f'idea#{idea.id} links {kind} idea#{target.id} already')
    if kind is LinkKind.AFTER and (busy := _busy(idea)) is not None:
        raise Refused(f'idea#{idea.id} {busy}: it started without idea#{target.id}')
    if _reaches(s, target.id, idea.id, kind):
        raise Refused(f'a cycle: idea#{target.id} already links {kind} idea#{idea.id}, through its {kind} links')
    idea.links.append(IdeaLink(target_id=target.id, kind=kind))
    s.flush()


def _reaches(s: Session, start: IdeaId, goal: IdeaId, kind: LinkKind) -> bool:
    """Return whether ``kind`` links lead from idea ``start`` to idea ``goal``."""
    seen, todo = {start}, [start]
    while todo:
        step = select(IdeaLink.target_id).where(IdeaLink.idea_id.in_(todo), IdeaLink.kind == kind)
        todo = [t for t in s.scalars(step) if t not in seen]
        if goal in todo:
            return True
        seen.update(todo)
    return False


def unlink(s: Session, idea_id: IdeaId, kind: LinkKind, target_id: IdeaId, *, reason: str, actor: Actor) -> None:
    """Delete the idea's ``kind`` link to ``target``, with a ``note`` that says why. The trigger logs ``idea.unlinked``.

    Raises:
        Refused: the reason is blank, the idea is missing, or it has no such link.
    """
    idea = existing(s, Idea, idea_id, 'idea')
    why = required_reason(reason)
    found = next((lk for lk in idea.links if lk.kind is kind and lk.target_id == target_id), None)
    if found is None:
        raise Refused(f'idea#{idea.id} has no {kind} link to idea#{target_id}')
    idea.links.remove(found)
    _note(s, idea, f'no longer {kind} idea#{target_id}: {why}', actor)


def set_track(s: Session, idea_id: IdeaId, track: TrackName, *, reason: str, actor: Actor) -> TrackName:
    """Move the idea to another track of its campaign, with a ``note`` that says why, and return the old track.

    The ``idea.track`` event is the trigger's.

    Raises:
        Refused: the reason is blank, the idea is missing, the track is not in ``piloop.toml``, it is the idea's track,
            or the idea is scheduled or has an open run: the run's commits are scored on the idea's track.
    """
    idea = existing(s, Idea, idea_id, 'idea')
    why = required_reason(reason)
    track = track_for(idea.campaign, track)
    if idea.track == track:
        raise Refused(f'idea#{idea.id} is on track {track} already')
    if (busy := _busy(idea)) is not None:
        raise Refused(f'idea#{idea.id} {busy}: its commits are scored on track {idea.track}')
    old = idea.track
    _note(s, idea, f'track {old} → {track}: {why}', actor)
    idea.track = track
    return old


def set_priority(s: Session, idea_id: IdeaId, priority: int) -> int:
    """Set the idea's priority, from 0 (urgent) to 4 (someday), and return the old one.

    The ``idea.priority`` event is the trigger's.

    Raises:
        Refused: the idea is missing.
    """
    idea = existing(s, Idea, idea_id, 'idea')
    old, idea.priority = idea.priority, priority
    return old


def track_for(campaign: Campaign, track: TrackName | None) -> TrackName:
    """Return the track for an idea: ``track`` when ``piloop.toml`` has it, else the only track.

    Raises:
        Refused: no track is given and the campaign has several, or the campaign has no such track.
    """
    tracks = [t.name for t in campaign.config.all_tracks]
    if track is None and len(tracks) == 1:
        return tracks[0]
    if track is None or track not in tracks:
        given = 'name one with --track' if track is None else f'there is no track {track!r}'
        raise Refused(f'{campaign.name} has tracks {", ".join(tracks)}: {given}')
    return track


def _note(s: Session, idea: Idea, body: str, actor: Actor) -> None:
    s.add(Comment(target=TargetRef(IDEA, idea.id), author=actor.signature, kind=CommentKind.NOTE, body=body))
