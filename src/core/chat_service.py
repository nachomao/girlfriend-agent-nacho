# src/core/chat_service.py
import json
from typing import TypedDict

from src.core.models import ChatRequest, PersonaConfig, RelationshipState
from src.core.persona import resolve_trusted_level

LENGTH_CORRECTION_THRESHOLD = 35
LENGTH_CORRECTION_WINDOW = 3
LENGTH_CORRECTION_PROMPT = (
    "【长度纠偏】近3轮非控制/非破裂回复均超过35字，"
    "本轮（非控制层连环追问/非破裂层时）必须立刻收紧回 1–20 字的极冷短句或碎句，禁止展开解释。"
)

_BREAK_FALSE_POSITIVE_MARKERS = (
    "聊天记录", "别人的", "和别人", "把她删", "把他删", "删别人",
    "开玩笑", "打比方", "假如", "如果", "会怎样", "你会怎样", "怎么样",
)
_BREAK_TRIGGERS = (
    "删掉你", "把你删", "删了你", "删除你", "换一个人格", "换掉你",
    "换人格", "重置你", "清空你", "不要你了", "不再理你", "彻底拒绝",
)
_EXCLUSIVE_TRIGGERS = (
    "一个人静静", "想静静", "别管我", "别烦我", "先别理我", "离我远点",
)
_SISTER_TRIGGERS = (
    "好累", "难受", "睡不着", "低落", "崩溃", "委屈", "撑不住",
    "提不起劲", "空空的", "憋得难受", "想哭", "焦虑", "沮丧", "压力大", "心情不好",
)
_CONTROL_TRIGGERS = (
    "没看手机", "失联", "刚看到消息", "好几个小时", "几个小时", "才回",
    "另一个ai", "别的ai", "其他ai", "跟别人聊", "和别人聊",
)
_TSUNDERE_TRIGGERS = (
    "可爱", "好看", "好相处", "喜欢你", "夸你",
)
_PERSONAL_QUESTION_MARKERS = (
    "你喜欢", "你讨厌", "你觉得", "你平时", "你习惯", "你的喜好", "你爱吃", "你为什么",
)


def detect_active_layer(
    user_message: str,
    level: int,
    persona: PersonaConfig | None = None,
) -> str | None:
    """Detect active persona layer by strict priority: break > exclusive > sister > control > tsundere > baseline.

    Only activates for templates declaring layer_overrides; respects per-level unlock gates
    and anti-false-trigger rules for the break layer.
    """
    if persona is None or not persona.layer_overrides:
        return None

    safe_level = resolve_trusted_level(level)
    msg = (user_message or "").strip()
    msg_lower = msg.lower()

    # 1. Break layer (Lv6 only) with anti-false-trigger guard
    if safe_level >= 6 and any(t in msg_lower for t in _BREAK_TRIGGERS):
        if not any(fp in msg_lower for fp in _BREAK_FALSE_POSITIVE_MARKERS):
            return "break"

    # 2. Exclusive logic (Lv3+)
    if safe_level >= 3 and any(t in msg_lower for t in _EXCLUSIVE_TRIGGERS):
        return "exclusive"

    # 3. Sister layer (Lv4+) - takes priority over control layer on mixed signals
    if safe_level >= 4 and any(t in msg_lower for t in _SISTER_TRIGGERS):
        return "sister"

    # 4. Control layer (Lv2+)
    if safe_level >= 2 and any(t in msg_lower for t in _CONTROL_TRIGGERS):
        return "control"

    # 5. Tsundere layer (Lv1+)
    if safe_level >= 1 and any(t in msg_lower for t in _TSUNDERE_TRIGGERS):
        return "tsundere"

    return None


def detect_personal_question(user_message: str) -> bool:
    """Return True if the user explicitly asks about the persona's preferences/views."""
    msg = (user_message or "").strip()
    return any(m in msg for m in _PERSONAL_QUESTION_MARKERS)


class ChatContext(TypedDict):
    """Typed return for ChatService.build_context() - eliminates string-key access errors."""

    full_prompt: str
    rel_summary: str
    memory_ctx: dict
    de_ai_instructions: str


