"""``slots``: the built-in work policy."""

from piloop.ids import RoleName
from piloop.plugins.work_policy.contract import WorkCase, WorkPolicy


class Slots(WorkPolicy):
    """Each role that does runs starts a fresh run in each free slot, so a slot whose run ends starts the next one.

    With ``refill = false``, each slot runs one attempt: a role starts runs until it has ``max_concurrent`` attempts
    since the campaign last opened, and a slot whose run ended stays idle. A run that was no attempt frees its slot for
    another run: one that a cancel, a lost worker, a stall, a daemon's stop or death, or a campaign stop ended, or whose
    agent never started to work (``RunEnd``). A reopen starts the count again.
    """

    refill: bool = True
    """Whether a slot whose run ended starts another run. ``false``: each slot of a role runs one attempt (a run that
    ends ``finished``, ``gave_up``, ``failed`` or ``timed_out``), and then stays idle until the campaign is reopened. A
    run that was no attempt, such as a cancelled one, is replaced."""

    def plan(self, case: WorkCase) -> dict[RoleName, int]:
        if self.refill:
            return {r.role: r.free for r in case.roles}
        return {r.role: max(min(r.free, r.slots - r.attempts), 0) for r in case.roles}
