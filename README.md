# UniFi Management CLI

Discover, diagnose and document a UniFi network from the command line, and let an AI
assistant read it through a read-only MCP server. It talks to a UniFi Network controller
(a UniFi OS console or a classic controller) over its HTTPS API; a few diagnostics also use
the gateway over SSH. Community tool, not affiliated with Ubiquiti.

What it is good at:

- **Port evidence**: every port's speed, duplex, profile, LLDP peer, clients and error
  counters, as a report or a JSON bundle you can attach to a vendor ticket.
- **Health checks**: 15 read-only diagnostics in one run (`diagnose all`), a WAN and
  speedtest history, AP retry rates, client connectivity from the client's VLAN.
- **One room's AP**: current clients, recent visitors, history and an optional passive
  counter sample, with evidence and prerequisites for a replacement-model comparison.
- **Fleet audits**: link speeds below capability, MTU on uplinks, PoE budgets, STP root and
  priority placement, single-uplink switches, DHCP pool use.
- **Port names from LLDP**: preview the names a switch's ports should carry, then write them
  only when you say so.
- **An MCP server** with 89 read-only tools, so Claude, Codex or any MCP client can answer
  "why is my phone slow?" against your own controller.

## Safety model

Read this before pointing it at a production network.

- **Reads by default.** Every command only reads the controller unless it is one of the few
  that can write (`discover --apply`, `ports refresh --apply`, `stp apply --no-dry-run`,
  `stp rollback --no-dry-run`, `stp optimize --apply`, `radio optimize --apply`,
  `radio restore --apply`, `inventory update-firmware --apply`,
  `inventory push-firmware --apply`). Each of those previews first and needs the explicit
  flag; the firmware commands also ask for confirmation, which only `--force` skips.
- **The MCP server never writes** to the controller and never opens SSH. It exposes read-only
  tools only, keeps a call log of tool names and argument *keys* (never values), and strips
  secrets from every result.
- **Secrets are stripped, not masked**, from anything the tool prints, logs or saves. The
  stripping is by key name (`x_*`, and keys containing password, secret, token, authkey, psk,
  preshared or pre-shared, passphrase, api_key, private_key, plus the SNMP community and
  syslog key); only
  the paths of what was removed are reported. A credential typed into a free-text field under
  some other key would not be caught. **Reports are still sensitive**: device names, MAC and IP
  addresses and your topology remain in them. Review before you post one anywhere.
- **TLS verification is off by default** (`UNIFI_VERIFY_SSL=false`), because most consoles
  present a self-signed certificate. Turn it on if yours has a trusted one.
- **Gateway SSH host keys are verified** against `~/.ssh/known_hosts`, so a device on the path
  cannot impersonate the gateway and receive the SSH password. Connect once with
  `ssh root@<gateway>` to record the key before the first SSH-based command (`gateway *`,
  `diagnose latency-matrix|bandwidth|client-connectivity|ap-health`, `vlan-traffic sample`);
  they are CLI-only and run only when `UNIFI_SSH_PASSWORD` is set. `UNIFI_SSH_KNOWN_HOSTS=off`
  turns verification off, with a warning on every run.
- Tracebacks never print local variables; the config file is never written back.

See [SECURITY.md](SECURITY.md) for the full data-handling contract and how to report a problem.

## Requirements

