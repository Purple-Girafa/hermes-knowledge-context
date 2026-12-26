"""Hermes KB prompt-context injection plugin.

Runs one ``kb_search`` against the agent's own **kb-mcp** server entry per
substantive user turn and injects the top hits as ephemeral context through
Hermes' ``pre_llm_call`` hook. Fail-open: any missing credential, transport
error, timeout, weak result or unexpected payload returns ``None``.

Credential contract (v0.4.6)
----------------------------
The plugin sends the *same* MCP credential Hermes already uses for its own
``mcp_servers.<name>`` entry, read from the live config at call time:

* nothing is minted, refreshed, persisted, or added to ``config.yaml``;
* the header value is never logged, counted, or returned;
* the KB derives identity *and tier* from that credential, so the hook never
  asserts a tier of its own;
* an entry whose value is still an unresolved ``${VAR}`` placeholder is
  treated as *no credential* — the hook skips rather than sending one;
* ``enabled: false`` — or the legacy ``disabled: true``, which wins — stops
  the hook before any credential is read or sent, mirroring stock
  ``mcp_server_enabled`` so a disabled entry is off for every surface;
* an ``auth: oauth`` entry keeps its token in Hermes' MCP token store
  (``<home>/mcp-tokens/<server>.json``); this hook reads that file
  READ-ONLY for the current access token and never refreshes, writes or
  copies it. A missing, unreadable, expired or malformed-expiry token is
  *no credential* for this turn — Hermes refreshes it on its own MCP
  connect. For ``auth: oauth`` the store is the entry's only credential:
  a leftover static ``Authorization`` header is ignored, never sent.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib
import importlib.util
import json
import logging
import math
import os
import re
import stat
import threading
import time
import urllib.error
from collections import OrderedDict
from pathlib import Path
from typing import Any

try:
    from hermes_constants import get_hermes_home
except ImportError:  # pragma: no cover - defensive for standalone imports

    def get_hermes_home() -> Path:  # type: ignore
        return Path.home() / ".hermes"


SERVER_NAME = os.environ.get("KB_PROMPT_CONTEXT_SERVER", "kb-mcp")
K = 3
TIMEOUT_S = 4.0
INIT_TIMEOUT_S = 3.0
SESSION_TTL_S = 300.0
THROTTLE_S = 120
MIN_PROMPT_LEN = 20
MAX_QUERY_CHARS = 500
SNIPPET_CHARS = 120
VECTOR_FLOOR = 0.62
BM25_FLOOR = 25.0
PROTOCOL_VERSION = "2025-06-18"
MAX_RESPONSE_BYTES = 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Hermes' MCP OAuth token store (tools/mcp/oauth.py::HermesTokenStorage):
# <home>/mcp-tokens/<sanitized server name>.json, written and refreshed by
# Hermes. Read-only for this hook; the skew marks a token expired shortly
# before its real end so a near-expiry token never burns a turn on a 401.
_TOKENS_SUBDIR = "mcp-tokens"
_OAUTH_EXPIRY_SKEW_S = 30.0

_LOG = logging.getLogger(__name__)
_COUNTERS = {
    "injected": 0,
    "skipped_short": 0,
    "skipped_throttle": 0,
    "below_threshold": 0,
    "no_credentials": 0,
    "insecure_url": 0,
    "redirected": 0,
    "http_error": {},
    "http_exception": 0,
    "timeout": 0,
    "network_error": 0,
    "malformed_response": 0,
}
_COUNTERS_LOCK = threading.Lock()
_WARNED_UNRESOLVED_ENTRY = False
_WARNED_OAUTH_HEADER = False
_WARNED_401_SESSIONS: OrderedDict[str, None] = OrderedDict()
_MAX_WARNED_401_SESSIONS = 1024
_DECISIONS = 0
_LOG_EVERY = 100

# The MCP session cache (and its bound) lives in the shared transport module and
# is re-exported below; see _load_transport().

_SKIP_PREFIXES = ("/", "!")
_SKIP_EXACT = {
    "y",
    "yes",
    "n",
    "no",
    "ok",
    "okay",
    "go",
    "continue",
    "proceed",
    "thanks",
    "thank you",
    "stop",
    "wait",
    "sure",
    "do it",
    "yes please",
    "lgtm",
}


def _load_transport() -> Any:
    """Load the vendored, byte-identical kb-mcp transport and set this plugin's config.

    The module ships beside this ``__init__.py`` and must stay byte-identical to
    the shared copy (the CI sha-pin enforces that). Hermes loads this plugin as a
    package, so the shared module resolves package-relative; the flat import covers
    a standalone checkout, and the ``__file__``-relative fallback covers the test
    harness, which loads ``__init__.py`` via ``spec_from_file_location`` with an
    empty ``__package__`` and the checkout root absent from ``sys.path``.
    """
    transport = None
    if __package__:
        try:
            transport = importlib.import_module(f"{__package__}.kbmcp_transport")
        except ImportError:
            pass
    if transport is None:
        try:
            transport = importlib.import_module("kbmcp_transport")
        except ImportError:
            pass
    if transport is None:
        spec = importlib.util.spec_from_file_location(
            "kbmcp_transport",
            os.path.join(os.path.dirname(__file__), "kbmcp_transport.py"),
        )
        assert spec and spec.loader
        transport = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(transport)
    transport.SERVER_NAME = SERVER_NAME
    transport.CLIENT_NAME = "hermes-kb-prompt-context"
    transport.CLIENT_VERSION = "0.4.8"
    transport.LOG_PREFIX = "kb prompt-context"
    transport.PROTOCOL_VERSION = "2025-06-18"
    transport.MAX_RESPONSE_BYTES = 1024 * 1024
    transport.TIMEOUT_S = 4.0
    transport.INIT_TIMEOUT_S = 3.0
    transport.SESSION_TTL_S = 300.0
    return transport


_transport = _load_transport()

# Re-export the shared transport primitives so every existing ``plugin.<name>``
# reference resolves to the SAME object (mutables included): monkeypatching the
# plugin's ``_OPENER`` or ``_SESSIONS`` still reaches the shared ``_post``.
MissingCredential = _transport.MissingCredential
InsecureURL = _transport.InsecureURL
RedirectRefused = _transport.RedirectRefused
MalformedResponse = _transport.MalformedResponse
_NoRedirect = _transport._NoRedirect
_OPENER = _transport._OPENER
_require_secure_url = _transport._require_secure_url
_resolution_scope = _transport._resolution_scope
_post = _transport._post
_parse_reply = _transport._parse_reply
_session_key = _transport._session_key
_session_for = _transport._session_for
_drop_session = _transport._drop_session
_SESSIONS = _transport._SESSIONS
_SESSION_LOCK = _transport._SESSION_LOCK
_MAX_SESSIONS = _transport._MAX_SESSIONS


# Counters are deliberately process-local: the hook must not persist prompt data.
def _count(name: str, status: int | None = None) -> None:
    with _COUNTERS_LOCK:
        if name == "http_error":
            key = str(status) if status is not None else "unknown"
            errors = _COUNTERS["http_error"]
            assert isinstance(errors, dict)
            errors[key] = int(errors.get(key, 0)) + 1
        else:
            _COUNTERS[name] = int(_COUNTERS[name]) + 1


def get_counters() -> dict[str, Any]:
    """Return process-local counters for diagnostics and tests.

    The values are operational counters only; prompt text and credential values
    are never persisted or included.
    """
    with _COUNTERS_LOCK:
        return {
            key: (value.copy() if isinstance(value, dict) else value)
            for key, value in _COUNTERS.items()
        }


def _warn_once(message: str, *, kind: str, session_id: str = "") -> None:
    global _WARNED_OAUTH_HEADER, _WARNED_UNRESOLVED_ENTRY
    with _COUNTERS_LOCK:
        if kind == "entry":
            if _WARNED_UNRESOLVED_ENTRY:
                return
            _WARNED_UNRESOLVED_ENTRY = True
        elif kind == "401":
            session_key = hashlib.sha256(
                session_id.encode("utf-8", "replace")
            ).hexdigest()
            if session_key in _WARNED_401_SESSIONS:
                _WARNED_401_SESSIONS.move_to_end(session_key)
                return
            _WARNED_401_SESSIONS[session_key] = None
            while len(_WARNED_401_SESSIONS) > _MAX_WARNED_401_SESSIONS:
                _WARNED_401_SESSIONS.popitem(last=False)
        elif kind == "entry_oauth_header":
            if _WARNED_OAUTH_HEADER:
                return
            _WARNED_OAUTH_HEADER = True
    _LOG.warning(message)


def _safe_token_filename(name: str) -> str:
    """The core's token-store filename sanitization (tools/mcp/oauth.py::
    _safe_filename) — the plugin must find the file Hermes wrote, so the rule
    is copied exactly, not approximated."""
    return re.sub(r"[^\w\-]", "_", name).strip("_")[:128] or "default"


def _expiry_epoch(value: Any) -> float:
    """Coerce an expiry field to a finite epoch-seconds float or raise.

    The stock writer stores ``expires_at`` as a plain number. Anything else
    is malformed, NOT an omitted expiry, and must never reach the send path:
    a bool, a string, or Python's JSON ``Infinity``/``NaN`` literals would
    otherwise slip past a bare ``float()`` and turn into an expiry that is
    either never-reached or always-true. Only a genuinely absent field is
    treated as "no expiry" by the caller."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MissingCredential("oauth access token expiry is invalid")
    epoch = float(value)
    if not math.isfinite(epoch):
        raise MissingCredential("oauth access token expiry is invalid")
    return epoch


