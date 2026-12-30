"""DatabaseHealthCheck 測試：快取、單一探測、逾時、不卡住 event loop。"""

import asyncio
import threading
import time
from unittest.mock import MagicMock

import pytest

from api.health import DatabaseHealthCheck


@pytest.mark.asyncio
async def test_success_is_cached():
    """快取期間內連續檢查只查一次資料庫"""
    probe = MagicMock(return_value={"success": True})
    check = DatabaseHealthCheck()

    assert [await check.is_connected(probe) for _ in range(5)] == [True] * 5
    assert probe.call_count == 1


@pytest.mark.asyncio
async def test_expired_success_is_probed_again():
    probe = MagicMock(return_value={"success": True})
    check = DatabaseHealthCheck(success_ttl=0)

    await check.is_connected(probe)
    await check.is_connected(probe)
    assert probe.call_count == 2


@pytest.mark.asyncio
async def test_failure_uses_its_own_shorter_ttl():
    """失敗結果先過期，恢復後能很快反映"""
    probe = MagicMock(side_effect=[{"success": False}, {"success": True}])
    check = DatabaseHealthCheck(success_ttl=60, failure_ttl=0)

    assert await check.is_connected(probe) is False
    assert await check.is_connected(probe) is True


@pytest.mark.asyncio
async def test_exception_counts_as_disconnected():
    check = DatabaseHealthCheck()
    assert await check.is_connected(MagicMock(side_effect=RuntimeError("boom"))) is False


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_probe():
    def slow():
        time.sleep(0.1)
        return {"success": True}

    probe = MagicMock(side_effect=slow)
    check = DatabaseHealthCheck()

    assert await asyncio.gather(*(check.is_connected(probe) for _ in range(10))) == [True] * 10
    assert probe.call_count == 1


@pytest.mark.asyncio
async def test_slow_database_times_out_without_piling_up_or_blocking():
    """資料庫卡住：逾時回未連線、不重複送查詢、event loop 照常運作，恢復後沿用同一次結果"""
    release = threading.Event()

    def stuck():
        release.wait(5)
        return {"success": True}

    probe = MagicMock(side_effect=stuck)
    check = DatabaseHealthCheck(wait_timeout=0.1)
    try:
        ticks = 0
        waiting = asyncio.ensure_future(check.is_connected(probe))
        while not waiting.done():
            await asyncio.sleep(0.01)
            ticks += 1
        assert waiting.result() is False
        assert ticks >= 3

        assert await check.is_connected(probe) is False
        assert probe.call_count == 1
    finally:
        release.set()

    check.wait_timeout = 2
    assert await check.is_connected(probe) is True
    assert probe.call_count == 1
