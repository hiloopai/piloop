"""Where a fresh run starts: its campaign type offers parents, and the campaign's branch policy picks one."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from piloop.db.models import Campaign
from piloop.ids import RoleName
from piloop.plugins.campaign_type.contract import CAMPAIGN_TYPES, CampaignType
from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
from piloop.plugins.campaign_type.kit.runs.branch_policy.contract import BRANCH_POLICIES, BranchCase, picked
from piloop.plugins.campaign_type.kit.runs.tables import Run


def offered(s: Session, campaign: Campaign, kind: CampaignType | None = None) -> list[Candidate]:
    """What the campaign's type offers its branch policy now (``CampaignType.parents``), or none before it has a base.

    For a policy that picks only the first (``BranchPolicy.reach``), such as the default ``incumbent``, the type's base
    alone: no other line is read. ``kind``: the campaign's type, when the caller has it.
    """
    kind = kind if kind is not None else CAMPAIGN_TYPES.model_of(campaign.type)()
    if BRANCH_POLICIES.selected(campaign.config.plugins).reach() == 1:
        return [] if (base := kind.base(s, campaign)) is None else [base]
    return kind.parents(s, campaign)


def pick(campaign: Campaign, role: RoleName, turn: int, parents: Sequence[Candidate]) -> Candidate:
    """The candidate of ``parents`` that the campaign's branch policy picks for the ``turn``-th run of ``role``.

    ``parents`` is what the campaign's type offers (``offered``), never empty.

    Raises:
        ContractBroken: The policy picked a candidate that ``parents`` does not have.
    """
    case = BranchCase(role=role, turn=turn, offered=tuple(c.id for c in parents))
    found = picked(BRANCH_POLICIES.selected(campaign.config.plugins), case)
    return next(c for c in parents if c.id == found)


def parent_of(s: Session, run: Run) -> Candidate | None:
    """Where the branch policy starts ``run`` now, as at its queue: None before its campaign has a base.

    With one candidate offered, that one: every policy picks it, so the run's turn is not counted.
    """
    campaign = run.campaign
    if len(parents := offered(s, campaign)) <= 1:
        return next(iter(parents), None)
    before = select(func.count(Run.id)).where(Run.campaign_id == run.campaign_id, Run.role == run.role, Run.id < run.id)
    return pick(campaign, RoleName(run.role), s.scalar(before) or 0, parents)
