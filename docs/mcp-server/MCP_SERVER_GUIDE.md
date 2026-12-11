# UniFi Management MCP Server

## Overview

`unifi-mcp` is a stdio [Model Context Protocol](https://modelcontextprotocol.io/) server over
the same Python modules the `unifi-mapper` CLI uses. It registers **104 tools** in nine
categories (see [Tool categories](#tool-categories) and the [tool index](#tool-index)). Every
tool it will run is read-only against the controller, with one plan-bound exception. Three of
the four tools that would change it are refused over MCP (see
[Control boundary](#mcp-control-boundary)); those changes go through the `unifi-mapper` `stp`
and `radio` commands, which preview by default and write only when told
(`stp apply --plan … --no-dry-run`, `stp optimize --apply`, `radio optimize --apply`,
`radio restore --apply`, `inventory update-firmware --apply`,
`inventory push-firmware --apply`, and every `discover` entry point with `--apply`). The
fourth, `apply_port_plan`, is registered only when the operator opts in and asks the human to
confirm before it writes (see [Port writes](#port-writes-opt-in)). Four more tools, which run
`ping`, `traceroute` or `nslookup` on the gateway over SSH, are held back unless the operator
opts in (see [Active probes](#active-probes-opt-in)).
The [MCP standards review](MCP_STANDARDS_REVIEW.md) audits the server against the MCP
specification and SDK guidance, and lists the decisions still open.

## Technology Stack

- Python 3.12 (`requires-python = ">=3.12"`; 3.12 is the tested interpreter, so the launch
  commands below pin it with `--python 3.12`)
- The official MCP Python SDK, `mcp>=1.30,<1.31`, using its bundled FastMCP
  (`mcp.server.fastmcp`). The SDK is pinned to one minor because the server relies on FastMCP
  internals; see the comment in `pyproject.toml`
- pydantic 2, PyYAML 6, httpx, loguru; packaged with hatchling and launched with uv/uvx

## Project Structure

```text
src/unifi_mapper/mcp/
├── server.py      # entry point (main), meta-tools, lifespan, surfaces, resources, prompts
├── config.py      # CWD-independent config discovery, credential families, UNIFI_MCP_* settings
├── registry.py    # ToolRegistry: manifest loading and validation, search, metadata
├── catalog.py     # ToolCatalog: builds SDK tools (schemas, titles, annotations) lazily
├── runner.py      # ToolRunner: validate, gate, run, mask and package every tool call
├── manifests/     # YAML tool metadata, one file per category
└── tools/         # thin wrappers for the Network Integration API and Protect
```

## Launching

> [!WARNING]
> **Never run a bare `uvx unifi-mcp`.** `unifi-mcp` on PyPI is an unrelated third-party
> package: a bare `uvx unifi-mcp` downloads and runs it, and hands it any `UNIFI_*`
> credentials in your environment. Always launch this server with `--from <path>` or
> `--from git+https://github.com/NetDevAutomate/unifi_management_cli@<tag>`.
> `unifi-mcp --version` prints the distribution name, so you can confirm what you launched:
> `unifi-mcp (unifi-management-cli 0.2.0; mcp SDK 1.30.0)`.

| Mode | Command | Notes |
| --- | --- | --- |
| uvx, local path (recommended) | `uvx --python 3.12 --from /ABS/PATH/TO/unifi_management_cli unifi-mcp` | Builds the checkout into a cached tool environment. Config from [discovery](#configuration) |
| uvx, git | `uvx --python 3.12 --from git+https://github.com/NetDevAutomate/unifi_management_cli@v0.2.0 unifi-mcp` | Serves what is pushed and tagged on GitHub. Until `main` is pushed and `v0.2.0` is tagged, this mode serves an older release (a user action, design D7) |
| Installed tool | `uv tool install --python 3.12 /ABS/PATH/TO/unifi_management_cli`, then point the client at the absolute path of the installed `unifi-mcp` (usually `~/.local/bin/unifi-mcp`) | GUI apps start with a minimal `PATH`, so use the absolute path |
| Legacy dev | `uv --directory /ABS/PATH/TO/unifi_management_cli run unifi-mcp` with `UNIFI_CONFIG=/path/to/prod.env` in the client's `env` | Runs from the repo's `.venv` and `uv.lock` |
| Legacy wrapper | `scripts/unifi-mcp-launch.sh` | Sources `$UNIFI_MCP_ENV` (default `$XDG_CONFIG_HOME/unifi_management_cli/prod.env` when that variable is absolute, else `~/.config/unifi_management_cli/prod.env`), exports every key, then runs the legacy dev command. Still supported |

Only the two legacy modes read `uv.lock`. The uvx and installed-tool modes resolve from the
dependency bounds in `pyproject.toml`. The cache keys below also apply to the legacy modes'
editable install: the first launch or `uv run` after a source edit rebuilds it, which takes a
second or less and is reported on stderr, never on the stdout JSON-RPC stream.

**After changing the checkout.** uvx caches the build of a local path and rebuilds it only
when a cache key changes. `pyproject.toml` sets `[tool.uv] cache-keys` to `pyproject.toml`,
`src/**/*.py` and `src/**/*.yaml`, so the next plain launch picks up any code, manifest or
bundled AP capability catalogue edit, committed or not, and reuses the cached build otherwise:

```bash
uvx --python 3.12 --from /ABS/PATH/TO/unifi_management_cli unifi-mcp
# an installed tool doesn't rebuild on its own; reinstall it:
uv tool install --python 3.12 --reinstall /ABS/PATH/TO/unifi_management_cli
```

Restart the MCP client (or reconnect the server) so it relaunches. `uvx --refresh` and
`uvx --reinstall` don't force a rebuild of a local path (uv 0.11.8); without the cache keys
both kept serving the old build. `tests/mcp/test_packaging.py` checks the keys offline and,
with `--run-slow`, proves that an edit reaches the next launch.

### Command-line flags

| Flag | Effect |
| --- | --- |
| *(none)* | Serve MCP over stdin/stdout. stdout carries only JSON-RPC; logs and warnings go to stderr |
| `--version` | Print `unifi-mcp (unifi-management-cli <version>; mcp SDK <version>)` and exit 0 |
| `-h`, `--help` | Print usage and exit 0 |
| `--surface discovery\|direct` | Choose the [tool surface](#tool-surfaces) (case-insensitive). An invalid value exits 2 |
| `--config PATH` | Use this env file. Missing or unreadable exits 2 |
| `--check` | Print, as JSON, where config comes from, which credential families are ready (key names only, never values), the surface, how many tools each surface lists, whether the active probes are listed (`active_probes`: `enabled` and the `held` names) and where the MCP call log goes (`call_audit`: its path, or `off`), then exit 0 if the controller family is ready, else 1. Never contacts the controller, Keychain or 1Password |

Unknown arguments are reported on stderr and ignored. Neither `--version` nor `--help` reads
any config.

```bash
uvx --python 3.12 --from /ABS/PATH/TO/unifi_management_cli unifi-mcp --surface direct --check
```

## Configuration

The server never reads a `.env` in its working directory (under uvx the working directory is
whatever the MCP client chose). It picks **one** env file, first match wins:

1. `--config PATH` (missing → exit 2).
2. `UNIFI_CONFIG=/path/to/file.env` (a leading `~` is expanded). If that file is missing, the
   server warns on stderr, loads **no** file (it never falls through to another, which might be
   a different site) and still starts.
3. `$XDG_CONFIG_HOME/unifi_management_cli/prod.env`, then `default.env`, when `XDG_CONFIG_HOME`
   is set to an absolute path (a relative one is ignored, as the XDG spec says).
4. `~/.config/unifi_management_cli/prod.env`, then `default.env`.
5. `~/.config/unifi_network_mapper/prod.env` (legacy; loaded with a deprecation warning).
6. Nothing: the server still starts. `search_tools`, `get_tool_info` and the resources work;
   tools that need credentials return `[CONFIG_MISSING]` naming the files tried.

File format: `KEY=VALUE` lines, `#` comments, surrounding quotes stripped. A malformed line is
skipped with a stderr warning that names the line number, never the value. Keep the file
private (`chmod 600`); `.env.example` in the repo lists the controller keys.

**Credential families.** Keys are loaded per family, so one client can never mix two
controllers:

| Family | Keys | Ready when |
| --- | --- | --- |
| `controller` | `UNIFI_URL`/`UNIFI_HOST`, `UNIFI_PORT`, `UNIFI_SITE`, `UNIFI_VERIFY_SSL`, `UNIFI_CONSOLE_API_TOKEN`/`UNIFI_API_TOKEN`, `UNIFI_USERNAME`, `UNIFI_PASSWORD`, `UNIFI_SSH_USERNAME`, `UNIFI_SSH_PASSWORD` | URL or host, plus a token or username and password |
| `network_api` | `UNIFI_NETWORK_*` | `UNIFI_NETWORK_HOST`, `UNIFI_NETWORK_API_KEY` and `UNIFI_NETWORK_SITE_ID`, each of which the controller family can stand in for (below) |
| `protect` | `PROTECT_*` | `PROTECT_HOST`, `PROTECT_USERNAME` and `PROTECT_PASSWORD` |
| `routeros` | `ROUTEROS_*` | `ROUTEROS_URL`, `ROUTEROS_USERNAME` and `ROUTEROS_PASSWORD` |

- `UNIFI_SSH_USERNAME` and `UNIFI_SSH_PASSWORD` travel with the controller family so a file
  stays one site. Over MCP only the [active probes](#active-probes-opt-in) use them, and only
  when the server starts with `UNIFI_MCP_ALLOW_ACTIVE_PROBES=1`; the CLI's `gateway` and SSH
  `diagnose` commands use them always.
- The `network_api` family no longer needs its own three keys when the controller family is
  configured ([issue 037](../issues/037-launch-config-network-family-incomplete.md)). With
  `UNIFI_NETWORK_HOST` unset the host, port and scheme come from `UNIFI_URL`; with
  `UNIFI_NETWORK_SITE_ID` unset the site id is resolved at the first call by one
  `GET /v1/sites` matched on `internalReference == UNIFI_SITE` (`default` when unset) and
  cached for the process, and zero or several matches are a `[CONFIG_INVALID]` naming what
  was found; with `UNIFI_NETWORK_API_KEY` unset, `UNIFI_CONSOLE_API_TOKEN` stands in **only**
  when the network host is the same origin (scheme, host and port) as `UNIFI_URL`. The
  console token is never sent to another host, and the client follows no redirect. An
  explicit `UNIFI_NETWORK_*` key always wins. `--check` reports the deferred steps under the
  family's `derived` list (`host: derived from UNIFI_URL`, `site id: resolved at first call`,
  `key: console token (same origin)`) without contacting the controller.
- For `protect`, use a dedicated local, view-only Protect account, not the console's admin
  login. The five Protect tools haven't been verified against a live console yet
  ([issue 034](../issues/034-protect-has-no-live-account.md)).
- `routeros` is a MikroTik switch inside the UniFi L2 domain, read over its REST API
  (RouterOS 7.1+; enable the `www-ssl` service). `ROUTEROS_URL` is `https://host` (a bare
  host means `https://`); use a user in the RouterOS `read` group. Optional
  `ROUTEROS_VERIFY_SSL` (default `false`, RouterOS ships a self-signed certificate),
  `ROUTEROS_TIMEOUT` (seconds, default 10) and `ROUTEROS_ALLOW_HTTP` (default `false`): an
  `http://` URL sends the password in clear text on every request, so it is refused with
  `CONFIG_INVALID` unless `ROUTEROS_ALLOW_HTTP=true`. `get_routeros_overview` reports
  `transport_security` (`verified`, `unverified` or `none`). The two tools
  (`get_routeros_overview`, `check_routeros_links`) send `GET` and one-shot `monitor` only.

- A family with **any** key in the client's environment belongs to the environment and is
  never topped up from the file (a partial export stays not-ready and `--check` says so).
- An auto-discovered file (steps 3–5) is applied only if every host the client exported
  (`UNIFI_URL`/`UNIFI_HOST`, `UNIFI_NETWORK_HOST`, `PROTECT_HOST`, `ROUTEROS_URL`) matches the same host in the
  file. Otherwise the file isn't applied at all, `--check` shows a `skipped_reason`, and the
  fix is to set `UNIFI_CONFIG` to the file for that site.
- An explicit file (`--config`, `UNIFI_CONFIG`) is applied per family regardless of host.
- Other keys in the file (`UNIFI_TIMEOUT`, …) are applied only where not already set.
  `UNIFI_CONFIG` and `UNIFI_MCP_*` are never read from a file.

**Keychain / 1Password fallback.** When the controller family isn't ready from the
environment or the file, the first controller tool call runs the existing
`get_credentials()` chain (macOS Keychain service `unifi-mcp`, then the 1Password CLI, with
stdin from `/dev/null` so it can never read the JSON-RPC pipe) on a background thread. The call
waits at most `UNIFI_MCP_CREDENTIAL_TIMEOUT` seconds (default 15) and then returns
`[CONFIG_MISSING]`; a late success is used by the next call, and a failed lookup is retried
after 60 s. Other requests keep being answered while it waits.

**Per-process state.** One server process logs in to the controller once: the lifespan
installs a shared client (connect timeout 10 s, request timeout 30 s) that every async tool
borrows, behind a read-only HTTP transport that refuses any request that could change the
controller. If the controller answers a borrowed request with 401 (for example an expired
password session), the shared client logs in again once and the request is retried once; a
second 401 is reported as an error. Credentials are re-resolved for that login, but the
config file is read into the process environment at start-up, so a token or password
changed in the file still needs a server restart (issue 020). The sync port-diagnostics tools
(`diagnose_switch_port`, `get_switch_ports`, `diff_port_profiles`, `get_client_history`,
`get_device_events`, `get_recent_events`, `get_port_counter_rates`, `audit_link_speeds`,
`audit_port_profile_usage`, `inspect_switch_port`) share one guarded sync client the same
way (issue [021](../issues/021-sync-diagnostic-path-logs-in-per-call.md)): logged in on the
first call, the read-only guard installed straight after the login and kept through any
re-login, logged out when the server shuts down (after a bounded wait for calls still
running; a call still running at the bound keeps the session open). On a 401 the client
logs in again once and replays the refused request once; a second 401 is reported as that
request's failure. Each call's `request_audit` (and its `UNIFI_MCP_REQUEST_AUDIT` lines)
still lists only that call's requests, including a replay: the collector travels with the
call into its worker thread, so two concurrent calls never mix. One consequence of sharing:
the client's LLDP neighbour-name cache (MAC to adopted-device name, built on the first
`inspect_switch_port` or bundle) lives for the server process, so a device adopted or
renamed afterwards resolves by name after a restart. The `network_api` and `protect` tools
open their own guarded client per call
(the Integration API's GET-only transport, and `ReadOnlyProtectApiClient`).

`get_clients` returns one page, `{total, returned, offset, limit, next_offset, truncated,
clients}`: `limit` 1-1000 (default 200), sorted by client ID. It reads the controller's whole
list on every call and filters it first, so `total` counts every client that matches (only
connected clients while `active_only` is true, the default; every client when it is false);
pass a page's `next_offset` as the next `offset` until it is null. A failure is an error
result (`CONTROLLER_UNREACHABLE`, `AUTHENTICATION_FAILED` or `API_ERROR`), never a page.

> [!IMPORTANT]
> **Breaking change in the 0.2.0 port: `get_clients` returns a page object, not a list.**
> Before, it returned a bare list of client objects, and `[{error}]` on failure. A caller
> that iterates the result must read `result['clients']` instead, and follow `next_offset`
> to get more than one page (200 clients by default). Since 0.3.0 a failure is an error
> result with `isError: true` (issue 011), so there is no `error` key to read at all.

```json
{
  "total": 230,
  "returned": 200,
  "offset": 0,
  "limit": 200,
  "next_offset": 200,
  "truncated": true,
  "clients": [{"id": "…", "name": "Phone A", "mac_address": "02:00:00:00:02:01", "...": "…"}]
}
```

Call it again with `offset: 200` for the last 30 clients (`next_offset` is then null and
`truncated` false).

### Environment variables

| Variable | Default | Valid values | On an invalid value |
| --- | --- | --- | --- |
| `UNIFI_CONFIG` | unset | path to a readable env file | stderr warning; no file loaded; server starts |
| `UNIFI_MCP_TOOL_SURFACE` | `discovery` | `discovery`, `direct` (case-insensitive) | stderr warning; `discovery` |
| `UNIFI_MCP_ALLOW_ACTIVE_PROBES` | unset (off) | exactly `1` lists the [active probes](#active-probes-opt-in); unset or empty holds them back | the server does not start: stderr names the variable and the value, exit 2 (`--check` too). Deliberately not the warn-and-fall-back of the rows above: see [Active probes](#active-probes-opt-in) |
| `UNIFI_MCP_ALLOW_PORT_WRITES` | unset (off) | exactly `1` registers `apply_port_plan`, the [plan-bound port write](#port-writes-opt-in); unset or empty leaves it unregistered | the server does not start: stderr names the variable and the value, exit 2 (`--check` too), for the same reason as the row above |
| `UNIFI_MCP_TOOL_TIMEOUT` | 270 | seconds, 5–3600 | stderr warning; 270 |
| `UNIFI_MCP_CREDENTIAL_TIMEOUT` | 15 | seconds, 1–120 | stderr warning; 15 |
| `UNIFI_MCP_MAX_CONCURRENCY` | 4 | integer, 1–32 | stderr warning; 4 |
| `UNIFI_MCP_LOG_LEVEL` | `WARNING` | a loguru level name | stderr warning; `WARNING` |
| `UNIFI_MCP_CALL_AUDIT` | on: `$XDG_STATE_HOME/unifi_mapper/mcp-audit.jsonl` (default `~/.local/state/…`) | `on`/`true`/`1`/`default`; `off`/`false`/`0`/`none`; an absolute path (any case; `~` expanded) | a relative path or anything else: stderr warning; the call log is off |
| `UNIFI_MCP_REQUEST_AUDIT` | unset (no request lines) | `on`/`true`/`1` (request lines in the call log); `off`/`false`/`0`/`none` or `default` (none); any other value: path of a separate JSON-lines file | `on` with the call log off: stderr warning; none |
| `UNIFI_MCP_ENV` | `…/unifi_management_cli/prod.env` | path; read only by `scripts/unifi-mcp-launch.sh` | the script exits 1 |
| `UNIFI_PORT_PLAN_DIR` | `~/.local/state/unifi_management_cli/port-plans` | a directory (`~` expanded); a plain setting, so the config file may set it too | — (created on first save) |
| `UNIFI_PORT_WRITE_AUDIT` | `~/.local/state/unifi_management_cli/port-writes.jsonl` | a file path (`~` expanded); a plain setting like the row above | — (a failed append is logged, never hides the write) |
| `XDG_CONFIG_HOME` | `~/.config` | directory | — |

### What the call log holds

The server writes one JSON line per catalog tool call (through `execute_tool` or the direct
surface) to `$XDG_STATE_HOME/unifi_mapper/mcp-audit.jsonl`, on by default
(`UNIFI_MCP_CALL_AUDIT`; issue [013](../issues/013-mcp-audit-log-and-result-cap.md)):

```json
{"t": "2026-01-01T12:00:00.000+00:00", "epoch": 1767268800.0, "kind": "call", "pid": 4242, "tool": "get_clients", "surface": "execute_tool", "arg_keys": ["active_only", "limit"], "unknown_keys": 0, "duration_ms": 182.4, "outcome": "ok"}
```

- `tool` is the registered name. A name the registry doesn't hold is client text, so it is
  written as `"<unregistered>"` with `tool_name_length`, never the name.
- `arg_keys` lists only the keys that are the tool's own parameter names (at most 64); any
  other key is counted in `unknown_keys`, never named. Argument values, results and error
  messages are never written.
- `outcome` is `ok`, the error code (`INVALID_PARAMETERS`, `MUTATION_REFUSED`,
  `ACTIVE_PROBES_DISABLED`, `TOOL_NOT_FOUND`, `CONFIG_MISSING`, `TIMEOUT`, …), or `CANCELLED` for a call the client
  cancelled (still logged, still cancelled).
- The meta-tools (`search_tools`, `get_tool_info`, `list_categories`) aren't logged.

The file and its lock, `<file>.lock` beside it (`mcp-audit.jsonl.lock` by default), are kept
`0o600` on every write, not only when they are created: one of yours with group or other
permissions is made private again, and one owned by another user, or a symbolic link in the
place of either, is never written. The default directory, `$XDG_STATE_HOME/unifi_mapper`, is
kept `0o700` the same way. The directory of a path you give in `UNIFI_MCP_CALL_AUDIT` is never
changed (one the log creates is made `0o700`): when another user owns it, or it has group or
other write permission, the log turns off with one warning and writes nothing there.

The log is capped at 16 MiB (compacted to 80%, oldest lines first) and locked per write, so
several server processes can share it. A write waits at most 5 s to take the lock. If the lock
is still held then, that write's lines (the call line and any buffered request lines) are
dropped with one warning (once per process), and the log stays on. For the next 30 s, writes
drop their lines without trying the lock, so a lock that is never released does not cost
every logged call 5 s; the next write that takes the lock starts with a
`{"kind": "lock_timeout", "dropped": N}` line counting the lines dropped since the last one
written, so a gap leaves a trace. The writes run in their own pool of at most 4 worker
threads, never the pool the MCP transport uses, so a slow log cannot hold up or be held up by
the transport. The 5 s covers only the wait, so it is not a limit on a call's total time: the
append and any compaction after the lock is taken, a wait for one of the log's threads when
many calls run at once, and the last write of buffered request lines when the server exits
(which waits for the lock the same way) are outside it.

Any other write that fails (an unwritable path, no home directory, another user's file, lock
or directory, a symbolic link, a given directory others can write to) logs one warning and
turns the log off for that process; no tool result ever changes. `unifi-mcp --check` shows the
path in `call_audit`.

### Request lines

`UNIFI_MCP_REQUEST_AUDIT=on` adds a `{"t", "epoch", "kind": "request", "method", "path"}` line
to the call log for each request the read-only guards let through, written just before the
next call line (buffered in memory, at most 1000, then one `request_overflow` line with the
count). Request lines carry no call id: with concurrent calls they belong to the time window,
not to one call. Any other value but the `off` family and `default` keeps the older form: a
path to a separate file of `{"t": <UTC time>, "method": …, "path": …}` lines. No host, query
string, headers or body is recorded either way. It's how you can show that a session sent
nothing but reads, because every tool family goes through a guard:

- `controller`: the shared client's read-only transport, or the guard on the sync
  diagnostics client (`inspect_switch_port` included). GET and HEAD (no `cmd`/`upd`
  segment), the few read-only query POSTs (`stat/event`, `list/alarm`, v2 `system-log`) and
  logout; the client's own login is sent but not recorded.
- `network_api`: the same transport with a GET-only policy (GET and HEAD, no `cmd`/`upd`
  segment), since every Integration API POST creates an object or runs an action. Nothing
  else is sent.
- `protect`: `ReadOnlyProtectApiClient`, which overrides uiprotect's `request()`: GET and
  HEAD (recorded; no `cmd`/`upd` segment), plus its session login (`POST /api/auth/login`
  or `/api/login`; sent, not recorded). A read is recorded before uiprotect's lazy login,
  so a GET whose login then fails is still recorded: reads can be over-recorded, writes
  never are.

Two uiprotect paths bypass `request()` and so aren't covered: websocket subscriptions and
the private `_get_versions_from_api`. No tool uses either.

## Tool Surfaces

| Surface | `tools/list` shows | Size (measured at this commit) |
| --- | --- | --- |
| `discovery` (default) | the four meta-tools: `search_tools`, `list_categories`, `get_tool_info`, `execute_tool` | 4 tools, about 6.4k characters |
| `direct` | the four meta-tools plus every catalog tool that is not mutating and not a pipeline tool, each with its own input schema, output schema, title and annotations | 93 tools (4 + 89) |

On either surface every catalog tool runs through the same `ToolRunner`, so arguments are
validated, credentials gated, results masked and errors coded identically. The 11 pipeline
tools (STP and 10G report stages whose required argument is a model produced by another tool)
are reachable only through `execute_tool`; the 4 mutating tools are never listed or run (`apply_port_plan` excepted, behind `UNIFI_MCP_ALLOW_PORT_WRITES=1`).
`--check` prints `listed_tools` for both surfaces.

Use `direct` with hosts that defer tool schemas (kiro-cli, Claude Code tool search): the
host keeps the 93 schemas out of context until needed and the model calls tools by name. Use
`discovery` with hosts that load every schema up front (Codex): the model searches, reads one
schema with `get_tool_info`, then calls `execute_tool`.

**Meta-tools.**

- `search_tools(query, category, tags, detail_level)`: find tools. Every word of `query`
  (split on spaces, `_` and `-`) must appear in a tool's name, description or tags, and
  results are ranked by where the words hit (name, then tags, then description), then
  priority; `category` is case-insensitive; a mutating tool's summary carries
  `mutates: true`. `detail_level="full"` adds each tool's `input_schema`.
- `list_categories()`: category → tool names.
- `get_tool_info(tool_name)`: description, parameters, `input_schema`, `output_schema` and
  annotations.
- `execute_tool(tool_name, params)`: run a catalog tool (see [Errors](#errors)).

**Resources.** `unifi://catalog` (every tool's name and description, plus the categories) and
`unifi://config/status` (the resolved config: source, path, files tried and per-family
readiness, key names only).

**Prompts.** `troubleshoot_port_link(switch, port)`, a read-only investigation of a port
linking at the wrong speed, flapping or staying down; `plan_stp_change()`, which steers an STP
change to the CLI (`stp analyze` → `stp report` → `stp optimize --plan` → `stp apply --plan`,
which previews unless `--no-dry-run` is given) and names the read-only `audit_stp_priorities`
for a before-and-after check.

**Annotations.** Catalog tools carry `readOnlyHint: true` (except `snapshot_radio_config`, which
writes a local file), `destructiveHint: false`, `openWorldHint` (false for the six STP pipeline
tools that compute from their input, and for `get_wan_speedtest_history` and
`verify_config_backup`, which read a local file; none of them contacts a controller), and
`idempotentHint: false` for the sampling tools (`get_port_counter_rates`,
`get_ap_retry_rates`, `diagnose_switch_port`, `check_device_freshness`, `audit_ap_room`). `execute_tool` is annotated non-read-only because it can reach
`snapshot_radio_config`. The [active probes](#active-probes-opt-in), when listed, carry
`readOnlyHint: false`, `idempotentHint: false` and `openWorldHint: true`.

## Tool Categories

Counted from `ToolRegistry()` at this commit (104 tools):

| Category | Tools | Covers |
| --- | ---: | --- |
| analysis | 58 | IP conflicts, storms, MAC table, VLAN diagnostics and coverage, STP topology, priority audit, guard, path costs, drift, preflight and snapshots, link quality and link-speed audit, port-profile usage and validation, MTU, QoS, SFP, LAG, PoE and power budgets, uplink redundancy and transparency, client density, DHCP pools, device freshness, capacity, firmware and firmware drift, the device inventory, port-naming capabilities, Wi-Fi radio, neighbouring APs and their baseline, traffic matrix, per-VLAN traffic reports and store coverage, foreign bridges, 10G readiness, and the config-drift, link-error and roaming baseline comparisons |
| connectivity | 4 | Firewall check, path analysis, traceroute, inter-VLAN routing |
| diagnostics | 14 | Health, the all-diagnostics summary, performance, security, connectivity, single-port inspection, all-ports view, port-profile diff, port evidence bundle, one-AP room audit and replacement prerequisites, two-AP observation comparison, WAN health, the recorded speedtest history and offline backup verification |
| discovery | 5 | Find device, IP or MAC; client trace; client history |
| network | 6 | Firewall zones and policies, ACLs, DNS policies, clients, networks (Network Integration API, `network_api` family) |
| observability | 7 | Event, alarm, system-log and admin-audit history; port counter rates and history; site-wide recent events; one device's stats, AP retry rates, raw config objects and the config-change timeline |
| ports | 3 | Port profiles, the port-change plan and the one plan-bound write, `apply_port_plan` (registered only with `UNIFI_MCP_ALLOW_PORT_WRITES=1`) |
| protect | 5 | Cameras, NVR, sensors, lights, doorbells (`protect` family) |
| routeros | 2 | A MikroTik RouterOS switch inside the UniFi L2 domain: per-port link, negotiated rate, bridge VLANs, RSTP role, learned hosts and LLDP neighbour over its REST API, and a check of declared link expectations (`routeros` family) |

Of the 104: 4 are mutating (`apply_stp_changes`, `apply_radio_optimization`,
`restore_radio_config`, `apply_port_plan`) and 11 are pipeline tools, leaving 89 on the direct
surface (90 with `UNIFI_MCP_ALLOW_PORT_WRITES=1`, which adds `apply_port_plan` to both).

Some tools overlap on purpose, and their descriptions say which to use. `get_device_stats`
repeats the CPU, memory, load and uptime that `find_device` reports, and one AP's share of
`get_radio_channel_report`, adding that device's per-radio and per-VAP counters.
`get_config_object` with `kind` `networkconf` returns the full legacy network object, where
`get_networks` reads the Network Integration API.

`get_vlan_traffic_report` reads a local store that only the CLI fills (`vlan-traffic sample`
over SSH, `vlan-traffic rollup` offline). `now`, `1d` and `1w` read its raw samples (kept 8
days); `1m` and `1y` read the hourly and daily rows `rollup` writes for every complete hour and
day, so they are as current as its last run. Each VLAN's `valid_sample_pct` is the share of
its samples (or rollup rows) in the period that gave a rate (a first sample with none before
it, one after a counter reset, or one across a sampler outage, gives none), not the share of
the period that was sampled:
`list_vlan_traffic_periods` gives each tier's earliest and latest time and its gaps. As
ported from the prototype the tool's `1w` was
always empty and `1m` and `1y` left out the newest 8 and about 61 days ([issue
069](../issues/069-vlan-reports-read-tiers-without-recent-data.md)).

### AP room audit

`audit_ap_room` is the counterpart of `unifi-mapper diagnose ap-room` and its
`unifi-mapper diagnose room` alias. It reads one exact AP's identity, current clients,
demonstrated recent visitors, history, attachment, WLAN
configuration and dated WAN evidence. It can take one passive follow-up device snapshot
and compare a replacement against separate feature prerequisites. It never starts an RF
scan, speedtest, SSH probe, reconnect or configuration change.

| Parameter | Default and meaning |
| --- | --- |
| `ap` | Required exact adopted AP name, full MAC or IP; a duplicate name requires a MAC |
| `history_hours` | `24`; integer 1–168, a requested window rather than guaranteed retention |
| `sample_seconds` | `0` for a snapshot, or integer 30–180 for one shared follow-up sample |
| `compare_model` | Absent; exact bundled model or alias (`U6-Pro`, `UAP6MP`, `U7-Pro`) |
| `include_clients` | No caller inclusions; up to 20 distinct full MACs, kept separate from observed associations |
| `price_quote` | Absent; caller `amount` and `currency`, optional `quoted_at`, timezone-aware `supplied_at`, `includes_tax` and `includes_delivery` |
| `budget` | Absent; caller `amount` and `currency`, compared only in matching currencies |
| `installation` | Absent; optional `replacement_mac`, `candidate_firmware`, `lan_destination` MAC, `mounting` (`ceiling`/`wall`) and `environment` (`indoor`/`outdoor`) |

Use decimal strings for monetary amounts, for example
`{"amount": "185.00", "currency": "GBP"}`. The server does not fetch prices or convert
currencies. The bundled catalogue has dated source provenance and basic hardware claims;
missing firmware, security, regional, mesh, physical-installation or power rules remain
unknown. A model's presence is not a guarantee that its features are ready.

The report separates source status from findings. Missing or stale data is explicit,
visitor counts do not establish peak concurrency, and a historical WAN speedtest does not
establish current capacity. The normal `{"ok": true, "result": ...}` envelope may contain
a partial report: check `result.execution`, section statuses, source stop reasons and
truncation counts.

The default allowance is 90 seconds for a snapshot or `sample_seconds + 70` (at most 250),
including five seconds reserved for finalization and subject to an earlier server deadline.
Reads have a nominal 10-second attempt timeout bounded by the remaining allowance. A
collection timeout after the initial inventory yields the accepted evidence with
`execution: "deadline"`; a timeout before inventory yields an error. An admitted worker
read, including an authentication refresh or replay, may finish after the caller stops
waiting. Its late result is discarded, and the worker retains its permit until it ends.

The [AP room audit guide](../guides/ap-room-audit.md) has complete CLI and MCP examples,
report fields, catalogue limitations, and the query, history and output limits.

### Compare two actual APs

`compare_ap_rooms` is the counterpart of `unifi-mapper diagnose compare-rooms` and the
`--compare-ap` option on `diagnose room` / `diagnose ap-room`. It compares actual adopted APs
without requiring their models in the capability catalogue. Use `audit_ap_room` with
`compare_model` for a proposed replacement model.

| Parameter | Default and meaning |
| --- | --- |
| `ap` | Required exact first adopted AP name, full MAC or IP |
| `reference_ap` | Required exact second adopted AP name, full MAC or IP; must resolve to a different AP |
| `history_hours` | `24`; integer 1–168, a requested history window |
| `sample_seconds` | `0` for snapshots, or integer 30–180 for one shared sampling interval |

```json
{
  "tool_name": "compare_ap_rooms",
  "params": {
    "ap": "Office AP",
    "reference_ap": "Reference AP",
    "sample_seconds": 100
  }
}
```

Names match in full without regard to case, and MACs and IPs are normalized. Duplicate
names require exact MACs; model names and partial names are not selectors.

The comparison shares baseline and follow-up device reads across both APs. Its compact
`left` and `right` observations cover radios, bands, current clients, uplinks and freshness;
`metrics` preserves each side's validity and owner measurement window. Partial client
counts are lower bounds. Numeric differences are reference minus first AP and appear only
for compatible valid measurements with matching owner windows. `sources` retains each
AP's collection status and limitations.

Shared polls do not make the APs' traffic, clients or locations comparable under
controlled conditions. This report is an observation comparison, not a speed or coverage
benchmark. It uses the same guarded read-only collection and deadline rules as the
single-AP audit, with no scan, speedtest, client steering or controller changes.

## Errors

`execute_tool` returns the same JSON envelope as both the text block and `structuredContent`:

```json
{"ok": true, "result": {"...": "..."}}
{"ok": false, "error_code": "DEVICE_NOT_FOUND", "message": "...", "suggestion": "...",
 "related_tools": ["..."]}
```

Every failure also sets `isError: true` on the result, so the model and host see it as a
failed call. On the direct surface a failure is a single text block,
`[ERROR_CODE] message — suggestion`, with `isError: true`. The runner never raises.

| Code | When |
| --- | --- |
| `TOOL_NOT_FOUND` | No tool by that name |
| `MUTATION_REFUSED` | The tool changes the controller; use the CLI |
| `ACTIVE_PROBES_DISABLED` | The tool runs a command on the gateway over SSH and the server was not started with `UNIFI_MCP_ALLOW_ACTIVE_PROBES=1`; the message names the command, the suggestion the variable and the `unifi-mapper` command to run instead |
| `PORT_WRITES_DISABLED` | `apply_port_plan` was named while the server was not started with `UNIFI_MCP_ALLOW_PORT_WRITES=1`; the suggestion gives `unifi-mapper ports apply --plan <id>` and the variable |
| `PLAN_BOUND_DIRECT_ONLY` | `apply_port_plan` was named through `execute_tool` while it is registered; it must be called as its own tool, because the confirmation (elicitation) needs that call's request context |
| `PLAN_NOT_FOUND`, `PLAN_ALREADY_USED`, `HELD_CONFIG_BLOCKED`, `ELICITATION_UNAVAILABLE`, `APPLY_DECLINED`, `PLAN_STALE`, `PROFILE_CREATE_UNVERIFIED`, `VERIFY_FAILED` | `apply_port_plan`'s gates, in order; the first six mean nothing was written. `PROFILE_CREATE_UNVERIFIED` means the profile POST was answered without an id: a profile may exist that the apply cannot name, and the port was not changed (`list_port_profiles` shows it; a new plan reuses it by name). `VERIFY_FAILED` means the write landed but the re-read differs: a rollback plan was saved before the PUT. A plain controller error (`API_ERROR` and friends) can arrive after the profile POST or the device PUT; the write audit's `requests` says which were sent. A PUT whose response is lost (`CONTROLLER_UNREACHABLE`) is re-read once: a device that matches the plan is `applied` with `put_response_lost: true`, anything else is `failed` (see [Port writes](#port-writes-opt-in)) |
| `INVALID_PARAMETERS` | Unknown key or a type/range error; the envelope adds `parameters` and `input_schema` |
| `CONFIG_MISSING` | The tool's credential family isn't ready, or the Keychain/1Password lookup didn't finish in time; names the files tried |
| `TIMEOUT` | The call exceeded `UNIFI_MCP_TOOL_TIMEOUT` (270 s by default) |
| `READ_ONLY_VIOLATION` | A tool tried a write and a read-only guard refused it (a bug; nothing was written) |
| `TOOL_FAILED` | Any other exception, as `ExceptionClass: text` |
| domain codes | Raised by the tool itself, e.g. `DEVICE_NOT_FOUND`, `PROFILE_NOT_FOUND`, `CONTROLLER_UNREACHABLE`, `AUTHENTICATION_FAILED`, `CONFIG_INVALID`, `NO_DATA` |

Results and error text are masked: the value of any secret-looking `UNIFI_*`/`PROTECT_*`
variable is replaced wherever it appears, and values under secret-named keys are redacted.
Error messages are capped at 2,000 characters (`TOOL_FAILED` at 500). A `TOOL_FAILED` call
(and an unexpected error in the credential check) is also logged on stderr as one ERROR
line, the tool, the exception's type and its text masked the same way; its traceback,
masked too, only at `UNIFI_MCP_LOG_LEVEL=DEBUG`. The Network and Protect wrappers raise
like every other tool (issue 011): a connection failure is `CONTROLLER_UNREACHABLE`, a 401 or
403 (or a Protect login failure) `AUTHENTICATION_FAILED`, another API status `API_ERROR`, a
Protect controller with no NVR `NO_DATA`, and anything else `TOOL_FAILED`; a write their
read-only guard refuses is `READ_ONLY_VIOLATION`. Before 0.3.0 they returned `{"error": …}`
inside an `ok: true` result.

## Client Configuration

Every snippet points `UNIFI_CONFIG` at an env file instead of putting secrets in the client
config. Replace `/ABS/PATH/TO/unifi_management_cli` with the absolute path of your checkout and
`/Users/you` with your home directory. These are examples; the server never edits client
configs.

Every call has a server-side deadline, `UNIFI_MCP_TOOL_TIMEOUT` (270 s by default, 5–3600;
issue [012](../issues/012-mcp-default-tool-deadline.md)): a wedged controller or a stuck
helper ends as a `[TIMEOUT]` error result, logged on stderr, and frees its concurrency slot.
The default is above the AP room audit's maximum 250-second allowance
and 30 s below the 300 s per-call limit the snippets below give the client: if the client's
limit were the lower one, it would give up first and the server's `[TIMEOUT]` would never
reach the model. If you raise one, keep the client's limit above the server's. The deadline
is measured from the call, so it includes any wait for one of the `UNIFI_MCP_MAX_CONCURRENCY`
slots: a call still queued when it fires is `[TIMEOUT]` and its handler never ran (issue
[090](../issues/090-mcp-deadline-cannot-stop-sync-handlers-or-worker-threads.md)). A
synchronous handler runs in a worker thread, so it neither blocks other calls nor outlives
the deadline from the caller's side. A timeout ends the caller's wait, not the controller
activity: the abandoned handler is not interrupted and runs on in its thread, through any
further controller requests it makes (each bounded by `UNIFI_TIMEOUT` and the retry settings),
until it returns; its result is dropped, never delivered. At
shutdown the server waits up to 3 s for such workers and otherwise exits leaving the
controller session open rather than closing it under them; restarting clears them. Every blocking
hop, a synchronous handler or a port-diagnostics collector, takes a permit from one worker
budget sized to `UNIFI_MCP_MAX_CONCURRENCY`; the permit is held until the worker thread exits,
not until the caller stops waiting, so at most that many abandoned workers can exist however
many calls time out, and the pool the MCP transport reads stdin through is never used, so a
wedged controller cannot stall request reading. The call log's `slot_wait_ms` says how long
each call queued.

### kiro-cli

`~/.kiro/settings/mcp.json` (Kiro defers MCP tool schemas, so use the direct surface; `timeout`
is in milliseconds, 30 s above the server's 270 s deadline):

```json
{
  "mcpServers": {
    "unifi": {
      "command": "uvx",
      "args": ["--python", "3.12", "--from", "/ABS/PATH/TO/unifi_management_cli", "unifi-mcp"],
      "env": {
        "UNIFI_CONFIG": "/Users/you/.config/unifi_management_cli/prod.env",
        "UNIFI_MCP_TOOL_SURFACE": "direct"
      },
      "timeout": 300000
    }
  }
}
```

### Claude Code

```bash
claude mcp add unifi --scope user \
  -e UNIFI_CONFIG=/Users/you/.config/unifi_management_cli/prod.env \
  -e UNIFI_MCP_TOOL_SURFACE=direct \
  -- uvx --python 3.12 --from /ABS/PATH/TO/unifi_management_cli unifi-mcp
```

or the equivalent project-scoped `.mcp.json`:

```json
{
  "mcpServers": {
    "unifi": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--python", "3.12", "--from", "/ABS/PATH/TO/unifi_management_cli", "unifi-mcp"],
      "env": {
        "UNIFI_CONFIG": "/Users/you/.config/unifi_management_cli/prod.env",
        "UNIFI_MCP_TOOL_SURFACE": "direct"
      }
    }
  }
}
```

### Codex

`~/.codex/config.toml`, on the default discovery surface (Codex lists every schema up front):

```toml
[mcp_servers.unifi]
command = "uvx"
args = ["--python", "3.12", "--from", "/ABS/PATH/TO/unifi_management_cli", "unifi-mcp"]
env = { UNIFI_CONFIG = "/Users/you/.config/unifi_management_cli/prod.env" }
# 30 s above the server's own 270 s deadline (UNIFI_MCP_TOOL_TIMEOUT), so [TIMEOUT] arrives.
tool_timeout_sec = 300
```

### Claude Desktop and other GUI hosts

Use the installed-tool mode (absolute path to `unifi-mcp`) or `scripts/unifi-mcp-launch.sh`
as the `command`, because GUI apps start with a minimal `PATH`.

## MCP Control Boundary

No tool that changes the controller runs over MCP, with one plan-bound exception. Mutating
manifest entries (`mutates: true`: `apply_stp_changes`, `apply_radio_optimization`,
`restore_radio_config`, `apply_port_plan`) are never built by the catalog and `execute_tool`
refuses them (`MUTATION_REFUSED`; for `apply_port_plan`, `PORT_WRITES_DISABLED` or
`PLAN_BOUND_DIRECT_ONLY`); the shared async client's transport, the sync diagnostics client's
guard, the `network_api` tools' GET-only transport and the `protect` tools'
`ReadOnlyProtectApiClient` refuse any write a read-only tool might attempt
(`READ_ONLY_VIOLATION`). Any new tool that writes controller state must declare
`mutates: true`; `tests/mcp/test_execute.py` fails if an `apply_*` / `restore_*` tool ships
without it. Two catalog tools write a **local** file: `snapshot_radio_config` and
`plan_port_change`. The exception, `apply_port_plan`, is a real tool only when the server
starts with `UNIFI_MCP_ALLOW_PORT_WRITES=1`, and then the server itself asks the human before
writing (see [Port writes](#port-writes-opt-in)).

```mermaid
flowchart LR
    User[Operator] --> Assistant[MCP client / AI assistant]
    Assistant --> Meta[search_tools / get_tool_info]
    Meta --> Registry[ToolRegistry]
    Assistant --> Run[execute_tool or a direct tool]
    Run --> Runner[ToolRunner: validate, gate, mask]
    Runner --> Python[unifi_mapper read-only modules]
    Python --> Guard[read-only guarded client]
    Guard --> UniFi[UniFi Network / Protect APIs]
    Assistant --> Plan[Change plan for the operator]
    Plan --> CLI[unifi-mapper CLI: plan, review, apply]
    CLI --> UniFi
```

For configuration changes: generate a plan with the read-only tools, review it, apply it with
the CLI, then verify with read-only tools. Don't ask the assistant to invent live STP
priorities, VLAN changes or rollback steps.

## Port writes (opt-in)

The 2026-11-15 write-policy council (recorded in
[issue 019](../issues/019-write-capable-cli-ideas.md)) allowed exactly one write shape over
MCP: a change to one switch port's profile, where **authority attaches to a stored plan, not to
tool arguments**, and the **server asks the human** before writing. Three `ports` tools carry it:

| Tool | What it does | Listed | CLI twin |
| --- | --- | --- | --- |
| `list_port_profiles` | Every `rest/portconf` record summarised, with the id `plan_port_change` takes | always (read) | `unifi-mapper ports profiles` |
| `plan_port_change` | Reads the switch, computes the whole `port_overrides` array after the change, saves a plan under `~/.local/state/unifi_management_cli/port-plans/` and returns the diff and the CLI apply command. A trunk it creates is named `trunk-<native>-n<vid>-t<vids>[-<speed>]` and keeps the port's current link settings: a pinned speed (`autoneg: false`) is copied and is the `-<speed>` suffix, the PoE mode is copied; an autoneg port gets the suffix-free name and the defaults | always (`writes_local`) | `unifi-mapper ports plan` |
| `apply_port_plan(plan_id)` | Applies one stored plan after the gates below pass | only with `UNIFI_MCP_ALLOW_PORT_WRITES=1` | `unifi-mapper ports apply --plan ID` |

**Off (`UNIFI_MCP_ALLOW_PORT_WRITES` unset).** `apply_port_plan` is in the catalog (search,
`get_tool_info` and the index show it as mutating) but neither surface lists it, and a call by
name through `execute_tool` or the direct surface returns `PORT_WRITES_DISABLED` with the
`unifi-mapper ports apply --plan <id>` command before anything reads the plan, a credential or
the controller. At start the server logs at INFO that the tool is not registered.

**On (`UNIFI_MCP_ALLOW_PORT_WRITES=1`, exactly).** Set it in the MCP client's `env` block.
`apply_port_plan` is added to **both** surfaces as a real tool (`plan_bound: true` in its
manifest) with annotations `readOnlyHint: false`, `destructiveHint: true`,
`idempotentHint: false`. It is still never reachable through `execute_tool`
(`PLAN_BOUND_DIRECT_ONLY`): the confirmation is an MCP **elicitation** the server sends inside
the tool's own call, so the human sees the switch, port, profile, whether a profile is created,
what that profile carries (native and tagged networks by name and VLAN, `keeps 2.5 Gbps
pinned` or `autoneg`), the held flag, the whole-array diff with profile **names** in place of
ids (`port 1: profile 'Trunk VLAN 1 Home 2.5 Gbps' -> <new: trunk-home-lan-n1-t10-20-255-2500>`;
the plan stores the names at plan time, so apply needs no extra read) and the rollback
command, and answers a one-field form (`apply: true`). The CLI's `ports plan`, `ports apply`
and `ports plans show` print the same. At start the server logs a WARNING that the tool is registered. The value table
is `UNIFI_MCP_ALLOW_ACTIVE_PROBES`'s: any value but `1` stops the server with exit 2.

**The gates, in order.** Each refuses with a code and zero controller writes:
`PLAN_NOT_FOUND`, `PLAN_ALREADY_USED` (a plan applies at most once), `HELD_CONFIG_BLOCKED` (the
port is in `UNIFI_HELD_PORTS` and the plan was not made with `allow_held`),
`ELICITATION_UNAVAILABLE` (the client declared no elicitation capability; the suggestion is the
CLI command), `APPLY_DECLINED`, then `PLAN_STALE` (the device's `port_overrides` no longer
match the fingerprint taken at plan time). Before the held and confirmation gates the apply
**claims** the plan: an atomic `<id>.applying` lock file beside the plan and `status:
applying`, so two applies of one plan (two agent sessions, or an agent and the CLI) ask the
human once and write once; the second gets `PLAN_ALREADY_USED` with the lock path in its
suggestion. A refusal at the held or confirmation gate releases the claim (`planned` again),
so the CLI command the refusal names still works; so does a client that disconnects while the
question is open (the SDK cancels the in-flight handler as the transport closes; the contract
suite drives this with a real subprocess). From the stale check on, the plan is
consumed whatever happens (`superseded`, `failed`, `applied`): every exception path out of the
apply, a controller error, a POST answered without an id, a bug, a cancelled task, an
interrupt, marks the plan `failed` with an audit line and removes the lock. A plan left
`applying` therefore means an apply is still running, or the process was killed outright:
inspect the port, then remove the lock and plan again. Then, on a **fresh client built from explicit
credentials**, never the shared read-only one: an optional `POST rest/portconf` for a new
profile, one `PUT rest/device/{id}` with the whole merged array (every other port's entry
field-identical), a re-read and a field-level verify (`VERIFY_FAILED`). When the PUT's
response is lost (a timeout or a dropped connection, `CONTROLLER_UNREACHABLE`; the request
left and the write may have landed) the device is re-read once: if its overrides match the
plan the write landed, the plan is `applied` and the result and audit line carry
`put_response_lost: true`; otherwise the plan is `failed` with the error, as for any other
controller error. An HTTP error is a definite answer and is not re-read. Every attempt appends
one line to `~/.local/state/unifi_management_cli/port-writes.jsonl` (`UNIFI_PORT_WRITE_AUDIT`);
the MCP call log records the call like any other. On success a rollback plan is saved and its
CLI command returned, so the change can be undone from a terminal on another path if the port
change cut the agent's own connection. The plan store and the audit file are the same for the
server and the CLI; `UNIFI_PORT_PLAN_DIR` and `UNIFI_PORT_WRITE_AUDIT` move both (they are
plain settings, so the config file can carry them), which is how the contract suite below runs
a real server against a scratch directory.

**How this path is tested.** `tests/contract/` (marker `contract`, part of the default run,
about 20 s) starts `unifi-mcp` as a real subprocess on the direct surface, points it with
`UNIFI_CONFIG` at a localhost HTTPS stub serving scrubbed recordings of a controller
(`tests/contract/fixtures/controller/`, pinned by `MANIFEST.sha256`), and drives it with the
real `mcp` client: `find_mac`, `inspect_switch_port`, `list_port_profiles`,
`plan_port_change(native_network='1', …)` with the VPN networks present, and `apply_port_plan`
with an elicitation callback that accepts, declines, or is absent, plus the stale, non-applying
and failing PUT cases. Every write assertion reads the stub's request log. Issue 109 records
why: two bugs reached a live controller with every in-process test green. What it cannot
catch (a real controller's acceptance of the PUT, provisioning lag, link flaps, how a given
agent host renders elicitation) stays on the human-run release checklist.

Still CLI-only: renames for the naming standard, and everything else that writes.

## Active probes (opt-in)

Some questions only the gateway can answer: can it reach this address, by which path, and
what does it resolve this name to. Four tools ask it by running a command on the gateway over
SSH ([issue 092](../issues/092-gateway-probes-over-mcp-behind-an-opt-in.md)). They change no
controller setting, but an agent that calls one opens an SSH session to the gateway as
`UNIFI_SSH_USERNAME` (normally `root`) and sends traffic from it, which is a different trust
class from a controller read. The flag is a **process-wide permission**: once the server is
started with it, any caller of that server may choose probe destinations, within the bounds the
validators in `analysis/gateway_ssh.py` enforce (an address or a controller-known name, an RFC
1123 hostname, counts and hops in fixed ranges). So they are **off by default**:

| Tool | Runs on the gateway | CLI counterpart |
| --- | --- | --- |
| `gateway_ping` | `ping` to one address, device or client | `unifi-mapper gateway ping` |
| `gateway_traceroute` | `traceroute` to one address, device or client | `unifi-mapper gateway traceroute` |
| `gateway_dns_check` | `nslookup` for one hostname, optionally against one server | `unifi-mapper gateway dns` |
| `run_latency_matrix` | `ping` to every device (and client) the controller lists | `unifi-mapper diagnose latency-matrix` |

**Off (`UNIFI_MCP_ALLOW_ACTIVE_PROBES` unset).** Neither surface lists them; `search_tools`,
`get_tool_info`, `list_categories` and `unifi://catalog` do not show them, and every count in
this guide leaves them out. `execute_tool` (or a direct-surface call by name) returns
`ACTIVE_PROBES_DISABLED` before it reads an argument, a credential or the gateway, and the
call log records the refusal. At start the server logs at INFO how many probes it holds back.

**On (`UNIFI_MCP_ALLOW_ACTIVE_PROBES=1`, exactly).** Set it in the MCP client's `env` block,
not in the config file (the server reads `UNIFI_MCP_*` only from its own environment). The
probes are listed like any catalog tool, with annotations `readOnlyHint: false`,
`idempotentHint: false` and `openWorldHint: true`, and a description that begins
`Runs <command> on the gateway over SSH:`, so a host that shows annotations shows the trust
class. At start the server logs a WARNING naming them.

**The value table.** Unset or empty: off. Exactly `1`: on. Any other present value (`0`,
`true`, `yes`, `TRUE`, a whitespace-padded `" 1 "`): the server does not start, `unifi-mcp`
and `unifi-mcp --check` exit 2 and stderr names the variable and the value. This deliberately
differs from `UNIFI_MCP_TOOL_SURFACE` and the other `UNIFI_MCP_*` settings, which warn and use
a default on an invalid value: those choose a listing or a limit, while this one permits
agent-triggered SSH sessions to the gateway, so a typo must neither leave the probes off while
the operator believes them on, nor on because the value looked truthy. The error text says so.

**Deadline.** The probes run under the ordinary per-call deadline, `UNIFI_MCP_TOOL_TIMEOUT`
(270 s by default), and a probe over a reachable gateway takes seconds (ping: `count` times
`interval`, under 500 s at the CLI's own maximum, so `count` 100 at `interval` 5.0 does not
fit the default deadline). A `[TIMEOUT]` on a probe is therefore indistinguishable from an
outage: a gateway that does not answer SSH, a target that swallows every packet until the
probe's own bound, or a stalled session all end the same way. Read it as "no answer within the
deadline", not as a result, and prefer a smaller `count` or `max_hops` over a longer deadline.

They run through the same `ToolRunner` as every tool: each input is checked by the bounds in
`analysis/gateway_ssh.py` before it goes on a command line (an address, an RFC 1123 hostname,
counts and hops within fixed ranges), the call is bounded by `UNIFI_MCP_TOOL_TIMEOUT`, it is in
the call log, and results and errors are masked, `UNIFI_SSH_PASSWORD` included. The SSH
password comes only from `UNIFI_SSH_PASSWORD` (missing: `CONFIG_MISSING`, before anything
connects). The gateway's host key is verified against `~/.ssh/known_hosts` first, so a missing
or changed key is `CONTROLLER_UNREACHABLE` naming `user@host` and the `ssh user@host` command
that records it, and the password is never sent; the server never records a key itself.

Not over MCP, opt-in or not: `gateway http` (the gateway fetches a URL the agent picks),
`gateway flows` (the site's whole connection table) and `diagnose client-connectivity` wait for
a second decision after these have run for a while; `diagnose bandwidth` saturates a link and
stays on the CLI.

## Development

```bash
uv sync --group dev
uv run pytest -q                                    # offline test suite
uv run pytest --run-slow tests/mcp/test_packaging.py  # isolated uvx-style resolve (network)
uv run ruff check && uv run ruff format --check
uv run pyright src/
uv run unifi-mcp --check
```

### Adding a tool

1. **Write the handler** in the module that owns the logic (for example
   `src/unifi_mapper/analysis/<topic>.py`), with type hints and a Google docstring. The
   signature is the input schema: `ToolCatalog` builds the SDK tool with
   `Tool.from_function`, so parameter names, types and defaults are what the model sees.
   Return a typed value (usually a pydantic model) so the tool gets an `outputSchema`; an
   untyped return is listed without one and must be added to `NO_OUTPUT_SCHEMA_ALLOWLIST` in
   `tests/mcp/test_manifest_parity.py`. Open the controller with
   `async with UniFiClient() as client:`: under the server it borrows the shared, read-only
   guarded connection. Raise `ToolError(message, error_code, suggestion, related_tools)` for
   expected failures; every tool a hint names must be registered
   (`tests/mcp/test_related_tools.py`).
2. **Add a manifest entry** under `tools:` in `src/unifi_mapper/mcp/manifests/<category>.yaml`.
   `MANIFEST_KEYS` in `mcp/registry.py` lists the allowed keys and their types; an unknown key
   or a wrong type fails `ToolRegistry(strict=True)`, which the tests use.

   | Key | Default | Meaning |
   | --- | --- | --- |
   | `module` | required | Import path of the handler's module |
   | `handler` | the tool name | Function name in `module` |
   | `title` | the name, title-cased | `Tool.title`; the tests require an explicit one |
   | `description` | empty | What the model reads when choosing the tool |
   | `priority`, `tags` | `P2`, none | Search ranking and search terms |
   | `parameters` | none | One entry per handler parameter; `required: true` exactly for those without a default |
   | `credentials` | `controller` | `controller`, `network_api`, `protect` or `none`; `network.yaml` entries must be `network_api`, `protect.yaml` entries `protect`, and `none` only for a module that imports no client |
   | `mutates` | `false` | `true` for anything that changes the controller: never listed, refused with `MUTATION_REFUSED`. An `apply_*` or `restore_*` tool without it fails `tests/mcp/test_execute.py` |
   | `pipeline` | `false` | `true` when a required parameter is a model another tool produces; reachable only through `execute_tool` |
   | `writes_local` | `false` | Writes a local file; drops `readOnlyHint` |
   | `idempotent` | `true` | `false` for wall-clock sampling (any `interval_seconds`, `samples` or `counter_samples` parameter) |
   | `open_world` | `true` | `false` when the tool only computes from its input |
   | `mcp` | `true` | `false` keeps it off the direct surface |
   | `aliases` | none | Deprecated parameter name → handler parameter name |
   | `cli` | none | The `unifi-mapper` command this tool is the counterpart of (`cli: analyze poe-budget`). Every entry carries `cli` or `cli_gap`, exactly one |
   | `cli_gap` | none | Why no command exists: `raw read: ...` (an agent-facing read of objects the UI shows) or `not yet built: ...` (a gap issue 078 tracks) |
   | `active_probe` | `false` | `true` for a tool that runs a command on the gateway over SSH: held back unless the server starts with `UNIFI_MCP_ALLOW_ACTIVE_PROBES=1` ([Active probes](#active-probes-opt-in)). Never beside `mutates`; `tests/mcp/test_active_probes.py` requires a probe module, no local write, no writer name and a `Runs <command> on the gateway over SSH:` description |
   | `plan_bound` | `false` | `true` for a mutating tool whose only write-shaping argument is a stored plan id and which asks the human through elicitation: registered as a real tool only with `UNIFI_MCP_ALLOW_PORT_WRITES=1` ([Port writes](#port-writes-opt-in)). Requires `mutates: true`; the handler takes a FastMCP `Context` |

3. **Run** `uv run pytest tests/mcp tests/test_surface_parity.py -q`.
   `tests/mcp/test_manifest_parity.py` checks every entry against its handler (import,
   parameters, schemas, pipeline and sampling rules, title, credential family), so a new tool
   needs no edit there. `tests/test_surface_parity.py` is the parity gate: the entry must name
   its `unifi-mapper` command or say why there is none, and a new CLI command must have a tool
   or a reason in `CLI_ONLY` (`src/unifi_mapper/mcp/parity.py`); the gate pins how many gaps
   are "not yet built", so closing or opening one is a visible edit.
4. **Update the docs**: the category counts in this guide and in the README, and the
   [tool index](#tool-index) below.

The design rationale and the decisions still open are in the
[MCP standards review](MCP_STANDARDS_REVIEW.md).

## Tool Index

All 104 registered tools by category, generated from `ToolRegistry()`. **Family** is
the credential family a tool needs (`none`: it computes from its input). **Marks**:
*mutating* tools are never listed or run over MCP (`apply_port_plan` excepted, behind
`UNIFI_MCP_ALLOW_PORT_WRITES=1`); *pipeline* tools are reachable only
through `execute_tool`; *writes a local file* drops `readOnlyHint`. Every tool that is
neither mutating nor a pipeline tool is listed on the direct surface,
`snapshot_radio_config` and `plan_port_change` (which write a local file) included.

### analysis (58)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `analyze_client_density` | `controller` |  | Wireless clients per access point with average signal strength. WARNING above 30 clients on one AP, CRITICAL above 50. Read-only. |
| `analyze_link_quality` | `controller` |  | Port health and error analysis for link quality assessment |
| `analyze_mac_table` | `controller` |  | MAC address table analysis and flapping detection |
| `analyze_radio_optimization` | `controller` |  | Analyze Wi-Fi radio channel reuse and transmit power settings |
| `analyze_traffic_matrix` | `controller` |  | Analyze available UniFi traffic statistics for top flows and 10G placement hints. For per-VLAN throughput history, get_vlan_traffic_report reads the local VLAN traffic store. |
| `apply_radio_optimization` | `controller` | mutating | Apply recommended radio optimisations (80MHz 5GHz, reduced 2.4GHz power, min RSSI). Auto-snapshots before applying. |
| `apply_stp_changes` | `controller` | mutating | Apply STP priority changes via API (supports dry-run mode) |
| `audit_link_speeds` | `controller` |  | Fleet-wide audit of negotiated switch-port speeds. Flags half duplex, ports forced to a speed that are down or linked at another rate, and autonegotiated ports below their Integration API maxSpeedMbps (the 10G-at-5G downgrade). Raw speed_caps is never decoded, only compared for equality between ports when the Integration API has no capability. Stale devices are excluded. Paged findings. Read-only. |
| `audit_mtu_consistency` | `controller` |  | Audit MTU and jumbo-frame consistency across inter-switch links |
| `audit_port_profile_usage` | `controller` |  | Where every port profile is applied (each port's effective profile, the override winning over the port table) and which profiles are traps. Flags profiles that force a speed, port overrides that shadow their profile's speed, autoneg or native network, ports referencing a deleted profile, duplicate and unused profiles. Paged profiles. Read-only. |
| `audit_power_budget` | `controller` |  | Audit switch INPUT power headroom - whether a switch's own power source (DC adapter or PoE-in) can run its active PHYs. Distinct from PoE output budget. Catches the failure where a compact multi-gig switch on an undersized adapter reboots as more ports go active. Only reports against published vendor figures; unlisted models yield no ceiling. |
| `audit_sfp_diagnostics` | `controller` |  | Pull SFP/SFP+ module identity and DOM diagnostics from UniFi port tables |
| `audit_stp_guard_recommendations` | `none` | pipeline | Audit Root Guard candidates and STP topology-change counters |
| `audit_stp_path_costs` | `controller` | pipeline | Audit STP path costs for IEEE long-path-cost consistency |
| `audit_stp_priorities` | `controller` |  | One-shot STP priority audit for the whole fleet, or narrowed to one switch: each switch's current, recommended and delta bridge priority and tier, a warning when switches tie at the lowest priority unless every one is core-class (the root would be decided by MAC), and the gateway under skipped (its bridge runs with STP disabled). Tiers always come from the whole fleet; narrowed to one switch, compliant and summary describe that switch and fleet_compliant and fleet_summary the fleet. Remediation names the CLI commands (stp optimize --plan, then stp apply --plan, which previews unless --no-dry-run); STP writes never run over MCP. Read-only. |
| `audit_third_party_switch` | `controller` |  | Every UniFi port that faces one third-party switch (a MikroTik CRS, say), located by MAC, controller alias, hostname, vendor or LLDP system name. Per live port: speed, media, autoneg, forced profile speed, STP state, the switch's own port name from LLDP, the profile, the native network and the tagged networks it hands the switch. Down ports that remember the switch are history (remembered_on); clients the controller still places on them are stale_placements. Lists the clients attributed to the switch and flags MULTI_HOMED (confirm RSTP on the switch), NATIVE_VLAN_MISMATCH between its uplinks and LINKED_BELOW_MEDIA (a 10GE port at 1G/2.5G/5G). The UniFi half of a link verification whose far side is get_routeros_overview. Read-only. |
| `audit_uplink_transparency` | `controller` |  | Detect switches whose elected uplink port cannot carry tagged VLANs (for example a switch that re-homed onto an access port with tagged_vlan_mgmt=block_all), which silently severs every tagged VLAN behind it while untagged traffic keeps working |
| `audit_vlan_coverage` | `controller` |  | Check required VLAN coverage on trunk and planned uplink ports |
| `calculate_optimal_priorities` | `controller` | pipeline | Calculate optimal bridge priorities based on network hierarchy |
| `check_device_freshness` | `controller` |  | Authoritative two-sample freshness check - verifies last_seen, uptime and cumulative counters actually advance, using healthy peers as the control. SLOW: sleeps ~200s between samples because devices only inform every 75-90s. Distinguishes reboots (uptime reset) from staleness, and reports inconclusive if no peer advanced. |
| `check_dhcp_pool_utilization` | `controller` |  | DHCP pool utilisation per DHCP-enabled network - active clients against the configured range. WARNING at 80%, CRITICAL at 90% (near exhaustion). Read-only. |
| `check_poe_budget` | `controller` |  | PoE OUTPUT budget per switch - watts drawn by powered devices against the switch's PoE budget, headroom and high-draw ports (over 5 W). WARNING at 80%, CRITICAL at 90%. Distinct from audit_power_budget, which audits the switch's own input power. Read-only. |
| `check_uplink_redundancy` | `controller` |  | Count the uplink ports of every switch with their speed and state, and flag switches with a single uplink (a single point of failure) or none. Read-only. |
| `create_stp_change_plan` | `none` | pipeline | Create convergence-aware STP priority change plan with rollback bundle |
| `detect_foreign_bridges` | `controller` |  | Detect wired third-party (foreign) bridges inside the UniFi L2 domain - consumer mesh units and unmanaged switches that forward frames but do not participate in RSTP. Flags CRITICAL when one bridge touches two LIVE switch ports (an L2 loop spanning tree cannot break unless the bridge itself runs RSTP) or sits on a trunk profile (exports every VLAN to its fabric). Down ports that merely remember a bridge as their last connection are listed as remembered_on and never counted. |
| `detect_ip_conflicts` | `controller` |  | Find IP address conflicts between devices on the network |
| `detect_storms` | `controller` |  | Detect broadcast and multicast storms on network segments |
| `detect_stp_config_drift` | `none` | pipeline | Compare live STP topology against desired intent mapping |
| `diagnose_vlans` | `controller` |  | Comprehensive VLAN diagnostics and configuration validation |
| `diff_stp_snapshots` | `none` | pipeline | Diff two STP topology snapshots |
| `discover_stp_topology` | `controller` |  | Discover current STP topology from all switches |
| `find_lag_candidates` | `controller` |  | Find parallel healthy links that could be configured as LACP LAGs |
| `format_10g_validation_report_markdown` | `controller` | pipeline | Format 10G expansion validation report as markdown |
| `format_stp_report_markdown` | `controller` | pipeline | Format STP report as markdown with mermaid diagrams |
| `generate_stp_report` | `controller` | pipeline | Generate comprehensive STP optimization report |
| `get_capacity_report` | `controller` |  | Network capacity planning and utilization report |
| `get_firmware_report` | `controller` |  | Firmware security assessment and update recommendations |
| `get_device_inventory` | `controller` |  | Every device the controller lists, grouped as firewall (gateways), switch, ap or other, with model, firmware, address, state and the upgrade the controller offers; per type, firmware versions and models with counts. The counts cover the whole site, the devices and summaries the type asked for. Read-only. |
| `get_firmware_drift` | `controller` |  | Models whose devices run mixed firmware versions: each version's devices, the newest version any of them runs and the devices behind it, the upgrades the controller currently offers, and the kept devices that are not connected (their version is the last one reported). Read-only. |
| `get_port_naming_capabilities` | `controller` |  | Port-naming support per gateway and switch, from model and firmware: full API support, UI-only, limited, auto-resetting firmware or unsupported, with the known issues and workarounds for each flagged device, and whether automated port naming (the CLI's discover and ports refresh) is recommended for this network. Read-only. |
| `detect_config_drift` | `controller` |  | Compare device configuration against a baseline `unifi-mapper analyze config-drift --snapshot` wrote: every tracked field that changed, was removed or was added since, per device, and devices the baseline knows that are gone. Compare only, never writes a baseline. The baseline path must be absolute and end in .json. Read-only. |
| `compare_link_errors` | `controller` |  | Port error counters now against the baseline `unifi-mapper analyze link-errors --snapshot` wrote: per port the error and drop deltas and the rate per minute, ports over the threshold flagged, devices that rebooted since the baseline listed (shown, not flagged). Compare only, never writes the baseline or the counter history. Omit the path for the default under the XDG state directory. Read-only. |
| `analyze_client_roaming` | `controller` |  | Roaming and sticky clients from the history `unifi-mapper analyze roaming --snapshot` builds up (at least two snapshots): clients that roamed between APs with the APs used and their mean RSSI, and sticky clients that stay on a weak AP. Compare only, never records a snapshot. The history path must be absolute and end in .json. Read-only. |
| `scan_neighbour_aps` | `controller` |  | Neighbouring access points and interference sources from the controller's passive background scan (stat/rogueap): per neighbour the SSID, BSSID, channel, band, signal and the UniFi AP that hears it, with per-channel congestion. No scan is triggered and nothing waits; the data is what the APs reported last. Read-only. |
| `compare_neighbour_baseline` | `controller` |  | The neighbouring APs seen now against the baseline `unifi-mapper analyze neighbours --snapshot` wrote: new and disappeared neighbours, channel moves and signal changes of at least the threshold. Read live and compared in memory; never writes a baseline. The baseline path must be absolute and end in .json. Read-only. |
| `get_radio_channel_report` | `controller` |  | Generate a channel utilization report showing current state and recommended changes for all APs. For one device's radio and VAP counters, use get_device_stats. |
| `get_vlan_traffic_report` | `none` |  | Per-VLAN average and peak receive and transmit bits per second over a period, from the local store that `unifi-mapper vlan-traffic sample` fills by reading the gateway's bridge byte counters (a CLI command, run by a person; nothing here starts a sample). now, 1d and 1w read raw samples (kept 8 days), 1m hourly rollups and 1y daily rollups, each up to the newest complete hour or day that `unifi-mapper vlan-traffic rollup` has rolled; methodology names the tier. Every tier's peak is the largest sample rate in its window, so bursts shorter than the sampling interval are under-represented in every tier. Needs no credentials and sends no request; a missing store is NO_DATA. analyze_traffic_matrix reads the controller's own traffic statistics instead. Read-only. |
| `list_vlan_traffic_periods` | `none` |  | What the local VLAN traffic store holds per tier (raw, hourly, daily): earliest and latest time, row count and gaps over 5 minutes, so an idle VLAN (0 bps) can be told from a window with no samples. Needs no credentials and sends no request; a missing store is NO_DATA. Read-only. |
| `monitor_lags` | `controller` |  | LAG (Link Aggregation Group) health monitoring |
| `optimize_radio_channels` | `controller` |  | Auto-optimise Wi-Fi channel assignments based on utilization data. Returns recommendations for both 5GHz and 2.4GHz bands, each with a `rationale` (summary, the candidate channels' scores and which tie rule decided), the 2.4GHz scoring basis per channel (measured utilization or unmeasured, neighbour score and penalty) and the scoring rules. `iot_channel_locks` names any SSID whose IoT Optimization locks the 2.4GHz channel (`iot_channel_lock`); while one exists the controller refuses 2.4GHz channel writes (api.err.RadioChannelLockedByIot), so the plan is advisory until it is unticked. `band` accepts 5ghz, 2.4ghz or both in any casing. Read-only; apply with the CLI (`radio auto-channel --apply`). |
| `restore_radio_config` | `controller` | mutating | Restore radio configuration from a previously saved snapshot file. |
| `snapshot_radio_config` | `controller` | writes a local file | Snapshot current radio configuration for all APs. Use before making changes to enable rollback. |
| `snapshot_stp_topology` | `none` | pipeline | Create serializable STP topology snapshot |
| `stp_preflight_simulate_add` | `none` | pipeline | Simulate planned switch additions and STP root expectations |
| `summarise_freshness` | `controller` |  | Classify whether each device's reported telemetry is live or a stale snapshot, using state plus last_seen age. The controller returns complete plausible port tables for devices that stopped informing hours ago; call this before trusting any port state. |
| `validate_10g_expansion_readiness` | `controller` |  | Validate STP, 10G link readiness, and port errors before adding USW Flex XG switches |
| `validate_port_profiles` | `controller` |  | Validate STP Edge, BPDU Guard, and uplink safety on applied port profiles |
| `validate_qos` | `controller` |  | QoS configuration validation and policy checking |

### connectivity (4)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `check_inter_vlan_routing` | `controller` |  | Check endpoint VLANs and firewall verdict for inter-VLAN routing |
| `firewall_check` | `controller` |  | List the enabled firewall rules whose protocol and port match a source-to-destination flow, in evaluation order. The verdict is 'not assessed' (the rules' networks are not evaluated against the pair and the default policy is not read); 'basis' says what was checked. |
| `path_analysis` | `controller` |  | Network path analysis between two endpoints |
| `traceroute` | `controller` |  | Layer 3 path tracing to destination |

### diagnostics (14)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `audit_ap_room` | `controller` |  | Read-only audit of one exact AP with client/history evidence, optional single-interval sampling and an optional replacement-model comparison. Preserves missing/stale data, history limits, per-feature prerequisites and dated WAN evidence. sample_seconds is 0 or 30-180; a sampled call waits once. Never scans RF, runs a speedtest, writes files or changes controller settings. |
| `compare_ap_rooms` | `controller` |  | Compare two actual adopted APs using shared read-only snapshots and optional shared interval sampling. Reports observed radio bands, clients, uplinks and valid metrics, with independent measurement windows and source limitations. This is an observational comparison, not a controlled speed or coverage benchmark. Never changes settings, scans RF, steers clients or writes files. |
| `connectivity_analysis` | `controller` |  | Connection troubleshooting and path analysis |
| `diagnose_switch_port` | `controller` |  | Read-only evidence bundle for one switch port, for vendor tickets. Switch identity and Network application version, the raw port_table entry with negotiation fields and raw speed_caps, the full port override with both profile ids side by side, an optional diff of two port profiles, where the controller places each client, events and system log, counter samples with the recorded counter history, every port on the switch and the Integration API port capability. Includes request_audit as proof that collection never wrote to the controller. counter_samples above 1 blocks for 100 s per extra sample. |
| `diff_port_profiles` | `controller` |  | Key-by-key diff of two port profiles (rest/portconf) with identity and attr_* metadata kept separate, referenced networks resolved to names and VLANs, and every switch port that runs each profile with its live speed. Read-only. |
| `get_switch_ports` | `controller` |  | Every port on one switch with the switch identity. Per port the name, media, speed, duplex, autoneg, up, STP state, effective profile and whether an override sets it, raw speed_caps, PoE, LLDP neighbour, clients and error, CRC and link-down counters. Device model, firmware, uptime, state, system stats and thermal and power fields. Read-only. |
| `get_wan_health` | `controller` |  | WAN and internet status from stat/health (ISP, WAN IP, gateway version, latency, drops, throughput) and the result of the controller's last scheduled speedtest. Never starts a speedtest. get_wan_speedtest_history lists the recorded results. Read-only. |
| `get_wan_speedtest_history` | `none` |  | WAN speedtest results recorded by `unifi-mapper diagnose wan --record` (hourly when scheduled), newest first, from the history file under the XDG state directory; the CLI form is `unifi-mapper diagnose wan-history`. Needs no credentials and sends no request; an empty history returns a note on how to record. Read-only. |
| `inspect_switch_port` | `controller` |  | Deep inspection of a single switch port: link state, effective VLAN and port profile, the connected device (UniFi or third-party, with fingerprint model and confidence), DHCP lease vs static addressing verdict, LLDP neighbour resolved to an adopted device, error counters and PoE state |
| `network_health_check` | `controller` |  | Overall infrastructure health monitoring and assessment |
| `run_all_diagnostics` | `controller` |  | Every read-only diagnostic in one run, with a PASS, WARN or FAIL per check: the fifteen infrastructure checks `unifi-mapper diagnose all` runs (link quality, capacity, port profiles, MTU, SFP, radio, firmware, DHCP pools, PoE and power budgets, client density, uplink redundancy and VLAN transparency, foreign bridges, telemetry freshness), each naming the tool that gives its detail. A check that cannot run is a FAIL with a one-line reason; the others still run. Fifteen controller reads, so slower than one tool. Read-only. |
| `performance_analysis` | `controller` |  | Network performance analysis and bottleneck identification |
| `security_audit` | `controller` |  | Security audit from the controller's own data: infrastructure pending adoption, clients overstaying the guest network, MAC anomalies among the clients, VLAN isolation, and rogue APs told apart from neighbours (a rogue impersonates one of this site's SSIDs, is flagged on the wired network by the controller, or is unadopted UniFi hardware heard on the premises). Authorised/unauthorised are the controller's verdicts only; the report lists its limitations and any check that could not run as not assessed |
| `verify_config_backup` | `none` |  | Check a downloaded UniFi config backup (.unf) offline: does it decrypt, extract and decompress, and how many documents does each collection hold (device, networkconf, wlanconf, setting and the rest)? The backup is not valid when a document fails to decode or bytes follow the last whole document (a truncated download). Reports structure only, never document contents: known collection names (others counted as other) and the version only when it is a version number. The path must be absolute, end in .unf and name a regular file of at most 512 MiB; the database member and the decompressed database are each capped at 1 GiB, an oversized member is refused before it is inflated, and a database of more than 64 gzip members is refused. Contacts no controller. Read-only. |

### discovery (5)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `client_trace` | `controller` |  | End-to-end client path analysis through the network |
| `find_device` | `controller` |  | Search for devices by name, IP address, or MAC address. For one device's radio and VAP counters, use get_device_stats. |
| `find_ip` | `controller` |  | Locate device and port by IP address |
| `find_mac` | `controller` |  | MAC address location tracking across the network |
| `get_client_history` | `controller` |  | Where the controller places a client, across stat/sta, v2 clients/active, v2 clients/history, rest/user and stat/user, including offline records and previous ports and link rates. With switch and port, each record is checked against that port from its own location fields, independently of how it was found. Read-only. |

### network (6)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `get_acl_rules` | `network_api` |  | List ACL rules and their configurations |
| `get_clients` | `network_api` |  | List connected clients with fingerprinting data, one page at a time, sorted by client ID. The controller's list is read in full and filtered first, so total counts every client that matches (only connected ones while active_only is true, the default); pass a page's next_offset as the next offset until it is null. Returns a page object, not a list. Read-only. |
| `get_dns_policies` | `network_api` |  | List DNS policies and configurations |
| `get_firewall_policies` | `network_api` |  | List firewall policies between zones |
| `get_firewall_zones` | `network_api` |  | List all firewall zones and their configurations |
| `get_networks` | `network_api` |  | List networks/VLANs and their configurations. For the full legacy network object, use get_config_object. |

### observability (7)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `find_recent_config_changes` | `controller` |  | Timeline, newest first, of the WLAN, network, setting and AP-group objects created in the last since_hours, from the creation time each object's _id records. Creation only: an edit to an older object does not appear (edits are in the admin-activity system log). An empty kinds list sends no request. Read-only. |
| `get_ap_retry_rates` | `controller` |  | Every AP's per-VAP TX retry percentage over a sampling interval, from two device reads, reset-aware, with the VAPs above threshold_pct flagged. BLOCKS for interval_seconds (default 30 s, at most 240 s) plus two device reads. Read-only. |
| `get_config_object` | `controller` |  | The controller's raw legacy config objects of one kind (wlanconf, networkconf, setting or apgroup) with every secret key removed and listed by path in sanitised_paths, never by value, and each object's creation time from its _id. get_networks reads networks through the Integration API; this returns the full legacy network object. Read-only. |
| `get_device_events` | `controller` |  | Events, alarms, system log and admin audit entries that mention a device, one of its ports, or a client. Pages stat/event, reads list/alarm and pages the v2 system-log classes device-alert, admin-activity, update-alert and client-alert. Each source reports its record count, truncation and the earliest entry returned, which is the observed retention. For the whole site, use get_recent_events. Read-only. |
| `get_device_stats` | `controller` |  | One device's CPU, memory, 1-minute load, uptime and reboot time, per-radio channel utilisation and per-VAP TX counters with the cumulative retry percentage (2.4, 5 and 6 GHz). An exact name or MAC wins; an ambiguous query lists the candidates. find_device reports the same system figures and get_radio_channel_report the fleet's channel plan; this is one device's radio and VAP detail. Read-only. |
| `get_port_counter_rates` | `controller` |  | Sample one port's error, drop, CRC and link-down counters and report per-minute rates with a trust verdict that withholds rates when the device did not inform between samples. BLOCKS for (samples - 1) x interval_seconds, about 100 s by default; use samples=1 for a single snapshot. Existing baselines and the recorded counter history (baselines.history, with first_increase per counter) are compared, never written. Read-only. |
| `get_recent_events` | `controller` |  | Site-wide events, alarms and system-log entries from the last since_hours, newest first, with optional category, severity and text filters. Reads stat/event, list/alarm and the v2 system-log classes device-alert, admin-activity, update-alert and client-alert, removes every secret key and reports each source's status, record count and truncation. Admin edits are in admin-activity. For one device, port or client, use get_device_events. Read-only. |

### ports (3)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `apply_port_plan` | `controller` | mutating | Apply a plan from plan_port_change to the controller after the human confirms through elicitation; the message names the profiles before and after (never bare ids; `<new: name>` for one the apply creates) and what the target profile carries (native, tagged networks by name and VLAN, "keeps 2.5 Gbps pinned" or "autoneg"). Gates, in order, each refusing with zero writes: PLAN_NOT_FOUND, PLAN_ALREADY_USED, HELD_CONFIG_BLOCKED (a held port needs a plan made with allow_held), ELICITATION_UNAVAILABLE (the client cannot ask the human; use the CLI command instead), APPLY_DECLINED, PLAN_STALE (the port overrides changed since the plan). Then, on a fresh client: the rollback plan is saved, a POST rest/portconf if the plan creates a profile, one PUT rest/device, a re-read and a verify (VERIFY_FAILED); a PUT whose response is lost is re-read once and counts as applied only if the device matches the plan (put_response_lost: true); a profile POST answered without an id is PROFILE_CREATE_UNVERIFIED (the port is not changed). Every failure leaves the plan failed or superseded with an audit line, never applying. Returns the rollback plan id and the CLI command that applies it. Writes the controller. |
| `list_port_profiles` | `controller` |  | Every port profile on the site (rest/portconf), summarised: id, name, forward mode, native network and VLAN, tagged VLANs ('all' for a forward-all trunk), speed, PoE mode, how many port overrides use it, and the name the naming standard would give it. The ids feed plan_port_change. Read-only. |
| `plan_port_change` | `controller` | writes a local file | Plan moving one switch port to a port profile: an existing profile by id, or a trunk described by its native network and tagged networks (an existing profile with the standard name trunk-<native>-n<vid>-t<vids>[-<speed>] is reused, otherwise the plan carries the payload to create one). A created trunk keeps the link settings of the profile the port runs today: a pinned speed (autoneg false) is copied and becomes the name's -<speed> suffix, as is the PoE mode; the notes say "keeps 2.5 Gbps pinned" or "autoneg". Reads the controller, writes a plan file under ~/.local/state/unifi_management_cli/port-plans and changes nothing. Returns the plan id, the whole-array diff (only the target port changes), whether the port is held (UNIFI_HELD_PORTS) and the CLI command that applies it. Apply with apply_port_plan (when the server allows port writes) or `unifi-mapper ports apply --plan ID`. |

### protect (5)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `get_cameras` | `protect` |  | List all cameras and their status |
| `get_doorbells` | `protect` |  | List video doorbells and their status |
| `get_lights` | `protect` |  | List smart lights and floodlights |
| `get_nvr_info` | `protect` |  | Get NVR (Network Video Recorder) information and status |
| `get_sensors` | `protect` |  | List door/window sensors and their status |

### routeros (2)

| Tool | Family | Marks | Description |
| --- | --- | --- | --- |
| `check_routeros_links` | `routeros` |  | Check a RouterOS switch's ports against declared expectations (running, rate_mbps, peer_mac, peer_name_contains, pvid, tagged_vlans, untagged_vlans, stp_role, bridge, hosts_include) and report pass/fail per port with the observed value beside the expected one. A check the device could not answer is passed=null and fails the verdict. The far-side half of a link verification whose UniFi half is audit_third_party_switch. Read-only. |
| `get_routeros_overview` | `routeros` |  | Read a MikroTik RouterOS switch over its REST API: identity, one view per ethernet port (link, negotiated rate from ethernet monitor, configured autoneg/speed, link-downs, bridge, pvid, RSTP role, tagged/untagged VLANs, MACs learned on the port, LLDP/CDP neighbour, IP addresses), bridges with protocol-mode and vlan-filtering, bridge VLAN rows and neighbours. The far side of a UniFi third-party uplink, which the controller cannot see. GET and one-shot monitor only; request_audit lists every request. Read-only. |
