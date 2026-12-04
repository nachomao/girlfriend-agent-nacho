"""SoulFrame Phase 2 LayerJudge (shadow edition).

影子判定模块：纯函数、只算不写、零 IO、零外部依赖（仅 Python stdlib +
同包 `src.core.chat_service` 只读复用）。

红线护栏（与生产 chat_service 共享单一词表，严禁复制漂移）：
1. 关键词表：直接引用 `src.core.chat_service` 的各层触发词、退出词与新话题词表；
2. 等级门禁：严格遵守 `_LAYER_MIN_LEVEL`（tsundere>=1, control>=2, exclusive>=3,
   sister>=4, break>=6）与 `resolve_trusted_level`；
3. 破裂防误触：严格保留 `_BREAK_FALSE_POSITIVE_MARKERS` 否决逻辑，命中触发词但被
   防误触否决时，候选记 `explicit_hit=False` 并在 `matched_rules` 注明 `vetoed`。

与现行 `chat_service.resolve_active_layer` 的设计内差异：
- 旧版黏性采用固定轮数上限：`control`/`exclusive`/`tsundere` 3 轮、`sister` 4 轮、
  `break` 无限轮（仅靠退出词/新话题退出）。
- 新版黏性采用按轮指数衰减：`strength' = strength * 0.5 ** (1 / half_life_turns)`，
  当 `strength' < sticky_floor` 时过期退出（`reason="exit:expired"`）。
  默认 `half_life_turns=2.0`、`sticky_floor=0.35`（普通层约维持 3 轮，第 4 轮衰减至
  0.25 < 0.35 过期）；`break` 层同样走衰减，但使用更长半衰期
  `break_half_life_turns=6.0`（默认为 `half_life_turns * 3`，约维持 9 轮，第 10 轮
  衰减至 ~0.315 < 0.35 过期），并在判定记录的 `candidates`/`events` 中注明。
- 全程不读 relationship、不写任何状态文件；`now` 参数仅为后续回放预留，不依赖实际时钟。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.core import chat_service as _cs

LAYER_PRIORITY: tuple[str, ...] = (
    "break",
    "exclusive",
    "sister",
    "control",
    "tsundere",
)


def _layer_triggers_map() -> dict[str, tuple[str, ...]]:
    """Return live mapping to chat_service trigger tuples (single source of truth)."""
    return {
        "break": _cs._BREAK_TRIGGERS,
        "exclusive": _cs._EXCLUSIVE_TRIGGERS,
        "sister": _cs._SISTER_TRIGGERS,
        "control": _cs._CONTROL_TRIGGERS,
        "tsundere": _cs._TSUNDERE_TRIGGERS,
    }


def _find_matched_keywords(
    raw_lower: str,
    norm: str,
    keywords: tuple[str, ...],
) -> list[str]:
    """Return all matched keywords using chat_service's dual-path matching semantics."""
    return [kw for kw in keywords if (kw in raw_lower or kw in norm)]


@dataclass(frozen=True)
class StickyState:
    """Immutable sticky layer state carried across turns."""

    layer: str | None = None
    strength: float = 0.0
    turns: int = 0
    last_event: str | None = None


@dataclass(frozen=True)
class JudgeRecord:
    """Deterministic, auditable, replayable layer judgement record."""

    chosen: str | None
    candidates: tuple[dict[str, Any], ...]
    scores: dict[str, float]
    reason: str
    sticky_state: StickyState
    events: tuple[str, ...]


