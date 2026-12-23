"""The sounding pool recovers from dead and stuck workers."""

import asyncio
import os
import signal
import time
from unittest.mock import AsyncMock, patch

import pytest

import utils.worker_pool as wp
from cogs import sounding_utils


@pytest.fixture(autouse=True)
def _fresh_pools():
    def reset():
        wp.shutdown_executors()
        wp._sounding_semaphore = None

    reset()
    yield
    reset()


def _die_once(flag_path: str) -> str:
    """Kill the worker on the first call, as the kernel does when memory runs out."""
    if not os.path.exists(flag_path):
        open(flag_path, "w").close()
        os.kill(os.getpid(), signal.SIGKILL)
    return "drawn"


async def test_a_killed_worker_is_replaced_and_the_plot_retried(tmp_path):
    result = await wp.run_sounding_task(_die_once, str(tmp_path / "died"), timeout=60)
    assert result == "drawn"


async def test_a_stuck_worker_does_not_keep_its_slot():
    # Start the pool first so the short limit below covers only the sleep.
    await wp.run_sounding_task(os.getpid, timeout=60)
    stuck_pool = wp.get_sounding_executor()

    with pytest.raises(asyncio.TimeoutError):
        await wp.run_sounding_task(time.sleep, 600, timeout=0.2)

    assert wp.get_sounding_executor() is not stuck_pool
    assert not wp.get_sounding_semaphore().locked()


def test_a_broken_hodograph_pool_is_replaced():
    pool = wp.get_hodo_executor()
    pool._broken = "a worker died"
    assert wp.get_hodo_executor() is not pool


async def test_waiting_for_a_slot_does_not_use_up_the_time_limit():
    sem = wp.get_sounding_semaphore()
    for _ in range(wp._MAX_SOUNDING_WORKERS):
        await sem.acquire()
    started = AsyncMock()

    with patch.object(wp, "get_sounding_executor", return_value=None):
        task = asyncio.ensure_future(
            wp.run_sounding_task(lambda: "drawn", timeout=5, on_start=started)
        )
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done()
        started.assert_not_awaited()
        sem.release()
        assert await task == "drawn"
    started.assert_awaited_once()


async def test_the_image_appears_only_when_complete(tmp_path):
    target = tmp_path / "plot"

    async def draw(fn, clean_data, path, dark, **_kwargs):
        assert path != str(target)
        with open(path + ".png", "wb") as f:
            f.write(b"image")

    with patch.object(wp, "run_sounding_task", draw):
        assert await sounding_utils.generate_plot({}, str(target)) is True
    assert [p.name for p in tmp_path.iterdir()] == ["plot.png"]
