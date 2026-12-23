"""Single-turn speech transcription over the OpenAI-compatible audio API."""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ._http import (
    LoopClients,
    check_retry_settings,
    copy_without_clients,
    send_with_retries,
    warn_if_cleartext,
    with_endpoint,
)
from .base import TargetContext, TargetResponse

#: Upload extensions kept in the neutral filename: the formats OpenAI lists for
#: ``POST /audio/transcriptions`` (flac, mp3, mp4, mpeg, mpga, m4a, oga, ogg,
#: wav, webm) and the common formats in OpenRouter's speech-to-text guide (adds aac).
_AUDIO_EXTENSIONS = frozenset(
    {".aac", ".flac", ".m4a", ".mp3", ".mp4", ".mpeg", ".mpga", ".oga", ".ogg", ".wav", ".webm"}
)


def _upload_name(path: Path) -> str:
    """``audio`` plus the lowercased extension if it is a listed audio format, else ``audio``.

    A suffix outside :data:`_AUDIO_EXTENSIONS` may be part of a name
    (``Per.Olsen``), so it is not uploaded.
    """
    suffix = path.suffix.lower()
    return "audio" + suffix if suffix in _AUDIO_EXTENSIONS else "audio"



_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")

class ASRTarget:
    """Upload one local audio file to ``POST /audio/transcriptions``.

    ``base_url`` includes the API version (e.g. /v1 or /api/v1). Only explicit
    transcription options are sent; prompts, documents and references are not.
    An injected async httpx client remains owned by its caller; without one,
    the target keeps a client per event loop, with no connection cap and no
    stored cookies, closed when the loop shuts down or by ``aclose()`` (await
    it first if you close your own loop without ``shutdown_asyncgens()``).

    HTTP 408, 429, 5xx (but not 501, 505 or 511), timeouts and dropped
    connections are retried ``max_retries`` times with backoff
    (``retry_backoff * 2**attempt`` seconds or the server's ``Retry-After``,
    plus up to 25% jitter, at most 60 s per wait, or 75 s after a
    ``Retry-After``). Any other 4xx, a
    ``Retry-After`` over 60 s, an unknown host, a refused connection and a
    certificate that fails verification fail at once. A retry resends the
    same form fields, file contents, authorization and trace headers; httpx
    picks a new multipart boundary for each attempt, so the raw body differs. A retried upload can reach the endpoint twice. A
    turn can take up to roughly ``(max_retries + 1) * timeout`` plus the
    waits, about 17 minutes with the defaults, and longer if the endpoint
    reads the upload or sends its reply slowly: httpx applies ``timeout`` to
    each phase of a request (connecting, sending, each read), not to the
    whole request. ``max_retries=0`` sends each file once, on a new
    connection.
    """

    max_turns = 1
    preserve_content = True
    default_prompt = "Transcribe the recording."
    #: "" is a transcript (silence), not a failed call: the judge grades it
    #: against the reference instead of the run recording ERROR.
    empty_is_answer = True

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        timeout: float = 300,
        options: dict[str, Any] | None = None,
        client: Any = None,
        max_retries: int = 2,
        retry_backoff: float = 0.5,
    ) -> None:
        check_retry_settings(max_retries, retry_backoff)
        self.model = model
        self.url = base_url.rstrip("/") + "/audio/transcriptions"
        warn_if_cleartext(self.url)
        self.api_key = api_key
        self.timeout = timeout
        self.options = dict(options or {})
        self._client = client
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._own_clients = LoopClients()

    @classmethod
    def openai(cls, model: str = "whisper-1", **kwargs: Any) -> ASRTarget:
        kwargs.setdefault("api_key", os.environ.get("OPENAI_API_KEY"))
        return cls(model, **kwargs)

    @classmethod
    def openrouter(cls, model: str, **kwargs: Any) -> ASRTarget:
        kwargs.setdefault("api_key", os.environ.get("OPENROUTER_API_KEY"))
        kwargs.setdefault("base_url", "https://openrouter.ai/api/v1")
        return cls(model, **kwargs)

    async def send(
        self,
        *,
        user: str,
        file_uri: str | Path | list[str] | None = None,
        params: dict[str, Any] | None = None,
        context: TargetContext | None = None,
        system: str | None = None,
        history: list[dict[str, Any]] | None = None,
        documents: list[str | dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> TargetResponse:
        if file_uri is None:
            file_uri = next(
                (
                    m.get("file_uri")
                    for m in reversed(history or [])
                    if m.get("role") == "user" and m.get("file_uri")
                ),
                None,
            )
        if isinstance(file_uri, (str, Path)):
            uris = [str(file_uri)]
        elif isinstance(file_uri, (list, tuple)):
            uris = file_uri
        else:
            uris = None
        if not uris or len(uris) != 1:
            raise ValueError("ASRTarget requires exactly one local audio file in file_uri")
        raw = str(uris[0])
        # A Windows drive path ("C:\\a.wav") parses as scheme "c"; it is a path.
        uri = urlparse("" if _WINDOWS_DRIVE.match(raw) else raw)
        if uri.scheme not in ("", "file") or uri.netloc not in ("", "localhost"):
            raise ValueError("ASRTarget accepts local paths or file:// URIs only")
        path = Path(unquote(uri.path) if uri.scheme else raw)
        allowed = {
            "language",
            "prompt",
            "temperature",
            "response_format",
            "timestamp_granularities[]",
        }
        if set(self.options) - allowed:
            raise ValueError(f"Unsupported transcription options: {sorted(set(self.options) - allowed)}")
        # Per-run params are merged from the auditor-wide params meant for
        # every model (max_tokens, ...). Keys a transcription call does not
        # take are dropped rather than failing every scenario.
        # "model" and "file" are still refused outright: overriding them would
        # silently transcribe with another model or another file.
        forbidden = {"model", "file"} & set(params or {})
        if forbidden:
            raise ValueError(f"Unsupported transcription options: {sorted(forbidden)}")
        run_params = {k: v for k, v in (params or {}).items() if k in allowed}
        options = {**self.options, **run_params}
        if options.get("response_format", "json") not in ("json", "verbose_json", "diarized_json"):
            raise ValueError("ASRTarget requires a JSON response format")
        data = {"model": self.model, "response_format": "json", **options}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        if context:
            headers.update(context.trace_headers)
        # Read off the event loop; the bytes are sent again as is on a retry.
        audio = await asyncio.to_thread(path.read_bytes)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        client = self._client
        if client is None:
            client = await self._own_clients.get(
                timeout=self.timeout, keep_alive=self.max_retries > 0
            )
        response = await send_with_retries(
            lambda: client.post(
                self.url,
                data=data,
                headers=headers,
                # Neutral name: the local filename stays local.
                files={"file": (_upload_name(path), audio, mime)},
                timeout=self.timeout,
            ),
            max_retries=self.max_retries,
            retry_backoff=self.retry_backoff,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
            raise ValueError("Transcription response must contain a string 'text' field")
        return TargetResponse(content=payload["text"], raw=with_endpoint(payload, self.url))

    def __copy__(self) -> ASRTarget:
        # Without this, a shallow copy would share this target's own clients.
        return copy_without_clients(self)

    async def aclose(self) -> None:
        """Close the client this target opened on the running loop; an injected one stays open."""
        await self._own_clients.aclose()
