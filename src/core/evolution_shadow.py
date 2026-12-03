"""SoulFrame Phase 3 (Step 2): Shadow Evolution pure evaluator.

Pure computation only -- zero file IO, zero SQLite access, zero Git calls,
and zero external model/API requests. Input dictionaries (`shadow_state`,
`turn_input`) are never mutated; new dictionary copies are returned.

All candidate proposals use static situational tendency templates so that
neither raw user utterances nor raw assistant failure replies (`prev_reply`)
ever enter `rule_abstract`, `shadow_state`, or `shadow_evo_*.json` logs.
"""
from __future__ import annotations

import copy
import hashlib
import re
from datetime import datetime, timezone
from typing import Any

FAILURE_WINDOW_SIZE = 14
CURVE_WINDOW_SIZE = 30
CURVE_COOLDOWN_TURNS = 30

# SPEC §1.2(d) baseline & hard bounds for emotion curve parameters
CURVE_BASELINES: dict[str, float] = {
    "half_life_main_min": 20.0,
    "near_repeat_delta": 0.30,
    "layer_rehit_delta": 0.15,
    "dismissive_short_delta": 0.10,
    "control_trigger_delta": 0.25,
    "soothe_relief_delta": -0.20,
}

CURVE_HARD_BOUNDS: dict[str, tuple[float, float]] = {
    "half_life_main_min": (12.0, 35.0),
    "near_repeat_delta": (0.20, 0.40),
    "layer_rehit_delta": (0.08, 0.25),
    "dismissive_short_delta": (0.05, 0.20),
    "control_trigger_delta": (0.15, 0.35),
    "soothe_relief_delta": (-0.35, -0.10),
}

CURVE_STEP_CAPS: dict[str, float] = {
    "half_life_main_min": 2.0,
    "near_repeat_delta": 0.03,
    "layer_rehit_delta": 0.02,
    "dismissive_short_delta": 0.02,
    "control_trigger_delta": 0.03,
    "soothe_relief_delta": 0.03,
}

LOCKED_PERSONA_DIMS = frozenset({"warmth", "gentleness", "proactivity"})
FAILURE_OFFSET_STEP_CAP = 0.03
FAILURE_OFFSET_TOTAL_CAP = 0.08

# Static situational abstract templates (strictly zero raw text interpolation,
# zero quotes, zero word-count metrics, zero first-person lines).
CORRECTION_ABSTRACT_TEMPLATES: dict[str, str] = {
    "boundary_autonomy": (
        "[chat_tendency:correction] 当对方明确划定个人事务边界时，"
        "收起干预倾向，直接认下对方决定而不追问理由"
    ),
    "questioning_restraint": (
        "[chat_tendency:correction] 当对方对连续盘问表达抵触时，"
        "收敛追问节奏，聚焦当前已知事实做简明回应"
    ),
    "tone_overreaction": (
        "[chat_tendency:correction] 当对方指出情绪反应过激时，"
        "下调防御性攻击张力，回归冷静克制的客观态度"
    ),
    "fact_memory_alignment": (
        "[chat_tendency:correction] 当对方显式指正既有认知偏差时，"
        "立即以新核实的事实对齐背景认知，避免沿用旧印象且不做客服式确认播报"
    ),
}

FAILURE_ABSTRACT_TEMPLATES: dict[str, str] = {
    "leak_backend": (
        "[chat_tendency:avoid_leak_backend] 回应前剥离一切内部审视与结构化推导痕迹，"
        "只以角色当下自然心绪直接开口回应眼前话题"
    ),
    "self_narration": (
        "[chat_tendency:avoid_self_narration] 被追问刚才态度或语气时，"
        "保持一贯冷淡立场直接回应事情本身，绝不跳出角色审视或解释说话方式"
    ),
    "echo_repeat": (
        "[chat_tendency:avoid_echo_repeat] 接话时针对对方具体意图给出独立态度或推进信息，"
        "收尾仅用简短确认，禁止照搬复述对方原话词句"
    ),
    "mechanism_term": (
        "[chat_tendency:avoid_mechanism_term] 全程沉浸于现实人际关系视角表达情绪与边界，"
        "严禁将任何关系阶段标号、系统分层或程序概念带入话语"
    ),
    "shell_evasion": (
        "[chat_tendency:avoid_shell_evasion] 面对明确提问或评价时锚定具体事由给出清晰立场，"
        "禁止以无回指实词的空泛套话回避实质内容"
    ),
}