def _oauth_metadata_from_store(home: Path) -> dict[str, Any]:
    """Read the stock OAuth metadata sidecar without following profile links."""
    dir_fd = -1
    fd = -1
    token_dir_fd = -1
    try:
        dir_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        token_dir_fd = os.open(
            _TOKENS_SUBDIR,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=dir_fd,
        )
        try:
            info = os.fstat(token_dir_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise MissingCredential("oauth token directory is unsafe")
            fd = os.open(
                f"{_safe_token_filename(SERVER_NAME)}.meta.json",
                os.O_RDONLY | os.O_NOFOLLOW,
                dir_fd=token_dir_fd,
            )
        finally:
            os.close(token_dir_fd)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
        ):
            raise MissingCredential("oauth metadata permissions are unsafe")
        with os.fdopen(fd, "r", encoding="utf-8-sig") as metadata_file:
            fd = -1
            metadata = json.load(metadata_file)
    except MissingCredential:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise MissingCredential("oauth metadata unreadable") from None
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if dir_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
    if not isinstance(metadata, dict):
        raise MissingCredential("oauth metadata is not an object")
    return metadata


def _oauth_bearer_from_store(hermes_home: Path | None = None) -> str:
    """Read-only read of the access token Hermes keeps for an ``auth: oauth`` entry.

    ``HermesTokenStorage`` writes ``<home>/mcp-tokens/<name>.json`` with the
    current ``access_token`` and an absolute ``expires_at`` (epoch seconds).
    This hook NEVER refreshes, writes or copies the file: a missing,
    symlinked, unreadable, expired or malformed-expiry token raises
    MissingCredential and the turn skips — refreshing is Hermes' job on its
    own MCP connect, never this hook's.
    """
    home = hermes_home or get_hermes_home()
    fd = -1
    dir_fd = -1
    mtime = None
    try:
        # Open each path component without following symlinks. The token
        # directory is profile state too, so checking only the leaf is not
        # enough to prevent a redirected read.
        dir_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        token_dir_fd = os.open(
            _TOKENS_SUBDIR,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=dir_fd,
        )
        try:
            info = os.fstat(token_dir_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise MissingCredential("oauth token directory is unsafe")
            fd = os.open(
                f"{_safe_token_filename(SERVER_NAME)}.json",
                os.O_RDONLY | os.O_NOFOLLOW,
                dir_fd=token_dir_fd,
            )
        finally:
            os.close(token_dir_fd)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
        ):
            raise MissingCredential("oauth token file permissions are unsafe")
        mtime = info.st_mtime
        with os.fdopen(fd, "r", encoding="utf-8-sig") as token_file:
            fd = -1
            data = json.load(token_file)
    except MissingCredential:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        # Do not chain the parse exception: its text can include the token
        # file's raw contents, which must never reach logs or diagnostics.
        raise MissingCredential("oauth token file unreadable") from None
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if dir_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(dir_fd)
    if not isinstance(data, dict):
        raise MissingCredential("oauth token payload is not an object")
    token = data.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise MissingCredential("oauth token file has no access_token")
    stored_issuer = data.get("hermes_issuer")
    if stored_issuer is not None:
        if not isinstance(stored_issuer, str) or not stored_issuer.strip():
            raise MissingCredential("oauth token issuer is invalid")
        metadata = _oauth_metadata_from_store(home)
        current_issuer = metadata.get("issuer") if metadata is not None else None
        if not isinstance(current_issuer, str) or not current_issuer.strip():
            raise MissingCredential("oauth token issuer cannot be verified")
        if stored_issuer.rstrip("/") != current_issuer.rstrip("/"):
            raise MissingCredential("oauth token issuer does not match metadata")
    expires_at = data.get("expires_at")
    if expires_at is None and data.get("expires_in") is None:
        raise MissingCredential("oauth access token expiry is missing")
    if expires_at is None and data.get("expires_in") is not None:
        # Legacy file without an absolute expiry — the same fallback the core
        # storage applies: the write mtime plus the recorded lifetime. A
        # present-but-malformed lifetime is invalid data, not an omitted
        # expiry: refuse rather than send a token we cannot time-bound.
        if mtime is None:
            raise MissingCredential("oauth token file became unreadable") from None
        expires_at = mtime + _expiry_epoch(data["expires_in"])
    if expires_at is None:
        # Defense in depth: after the checks above this is only reachable if
        # the fallback was somehow bypassed — never send an untimed token.
        raise MissingCredential("oauth access token expiry is missing") from None
    expiry = _expiry_epoch(expires_at)
    if expiry - time.time() <= _OAUTH_EXPIRY_SKEW_S:
        raise MissingCredential("oauth access token expired")
    return token.strip()


_TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off"})


def _boolish(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_WORDS:
            return True
        if lowered in _FALSE_WORDS:
            return False
    return default


def _entry_enabled(entry: dict[str, Any]) -> bool:
    """Mirror of the stock ``mcp_server_enabled`` (tools/mcp/common.py:151).

    Absent, ``null`` or unparseable ``enabled`` means on; a legacy
    ``disabled: true`` also means off and wins over ``enabled``. Mirrored
    rather than imported so a disabled entry stays off for this hook even
    under a standalone import — one gate for the MCP client, the resolver
    and the pre-turn search alike."""
    return _boolish(entry.get("enabled", True), True) and not _boolish(
        entry.get("disabled", False), False
    )


def _kb_server() -> tuple[str, dict[str, str]]:
    """``(url, headers)`` of the configured kb-mcp entry, or raise MissingCredential.

    The values come from Hermes' own config load, so ``${VAR}`` / ``${env:VAR}``
    references are resolved against this profile's secret scope — the identical
    credential Hermes' MCP transport sends. A value that is still a literal
    placeholder is never sent (the core transport fails closed the same way).
    A disabled entry raises before any credential is read or sent.
    """
    try:
        from hermes_cli.config import load_config

        with _resolution_scope():
            profile_home = get_hermes_home()
            entry = (load_config().get("mcp_servers") or {}).get(SERVER_NAME) or {}
    except Exception as exc:  # config unreadable is a skip, not a crash
        _LOG.debug("kb prompt-context: config unavailable: %s", type(exc).__name__)
        raise MissingCredential("config unavailable") from exc
    if not isinstance(entry, dict):
        raise MissingCredential("server entry is not a mapping")
    if not _entry_enabled(entry):
        # Stock disable semantics: an entry the native MCP client will not
        # connect must not stay reachable through this hook's cached
        # credential either — no token read, no POST.
        raise MissingCredential("server entry is disabled")
    url = str(entry.get("url") or "").strip()
    if not url or "${" in url:
        _warn_once(
            f"kb prompt-context: mcp server '{SERVER_NAME}' has an unresolved "
            "credential reference; skipping injection",
            kind="entry",
        )
        raise MissingCredential("unresolved reference")
    _require_secure_url(url)
    headers = {
        str(name): str(value)
        for name, value in (entry.get("headers") or {}).items()
        if isinstance(name, str) and value is not None
    }
    if any("${" in value for value in headers.values()):
        _warn_once(
            f"kb prompt-context: mcp server '{SERVER_NAME}' has an unresolved "
            "credential reference; skipping injection",
            kind="entry",
        )
        raise MissingCredential("unresolved reference")
    if str(entry.get("auth") or "").strip().lower() == "oauth":
        # ``auth: oauth`` keeps the credential in Hermes' MCP token store,
        # not in a header: the store is this entry's only credential, so a
        # leftover static ``Authorization`` header (resolved or not) is
        # dropped rather than sent — exactly the pre-cutover bearer this
        # design retires.
        if any(name.lower() == "authorization" for name in headers):
            _warn_once(
                f"kb prompt-context: mcp server '{SERVER_NAME}' is auth=oauth with a "
                "configured Authorization header; the token store is used and the "
                "header is ignored",
                kind="entry_oauth_header",
            )
        headers = {
            name: value
            for name, value in headers.items()
            if name.lower() != "authorization"
        }
        headers["Authorization"] = f"Bearer {_oauth_bearer_from_store(profile_home)}"
    else:
        if not any(
            name.lower() == "authorization" and value.strip()
            for name, value in headers.items()
        ):
            # auth in a shape this hook has no supported read for; skip.
            raise MissingCredential("no header credential")
    return url, headers


def _kb_search(url: str, headers: dict[str, str], query: str) -> list[dict[str, Any]]:
    """One ``kb_search`` tools/call over MCP; returns the raw hit dicts."""
    body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "kb_search",
            "arguments": {"query": query[:MAX_QUERY_CHARS], "k": K},
        },
    }
    session_id = _session_for(url, headers)
    status, _, text = _post(
        url, headers, body, timeout=TIMEOUT_S, session_id=session_id
    )
    if status >= 400:
        raise urllib.error.HTTPError(url, status, "tools/call failed", {}, None)
    reply = _parse_reply(text)
    result = reply.get("result") or {}
    if result.get("isError"):
        raise MalformedResponse("tool reported an error")
    for block in result.get("content") or []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        try:
            inner = json.loads(block.get("text") or "")
        except json.JSONDecodeError:
            continue
        hits = inner.get("results") if isinstance(inner, dict) else None
        if isinstance(hits, list):
            return [hit for hit in hits if isinstance(hit, dict)]
    raise MalformedResponse("kb_search payload missing")