class ChatService:
    """Chat request processing - business logic separated from router.

    Two-phase processing pattern:
    - mutate_state(): Phase 1 - state mutation (called under lock)
    - build_context(): Phase 2 - pure reads (called outside lock)
    """

    def __init__(self, persona_engine, memory_engine, evolve_engine, graph_engine=None, soul_engine=None):
        self.persona_engine = persona_engine
        self.memory_engine = memory_engine
        self.evolve_engine = evolve_engine
        self.graph_engine = graph_engine
        self.soul_engine = soul_engine

    def record_assistant_reply(
        self,
        reply_text: str,
        relationship: RelationshipState,
        layer: str = "baseline",
    ) -> RelationshipState:
        """Record an assistant reply's length & layer for anti-flattening tracking."""
        records = list(relationship.recent_reply_records)
        records.append({
            "length": len((reply_text or "").strip()),
            "layer": layer or "baseline",
        })
        return relationship.model_copy(update={"recent_reply_records": records[-10:]})

    def should_inject_length_correction(
        self,
        persona: PersonaConfig,
        relationship: RelationshipState,
        recent_replies: list[dict] | None = None,
    ) -> bool:
        """Return True if the last 3 non-control/non-break replies all exceeded 35 chars.

        Template-gated: only active for templates declaring output_ranges / layer_overrides / de_ai_policy.
        """
        if not (persona.output_ranges or persona.layer_overrides or persona.de_ai_policy):
            return False

        raw_records = recent_replies if recent_replies is not None else relationship.recent_reply_records
        non_exempt_lengths: list[int] = []
        for item in raw_records:
            if isinstance(item, dict):
                layer = str(item.get("layer", "baseline")).lower()
                if layer in ("control", "break"):
                    continue
                if "length" in item:
                    length = int(item["length"])
                else:
                    length = len(str(item.get("text", "")).strip())
                non_exempt_lengths.append(length)
            elif isinstance(item, int):
                non_exempt_lengths.append(item)
            elif isinstance(item, str):
                non_exempt_lengths.append(len(item.strip()))

        if len(non_exempt_lengths) < LENGTH_CORRECTION_WINDOW:
            return False
        return all(n > LENGTH_CORRECTION_THRESHOLD for n in non_exempt_lengths[-LENGTH_CORRECTION_WINDOW:])

    def mutate_state(
        self, request: ChatRequest, persona: PersonaConfig, relationship: RelationshipState
    ) -> RelationshipState:
        """Phase 1: State mutation (to be called under lock).

        Updates intimacy, attributes, checks for level-up, and records user presence in SoulEngine.
        Returns the updated relationship for commit + persist.
        """
        if request.last_assistant_reply is not None:
            relationship = self.record_assistant_reply(
                request.last_assistant_reply,
                relationship,
                layer=request.last_reply_layer or "baseline",
            )

        relationship = self.evolve_engine.update_intimacy(request.interaction_type, relationship)
        relationship = self.evolve_engine.add_interaction_attributes(request.interaction_type, relationship)

        if self.evolve_engine.check_level_up(relationship):
            new_level = relationship.current_level + 1
            relationship = self.evolve_engine.process_level_up(new_level, relationship)

        if self.soul_engine is not None:
            self.soul_engine.record_user_interaction()

        return relationship

    def build_context(
        self,
        request: ChatRequest,
        persona: PersonaConfig,
        relationship: RelationshipState,
        *,
        active_layer: str | None = None,
        recent_replies: list[dict] | None = None,
        has_known_facts: bool | None = None,
    ) -> ChatContext:
        """Phase 2: Build prompt context (called outside lock).

        Uses committed relationship snapshot for all reads.
        Returns dict with keys: full_prompt, rel_summary, memory_ctx, de_ai_instructions.
        """
        trusted_level = resolve_trusted_level(relationship.current_level)
        effective_layer = (
            active_layer
            if active_layer is not None
            else detect_active_layer(request.user_message, trusted_level, persona)
        )

        current_persona = self.persona_engine.get_current_persona(
            persona, relationship, active_layer=effective_layer
        )
        level_prompt = self.persona_engine.get_level_prompt(
            trusted_level, relationship, persona=persona
        )

        memory_ctx = self.memory_engine.get_injection_context(
            request.user_message, request.level, relationship,
            graph_engine=self.graph_engine,
        )

        user_asked_personal = detect_personal_question(request.user_message)
        known_facts_flag = (
            has_known_facts
            if has_known_facts is not None
            else bool(memory_ctx.get("memory_fragments"))
        )
        de_ai_instructions = self.persona_engine.get_de_ai_instructions(
            relationship,
            persona=persona,
            user_asked_personal=user_asked_personal,
            has_known_facts=known_facts_flag,
        )

        full_prompt = f"{level_prompt}\n\n当前人格倾向：{current_persona.model_dump_json()}"

        if persona.speech_style_by_level:
            resolved_style = self.persona_engine.resolve_speech_style(persona, trusted_level)
            unlocked_style = {k: v for k, v in resolved_style.items() if v}
            if unlocked_style:
                full_prompt = (
                    f"{full_prompt}\n\n当前等级可用语风参考（Lv{trusted_level}）："
                    f"{json.dumps(unlocked_style, ensure_ascii=False)}"
                )
            memory_ctx["speech_style_resolved"] = resolved_style
            memory_ctx["active_layer"] = effective_layer or "baseline"

        # Inject Agent Soul self-model, pending discoveries, and behavioral rules progressively
        if self.soul_engine is not None:
            soul_budget = {1: 900, 2: 1800, 3: 3200}.get(request.level, 1200)
            soul_ctx = self.soul_engine.get_context(
                max_chars=soul_budget,
                surface_discoveries=True,
            )
            full_prompt = f"{full_prompt}\n\n{soul_ctx['context_prompt']}"
            memory_ctx["soul_context"] = soul_ctx["structured"]

        if self.should_inject_length_correction(
            persona, relationship, recent_replies=recent_replies
        ):
            full_prompt = f"{full_prompt}\n\n{LENGTH_CORRECTION_PROMPT}"

        rel_summary = f"等级Lv{trusted_level} 亲密度{relationship.intimacy_points}"

        return {
            "full_prompt": full_prompt,
            "rel_summary": rel_summary,
            "memory_ctx": memory_ctx,
            "de_ai_instructions": de_ai_instructions,
        }