# Changelog

All notable changes to Hermes Knowledge Context are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.4.8] - 2026-12-26

- README: replaced the stale Hermes v0.19.0 install wording with verified Hermes Agent v1.1.1 instructions: `--ref "$RELEASE_SHA"` pins the install to one immutable 40-character commit SHA, `--yes-deps` keeps installs non-interactive, and `file://` URLs work for local git checkouts. Version-pin bump only; no code changes.

## [0.4.7] - 2026-12-26

### Fixed
- README: replaced the invalid `--ref`/`--no-deps` install flags with the verified Hermes v0.19.0 install and enable commands; documented `--allow-tool-override` for non-interactive enable and local-path install for version pinning.

## [0.4.6] - 2026-12-26

### Changed
- Normalized the public GitHub repository name to `Purple-Girafa/hermes-knowledge-context`, updated the README title, install URL, `NOTICE`, and version metadata.

## [0.4.5] - 2026-12-26

### Fixed
- Replace paraphrased `LICENSE` text with the verbatim OSI Apache License 2.0 text.

## [0.4.4] - 2026-12-26

### Added

- Purple Girafa logo (`assets/logo.png`) and root `NOTICE` file.

### Changed

- Standardized the README header, badges, and license footer to match the Purple Girafa GitHub layout.

## [0.4.3] - 2026-12-22

### Changed

- Licensed under Apache-2.0.
- Install instructions point at the public GitHub repository.
- Configuration reference and troubleshooting moved to `docs/`.

### Added

- Property-based tests for the parser, URL policy, session keys, token file
  names, expiry handling and formatter.

## [0.4.2] - 2026-12-03

### Fixed

- **`reset_diagnostics()` now resets the shared transport.** The vendored
  module's once-only insecure-URL warning flag (`_WARNED_UNRESOLVED_ENTRY`) and
  session map are reset through `_transport.reset_diagnostics()`, so the warning
  can fire again after a reset (it previously stayed latched across tests).

## [0.4.1] - 2026-12-03

### Changed

- **Vendored the shared kb-mcp transport.** The redirect-refusing opener, the
  credential-digest session cache (bounded LRU), the 1 MiB response cap, the
  JSON/SSE reply parser, the profile resolution scope and the four transport
  exceptions now live in a byte-identical `kbmcp_transport.py` vendored from
  the shared KB plugin transport. The plugin re-exports those names, so its
  public surface is unchanged, and a CI sha-pin (`scripts/check_kbmcp_transport.py`)
  fails the build if the vendored file drifts from the shared copy. The
  plugin-specific OAuth credential resolver, the 400/404 session retry, the
  hit-strength gate, counters and hook wiring are unchanged.
