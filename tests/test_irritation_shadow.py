"""R1 stage 0: irritation shadow calculator tests (pure, no IO)."""
from datetime import datetime, timedelta, timezone

from src.core.irritation_shadow import (
    decay,
    is_near_repeat,
    message_hash,
    normalize_message,
    tier_for,
    update_shadow,
    zero_state,
)

T0 = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)


def test_decay_half_life_20min():
    assert abs(decay(1.0, 20 * 60, 20.0) - 0.5) < 0.01
    assert abs(decay(1.0, 40 * 60, 20.0) - 0.25) < 0.01


def test_decay_5min_group_decays_faster():
    assert decay(1.0, 20 * 60, 5.0) < decay(1.0, 20 * 60, 20.0)
    assert abs(decay(1.0, 5 * 60, 5.0) - 0.5) < 0.01


def test_decay_nonpositive_dt_is_identity():
    assert decay(0.7, 0, 20.0) == 0.7
    assert decay(0.7, -30, 20.0) == 0.7


def test_near_repeat_long_jaccard():
    prev = normalize_message("你为什么不理我啊")
    assert is_near_repeat(normalize_message("你为什么不理我呀"), "".join(sorted(set(prev))), message_hash(prev), len(prev))
    other = normalize_message("今天天气怎么样")
    assert not is_near_repeat(other, "".join(sorted(set(prev))), message_hash(prev), len(prev))


def test_near_repeat_short_exact_only():
    prev = normalize_message("为什么")
    assert is_near_repeat("为什么", "".join(sorted(set(prev))), message_hash(prev), len(prev))
    assert not is_near_repeat("为什么呢", "".join(sorted(set(prev))), message_hash(prev), len(prev))


def test_first_turn_no_events_zero():
    state, result = update_shadow(zero_state(), T0, "今天天气怎么样", "baseline")
    assert result["value"] == 0.0
    assert result["events"] == []
    assert result["tier"] == 0
    assert result["narrative_id"] == "irr_t0"
    assert state["last_layer"] == "baseline"


def test_same_message_thrice_monotonic_and_capped():
    state = zero_state()
    values = []
    for i in range(6):
        state, result = update_shadow(state, T0 + timedelta(seconds=30 * i), "你为什么不理我啊", "baseline")
        values.append(result["value"])
    # first turn has no previous message, so no event; repeats then add +0.3 each
    assert values[0] == 0.0
    assert all(b >= a for a, b in zip(values, values[1:]))
    assert values[-1] == 1.0  # capped, never above


def test_layer_rehit_adds():
    state = zero_state()
    state, _ = update_shadow(state, T0, "你去哪了", "control")
    state, result = update_shadow(state, T0 + timedelta(seconds=30), "又不回消息", "control")
    assert "layer_rehit" in result["events"]
    assert result["value"] >= 0.15


def test_no_layer_rehit_on_baseline_or_layer_change():
    state = zero_state()
    state, _ = update_shadow(state, T0, "你去哪了", "control")
    state, result = update_shadow(state, T0 + timedelta(seconds=30), "随便聊聊", "baseline")
    assert "layer_rehit" not in result["events"]


def test_tier_hysteresis():
    assert tier_for(0.30, 1) == 1  # above exit line 0.25: holds tier 1
    assert tier_for(0.24, 1) == 0  # below exit line: drops
    assert tier_for(0.55, 2) == 1  # below exit line 0.60: drops to 1
    assert tier_for(0.65, 2) == 2
    assert tier_for(0.36, 0) == 1
    assert tier_for(0.71, 0) == 2
    assert tier_for(0.34, 0) == 0


def test_decay_applied_between_turns():
    state = zero_state()
    state, _ = update_shadow(state, T0, "你为什么不理我啊", "baseline")
    state, r1 = update_shadow(state, T0 + timedelta(seconds=30), "你为什么不理我啊", "baseline")
    assert r1["value"] > 0.29
    # 40 quiet minutes: value decays to roughly a quarter of the pre-quiet value
    state2, r2 = update_shadow(state, T0 + timedelta(seconds=30) + timedelta(minutes=40), "换个话题聊聊别的吧", "baseline")
    assert r2["value"] < r1["value"] * 0.3
    assert r2["value_5m"] < r2["value"]  # 5-minute group decays faster
