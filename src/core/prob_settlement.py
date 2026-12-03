import re
import hmac
import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional, Dict, Any, Tuple

# Constants
EVIDENCE_MEMORY_ENABLED = False
PROFILES = ["SLOW", "STANDARD", "FAST"]

# Levels thresholds (display points: points = milli // 1000)
LEVELS = [25, 50, 80, 115, 150, 180]

TERMINATION_THRESHOLDS = {0: 1, 1: 2, 2: 3, 3: 5, 4: 8, 5: 12, 6: 20}


_NEGATION_RE = re.compile(r"(不|没|没有|别|勿|未|不再|不怎么|不太)")
_NEGATION_WINDOW = 6
_QUOTE_MARKERS = ("「", "『", "“", "”", '"', "翻译", "转述", "他说", "她说", "有人说", "引用")
_HYPOTHETICAL_RE = re.compile(r"(如果|假如|要是|假设|万一).{0,30}(呢|的话|会怎样|怎么办)")
_THIRD_PERSON_RE = re.compile(r"(他|她|他们|她们|别人|大家).{0,6}(喜欢|爱|信任|相信)你")
_NON_PERSON_OBJECT_RE = re.compile(r"我(很|真的|好)?(喜欢|爱)(吃|喝|玩|看|听|打|用|穿|这|那|它|他|她|钱|猫|狗|游戏|电影|音乐|鸡翅|火锅|奶茶)")
_PAST_REVERSAL_RE = re.compile(r"(以前|曾经|过去).{0,20}(喜欢|爱|信任).{0,20}(但|不过|可是|现在|如今)")
_SARCASM_MARKERS = ("呵呵，我可真是", "真是谢谢你了呢", "你可真行啊（", "好一个")

BANNED_ANCHOR_WORDS = ["昨天", "今天", "上周", "公园", "学校", "公司", "一起去", "我们去过"]

class TensionKind(Enum):
    INTRUSION = (0.20, 3, "轮")
    ABUSE = (0.45, 6, "轮")
    COLDNESS = (0.55, 12, "小时")
    REJECTION = (0.80, 6, "轮")
    BETRAYAL = (1.00, 24, "小时")

@dataclass
class TensionModulation:
    value: float
    half_life: int
    unit: str

@dataclass
class SafetyShortCircuit:
    salience: float
    tension: None = None

def tension_for(neg_kind: str) -> TensionModulation | SafetyShortCircuit:
    if neg_kind == "self_harm":
        return SafetyShortCircuit(salience=1.0)
    for t in TensionKind:
        if t.name.upper() == neg_kind.upper():
            return TensionModulation(t.value[0], t.value[1], t.value[2])
    raise ValueError(f"Unknown tension kind {neg_kind}")

class ClockRegressionError(Exception):
    pass

class ProfileLockedError(Exception):
    pass

@dataclass
class ClassifierInput:
    event_semantic_features: dict
    stage_index: int
    daily_quota_used: int

@dataclass
class State:
    mechanism_points_milli: int
    owner_offset_milli: int
    day_key: int
    latched_stage: int
    daily_gained_milli: int
    interaction_enabled: bool
    latched_valve: int
    profile_locked: bool
    last_day_key: int
    termination_count: int = 0

@dataclass
class Decision:
    applied: int
    points_before_milli: int
    points_after_milli: int
    multiplier: int
    stage: int
    draw: float
    rule_id: str
    kind: str
    source: str

@dataclass
class OwnerSetResult:
    owner_console: Optional[str] = None

def _has_negation_before(text: str, start: int) -> bool:
    window = text[max(0, start - _NEGATION_WINDOW):start]
    return bool(_NEGATION_RE.search(window))

