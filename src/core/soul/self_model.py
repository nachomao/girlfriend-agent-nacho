"""Self-Cognition Correction Engine (自我认知修正) for girlfriend-agent.

Directly implements agent-soul's evidence-gated self-model revision discipline,
enhanced for a persistent companion relationship:
1. Never revise self-cognition from thin air — requires verified evidence IDs.
2. Tracks explicit belief corrections ("what I got wrong -> what verified evidence shows").
3. Records full revision audit trail (`self_model_revisions`) + alignment scores (`introspection_events`).
4. Dual-mode:
   - Mode A (Grok Bot zero-key): `prepare_introspection()` emits compact evidence packet +
     JSON schema prompt so Grok Bot reasons with its own brain and calls `commit_revision()`.
   - Mode B (Optional API key): `run_introspect()` invokes `SoulBrain` autonomously and commits.
   - Deterministic fallback when evidence exists (e.g., explicit user corrections) so cognition
     still heals safely even without an LLM call.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from src.core.soul.brain import SoulBrain, extract_json
from src.core.soul.planner_guards import check_evolution_gate
from src.core.soul.store import SoulStore
from src.core.soul.types import (
    BeliefCorrection,
    IntrospectionEvent,
    MAX_SELF_MODEL_TEXT_CHARS,
    SelfModel,
    SelfModelRevision,
    utc_now_iso,
)

logger = logging.getLogger(__name__)


def _clamp_self_text(text: str, limit: int = MAX_SELF_MODEL_TEXT_CHARS) -> str:
    return (text or "").strip()[:limit]


class SelfCognitionEngine:
    """Evidence-gated self-model revision & user-correction engine."""

    def __init__(
        self,
        store: SoulStore,
        brain: SoulBrain,
        memory_engine=None,
        evolve_engine=None,
        git_manager=None,
    ):
        self.store = store
        self.brain = brain
        self.memory_engine = memory_engine
        self.evolve_engine = evolve_engine
        self.git_manager = git_manager

    # ------------------------------------------------------------------
    # 1. Explicit User Correction Capture
    # ------------------------------------------------------------------

    def record_user_correction(
        self,
        previous_assumption: str,
        corrected_truth: str,
        *,
        subject: str = "user_preference",
        key_name: str = "correction",
        detail: str = "",
    ) -> dict[str, Any]:
        """Capture an explicit cognitive mismatch when the user corrects the girlfriend.

        Supersedes any outdated semantic fact on (subject, key_name), stores a high-confidence
        verified fact, logs a high-importance `user_correction` episode, and queues an open
        introspection signal so self-cognition is corrected cleanly.
        """
        fact = self.store.store_semantic_fact(
            subject=subject,
            key_name=key_name,
            value_text=corrected_truth,
            confidence=0.95,
            objectivity="fact",
            source_kind="user_correction",
            source_ref=f"replaced: {previous_assumption[:120]}",
            supersede_existing=True,
        )

        ep_summary = (
            f"User corrected assumption: thought '{previous_assumption[:120]}', "
            f"actual truth is '{corrected_truth[:160]}'."
        )
        if detail:
            ep_summary += f" Context: {detail[:120]}"

        ep_id = self.store.add_episodic_record(
            summary=ep_summary,
            kind="user_correction",
            successes=[f"corrected:{key_name}"],
            failures=[f"wrong_assumption:{previous_assumption[:80]}"],
            open_loops=[f"修正自我认知：{previous_assumption[:60]} -> {corrected_truth[:80]}"],
            importance=0.95,
        )

        self.store.add_event(
            "user_correction",
            "user",
            {
                "previous_assumption": previous_assumption[:200],
                "corrected_truth": corrected_truth[:200],
                "fact_id": fact.id,
                "episode_id": ep_id,
                "summary": ep_summary[:280],
            },
            importance=0.92,
        )

        # Also mirror into girlfriend-agent vector memory if attached
        if self.memory_engine is not None:
            try:
                self.memory_engine.store_memory(
                    f"[认知修正] {corrected_truth}（修正原误解：{previous_assumption}）",
                    "preference" if "preference" in subject else "fact",
                    metadata={"source": "user_correction", "fact_id": fact.id},
                )
            except Exception as exc:
                logger.warning("Failed to mirror user correction into MemoryEngine: %s", exc)

        return {
            "ok": True,
            "fact_id": fact.id,
            "episode_id": ep_id,
            "previous_assumption": previous_assumption,
            "corrected_truth": corrected_truth,
        }

    # ------------------------------------------------------------------
    # 2. Evidence Gathering (SQLite Soul + Girlfriend Sessions/Patterns)
    # ------------------------------------------------------------------

    def collect_verified_evidence(self) -> dict[str, Any]:
        """Collect all verified evidence eligible to ground a self-model revision."""
        success_episodes = self.store.list_episodic_records(only_successes=True, limit=8)
        failed_episodes = self.store.list_episodic_records(only_failures=True, limit=6)
        correction_episodes = self.store.list_episodic_records(kind="user_correction", limit=6)
        verified_facts = self.store.list_semantic_facts(active_only=True, exclude_beliefs=True, limit=10)
        rules = self.store.list_procedural_rules(limit=8)

        # Pull relationship observation patterns from girlfriend-agent if available
        relationship_pattern_summary = ""
        recent_sessions_meta: list[dict[str, Any]] = []
        if self.memory_engine is not None:
            try:
                sessions = self.memory_engine.load_recent_sessions(count=7)
                for s in sessions:
                    recent_sessions_meta.append({
                        "id": s.conversation_id,
                        "topics": s.topics,
                        "emotion": s.emotion_summary,
                        "type": s.interaction_type,
                    })
                if sessions and self.evolve_engine is not None:
                    pattern = self.evolve_engine.observe_patterns(sessions)
                    relationship_pattern_summary = pattern.summary
            except Exception as exc:
                logger.warning("Failed to collect girlfriend session evidence: %s", exc)

        evidence_ids: list[str] = []
        for ep in correction_episodes:
            if ep["id"] not in evidence_ids:
                evidence_ids.append(ep["id"])
        for ep in success_episodes:
            if ep["id"] not in evidence_ids:
                evidence_ids.append(ep["id"])
        for ep in failed_episodes:
            if ep["id"] not in evidence_ids:
                evidence_ids.append(ep["id"])
        for fact in verified_facts:
            if fact.id not in evidence_ids:
                evidence_ids.append(fact.id)
        for sess in recent_sessions_meta:
            sid = f"sess:{sess['id']}"
            if sid not in evidence_ids:
                evidence_ids.append(sid)

        evidence_count = (
            len(correction_episodes) * 2
            + len(success_episodes)
            + len(failed_episodes)
            + len(verified_facts)
            + len(recent_sessions_meta)
        )

        return {
            "evidence_count": evidence_count,
            "evidence_ids": evidence_ids[:20],
            "corrections": correction_episodes,
            "successes": success_episodes,
            "failures": failed_episodes,
            "verified_facts": [f.model_dump() for f in verified_facts],
            "rules": [r.model_dump() for r in rules],
            "recent_sessions": recent_sessions_meta,
            "relationship_pattern_summary": relationship_pattern_summary,
        }

    # ------------------------------------------------------------------
    # 3. Mode A (Grok Bot Zero-Key) Prepare Packet
    # ------------------------------------------------------------------

    def prepare_introspection(self, *, persona_name: str = "伴侣") -> dict[str, Any]:
        """Prepare an evidence-gated self-cognition packet for Grok Bot or SoulBrain.

        If there is zero verified evidence, logs a deferral event and refuses to fabricate updates.
        """
        self_model = self.store.get_self_model()
        evidence = self.collect_verified_evidence()

        if evidence["evidence_count"] == 0:
            evt = IntrospectionEvent(
                id=f"intro:{uuid.uuid4().hex[:12]}",
                purpose_alignment=0.3,
                principle_alignment=0.3,
                focus_alignment=0.4,
                maturity_score=0.2,
                summary="Introspection deferred: no new verified evidence to revise the self-model from.",
                evidence_ids=[],
                tensions=[],
                existential_questions=[self_model.next_question],
                should_reflect_further=True,
            )
            self.store.record_introspection_event(evt)
            return {
                "ready": False,
                "deferred": True,
                "reason": "no_new_verified_evidence",
                "detail": evt.summary,
                "current_self_model": self_model.model_dump(),
                "evidence_count": 0,
                "evidence_ids": [],
            }

        locked_dims: set[str] = set()
        if self.evolve_engine is not None and hasattr(self.evolve_engine, "config"):
            try:
                from src.core.persona import PersonaEngine, get_locked_evolution_dims
                active_persona = PersonaEngine(self.evolve_engine.config).load_persona()
                locked_dims = get_locked_evolution_dims(active_persona)
            except Exception:
                locked_dims = set()

        system_prompt_lines = [
            f"你是 {persona_name} 的自我认知修正模块。只根据下方已验证证据修正自我认知模型。",
            "核心原则：你是用户长期陪伴的伴侣，持续记住真实经历并在互动中成长；不要被单次话题带偏核心身份。",
            "严格依据 Verified Evidence 修正 summary、strategy、next_question、uncertainties，不要编造未发生过的经历。",
            "如果存在 User Corrections 或 Recent Failures，必须在 corrections 数组中明确写出「原误解 -> 修正后认知」。",
            "如果证据较薄弱，请保持保守，将 evidence_strength 标为 thin。",
        ]
        if locked_dims:
            locked_str = "/".join(sorted(locked_dims))
            system_prompt_lines.append(
                f"人格底线约束（模板锁定 {locked_str} 写入量为 0）：只更新具体事实认知，绝不演化出推高温柔度/温暖度/主动性或顺从退让的新行为规则。"
            )
        system_prompt_lines.extend([
            "",
            "请严格返回 JSON：",
            "{",
            '  "summary": "基于真实经历的一句话自我认知",',
            '  "strategy": "下一步具体陪伴与沟通策略",',
            '  "next_question": "下一步最想了解或确认的具体问题",',
            '  "uncertainties": ["明确知道自己还不确定的事（最多5条）"],',
            '  "evidence_strength": "thin|moderate|strong",',
            '  "corrections": [{"previous_belief": "原认知/误解", "corrected_understanding": "修正后认知", "reason": "依据"}],',
            '  "new_rules": [{"trigger": "触发情境", "rule": "应采取的行为规则"}]',
            "}",
        ])
        system_prompt = "\n".join(system_prompt_lines)

        lines = [
            f'当前自我认知 summary: "{self_model.summary}"',
            f'当前策略 strategy: "{self_model.strategy}"',
            f'当前待解问题 next_question: "{self_model.next_question}"',
            f"当前不确定项: {self_model.uncertainties}",
            "",
        ]
        if evidence["corrections"]:
            lines.append("## 用户明确指正（最高优先级修正依据）")
            for c in evidence["corrections"]:
                lines.append(f"- [{c['id']}] {c['summary']}")
            lines.append("")
        if evidence["successes"]:
            lines.append("## 已验证有效经验")
            for s in evidence["successes"][:6]:
                lines.append(f"- [{s['id']}] {s['summary'][:160]}")
            lines.append("")
        if evidence["failures"]:
            lines.append("## 近期失败或偏差（需反思调整）")
            for f in evidence["failures"][:4]:
                lines.append(f"- [{f['id']}] {f['summary'][:160]}")
            lines.append("")
        if evidence["verified_facts"]:
            lines.append("## 已验证事实与观察")
            for vf in evidence["verified_facts"][:8]:
                lines.append(f"- [{vf['id']}] {vf['subject']}.{vf['key_name']} [{vf['objectivity']}]: {vf['value_text'][:120]}")
            lines.append("")
        if evidence["relationship_pattern_summary"]:
            lines.append(f"## 近期关系观察模式\n- {evidence['relationship_pattern_summary']}\n")
        if evidence["rules"]:
            lines.append("## 已有行为规则")
            for r in evidence["rules"][:5]:
                lines.append(f"- If {r['trigger_text'][:60]}, then {r['rule_text'][:100]}")
            lines.append("")

        lines.append("请仅基于以上证据输出更新后的自我认知 JSON。")

        return {
            "ready": True,
            "deferred": False,
            "current_self_model": self_model.model_dump(),
            "evidence_count": evidence["evidence_count"],
            "evidence_ids": evidence["evidence_ids"],
            "evidence": evidence,
            "system_prompt": system_prompt,
            "user_prompt": "\n".join(lines),
        }

    # ------------------------------------------------------------------
    # 4. Commit Self-Model Revision (from Grok Bot OR SoulBrain)
    # ------------------------------------------------------------------

    def commit_revision(
        self,
        *,
        summary: str | None = None,
        strategy: str,
        next_question: str | None = None,
        uncertainties: list[str] | None = None,
        evidence_strength: str | None = None,
        corrections: list[dict[str, Any]] | None = None,
        new_rules: list[dict[str, str]] | None = None,
        evidence_ids: list[str] | None = None,
        trigger_action: str = "introspect",
    ) -> dict[str, Any]:
        """Validate and persist a self-cognition revision with audit trail and work verification."""
        now = utc_now_iso()
        prev = self.store.get_self_model()
        evidence = self.collect_verified_evidence()

        used_evidence_ids = [str(x) for x in (evidence_ids if evidence_ids is not None else evidence["evidence_ids"]) if x][:20]
        if not used_evidence_ids and evidence["evidence_count"] == 0:
            return {
                "ok": False,
                "rejected": True,
                "reason": "Evidence gate rejected ungrounded self-model revision (no verified evidence_ids).",
            }

        new_summary = _clamp_self_text(summary or prev.summary, 400)
        new_strategy = _clamp_self_text(strategy or prev.strategy, MAX_SELF_MODEL_TEXT_CHARS)
        new_question = _clamp_self_text(next_question or prev.next_question, 400)
        clean_uncertainties = [
            str(u).strip()[:200]
            for u in (uncertainties if uncertainties is not None else prev.uncertainties)
            if str(u).strip()
        ][:5]

        ev_count = max(len(used_evidence_ids), evidence["evidence_count"])
        if evidence_strength in ("thin", "moderate", "strong"):
            strength = evidence_strength
        else:
            strength = "thin" if ev_count < 3 else ("moderate" if ev_count < 8 else "strong")

        parsed_corrections: list[BeliefCorrection] = []
        for item in (corrections or [])[:5]:
            if isinstance(item, dict) and item.get("previous_belief") and item.get("corrected_understanding"):
                parsed_corrections.append(
                    BeliefCorrection(
                        previous_belief=str(item["previous_belief"])[:200],
                        corrected_understanding=str(item["corrected_understanding"])[:240],
                        reason=str(item.get("reason", ""))[:200],
                        evidence_ids=used_evidence_ids[:5],
                        corrected_at=now,
                    )
                )

        merged_corrections = (parsed_corrections + list(prev.recent_corrections))[:8]
        updated_model = SelfModel(
            summary=new_summary,
            strategy=new_strategy,
            next_question=new_question,
            uncertainties=clean_uncertainties,
            evidence_strength=strength,  # type: ignore[arg-type]
            recent_corrections=merged_corrections,
        )

        # Persist updated self-model into runtime state snapshot
        self.store.upsert_state({"self_model": updated_model})

        # Audit trail: self_model_revisions
        rev = SelfModelRevision(
            id=f"rev:{uuid.uuid4().hex[:12]}",
            summary=new_summary,
            strategy=new_strategy,
            next_question=new_question,
            previous_summary=prev.summary,
            previous_strategy=prev.strategy,
            previous_next_question=prev.next_question,
            corrections=parsed_corrections,
            evidence_ids=used_evidence_ids,
            trigger_action=trigger_action,
            trigger_outcome="success",
            created_at=now,
        )
        self.store.record_self_model_revision(rev)

        # Crystallize any proposed behavioral rules through dedup/cap regression gate
        rules_added: list[str] = []
        rules_rejected: list[str] = []
        for r in (new_rules or [])[:3]:
            if not isinstance(r, dict):
                continue
            trig = str(r.get("trigger", "")).strip()
            body = str(r.get("rule", "")).strip()
            if not trig or not body:
                continue
            passed, gate_reason = check_evolution_gate(self.store, "procedural_rule", body, trig)
            if passed:
                stored = self.store.store_procedural_rule(trigger_text=trig, rule_text=body, confidence=0.72)
                rules_added.append(f"{stored.id}: {body[:80]}")
            else:
                rules_rejected.append(gate_reason)

        # Record introspection alignment event
        tensions = [f["summary"][:140] for f in evidence["failures"][:3]]
        for corr in parsed_corrections[:3]:
            tensions.append(f"修正: {corr.previous_belief[:60]} -> {corr.corrected_understanding[:80]}")

        intro_evt = IntrospectionEvent(
            id=f"intro:{uuid.uuid4().hex[:12]}",
            purpose_alignment=round(min(0.95, 0.45 + len(evidence["successes"]) * 0.08 + len(parsed_corrections) * 0.05), 3),
            principle_alignment=round(min(0.95, 0.45 + (0.15 if evidence["rules"] or rules_added else 0.0) + len(parsed_corrections) * 0.08), 3),
            focus_alignment=round(min(0.95, 0.40 + ev_count * 0.06), 3),
            maturity_score=round(min(0.95, 0.30 + ev_count * 0.06), 3),
            summary=(
                f"Self-model revised from {len(used_evidence_ids)} verified evidence IDs "
                f"({len(parsed_corrections)} corrections): {new_strategy}"
            )[:500],
            evidence_ids=used_evidence_ids,
            tensions=tensions[:5],
            existential_questions=[new_question],
            should_reflect_further=ev_count < 2,
            created_at=now,
        )
        self.store.record_introspection_event(intro_evt)

        # Verify completed work items that carry proof
        verified_work_ids: list[str] = []
        for item in self.store.list_work_items(status="completed", limit=5):
            if item.proof and len(item.proof.strip()) > 0:
                self.store.verify_work_item(item.id)
                verified_work_ids.append(item.id)

        # Emit soul event
        self.store.add_event(
            "self_model_revised",
            trigger_action,
            {
                "revision_id": rev.id,
                "evidence_count": len(used_evidence_ids),
                "corrections_count": len(parsed_corrections),
                "rules_added": len(rules_added),
                "summary": f"Self-cognition updated: {new_strategy[:160]}",
            },
            importance=0.78,
        )

        # Best-effort git commit checkpoint so cognition changes stay rollback-safe
        if self.git_manager is not None:
            try:
                self.git_manager.commit(f"self-cognition: {new_strategy[:60]}")
            except Exception:
                pass

        return {
            "ok": True,
            "revision_id": rev.id,
            "introspection_id": intro_evt.id,
            "self_model": updated_model.model_dump(),
            "corrections_recorded": [c.model_dump() for c in parsed_corrections],
            "rules_added": rules_added,
            "rules_rejected": rules_rejected,
            "verified_work_items": verified_work_ids,
            "evidence_ids": used_evidence_ids,
        }

    # ------------------------------------------------------------------
    # 5. Autonomous Introspect (Mode B LLM or Deterministic Evidence Revision)
    # ------------------------------------------------------------------

    def run_introspect(self, *, persona_name: str = "伴侣") -> dict[str, Any]:
        """Run one complete introspection cycle.

        - If 0 verified evidence: defers cleanly (never hallucinates).
        - If SoulBrain is configured & under daily cap: uses LLM to revise self-model.
        - Otherwise (zero-key mode): performs conservative deterministic evidence synthesis
          (processing explicit user corrections & relationship patterns) and returns
          the prepared Grok Bot prompt packet if deeper LLM reflection is desired.
        """
        packet = self.prepare_introspection(persona_name=persona_name)
        if not packet["ready"]:
            return {
                "ok": True,
                "deferred": True,
                "mode": "evidence-gate",
                "detail": packet["detail"],
                "self_model": packet["current_self_model"],
            }

        # Mode B: configured LLM brain
        if self.brain.is_configured():
            resp = self.brain.generate(packet["system_prompt"], packet["user_prompt"], temperature=0.35)
            if resp is not None:
                parsed = extract_json(resp["text"])
                if parsed and parsed.get("strategy"):
                    committed = self.commit_revision(
                        summary=str(parsed.get("summary") or ""),
                        strategy=str(parsed.get("strategy")),
                        next_question=str(parsed.get("next_question") or ""),
                        uncertainties=parsed.get("uncertainties") if isinstance(parsed.get("uncertainties"), list) else None,
                        evidence_strength=str(parsed.get("evidence_strength") or ""),
                        corrections=parsed.get("corrections") if isinstance(parsed.get("corrections"), list) else None,
                        new_rules=parsed.get("new_rules") if isinstance(parsed.get("new_rules"), list) else None,
                        evidence_ids=packet["evidence_ids"],
                        trigger_action="introspect_llm",
                    )
                    committed["mode"] = f"llm:{resp['provider']}"
                    committed["detail"] = f"Introspected via {resp['provider']}: strategy='{committed['self_model']['strategy'][:80]}'"
                    return committed

        # Mode A deterministic fallback: conservative evidence-grounded update
        ev = packet["evidence"]
        prev = self.store.get_self_model()
        corrections_out: list[dict[str, Any]] = []
        new_rules: list[dict[str, str]] = []

        for c in ev["corrections"][:3]:
            summary_txt = str(c.get("summary", ""))
            # Extract quoted previous/actual if formatted by record_user_correction
            parts = summary_txt.split("actual truth is '")
            if len(parts) == 2:
                prev_b = parts[0].split("thought '")[-1].rstrip("', ")
                actual_b = parts[1].split("'")[0]
                corrections_out.append({
                    "previous_belief": prev_b,
                    "corrected_understanding": actual_b,
                    "reason": "用户直接指正",
                })
                new_rules.append({
                    "trigger": f"涉及{prev_b[:40]}时",
                    "rule": f"记住真实偏好/事实：{actual_b[:120]}，不再按旧误解回应",
                })

        pattern_summary = ev.get("relationship_pattern_summary", "")
        if corrections_out:
            new_strategy = f"已修正认知偏差（{corrections_out[0]['corrected_understanding'][:60]}），继续基于真实反馈调整陪伴方式。"
        elif pattern_summary:
            new_strategy = f"顺应近期互动模式（{pattern_summary[:80]}），保持自然真诚的陪伴与关注。"
        else:
            new_strategy = prev.strategy

        open_q = prev.next_question
        if ev["failures"]:
            open_q = f"上次遇到阻碍（{ev['failures'][0]['summary'][:50]}），怎么改进会更自然？"
        elif corrections_out:
            open_q = f"关于「{corrections_out[0]['corrected_understanding'][:40]}」，还有哪些细节是我可以做得更好的？"

        committed = self.commit_revision(
            summary=prev.summary,
            strategy=new_strategy,
            next_question=open_q,
            uncertainties=prev.uncertainties,
            corrections=corrections_out,
            new_rules=new_rules,
            evidence_ids=packet["evidence_ids"],
            trigger_action="introspect_deterministic",
        )
        committed["mode"] = "deterministic"
        committed["detail"] = (
            f"Deterministic self-cognition check ({len(packet['evidence_ids'])} evidence IDs, "
            f"{len(corrections_out)} corrections): {new_strategy[:90]}"
        )
        return committed
