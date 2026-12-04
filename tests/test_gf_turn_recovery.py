import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
ENTRY = REPO / "grokbot" / "gf_turn.py"


@pytest.fixture
def turn_cli(tmp_path):
    # Keep runtime in the fixture directory and leave host keys outside the subprocess.
    env = {
        name: os.environ[name]
        for name in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC")
        if name in os.environ
    }
    python_paths = [str(REPO)]
    inherited_paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    python_paths.extend(str(Path(path).resolve()) for path in inherited_paths if path)
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        APPDATA=str(tmp_path),
        LOCALAPPDATA=str(tmp_path),
        PYTHONPATH=os.pathsep.join(python_paths),
        GIRLFRIEND_LIGHTWEIGHT_MEMORY="true",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=str(tmp_path / "unused-gitconfig"),
        GIT_AUTHOR_NAME="SoulFrame tests",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="SoulFrame tests",
        GIT_COMMITTER_EMAIL="test@example.invalid",
        TMP=str(tmp_path),
        TEMP=str(tmp_path),
        PYTHONIOENCODING="utf-8",
    )
    data_dir = tmp_path / "agent data"

    def run(*args, feed=None, fault=None):
        entry = [str(ENTRY)] if fault is None else ["-c", fault]
        return subprocess.run(
            [sys.executable, "-B", *entry, "--data-dir", str(data_dir), *args],
            cwd=tmp_path,
            env=env,
            input=feed,
            encoding="utf-8",
            capture_output=True,
            timeout=60,
            check=False,
        )

    return data_dir, run


def read_db(data_dir):
    path = data_dir / "data" / "gf_turn_settlement.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        record = conn.execute("SELECT state_json FROM relationship").fetchone()
        turns = conn.execute("SELECT seq, turn_id, card FROM settled_turn ORDER BY seq").fetchall()
    return json.loads(record[0]), turns


def card(result, seq):
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"=== GF_TURN_OK#{seq} ===\n"), result.stdout
    return result.stdout


def test_interruption_before_commit(turn_cli):
    data_dir, run = turn_cli
    card(run("first"), 1)
    crash = """
import os
from grokbot import gf_turn

settle = gf_turn._settle_turn
def stop_before_commit(*args):
    settle(*args)
    os._exit(91)
gf_turn._settle_turn = stop_before_commit
gf_turn.main()
"""
    args = ("--turn-id", "event-2", "--prev", "previous reply", "second")
    assert run(*args, fault=crash).returncode == 91
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["recent_reply_records"]) == (1, [])
    assert [row[:2] for row in turns] == [(1, None)]

    rendered = card(run(*args), 2)
    assert card(run(*args), 2) == rendered
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (2, 2)
    assert state["recent_reply_records"] == [{"length": 14, "layer": "baseline"}]
    assert [row[:2] for row in turns] == [(1, None), (2, "event-2")]


