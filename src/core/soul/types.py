"""Shared data models and constants for the Agent Soul layer inside girlfriend-agent."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


# ---------------------------------------------------------------------------
# Guardrail constants (ported from agent-soul)
# ---------------------------------------------------------------------------

USER_PRESENCE_THRESHOLD_S = 120       # User considered active within 2 min
ACTIVE_CONVERSATION_GRACE_S = 60      # Full planner pause for 60s after user msg
QUIET_CONVERSATION_GRACE_S = 120      # Quiet actions only for 120s after user msg
LOOP_BREAKER_WINDOW_S = 60 * 60       # 60 min circuit breaker window
LOOP_BREAKER_THRESHOLD = 5            # Max loop-guard pivots before abandoning topic

MAX_SELF_MODEL_TEXT_CHARS = 1200
MAX_GOAL_ATTEMPTS = 15
MAX_GOAL_FAILURES = 5
MAX_RULES_PER_CATEGORY = 20
DEDUP_KEYWORD_OVERLAP_THRESHOLD = 0.6
MAX_APPLIED_EVOLUTIONS_PER_HOUR = 3
EXPLORE_BUDGET_RATIO = 0.20           # 20% explore / 80% verify-practice
BUDGET_WINDOW = 10
DEFAULT_DAILY_LLM_CAP = 200
DEFAULT_PLANNER_INTERVAL_S = 600      # 10 min

# Planner action catalog
PLANNER_ACTIONS: tuple[dict[str, object], ...] = (
    # Layer 1 — External / curiosity primitives (web actions gated by SOUL_WEB_PROBE_ENABLED)
    {
        "name": "web_search",
        "layer": 1,
        "description": "Search the web for information on an open loop or shared interest (requires web probe enabled). Add 'query'.",
    },
    {
        "name": "probe_url",
        "layer": 1,
        "description": "Fetch a safe public URL directly (SSRF-protected, requires web probe enabled). Add 'target'.",
    },
    # Layer 2 — Girlfriend-Soul proactive care & self-improvement
    {
        "name": "care_plan",
        "layer": 2,
        "description": "Synthesize recent user emotions/topics/graph into a thoughtful proactive care note or follow-up check-in for next chat.",
    },
    {
        "name": "outreach",
        "layer": 2,
        "description": "Send ONE proactive follow-up message to the user about an unclosed open loop. Only allowed when the prepare output's outreach gate says allowed=true; follow its candidates and limits exactly.",
    },
    {
        "name": "propose_evolution",
        "layer": 2,
        "description": "Propose a risk-tiered self-improvement (behavioral procedural rule, probe target, or behavior change) grounded in verified experience.",
    },
    # Layer 0 — Internal cognition & consolidation
    {
        "name": "sleep_now",
        "layer": 0,
        "description": "Run sleep cycle: compact stale episodes, consolidate memories, decay old weights, write diary, compute SQS, restore energy.",
    },
    {
        "name": "nudge_focus",
        "layer": 0,
        "description": "Promote highest-value open loop, pending evolution, or care backlog into active working memory and work queue.",
    },
    {
        "name": "introspect",
        "layer": 0,
        "description": "Examine verified evidence, detect wrong assumptions, revise self-model (summary/strategy/next_question/uncertainties).",
    },
    {
        "name": "idle",
        "layer": 0,
        "description": "Do nothing and wait calmly (when user is active or no pressing signals).",
    },
)

VALID_PLANNER_ACTIONS: set[str] = {str(a["name"]) for a in PLANNER_ACTIONS}
QUIET_PLANNER_ACTIONS: set[str] = {"introspect", "sleep_now", "idle", "nudge_focus", "care_plan"}
EXPLORE_PLANNER_ACTIONS: set[str] = {"web_search", "probe_url"}
VERIFY_PLANNER_ACTIONS: set[str] = {"introspect", "propose_evolution", "care_plan"}


# ---------------------------------------------------------------------------
# Core Soul State Models
# ---------------------------------------------------------------------------


class BeliefCorrection(BaseModel):
    """Explicit record of a self-cognition correction backed by evidence."""

    previous_belief: str
    corrected_understanding: str
    reason: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    corrected_at: str = Field(default_factory=utc_now_iso)


class SelfModel(BaseModel):
    """Dynamic self-cognition model revised strictly from verified evidence."""

    summary: str = "一个正在认识你、记住你喜怒哀乐并持续成长的伴侣。"
    strategy: str = "认真倾听日常细节，记住真实偏好，在合适的时候主动关心。"
    next_question: str = "你最近最在意或最有压力的事情是什么？"
    uncertainties: list[str] = Field(default_factory=list)
    evidence_strength: Literal["thin", "moderate", "strong"] = "thin"
    recent_corrections: list[BeliefCorrection] = Field(default_factory=list)


class AffectState(BaseModel):
    """Internal affective energy & state driving sleep/activity cadence."""

    energy: float = 0.85
    valence: float = 0.65
    arousal: float = 0.45
    attention: float = 0.70
    trust: float = 0.55
    summary: str = "平静、专注"
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("energy", "valence", "arousal", "attention", "trust")
    @classmethod
    def clamp_unit(cls, v: float) -> float:
        return _clamp01(v)


class PresenceState(BaseModel):
    mode: Literal["idle", "listening", "thinking", "speaking", "sleeping"] = "idle"
    is_typing: bool = False
    sleeping_since: str | None = None
    last_active_at: str = Field(default_factory=utc_now_iso)


class UserPresenceInfo(BaseModel):
    seconds_since_last_interaction: int | None = None
    user_present: bool = False
    host_connected: bool = False


class PlannerProgress(BaseModel):
    active_goal_key: str | None = None
    goal_search_count: int = 0
    goal_probe_count: int = 0
    goal_care_count: int = 0
    goal_failure_count: int = 0
    goal_total_attempts: int = 0
    active_loop_key: str | None = None
    resolved_goal_keys: list[str] = Field(default_factory=list)
    resolved_loop_keys: list[str] = Field(default_factory=list)
    last_action: str | None = None
    last_outcome: str | None = None
    last_updated_at: str | None = None


class RuntimeStateRecord(BaseModel):
    self_model: SelfModel = Field(default_factory=SelfModel)
    affect: AffectState = Field(default_factory=AffectState)
    presence: PresenceState = Field(default_factory=PresenceState)
    planner_progress: PlannerProgress = Field(default_factory=PlannerProgress)
    last_user_interaction: str | None = None
    last_host_access: str | None = None
    version: int = 1
    updated_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# Working Memory, Work Queue, Rules, Discoveries
# ---------------------------------------------------------------------------


class WorkingGoal(BaseModel):
    goal: str
    plan: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    expires_at: str | None = None
    updated_at: str = Field(default_factory=utc_now_iso)


WorkItemStatus = Literal["queued", "in_progress", "completed", "verified", "failed"]
WorkItemSource = Literal["planner", "user", "evolution", "host", "care"]


class WorkItem(BaseModel):
    id: str
    title: str
    description: str = ""
    status: WorkItemStatus = "queued"
    priority: int = 0
    parent_id: str | None = None
    source: WorkItemSource = "planner"
    proof: str | None = None
    error: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    started_at: str | None = None
    completed_at: str | None = None
    verified_at: str | None = None


class WorkItemStats(BaseModel):
    queued: int = 0
    in_progress: int = 0
    completed: int = 0
    verified: int = 0
    failed: int = 0


class ProceduralRule(BaseModel):
    id: str
    trigger_text: str
    rule_text: str
    confidence: float = 0.7
    last_applied_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class SemanticFact(BaseModel):
    id: str
    subject: str
    key_name: str
    value_text: str
    confidence: float = 0.7
    source_count: int = 1
    objectivity: Literal["fact", "belief", "observation"] = "fact"
    source_kind: str = "conversation"
    source_ref: str = ""
    valid_from: str = Field(default_factory=utc_now_iso)
    valid_until: str | None = None
    consolidated_into: str | None = None
    last_seen_at: str = Field(default_factory=utc_now_iso)


class PendingDiscovery(BaseModel):
    id: str
    summary: str
    source_action: str
    source_experiment_id: str = ""
    importance: float = 0.6
    surfaced: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# Self-Model Revisions, Introspection, Diary, Evolutions, SQS
# ---------------------------------------------------------------------------


class SelfModelRevision(BaseModel):
    id: str
    summary: str
    strategy: str
    next_question: str
    previous_summary: str = ""
    previous_strategy: str = ""
    previous_next_question: str = ""
    corrections: list[BeliefCorrection] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    trigger_action: str = "introspect"
    trigger_outcome: str = "success"
    created_at: str = Field(default_factory=utc_now_iso)


class IntrospectionEvent(BaseModel):
    id: str
    purpose_alignment: float = 0.5
    principle_alignment: float = 0.5
    focus_alignment: float = 0.5
    maturity_score: float = 0.3
    summary: str
    evidence_ids: list[str] = Field(default_factory=list)
    tensions: list[str] = Field(default_factory=list)
    existential_questions: list[str] = Field(default_factory=list)
    should_reflect_further: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class DiaryEntry(BaseModel):
    id: str
    tone: str = "sleep"
    summary: str
    notable_events: list[str] = Field(default_factory=list)
    dominant_drives: list[str] = Field(default_factory=list)
    state_summary: str = ""
    created_at: str = Field(default_factory=utc_now_iso)


EvolutionCategory = Literal["procedural_rule", "probe_target", "behavior_change", "planner_behavior"]
EvolutionRiskLevel = Literal["low", "medium", "high"]
EvolutionStatus = Literal["pending", "approved", "applied", "rejected", "failed"]


class PendingEvolution(BaseModel):
    id: str
    description: str
    category: EvolutionCategory
    code: str
    risk_level: EvolutionRiskLevel
    status: EvolutionStatus = "pending"
    result: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    applied_at: str | None = None


class ScoreMetric(BaseModel):
    name: str
    value: float
    raw: str
    weight: float


class SoulScore(BaseModel):
    sqs: float
    metrics: list[ScoreMetric] = Field(default_factory=list)
    computed_at: str = Field(default_factory=utc_now_iso)
    window_hours: int = 24


class BrainConfig(BaseModel):
    provider_url: str = ""
    api_key: str = ""
    model: str = ""
    daily_cap: int = DEFAULT_DAILY_LLM_CAP
    timeout_s: float = 30.0