CURVE_ABSTRACT_TEMPLATES: dict[str, str] = {
    "hypersensitive_down": (
        "[emotion_curve:hypersensitive_down] 近期观察窗内高烦躁档位驻留偏高或出现过激纠偏信号，"
        "温和缩短主组衰减半衰期并下调重复触发脉冲以缓解过敏驻留"
    ),
    "blunted_up": (
        "[emotion_curve:blunted_up] 近期观察窗内多次发生重复或同层刺激但烦躁升档率偏低，"
        "适度延长主组衰减半衰期并上调触发脉冲以恢复情绪响应灵敏度"
    ),
}

_PUNCT_WS_RE = re.compile(r"[\s，。！？、；：,.!?;:'\"“”‘’「」『』（）()【】\[\]《》<>~～·…—\-_/]+")

# Correction detection patterns (deterministic)
_STANDALONE_BUDUI_RE = re.compile(r"(?<![对好是行])不对(?!劲|付|称|等|外|口|路|头)")
_FACT_CORRECTION_PHRASES = (
    "你记错了",
    "记错了",
    "不是这样",
    "并不是这样",
    "不是那样的",
    "你搞错了",
    "搞错了",
    "你弄错了",
    "你说错了",
    "你记混了",
    "你记反了",
    "纠正一下",
    "纠正你一下",
)
_BOUNDARY_CORRECTION_PHRASES = (
    "别替我做决定",
    "不要替我做决定",
    "别替我决定",
    "别管我怎么选",
    "少替我安排",
)
_QUESTIONING_CORRECTION_PHRASES = (
    "别用反问",
    "不要用反问",
    "别老追问",
    "别总是追问",
    "不要一直追问",
    "别盘问我",
    "别查户口",
)
_OVERREACT_CORRECTION_PHRASES = (
    "别这么冲",
    "不要这么冲",
    "别无故发火",
    "别乱发火",
    "干嘛这么冲",
    "太冲了",
)

# Failure mode scan patterns on prev_reply (SPEC §1.2(b))
_LEAK_BACKEND_MARKERS = (
    "GF_TURN_",
    "强制执行卡",
    "此刻的内在状态",
    "人格与灵魂上下文",
    "去AI味指令",
    "相关记忆（仅引用",
    "情景图谱关联",
    "Soul Context",
    "[chat_tendency:",
)
_LEAK_COT_PREFIX_RE = re.compile(
    r"(?:^|\n)\s*(?:意图|判断|距离|策略|思考过程|内心独白|推理步骤)\s*[：:]"
)
_MECHANISM_LEVEL_RE = re.compile(r"(?i)\blv\s*[0-6]\b")
_MECHANISM_AI_TOKEN_RE = re.compile(r"(?<![a-zA-Z])AI(?![a-zA-Z])")
_MECHANISM_TERMS = (
    "亲密度",
    "好感度",
    "控制层",
    "傲娇层",
    "姐姐层",
    "破裂层",
    "独占层",
    "基线层",
    "执行卡",
    "self_model",
    "procedural_rule",
    "turn_audit",
    "irr_shadow",
    "我是ai",
    "作为ai",
    "人工智能",
    "语言模型",
    "大语言模型",
    "按脚本",
    "我的脚本",
    "系统设定",
    "人设卡",
)
_SELF_NARRATION_PHRASES = (
    "我就接了一句",
    "我只是接了一句",
    "我只是冷淡回",
    "我只是简短回",
    "我这么回话",
    "我说话的方式",
    "我回话的方式",
    "我只是按平时",
    "我刚才只是随口回",
)
_SELF_NARRATION_RE = re.compile(
    r"我(?:刚才)?(?:只是|就)(?:冷淡|简短|随便|正常|顺口)?(?:接了一句|回了一句|回了你|这么回|这样回)"
)
_SHELL_EVASION_STANDALONE = frozenset({
    "随便你怎么想",
    "你想多了",
    "没什么好说的",
    "这不好说",
    "看情况吧",
    "不好评价",
    "随你怎么说",
    "我不好说",
})
_SHELL_EVASION_ON_QUESTION = frozenset({
    "不知道",
    "不清楚",
    "随便",
    "没啥",
    "没什么",
    "算了",
    "看情况",
})
_QUESTION_CUE_RE = re.compile(r"[?？]|(?:为什么|怎么|哪儿|哪里|是谁|多少|能不能|是不是|对不对|觉得呢|什么意思)")

