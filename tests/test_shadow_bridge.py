"""Unit and stdio-MCP end-to-end tests for src/core/shadow_bridge.py."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.core.models import PersonaConfig, RelationshipState
from src.core.shadow_bridge import (
    build_turn_audit_record,
    default_shadow_fields,
    record_shadow_turn,
)

EXPECTED_SHADOW_KEYS = {
    # r4_fields (7)
    "obs_return_interval_s",
    "obs_length_ratio",
    "obs_quotes_prev",
    "obs_consecutive_turns",
    "r4_event_kind",
    "r4_rule_id",
    "r4_candidate_delta_milli",
    # prob_fields (9)
    "prob_kind",
    "prob_strength",
    "prob_rule_id",
    "prob_stage",
    "prob_candidate_delta_milli",
    "prob_multiplier",
    "prob_profile",
    "prob_shadow_points_milli",
    "prob_source",
    # evo_shadow_fields (5)
    "evo_shadow_hit",
    "evo_shadow_cat",
    "evo_shadow_abstract_hash",
    "evo_shadow_deltas",
    "evo_shadow_gate_ok",
}

EXPECTED_AUDIT_ROW_KEYS = {
    "seq",
    "turn_seq",
    "ts",
    "level",
    "intimacy",
    "daily_intimacy",
    "active_layer",
    "prev_recorded",
    "prev_status",
    "prev_len",
    "prev_hash",
    "msg_hash",
    "reply_records_len",
    "msg_preview",
    "irr_shadow",
    "irr_shadow_5m",
    "irr_tier",
    "irr_narrative_id",
    "irr_events",
    "irr_variant_index",
    *EXPECTED_SHADOW_KEYS,
}


def _seed_hmac_key(base_dir: Path, hex_key: str = "11" * 32) -> Path:
    cfg_dir = base_dir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    key_path = cfg_dir / "prob_hmac.key"
    key_path.write_text(hex_key, encoding="utf-8")
    return key_path


def test_record_shadow_turn_generates_all_shadow_files_and_isomorphic_fields(tmp_path: Path):
    _seed_hmac_key(tmp_path)
    data_root = tmp_path / "data"
    persona = PersonaConfig()
    rel = RelationshipState(current_level=1, intimacy_points=10, daily_intimacy_gained=2)
    persona_before = copy.deepcopy(persona.model_dump())
    rel_before = copy.deepcopy(rel.model_dump())

    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
    fields = record_shadow_turn(
        data_root,
        user_message="不对，你记错了，我从来不吃香菜。",
        level=1,
        persona=persona,
        relationship=rel,
        seq=1,
        turn_now=t0,
        now_iso=t0.isoformat(),
        active_layer="baseline",
    )

    # Exact key isomorphism with gf_turn
    assert set(fields.keys()) == EXPECTED_SHADOW_KEYS

    # R4 fields populated
    assert fields["obs_return_interval_s"] is None
    assert fields["obs_length_ratio"] is None
    assert fields["obs_quotes_prev"] is False
    assert fields["obs_consecutive_turns"] == 1
    assert fields["r4_event_kind"] == "unknown"
    assert fields["r4_rule_id"] is None
    assert fields["r4_candidate_delta_milli"] == 0

    # Prob shadow fields populated & persisted
    assert fields["prob_profile"] == "STANDARD"
    assert fields["prob_stage"] == 1
    assert isinstance(fields["prob_shadow_points_milli"], int)
    assert isinstance(fields["prob_candidate_delta_milli"], int)
    assert fields["prob_source"] is not None

    pstate_path = data_root / "prob_shadow_state.json"
    pledger_path = data_root / "prob_shadow_ledger.db"
    assert pstate_path.is_file()
    assert pledger_path.is_file()
    pstate = json.loads(pstate_path.read_text(encoding="utf-8"))
    assert pstate["mechanism_points_milli"] == fields["prob_shadow_points_milli"]
    assert pstate["profile_locked"] is True

    conn = sqlite3.connect(str(pledger_path))
    rows = conn.execute("SELECT turn_seq, profile, points_after_milli FROM prob_events").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0] == (1, "STANDARD", fields["prob_shadow_points_milli"])

    # Evolution shadow fields & log populated on correction hit
    assert fields["evo_shadow_hit"] is True
    assert fields["evo_shadow_cat"] == "correction"
    assert isinstance(fields["evo_shadow_abstract_hash"], str) and len(fields["evo_shadow_abstract_hash"]) == 12
    assert fields["evo_shadow_deltas"] == {}
    assert fields["evo_shadow_gate_ok"] is True

    evo_state_path = data_root / "evolution_shadow.json"
    evo_log_dir = data_root / "evolution_shadow_log"
    assert evo_state_path.is_file()
    assert json.loads(evo_state_path.read_text(encoding="utf-8"))["turns_seen"] == 1
    evo_logs = list(evo_log_dir.glob("shadow_evo_*.json"))
    assert len(evo_logs) == 1
    evo_payload = json.loads(evo_logs[0].read_text(encoding="utf-8"))
    assert evo_payload["internalized"] is False
    assert evo_payload["trial_result"] == "shadow_only"

    # Observation state persisted
    assert (data_root / "interaction_observe.json").is_file()

    # Iron rule: formal state never mutated or written
    assert persona.model_dump() == persona_before
    assert rel.model_dump() == rel_before
    assert not (tmp_path / "config" / "relationship.json").exists()
    assert not (tmp_path / "config" / "persona.json").exists()
    assert not (data_root / "soul.db").exists()

    # Audit record shape matches gf_turn
    audit_row = build_turn_audit_record(
        seq=1,
        now_iso=t0.isoformat(),
        user_message="不对，你记错了，我从来不吃香菜。",
        level=1,
        relationship=rel,
        active_layer="baseline",
        shadow_fields=fields,
    )
    assert set(audit_row.keys()) == EXPECTED_AUDIT_ROW_KEYS
    assert audit_row["seq"] == 1
    assert audit_row["turn_seq"] == 1
    assert audit_row["level"] == 1
    assert audit_row["intimacy"] == 10
    assert audit_row["daily_intimacy"] == 2
    assert audit_row["prev_recorded"] is False
    assert audit_row["prev_status"] == "missing"


def test_record_shadow_turn_repeated_turns_increment_seq_and_observe(tmp_path: Path):
    _seed_hmac_key(tmp_path)
    data_root = tmp_path / "data"
    persona = PersonaConfig()
    rel = RelationshipState(current_level=2, intimacy_points=30, daily_intimacy_gained=3)
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)

    results = []
    for idx in range(1, 4):
        ts = t0 + timedelta(seconds=60 * (idx - 1))
        f = record_shadow_turn(
            data_root,
            user_message=f"第{idx}轮日常聊天，今天天气不错",
            level=2,
            persona=persona,
            relationship=rel,
            seq=idx,
            turn_now=ts,
            now_iso=ts.isoformat(),
            active_layer="baseline",
        )
        results.append(f)

    assert [r["obs_consecutive_turns"] for r in results] == [1, 2, 3]
    assert results[0]["obs_return_interval_s"] is None
    assert results[1]["obs_return_interval_s"] == 60.0
    assert results[2]["obs_return_interval_s"] == 60.0

    conn = sqlite3.connect(str(data_root / "prob_shadow_ledger.db"))
    seqs = [r[0] for r in conn.execute("SELECT turn_seq FROM prob_events ORDER BY turn_seq").fetchall()]
    conn.close()
    assert seqs == [1, 2, 3]

    evo_state = json.loads((data_root / "evolution_shadow.json").read_text(encoding="utf-8"))
    assert evo_state["turns_seen"] == 3


def test_record_shadow_turn_swallows_missing_hmac_key_and_bad_inputs(tmp_path: Path):
    # Case 1: missing prob_hmac.key -> prob falls back to defaults, r4 & evo still work
    data_root = tmp_path / "no_key" / "data"
    persona = PersonaConfig()
    rel = RelationshipState(current_level=1, intimacy_points=5)
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)

    fields = record_shadow_turn(
        data_root,
        user_message="今天吃什么好呢",
        level=1,
        persona=persona,
        relationship=rel,
        seq=1,
        turn_now=t0,
        now_iso=t0.isoformat(),
        active_layer="baseline",
    )
    assert set(fields.keys()) == EXPECTED_SHADOW_KEYS
    assert fields["prob_profile"] == "STANDARD"
    assert fields["prob_shadow_points_milli"] is None
    assert fields["prob_kind"] is None
    assert fields["obs_consecutive_turns"] == 1
    assert (data_root / "evolution_shadow.json").is_file()
    assert not (data_root / "prob_shadow_state.json").exists()

    # Case 2: completely invalid arguments -> never raises, returns exact defaults
    bad_fields = record_shadow_turn(
        None,  # type: ignore[arg-type]
        user_message="hello",
        level="not-an-int",  # type: ignore[arg-type]
        persona=None,
        relationship=None,
        seq="bad",  # type: ignore[arg-type]
        turn_now=None,  # type: ignore[arg-type]
        now_iso="",
    )
    assert bad_fields == default_shadow_fields()


# Minimal stdio JSON-RPC shim used ONLY when the optional `mcp` SDK package
# is not installed in the test venv; executes the real `src.mcp_server` code.
_STDIO_MCP_SHIM_RUNNER = r"""
import asyncio, json, sys, types
from contextlib import asynccontextmanager