class LayerJudge:
    """Unified shadow layer judge with explicit priority and exponential sticky decay.

    Parameters
    ----------
    half_life_turns:
        Half-life (in turns) for standard layers (exclusive/sister/control/tsundere).
        Default 2.0.
    sticky_floor:
        Minimum post-decay strength required to retain stickiness. Default 0.35.
    break_half_life_turns:
        Half-life (in turns) for the `break` layer. Defaults to `half_life_turns * 3.0`
        (6.0 when `half_life_turns=2.0`).
    """

    def __init__(
        self,
        half_life_turns: float = 2.0,
        sticky_floor: float = 0.35,
        break_half_life_turns: float | None = None,
    ) -> None:
        if half_life_turns <= 0:
            raise ValueError("half_life_turns must be > 0")
        if not (0.0 <= sticky_floor <= 1.0):
            raise ValueError("sticky_floor must be in [0.0, 1.0]")
        resolved_break_hl = (
            float(break_half_life_turns)
            if break_half_life_turns is not None
            else float(half_life_turns) * 3.0
        )
        if resolved_break_hl <= 0:
            raise ValueError("break_half_life_turns must be > 0")

        self.half_life_turns: float = float(half_life_turns)
        self.sticky_floor: float = float(sticky_floor)
        self.break_half_life_turns: float = resolved_break_hl

    def judge(
        self,
        user_message: str,
        level: int,
        persona: Any,
        *,
        sticky: StickyState | None = None,
        now: Any = None,
    ) -> JudgeRecord:
        """Evaluate active layer for a single turn without any side effects."""
        _ = now  # Reserved for deterministic replay metadata; decay is turn-stepped.

        if persona is None or not getattr(persona, "layer_overrides", None):
            return JudgeRecord(
                chosen=None,
                candidates=(),
                scores={layer: 0.0 for layer in LAYER_PRIORITY},
                reason="no_layer_overrides",
                sticky_state=StickyState(),
                events=("no_layer_overrides",),
            )

        safe_level = _cs.resolve_trusted_level(level)
        msg = (user_message or "").strip()
        raw_lower = msg.lower()
        norm = _cs._normalize_for_match(msg)

        triggers_by_layer = _layer_triggers_map()
        candidates_list: list[dict[str, Any]] = []
        scores: dict[str, float] = {layer: 0.0 for layer in LAYER_PRIORITY}
        events: list[str] = []

        explicit_chosen: str | None = None
        any_gated_trigger = False
        break_vetoed = False

        # Step 1: Per-layer explicit candidate evaluation in strict priority order
        for layer in LAYER_PRIORITY:
            min_level = _cs._LAYER_MIN_LEVEL.get(layer, 99)
            gated_out = safe_level < min_level
            trigger_hits = _find_matched_keywords(raw_lower, norm, triggers_by_layer[layer])
            matched_rules: list[str] = [f"trigger:{kw}" for kw in trigger_hits]
            explicit_hit = False

            if trigger_hits:
                if layer == "break":
                    fp_hits = _find_matched_keywords(
                        raw_lower, norm, _cs._BREAK_FALSE_POSITIVE_MARKERS
                    )
                    if fp_hits:
                        break_vetoed = True
                        matched_rules.extend(f"vetoed:false_positive:{kw}" for kw in fp_hits)
                        events.append("break_vetoed")
                        if gated_out:
                            matched_rules.append(f"gated:level<{min_level}")
                    elif gated_out:
                        any_gated_trigger = True
                        matched_rules.append(f"gated:level<{min_level}")
                        events.append(f"gated:{layer}")
                    else:
                        explicit_hit = True
                else:
                    if gated_out:
                        any_gated_trigger = True
                        matched_rules.append(f"gated:level<{min_level}")
                        events.append(f"gated:{layer}")
                    else:
                        explicit_hit = True

            score = 1.0 if explicit_hit else 0.0
            scores[layer] = score
            if explicit_hit:
                events.append(f"explicit_hit:{layer}")
                if explicit_chosen is None:
                    explicit_chosen = layer

            candidates_list.append(
                {
                    "layer": layer,
                    "score": score,
                    "explicit_hit": explicit_hit,
                    "gated_out": gated_out,
                    "matched_rules": tuple(matched_rules),
                }
            )

        if explicit_chosen is not None:
            new_sticky = StickyState(
                layer=explicit_chosen,
                strength=1.0,
                turns=0,
                last_event=f"explicit_hit:{explicit_chosen}",
            )
            return JudgeRecord(
                chosen=explicit_chosen,
                candidates=tuple(candidates_list),
                scores=scores,
                reason=f"explicit:{explicit_chosen}",
                sticky_state=new_sticky,
                events=tuple(events),
            )

        # Step 2: No explicit hit -> evaluate sticky decay if previous sticky layer exists
        prev = ((sticky.layer if sticky is not None else None) or "").strip().lower()
        if prev in _cs.STICKY_MAX_TURNS:
            prev_min_level = _cs._LAYER_MIN_LEVEL.get(prev, 99)
            if safe_level < prev_min_level:
                events.append("gated:sticky_level")
                return JudgeRecord(
                    chosen=None,
                    candidates=tuple(candidates_list),
                    scores=scores,
                    reason="gated:level",
                    sticky_state=StickyState(
                        layer=None,
                        strength=0.0,
                        turns=0,
                        last_event="gated:level",
                    ),
                    events=tuple(events),
                )

            # Event exits take precedence over decay
            if prev == "break" and _cs._matches_any(raw_lower, norm, _cs._BREAK_EXIT_MARKERS):
                events.append("break_exit")
                return JudgeRecord(
                    chosen=None,
                    candidates=tuple(candidates_list),
                    scores=scores,
                    reason="exit:break_exit",
                    sticky_state=StickyState(
                        layer=None,
                        strength=0.0,
                        turns=0,
                        last_event="break_exit",
                    ),
                    events=tuple(events),
                )

            if _cs._is_new_topic_message(msg, raw_lower, norm):
                events.append("new_topic")
                return JudgeRecord(
                    chosen=None,
                    candidates=tuple(candidates_list),
                    scores=scores,
                    reason="exit:new_topic",
                    sticky_state=StickyState(
                        layer=None,
                        strength=0.0,
                        turns=0,
                        last_event="new_topic",
                    ),
                    events=tuple(events),
                )

            # One-step exponential decay
            hl = self.break_half_life_turns if prev == "break" else self.half_life_turns
            cur_strength = max(0.0, float(sticky.strength)) if sticky is not None else 0.0
            cur_turns = max(0, int(sticky.turns)) if sticky is not None else 0
            next_strength = cur_strength * (0.5 ** (1.0 / hl))

            if next_strength < self.sticky_floor:
                events.append("sticky_expired")
                if prev == "break":
                    events.append(f"break_half_life:{hl}")
                for cand in candidates_list:
                    if cand["layer"] == prev:
                        cand["matched_rules"] = cand["matched_rules"] + (
                            f"sticky_expired:strength={next_strength:.4f}<{self.sticky_floor}",
                            f"half_life:{hl}",
                        )
                        break
                return JudgeRecord(
                    chosen=None,
                    candidates=tuple(candidates_list),
                    scores=scores,
                    reason="exit:expired",
                    sticky_state=StickyState(
                        layer=None,
                        strength=0.0,
                        turns=0,
                        last_event="sticky_expired",
                    ),
                    events=tuple(events),
                )

            scores[prev] = next_strength
            events.append("sticky_rehit")
            if prev == "break":
                events.append(f"break_half_life:{hl}")
            for cand in candidates_list:
                if cand["layer"] == prev:
                    cand["score"] = next_strength
                    cand["matched_rules"] = cand["matched_rules"] + (
                        f"sticky_decay:{prev}:half_life={hl}",
                    )
                    break

            new_sticky = StickyState(
                layer=prev,
                strength=next_strength,
                turns=cur_turns + 1,
                last_event="sticky_rehit",
            )
            return JudgeRecord(
                chosen=prev,
                candidates=tuple(candidates_list),
                scores=scores,
                reason=f"sticky_decay:{prev}",
                sticky_state=new_sticky,
                events=tuple(events),
            )

        # Step 3: Baseline fallback (no explicit hit and no active sticky layer)
        if any_gated_trigger:
            reason = "gated:level"
        elif break_vetoed:
            reason = "vetoed:break_false_positive"
        else:
            reason = "baseline"

        return JudgeRecord(
            chosen=None,
            candidates=tuple(candidates_list),
            scores=scores,
            reason=reason,
            sticky_state=StickyState(),
            events=tuple(events),
        )
