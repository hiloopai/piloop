"""The work policy capability: how many fresh runs each role that does runs starts (``[plugins.work_policy]``).

On each pass over a campaign that runs, its campaign type queues fresh runs for the roles that do runs. The work policy
says how many each role starts now (``plan``). Core keeps the rest. A run's worker claims or proposes its ideas, and
its campaign type settles them. The branch policy picks where a run starts (``[plugins.branch_policy]``), the harness
choice its harness, and the launch policy when it launches. Every limit stays core's: no role starts more runs than it
has free slots (``max_concurrent``), nor more than the stop rule's ``max_runs`` leaves, and none starts within its
wrap-up lead of the stop. ``slots``, built in and the default, fills every free slot: with ``refill = false``, each slot
runs once.

The policy is pure: it sees only ``WorkCase``. It is a campaign's, in its ``piloop.toml``, since the roles and their
slots are. The run queue of ``optimization``, which ``accumulating`` shares, reads it from the campaign's stored config
on each pass, and asks it only on a pass where some role has a free slot. A campaign type with a planner of its own
uses it only if that planner asks it (``planned``).
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass

from piloop.ids import RoleName
from piloop.plugins.host import Capability, ContractBroken, One, Parameters, Scope, Tier


@dataclass(frozen=True)
class RoleSlots:
    """The slots of one role that does runs."""

    role: RoleName
    """The role's name: its ``[plugins.role.<name>]`` table."""
    slots: int
    """The role's ``max_concurrent``."""
    open: int
    """Its runs that are queued or running."""
    attempts: int
    """Its runs queued since the campaign last opened that are open, or that ended as an attempt (``finished``,
    ``gave_up``, ``failed`` or ``timed_out``). A run that a cancel, a lost worker, a stall, a daemon's stop or death or
    a campaign stop ended, or whose agent never started to work, is no attempt."""

    @property
    def free(self) -> int:
        """The slots that no open run holds: at most this many runs start."""
        return max(self.slots - self.open, 0)


@dataclass(frozen=True)
class WorkCase:
    """What a work policy reads on one pass over a campaign."""

    roles: tuple[RoleSlots, ...]
    """Each role that does runs and may start one now, in the order in which they fill their slots."""


class WorkPolicy(Parameters, ABC):
    """A work policy: its fields are its parameters, the keys of ``[plugins.work_policy]``."""

    @abstractmethod
    def plan(self, case: WorkCase) -> dict[RoleName, int]:
        """Return how many fresh runs each role starts now, at most its free slots. A role left out starts none."""


WORK_POLICIES = Capability(
    'work_policy',
    WorkPolicy,
    tier=Tier.PURE,
    table=One(Scope.CAMPAIGN, default='slots'),
    group='piloop.work_policies',
    noun='work policy',
)
"""Every work policy by name. ``slots``, built in and the default, fills every free slot of each role that does runs."""


def planned(policy: WorkPolicy, case: WorkCase) -> dict[RoleName, int]:
    """What ``policy`` plans for ``case``, for every role of the case: 0 for each that it leaves out.

    Raises:
        ContractBroken: It planned runs for a role that is not in the case, a negative count, or more runs than a role
            has free slots.
    """
    plan = policy.plan(case)
    roles = {r.role: r for r in case.roles}
    for role, runs in plan.items():
        if role not in roles or not 0 <= runs <= roles[role].free:
            free = 'no role of this pass' if role not in roles else f'{roles[role].free} free slots'
            raise ContractBroken(
                f'work policy {type(policy).__name__} planned {runs} runs for {role!r}, which has {free}'
            )
    return {r.role: plan.get(r.role, 0) for r in case.roles}
