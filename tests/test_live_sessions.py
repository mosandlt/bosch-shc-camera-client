"""Test the lifecycle of the local live sessions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from bosch_shc_camera_client.cameras import (
    BoschCameraAuthError,
    BoschCameraConnectionError,
    BoschCameraInvalidResponseError,
)
from bosch_shc_camera_client.live import LiveConnection
from bosch_shc_camera_client.live_sessions import RENEW_MARGIN, LiveSessions

pytestmark = pytest.mark.asyncio

MODULE = "bosch_shc_camera_client.live_sessions"
CAMERA_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
RENEWAL = 3600 - RENEW_MARGIN


class TokenError(Exception):
    """An error of the caller's token source."""


class Timer:
    """A timer that only fires when the test says so."""

    def __init__(self, delay: float, action: Callable[[], None]) -> None:
        self.delay = delay
        self.action = action
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class Harness:
    """The injected callbacks and the mocked library calls."""

    def __init__(self) -> None:
        self.timers: list[Timer] = []
        self.tasks: list[asyncio.Task[Any]] = []
        self.changes: list[str | None] = []
        self.streaming = True
        self.opened = 0
        self.ports = 0
        self.proxy_died: dict[str, Callable[[], None]] = {}
        self.get_token = AsyncMock(return_value="fake-token")
        self.create_ssl_context = AsyncMock(return_value=MagicMock())
        self.on_auth_error = MagicMock()
        self.open = AsyncMock(side_effect=self._open)
        self.start_proxy = AsyncMock(side_effect=self._start_proxy)
        self.stop_proxy = AsyncMock()
        self.stop_all = AsyncMock()
        self.pre_warm = AsyncMock(return_value=True)
        self.sessions = LiveSessions(
            MagicMock(),
            self.get_token,
            create_task=self._create_task,
            call_later=self._call_later,
            create_ssl_context=self.create_ssl_context,
            on_auth_error=self.on_auth_error,
            token_errors=(TokenError,),
        )

    def _create_task(
        self, coroutine: Coroutine[Any, Any, Any], name: str
    ) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine, name=name)
        self.tasks.append(task)
        return task

    def _call_later(
        self, delay: float, action: Callable[[], None]
    ) -> Callable[[], None]:
        self.timers.append(Timer(delay, action))
        return self.timers[-1].cancel

    async def _open(self, session: object, token: str, camera_id: str) -> Any:
        self.opened += 1
        return LiveConnection(
            connection_type="LOCAL",
            host="camera.invalid",
            port=443,
            username=f"user{self.opened}",
            password=f"pass{self.opened}",
            snapshot_url="https://camera.invalid/snap.jpg",
            max_session_seconds=3600,
            buffering_ms=500,
        )

    async def _start_proxy(self, *args: Any, **kwargs: Any) -> int:
        self.ports += 1
        self.proxy_died[args[1]] = kwargs["on_proxy_died"]
        return 20000 + self.ports

    async def get_url(self, camera_id: str = CAMERA_ID) -> str:
        return await self.sessions.async_get_url(
            camera_id, lambda: self.streaming, self.changes.append
        )

    async def settle(self) -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    async def fire(self) -> float:
        """Fire the newest pending timer and let its task run."""
        timer = self.timers[-1]
        assert not timer.cancelled
        timer.action()
        await self.settle()
        return timer.delay


@pytest_asyncio.fixture
async def live() -> AsyncIterator[Harness]:
    harness = Harness()
    with (
        patch(f"{MODULE}.open_local_live_connection", harness.open),
        patch(f"{MODULE}.start_tls_proxy", harness.start_proxy),
        patch(f"{MODULE}.stop_tls_proxy", harness.stop_proxy),
        patch(f"{MODULE}.stop_all_proxies", harness.stop_all),
        patch(f"{MODULE}.pre_warm_rtsp", harness.pre_warm),
    ):
        yield harness
        await harness.sessions.async_close_all()


async def _hang(*args: object, **kwargs: object) -> bool:
    await asyncio.sleep(3600)
    return True


async def test_url_and_reuse(live: Harness) -> None:
    url = await live.get_url()

    assert url == (
        "rtsp://user1:pass1@127.0.0.1:20001/rtsp_tunnel"
        "?inst=1&enableaudio=1&fmtp=1&maxSessionDuration=3600"
    )
    assert await live.get_url() == url
    assert live.sessions.camera_ids == {CAMERA_ID}
    assert live.timers[-1].delay == RENEWAL
    live.open.assert_awaited_once()
    live.pre_warm.assert_awaited_once_with(
        20001, "user1", "pass1", "camera.invalid", max_session_duration=3600
    )


