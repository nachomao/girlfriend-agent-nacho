"""Planner safety guards & risk-tiered evolution gates ported from agent-soul.

Includes:
- 2-granularity semantic stuck-pattern detection (action+subject 3x, or action 4x without success)
- Goal abandonment with negative procedural rule learning & work queue settlement
- 80/20 verify-vs-explore practice budget
- Fruitless exploration topic exhaustion filter
- Interesting discovery surfacing queue
- Maturity gate + regression dedup/cap/rate-limit gate for self-directed evolutions
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from src.core.soul.store import SoulStore
from src.core.soul.types import (
    BUDGET_WINDOW,
    DEDUP_KEYWORD_OVERLAP_THRESHOLD,
    EXPLORE_BUDGET_RATIO,
    EXPLORE_PLANNER_ACTIONS,
    EvolutionCategory,
    EvolutionRiskLevel,
    MAX_APPLIED_EVOLUTIONS_PER_HOUR,
    MAX_RULES_PER_CATEGORY,
    PendingEvolution,
    PlannerProgress,
    utc_now_iso,
)
from src.core.soul.web_safety import extract_keywords, keyword_containment

_ACTION_PREFIX_RE = re.compile(r"^Planner step \([^)]+\): (\w+) — ")
_QUOTED_RE = re.compile(r'"([^"]+)"')
_URL_HOST_RE = re.compile(r"https?://([^\s/:]+)", re.IGNORECASE)

DISCOVERY_WORTHY_ACTIONS = {"web_search", "probe_url", "care_plan", "propose_evolution", "introspect"}

RISK_MAP: dict[str, EvolutionRiskLevel] = {
    "procedural_rule": "low",
    "probe_target": "low",
    "behavior_change": "medium",
    "planner_behavior": "high",
}

MATURITY_GATES: dict[str, dict[str, int]] = {
    "procedural_rule": {"min_verified_items": 0, "min_applied_evolutions": 0, "min_semantic_facts": 0},
    "probe_target": {"min_verified_items": 0, "min_applied_evolutions": 0, "min_semantic_facts": 0},
    "behavior_change": {"min_verified_items": 3, "min_applied_evolutions": 2, "min_semantic_facts": 15},
    "planner_behavior": {"min_verified_items": 8, "min_applied_evolutions": 5, "min_semantic_facts": 40},
}


def normalize_goal_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())[:100]


def unique_keys(items: list[str], limit: int = 50) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        k = item.strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out[-limit:]


def extract_action_from_summary(summary: str) -> str:
    m = _ACTION_PREFIX_RE.match(summary or "")
    return m.group(1) if m else "unknown"


# ---------------------------------------------------------------------------
# 1. Semantic Stuck-Pattern Detection
# ---------------------------------------------------------------------------


def detect_semantic_stuck_pattern(experiments: list[dict[str, Any]]) -> dict[str, Any]:
    """Detect loops at two granularities:
    1) Same action+subject repeating 3+ times without intervening success.
    2) Same action repeating 4+ times with varied subjects without any success.
    """
    recent = experiments[:7]
    if len(recent) < 3:
        return {"stuck": False, "pattern": None}

    pair_counts: dict[str, int] = {}
    action_counts: dict[str, int] = {}

    for exp in recent:
        summary = str(exp.get("summary", ""))
        action = extract_action_from_summary(summary)
        after = _ACTION_PREFIX_RE.sub("", summary)
        quoted_m = _QUOTED_RE.search(after)
        if quoted_m:
            keyword = quoted_m.group(1)
        else:
            words = [w for w in after.split() if len(w) > 3]
            keyword = words[0] if words else ""
        subject = keyword.lower()[:40]

        successes = exp.get("successes") or []
        is_success = bool(successes) or any(
            marker in summary for marker in ("(success)", "HTTP 200", "results.", "verified", "care_plan")
        )
        # Note: treat failures_json non-empty as explicit failure
        if exp.get("failures"):
            is_success = False

        if is_success:
            for k in list(pair_counts.keys()):
                if subject and f":{subject}" in k:
                    pair_counts.pop(k, None)
            action_counts.pop(action, None)
            continue

        if subject:
            pair_key = f"{action}:{subject}"
            pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1
        action_counts[action] = action_counts.get(action, 0) + 1

    for pair, cnt in pair_counts.items():
        if cnt >= 3:
            act, subj = pair.split(":", 1)
            return {"stuck": True, "pattern": f'{act} on "{subj}" repeated {cnt}x without success'}

    for act, cnt in action_counts.items():
        if cnt >= 4:
            return {"stuck": True, "pattern": f"{act} repeated {cnt}x with different subjects, no success"}

    return {"stuck": False, "pattern": None}


# ---------------------------------------------------------------------------
# 2. Goal Abandonment
# ---------------------------------------------------------------------------


def abandon_goal(
    store: SoulStore,
    goal: str,
    total_attempts: int,
    failure_count: int,
    reason: str,
) -> None:
    """Abandon a stalled goal cleanly: store avoidance rule, settle work queue, clear working memory."""
    now = utc_now_iso()
    goal_key = normalize_goal_key(goal)

    # 1. Learn negative procedural avoidance rule
    rule_text = (
        f'If "{goal[:120]}", then avoid repeating blindly — attempted {total_attempts} times '
        f"({failure_count} failures). Reason: {reason}"
    )
    store.store_procedural_rule(trigger_text=goal[:160], rule_text=rule_text, confidence=0.88)

    # 2. Record abandonment episode
    store.add_episodic_record(
        summary=f'Abandoned goal "{goal[:120]}" after {total_attempts} attempts ({failure_count} failures). {reason}',
        kind="abandon",
        failures=[f"abandoned:{goal_key}"],
        importance=0.65,
    )

    # 3. Clear working memory
    store.clear_working_goal()

    # 4. Settle active/queued work item
    active_item = store.get_active_work_item() or store.get_next_work_item()
    if active_item is not None:
        if "\n•" in active_item.description:
            store.complete_work_item(
                active_item.id,
                f"Partial progress before abandon: {active_item.description[-500:]}",
            )
        else:
            store.fail_work_item(active_item.id, f"Goal abandoned: {reason}")

    # 5. Reset progress & mark goal key resolved
    state = store.get_runtime_state()
    prog = state.planner_progress.model_copy()
    prog.active_goal_key = None
    prog.goal_search_count = 0
    prog.goal_probe_count = 0
    prog.goal_care_count = 0
    prog.goal_failure_count = 0
    prog.goal_total_attempts = 0
    prog.resolved_goal_keys = unique_keys(prog.resolved_goal_keys + [goal_key])
    prog.last_action = "abandon_goal"
    prog.last_outcome = "abandoned"
    prog.last_updated_at = now
    store.upsert_state({"planner_progress": prog})


# ---------------------------------------------------------------------------
# 3. Verify/Explore Practice Budget (80% verify / 20% explore)
# ---------------------------------------------------------------------------


@dataclass
class BudgetResult:
    explore_ratio: int
    should_verify: bool
    should_explore: bool


def compute_verify_explore_budget(recent_experiments: list[dict[str, Any]]) -> BudgetResult:
    recent = recent_experiments[:BUDGET_WINDOW]
    if len(recent) < 3:
        return BudgetResult(explore_ratio=0, should_verify=False, should_explore=True)

    explore_count = sum(
        1 for exp in recent if extract_action_from_summary(str(exp.get("summary", ""))) in EXPLORE_PLANNER_ACTIONS
    )
    ratio_pct = round((explore_count / len(recent)) * 100)
    cap_pct = int(EXPLORE_BUDGET_RATIO * 100)
    return BudgetResult(
        explore_ratio=ratio_pct,
        should_verify=ratio_pct > cap_pct,
        should_explore=ratio_pct < cap_pct,
    )


# ---------------------------------------------------------------------------
# 4. Fruitless Exploration Quality Filter
# ---------------------------------------------------------------------------


def count_fruitless_exploration(
    recent_experiments: list[dict[str, Any]], current_query: str
) -> dict[str, Any]:
    """Count recent web_search calls on a similar topic without a concrete follow-up."""
    current_kw = extract_keywords(current_query)
    fruitless = 0
    topic = current_query[:60]

    for exp in recent_experiments[:8]:
        summary = str(exp.get("summary", ""))
        action = extract_action_from_summary(summary)
        summary_kw = extract_keywords(summary)
        overlap = len(current_kw & summary_kw) if current_kw else 0
        same_topic = (not current_kw) or overlap >= min(2, len(current_kw))

        if action == "web_search":
            if same_topic:
                fruitless += 1
                if fruitless == 1:
                    topic = summary[:60]
        elif action in ("probe_url", "care_plan", "propose_evolution", "introspect"):
            if current_kw and same_topic:
                break

    return {"count": fruitless, "topic": topic}


# ---------------------------------------------------------------------------
# 5. Planner Outcome Progress Transition
# ---------------------------------------------------------------------------


def apply_planner_outcome(
    progress: PlannerProgress,
    *,
    action_name: str,
    outcome: str,
    working_goal: str | None = None,
    open_loop: str | None = None,
) -> PlannerProgress:
    nxt = progress.model_copy()
    now = utc_now_iso()
    nxt.last_action = action_name
    nxt.last_outcome = outcome
    nxt.last_updated_at = now

    if working_goal:
        gkey = normalize_goal_key(working_goal)
        if nxt.active_goal_key != gkey:
            nxt.active_goal_key = gkey
            nxt.goal_search_count = 0
            nxt.goal_probe_count = 0
            nxt.goal_care_count = 0
            nxt.goal_failure_count = 0
            nxt.goal_total_attempts = 0
        nxt.goal_total_attempts += 1

    if outcome == "failed":
        if working_goal:
            nxt.goal_failure_count += 1
        return nxt
    if outcome == "partial":
        return nxt

    # Success resets consecutive failure streak
    nxt.goal_failure_count = 0

    if action_name == "web_search":
        nxt.goal_search_count += 1
    elif action_name == "probe_url":
        nxt.goal_probe_count += 1
    elif action_name in ("care_plan", "propose_evolution"):
        nxt.goal_care_count += 1
        if working_goal:
            nxt.resolved_goal_keys = unique_keys(nxt.resolved_goal_keys + [normalize_goal_key(working_goal)])
        nxt.active_goal_key = None
        nxt.goal_total_attempts = 0
    elif action_name == "nudge_focus" and open_loop:
        nxt.resolved_loop_keys = unique_keys(nxt.resolved_loop_keys + [normalize_goal_key(open_loop)])
        nxt.active_loop_key = None

    return nxt


# ---------------------------------------------------------------------------
# 6. Pending Discovery Recording
# ---------------------------------------------------------------------------


def record_discovery_if_interesting(
    store: SoulStore,
    action_name: str,
    outcome: str,
    detail: str,
    experiment_id: str,
) -> None:
    if outcome != "success":
        return
    if action_name not in DISCOVERY_WORTHY_ACTIONS:
        return
    if not detail or len(detail.strip()) < 16:
        return

    importance_map = {
        "care_plan": 0.80,
        "probe_url": 0.70,
        "web_search": 0.65,
        "propose_evolution": 0.65,
        "introspect": 0.55,
    }
    store.add_discovery(
        summary=detail[:500],
        source_action=action_name,
        source_experiment_id=experiment_id,
        importance=importance_map.get(action_name, 0.55),
    )

    if action_name == "probe_url":
        m = _URL_HOST_RE.search(detail)
        domain = m.group(1) if m else "probe_url"
        store.store_procedural_rule(
            trigger_text=domain[:160],
            rule_text=f"When exploring {domain}, probe directly — it responded successfully.",
            confidence=0.75,
        )


# ---------------------------------------------------------------------------
# 7. Risk-Tiered Evolution Maturity Gate & Regression Dedup Gate
# ---------------------------------------------------------------------------


def check_maturity_gate(store: SoulStore, category: EvolutionCategory) -> tuple[bool, str]:
    gate = MATURITY_GATES.get(category)
    if not gate:
        return True, "ok"
    if all(v == 0 for v in gate.values()):
        return True, "ok"

    stats = store.get_work_item_stats()
    verified_items = stats.verified
    applied_evos = store.count_evolutions_by_status().get("applied", 0)
    semantic_facts = store.count_active_semantic_facts()

    gaps: list[str] = []
    if verified_items < gate["min_verified_items"]:
        gaps.append(f"{verified_items}/{gate['min_verified_items']} verified work items")
    if applied_evos < gate["min_applied_evolutions"]:
        gaps.append(f"{applied_evos}/{gate['min_applied_evolutions']} applied evolutions")
    if semantic_facts < gate["min_semantic_facts"]:
        gaps.append(f"{semantic_facts}/{gate['min_semantic_facts']} active semantic facts")

    if gaps:
        return False, f"{category} requires more maturity: {', '.join(gaps)}."
    return True, "ok"


def check_evolution_gate(
    store: SoulStore,
    category: EvolutionCategory,
    code: str,
    description: str,
) -> tuple[bool, str]:
    if category == "procedural_rule":
        rule_count = store.count_procedural_rules()
        if rule_count >= MAX_RULES_PER_CATEGORY:
            return False, f"Rule limit reached ({rule_count}/{MAX_RULES_PER_CATEGORY}). Supersede an existing rule instead."

        new_kw = extract_keywords(code)
        for existing in store.list_procedural_rules(limit=30):
            overlap = keyword_containment(new_kw, extract_keywords(existing.rule_text))
            if overlap >= DEDUP_KEYWORD_OVERLAP_THRESHOLD:
                return (
                    False,
                    f"Duplicate of existing rule {existing.id} ({int(overlap * 100)}% keyword overlap): {existing.rule_text[:80]}",
                )

        recent_applied = store.count_recent_applied_evolutions(within_seconds=3600)
        if recent_applied >= MAX_APPLIED_EVOLUTIONS_PER_HOUR:
            return False, f"Evolution rate limit: {recent_applied} applied in last hour."

    elif category == "probe_target":
        existing_targets = store.list_semantic_facts(subject="probe_target", limit=50)
        for fact in existing_targets:
            if code.strip() and code.strip() in fact.value_text:
                return False, f"Probe target already registered: {code[:80]}"

    return True, "ok"


def apply_evolution_proposal(store: SoulStore, evo: PendingEvolution) -> dict[str, Any]:
    """Apply an approved evolution proposal cleanly into durable soul state."""
    if evo.category == "procedural_rule":
        rule = store.store_procedural_rule(
            trigger_text=evo.description[:160],
            rule_text=evo.code[:500],
            confidence=0.65,
        )
        store.update_evolution_status(evo.id, "applied", f"Rule stored as {rule.id}")
        store.add_event(
            "evolution_applied",
            "planner",
            {"evolution_id": evo.id, "category": evo.category, "summary": f"Applied rule: {evo.description[:180]}"},
            importance=0.72,
        )
        return {"ok": True, "detail": f"Rule applied ({rule.id}): {evo.code[:100]}"}

    if evo.category == "probe_target":
        fact = store.store_semantic_fact(
            subject="probe_target",
            key_name=evo.description[:100],
            value_text=evo.code[:500],
            confidence=0.75,
            objectivity="fact",
            source_kind="evolution",
            source_ref=evo.id,
        )
        store.update_evolution_status(evo.id, "applied", f"Probe target stored as {fact.id}")
        store.add_event(
            "evolution_applied",
            "planner",
            {"evolution_id": evo.id, "category": evo.category, "summary": f"Registered probe target: {evo.code[:120]}"},
            importance=0.70,
        )
        return {"ok": True, "detail": f"Probe target registered: {evo.code[:100]}"}

    if evo.category in ("behavior_change", "planner_behavior"):
        prefix = "[behavior-change]" if evo.category == "behavior_change" else "[planner-behavior]"
        rule = store.store_procedural_rule(
            trigger_text=evo.description[:160],
            rule_text=f"{prefix} {evo.code[:450]}",
            confidence=0.80,
        )
        store.update_evolution_status(evo.id, "applied", f"Behavior rule stored as {rule.id}")
        store.add_event(
            "evolution_applied",
            "planner",
            {"evolution_id": evo.id, "category": evo.category, "summary": f"Applied {evo.category}: {evo.description[:180]}"},
            importance=0.78,
        )
        return {"ok": True, "detail": f"{evo.category} applied ({rule.id}): {evo.description[:100]}"}

    return {"ok": False, "detail": f"Unknown evolution category: {evo.category}"}