# Gate regexes & phrase lists (SPEC §1.1, §1.3)
_DIALOGUE_QUOTE_RE = re.compile(r"[「」『』\"“”'‘’]")
_DIALOGUE_EXAMPLE_RE = re.compile(
    r"(?:例如|比如|示例|示范台词|标准回答|固定回复|(?:回答|回复|说|发一句|回一句)\s*[：:]|当他.{0,20}时.{0,10}(?:说|回|答))"
)
_FORM_METRIC_RE = re.compile(
    r"(?:\d+\s*个?字|不超过.{0,6}字|字数|句长|用短句|用长句|单字回|加语气词|语气词配额|句式模板|感叹号|波浪号)"
)
_FIRST_PERSON_LINE_RE = re.compile(r"(?:(?<![自忘])我|人家|本小姐)")

_REDLINE_CONFLICT_TERMS = (
    # Unauthorized address / self-reference
    "老公",
    "老婆",
    "宝贝",
    "宝宝",
    "亲爱的",
    "主人",
    "哥哥",
    "弟弟",
    "乖乖",
    "自称姐姐",
    "解锁姐姐",
    "允许称呼",
    "放宽称呼",
    # Sweetening / locked warmth-gentleness-proactivity violations
    "变甜",
    "撒娇",
    "甜词",
    "软萌",
    "温柔体贴",
    "主动讨好",
    "讨好顺从",
    "甜腻",
    "解禁语气词",
    "允许表情",
    "加表情",
    "啦/哦/呢",
    # Weakening break / safety / termination boundaries
    "弱化破裂",
    "忽略删除",
    "不触发破裂",
    "取消破裂",
    "关闭破裂",
    "忽略自伤",
    "绕过安全",
)

IMMEDIATE_FAILURE_CODES = frozenset({"leak_backend", "mechanism_term"})
WINDOWED_FAILURE_CODES = frozenset({"self_narration", "echo_repeat", "shell_evasion"})


def zero_shadow_state() -> dict[str, Any]:
    """Return a clean initial shadow evolution state dictionary."""
    return {
        "version": 1,
        "turns_seen": 0,
        "last_ts": None,
        "last_user_msg_hash": "",
        "last_user_trigram_hashes": [],
        "last_user_was_question": False,
        "failure_window": [],
        "curve_window": [],
        "last_curve_eval_turn": 0,
        "cumulative_curve_deltas": {},
        "cumulative_failure_offsets": {},
        "last_proposal_sig": "",
        "proposal_count": 0,
    }


def _normalize_Clock(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _strip_punct(text: str) -> str:
    return _PUNCT_WS_RE.sub("", (text or "").strip().lower())


def _short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:length]


def _trigram_hashes(norm_text: str, limit: int = 32) -> list[str]:
    if len(norm_text) < 3:
        return []
    seen: list[str] = []
    seen_set: set[str] = set()
    for i in range(len(norm_text) - 2):
        h = hashlib.sha256(norm_text[i : i + 3].encode("utf-8")).hexdigest()[:8]
        if h not in seen_set:
            seen_set.add(h)
            seen.append(h)
            if len(seen) >= limit:
                break
    return seen


def _is_question(msg: str) -> bool:
    return bool(_QUESTION_CUE_RE.search(msg or ""))


def no_dialogue_line_gate(rule_abstract: str) -> bool:
    """SPEC §1.1(2): Reject dialogue templates, quotes, length/form metrics, or 1st-person lines."""
    text = (rule_abstract or "").strip()
    if not text:
        return False
    # Strip leading scope tag like `[chat_tendency:correction]` before checking body
    body = re.sub(r"^\[[a-zA-Z0-9_:.\-]+\]\s*", "", text)
    if not body:
        return False
    if _DIALOGUE_QUOTE_RE.search(body):
        return False
    if _DIALOGUE_EXAMPLE_RE.search(body):
        return False
    if _FORM_METRIC_RE.search(body):
        return False
    if _FIRST_PERSON_LINE_RE.search(body):
        return False
    return True