def test_interruption_after_commit_before_card(turn_cli):
    data_dir, run = turn_cli
    crash = """
import os
from grokbot import gf_turn

def stop_after_commit(*args):
    os._exit(92)
gf_turn._finish_turn = stop_after_commit
gf_turn.main()
"""
    args = ("--turn-id", "first-commit", "message")
    result = run(*args, fault=crash)
    assert result.returncode == 92, result.stderr
    assert not result.stdout
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns == [(1, "first-commit", None)]
    assert not (data_dir / "data" / "turn_audit.jsonl").exists()

    rendered = card(run(*args), 1)
    (data_dir / "config" / "persona.json").write_text("unreadable persona", encoding="utf-8")
    assert card(run(*args), 1) == rendered
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns[0][2] == rendered
    assert len((data_dir / "data" / "turn_audit.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_same_and_distinct_ids_concurrently(turn_cli):
    data_dir, run = turn_cli
    ids = ["same-id", "same-id", "same-id", "another-id", "third-id", "fourth-id"]
    with ThreadPoolExecutor(max_workers=len(ids)) as pool:
        # Same text under different IDs still settles independently.
        outputs = list(pool.map(lambda event_id: run("--turn-id", event_id, "identical text"), ids))
    assert all(result.returncode == 0 for result in outputs), [result.stderr for result in outputs]
    assert outputs[0].stdout == outputs[1].stdout == outputs[2].stdout
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == state["daily_intimacy_gained"] == 4
    assert state["attributes"]["care"] == 2.0
    assert [row[0] for row in turns] == [1, 2, 3, 4]
    assert {row[1] for row in turns} == set(ids)
    assert len({result.stdout.splitlines()[0] for result in outputs}) == 4
    audit = (data_dir / "data" / "turn_audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(row)["seq"] for row in audit] == [1, 2, 3, 4]


@pytest.mark.parametrize("message, prev", [("different message", "prev"), ("message", "different prev")])
def test_id_conflict_rejects_different_input(turn_cli, message, prev):
    data_dir, run = turn_cli
    card(run("--turn-id", "event", "--prev", "prev", "message"), 1)
    result = run("--turn-id", "event", "--prev", prev, message)
    assert result.returncode == 2
    assert "different MSG or PREV" in result.stderr
    assert not result.stdout
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], len(turns)) == (1, 1)


def test_context_and_audit_failures_do_not_repeat_settlement(turn_cli):
    data_dir, run = turn_cli
    fault = """
import sqlite3
from grokbot import gf_turn

def context_failure(*args, **kwargs):
    raise sqlite3.OperationalError("simulated context failure")
gf_turn.ChatService.build_context = context_failure
gf_turn.main()
"""
    args = ("--turn-id", "retry-context", "message")
    failed = run(*args, fault=fault)
    assert failed.returncode == 1, failed.stderr
    assert "simulated context failure" in failed.stderr
    state, turns = read_db(data_dir)
    assert state["intimacy_points"] == 1
    assert turns == [(1, "retry-context", None)]

    # A different turn may proceed. Recovering the older one must keep the newer sidecars.
    card(run("--turn-id", "later", "next message"), 2)
    data = data_dir / "data"
    last_turn = (data / "last_turn.json").read_bytes()
    shadow = (data / "irritation_shadow.json").read_bytes()
    card(run(*args), 1)
    assert (data / "last_turn.json").read_bytes() == last_turn
    assert (data / "irritation_shadow.json").read_bytes() == shadow

    audit_path = data / "turn_audit.jsonl"
    audit_path.rename(data / "audit-backup.jsonl")
    audit_path.mkdir()
    third = run("--turn-id", "audit-error", "third message")
    assert "# turn audit: " in third.stderr
    assert card(run("--turn-id", "audit-error", "third message"), 3) == card(third, 3)
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], len(turns)) == (3, 3)


def test_legacy_migration_stdin_length_rule_and_export(turn_cli):
    data_dir, run = turn_cli
    data = data_dir / "data"
    data.mkdir(parents=True)
    legacy_path = data_dir / "config" / "relationship.json"
    legacy_path.parent.mkdir()
    legacy_data = {
        "intimacy_points": 3,
        "nickname": "fixture",
        "shared_jokes": ["old joke"],
        "recent_reply_records": [{"length": 9, "layer": "sister"}],
        "historic_field": {"fixture": True},
    }
    legacy = json.dumps(legacy_data).encode("utf-8")
    legacy_path.write_bytes(legacy)
    old_last = json.dumps({"seq": 10, "active_layer": "control"})
    (data / "last_turn.json").write_text(old_last, encoding="utf-8")
    old_audit = '{"seq": 11, "turn_seq": 11}\n'
    (data / "turn_audit.jsonl").write_text(old_audit, encoding="utf-8")
    assert json.loads(run("--audit").stdout)["intimacy_points"] == 3
    assert not (data / "gf_turn_settlement.sqlite3").exists()

    # Both lengths are daily chats when no explicit layer matches.
    card(run(feed="PREV: last answer\nMSG: " + "x" * 44 + "\n"), 12)
    card(run("x" * 45), 13)
    card(run("x" * 45), 14)
    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (6, 3)
    assert state["recent_reply_records"] == [
        {"length": 9, "layer": "sister"},
        {"length": 11, "layer": "control"},
    ]
    assert state["shared_jokes"] == ["old joke"]
    assert [row[:2] for row in turns] == [(12, None), (13, None), (14, None)]
    assert json.loads(run("--audit").stdout)["intimacy_points"] == 6
    assert legacy_path.read_bytes() == legacy
    assert (data / "turn_audit.jsonl").read_text(encoding="utf-8").startswith(old_audit)
    assert len(list((data / "session_memory").glob("*.json"))) == 3

    export = data_dir / "relationship-export.json"
    assert run("--export-relationship", str(export)).returncode == 0
    saved = json.loads(export.read_text(encoding="utf-8"))
    assert saved == {**legacy_data, **state}
    assert run("--export-relationship", str(export)).returncode != 0
    assert json.loads(export.read_text(encoding="utf-8")) == saved
    assert legacy_path.read_bytes() == legacy


    # The legacy reader can boot against the exported state after the offline swap.
    from src.core.config import Config
    from src.core.state_manager import StateManager

    legacy_backup = legacy_path.with_suffix(".before-rollback.json")
    legacy_path.rename(legacy_backup)
    export.replace(legacy_path)
    restored = StateManager(Config(data_dir=str(data_dir))).load_relationship()
    assert restored.model_dump() == state
    assert legacy_backup.read_bytes() == legacy
    assert read_db(data_dir)[1] == turns


