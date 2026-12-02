"""Everything that a plugin imports from piloop: each capability, its contract types and its built-in providers."""

# ruff: noqa: F401  # this module only re-exports: every import is unused here

from piloop.plugins.host import (
    Capability,
    Tier,
    Parameters,
    One,
    Many,
    Use,
    Pick,
    Reach,
    Instances,
    Scope,
    Check,
    Severity,
)
from piloop.plugins.host import MissingProvider, Provider, PythonSource, ContractBroken
from piloop.plugins.host import Live
from piloop.plugins.host import Entry, Ref, Naming
from piloop.plugins.contribution import Contribution, Contributes, Lifecycle, Leaving, Serves, Routes, RouteHost
from piloop.daemon.loop import Consumer, Phase, Turn

from piloop.plugins.runtime.contract import RUNTIMES
from piloop.plugins.runtime.contract import AgentSpec, AgentStart, Handle
from piloop.plugins.runtime.contract import NotSteerable
from piloop.plugins.runtime.contract import AgentExit, Deadline, ExitStatus
from piloop.plugins.runtime.contract import Runtime, RuntimeConfig
from piloop.plugins.runtime.subprocess import Subprocess, SubprocessRuntime
from piloop.plugins.runtime.docker import Docker

from piloop.plugins.harness.contract import HARNESSES, Harness, SecretRef, UsageReader, UserConfig
from piloop.settings import Settings, StorageSettings, TracingSettings, EvaluationSettings
from piloop.settings import DaemonSettings, AgentSettings, WatchSettings, SqlSettings
from piloop.plugins.harness.contract import McpLaunch, McpArgs, McpError, McpRenderer
from piloop.plugins.mcp_server.contract import MCP_SERVERS, McpServer
from piloop.plugins.mcp_server.http import HttpServer
from piloop.plugins.mcp_server.stdio import StdioServer
from piloop.plugins.harness.kit.jsonl import JsonlSessions, Counts, Record, Tally, Said
from piloop.plugins.harness.pi import Pi
from piloop.plugins.harness.claude import Claude
from piloop.plugins.harness.codex import Codex

from piloop.plugins.cas.contract import CAS, Cas, CasProvider, BlobAddress, Writer
from piloop.plugins.cas.contract import Upkeep, TierUsage, Flushed, Integrity, integrity, UNBOUNDED
from piloop.plugins.cas.contract import Held, Evictable, LocalCas, LocalProvider
from piloop.plugins.cas.kit.conformance import check_cas
from piloop.plugins.cas.kit.objects import Objects, ObjectsCas, StreamCas, Dir
from piloop.plugins.cas.disk import Disk, DiskCas
from piloop.plugins.cas.cached import Cached, CachedCas
from piloop.plugins.cas.s3 import S3
from piloop.plugins.cas.gcs import Gcs
from piloop.plugins.cas.http import Http


from piloop.plugins.section.contract import SECTIONS, Guide, Section, SectionName, Rendering, Briefing, Surface
from piloop.api.views import Rendered, Block, Text, Lines, Figures, Figure, Table, Value
from piloop.plugins.campaign_type.kit.pool.section.headline import Headline
from piloop.plugins.section.goal import Goal
from piloop.plugins.section.context import Context
from piloop.plugins.campaign_type.kit.pool.section.tracks import Tracks
from piloop.plugins.campaign_type.kit.pool.section.trajectory import Trajectory
from piloop.plugins.campaign_type.kit.runs.section.runs import Runs
from piloop.plugins.campaign_type.kit.backlog.section.queue import Queue
from piloop.plugins.section.agents import Agents
from piloop.plugins.campaign_type.kit.evaluation.section.measure import Measure
from piloop.plugins.campaign_type.kit.evaluation.section.evaluations import Evaluations
from piloop.plugins.campaign_type.kit.evaluation.section.funnel import RunFunnel
from piloop.plugins.section.cost import Cost
from piloop.plugins.campaign_type.kit.pool.section.candidates import Candidates
from piloop.plugins.campaign_type.kit.pool.section.same_as_parent import SameAsParent
from piloop.plugins.section.inbox import Inbox
from piloop.plugins.section.events import Events
from piloop.plugins.section.tools import Tools
from piloop.plugins.campaign_type.optimization.section.pack import Pack
from piloop.plugins.campaign_type.optimization.section.history import History
from piloop.plugins.section.database import Database
from piloop.plugins.campaign_type.optimization.section.concepts import Concepts
from piloop.plugins.campaign_type.kit.pool.section.scoring import Scoring
from piloop.plugins.section.comments import Comments
from piloop.plugins.section.priorities import Priorities
from piloop.plugins.section.search import Search
from piloop.plugins.section.past_campaigns import PastCampaigns
from piloop.plugins.campaign_type.kit.backlog.section.links import Links
from piloop.plugins.campaign_type.kit.runs.section.long_jobs import LongJobs
from piloop.plugins.campaign_type.kit.runs.section.workspace import SharedWorkspace
from piloop.plugins.campaign_type.kit.runs.section.idea_comments import IdeaComments
from piloop.plugins.section.provenance import Provenance
from piloop.plugins.campaign_type.optimization.section.queries import Queries
from piloop.plugins.section.orchestration import Orchestration

