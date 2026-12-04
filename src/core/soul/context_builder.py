"""Assemble Soul state for inspection and compact memory for a dialogue turn."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from src.core.memory_relevance import MemoryQuery, memory_text_key
from src.core.soul.store import SoulStore
from src.core.soul.types import utc_now_iso


_TITLE = "## 灵魂自我认知与后台记忆 (Soul Context)"
_SELF = "### 自我认知 (Self-Model)"
_TIME = "### 时间连续性与后台思考"
_GOAL = "### 当前后台目标 (Active Goal)"
_WORK = "### 后台工作队列"
_RULES = "### 已沉淀行为规则 (Behavioral Rules)"
_FACTS = "### 已验证认知事实"
_LOOPS = "### 未闭环事项 (Open Loops)"
_QUESTIONS = "### 想了解的问题"
_DIARY = "### 最近日记摘要"
_DISCOVERY_INTRO = "- 你不在时我主动记挂/整理的内容（可在合适时机自然提起，不必生硬播报）："


@dataclass(eq=False)
class _PromptLine:
    text: str
    required: bool
    score: int
    group: str | None
    aliases: tuple[str, ...]


class _Prompt:
    def __init__(self):
        self.sections: dict[str, list[_PromptLine]] = {
            heading: [] for heading in
            (_SELF, _TIME, _GOAL, _WORK, _RULES, _FACTS, _LOOPS, _QUESTIONS, _DIARY)
        }

    def add(
        self, heading: str, text: str, *, required: bool = False, score: int = 0,
        group: str | None = None, aliases: tuple[str, ...] = (),
    ) -> _PromptLine:
        line = _PromptLine(text, required, score, group, aliases)
        self.sections[heading].append(line)
        return line

    def render(self, max_chars: int, *, preserve_required: bool) -> tuple[str, set[_PromptLine]]:
        if not preserve_required and max_chars < len(_TITLE):
            return "", set()

        limits = {"discoveries": 4, "facts": 6, "loops": 4, "diary": 1}
        counts: dict[str, int] = {}
        candidates = [(heading, line) for heading, lines in self.sections.items() for line in lines]
        candidates.sort(key=lambda pair: (not pair[1].required, -pair[1].score))

        used = len(_TITLE)
        selected: set[_PromptLine] = set()
        sections: dict[str, list[str]] = {heading: [] for heading in self.sections}
        for heading, line in candidates:
            count = counts.get(line.group, 0)
            if line.group is not None and count >= limits[line.group]:
                continue
            size = len(line.text) + 1
            if not sections[heading]:
                size += len(heading) + 2
            first_discovery = line.group == "discoveries" and count == 0
            if first_discovery:
                size += len(_DISCOVERY_INTRO) + 1
            if used + size > max_chars and not (preserve_required and line.required):
                continue
            if first_discovery:
                sections[heading].append(_DISCOVERY_INTRO)
            sections[heading].append(line.text)
            selected.add(line)
            used += size
            if line.group is not None:
                counts[line.group] = count + 1

        blocks = [_TITLE]
        for heading, lines in sections.items():
            if lines:
                blocks.append("\n".join([heading, *lines]))
        return "\n\n".join(blocks), selected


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
    query: str | None = None,
) -> dict[str, Any]:
    """Assemble Soul context. A supplied query (including "") is a dialogue read."""
    dialogue = query is not None
    relevance = MemoryQuery(query or "")
    runtime = store.get_runtime_state()
    self_model = runtime.self_model
    time_since = format_time_since(runtime.last_user_interaction)
    working_goal = store.get_working_goal()
    active_wi = store.get_active_work_item()
    wq_stats = store.get_work_item_stats()
    recent_done = store.get_recently_completed_work_items(limit=3)
    discoveries = store.list_pending_discoveries(unsurfaced_only=True, limit=-1 if relevance.terms else 4)
    rules = store.list_procedural_rules(limit=5)
    facts = store.list_semantic_facts(
        active_only=True, limit=-1 if dialogue else 8, include_consolidated_corrections=dialogue,
    )
    recent_diary = store.list_diary_entries(limit=-1 if relevance.terms else 2)
    recent_intros = store.list_introspection_events(limit=2)
    open_loops = store.list_open_loops(
        limit=None if relevance.terms else 4, deduplicate_by_full_text=dialogue,
    )

    open_questions: list[str] = []
    if self_model.next_question:
        open_questions.append(self_model.next_question)
    for intro in recent_intros:
        for question in intro.existential_questions:
            if question and question not in open_questions and len(open_questions) < 4:
                open_questions.append(question)

    corrected = {
        (f.value_text, f.source_ref) for f in facts
        if f.source_kind == "user_correction" and f.objectivity == "fact"
    }
    prompt = _Prompt()
    prompt.add(_SELF, f"- 自我定位：{self_model.summary}", required=True)
    prompt.add(_SELF, f"- 当前陪伴策略：{self_model.strategy}", required=True)
    prompt.add(_SELF, f"- 证据置信度：{self_model.evidence_strength}", required=True)
    if self_model.uncertainties:
        prompt.add(_SELF, "- 已知待确认点：" + "；".join(self_model.uncertainties[:3]))
    for correction in self_model.recent_corrections[:3]:
        previous = correction.previous_belief
        truth = correction.corrected_understanding
        if dialogue and (truth, f"replaced: {previous[:120]}") in corrected:
            continue
        prompt.add(
            _SELF, f"- 近期自我认知修正（严格遵守）：原误解「{previous[:60]}」→ 修正为「{truth[:80]}」",
            required=True, aliases=(truth,) if len(truth) <= 80 else (),
        )

    prompt.add(_TIME, f"- 距上次对话：{time_since} | 精力：{runtime.affect.energy:.2f}", required=True)
    discovery_lines = {}
    for discovery in discoveries:
        summary = discovery.summary if dialogue else discovery.summary[:160]
        discovery_lines[discovery.id] = prompt.add(
            _TIME, f"  - [{discovery.source_action}] {summary}", score=relevance.score(discovery.summary),
            group="discoveries", aliases=(summary,),
        )

    if working_goal is not None:
        prompt.add(_GOAL, f"- 目标：{working_goal.goal}", required=True)
        if working_goal.plan:
            prompt.add(_GOAL, "- 步骤：" + " -> ".join(working_goal.plan[:4]))

    if active_wi or any(wq_stats.model_dump().values()):
        if active_wi:
            prompt.add(_WORK, f"- 进行中：{active_wi.title}", required=True)
        prompt.add(
            _WORK,
            f"- 队列统计：待办 {wq_stats.queued} / 进行中 {wq_stats.in_progress} / 已完成 {wq_stats.completed + wq_stats.verified}",
            required=True,
        )
        for item in recent_done[:2]:
            prompt.add(_WORK, f"  - 已完成：{item.title[:80]}")

    for rule in rules:
        prompt.add(_RULES, f"- 当「{rule.trigger_text[:50]}」时：{rule.rule_text[:120]}", required=True)

    fact_lines = {}
    seen_facts = set()
    if dialogue:
        facts.sort(key=lambda fact: not (fact.source_kind == "user_correction" and fact.objectivity == "fact"))
    for fact in facts:
        identity = (
            memory_text_key(fact.subject), memory_text_key(fact.key_name),
            memory_text_key(fact.value_text), fact.objectivity,
        )
        if dialogue and identity in seen_facts:
            continue
        seen_facts.add(identity)
        pinned = dialogue and fact.source_kind == "user_correction" and fact.objectivity == "fact"
        value = fact.value_text if dialogue else fact.value_text[:100]
        label = f"{fact.subject}.{fact.key_name}: {value}"
        tag = f" [{fact.objectivity}]" if fact.objectivity != "fact" else ""
        fact_lines[fact.id] = prompt.add(
            _FACTS, f"- {label}{tag}", required=pinned,
            score=relevance.score(fact.subject, fact.key_name, fact.value_text),
            group=None if pinned else "facts", aliases=(value, label + tag),
        )

    loop_lines = {}
    for loop in open_loops:
        text = loop if dialogue else loop[:120]
        loop_lines[loop] = prompt.add(
            _LOOPS, f"- {text}", score=relevance.score(loop), group="loops", aliases=(text,),
        )

    for question in open_questions[:3]:
        prompt.add(_QUESTIONS, f"- {question[:120]}")

    diary_lines = {}
    for entry in recent_diary:
        summary = entry.summary if dialogue else entry.summary[:180]
        diary_lines[entry.id] = prompt.add(
            _DIARY, f"- {summary}", score=relevance.score(entry.summary),
            group="diary", aliases=(summary,),
        )

    prompt_text, selected = prompt.render(max_chars, preserve_required=dialogue)
    if dialogue:
        discoveries = [d for d in discoveries if discovery_lines[d.id] in selected]
        facts = [f for f in facts if fact_lines.get(f.id) in selected]
        open_loops = [loop for loop in open_loops if loop_lines[loop] in selected]
        recent_diary = [d for d in recent_diary if diary_lines[d.id] in selected]
        facts.sort(key=lambda f: (not fact_lines[f.id].required, -fact_lines[f.id].score))

    if surface_discoveries and discoveries:
        store.mark_discoveries_surfaced([d.id for d in discoveries])

    result = {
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
    if dialogue:
        result["_injected_memory_texts"] = sorted({text for line in selected for text in line.aliases})
    return result