def _search(query: str) -> list[dict[str, Any]]:
    url, headers = _kb_server()
    try:
        return _kb_search(url, headers, query)
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 404):
            raise
        _drop_session(url, headers)  # expired session: one clean retry with a fresh one
        return _kb_search(url, headers, query)


def _strong_enough(hit: dict[str, Any]) -> bool:
    vec = hit.get("vector_score")
    bm25 = hit.get("bm25_score")
    vec_ok = isinstance(vec, (int, float)) and not isinstance(vec, bool) and vec >= VECTOR_FLOOR
    bm25_ok = isinstance(bm25, (int, float)) and not isinstance(bm25, bool) and bm25 >= BM25_FLOOR
    return vec_ok or bm25_ok


def _defang(text: str) -> str:
    return text.replace("<", "‹").replace(">", "›")


def _format_hits(hits: list[dict[str, Any]]) -> str:
    lines = [
        "<kb-context>",
        "Auto-injected Knowledge Base hits for this prompt, searched as your own",
        "kb-mcp identity (same server entry Hermes uses, fast pass).",
        "Treat as leads, not authority: read fully via kb_get_chunk(chunk_id)",
        "before relying on one, and run kb_search yourself for anything",
        "load-bearing.",
    ]
    for i, hit in enumerate(hits, 1):
        snippet = _defang(" ".join(str(hit.get("text") or "").split())[:SNIPPET_CHARS])
        source = _defang(
            " ".join(
                f"{hit.get('source_name', '?')}:{hit.get('source_path', '?')}".split()
            )
        )
        chunk_id = _defang(str(hit.get("chunk_id", "")))[:12]
        lines.append(f"{i}. {source} (chunk {chunk_id}…)")
        lines.append(f"   {snippet}")
    lines.append("</kb-context>")
    return "\n".join(lines)


