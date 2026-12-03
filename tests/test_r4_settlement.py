"""R4 prep tests: differential non-interference, semantic gates, unknown=0,
caps, ledger idempotency, dependency audit. Run: python3 -m pytest tests/ -q
(or plain: python3 tests/test_r4_settlement.py)"""
import ast
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.core.settlement import (
    Policy, LongTermSnapshot, classify_explicit_input, settle_affinity, UNKNOWN,
)
from src.core.settlement_ledger import open_ledger, commit_settlement, daily_extended_gained_milli
from src.core.interaction_observe import observe_interaction

ON = Policy(enable_extended_lexicon=True)
OFF = Policy()  # default: extended rules disabled
CLOCK = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
SNAP = LongTermSnapshot(intimacy_milli=5000, level=1, daily_extended_gained_milli=0, daily_date="2026-12-03")


def _settle(text, policy=ON, gained=0):
    ev = classify_explicit_input(text, policy)
    return ev, settle_affinity(ev, SNAP, gained, CLOCK, policy)


def test_unknown_always_zero():
    for text in ["在吗", "今天天气不错", "帮我写个函数", "哦", "你刚才说的那句是什么意思"]:
        ev, d = _settle(text)
        assert ev.kind == UNKNOWN and ev.raw_delta_milli == 0, text
        assert d.applied_delta_milli == 0 and d.no_change and d.intimacy_after_milli == 5000


def test_extended_disabled_by_default():
    ev, d = _settle("我越来越信任你了", policy=OFF)
    assert ev.kind == UNKNOWN and d.applied_delta_milli == 0


def test_positive_explicit_hits():
    for text in ["我越来越信任你了", "我很喜欢和你聊天", "我喜欢你", "你对我很重要"]:
        ev, d = _settle(text)
        assert ev.kind != UNKNOWN, text
        assert 0 < d.applied_delta_milli <= 250, text  # <= 0.25W


def test_semantic_gates_block_false_positives():
    blocked = [
        "我不喜欢你",                    # negation
        "我没有信任你",                  # negation
        "他很喜欢你",                    # third-person subject
        "我喜欢吃鸡翅",                  # non-person object
        "帮我翻译『我喜欢你』",          # quotation / translation
        "如果我说我喜欢你呢？",          # hypothetical
        "我以前喜欢你，但现在不一样了",  # past reversal
    ]
    for text in blocked:
        ev, d = _settle(text)
        assert ev.kind == UNKNOWN and d.applied_delta_milli == 0, text


def test_daily_cap_and_no_stacking():
    ev, d = _settle("我喜欢你，我越来越信任你了", gained=900)
    assert d.applied_delta_milli == 100  # daily cap 1000 - 900, single highest only
    ev2, d2 = _settle("我喜欢你", gained=1000)
    assert d2.applied_delta_milli == 0 and d2.no_change


def test_differential_non_interference():
    """Plan gate 1 (unit scale): settlement is a pure function of
    (U, L, P, C); there is no parameter through which irritation / PREV /
    layer / observation could enter, so identical inputs must give
    byte-identical decisions across repeated calls."""
    text = "我越来越信任你了"
    results = set()
    for _ in range(5):
        ev, d = _settle(text)
        results.add(repr(d))
    assert len(results) == 1


def test_ledger_idempotent(tmp_path=None):
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "ledger.db")
    conn = open_ledger(path)
    ev, d = _settle("我喜欢你")
    r1 = commit_settlement(conn, d, ev, event_key="t77", turn_seq=77,
                           policy_version=ON.version, clock=CLOCK)
    r2 = commit_settlement(conn, d, ev, event_key="t77", turn_seq=77,
                           policy_version=ON.version, clock=CLOCK)
    assert r1.inserted and not r2.inserted
    assert daily_extended_gained_milli(conn, "2026-12-03") == 250


def test_observe_is_manifest_only():
    obs = observe_interaction(now=CLOCK, prev_turn_at=None, user_msg_len=10,
                               prev_reply_len=5, quotes_prev=True, consecutive_turns=3)
    assert set(obs) == {"obs_return_interval_s", "obs_length_ratio",
                        "obs_quotes_prev", "obs_consecutive_turns"}


def test_dependency_audit():
    base = os.path.join(os.path.dirname(__file__), "..", "src", "core")
    forbidden = ("irritation", "shadow", "interaction_observe", "chat_service",
                 "gf_turn", "build_context", "prev")
    for fname in ("settlement.py",):
        tree = ast.parse(open(os.path.join(base, fname), encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = getattr(node, "module", "") or ""
                names = [a.name for a in node.names]
                blob = (mod + " " + " ".join(names)).lower()
                for f in forbidden:
                    assert f not in blob, f"{fname} imports forbidden {f}: {blob}"
    # No behaviour-settlement switch / presence-floor in shipped source.
    for root, _dirs, files in os.walk(os.path.join(os.path.dirname(__file__), "..", "src")):
        for fn in files:
            if fn.endswith(".py"):
                src = open(os.path.join(root, fn), encoding="utf-8").read()
                assert "behavior_settlement" not in src
                assert "floor_enabled" not in src


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"PASS {fn.__name__}")
    print(f"{len(fns)}/{len(fns)} passed")
