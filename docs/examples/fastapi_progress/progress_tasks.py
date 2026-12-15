"""A local report task for the progress API example."""

import asyncio

from asynctasq import report_progress, task


@task(max_attempts=1)
async def report(values: list[int]) -> dict[str, int]:
    if not any(values):
        raise ValueError("Report requires at least one nonzero value")

    total = 0
    for completed, value in enumerate(values, start=1):
        # Stand in for an asynchronous operation on each item.
        await asyncio.sleep(0.025)
        total += value
        if not await report_progress(100 * completed // len(values)):
            break
    return {"count": len(values), "total": total}
