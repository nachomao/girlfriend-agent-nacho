"""Sleep Consolidation, Diary, Maturity, and Soul Quality Score (SQS) Engine.

Ported from agent-soul's memory-compactor.ts, soul-score.ts, and executeSleep:
1. Stage 1: Episodic -> Semantic compaction (group stale >24h episodes by keyword overlap)
2. Stage 2: Recursive semantic consolidation (SimpleMem-style: group 3+ related facts by
   subject + keyword overlap, merge via LLM or deterministic synthesis, add `derived_from` links)
3. Girlfriend-Agent integration: triggers MemoryEngine + GraphMemoryEngine weight decay
4. Maturity stage tracking (`fragile` -> `transitional` -> `maturing` -> `integrated`)
5. Objective 8-metric Soul Quality Score (SQS) snapshot
6. Diary entry + energy restoration
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from src.core.soul.brain import SoulBrain
from src.core.soul.store import SoulStore
from src.core.soul.types import DiaryEntry, ScoreMetric, SemanticFact, SoulScore, utc_now_iso
from src.core.soul.web_safety import extract_keywords, extract_top_keywords, keyword_jaccard

logger = logging.getLogger(__name__)

COMPACTION_AGE_HOURS = 24
MIN_EPISODIC_GROUP = 2
MIN_CONSOLIDATION_GROUP = 3
EPISODIC_OVERLAP_THRESHOLD = 0.15
CONSOLIDATION_OVERLAP_THRESHOLD = 0.12
MAX_LLM_MERGES_PER_SLEEP = 5

SQS_WEIGHTS: dict[str, float] = {
    "memory_yield": 1.0,
    "work_completion": 1.5,
    "pipeline_depth": 1.0,
    "evolution_quality": 0.8,
    "rule_diversity": 0.7,
    "self_model_grounding": 1.0,
    "loop_resilience": 1.2,
    "action_entropy": 0.8,
}


def maturation_stage(score: float) -> str:
    if score >= 0.85:
        return "integrated"
    if score >= 0.65:
        return "maturing"
    if score >= 0.45:
        return "transitional"
    return "fragile"


def _group_by_keyword_overlap(items: list[tuple[str, str]], threshold: float) -> list[list[str]]:
    """Greedy connected grouping by keyword Jaccard similarity."""
    kw_map = {item_id: extract_keywords(text) for item_id, text in items}
    used: set[str] = set()
    groups: list[list[str]] = []

    for i, (id_a, _) in enumerate(items):
        if id_a in used:
            continue
        group = [id_a]
        used.add(id_a)
        kw_a = kw_map[id_a]
        for id_b, _ in items[i + 1 :]:
            if id_b in used:
                continue
            if keyword_jaccard(kw_a, kw_map[id_b]) >= threshold:
                group.append(id_b)
                used.add(id_b)
        groups.append(group)
    return groups


def _round3(val: float) -> float:
    return round(float(val), 3)


class SleepEngine:
    """Handles sleep compaction, diary entries, maturity tracking, and SQS scoring."""

    def __init__(
        self,
        store: SoulStore,
        brain: SoulBrain,
        memory_engine=None,
        graph_engine=None,
    ):
        self.store = store
        self.brain = brain
        self.memory_engine = memory_engine
        self.graph_engine = graph_engine

    # ------------------------------------------------------------------
    # Two-Stage Sleep Memory Compaction
    # ------------------------------------------------------------------

    def run_sleep_compaction(self, *, min_age_hours: float = COMPACTION_AGE_HOURS) -> dict[str, int]:
        stage1 = self._compact_episodic_to_semantic(min_age_hours=min_age_hours)
        stage2 = self._consolidate_semantic_facts()
        return {
            "episodic_compacted": stage1["compacted"],
            "semantic_created": stage1["created"],
            "consolidated": stage2["consolidated"],
            "links_created": stage2["links_created"],
        }

    def _compact_episodic_to_semantic(self, *, min_age_hours: float) -> dict[str, int]:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=min_age_hours)).isoformat()
        stale = self.store.list_episodic_compaction_candidates(older_than_iso=cutoff, limit=200)
        if not stale:
            return {"compacted": 0, "created": 0}

        by_id = {e["id"]: e for e in stale}
        groups = _group_by_keyword_overlap(
            [(e["id"], e["summary"]) for e in stale],
            EPISODIC_OVERLAP_THRESHOLD,
        )

        created = 0
        compacted = 0
        for group_ids in groups:
            if len(group_ids) < MIN_EPISODIC_GROUP:
                continue
            members = [by_id[gid] for gid in group_ids]
            avg_imp = sum(float(m["importance"]) for m in members) / len(members)
            combined_text = " ".join(m["summary"] for m in members)
            top_kw = extract_top_keywords(combined_text, limit=4)
            key = "-".join(top_kw) if top_kw else "compacted"
            topics = ", ".join(top_kw)
            value_text = f"Consolidated {len(members)} episodes"
            if topics:
                value_text += f" about {topics}"

            summary = SemanticFact(
                id=f"sem:{uuid.uuid4().hex[:10]}",
                subject="compacted_episodes",
                key_name=key[:100],
                value_text=value_text[:500],
                confidence=max(0.0, min(1.0, avg_imp + 0.1)),
                objectivity="belief",
                source_kind="sleep_compaction",
                source_ref=",".join(group_ids[:6])[:200],
                source_count=len(members),
            )
            archived = self.store.archive_compacted_episodes(members, summary)
            if archived:
                compacted += archived
                created += 1

        return {"compacted": compacted, "created": created}

    def _consolidate_semantic_facts(self) -> dict[str, int]:
        facts = self.store.list_semantic_facts(active_only=True, limit=200)
        if len(facts) < MIN_CONSOLIDATION_GROUP:
            return {"consolidated": 0, "links_created": 0}

        by_subject: dict[str, list[SemanticFact]] = {}
        for f in facts:
            by_subject.setdefault(f.subject.lower(), []).append(f)

        groups: list[list[SemanticFact]] = []
        for subj_facts in by_subject.values():
            if len(subj_facts) < MIN_CONSOLIDATION_GROUP:
                continue
            by_id = {f.id: f for f in subj_facts}
            id_groups = _group_by_keyword_overlap(
                [(f.id, f"{f.key_name} {f.value_text}") for f in subj_facts],
                CONSOLIDATION_OVERLAP_THRESHOLD,
            )
            for g in id_groups:
                if len(g) >= MIN_CONSOLIDATION_GROUP:
                    groups.append([by_id[gid] for gid in g])

        consolidated = 0
        links_created = 0
        llm_calls = 0

        for group in groups:
            merged_text: str | None = None
            if self.brain.is_configured() and llm_calls < MAX_LLM_MERGES_PER_SLEEP:
                prompt = "\n".join(f"- {m.key_name}: {m.value_text}" for m in group)
                resp = self.brain.generate(
                    "将以下同主题的零散记忆精炼成一条简洁、准确、无虚构的综合结论（不超过160字）。只输出结论本身。",
                    prompt,
                    temperature=0.2,
                    max_tokens=256,
                )
                llm_calls += 1
                if resp and resp.get("text"):
                    merged_text = resp["text"].strip()

            if not merged_text:
                # Deterministic lossless synthesis
                snippets = [m.value_text[:80].strip() for m in group[:4]]
                merged_text = f"综合 {len(group)} 条关于 {group[0].subject} 的记录：" + "；".join(snippets)

            merged_id = f"consolidated:{uuid.uuid4().hex[:10]}"
            max_conf = max(m.confidence for m in group)
            total_sources = sum(m.source_count for m in group)

            summary = SemanticFact(
                id=merged_id,
                subject=group[0].subject,
                key_name=f"consolidated-{group[0].key_name[:40]}",
                value_text=merged_text[:500],
                confidence=max(0.0, min(1.0, max_conf + 0.1)),
                objectivity="belief",
                source_kind="semantic_consolidation",
                source_ref=",".join(m.id for m in group[:8])[:200],
                source_count=total_sources,
            )
            linked = self.store.consolidate_semantic_facts([m.id for m in group], summary)
            if linked:
                links_created += linked
                consolidated += 1

        return {"consolidated": consolidated, "links_created": links_created}

    # ------------------------------------------------------------------
    # Soul Quality Score (SQS — 8 objective 0.0~1.0 metrics)
    # ------------------------------------------------------------------

    def compute_soul_score(self, window_hours: int = 24) -> SoulScore:
        since_iso = (
            (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
            if window_hours > 0
            else "1970-01-01T00:00:00+00:00"
        )

        step_events = self.store.list_events(kind="planner_step", since_iso=since_iso, limit=500)
        action_counts: dict[str, int] = {}
        loop_guards = 0
        for ev in step_events:
            if ev["planner_source"] == "loop-guard":
                loop_guards += 1
            act = str(ev["payload"].get("action") or "unknown")
            action_counts[act] = action_counts.get(act, 0) + 1

        total_steps = len(step_events)
        parsed_total = sum(action_counts.values())

        # 1. memory_yield
        facts = self.store.list_semantic_facts(active_only=True, limit=500)
        recent_facts = [f for f in facts if f.last_seen_at > since_iso]
        yield_ratio = (len(recent_facts) / total_steps) if total_steps > 0 else (min(1.0, len(recent_facts) / 5.0) if recent_facts else 0.0)
        m_memory = ScoreMetric(
            name="memory_yield",
            value=_round3(min(1.0, yield_ratio / 0.3) if total_steps > 0 else yield_ratio),
            raw=f"{len(recent_facts)} facts / {total_steps} cycles",
            weight=SQS_WEIGHTS["memory_yield"],
        )

        # 2. work_completion
        all_items = self.store.list_work_items(limit=200)
        win_items = [w for w in all_items if w.created_at > since_iso]
        done_items = [w for w in win_items if w.status in ("completed", "verified")]
        m_work = ScoreMetric(
            name="work_completion",
            value=_round3(len(done_items) / len(win_items)) if win_items else 0.0,
            raw=f"{len(done_items)}/{len(win_items)} items completed",
            weight=SQS_WEIGHTS["work_completion"],
        )

        # 3. pipeline_depth
        searches = action_counts.get("web_search", 0)
        probes = action_counts.get("probe_url", 0)
        high_val = action_counts.get("care_plan", 0) + action_counts.get("propose_evolution", 0) + action_counts.get("introspect", 0)
        pipe_total = searches + probes + high_val
        pipe_val = ((searches * 0.25 + probes * 0.5 + high_val * 1.0) / pipe_total) if pipe_total > 0 else 0.0
        m_pipe = ScoreMetric(
            name="pipeline_depth",
            value=_round3(pipe_val),
            raw=f"search={searches} probe={probes} deep={high_val}",
            weight=SQS_WEIGHTS["pipeline_depth"],
        )

        # 4. evolution_quality
        evo_counts = self.store.count_evolutions_by_status(since_iso=since_iso)
        applied = evo_counts.get("applied", 0)
        rejected = evo_counts.get("rejected", 0)
        proposed = sum(evo_counts.values())
        m_evo = ScoreMetric(
            name="evolution_quality",
            value=_round3(applied / proposed) if proposed > 0 else 0.0,
            raw=f"{applied} applied, {rejected} rejected / {proposed} proposed",
            weight=SQS_WEIGHTS["evolution_quality"],
        )

        # 5. rule_diversity
        rules = self.store.list_procedural_rules(limit=20)
        if len(rules) <= 1:
            div_val = 0.5 if len(rules) == 1 else 0.0
        else:
            kw_sets = [extract_keywords(r.rule_text) for r in rules]
            total_dist = 0.0
            pairs = 0
            for i in range(len(kw_sets)):
                for j in range(i + 1, len(kw_sets)):
                    total_dist += 1.0 - keyword_jaccard(kw_sets[i], kw_sets[j])
                    pairs += 1
            div_val = (total_dist / pairs) if pairs > 0 else 0.0
        m_rules = ScoreMetric(
            name="rule_diversity",
            value=_round3(div_val),
            raw=f"{len(rules)} rules, avg distance {_round3(div_val)}",
            weight=SQS_WEIGHTS["rule_diversity"],
        )

        # 6. self_model_grounding
        revisions = self.store.list_self_model_revisions(limit=50, since_iso=since_iso)
        grounded = sum(1 for r in revisions if len(r.evidence_ids) > 0)
        m_ground = ScoreMetric(
            name="self_model_grounding",
            value=_round3(grounded / len(revisions)) if revisions else 0.0,
            raw=f"{grounded}/{len(revisions)} revisions backed by evidence",
            weight=SQS_WEIGHTS["self_model_grounding"],
        )

        # 7. loop_resilience
        res_val = (1.0 - loop_guards / total_steps) if total_steps > 0 else 0.0
        m_loop = ScoreMetric(
            name="loop_resilience",
            value=_round3(max(0.0, res_val)),
            raw=f"{loop_guards} loop-guards / {total_steps} steps",
            weight=SQS_WEIGHTS["loop_resilience"],
        )

        # 8. action_entropy
        if parsed_total == 0 or len(action_counts) <= 1:
            ent_val = 0.0
            ent_raw = f"{len(action_counts)} unique actions in {parsed_total} steps"
        else:
            entropy = 0.0
            for c in action_counts.values():
                p = c / parsed_total
                if p > 0:
                    entropy -= p * math.log2(p)
            max_ent = math.log2(len(action_counts))
            ent_val = (entropy / max_ent) if max_ent > 0 else 0.0
            dist = " ".join(f"{k}:{v}" for k, v in sorted(action_counts.items(), key=lambda x: -x[1]))
            ent_raw = f"{dist} (entropy {_round3(entropy)}/{_round3(max_ent)})"
        m_ent = ScoreMetric(
            name="action_entropy",
            value=_round3(ent_val),
            raw=ent_raw,
            weight=SQS_WEIGHTS["action_entropy"],
        )

        metrics = [m_memory, m_work, m_pipe, m_evo, m_rules, m_ground, m_loop, m_ent]
        total_w = sum(m.weight for m in metrics)
        sqs = sum(m.value * m.weight for m in metrics) / total_w if total_w > 0 else 0.0

        return SoulScore(
            sqs=_round3(sqs),
            metrics=metrics,
            computed_at=utc_now_iso(),
            window_hours=window_hours,
        )

    # ------------------------------------------------------------------
    # Full Sleep Cycle
    # ------------------------------------------------------------------

    def run_sleep_cycle(self, *, min_age_hours: float = COMPACTION_AGE_HOURS) -> dict[str, Any]:
        """Run sleep consolidation, memory/graph decay, maturity update, diary, SQS, and energy restore."""
        now = utc_now_iso()
        compaction = self.run_sleep_compaction(min_age_hours=min_age_hours)

        # Also run girlfriend-agent vector & graph decay
        decay_status = {"vector_decayed": False, "graph_decayed": False}
        if self.memory_engine is not None:
            try:
                self.memory_engine.decay_all_weights()
                decay_status["vector_decayed"] = True
            except Exception as exc:
                logger.warning("Sleep vector memory decay failed: %s", exc)
        if self.graph_engine is not None:
            try:
                self.graph_engine.decay_graph_weights()
                self.graph_engine.save_graph()
                decay_status["graph_decayed"] = True
            except Exception as exc:
                logger.warning("Sleep graph decay failed: %s", exc)

        semantic_count = self.store.count_active_semantic_facts()
        procedural_count = self.store.count_procedural_rules()
        maturity_score = min(1.0, semantic_count * 0.02 + procedural_count * 0.05)
        stage = maturation_stage(maturity_score)

        self.store.record_maturity(
            stage=stage,
            score=round(maturity_score, 3),
            summary=(
                f"knowledge={semantic_count} | rules={procedural_count} | "
                f"compacted={compaction['episodic_compacted']} | created={compaction['semantic_created']} | "
                f"consolidated={compaction['consolidated']} | links={compaction['links_created']}"
            ),
        )

        # Gather notable recent events for diary
        recent_eps = self.store.list_episodic_records(limit=5)
        notable = [e["summary"][:100] for e in recent_eps]
        if not notable and self.memory_engine is not None:
            try:
                sessions = self.memory_engine.load_recent_sessions(count=3)
                notable = [f"聊了{','.join(s.topics[:3])}({s.emotion_summary or s.interaction_type})" for s in sessions]
            except Exception:
                pass

        sqs = self.compute_soul_score(window_hours=24)
        self.store.add_event(
            "sqs_snapshot",
            "sleep",
            {"sqs": sqs.sqs, "metrics": [m.model_dump() for m in sqs.metrics], "window_hours": 24},
            importance=0.6,
        )

        diary_id = f"diary:{uuid.uuid4().hex[:10]}"
        diary_summary = (
            f"睡眠巩固完成：压缩 {compaction['episodic_compacted']} 条情景记录为 {compaction['semantic_created']} 条语义记忆，"
            f"递归融合 {compaction['consolidated']} 组语义记忆（建立 {compaction['links_created']} 条关联）。"
            f"当前成熟度 {stage} ({maturity_score:.2f})，SQS {sqs.sqs:.3f}。"
            f"近期片段：{notable[0] if notable else '平静的一天'}。"
        )
        diary = DiaryEntry(
            id=diary_id,
            tone="sleep",
            summary=diary_summary,
            notable_events=notable,
            dominant_drives=["rest", "continuity", "companionship"],
            state_summary=f"maturity={stage}({maturity_score:.2f}) sqs={sqs.sqs:.3f}",
            created_at=now,
        )
        self.store.add_diary_entry(diary)
        sleep_id = self.store.record_sleep_cycle(diary_summary, compaction["episodic_compacted"], diary_id)

        # Restore energy & update presence (return to idle ready for next interaction/cycle)
        self.store.upsert_state({
            "affect": {"energy": 1.0, "summary": "休息充分、思路清晰", "updated_at": now},
            "presence": {"mode": "idle", "is_typing": False, "sleeping_since": now, "last_active_at": now},
        })

        return {
            "ok": True,
            "sleep_id": sleep_id,
            "diary_id": diary_id,
            "diary": diary.model_dump(),
            "compaction": compaction,
            "decay": decay_status,
            "maturity": {"stage": stage, "score": round(maturity_score, 3)},
            "sqs": sqs.model_dump(),
            "detail": diary_summary,
        }
