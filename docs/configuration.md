# Configuration reference

Everything the plugin reads, and exactly what it does with it. The behaviour
described here is what the code in `__init__.py` and the vendored
`kbmcp_transport.py` implements.

## Environment variables

| Variable | Default | When read | Meaning |
|---|---|---|---|
| `KB_PROMPT_CONTEXT_SERVER` | `kb-mcp` | once, at import | Name of the `mcp_servers.<name>` entry whose credential is reused. |

The variable is read once when the plugin module loads, so changing it needs a
Hermes restart. It also names the token-store files the OAuth path reads:
`mcp-tokens/<sanitized name>.json`.

## The `mcp_servers` entry

The entry is read from the live Hermes config at call time (never cached
across config reloads). Keys the code understands:

| Key | Meaning |
|---|---|
| `url` | Streamable-HTTP MCP endpoint. Must be `https`, or plain `http` with a loopback hostname (`localhost`, `127.0.0.1`, `::1`). A URL that still contains `${` is treated as unresolved and skipped. |
| `headers` | Extra request headers, sent as-is. A value that still contains `${` is treated as unresolved and skipped. For `auth: oauth`, any `Authorization` header (any casing) is dropped before the store token is added. |
| `auth` | `oauth` selects the token-store path below; anything else requires a non-empty `Authorization` header. |
| `enabled` | `false`-shaped values (`false`, `0`, `no`, `off`) disable the entry for this hook. Absent, `null` or unparseable means on. |
| `disabled` | Legacy spelling; `true`-shaped values disable the entry and win over `enabled`. |

Both disabled spellings stop the hook before any credential is read or sent.

## OAuth token store (`auth: oauth`)

Hermes keeps MCP OAuth tokens in `<hermes home>/mcp-tokens/` --
`~/.hermes/mcp-tokens/` for the default profile,
`~/.hermes/profiles/<name>/mcp-tokens/` for named profiles. The hook opens
files there read-only:

- File name: the server name sanitized as `re.sub(r"[^\w\-]", "_", name).strip("_")[:128] or "default"` -- the same rule Hermes' token storage uses, so the hook finds the file Hermes wrote.
- `<name>.json` must be a regular file owned by the current user with no
  permission bits for group or others (mode `& 0o077` must be zero).
- Every path component is opened with `O_NOFOLLOW`; a symlinked home, token
  directory or token file fails closed.
- `access_token` must be a non-blank string.
- Expiry: `expires_at` (epoch seconds) must be a finite number; `true`/`false`,
  strings and non-finite values are rejected, not coerced. Legacy files
  without `expires_at` fall back to file mtime plus `expires_in`; a malformed
  `expires_in` is rejected.
- The token is treated as expired when the remaining lifetime is 30 seconds or
  less (`_OAUTH_EXPIRY_SKEW_S`), so a near-expiry token never burns a turn on
  a 401.
- If the file carries `hermes_issuer`, the sidecar `<name>.meta.json` must
  carry a matching `issuer` (trailing slashes ignored); otherwise the token is
  rejected.
- The hook never refreshes, writes, copies or renews anything here. Refresh is
  Hermes' job on its own MCP connect; a missing or expired token means the
  turn skips.

## Tuning constants (`__init__.py`)

| Constant | Default | Meaning |
|---|---|---|
| `K` | `3` | Hits requested per search. |
| `TIMEOUT_S` | `4.0` | Per-request timeout for `tools/call`. |
| `INIT_TIMEOUT_S` | `3.0` | Timeout for the `initialize` handshake. |
| `SESSION_TTL_S` | `300.0` | Lifetime of a cached MCP session. |
| `THROTTLE_S` | `120` | Per-session re-injection window, in seconds. |
| `MIN_PROMPT_LEN` | `20` | Prompts shorter than this are skipped. |
| `MAX_QUERY_CHARS` | `500` | The prompt is truncated to this before searching. |
| `SNIPPET_CHARS` | `120` | Snippet length per hit. |
| `VECTOR_FLOOR` | `0.62` | A hit with `vector_score` at or above this is confident. |
| `BM25_FLOOR` | `25.0` | A hit with `bm25_score` at or above this is confident. |

Also fixed: `PROTOCOL_VERSION = "2025-06-18"`, `MAX_RESPONSE_BYTES = 1 MiB`,
client info name `hermes-kb-prompt-context`.

## Session handling

- The handshake sends `initialize`, then `notifications/initialized`.
- The session id comes from the `Mcp-Session-Id` response header, or from
  `result.sessionId` in the handshake reply; transports that answer the
  notification with 202/204 and no body are accepted.
- The cache key is the server URL plus a SHA-256 digest of the sorted
  resolved headers, so a rotated credential can never reuse a session opened
  under the old one.
- The cache holds at most 1024 sessions (oldest-first eviction) and entries
  expire after `SESSION_TTL_S`.
- An HTTP 400/404 on `tools/call` drops the cached session and retries once
  with a fresh handshake. Any other failure is returned to the fail-open
  boundary.

## What is skipped, and why

| Condition | Counter | Reason |
|---|---|---|
| Prompt shorter than `MIN_PROMPT_LEN` | `skipped_short` | Not substantive. |
| Prompt starts with `/` or `!` | (none) | Command syntax. |
| Prompt in the acknowledgement set (`y`, `yes`, `n`, `no`, `ok`, `okay`, `go`, `continue`, `proceed`, `thanks`, `thank you`, `stop`, `wait`, `sure`, `do it`, `yes please`, `lgtm`) | (none) | Bare acknowledgement. |
| Session injected within `THROTTLE_S` | `skipped_throttle` | One search window per session window. |
| No usable credential | `no_credentials` | See the table below. |
| Search ran, no hit cleared a floor | `below_threshold` | Weak results are not padded. |

`no_credentials` covers: config unreadable, entry not a mapping, entry
disabled, unresolved `${VAR}` reference, missing/blank `Authorization` header
for a non-OAuth entry, and every OAuth token-store failure (missing,
unreadable, unsafe permissions, symlinked path, missing/invalid expiry,
expired within skew, issuer mismatch).

## State and diagnostics

- Throttle markers live under `<hermes home>/kb-hook-state/`, one file per
  session named by the first 16 hex characters of the SHA-256 of the session
  id, containing a timestamp. Session ids are hashed, never stored in the
  clear.
- Counters are in-process only and copied out of `get_counters()`; nothing is
  written to disk. A one-line snapshot is logged every 100 decisions.
- One-shot warnings: an unresolved-reference warning fires once per process;
  an OAuth `Authorization`-header-ignored warning fires once per process;
  a 401 warning fires once per session digest, bounded to 1024 keys.
- `reset_diagnostics()` clears all of the above, including the vendored
  transport's session cache and warning flag.
