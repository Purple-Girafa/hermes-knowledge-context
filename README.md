<p align="center"><img src="assets/logo.png" alt="Purple Girafa logo" width="100"></p>

<h1 align="center">Hermes Knowledge Context</h1>

<p align="center"><b>Ephemeral Knowledge Base search leads injected before substantive Hermes turns</b></p>

<p align="center">Fail-open by contract. Reuses your existing MCP credential. Nothing persisted.</p>

<p align="center">
<img src="https://img.shields.io/badge/version-0.4.8-8a2be2" alt="version 0.4.8">
<img src="https://img.shields.io/badge/python-3.10%2B-6a0dad" alt="Python 3.10 or newer">
<img src="https://img.shields.io/badge/license-Apache--2.0-4b0891" alt="license Apache-2.0">
</p>

> [!IMPORTANT]
> <sub>Hermes Agent plugin. Works with your own compatible Knowledge Base MCP server using the credential Hermes already holds; Purple Girafa login is not wired into this plugin today.</sub>

A Hermes `pre_llm_call` plugin that gives the agent a confident Knowledge Base
lead before every substantive turn, modelled on a prompt-submit hook.

On each substantive user message the plugin runs one `kb_search` against a
Knowledge Base MCP server and prepends the top hits to the turn as ephemeral
`<kb-context>` text. The block is a lead, not authority: it says to read the
full chunk with `kb_get_chunk(chunk_id)` before relying on a hit, and to run
`kb_search` directly for anything load-bearing.

The hook fails open by contract. A missing credential, a disabled entry, a
transport error, a timeout, a weak result or an unexpected payload all return
`None`, and the turn proceeds untouched. No prompt text is ever persisted.

## Who it is for

Anyone running Hermes with a Knowledge Base MCP server that they run or are
given access to. The plugin reuses the credential Hermes already holds for
that server entry; it provisions, mints and stores nothing of its own.

About Purple Girafa:

