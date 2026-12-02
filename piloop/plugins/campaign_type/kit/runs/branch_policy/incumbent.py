"""``incumbent``: the built-in branch policy."""

from piloop.plugins.campaign_type.kit.candidates.ids import CandidateId
from piloop.plugins.campaign_type.kit.runs.branch_policy.contract import BranchCase, BranchPolicy


class Incumbent(BranchPolicy):
    """Every run starts from the campaign type's base: the best of an ``optimization`` campaign, or the trunk."""

    def parent(self, case: BranchCase) -> CandidateId:
        return case.offered[0]

    def reach(self) -> int:
        return 1
