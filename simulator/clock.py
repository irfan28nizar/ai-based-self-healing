"""Virtual clock: simulated time advances only when the engine says so."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


class VirtualClock:
    """Implements services.shared.clock.Clock on simulated seconds.

    ``sleep`` parks the caller until the engine reaches the wake time; nothing
    ever waits on real time.
    """

    def __init__(self) -> None:
        self.t = 0
        self._sleepers: list[tuple[int, int, asyncio.Future]] = []
        self._order = 0

    def now(self) -> datetime:
        return EPOCH + timedelta(seconds=self.t)

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        wake = self.t + max(1, int(-(-seconds // 1)))  # whole simulated seconds, rounded up
        self._order += 1
        self._sleepers.append((wake, self._order, future))
        await future

    def advance_to(self, t: int) -> list[asyncio.Future]:
        """Set the time and return the sleepers due, in wake then FIFO order."""
        self.t = t
        due = sorted(item for item in self._sleepers if item[0] <= t)
        self._sleepers = [item for item in self._sleepers if item[0] > t]
        return [future for _, _, future in due]

    def cancel_all(self) -> None:
        for _, _, future in self._sleepers:
            future.cancel()
        self._sleepers = []
