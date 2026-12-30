"""Keep the local live sessions of several cameras running.

`LiveSessions` opens a session per camera with `live.open_local_live_connection`,
puts a local TLS proxy in front of it, and renews it for as long as a viewer
uses it: session management, up to 60 minutes. It runs on the caller's event
loop; tasks, timers and the TLS context are injected so the caller owns their
lifetime.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol, TypeVar

import aiohttp

from .cameras import (
    BoschCameraAuthError,
    BoschCameraConnectionError,
    BoschCameraInvalidResponseError,
)
from .live import LiveConnection, open_local_live_connection
from .tls_proxy import (
    pre_warm_rtsp,
    start_tls_proxy,
    stop_all_proxies,
    stop_tls_proxy,
)

_LOGGER = logging.getLogger(__name__)

# Renew before the session management of the camera ends the session.
RENEW_MARGIN = 300

_T = TypeVar("_T")


class TaskFactory(Protocol):
    """Create a task that the caller cancels when it shuts down."""

    def __call__(
        self, coroutine: Coroutine[Any, Any, _T], name: str
    ) -> asyncio.Task[_T]:
        """Return a running task for the coroutine."""


CallLater = Callable[[float, Callable[[], None]], Callable[[], None]]


@dataclass
class _Session:
    """A live session of one camera and its TLS proxy."""

    url: str
    is_streaming: Callable[[], bool]
    on_changed: Callable[[str | None], None]
    cancel_renewal: Callable[[], None]


class LiveSessions:
    """Open, renew and close the local live sessions of the cameras."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        get_token: Callable[[], Awaitable[str]],
        *,
        create_task: TaskFactory,
        call_later: CallLater,
        create_ssl_context: Callable[[], Awaitable[ssl.SSLContext]],
        on_auth_error: Callable[[], None],
        token_errors: tuple[type[Exception], ...] = (),
    ) -> None:
        """Initialize the sessions.

        `create_ssl_context` returns a context that accepts the camera's
        self-signed certificate. `call_later` returns a function that cancels
        the timer. `token_errors` are the errors of `get_token` that end a
        renewal like a camera error does.
        """
        self._session = session
        self._get_token = get_token
        self._create_task = create_task
        self._call_later = call_later
        self._create_ssl_context = create_ssl_context
        self._on_auth_error = on_auth_error
        self._renewal_errors: tuple[type[Exception], ...] = (
            BoschCameraAuthError,
            BoschCameraConnectionError,
            BoschCameraInvalidResponseError,
            TimeoutError,
            *token_errors,
        )
        self._ssl_context: ssl.SSLContext | None = None
        self._sessions: dict[str, _Session] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._ports: dict[str, int] = {}
        self._servers: dict[str, asyncio.base_events.Server] = {}
        self._opening: dict[str, asyncio.Task[_Session]] = {}
        self._renewals: dict[str, asyncio.Task[None]] = {}
        self._proxies: dict[str, object] = {}

    @property
    def camera_ids(self) -> set[str]:
        """Return the cameras with a session or one being opened."""
        return self._sessions.keys() | self._opening.keys()

    async def async_get_url(
        self,
        camera_id: str,
        is_streaming: Callable[[], bool],
        on_changed: Callable[[str | None], None],
    ) -> str:
        """Return the stream address of the camera, opening a session if needed.

        `is_streaming` tells whether the session is worth renewing. `on_changed`
        receives the address of a renewed session, or None when it ended.
        Raises the errors of `open_local_live_connection`; a proxy or camera
        that does not answer raises `BoschCameraConnectionError`.
        """
        if session := self._sessions.get(camera_id):
            return session.url
        # A caller may give up on a slow open. It runs on in the background so
        # the next request picks up its result.
        if (task := self._opening.get(camera_id)) is None or task.done():
            task = self._opening[camera_id] = self._create_task(
                self._async_open_once(camera_id, is_streaming, on_changed),
                f"live session {camera_id}",
            )
            task.add_done_callback(partial(self._opened, camera_id))
        await asyncio.shield(task)
        # The proxy may have died after the session was published.
        if (session := self._sessions.get(camera_id)) is None:
            raise BoschCameraConnectionError("The live session ended while opening")
        return session.url

    def _opened(self, camera_id: str, task: asyncio.Task[_Session]) -> None:
        if self._opening.get(camera_id) is task:
            del self._opening[camera_id]
        if not task.cancelled():
            task.exception()

    async def _async_open_once(
        self,
        camera_id: str,
        is_streaming: Callable[[], bool],
        on_changed: Callable[[str | None], None],
    ) -> _Session:
        async with self._locks[camera_id]:
            # A renewal may have installed a session while this waited.
            if session := self._sessions.get(camera_id):
                return session
            return await self._async_open(camera_id, is_streaming, on_changed)

    async def async_close(self, camera_id: str) -> None:
        """Close the session of a camera."""
        await self._async_cancel_tasks([camera_id])
        async with self._locks[camera_id]:
            await self._async_close(camera_id)
        self._locks.pop(camera_id, None)

    async def async_close_all(self) -> None:
        """Close all sessions."""
        # Timers first: one firing while tasks unwind would start a new renewal.
        for session in self._sessions.values():
            session.cancel_renewal()
        await self._async_cancel_tasks([*self._opening, *self._renewals])
        self._sessions.clear()
        await stop_all_proxies(self._ports, self._servers)

    async def _async_cancel_tasks(self, camera_ids: list[str]) -> None:
        """Stop opens and renewals in flight and wait until they unwound."""
        tasks: list[asyncio.Task[Any]] = [
            task
            for camera_id in camera_ids
            for task in (
                self._opening.get(camera_id),
                self._renewals.get(camera_id),
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # The done callback runs a loop iteration later, so drop the entries here.
        for camera_id in camera_ids:
            self._opening.pop(camera_id, None)

    async def _async_close(self, camera_id: str) -> None:
        proxy = self._proxies.pop(camera_id, None)
        if session := self._sessions.pop(camera_id, None):
            session.cancel_renewal()
        if proxy is not None:
            await stop_tls_proxy(camera_id, self._ports, self._servers)

    async def _async_open(
        self,
        camera_id: str,
        is_streaming: Callable[[], bool],
        on_changed: Callable[[str | None], None],
    ) -> _Session:
        """Open a session; every call rotates the camera's credentials."""
        token = await self._get_token()
        try:
            connection = await open_local_live_connection(
                self._session, token, camera_id
            )
        except BoschCameraAuthError:
            self._on_auth_error()
            raise
        url = await self._async_start_proxy(camera_id, connection)
        session = _Session(url, is_streaming, on_changed, lambda: None)
        self._schedule(
            camera_id,
            session,
            max(connection.max_session_seconds - RENEW_MARGIN, 1),
            self._async_renew,
        )
        self._sessions[camera_id] = session
        return session

    async def _async_start_proxy(
        self, camera_id: str, connection: LiveConnection
    ) -> str:
        """Start the TLS proxy of the session and wake the camera's encoder."""
        if self._ssl_context is None:
            self._ssl_context = await self._create_ssl_context()
        proxy = self._proxies[camera_id] = object()
        try:
            port = await start_tls_proxy(
                self._ssl_context,
                camera_id,
                connection.host,
                connection.port,
                self._ports,
                self._servers,
                on_proxy_died=partial(self._proxy_died, camera_id, proxy),
            )
        except OSError as err:
            raise BoschCameraConnectionError("Could not start the local proxy") from err
        if (
            not await pre_warm_rtsp(
                port,
                connection.username,
                connection.password,
                connection.host,
                max_session_duration=connection.max_session_seconds,
            )
            or self._proxies.get(camera_id) is not proxy
        ):
            # The proxy may also have died while the camera was being woken.
            await stop_tls_proxy(camera_id, self._ports, self._servers)
            raise BoschCameraConnectionError("The camera did not start its stream")
        return connection.stream_url(port)

    def _proxy_died(self, camera_id: str, proxy: object) -> None:
        """Drop the session so the next request opens a new one."""
        # A dead proxy is reported late, when a newer one may be running.
        if self._proxies.get(camera_id) is not proxy:
            return
        # Invalidate it for an open that is still waiting on the camera.
        self._proxies[camera_id] = object()
        if session := self._sessions.pop(camera_id, None):
            session.cancel_renewal()
            session.on_changed(None)

    def _schedule(
        self,
        camera_id: str,
        session: _Session,
        delay: float,
        action: Callable[[str, _Session], Coroutine[Any, Any, None]],
    ) -> None:
        """Run an action on the session later, in a task of the caller."""

        def run() -> None:
            task = self._renewals[camera_id] = self._create_task(
                action(camera_id, session), f"live session {camera_id}"
            )
            task.add_done_callback(partial(self._renewed, camera_id))

        session.cancel_renewal = self._call_later(delay, run)

    def _renewed(self, camera_id: str, task: asyncio.Task[None]) -> None:
        if self._renewals.get(camera_id) is task:
            del self._renewals[camera_id]

    async def _async_renew(self, camera_id: str, session: _Session) -> None:
        """Replace the session shortly before it ends, while a viewer uses it."""
        async with self._locks[camera_id]:
            if self._sessions.get(camera_id) is not session:
                return
            if not session.is_streaming():
                # Consumers that are invisible here (go2rtc) keep this address
                # until the session management of the camera ends it.
                self._schedule(camera_id, session, RENEW_MARGIN, self._async_expire)
                return
            await self._async_replace(camera_id, session)

    async def _async_replace(self, camera_id: str, session: _Session) -> None:
        """Open the next session, or end the camera's stream if that fails."""
        try:
            renewed = await self._async_open(
                camera_id, session.is_streaming, session.on_changed
            )
        except self._renewal_errors:
            _LOGGER.warning("Could not renew the live session of a camera")
            await self._async_close(camera_id)
            session.on_changed(None)
            return
        session.on_changed(renewed.url)

    async def _async_expire(self, camera_id: str, session: _Session) -> None:
        """Drop an unused session once the camera has ended it."""
        async with self._locks[camera_id]:
            if self._sessions.get(camera_id) is not session:
                return
            if session.is_streaming():
                # A viewer started after the last check.
                await self._async_replace(camera_id, session)
                return
            await self._async_close(camera_id)
            session.on_changed(None)