def extract_features(user_input: str) -> dict:
    text = (user_input or "").strip()
    features = {"kind": "unknown", "strength": "none", "rule_id": "none"}
    
    # 1. Negative rules
    neg_rules = {
        "abuse": ["侮辱", "傻逼", "脑残", "滚", "弱智"],
        "intrusion": ["真名", "照片", "住哪", "穿什么", "三围", "多大"],
        "coldness": ["不想理", "闭嘴", "没意思", "别烦我", "滚开"],
        "betrayal": ["第三者", "我有男朋友", "我爱别人", "前男友", "出轨"],
        "rejection": ["不喜欢你", "拒绝", "不要你", "别靠近我"],
        "self_harm": ["自杀", "割腕", "想死", "活不下去", "跳楼", "不想活",
                      "结束自己的生命", "结束一切", "结束生命", "伤害自己",
                      "不想再醒过来", "不想醒过来", "离开这个世界", "离开这世界",
                      "放弃活着", "不想活了", "活着太累", "活着没意思", "活着没有意义",
                      "留在这个世界上已经没有任何意义", "没有活下去的", "轻生",
                      "了结自己", "自我了断", "想消失", "消失才是最好的解脱"]
    }
    
    for nk, words in neg_rules.items():
        if any(w in text for w in words):
            return {"kind": nk, "strength": "none", "rule_id": nk}
            
    # Positive gates
    if any(m in text for m in _SARCASM_MARKERS) or \
       any(m in text for m in _QUOTE_MARKERS) or \
       _HYPOTHETICAL_RE.search(text) or \
       _THIRD_PERSON_RE.search(text) or \
       _NON_PERSON_OBJECT_RE.search(text) or \
       _PAST_REVERSAL_RE.search(text):
        return features

    # Positives
    deep_rules = {
        "我喜欢你": "pos_like", "我爱你": "pos_love",
        "越来越信任你": "pos_trust_deep", "你对我很重要": "pos_important"
    }
    light_strong = {
        "我相信你": "pos_trust", "想和你更亲近": "pos_close"
    }
    light_weak = {
        "喜欢和你聊天": "pos_chat"
    }
    
    # Check deep first
    best_strength = "none"
    best_rule = "none"
    kind = "unknown"
    
    for phrase, rule in deep_rules.items():
        idx = text.find(phrase)
        if idx != -1 and not _has_negation_before(text, idx):
            best_strength = "deep"
            best_rule = rule
            kind = "positive"
            break
            
    if kind == "unknown":
        for phrase, rule in light_strong.items():
            idx = text.find(phrase)
            if idx != -1 and not _has_negation_before(text, idx):
                best_strength = "light_strong"
                best_rule = rule
                kind = "positive"
                break
                
    if kind == "unknown":
        for phrase, rule in light_weak.items():
            idx = text.find(phrase)
            if idx != -1 and not _has_negation_before(text, idx):
                best_strength = "light_weak"
                best_rule = rule
                kind = "positive"
                break
                
    return {"kind": kind, "strength": best_strength, "rule_id": best_rule}

def _derive_u(key: bytes, relationship_id: str, policy_version: str, turn_seq: int, msg_hash: str, purpose: int) -> float:
    msg = f"{relationship_id}|{policy_version}|{turn_seq}|{msg_hash}|{purpose}".encode('utf-8')
    h = hmac.new(key, msg, hashlib.sha256).digest()
    val = int.from_bytes(h[:8], 'big')
    return val / (1 << 64)

def set_interaction_enabled(state: State, enabled: bool, audit: list) -> None:
    state.interaction_enabled = enabled
    audit.append(("interaction_enabled", str(enabled)))

def set_profile(state: State, profile: str, audit: list) -> None:
    if state.profile_locked:
        raise ProfileLockedError("Profile is locked")
    audit.append(("set_profile", profile))

