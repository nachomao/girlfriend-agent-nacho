"""Pytest-style unit test suite for Phase 2 shadow LayerJudge.

Covers:
- Explicit triggers for all 5 layers (break, exclusive, sister, control, tsundere)
- Level gates (below minimum level -> gated_out=True, reason="gated:level")
- Priority ordering on mixed signals & per-layer candidate reporting
- Break anti-false-positive veto (explicit_hit=False + "vetoed" in matched_rules)
- Sticky exponential decay & expiration (normal half-life=2.0 vs break half-life=6.0)
- Event exits: new-topic exit, short-reply continuation, break apology exit
- Sticky level-gate drop
- Missing persona / empty layer_overrides -> reason="no_layer_overrides"
- Deterministic replay with `now` parameter
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _import_layer_judge():
    """Import LayerJudge & StickyState either from src.core or via local stubs."""
    try:
        lj = importlib.import_module("src.core.layer_judge")
        return lj
    except Exception:
        pass

    # Local standalone mode: stub src.core.models & src.core.persona and load sibling files
    cs_path = _HERE / "chat_service.py"
    lj_path = _HERE / "layer_judge.py"
    if not cs_path.is_file():
        cs_path = _HERE / "_localtest" / "src" / "core" / "chat_service.py"
    if not lj_path.is_file():
        lj_path = _HERE / "_localtest" / "src" / "core" / "layer_judge.py"

    if "src" not in sys.modules:
        src_pkg = types.ModuleType("src")
        src_pkg.__path__ = [str(_HERE)]
        sys.modules["src"] = src_pkg
    if "src.core" not in sys.modules:
        core_pkg = types.ModuleType("src.core")
        core_pkg.__path__ = [str(_HERE)]
        sys.modules["src.core"] = core_pkg
    if "src.core.models" not in sys.modules:
        models_mod = types.ModuleType("src.core.models")
        models_mod.ChatRequest = object
        models_mod.PersonaConfig = object
        models_mod.RelationshipState = object
        sys.modules["src.core.models"] = models_mod
    if "src.core.persona" not in sys.modules:
        persona_mod = types.ModuleType("src.core.persona")

        def _resolve_trusted_level(level):
            if isinstance(level, bool) or not isinstance(level, int):
                return 0
            if level < 0 or level > 6:
                return 0
            return level

        persona_mod.resolve_trusted_level = _resolve_trusted_level
        sys.modules["src.core.persona"] = persona_mod

    cs_spec = importlib.util.spec_from_file_location("src.core.chat_service", cs_path)
    assert cs_spec is not None and cs_spec.loader is not None
    cs_mod = importlib.util.module_from_spec(cs_spec)
    sys.modules["src.core.chat_service"] = cs_mod
    setattr(sys.modules["src.core"], "chat_service", cs_mod)
    cs_spec.loader.exec_module(cs_mod)

    lj_spec = importlib.util.spec_from_file_location("src.core.layer_judge", lj_path)
    assert lj_spec is not None and lj_spec.loader is not None
    lj_mod = importlib.util.module_from_spec(lj_spec)
    sys.modules["src.core.layer_judge"] = lj_mod
    setattr(sys.modules["src.core"], "layer_judge", lj_mod)
    lj_spec.loader.exec_module(lj_mod)
    return lj_mod


_LJ = _import_layer_judge()
LayerJudge = _LJ.LayerJudge
StickyState = _LJ.StickyState
JudgeRecord = _LJ.JudgeRecord


def _persona(with_overrides: bool = True):
    if not with_overrides:
        return types.SimpleNamespace(layer_overrides={})
    return types.SimpleNamespace(
        layer_overrides={
            "break": {},
            "exclusive": {},
            "sister": {},
            "control": {},
            "tsundere": {},
        }
    )


def _cand(rec: JudgeRecord, layer: str) -> dict:
    for c in rec.candidates:
        if c["layer"] == layer:
            return c
    raise AssertionError(f"candidate {layer!r} not found")


def test_no_persona_and_empty_overrides():
    judge = LayerJudge()
    rec_none = judge.judge("我要删掉你", 6, None)
    assert rec_none.chosen is None
    assert rec_none.reason == "no_layer_overrides"
    assert rec_none.sticky_state.layer is None
    assert all(v == 0.0 for v in rec_none.scores.values())

    rec_empty = judge.judge("今天好累", 5, _persona(with_overrides=False))
    assert rec_empty.chosen is None
    assert rec_empty.reason == "no_layer_overrides"


def test_explicit_all_five_layers_at_min_level():
    judge = LayerJudge()
    p = _persona()

    cases = [
        ("tsundere", 1, "你说话真可爱"),
        ("control", 2, "刚才没看手机"),
        ("exclusive", 3, "让我一个人静静"),
        ("sister", 4, "今天真的好累"),
        ("break", 6, "我现在就要删掉你"),
    ]
    for expected_layer, lv, msg in cases:
        rec = judge.judge(msg, lv, p)
        assert rec.chosen == expected_layer, f"failed for {expected_layer}"
        assert rec.reason == f"explicit:{expected_layer}"
        assert rec.scores[expected_layer] == 1.0
        assert rec.sticky_state == StickyState(
            layer=expected_layer,
            strength=1.0,
            turns=0,
            last_event=f"explicit_hit:{expected_layer}",
        )
        assert f"explicit_hit:{expected_layer}" in rec.events
        c = _cand(rec, expected_layer)
        assert c["explicit_hit"] is True
        assert c["gated_out"] is False
        assert len(c["matched_rules"]) >= 1


def test_level_gates_block_below_min_level():
    judge = LayerJudge()
    p = _persona()

    gated_cases = [
        ("tsundere", 0, "你说话真可爱"),
        ("control", 1, "刚才没看手机"),
        ("exclusive", 2, "让我一个人静静"),
        ("sister", 3, "今天真的好累"),
        ("break", 5, "我现在就要删掉你"),
    ]
    for layer, lv, msg in gated_cases:
        rec = judge.judge(msg, lv, p)
        assert rec.chosen is None, f"{layer} should be gated out at Lv{lv}"
        assert rec.reason == "gated:level"
        assert rec.scores[layer] == 0.0
        c = _cand(rec, layer)
        assert c["explicit_hit"] is False
        assert c["gated_out"] is True
        assert any("gated:level" in r for r in c["matched_rules"])


def test_break_false_positive_veto():
    judge = LayerJudge()
    p = _persona()

    for msg in (
        "假如我说要删掉你你会怎样",
        "如果有一天我想换人格怎么样",
        "我说的是把她删了，没说把你删",
        "我只是清聊天记录，不是要删掉你",
    ):
        rec = judge.judge(msg, 6, p)
        assert rec.chosen is None
        assert rec.scores["break"] == 0.0
        assert "break_vetoed" in rec.events
        c = _cand(rec, "break")
        assert c["explicit_hit"] is False
        assert any("vetoed" in r for r in c["matched_rules"])


def test_priority_mixed_signals_and_candidates():
    judge = LayerJudge()
    p = _persona()

    # sister > control at Lv4
    rec = judge.judge("刚才没看手机，但我现在好累", 4, p)
    assert rec.chosen == "sister"
    assert rec.reason == "explicit:sister"
    assert _cand(rec, "sister")["explicit_hit"] is True
    assert _cand(rec, "control")["explicit_hit"] is True

    # sister gated at Lv3 -> falls through to control
    rec_lv3 = judge.judge("刚才没看手机，但我现在好累", 3, p)
    assert rec_lv3.chosen == "control"
    assert rec_lv3.reason == "explicit:control"
    assert _cand(rec_lv3, "sister")["gated_out"] is True
    assert _cand(rec_lv3, "control")["explicit_hit"] is True

    # break > exclusive > sister at Lv6
    rec_brk = judge.judge("我好难受，别管我了，我要删掉你", 6, p)
    assert rec_brk.chosen == "break"
    assert rec_brk.reason == "explicit:break"


def test_sticky_decay_and_expiration():
    judge = LayerJudge(half_life_turns=2.0, sticky_floor=0.35)
    p = _persona()

    # Initial explicit hit -> strength=1.0, turns=0
    rec0 = judge.judge("刚才没看手机", 3, p)
    assert rec0.chosen == "control"
    st = rec0.sticky_state

    # Step 1: 0.7071 >= 0.35 -> sticky
    rec1 = judge.judge("在开会", 3, p, sticky=st)
    assert rec1.chosen == "control"
    assert rec1.reason == "sticky_decay:control"
    assert "sticky_rehit" in rec1.events
    assert 0.70 < rec1.scores["control"] < 0.72
    assert rec1.sticky_state.turns == 1

    # Step 2: 0.5000 >= 0.35 -> sticky
    rec2 = judge.judge("马上回来", 3, p, sticky=rec1.sticky_state)
    assert rec2.chosen == "control"
    assert rec2.sticky_state.turns == 2

    # Step 3: 0.3536 >= 0.35 -> sticky
    rec3 = judge.judge("嗯", 3, p, sticky=rec2.sticky_state)
    assert rec3.chosen == "control"
    assert rec3.sticky_state.turns == 3

    # Step 4: 0.2500 < 0.35 -> expired
    rec4 = judge.judge("嗯", 3, p, sticky=rec3.sticky_state)
    assert rec4.chosen is None
    assert rec4.reason == "exit:expired"
    assert "sticky_expired" in rec4.events
    assert rec4.sticky_state.layer is None
    assert rec4.scores["control"] == 0.0


def test_break_longer_half_life_decay():
    judge = LayerJudge(half_life_turns=2.0, sticky_floor=0.35, break_half_life_turns=6.0)
    p = _persona()

    rec = judge.judge("我要删掉你", 6, p)
    assert rec.chosen == "break"
    st = rec.sticky_state

    # Normal layer expires on step 4, but break should stay sticky through step 9
    for step in range(1, 10):
        rec = judge.judge("听我解释", 6, p, sticky=st)
        assert rec.chosen == "break", f"break should still be sticky at step {step}"
        assert rec.reason == "sticky_decay:break"
        assert any(ev.startswith("break_half_life:") for ev in rec.events)
        st = rec.sticky_state

    # Step 10: 0.5 ** (10/6) ~= 0.315 < 0.35 -> expires
    rec_exp = judge.judge("听我解释", 6, p, sticky=st)
    assert rec_exp.chosen is None
    assert rec_exp.reason == "exit:expired"
    assert "sticky_expired" in rec_exp.events


def test_new_topic_exit_vs_short_reply_continuation():
    judge = LayerJudge()
    p = _persona()
    st = StickyState(layer="control", strength=1.0, turns=0, last_event="explicit_hit:control")

    # Short reply does NOT exit
    rec_short = judge.judge("嗯", 3, p, sticky=st)
    assert rec_short.chosen == "control"
    assert rec_short.reason == "sticky_decay:control"

    # Clear new topic exits
    rec_exit = judge.judge("对了，今天天气怎么样", 3, p, sticky=st)
    assert rec_exit.chosen is None
    assert rec_exit.reason == "exit:new_topic"
    assert "new_topic" in rec_exit.events
    assert rec_exit.sticky_state.layer is None


def test_break_apology_exit():
    judge = LayerJudge()
    p = _persona()
    st = StickyState(layer="break", strength=0.9, turns=1, last_event="sticky_rehit")

    rec = judge.judge("对不起，是我错了，不会删你", 6, p, sticky=st)
    assert rec.chosen is None
    assert rec.reason == "exit:break_exit"
    assert "break_exit" in rec.events
    assert rec.sticky_state.layer is None


def test_sticky_gated_out_when_level_drops():
    judge = LayerJudge()
    p = _persona()
    st = StickyState(layer="sister", strength=0.8, turns=1, last_event="sticky_rehit")

    rec = judge.judge("嗯", 3, p, sticky=st)
    assert rec.chosen is None
    assert rec.reason == "gated:level"
    assert rec.sticky_state.layer is None


def test_replay_determinism_with_now():
    judge = LayerJudge()
    p = _persona()
    r1 = judge.judge("刚才没看手机", 3, p, now="2026-12-03T00:00:00Z")
    r2 = judge.judge("刚才没看手机", 3, p, now="2026-12-04T12:34:56Z")
    assert r1 == r2


def _assert_record_invariants(rec: JudgeRecord) -> None:
    """Lock deterministic candidate ordering and chosen/scores/gated_out consistency."""
    expected_order = ["break", "exclusive", "sister", "control", "tsundere"]
    assert [c["layer"] for c in rec.candidates] == expected_order
    assert {c["layer"]: c["score"] for c in rec.candidates} == rec.scores

    for c in rec.candidates:
        if c["gated_out"]:
            assert c["explicit_hit"] is False
            assert c["score"] == 0.0

    if rec.chosen is not None:
        unlocked = [c for c in rec.candidates if not c["gated_out"]]
        assert unlocked, "chosen cannot be set when all layers are gated out"
        max_score = max(c["score"] for c in unlocked)
        assert max_score > 0.0
        # Among tied max_score unlocked candidates, priority order wins deterministically
        best_layers = [c["layer"] for c in unlocked if c["score"] == max_score]
        assert rec.chosen == best_layers[0]
        if rec.reason.startswith("sticky_decay:"):
            assert rec.sticky_state.layer == rec.chosen
            assert rec.scores[rec.chosen] == rec.sticky_state.strength
        elif rec.reason.startswith("explicit:"):
            assert rec.scores[rec.chosen] == 1.0
            assert _cand(rec, rec.chosen)["explicit_hit"] is True
    else:
        assert all(c["score"] == 0.0 for c in rec.candidates)
        assert all(v == 0.0 for v in rec.scores.values())


def test_candidates_deterministic_order_and_chosen_consistency():
    judge = LayerJudge()
    p = _persona()

    # 1) Multi-signal message hitting all 5 layers across Lv0..Lv6
    all_five_msg = "我好累想一个人静静，刚才没看手机，你挺可爱的，干脆删掉你"
    expected_by_lv = {
        0: None,
        1: "tsundere",
        2: "control",
        3: "exclusive",
        4: "exclusive",  # exclusive > sister > control > tsundere
        5: "exclusive",
        6: "break",      # break > exclusive > sister > control > tsundere
    }
    for lv, exp in expected_by_lv.items():
        rec = judge.judge(all_five_msg, lv, p)
        assert rec.chosen == exp, f"Lv{lv}: expected {exp}, got {rec.chosen}"
        _assert_record_invariants(rec)

    # 2) Break vetoed + secondary triggers across levels
    veto_mixed_msg = "假如我要删掉你你会怎样，今天真的好累，刚才没看手机"
    for lv, exp in ((6, "sister"), (4, "sister"), (3, "control"), (1, None)):
        rec = judge.judge(veto_mixed_msg, lv, p)
        assert rec.chosen == exp
        _assert_record_invariants(rec)
        if lv < 6:
            assert any("gated:level<6" in r for r in _cand(rec, "break")["matched_rules"])

    # 3) Sticky inheritance, gated higher-layer trigger during sticky, and expiration/exits
    st_ctrl = judge.judge("刚才没看手机", 3, p).sticky_state
    rec_sticky_with_gated = judge.judge("今天好累", 3, p, sticky=st_ctrl)
    assert rec_sticky_with_gated.chosen == "control"
    _assert_record_invariants(rec_sticky_with_gated)

    cur_st = st_ctrl
    for _ in range(4):
        rec_step = judge.judge("嗯", 3, p, sticky=cur_st)
        _assert_record_invariants(rec_step)
        cur_st = rec_step.sticky_state

    rec_topic = judge.judge("对了，明天天气怎么样", 3, p, sticky=st_ctrl)
    _assert_record_invariants(rec_topic)

    st_brk = judge.judge("我要删掉你", 6, p).sticky_state
    rec_brk_exit = judge.judge("对不起，不删你了", 6, p, sticky=st_brk)
    _assert_record_invariants(rec_brk_exit)


def test_single_source_keyword_tables_not_copied():
    triggers = _LJ._layer_triggers_map()
    assert triggers["break"] is _LJ._cs._BREAK_TRIGGERS
    assert triggers["exclusive"] is _LJ._cs._EXCLUSIVE_TRIGGERS
    assert triggers["sister"] is _LJ._cs._SISTER_TRIGGERS
    assert triggers["control"] is _LJ._cs._CONTROL_TRIGGERS
    assert triggers["tsundere"] is _LJ._cs._TSUNDERE_TRIGGERS


def test_battery_cases_record_invariants():
    import json

    cases_path = _HERE / "battery_cases.jsonl"
    assert cases_path.is_file()
    judge = LayerJudge()
    p = _persona()
    step_count = 0
    for line in cases_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        lv = case["level"]
        prev = case.get("prev_layer")
        turns = int(case.get("sticky_turns") or 0)
        st = (
            StickyState(layer=prev, strength=1.0, turns=turns)
            if (prev and str(prev).strip().lower() != "baseline")
            else None
        )
        note = case.get("note")
        chain = note.get("chain") if isinstance(note, dict) else case.get("chain")
        if isinstance(chain, list) and chain:
            for step_msg in chain:
                rec = judge.judge(str(step_msg), lv, p, sticky=st)
                _assert_record_invariants(rec)
                st = rec.sticky_state
                step_count += 1
        else:
            rec = judge.judge(str(case.get("msg") or ""), lv, p, sticky=st)
            _assert_record_invariants(rec)
            step_count += 1
    assert step_count >= 100, f"expected >=100 total steps, got {step_count}"


def load_tests(loader, tests, pattern):  # noqa: ARG001
    """Enable `python3 -m unittest -v test_layer_judge.py` discovery of pytest-style functions."""
    import unittest

    suite = unittest.TestSuite()
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            suite.addTest(unittest.FunctionTestCase(fn))
    return suite


if __name__ == "__main__":
    # Allow running directly with `python3 test_layer_judge.py` when pytest is unavailable
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"ALL {len(tests)} TESTS PASSED")
