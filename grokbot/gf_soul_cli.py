#!/usr/bin/env python3
"""In-process & daemon CLI for running girlfriend-agent + Agent Soul on xAI Grok Bot.

Designed specifically for xAI Grok Bot's persistent cloud Linux VM:
- Runs directly against ~/.girlfriend-agent/ (or $GIRLFRIEND_AGENT_DATA) with <200ms startup,
  zero zombie daemons, and SQLite WAL + Git persistence across VM sleep/wake cycles.
- Supports BOTH Mode A (zero extra API key: Grok Bot Routines call prepare -> commit)
  and Mode B (optional SOUL_LLM_API_KEY + `daemon` or `planner step`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

# Ensure repo root is importable regardless of cwd
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.core.chat_service import ChatService
from src.core.config import Config
from src.core.episodic_builder import EpisodicBuilder
from src.core.evolve import EvolveEngine
from src.core.git_manager import GitManager
from src.core.graph_memory import GraphMemoryEngine
from src.core.memory import MemoryEngine
from src.core.models import ChatRequest, SessionMemory
from src.core.persona import PersonaEngine
from src.core.relationship_store import SharedRelationshipError
from src.core.soul import SoulEngine, SoulStore
from src.core.state_manager import StateManager


def _build_runtime(data_dir: str | None = None) -> dict[str, Any]:
    config = Config(data_dir=data_dir)
    config.ensure_dirs()

    git_mgr = GitManager(data_dir=config.data_dir)
    state_mgr = StateManager(config)
    with state_mgr.relationship_store.guard():
        git_mgr.init_repo()
        persona = state_mgr.load_or_init_persona()
    relationship = state_mgr.load_or_init_relationship()

    persona_engine = PersonaEngine(config)
    memory_engine = MemoryEngine(config)
    evolve_engine = EvolveEngine(config, git_mgr)
    graph_engine = GraphMemoryEngine(config)
    episodic_builder = EpisodicBuilder(config, graph_engine)
    soul_engine = SoulEngine(
        config,
        memory_engine=memory_engine,
        evolve_engine=evolve_engine,
        graph_engine=graph_engine,
        git_manager=git_mgr,
    )

    return {
        "config": config,
        "git_manager": git_mgr,
        "state_manager": state_mgr,
        "persona": persona,
        "relationship": relationship,
        "persona_engine": persona_engine,
        "memory_engine": memory_engine,
        "evolve_engine": evolve_engine,
        "graph_engine": graph_engine,
        "episodic_builder": episodic_builder,
        "soul_engine": soul_engine,
    }


def _print_output(data: Any, as_json: bool) -> None:
    if as_json or isinstance(data, (dict, list)):
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(str(data))


def cmd_init(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    persona = rt["persona_engine"].apply_template(args.template)
    rt["state_manager"].save_persona(persona)

    rel = rt["relationship"]
    if args.nickname:
        rel = rt["state_manager"].update_relationship(
            lambda current: current.model_copy(update={"nickname": args.nickname}),
        )

    soul = rt["soul_engine"]
    patch_model = soul.store.get_self_model().model_dump()
    if args.summary:
        patch_model["summary"] = args.summary
    if args.strategy:
        patch_model["strategy"] = args.strategy
    soul.store.upsert_state({"self_model": patch_model})
    rt["git_manager"].commit(f"init girlfriend-soul: template={args.template}")

    _print_output(
        {
            "ok": True,
            "data_dir": rt["config"].data_dir,
            "template": args.template,
            "nickname": rel.nickname,
            "self_model": soul.store.get_self_model().model_dump(),
        },
        True,
    )


def cmd_chat(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    chat_service = ChatService(
        persona_engine=rt["persona_engine"],
        memory_engine=rt["memory_engine"],
        evolve_engine=rt["evolve_engine"],
        graph_engine=rt["graph_engine"],
        soul_engine=rt["soul_engine"],
    )
    req = ChatRequest(
        user_message=args.message,
        level=args.level,
        interaction_type=args.type,
        last_assistant_reply=args.last_reply,
        last_reply_layer=args.last_layer,
    )
    rel = rt["state_manager"].update_relationship(
        lambda current: chat_service.mutate_state(req, rt["persona"], current, record_presence=False),
        source="maintenance_cli",
    )
    chat_service.soul_engine.record_user_interaction()
    ctx = chat_service.build_context(req, rt["persona"], rel)

    # Optionally save short-term session summary so patterns & care_plan stay fresh
    if args.topics or args.emotion:
        topics = [t.strip() for t in (args.topics or "").split(",") if t.strip()]
        sess = SessionMemory(
            conversation_id=f"conv_{uuid.uuid4().hex[:10]}",
            topics=topics,
            emotion_summary=args.emotion or "",
            interaction_type=args.type,
            intimacy_gained=Config.INTIMACY_PER_TYPE.get(args.type, 1),
        )
        rt["memory_engine"].save_session(sess)

    payload = {
        "persona_prompt": ctx["full_prompt"],
        "memory_fragments": ctx["memory_ctx"].get("memory_fragments", []),
        "relationship_summary": ctx["rel_summary"],
        "de_ai_instructions": ctx["de_ai_instructions"],
        "graph_context": ctx["memory_ctx"].get("graph_context", ""),
        "emotion_trend": ctx["memory_ctx"].get("emotion_trend", {}),
        "soul_context": ctx["memory_ctx"].get("soul_context", {}),
        "active_layer": ctx["memory_ctx"].get("active_layer", "baseline"),
        "trusted_level": rel.current_level,
    }
    if args.json:
        _print_output(payload, True)
        return

    print("=== 人格与灵魂上下文 ===")
    print(payload["persona_prompt"])
    if payload["memory_fragments"]:
        print("\n=== 相关记忆 ===")
        for m in payload["memory_fragments"]:
            print(f"- {m}")
    if payload["graph_context"]:
        print("\n=== 情景图谱关联 ===")
        print(payload["graph_context"])
    print(f"\n=== 关系状态 ===\n{payload['relationship_summary']}")
    if payload["de_ai_instructions"]:
        print(f"\n=== 去AI味指令 ===\n{payload['de_ai_instructions']}")


def cmd_remember(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    chunk_id = rt["memory_engine"].store_memory(args.content, args.type)
    fact = rt["soul_engine"].store.store_semantic_fact(
        subject=args.subject,
        key_name=args.key or args.type,
        value_text=args.content,
        confidence=args.confidence,
        objectivity=args.objectivity,
        source_kind="grokbot_chat",
    )

    graph_info: dict[str, Any] = {}
    if args.entity:
        nid = rt["episodic_builder"].add_entity(args.entity, args.entity_type)
        graph_info["entity_id"] = nid
        if args.relation_to:
            rt["episodic_builder"].add_entity(args.relation_to, "topic")
            rt["episodic_builder"].add_relation(args.entity, args.relation_to, args.relation_type)
            graph_info["relation"] = f"{args.entity} --{args.relation_type}--> {args.relation_to}"
        rt["graph_engine"].save_graph()

    if args.open_loop:
        rt["soul_engine"].store.add_episodic_record(
            summary=f"Chat open loop: {args.open_loop}",
            kind="host",
            open_loops=[args.open_loop],
            importance=0.8,
        )

    _print_output(
        {"ok": True, "chunk_id": chunk_id, "fact_id": fact.id, "graph": graph_info, "open_loop": args.open_loop or None},
        True,
    )


def cmd_correct(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    res = rt["soul_engine"].self_cognition.record_user_correction(
        previous_assumption=args.old,
        corrected_truth=args.new,
        subject=args.subject,
        key_name=args.key,
        detail=args.detail or "",
    )
    _print_output(res, True)



# ---------------------------------------------------------------------------
# Proactive outreach gate (SoulFrame, decided 2026-12-01)
# Rules: Lv2+ only (Lv2 = strongest loops only, Lv3+ also ordinary loops);
# 09:00-22:30 Asia/Shanghai; >=8h cooldown; daily cap 1 (Lv5+: 2);
# a loop may be followed at most once; a user mute phrase silences 14 days.
# ---------------------------------------------------------------------------
_OUTREACH_TZ = ZoneInfo("Asia/Shanghai")
_OUTREACH_MUTE_PHRASES = ("别发了", "别再发了", "不要再发", "别主动找我", "不要主动联系", "停止主动")
_OUTREACH_STRONG_IMPORTANCE = 0.7


def _outreach_data_dir(args: argparse.Namespace) -> Path:
    raw = args.data_dir or os.environ.get("GIRLFRIEND_AGENT_DATA") or "~/.girlfriend-agent"
    return Path(raw).expanduser()


def _outreach_state_path(data_dir: Path) -> Path:
    return data_dir / "outreach_state.json"


def _outreach_load_state(data_dir: Path) -> dict[str, Any]:
    try:
        return json.loads(_outreach_state_path(data_dir).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _outreach_save_state(data_dir: Path, state: dict[str, Any]) -> None:
    _outreach_state_path(data_dir).write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _outreach_loop_key(text: str) -> str:
    return text.strip().lower()[:80]


def _outreach_muted_until(data_dir: Path, now: datetime) -> datetime | None:
    sess_dir = data_dir / "data" / "session_memory"
    latest: float | None = None
    try:
        files = sorted(sess_dir.glob("turn_*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    except Exception:
        return None
    for f in files[:60]:
        try:
            mt = f.stat().st_mtime
        except Exception:
            continue
        if now.timestamp() - mt > 14 * 86400:
            break
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if any(ph in text for ph in _OUTREACH_MUTE_PHRASES):
            latest = mt
            break
    if latest is None:
        return None
    return datetime.fromtimestamp(latest, tz=timezone.utc) + timedelta(days=14)


def _compute_outreach(rt: dict[str, Any], args: argparse.Namespace, res: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(_OUTREACH_TZ)
    out: dict[str, Any] = {"allowed": False, "reason": "", "candidates": []}
    if not res.get("ready") or res.get("forced_action"):
        out["reason"] = "planner-not-ready"
        return out
    data_dir = _outreach_data_dir(args)
    # relationship level
    level = 0
    try:
        level = rt["state_manager"].load_relationship().current_level
    except Exception:
        if rt["state_manager"].relationship_store.enabled:
            raise
    out["level"] = level
    if level < 2:
        out["reason"] = "level-too-low"
        return out
    # time window 09:00-22:30
    minutes = now.hour * 60 + now.minute
    if minutes < 9 * 60 or minutes >= 22 * 60 + 30:
        out["reason"] = "outside-window"
        return out
    state = _outreach_load_state(data_dir)
    # mute
    muted_until = _outreach_muted_until(data_dir, now)
    stored_mute = state.get("muted_until")
    if stored_mute:
        try:
            su = datetime.fromisoformat(str(stored_mute))
            if muted_until is None or su > muted_until:
                muted_until = su
        except Exception:
            pass
    if muted_until is not None and now.astimezone(timezone.utc) < muted_until:
        out["reason"] = "muted"
        out["muted_until"] = muted_until.isoformat()
        return out
    # cooldown 8h
    last_sent = state.get("last_sent_at")
    if last_sent:
        try:
            ls = datetime.fromisoformat(str(last_sent))
            if (now - ls).total_seconds() < 8 * 3600:
                out["reason"] = "cooldown"
                return out
        except Exception:
            pass
    # daily cap
    cap = 2 if level >= 5 else 1
    sent_today = int((state.get("sent") or {}).get(now.strftime("%Y-%m-%d"), 0))
    if sent_today >= cap:
        out["reason"] = "daily-cap"
        return out
    # candidates from episodic open loops
    followed = {_outreach_loop_key(str(k)) for k in state.get("followed_keys", [])}
    try:
        store = rt["soul_engine"].planner.store
        records = store.list_episodic_records(limit=30)
        try:
            resolved = {str(k) for k in store.get_runtime_state().planner_progress.resolved_loop_keys}
        except Exception:
            resolved = set()
    except Exception:
        records, resolved = [], set()
    meta: dict[str, dict[str, Any]] = {}
    for r in records:
        try:
            created = datetime.fromisoformat(str(r.get("created_at")))
        except Exception:
            continue
        imp = float(r.get("importance") or 0.0)
        for item in r.get("open_loops") or []:
            text = str(item).strip()
            if not text:
                continue
            key = _outreach_loop_key(text)
            cur = meta.get(key)
            if cur is None:
                meta[key] = {"key": key, "summary": text, "created": created, "importance": imp}
            else:
                cur["importance"] = max(cur["importance"], imp)
                if created > cur["created"]:
                    cur["created"] = created
    cands: list[dict[str, Any]] = []
    for key, m in meta.items():
        if key in resolved or key in followed:
            continue
        strength = "strong" if m["importance"] >= _OUTREACH_STRONG_IMPORTANCE else "ordinary"
        age_h = (now.astimezone(timezone.utc) - m["created"].astimezone(timezone.utc)).total_seconds() / 3600
        if strength == "strong" and age_h > 7 * 24:
            continue
        if strength == "ordinary" and age_h > 48:
            continue
        if level == 2 and strength != "strong":
            continue
        cands.append({"key": key, "summary": m["summary"], "strength": strength, "age_hours": round(age_h, 1)})
    cands.sort(key=lambda c: (0 if c["strength"] == "strong" else 1, c["age_hours"]))
    out["candidates"] = cands[:3]
    out["max_strength"] = "ordinary" if level >= 3 else "strong"
    if not cands:
        out["reason"] = "no-candidates"
        return out
    out["allowed"] = True
    out["reason"] = "ok"
    return out


def _record_outreach(args: argparse.Namespace) -> None:
    data_dir = _outreach_data_dir(args)
    state = _outreach_load_state(data_dir)
    now = datetime.now(_OUTREACH_TZ)
    state["last_sent_at"] = now.isoformat()
    sent = state.get("sent") or {}
    today = now.strftime("%Y-%m-%d")
    sent[today] = int(sent.get(today, 0)) + 1
    state["sent"] = {k: v for k, v in sent.items() if k >= (now - timedelta(days=7)).strftime("%Y-%m-%d")}
    hook = (args.hook or "").strip()
    if hook:
        followed = state.get("followed_keys", [])
        key = _outreach_loop_key(hook)
        if key not in followed:
            followed.append(key)
        state["followed_keys"] = followed[-200:]
    _outreach_save_state(data_dir, state)


def cmd_planner(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    planner = rt["soul_engine"].planner
    if args.subcmd == "prepare":
        res = planner.prepare_planner_turn(ignore_presence=args.ignore_presence)
        try:
            res["outreach"] = _compute_outreach(rt, args, res)
        except Exception as exc:  # gate must never break the planner
            res["outreach"] = {"allowed": False, "reason": f"gate-error:{exc}", "candidates": []}
        if not res["outreach"].get("allowed") and isinstance(res.get("allowed_actions"), list):
            res["allowed_actions"] = [a for a in res["allowed_actions"] if a != "outreach"]
    elif args.subcmd == "commit":
        plan = [p.strip() for p in (args.plan or "").split("|") if p.strip()]
        res = planner.commit_planner_turn(
            action=args.action,
            reason=args.reason,
            outcome=args.outcome,
            detail=args.detail or "",
            discovery=args.discovery or "",
            new_goal=args.new_goal or "",
            goal_plan=plan,
            planner_source="grokbot_routine",
        )
        if args.action.strip().lower() == "outreach" and res.get("ok", True):
            try:
                _record_outreach(args)
            except Exception:
                pass
    else:
        res = planner.run_planner_step(ignore_presence=args.ignore_presence)
    _print_output(res, True)


def cmd_reflect(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    sc = rt["soul_engine"].self_cognition
    if args.subcmd == "prepare":
        res = sc.prepare_introspection()
    elif args.subcmd == "commit":
        if args.json_input:
            payload = json.loads(args.json_input)
            res = sc.commit_revision(
                summary=payload.get("summary"),
                strategy=payload.get("strategy", ""),
                next_question=payload.get("next_question"),
                uncertainties=payload.get("uncertainties"),
                evidence_strength=payload.get("evidence_strength"),
                corrections=payload.get("corrections"),
                new_rules=payload.get("new_rules"),
                evidence_ids=payload.get("evidence_ids"),
                trigger_action="grokbot_routine_reflect",
            )
        else:
            uncertainties = [u.strip() for u in (args.uncertainties or "").split("|") if u.strip()] if args.uncertainties else None
            corrections = json.loads(args.corrections_json) if args.corrections_json else []
            new_rules = json.loads(args.rules_json) if args.rules_json else []
            ev_ids = [x.strip() for x in args.evidence_ids.split(",") if x.strip()] if args.evidence_ids else None
            res = sc.commit_revision(
                summary=args.summary,
                strategy=args.strategy,
                next_question=args.next_question,
                uncertainties=uncertainties,
                evidence_strength=args.evidence_strength,
                corrections=corrections,
                new_rules=new_rules,
                evidence_ids=ev_ids,
                trigger_action="grokbot_routine_reflect",
            )
    else:
        res = sc.run_introspect()
    _print_output(res, True)


def cmd_sleep(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    res = rt["soul_engine"].sleep_engine.run_sleep_cycle(min_age_hours=args.min_age_hours)
    _print_output(res, True)


def cmd_episode_archive(args: argparse.Namespace) -> None:
    db_path = Config(data_dir=args.data_dir).soul_db_path
    if not Path(db_path).is_file():
        raise SystemExit(f"Soul database not found: {db_path}")
    store = SoulStore(db_path)
    if args.subcmd == "restore":
        status = store.restore_episodic_record(args.record_id)
        _print_output({"id": args.record_id, "status": status}, True)
        if status == "not_found":
            raise SystemExit(1)
    else:
        try:
            records = store.list_archived_episodic_records(
                record_id=args.record_id, limit=args.limit, offset=args.offset,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        _print_output({"items": records}, True)


def cmd_evolve(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    sessions = rt["memory_engine"].load_recent_sessions(count=7)
    rel, log_entry = rt["state_manager"].run_evolution(rt["evolve_engine"], sessions)
    direction = rt["evolve_engine"].get_full_evolution_direction(rel)
    _print_output({"ok": True, "log": log_entry.model_dump(), "direction": direction}, True)


def cmd_work_queue(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    store = rt["soul_engine"].store
    if args.subcmd == "add":
        item = store.create_work_item(
            title=args.title,
            description=args.desc or "",
            source="user",
            priority=args.priority,
        )
        if not args.no_focus:
            plan = [p.strip() for p in (args.plan or "").split("|") if p.strip()]
            store.set_working_goal(args.title, plan=plan or ([args.desc] if args.desc else []))
        _print_output({"ok": True, "item": item.model_dump()}, True)
    else:
        items = store.list_work_items(limit=args.limit)
        _print_output({"stats": store.get_work_item_stats().model_dump(), "items": [i.model_dump() for i in items]}, True)


def cmd_simple_view(args: argparse.Namespace) -> None:
    rt = _build_runtime(args.data_dir)
    soul = rt["soul_engine"]
    if args.command == "status":
        rel = rt["relationship"]
        _print_output(
            {
                "relationship": rel.model_dump(),
                "soul": soul.get_status(),
            },
            True,
        )
    elif args.command == "context":
        ctx = soul.get_context(surface_discoveries=args.surface)
        if args.json:
            _print_output(ctx, True)
        else:
            print(ctx["context_prompt"])
    elif args.command == "diary":
        _print_output({"entries": [d.model_dump() for d in soul.store.list_diary_entries(limit=args.limit)]}, True)
    elif args.command == "revisions":
        _print_output(
            {
                "self_model": soul.store.get_self_model().model_dump(),
                "revisions": [r.model_dump() for r in soul.store.list_self_model_revisions(limit=args.limit)],
                "introspections": [i.model_dump() for i in soul.store.list_introspection_events(limit=args.limit)],
            },
            True,
        )
    elif args.command == "score":
        _print_output(soul.sleep_engine.compute_soul_score(window_hours=args.window_hours).model_dump(), True)
    elif args.command == "rollback":
        rt["git_manager"].checkout(args.commit_hash)
        _print_output({"ok": True, "rolled_back_to": args.commit_hash}, True)


def cmd_daemon(args: argparse.Namespace) -> None:
    if args.data_dir:
        os.environ["GIRLFRIEND_AGENT_DATA"] = args.data_dir
    os.environ["SOUL_PLANNER_AUTOSTART"] = "true"
    os.environ["SOUL_PLANNER_INTERVAL_S"] = str(args.interval)
    import uvicorn
    from src.engine_server import app

    uvicorn.run(app, host=args.host, port=args.port)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gf_soul_cli", description="Girlfriend Agent + Agent Soul CLI for xAI Grok Bot")
    p.add_argument("--data-dir", default=None, help="Override data directory (default: $GIRLFRIEND_AGENT_DATA or ~/.girlfriend-agent)")
    sub = p.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize persona template and self-model")
    p_init.add_argument("--template", default="gentle", choices=["default", "gentle", "tsundere", "lively", "intellectual", "little_sister", "custom_skeleton", "yandere_cold"])
    p_init.add_argument("--nickname", default="")
    p_init.add_argument("--summary", default="")
    p_init.add_argument("--strategy", default="")
    p_init.set_defaults(func=cmd_init)

    # chat
    p_chat = sub.add_parser("chat", help="Hydrate persona + soul context for a user message")
    p_chat.add_argument("message")
    p_chat.add_argument("--level", type=int, default=2, choices=[1, 2, 3])
    p_chat.add_argument("--type", default="daily_chat", choices=["daily_chat", "deep_conversation", "collaborative_task", "emotion_companion", "light_chat"])
    p_chat.add_argument("--topics", default="", help="Comma-separated topics for session memory")
    p_chat.add_argument("--emotion", default="", help="Brief user emotion summary")
    p_chat.add_argument("--json", action="store_true")
    p_chat.add_argument("--last-reply", default=None, help="Assistant's previous reply text (reply-record loop)")
    p_chat.add_argument("--last-layer", default=None, help="Active layer of the assistant's previous reply")
    p_chat.set_defaults(func=cmd_chat)

    # remember
    p_rem = sub.add_parser("remember", help="Store memory fragment, semantic fact, optional graph node and open loop")
    p_rem.add_argument("content")
    p_rem.add_argument("--type", default="fact", choices=["fact", "preference", "event", "emotion"])
    p_rem.add_argument("--subject", default="user")
    p_rem.add_argument("--key", default="")
    p_rem.add_argument("--objectivity", default="fact", choices=["fact", "belief", "observation"])
    p_rem.add_argument("--confidence", type=float, default=0.8)
    p_rem.add_argument("--entity", default="")
    p_rem.add_argument("--entity-type", default="topic", choices=["entity", "event", "topic", "emotion"])
    p_rem.add_argument("--relation-to", default="")
    p_rem.add_argument("--relation-type", default="related_to", choices=["caused", "related_to", "followed_by", "about", "felt_during"])
    p_rem.add_argument("--open-loop", default="")
    p_rem.set_defaults(func=cmd_remember)

    # correct
    p_corr = sub.add_parser("correct", help="Record an explicit user correction for self-cognition revision")
    p_corr.add_argument("--old", required=True, help="What was previously assumed/misunderstood")
    p_corr.add_argument("--new", required=True, help="Corrected truth stated by the user")
    p_corr.add_argument("--subject", default="user_preference")
    p_corr.add_argument("--key", default="correction")
    p_corr.add_argument("--detail", default="")
    p_corr.set_defaults(func=cmd_correct)

    # planner
    p_plan = sub.add_parser("planner", help="Background autonomous planning (prepare | commit | step)")
    psub = p_plan.add_subparsers(dest="subcmd", required=True)
    p_pp = psub.add_parser("prepare")
    p_pp.add_argument("--ignore-presence", action="store_true")
    p_pc = psub.add_parser("commit")
    p_pc.add_argument("--action", required=True)
    p_pc.add_argument("--reason", required=True)
    p_pc.add_argument("--outcome", default="success", choices=["success", "partial", "failed"])
    p_pc.add_argument("--detail", default="")
    p_pc.add_argument("--discovery", default="")
    p_pc.add_argument("--new-goal", default="")
    p_pc.add_argument("--plan", default="", help="Pipe-separated plan steps")
    p_pc.add_argument("--hook", default="", help="Open-loop summary text (outreach bookkeeping)")
    p_ps = psub.add_parser("step")
    p_ps.add_argument("--ignore-presence", action="store_true")
    p_plan.set_defaults(func=cmd_planner)

    # reflect
    p_ref = sub.add_parser("reflect", help="Evidence-gated self-cognition revision (prepare | commit | run)")
    rsub = p_ref.add_subparsers(dest="subcmd", required=True)
    rsub.add_parser("prepare")
    r_c = rsub.add_parser("commit")
    r_c.add_argument("--json-input", default="")
    r_c.add_argument("--summary", default=None)
    r_c.add_argument("--strategy", default="")
    r_c.add_argument("--next-question", default=None)
    r_c.add_argument("--uncertainties", default=None, help="Pipe-separated known unknowns")
    r_c.add_argument("--evidence-strength", default=None, choices=["thin", "moderate", "strong"])
    r_c.add_argument("--corrections-json", default="")
    r_c.add_argument("--rules-json", default="")
    r_c.add_argument("--evidence-ids", default="")
    rsub.add_parser("run")
    p_ref.set_defaults(func=cmd_reflect)

    # sleep
    p_slp = sub.add_parser("sleep", help="Run sleep consolidation cycle + decay + diary + SQS")
    p_slp.add_argument("--min-age-hours", type=float, default=24.0)
    p_slp.set_defaults(func=cmd_sleep)

    # Local episode archive maintenance
    p_archive = sub.add_parser("episode-archive", help="Inspect or restore archived episodes (requires --data-dir)")
    archive = p_archive.add_subparsers(dest="subcmd", required=True)
    p_arch_list = archive.add_parser("list", help="List archived episodes in the selected data directory")
    p_arch_list.add_argument("--id", dest="record_id")
    p_arch_list.add_argument("--limit", type=int, default=50)
    p_arch_list.add_argument("--offset", type=int, default=0)
    p_arch_restore = archive.add_parser("restore", help="Restore one archived episode by ID")
    p_arch_restore.add_argument("record_id")
    p_archive.set_defaults(func=cmd_episode_archive)

    # evolve
    p_evo = sub.add_parser("evolve", help="Run girlfriend-agent 7-chat personality evolution cycle")
    p_evo.set_defaults(func=cmd_evolve)

    # work-queue
    p_wq = sub.add_parser("work-queue", help="Manage autonomous work queue")
    wsub = p_wq.add_subparsers(dest="subcmd", required=True)
    w_l = wsub.add_parser("list")
    w_l.add_argument("--limit", type=int, default=20)
    w_a = wsub.add_parser("add")
    w_a.add_argument("--title", required=True)
    w_a.add_argument("--desc", default="")
    w_a.add_argument("--priority", type=int, default=2)
    w_a.add_argument("--plan", default="")
    w_a.add_argument("--no-focus", action="store_true")
    p_wq.set_defaults(func=cmd_work_queue)

    # views & rollback
    p_st = sub.add_parser("status", help="Inspect relationship & soul status")
    p_st.set_defaults(func=cmd_simple_view)

    p_ctx = sub.add_parser("context", help="Render compact soul context")
    p_ctx.add_argument("--surface", action="store_true")
    p_ctx.add_argument("--json", action="store_true")
    p_ctx.set_defaults(func=cmd_simple_view)

    p_dy = sub.add_parser("diary", help="List sleep diary entries")
    p_dy.add_argument("--limit", type=int, default=10)
    p_dy.set_defaults(func=cmd_simple_view)

    p_rv = sub.add_parser("revisions", help="List self-model revision history")
    p_rv.add_argument("--limit", type=int, default=10)
    p_rv.set_defaults(func=cmd_simple_view)

    p_sc = sub.add_parser("score", help="Compute 8-metric Soul Quality Score (SQS)")
    p_sc.add_argument("--window-hours", type=int, default=24)
    p_sc.set_defaults(func=cmd_simple_view)

    p_rb = sub.add_parser("rollback", help="Roll back persona & relationship state to git commit")
    p_rb.add_argument("commit_hash")
    p_rb.set_defaults(func=cmd_simple_view)

    # daemon
    p_dm = sub.add_parser("daemon", help="Run always-on FastAPI server + autonomous PlannerLoop")
    p_dm.add_argument("--host", default="127.0.0.1")
    p_dm.add_argument("--port", type=int, default=18012)
    p_dm.add_argument("--interval", type=int, default=600)
    p_dm.set_defaults(func=cmd_daemon)

    return p


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "episode-archive" and not args.data_dir:
        parser.error("episode-archive requires an explicit --data-dir")
    try:
        args.func(args)
    except SharedRelationshipError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
