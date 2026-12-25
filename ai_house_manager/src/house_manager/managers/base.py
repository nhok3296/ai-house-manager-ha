"""Base class for specialized domain managers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from house_manager.engines.ai_brain import AIBrain, AIPlan


class BaseManager(ABC):
    """Isolates prompt, context slice, and allowed tools for a single management role."""

    name: str = "base"
    system_prompt: str = ""
    allowed_services: list[str] = []

    @abstractmethod
    def slice_context(self, snapshot: dict[str, Any], recent_events: list[dict[str, Any]]) -> dict[str, Any]:
        """Extract only the context relevant to this manager."""

    async def evaluate(
        self,
        brain: AIBrain,
        snapshot: dict[str, Any],
        recent_events: list[dict[str, Any]],
    ) -> AIPlan:
        ctx_slice = self.slice_context(snapshot, recent_events)
        return await brain.reason(
            manager_name=self.name,
            system_prompt=self.system_prompt,
            context_payload=ctx_slice,
            allowed_tools_desc=self.allowed_services,
        )
