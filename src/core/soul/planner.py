"""Background Autonomous Planner (后台自主规划) + Self-Scheduling Loop.

Ported from agent-soul's planner.ts, planner-actions.ts, planner-loop.ts, and evolution.ts,
adapted for girlfriend-agent and dual-mode xAI Grok Bot operation:

- Mode A (Zero extra API key — Grok Bot Routine):
    `prepare_planner_turn()` applies all safety guards (presence, goal abandonment,
    loop breaker, 80/20 budget) and returns a compact structured brief so Grok Bot
    reasons with its own Grok brain + native tools, then calls `commit_planner_turn()`.
- Mode B (Optional OpenAI/xAI-compatible API key OR standalone deterministic rules):
    `run_planner_step()` autonomously selects and executes one bounded action per cycle.
- Always-on daemon support:
    `PlannerLoop` self-schedules with exponential backoff, kill switch, and periodic DB pruning.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from datetime import datetime, timezone
from typing import Any

from src.core.soul.brain import SoulBrain, extract_json
from src.core.soul.planner_guards import (
    RISK_MAP,
    abandon_goal,
    apply_evolution_proposal,
    apply_planner_outcome,
    check_evolution_gate,
    check_maturity_gate,
    compute_verify_explore_budget,
    count_fruitless_exploration,
    detect_semantic_stuck_pattern,
    extract_action_from_summary,
    normalize_goal_key,
    record_discovery_if_interesting,
)
from src.core.soul.self_model import SelfCognitionEngine
from src.core.soul.sleep import SleepEngine
from src.core.soul.store import SoulStore
from src.core.soul.types import (
    ACTIVE_CONVERSATION_GRACE_S,
    DEFAULT_PLANNER_INTERVAL_S,
    EXPLORE_PLANNER_ACTIONS,
    EvolutionCategory,
    LOOP_BREAKER_THRESHOLD,
    LOOP_BREAKER_WINDOW_S,
    MAX_GOAL_ATTEMPTS,
    MAX_GOAL_FAILURES,
    PLANNER_ACTIONS,
    QUIET_CONVERSATION_GRACE_S,
    QUIET_PLANNER_ACTIONS,
    VALID_PLANNER_ACTIONS,
    VERIFY_PLANNER_ACTIONS,
    utc_now_iso,
)
from src.core.soul.web_safety import is_web_probe_enabled, probe_url_safe, web_search_safe

logger = logging.getLogger(__name__)

_INTERNAL_ONLY = {"introspect", "idle", "sleep_now", "nudge_focus"}
_COMPLETION_ACTIONS = {"care_plan", "propose_evolution", "probe_url"}


def _hours_since(iso_ts: str | None) -> float | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return None


class PlannerEngine:
    """Autonomous background planning engine with full agent-soul guardrails."""

    def __init__(
        self,
        store: SoulStore,
        brain: SoulBrain,
        self_cognition: SelfCognitionEngine,
        sleep_engine: SleepEngine,
        memory_engine=None,
        evolve_engine=None,
        graph_engine=None,
    ):
        self.store = store
        self.brain = brain
        self.self_cognition = self_cognition
        self.sleep_engine = sleep_engine
        self.memory_engine = memory_engine
        self.evolve_engine = evolve_engine
        self.graph_engine = graph_engine

    # ------------------------------------------------------------------
    # State Snapshot Assembly for Planning
    # ------------------------------------------------------------------

    def _read_planner_state(self) -> dict[str, Any]:
        runtime = self.store.get_runtime_state()
        user_presence = self.store.get_user_presence_info()
        working_goal = self.store.get_working_goal()
        open_loops = self.store.list_open_loops(limit=8)
        recent_experiments = self.store.list_episodic_records(kind="planner", limit=12)
        pending_evolutions = self.store.list_evolutions(statuses=["pending", "approved"], limit=10)
        active_wi = self.store.get_active_work_item()
        next_wi = None if active_wi else self.store.get_next_work_item()
        wq_stats = self.store.get_work_item_stats()
        last_sleep_hours = _hours_since(self.store.get_last_sleep_at())

        # Pull recent user emotion trend & topics from girlfriend-agent
        emotion_summary = ""
        recent_topics: list[str] = []
        if self.memory_engine is not None:
            try:
                sessions = self.memory_engine.load_recent_sessions(count=5)
                if sessions:
                    trend = self.memory_engine.compute_emotion_trend(sessions)
                    emotion_summary = trend.get("summary", "")
                    for s in sessions:
                        for t in s.topics:
                            if t not in recent_topics:
                                recent_topics.append(t)
            except Exception:
                pass

        return {
            "runtime": runtime,
            "self_model": runtime.self_model,
            "affect": runtime.affect,
            "presence": runtime.presence,
            "user_presence": user_presence,
            "progress": runtime.planner_progress,
            "working_goal": working_goal,
            "open_loops": open_loops,
            "recent_experiments": recent_experiments,
            "pending_evolutions": pending_evolutions,
            "active_wi": active_wi,
            "next_wi": next_wi,
            "wq_stats": wq_stats,
            "last_sleep_hours": last_sleep_hours,
            "emotion_summary": emotion_summary,
            "recent_topics": recent_topics[:8],
            "web_probe_enabled": is_web_probe_enabled(),
        }

    def _derive_idle_improvement_focus(self, state: dict[str, Any]) -> dict[str, Any] | None:
        # 1. User corrections waiting to be integrated
        corrections = self.store.list_episodic_records(kind="user_correction", limit=2)
        resolved_loops = set(state["progress"].resolved_loop_keys)
        for corr in corrections:
            for lp in corr.get("open_loops", []):
                if normalize_goal_key(lp) not in resolved_loops:
                    return {
                        "focus": lp[:220],
                        "source": "user",
                        "plan": [
                            "核对用户指正的具体偏差",
                            "执行自我认知修正并沉淀行为规则",
                            "在下次对话中自然体现已记住的偏好",
                        ],
                    }

        # 2. Approved evolutions ready to apply
        for evo in state["pending_evolutions"]:
            if evo.status == "approved":
                return {
                    "focus": f"推进已批准进化 ({evo.category}): {evo.description}"[:220],
                    "source": "evolution",
                    "plan": [
                        "检查已批准的进化方案",
                        "安全应用并验证效果",
                        "记录改进结果",
                    ],
                }

        # 3. Unresolved open loops from conversation
        if state["open_loops"]:
            return {
                "focus": state["open_loops"][0][:220],
                "source": "planner",
                "plan": [
                    "厘清未完成的承诺或用户牵挂的话题",
                    "准备一条有温度的后续关心或验证结论",
                    "写入待分享发现，待用户上线后自然提及",
                ],
            }

        return None

    # ------------------------------------------------------------------
    # Mode A (Grok Bot Routine) Two-Step Protocol: prepare -> commit
    # ------------------------------------------------------------------

    def prepare_planner_turn(self, *, ignore_presence: bool = False) -> dict[str, Any]:
        """Run all pre-execution guards and emit a structured planning brief for Grok Bot."""
        state = self._read_planner_state()

        # Presence state guard
        if state["presence"].mode != "idle" or state["presence"].is_typing:
            return {
                "ready": False,
                "action": "idle",
                "planner_source": "state-guard",
                "reason": f"presence:{state['presence'].mode}",
                "detail": "Planner paused because presence state is not idle.",
            }

        # User presence active grace window
        if not ignore_presence and state["user_presence"].user_present:
            sec = state["user_presence"].seconds_since_last_interaction or 0
            if sec < ACTIVE_CONVERSATION_GRACE_S:
                return {
                    "ready": False,
                    "action": "idle",
                    "planner_source": "presence-guard",
                    "reason": f"user-present:{sec}s-ago",
                    "detail": f"User interacted {sec}s ago (grace={ACTIVE_CONVERSATION_GRACE_S}s). Deferring autonomous work.",
                    "user_presence": state["user_presence"].model_dump(),
                }

        # Goal-level abandonment guard
        wg = state["working_goal"]
        if wg is not None:
            attempts = state["progress"].goal_total_attempts
            failures = state["progress"].goal_failure_count
            abandon_reason: str | None = None
            if failures >= MAX_GOAL_FAILURES:
                abandon_reason = f"{failures} consecutive failures (max {MAX_GOAL_FAILURES})"
            elif attempts >= MAX_GOAL_ATTEMPTS:
                abandon_reason = f"{attempts} total attempts (max {MAX_GOAL_ATTEMPTS})"
            if abandon_reason:
                abandon_goal(self.store, wg.goal, attempts, failures, abandon_reason)
                return {
                    "ready": True,
                    "forced_action": "introspect",
                    "planner_source": "loop-guard",
                    "reason": f"Goal abandoned ({abandon_reason}). Force introspect to reorient.",
                    "abandoned_goal": wg.goal,
                    "allowed_actions": ["introspect"],
                    "self_model": state["self_model"].model_dump(),
                }

        # Loop detection check
        stuck_check = detect_semantic_stuck_pattern(state["recent_experiments"])
        budget = compute_verify_explore_budget(state["recent_experiments"])
        autonomous_focus = self._derive_idle_improvement_focus(state)

        allowed_actions = [
            a for a in PLANNER_ACTIONS
            if state["web_probe_enabled"] or str(a["name"]) not in EXPLORE_PLANNER_ACTIONS
        ]
        if not ignore_presence and state["user_presence"].user_present:
            sec = state["user_presence"].seconds_since_last_interaction or 0
            if sec < QUIET_CONVERSATION_GRACE_S and not wg and not state["open_loops"]:
                allowed_actions = [a for a in allowed_actions if str(a["name"]) in QUIET_PLANNER_ACTIONS]

        recent_exp_lines = [f"- {e['summary'][:120]}" for e in state["recent_experiments"][:5]]
        sleep_hours_str = f"{state['last_sleep_hours']:.1f}h" if state["last_sleep_hours"] is not None else "尚未睡眠"
        prompt_lines = [
            "你是女友 Agent 的后台自主规划器。你正在用户不在线或空闲期间独立思考，请选择 ONE 个最合适的动作。",
            "",
            "## 当前状态",
            f"- 自我认知: {state['self_model'].summary}",
            f"- 当前策略: {state['self_model'].strategy}",
            f"- 待解问题: {state['self_model'].next_question}",
            f"- 精力值 Energy: {state['affect'].energy:.2f}（<0.3 建议 sleep_now）",
            f"- 距上次睡眠: {sleep_hours_str}",
            f"- 近期用户情绪趋势: {state['emotion_summary'] or '暂无'}",
            f"- 近期话题: {', '.join(state['recent_topics']) or '暂无'}",
            f"- 工作队列统计: queued={state['wq_stats'].queued}, in_progress={state['wq_stats'].in_progress}, "
            f"completed={state['wq_stats'].completed}, verified={state['wq_stats'].verified}, failed={state['wq_stats'].failed}",
        ]
        if state["active_wi"]:
            prompt_lines.append(f"- 当前进行中任务（优先推进）: [{state['active_wi'].id}] {state['active_wi'].title}")
        elif state["next_wi"]:
            prompt_lines.append(f"- 下一排队任务: [{state['next_wi'].id}] {state['next_wi'].title}")
        if wg:
            prompt_lines.append(f"- 活跃目标: {wg.goal} | 计划: {' -> '.join(wg.plan)}")
        if state["open_loops"]:
            prompt_lines.append("- 未闭环事项: " + "; ".join(state["open_loops"][:4]))
        if autonomous_focus:
            prompt_lines.append(f"- 建议优先聚焦: {autonomous_focus['focus']}")
        if stuck_check["stuck"]:
            prompt_lines.append(f"- 警告（防死循环）: 检测到重复模式 ({stuck_check['pattern']})，必须切换不同动作！")
        if budget.should_verify:
            prompt_lines.append(f"- 预算提示: 近期探索占比 {budget.explore_ratio}% 超过 20% 上限，请优先验证/反思/关怀。")

        prompt_lines.append("\n## 可选动作")
        for a in allowed_actions:
            prompt_lines.append(f"- {a['name']}: {a['description']}")
        if recent_exp_lines:
            prompt_lines.append("\n## 最近规划记录")
            prompt_lines.extend(recent_exp_lines)
        prompt_lines.append('\n请返回严格 JSON: {"action": "<name>", "reason": "<一句话原因>", "extra": {}}')

        return {
            "ready": True,
            "forced_action": None,
            "planner_source": "host-prepared",
            "user_presence": state["user_presence"].model_dump(),
            "affect": state["affect"].model_dump(),
            "self_model": state["self_model"].model_dump(),
            "working_goal": wg.model_dump() if wg else None,
            "active_work_item": state["active_wi"].model_dump() if state["active_wi"] else None,
            "next_work_item": state["next_wi"].model_dump() if state["next_wi"] else None,
            "work_queue_stats": state["wq_stats"].model_dump(),
            "open_loops": state["open_loops"],
            "emotion_summary": state["emotion_summary"],
            "recent_topics": state["recent_topics"],
            "stuck_check": stuck_check,
            "budget": {
                "explore_ratio": budget.explore_ratio,
                "should_verify": budget.should_verify,
                "should_explore": budget.should_explore,
            },
            "suggested_focus": autonomous_focus,
            "allowed_actions": [str(a["name"]) for a in allowed_actions],
            "planner_prompt": "\n".join(prompt_lines),
        }

    def commit_planner_turn(
        self,
        *,
        action: str,
        reason: str,
        outcome: str = "success",
        detail: str = "",
        discovery: str = "",
        new_goal: str = "",
        goal_plan: list[str] | None = None,
        planner_source: str = "host",
    ) -> dict[str, Any]:
        """Record an externally reasoned/executed planner action (e.g., from a Grok Bot Routine)."""
        act = action.strip().lower()
        if act not in VALID_PLANNER_ACTIONS:
            return {"ok": False, "error": f"Invalid planner action '{action}'. Must be one of {sorted(VALID_PLANNER_ACTIONS)}."}

        state = self._read_planner_state()
        if new_goal:
            self.store.set_working_goal(new_goal, plan=goal_plan or [])
            active = self.store.get_active_work_item()
            if not active or new_goal[:30].lower() not in active.title.lower():
                self.store.create_work_item(
                    title=new_goal,
                    description=" -> ".join(goal_plan or [reason]),
                    source="host",
                    priority=2,
                )

        return self._record_step_result(
            state=state,
            action_name=act,
            reason=reason,
            outcome=outcome if outcome in ("success", "partial", "failed") else "success",
            detail=detail or discovery or reason,
            planner_source=planner_source,
            explicit_discovery=discovery or None,
        )

    # ------------------------------------------------------------------
    # Full Autonomous Step (Mode B LLM or Deterministic Rules + Guards)
    # ------------------------------------------------------------------

    def run_planner_step(self, *, ignore_presence: bool = False) -> dict[str, Any]:
        """Execute one complete, guarded autonomous planning cycle."""
        state = self._read_planner_state()

        # 1. Presence state guard
        if state["presence"].mode != "idle" or state["presence"].is_typing:
            return {
                "ok": True,
                "executed": False,
                "action": "idle",
                "reason": f"presence:{state['presence'].mode}",
                "outcome": "partial",
                "planner_source": "state-guard",
                "detail": "Planner paused by presence state.",
            }

        # 2. User presence active grace window
        if not ignore_presence and state["user_presence"].user_present:
            sec = state["user_presence"].seconds_since_last_interaction or 0
            if sec < ACTIVE_CONVERSATION_GRACE_S:
                return {
                    "ok": True,
                    "executed": False,
                    "action": "idle",
                    "reason": f"user-present:{sec}s-ago",
                    "outcome": "partial",
                    "planner_source": "presence-guard",
                    "detail": f"User active {sec}s ago. Planner deferred to avoid interference.",
                    "user_presence": state["user_presence"].model_dump(),
                }

        # 3. Goal-level abandonment guard
        wg = state["working_goal"]
        if wg is not None:
            attempts = state["progress"].goal_total_attempts
            failures = state["progress"].goal_failure_count
            should_abandon: str | None = None
            if failures >= MAX_GOAL_FAILURES:
                should_abandon = f"{failures} consecutive failures (max {MAX_GOAL_FAILURES})"
            elif attempts >= MAX_GOAL_ATTEMPTS:
                should_abandon = f"{attempts} total attempts (max {MAX_GOAL_ATTEMPTS})"

            if should_abandon:
                abandon_goal(self.store, wg.goal, attempts, failures, should_abandon)
                exec_res = self._execute_action("introspect", {}, state)
                exp_id = self.store.add_episodic_record(
                    summary=f'Goal abandoned ({should_abandon}): "{wg.goal[:100]}". Forced introspect to reorient.',
                    kind="planner",
                    failures=[f"abandoned:{normalize_goal_key(wg.goal)}"],
                    importance=0.72,
                )
                return {
                    "ok": True,
                    "executed": True,
                    "action": "introspect",
                    "reason": f"Goal abandoned: {should_abandon}. Reorienting.",
                    "outcome": "success" if exec_res["ok"] else "partial",
                    "experiment_id": exp_id,
                    "planner_source": "loop-guard",
                    "detail": exec_res["detail"],
                    "abandoned": wg.goal,
                }

        recent_actions = [extract_action_from_summary(e["summary"]) for e in state["recent_experiments"][:3]]
        is_stuck = len(recent_actions) >= 3 and len(set(recent_actions)) == 1
        autonomous_focus = self._derive_idle_improvement_focus(state)

        # 4. Decide action (LLM if configured, else deterministic rules)
        planner_source = "rules-fallback"
        decision = self._plan_with_llm(state, is_stuck, autonomous_focus)
        if decision is not None:
            planner_source = "llm"
        else:
            decision = self._plan_with_rules(state, is_stuck, autonomous_focus)

        action_name = decision["action"]
        reason = decision["reason"]
        extra: dict[str, Any] = dict(decision.get("extra") or {})

        # 5. Semantic stuck-pattern detection + circuit breaker
        stuck_check = detect_semantic_stuck_pattern(state["recent_experiments"])
        if stuck_check["stuck"] and action_name not in ("sleep_now", "idle"):
            lg_count = self.store.count_recent_loop_guards(LOOP_BREAKER_WINDOW_S)
            if lg_count >= LOOP_BREAKER_THRESHOLD:
                topic = stuck_check["pattern"] or "unknown topic"
                abandon_goal(
                    self.store,
                    f"Stuck on: {topic}",
                    lg_count,
                    lg_count,
                    f"stuck loop ({lg_count} pivots without progress)",
                )
                action_name = "idle"
                reason = f'Circuit breaker: abandoned stuck topic "{topic}" after {lg_count} failed pivots.'
                extra = {}
                planner_source = "loop-guard"
            else:
                pivot = self._pick_pivot_action(action_name, recent_actions, state["web_probe_enabled"])
                reason = f"Stuck detected ({stuck_check['pattern']}). Pivoting {action_name} -> {pivot}."
                action_name = pivot
                extra = {}
                planner_source = "loop-guard"

        # 6. User-present quiet-mode downgrade
        sec_ago = state["user_presence"].seconds_since_last_interaction
        active_initiative = (wg is not None) or bool(state["open_loops"])
        if (
            not ignore_presence
            and state["user_presence"].user_present
            and sec_ago is not None
            and sec_ago < QUIET_CONVERSATION_GRACE_S
            and action_name not in QUIET_PLANNER_ACTIONS
            and not active_initiative
        ):
            action_name = "idle"
            reason = f"User present ({sec_ago}s ago). Deferred noisy action."
            extra = {}
            planner_source = "presence-guard"

        # 7. Practice/verify 80/20 budget enforcement
        if wg is None and not state["user_presence"].user_present and planner_source != "presence-guard":
            budget = compute_verify_explore_budget(state["recent_experiments"])
            if budget.should_verify and action_name in EXPLORE_PLANNER_ACTIONS:
                action_name = "introspect"
                reason = f"Practice budget: {budget.explore_ratio}% explore exceeds 20% cap. Reflecting instead."
                extra = {}
                planner_source = "rules-fallback"

        # 8. Fruitless exploration quality filter
        if wg is None and action_name == "web_search":
            fruitless = count_fruitless_exploration(
                state["recent_experiments"],
                str(extra.get("query") or extra.get("target") or ""),
            )
            if fruitless["count"] >= 3:
                action_name = "introspect"
                reason = f"{fruitless['count']} searches on '{fruitless['topic']}' had no concrete follow-up. Reflecting."
                extra = {}
                planner_source = "rules-fallback"

        # 9. Prioritize concrete idle improvement backlog over generic idle
        if (
            wg is None
            and not state["user_presence"].user_present
            and autonomous_focus is not None
            and action_name in ("idle", "web_search", "probe_url")
        ):
            action_name = "nudge_focus"
            reason = f"Prioritizing concrete backlog: {autonomous_focus['focus']}"
            extra = {
                "focus": autonomous_focus["focus"],
                "source": autonomous_focus["source"],
                "plan": autonomous_focus["plan"],
            }
            planner_source = "rules-fallback"

        # 10. Execute chosen action
        exec_res = self._execute_action(action_name, extra, state)
        outcome = "success" if exec_res["ok"] else ("partial" if action_name == "idle" else "failed")

        return self._record_step_result(
            state=state,
            action_name=action_name,
            reason=reason,
            outcome=outcome,
            detail=exec_res["detail"],
            planner_source=planner_source,
            action_payload=exec_res,
        )

    def _record_step_result(
        self,
        *,
        state: dict[str, Any],
        action_name: str,
        reason: str,
        outcome: str,
        detail: str,
        planner_source: str,
        action_payload: dict[str, Any] | None = None,
        explicit_discovery: str | None = None,
    ) -> dict[str, Any]:
        wg = state["working_goal"]
        open_loops = state["open_loops"]

        progress_update = apply_planner_outcome(
            state["progress"],
            action_name=action_name,
            outcome=outcome,
            working_goal=wg.goal if wg else None,
            open_loop=open_loops[0] if open_loops else None,
        )

        # Modest energy consumption for non-sleep/non-idle actions
        affect_patch: dict[str, Any] = {}
        if action_name not in ("idle", "sleep_now"):
            new_energy = max(0.05, round(state["affect"].energy - 0.08, 3))
            affect_patch = {"energy": new_energy, "updated_at": utc_now_iso()}

        patch: dict[str, Any] = {"planner_progress": progress_update}
        if affect_patch:
            patch["affect"] = affect_patch
        self.store.upsert_state(patch)

        # Work queue transitions
        if action_name not in ("idle", "nudge_focus"):
            wi = state["active_wi"] or state["next_wi"]
            if wi is not None:
                if wi.status == "queued":
                    self.store.start_work_item(wi.id)
                if outcome == "success" and action_name in _COMPLETION_ACTIONS and detail:
                    self.store.complete_work_item(wi.id, detail[:500])
                elif outcome == "success" and detail:
                    self.store.append_work_item_progress(wi.id, f"{action_name}: {detail[:200]}")

        # Record episodic experiment
        exp_id = self.store.add_episodic_record(
            summary=f"Planner step ({planner_source}): {action_name} — {reason}" + (f" | {detail}" if detail else ""),
            kind="planner",
            successes=[action_name] if outcome == "success" else [],
            failures=[action_name] if outcome == "failed" else [],
            importance=0.62,
        )

        # Record soul event (skip idle noise)
        if action_name != "idle":
            self.store.add_event(
                "planner_step",
                "planner",
                {
                    "action": action_name,
                    "outcome": outcome,
                    "planner_source": planner_source,
                    "reason": reason,
                    "detail": detail[:300],
                    "experiment_id": exp_id,
                    "summary": f"Autonomous {action_name} ({outcome}): {reason}"[:280],
                },
                planner_source=planner_source,
                importance=0.72 if outcome == "success" else 0.58,
            )

        # Surface discovery for next user chat if interesting
        disc_text = explicit_discovery or detail
        record_discovery_if_interesting(self.store, action_name, outcome, disc_text, exp_id)

        result: dict[str, Any] = {
            "ok": True,
            "executed": action_name != "idle",
            "action": action_name,
            "reason": reason,
            "outcome": outcome,
            "experiment_id": exp_id,
            "planner_source": planner_source,
            "detail": detail,
            "user_presence": state["user_presence"].model_dump(),
        }
        if action_payload is not None:
            result["action_result"] = action_payload
        return result

    # ------------------------------------------------------------------
    # LLM Decision Layer & Rules Fallback
    # ------------------------------------------------------------------

    def _plan_with_llm(
        self,
        state: dict[str, Any],
        is_stuck: bool,
        autonomous_focus: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if not self.brain.is_configured():
            return None
        prep = self.prepare_planner_turn(ignore_presence=True)
        if not prep.get("ready") or not prep.get("planner_prompt"):
            return None

        sys_prompt = (
            "You are the autonomous background planner for a persistent companion agent. "
            "Pick ONE concrete, bounded action from the allowed list. "
            'Return strict JSON: {"action": "<name>", "reason": "<one sentence>", "extra": {}}'
        )
        if is_stuck:
            sys_prompt += "\nWARNING: You repeated the same action. Pick something DIFFERENT."

        resp = self.brain.generate(sys_prompt, prep["planner_prompt"], temperature=0.4, max_tokens=400)
        if resp is None:
            return None

        parsed = extract_json(resp["text"])
        if not parsed:
            return None

        act = str(parsed.get("action", "")).strip().lower()
        if act == "search":
            act = "web_search"
        elif act == "explore":
            act = "probe_url"
        if act not in VALID_PLANNER_ACTIONS:
            return None
        if act in EXPLORE_PLANNER_ACTIONS and not state["web_probe_enabled"]:
            return None

        extra = parsed.get("extra") if isinstance(parsed.get("extra"), dict) else {}
        for k in ("query", "target", "focus", "goal"):
            if k in parsed and isinstance(parsed[k], str) and k not in extra:
                extra[k] = parsed[k]

        return {
            "action": act,
            "reason": str(parsed.get("reason") or "LLM planner selected this action.")[:240],
            "extra": extra,
        }

    def _plan_with_rules(
        self,
        state: dict[str, Any],
        is_stuck: bool,
        autonomous_focus: dict[str, Any] | None,
    ) -> dict[str, Any]:
        # 1. Low energy or overdue sleep -> sleep_now
        if state["affect"].energy < 0.25 or (
            state["last_sleep_hours"] is not None and state["last_sleep_hours"] > 18 and state["affect"].energy < 0.5
        ):
            return {"action": "sleep_now", "reason": "Energy low or sleep overdue. (rules)", "extra": {}}

        # 2. Loop or consecutive failures -> introspect
        if is_stuck or state["progress"].goal_failure_count >= 2:
            return {"action": "introspect", "reason": "Repeated pattern or failures detected; reflecting. (rules)", "extra": {}}

        # 3. Active working goal stage progression
        wg = state["working_goal"]
        if wg is not None:
            if state["web_probe_enabled"] and state["progress"].goal_search_count == 0:
                return {
                    "action": "web_search",
                    "reason": f"Gather grounded info for active goal: {wg.goal[:70]}. (rules)",
                    "extra": {"query": wg.goal},
                }
            if state["progress"].goal_care_count == 0:
                return {
                    "action": "care_plan",
                    "reason": f"Turn active goal '{wg.goal[:60]}' into concrete companion care/action. (rules)",
                    "extra": {"focus": wg.goal},
                }
            return {"action": "introspect", "reason": "Active goal progressed; reflect and verify. (rules)", "extra": {}}

        # 4. Concrete idle improvement backlog (user correction, approved evo, open loop)
        if autonomous_focus is not None:
            return {
                "action": "nudge_focus",
                "reason": f"Promote highest-value backlog ({autonomous_focus['source']}) to working goal. (rules)",
                "extra": autonomous_focus,
            }

        # 5. Recent user emotions/topics -> craft proactive care plan
        if state["recent_topics"] or state["emotion_summary"]:
            return {
                "action": "care_plan",
                "reason": "Synthesize recent user mood and topics into a thoughtful proactive check-in. (rules)",
                "extra": {},
            }

        # 6. Enough experiments -> propose a behavioral rule evolution
        pending_cnt = len(state["pending_evolutions"])
        if pending_cnt < 2 and len(state["recent_experiments"]) >= 3:
            return {
                "action": "propose_evolution",
                "reason": "Convert recent verified experience into a behavioral improvement proposal. (rules)",
                "extra": {},
            }

        # 7. Default: evidence-gated introspection (will cleanly defer if 0 evidence)
        return {"action": "introspect", "reason": "Review verified evidence and check self-model alignment. (rules)", "extra": {}}

    @staticmethod
    def _pick_pivot_action(current_action: str, recent_actions: list[str], web_enabled: bool) -> str:
        avoided = {current_action, *recent_actions, *_INTERNAL_ONLY}
        candidates = [
            str(a["name"])
            for a in PLANNER_ACTIONS
            if str(a["name"]) not in avoided
            and (web_enabled or str(a["name"]) not in EXPLORE_PLANNER_ACTIONS)
        ]
        if candidates:
            return random.choice(candidates)
        return "care_plan" if current_action != "care_plan" else "propose_evolution"

    # ------------------------------------------------------------------
    # Action Execution
    # ------------------------------------------------------------------

    def _execute_action(self, action: str, extra: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        if action == "nudge_focus":
            return self._exec_nudge_focus(extra, state)
        if action == "care_plan":
            return self._exec_care_plan(extra, state)
        if action == "introspect":
            res = self.self_cognition.run_introspect()
            return {"ok": bool(res.get("ok", True)), "detail": str(res.get("detail") or "Introspection finished."), "data": res}
        if action == "sleep_now":
            res = self.sleep_engine.run_sleep_cycle()
            return {"ok": bool(res.get("ok", True)), "detail": str(res.get("detail") or "Sleep completed."), "data": res}
        if action == "propose_evolution":
            return self.propose_evolution(
                description=extra.get("description"),
                category=extra.get("category"),
                code=extra.get("code"),
            )
        if action == "web_search":
            return self._exec_web_search(extra, state)
        if action == "probe_url":
            return self._exec_probe_url(extra)
        return {"ok": True, "detail": "idle — waiting calmly"}

    def _exec_nudge_focus(self, extra: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        note = str(extra.get("focus") or (state["open_loops"][0] if state["open_loops"] else "保持关注用户近期状态与未完成话题"))
        raw_plan = extra.get("plan")
        plan = raw_plan if isinstance(raw_plan, list) else [
            "梳理未解决的关注点",
            "准备有价值的行动或温柔回应",
            "记录验证结果并沉淀经验",
        ]
        source = str(extra.get("source") or "planner")
        if source not in ("planner", "user", "evolution", "host", "care"):
            source = "planner"

        self.store.set_working_goal(note, plan=[str(x) for x in plan][:5], decisions=[f"source:{source}"])
        active = self.store.get_active_work_item()
        if not active or note[:30].lower() not in active.title.lower():
            priority = 5 if source == "user" else (3 if source == "evolution" else 1)
            self.store.create_work_item(
                title=note,
                description=" -> ".join(str(x) for x in plan),
                source=source,  # type: ignore[arg-type]
                priority=priority,
            )
        return {"ok": True, "detail": f"Focused on: {note[:100]} | plan: {' -> '.join(str(x) for x in plan)[:140]}"}

    def _exec_care_plan(self, extra: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Girlfriend-specific autonomous action: prepare a genuine, grounded proactive check-in."""
        focus = str(extra.get("focus") or "").strip()
        topics = state["recent_topics"]
        emotion = state["emotion_summary"]
        self_model = state["self_model"]

        # Optional LLM crafting if Mode B brain configured
        if self.brain.is_configured():
            resp = self.brain.generate(
                "你是温柔真诚的伴侣，在用户暂时不在线时思考下次聊天如何自然关心对方。用1-2句简短中文写下准备好的关心想法，不要油腻或模板化。",
                f"焦点: {focus or '近期互动'}\n近期话题: {', '.join(topics) or '日常'}\n情绪趋势: {emotion or '平稳'}\n当前策略: {self_model.strategy}",
                temperature=0.6,
                max_tokens=180,
            )
            if resp and resp.get("text"):
                note = resp["text"].strip()[:240]
                self.store.store_semantic_fact(
                    subject="care_plan",
                    key_name=(focus or (topics[0] if topics else "daily_care"))[:60],
                    value_text=note,
                    confidence=0.75,
                    objectivity="observation",
                    source_kind="planner_care",
                )
                return {"ok": True, "detail": f"准备了下次聊天的关心思路：{note}"}

        if focus:
            note = f"记挂着「{focus[:80]}」，下次用户上线时自然问问进展，先共情再给建议。"
        elif topics and ("负面" in emotion or "negative" in emotion):
            note = f"注意到对方最近围绕「{topics[0]}」有些压力，下次聊天先轻声安抚、别急着讲道理。"
        elif topics:
            note = f"想起最近聊过「{'、'.join(topics[:2])}」，下次可以顺着这个话题自然延展一下。"
        else:
            note = f"保持留意：{self_model.next_question[:100]}"

        self.store.store_semantic_fact(
            subject="care_plan",
            key_name=(focus or (topics[0] if topics else "daily_care"))[:60],
            value_text=note,
            confidence=0.70,
            objectivity="observation",
            source_kind="planner_care",
        )
        return {"ok": True, "detail": note}

    def _exec_web_search(self, extra: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        query = str(extra.get("query") or state["self_model"].next_question or "interesting daily topic")
        res = web_search_safe(query)
        if not res["ok"]:
            return {"ok": False, "detail": f"web_search failed: {res.get('error', 'unknown')}"}
        results = res.get("results", [])
        for r in results[:3]:
            self.store.store_semantic_fact(
                subject="web_search",
                key_name=str(r.get("title", query))[:100],
                value_text=f"{str(r.get('snippet', ''))[:220]} [{r.get('url', '')}]",
                confidence=0.65,
                objectivity="observation",
                source_kind="planner_web_search",
                source_ref=query[:120],
            )
        summary = f'Web search "{query[:60]}": {len(results)} results.'
        if results:
            summary += f" Top: {results[0].get('title', '')[:80]}"
        return {"ok": True, "detail": summary}

    def _exec_probe_url(self, extra: dict[str, Any]) -> dict[str, Any]:
        url = str(extra.get("target") or "").strip()
        if not url:
            return {"ok": False, "detail": "probe_url requires a target URL."}
        res = probe_url_safe(url)
        if not res["ok"]:
            return {"ok": False, "detail": f"probe_url blocked/failed: {res.get('error', res.get('status'))}"}
        detail = f"Probed {url[:100]}: HTTP {res['status']} in {res['elapsed_ms']}ms."
        self.store.store_semantic_fact(
            subject="probe_url",
            key_name=url[:100],
            value_text=f"{detail} {res['text'][:240]}",
            confidence=0.78,
            objectivity="observation",
            source_kind="planner_probe",
            source_ref=url[:160],
        )
        return {"ok": True, "detail": detail}

    # ------------------------------------------------------------------
    # Risk-Tiered Self-Directed Evolution
    # ------------------------------------------------------------------

    def propose_evolution(
        self,
        *,
        description: str | None = None,
        category: str | None = None,
        code: str | None = None,
    ) -> dict[str, Any]:
        """Propose a risk-tiered evolution (low -> gated auto-apply; medium/high -> awaits approval)."""
        pending_count = len(self.store.list_evolutions(statuses=["pending", "approved"], limit=10))
        if pending_count >= 5:
            return {"ok": False, "detail": f"Too many pending evolutions ({pending_count}). Resolve existing ones first."}

        # If caller didn't supply proposal explicitly, derive from LLM or verified evidence
        if not description or not code:
            derived = self._derive_evolution_proposal()
            if derived is None:
                return {"ok": False, "detail": "No actionable capability/behavior gap found to propose."}
            description = description or derived["description"]
            category = category or derived["category"]
            code = code or derived["code"]

        cat: EvolutionCategory = (
            category if category in RISK_MAP else "procedural_rule"  # type: ignore[assignment]
        )

        # Maturity gate
        mat_ok, mat_reason = check_maturity_gate(self.store, cat)
        if not mat_ok:
            return {"ok": False, "detail": f"Evolution blocked by maturity gate: {mat_reason}"}

        risk = RISK_MAP[cat]
        initial_status = "approved" if risk == "low" else "pending"
        evo = self.store.create_evolution(
            description=description,
            category=cat,
            code=code,
            risk_level=risk,
            status=initial_status,
        )
        self.store.add_event(
            "evolution_proposed",
            "planner",
            {
                "evolution_id": evo.id,
                "category": cat,
                "risk_level": risk,
                "status": initial_status,
                "summary": f"Proposed {cat} ({risk}): {description[:180]}",
            },
            importance=0.70 if risk == "high" else 0.62,
        )

        # Low-risk: run regression gate and auto-apply if passed
        if risk == "low":
            gate_ok, gate_reason = check_evolution_gate(self.store, cat, code, description)
            if not gate_ok:
                self.store.update_evolution_status(evo.id, "rejected", gate_reason)
                return {"ok": False, "evolution_id": evo.id, "status": "rejected", "detail": f"Evolution rejected by gate: {gate_reason}"}
            applied = apply_evolution_proposal(self.store, evo)
            return {
                "ok": applied["ok"],
                "evolution_id": evo.id,
                "status": "applied" if applied["ok"] else "failed",
                "detail": f"Proposed + auto-applied ({cat}): {description[:100]}. {applied['detail']}",
            }

        return {
            "ok": True,
            "evolution_id": evo.id,
            "status": "pending",
            "risk_level": risk,
            "detail": f"Proposed {risk}-risk evolution ({cat}): {description[:140]}. Awaiting user approval.",
        }

    def approve_evolution(self, evo_id: str) -> dict[str, Any]:
        evo = self.store.get_evolution(evo_id)
        if evo is None:
            return {"ok": False, "detail": f"Evolution '{evo_id}' not found."}
        if evo.status not in ("pending", "approved"):
            return {"ok": False, "detail": f"Evolution '{evo_id}' already in status '{evo.status}'."}
        gate_ok, gate_reason = check_evolution_gate(self.store, evo.category, evo.code, evo.description)
        if not gate_ok:
            self.store.update_evolution_status(evo.id, "rejected", gate_reason)
            return {"ok": False, "detail": f"Approval blocked by regression gate: {gate_reason}"}
        self.store.update_evolution_status(evo.id, "approved", "Approved by user")
        applied = apply_evolution_proposal(self.store, evo)
        return {"ok": applied["ok"], "evolution_id": evo.id, "status": "applied" if applied["ok"] else "failed", "detail": applied["detail"]}

    def reject_evolution(self, evo_id: str, reason: str = "Rejected by user") -> dict[str, Any]:
        evo = self.store.get_evolution(evo_id)
        if evo is None:
            return {"ok": False, "detail": f"Evolution '{evo_id}' not found."}
        self.store.update_evolution_status(evo.id, "rejected", reason)
        return {"ok": True, "evolution_id": evo.id, "status": "rejected", "detail": f"Rejected {evo.id}: {reason}"}

    def _derive_evolution_proposal(self) -> dict[str, str] | None:
        self_model = self.store.get_self_model()
        failures = self.store.list_episodic_records(only_failures=True, limit=5)
        corrections = self.store.list_episodic_records(kind="user_correction", limit=3)
        existing_rules = self.store.list_procedural_rules(limit=6)

        if self.brain.is_configured():
            resp = self.brain.generate(
                'Propose ONE grounded behavioral improvement JSON: {"description": "...", "category": "procedural_rule|behavior_change", "code": "..."}. If no real gap, set description to "none".',
                f"Strategy: {self_model.strategy}\n"
                f"Failures: {[f['summary'][:100] for f in failures]}\n"
                f"Corrections: {[c['summary'][:100] for c in corrections]}\n"
                f"Existing rules: {[r.rule_text[:80] for r in existing_rules]}",
                temperature=0.3,
                max_tokens=300,
            )
            if resp:
                parsed = extract_json(resp["text"])
                if parsed and parsed.get("description") and parsed.get("description") != "none" and parsed.get("code"):
                    return {
                        "description": str(parsed["description"])[:300],
                        "category": str(parsed.get("category") or "procedural_rule"),
                        "code": str(parsed["code"])[:1000],
                    }

        if corrections:
            c = corrections[0]
            return {
                "description": f"固化用户指正：{c['summary'][:80]}",
                "category": "procedural_rule",
                "code": f"遇到类似情境时严格遵循：{c['summary'][:200]}",
            }
        if failures:
            f = failures[0]
            return {
                "description": f"避免重复失误：{f['summary'][:80]}",
                "category": "procedural_rule",
                "code": f"当再次遇到相似目标时，先核验前置条件，避免重复失败：{f['summary'][:160]}",
            }
        return None


# ---------------------------------------------------------------------------
# Self-Scheduling Async Background Daemon Loop (ported from planner-loop.ts)
# ---------------------------------------------------------------------------


class PlannerLoop:
    """Self-scheduling background planner loop with exponential backoff and kill switch."""

    MAX_BACKOFF_S = 3600
    PRUNE_EVERY_N_CYCLES = 10

    def __init__(
        self,
        planner: PlannerEngine,
        *,
        interval_s: float | None = None,
        disabled: bool | None = None,
        initial_delay_s: float = 5.0,
    ):
        self.planner = planner
        self.interval_s = float(
            interval_s
            if interval_s is not None
            else os.environ.get("SOUL_PLANNER_INTERVAL_S", str(DEFAULT_PLANNER_INTERVAL_S))
        )
        env_disabled = os.environ.get("SOUL_PLANNER_DISABLED", "false").strip().lower() in ("1", "true", "yes")
        self.disabled = env_disabled if disabled is None else disabled
        self.initial_delay_s = initial_delay_s
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.consecutive_failures = 0
        self.cycle_count = 0

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="girlfriend-soul-planner-loop")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run_loop(self) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=self.initial_delay_s)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            kill_switch = self.disabled or os.environ.get("SOUL_PLANNER_DISABLED", "false").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            if not kill_switch:
                try:
                    await asyncio.to_thread(self.planner.run_planner_step)
                    self.cycle_count += 1
                    if self.cycle_count % self.PRUNE_EVERY_N_CYCLES == 0:
                        self.planner.store.prune_oversized_tables()
                    self.consecutive_failures = 0
                except Exception as exc:
                    self.consecutive_failures += 1
                    logger.warning("PlannerLoop cycle failed (#%d): %s", self.consecutive_failures, exc)

            delay = (
                min(self.MAX_BACKOFF_S, self.interval_s * (2 ** self.consecutive_failures))
                if self.consecutive_failures > 0
                else self.interval_s
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                continue