async def test_concurrent_requests_open_one_session(live: Harness) -> None:
    urls = await asyncio.gather(*(live.get_url() for _ in range(3)))

    assert len(set(urls)) == 1
    live.open.assert_awaited_once()
    live.start_proxy.assert_awaited_once()


async def test_slow_open_survives_a_timeout(live: Harness) -> None:
    release = asyncio.Event()

    async def slow(*args: object, **kwargs: object) -> bool:
        await release.wait()
        return True

    live.pre_warm.side_effect = slow
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await live.get_url()
    release.set()

    assert await live.get_url()
    live.open.assert_awaited_once()


async def test_ssl_context_is_built_once(live: Harness) -> None:
    await live.get_url()
    await live.get_url(OTHER_ID)

    live.create_ssl_context.assert_awaited_once()


async def test_renewal_while_streaming(live: Harness) -> None:
    first = await live.get_url()

    await live.fire()
    await live.fire()

    assert live.open.await_count == 3
    assert live.changes[-1] == await live.get_url() != first
    assert len(live.changes) == 2


async def test_idle_session_is_kept_until_it_expires(live: Harness) -> None:
    first = await live.get_url()
    live.streaming = False

    await live.fire()

    live.stop_proxy.assert_not_called()
    assert await live.get_url() == first
    assert await live.fire() == RENEW_MARGIN
    live.stop_proxy.assert_awaited_once()
    assert live.changes == [None]
    assert not live.sessions.camera_ids
    live.open.assert_awaited_once()


async def test_viewer_in_the_last_minutes_gets_a_renewed_session(
    live: Harness,
) -> None:
    await live.get_url()
    live.streaming = False
    await live.fire()
    live.streaming = True

    await live.fire()

    assert live.open.await_count == 2
    assert live.changes == [await live.get_url()]


@pytest.mark.parametrize(
    "error",
    [
        BoschCameraAuthError,
        BoschCameraConnectionError,
        BoschCameraInvalidResponseError,
        TimeoutError,
        TokenError,
    ],
)
async def test_renewal_failure_ends_the_session(
    live: Harness, caplog: pytest.LogCaptureFixture, error: type[Exception]
) -> None:
    await live.get_url()
    live.get_token.side_effect = error

    await live.fire()

    assert "Could not renew the live session" in caplog.text
    assert live.changes == [None]
    assert not live.sessions.camera_ids
    live.stop_proxy.assert_awaited_once()
    live.get_token.side_effect = None
    assert await live.get_url()


@pytest.mark.parametrize("action", ["_async_renew", "_async_expire"])
async def test_timer_of_a_closed_session_is_ignored(live: Harness, action: str) -> None:
    await live.get_url()
    session = live.sessions._sessions[CAMERA_ID]
    await live.sessions.async_close(CAMERA_ID)

    await getattr(live.sessions, action)(CAMERA_ID, session)

    live.open.assert_awaited_once()
    live.stop_proxy.assert_awaited_once()
    assert not live.changes


@pytest.mark.parametrize(
    "error", [BoschCameraConnectionError, BoschCameraInvalidResponseError]
)
async def test_open_errors_can_be_retried(
    live: Harness, error: type[Exception]
) -> None:
    real = live.open.side_effect
    live.open.side_effect = error

    with pytest.raises(error):
        await live.get_url()

    live.on_auth_error.assert_not_called()
    live.open.side_effect = real
    assert await live.get_url()


async def test_auth_error_is_reported(live: Harness) -> None:
    live.open.side_effect = BoschCameraAuthError

    with pytest.raises(BoschCameraAuthError):
        await live.get_url()

    live.on_auth_error.assert_called_once()
    live.start_proxy.assert_not_called()


async def test_proxy_start_failure(live: Harness) -> None:
    live.start_proxy.side_effect = OSError

    with pytest.raises(BoschCameraConnectionError):
        await live.get_url()


async def test_failed_pre_warm_leaves_no_proxy(live: Harness) -> None:
    live.pre_warm.return_value = False

    with pytest.raises(BoschCameraConnectionError):
        await live.get_url()

    live.stop_proxy.assert_awaited_once()
    live.pre_warm.return_value = True
    assert await live.get_url()


async def test_proxy_death_during_pre_warm_discards_the_open(live: Harness) -> None:
    async def die(*args: object, **kwargs: object) -> bool:
        live.proxy_died[CAMERA_ID]()
        return True

    live.pre_warm.side_effect = die

    with pytest.raises(BoschCameraConnectionError):
        await live.get_url()

    live.stop_proxy.assert_awaited_once()
    await live.settle()
    assert not live.sessions.camera_ids


