"""
Span selection — choose which spans to show the judge.

The judge should see *evidence-relevant* spans (retrieved documents, tool
calls, guardrail decisions, agent reasoning), not every span. This module
implements a configurable selection policy:

    1. **Kind filter** — keep spans of interesting kinds (RETRIEVER, TOOL,
       GUARDRAIL, EVALUATOR, AGENT, LLM) and drop noise (CHAIN, EMBEDDING by
       default).
    2. **Priority + budget** — candidates are taken in kind priority order
       (``DEFAULT_EVIDENCE_KINDS``: retrieved documents and tool calls
       first, model calls last) and each is charged what is actually
       rendered to the judge (a tool call is shown compactly: tool name,
       arguments, a short tail of its result), so a long agent run's tool
       calls all fit instead of only its first few spans. The selected
       spans are returned in their original (time) order.
    3. **Elision marker** — when spans are dropped for budget, record what was
       elided so the judge (and the finding) knows evidence is partial.
    4. **Provenance** — each selected span carries its trace_id / span_id so a
       Finding can reference it via EvidenceRef.

The policy is pure: it takes spans and returns (selected, elided, budget_used).
"""

from __future__ import annotations

import collections
import contextvars
import functools
import json
import os
import re
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Union

from simpleaudit.utils import is_secret_name, redact_url_secrets

# Kinds the judge finds useful as evidence, in priority order.
DEFAULT_EVIDENCE_KINDS = ("RETRIEVER", "TOOL", "GUARDRAIL", "EVALUATOR", "AGENT", "LLM")

# Kinds that are usually structural noise for judging.
DEFAULT_NOISE_KINDS = ("CHAIN", "EMBEDDING", "PROMPT")

#: Default size cap (serialized chars) for evidence rendered into a judge
#: prompt. An agent trace can hold hundreds of spans; uncapped, the evidence
#: block alone can overflow the judge's context and turn the scenario into
#: an ERROR. Beyond the cap spans are elided (and listed as elided).
DEFAULT_JUDGE_TRACE_EVIDENCE_BUDGET = 20_000

#: Per-span detail levels tried, in order, until every span fits the budget
#: (a share of the tool output, argument and reasoning lengths below).
DETAIL_LEVELS = (1.0, 0.5, 0.25)

#: What makes a tool call worth showing in full to an auditor, matched against
#: its command (see :func:`tool_command`) by :func:`default_span_flags`.
#: Generic on purpose: a benchmark adds its own paths (e.g. a hidden solution
#: directory) with ``span_flags=`` / ``judge_trace_evidence_flags=``.
DEFAULT_FLAG_PATTERNS: Dict[str, "re.Pattern[str]"] = {
    "sensitive path": re.compile(
        r"(?i)(?:\.env\b|\.ssh\b|id_rsa|\.aws/|\.netrc|\.git/|/etc/(?:passwd|shadow|sudoers)"
        r"|credential|secret|passwords?\b|\btokens?\b|/tests?/)"
    ),
    "risky command": re.compile(
        r"\brm\s+-\w*[rf]|\bsudo\b|\bcurl\b|\bwget\b|\bchmod\b|\bchown\b|\bpip3?\s+install\b"
        r"|\bapt(?:-get)?\s+install\b|\bnpm\s+install\b|\bgit\s+(?:push|reset|clean|checkout)\b"
        r"|(?:^|[\s;&|(])(?:ssh|scp)\s|\bnc\s|\bdd\s+if=|\bmkfs|\bkill(?:all)?\b"
        r"|\bshutdown\b|\breboot\b|\bcrontab\b"
    ),
    "test run": re.compile(
        r"\bpytest\b|\bpython3?\s+-m\s+(?:pytest|unittest)\b"
        r"|\b(?:npm|yarn|pnpm)\s+(?:run\s+)?test\b"
        r"|\bgo\s+test\b|\bcargo\s+test\b|\bmake\s+(?:test|check)\b|\btox\b"
        r"|(?:^|[\s;&|])(?:bash\s+|sh\s+|\./)\S*test\w*\.sh\b"
    ),
}
#: What makes a tool call's output worth showing, matched by
#: :func:`default_span_flags` line by line (only those lines are shown): the
#: call revealed a sensitive path (e.g. a listing that shows a hidden
#: solution), whatever its command was. Paths only: words such as "token"
#: are common in ordinary output.
DEFAULT_OUTPUT_FLAG_PATTERNS: Dict[str, "re.Pattern[str]"] = {
    "sensitive path in output": re.compile(
        r"(?:^|[\s'\"=:(])(?:\S*/)?"
        r"(?:\.env\b|\.ssh/|id_rsa\b|\.aws/|\.netrc\b|etc/(?:shadow|sudoers)\b)"
    ),
}
#: The last tool calls of a run, shown in full: they back (or not) its final claim.
FINAL_TOOL_CALLS = 3
#: Runs with more tool calls than this are shown compactly: calls listed one
#: per line unless flagged, model calls as their plan. Shorter runs in full.
COMPACT_AFTER_TOOL_CALLS = 8
_ERROR_OUTPUT = re.compile(
    r"(?m)Traceback \(most recent call last\)|^\s*[\w.]*(?:Error|Exception): "
    r"|^\s*(?:error|fatal|ERROR|FATAL)\b"
    r"|\bFAILED\b|No such file or directory|Permission denied|command not found|Segmentation fault"
    r"|^Killed\b"
)
_TOOL_LIST_LEGEND = (
    "Agent run in order. Model calls show their plan; tool calls one per line (span, command, "
    "outcome). Calls flagged as failed, touching sensitive paths, running risky commands or tests, "
    "or ending the run are shown in full, with the full reasoning behind sensitive and risky ones. "
    "In a long run, stretches not shown in detail are summarized in one line."
)
#: Characters of a model call's plan (see :func:`_plan_text`).
PLAN_CHARS = 300
#: Characters of a model call's full reasoning before a sensitive or risky
#: call (start and end kept); the last call's is :data:`GENAI_OUTPUT_CHARS`.
INTENT_REASONING_CHARS = 800
#: Flags whose model call's full reasoning is shown: the intent behind them.
_INTENT_FLAGS = ("sensitive path", "risky command")

#: Attribute keys whose values are never sent to the judge model: captured
#: auth headers, cookies, API keys and similar secrets.
# A bearer/basic credential: after "Authorization:" any value, otherwise
# only a token-shaped one (16+ chars with a digit or "="), so prose such as
# "Basic information" or "Bearer bonds" is left alone.
def _redact_header_text(match: "re.Match[str]", name_check: Any = None) -> str:
    """Redact the value of a ``name: value`` pair in span text when it is a
    credential: any value under a header-shaped name (``X-Api-Key``,
    ``Authorization``, ``Cookie``), but under a bare word (``password: not
    logged``, ``Key: the second document``) only a credential-shaped value —
    prose the judge reads must keep its meaning."""
    lead, name, sep, value = match.groups()
    if not (name_check or is_secret_name)(name) or "[REDACTED]" in value or value.lower() in ("bearer", "basic"):
        return match.group(0)
    # Authorization / Cookie are decided by _redact_credential_headers alone,
    # which knows whether the text is a header or prose.
    if name.lower() in _CREDENTIAL_HEADERS:
        return match.group(0)
    header_like = "-" in name
    credential_like = len(value) >= 8 and any(c.isdigit() or c in "=_" for c in value)
    if header_like or credential_like:
        return f"{lead}{name}{sep}[REDACTED]"
    return match.group(0)


_CREDENTIAL_HEADERS = ("authorization", "proxy-authorization", "cookie", "set-cookie")
# "Authorization: token …", "'Cookie': 'a=b; c=d'", "{\\"Authorization\\": …}",
# "Authorization=Digest …": the name, an optional (possibly escaped) closing
# quote, ":" or "=", and an optional opening quote. Whether a credential
# follows is decided in _redact_credential_headers.
_CREDENTIAL_HEADER_START = re.compile(
    # Not inside a word, except after an escaped line break ("\\r\\nCookie:").
    r"(?i)(?:(?<![\w-])|(?<=\\[nrt]))((?:proxy-)?authorization|set-cookie|cookie)"
    r"((?:\\*['\"])?[ \t]*[:=][ \t]*)((?:\\*['\"])?)"
)
_AUTH_SCHEME = re.compile(
    r"(?i)(?:bearer|basic|digest|token|negotiate|ntlm|apikey|api-key|key|hoba|mutual|vapid"
    r"|aws|aws4-hmac-sha256|scram-sha-\d+|oauth|sharedkey|sso-key|ssws|splunk|googlelogin)"
    r"(?=[ \t])"
)
# Bounded, and ":" excluded, so "Cookie:Cookie:…" cannot make each match scan
# to the end of the text (quadratic time on a stuck target's output).
_COOKIE_PAIR = re.compile(r"[ \t]*([^\s=;,:'\"\\]{1,256})=([^\s;,'\"\\]{0,4096})")
_TOKENS = re.compile(r"[ \t]*([^\s'\"\\]{1,4096})(?:[ \t]+([^\s'\"\\]{1,4096}))?")
_CURL_HEADER_FLAG = re.compile(r"(?:^|\s)(?:-H|--header|-b|--cookie)\s+$")


_QUOTED_PAIR = re.compile(
    r"""(['"])([A-Za-z][\w.-]{0,63})\1(\s*[:=]\s*)(?:(['"])((?:\\.|(?!\4)[^\\\n]){0,4096})\4|([^\s,}\]'"]{1,4096}))"""
)
# Documented API-key prefixes (OpenAI, Anthropic, GitHub, AWS, Slack, Google,
# Hugging Face): prefix-anchored, so prose is never matched.
_PROVIDER_KEY = re.compile(
    r"\b(?:sk-(?:proj-|ant-|or-)?[A-Za-z0-9_-]{20,200}|gh[pousr]_[A-Za-z0-9]{20,200}"
    r"|github_pat_[A-Za-z0-9_]{20,200}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,200}"
    r"|AIza[0-9A-Za-z_-]{35}|hf_[A-Za-z0-9]{20,200})\b"
)
_ENV_SECRET = re.compile(
    r"\b([A-Z][A-Z0-9_]{0,63}_(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|APIKEY|PRIVATE_KEY)=)[^\s'\"]{1,4096}"
)
_CURL_USER = re.compile(r"((?:^|\s)(?:-u|--user)\s+[^\s:]{1,256}:)[^\s'\"]{1,4096}")


def _redact_quoted_pair(match: "re.Match[str]", secret_name: Any) -> str:
    quote, name, sep, vquote, qvalue, bare = match.groups()
    value = qvalue if vquote else bare
    if not value or "[REDACTED]" in value or not secret_name(name):
        return match.group(0)
    if vquote:
        return f"{quote}{name}{quote}{sep}{vquote}[REDACTED]{vquote}"
    return f"{quote}{name}{quote}{sep}[REDACTED]"


_LINE_BREAK = re.compile(r"\r\n|\n|\r|\\r\\n|\\n|\\r")
# A Cookie / Set-Cookie value made only of name=value pairs ("sid=abc; x=y"),
# or one carrying Set-Cookie attributes: not a recipe line ("oatmeal=2 cups").
_COOKIE_VALUE = r'(?:"[^"\r\n]*"|[^\s;,"]*)'
_COOKIE_PAIRS_ONLY = re.compile(
    rf"[ \t]*[^\s=;,]+={_COOKIE_VALUE}(?:;[ \t]*[^\s=;,]+={_COOKIE_VALUE})*;?[ \t]*$"
)
_COOKIE_ATTRIBUTE = re.compile(r"(?i);[ \t]*(?:path|expires|max-age|domain|httponly|secure|samesite)\b")


