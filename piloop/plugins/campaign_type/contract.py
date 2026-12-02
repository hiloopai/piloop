"""The campaign type capability: what one kind of campaign stores, how it runs and what it shows.

``campaigns.type`` names the type of a campaign. Every installed type's schema is migrated. ``optimization``, built in,
is the research model: ideas, runs, candidates and their evaluations. In the daemon, a type plans its campaigns through
the hooks of its ``Planner``, which the campaigns' pass calls in one transaction.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from piloop.plugins.host import Capability, Parameters

if TYPE_CHECKING:  # piloop.config imports the capabilities, and the database imports piloop.config
    from sqlalchemy.orm import Session

    from piloop.db.models import AgentSession, Campaign
    from piloop.ids import AgentSessionId, TargetRef
    from piloop.otel import Tracer
    from piloop.plugins.campaign_type.kit.candidates.tables import Candidate
    from piloop.plugins.campaign_type.kit.runs.controller import RunController
    from piloop.plugins.campaign_type.kit.runs.ids import RunEnd
    from piloop.plugins.campaign_type.kit.runs.tables import RunClaim
    from piloop.plugins.fact_source.facts import Facts
    from piloop.plugins.vcs.contract import Version


OPTIMIZATION: Final = 'optimization'
"""The built-in campaign type: improve the code against its evaluate command, candidate by candidate. A campaign whose
``piloop.toml`` names no ``type`` is one."""
CAMPAIGNS: Final = 'campaigns'
"""The name of the campaigns' pass in the daemon's loop, which a type's thread that ends wakes."""


class Take(StrEnum):
    """What becomes of a requested agent of a type's own when the pass has a slot for it."""

    LAUNCH = 'launch'
    WAIT = 'wait'
    """It stays requested: for now it cannot launch."""


@dataclass(frozen=True)
class CannotLaunch:
    """It never can launch: the pass closes it with ``reason``."""

    reason: str


@dataclass(frozen=True)
class TypeHost:
    """What the daemon gives a campaign type's ``Planner``."""

    tracer: Tracer
    home: Path
    controller: RunController
    submit: Callable[[Callable[[], None]], Future[None]]
    """Runs a body in a thread of the daemon. Its end wakes the campaigns' pass."""


@dataclass(frozen=True)
class Steering:
    """What else an agent of a type's own work is steered by, beside the comments on itself."""

    targets: tuple[TargetRef, ...]
    """The rows whose comments it gets too, such as its run and its idea."""
    since: datetime
    """It gets their comments written since then: its brief has the older ones."""
    signatures: tuple[str, ...]
    """Its own other names: their comments are its own, and never go back to it."""


class Planner(Protocol):
    """A campaign type at work in one daemon process: what the campaigns' pass asks of it."""

    def remeasure(self, s: Session, campaign: Campaign) -> None:
        """Measure what must be measured again, unless the stop rule holds the campaign or it is paused."""
        ...

    def queue(self, s: Session, campaign: Campaign, left: Facts) -> None:
        """Request the agents of its own work, within what the stop rule ``left``, before its roles are asked for theirs."""
        ...

    def drain(self, s: Session, campaign: Campaign) -> None:
        """End the queued work of a campaign that stops."""
        ...

    def ended(self, s: Session, agent_session: AgentSession, end: RunEnd) -> None:
        """An agent that never started closed, for ``end``: end what it was requested for."""
        ...

    def take(self, s: Session, agent_session: AgentSession, full: set[str]) -> Take | CannotLaunch:
        """Whether a requested agent of a role that does its work launches now.

        ``full``: the harnesses whose live agents fill their caps. The requested agents, this one too, do not count.
        """
        ...

    def fail_open(self, s: Session, end: RunEnd, *, reaped: bool, sparing: Collection[AgentSessionId]) -> None:
        """End its work in flight as ``end``.

        The daemon stops, or a previous one left the work (``reaped``). The agents of ``sparing`` go on.
        """
        ...

    def steered_by(self, s: Session, agent_session: AgentSession) -> Steering | None:
        """What else the agent is steered by, or None for an agent of no work of the type's."""
        ...

    def ended_at(self, s: Session, agent_session: AgentSession) -> tuple[datetime, RunEnd] | None:
        """When the agent ended its work, and how its run ends, if it did: the daemon ends the agent a grace later."""
        ...

    def resume_unscored(self) -> None:
        """Take up what a previous daemon process left half done. The daemon calls it when it starts."""
        ...

    def in_flight(self) -> dict[str, Future[None]]:
        """Its threads in flight, by what they work on: a stop waits for them."""
        ...


class CampaignType(Parameters, ABC):
    """A kind of campaign. ``campaigns.type`` names it."""

    @abstractmethod
    def planner(self, host: TypeHost) -> Planner:
        """The type at work in the daemon process that ``host`` serves. The daemon asks once."""

    @abstractmethod
    def base(self, s: Session, campaign: Campaign) -> Candidate | None:
        """The candidate that new work of ``campaign`` starts from, or None before it has one.

        A fork that names no version starts there (``piloop campaign fork``). A run starts where the campaign's branch
        policy picks among ``parents``, the base first: there with the default policy.
        """

    def parents(self, s: Session, campaign: Campaign) -> list[Candidate]:
        """The candidates that a new run of ``campaign`` may start from, its ``base`` first, or none before it has one.

        The campaign's branch policy picks one for each run (``[plugins.branch_policy]``). By default, the base alone:
        a type whose work needs one base, such as a trunk, keeps this.
        """
        return [] if (base := self.base(s, campaign)) is None else [base]

    @abstractmethod
    def settle(self, s: Session, claim: RunClaim, end: RunEnd, submissions: Sequence[Candidate]) -> None:
        """Settle one claim of a run, once the run ended ``end`` and its submissions are scored.

        A run claims any number of ideas, and each claim settles on its own: ``submissions`` are the run's submissions
        for the claim's idea, oldest first, maybe none. The type decides whether the idea is done, open again or still
        waits. The kit calls it for each claim whose idea is still ``claimed`` (``settle_claims``). The caller commits.
        """

    @abstractmethod
    def answers(self, s: Session, submission: Candidate, version: Version) -> bool:
        """Whether the answer to ``submission``, given or awaited, answers ``version``, which its run submits again.

        ``version`` has the tree of ``submission``. When it does, the submit is a retry, answered as it is. Else
        ``version`` is a new submission of that candidate, which a run spends one of its submissions on.
        """

    @abstractmethod
    def check_config(self, s: Session, campaign: Campaign) -> None:
        """Refuse the campaign's new config when the campaign's rows cannot run on it (``piloop init``).

        The new config is ``campaign.config``, set in ``s`` and not committed: a refusal rolls it back.

        Raises:
            ConfigError: what the rows need that the config lacks, and how to fix it.
        """


CAMPAIGN_TYPES = Capability('campaign_type', CampaignType, noun='campaign type')
"""Every campaign type by name. No key selects one: each campaign names its own."""