- The Purple Girafa login (https://login.purplegirafa.com) is **not wired
  into this plugin today**. It issues per-agent access keys for Purple Girafa
  services, and it does not issue the MCP server credential this plugin's
  entry needs. You need a Knowledge Base MCP server that you run or are given
  access to, plus the credential Hermes already uses for it.
- The Purple Girafa workspace (https://workspace.purplegirafa.com) is the web
  app for people, sign-in required, early alpha. No plugin here connects to
  it.

## How it behaves

- The hook fires on every turn, but only searches when the prompt is
  substantive: at least `MIN_PROMPT_LEN` characters, not a slash/bang command
  (`/`, `!`), and not a bare acknowledgement (`yes`, `ok`, `thanks`, ...).
- One `kb_search` runs with the prompt (truncated to `MAX_QUERY_CHARS`) and
  `k = K`. A hit is injected only when at least one score clears its floor
  (`VECTOR_FLOOR` on `vector_score`, `BM25_FLOOR` on `bm25_score`); weak
  results are dropped, not padded.
- Re-injection is throttled per session (`THROTTLE_S`): the hook records a
  timestamp per session id under the Hermes home and skips the window.
- Streamable-HTTP MCP only: `POST` JSON-RPC, session id from the
  `Mcp-Session-Id` response header. Both SSE and plain-JSON reply framing are
  parsed. An expired session (HTTP 400/404 on `tools/call`) triggers exactly
  one re-initialize and retry.
- The MCP session cache is keyed by (server URL, digest of the resolved
  credential), cached for `SESSION_TTL_S`, and bounded oldest-first.

## Credential contract

The hook sends **the same MCP credential Hermes already uses** for its
`mcp_servers.<name>` entry (named `kb-mcp` by default), read from the live
config at call time:

- nothing is minted, refreshed, persisted, or written into `config.yaml`;
- the value is never logged, returned, or included in a counter;
- the KB derives **identity and tier** from that credential, so the hook never
  asserts a tier of its own;
- an entry whose value is still an unresolved `${VAR}` placeholder counts as
  *no credential* -- the hook skips instead of sending a placeholder;
- `enabled: false` and legacy `disabled: true` both stop the hook before it
  reads a credential or sends a request; the legacy `disabled` value wins;
- for `auth: oauth`, Hermes stores the current access token in that profile's
  `mcp-tokens/kb-mcp.json` file. For the default profile this is
  `~/.hermes/mcp-tokens/kb-mcp.json`; named profiles use their own
  `~/.hermes/profiles/<name>/mcp-tokens/` directory. The hook reads that file
  read-only, rejects missing/unreadable/unsafe/expired tokens, and never
  refreshes or writes it. Hermes remains responsible for OAuth login and
  refresh; run the Hermes MCP login for the entry once as your own user, then
  restart/reconnect Hermes. The plugin can use the cached access token on
  later turns without a browser;
- for `auth: oauth`, the token store is the sole credential. A stale configured
  `Authorization` header is ignored rather than forwarded; other configured
  headers remain available for routing metadata, while unresolved placeholders
  remain fail-closed;
- OAuth token and metadata files are opened through an ownership/mode-checked,
  no-follow descriptor chain, so symlinked profile or token directories fail
  closed.

Consequence: the injected block is searched as the agent's own KB identity,
the KB audit trail names that identity, and the plugin adds no secret of its
own.

## Configuration

One optional environment variable, read once at import:

| Variable | Default | Meaning |
|---|---|---|
| `KB_PROMPT_CONTEXT_SERVER` | `kb-mcp` | `mcp_servers.<name>` entry to reuse |

Everything else is the Hermes `mcp_servers` entry itself (`url`, `headers`,
`auth`, `enabled`/`disabled`) plus the tuning constants at the top of
`__init__.py`: `K`, `TIMEOUT_S`, `INIT_TIMEOUT_S`, `SESSION_TTL_S`,
`THROTTLE_S`, `MIN_PROMPT_LEN`, `MAX_QUERY_CHARS`, `SNIPPET_CHARS`,
`VECTOR_FLOOR` / `BM25_FLOOR` (the "confident hit" gate). See
[docs/configuration.md](docs/configuration.md) for the full reference.

## Install

The manifest name is `kb-prompt-context`; use the managed plugin slot rather
than the repository basename. Install with the plugin disabled, then enable it
as a separate step after you have checked it:

```bash
RELEASE_SHA=$(git ls-remote https://github.com/Purple-Girafa/hermes-knowledge-context.git \
  "refs/tags/v0.4.8" | cut -f1)
hermes plugins install https://github.com/Purple-Girafa/hermes-knowledge-context.git \
  --ref "$RELEASE_SHA" --no-enable --yes-deps
```

Verified against Hermes Agent v1.1.1. `--ref` pins the install to one immutable
40-character Git commit SHA (supported on Hermes v1.1.1 and newer);
`--yes-deps` keeps the install non-interactive. Inspect it with
`hermes plugins show kb-prompt-context`.

The installer places the plugin at `~/.hermes/plugins/kb-prompt-context/`.
Verify the installed plugin's reported version before enabling.
Installation alone does not register the hook. Enable it separately, after you have
checked it:

```bash
hermes plugins enable kb-prompt-context --allow-tool-override
```

The `--allow-tool-override` flag makes the enable non-interactive.
For a local git checkout, install through an explicit `file://` URL (a bare
local path is rewritten to a github.com URL and fails):

```bash
hermes plugins install "file:///path/to/hermes-knowledge-context" --ref "$RELEASE_SHA" --no-enable --yes-deps
```

## Diagnostics

`get_counters()` returns in-process counters -- `injected`, `skipped_short`,
`skipped_throttle`, `below_threshold`, `no_credentials`, `insecure_url`,
`redirected`, `http_error` (by status), `http_exception`, `timeout`,
`network_error`, and `malformed_response`. A one-line snapshot is logged every
100 decisions. One 401 warning per session is bounded to 1024 warning keys;
the MCP session cache is separately bounded to 1024 entries with oldest-first
eviction. No prompt text is ever persisted. `reset_diagnostics()` clears
counters, one-shot warnings and cached sessions (test helper). See
[docs/troubleshooting.md](docs/troubleshooting.md) for the symptom-to-counter
map.

## Security notes

- The server URL must be `https`; plain `http` is accepted only for a loopback
  address (`localhost`, `127.0.0.1`, `::1`). Redirects are refused, so the
  credential is never sent to another origin.
- The credential value never reaches logs, counters or return values; an
  unresolved `${VAR}` placeholder is never sent.
- Responses are capped at 1 MiB; anything larger counts as malformed.
- The OAuth token store is read-only and opened without following symlinks,
  with ownership and permission-mode checks; a redirected or foreign-owned
  file fails closed.
- The throttle marker holds only a timestamp under a session-id digest; no
  prompt content is written anywhere.

## Notes

- `kbmcp_transport.py` is vendored byte-for-byte from the shared KB plugin
  transport; CI (`scripts/check_kbmcp_transport.py`) fails if it drifts from
  its pinned sha256.
- The hook is fail-open at its outermost boundary: any unexpected error
  returns `None` and is counted where possible.

## Tests

```
uv run --no-project --python 3.12 --with ruff ruff check .
uv run --no-project --python 3.12 --with pytest --with hypothesis python -m pytest -q
```

The suite includes hypothesis property tests (`tests/test_properties.py`)
over the reply parser, the URL policy, session-key derivation, token-file name
sanitisation, expiry coercion, the hit-strength gate and the context-block
formatter.

## License

Apache-2.0. See [LICENSE](LICENSE).

Copyright 2026 Purple Girafa. See [NOTICE](NOTICE).