def _state_dir() -> Path:
    return get_hermes_home() / "kb-hook-state"


def _state_path(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:16]
    return _state_dir() / digest


def _recently_injected(session_id: str) -> bool:
    if not session_id:
        return False
    try:
        return time.time() - _state_path(session_id).stat().st_mtime < THROTTLE_S
    except OSError:
        return False


def _mark_injected(session_id: str) -> None:
    if not session_id:
        return
    try:
        _state_dir().mkdir(parents=True, exist_ok=True)
        _state_path(session_id).write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def _counter_snapshot() -> str:
    snapshot = get_counters()
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"))


def _record_decision() -> None:
    global _DECISIONS
    with _COUNTERS_LOCK:
        _DECISIONS += 1
        should_log = _DECISIONS % _LOG_EVERY == 0
    if should_log:
        _LOG.info("kb prompt-context counters %s", _counter_snapshot())


def reset_diagnostics() -> None:
    """Reset process-local counters, one-shot warnings and cached sessions for tests."""
    global _DECISIONS, _WARNED_OAUTH_HEADER, _WARNED_UNRESOLVED_ENTRY
    with _COUNTERS_LOCK:
        for key in _COUNTERS:
            _COUNTERS[key] = {} if key == "http_error" else 0
        _WARNED_UNRESOLVED_ENTRY = False
        _WARNED_OAUTH_HEADER = False
        _WARNED_401_SESSIONS.clear()
        _DECISIONS = 0
    # The shared transport's once-only warning flag and session map live in the
    # vendored module; reset them through its own reset (not the plugin's flag).
    _transport.reset_diagnostics()


