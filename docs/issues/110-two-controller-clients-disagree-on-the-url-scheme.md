---
title: "The two controller clients disagree on the URL scheme, so a controller served over plain HTTP reaches one and not the other"
date: 2026-11-16
status: open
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