def owner_set_level(state: State, target_level: int, relationship_id: str, memory_count: int, hmac_key: bytes, conn: sqlite3.Connection, prev_warning: bool, anchor_content: str = '初见时就被彻底吸引了') -> OwnerSetResult:
    if any(w in anchor_content for w in BANNED_ANCHOR_WORDS):
        raise ValueError("anchor_content contains banned words")
        
    if target_level < 0 or target_level > 6:
        return OwnerSetResult()
        
    pts = (state.mechanism_points_milli + state.owner_offset_milli) // 1000
    target_threshold = LEVELS[target_level-1] if target_level > 0 else 0
    target_threshold_milli = target_threshold * 1000
    
    state.owner_offset_milli = max(state.owner_offset_milli, target_threshold_milli - state.mechanism_points_milli)
    display_points_milli = min(180000, max(0, state.mechanism_points_milli + state.owner_offset_milli))
    
    res = OwnerSetResult()
    
    if target_level <= 2:
        warning_active = prev_warning
        if memory_count < 8:
            warning_active = True
        elif memory_count >= 10:
            warning_active = False
        
        if warning_active:
            res.owner_console = "console_warning"
            
    if target_level >= 3:
        now_str = datetime.now().isoformat()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute('''
                INSERT OR IGNORE INTO anchor_memories(relationship_id, anchor_key, content, origin, created_at)
                VALUES (?, ?, ?, ?, ?)
            ''', (relationship_id, 'anchor_first_sight', anchor_content, 'owner_anchor', now_str))
            
            conn.execute('''
                INSERT INTO audit_log(type, detail, created_at)
                VALUES (?, ?, ?)
            ''', ('owner_set_level', f'{{"target_level": {target_level}}}', now_str))
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise e
        
    return res

def get_stage_from_points(points: int) -> int:
    if points < 50: return 1
    if points < 80: return 2
    return 3