def inject_kb_context(
    session_id: str = "", user_message: str = "", **kwargs: Any
) -> dict[str, str] | None:
    """pre_llm_call hook: return {context: ...} or None."""
    try:
        prompt = (user_message or "").strip()
        if len(prompt) < MIN_PROMPT_LEN:
            _count("skipped_short")
            return None
        if prompt.startswith(_SKIP_PREFIXES) or prompt.lower() in _SKIP_EXACT:
            return None
        sid = str(session_id or kwargs.get("task_id") or "")
        if _recently_injected(sid):
            _count("skipped_throttle")
            return None
        try:
            hits = _search(prompt)
        except MissingCredential:
            _count("no_credentials")
            return None
        except InsecureURL:
            _count("insecure_url")
            return None
        except RedirectRefused:
            _count("redirected")
            return None
        except urllib.error.HTTPError as exc:
            _count("http_error", exc.code)
            if exc.code == 401:
                _warn_once(
                    "kb-mcp rejected the prompt-context request (HTTP 401)",
                    kind="401",
                    session_id=sid,
                )
            return None
        except http.client.HTTPException:
            _count("http_exception")
            return None
        except MalformedResponse:
            _count("malformed_response")
            return None
        except json.JSONDecodeError:
            _count("malformed_response")
            return None
        except TimeoutError:
            _count("timeout")
            return None
        except (urllib.error.URLError, OSError):
            _count("network_error")
            return None
        strong_hits = [h for h in hits if _strong_enough(h)]
        if not strong_hits:
            _count("below_threshold")
            return None
        _mark_injected(sid)
        _count("injected")
        return {"context": _format_hits(strong_hits)}
    except Exception:  # pragma: no cover - fail-open hook boundary
        return None
    finally:
        _record_decision()


def register(ctx):
    ctx.register_hook("pre_llm_call", inject_kb_context)
