"""Cached, non-blocking database check behind /api/v1/health.

Probing the database inline on every health request had two costs: each poll became
a real query (on Trino it competes for the resource group's few slots), and the
synchronous connector call blocked the event loop, so a slow or queued database
froze every other request the module was serving.
"""

import asyncio
import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

# How long a successful check is reused.
SUCCESS_TTL_SECONDS = 60.0
# Failures expire sooner so recovery shows up quickly.
FAILURE_TTL_SECONDS = 10.0
# Must stay below the 10s timeout used by the docker-compose healthcheck.
WAIT_TIMEOUT_SECONDS = 5.0


class DatabaseHealthCheck:
    """Runs one database probe at a time in a worker thread and caches the outcome.

    A probe that outlives the wait timeout is reported as not connected but keeps
    running; later requests join it instead of starting another one, so a stuck
    database never accumulates threads or queries.
    """

    def __init__(
        self,
        success_ttl: float = SUCCESS_TTL_SECONDS,
        failure_ttl: float = FAILURE_TTL_SECONDS,
        wait_timeout: float = WAIT_TIMEOUT_SECONDS,
    ):
        self.success_ttl = success_ttl
        self.failure_ttl = failure_ttl
        self.wait_timeout = wait_timeout
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-health")
        self._probe: Optional[Future] = None

    @staticmethod
    def _run(test_connection: Callable[[], Dict[str, Any]]) -> tuple[bool, float]:
        """Return (connected, finish time). Never raises."""
        try:
            connected = bool(test_connection().get("success", False))
        except Exception as e:
            logger.warning(f"Health check database probe failed: {e}")
            connected = False
        return connected, time.monotonic()

    def _is_reusable(self, probe: Future) -> bool:
        if not probe.done():
            return True
        connected, finished_at = probe.result()
        ttl = self.success_ttl if connected else self.failure_ttl
        return time.monotonic() - finished_at < ttl

    async def is_connected(self, test_connection: Callable[[], Dict[str, Any]]) -> bool:
        # No await between the check and the assignment, so concurrent requests on
        # the event loop cannot both start a probe.
        if self._probe is None or not self._is_reusable(self._probe):
            self._probe = self._executor.submit(self._run, test_connection)

        try:
            # shield: a timed-out or disconnected caller must not cancel the shared probe.
            connected, _ = await asyncio.wait_for(
                asyncio.shield(asyncio.wrap_future(self._probe)), self.wait_timeout
            )
        except asyncio.TimeoutError:
            logger.warning(f"Health check database probe exceeded {self.wait_timeout}s")
            return False
        return connected