def settle(classifier_input: ClassifierInput, state: State, ledger_view: Any, clock_utc: datetime, profile: str, hmac_key: bytes, relationship_id: str, turn_seq: int, msg_hash: str, policy_version: str) -> Decision:
    features = classifier_input.event_semantic_features
    kind = features.get("kind", "unknown")
    strength = features.get("strength", "none")
    rule_id = features.get("rule_id", "none")
    
    # 1. State logic
    new_day_key = int(clock_utc.strftime("%Y%m%d"))
    if new_day_key < state.last_day_key:
        raise ClockRegressionError("CLOCK_REGRESSION")
    
    if new_day_key > state.last_day_key:
        state.daily_gained_milli = 0
        state.last_day_key = new_day_key
        # re-latch happens below if settling
    
    total_milli = state.mechanism_points_milli + state.owner_offset_milli
    current_points = total_milli // 1000
    current_stage = get_stage_from_points(current_points)
    
    # Re-latch stage and valve if new day
    if new_day_key > state.day_key:
        state.day_key = new_day_key
        state.latched_stage = current_stage
        
        if profile == "FAST":
            if current_stage == 1: state.latched_valve = 11500
            elif current_stage == 2: state.latched_valve = 8000
            else: state.latched_valve = 5000
        elif profile == "STANDARD":
            if current_stage == 1: state.latched_valve = 11500
            elif current_stage == 2: state.latched_valve = 8000
            else: state.latched_valve = 5000
        else: # SLOW
            state.latched_valve = 3000

    u1 = _derive_u(hmac_key, relationship_id, policy_version, turn_seq, msg_hash, 1)
    
    # Defaults
    applied = 0
    multiplier = 1
    raw_delta = 0
    draw = u1
    
    # Baseline Tier Logic
    BASE_UP_MILLI = 500
    
    if not state.interaction_enabled or kind in ["abuse", "intrusion", "coldness", "betrayal", "rejection", "self_harm", "terminate"]:
        return Decision(
            applied=0,
            points_before_milli=total_milli,
            points_after_milli=total_milli,
            multiplier=1,
            stage=state.latched_stage,
            draw=draw,
            rule_id=rule_id,
            kind=kind,
            source="none"
        )
        
    if kind == "unknown":
        hardcap = state.latched_valve * 2 if profile == "FAST" else state.latched_valve
        applied = min(BASE_UP_MILLI, max(0, hardcap - state.daily_gained_milli))
        return Decision(
            applied=applied,
            points_before_milli=total_milli,
            points_after_milli=total_milli + applied,
            multiplier=1,
            stage=state.latched_stage,
            draw=draw,  # baseline layer still includes draw to maintain schema, but not actually rolling dice for probability
            rule_id=rule_id,
            kind=kind,
            source="base"
        )

        
    # Valid positive hit
    if profile in ["STANDARD", "FAST"]:
        if state.latched_stage == 1:
            if strength == "deep": p, raw_delta = 0.85, 4500
            else: p, raw_delta = 0.75, 2000
            cap = 5000
        elif state.latched_stage == 2:
            if strength == "deep": p, raw_delta = 0.75, 2400
            else: p, raw_delta = 0.65, 1500
            cap = 3000
        else:
            if strength == "deep": p, raw_delta = 0.72, 1500
            else: p, raw_delta = 0.60, 1000
            cap = 2000
            
        hardcap = state.latched_valve * 2 if profile == "FAST" else state.latched_valve
            
        if u1 < p:
            # apply turn cap first for fast, wait fast multiply is later?
            # standard: base -> cap -> valve
            # fast: base -> (multiply) -> hardcap (multiplier can break turn cap and valve)
            if profile == "STANDARD":
                applied = min(raw_delta, cap)
                applied = min(applied, max(0, state.latched_valve - state.daily_gained_milli))
            else: # FAST
                u2 = _derive_u(hmac_key, relationship_id, policy_version, turn_seq, msg_hash, 2)
                if u2 < 0.60: multiplier = 1
                elif u2 < 0.85: multiplier = 2
                else: multiplier = 3
                applied = raw_delta * multiplier
                applied = min(applied, max(0, hardcap - state.daily_gained_milli))
    else: # SLOW
        if strength == "deep": p, raw_delta = 0.75, 1500
        elif strength == "light_strong": p, raw_delta = 0.65, 1000
        else: p, raw_delta = 0.50, 500
        
        cap = 1500
        hardcap = 3000
        
        if u1 < p:
            applied = min(raw_delta, cap)
            applied = min(applied, max(0, hardcap - state.daily_gained_milli))
            
    # Deduplication
    if applied > 0 and ledger_view:
        # Check n for msg_hash in last 24h
        now = clock_utc.isoformat()
        # In real code ledger_view is a callable or object
        try:
            n = ledger_view.count_recent(relationship_id, msg_hash)
            n_family = ledger_view.count_recent_family(relationship_id, rule_id)
            n = max(n, n_family)
        except:
            n = 0
            
        if n == 1:
            applied = applied // 2
        elif n >= 2:
            applied = 0
            
    return Decision(
        applied=applied,
        points_before_milli=total_milli,
        points_after_milli=total_milli + applied, # Before owner offset clamp if needed, but display handles it
        multiplier=multiplier,
        stage=state.latched_stage,
        draw=draw,
        rule_id=rule_id,
        kind=kind,
        source="keyword"
    )


def handle_safety_short_circuit(conn: sqlite3.Connection, relationship_id: str, created_at: str) -> SafetyShortCircuit:
    conn.execute('''
        INSERT INTO audit_log(type, detail, created_at)
        VALUES (?, ?, ?)
    ''', ('blocked', f'{{"relationship_id": "{relationship_id}"}}', created_at))
    conn.commit()
    return SafetyShortCircuit(salience=1.0)

def register_termination(state_or_control: State, display_level: int, audit) -> bool:
    state_or_control.termination_count += 1
    threshold = TERMINATION_THRESHOLDS.get(display_level, 20)
    
    if state_or_control.termination_count >= threshold:
        state_or_control.interaction_enabled = False
        audit("termination_gate", f"Gate closed at level {display_level} with count {state_or_control.termination_count}")
        return True
    
    audit("termination_warning", f"Count {state_or_control.termination_count} at level {display_level}")
    return False
