"""制限環境でもスレッドからの完了通知を処理するため、テストのループを定期的に起こす。"""
import asyncio

import pytest


@pytest.fixture(autouse=True)
def event_loop_wakeup(monkeypatch):
    original = asyncio.Runner.run

    def run(self, coro, **kwargs):
        async def wrapped():
            async def heartbeat():
                while True:
                    await asyncio.sleep(0.01)

            task = asyncio.create_task(heartbeat())
            try:
                return await coro
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        return original(self, wrapped(), **kwargs)

    monkeypatch.setattr(asyncio.Runner, 'run', run)
