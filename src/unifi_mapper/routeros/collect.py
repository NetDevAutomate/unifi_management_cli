"""Collect a read-only overview of a RouterOS switch and merge it per interface.

Every section is fetched independently through :func:`_section`; a section that fails
is recorded in ``errors`` and the rest of the overview is still built, in the same spirit
as :class:`unifi_mapper.diagnostic_reads.Collection`. Values arrive from RouterOS as
strings (``"true"``, ``"10Gbps"``), so the coercion helpers below are the only place that
interprets them; the raw rows are kept too, sanitised, so nothing is lost by a wrong guess.

The :class:`LinkView` is the unit the verifier and the renderers work with: one ethernet
interface with its negotiated rate, bridge membership, VLANs, STP role, learned hosts and
LLDP/CDP neighbour, each taken from the table that owns it.
"""

from __future__ import annotations

import re
import time
from pydantic import BaseModel, Field
from typing import Any, Callable, Optional
from unifi_mapper.core.utils.errors import ErrorCodes
from unifi_mapper.core.utils.redact import redact_text, strip_secrets
from unifi_mapper.diagnostic_reads import DiagnosticModel, SectionError, local_iso, normalise_mac
from unifi_mapper.routeros.client import RouterOSClient, RouterOSError


_RATE_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*([GMK]?)(?:bps|b/s|bit)?\s*$', re.IGNORECASE)
_RATE_SCALE = {'': 1, 'K': 0.001, 'M': 1, 'G': 1000}
_VLAN_RANGE_LIMIT = 4094
# Failures that mean the whole read is off, not one table: they propagate from _section.
FATAL_CODES = frozenset(
    {ErrorCodes.AUTHENTICATION_FAILED, ErrorCodes.CONTROLLER_UNREACHABLE, ErrorCodes.TIMEOUT}
)


# ---------------------------------------------------------------------------
# Coercion: RouterOS REST returns strings for everything
# ---------------------------------------------------------------------------


def ros_bool(value: Any) -> Optional[bool]:
    """Return ``"true"``/``"yes"`` as True, ``"false"``/``"no"`` as False, else None."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ('true', 'yes'):
        return True
    if text in ('false', 'no'):
        return False
    return None


def ros_int(value: Any) -> Optional[int]:
    """Return ``value`` as an int when it is one (``"12"``, ``12``), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def rate_to_mbps(value: Any) -> Optional[int]:
    """Convert a RouterOS rate string (``"10Gbps"``, ``"2.5Gbps"``, ``"100Mbps"``) to Mbit/s.

    Returns:
        The rate in Mbit/s, or None when ``value`` is absent or not a rate.
    """
    if value is None:
        return None
    match = _RATE_RE.match(str(value))
    if not match:
        return None
    number, unit = match.groups()
    return int(round(float(number) * _RATE_SCALE[unit.upper()]))


