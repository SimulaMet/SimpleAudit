"""
HTTP plumbing shared by the targets that call an endpoint with httpx.

The engine sends each turn once and records a turn that raises as an ERROR for
the whole scenario, so these targets handle two things themselves:

- **Retries.** ``send_with_retries`` retries the failures that are usually
  transient: HTTP 408, 429 and 5xx (except 501, 505 and 511, which a retry
  does not change), timeouts, and connections that failed or dropped. It
  waits ``retry_backoff * 2**attempt`` seconds, or the server's
  ``Retry-After`` (seconds or an HTTP date), plus up to 25% jitter. A backoff
  wait is at most ``MAX_RETRY_DELAY`` with its jitter; a ``Retry-After`` wait
  keeps its jitter past that, up to 1.25 times as long. Any other 4xx, and a
  ``Retry-After`` longer than ``MAX_RETRY_DELAY``, is returned at once. A connection that a retry cannot
  fix (unknown host, refused, certificate that fails verification) is raised
  at once.
- **Connection reuse.** ``LoopClients`` keeps one ``httpx.AsyncClient`` per
  running event loop, so a target's turns share connections instead of paying
  a TCP/TLS handshake each. The client stores no cookies, so a session
  cookie set in one scenario never reaches another; a ``Cookie`` header the
  caller sets is still sent. The client has no connection cap, so concurrent
  turns never queue for a connection. Idle connections are kept for reuse
  only when retries are on: a server may close one just as a turn reuses it,
  and with ``max_retries=0`` that turn would fail, so each turn then gets a
  new connection. A client is bound to the loop it was made on, and
  each sync ``run()`` starts a new loop, so a client is never carried over to
  another loop. A copied (``copy.copy`` or ``copy.deepcopy``) or pickled
  target starts without clients. A client
  is closed when its loop shuts down (``asyncio.run`` and
  ``asyncio.Runner``, which sync ``run()`` uses, close async generators before
  the loop), when the target is garbage-collected while the loop runs, or by
  the target's ``aclose()``. ``ModelAuditor.aclose()``, called after each sync
  run and experiment repetition, closes only the auditor's own model clients,
  not the target's: a target may be shared by runs still in flight on the
  same loop.
  A caller that drives its own loop and closes it without
  ``loop.shutdown_asyncgens()`` must ``await target.aclose()`` first, or the
  client's connections stay open until the target is collected.
- **Endpoint provenance.** ``describe_endpoint`` records where a request went
  (scheme, host, port, and whether the standard proxy settings route it
  through a proxy) so an audit record can say which endpoint answered. It
  never includes the path, query, userinfo, headers or keys.
  ``with_endpoint`` adds it to a response's ``raw``, and ``warn_if_cleartext``
  warns at construction about plain http to a host other than loopback.

Two consequences of retrying:

- A retry after a timeout or dropped connection resends a request the server
  may already have handled, so a stateful app can see the same user turn
  twice. ``HTTPAppTarget`` and ``DecisionTarget`` send the same body and
  headers on every attempt, so ``HTTPAppTarget``'s ``X-SimpleAudit-Turn-ID``
  (and the turn's ``traceparent``) let the server drop the duplicate.
  ``ASRTarget`` resends the same form fields, file contents and headers, but
  httpx picks a new multipart boundary for each attempt, so the raw body and
  its ``Content-Type`` differ. Pass ``max_retries=0`` to send each turn
  exactly once.
- A turn can take up to roughly ``(max_retries + 1) * timeout`` plus the waits
  between attempts, each at most ``MAX_RETRY_DELAY`` (1.25 times that after a
  ``Retry-After``): with the defaults, about
  5 minutes for ``HTTPAppTarget`` (60 s timeout) and about 17 minutes for
  ``DecisionTarget`` and ``ASRTarget`` (300 s timeout). This is not a hard
  limit: httpx applies ``timeout`` to each phase of an attempt (connecting,
  sending, each read of the reply, and waiting for a free connection on an
  injected client) rather than to the whole attempt, so an endpoint that
  sends its reply slowly can make an attempt last longer.
"""

