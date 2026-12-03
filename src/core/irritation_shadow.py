"""SoulFrame R1 stage-0: irritation shadow calculator.

Pure computation only -- no IO, no consumer. The result is logged to
turn_audit as manifest fields and persisted to a standalone shadow state
file by the caller (gf_turn). It must never be written into relationship /
soul state, never enter the execution card, and never influence level,
intimacy, layer selection, or memory selection.

Spec (feasibility final + R1 A/B/F decisions, 2026-12-02):
- decay half-life 20 min (main group); a 5 min half-life group is tracked
  in parallel for comparison during the shadow period.
- events: near-repeat +0.3, same-layer re-hit +0.15, capped at 1.0.
- near-repeat: normalized length >= 6 -> character-set Jaccard >= 0.70;
  length < 6 -> exact hash match.
- tiers with hysteresis: raise at 0.35 / 0.70, exit at 0.25 / 0.60.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

HALF_LIFE_MAIN_MIN = 20.0
HALF_LIFE_COMPARE_MIN = 5.0
NEAR_REPEAT_DELTA = 0.3
LAYER_REHIT_DELTA = 0.15
VALUE_CAP = 1.0
JACCARD_THRESHOLD = 0.70
TIER_RAISE = (0.35, 0.70)
TIER_EXIT = (0.25, 0.60)

_WS_RE = re.compile(r"\s+")


def normalize_message(msg: str) -> str:
    return _WS_RE.sub(" ", (msg or "").strip().lower())


def message_hash(norm_msg: str) -> str:
    return hashlib.sha256(norm_msg.encode("utf-8")).hexdigest()


def is_near_repeat(norm_msg: str, prev_charset: str, prev_hash: str, prev_len: int) -> bool:
    if not norm_msg or not prev_hash:
        return False
    if len(norm_msg) >= 6:
        prev_set = set(prev_charset or "")
        cur_set = set(norm_msg)
        if not prev_set or not cur_set:
            return False
        jaccard = len(prev_set & cur_set) / len(prev_set | cur_set)
        return jaccard >= JACCARD_THRESHOLD
    return message_hash(norm_msg) == prev_hash


def decay(value: float, dt_seconds: float, half_life_minutes: float) -> float:
    if dt_seconds <= 0 or value <= 0:
        return value
    return value * 0.5 ** (dt_seconds / (half_life_minutes * 60.0))


def tier_for(value: float, prev_tier: int) -> int:
    raise1, raise2 = TIER_RAISE
    exit1, exit2 = TIER_EXIT
    if prev_tier >= 2:
        if value < exit1:
            return 0
        if value < exit2:
            return 1
        return 2
    if prev_tier == 1:
        if value >= raise2:
            return 2
        if value < exit1:
            return 0
        return 1
    if value >= raise2:
        return 2
    if value >= raise1:
        return 1
    return 0


def zero_state() -> dict:
    return {
        "value": 0.0,
        "value_5m": 0.0,
        "tier": 0,
        "last_ts": None,
        "last_msg_hash": "",
        "last_msg_charset": "",
        "last_msg_len": 0,
        "last_layer": "baseline",
    }


def _parse_ts(raw) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def update_shadow(state: dict, now: datetime, user_msg: str, active_layer: str) -> tuple[dict, dict]:
    """Advance the shadow state by one turn. Returns (new_state, result).

    result: {"value", "value_5m", "tier", "narrative_id", "events"} with the
    main/compare values rounded to 6 decimals. Pure: `state` is not mutated.
    """
    s = {**zero_state(), **(state or {})}
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    last_dt = _parse_ts(s.get("last_ts"))
    dt_seconds = (now - last_dt).total_seconds() if last_dt is not None else 0.0

    value = decay(float(s.get("value") or 0.0), dt_seconds, HALF_LIFE_MAIN_MIN)
    value_5m = decay(float(s.get("value_5m") or 0.0), dt_seconds, HALF_LIFE_COMPARE_MIN)

    norm = normalize_message(user_msg)
    events: list[str] = []
    if is_near_repeat(norm, s.get("last_msg_charset", ""), s.get("last_msg_hash", ""), int(s.get("last_msg_len") or 0)):
        value += NEAR_REPEAT_DELTA
        value_5m += NEAR_REPEAT_DELTA
        events.append("near_repeat")
    layer = active_layer or "baseline"
    prev_layer = s.get("last_layer") or "baseline"
    if layer != "baseline" and layer == prev_layer:
        value += LAYER_REHIT_DELTA
        value_5m += LAYER_REHIT_DELTA
        events.append("layer_rehit")

    value = min(VALUE_CAP, max(0.0, value))
    value_5m = min(VALUE_CAP, max(0.0, value_5m))
    tier = tier_for(value, int(s.get("tier") or 0))

    new_state = {
        "value": value,
        "value_5m": value_5m,
        "tier": tier,
        "last_ts": now.isoformat(),
        "last_msg_hash": message_hash(norm) if norm else "",
        "last_msg_charset": "".join(sorted(set(norm))),
        "last_msg_len": len(norm),
        "last_layer": layer,
    }
    result = {
        "value": round(value, 6),
        "value_5m": round(value_5m, 6),
        "tier": tier,
        "narrative_id": f"irr_t{tier}",
        "events": events,
    }
    return new_state, result
