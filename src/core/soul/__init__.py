"""Unified SoulEngine facade integrating agent-soul capabilities into girlfriend-agent."""

from __future__ import annotations

from typing import Any

from src.core.config import Config
from src.core.soul.brain import SoulBrain
from src.core.soul.context_builder import build_soul_context
from src.core.soul.planner import PlannerEngine, PlannerLoop
from src.core.soul.self_model import SelfCognitionEngine
from src.core.soul.sleep import SleepEngine
from src.core.soul.store import SoulStore
from src.core.soul.types import BrainConfig


class SoulEngine:
    """High-level coordinator uniting SQLite soul store, planner, self-cognition, sleep, and context."""

    def __init__(
        self,
        config: Config,
        *,
        memory_engine=None,
        evolve_engine=None,
        graph_engine=None,
        git_manager=None,
        brain_config: BrainConfig | None = None,
    ):
        self.config = config
        self.store = SoulStore(db_path=config.soul_db_path)
        self.brain = SoulBrain(self.store, config=brain_config)
        self.self_cognition = SelfCognitionEngine(
            store=self.store,
            brain=self.brain,
            memory_engine=memory_engine,
            evolve_engine=evolve_engine,
            git_manager=git_manager,
        )
        self.sleep_engine = SleepEngine(
            store=self.store,
            brain=self.brain,
            memory_engine=memory_engine,
            graph_engine=graph_engine,
        )
        self.planner = PlannerEngine(
            store=self.store,
            brain=self.brain,
            self_cognition=self.self_cognition,
            sleep_engine=self.sleep_engine,
            memory_engine=memory_engine,
            evolve_engine=evolve_engine,
            graph_engine=graph_engine,
        )

    def get_context(
        self, *, max_chars: int = 3200, surface_discoveries: bool = False, query: str | None = None,
    ) -> dict[str, Any]:
        return build_soul_context(
            self.store,
            max_chars=max_chars,
            surface_discoveries=surface_discoveries,
            query=query,
        )

    def get_status(self) -> dict[str, Any]:
        runtime = self.store.get_runtime_state()
        presence = self.store.get_user_presence_info()
        wq_stats = self.store.get_work_item_stats()
        discoveries = self.store.list_pending_discoveries(unsurfaced_only=True, limit=5)
        sqs = self.sleep_engine.compute_soul_score(window_hours=24)
        maturity = self.store.get_latest_maturity()
        return {
            "self_model": runtime.self_model.model_dump(),
            "affect": runtime.affect.model_dump(),
            "presence": runtime.presence.model_dump(),
            "user_presence": presence.model_dump(),
            "working_goal": (wg.model_dump() if (wg := self.store.get_working_goal()) else None),
            "work_queue_stats": wq_stats.model_dump(),
            "pending_discoveries": [d.model_dump() for d in discoveries],
            "pending_evolutions_count": len(self.store.list_evolutions(statuses=["pending", "approved"])),
            "procedural_rules_count": self.store.count_procedural_rules(),
            "semantic_facts_count": self.store.count_active_semantic_facts(),
            "maturity": maturity,
            "sqs": sqs.model_dump(),
            "brain": self.brain.get_cap_status(),
            "version": runtime.version,
            "updated_at": runtime.updated_at,
        }

    def record_user_interaction(self) -> None:
        self.store.record_user_interaction()

    def create_planner_loop(
        self,
        *,
        interval_s: float | None = None,
        disabled: bool | None = None,
        initial_delay_s: float = 5.0,
    ) -> PlannerLoop:
        return PlannerLoop(
            self.planner,
            interval_s=interval_s,
            disabled=disabled,
            initial_delay_s=initial_delay_s,
        )


__all__ = [
    "SoulEngine",
    "SoulStore",
    "SoulBrain",
    "SelfCognitionEngine",
    "SleepEngine",
    "PlannerEngine",
    "PlannerLoop",
    "build_soul_context",
]