- Python 3.12 or 3.13 and [uv](https://docs.astral.sh/uv/).
- A UniFi Network controller you can reach over HTTPS, and either an API token (recommended:
  UniFi OS > Control Plane > Integrations, or a local admin's API key) or a local admin's
  username and password. A read-only admin is enough for everything except the writes above.
- Optional: Graphviz (`brew install graphviz` / `apt install graphviz`) for PNG and SVG
  diagrams; `--format html` needs nothing extra.

Tested against UniFi Network 10.x on a UniFi OS console with USW switches, U6/U7 access
points and a UDM/UXG gateway. Classic (non-UniFi OS) controllers use port 8443 and are
exercised less. UniFi Protect support is a library and five MCP tools that have **not** been
verified against a live console ([issue 034](docs/issues/034-protect-has-no-live-account.md)).

## Five-minute start

```bash
git clone https://github.com/NetDevAutomate/unifi_management_cli.git
cd unifi_management_cli
uv sync
```

Create the config file. Keys and values only; a comment is a line starting with `#`, or a
` #` after a value.

```bash
mkdir -p ~/.config/unifi_management_cli
cat > ~/.config/unifi_management_cli/prod.env <<'EOF'
UNIFI_URL=https://192.0.2.1
UNIFI_SITE=default
UNIFI_CONSOLE_API_TOKEN=paste-your-token-here
UNIFI_VERIFY_SSL=false
EOF
chmod 600 ~/.config/unifi_management_cli/prod.env
```

Inside the checkout every command is `uv run unifi-mapper …`; `uv tool install .` installs it
once so that `unifi-mapper …` works from any directory. Run the health check (reads only;
exit 0 when nothing is wrong, 2 when a check fails):

```bash
uv run unifi-mapper diagnose all
```

`diagnose all` runs 15 checks: link quality, capacity planning, port profiles, MTU consistency, SFP diagnostics, radio optimisation, firmware skew, DHCP pools, PoE budget, client density, uplink redundancy, uplink VLAN transparency, device power budget, foreign bridges and telemetry freshness.

Then look at one switch, and preview the port names LLDP suggests (nothing is written):

```bash
uv run unifi-mapper ports list "Office Switch"
uv run unifi-mapper ports inspect "Office Switch" 7
uv run unifi-mapper discover --format html          # HTML needs no Graphviz
uv run unifi-mapper discover --format html --apply  # only when the preview looks right
```

`diagnose all` prints one line per check (`✅`, `⚠️` or `❌` with the finding), then a
pass/warn/fail count; it exits 2 when any check fails, so it works in a script or a cron job.

`unifi-mapper` and `unifi-mcp` share one config search: `--config PATH` or `UNIFI_CONFIG`,
else `$XDG_CONFIG_HOME/unifi_management_cli/{prod,default}.env` (an absolute
`XDG_CONFIG_HOME` only), then `~/.config/unifi_management_cli/{prod,default}.env`, then the
legacy `~/.config/unifi_network_mapper/prod.env` with a warning. The CLI alone still reads
`./.env` last, with a deprecation warning; that fallback is removed in 0.4.0. When none
exists it lists every path it tried. [`.env.example`](.env.example)
documents every key, including the optional gateway SSH, Network Integration API, Protect
and RouterOS settings.

## What you can do

117 commands in 13 groups; `unifi-mapper --help` lists them and
[docs/reference/cli.md](docs/reference/cli.md) has an example for each. The ones people
reach for first:

| Task | Command | Writes? |
| --- | --- | --- |
| Health summary of the whole site | `diagnose all` | no |
| Why one port is slow or flapping | `ports inspect "Switch" 7`, `ports diagnose "Switch" 7 --json` | no |
| Where a client is, and its history | `ports client aa:bb:cc:dd:ee:ff` | no |
| One AP's room evidence and upgrade prerequisites | `diagnose room "Office AP" --compare U7-Pro` | no |
| Compare observations of two actual APs | `diagnose compare-rooms "Office AP" "Reference AP" --sample-seconds 100` | no |
| Ports negotiated below capability | `analyze link-speeds` | no |
| STP: who is root, what should change | `stp audit-priorities`, `stp optimize`, `stp apply --plan FILE` | only with `--apply` / `--no-dry-run` |
| Wi-Fi channel plan | `radio report`, `radio optimize` | only with `--apply` |
| Firmware status across the fleet | `inventory list`, `inventory check-updates` | no |
| Port names from LLDP | `discover`, `discover --apply` | only with `--apply` |
| Per-VLAN traffic over time (SSH) | `vlan-traffic sample` then `vlan-traffic report` | no (local store) |
| Config objects and recent changes | `controller config wlanconf`, `controller config-changes` | no |
| Check a downloaded backup offline | `backup verify site.unf` | no |
| UniFi ports facing a MikroTik switch, and the switch's own view | `analyze third-party-switch "mikrotik"`, `routeros overview`, `routeros verify FILE` | no |

```bash
unifi-mapper analyze link-speeds
unifi-mapper stp audit-priorities
unifi-mapper stp analyze
unifi-mapper radio snapshot
unifi-mapper radio report
unifi-mapper inventory check-updates
unifi-mapper ports refresh "Office Switch"          # previews the LLDP-derived labels
unifi-mapper ports refresh "Office Switch" --apply
unifi-mapper controller config-changes --since-hours 168
unifi-mapper backup verify site.unf
unifi-mapper vlan-traffic report
unifi-mapper ports client aa:bb:cc:dd:ee:ff
unifi-mapper diagnose ap-room "Office AP" --sample-seconds 60 --compare-model U7-Pro --json
unifi-mapper diagnose compare-rooms "Office AP" "Reference AP" --sample-seconds 100 --json
unifi-mapper gateway ping 192.0.2.1
```

`diagnose room` is an alias for `diagnose ap-room`, also available as the MCP tool
`audit_ap_room`. `--compare` aliases `--compare-model` and expects a catalogue model.
`diagnose compare-rooms` (MCP `compare_ap_rooms`) instead accepts two actual APs; the
equivalent shortcut is `diagnose room "Office AP" --compare-ap "Reference AP"`. Both AP
selectors require an exact adopted name, MAC or IP.

These commands read controller evidence and optionally share one follow-up snapshot after
30–180 seconds. The paired report shows observed radios, clients, uplinks and valid
interval metrics without requiring either model in the catalogue. The APs may serve
different clients and locations, so the report cannot establish a speed or coverage winner.
Missing history and unverified upgrade prerequisites remain explicit. See the
[AP room audit guide](docs/guides/ap-room-audit.md) for the full options, dated capability
catalogue, caller-supplied prices and partial results.

Exit codes: 0 done, 1 an error (one line on stderr; `--debug` for a traceback), 2 a usage
error or a check that failed, 130 interrupted. The full table, with every command that exits
2 on a failed check, is in the [command reference](docs/reference/cli.md#command-reference).

`unifi-network-toolkit` and `unifi-inventory` are older entry points over the same code and
will be removed in a later release; use `unifi-mapper`, which has every command and the same
preview-by-default rule.

Scheduled audits (launchd or cron) are installed by
[`scripts/unifi-cron.sh`](docs/reference/cli.md#scheduled-audits); the default schedule only
reads, and the port-naming write is opt-in.

## MCP server

`unifi-mcp` serves the tool catalog over stdio. The catalog holds 104 entries in 9 categories:
89 are read-only tools a client can call, 11 are pipeline steps that pass in-process objects
between those tools, and 4 are write operations, which the server refuses to run with one
exception below. By default a client sees 4 discovery meta-tools (`search_tools`,
`get_tool_info`, `list_categories`, `execute_tool`); with `UNIFI_MCP_TOOL_SURFACE=direct` it
sees those 4 plus the 89 tools, 93 in all. It reads the same config file. Results flow to the
AI host you connect it to, so the same "reports are sensitive" rule applies. Every read-only
CLI command has an MCP tool or a recorded reason (the SSH probes and the long-running AP
sampler are CLI-only by decision); a test enforces it, so the two surfaces cannot drift apart
silently.

Two opt-ins, each read once at start and each refusing to start on any value but exactly `1`:
`UNIFI_MCP_ALLOW_ACTIVE_PROBES=1` lists the four tools that run `ping`, `traceroute` or
`nslookup` on the gateway over SSH, and `UNIFI_MCP_ALLOW_PORT_WRITES=1` registers
`apply_port_plan`, the one controller write the server can make: it applies a plan
`plan_port_change` wrote for a single switch port's profile, and only after asking you to
confirm through the MCP client (the 2026-11-15 write-policy decision in
[issue 019](docs/issues/019-write-capable-cli-ideas.md)). The same plan applies from a
terminal with `unifi-mapper ports apply --plan ID`.

> [!WARNING]
> `unifi-mcp` on PyPI is an unrelated third-party package. Always run this one from the
> checkout: `uvx --from /ABS/PATH/TO/unifi_management_cli unifi-mcp`.

```json
{
  "mcpServers": {
    "unifi": {
      "command": "uvx",
      "args": ["--python", "3.12", "--from", "/ABS/PATH/TO/unifi_management_cli", "unifi-mcp"],
      "env": { "UNIFI_CONFIG": "/Users/you/.config/unifi_management_cli/prod.env" }
    }
  }
}
```

`unifi-mcp --check` prints where the config comes from and which credential families are
ready (key names only). The [MCP server guide](docs/mcp-server/MCP_SERVER_GUIDE.md) covers
every setting, the error codes, the call log and the client configs.

## Known limitations

The open items live in [docs/issues](docs/issues/README.md), one file each, with the
reasoning. The ones that affect use today:

- Protect tools are unverified live (034).
- The RouterOS tools (`routeros overview`, `routeros verify` and their two MCP tools) are
  unverified live (104).
- PNG and SVG diagrams need Graphviz's `dot`; without it `discover` writes a placeholder and
  its report (075). MQTT needs the `mqtt` extra: `uv sync --extra mqtt` (074).

## Documentation

- [Use cases and how-to](docs/guides/use-cases-and-howto.md): task-by-task walkthroughs.
- [AP room audit](docs/guides/ap-room-audit.md): passive evidence, replacement prerequisites,
  actual AP comparisons, price inputs and the limits of partial history.
- [Command reference](docs/reference/cli.md): every command with an example; exit codes;
  scheduled audits; the read-only scripts.
- [Troubleshooting and runbook](docs/operations/troubleshooting-and-runbook.md).
- [MCP server guide](docs/mcp-server/MCP_SERVER_GUIDE.md) and the
  [MCP standards review](docs/mcp-server/MCP_STANDARDS_REVIEW.md).
- [Protect and AXIS integration](docs/guides/protect-and-axis.md),
  [AXIS provisioning](docs/guides/axis-provisioning.md).
- [Architecture](docs/architecture/README.md): overview, C4 diagrams, codebase map.

## Contributing

`uv sync && uv run pre-commit install && uv run pytest -m "not live"` gets you to green
(about 80 s, no controller needed). [CONTRIBUTING.md](CONTRIBUTING.md) has the gates and the
rules that are not negotiable: reads become CLI commands and read-only MCP tools, writes are
CLI-only and preview by default, fixtures use documentation addresses.

## Licence and attribution

MIT, see [LICENSE.md](LICENSE.md). Protect support builds on
[uiprotect](https://github.com/uilibs/uiprotect) (MIT). Not affiliated with or endorsed by
Ubiquiti Inc.; UniFi is their trademark.
