import json
import os
from collections.abc import Callable

from src.core.config import Config
from src.core.models import PersonaConfig, RelationshipState
from src.core.relationship_store import RelationshipStore


class StateManager:
    """Centralized state persistence and app.state synchronization.

    Relationship updates use a fresh SQLite snapshot once the directory has switched.
    Legacy snapshot saves are only supported before cutover.
    """

    def __init__(self, config: Config):
        self.config = config
        self.relationship_store = RelationshipStore(config)

    def save_persona(self, persona: PersonaConfig) -> None:
        os.makedirs(os.path.dirname(self.config.persona_config_path), exist_ok=True)
        with open(self.config.persona_config_path, "w", encoding="utf-8") as f:
            json.dump(persona.model_dump(), f, ensure_ascii=False, indent=2)

    def save_relationship(self, relationship: RelationshipState) -> None:
        with self.relationship_store.legacy_only(
            "Shared relationship updates require an atomic mutation of current SQLite state."
        ):
            self._save_legacy_relationship(relationship)

    def _save_legacy_relationship(self, relationship: RelationshipState) -> None:
        os.makedirs(os.path.dirname(self.config.relationship_config_path), exist_ok=True)
        with open(self.config.relationship_config_path, "w", encoding="utf-8") as f:
            json.dump(relationship.model_dump(), f, ensure_ascii=False, indent=2)

    def load_persona(self) -> PersonaConfig:
        """Load persona from disk.

        For reload scenarios only. If file missing, returns PersonaConfig() without persist.
        Use load_or_init_persona() for initialization (which self-heals on missing file).
        """
        path = self.config.persona_config_path
        if not os.path.isfile(path):
            return PersonaConfig()
        with open(path, encoding="utf-8") as f:
            return PersonaConfig(**json.load(f))

    def load_relationship(self) -> RelationshipState:
        """Load shared state, or return current legacy JSON or defaults before cutover."""
        if self.relationship_store.enabled:
            return self.relationship_store.load()
        return self._load_legacy_relationship()

    def _load_legacy_relationship(self) -> RelationshipState:
        try:
            with open(self.config.relationship_config_path, encoding="utf-8") as f:
                return RelationshipState(**json.load(f))
        except FileNotFoundError:
            return RelationshipState()

    def current_relationship(self, app) -> RelationshipState:
        if self.relationship_store.enabled:
            return self.relationship_store.load()
        return app.state.relationship

    def update_relationship(
        self,
        mutate: Callable[[RelationshipState], RelationshipState],
        *,
        source: str | None = None,
        legacy_state: RelationshipState | None = None,
    ) -> RelationshipState:
        with self.relationship_store.guard():
            if self.relationship_store.enabled:
                relationship, _ = self.relationship_store.update_locked(mutate, source=source)
                return relationship
            relationship = legacy_state if legacy_state is not None else self._load_legacy_relationship()
            relationship = mutate(relationship)
            self._save_legacy_relationship(relationship)
            return relationship

    def run_evolution(self, evolve_engine, sessions, *, shared=False, legacy_state=None):
        with self.relationship_store.guard():
            if shared or self.relationship_store.enabled:
                # Evolution currently adjusts persona files and logs using a relationship snapshot.
                relationship = self.relationship_store.load_locked()
                return evolve_engine.run_evolution_cycle(sessions, relationship)
            relationship = legacy_state if legacy_state is not None else self._load_legacy_relationship()
            relationship, log_entry = evolve_engine.run_evolution_cycle(sessions, relationship)
            self._save_legacy_relationship(relationship)
            return relationship, log_entry

    def reload_all(self, app) -> None:
        """Reload persona and relationship from disk and sync to app.state"""
        app.state.persona = self.load_persona()
        app.state.relationship = self.load_relationship()

    def persist_relationship(self, app) -> None:
        """Write current app.state.relationship to disk"""
        self.save_relationship(app.state.relationship)

    def load_or_init_persona(self) -> PersonaConfig:
        """Load persona from disk; if file missing, create default and persist (self-heal).

        For lifespan initialization. Guarantees file exists after call.
        """
        path = self.config.persona_config_path
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return PersonaConfig(**json.load(f))
        persona = PersonaConfig()
        self.save_persona(persona)
        return persona

    def load_or_init_relationship(self) -> RelationshipState:
        """Load current state, or create defaults for a directory still using legacy JSON."""
        with self.relationship_store.guard():
            if self.relationship_store.enabled:
                return self.relationship_store.load_locked()
            path = self.config.relationship_config_path
            if os.path.isfile(path):
                return self._load_legacy_relationship()
            relationship = RelationshipState()
            self._save_legacy_relationship(relationship)
            return relationship