from __future__ import annotations

import asyncio
import email.utils
import http.cookiejar
import ipaddress
import math
import numbers
import os
import random
import socket
import ssl
import sys
import time
import urllib.request
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC
from typing import Any
from urllib.parse import urlsplit

#: The longest a single retry waits, in seconds. A ``Retry-After`` that asks
#: for longer is not retried: an earlier retry would only be refused again.
MAX_RETRY_DELAY = 60.0

#: ``getaddrinfo`` codes for a name that does not exist. ``EAI_AGAIN``, a
#: temporary lookup failure, is not here, so it is retried.
_UNKNOWN_HOST = frozenset(
    code
    for code in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None))
    if code is not None
)


def check_retry_settings(max_retries: Any, retry_backoff: Any) -> None:
    """Raise ``ValueError`` unless both are usable: a whole number and seconds, 0 or more."""
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, numbers.Integral)
        or max_retries < 0
    ):
        raise ValueError(f"max_retries must be a whole number, 0 or more, not {max_retries!r}")
    if (
        isinstance(retry_backoff, bool)
        or not isinstance(retry_backoff, numbers.Real)
        or not math.isfinite(retry_backoff)
        or retry_backoff < 0
    ):
        raise ValueError(f"retry_backoff must be a number of seconds, 0 or more, not {retry_backoff!r}")


def cannot_connect_for_good(exc: BaseException) -> bool:
    """Did a connection fail in a way a retry cannot fix?

    True when the cause is an unknown host, a refused connection or a
    certificate that fails verification; httpx raises all three as
    ``ConnectError``, with the original error as its cause.

    A host name that resolves to several addresses (``localhost``: ``::1``
    and ``127.0.0.1``) is tried at each, and anyio raises the per-address
    errors as an exception group. A group counts only when every member
    does: one address that timed out may answer on the next attempt.
    """
    return _fails_for_good(exc, set())


def _fails_for_good(exc: BaseException, seen: set[int]) -> bool:
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (ConnectionRefusedError, ssl.SSLCertVerificationError)):
            return True
        if isinstance(cause, socket.gaierror) and cause.errno in _UNKNOWN_HOST:
            return True
        if isinstance(cause, BaseExceptionGroup):
            return all(_fails_for_good(member, seen) for member in cause.exceptions)
        cause = cause.__cause__ or cause.__context__
    return False


#: Server errors that say the server cannot handle this request at all: not
#: implemented, HTTP version not supported, network authentication required.
_PERMANENT_5XX = frozenset({501, 505, 511})


def is_retryable_status(status: int) -> bool:
    """Is an HTTP status worth retrying (timeout, rate limit, server error)?"""
    return status in (408, 429) or (500 <= status < 600 and status not in _PERMANENT_5XX)


def retry_after_seconds(response: Any) -> float | None:
    """The response's ``Retry-After`` in seconds, or None when absent or unusable."""
    headers = getattr(response, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):  # Overflow: absurd fields, some Pythons
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = max(when.timestamp() - time.time(), 0.0)
    if math.isnan(seconds) or seconds < 0:
        return None
    return seconds


def _with_jitter(seconds: float, cap: float = MAX_RETRY_DELAY) -> float:
    """``seconds`` plus up to 25%, so scenarios that failed together do not retry together.

    At most ``cap``: a wait capped at ``seconds`` itself has no jitter left.
    """
    return min(seconds * (1 + 0.25 * random.random()), cap)


def backoff_seconds(retry_backoff: float, attempt: int) -> float:
    """Exponential backoff with jitter, at most ``MAX_RETRY_DELAY``."""
    return _with_jitter(retry_backoff * (2**attempt))