def split_list(value: Any) -> list[str]:
    """Split a RouterOS comma list (``"ether1,ether2"``) into its non-empty items."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [item.strip() for item in str(value).split(',') if item.strip()]


def expand_vlan_spec(spec: str) -> set[int]:
    """Expand a ``vlan-ids`` value (``"10,20-22"``) into the VLAN ids it names.

    Ranges are clamped to 1-4094. Anything unparsable is ignored rather than guessed.
    """
    ids: set[int] = set()
    for part in split_list(spec):
        if '-' in part:
            lo_text, _, hi_text = part.partition('-')
            lo, hi = ros_int(lo_text), ros_int(hi_text)
            if lo is None or hi is None or hi < lo:
                continue
            ids.update(range(max(lo, 1), min(hi, _VLAN_RANGE_LIMIT) + 1))
        else:
            vid = ros_int(part)
            if vid is not None:
                ids.add(vid)
    return ids


def vlan_in_specs(vid: int, specs: list[str]) -> bool:
    """Return True when ``vid`` is named by any of the ``vlan-ids`` specs."""
    return any(vid in expand_vlan_spec(spec) for spec in specs)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class Neighbour(BaseModel):
    """What ``/ip/neighbor`` (LLDP, CDP or MNDP) saw on one interface."""

    mac: Optional[str] = None
    identity: Optional[str] = None
    platform: Optional[str] = None
    board: Optional[str] = None
    version: Optional[str] = None
    interface_name: Optional[str] = Field(default=None, description="The remote end's port name")
    address: Optional[str] = None
    discovered_by: Optional[str] = None
    system_caps: Optional[str] = None


class LearnedHost(BaseModel):
    """One ``/interface/bridge/host`` entry: a MAC learned on a bridge port."""

    mac: str
    vid: Optional[int] = None
    local: Optional[bool] = None
    external: Optional[bool] = None
    dynamic: Optional[bool] = None
    age: Optional[str] = None


class LinkView(BaseModel):
    """One ethernet interface: link, negotiation, bridge/VLAN membership, hosts, neighbour."""

    name: str
    default_name: Optional[str] = None
    comment: Optional[str] = None
    mac: Optional[str] = None
    disabled: Optional[bool] = None
    running: Optional[bool] = None
    link_status: Optional[str] = Field(
        default=None, description='monitor status: link-ok, no-link'
    )
    rate: Optional[str] = Field(default=None, description='monitor rate as RouterOS prints it')
    rate_mbps: Optional[int] = None
    auto_negotiation: Optional[bool] = Field(default=None, description='configured autoneg')
    negotiation: Optional[str] = Field(
        default=None, description='monitor auto-negotiation: done, ...'
    )
    configured_speed: Optional[str] = None
    full_duplex: Optional[bool] = None
    link_downs: Optional[int] = None
    last_link_up_time: Optional[str] = None
    bridge: Optional[str] = None
    pvid: Optional[int] = None
    frame_types: Optional[str] = None
    hw_offload: Optional[bool] = None
    stp_role: Optional[str] = None
    stp_status: Optional[str] = None
    stp_forwarding: Optional[bool] = None
    edge_port: Optional[bool] = None
    tagged_vlan_specs: list[str] = Field(
        default_factory=lambda: [], description='vlan-ids specs this port is tagged in'
    )
    untagged_vlan_specs: list[str] = Field(
        default_factory=lambda: [], description='vlan-ids specs this port is untagged in'
    )
    hosts: list[LearnedHost] = Field(default_factory=lambda: [])
    neighbour: Optional[Neighbour] = None
    addresses: list[str] = Field(default_factory=lambda: [], description='IPs on this interface')

    def tagged_vlans(self) -> set[int]:
        """Return every VLAN id this port carries tagged."""
        ids: set[int] = set()
        for spec in self.tagged_vlan_specs:
            ids |= expand_vlan_spec(spec)
        return ids

    def untagged_vlans(self) -> set[int]:
        """Return every VLAN id this port carries untagged."""
        ids: set[int] = set()
        for spec in self.untagged_vlan_specs:
            ids |= expand_vlan_spec(spec)
        return ids


class BridgeView(BaseModel):
    """One ``/interface/bridge``: the settings that decide loops and VLAN behaviour."""

    name: str
    mac: Optional[str] = None
    protocol_mode: Optional[str] = Field(default=None, description='none, stp, rstp or mstp')
    vlan_filtering: Optional[bool] = None
    pvid: Optional[int] = None
    priority: Optional[str] = None
    running: Optional[bool] = None
    disabled: Optional[bool] = None
    ports: list[str] = Field(default_factory=lambda: [])


class BridgeVlanView(BaseModel):
    """One ``/interface/bridge/vlan`` row."""

    bridge: Optional[str] = None
    vlan_ids: str
    tagged: list[str] = Field(default_factory=lambda: [])
    untagged: list[str] = Field(default_factory=lambda: [])
    current_tagged: list[str] = Field(default_factory=lambda: [])
    current_untagged: list[str] = Field(default_factory=lambda: [])
    dynamic: Optional[bool] = None


class RouterOSIdentity(BaseModel):
    """Who the device is."""

    name: Optional[str] = None
    model: Optional[str] = None
    board_name: Optional[str] = None
    version: Optional[str] = None
    architecture: Optional[str] = None
    uptime: Optional[str] = None
    cpu_load: Optional[int] = None


class RouterOSOverview(DiagnosticModel):
    """Everything read from one RouterOS device, merged per interface and kept raw."""

    collected_at: str
    host: str
    transport_security: str = Field(
        default='verified',
        description=(
            'how the credentials travelled: verified TLS, unverified TLS (self-signed '
            'certificate not checked), or none (plain http, password in clear text)'
        ),
    )
    identity: RouterOSIdentity = Field(default_factory=RouterOSIdentity)
    interfaces: list[LinkView] = Field(default_factory=lambda: [])
    bridges: list[BridgeView] = Field(default_factory=lambda: [])
    bridge_vlans: list[BridgeVlanView] = Field(default_factory=lambda: [])
    vlan_interfaces: list[dict[str, Any]] = Field(default_factory=lambda: [])
    neighbours: list[dict[str, Any]] = Field(default_factory=lambda: [])
    request_audit: list[str] = Field(default_factory=lambda: [])
    raw: dict[str, Any] = Field(default_factory=lambda: {}, description='sanitised rows per table')

    def link(self, name: str) -> Optional[LinkView]:
        """Return the interface called ``name`` (or whose default name is ``name``)."""
        for view in self.interfaces:
            if view.name == name or view.default_name == name:
                return view
        return None


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

Rows = list[dict[str, Any]]


def _rows(data: Any) -> Rows:
    if isinstance(data, dict):
        return [data]
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def _section(
    overview: RouterOSOverview, name: str, read: Callable[[], Any], *, keep_raw: bool = True
) -> Rows:
    """Run one read, recording a failure under ``name`` instead of raising.

    A table the device does not have (``API_ERROR``, a 404 on an older build) is recorded
    and the rest is collected. Refused credentials, an unreachable device or a timeout are
    not one table's problem: they propagate, so the caller gets one clear error instead of
    an overview that is nothing but errors.

    Raises:
        RouterOSError: ``AUTHENTICATION_FAILED``, ``CONTROLLER_UNREACHABLE`` or ``TIMEOUT``.
    """
    try:
        data = read()
    except RouterOSError as e:
        if e.code in FATAL_CODES:
            raise
        overview.errors.append(_error(name, f'{e.code}: {e.message}'))
        return []
    except Exception as e:  # noqa: BLE001 - one broken table must not lose the others
        overview.errors.append(_error(name, f'{type(e).__name__}: {redact_text(e)}'))
        return []
    rows, removed = strip_secrets(_rows(data), name)
    overview.sanitised_paths.extend(removed)
    if keep_raw:
        overview.raw[name] = rows
    return rows


def _error(section: str, message: str) -> SectionError:
    return SectionError(section=section, error=redact_text(message))


def _first(rows: Rows) -> dict[str, Any]:
    return rows[0] if rows else {}


def collect_overview(
    client: RouterOSClient, *, now: Callable[[], float] = time.time
) -> RouterOSOverview:
    """Read every table the link view needs and merge them per ethernet interface.

    Args:
        client: A :class:`RouterOSClient` (read-only by construction).
        now: Clock, injectable for tests.

    Returns:
        The overview. Tables that failed are listed in ``errors`` with their section name;
        ``request_audit`` lists every request made.
    """
    overview = RouterOSOverview(
        collected_at=local_iso(now),
        host=client.config.host,
        transport_security=client.config.transport_security,
    )

    identity_row = _first(
        _section(overview, 'system/identity', lambda: client.get('system/identity'))
    )
    resource = _first(
        _section(overview, 'system/resource', lambda: client.get('system/resource'))
    )
    board = _first(
        _section(overview, 'system/routerboard', lambda: client.get('system/routerboard'))
    )
    overview.identity = RouterOSIdentity(
        name=_str(identity_row.get('name')),
        model=_str(board.get('model')),
        board_name=_str(resource.get('board-name')),
        version=_str(resource.get('version')),
        architecture=_str(resource.get('architecture-name')),
        uptime=_str(resource.get('uptime')),
        cpu_load=ros_int(resource.get('cpu-load')),
    )

    interfaces = _section(overview, 'interface', lambda: client.get('interface'))
    ethernet = _section(overview, 'interface/ethernet', lambda: client.get('interface/ethernet'))
    names = [str(row.get('name')) for row in ethernet if row.get('name')]
    monitor: Rows = []
    if names:
        monitor = _section(
            overview,
            'interface/ethernet/monitor',
            lambda: client.monitor('interface/ethernet', ','.join(names)),
        )
    bridges = _section(overview, 'interface/bridge', lambda: client.get('interface/bridge'))
    bridge_ports = _section(
        overview, 'interface/bridge/port', lambda: client.get('interface/bridge/port')
    )
    if bridge_ports and not any('role' in row for row in bridge_ports):
        # Older builds keep the RSTP role out of print; monitor the ports once instead.
        ids = ','.join(str(row.get('.id')) for row in bridge_ports if row.get('.id'))
        if ids:
            monitored = _section(
                overview,
                'interface/bridge/port/monitor',
                lambda: client.monitor('interface/bridge/port', ids),
            )
            for row, extra in zip(bridge_ports, monitored, strict=False):
                row.update({k: v for k, v in extra.items() if k not in row})
    bridge_vlans = _section(
        overview, 'interface/bridge/vlan', lambda: client.get('interface/bridge/vlan')
    )
    hosts = _section(
        overview, 'interface/bridge/host', lambda: client.get('interface/bridge/host')
    )
    neighbours = _section(overview, 'ip/neighbor', lambda: client.get('ip/neighbor'))
    addresses = _section(overview, 'ip/address', lambda: client.get('ip/address'))
    vlan_ifaces = _section(overview, 'interface/vlan', lambda: client.get('interface/vlan'))

    overview.bridges = [_bridge_view(row, bridge_ports) for row in bridges]
    overview.bridge_vlans = [_bridge_vlan_view(row) for row in bridge_vlans]
    overview.vlan_interfaces = vlan_ifaces
    overview.neighbours = neighbours
    overview.interfaces = merge_links(
        interfaces, ethernet, monitor, bridge_ports, bridge_vlans, hosts, neighbours, addresses
    )
    overview.request_audit = list(client.request_audit)
    return overview


def merge_links(
    interfaces: Rows,
    ethernet: Rows,
    monitor: Rows,
    bridge_ports: Rows,
    bridge_vlans: Rows,
    hosts: Rows,
    neighbours: Rows,
    addresses: Rows,
) -> list[LinkView]:
    """Build one :class:`LinkView` per ethernet interface from the raw tables (no I/O).

    Each table contributes the fields it owns: ``interface`` the link flags and counters,
    ``ethernet`` the configured negotiation, ``monitor`` the negotiated rate and status,
    ``bridge/port`` membership and STP role, ``bridge/vlan`` tagged/untagged VLANs,
    ``bridge/host`` learned MACs, ``ip/neighbor`` the LLDP peer, ``ip/address`` the IPs.
    """
    by_name = {str(row.get('name')): row for row in interfaces if row.get('name')}
    monitor_by_name = {str(row.get('name')): row for row in monitor if row.get('name')}
    port_by_iface = {
        str(row.get('interface')): row for row in bridge_ports if row.get('interface')
    }
    neighbour_by_iface: dict[str, dict[str, Any]] = {}
    for row in neighbours:
        iface = str(row.get('interface') or '')
        if iface:
            neighbour_by_iface.setdefault(iface, row)
    hosts_by_iface: dict[str, list[LearnedHost]] = {}
    for row in hosts:
        iface = str(row.get('on-interface') or row.get('interface') or '')
        mac = normalise_mac(row.get('mac-address'))
        if not iface or not mac:
            continue
        hosts_by_iface.setdefault(iface, []).append(
            LearnedHost(
                mac=mac,
                vid=ros_int(row.get('vid')),
                local=ros_bool(row.get('local')),
                external=ros_bool(row.get('external')),
                dynamic=ros_bool(row.get('dynamic')),
                age=_str(row.get('age')),
            )
        )
    addresses_by_iface: dict[str, list[str]] = {}
    for row in addresses:
        iface = str(row.get('interface') or row.get('actual-interface') or '')
        if iface and row.get('address'):
            addresses_by_iface.setdefault(iface, []).append(str(row['address']))

    views: list[LinkView] = []
    for eth in ethernet:
        name = str(eth.get('name') or '')
        if not name:
            continue
        iface = by_name.get(name, {})
        mon = monitor_by_name.get(name, {})
        port = port_by_iface.get(name, {})
        tagged, untagged = _vlan_specs_for(name, bridge_vlans)
        neighbour_row = neighbour_by_iface.get(name)
        views.append(
            LinkView(
                name=name,
                default_name=_str(eth.get('default-name')),
                comment=_str(eth.get('comment') or iface.get('comment')),
                mac=normalise_mac(eth.get('mac-address') or iface.get('mac-address')),
                disabled=ros_bool(
                    eth.get('disabled') if 'disabled' in eth else iface.get('disabled')
                ),
                running=ros_bool(
                    iface.get('running') if 'running' in iface else eth.get('running')
                ),
                link_status=_str(mon.get('status')),
                rate=_str(mon.get('rate')),
                rate_mbps=rate_to_mbps(mon.get('rate')),
                auto_negotiation=ros_bool(eth.get('auto-negotiation')),
                negotiation=_str(mon.get('auto-negotiation')),
                configured_speed=_str(eth.get('speed')),
                full_duplex=ros_bool(mon.get('full-duplex') or eth.get('full-duplex')),
                link_downs=ros_int(iface.get('link-downs')),
                last_link_up_time=_str(iface.get('last-link-up-time')),
                bridge=_str(port.get('bridge')),
                pvid=ros_int(port.get('pvid')),
                frame_types=_str(port.get('frame-types')),
                hw_offload=ros_bool(
                    port.get('hw-offload') if 'hw-offload' in port else port.get('hw')
                ),
                stp_role=_str(port.get('role')),
                stp_status=_str(port.get('status')),
                stp_forwarding=ros_bool(port.get('forwarding')),
                edge_port=ros_bool(port.get('edge-port')),
                tagged_vlan_specs=tagged,
                untagged_vlan_specs=untagged,
                hosts=hosts_by_iface.get(name, []),
                neighbour=_neighbour_view(neighbour_row) if neighbour_row else None,
                addresses=addresses_by_iface.get(name, []),
            )
        )
    return views


def _vlan_specs_for(interface: str, bridge_vlans: Rows) -> tuple[list[str], list[str]]:
    """Return the ``vlan-ids`` specs ``interface`` is tagged in and untagged in.

    ``current-tagged``/``current-untagged`` are the live membership (they include the
    dynamic pvid entries); the configured lists are the fallback when a build omits them.
    """
    tagged: list[str] = []
    untagged: list[str] = []
    for row in bridge_vlans:
        spec = _str(row.get('vlan-ids'))
        if not spec:
            continue
        live_tagged = split_list(row.get('current-tagged') or row.get('tagged'))
        live_untagged = split_list(row.get('current-untagged') or row.get('untagged'))
        if interface in live_tagged:
            tagged.append(spec)
        if interface in live_untagged:
            untagged.append(spec)
    return tagged, untagged


def _neighbour_view(row: dict[str, Any]) -> Neighbour:
    return Neighbour(
        mac=normalise_mac(row.get('mac-address')),
        identity=_str(row.get('identity')),
        platform=_str(row.get('platform')),
        board=_str(row.get('board')),
        version=_str(row.get('version')),
        interface_name=_str(row.get('interface-name')),
        address=_str(row.get('address') or row.get('address4')),
        discovered_by=_str(row.get('discovered-by')),
        system_caps=_str(row.get('system-caps-enabled') or row.get('system-caps')),
    )


def _bridge_view(row: dict[str, Any], bridge_ports: Rows) -> BridgeView:
    name = str(row.get('name') or '')
    return BridgeView(
        name=name,
        mac=normalise_mac(row.get('mac-address')),
        protocol_mode=_str(row.get('protocol-mode')),
        vlan_filtering=ros_bool(row.get('vlan-filtering')),
        pvid=ros_int(row.get('pvid')),
        priority=_str(row.get('priority')),
        running=ros_bool(row.get('running')),
        disabled=ros_bool(row.get('disabled')),
        ports=[str(p.get('interface')) for p in bridge_ports if p.get('bridge') == name],
    )


def _bridge_vlan_view(row: dict[str, Any]) -> BridgeVlanView:
    return BridgeVlanView(
        bridge=_str(row.get('bridge')),
        vlan_ids=str(row.get('vlan-ids') or ''),
        tagged=split_list(row.get('tagged')),
        untagged=split_list(row.get('untagged')),
        current_tagged=split_list(row.get('current-tagged')),
        current_untagged=split_list(row.get('current-untagged')),
        dynamic=ros_bool(row.get('dynamic')),
    )


def _str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text if text else None
