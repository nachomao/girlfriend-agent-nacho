"""Compact Soul Context Builder (~800-token markdown + structured JSON).

Ported from agent-soul's context-builder.ts and designed to seamlessly inject into
girlfriend-agent's ChatService AND serve Grok Bot's `context` command / `/soul/context`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.core.soul.store import SoulStore
from src.core.soul.types import utc_now_iso


def format_time_since(iso_ts: str | None) -> str:
    if not iso_ts:
        return "尚未记录上次互动。"
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return "时间未知"
    if secs < 60:
        return f"{secs} 秒前"
    mins = secs // 60
    if mins < 60:
        return f"{mins} 分钟前"
    hours = mins // 60
    if hours < 48:
        return f"{hours} 小时前"
    days = hours // 24
    return f"{days} 天前"


def build_soul_context(
    store: SoulStore,
    *,
    max_chars: int = 3200,
    surface_discoveries: bool = False,
) -> dict[str, Any]:
    """Assemble full structured soul state + compact markdown prompt."""
    runtime = store.get_runtime_state()
    self_model = runtime.self_model
    time_since = format_time_since(runtime.last_user_interaction)
    working_goal = store.get_working_goal()
    active_wi = store.get_active_work_item()
    wq_stats = store.get_work_item_stats()
    recent_done = store.get_recently_completed_work_items(limit=3)
    discoveries = store.list_pending_discoveries(unsurfaced_only=True, limit=4)
    rules = store.list_procedural_rules(limit=5)
    facts = store.list_semantic_facts(active_only=True, limit=8)
    recent_diary = store.list_diary_entries(limit=2)
    recent_intros = store.list_introspection_events(limit=2)
    open_loops = store.list_open_loops(limit=4)

    open_questions: list[str] = []
    if self_model.next_question:
        open_questions.append(self_model.next_question)
    for intro in recent_intros:
        for q in intro.existential_questions:
            if q and q not in open_questions and len(open_questions) < 4:
                open_questions.append(q)

    if surface_discoveries and discoveries:
        store.mark_discoveries_surfaced([d.id for d in discoveries])

    # Render compact markdown prompt
    lines: list[str] = ["## 灵魂自我认知与后台记忆 (Soul Context)", ""]

    lines.append("### 自我认知 (Self-Model)")
    lines.append(f"- 自我定位：{self_model.summary}")
    lines.append(f"- 当前陪伴策略：{self_model.strategy}")
    lines.append(f"- 证据置信度：{self_model.evidence_strength}")
    if self_model.uncertainties:
        lines.append("- 已知待确认点：" + "；".join(self_model.uncertainties[:3]))
    if self_model.recent_corrections:
        lines.append("- 近期自我认知修正（严格遵守）：")
        for c in self_model.recent_corrections[:3]:
            lines.append(f"  - 原误解「{c.previous_belief[:60]}」→ 修正为「{c.corrected_understanding[:80]}」")
    lines.append("")

    lines.append("### 时间连续性与后台思考")
    lines.append(f"- 距上次对话：{time_since} | 精力：{runtime.affect.energy:.2f}")
    if discoveries:
        lines.append("- 你不在时我主动记挂/整理的内容（可在合适时机自然提起，不必生硬播报）：")
        for d in discoveries:
            lines.append(f"  - [{d.source_action}] {d.summary[:160]}")
    lines.append("")

    if working_goal is not None:
        lines.append("### 当前后台目标 (Active Goal)")
        lines.append(f"- 目标：{working_goal.goal}")
        if working_goal.plan:
            lines.append("- 步骤：" + " -> ".join(working_goal.plan[:4]))
        lines.append("")

    total_wq = wq_stats.queued + wq_stats.in_progress + wq_stats.completed + wq_stats.verified + wq_stats.failed
    if total_wq > 0:
        lines.append("### 后台工作队列")
        if active_wi:
            lines.append(f"- 进行中：{active_wi.title}")
        lines.append(
            f"- 队列统计：待办 {wq_stats.queued} / 进行中 {wq_stats.in_progress} / 已完成 {wq_stats.completed + wq_stats.verified}"
        )
        for item in recent_done[:2]:
            lines.append(f"  - 已完成：{item.title[:80]}")
        lines.append("")

    if rules:
        lines.append("### 已沉淀行为规则 (Behavioral Rules)")
        for r in rules:
            lines.append(f"- 当「{r.trigger_text[:50]}」时：{r.rule_text[:120]}")
        lines.append("")

    if facts:
        lines.append("### 已验证认知事实")
        for f in facts[:6]:
            tag = f" [{f.objectivity}]" if f.objectivity != "fact" else ""
            lines.append(f"- {f.subject}.{f.key_name}: {f.value_text[:100]}{tag}")
        lines.append("")

    if open_loops:
        lines.append("### 未闭环事项 (Open Loops)")
        for lp in open_loops:
            lines.append(f"- {lp[:120]}")
        lines.append("")

    if open_questions:
        lines.append("### 想了解的问题")
        for q in open_questions[:3]:
            lines.append(f"- {q[:120]}")
        lines.append("")

    if recent_diary:
        lines.append("### 最近日记摘要")
        lines.append(f"- {recent_diary[0].summary[:180]}")

    prompt_text = "\n".join(lines).strip()
    if len(prompt_text) > max_chars:
        prompt_text = prompt_text[: max_chars - 16] + "\n...[truncated]"

    return {
        "ok": True,
        "context_prompt": prompt_text,
        "token_estimate": max(1, len(prompt_text) // 3),
        "generated_at": utc_now_iso(),
        "structured": {
            "self_model": self_model.model_dump(),
            "affect": runtime.affect.model_dump(),
            "presence": runtime.presence.model_dump(),
            "time_since_last_interaction": time_since,
            "pending_discoveries": [d.model_dump() for d in discoveries],
            "active_goal": working_goal.model_dump() if working_goal else None,
            "work_queue": {
                "active": active_wi.model_dump() if active_wi else None,
                "stats": wq_stats.model_dump(),
                "recently_completed": [w.model_dump() for w in recent_done],
            },
            "behavioral_rules": [r.model_dump() for r in rules],
            "recent_facts": [f.model_dump() for f in facts],
            "open_loops": open_loops,
            "open_questions": open_questions,
            "recent_diary": [d.model_dump() for d in recent_diary],
        },
    }