async def send_with_retries(
    send: Callable[[], Awaitable[Any]],
    *,
    max_retries: int,
    retry_backoff: float,
) -> Any:
    """``await send()``, again after a transient failure, up to ``max_retries`` more times.

    Returns the first response whose status is not retryable or whose
    ``Retry-After`` asks for more than ``MAX_RETRY_DELAY``, or the last one
    once the retries are used up; the caller checks its status as before. A
    transport error that persists, or a connection that a retry cannot fix
    (see ``cannot_connect_for_good``), is raised. Bad settings raise
    ``ValueError`` before anything is sent.
    """
    import httpx

    check_retry_settings(max_retries, retry_backoff)
    # Not UnsupportedProtocol or LocalProtocolError: the same request fails again.
    transient = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
    attempt = 0
    while True:
        try:
            response = await send()
        except transient as exc:
            if attempt >= max_retries or (
                isinstance(exc, httpx.ConnectError) and cannot_connect_for_good(exc)
            ):
                raise
            delay = backoff_seconds(retry_backoff, attempt)
        else:
            status = getattr(response, "status_code", None)
            if (
                attempt >= max_retries
                or not isinstance(status, int)
                or not is_retryable_status(status)
            ):
                return response
            asked = retry_after_seconds(response)
            if asked is None:
                delay = backoff_seconds(retry_backoff, attempt)
            elif asked > MAX_RETRY_DELAY:
                return response
            else:
                # Never sooner than the server asked. The jitter may pass
                # MAX_RETRY_DELAY: capped there, every scenario told to wait
                # 60 s (a per-minute rate limit) would retry at the same moment.
                delay = _with_jitter(asked, cap=1.25 * MAX_RETRY_DELAY)
        await asyncio.sleep(delay)
        attempt += 1


def _jar_that_keeps_nothing() -> http.cookiejar.CookieJar:
    """A cookie jar whose policy accepts no domain, so a ``Set-Cookie`` reply is dropped.

    A client shared by every scenario on a loop would otherwise send one
    scenario's session cookie with the next scenario's turns. A ``Cookie``
    header the caller sets is still sent.
    """
    return http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


def copy_without_clients(target: Any) -> Any:
    """A shallow copy of ``target`` with its own ``LoopClients``, as a deepcopy or unpickle gets.

    For a target's ``__copy__``: sharing the original's clients would let one
    copy's ``aclose()`` close the other's. An injected ``client=`` is still
    shared, since it is the caller's.
    """
    cls = type(target)
    twin = cls.__new__(cls)
    twin.__dict__.update(target.__dict__)
    twin._own_clients = LoopClients()
    return twin


async def _close_with_loop(client: Any) -> AsyncIterator[None]:
    """Parked at its ``yield`` until the loop shuts down or it is closed or collected."""
    try:
        yield
    finally:
        await client.aclose()


