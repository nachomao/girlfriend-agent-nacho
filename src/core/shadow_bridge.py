"""Shadow accounting bridge for MCP turns.

Mirrors the three read/compute/shadow-write stages from ``grokbot/gf_turn.py``
(R4 observation + explicit classifier, prob-affinity shadow, and Phase 3
shadow evolution) so that ``src/mcp_server.py`` produces isomorphic shadow
state/ledger files and ``turn_audit.jsonl`` records without ever mutating
formal persona, relationship, or soul state.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from src.core.settlement import (
        Policy as _R4Policy,
        LongTermSnapshot as _R4Snapshot,
        classify_explicit_input as _r4_classify,
        settle_affinity as _r4_settle,
    )
    from src.core.interaction_observe import observe_interaction as _r4_observe
except Exception:  # R4 modules are additive only; absence must never break a turn
    _R4Policy = None

try:
    from src.core.prob_settlement import (
        ClassifierInput as _ProbInput,
        State as _ProbState,
        extract_features as _prob_features,
        settle as _prob_settle,
        handle_safety_short_circuit as _prob_safety,
        register_termination as _prob_register_termination,
    )
    from src.core.prob_ledger import (
        LedgerView as _ProbLedgerView,
        commit_event as _prob_commit,
        open_ledger as _prob_open_ledger,
    )
except Exception:  # prob-affinity shadow is additive only
    _ProbState = None

try:
    from src.core.evolution_shadow import evaluate_shadow_evolution as _eval_evo_shadow
except Exception:  # Phase 3 shadow evolution is additive only
    _eval_evo_shadow = None


def _default_r4_fields() -> dict[str, Any]:
    return {
        "obs_return_interval_s": None,
        "obs_length_ratio": None,
        "obs_quotes_prev": None,
        "obs_consecutive_turns": None,
        "r4_event_kind": None,
        "r4_rule_id": None,
        "r4_candidate_delta_milli": None,
    }


def _default_prob_fields() -> dict[str, Any]:
    return {
        "prob_kind": None,
        "prob_strength": None,
        "prob_rule_id": None,
        "prob_stage": None,
        "prob_candidate_delta_milli": None,
        "prob_multiplier": None,
        "prob_profile": "STANDARD",
        "prob_shadow_points_milli": None,
        "prob_source": None,
    }


def _default_evo_shadow_fields() -> dict[str, Any]:
    return {
        "evo_shadow_hit": False,
        "evo_shadow_cat": None,
        "evo_shadow_abstract_hash": None,
        "evo_shadow_deltas": {},
        "evo_shadow_gate_ok": None,
    }


def default_shadow_fields() -> dict[str, Any]:
    """Return the union of default R4, prob, and evo shadow audit fields."""
    return {
        **_default_r4_fields(),
        **_default_prob_fields(),
        **_default_evo_shadow_fields(),
    }


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def record_shadow_turn(
    data_root: str | Path,
    *,
    user_message: str,
    level: int,
    persona: Any,
    relationship: Any,
    seq: int,
    turn_now: datetime,
    now_iso: str,
    active_layer: str | None = None,
    prev_reply: str | None = None,
    irr_tier: int | None = None,
    irr_events: list[str] | None = None,
    irr_shadow: float | None = None,
    hmac_key_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run R4 observation, prob-affinity shadow, and shadow evolution.

    Writes ONLY shadow state/ledger/log files under ``data_root`` (identical
    paths and formats to ``grokbot/gf_turn.py``). Never mutates formal
    persona, relationship, or soul state. Any exception is swallowed and
    falls back to the exact default field values used by ``gf_turn.py``.
    """
    r4_fields = _default_r4_fields()
    prob_fields = _default_prob_fields()
    evo_shadow_fields = _default_evo_shadow_fields()

    try:
        root = Path(data_root)
        root.mkdir(parents=True, exist_ok=True)
        now_utc = _ensure_utc(turn_now)
        msg = str(user_message)
        lv = int(level)
        seq_i = int(seq)
        eff_layer = active_layer or getattr(relationship, "active_layer", None) or "baseline"
    except Exception:
        return {**r4_fields, **prob_fields, **evo_shadow_fields}

    # ── 1. R4 phases 1-2 shadow: observation manifest + explicit classifier ──
    if _R4Policy is not None:
        try:
            last_turn_path = root / "last_turn.json"
            obs_state_path = root / "interaction_observe.json"

            lt_ts: datetime | None = None
            if last_turn_path.is_file():
                try:
                    _lt = json.loads(last_turn_path.read_text(encoding="utf-8"))
                    lt_ts = _parse_iso_ts(_lt.get("ts"))
                except Exception:
                    lt_ts = None

            obs_state: dict[str, Any] = {}
            if obs_state_path.is_file():
                try:
                    obs_state = json.loads(obs_state_path.read_text(encoding="utf-8"))
                except Exception:
                    obs_state = {}
            obs_ts = _parse_iso_ts(obs_state.get("last_ts"))

            if lt_ts is not None and obs_ts is not None:
                prev_ts = max(lt_ts, obs_ts)
            else:
                prev_ts = lt_ts if lt_ts is not None else obs_ts

            interval_s = (now_utc - prev_ts).total_seconds() if prev_ts is not None else None
            consecutive = (
                int(obs_state.get("consecutive_turns", 0)) + 1
                if (interval_s is not None and interval_s <= 1800)
                else 1
            )
            quotes_prev = False
            if prev_reply and len(prev_reply) >= 4:
                quotes_prev = any(
                    prev_reply[i:i + 4] in msg for i in range(0, len(prev_reply) - 3)
                )

            r4_fields.update(
                _r4_observe(
                    now=now_utc,
                    prev_turn_at=prev_ts,
                    user_msg_len=len(msg),
                    prev_reply_len=len(prev_reply or ""),
                    quotes_prev=quotes_prev,
                    consecutive_turns=consecutive,
                )
            )
            obs_state_path.write_text(
                json.dumps({"last_ts": now_iso, "consecutive_turns": consecutive}, ensure_ascii=False),
                encoding="utf-8",
            )

            _policy = _R4Policy()
            _ev = _r4_classify(msg, _policy)
            _snap = _R4Snapshot(
                intimacy_milli=int(relationship.intimacy_points) * 1000,
                level=lv,
                daily_extended_gained_milli=0,
                daily_date=now_utc.strftime("%Y-%m-%d"),
            )
            _dec = _r4_settle(_ev, _snap, 0, now_utc, _policy)
            r4_fields.update(
                {
                    "r4_event_kind": _dec.event_kind,
                    "r4_rule_id": _dec.rule_id,
                    "r4_candidate_delta_milli": _dec.applied_delta_milli,
                }
            )
        except Exception:
            r4_fields = _default_r4_fields()

    # ── 2. Prob-affinity shadow (STANDARD profile, locked) ──
    if _ProbState is not None:
        _conn = None
        try:
            _key_path = (
                Path(hmac_key_path)
                if hmac_key_path is not None
                else (root.parent / "config" / "prob_hmac.key")
            )
            _key = bytes.fromhex(_key_path.read_text(encoding="utf-8").strip())
            _pstate_path = root / "prob_shadow_state.json"
            if _pstate_path.is_file():
                _ps = json.loads(_pstate_path.read_text(encoding="utf-8"))
            else:
                _ps = {
                    "mechanism_points_milli": int(relationship.intimacy_points) * 1000,
                    "owner_offset_milli": 0,
                    "day_key": 0,
                    "latched_stage": 0,
                    "daily_gained_milli": 0,
                    "interaction_enabled": True,
                    "latched_valve": 0,
                    "profile_locked": True,
                    "last_day_key": 0,
                    "termination_count": 0,
                }

            _conn = _prob_open_ledger(str(root / "prob_shadow_ledger.db"))
            _feats = _prob_features(msg)
            _stage = (
                0
                if _ps["mechanism_points_milli"] < 50000
                else (1 if _ps["mechanism_points_milli"] < 80000 else 2)
            )
            _st = _ProbState(
                mechanism_points_milli=int(_ps["mechanism_points_milli"]),
                owner_offset_milli=int(_ps.get("owner_offset_milli", 0)),
                day_key=int(_ps.get("day_key", 0)),
                latched_stage=int(_ps.get("latched_stage", 0)),
                daily_gained_milli=int(_ps.get("daily_gained_milli", 0)),
                interaction_enabled=bool(_ps.get("interaction_enabled", True)),
                latched_valve=int(_ps.get("latched_valve", 0)),
                profile_locked=True,
                last_day_key=int(_ps.get("last_day_key", 0)),
                termination_count=int(_ps.get("termination_count", 0)),
            )
            _ci = _ProbInput(
                event_semantic_features=_feats,
                stage_index=_stage,
                daily_quota_used=int(_ps.get("daily_gained_milli", 0)),
            )
            _msg_hash_full = hashlib.sha256(msg.strip().encode("utf-8")).hexdigest()
            _dec_p = _prob_settle(
                _ci,
                _st,
                _ProbLedgerView(_conn),
                now_utc,
                "STANDARD",
                _key,
                "primary",
                seq_i,
                _msg_hash_full,
                "prob-1",
            )
            if _feats.get("kind") == "self_harm":
                try:
                    _prob_safety(_conn, "primary", now_iso)
                except Exception:
                    pass
            if _feats.get("kind") in {"rejection", "terminate"}:
                _prob_register_termination(_st, lv, lambda *a: None)
                if not _st.interaction_enabled:
                    try:
                        _ctrl_path = root / "control.json"
                        _ctrl = (
                            json.loads(_ctrl_path.read_text(encoding="utf-8"))
                            if _ctrl_path.is_file()
                            else {}
                        )
                        _ctrl["interaction_enabled"] = False
                        _ctrl["updated_at"] = now_iso
                        _ctrl_src = str(_ctrl.get("source", ""))
                        if "+cr10-gate" not in _ctrl_src:
                            _ctrl["source"] = (
                                f"{_ctrl_src}+cr10-gate" if _ctrl_src else "+cr10-gate"
                            )
                        _ctrl_path.write_text(
                            json.dumps(_ctrl, ensure_ascii=False), encoding="utf-8"
                        )
                    except Exception:
                        pass

            _ekey = hmac.new(
                _key,
                f"prob|primary|prob-1|{seq_i}|{_msg_hash_full}|0".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            _event_kind = "base" if _dec_p.source == "base" else _feats.get("kind", "unknown")
            _prob_commit(
                _conn,
                _ekey,
                "primary",
                seq_i,
                _msg_hash_full,
                "prob-1",
                "STANDARD",
                _event_kind,
                _feats.get("rule_id"),
                int(_dec_p.applied),
                int(_dec_p.applied),
                int(_dec_p.multiplier),
                int(_st.mechanism_points_milli),
                int(_st.mechanism_points_milli) + int(_dec_p.applied),
                int(_st.day_key),
                now_iso,
            )
            _ps.update(
                {
                    "mechanism_points_milli": int(_st.mechanism_points_milli) + int(_dec_p.applied),
                    "day_key": int(_st.day_key),
                    "latched_stage": int(_st.latched_stage),
                    "daily_gained_milli": int(_st.daily_gained_milli) + int(_dec_p.applied),
                    "latched_valve": int(_st.latched_valve),
                    "last_day_key": int(_st.last_day_key),
                    "profile_locked": True,
                    "termination_count": int(_st.termination_count),
                    "interaction_enabled": bool(_st.interaction_enabled),
                }
            )
            _pstate_path.write_text(json.dumps(_ps, ensure_ascii=False), encoding="utf-8")

            prob_fields.update(
                {
                    "prob_kind": _feats.get("kind"),
                    "prob_strength": _feats.get("strength"),
                    "prob_rule_id": _feats.get("rule_id"),
                    "prob_stage": int(_dec_p.stage),
                    "prob_candidate_delta_milli": int(_dec_p.applied),
                    "prob_multiplier": int(_dec_p.multiplier),
                    "prob_shadow_points_milli": int(_ps["mechanism_points_milli"]),
                    "prob_source": _dec_p.source,
                }
            )
        except Exception:
            prob_fields = _default_prob_fields()
        finally:
            if _conn is not None:
                try:
                    _conn.close()
                except Exception:
                    pass

    # ── 3. Phase 3 Step 2 shadow evolution ──
    if _eval_evo_shadow is not None:
        try:
            _evo_state_path = root / "evolution_shadow.json"
            _evo_state: dict[str, Any] = {}
            if _evo_state_path.is_file():
                try:
                    _evo_state = json.loads(_evo_state_path.read_text(encoding="utf-8"))
                except Exception:
                    _evo_state = {}
            _evo_turn_in = {
                "turn_seq": seq_i,
                "user_msg": msg,
                "prev_reply": prev_reply,
                "active_layer": eff_layer,
                "level": lv,
                "msg_hash": hashlib.sha256(msg.strip().encode("utf-8")).hexdigest()[:12],
                "prev_hash": (
                    hashlib.sha256(prev_reply.strip().encode("utf-8")).hexdigest()[:12]
                    if prev_reply
                    else None
                ),
                "irr_tier": irr_tier,
                "irr_events": list(irr_events) if irr_events else [],
                "irr_shadow": irr_shadow,
            }
            _new_evo_state, _evo_prop = _eval_evo_shadow(_evo_state, _evo_turn_in, now_utc)
            _evo_state_path.write_text(
                json.dumps(_new_evo_state, ensure_ascii=False), encoding="utf-8"
            )
            if _evo_prop is not None:
                _evo_log_dir = root / "evolution_shadow_log"
                _evo_log_dir.mkdir(parents=True, exist_ok=True)
                _ts_tag = now_utc.strftime("%Y%m%d_%H%M%S_%f")
                _evo_log_path = _evo_log_dir / f"shadow_evo_{_ts_tag}.json"
                if _evo_log_path.exists():
                    _evo_log_path = _evo_log_dir / f"shadow_evo_{_ts_tag}_{seq_i}.json"
                _evo_payload = dict(_evo_prop)
                _evo_payload["internalized"] = False
                _evo_payload["trial_result"] = "shadow_only"
                _evo_log_path.write_text(
                    json.dumps(_evo_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                evo_shadow_fields = {
                    "evo_shadow_hit": True,
                    "evo_shadow_cat": _evo_prop.get("category"),
                    "evo_shadow_abstract_hash": _evo_prop.get("abstract_hash"),
                    "evo_shadow_deltas": _evo_prop.get("deltas") or {},
                    "evo_shadow_gate_ok": bool(_evo_prop.get("gate_ok")),
                }
        except Exception:
            evo_shadow_fields = _default_evo_shadow_fields()

    return {**r4_fields, **prob_fields, **evo_shadow_fields}


def build_turn_audit_record(
    *,
    seq: int,
    now_iso: str,
    user_message: str,
    level: int,
    relationship: Any,
    active_layer: str,
    shadow_fields: dict[str, Any],
    prev_reply: str | None = None,
) -> dict[str, Any]:
    """Assemble a ``turn_audit.jsonl`` row isomorphic to ``grokbot/gf_turn.py``."""
    return {
        "seq": int(seq),
        "turn_seq": int(seq),
        "ts": now_iso,
        "level": int(level),
        "intimacy": relationship.intimacy_points,
        "daily_intimacy": relationship.daily_intimacy_gained,
        "active_layer": active_layer,
        "prev_recorded": prev_reply is not None,
        "prev_status": "recorded" if prev_reply is not None else "missing",
        "prev_len": len(prev_reply) if prev_reply else 0,
        "prev_hash": (
            hashlib.sha256(prev_reply.strip().encode("utf-8")).hexdigest()[:12]
            if prev_reply
            else None
        ),
        "msg_hash": hashlib.sha256(user_message.strip().encode("utf-8")).hexdigest()[:12],
        "reply_records_len": len(getattr(relationship, "recent_reply_records", []) or []),
        "msg_preview": user_message[:40],
        "irr_shadow": None,
        "irr_shadow_5m": None,
        "irr_tier": None,
        "irr_narrative_id": None,
        "irr_events": [],
        "irr_variant_index": None,
        **shadow_fields,
    }
