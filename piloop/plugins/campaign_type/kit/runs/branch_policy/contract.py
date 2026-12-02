"""The branch policy capability: which candidate each fresh run starts from (``[plugins.branch_policy]``).

A campaign type offers the candidates that new work may start from (``CampaignType.parents``), its base first:
``optimization`` offers the best, then the best of each other line that a run may start from unasked
(``Pool.startable``), and ``accumulating`` the trunk alone. The branch policy picks one for each run when the run is
queued, and again when the run claims an idea before its first submission: the run moves where it picks then. Core
keeps the rest: which candidate is the best (the best rule), what a run's agent sees (its role's ``sections`` and
``continuity``), and the candidate that a worker names itself (``piloop idea claim --base``). When the type offers one
candidate, every policy starts there. ``incumbent``, built in and the default, starts every run from the base, and
piloop then reads no other line (``reach``).

The policy is pure: it sees only ``BranchCase``, so the same case gives the same pick. It is a campaign's, in its
``piloop.toml``. This module imports only the Python standard library, the plugin host and the ids of piloop.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass

from piloop.ids import RoleName
from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId
from piloop.plugins.host import Capability, ContractBroken, One, Parameters, Scope, Tier


@dataclass(frozen=True)
class BranchCase:
    """What a branch policy reads for one run."""

    role: RoleName
    """The role of the run."""
    turn: int
    """How many runs of the role the campaign queued before this one."""
    offered: tuple[CandidateId, ...]
    """The candidates that the run may start from, never empty: the campaign type's base first, then what else the type
    offers (``CampaignType.parents``). ``optimization`` offers the best of other lines, best first, only when its base
    is the best, and only those that the best rule kept or had nothing to refuse on."""


class BranchPolicy(Parameters, ABC):
    """A branch policy: its fields are its parameters, the keys of ``[plugins.branch_policy]``."""

    @abstractmethod
    def parent(self, case: BranchCase) -> CandidateId:
        """Return the candidate of ``offered`` that the run starts from."""

    def reach(self) -> int | None:
        """How many of the offered candidates, from the first, the policy may pick, or None for any.

        With 1, piloop offers the base alone, and reads no other line: ``incumbent`` does.
        """
        return None


BRANCH_POLICIES = Capability(
    'branch_policy',
    BranchPolicy,
    tier=Tier.PURE,
    table=One(Scope.CAMPAIGN, default='incumbent'),
    group='piloop.branch_policies',
    noun='branch policy',
)
"""Every branch policy by name. ``incumbent``, built in and the default, starts every run from the campaign type's
base: the best, or the trunk."""


def picked(policy: BranchPolicy, case: BranchCase) -> CandidateId:
    """What ``policy`` picks for ``case``.

    Raises:
        ContractBroken: It picked a candidate that the case does not offer.
    """
    found = policy.parent(case)
    if found not in case.offered:
        raise ContractBroken(
            f'branch policy {type(policy).__name__} picked candidate#{found}, which is not one of'
            f' {", ".join(f"candidate#{c}" for c in case.offered)}'
        )
    return found