class LoopClients:
    """The ``httpx.AsyncClient`` a target opened on each running event loop.

    Each client is paired with an async generator parked at its first
    ``yield``. The running loop tracks that generator (PEP 525 hooks) and closes
    it in ``shutdown_asyncgens()``, which ``asyncio.run`` and
    ``asyncio.Runner`` await before closing the loop; closing it closes the
    client while its loop can still run the close. If the target is collected
    first, the loop's finalizer hook closes it the same way.
    """

    def __init__(self) -> None:
        # Keyed by the loop itself (not every loop type takes weak references)
        # and by whether the client keeps connections alive, so a target whose
        # max_retries changes gets the right kind; entries for closed loops are
        # dropped on the next get().
        self._clients: dict[tuple[asyncio.AbstractEventLoop, bool], tuple[Any, Any]] = {}

    def __reduce__(self) -> tuple[Any, ...]:
        # A client belongs to the loop it was opened on: a deepcopied or
        # unpickled target starts without any (the loops and clients cannot be
        # copied). copy.copy goes through the target's __copy__ instead.
        return (type(self), ())

    async def get(self, *, timeout: float, keep_alive: bool = True) -> Any:
        """The client for the running loop, made on first use.

        No connection cap. Without ``keep_alive``, every request gets a new
        connection, so a connection the server closed while idle cannot fail
        it.
        """
        import httpx

        loop = asyncio.get_running_loop()
        entry = self._clients.get((loop, keep_alive))
        if entry is not None and not entry[0].is_closed:
            return entry[0]
        for key in [key for key in list(self._clients) if key[0].is_closed()]:
            self._clients.pop(key, None)
        # 20 idle connections is httpx's default.
        limits = httpx.Limits(
            max_connections=None, max_keepalive_connections=20 if keep_alive else 0
        )
        client = httpx.AsyncClient(timeout=timeout, limits=limits, cookies=_jar_that_keeps_nothing())
        keeper = _close_with_loop(client)
        self._clients[(loop, keep_alive)] = (client, keeper)
        await keeper.__anext__()  # first iteration: the loop starts tracking it
        return client

    async def aclose(self) -> None:
        """Close the clients opened on the running loop, if any.

        A client opened on another loop is closed when that loop shuts down.
        """
        loop = asyncio.get_running_loop()
        for key in [key for key in list(self._clients) if key[0] is loop]:
            entry = self._clients.pop(key, None)
            if entry is not None:
                await entry[1].aclose()


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def describe_endpoint(url: str) -> dict[str, Any]:
    """``{"scheme", "host", "port", "via_proxy"}`` for ``url``.

    ``via_proxy`` follows ``urllib.request.getproxies()`` / ``proxy_bypass()``
    (the environment's proxy variables, as urllib reads them); httpx reads
    ``NO_PROXY`` itself and can decide otherwise for some patterns, and an
    injected client's own proxy configuration is not visible here.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    proxies = urllib.request.getproxies()
    proxied = bool(proxies.get(scheme) or proxies.get("all"))
    return {
        "scheme": scheme,
        "host": host,
        "port": parts.port or _DEFAULT_PORTS.get(scheme),
        "via_proxy": proxied and not urllib.request.proxy_bypass(host),
    }


_TARGETS_DIR = os.path.dirname(os.path.abspath(__file__))
#: Files outside this package that call ``warn_if_cleartext`` for their own client.
_OTHER_CALLER_FILES = frozenset({os.path.join(os.path.dirname(_TARGETS_DIR), "decision_judge.py")})


def _in_library(filename: str) -> bool:
    path = os.path.abspath(filename)
    return os.path.dirname(path) == _TARGETS_DIR or path in _OTHER_CALLER_FILES


def _caller_stacklevel() -> int:
    """The ``stacklevel`` that points the caller's warning at the first frame outside the library.

    A target or decision judge built through a classmethod
    (``DecisionTarget.ollama``, ``ASRTarget.openai``,
    ``DecisionJudgeClient.ollama``) is one frame deeper than one built
    directly, so a fixed level would point into the library.
    """
    level = 1
    frame = sys._getframe(1)
    while frame is not None and _in_library(frame.f_code.co_filename):
        frame = frame.f_back
        level += 1
    return level


def warn_if_cleartext(url: str, role: str = "target") -> None:
    """Warn when ``url`` is plain http to a host other than loopback.

    ``role`` names the sender in the message: ``"target"`` or ``"judge"``.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() == "http" and not _is_loopback(parts.hostname or ""):
        warnings.warn(
            f"{role} endpoint http://{parts.hostname} uses plain http: requests "
            "and responses to it are not encrypted",
            UserWarning,
            stacklevel=_caller_stacklevel(),
        )


def with_endpoint(raw: Any, url: str) -> dict[str, Any]:
    """``raw`` with an ``endpoint`` block added; provider fields are never overwritten.

    A dict without an ``endpoint`` key gets one; anything else is wrapped as
    ``{"response": raw, "endpoint": ...}``.
    """
    endpoint = describe_endpoint(url)
    if isinstance(raw, dict) and "endpoint" not in raw:
        return {**raw, "endpoint": endpoint}
    return {"response": raw, "endpoint": endpoint}
