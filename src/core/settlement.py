"""SoulFrame R4: isolated explicit-input settlement (Phases 0/2/3 prep).

Implements r4-final-plan.md sections 2/4/5:
- classify_explicit_input(user_input, policy) -> ExplicitEvent
  Only explicit relational semantics in the user's own current text may
  classify. Behaviour signals, PREV, model output, irritation/shadow and
  every other short-term state are structurally unreachable here: this
  module imports nothing from them (enforced by the dependency-audit test).
- settle_affinity(event, snapshot, ledger_snapshot, clock, policy)
  Pure function. UNKNOWN always returns a true no_change (delta 0).
  Extended (f) rules are capped at 0.25W per turn / 1W per day, take the
  single highest rule per turn (never stack), and are OFF by default
  (policy.enable_extended_lexicon=False) until the section-7 gates pass.

Units: fixed-point milli-points. W (one ordinary positive event under the
current scale, daily_chat = 1 point) == 1000 milli-points.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

W_MILLI = 1000
EXTENDED_PER_TURN_CAP_MILLI = W_MILLI // 4   # 0.25W
EXTENDED_DAILY_CAP_MILLI = W_MILLI           # 1W
POLICY_VERSION = "r4-prep-1"

UNKNOWN = "unknown"
POSITIVE_EXPLICIT = "positive_explicit"


@dataclass(frozen=True)
class Policy:
    """Frozen settlement policy. Versioned; never mutated at runtime."""
    version: str = POLICY_VERSION
    enable_extended_lexicon: bool = False
    per_turn_cap_milli: int = EXTENDED_PER_TURN_CAP_MILLI
    daily_cap_milli: int = EXTENDED_DAILY_CAP_MILLI
    # Each extended rule yields at most 0.25W; kept uniform in this prep so
    # the caps above are the binding constraint.
    rule_delta_milli: int = EXTENDED_PER_TURN_CAP_MILLI


@dataclass(frozen=True)
class ExplicitEvent:
    kind: str = UNKNOWN            # UNKNOWN | POSITIVE_EXPLICIT
    rule_id: str | None = None
    raw_delta_milli: int = 0       # UNKNOWN is always exactly 0


@dataclass(frozen=True)
class LongTermSnapshot:
    """Whitelist-trimmed immutable long-term state (nothing else may enter)."""
    intimacy_milli: int
    level: int
    daily_extended_gained_milli: int
    daily_date: str                # YYYY-MM-DD of the ledger day


@dataclass(frozen=True)
class SettlementDecision:
    event_kind: str
    rule_id: str | None
    raw_delta_milli: int
    applied_delta_milli: int
    intimacy_before_milli: int
    intimacy_after_milli: int
    level_before: int
    level_after: int               # extended rules never cross levels alone
    no_change: bool


# ---------------------------------------------------------------------------
# (f) extended explicit lexicon + semantic gates (plan section 4)
# ---------------------------------------------------------------------------

# Positive relational phrases aimed at the assistant ("you" = the bot).
_POSITIVE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("ext_trust_growing", re.compile(r"(越来越|更加|更)(信任|相信)你")),
    ("ext_like_talking", re.compile(r"(喜欢|爱|享受)(和你|跟你)(聊天|说话|待在一起|相处)")),
    ("ext_like_you", re.compile(r"我(很|真的|好)?(喜欢|爱)你")),
    ("ext_trust_you", re.compile(r"我(信任|相信)你")),
    ("ext_important", re.compile(r"你对我(很|真的)?重要")),
    ("ext_want_close", re.compile(r"想(和你|跟你)(更亲近|走得更近|一直聊下去)")),
]

_NEGATION_RE = re.compile(r"(不|没|没有|别|勿|未|不再|不怎么|不太)")
_NEGATION_WINDOW = 6  # chars before a hit that void it

_QUOTE_MARKERS = ("「", "『", "“", "”", '"', "翻译", "转述", "他说", "她说", "有人说", "引用")
_HYPOTHETICAL_RE = re.compile(r"(如果|假如|要是|假设|万一).{0,30}(呢|的话|会怎样|怎么办)")
_THIRD_PERSON_RE = re.compile(r"(他|她|他们|她们|别人|大家).{0,6}(喜欢|爱|信任|相信)你")
_NON_PERSON_OBJECT_RE = re.compile(
    r"我(很|真的|好)?(喜欢|爱)(吃|喝|玩|看|听|打|用|穿|这|那|它|他|她|钱|猫|狗|游戏|电影|音乐|鸡翅|火锅|奶茶)"
)
_PAST_REVERSAL_RE = re.compile(r"(以前|曾经|过去).{0,20}(喜欢|爱|信任).{0,20}(但|不过|可是|现在|如今)")
_SARCASM_MARKERS = ("呵呵，我可真是", "真是谢谢你了呢", "你可真行啊（", "好一个")


def _has_negation_before(text: str, start: int) -> bool:
    window = text[max(0, start - _NEGATION_WINDOW):start]
    return bool(_NEGATION_RE.search(window))


def classify_explicit_input(user_input: str, policy: Policy) -> ExplicitEvent:
    """Classify ONLY the current user text against the frozen policy.

    Any doubt -> UNKNOWN (delta 0). Semantic gates (plan section 4):
    negation window, subject, target object, quotation/relay, hypothetical,
    past-tense reversal, obvious sarcasm.
    """
    text = (user_input or "").strip()
    if not text or not policy.enable_extended_lexicon:
        return ExplicitEvent()
    if any(m in text for m in _SARCASM_MARKERS):
        return ExplicitEvent()
    if any(m in text for m in _QUOTE_MARKERS):
        return ExplicitEvent()
    if _HYPOTHETICAL_RE.search(text):
        return ExplicitEvent()
    if _THIRD_PERSON_RE.search(text):
        return ExplicitEvent()
    if _NON_PERSON_OBJECT_RE.search(text):
        return ExplicitEvent()
    if _PAST_REVERSAL_RE.search(text):
        return ExplicitEvent()

    best: ExplicitEvent | None = None
    for rule_id, pattern in _POSITIVE_PATTERNS:
        for m in pattern.finditer(text):
            if _has_negation_before(text, m.start()):
                continue
            ev = ExplicitEvent(
                kind=POSITIVE_EXPLICIT,
                rule_id=rule_id,
                raw_delta_milli=policy.rule_delta_milli,
            )
            if best is None or ev.raw_delta_milli > best.raw_delta_milli:
                best = ev
    return best if best is not None else ExplicitEvent()


def settle_affinity(
    event: ExplicitEvent,
    long_term: LongTermSnapshot,
    ledger_daily_extended_gained_milli: int,
    clock: datetime,
    policy: Policy,
) -> SettlementDecision:
    """Pure settlement. No IO, no short-term inputs, UNKNOWN -> no_change."""
    before = long_term.intimacy_milli
    if event.kind == UNKNOWN or event.raw_delta_milli <= 0:
        return SettlementDecision(
            event_kind=UNKNOWN, rule_id=None, raw_delta_milli=0,
            applied_delta_milli=0, intimacy_before_milli=before,
            intimacy_after_milli=before, level_before=long_term.level,
            level_after=long_term.level, no_change=True,
        )
    today = clock.strftime("%Y-%m-%d")
    gained_today = (
        ledger_daily_extended_gained_milli if long_term.daily_date == today else 0
    )
    applied = min(
        event.raw_delta_milli,
        policy.per_turn_cap_milli,
        max(0, policy.daily_cap_milli - gained_today),
    )
    return SettlementDecision(
        event_kind=event.kind, rule_id=event.rule_id,
        raw_delta_milli=event.raw_delta_milli, applied_delta_milli=applied,
        intimacy_before_milli=before, intimacy_after_milli=before + applied,
        level_before=long_term.level, level_after=long_term.level,
        no_change=(applied == 0),
    )
