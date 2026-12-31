from __future__ import annotations

from typing import Any


class NoopTaskManager:
    async def add(self, title: str, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("no task backend is set up (integrations.yaml: tasks), so nothing was created")

    async def list_pending(self, *, project: str | None = None) -> list[dict[str, Any]]:
        return []

    async def list_completed(
        self, *, since_hours: int = 24, limit: int = 50
    ) -> list[dict[str, Any]]:
        return []
