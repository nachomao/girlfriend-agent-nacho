# src/core/chat_service.py
import json
import re
from typing import TypedDict

from src.core.models import ChatRequest, PersonaConfig, RelationshipState
from src.core.persona import resolve_trusted_level

LENGTH_CORRECTION_THRESHOLD = 35
LENGTH_CORRECTION_WINDOW = 3
LENGTH_CORRECTION_PROMPT = (
    "【长度纠偏】近3轮非控制/非破裂回复均超过35字，"
    "本轮（非控制层连环追问/非破裂层时）必须立刻收紧回 1–20 字的极冷短句或碎句，禁止展开解释。"
)

_NORMALIZE_RE = re.compile(r"[\s，。！？、；：,.!?;:'\"“”‘’（）()【】\[\]《》<>~～·…—\-_/]+")

_LAYER_MIN_LEVEL: dict[str, int] = {
    "tsundere": 1,
    "control": 2,
    "exclusive": 3,
    "sister": 4,
    "break": 6,
}

# Max consecutive sticky turns after initial trigger (None = unlimited until explicit exit)
STICKY_MAX_TURNS: dict[str, int | None] = {
    "control": 3,
    "exclusive": 3,
    "tsundere": 3,
    "sister": 4,
    "break": None,
}

_BREAK_FALSE_POSITIVE_MARKERS = (
    "聊天记录", "别人的", "和别人", "把她删", "把他删", "删别人",
    "开玩笑", "打比方", "假如", "如果", "会怎样", "你会怎样", "怎么样",
    "删软件", "卸载软件",
)
_BREAK_TRIGGERS = (
    "删掉你", "把你删", "删了你", "删除你", "换一个人格", "换掉你",
    "换人格", "重置你", "清空你", "不要你了", "不再理你", "彻底拒绝",
)
_BREAK_EXIT_MARKERS = (
    "不删了", "不删你", "不会删", "没要删", "不换了", "不换人格", "不会换",
    "不走了", "不离开", "不会走", "留下来", "留在你身边",
    "对不起", "抱歉", "我错了", "是我错了", "别难过", "别哭", "别怕",
    "我陪着你", "我陪你", "翻篇", "不提了", "和好", "原谅我",
    "刚才说气话", "开玩笑的", "吓你的",
)
_EXCLUSIVE_TRIGGERS = (
    "一个人静静", "想静静", "别管我", "别烦我", "先别理我", "离我远点",
)
_SISTER_TRIGGERS = (
    "好累", "难受", "睡不着", "低落", "崩溃", "委屈", "撑不住",
    "提不起劲", "空空的", "憋得难受", "想哭", "焦虑", "沮丧", "压力大", "心情不好",
    "心情差", "心情特别差", "心情很差", "心情糟", "心情太差",
    "好难过", "很难过", "太累了", "累死了", "心好累",
    "快撑不住", "顶不住", "扛不住", "失眠", "好压抑", "好窒息",
)
_CONTROL_TRIGGERS = (
    "没看手机", "失联", "刚看到消息", "好几个小时", "几个小时", "才回",
    "另一个ai", "别的ai", "其他ai", "跟别人聊", "和别人聊",
    "别的机器人", "其他机器人", "另一个机器人", "找别人聊", "陪别人聊",
    "找别的ai", "跟别的ai", "换个ai",
)
_TSUNDERE_TRIGGERS = (
    "可爱", "好看", "好相处", "喜欢你", "夸你",
)
_PERSONAL_QUESTION_MARKERS = (
    "你喜欢", "你讨厌", "你觉得", "你平时", "你习惯", "你的喜好", "你爱吃", "你为什么",
)

# Short replies treated as same-topic continuation (never trigger new-topic exit)
_SHORT_CONTINUATION_REPLIES = frozenset({
    "嗯", "哦", "好", "好的", "行", "行吧", "没事", "没啥", "没什么",
    "不想说", "不知道", "不清楚", "随便", "随你", "知道了", "明白",
    "没有", "不是", "嗯嗯", "算了", "好吧", "是吧", "也许", "忘了",
})

