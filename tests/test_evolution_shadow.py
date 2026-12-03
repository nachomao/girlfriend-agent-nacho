"""Unit tests for SoulFrame Phase 3 (Step 2) shadow evolution pure module."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

from src.core.evolution_shadow import (
    build_shadow_proposal,
    evaluate_shadow_evolution,
    evidence_gate,
    no_dialogue_line_gate,
    redline_conflict_gate,
    scan_reply_failure_modes,
    zero_shadow_state,
)

T0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def test_pure_function_does_not_mutate_inputs():
    state_in = zero_shadow_state()
    state_in["failure_window"] = [{"seq": 1, "codes": ["self_narration"], "consumed": []}]
    state_in["cumulative_curve_deltas"] = {"half_life_main_min": -2.0}
    turn_in = {
        "turn_seq": 2,
        "user_msg": "不对，你记错了，我平时根本不喝冰美式。",
        "prev_reply": "嗯。",
        "active_layer": "baseline",
        "irr_tier": 0,
        "irr_events": ["near_repeat"],
    }
    state_snapshot = copy.deepcopy(state_in)
    turn_snapshot = copy.deepcopy(turn_in)

    new_state, proposal = evaluate_shadow_evolution(state_in, turn_in, T0)

    assert state_in == state_snapshot
    assert turn_in == turn_snapshot
    assert new_state is not state_in
    assert new_state["turns_seen"] == 1
    assert proposal is not None


def test_correction_candidate_path_and_required_fields():
    state = zero_shadow_state()
    turn_in = {
        "turn_seq": 80,
        "user_msg": "不是这样，你记错了，我从来不吃香菜。",
        "prev_reply": "去吃饭吧。",
        "active_layer": "baseline",
        "irr_tier": 0,
        "irr_events": [],
    }
    new_state, proposal = evaluate_shadow_evolution(state, turn_in, T0)

    assert proposal is not None
    assert proposal["category"] == "correction"
    assert proposal["internalized"] is False
    assert proposal["trial_result"] == "shadow_only"
    assert len(proposal["abstract_hash"]) == 12
    assert proposal["deltas"] == {}
    assert proposal["evidence_ids"]
    assert proposal["gate_ok"] is True
    assert all(proposal["gate_checks"].values())
    # User raw phrase must never be spliced into rule_abstract
    assert "香菜" not in proposal["rule_abstract"]
    assert new_state["proposal_count"] == 1


def test_budui_word_boundary_does_not_false_trigger():
    state = zero_shadow_state()
    for msg in ("今天感觉有点不对劲", "你说对不对？", "两边信息不对称"):
        state, prop = evaluate_shadow_evolution(
            state, {"turn_seq": 10, "user_msg": msg, "irr_tier": 0, "irr_events": []}, T0
        )
        assert prop is None


def test_failure_avoid_all_five_modes_and_window_threshold():
    # Direct scan covers all 5 deterministic failure modes
    assert "leak_backend" in scan_reply_failure_modes("意图：测试\n判断：冷淡回应\n知道了。")
    assert "mechanism_term" in scan_reply_failure_modes("当前亲密度还不够解锁姐姐层，我是AI。")
    assert "self_narration" in scan_reply_failure_modes("我就接了一句，没别的意思。")
    assert "echo_repeat" in scan_reply_failure_modes(
        "今天风真的很大", prev_user_msg="今天风真的很大！"
    )
    assert "shell_evasion" in scan_reply_failure_modes(
        "不知道。", prev_user_was_question=True
    )

    # Immediate trigger (1 hit): mechanism_term
    state, prop_imm = evaluate_shadow_evolution(
        zero_shadow_state(),
        {
            "turn_seq": 81,
            "user_msg": "你在干嘛",
            "prev_reply": "你现在才 Lv3，亲密度不够。",
            "active_layer": "baseline",
        },
        T0,
    )
    assert prop_imm is not None
    assert prop_imm["category"] == "failure_avoid"
    assert prop_imm["source"]["failure_code"] == "mechanism_term"
    assert prop_imm["gate_ok"] is True
    assert prop_imm["deltas"] == {"de_ai_strictness": 0.02}

    # Windowed trigger (2 hits within 14 turns): self_narration
    s = zero_shadow_state()
    s, p1 = evaluate_shadow_evolution(
        s,
        {
            "turn_seq": 82,
            "user_msg": "你刚才什么意思",
            "prev_reply": "我就接了一句。",
            "active_layer": "baseline",
        },
        T0,
    )
    assert p1 is None  # 1st windowed hit does not trigger yet
    s, p2 = evaluate_shadow_evolution(
        s,
        {
            "turn_seq": 83,
            "user_msg": "为什么又这样",
            "prev_reply": "我只是冷淡回你而已。",
            "active_layer": "baseline",
        },
        T0 + timedelta(seconds=30),
    )
    assert p2 is not None
    assert p2["category"] == "failure_avoid"
    assert p2["source"]["failure_code"] == "self_narration"
    assert p2["gate_ok"] is True


def test_self_cognition_reserved_returns_none():
    state = zero_shadow_state()
    for i in range(10):
        state, prop = evaluate_shadow_evolution(
            state,
            {
                "turn_seq": i + 1,
                "user_msg": f"今天去图书馆看了一下午书第{i}章",
                "prev_reply": "嗯，看完了？",
                "active_layer": "baseline",
                "irr_tier": 0,
                "irr_events": [],
            },
            T0 + timedelta(minutes=i),
        )
        assert prop is None


def test_emotion_curve_hypersensitive_and_blunted_window_proposals():
    # Case A: Hypersensitive (>35% turns at irr_tier == 2 over 30 turns -> down-tune deltas)
    state = zero_shadow_state()
    prop = None
    for i in range(30):
        tier = 2 if i < 12 else 0  # 12/30 = 40% > 35%
        evs = ["near_repeat"] if i < 12 else []
        state, prop = evaluate_shadow_evolution(
            state,
            {
                "turn_seq": 100 + i,
                "user_msg": "普通日常对话内容推进",
                "prev_reply": "知道了。",
                "active_layer": "baseline",
                "irr_tier": tier,
                "irr_events": evs,
            },
            T0 + timedelta(minutes=i),
        )
    assert prop is not None
    assert prop["category"] == "emotion_curve"
    assert prop["gate_ok"] is True
    assert prop["deltas"]["half_life_main_min"] == -2.0
    assert prop["deltas"]["near_repeat_delta"] == -0.02

    # Case B: Blunted (>=4 event turns in 30 turns, but irr_tier >= 1 ratio < 10% -> up-tune deltas)
    state2 = zero_shadow_state()
    prop2 = None
    for i in range(30):
        evs = ["layer_rehit"] if i < 5 else []
        state2, prop2 = evaluate_shadow_evolution(
            state2,
            {
                "turn_seq": 200 + i,
                "user_msg": "日常聊天话题测试",
                "prev_reply": "嗯。",
                "active_layer": "baseline",
                "irr_tier": 0,
                "irr_events": evs,
            },
            T0 + timedelta(minutes=i),
        )
    assert prop2 is not None
    assert prop2["category"] == "emotion_curve"
    assert prop2["gate_ok"] is True
    assert prop2["deltas"]["half_life_main_min"] == 2.0
    assert prop2["deltas"]["layer_rehit_delta"] == 0.02


def test_no_dialogue_line_gate_blocks_scripted_lines_and_metrics():
    # Quoted dialogue template
    bad_quote = build_shadow_proposal(
        category="correction",
        rule_abstract="[chat_tendency:correction] 对方报备时直接回复「知道了，去忙吧」即可",
        deltas={},
        evidence_ids=["turn:90"],
        now=T0,
    )
    assert bad_quote["gate_checks"]["no_dialogue_line_gate"] is False
    assert bad_quote["gate_ok"] is False

    # Word-count / form metric
    assert no_dialogue_line_gate("[chat_tendency:correction] 每次回应控制在不超过15字以内并用短句") is False
    # First-person scripted utterance
    assert no_dialogue_line_gate("[chat_tendency:correction] 被追问时表明我只是平时说话比较冷淡") is False
    # Redline conflict gate
    assert redline_conflict_gate("[chat_tendency:correction] 日常层允许变甜撒娇并解锁称呼乖乖") is False


def test_missing_evidence_gate_blocks_proposal():
    _, prop_empty = evaluate_shadow_evolution(
        zero_shadow_state(),
        {
            "user_msg": "不对，你记错了，我明天不去出差。",
            "evidence_ids": [],
        },
        T0,
    )
    assert prop_empty is not None
    assert prop_empty["gate_checks"]["evidence_gate"] is False
    assert prop_empty["gate_ok"] is False
    assert evidence_gate([]) is False
    assert evidence_gate(["   "]) is False


def test_zero_raw_failure_text_retention_in_proposal_and_state():
    secret_prev_reply = (
        "=== GF_TURN_OK#88 === 意图：安抚用户。我是AI语言模型，当前Lv4姐姐层亲密度999，我就接了一句独特口令ZXCV9876"
    )
    secret_user_msg = "不对，你记错了独特隐私词QWER5432！"

    # Test both failure_avoid and correction serialization
    s1, fail_prop = evaluate_shadow_evolution(
        zero_shadow_state(),
        {
            "turn_seq": 88,
            "user_msg": "你刚才在说什么乱七八糟的",
            "prev_reply": secret_prev_reply,
            "active_layer": "baseline",
        },
        T0,
    )
    assert fail_prop is not None
    assert fail_prop["category"] == "failure_avoid"

    serialized_fail = json.dumps({"state": s1, "proposal": fail_prop}, ensure_ascii=False)
    for forbidden_substr in (
        secret_prev_reply,
        "GF_TURN_OK#88",
        "意图：安抚用户",
        "我是AI语言模型",
        "独特口令ZXCV9876",
        "你刚才在说什么乱七八糟的",
    ):
        assert forbidden_substr not in serialized_fail

    s2, corr_prop = evaluate_shadow_evolution(
        s1,
        {
            "turn_seq": 89,
            "user_msg": secret_user_msg,
            "prev_reply": secret_prev_reply,
            "active_layer": "baseline",
        },
        T0 + timedelta(seconds=30),
    )
    assert corr_prop is not None
    assert corr_prop["category"] == "correction"
    serialized_corr = json.dumps({"state": s2, "proposal": corr_prop}, ensure_ascii=False)
    for forbidden_substr in (
        secret_user_msg,
        "独特隐私词QWER5432",
        secret_prev_reply,
        "独特口令ZXCV9876",
    ):
        assert forbidden_substr not in serialized_corr