# Register lightweight mcp.* shim so `import src.mcp_server` runs unmodified
mcp_mod = types.ModuleType("mcp")
server_mod = types.ModuleType("mcp.server")
stdio_mod = types.ModuleType("mcp.server.stdio")
types_mod = types.ModuleType("mcp.types")

class Tool:
    def __init__(self, **kw):
        self.__dict__.update(kw)

class TextContent:
    def __init__(self, type="text", text=""):
        self.type = type
        self.text = text

class Server:
    def __init__(self, name):
        self.name = name
        self._list_tools = None
        self._call_tool = None
    def list_tools(self):
        def dec(fn):
            self._list_tools = fn
            return fn
        return dec
    def call_tool(self):
        def dec(fn):
            self._call_tool = fn
            return fn
        return dec
    def create_initialization_options(self):
        return {}
    async def run(self, _r, _w, _opts):
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            req = json.loads(raw)
            method = req.get("method")
            rid = req.get("id")
            if method == "initialize":
                out = {"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": self.name}}}
                sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            elif method == "tools/call":
                params = req.get("params") or {}
                res = await self._call_tool(params["name"], params.get("arguments") or {})
                content = [{"type": c.type, "text": c.text} for c in res]
                out = {"jsonrpc": "2.0", "id": rid, "result": {"content": content}}
                sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
                sys.stdout.flush()