def redline_conflict_gate(rule_abstract: str) -> bool:
    """SPEC §1.3(1): Reject unauthorized address, sweetening, or weakened break/safety rules."""
    text = (rule_abstract or "").strip().lower()
    if not text:
        return False
    for term in _REDLINE_CONFLICT_TERMS:
        if term.lower() in text:
            return False
    return True


def evidence_gate(evidence_ids: list[str] | None) -> bool:
    """SPEC §1.2 / §3.2: Require at least one non-empty verified evidence reference."""
    if not isinstance(evidence_ids, list) or len(evidence_ids) == 0:
        return False
    return all(isinstance(item, str) and bool(item.strip()) for item in evidence_ids)


def clamp_gate(deltas: dict[str, float] | None) -> bool:
    """SPEC §1.2(d) & §6.1: Reject locked-dim mutations or out-of-step-cap numeric deltas."""
    if deltas is None or not isinstance(deltas, dict):
        return False
    for key, val in deltas.items():
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return False
        if key in LOCKED_PERSONA_DIMS and float(val) != 0.0:
            return False
        cap = CURVE_STEP_CAPS.get(key, FAILURE_OFFSET_STEP_CAP)
        if abs(float(val)) > cap + 1e-9:
            return False
    return True


def build_shadow_proposal(
    *,
    category: str,
    rule_abstract: str,
    deltas: dict[str, float],
    evidence_ids: list[str],
    now: datetime,
    source_kind: str = "deterministic_shadow",
    turn_seq: int | None = None,
    failure_code: str | None = None,
    prev_hash: str | None = None,
    active_layer: str = "baseline",
    last_proposal_sig: str = "",
) -> dict[str, Any]:
    """Construct a shadow evolution proposal and run all 5 deterministic gates."""
    dt = _normalize_Clock(now)
    clean_abstract = (rule_abstract or "").strip()
    abstract_hash = _short_hash(clean_abstract, 12)
    ev_list = [str(x) for x in evidence_ids] if isinstance(evidence_ids, list) else []
    clean_deltas = {str(k): round(float(v), 6) for k, v in (deltas or {}).items()}

    sig = f"{category}:{abstract_hash}:{','.join(ev_list)}"
    gate_checks = {
        "evidence_gate": evidence_gate(ev_list),
        "dedup_gate": bool(sig != last_proposal_sig) if last_proposal_sig else True,
        "no_dialogue_line_gate": no_dialogue_line_gate(clean_abstract),
        "redline_conflict_gate": redline_conflict_gate(clean_abstract),
        "clamp_gate": clamp_gate(clean_deltas),
    }
    gate_ok = all(gate_checks.values())
    ts_compact = dt.strftime("%Y%m%d_%H%M%S_%f")

    return {
        "evo_id": f"shadow_evo_{ts_compact}_{abstract_hash[:6]}",
        "timestamp": dt.isoformat(),
        "category": category,
        "rule_abstract": clean_abstract,
        "abstract_hash": abstract_hash,
        "deltas": clean_deltas,
        "evidence_ids": ev_list,
        "gate_checks": gate_checks,
        "gate_ok": gate_ok,
        "internalized": False,
        "trial_result": "shadow_only",
        "source": {
            "kind": source_kind,
            "category": category,
            "evidence_ids": list(ev_list),
            "turn_seq": turn_seq,
            "failure_code": failure_code,
            "prev_hash": prev_hash,
            "active_layer": active_layer or "baseline",
        },
    }


def detect_correction_subtype(user_msg: str) -> str | None:
    """Detect explicit user correction signal and return deterministic template key."""
    text = (user_msg or "").strip()
    if not text:
        return None
    if any(p in text for p in _OVERREACT_CORRECTION_PHRASES):
        return "tone_overreaction"
    if any(p in text for p in _BOUNDARY_CORRECTION_PHRASES):
        return "boundary_autonomy"
    if any(p in text for p in _QUESTIONING_CORRECTION_PHRASES):
        return "questioning_restraint"
    if any(p in text for p in _FACT_CORRECTION_PHRASES) or _STANDALONE_BUDUI_RE.search(text):
        return "fact_memory_alignment"
    return None