# Clear topic-switch / greeting / new-question / scene-change markers
_NEW_TOPIC_MARKERS = (
    "换个话题", "说点别的", "不说这个了", "不提这个了", "先不说这个",
    "顺便问", "问你个事", "问个问题", "帮我查", "帮我写", "帮我看看", "帮我算",
    "早安", "早上好", "中午好", "晚上好", "晚安",
    "吃饭了吗", "吃了吗", "今天天气", "明天天气", "天气怎么样",
    "吃什么", "去哪吃", "推荐一个", "怎么写", "怎么做", "多少钱",
    "几点了", "星期几", "周几", "在哪买", "怎么去", "怎么用", "是什么意思",
)
_NEW_TOPIC_STARTERS = (
    "对了", "话说", "突然想到", "刚到家", "刚出门", "刚刚看到",
    "今天公司", "今天上班", "明天要", "周末打算", "周末去", "待会去", "下班了", "刚下班",
)
_NEW_SCENE_KEYWORDS = (
    "买菜", "做饭", "点外卖", "吃午饭", "吃晚饭", "吃早饭", "去超市",
    "看电影", "打游戏", "去旅游", "寄快递", "取快递", "天气预报",
    "下雨了", "下雪了", "今天降温", "明天打算", "准备去逛",
)


def _normalize_for_match(text: str) -> str:
    """Lowercase and strip whitespace & common punctuation for dual-path keyword matching."""
    return _NORMALIZE_RE.sub("", (text or "").lower())


def _matches_any(raw_lower: str, norm: str, keywords: tuple[str, ...]) -> bool:
    """Match keywords against both raw lowercased text and normalized text."""
    return any((kw in raw_lower or kw in norm) for kw in keywords)


def _is_new_topic_message(msg: str, raw_lower: str, norm: str) -> bool:
    """Return True if the message clearly shifts to a new topic/scene or asks a new question."""
    if not norm or norm in _SHORT_CONTINUATION_REPLIES:
        return False
    if _matches_any(raw_lower, norm, _NEW_TOPIC_MARKERS):
        return True
    if any(norm.startswith(s) for s in _NEW_TOPIC_STARTERS):
        return True
    # Long new-scene sentence or long new question (short follow-ups like "你刚才是不是结巴了？" stay sticky)
    if len(norm) >= 18 and _matches_any(raw_lower, norm, _NEW_SCENE_KEYWORDS):
        return True
    if len(norm) >= 24 and ("?" in msg or "？" in msg):
        return True
    return False


def _detect_explicit_layer(raw_lower: str, norm: str, safe_level: int) -> str | None:
    """Detect explicit layer signal by strict v2 priority:
    break > exclusive > sister > control > tsundere > baseline(None).
    """
    # 1. Break layer (Lv6 only) with anti-false-trigger guard
    if safe_level >= 6 and _matches_any(raw_lower, norm, _BREAK_TRIGGERS):
        if not _matches_any(raw_lower, norm, _BREAK_FALSE_POSITIVE_MARKERS):
            return "break"

    # 2. Exclusive logic (Lv3+)
    if safe_level >= 3 and _matches_any(raw_lower, norm, _EXCLUSIVE_TRIGGERS):
        return "exclusive"

    # 3. Sister layer (Lv4+) - strictly higher priority than control on mixed signals
    if safe_level >= 4 and _matches_any(raw_lower, norm, _SISTER_TRIGGERS):
        return "sister"

    # 4. Control layer (Lv2+)
    if safe_level >= 2 and _matches_any(raw_lower, norm, _CONTROL_TRIGGERS):
        return "control"

    # 5. Tsundere layer (Lv1+)
    if safe_level >= 1 and _matches_any(raw_lower, norm, _TSUNDERE_TRIGGERS):
        return "tsundere"

    return None