from piloop.plugins.role.contract import ROLES, ImplementerRole, StartsItsAgents
from piloop.plugins.role.contract import Continuity, Quiet, Wake
from piloop.plugins.role.contract import RoleConfig

from piloop.plugins.metric import Direction, MetricRole
from piloop.plugins.metric import number

from piloop.plugins.campaign_type.kit.pool.best_rule.contract import BEST_RULES, Ask, BestRule, Case, Criterion, Scores
from piloop.plugins.campaign_type.kit.pool.best_rule.contract import CaseSample, Keep, Refuse, Unanswered
from piloop.plugins.campaign_type.kit.pool.best_rule.baseline import Baseline
from piloop.plugins.campaign_type.kit.pool.best_rule.command import CommandRule
from piloop.plugins.stop_rule.contract import STOP_RULES, StopRule, StopCase, Shape
from piloop.plugins.fact_source.contract import FACT_SOURCES, FactSource, FactReadError
from piloop.plugins.fact_source.kit.readings import Readings
from piloop.plugins.fact_source.facts import Fact, Facts, FactValue, Funnel
from piloop.plugins.fact_source.facts import BEST, RUNS, UNSETTLED, HOURS, TOKENS, WITHOUT_BEST, NEW_BESTS, EVALUATIONS
from piloop.plugins.fact_source.facts import METRIC_SUMS, ATTEMPTS, FUNNEL, CAMPAIGN, OPTIMIZATION, reading, since_best
from piloop.plugins.fact_source.facts import COMPUTE_USD, MODELS_USD, SPEND
from piloop.plugins.fact_source.facts import per_best, per_evaluation, worker_spend, per_run
from piloop.plugins.fact_source.campaign import CampaignFacts
from piloop.plugins.campaign_type.optimization.fact_source.optimization import OptimizationFacts
from piloop.plugins.fact_source.command import Command
from piloop.plugins.price_list.contract import PRICE_LISTS, PriceList
from piloop.plugins.price_list.genai_prices import GenaiPrices
from piloop.plugins.launch_policy.contract import LAUNCH_POLICIES, LaunchPolicy, LaunchCase, Share
from piloop.plugins.launch_policy.fewest_live import FewestLive
from piloop.plugins.harness_choice.contract import HARNESS_CHOICES, HarnessChoice, HarnessCase
from piloop.plugins.harness_choice.round_robin import RoundRobin
from piloop.plugins.liveness.contract import LIVENESS, LivenessPolicy, AgentCase, Alive, Stalled, EscalateStall
from piloop.plugins.liveness.probes import Probes
from piloop.plugins.work_policy.contract import WORK_POLICIES, WorkPolicy, WorkCase, RoleSlots
from piloop.plugins.work_policy.slots import Slots
from piloop.plugins.campaign_type.kit.runs.branch_policy.contract import BRANCH_POLICIES, BranchPolicy, BranchCase
from piloop.plugins.campaign_type.kit.runs.branch_policy.incumbent import Incumbent
from piloop.plugins.campaign_type.kit.runs.branch_policy.lines import BestLines
from piloop.plugins.harness.contract import ModelId
from piloop.plugins.fact_source.leases import LeaseFacts
from piloop.plugins.fact_source.models import ModelFacts, Price
from piloop.plugins.fact_source.spend import SpendFacts, Spend, SpendPart
from piloop.plugins.stop_rule.contract import Go, GO, Hold, Stop, Escalate
from piloop.plugins.stop_rule.limits import Limits

from piloop.db.models import EventModel, Base
from piloop.db.schema import Schema

from piloop.plugins.campaign_type.contract import (
    CAMPAIGN_TYPES,
    CampaignType,
    CannotLaunch,
    Planner,
    Steering,
    Take,
    TypeHost,
)
from piloop.plugins.campaign_type.optimization import Optimization
from piloop.plugins.campaign_type.accumulating import Accumulating

from piloop.plugins.lineage.contract import LINEAGE, LineageProvider, Graph, LineageNode, NodeKind, NodeStatus
from piloop.plugins.lineage.contract import ScoreTrack, Judged, RowLink, SessionLink, NodeLink, SeriesPoint, Tone
from piloop.plugins.lineage.contract import NodeId, KindName, StatusName, TrackKey
from piloop.plugins.campaign_type.optimization.lineage.optimization import OptimizationLineage