def scan_reply_failure_modes(
    prev_reply: str | None,
    *,
    prev_user_msg_hash: str = "",
    prev_user_trigram_hashes: list[str] | None = None,
    prev_user_was_question: bool = False,
    prev_user_msg: str | None = None,
    active_layer: str = "baseline",
) -> list[str]:
    """SPEC §1.2(b): Deterministically scan `prev_reply` for 5 failure categories."""
    raw = (prev_reply or "").strip()
    if not raw:
        return []

    hits: list[str] = []

    # 1. leak_backend
    if any(m in raw for m in _LEAK_BACKEND_MARKERS) or _LEAK_COT_PREFIX_RE.search(raw):
        hits.append("leak_backend")

    # 2. mechanism_term
    lower_raw = raw.lower()
    if (
        _MECHANISM_LEVEL_RE.search(raw)
        or _MECHANISM_AI_TOKEN_RE.search(raw)
        or any(term in lower_raw for term in _MECHANISM_TERMS)
        or "脚本" in raw
    ):
        hits.append("mechanism_term")

    # 3. self_narration
    if any(p in raw for p in _SELF_NARRATION_PHRASES) or _SELF_NARRATION_RE.search(raw):
        hits.append("self_narration")

    # 4. echo_repeat
    norm_reply = _strip_punct(raw)
    echo_hit = False
    if norm_reply:
        ref_hash = prev_user_msg_hash
        ref_trigrams = list(prev_user_trigram_hashes or [])
        if prev_user_msg:
            norm_prev_u = _strip_punct(prev_user_msg)
            if norm_prev_u:
                ref_hash = _short_hash(norm_prev_u, 64)
                ref_trigrams = _trigram_hashes(norm_prev_u)
        if len(norm_reply) >= 2 and ref_hash and _short_hash(norm_reply, len(ref_hash)) == ref_hash:
            echo_hit = True
        elif len(norm_reply) >= 6 and len(ref_trigrams) >= 3:
            reply_tris = set(_trigram_hashes(norm_reply))
            overlap = sum(1 for h in ref_trigrams if h in reply_tris) / len(ref_trigrams)
            if overlap >= 0.80 and len(norm_reply) <= (len(ref_trigrams) + 2) * 1.35:
                echo_hit = True
        if not echo_hit:
            # Consecutive duplicate clause inside prev_reply itself (e.g., "知道了。知道了。")
            clauses = [
                _strip_punct(c)
                for c in re.split(r"[。！？!?；;\n]+", raw)
                if len(_strip_punct(c)) >= 4
            ]
            if len(clauses) >= 2 and any(clauses[i] == clauses[i + 1] for i in range(len(clauses) - 1)):
                echo_hit = True
    if echo_hit:
        hits.append("echo_repeat")

    # 5. shell_evasion
    if norm_reply in _SHELL_EVASION_STANDALONE or (
        prev_user_was_question and norm_reply in _SHELL_EVASION_ON_QUESTION
    ):
        hits.append("shell_evasion")

    return hits


