"""Task definitions shared by the example producer and worker."""

from asynctasq import task


@task(max_attempts=1)
async def build_report(values: list[int]) -> dict[str, int]:
    if not values:
        raise ValueError("A report requires at least one value")
    return {"count": len(values), "total": sum(values)}