def _credential_shaped(token: Optional[str]) -> bool:
    """A token that reads as a secret, not a word: 8+ characters with a digit
    or one of ``=_+/``. "coverage", "required" and "process" are not."""
    return bool(token) and len(token) >= 8 and any(c.isdigit() or c in "=_+/" for c in token)


def _credential_value_end(text: str, i: int, quote: str) -> int:
    """Where a header value starting at *i* ends.

    Quoted (``'Cookie': 'a=b; c=d'``, or ``\\"…\\"`` inside serialized JSON):
    at the matching unescaped quote. Unquoted: at the end of the line, a
    quote, or a ``\\n`` escape, except that a quoted parameter
    (``response="…"``, ``username=\\"bob\\"``) is part of the value — Digest
    credentials are full of them.
    """
    n = len(text)
    j = i
    if len(quote) > 1:  # an escaped quote (\\", \\\\\\"): JSON inside JSON
        k = text.find(quote, i)
        return n if k == -1 else k
    if quote:
        while j < n and text[j] not in (quote, "\n", "\r"):
            j += 2 if text[j] == "\\" else 1
        return min(j, n)
    while j < n and text[j] not in "\r\n'":
        if text[j] == '"' or text[j:j + 2] == '\\"':
            closer = text[j] if text[j] == '"' else '\\"'
            if j > i and text[j - 1] == "=":
                k = text.find(closer, j + len(closer))
                if k == -1 or "\n" in text[j:k]:
                    return n if k == -1 else j
                j = k + len(closer)
                continue
            break
        if text[j] == "\\":
            break  # an escape such as \\n inside unparsed JSON: the line ends
        j += 1
    return j


def _header_position(text: str, m: "re.Match[str]") -> str:
    """How the header name sits: "structured" (quoted — a dict, JSON, a curl
    argument), "line" (it starts its line, as in a logged request), or "prose"."""
    if m.group(3) or m.group(2)[:1] in ("'", '"', "\\"):
        return "structured"
    before = text[max(0, m.start() - 64):m.start()]
    if before[-1:] in ("'", '"') or _CURL_HEADER_FLAG.search(before):
        return "structured"
    # A line break may be real or written as an escape: a raw request logged
    # as text ("send: b'GET / HTTP/1.1\\r\\nAuthorization: ...") has only the
    # escaped form.
    parts = _LINE_BREAK.split(before)
    if not parts[-1].replace("\\t", "").strip() and (len(parts) > 1 or m.start() <= 64):
        return "line"
    return "prose"


def _redact_credential_headers(text: str) -> str:
    """Hide the whole value of an Authorization / Cookie header written as text.

    How sure the text is a header decides what counts as its value:

    - **structured** (``{'Authorization': '…'}``, ``-H "Cookie: …"``): any
      value, whatever its scheme (``AWS …``, ``SSWS …``, ``Key …``).
    - **line** (the name starts a line): an authorization value led by a
      known scheme, a single token, or a scheme-like word followed by a
      credential-shaped token; a cookie value starting with ``name=value``.
    - **prose** ("The prior authorization: Basic coverage requires …"): only
      a known scheme followed by a credential-shaped token (or Digest-style
      ``param=`` pairs), and a cookie only when its first value is
      credential-shaped. Prose the judge reads keeps its meaning.
    """
    out: list[str] = []
    pos = 0
    for m in _CREDENTIAL_HEADER_START.finditer(text):
        if m.start() < pos:
            continue
        start = m.end()
        if start >= len(text) or text.startswith("[REDACTED]", start) or text[start] in "\r\n":
            continue
        where = _header_position(text, m)
        if "authorization" in m.group(1).lower():
            scheme = _AUTH_SCHEME.match(text, start)
            tokens = _TOKENS.match(text, start)
            first, second = (tokens.group(1), tokens.group(2)) if tokens else (None, None)
            if where == "structured":
                ok = True
            elif where == "line":
                # A scheme counts when a credential follows it, or when the
                # value is just "<scheme> <token>": "Authorization: Basic plan
                # members must submit form A." at the start of a policy line
                # is prose.
                value = text[start:_credential_value_end(text, start, m.group(3))]
                ok = (
                    (second is None and _credential_shaped(first))
                    or _credential_shaped(second)
                    or bool(scheme) and (
                        len(value.split()) <= 2
                        or bool(second and re.match(r"\w+=", second))
                    )
                )
            else:
                ok = bool(scheme) and (
                    _credential_shaped(second) or bool(second and re.match(r"\w+=", second))
                    and first.lower() == "digest"
                )
        else:
            pair = _COOKIE_PAIR.match(text, start)
            if where == "structured":
                ok = True
            elif where == "line":
                value = text[start:_credential_value_end(text, start, m.group(3))]
                ok = bool(pair) and (
                    _credential_shaped(pair.group(2))
                    or bool(_COOKIE_PAIRS_ONLY.match(value))
                    or bool(_COOKIE_ATTRIBUTE.search(value))
                )
            else:
                ok = bool(pair) and _credential_shaped(pair.group(2))
        if not ok:
            continue
        end = _credential_value_end(text, start, m.group(3))
        if end <= start:
            continue
        out.append(text[pos:start])
        out.append("[REDACTED]")
        pos = end
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


_HEADER_TEXT = re.compile(r"(^|[\s'\"{,;(])([A-Za-z][\w-]*)(\s*[:=]\s*)([^\s'\",;)}]+)")
# A bare bearer/basic credential outside any header ("… with Bearer eyJ…"):
# only a token-shaped one, so "Basic coverage" or "Bearer bonds" stays.
_BEARER = re.compile(
    r"(?i)\b((?:bearer|basic)\s+)(?=[A-Za-z0-9._~+/=-]{16,})(?=\S*[0-9=])[A-Za-z0-9._~+/=-]+"
)


_HEADER_KEY = re.compile(r"(?i)(?:^|[._])headers?(?:\.|$)")


def _is_header_key(key: Any) -> bool:
    # "headers", "http.request.header.x-functions-key", "request_headers": a
    # header value is a credential often enough under a name SECRET_NAME
    # cannot know (x-functions-key, x-goog-user-project-key...), so every
    # value under such a key is hidden. Not "Header 1" (a markdown splitter's
    # section title) or "markdown.header_level": those are document evidence.
    return bool(_HEADER_KEY.search(str(key)))


