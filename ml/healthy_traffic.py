"""Generate healthy demo traffic with a repeating, varied request rate.

    python -m ml.healthy_traffic --minutes 60

The rate cycles through idle, low, medium and high levels so that the learned detector sees
every kind of normal load, including none. Never run it while a fault is injected.
Only plain orders are sent; nothing here touches the admin endpoints.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import time

import httpx

# (orders per second, seconds). One cycle is 10 minutes; 4 + 1 + 1 cycles give the
# training, calibration and test blocks used by ml/train.py.
CYCLE = ((0, 60), (1, 120), (3, 120), (6, 120), (2, 120), (8, 60))
CYCLE_SECONDS = sum(seconds for _, seconds in CYCLE)


async def run(base_url: str, minutes: float, seed: int) -> dict:
    rng = random.Random(seed)
    deadline = time.time() + minutes * 60
    started = time.time()
    sent = failed = 0
    async with httpx.AsyncClient(timeout=5) as client:

        async def one() -> None:
            nonlocal sent, failed
            sent += 1
            try:
                reply = await client.post(f"{base_url}/orders", json={"user_id": rng.choice(["user-1", "user-2"]), "item": "book", "amount": 10})
                failed += reply.status_code >= 500
            except httpx.HTTPError:
                failed += 1

        while time.time() < deadline:
            for rate, seconds in CYCLE:
                end = min(time.time() + seconds, deadline)
                while time.time() < end:
                    tick = time.time()
                    if rate:
                        count = rate + (1 if rng.random() < 0.3 else 0) - (1 if rate > 1 and rng.random() < 0.3 else 0)
                        await asyncio.gather(*(one() for _ in range(max(count, 0))))
                    await asyncio.sleep(max(0.0, 1.0 - (time.time() - tick)))
                if time.time() >= deadline:
                    break
    return {"started": started, "ended": time.time(), "sent": sent, "failed": failed, "cycle_seconds": CYCLE_SECONDS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order-service", default="http://localhost:8002")
    parser.add_argument("--minutes", type=float, default=60)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.order_service.rstrip("/"), args.minutes, args.seed))))


if __name__ == "__main__":
    main()