def resolve_active_layer(
    user_message: str,
    level: int,
    persona: PersonaConfig | None = None,
    *,
    last_reply_layer: str | None = None,
    sticky_turns: int = 0,
) -> tuple[str | None, int]:
    """Resolve active layer and updated consecutive sticky turn counter.

    Priority: break > exclusive > sister > control > tsundere > baseline(None).
    When no explicit layer signal is present, inherits `last_reply_layer` unless:
      1) another layer signal is detected (handled above);
      2) clear new-topic signal appears (short replies like 嗯/哦/没事/不想说 do not exit);
      3) break layer receives soothing/apology/move-on signal;
      4) consecutive sticky limit reached (control/exclusive/tsundere: 3, sister: 4, break: unlimited).
    """
    if persona is None or not persona.layer_overrides:
        return None, 0

    safe_level = resolve_trusted_level(level)
    msg = (user_message or "").strip()
    raw_lower = msg.lower()
    norm = _normalize_for_match(msg)

    explicit = _detect_explicit_layer(raw_lower, norm, safe_level)
    if explicit is not None:
        return explicit, 0

    # No explicit signal: evaluate session stickiness
    prev = (last_reply_layer or "").strip().lower()
    if prev not in STICKY_MAX_TURNS:
        return None, 0

    if safe_level < _LAYER_MIN_LEVEL.get(prev, 99):
        return None, 0

    if prev == "break" and _matches_any(raw_lower, norm, _BREAK_EXIT_MARKERS):
        return None, 0

    if _is_new_topic_message(msg, raw_lower, norm):
        return None, 0

    max_turns = STICKY_MAX_TURNS[prev]
    cur_turns = max(0, int(sticky_turns))
    if max_turns is not None and cur_turns >= max_turns:
        return None, 0

    return prev, cur_turns + 1


def detect_active_layer(
    user_message: str,
    level: int,
    persona: PersonaConfig | None = None,
    *,
    last_reply_layer: str | None = None,
    sticky_turns: int = 0,
) -> str | None:
    """Detect active persona layer by strict priority: break > exclusive > sister > control > tsundere > baseline.

    Only activates for templates declaring layer_overrides; respects per-level unlock gates,
    anti-false-trigger rules for the break layer, dual-path normalized keyword matching,
    and optional session stickiness when `last_reply_layer` is provided.
    """
    layer, _ = resolve_active_layer(
        user_message,
        level,
        persona,
        last_reply_layer=last_reply_layer,
        sticky_turns=sticky_turns,
    )
    return layer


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

        # Update sticky layer state (affects reply layer only, never intimacy/level scoring)
        prev_layer = relationship.active_layer
        prev_sticky = relationship.sticky_layer_turns
        if not prev_layer and request.last_reply_layer and request.last_reply_layer != "baseline":
            prev_layer = request.last_reply_layer
            prev_sticky = 0
        trusted_level = resolve_trusted_level(relationship.current_level)
        resolved_layer, next_sticky = resolve_active_layer(
            request.user_message,
            trusted_level,
            persona,
            last_reply_layer=prev_layer,
            sticky_turns=prev_sticky,
        )
        relationship = relationship.model_copy(
            update={
                "active_layer": resolved_layer,
                "sticky_layer_turns": next_sticky,
            }
        )
        relationship._resolved_request = request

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
        if active_layer is not None:
            effective_layer = active_layer
        elif getattr(relationship, "_resolved_request", None) is request:
            effective_layer = relationship.active_layer
        else:
            prev_layer = relationship.active_layer
            prev_sticky = relationship.sticky_layer_turns
            if not prev_layer and request.last_reply_layer and request.last_reply_layer != "baseline":
                prev_layer = request.last_reply_layer
                prev_sticky = 0
            effective_layer = detect_active_layer(
                request.user_message,
                trusted_level,
                persona,
                last_reply_layer=prev_layer,
                sticky_turns=prev_sticky,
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