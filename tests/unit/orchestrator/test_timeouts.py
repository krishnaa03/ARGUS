import asyncio

from argus.orchestrator.timeouts import run_timeouts


class FakeManager:
    def __init__(self, fail_first=False):
        self.calls = 0
        self.gauge_calls = 0
        self.fail_first = fail_first

    async def expire(self):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise RuntimeError("db hiccup")
        return 1 if self.calls == 2 else 0

    async def refresh_state_gauge(self):
        self.gauge_calls += 1
        return {}


async def test_loop_ticks_until_stopped_and_survives_errors():
    manager = FakeManager(fail_first=True)
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(0.08)
        stop.set()

    await asyncio.gather(run_timeouts(manager, 0.02, stop), stopper())
    assert manager.calls >= 3
    assert manager.gauge_calls == manager.calls - 1
