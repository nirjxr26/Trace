from datetime import UTC, datetime, timedelta

from rich.text import Text


def _text(widget) -> str:  # type: ignore[no-untyped-def]
    renderable = widget.render()
    return renderable.plain if isinstance(renderable, Text) else str(renderable)


async def _settle(app, pilot, tries: int = 100) -> None:  # type: ignore[no-untyped-def]
    for _ in range(tries):
        await pilot.pause()
        if not app.workers:
            return
        await app.workers.wait_for_complete()
    raise AssertionError("background refresh did not settle")


class TickClock:
    def __init__(self) -> None:
        self.now_value = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        self.now_value += timedelta(seconds=1)
        return self.now_value
