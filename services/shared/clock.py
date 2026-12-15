"""Injectable time source.

Production code uses the system clock. The Phase 6 simulator supplies a virtual
clock whose ``sleep`` advances simulated time and returns immediately, so the
real decision logic can run deterministically without wall-clock waits.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
