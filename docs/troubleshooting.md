# Troubleshooting

The hook is fail-open: when anything is off, the turn simply proceeds without
a context block. That makes the counters the primary diagnostic surface.

## Reading the counters

Call `get_counters()` in a Hermes debugging context, or watch the log: a
one-line snapshot is emitted every 100 hook decisions, prefixed
`kb prompt-context counters`. The counters are in-process and reset with
`reset_diagnostics()`.

| Counter | What happened | What to check |
|---|---|---|
| `injected` | A confident block was prepended. Working as designed. | Nothing. |
| `skipped_short` | Prompt shorter than `MIN_PROMPT_LEN` (20). | By design. |
| `skipped_throttle` | This session was injected within `THROTTLE_S` (120 s). | By design; the marker lives under `<hermes home>/kb-hook-state/`. |
| `no_credentials` | No usable credential for the turn. | See the list below. |
| `insecure_url` | The entry URL is neither `https` nor loopback. | Fix the entry `url`. |
| `redirected` | The server answered with a redirect; it was refused. | Point the entry at the final URL; redirects are never followed. |
| `http_error` (by status) | The server answered with an HTTP error. | See the status table below. |
| `http_exception` | An incomplete HTTP reply (protocol-level failure). | Server version and proxy behaviour. |
| `timeout` | `TIMEOUT_S` (4 s) or `INIT_TIMEOUT_S` (3 s) elapsed. | Server latency; raise the constant deliberately if needed. |
| `network_error` | DNS, connect or TLS failure. | Reachability of the server address. |
| `malformed_response` | The reply was not the expected shape, or exceeded 1 MiB. | Server protocol; both SSE and plain-JSON framing are supported, so check the server actually speaks Streamable-HTTP MCP. |
| `below_threshold` | The search ran but no hit cleared `VECTOR_FLOOR` / `BM25_FLOOR`. | By design: weak results are not padded. Only lower the floors deliberately. |

`no_credentials` covers every credential-side failure: config unreadable, the
entry not a mapping, the entry disabled (`enabled: false` or legacy
`disabled: true`), an unresolved `${VAR}` reference in the URL or headers, a
missing or blank `Authorization` header for a non-OAuth entry, and all
OAuth token-store problems: file missing, unreadable, owned by another user,
group/other permission bits set, a symlinked path component, missing or
malformed expiry, token expired within the 30-second skew, or an issuer that
does not match the metadata sidecar.

## HTTP statuses

| Status | Meaning | Action |
|---|---|---|
| 401 | The credential was rejected. One warning per session is logged. | Re-run the Hermes MCP login for the entry (or rotate the header credential), then restart/reconnect Hermes. |
| 400 / 404 | The cached MCP session expired. | The hook already drops the session and retries once with a fresh handshake. If the counter keeps climbing, the server is expiring sessions mid-request or rejecting handshakes. |
| 5xx | Server-side failure. | Check the KB server; the hook never retries beyond the session rule. |

## OAuth entries

- The token file is Hermes' job to write and refresh; this plugin only reads
  it. If `no_credentials` climbs on an `auth: oauth` entry, check that the
  Hermes MCP login for the entry completed and that the token file exists
  under the right profile directory.
- A token expiring within 30 seconds counts as expired: wait for Hermes to
  refresh rather than working around the skew.
- The file must be owner-only and never a symlink; if you moved profile
  directories around, recreate the store rather than linking it.

## Installation problems

- The manifest name is `kb-prompt-context`, not the repository directory
  name. Check `hermes plugins` output for the slot actually used.
- Installing does not enable the hook. `hermes plugins enable
  kb-prompt-context` is a separate, deliberate step.
- Pin releases by the 40-character commit SHA of the release tag, never by
  branch name, so the deployed bytes stay auditable.

## Build problems

- `scripts/check_kbmcp_transport.py` fails when the vendored
  `kbmcp_transport.py` drifts from the pinned sha256. Transport changes must
  be mirrored across the plugins that vendor it, then the pin re-committed;
  do not edit one copy alone.
- The test suite needs `pytest`, `hypothesis` and `ruff` (see the test
  section of the README).