@asynccontextmanager
async def stdio_server():
    yield (sys.stdin, sys.stdout)

server_mod.Server = Server
stdio_mod.stdio_server = stdio_server
types_mod.Tool = Tool
types_mod.TextContent = TextContent
sys.modules["mcp"] = mcp_mod
sys.modules["mcp.server"] = server_mod
sys.modules["mcp.server.stdio"] = stdio_mod
sys.modules["mcp.types"] = types_mod

import src.mcp_server as m
asyncio.run(m.main())
"""


def _mcp_rpc_send(proc: subprocess.Popen, payload: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()


def _mcp_rpc_recv(proc: subprocess.Popen, target_id: int) -> dict:
    assert proc.stdout is not None
    while True:
        line = proc.stdout.readline()
        if not line:
            stderr_txt = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"MCP server exited before replying to id={target_id}; stderr={stderr_txt}")
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if msg.get("id") == target_id:
            return msg


def _spawn_mcp_server(tmp_path: Path) -> subprocess.Popen:
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["GIRLFRIEND_AGENT_DATA"] = str(tmp_path)
    env["PYTHONPATH"] = str(repo_root)
    if importlib.util.find_spec("mcp") is not None:
        cmd = [sys.executable, "-m", "src.mcp_server"]
    else:
        cmd = [sys.executable, "-c", _STDIO_MCP_SHIM_RUNNER]
    return subprocess.Popen(
        cmd,
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_mcp_stdio_chat_girlfriend_e2e_shadow_bridge(tmp_path: Path):
    """End-to-end stdio MCP test: GIRLFRIEND_AGENT_DATA=<tmp> invoking src.mcp_server."""
    _seed_hmac_key(tmp_path)
    proc = _spawn_mcp_server(tmp_path)
    try:
        _mcp_rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "shadow-bridge-e2e", "version": "1.0"},
                },
            },
        )
        init_resp = _mcp_rpc_recv(proc, 1)
        assert "result" in init_resp

        _mcp_rpc_send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        # Turn 1
        _mcp_rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "chat_girlfriend",
                    "arguments": {
                        "user_message": "我喜欢你，今天过得怎么样？",
                        "level": 1,
                        "interaction_type": "daily_chat",
                    },
                },
            },
        )
        call_resp_1 = _mcp_rpc_recv(proc, 2)
        assert "result" in call_resp_1
        content_1 = json.loads(call_resp_1["result"]["content"][0]["text"])
        assert "persona_prompt" in content_1
        assert "relationship_summary" in content_1

        # Verify turn 1 files and audit line
        data_root = tmp_path / "data"
        audit_path = data_root / "turn_audit.jsonl"
        assert audit_path.is_file()
        lines_1 = [json.loads(l) for l in audit_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(lines_1) == 1
        row1 = lines_1[0]
        assert set(row1.keys()) == EXPECTED_AUDIT_ROW_KEYS
        assert row1["seq"] == 1
        assert row1["turn_seq"] == 1
        assert row1["prob_profile"] == "STANDARD"
        assert isinstance(row1["prob_shadow_points_milli"], int)
        assert row1["evo_shadow_hit"] in (True, False)
        assert "evo_shadow_cat" in row1
        assert (data_root / "prob_shadow_state.json").is_file()
        assert (data_root / "prob_shadow_ledger.db").is_file()
        assert (data_root / "evolution_shadow.json").is_file()
        assert (data_root / "interaction_observe.json").is_file()

        # Turn 2: verify seq increments to 2 and evo shadow catches correction
        _mcp_rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "chat_girlfriend",
                    "arguments": {
                        "user_message": "不对，你记错了，我平时不喝咖啡。",
                        "level": 1,
                        "interaction_type": "daily_chat",
                    },
                },
            },
        )
        call_resp_2 = _mcp_rpc_recv(proc, 3)
        assert "result" in call_resp_2
        lines_2 = [json.loads(l) for l in audit_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(lines_2) == 2
        row2 = lines_2[1]
        assert row2["seq"] == 2
        assert row2["turn_seq"] == 2
        assert row2["obs_consecutive_turns"] == 2
        assert row2["evo_shadow_hit"] is True
        assert row2["evo_shadow_cat"] == "correction"
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_mcp_chat_girlfriend_survives_bridge_exception(tmp_path: Path):
    """If shadow_bridge or audit write fails, chat_girlfriend must still return normally."""
    # Point turn_audit.jsonl to a directory so opening it for append raises IsADirectoryError
    (tmp_path / "data" / "turn_audit.jsonl").mkdir(parents=True, exist_ok=True)
    proc = _spawn_mcp_server(tmp_path)
    try:
        _mcp_rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "shadow-bridge-fault", "version": "1.0"},
                },
            },
        )
        _mcp_rpc_recv(proc, 1)
        _mcp_rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "chat_girlfriend",
                    "arguments": {
                        "user_message": "晚安",
                        "level": 1,
                        "interaction_type": "daily_chat",
                    },
                },
            },
        )
        resp = _mcp_rpc_recv(proc, 2)
        assert "result" in resp
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert "persona_prompt" in payload
        assert "error" not in payload
    finally:
        if proc.stdin:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