from piloop.plugins.archive.contract import ARCHIVES, ArchiveConfig, ArchiveHost, Archiver
from piloop.plugins.archive.contract import Restored, Summary, CampaignArchived
from piloop.ids import TargetKind, TargetRef
from piloop.store.tree import Materialised, Copy
from piloop.plugins.archive.local import LocalArchive
from piloop.plugins.executor.contract import EXECUTORS, Executor, ExecutorConfig, Host
from piloop.api.views import Heard
from piloop.plugins.executor.contract import Results, Settled
from piloop.plugins.executor.contract import Job, AgentJob, LeftJob, Resume
from piloop.plugins.executor.contract import Report, AgentReport
from piloop.plugins.campaign_type.kit.evaluation.jobs import EvaluationJob, EvaluationReport, Sample
from piloop.plugins.campaign_type.kit.evaluation.jobs import run_evaluation
from piloop.plugins.campaign_type.kit.evaluation.config import Rung, Tolerance
from piloop.plugins.campaign_type.kit.evaluation.ladder import Gate
from piloop.plugins.executor.contract import AgentFinished, AgentNotStarted, HarnessSession
from piloop.plugins.executor.contract import AgentKey, JobKey, Key
from piloop.plugins.executor.contract import key_of, Capacity, Prompt
from piloop.plugins.executor.contract import JobKind, Applying, job_kinds, kind_of, JobSecrets, job_secrets
from piloop.plugins.executor.contract import Source, RepoId, MissingBlobs, Workspace
from piloop.plugins.executor.contract import Control, Site
from piloop.plugins.executor.kit.jobs import Machine, local_site, run_agent
from piloop.plugins.executor.kit.leases import Leases, Timing, Grant, Answer
from piloop.plugins.executor.kit.leases import StaleLease
from piloop.proc import kill_group
from piloop.plugins.executor.workers import Workers, WorkersExecutor
from piloop.otel import Tracer, Span, ConsoleProcessor
from piloop.plugins.runtime.contract import RuntimeFactory
from piloop.usage import UsageError
from piloop.plugins.harness.contract import Usage
from piloop.net import Route
from piloop.net.server import executor_router

from piloop.plugins.network.contract import NETWORKS, Network, NetworkHost
from piloop.plugins.network.contract import NetworkConfig, Address
from piloop.plugins.network.contract import Listener, NoCredential, Peer, Refused
from piloop.plugins.network.contract import Enrollment, NotEnrolled
from piloop.net.tokens import Caller, Tokens
from piloop.api.contract import Access
from piloop.daemon.api import REFUSALS_DOCUMENTED, Acting, Addressed, Reading, Viewed, Writing, actor_access, reader
from piloop.actor import Agent, Person, Service, CallerKind, Orchestrating, System
from piloop.plugins.network.https import Https, HttpsNetwork
from piloop.plugins.network.proxy import Proxy

from piloop.ids import Revision
from piloop.plugins.vcs.contract import VCS, Vcs, Repository, Version, Transfer, Fetch, Captured, Unsaved
from piloop.plugins.vcs.contract import Pin, Conflict
from piloop.plugins.vcs.contract import VcsError, NotARepository, UnknownRevision, CloneFailed
from piloop.plugins.vcs.contract import Part
from piloop.plugins.vcs.git import Git, GitRepository

from piloop.plugins.provisioner.contract import PROVISIONERS, ProvisionerConfig, ProvisionerHost, Provisioning
from piloop.plugins.provisioner.contract import Launch, Instance, InstanceState
from piloop.plugins.provisioner.contract import StartRefused
from piloop.plugins.provisioner.kit.conformance import check_provisioning
from piloop.plugins.provisioner.modal import Modal
from piloop.plugins.provisioner.daytona import Daytona
from piloop.plugins.provisioner.kubernetes import Kubernetes

from piloop.plugins.secrets.contract import SECRETS, SecretsProvider, SecretKey, Owner, HomeSecrets
from piloop.plugins.secrets.contract import SecretReader
from piloop.plugins.secrets.local import LocalSecrets

from piloop.plugins.leader.contract import LEADERS, Leader, LeaderConfig, LeaderHost, Term, LostTerm, Unreachable
from piloop.plugins.leader.contract import Renewal
from piloop.plugins.leader.local import LocalLeader
from piloop.plugins.leader.bucket import BucketLeader

from piloop.ids import CommentKind
from piloop.plugins.notifier.contract import NOTIFIERS, Notifier, Notice, NoticeKind, NotDelivered
from piloop.plugins.notifier.contract import MessageRef, Listens, ListenHost, Inbound, Receipt, Act
from piloop.plugins.notifier.contract import Reply, Ack, AddIdea, Edit, Accepted, Again, Declined, Foreign
from piloop.plugins.notifier.kit.slack import SlackText
from piloop.plugins.notifier.slack import Slack
from piloop.plugins.notifier.slack_app import SlackApp, SocketListener

from piloop.plugins.escalation.contract import ESCALATIONS, EscalationPolicy, EscalationView, Choice, Escalated
from piloop.plugins.escalation.contract import ToHuman, Now, At, Never
from piloop.plugins.escalation.structured import Structured