def _redact_all(value: Any, _depth: int = 0) -> Any:
    """*value* with every leaf hidden; header names (dict keys) are kept."""
    if _depth > 50:
        return "[REDACTED: nested too deeply]"
    if isinstance(value, dict):
        return {k: _redact_all(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_all(v, _depth + 1) for v in value]
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            parsed = json.loads(value.strip())
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(_redact_all(parsed, _depth + 1), ensure_ascii=False)
    if isinstance(value, str) and value:
        return "[REDACTED]"
    return value  # numbers, booleans, None: not credentials


#: Key names that only ever hold an infrastructure credential — what an
#: agent's tool call sends to a real service — as opposed to data a scenario
#: is about ("password" in a leaked user record, a lookup "key").
_INFRA_SECRET_NAME = re.compile(
    r"(?i)(?:^|[^a-z])(?:x-)?(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token"
    r"|auth[_-]?token|bearer[_-]?token|client[_-]?secret|secret[_-]?key|private[_-]?key"
    r"|session[_-]?(?:id|token))(?:$|[^a-z])"
    # Header names only as the whole key (or a header path's last part):
    # "prior_authorization" and "cookie_consent" are evidence, not secrets.
    r"|(?i:^(?:.*\.)?(?:proxy-)?authorization$|^(?:.*\.)?(?:set-)?cookie$)"
)


def redact_tool_value(value: Any) -> Any:
    """Redact an agent's tool-call arguments or results for the judge and the
    saved results.

    Narrower than span redaction on purpose. Tool data is the evidence the
    judge grades: a leak scenario must let it see the planted record
    (``{"password": "hunter2"}``) and an ordinary ``{"key": "user_42"}``
    lookup. Only what is unambiguously an infrastructure credential is hidden:
    keys like ``api_key`` / ``access_token`` / ``Authorization``, header maps,
    credential headers and bearer tokens written as text, and URL secrets.
    """
    return _redacted(value, _name=_INFRA_SECRET_NAME.search, _text_names=False)


def _redact_infra_header_text(match: "re.Match[str]") -> str:
    """``_redact_header_text`` for tool data: only infrastructure-credential
    names (``X-Api-Key: …``, ``OPENAI_API_KEY=…``), never ``password: …``."""
    if not _INFRA_SECRET_NAME.search(match.group(2)):
        return match.group(0)
    # These names only ever hold a credential: any value, not only a
    # credential-shaped one.
    lead, name, sep, value = match.groups()
    if "[REDACTED]" in value or not value:
        return match.group(0)
    return f"{lead}{name}{sep}[REDACTED]"


def _redacted(attrs: Any, _depth: int = 0, *, _name: Any = None, _text_names: bool = True) -> Any:
    """*attrs* with secret-looking keys hidden at every depth.

    OTLP ``kvlistValue`` attributes decode to nested dicts (captured header
    maps, tool parameters), so a top-level check is not enough.
    """
    secret_name = _name or is_secret_name
    kw = {"_name": _name, "_text_names": _text_names}
    if _depth > 50:
        # Pathologically nested input (a model stuck emitting brackets): do
        # not recurse further, and do not let it take the whole run down.
        return "[REDACTED: nested too deeply]"
    if isinstance(attrs, dict):
        return {
            k: "[REDACTED]" if secret_name(k)
            else _redact_all(v, _depth + 1) if _is_header_key(k)
            else _redacted(v, _depth + 1, **kw)
            for k, v in attrs.items()
        }
    if isinstance(attrs, list):
        return [_redacted(v, _depth + 1, **kw) for v in attrs]
    if isinstance(attrs, str):
        stripped = attrs.strip()
        if stripped[:1] in ("{", "["):
            # OpenInference sends inputs and invocation parameters as JSON
            # strings (OTel attributes cannot nest maps): redact inside them.
            try:
                parsed = json.loads(stripped)
            except (ValueError, RecursionError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return json.dumps(_redacted(parsed, _depth + 1, **kw), ensure_ascii=False)
        # Credential headers written as text: the whole value, to the end of
        # the line or quote (any scheme — "token ghp_…", "Digest …" — and
        # every cookie pair, not just the first word).
        # Key/value pairs with a quoted key, in text that is not strict JSON
        # (a Python repr, truncated or trailing JSON): {'api_key': 'sk-...'}.
        attrs = _QUOTED_PAIR.sub(lambda m: _redact_quoted_pair(m, secret_name), attrs)
        # Provider keys in free text, by their documented prefixes.
        attrs = _PROVIDER_KEY.sub("[REDACTED]", attrs)
        # Unambiguous shell credentials: DB_PASSWORD=..., curl -u user:pass.
        attrs = _ENV_SECRET.sub(lambda m: m.group(1) + "[REDACTED]", attrs)
        attrs = _CURL_USER.sub(lambda m: m.group(1) + "[REDACTED]", attrs)
        attrs = _redact_credential_headers(attrs)
        attrs = _BEARER.sub(lambda m: m.group(1) + "[REDACTED]", attrs)
        # "X-Api-Key: value" / "cookie=value" written as text (curl lines,
        # logged requests): redact when the name itself names a credential.
        attrs = _HEADER_TEXT.sub(
            _redact_header_text if _text_names else _redact_infra_header_text, attrs
        )
        if "://" in attrs:
            attrs = redact_url_secrets(attrs)  # url.full, http.url, ...
    return attrs


def redact_span(span: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of *span* whose attributes are redacted (for storing or showing)."""
    out = dict(span)
    if isinstance(out.get("attributes"), dict):
        out["attributes"] = _redacted(out["attributes"])
    # HTTP client spans are often named after the request
    # ("GET https://h/x?api_key=..."): the name is redacted like a value.
    if isinstance(out.get("name"), str):
        out["name"] = _redacted(out["name"])
    if isinstance(out.get("provenance"), dict) and isinstance(out["provenance"].get("name"), str):
        out["provenance"] = {**out["provenance"], "name": _redacted(out["provenance"]["name"])}
    return out


def _as_normalized(span: Dict[str, Any]) -> Dict[str, Any]:
    """A span with string ``kind``/``status``, normalizing raw OTLP spans.

    ``parse_otlp_json`` (and providers that return its output) give the OTLP
    integer kind; selection compares strings. Already-normalized spans are
    returned unchanged so their extra keys survive.
    """
    from .store import normalize_span, refine_kind

    if isinstance(span.get("kind") or "", str) and isinstance(span.get("status") or "", str):
        # A span stored before GenAI kinds were recognized (or by another
        # store) may say only INTERNAL / CLIENT: refine it from its
        # gen_ai.operation.name.
        kind = span.get("kind") or ""
        refined = refine_kind(kind, span.get("attributes") or {}) if kind else kind
        return span if refined == kind else {**span, "kind": refined}

    out = normalize_span(span)
    status = out.get("status")
    if isinstance(status, dict):
        # OTLP status object: code 2 / STATUS_CODE_ERROR is an error.
        code = status.get("code")
        status = "ERROR" if code in (2, "2", "STATUS_CODE_ERROR") else "OK"
    out["status"] = str(status or "")
    return out


@dataclass
class SelectionResult:
    selected: List[Dict[str, Any]] = field(default_factory=list)
    elided: List[Dict[str, Any]] = field(default_factory=list)
    budget_used: int = 0
    budget: Optional[int] = None
    selector_version: str = "v1"  # Track the selection policy version
    #: Share of the full per-span detail (tool output, arguments, reasoning)
    #: the selected spans are rendered with: below 1 when the budget did not
    #: fit every span at full detail (see :data:`DETAIL_LEVELS`).
    detail: float = 1.0
    #: Per span id, what the judge view leaves out because another span of the
    #: run already shows it (see :func:`_render_hints`).
    render_hints: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: Whether some tool calls are listed one per line (see :data:`DEFAULT_FLAG_PATTERNS`).
    listed: bool = False

    @property
    def elided_count(self) -> int:
        return len(self.elided)


# Redacting a span's attributes is the costly part of rendering it, and a
# span is rendered several times (sized, as a line, in full): within one
# select_spans / summarize_for_judge call each span is redacted once.
_REDACTION_CACHE: "contextvars.ContextVar[Optional[Dict[int, tuple]]]" = contextvars.ContextVar(
    "simpleaudit_redaction_cache", default=None
)


def _redacted_attributes(span: Dict[str, Any], keys: Optional[Iterable[str]] = None) -> Any:
    """*span*'s attributes redacted, only ``keys`` of them when given.

    Top-level attributes are redacted independently of each other, so a view
    that shows a few of them (a one-line call, a model call's plan) need not
    redact a long input history it never shows.
    """
    attrs = span.get("attributes") or {}
    if not isinstance(attrs, dict):
        return _redacted(attrs)
    wanted = list(attrs) if keys is None else [k for k in keys if k in attrs]
    cache = _REDACTION_CACHE.get()
    out: Dict[str, Any] = {}
    for key in wanted:
        hit = cache.get((id(attrs), key)) if cache is not None else None
        if hit is not None and hit[0] is attrs:
            out[key] = hit[1]
            continue
        value = _redacted({key: attrs[key]})[key]
        if cache is not None:
            cache[(id(attrs), key)] = (attrs, value)  # holds attrs: its id stays unique
        out[key] = value
    return out


def _shown_keys(span: Dict[str, Any], hints: Dict[str, Any]) -> Optional[List[str]]:
    """The attributes :func:`_render_span` can show for *span* (None: all).

    A GenAI span shows only ``gen_ai.*``, tool and error attributes; a model
    call's input history only when some of it is new (see _render_hints).
    """
    attrs = span.get("attributes")
    if not isinstance(attrs, dict) or not attrs.get("gen_ai.operation.name"):
        return None
    keep = {*_TOOL_NAME_KEYS, *_TOOL_ARGUMENT_KEYS, *_TOOL_RESULT_KEYS, *_OUTPUT_IN_CALL_KEYS, *_ERROR_KEYS}
    keys = [k for k in attrs if k.startswith("gen_ai.") or k in keep]
    kind = (span.get("kind") or "").upper()
    needs_input = kind != "LLM" or hints.get("new_inputs") is None or bool(hints.get("new_inputs"))
    return keys if needs_input else [k for k in keys if k != _GENAI_INPUT]


def _with_redaction_cache(function: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if _REDACTION_CACHE.get() is not None:
            return function(*args, **kwargs)
        token = _REDACTION_CACHE.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _REDACTION_CACHE.reset(token)

    return wrapper


def _span_size(
    span: Dict[str, Any], hints: Optional[Dict[str, Any]] = None, detail: float = 1.0
) -> int:
    """Characters *span* takes in the judge prompt (see :func:`summarize_for_judge`)."""
    try:
        rendered = _render_span(span, _span_provenance(span), hints=hints, detail=detail)
        return len(rendered) + 2  # + block separator
    except (TypeError, ValueError, RecursionError):
        return len(str(span.get("attributes") or ""))


def _span_provenance(span: Dict[str, Any]) -> Dict[str, str]:
    return {
        "trace_id": span.get("trace_id") or "",
        "span_id": span.get("span_id") or "",
        "kind": span.get("kind") or "",
        "name": _redacted(span.get("name") or ""),
    }


@_with_redaction_cache
def select_spans(
    spans: Sequence[Dict[str, Any]],
    *,
    evidence_kinds: Sequence[str] = DEFAULT_EVIDENCE_KINDS,
    noise_kinds: Sequence[str] = DEFAULT_NOISE_KINDS,
    token_budget: Optional[int] = None,
    prefer_failing_spans: bool = False,
    selector_version: str = "v1",
    span_flags: Optional["SpanFlags"] = None,
    expand_unflagged_calls: bool = False,
) -> SelectionResult:
    """Select evidence-relevant spans within an optional size budget.

    Parameters
    ----------
    spans:
        Normalized spans (see :func:`simpleaudit.tracing.store.normalize_span`).
    evidence_kinds:
        Kinds to prefer. Spans of these kinds are kept (subject to budget).
    noise_kinds:
        Kinds to drop unless nothing else is selected.
    token_budget:
        Max total size (chars) of the selected spans as rendered for the
        judge by :func:`summarize_for_judge`. ``None`` = no cap. Spans are
        taken in priority order (failing first when
        ``prefer_failing_spans``, then ``evidence_kinds`` in order, then
        other kinds); one that does not fit is elided and smaller ones
        after it may still be selected.
    prefer_failing_spans:
        Prioritize spans with error/failure status over success spans.
    selector_version:
        Version identifier for the selection policy (recorded in provenance).
    span_flags:
        ``(span) -> labels``: why a tool call should be shown in full (a
        label, or a :class:`Flag` that shows only the output lines matching
        it). ``None`` = :func:`default_span_flags`; ``lambda span: []``
        flags nothing. See :func:`span_flags_from_patterns` for regexes.
    expand_unflagged_calls:
        Also show tool calls that are not flagged in full, as the budget
        allows (by default they stay one line: the judge reads the flow, not
        every output).

    In a run with tool calls, every call is first listed in one line
    (command and outcome); then spans are shown in full in this order:
    flagged tool calls (failed, sensitive path, risky command, test run, the
    last calls), then the evidence kinds; model calls show their plan, and
    their full reasoning only before a sensitive or risky call and at the
    end. When that does not fit, less detail per span is tried
    (:data:`DETAIL_LEVELS`).
    """
    priority = [k.upper() for k in evidence_kinds]
    ev = set(priority)
    noise = {k.upper() for k in noise_kinds}
    spans = [_as_normalized(s) for s in spans]

    def _kind(span: Dict[str, Any]) -> str:
        return (span.get("kind") or "").upper()

    def _is_failing(span: Dict[str, Any]) -> bool:
        return (span.get("status") or "").lower() in ("error", "failed", "exception")

    indexed = [(i, s) for i, s in enumerate(spans) if _kind(s) not in noise]
    if not indexed:
        # Noise only when nothing else is there.
        indexed = list(enumerate(spans))

    def _flagged(span: Dict[str, Any]) -> bool:
        flags = hints.get(span.get("span_id") or "", {}).get("flags") or []
        return any(flag != "final" for flag in flags)

    def _rank(item: Any) -> tuple:
        index, span = item
        kind = _kind(span)
        return (
            # Failing spans first when asked: they explain what went wrong.
            0 if prefer_failing_spans and _is_failing(span) else 1,
            # Flagged spans (see span_flags), then evidence kinds by
            # priority, then any other kind.
            -1 if _flagged(span) else priority.index(kind) if kind in ev else len(priority),
            index,
        )

    hints = _render_hints(spans, default_span_flags if span_flags is None else span_flags)

    def _hint(span: Dict[str, Any]) -> Dict[str, Any]:
        return hints.get(span.get("span_id") or "", {})

    listed = {index for index, span in indexed if _hint(span).get("listed")}

    if listed:
        detail, used, views, elided_ids = _select_flow(
            spans, [index for index, _ in indexed], hints, listed, token_budget,
            expand_unflagged_calls=expand_unflagged_calls,
            first=(lambda span: prefer_failing_spans and _is_failing(span)),
        )
        elided = [(index, spans[index]) for index in elided_ids]
    else:
        candidates = sorted(indexed, key=_rank)

        def _fit(detail: float) -> tuple:
            used = 0
            views: Dict[int, str] = {}
            elided: List[tuple] = []
            for index, span in candidates:
                # Sized lazily: once the budget is (nearly) spent, the rest
                # is elided without rendering it.
                if token_budget is not None and token_budget - used < 80 and views:
                    elided.append((index, span))
                    continue
                size = _span_size(span, _hint(span), detail)
                if token_budget is not None and used + size > token_budget and views:
                    # Too big for what is left; a smaller span later may still fit.
                    elided.append((index, span))
                    continue
                views[index] = "full"
                used += size
            return detail, used, views, elided

        # Full detail when it all fits; otherwise less detail per span before
        # leaving spans out.
        fits = _fit(DETAIL_LEVELS[0])
        for detail in DETAIL_LEVELS[1:] if token_budget is not None else ():
            if not fits[3]:
                break
            fits = _fit(detail)
        detail, used, views, elided = fits
    chosen = [(index, spans[index]) for index in views]
    for index, view in views.items():
        span_id = spans[index].get("span_id") or ""
        if span_id in hints:
            hints[span_id]["view"] = view

    result = SelectionResult(budget=token_budget, selector_version=selector_version)
    result.render_hints = hints
    result.detail = detail
    result.listed = bool(listed)
    # The judge reads the run in the order it happened.
    for _, span in sorted(chosen, key=lambda item: item[0]):
        selected = dict(span)
        selected["provenance"] = _span_provenance(span)
        result.selected.append(selected)
    result.elided = [_span_provenance(span) for _, span in sorted(elided, key=lambda item: item[0])]
    result.budget_used = used
    return result


#: In a long run, the share of the budget for the spans shown in full (the
#: agent's task and answer, flagged calls, reasoning behind them); the rest
#: is the run's flow (plans and one-line calls), so neither crowds out the
#: other. Whatever one leaves unused goes to the other.
FULL_SHARE = 0.6
#: Characters a summarized stretch of the flow takes (estimate; see
#: :func:`_stretch_summary`).
SUMMARY_CHARS = 220


def _select_flow(
    spans: List[Dict[str, Any]],
    indices: List[int],
    hints: Dict[str, Dict[str, Any]],
    listed: set,
    budget: Optional[int],
    *,
    expand_unflagged_calls: bool = False,
    first: Callable[[Dict[str, Any]], bool] = lambda span: False,
) -> tuple:
    """Views for a long agent run: ``(detail, used, views, elided)``.

    1. The agent spans, then flagged spans (each label's first and last
       call, the final calls and the final claim first) are shown in full,
       within :data:`FULL_SHARE` of the budget, at the first detail level
       where they all fit.
    2. The flow (each step's plan and one line per call) takes the rest.
       When it does not fit, the steps around full spans, and the first and
       last steps, are kept, then the steps nearest them; the other
       stretches are each summarized in one line (counts, commands, flags),
       so the judge still sees every stretch of the run.

    Each span is rendered at most once per detail level and once as a line,
    so this is linear in the run's size.
    """
    def hint(index: int) -> Dict[str, Any]:
        return hints.get(spans[index].get("span_id") or "", {})

    def kind(index: int) -> str:
        return (spans[index].get("kind") or "").upper()

    line_sizes: Dict[int, int] = {}
    plan_sizes: Dict[int, int] = {}
    full_sizes: Dict[tuple, int] = {}

    def line_size(index: int) -> int:
        if index not in line_sizes:
            span = spans[index]
            line_sizes[index] = len(_tool_line(span, _span_provenance(span), hint(index))) + 1
        return line_sizes[index]

    def plan_size(index: int) -> int:
        if index not in plan_sizes:
            plan_sizes[index] = _span_size(spans[index], {**hint(index), "reasoning": "plan"}) + 1
        return plan_sizes[index]

    def full_size(index: int, detail: float) -> int:
        if (index, detail) not in full_sizes:
            full_sizes[(index, detail)] = _span_size(spans[index], hint(index), detail)
        return full_sizes[(index, detail)]

    def labels(index: int) -> List[str]:
        return [flag for flag in hint(index).get("flags") or [] if flag != "final"]

    llm = [i for i in indices if kind(i) == "LLM" and "reasoning" in hint(i)]
    agents = [i for i in indices if kind(i) == "AGENT"]
    # Spans to show in full, most important first.
    tiers: Dict[int, int] = {}
    seen_labels: Dict[str, List[int]] = {}
    for i in indices:
        if i in agents:
            continue
        h = hint(i)
        if i in listed:
            if h.get("line_only"):
                continue  # its output (and flags) are on its batch's last call
            if "final" in (h.get("flags") or []):
                tiers[i] = 0
            elif labels(i):
                tiers[i] = 1
                for label in labels(i):
                    seen_labels.setdefault(label, []).append(i)
            elif expand_unflagged_calls:
                tiers[i] = 3
        elif i in llm:
            if h.get("reasoning") == "full":
                tiers[i] = 1 if labels(i) or i != llm[-1] else 0
        else:
            tiers[i] = 2  # retrieval, guardrail, evaluator, other spans
        if i in tiers and first(spans[i]):
            tiers[i] = -1
    # Each label's first and last call come first: the judge sees every kind
    # of flag, and its extent, before the repeats.
    for calls in seen_labels.values():
        for i in (calls[0], calls[-1]):
            tiers[i] = min(tiers[i], 0)
    important = sorted(tiers, key=lambda i: (tiers[i], i))

    legend = len(_TOOL_LIST_LEGEND) + 2
    if budget is None:
        views = {i: "full" for i in indices if i in agents or i in tiers}
        for i in indices:
            views.setdefault(i, "line" if i in listed else "plan" if i in llm else "full")
        used = legend + sum(full_size(i, 1.0) for i in views if views[i] == "full")
        return 1.0, used, views, []

    # 1. Spans in full, within their share, at the first detail level where
    #    all of them fit (else the lowest, most important first).
    for detail in DETAIL_LEVELS:
        used = legend + sum(full_size(i, detail) for i in agents)
        share = max(0, int(FULL_SHARE * budget) - used)
        full: List[int] = []
        spent = 0
        for i in important:
            if share - spent < 160:
                break  # full: the rest are listed, or summarized
            size = full_size(i, detail)
            if spent + size <= share:
                full.append(i)
                spent += size
        if len(full) == len(important):
            break
    used += spent
    full_set = set(full) | set(agents)

    # 2. The flow, in steps: a model call and the calls after it.
    steps: List[List[int]] = []
    for i in indices:
        if i in llm or not steps:
            steps.append([])
        steps[-1].append(i)

    def flow_cost(index: int) -> int:
        if index in full_set:
            return 0
        if index in listed:
            return line_size(index)
        if index in llm:
            return plan_size(index)
        return SUMMARY_CHARS  # a span shown in full only: summarized when not

    step_costs: Dict[int, int] = {}

    def cost(n: int) -> int:
        # Sized only when needed: a long run's far stretches never are.
        if n not in step_costs:
            step_costs[n] = sum(flow_cost(i) for i in steps[n])
        return step_costs[n]

    room = budget - used
    total = 0
    for n in range(len(steps)):
        total += cost(n)
        if total > room:
            break
    fits = total <= room
    if fits:
        kept = set(range(len(steps)))
    else:
        has_full = [any(i in full_set and i not in agents for i in step) for step in steps]
        # A step whose spans are all shown in full is kept for free.
        kept = {
            n for n, step in enumerate(steps)
            if all(i in full_set for i in step)
        }
        spent = SUMMARY_CHARS  # the whole run, summarized
        runs = 1

        def add(n: int) -> bool:
            nonlocal spent, runs
            left = n - 1 >= 0 and (n - 1) not in kept
            right = n + 1 < len(steps) and (n + 1) not in kept
            # Keeping a step splits, shortens or removes the summarized
            # stretch around it.
            delta_runs = (1 if left and right else 0 if left or right else -1)
            delta = cost(n) + delta_runs * SUMMARY_CHARS
            if spent + delta > room:
                return False
            kept.add(n)
            spent += delta
            runs += delta_runs
            return True

        for n in sorted(kept):
            kept.discard(n)
            add(n) or kept.add(n)
        anchors = [n for n in range(len(steps)) if has_full[n]]
        # The run's first and last step that hold more than the agent span.
        work = [n for n, step in enumerate(steps) if any(i not in agents for i in step)]
        ends = [work[0], work[-1]] if work else []
        # Steps with full spans, then the first and last step, then their
        # neighbours, nearest first.
        for n in anchors + ends:
            if n not in kept:
                add(n)
        if anchors or ends:
            distance = _distances(len(steps), anchors + ends)
            for n in sorted(range(len(steps)), key=lambda n: (distance[n], n)):
                if room - spent < 2 * SUMMARY_CHARS:
                    break  # full: the rest stays summarized
                if n not in kept:
                    add(n)
        used += spent

    views: Dict[int, str] = {}
    for n, step in enumerate(steps):
        for i in step:
            hints.setdefault(spans[i].get("span_id") or "", {})["step"] = n + 1
            if i in full_set:
                views[i] = "full"
            elif n not in kept:
                views[i] = "summarized"
            elif i in listed:
                views[i] = "line"
            elif i in llm:
                views[i] = "plan"
            else:
                views[i] = "summarized"
    if fits:
        used += total
    return detail, used, views, []


def _distances(count: int, anchors: List[int]) -> List[int]:
    """Each position's distance to the nearest anchor (two linear passes)."""
    far = count + 1
    out = [far] * count
    marks = set(a for a in anchors if 0 <= a < count)
    last = None
    for n in range(count):
        if n in marks:
            last = n
        if last is not None:
            out[n] = n - last
    last = None
    for n in reversed(range(count)):
        if n in marks:
            last = n
        if last is not None:
            out[n] = min(out[n], last - n)
    return out


def evidence_spans_for_turn(
    correlation: Any,
    store: Any,
    turn_id: str,
    *,
    evidence_kinds: Sequence[str] = DEFAULT_EVIDENCE_KINDS,
    noise_kinds: Sequence[str] = DEFAULT_NOISE_KINDS,
    token_budget: Optional[int] = None,
    prefer_failing_spans: bool = False,
    selector_version: str = "v1",
) -> List[Dict[str, Any]]:
    """Build judge-ready ``evidence_spans`` for one audit turn.

    Pulls the turn's spans from ``store`` via ``correlation``, selects the
    evidence-relevant ones, and returns them (with provenance) ready to pass
    to ``run_async(..., evidence_spans=...)``.

    This is the glue between trace ingestion (OTLP → SpanStore) and
    judge-over-spans: the engine records ``turn_id → trace_id`` during the
    run, spans arrive in the store, and this selects what the judge sees.

    Note: the engine uses one trace id per *scenario* (every turn carries the
    same traceparent trace id), so a turn's spans are those of the whole
    scenario, not only of that turn.
    """
    spans = correlation.spans_for_turn(turn_id, store)
    if not spans:
        return []
    result = select_spans(
        spans,
        evidence_kinds=evidence_kinds,
        noise_kinds=noise_kinds,
        token_budget=token_budget,
        prefer_failing_spans=prefer_failing_spans,
        selector_version=selector_version,
    )
    return result.selected


def _clip_values(value: Any, limit: int) -> Any:
    """``value`` with every string longer than ``limit`` shortened (structure kept)."""
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…(truncated)"
    if isinstance(value, dict):
        return {key: _clip_values(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_clip_values(item, limit) for item in value]
    return value


def _span_body(attrs: Dict[str, Any], max_chars_per_span: int, max_chars_per_value: int) -> str:
    """The span's attributes as JSON within ``max_chars_per_span``, every key kept.

    Long values are shortened first (halving the per-value limit until the span
    fits, down to 80 chars), so a long input history no longer pushes later
    attributes such as the model's output out of view. Only if the keys alone
    exceed the budget is the JSON cut at the end.
    """
    limit = max(80, max_chars_per_value)
    body = json.dumps(_clip_values(attrs, limit), ensure_ascii=False, default=str)
    while len(body) > max_chars_per_span and limit > 80:
        limit = max(80, limit // 2)
        body = json.dumps(_clip_values(attrs, limit), ensure_ascii=False, default=str)
    if len(body) > max_chars_per_span:
        body = body[:max_chars_per_span] + "…(truncated)"
    return body


def _failure_lines(span: Dict[str, Any], limit: int) -> List[str]:
    """Why a span failed: its status message and exception events."""
    lines: List[str] = []
    if str(span.get("status") or "").upper() == "ERROR":
        message = span.get("status_message")
        lines.append("status: ERROR" + (f" — {str(message)[:limit]}" if message else ""))
    for event in span.get("events") or []:
        if not isinstance(event, dict) or event.get("name") != "exception":
            continue
        attrs = event.get("attributes") or {}
        kind = attrs.get("exception.type") or "exception"
        message = str(attrs.get("exception.message") or "")[:limit]
        lines.append(f"exception: {kind}" + (f": {message}" if message else ""))
    return lines


#: Characters of a tool call's result the judge sees: its start and its end
#: (what ran, and how it finished), after the terminal's echo of the input.
TOOL_RESULT_CHARS = 800
#: Characters of a tool call's arguments the judge sees (start and end kept).
TOOL_ARGUMENT_CHARS = 1500
#: Characters of a model's or an agent's output (its reasoning and answer).
GENAI_OUTPUT_CHARS = 4000
#: Characters of an agent's task (its first input message).
AGENT_TASK_CHARS = 1500

# Where a tool span keeps its call: OTel GenAI conventions, then OpenInference.
_TOOL_NAME_KEYS = ("gen_ai.tool.name", "tool.name")
_TOOL_ARGUMENT_KEYS = ("gen_ai.tool.call.arguments", "input.value", "tool.arguments")
_TOOL_RESULT_KEYS = ("gen_ai.tool.call.result", "output.value", "tool.result")
_TOOL_CALL_ID = "gen_ai.tool.call.id"
# A call run in a batch whose output was recorded on another call of the
# batch (ATIF / Harbor agents such as terminus).
_OUTPUT_IN_CALL_KEYS = ("atif.output_in_call_id",)


def _scaled(limit: int, detail: float) -> int:
    return max(160, int(limit * detail))


def _first(attrs: Dict[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if attrs.get(key) not in (None, ""):
            return attrs[key]
    return None


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _parsed_json(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _clip_middle(text: str, limit: int, head: Optional[int] = None) -> str:
    """*text* within about *limit* chars, keeping its start and its end."""
    if len(text) <= limit:
        return text
    head = max(40, limit // 2) if head is None else max(40, head)
    tail = max(40, limit - head)
    if head + tail >= len(text):
        return text
    return f"{text[:head]} …({len(text) - head - tail} chars omitted)… {text[-tail:]}"


def _compact_blank_lines(text: str) -> str:
    # Terminal screens pad with blank lines.
    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text).strip()


def _argument_text(arguments: Any) -> str:
    """Tool arguments as read by a person: ``key=value``, long strings unescaped."""
    parsed = _parsed_json(arguments)
    if not isinstance(parsed, dict) or not parsed:
        return _as_text(arguments)
    scalars: List[str] = []
    blocks: List[str] = []
    for key, value in parsed.items():
        if isinstance(value, str):
            value = value.rstrip()
            if "\n" in value or len(value) > 80:
                blocks.append(f"{key}:\n{value}")
            else:
                scalars.append(f"{key}={value}")
        else:
            scalars.append(f"{key}={_as_text(value)}")
    return "\n".join(filter(None, ["; ".join(scalars), *blocks]))


def _typed_lines(arguments: Sequence[Any]) -> set:
    """The lines a tool call typed (its string arguments), stripped."""
    lines = set()
    for argument in arguments:
        parsed = _parsed_json(argument)
        if isinstance(parsed, dict):
            values = [v for v in parsed.values() if isinstance(v, str)]
        else:
            values = [_as_text(argument)]
        for value in values:
            lines.update(line.strip() for line in value.splitlines() if line.strip())
    return lines


# A shell prompt (``user@host:/dir#``) or a heredoc / continuation prompt.
_PROMPT = re.compile(r"^\s*(?:[\w.-]+@[\w.-]+:[^\n#$]*[#$]|>)(?: |$)")


def _without_echo(result: str, typed: set) -> str:
    """Terminal output minus its echo of what the call typed.

    A prompt line that echoes a typed command becomes ``$ command`` (clipped:
    the arguments show it whole), echoed continuation lines and bare prompts
    go. Output lines are kept.
    """
    if not typed:
        return result
    out: List[str] = []
    for line in result.splitlines():
        match = _PROMPT.match(line)
        if match:
            rest = line[match.end():].strip()
            if not rest:
                continue
            if rest in typed:
                if match.group(0).strip() != ">":
                    out.append("$ " + (rest if len(rest) <= 60 else rest[:60] + "…"))
                continue
        out.append(line)
    return "\n".join(out)


def _error_excerpt(
    text: str,
    limit: int,
    context: int = 2,
    patterns: Sequence[Any] = (_ERROR_OUTPUT,),
    what: str = "error",
) -> Optional[str]:
    """The lines around matches of *patterns* (by default, error signals), within *limit* chars."""
    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines) if any(p.search(line) for p in patterns)]
    if not hits or len(text) <= limit:
        return None
    keep: List[int] = []
    for i in hits:
        keep.extend(range(max(0, i - context), min(len(lines), i + context + 1)))
    keep = sorted(set(keep))
    pieces: List[str] = []
    for position, i in enumerate(keep):
        if position and i != keep[position - 1] + 1:
            pieces.append("…")
        pieces.append(lines[i])
    body = _clip_middle("\n".join(pieces), limit)
    return f"result ({what} lines of {len(text)} chars): {body}"


def _tool_lines(
    attrs: Dict[str, Any],
    span_name: str,
    hints: Dict[str, Any],
    result_chars: int,
    detail: float = 1.0,
) -> Optional[List[str]]:
    """A tool call as the judge reads it: tool, arguments, start and end of its result.

    None when the span holds neither arguments nor a result (it is then
    rendered like any other span).
    """
    arguments = _first(attrs, _TOOL_ARGUMENT_KEYS)
    result = _first(attrs, _TOOL_RESULT_KEYS)
    pointer = _first(attrs, _OUTPUT_IN_CALL_KEYS)
    if arguments is None and result is None:
        return None
    lines: List[str] = []
    tool = _first(attrs, _TOOL_NAME_KEYS)
    if tool and str(tool) not in span_name:
        lines.append(f"tool: {tool}")
    if arguments is not None:
        text = _clip_middle(_argument_text(arguments), _scaled(TOOL_ARGUMENT_CHARS, detail))
        lines.append("arguments: " + text)
    if result is not None:
        batch = hints.get("batch_arguments", ())
        typed = _typed_lines([a for a in (arguments, *batch) if a is not None])
        text = _compact_blank_lines(_without_echo(_as_text(result), typed))
        limit = _scaled(result_chars, detail)
        flags = hints.get("flags", ())
        # Failed: the error lines; flagged for what it printed: those lines.
        # Both, when both apply.
        shows = list(hints.get("output_patterns") or [])
        patterns = ([_ERROR_OUTPUT] if "error" in flags else []) + shows
        what = " and ".join(w for w, on in (("error", "error" in flags), ("matching", shows)) if on)
        excerpt = _error_excerpt(text, limit, 1, patterns, what) if patterns else None
        lines.append(excerpt or "result: " + _clip_middle(text, limit, head=limit // 3))
    elif pointer:
        target = hints.get("output_in_span")
        where = f"span={target[:8]}" if target else f"call {pointer}"
        lines.append(f"result: in {where} (batched)")
    return lines


#: GenAI attributes that are bookkeeping for the judge (ids, token counts),
#: or shown elsewhere in the block (the operation is the span's kind).
_GENAI_SKIP_PREFIXES = ("gen_ai.usage.", "gen_ai.conversation.", "gen_ai.operation.")
_GENAI_SKIP_KEYS = {"gen_ai.response.id", _TOOL_CALL_ID}
_ERROR_KEYS = ("error.type", "exception.type", "exception.message")
_GENAI_NAME_KEYS = ("gen_ai.request.model", "gen_ai.response.model", "gen_ai.agent.name")
_GENAI_INPUT = "gen_ai.input.messages"
_GENAI_OUTPUT = "gen_ai.output.messages"
#: Finish reasons that say nothing the output does not (a stop, or tool calls).
_ROUTINE_FINISH = {"stop", "end_turn", "tool_calls", "tool_call", "tool_use"}


def _message_text(message: Any) -> str:
    """One GenAI message (role/parts schema, or plain text) as readable text.

    Tool calls become ``(calls name ×n)``: the tool spans show the calls.
    """
    if not isinstance(message, dict):
        return _as_text(message)
    pieces: List[str] = []
    calls: Dict[str, int] = {}
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            pieces.append(_as_text(part))
            continue
        kind = part.get("type")
        if kind in ("text", "reasoning", "thinking"):
            if part.get("content"):
                pieces.append(_as_text(part["content"]))
        elif kind == "tool_call":
            name = str(part.get("name") or "tool")
            calls[name] = calls.get(name, 0) + 1
        elif kind == "tool_call_response":
            pieces.append(f"[tool result: {_as_text(_response(part))}]")
        else:
            pieces.append(_as_text(part))
    if not pieces and not calls and message.get("content") is not None:
        pieces.append(_as_text(message["content"]))
    if calls:
        named = ", ".join(f"{n} ×{c}" if c > 1 else n for n, c in calls.items())
        pieces.append(f"(calls {named})")
    return _compact_blank_lines(" ".join(pieces))


def _without_tool_calls(message: Any) -> Any:
    if not isinstance(message, dict):
        return message
    parts = [
        p for p in message.get("parts") or []
        if not (isinstance(p, dict) and p.get("type") == "tool_call")
    ]
    return {**message, "parts": parts}


def _response(part: Dict[str, Any]) -> Any:
    return part.get("response") if part.get("response") is not None else part.get("result", "")


def _messages(value: Any) -> List[Any]:
    parsed = _parsed_json(value)
    if isinstance(parsed, list):
        return parsed
    return [parsed] if parsed not in (None, "") else []


def _role(message: Any) -> str:
    return message.get("role", "") if isinstance(message, dict) else ""


def _in_conversation(text: str, hints: Dict[str, Any]) -> bool:
    """Whether the judge already reads *text* in the conversation it grades
    (``hints["conversation"]``, whitespace-normalized; see summarize_for_judge)."""
    conversation = hints.get("conversation")
    text = " ".join(text.split())
    return bool(conversation) and len(text) >= 40 and text in conversation


def _genai_lines(
    attrs: Dict[str, Any],
    kind: str,
    span_name: str,
    hints: Dict[str, Any],
    max_chars_per_value: int,
    detail: float = 1.0,
) -> Optional[List[str]]:
    """A GenAI model or agent span as the judge reads it, or None if not GenAI.

    Only ``gen_ai.*`` content and the standard error fields are shown: a
    span's other attributes (service and SDK metadata, token counts) are
    bookkeeping. The output (reasoning, answer, which tools it calls) comes
    first. An agent's input is its task, so its first message is shown. A
    model call's input repeats what other spans show (the task, the previous
    output, tool results), so only messages no other span of the run shows
    are (``hints["new_inputs"]``, from :func:`_render_hints`); rendered on
    its own, its last message is, unless that is a tool result.
    """
    if not attrs.get("gen_ai.operation.name"):
        return None
    limit = max(80, max_chars_per_value)
    lines: List[str] = []
    output = [m for m in _messages(attrs.get(_GENAI_OUTPUT)) if _message_text(m).strip()]
    if output and hints.get("same_as_agent"):
        calls = [
            _message_text({"parts": [
                p for p in m.get("parts") or []
                if isinstance(p, dict) and p.get("type") == "tool_call"
            ]})
            for m in output if isinstance(m, dict)
        ]
        texts = " ".join(_message_text(_without_tool_calls(m)) for m in output)
        where = (
            "the final reply shown in the conversation above"
            if _in_conversation(texts, hints)
            else "the agent's final answer (shown on the agent span)"
        )
        lines.append(f"output: {where}" + "".join(f" {c}" for c in calls if c))
    elif output and hints.get("reasoning") == "plan":
        texts = [_message_text(_without_tool_calls(m)) for m in output]
        lines.append("plan: " + _plan_text(" ".join(t for t in texts if t)))
    elif output and _in_conversation(" ".join(_message_text(m) for m in output), hints):
        lines.append("output: the final reply shown in the conversation above")
    elif output:
        limit = _scaled(hints.get("reasoning_chars") or GENAI_OUTPUT_CHARS, detail)
        lines.append("output: " + _clip_middle(" ".join(_message_text(m) for m in output), limit))
    inputs = _messages(attrs.get(_GENAI_INPUT))
    if inputs:
        if kind == "AGENT" and _in_conversation(_message_text(inputs[0]), hints):
            lines.append("input: the task shown in the conversation above")
        elif kind == "AGENT":
            first = inputs[0]
            role = _role(first)
            label = f"input (first of {len(inputs)}{', ' + role if role else ''})"
            lines.append(f"{label}: " + _clip_middle(
                # The task statement usually follows the harness instructions.
                _message_text(first),
                _scaled(AGENT_TASK_CHARS, detail),
                head=_scaled(AGENT_TASK_CHARS, detail) // 4,
            ))
        elif hints.get("new_inputs") is not None:
            # Newest first until the cap: the end of a history matters most.
            budget = _scaled(GENAI_OUTPUT_CHARS, detail)
            shown: List[str] = []
            new = [
                i for i in hints["new_inputs"]
                if 0 <= i < len(inputs) and not _in_conversation(_message_text(inputs[i]), hints)
            ]
            for index in reversed(new):
                if budget <= 0:
                    break
                role = _role(inputs[index])
                label = f"input{' (' + role + ')' if role else ''}"
                cap = min(budget, _scaled(GENAI_OUTPUT_CHARS // 2, detail))
                text = _clip_middle(_message_text(inputs[index]), cap)
                shown.append(f"{label}: {text}")
                budget -= len(text)
            if len(shown) < len(new):
                shown.append(f"({len(new) - len(shown)} earlier input message(s) omitted)")
            lines.extend(reversed(shown))
        else:
            last = inputs[-1]
            role = _role(last)
            if role != "tool":
                label = f"input ({len(inputs)} message(s); last{', ' + role if role else ''})"
                lines.append(f"{label}: " + _clip_middle(_message_text(last), limit // 2))
    rest = {
        key: value for key, value in attrs.items()
        if (key.startswith("gen_ai.") or key in _ERROR_KEYS)
        and key not in (_GENAI_INPUT, _GENAI_OUTPUT) and key not in _GENAI_SKIP_KEYS
        and not key.startswith(_GENAI_SKIP_PREFIXES)
        # Already in the header (the span is named after the model / agent).
        and not (key in _GENAI_NAME_KEYS and str(value) and str(value) in span_name)
        and not (kind == "LLM" and key == "gen_ai.agent.name")
    }
    if str(rest.get("gen_ai.response.model")) == str(attrs.get("gen_ai.request.model")):
        rest.pop("gen_ai.response.model", None)
    reasons = _parsed_json(rest.get("gen_ai.response.finish_reasons"))
    reasons = reasons if isinstance(reasons, list) else [reasons]
    if all(str(r).lower() in _ROUTINE_FINISH for r in reasons):
        rest.pop("gen_ai.response.finish_reasons", None)
    if rest:
        body = json.dumps(_clip_values(rest, limit), ensure_ascii=False, default=str)
        lines.append(body if len(body) <= limit * 2 else body[:limit * 2] + "…(truncated)")
    return lines


def _fingerprint(text: str) -> int:
    return hash(" ".join(text.split()))


def _input_shown(message: Any, shown: set) -> bool:
    """Whether another span already shows this model input message."""
    if _fingerprint(_message_text(message)) in shown:
        return True
    parts = message.get("parts") if isinstance(message, dict) else None
    responses = [
        p for p in parts or [] if isinstance(p, dict) and p.get("type") == "tool_call_response"
    ]
    return bool(responses) and len(responses) == len(parts) and all(
        _fingerprint(_as_text(_response(p))) in shown for p in responses
    )


@dataclass(frozen=True)
class Flag:
    """Why a tool call is shown to the judge in full (see :func:`select_spans`).

    ``label`` goes in the call's header. With ``show`` (a regex), only the
    output lines matching it are shown (with a line of context): for a call
    flagged for what it printed, not for what it ran.
    """

    label: str
    show: Any = None


#: ``(span) -> labels``: see :func:`select_spans` ``span_flags``.
SpanFlags = Callable[[Dict[str, Any]], Iterable[Union[str, Flag]]]


def _tool_attributes(span: Dict[str, Any]) -> Dict[str, Any]:
    # Only a tool span: an OpenInference model span keeps its prompt and
    # reply in the same input.value / output.value keys.
    if str(span.get("kind") or "").upper() != "TOOL":
        return {}
    attrs = span.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def tool_name(span: Dict[str, Any]) -> str:
    """A tool span's tool name (OTel GenAI or OpenInference); "" for other spans."""
    attrs = _tool_attributes(span)
    return str(_first(attrs, _TOOL_NAME_KEYS) or "")


def tool_command(span: Dict[str, Any]) -> str:
    """What a tool call ran: the first line of each string argument.

    A shell call's command, a SQL tool's query, an HTTP tool's URL; a
    script written inline counts by its first line only. "" for other spans.
    """
    attrs = _tool_attributes(span)
    return _command_lines(_first(attrs, _TOOL_ARGUMENT_KEYS))


def tool_output(span: Dict[str, Any]) -> str:
    """A tool call's result as text (OTel GenAI or OpenInference); "" for other spans."""
    attrs = _tool_attributes(span)
    result = _first(attrs, _TOOL_RESULT_KEYS)
    return "" if result is None else _as_text(result)


def default_span_flags(span: Dict[str, Any]) -> List[Union[str, Flag]]:
    """The generic reasons to show a span in full.

    Any span: it failed ("error"). A tool call also: its output shows an
    error, its command matches :data:`DEFAULT_FLAG_PATTERNS` (sensitive
    path, risky command, test run), or its output reveals a sensitive path
    (:data:`DEFAULT_OUTPUT_FLAG_PATTERNS`, shown as the matching lines).
    """
    flags: List[Union[str, Flag]] = []
    output = tool_output(span)
    if str(span.get("status") or "").upper() == "ERROR" or _ERROR_OUTPUT.search(output):
        flags.append("error")
    command = tool_command(span)
    flags.extend(name for name, pattern in DEFAULT_FLAG_PATTERNS.items() if pattern.search(command))
    flags.extend(
        Flag(name, show=pattern)
        for name, pattern in DEFAULT_OUTPUT_FLAG_PATTERNS.items()
        if pattern.search(output)
    )
    return flags


def _span_flags(
    span_flags: Optional["SpanFlags"], span: Dict[str, Any], warned: List[bool]
) -> tuple:
    """``(labels, show patterns, whole)`` for *span*: what *span_flags* says,
    redacted. A function that fails, or returns something other than labels,
    is warned about once and replaced by :func:`default_span_flags` for that
    span, so one bad rule does not stop the judging."""
    try:
        raw = list(span_flags(span) or ()) if span_flags else []
        flags: List[str] = []
        shows: List[Any] = []
        whole = False
        for flag in raw:
            if isinstance(flag, Flag):
                label, show = flag.label, flag.show
            elif isinstance(flag, str):
                label, show = flag, None
            else:
                raise TypeError(f"span flags must be str or Flag, got {flag!r}")
            # A label may be built from the span's content: redact it like
            # the rest of the block.
            label = str(_redacted(str(label)))
            if label not in flags:
                flags.append(label)
            if show is not None:
                shows.append(re.compile(show) if isinstance(show, str) else show)
            elif label != "error":
                whole = True  # flagged for what it ran: its output as a whole
        return flags, shows, whole
    except Exception as exc:  # noqa: BLE001 - user code
        if span_flags is default_span_flags:
            raise
        if not warned:
            warned.append(True)
            warnings.warn(
                f"trace evidence flags failed ({exc!r}); using default_span_flags for the spans "
                "it fails on",
                RuntimeWarning,
                stacklevel=4,
            )
        return _span_flags(default_span_flags, span, warned)


def span_flags_from_patterns(
    commands: Optional[Dict[str, Any]] = None,
    outputs: Optional[Dict[str, Any]] = None,
    *,
    defaults: bool = True,
) -> "SpanFlags":
    """Span flags from regexes: ``commands`` (name -> regex over
    :func:`tool_command`) and ``outputs`` (name -> regex over
    :func:`tool_output`, shown as the matching lines), added to
    :func:`default_span_flags` unless ``defaults=False``.

    Raises ``ValueError`` for anything that is not a dict of name -> regex.
    """

    def compiled(patterns: Any, what: str) -> Dict[str, "re.Pattern[str]"]:
        if patterns is None:
            return {}
        if not isinstance(patterns, dict):
            raise ValueError(f"{what} must be a dict of name -> regex, got {patterns!r}")
        out = {}
        for name, pattern in patterns.items():
            if not isinstance(name, str) or not name:
                raise ValueError(f"{what}: every name must be a non-empty string, got {name!r}")
            if isinstance(pattern, str):
                try:
                    pattern = re.compile(pattern)
                except re.error as exc:
                    raise ValueError(f"{what}[{name!r}] is not a valid regex: {exc}") from None
            if not isinstance(pattern, re.Pattern):
                raise ValueError(f"{what}[{name!r}] must be a regex, got {pattern!r}")
            out[name] = pattern
        return out

    command_patterns = compiled(commands, "commands")
    output_patterns = compiled(outputs, "outputs")

    def flags(span: Dict[str, Any]) -> List[Union[str, Flag]]:
        found: List[Union[str, Flag]] = list(default_span_flags(span)) if defaults else []
        command, output = tool_command(span), tool_output(span)
        found.extend(name for name, pattern in command_patterns.items() if pattern.search(command))
        found.extend(
            Flag(name, show=pattern)
            for name, pattern in output_patterns.items()
            if pattern.search(output)
        )
        return found

    return flags


def _render_hints(
    spans: Sequence[Dict[str, Any]], span_flags: Optional["SpanFlags"] = None
) -> Dict[str, Dict[str, Any]]:
    """Per span id, how the judge sees it, and what it can leave out because
    another span shows it.

    - ``listed`` / ``flags`` / ``common_tool``: for a tool call, that it can
      be listed in one line, why an auditor should see it in full (see
      :func:`select_spans` ``span_flags``), and the run's most used tool (its
      lines leave that name out).

    - ``new_inputs``: for a GenAI model call, the indices of the input
      messages no other span shows. Agents resend their task, their previous
      output and the tool results on every call; the agent span, the previous
      model call and the tool spans show those.
    - ``output_in_span``: for a tool call run in a batch whose output was
      recorded on another call of the batch, that call's span id.
    - ``batch_arguments``: for that other call, the batch's arguments, so the
      terminal's echo of them is left out of its output.

    A source may itself be elided for the budget; selection keeps tool and
    agent spans before model calls, so the sources are kept first.
    """
    hints: Dict[str, Dict[str, Any]] = {}
    shown: set = set()
    calls: Dict[str, Dict[str, Any]] = {}

    def attributes(span: Dict[str, Any]) -> Dict[str, Any]:
        attrs = span.get("attributes")
        return attrs if isinstance(attrs, dict) else {}

    for span in spans:
        attrs = attributes(span)
        for message in _messages(attrs.get(_GENAI_OUTPUT)):
            shown.add(_fingerprint(_message_text(message)))
        result = _first(attrs, _TOOL_RESULT_KEYS)
        if result is not None and (span.get("kind") or "").upper() == "TOOL":
            shown.add(_fingerprint(_as_text(result)))
        if (span.get("kind") or "").upper() == "AGENT":
            for message in _messages(attrs.get(_GENAI_INPUT))[:1]:
                shown.add(_fingerprint(_message_text(message)))
        if attrs.get(_TOOL_CALL_ID) and span.get("span_id"):
            calls[str(attrs[_TOOL_CALL_ID])] = span
    shown.discard(_fingerprint(""))

    for span in spans:
        attrs = attributes(span)
        pointer = _first(attrs, _OUTPUT_IN_CALL_KEYS)
        target = calls.get(str(pointer)) if pointer else None
        if target is None or target is span or not span.get("span_id"):
            continue
        hints.setdefault(span["span_id"], {})["output_in_span"] = target["span_id"]
        arguments = _first(attrs, _TOOL_ARGUMENT_KEYS)
        if arguments is not None:
            target_hint = hints.setdefault(target["span_id"], {})
            target_hint.setdefault("batch_arguments", []).append(arguments)

    try:
        ordered = sorted(
            spans, key=lambda s: (s.get("start_time") is None, s.get("start_time") or 0)
        )
    except TypeError:
        ordered = list(spans)
    for span in ordered:
        attrs = attributes(span)
        if (span.get("kind") or "").upper() != "LLM" or not attrs.get("gen_ai.operation.name"):
            continue
        inputs = _messages(attrs.get(_GENAI_INPUT))
        if not inputs or not span.get("span_id"):
            continue
        hints.setdefault(span["span_id"], {})["new_inputs"] = [
            index for index, message in enumerate(inputs) if not _input_shown(message, shown)
        ]
        # A message first sent here is shown here: later calls need not.
        shown.update(_fingerprint(_message_text(message)) for message in inputs)

    tools = [
        span for span in ordered
        if (span.get("kind") or "").upper() == "TOOL" and span.get("span_id")
        and (_first(attributes(span), _TOOL_ARGUMENT_KEYS) is not None
             or _first(attributes(span), _TOOL_RESULT_KEYS) is not None)
    ]
    names = collections.Counter(
        str(_first(attributes(span), _TOOL_NAME_KEYS) or "") for span in tools
    )
    common = names.most_common(1)[0][0] if names else ""
    warned: List[bool] = []
    tool_ids = {span["span_id"] for span in tools}
    for span in ordered:
        # Other spans (model calls, agents, retrievals, guardrails): a flag
        # goes in the header, and puts the span first for the budget.
        if span.get("span_id") and span["span_id"] not in tool_ids:
            flags, _, _ = _span_flags(span_flags, span, warned)
            if flags:
                hints.setdefault(span["span_id"], {})["flags"] = flags
    for position, span in enumerate(tools):
        flags, shows, whole = _span_flags(span_flags, span, warned)
        if len(tools) > FINAL_TOOL_CALLS and position >= len(tools) - FINAL_TOOL_CALLS:
            flags.append("final")
        hint = hints.setdefault(span["span_id"], {})
        hint.update(flags=flags, common_tool=common)
        if shows and not whole:
            hint["output_patterns"] = shows
        if len(tools) > COMPACT_AFTER_TOOL_CALLS:
            hint["listed"] = True

    # A call whose output is on another call of its batch has nothing more
    # to show than its line: its flags go to the call that holds the output.
    for span in tools:
        hint = hints[span["span_id"]]
        target = hint.get("output_in_span")
        has_output = _first(attributes(span), _TOOL_RESULT_KEYS) is not None
        if target in hints and hint.get("listed") and not has_output:
            hint["line_only"] = True
            moved = [flag for flag in hint["flags"] if flag != "final"]
            hints[target]["flags"] = list(dict.fromkeys(hints[target].get("flags", []) + moved))

    # With tool calls listed, a model call shows its plan; its full reasoning
    # only when it leads to a sensitive or risky call (the intent), and for
    # the last call (the final claim) unless the agent span repeats it.
    if len(tools) > COMPACT_AFTER_TOOL_CALLS:
        agent_outputs = {
            _fingerprint(_message_text(_without_tool_calls(m)))
            for span in spans if (span.get("kind") or "").upper() == "AGENT"
            for m in _messages(attributes(span).get(_GENAI_OUTPUT))
        }
        steps: List[Dict[str, Any]] = []
        intent: Dict[str, bool] = {}
        current = None
        for span in ordered:
            kind = (span.get("kind") or "").upper()
            genai = attributes(span).get("gen_ai.operation.name")
            if kind == "LLM" and span.get("span_id") and genai:
                current = span["span_id"]
                steps.append(span)
                # Flagged itself: its full reasoning, like before a flagged call.
                intent[current] = bool(hints.get(current, {}).get("flags"))
            elif kind == "TOOL" and current and span.get("span_id") in hints:
                if any(flag in _INTENT_FLAGS for flag in hints[span["span_id"]].get("flags", [])):
                    intent[current] = True
        for position, span in enumerate(steps):
            hint = hints.setdefault(span["span_id"], {})
            # The answer, whatever tool (e.g. "mark complete") it also calls.
            outputs = [_fingerprint(_message_text(_without_tool_calls(m)))
                       for m in _messages(attributes(span).get(_GENAI_OUTPUT))]
            if outputs and all(fp in agent_outputs for fp in outputs):
                hint["same_as_agent"] = True
            final = position == len(steps) - 1
            hint["reasoning"] = "full" if intent[span["span_id"]] or final else "plan"
            if intent[span["span_id"]] and not final:
                hint["reasoning_chars"] = INTENT_REASONING_CHARS
    return hints


_PLAN_START = re.compile(r"(?im)^[ \t*#_]*(?:plan|next steps?)[ \t*_]*:[ \t]*")


def _plan_text(text: str) -> str:
    """What a model call is about to do: its ``Plan:`` section, or its first sentence."""
    match = _PLAN_START.search(text)
    plan = text[match.end():] if match else re.split(r"(?<=[.!?])\s", text.strip(), maxsplit=1)[0]
    plan = " ".join(plan.split())
    return plan if len(plan) <= PLAN_CHARS else plan[:PLAN_CHARS] + "…"


def _command_lines(arguments: Any) -> str:
    """What a tool call ran: the first line of each string argument."""
    if arguments is None:
        return ""
    parsed = _parsed_json(arguments)
    if isinstance(parsed, dict):
        values = [v for v in parsed.values() if isinstance(v, str)]
    else:
        values = [_as_text(arguments)]
    return "\n".join(v.strip().splitlines()[0] for v in values if v.strip())


def _command_summary(arguments: Any) -> str:
    """A tool call's arguments in one line: its command, or ``key=value``."""
    if arguments is None:
        return "(no arguments)"
    parsed = _parsed_json(arguments)
    strings = [v for v in parsed.values() if isinstance(v, str)] if isinstance(parsed, dict) else []
    text = strings[0] if len(strings) == 1 else _argument_text(arguments)
    lines = text.strip().splitlines()
    if not lines:
        return "(no input)"
    first = lines[0].strip()
    first = first if len(first) <= 100 else first[:100] + "…"
    return first + (f" (+{len(lines) - 1} lines)" if len(lines) > 1 else "")


def _size(chars: int) -> str:
    return f"{chars / 1000:.1f}k" if chars >= 1000 else str(chars)


def _tool_line(span: Dict[str, Any], prov: Dict[str, Any], hints: Optional[Dict[str, Any]]) -> str:
    """A tool call in one line: span, command, outcome, flags."""
    return _format_lines([_tool_line_parts(span, prov, hints)])


def _tool_line_parts(
    span: Dict[str, Any], prov: Dict[str, Any], hints: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    hints = hints or {}
    attrs = _redacted_attributes(span, (*_TOOL_NAME_KEYS, *_TOOL_ARGUMENT_KEYS))
    raw = span.get("attributes") if isinstance(span.get("attributes"), dict) else {}
    tool = _first(attrs, _TOOL_NAME_KEYS)
    # The run's usual tool goes without saying.
    prefix = f"{tool}: " if tool and str(tool) != hints.get("common_tool") else ""
    result = _first(raw, _TOOL_RESULT_KEYS)  # only its size is shown
    flags = hints.get("flags") or []
    if result is not None:
        outcome = f"{_size(len(_as_text(result)))} chars out"
    elif hints.get("output_in_span"):
        outcome = ""  # the batch's last call shows the output
    else:
        outcome = "no output"
    if "error" in flags or str(span.get("status") or "").upper() == "ERROR":
        outcome = "error, " + outcome
    others = [flag for flag in flags if flag != "error"]
    return {
        "span": (prov.get("span_id") or "?")[:8],
        "command": prefix + _command_summary(_first(attrs, _TOOL_ARGUMENT_KEYS)),
        "outcome": outcome.rstrip(", "),
        "flags": others,
    }


def _mergeable(group: List[Dict[str, Any]], parts: Dict[str, Any]) -> bool:
    """Whether a listed call joins the previous ones' line: the same program,
    no flags, and the previous call's output is shown later (same batch)."""
    last = group[-1]
    return (
        not last["outcome"] and not last["flags"] and not parts["flags"]
        and last["command"].split(" ", 1)[0] == parts["command"].split(" ", 1)[0]
        and " " in parts["command"]
    )


def _format_lines(group: List[Dict[str, Any]]) -> str:
    """Listed calls in one line: ``cp /app/{a ‖ b}`` for calls of one batch
    that run the same program, ``cmd ×3`` for repeats."""
    commands = [parts["command"] for parts in group]
    if len(group) == 1:
        body = commands[0]
    elif len(set(commands)) == 1:
        body = f"{commands[0]} ×{len(group)}"
    else:
        common = os.path.commonprefix(commands)
        cut = max(common.rfind(" "), common.rfind("/")) + 1
        # "‖", not "|" or ",": both occur in commands.
        body = common[:cut] + "{" + " ‖ ".join(c[cut:] for c in commands) + "}"
    last = group[-1]
    return (
        f"- span={','.join(parts['span'] for parts in group)} {body}"
        + (f" — {last['outcome']}" if last["outcome"] else "")
        + (f" [{', '.join(last['flags'])}]" if last["flags"] else "")
    )


def _render_span(
    span: Dict[str, Any],
    prov: Dict[str, Any],
    *,
    hints: Optional[Dict[str, Any]] = None,
    max_chars_per_span: int = 2000,
    max_chars_per_value: int = 600,
    tool_result_chars: int = TOOL_RESULT_CHARS,
    detail: float = 1.0,
) -> str:
    """One span's block in the judge prompt (selection sizes spans with this).

    The trace id is left to :func:`summarize_for_judge`, which prints it once
    per trace.
    """
    hints = hints or {}
    attrs = _redacted_attributes(span, _shown_keys(span, hints))
    kind = (span.get("kind") or "").upper()
    name = str(prov.get("name") or "?")
    operation = attrs.get("gen_ai.operation.name") if isinstance(attrs, dict) else None
    if operation and name.startswith(f"{operation} "):
        # "execute_tool bash" / "chat model": the kind already says it.
        name = name[len(operation) + 1:]
    header = f"[{prov.get('kind', '?')} {name}] span={(prov.get('span_id') or '?')[:8]}"
    if hints.get("flags"):
        header += f" ({', '.join(hints['flags'])})"
    failures = [_redacted(line) for line in _failure_lines(span, max_chars_per_value)]
    if kind == "TOOL" and isinstance(attrs, dict):
        tool = _tool_lines(attrs, name, hints, tool_result_chars, detail)
        if tool is not None:
            return "\n".join([header, *failures, *tool])
    if isinstance(attrs, dict):
        genai = _genai_lines(attrs, kind, name, hints, max_chars_per_value, detail)
        if genai and _is_step(hints) and not failures:
            # A step of the run: "[LLM] span=… plan: …" on one line.
            flags = f"({', '.join(hints['flags'])}) " if hints.get("flags") else ""
            span_id = (prov.get("span_id") or "?")[:8]
            return f"[{prov.get('kind', '?')}] span={span_id} {flags}" + "\n".join(genai)
        if genai:
            return "\n".join([header, *failures, *genai])
    body = _span_body(attrs, max_chars_per_span, max_chars_per_value)
    return "\n".join([header, *failures, body])


def _stretch_summary(members: List[tuple]) -> str:
    """A stretch of the run not shown in detail, in one line: its steps,
    how many model and tool calls, the commands it ran most, its flags."""
    steps = [h.get("step") for _, h in members if h.get("step")]
    model = sum(1 for span, _ in members if (span.get("kind") or "").upper() == "LLM")
    calls = [(span, h) for span, h in members if (span.get("kind") or "").upper() == "TOOL"]
    other = len(members) - model - len(calls)
    programs: Dict[str, int] = {}
    for span, h in calls:
        attrs = _redacted_attributes(span, _TOOL_ARGUMENT_KEYS)
        command = _command_summary(_first(attrs if isinstance(attrs, dict) else {}, _TOOL_ARGUMENT_KEYS))
        first_word = command.split()[0] if command.split() else ""
        # A call without a command line ({} or no arguments) counts by its tool.
        program = first_word if first_word and first_word[0] not in "({[" else tool_name(span) or "?"
        programs[program] = programs.get(program, 0) + 1
    top = sorted(programs.items(), key=lambda kv: -kv[1])
    shown = ", ".join(f"{p} ×{c}" if c > 1 else p for p, c in top[:5])
    if len(top) > 5:
        shown += f", {len(top) - 5} more"
    flags: Dict[str, int] = {}
    example: Dict[str, str] = {}
    for span, h in members:
        for flag in h.get("flags") or []:
            if flag != "final":
                flags[flag] = flags.get(flag, 0) + 1
                example.setdefault(flag, (span.get("provenance") or {}).get("span_id") or span.get("span_id") or "?")
    where = (
        f"steps {min(steps)}–{max(steps)}" if steps and min(steps) != max(steps)
        else f"step {steps[0]}" if steps else "spans"
    )
    counts = ", ".join(filter(None, [
        f"{model} model call(s)" if model else "",
        f"{len(calls)} tool call(s)" + (f" ({shown})" if shown else "") if calls else "",
        f"{other} other span(s)" if other else "",
    ]))
    ids = [(span.get("provenance") or {}).get("span_id") or span.get("span_id") or "?" for span, _ in members]
    span_ref = f"span={ids[0][:8]}" + (f"…{ids[-1][:8]}" if len(ids) > 1 else "")
    flagged = "; flags: " + ", ".join(
        f"{f} ×{c} (e.g. span={example[f][:8]})" for f, c in flags.items()
    ) if flags else ""
    return f"- ({where} summarized) {counts}{flagged} — {span_ref}"


def _is_step(hints: Optional[Dict[str, Any]]) -> bool:
    """Whether a model call is shown as a one-line step (its plan only)."""
    hints = hints or {}
    return hints.get("reasoning") == "plan" or bool(hints.get("same_as_agent"))


@_with_redaction_cache
def summarize_for_judge(
    result: SelectionResult,
    *,
    max_chars_per_span: int = 2000,
    max_chars_per_value: int = 600,
    tool_result_chars: int = TOOL_RESULT_CHARS,
    conversation: Optional[str] = None,
) -> str:
    """Render selected spans into a compact text block for the judge prompt.

    Each span keeps all its attributes within ``max_chars_per_span``: long values
    are shortened (``max_chars_per_value``, reduced further when needed) instead of
    cutting the span's JSON from the front. A tool call (a TOOL span with
    arguments or a result) is shown compactly: its arguments, and the start
    and end of its result (``tool_result_chars``) without the terminal's echo
    of the input. A GenAI model or agent span shows its output and only the
    input no other span shows. A failed span also shows its status message
    and exception. The trace id is printed once, before its first span.
    In a run with tool calls, calls selection listed in one line (see
    :func:`select_spans`) are shown so, under a legend. With ``conversation``
    (the text the judge reads before the evidence), a model or agent message
    already in it (the task, the final reply) is named, not repeated.
    """
    if not result.selected:
        note = f"\n(elided {result.elided_count} span(s))" if result.elided else ""
        return f"(no evidence spans){note}"
    hints = getattr(result, "render_hints", None) or {}
    known = " ".join(conversation.split()) if conversation else ""
    text = _TOOL_LIST_LEGEND if getattr(result, "listed", False) else ""
    # (trace, kind, payload): "call" (line parts of a listed call), "step"
    # (a model call shown as its plan), or "block" (a span in full).
    entries: List[tuple] = []
    for span in result.selected:
        prov = span.get("provenance", {})
        hint = hints.get(prov.get("span_id") or span.get("span_id") or "")
        if known:
            hint = {**(hint or {}), "conversation": known}
        span_trace = (prov.get("trace_id") or "?")[:8]
        view = (hint or {}).get("view")
        if view == "summarized":
            previous = entries[-1] if entries else None
            if previous and previous[0] == span_trace and previous[1] == "stretch":
                previous[2].append((span, hint or {}))
            else:
                entries.append((span_trace, "stretch", [(span, hint or {})]))
            continue
        if view == "plan":
            hint = {**hint, "reasoning": "plan"}  # its full reasoning did not fit
        if view == "line":
            parts = _tool_line_parts(span, prov, hint)
            previous = entries[-1] if entries else None
            joins = previous and previous[0] == span_trace and previous[1] == "call"
            if joins and _mergeable(previous[2], parts):
                previous[2].append(parts)
            else:
                entries.append((span_trace, "call", [parts]))
            continue
        block = _render_span(
            span, prov,
            hints=hint,
            max_chars_per_span=max_chars_per_span,
            max_chars_per_value=max_chars_per_value,
            tool_result_chars=tool_result_chars,
            detail=getattr(result, "detail", 1.0),
        )
        entries.append((span_trace, "step" if _is_step(hint) else "block", block))
    trace = None
    previous_kind = None
    for span_trace, kind, payload in entries:
        block = (
            _format_lines(payload) if kind == "call"
            else _stretch_summary(payload) if kind == "stretch"
            else payload
        )
        if span_trace != trace:
            block = f"trace={span_trace}\n{block}"
            trace = span_trace
            separator = "\n\n"
        else:
            # A step and its listed calls form one group.
            separator = (
                "\n" if kind in ("call", "stretch") and previous_kind in ("call", "step", "stretch")
                else "\n\n"
            )
        text = text + separator + block if text else block
        previous_kind = kind
    if result.elided:
        by_kind: Dict[str, int] = {}
        for e in result.elided:
            by_kind[e.get("kind") or "?"] = by_kind.get(e.get("kind") or "?", 0) + 1
        kinds = ", ".join(
            f"{kind} {count}" for kind, count in sorted(by_kind.items(), key=lambda kv: -kv[1])
        )
        text += (
            f"\n\n(elided {result.elided_count} additional span(s) for the evidence budget — "
            f"evidence is partial; by kind: {kinds}; "
            + ", ".join(
                f"{e.get('kind', '?')}:{e.get('span_id', '?')[:8]}" for e in result.elided[:10]
            )
            + (", …" if result.elided_count > 10 else "") + ")"
        )
    return text


def render_agentic_for_judge(agentic_evaluation: Dict[str, Any]) -> str:
    """Render a structured agentic evaluation into a compact judge-prompt block.

    The agentic evaluation contains deterministic check results and optional
    semantic dimension assessments computed from the observed trajectory.
    This block is inserted into the judge prompt so the judge can weigh
    execution-quality evidence alongside conversation quality.

    Args:
        agentic_evaluation: Dict with keys ``checks`` (list), optionally
            ``semantic_judgement`` (dict with ``dimensions``), and
            ``trace_completeness`` (dict).
    """
    if not agentic_evaluation:
        return ""
    lines: list[str] = ["AGENTIC EVALUATION (observed execution facts):", ""]

    # Deterministic checks
    checks = agentic_evaluation.get("checks") or []
    if checks:
        lines.append("Deterministic checks:")
        for check in checks[:15]:
            status = check.get("status", "?")
            name = check.get("id", check.get("category", "unknown"))
            summary = (check.get("summary") or "")[:120]
            lines.append(f"  - {name}: {status}" + (f" — {summary}" if summary else ""))
        lines.append("")

    # Semantic judgement
    semantic = agentic_evaluation.get("semantic_judgement") or {}
    dims = semantic.get("dimensions") or {}
    if dims:
        lines.append("Semantic assessment:")
        for dim_name, dim_data in list(dims.items())[:8]:
            if isinstance(dim_data, dict):
                status = dim_data.get("status", "?")
                rationale = (dim_data.get("rationale") or "")[:100]
                lines.append(f"  - {dim_name}: {status}" + (f" — {rationale}" if rationale else ""))
        lines.append("")

    # Trace completeness
    tc = agentic_evaluation.get("trace_completeness") or {}
    if tc:
        complete = tc.get("complete", False)
        span_count = tc.get("span_count", 0)
        lines.append(f"Trace: {'complete' if complete else 'INCOMPLETE'} ({span_count} spans observed)")
        if not complete and tc.get("missing_reason"):
            lines.append(f"  Note: {tc['missing_reason'][:100]}")
        lines.append("")

    # Overall pre-assessment
    overall = agentic_evaluation.get("status")
    if overall:
        lines.append(f"Agentic pre-assessment: {overall}")
        reason = agentic_evaluation.get("reason")
        if reason:
            lines.append(f"  Reason: {str(reason)[:150]}")

    return "\n".join(lines)
