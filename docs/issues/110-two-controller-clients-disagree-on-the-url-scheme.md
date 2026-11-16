---
title: "The two controller clients disagree on the URL scheme, so a controller served over plain HTTP reaches one and not the other"
date: 2026-11-16
status: resolved
severity: low
components: [core/utils/client, diagnostics/port_diagnostics_tools, core/utils/auth]
found_by: building the issue 109 contract stub (the stub had to be HTTPS because of this)
---

# The two controller clients disagree on the URL scheme

## Problem

`Credentials.from_env` parses `UNIFI_URL` and keeps only the host and port; the scheme is
dropped (`core/utils/auth.py`). The two clients then pick a scheme by different rules:

- `UniFiClient.connect` (async; every catalog tool, the planner, the write path) always
  builds `https://{host}:{port}`.
- `_SharedSyncSession._build` (the sync `UnifiApiClient` behind `inspect_switch_port` and the
  other port diagnostics) uses `http` when `credentials.port == 80`, else `https`.

So `UNIFI_URL=http://controller:8080` is silently fetched over HTTPS by both; `UNIFI_URL=
http://controller:80` is HTTP for the sync tools and HTTPS for the async ones. A self-hosted
Network application fronted by a plain-HTTP reverse proxy, or a lab controller, would see the
async tools fail with `CONTROLLER_UNREACHABLE` (a TLS handshake against a plaintext port) while
`inspect_switch_port` works, or the reverse. Every UniFi OS console is HTTPS on 443, which is why
nobody has hit this.

It also shaped the issue 109 stub: it had to generate a certificate and serve HTTPS, since no
flag or URL form makes both clients speak HTTP to localhost.

## Recommended fix

Carry the scheme through `Credentials` (`scheme: Literal['http', 'https'] = 'https'`, set from
the `UNIFI_URL` prefix, default `https` for a bare `UNIFI_HOST`), and have both clients build
`f'{credentials.scheme}://{host}:{port}'`. Remove the port-80 rule from `_build`. Tests: a
`Credentials.from_env` row for each URL form, and one assertion per client that the base URL
follows the scheme. The contract stub can then offer an HTTP mode, which drops the
`cryptography` use from the test tree.

Does this break anything today? No: every documented configuration is `https://` or a bare
host, and both forms keep producing HTTPS.

## Resolution (2026-11-16)

Fixed as recommended in commit `541c18c`:

- `Credentials` has `scheme: Literal['http', 'https'] = 'https'`. `from_env` sets it from the
  `UNIFI_URL` prefix; a bare `UNIFI_HOST`, or a URL without a scheme, is `https`.
- `UniFiClient.connect` and `_SharedSyncSession._build` both build
  `f'{scheme}://{host}:{port}'`. The sync client's port-80 rule is gone: `UNIFI_HOST=x` with
  `UNIFI_PORT=80` is now `https://x:80` for both clients (before, the sync client alone made it
  `http://x:80`). A plain-HTTP controller is configured with `UNIFI_URL=http://...`; no test
  depended on the old rule.
- `apply_credentials_to_env` (Keychain/1Password results exported for the sync tools) now also
  writes `UNIFI_URL={scheme}://{host}:{port}` beside `UNIFI_HOST`/`UNIFI_PORT`, so an `http`
  credential survives the round trip through the environment. `UNIFI_HOST`/`UNIFI_PORT` stay
  for the readers of those keys.

One decision beyond the issue text: the default port follows the scheme, so `UNIFI_URL=http://x`
is `http://x:80`, not `http://x:443` as the old `parsed.port or 443` made it. This matches the
`network_api` family's origin derivation from the same URL (`Origin('http', host, 80)`); an
explicit port is unchanged. Tests: `tests/mcp/test_url_scheme.py` (a `from_env` row per URL
form, the env round trip for both schemes, and one base-URL assertion per client for `http` and
`https`, none reaching a socket). The contract stub's HTTP mode is left for issue 109's suite to
adopt when it next changes; the stub's HTTPS still works.
