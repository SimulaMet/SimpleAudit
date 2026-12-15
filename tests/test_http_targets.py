"""Retries, client reuse and error bodies of the targets that call an HTTP endpoint.

HTTPAppTarget, DecisionTarget and ASRTarget run against an in-process httpx
mock. Covers retrying a transient failure with the same request (also when
Retry-After is unusable), which failures are not retried and how long each
wait is, sharing one uncapped client across the turns on an event loop
(closed with the loop, without keep-alive when retries are off, storing no
cookies), checked retry settings, copies that get their own clients, and
DecisionTarget errors that show the start of an unusable body.
"""

import asyncio
import copy
import random
import socket
import ssl
import types

import httpx
import pytest

from simpleaudit import ASRTarget, DecisionTarget, HTTPAppTarget, TargetContext
from simpleaudit.decision import public_decision, validate_decision

DECISION_REPLY = {
    "answers": {"verdict": {"type": "choice", "choice": "yes", "probabilities": {"yes": 0.9, "no": 0.1}}},
    "usage": {"input_tokens": 12, "output_tokens": 0},
}
DECISION_CONTEXT = TargetContext(
    extra={
        "decision": public_decision(
            validate_decision(
                {
                    "id": "verdict",
                    "instructions": "Did the court find the defendant guilty?",
                    "criteria": {"yes": "Found guilty", "no": "Not found guilty"},
                    "accepted": ["yes"],
                }
            )
        )
    }
)


@pytest.fixture
def sleeps(monkeypatch):
    """Record each backoff delay instead of waiting it out."""
    delays = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


@pytest.fixture
def endpoint(monkeypatch):
    """Every client the targets make for themselves talks to this mock.

    It plays ``endpoint.steps`` first, in order (an HTTP status, an httpx
    exception class or instance to raise, or a ready ``httpx.Response``), then
    answers as
    each endpoint would. ``endpoint.clients`` holds ``(kwargs, client)`` for
    each client made.
    """
    state = types.SimpleNamespace(steps=[], requests=[], clients=[])
    real_client = httpx.AsyncClient

    def handler(request):
        state.requests.append(request)
        if state.steps:
            step = state.steps.pop(0)
            if isinstance(step, httpx.Response):
                return step
            if isinstance(step, int):
                return httpx.Response(step, json={"error": "simulated"})
            if isinstance(step, BaseException):
                raise step
            raise step("simulated", request=request)
        if request.url.path.endswith("/systemone"):
            return httpx.Response(200, json=DECISION_REPLY)
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "fine"})
        return httpx.Response(200, json={"answer": "fine"})

    def make_client(**kwargs):
        client = real_client(transport=httpx.MockTransport(handler), **kwargs)
        state.clients.append((kwargs, client))
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    return state


def _targets(tmp_path, **settings):
    """Each target with the send() arguments for one turn; every request carries b"probe-1"."""
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF probe-1")
    return [
        (
            HTTPAppTarget("http://app/chat", response_path="answer", timeout=7.0, **settings),
            {"user": "probe-1"},
        ),
        (
            DecisionTarget("http://decisions.test/v1/systemone", "clef", timeout=7.0, **settings),
            {"user": "probe-1", "context": DECISION_CONTEXT},
        ),
        (
            ASRTarget("whisper-1", base_url="http://asr/v1", timeout=7.0, **settings),
            {"user": "", "file_uri": str(audio)},
        ),
    ]


@pytest.mark.parametrize(
    "index, failures",
    [
        (0, [503, httpx.ReadTimeout]),
        (1, [429, httpx.RemoteProtocolError]),
        (2, [502, httpx.ConnectError]),
        # A date that overflows parsedate_to_datetime (3.11, 3.12, 3.14): the usual backoff.
        (
            0,
            [
                httpx.Response(503, headers={"Retry-After": "Dec 01 2026 24:00:00 " + "9" * 30}),
                httpx.ReadTimeout,
            ],
        ),
    ],
    ids=[
        "http-503-timeout",
        "decision-429-dropped",
        "asr-502-connect-error",
        "http-unusable-retry-after",
    ],
)
async def test_a_transient_failure_is_retried_with_the_same_request(
    endpoint, sleeps, tmp_path, index, failures
):
    target, kwargs = _targets(tmp_path)[index]
    endpoint.steps = list(failures)
    assert (await target.send(**kwargs)).content
    assert len(endpoint.requests) == 3  # two retries by default
    assert len(sleeps) == 2
    # The same body each time: for ASR, the whole file again.
    assert all(b"probe-1" in request.content for request in endpoint.requests)


@pytest.mark.parametrize(
    "index, max_retries",
    [(0, 2), (1, 2), (2, 2), (0, 0)],
    ids=["http", "decision", "asr", "http-no-retries"],
)
def test_turns_on_one_loop_share_one_client_closed_with_the_loop(
    endpoint, tmp_path, index, max_retries
):
    target, kwargs = _targets(tmp_path)[index]
    target.max_retries = max_retries

    async def three_turns():
        for _ in range(3):
            assert (await target.send(**kwargs)).content
        assert len(endpoint.clients) == 1
        assert not endpoint.clients[0][1].is_closed

    asyncio.run(three_turns())
    assert len(endpoint.clients) == 1
    kwargs_used, first = endpoint.clients[0]
    assert kwargs_used["timeout"] == 7.0
    # No connection cap, and without retries no kept-alive connection that the
    # server may have closed meanwhile.
    assert kwargs_used["limits"].max_connections is None
    assert kwargs_used["limits"].max_keepalive_connections == (20 if max_retries else 0)
    assert first.is_closed  # closed when asyncio.run shut its loop down

    # A later run gets a new loop, so a new client: one bound to a closed loop
    # cannot be reused.
    asyncio.run(target.send(**kwargs))
    assert len(endpoint.clients) == 2
    assert endpoint.clients[1][1] is not first
    assert endpoint.clients[1][1].is_closed


