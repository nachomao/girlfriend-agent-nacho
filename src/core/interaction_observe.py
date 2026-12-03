"""SoulFrame R4 Phase 1: behaviour observation ONLY (plan section 3).

Signals (a) return interval, (b) message length ratio, (c) quoting /
follow-up on her words, (e) consecutive interaction turns are written to
the manifest for observation and contamination monitoring. They must
NEVER settle affinity: this module has no settlement import and its
return value must never be passed to classify/settle/commit (enforced by
the dependency-audit test and by signature design).
"""
from __future__ import annotations

from datetime import datetime


def observe_interaction(
    *,
    now: datetime,
    prev_turn_at: datetime | None,
    user_msg_len: int,
    prev_reply_len: int,
    quotes_prev: bool,
    consecutive_turns: int,
) -> dict:
    interval_s = (
        (now - prev_turn_at).total_seconds()
        if prev_turn_at is not None else None
    )
    length_ratio = (
        (user_msg_len / prev_reply_len) if prev_reply_len > 0 else None
    )
    return {
        "obs_return_interval_s": interval_s,       # (a)
        "obs_length_ratio": length_ratio,          # (b)
        "obs_quotes_prev": bool(quotes_prev),      # (c) manifest only
        "obs_consecutive_turns": int(consecutive_turns),  # (e)
    }