async def test_proxy_death_before_the_waiter_resumes(live: Harness) -> None:
    opened = live.sessions._opened

    def die_after_open(camera_id: str, task: asyncio.Task[Any]) -> None:
        opened(camera_id, task)
        live.proxy_died[CAMERA_ID]()

    async def wake(*args: object, **kwargs: object) -> bool:
        await asyncio.sleep(0)
        return True

    live.pre_warm.side_effect = wake
    with (
        patch.object(live.sessions, "_opened", die_after_open),
        pytest.raises(BoschCameraConnectionError),
    ):
        await live.get_url()

    assert await live.get_url()


async def test_proxy_death_drops_only_that_camera(live: Harness) -> None:
    await live.get_url()
    other = await live.get_url(OTHER_ID)

    live.proxy_died[OTHER_ID]()

    assert live.changes == [None]
    assert live.timers[-1].cancelled
    assert live.sessions.camera_ids == {CAMERA_ID}
    assert await live.get_url(OTHER_ID) != other


async def test_late_death_of_a_replaced_proxy_is_ignored(live: Harness) -> None:
    await live.get_url()
    old = live.proxy_died[CAMERA_ID]
    await live.fire()
    renewed = await live.get_url()

    old()

    assert await live.get_url() == renewed
    assert live.open.await_count == 2


async def test_open_waiting_on_a_renewal_reuses_its_session(live: Harness) -> None:
    sessions = live.sessions
    async with sessions._locks[CAMERA_ID]:
        waiting = asyncio.create_task(
            sessions._async_open_once(CAMERA_ID, lambda: True, live.changes.append)
        )
        await asyncio.sleep(0)
        renewed = await sessions._async_open(
            CAMERA_ID, lambda: True, live.changes.append
        )

    assert await waiting is renewed
    live.open.assert_awaited_once()


async def test_close_cancels_an_open_in_flight(live: Harness) -> None:
    live.pre_warm.side_effect = _hang
    request = asyncio.create_task(live.get_url())
    await live.settle()

    await live.sessions.async_close(CAMERA_ID)

    assert not live.sessions.camera_ids
    with pytest.raises(asyncio.CancelledError):
        await request
    live.stop_proxy.assert_awaited_once()


async def test_close_cancels_a_renewal_in_flight(live: Harness) -> None:
    await live.get_url()
    live.pre_warm.side_effect = _hang
    await live.fire()

    await live.sessions.async_close(CAMERA_ID)

    assert live.tasks[-1].cancelled()
    assert not live.sessions.camera_ids
    assert not live.sessions._renewals


async def test_close_all_cancels_timers_before_waiting_for_tasks(
    live: Harness,
) -> None:
    await live.get_url()
    timer = live.timers[-1]
    cancel_tasks = live.sessions._async_cancel_tasks

    async def check(camera_ids: list[str]) -> None:
        assert timer.cancelled
        await cancel_tasks(camera_ids)

    with patch.object(live.sessions, "_async_cancel_tasks", side_effect=check):
        await live.sessions.async_close_all()

    assert not live.sessions.camera_ids
    live.stop_all.assert_awaited_once()


async def test_close_all_ends_opens_and_renewals(live: Harness) -> None:
    await live.get_url()
    live.pre_warm.side_effect = _hang
    await live.fire()
    request = asyncio.create_task(live.get_url(OTHER_ID))
    await live.settle()

    await live.sessions.async_close_all()
    await live.settle()

    assert all(task.done() for task in live.tasks)
    assert not live.sessions.camera_ids
    assert not live.sessions._renewals
    assert request.done()


async def test_close_of_a_camera_without_session(live: Harness) -> None:
    await live.sessions.async_close(CAMERA_ID)

    live.stop_proxy.assert_not_called()


async def test_done_callback_of_a_superseded_task_keeps_the_newer_one(
    live: Harness,
) -> None:
    newer: Any = asyncio.create_task(asyncio.sleep(0))
    older: Any = asyncio.create_task(asyncio.sleep(0))
    await asyncio.gather(newer, older)
    live.sessions._opening[CAMERA_ID] = newer
    live.sessions._renewals[CAMERA_ID] = newer

    live.sessions._opened(CAMERA_ID, older)
    live.sessions._renewed(CAMERA_ID, older)

    assert live.sessions._opening[CAMERA_ID] is newer
    assert live.sessions._renewals[CAMERA_ID] is newer