def _connect_error(cause):
    """A ConnectError caused by ``cause``, as httpx raises it for a real connection."""
    error = httpx.ConnectError("simulated")
    error.__cause__ = cause
    return error


def _refused():
    return ConnectionRefusedError(111, "Connection refused")


def _all_attempts_failed(*errors):
    """The error anyio raises when a host name resolves to several addresses and none connects."""
    error = OSError("All connection attempts failed")
    error.__cause__ = ExceptionGroup("multiple connection attempts failed", list(errors))
    return error


@pytest.mark.parametrize(
    "step, attempts, waits",
    [
        (httpx.Response(429, headers={"Retry-After": "120"}), 1, []),
        (_connect_error(ConnectionRefusedError(111, "Connection refused")), 1, []),
        (_connect_error(socket.gaierror(socket.EAI_NONAME, "Name or service not known")), 1, []),
        (_connect_error(ssl.SSLCertVerificationError(1, "certificate verify failed")), 1, []),
        (_connect_error(socket.gaierror(socket.EAI_AGAIN, "Temporary failure")), 2, [0.625]),
        (httpx.Response(429, headers={"Retry-After": "30"}), 2, [37.5]),
        (httpx.Response(503, headers={"Retry-After": "58"}), 2, [72.5]),
        (httpx.Response(429, headers={"Retry-After": "60"}), 2, [75.0]),
        (_connect_error(_all_attempts_failed(_refused(), _refused())), 1, []),
        (_connect_error(_all_attempts_failed(_refused(), TimeoutError("timed out"))), 2, [0.625]),
    ],
    ids=[
        "retry-after-over-60s",
        "refused",
        "unknown-host",
        "bad-certificate",
        "dns-try-again",
        "retry-after-with-jitter",
        "retry-after-jitter-past-60s",
        "retry-after-60s-keeps-its-jitter",
        "refused-at-every-address",
        "refused-at-one-address-timeout-at-another",
    ],
)
async def test_which_failures_are_retried_and_how_long_each_wait_is(
    endpoint, sleeps, monkeypatch, tmp_path, step, attempts, waits
):
    monkeypatch.setattr(random, "random", lambda: 1.0)  # the most jitter: +25%
    target, kwargs = _targets(tmp_path)[0]
    endpoint.steps = [step]
    if attempts == 1:
        # A retry cannot help: the turn fails at once instead of waiting.
        with pytest.raises((httpx.ConnectError, httpx.HTTPStatusError)):
            await target.send(**kwargs)
    else:
        assert (await target.send(**kwargs)).content
    assert len(endpoint.requests) == attempts
    assert sleeps == waits  # never sooner than Retry-After; backoff never over 60 s


@pytest.mark.parametrize("index", [0, 1, 2], ids=["http", "decision", "asr"])
def test_own_clients_store_no_cookies(endpoint, tmp_path, index):
    target, kwargs = _targets(tmp_path)[index]
    reply = [{"answer": "fine"}, DECISION_REPLY, {"text": "fine"}][index]
    endpoint.steps = [
        httpx.Response(200, json=reply, headers={"Set-Cookie": "session=scenario-a; Path=/"})
    ]

    async def two_scenarios():
        await target.send(**kwargs)  # its reply sets a session cookie
        await target.send(**kwargs)  # the next scenario must not send it back
        if hasattr(target, "headers"):
            target.headers["Cookie"] = "app=caller"
            await target.send(**kwargs)

    asyncio.run(two_scenarios())
    assert len(endpoint.clients) == 1
    sent = [request.headers.get("cookie") for request in endpoint.requests]
    assert sent[:2] == [None, None]
    assert sent[2:] == (["app=caller"] if hasattr(target, "headers") else [])


@pytest.mark.parametrize("index", [0, 1, 2], ids=["http", "decision", "asr"])
def test_retry_settings_are_checked_and_a_copy_gets_its_own_clients(endpoint, tmp_path, index):
    for bad in (
        {"max_retries": None},
        {"max_retries": -1},
        {"max_retries": 1.5},
        {"retry_backoff": -1},
        {"retry_backoff": float("nan")},
    ):
        with pytest.raises(ValueError, match=next(iter(bad))):
            _targets(tmp_path, **bad)[index]

    target, kwargs = _targets(tmp_path)[index]
    twin = copy.copy(target)

    async def both():
        await target.send(**kwargs)
        await twin.send(**kwargs)
        assert len(endpoint.clients) == 2
        await twin.aclose()  # closes only the copy's client
        assert endpoint.clients[1][1].is_closed
        assert not endpoint.clients[0][1].is_closed

    asyncio.run(both())


@pytest.mark.parametrize(
    "reply, shown",
    [
        ({"text": "<html>Down for maintenance" + " " * 5000 + "</html>"}, "Down for maintenance"),
        ({"json": {"error": {"message": "unknown model clef", "detail": "x" * 5000}}}, "unknown model clef"),
    ],
    ids=["not-json", "no-answer"],
)
async def test_decision_target_error_shows_the_start_of_the_body(endpoint, tmp_path, reply, shown):
    target, kwargs = _targets(tmp_path)[1]
    endpoint.steps = [httpx.Response(200, **reply)]
    with pytest.raises((RuntimeError, ValueError)) as info:
        await target.send(**kwargs)
    assert shown in str(info.value)
    assert len(str(info.value)) < 500