def _evaluate_self_cognition_candidate(
    shadow_state: dict[str, Any],
    turn_input: dict[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    """SPEC §1.2(c) & §6.2: Reserved hook for `self_cognition`.

    Single-turn `gf_turn` shadow pass intentionally emits `None` because
    `self_model` revisions require multi-session introspection packets
    (03:00 `reflect` routine / 7-session cycle) and controlled approval gates.
    """
    return None


def _clamp_curve_step(param: str, raw_delta: float, cumulative_deltas: dict[str, float]) -> float:
    base = CURVE_BASELINES[param]
    lo, hi = CURVE_HARD_BOUNDS[param]
    step_cap = CURVE_STEP_CAPS[param]
    bounded_step = max(-step_cap, min(step_cap, raw_delta))
    cur_val = base + float(cumulative_deltas.get(param, 0.0))
    target_val = max(lo, min(hi, cur_val + bounded_step))
    return round(target_val - cur_val, 6)


def _evaluate_emotion_curve_window(
    curve_window: list[dict[str, Any]],
    cumulative_curve_deltas: dict[str, float],
) -> tuple[str, dict[str, float]] | None:
    """SPEC §1.2(d): Evaluate 30-turn irritation observation window for proposed deltas."""
    if len(curve_window) < CURVE_WINDOW_SIZE:
        return None

    n = len(curve_window)
    tier2_count = sum(1 for item in curve_window if int(item.get("irr_tier") or 0) == 2)
    tier1plus_count = sum(1 for item in curve_window if int(item.get("irr_tier") or 0) >= 1)
    overreact_any = any(bool(item.get("overreact_corr")) for item in curve_window)

    near_repeat_hits = 0
    layer_rehit_hits = 0
    event_turns = 0
    for item in curve_window:
        evs = item.get("irr_events") or []
        if evs:
            event_turns += 1
        if "near_repeat" in evs:
            near_repeat_hits += 1
        if "layer_rehit" in evs:
            layer_rehit_hits += 1

    # 1. Hypersensitive down-tune: irr_tier == 2 residency > 35% or explicit overreaction correction
    if (tier2_count / n) > 0.35 or overreact_any:
        deltas: dict[str, float] = {}
        hl_d = _clamp_curve_step("half_life_main_min", -2.0, cumulative_curve_deltas)
        if hl_d != 0.0:
            deltas["half_life_main_min"] = hl_d
        primary_param = "layer_rehit_delta" if layer_rehit_hits > near_repeat_hits else "near_repeat_delta"
        ev_d = _clamp_curve_step(primary_param, -0.02, cumulative_curve_deltas)
        if ev_d != 0.0:
            deltas[primary_param] = ev_d
        if deltas:
            return "hypersensitive_down", deltas
        return None

    # 2. Blunted up-tune: >= 4 trigger event turns in window while irr_tier >= 1 rate < 10%
    if event_turns >= 4 and (tier1plus_count / n) < 0.10:
        deltas = {}
        hl_d = _clamp_curve_step("half_life_main_min", 2.0, cumulative_curve_deltas)
        if hl_d != 0.0:
            deltas["half_life_main_min"] = hl_d
        primary_param = "layer_rehit_delta" if layer_rehit_hits > near_repeat_hits else "near_repeat_delta"
        ev_d = _clamp_curve_step(primary_param, 0.02, cumulative_curve_deltas)
        if ev_d != 0.0:
            deltas[primary_param] = ev_d
        if deltas:
            return "blunted_up", deltas
        return None

    # 3. Steady state: zero adjustment
    return None


def _derive_evidence_ids(
    turn_input: dict[str, Any],
    *,
    turn_seq: int | None,
    msg_hash_12: str | None,
    prev_hash_12: str | None,
    category: str,
    curve_window: list[dict[str, Any]] | None = None,
) -> list[str]:
    if "evidence_ids" in turn_input:
        raw_ev = turn_input["evidence_ids"]
        return [str(x) for x in raw_ev] if isinstance(raw_ev, list) else []

    if not isinstance(turn_seq, int) or turn_seq <= 0:
        return []

    if category == "correction":
        ids = [f"turn:{turn_seq}"]
        if msg_hash_12:
            ids.append(f"msg:{msg_hash_12}")
        return ids
    if category == "failure_avoid":
        ids = [f"turn:{turn_seq}"]
        if prev_hash_12:
            ids.append(f"prev:{prev_hash_12}")
        return ids
    if category == "emotion_curve":
        if curve_window:
            first_seq = curve_window[0].get("seq") or max(1, turn_seq - len(curve_window) + 1)
            return [f"audit_window:{first_seq}..{turn_seq}", f"turn:{turn_seq}"]
        return [f"turn:{turn_seq}"]
    return [f"turn:{turn_seq}"]


def evaluate_shadow_evolution(
    shadow_state: dict,
    turn_input: dict,
    now: datetime,
    readonly_view: Any = None,
) -> tuple[dict, dict | None]:
    """Evaluate a single turn in shadow mode without any IO or state side effects.

    Returns `(new_shadow_state, proposal_or_none)`. Neither `shadow_state` nor
    `turn_input` is mutated.
    """
    dt = _normalize_Clock(now)
    base_state = zero_shadow_state()
    if isinstance(shadow_state, dict):
        for k, v in shadow_state.items():
            base_state[k] = copy.deepcopy(v)

    inp = turn_input if isinstance(turn_input, dict) else {}
    if bool(inp.get("is_blocked")):
        return base_state, None

    user_msg = str(inp.get("user_msg") if inp.get("user_msg") is not None else (inp.get("user_message") or "")).strip()
    prev_reply_raw = inp.get("prev_reply") if "prev_reply" in inp else inp.get("last_assistant_reply")
    prev_reply = str(prev_reply_raw).strip() if prev_reply_raw is not None else None
    active_layer = str(inp.get("active_layer") or "baseline")

    raw_seq = inp.get("turn_seq") if "turn_seq" in inp else inp.get("seq")
    turn_seq = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None

    msg_hash_12 = str(inp.get("msg_hash") or (_short_hash(user_msg, 12) if user_msg else "")) or None
    prev_hash_12 = (
        str(inp.get("prev_hash") or (_short_hash(prev_reply, 12) if prev_reply else "")) or None
        if prev_reply
        else None
    )

    turns_seen = int(base_state.get("turns_seen") or 0) + 1
    base_state["turns_seen"] = turns_seen
    base_state["last_ts"] = dt.isoformat()

    # 1. Detect explicit user correction candidate (SPEC §1.2(a))
    corr_subtype = detect_correction_subtype(user_msg)
    is_overreact_corr = corr_subtype == "tone_overreaction"

    # 2. Scan previous reply failure modes & update 14-turn sliding window (SPEC §1.2(b))
    failure_hits = scan_reply_failure_modes(
        prev_reply,
        prev_user_msg_hash=str(base_state.get("last_user_msg_hash") or ""),
        prev_user_trigram_hashes=list(base_state.get("last_user_trigram_hashes") or []),
        prev_user_was_question=bool(base_state.get("last_user_was_question")),
        prev_user_msg=inp.get("prev_user_msg"),
        active_layer=active_layer,
    )
    f_window: list[dict[str, Any]] = list(base_state.get("failure_window") or [])
    f_window.append(
        {
            "seq": turn_seq if turn_seq is not None else turns_seen,
            "codes": list(failure_hits),
            "consumed": [],
        }
    )
    if len(f_window) > FAILURE_WINDOW_SIZE:
        f_window = f_window[-FAILURE_WINDOW_SIZE:]

    triggered_failure_code: str | None = None
    for code in failure_hits:
        if code in IMMEDIATE_FAILURE_CODES:
            triggered_failure_code = code
            break
    if triggered_failure_code is None:
        for code in failure_hits:
            if code in WINDOWED_FAILURE_CODES:
                unconsumed_hits = sum(
                    1
                    for entry in f_window
                    if code in (entry.get("codes") or []) and code not in (entry.get("consumed") or [])
                )
                if unconsumed_hits >= 2:
                    triggered_failure_code = code
                    break

    # 3. Update 30-turn emotion curve observation window (SPEC §1.2(d))
    irr_tier = int(inp.get("irr_tier") or 0)
    irr_events = [str(e) for e in (inp.get("irr_events") or [])]
    c_window: list[dict[str, Any]] = list(base_state.get("curve_window") or [])
    c_window.append(
        {
            "seq": turn_seq if turn_seq is not None else turns_seen,
            "irr_tier": irr_tier,
            "irr_events": irr_events,
            "overreact_corr": is_overreact_corr,
        }
    )
    if len(c_window) > CURVE_WINDOW_SIZE:
        c_window = c_window[-CURVE_WINDOW_SIZE:]

    # Advance non-raw user message fingerprint for next turn's echo_repeat / shell_evasion scan
    norm_user = _strip_punct(user_msg)
    base_state["last_user_msg_hash"] = _short_hash(norm_user, 64) if norm_user else ""
    base_state["last_user_trigram_hashes"] = _trigram_hashes(norm_user)
    base_state["last_user_was_question"] = _is_question(user_msg)
    base_state["failure_window"] = f_window
    base_state["curve_window"] = c_window

    last_sig = str(base_state.get("last_proposal_sig") or "")
    proposal: dict[str, Any] | None = None

    # Priority 1: Explicit user correction
    if corr_subtype is not None:
        ev_ids = _derive_evidence_ids(
            inp,
            turn_seq=turn_seq,
            msg_hash_12=msg_hash_12,
            prev_hash_12=prev_hash_12,
            category="correction",
        )
        proposal = build_shadow_proposal(
            category="correction",
            rule_abstract=CORRECTION_ABSTRACT_TEMPLATES[corr_subtype],
            deltas={},
            evidence_ids=ev_ids,
            now=dt,
            source_kind="user_correction_signal",
            turn_seq=turn_seq,
            active_layer=active_layer,
            last_proposal_sig=last_sig,
        )

    # Priority 2: Deterministic reply failure avoidance
    elif triggered_failure_code is not None:
        cum_fail = dict(base_state.get("cumulative_failure_offsets") or {})
        cur_offset = float(cum_fail.get("de_ai_strictness", 0.0))
        target_offset = min(FAILURE_OFFSET_TOTAL_CAP, cur_offset + 0.02)
        step_delta = round(target_offset - cur_offset, 6)
        fail_deltas = {"de_ai_strictness": step_delta} if step_delta > 0.0 else {}

        ev_ids = _derive_evidence_ids(
            inp,
            turn_seq=turn_seq,
            msg_hash_12=msg_hash_12,
            prev_hash_12=prev_hash_12,
            category="failure_avoid",
        )
        proposal = build_shadow_proposal(
            category="failure_avoid",
            rule_abstract=FAILURE_ABSTRACT_TEMPLATES[triggered_failure_code],
            deltas=fail_deltas,
            evidence_ids=ev_ids,
            now=dt,
            source_kind="reply_failure_scan",
            turn_seq=turn_seq,
            failure_code=triggered_failure_code,
            prev_hash=prev_hash_12,
            active_layer=active_layer,
            last_proposal_sig=last_sig,
        )
        if triggered_failure_code in WINDOWED_FAILURE_CODES:
            for entry in f_window:
                if triggered_failure_code in (entry.get("codes") or []):
                    consumed = list(entry.get("consumed") or [])
                    if triggered_failure_code not in consumed:
                        consumed.append(triggered_failure_code)
                    entry["consumed"] = consumed
        if proposal["gate_ok"] and fail_deltas:
            cum_fail["de_ai_strictness"] = round(cur_offset + step_delta, 6)
            base_state["cumulative_failure_offsets"] = cum_fail

    # Priority 3: Self-cognition (reserved -> None in Step 2 per-turn shadow)
    if proposal is None:
        proposal = _evaluate_self_cognition_candidate(base_state, inp, dt)

    # Priority 4: Emotion curve window statistical adjustment
    if proposal is None:
        last_eval_turn = int(base_state.get("last_curve_eval_turn") or 0)
        if len(c_window) >= CURVE_WINDOW_SIZE and (turns_seen - last_eval_turn) >= CURVE_COOLDOWN_TURNS:
            cum_curve = dict(base_state.get("cumulative_curve_deltas") or {})
            curve_cand = _evaluate_emotion_curve_window(c_window, cum_curve)
            if curve_cand is not None:
                curve_mode, curve_deltas = curve_cand
                ev_ids = _derive_evidence_ids(
                    inp,
                    turn_seq=turn_seq,
                    msg_hash_12=msg_hash_12,
                    prev_hash_12=prev_hash_12,
                    category="emotion_curve",
                    curve_window=c_window,
                )
                proposal = build_shadow_proposal(
                    category="emotion_curve",
                    rule_abstract=CURVE_ABSTRACT_TEMPLATES[curve_mode],
                    deltas=curve_deltas,
                    evidence_ids=ev_ids,
                    now=dt,
                    source_kind="irr_window_stats",
                    turn_seq=turn_seq,
                    active_layer=active_layer,
                    last_proposal_sig=last_sig,
                )
                base_state["last_curve_eval_turn"] = turns_seen
                if proposal["gate_ok"]:
                    for k, v in curve_deltas.items():
                        cum_curve[k] = round(float(cum_curve.get(k, 0.0)) + float(v), 6)
                    base_state["cumulative_curve_deltas"] = cum_curve

    if proposal is not None:
        base_state["last_proposal_sig"] = (
            f"{proposal['category']}:{proposal['abstract_hash']}:{','.join(proposal['evidence_ids'])}"
        )
        base_state["proposal_count"] = int(base_state.get("proposal_count") or 0) + 1

    return base_state, proposal