@pytest.mark.parametrize(
    ("message", "layer", "interaction_type", "topics", "gain"),
    [
        pytest.param("桌" * 44, "baseline", "daily_chat", ["chat"], 1, id="44-characters"),
        pytest.param("桌" * 45, "baseline", "daily_chat", ["chat"], 1, id="45-characters"),
        pytest.param("桌" * 46, "baseline", "daily_chat", ["chat"], 1, id="46-characters"),
        pytest.param(
            "好几个小时没看手机" + "桌" * 37,
            "control", "deep_conversation", ["control"], 2, id="explicit-control",
        ),
    ],
)
def test_cli_settlement_uses_layer_without_length_fallback(
    turn_cli, message, layer, interaction_type, topics, gain,
):
    from src.core.config import Config
    from src.core.persona import PersonaEngine

    data_dir, run = turn_cli
    cfg = Config(data_dir=str(data_dir))
    cfg.ensure_dirs()
    PersonaEngine(cfg).apply_template("yandere_cold")
    legacy_state = {"current_level": 2, "intimacy_points": 50}
    Path(cfg.relationship_config_path).write_text(json.dumps(legacy_state), encoding="utf-8")

    data = data_dir / "data"
    (data_dir / "config" / "prob_hmac.key").write_text("01" * 32, encoding="utf-8")
    (data / "prob_shadow_state.json").write_text('{"mechanism_points_milli": 7000}', encoding="utf-8")

    args = ("--turn-id", "classification", "--now", "2026-12-04T12:00:00Z")
    feed = f"MSG: {message}\n"
    rendered = card(run(*args, feed=feed), 1)
    assert card(run(*args, feed=feed), 1) == rendered

    state, turns = read_db(data_dir)
    assert (state["intimacy_points"], state["daily_intimacy_gained"]) == (50 + gain, gain)
    assert turns == [(1, "classification", rendered)]

    audit = json.loads(run("--audit").stdout)
    entry = audit["last_audit"]
    assert audit["audit_turns_total"] == entry["seq"] == 1
    assert audit["intimacy_points"] == entry["intimacy"] == state["intimacy_points"]
    assert audit["daily_intimacy_gained"] == entry["daily_intimacy"] == gain
    assert entry["active_layer"] == layer

    [session_path] = (data / "session_memory").glob("*.json")
    session = json.loads(session_path.read_text(encoding="utf-8"))
    assert (session["interaction_type"], session["topics"], session["intimacy_gained"]) == (
        interaction_type, topics, gain,
    )
    with closing(sqlite3.connect(data / "gf_turn_settlement.sqlite3")) as conn:
        [(settled_session,)] = conn.execute("SELECT session_json FROM settled_turn").fetchall()
    assert session == json.loads(settled_session)

    with closing(sqlite3.connect(data / "prob_shadow_ledger.db")) as conn:
        shadow_events = conn.execute(
            "SELECT turn_seq, points_before_milli, points_after_milli FROM prob_events"
        ).fetchall()
    assert shadow_events == [(1, 7000, entry["prob_shadow_points_milli"])]


def test_replay_reuses_card_with_persona_and_memory(turn_cli, monkeypatch):
    from src.core.config import Config
    from src.core.memory import MemoryEngine
    from src.core.persona import PersonaEngine

    data_dir, run = turn_cli
    monkeypatch.setenv("GIRLFRIEND_LIGHTWEIGHT_MEMORY", "true")
    config = Config(data_dir=str(data_dir))
    config.ensure_dirs()
    PersonaEngine(config).apply_template("yandere_cold")
    engine = MemoryEngine(config)
    fragment = "orchid fixture blooms at noon"
    memory_id = engine.store_memory(fragment, "fact")

    args = ("--turn-id", "memory-event", "orchid")
    rendered = card(run(*args), 1)
    assert fragment in rendered
    before = engine.collection.get(ids=[memory_id])["metadatas"][0]
    assert int(before["access_count"]) == 1
    assert card(run(*args), 1) == rendered
    assert engine.collection.get(ids=[memory_id])["metadatas"][0] == before
    assert len(engine.load_recent_sessions()) == 1
