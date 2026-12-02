"""``optimization``: the research model, which improves the metrics of a repo through ideas, runs and candidates."""

from collections.abc import Sequence
from typing import TYPE_CHECKING

from piloop.plugins.campaign_type.contract import CampaignType, Planner, TypeHost

if TYPE_CHECKING:  # piloop.config imports the capabilities, and the database imports piloop.config
    from sqlalchemy.orm import Session

    from piloop.db.models import Campaign
    from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
    from piloop.plugins.campaign_type.kit.runs.ids import RunEnd
    from piloop.plugins.campaign_type.kit.runs.tables import RunClaim
    from piloop.plugins.contribution import RouteHost, Routes
    from piloop.plugins.vcs.contract import Version


class Optimization(CampaignType):
    """``type = "optimization"``: ideas, runs that implement them, candidates that the evaluator measures."""

    def planner(self, host: TypeHost) -> Planner:
        """Its run queue, its runs' ends and its measurements."""
        from piloop.plugins.campaign_type.optimization.planner import OptimizationPlanner  # config imports this module

        return OptimizationPlanner(host, self)

    def base(self, s: Session, campaign: Campaign) -> Candidate | None:
        """The best of the first track."""
        from piloop.plugins.campaign_type.kit.pool.pool import best_of

        return best_of(s, campaign)

    def parents(self, s: Session, campaign: Campaign) -> list[Candidate]:
        """The base, then, when the base is the best of the first track, the best of up to 3 of its other lines.

        Those are the lines that the brief names (``worth_branching``) that a run may start from unasked
        (``Pool.startable``): a candidate that the best rule never judged may break a guardrail. A subclass that moves
        ``base`` elsewhere than the best, such as a trunk, gets its base alone, unless it overrides this too.
        """
        from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
        from piloop.plugins.campaign_type.kit.pool.pool import BRANCHING, Pool

        if (base := self.base(s, campaign)) is None:
            return []
        pool = Pool.of(s, campaign, campaign.config.all_tracks[0])
        if pool.best() != base.id:
            return [base]
        return [base, *(s.get_one(Candidate, c) for c in pool.worth_branching(BRANCHING, unasked=True)[1:])]

    def routes(self, host: RouteHost) -> Routes:
        """Its routes, and those of the components that it uses (``Serves``)."""
        from piloop.plugins.campaign_type.optimization.api import ROUTES
        from piloop.plugins.contribution import Routes

        return Routes(ROUTES)

    def settle(self, s: Session, claim: RunClaim, end: RunEnd, submissions: Sequence[Candidate]) -> None:
        """The idea is done once a submission for it has a score, else open again (``release``)."""
        from piloop.plugins.campaign_type.kit.runs.stop import release

        release(s, claim, end, submissions)

    def answers(self, s: Session, submission: Candidate, version: Version) -> bool:
        """Always: a score is the tree's, whichever version reached it."""
        return True

    def check_config(self, s: Session, campaign: Campaign) -> None:
        """Every idea's track stays (``check_tracks``)."""
        from piloop.plugins.campaign_type.kit.backlog.ideas import check_tracks

        check_tracks(s, campaign)
