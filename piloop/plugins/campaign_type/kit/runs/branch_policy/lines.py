"""``lines``: a built-in branch policy that spreads the runs over the best lines."""

from pydantic import Field

from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId
from piloop.plugins.campaign_type.kit.runs.branch_policy.contract import BranchCase, BranchPolicy


class BestLines(BranchPolicy):
    """The runs of a role take the best lines in turn: the n-th run starts from the n-th of the ``width`` first offered.

    In an ``optimization`` campaign, these are the best, then the best of each other line that a run may start from
    unasked, best first. Two candidates are on one line when one is an ancestor of the other. While fewer lines are
    offered, the turn goes over those.
    """

    width: int = Field(default=2, ge=1)
    """How many of the best lines the runs take in turn: 1 starts every run from the best, as ``incumbent`` does."""

    def parent(self, case: BranchCase) -> CandidateId:
        lines = case.offered[: self.width]
        return lines[case.turn % len(lines)]

    def reach(self) -> int:
        return self.width
