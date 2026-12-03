from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Tuple

@dataclass
class EvidenceConfig:
    enabled: bool = True

class EvidenceBudget:
    def __init__(self):
        # State isolated by relationship_id
        # Maps relationship_id -> list of (entity, timestamp)
        self.history: Dict[str, List[Tuple[str, datetime]]] = {}

    def _cleanup_old(self, relationship_id: str, ts: datetime):
        if relationship_id not in self.history:
            return
        # Remove entries older than 30 days since 30 days is the max window
        cutoff = ts - timedelta(days=30)
        self.history[relationship_id] = [
            (e, t) for e, t in self.history[relationship_id] if t > cutoff
        ]

    def can_reference(self, relationship_id: str, entity: str, ts: datetime, config: EvidenceConfig) -> bool:
        if not config.enabled:
            return False
            
        if relationship_id not in self.history:
            return True
            
        self._cleanup_old(relationship_id, ts)
        
        # 24h window
        cutoff_24h = ts - timedelta(hours=24)
        refs_24h = sum(1 for e, t in self.history[relationship_id] if t >= cutoff_24h)
        if refs_24h >= 2:
            return False
            
        # Entity limits:
        # 该 entity 7天内未被引用过（<1次/7天）
        # 该 entity 不在 30 天冷池内（上次引用后 30 天内禁止）
        # Both mean we shouldn't have seen this entity in the last 30 days.
        cutoff_30d = ts - timedelta(days=30)
        for e, t in self.history[relationship_id]:
            if e == entity and t >= cutoff_30d:
                return False
                
        return True

    def record_reference(self, relationship_id: str, entity: str, ts: datetime, config: EvidenceConfig) -> bool:
        if self.can_reference(relationship_id, entity, ts, config):
            if relationship_id not in self.history:
                self.history[relationship_id] = []
            self.history[relationship_id].append((entity, ts))
            return True
        return False
