from __future__ import annotations

import asyncio


async def run_seed() -> None:
    with open("data.json", "r", encoding="utf-8") as fh:
        print("Seeding bytes:", len(fh.read()))


if __name__ == "__main__":
    asyncio.run(run_seed())
