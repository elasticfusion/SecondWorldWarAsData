"""_enrich_each must not block the event loop and must carry context / propagate stops."""

import asyncio
import threading
from pathlib import Path

import pytest

from src.extraction import batch_parallel as bp
from src.grok_client import BatchModeCollecting
from src.grok_client import current_book
from src.utils.grok_models import GrokModelUnavailable


def test_loop_progresses_during_slow_enrich():
    release = threading.Event()
    in_worker = threading.Event()

    def slow(_f):
        in_worker.set()
        assert release.wait(5)

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while not release.is_set():
                ticks += 1
                await asyncio.sleep(0)
                if ticks >= 20:
                    release.set()

        t = asyncio.create_task(ticker())
        await bp._enrich_each([Path("a.json")], slow)
        await t
        return ticks

    assert asyncio.run(main()) >= 20 and in_worker.is_set()


def test_context_order_and_dedup():
    seen = []

    def rec(f):
        seen.append((f.name, current_book.get()))

    async def main():
        current_book.set("Some_Book")
        await bp._enrich_each([Path("b"), Path("a"), Path("b")], rec)

    asyncio.run(main())
    assert seen == [("b", "Some_Book"), ("a", "Some_Book")]


def test_none_is_noop():
    asyncio.run(bp._enrich_each([Path("a")], None))


@pytest.mark.parametrize("exc", [BatchModeCollecting, GrokModelUnavailable])
def test_stops_propagate(exc):
    def boom(_f):
        raise exc()

    with pytest.raises(exc):
        asyncio.run(bp._enrich_each([Path("a")], boom))
