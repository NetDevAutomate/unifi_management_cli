"""Audit every UniFi port that faces one third-party switch (a MikroTik CRS, say).

The controller cannot manage a third-party switch, but it sees its edges: every UniFi port
whose LLDP neighbour is the switch's chassis (with the switch's own port name as the LLDP
``port_id``), the profile and VLANs each of those ports hands it, the negotiated speed, and
the clients the controller attributes to the switch (``sw_mac`` equal to its chassis MAC,
because the controller models an LLDP-speaking third-party switch as an unmanaged node).

Why a dedicated audit: when such a switch is dual-homed, as a 10G "adapter" between a NAS
and two aggregation switches is, the questions are specific and the general tools answer
them badly. ``detect_foreign_bridges`` treats every third-party bridge as BPDU-blind;
``find_mac`` follows one MAC; ``get_switch_ports`` is one switch at a time. This audit:

* **locates** the switch by MAC, controller alias, hostname or LLDP system name, and groups
  the MACs that belong to it (its chassis MAC plus same-OUI MACs seen on its own ports, the
  management port's MAC for one);
* lists each **live facing port** with speed, media, autoneg, forced profile speed, STP
  state, the profile, the native network (and whether that is the untagged default) and the
  tagged networks it carries -- so a dual-homed switch whose two uplinks place untagged
  traffic in different VLANs is caught (``NATIVE_VLAN_MISMATCH``);
* separates **remembered** ports (down, ``last_connection`` only) from live ones, so a
  switch that was moved does not look multi-homed;
* flags **multi-homing** as something to confirm against the switch's own RSTP state rather
  than as a loop (``MULTI_HOMED``), a 10GE port that **linked below 10G**
  (``LINKED_BELOW_MEDIA``), and clients the controller still **places on a down port**
  (``STALE_CLIENT_PLACEMENT``).

Profile lookups go through :func:`~unifi_mapper.analysis.link_settings.effective_port_settings`,
the one place that resolves a port's profile (``tests/analysis/test_link_settings.py``
fails otherwise).
"""

from __future__ import annotations

import re
from datetime import datetime
from pydantic import BaseModel, Field
from typing import Any, Optional, cast
from unifi_mapper.analysis.link_settings import effective_port_settings
from unifi_mapper.core.utils.client import UniFiClient


MAC_RE = re.compile(r'^(?:[0-9a-f]{2}[:\-]?){5}[0-9a-f]{2}$', re.IGNORECASE)
MEDIA_SPEED_MBPS = {'10GE': 10000, 'SFP+': 10000, '2P5GE': 2500, 'GE': 1000, 'SFP': 1000}
# How far from the chassis MAC a same-OUI MAC may be and still count as the same switch.
MAC_NEIGHBOURHOOD = 16


class NetworkRef(BaseModel):
    """A network a facing port carries."""

    id: Optional[str] = None
    name: Optional[str] = None
    vlan: Optional[int] = Field(default=None, description='None for the untagged default LAN')


class FacingPort(BaseModel):
    """One UniFi port with the third-party switch at its far end."""

    switch: str
    switch_mac: Optional[str] = None
    port_idx: int
    port_name: Optional[str] = None
    up: Optional[bool] = None
    speed_mbps: Optional[int] = None
    media: Optional[str] = None
    media_speed_mbps: Optional[int] = None
    full_duplex: Optional[bool] = None
    autoneg: Optional[bool] = Field(default=None, description='live negotiation flag on the port')
    forced_speed_mbps: Optional[int] = Field(
        default=None, description='profile speed, autoneg off'
    )
    stp_state: Optional[str] = None
    is_uplink: Optional[bool] = None
    remote_port_id: Optional[str] = Field(
        default=None, description="LLDP port_id: the switch's port"
    )
    evidence: str = Field(description='lldp, last_connection or client')
    profile_id: Optional[str] = None
    profile_name: Optional[str] = None
    forward: Optional[str] = None
    native_network: Optional[NetworkRef] = None
    tagged_networks: list[NetworkRef] = Field(default_factory=lambda: [])
    carries_all_tagged: bool = Field(
        default=False, description='forward=all: every VLAN is tagged'
    )
    rx_errors: Any = None
    tx_errors: Any = None
    link_down_count: Any = None
    other_clients: list[str] = Field(
        default_factory=lambda: [], description='Other MACs the controller places on this port'
    )


class ClientBehind(BaseModel):
    """A client the controller attributes to the third-party switch."""

    mac: str
    name: Optional[str] = None
    ip: Optional[str] = None
    network: Optional[str] = None
    vlan: Optional[int] = None
    wired_rate_mbps: Optional[int] = None
    sw_port: Optional[int] = Field(default=None, description="The switch's own port, if reported")


class StalePlacement(BaseModel):
    """A client the controller still places on a port that is down."""

    mac: str
    name: Optional[str] = None
    switch: str
    port_idx: int


class SwitchFinding(BaseModel):
    """One observation about the switch's attachment to UniFi."""

    severity: str = Field(description='INFO, WARNING or CRITICAL')
    code: str
    message: str
    recommendation: str


class ThirdPartySwitchReport(BaseModel):
    """Everything the controller shows about one third-party switch's edges."""

    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())
    identifier: str
    resolved: bool = False
    chassis_mac: Optional[str] = None
    member_macs: list[str] = Field(default_factory=lambda: [])
    names: list[str] = Field(default_factory=lambda: [])
    oui: Optional[str] = None
    ips: list[str] = Field(default_factory=lambda: [])
    facing_ports: list[FacingPort] = Field(default_factory=lambda: [])
    remembered_on: list[tuple[str, int]] = Field(default_factory=lambda: [])
    clients_behind: list[ClientBehind] = Field(default_factory=lambda: [])
    stale_placements: list[StalePlacement] = Field(default_factory=lambda: [])
    findings: list[SwitchFinding] = Field(default_factory=lambda: [])
    candidates: list[dict[str, Any]] = Field(
        default_factory=lambda: [], description='When unresolved or ambiguous: what matched'
    )
    validation_passed: bool = True


async def audit_third_party_switch(identifier: str) -> ThirdPartySwitchReport:
    """Fetch devices, clients, profiles and networks, then audit the switch's edges."""
    async with UniFiClient() as client:
        devices = await client.get_devices()
        clients = await client.get_clients()
        profiles = cast(list[dict[str, Any]], await client.get(client.build_path('rest/portconf')))
        networks = cast(
            list[dict[str, Any]], await client.get(client.build_path('rest/networkconf'))
        )
    return audit_third_party_switch_from_data(devices, clients, profiles, networks, identifier)


def audit_third_party_switch_from_data(
    devices: list[dict[str, Any]],
    clients: list[dict[str, Any]],
    profiles: list[dict[str, Any]],
    networks: list[dict[str, Any]],
    identifier: str,
) -> ThirdPartySwitchReport:
    """Audit from already-fetched data (no I/O).

    Args:
        devices: ``stat/device`` records (with ``port_table`` and ``lldp_table``).
        clients: ``stat/sta`` records.
        profiles: ``rest/portconf`` records.
        networks: ``rest/networkconf`` records.
        identifier: The switch's MAC (any notation), controller alias, hostname or LLDP
            system name (case-insensitive substring).

    Returns:
        The report. ``resolved`` is False when nothing (or more than one chassis) matched;
        ``candidates`` then lists what did.
    """
    report = ThirdPartySwitchReport(identifier=identifier)
    adopted = {_mac(d.get('mac')) for d in devices if d.get('mac')}
    profiles_by_id = {str(p['_id']): p for p in profiles if p.get('_id')}
    networks_by_id = {str(n['_id']): n for n in networks if n.get('_id')}
    lldp = _lldp_index(devices, adopted)
    client_by_mac = {m: c for c in clients if (m := _mac(c.get('mac')))}

    chassis, candidates = _resolve(identifier, lldp, clients, devices, adopted)
    report.candidates = candidates
    if chassis is None:
        report.findings.append(
            SwitchFinding(
                severity='WARNING',
                code='NOT_RESOLVED' if not candidates else 'AMBIGUOUS',
                message=(
                    f'{identifier!r} matched no third-party switch'
                    if not candidates
                    else f'{identifier!r} matched {len(candidates)} chassis MACs; pass one of them'
                ),
                recommendation=(
                    'Pass the LLDP chassis MAC, or a name the controller shows for the switch '
                    '(alias, hostname or LLDP system name). Adopted UniFi devices are excluded.'
                ),
            )
        )
        report.validation_passed = False
        return report

    report.resolved = True
    report.chassis_mac = chassis
    members = _members(chassis, lldp, clients)
    report.member_macs = sorted(members)
    report.names = _names(members, client_by_mac)
    report.oui = next(
        (
            str(client_by_mac[m]['oui'])
            for m in sorted(members)
            if m in client_by_mac and client_by_mac[m].get('oui')
        ),
        None,
    )
    report.ips = sorted(
        {
            str(client_by_mac[m].get(key))
            for m in members
            if m in client_by_mac
            for key in ('ip', 'fixed_ip', 'last_ip')
            if client_by_mac[m].get(key)
        }
    )

    clients_by_port = _clients_by_port(clients)
    for device in devices:
        name = str(device.get('name') or device.get('mac') or 'Unknown')
        dev_mac = _mac(device.get('mac'))
        neighbours = lldp.get(chassis, {}).get(dev_mac or '', {})
        for port in _port_table(device):
            idx = _int(port.get('port_idx'))
            if idx is None:
                continue
            last = _mac((port.get('last_connection') or {}).get('mac'))
            on_port = clients_by_port.get((dev_mac or '', idx), [])
            member_client = any(m in members for m in on_port)
            via_lldp = idx in neighbours
            if not via_lldp and last not in members and not member_client:
                continue
            if port.get('up') is False:
                # History: the port remembers the switch (or still "has" its clients) but
                # carries no link. Every client placed here is a stale placement.
                report.remembered_on.append((name, idx))
                report.stale_placements.extend(
                    StalePlacement(
                        mac=mac,
                        name=_client_name(client_by_mac.get(mac)),
                        switch=name,
                        port_idx=idx,
                    )
                    for mac in on_port
                )
                continue
            evidence = 'lldp' if via_lldp else ('client' if member_client else 'last_connection')
            report.facing_ports.append(
                _facing_port(
                    device,
                    name,
                    dev_mac,
                    port,
                    idx,
                    neighbours.get(idx),
                    evidence,
                    profiles_by_id,
                    networks_by_id,
                    [m for m in on_port if m not in members],
                )
            )

    report.clients_behind = _clients_behind(clients, members, networks_by_id)
    report.findings = _findings(report)
    report.validation_passed = not any(f.severity == 'CRITICAL' for f in report.findings)
    return report


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

# {chassis mac: {switch mac: {port idx: remote port_id}}}
LldpIndex = dict[str, dict[str, dict[int, str]]]


def _lldp_index(devices: list[dict[str, Any]], adopted: set[Optional[str]]) -> LldpIndex:
    index: LldpIndex = {}
    for device in devices:
        dev_mac = _mac(device.get('mac')) or ''
        table = device.get('lldp_table')
        if not isinstance(table, list):
            continue
        for entry in cast(list[object], table):
            if not isinstance(entry, dict):
                continue
            row = cast(dict[str, Any], entry)
            chassis = _mac(row.get('chassis_id'))
            if not chassis or chassis in adopted:
                continue
            idx = None
            for key in ('local_port_idx', 'port_idx', 'lldp_local_port_idx'):
                idx = _int(row.get(key))
                if idx is not None:
                    break
            if idx is None:
                continue
            index.setdefault(chassis, {}).setdefault(dev_mac, {})[idx] = str(
                row.get('port_id') or ''
            )
    return index


def _lldp_system_names(devices: list[dict[str, Any]]) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for device in devices:
        table = device.get('lldp_table')
        if not isinstance(table, list):
            continue
        for entry in cast(list[object], table):
            if isinstance(entry, dict):
                row = cast(dict[str, Any], entry)
                chassis = _mac(row.get('chassis_id'))
                for key in ('system_name', 'chassis_name'):
                    if chassis and row.get(key):
                        names.setdefault(chassis, set()).add(str(row[key]))
    return names


def _resolve(
    identifier: str,
    lldp: LldpIndex,
    clients: list[dict[str, Any]],
    devices: list[dict[str, Any]],
    adopted: set[Optional[str]],
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """Return ``(chassis mac, candidates)``; the chassis is None unless exactly one matched."""
    query = identifier.strip()
    system_names = _lldp_system_names(devices)
    matched: dict[str, dict[str, Any]] = {}

    def add(chassis: str, how: str, via: str) -> None:
        entry = matched.setdefault(chassis, {'chassis_mac': chassis, 'matched_by': []})
        entry['matched_by'].append({'how': how, 'value': via})

    if MAC_RE.match(query):
        mac = _mac(query)
        if mac and mac in lldp:
            add(mac, 'chassis_mac', mac)
        elif mac:
            parent = _chassis_for_client(mac, lldp, clients)
            if parent:
                add(parent, 'member_mac', mac)
            elif mac not in adopted:
                # No LLDP at all: still a third-party node if clients hang off it.
                if any(_mac(c.get('sw_mac')) == mac for c in clients):
                    add(mac, 'client_sw_mac', mac)
    else:
        needle = query.lower()
        for chassis, names in system_names.items():
            for name in names:
                if needle in name.lower():
                    add(chassis, 'lldp_system_name', name)
        for client in clients:
            mac = _mac(client.get('mac'))
            if not mac:
                continue
            for key in ('name', 'hostname', 'oui'):
                value = client.get(key)
                if isinstance(value, str) and needle in value.lower():
                    chassis = mac if mac in lldp else _chassis_for_client(mac, lldp, clients)
                    if chassis:
                        add(chassis, f'client_{key}', value)
    candidates = list(matched.values())
    if len(candidates) == 1:
        return candidates[0]['chassis_mac'], candidates
    return None, candidates


def _same_device(mac: str, chassis: str, lldp: LldpIndex, client: dict[str, Any]) -> bool:
    """Decide whether a client MAC is one of the chassis's own ports.

    Two signals, either is enough, both need the same OUI:

    * the client is placed on a UniFi port whose LLDP neighbour is the chassis (the
      switch's management port, seen as a client where its own cable lands);
    * the MAC is within :data:`MAC_NEIGHBOURHOOD` of the chassis MAC. Switch vendors
      assign per-port MACs sequentially from the chassis MAC (a five-port switch uses
      ``...f8`` to ``...fc``), so a near neighbour with the same OUI is the same box. A
      heuristic, stated as one; it only widens membership, never the chassis itself.
    """
    if _oui(mac) != _oui(chassis):
        return False
    sw_mac, sw_port = _mac(client.get('sw_mac')), _int(client.get('sw_port'))
    switches = lldp.get(chassis, {})
    if sw_mac in switches and sw_port in switches[sw_mac]:
        return True
    return abs(_mac_int(mac) - _mac_int(chassis)) <= MAC_NEIGHBOURHOOD


def _chassis_for_client(mac: str, lldp: LldpIndex, clients: list[dict[str, Any]]) -> Optional[str]:
    """Return the LLDP chassis a client MAC belongs to (see :func:`_same_device`), if one."""
    for client in clients:
        if _mac(client.get('mac')) != mac:
            continue
        for chassis in lldp:
            if _same_device(mac, chassis, lldp, client):
                return chassis
    return None


def _members(chassis: str, lldp: LldpIndex, clients: list[dict[str, Any]]) -> set[str]:
    members = {chassis}
    for client in clients:
        mac = _mac(client.get('mac'))
        if mac and mac != chassis and _same_device(mac, chassis, lldp, client):
            members.add(mac)
    return members


def _names(members: set[str], client_by_mac: dict[str, dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for mac in sorted(members):
        record = client_by_mac.get(mac, {})
        for key in ('name', 'hostname'):
            value = record.get(key)
            if isinstance(value, str) and value and value not in names:
                names.append(value)
    return names


# ---------------------------------------------------------------------------
# Ports and clients
# ---------------------------------------------------------------------------


def _clients_by_port(clients: list[dict[str, Any]]) -> dict[tuple[str, int], list[str]]:
    by_port: dict[tuple[str, int], list[str]] = {}
    for client in clients:
        mac = _mac(client.get('mac'))
        sw_mac, sw_port = _mac(client.get('sw_mac')), _int(client.get('sw_port'))
        if mac and sw_mac and sw_port is not None:
            by_port.setdefault((sw_mac, sw_port), []).append(mac)
    return by_port


def _facing_port(
    device: dict[str, Any],
    name: str,
    dev_mac: Optional[str],
    port: dict[str, Any],
    idx: int,
    remote_port_id: Optional[str],
    evidence: str,
    profiles_by_id: dict[str, dict[str, Any]],
    networks_by_id: dict[str, dict[str, Any]],
    other_clients: list[str],
) -> FacingPort:
    settings = effective_port_settings(device, port, idx, profiles_by_id, networks_by_id)
    profile = profiles_by_id.get(settings.profile_id or '', {})
    native = _network_ref(settings.native_network_id, networks_by_id)
    forward = str(settings.forward) if settings.forward else None
    tagged: list[NetworkRef] = []
    if forward == 'customize':
        for network_id in profile.get('tagged_networkconf_ids') or []:
            tagged.append(_network_ref(network_id, networks_by_id))
    elif forward == 'all':
        excluded = set(profile.get('excluded_networkconf_ids') or [])
        for network_id, network in networks_by_id.items():
            if network_id in excluded or network_id == settings.native_network_id:
                continue
            if (
                network.get('purpose') in ('corporate', 'guest', 'vlan-only')
                and network.get('vlan') is not None
            ):
                tagged.append(_network_ref(network_id, networks_by_id))
    media = str(port.get('media')) if port.get('media') else None
    return FacingPort(
        switch=name,
        switch_mac=dev_mac,
        port_idx=idx,
        port_name=str(port.get('name')) if port.get('name') else None,
        up=port.get('up') if isinstance(port.get('up'), bool) else None,
        speed_mbps=_int(port.get('speed')),
        media=media,
        media_speed_mbps=MEDIA_SPEED_MBPS.get(media or ''),
        full_duplex=port.get('full_duplex') if isinstance(port.get('full_duplex'), bool) else None,
        autoneg=port.get('autoneg') if isinstance(port.get('autoneg'), bool) else None,
        forced_speed_mbps=settings.forced_speed_mbps,
        stp_state=str(port.get('stp_state')) if port.get('stp_state') else None,
        is_uplink=port.get('is_uplink') if isinstance(port.get('is_uplink'), bool) else None,
        remote_port_id=remote_port_id or None,
        evidence=evidence,
        profile_id=settings.profile_id,
        profile_name=str(settings.name) if settings.name else None,
        forward=forward,
        native_network=native,
        tagged_networks=sorted(tagged, key=lambda n: (n.vlan is None, n.vlan or 0, n.name or '')),
        carries_all_tagged=forward == 'all',
        rx_errors=port.get('rx_errors'),
        tx_errors=port.get('tx_errors'),
        link_down_count=port.get('link_down_count'),
        other_clients=other_clients,
    )


def _network_ref(network_id: Any, networks_by_id: dict[str, dict[str, Any]]) -> NetworkRef:
    network = networks_by_id.get(str(network_id or ''), {})
    return NetworkRef(
        id=str(network_id) if network_id else None,
        name=str(network.get('name')) if network.get('name') else None,
        vlan=_int(network.get('vlan')) if network.get('vlan_enabled', True) else None,
    )


def _clients_behind(
    clients: list[dict[str, Any]], members: set[str], networks_by_id: dict[str, dict[str, Any]]
) -> list[ClientBehind]:
    behind: list[ClientBehind] = []
    for client in clients:
        mac = _mac(client.get('mac'))
        if not mac or _mac(client.get('sw_mac')) not in members:
            continue
        network = networks_by_id.get(str(client.get('network_id') or ''), {})
        behind.append(
            ClientBehind(
                mac=mac,
                name=_client_name(client),
                ip=str(client.get('ip')) if client.get('ip') else None,
                network=str(client.get('network') or network.get('name') or '') or None,
                vlan=(
                    _int(client.get('vlan'))
                    if client.get('vlan') is not None
                    else _int(network.get('vlan'))
                ),
                wired_rate_mbps=_int(client.get('wired_rate_mbps')),
                sw_port=_int(client.get('sw_port')),
            )
        )
    return sorted(behind, key=lambda c: c.mac)


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


def _findings(report: ThirdPartySwitchReport) -> list[SwitchFinding]:
    out: list[SwitchFinding] = []
    live = report.facing_ports
    label = report.chassis_mac or report.identifier
    where = ', '.join(_port_label(p) for p in live) or 'nowhere'

    if not live:
        out.append(
            SwitchFinding(
                severity='WARNING',
                code='NO_LIVE_PORT',
                message=f'No live UniFi port faces {label} right now'
                + (
                    '; it is remembered on '
                    + ', '.join(f'{s} p{p}' for s, p in report.remembered_on)
                    if report.remembered_on
                    else ''
                )
                + '.',
                recommendation=(
                    'Check the cable and the far end; the remembered ports are history.'
                ),
            )
        )

    uplinks = [p for p in live if p.evidence == 'lldp' or p.speed_mbps and p.speed_mbps > 1000]
    if len(live) >= 2:
        out.append(
            SwitchFinding(
                severity='WARNING',
                code='MULTI_HOMED',
                message=(
                    f'{label} is attached to {len(live)} live UniFi ports ({where}). Two or more '
                    f'paths into the same bridge domain form an L2 loop unless spanning tree '
                    f'blocks '
                    f'one: the third-party switch must run RSTP (and show one of these as a non-'
                    f'forwarding role), or the UniFi side must. UniFi STP states here: '
                    + ', '.join(f'{_port_label(p)}={p.stp_state or "?"}' for p in live)
                    + '.'
                ),
                recommendation=(
                    'Confirm protocol-mode=rstp on the bridge and the per-port role from the '
                    'switch itself (get_routeros_overview for a MikroTik). A management port in '
                    'the same bridge counts as a path too.'
                ),
            )
        )

    natives = {(p.native_network.name, p.native_network.vlan) for p in uplinks if p.native_network}
    if len(natives) > 1:
        out.append(
            SwitchFinding(
                severity='WARNING',
                code='NATIVE_VLAN_MISMATCH',
                message=(
                    f'The uplinks to {label} place untagged traffic in different networks: '
                    + '; '.join(
                        f'{_port_label(p)} -> {_network_label(p.native_network)}'
                        for p in uplinks
                        if p.native_network
                    )
                    + '. Which VLAN an untagged frame from the switch lands in then depends on '
                    'the path it takes.'
                ),
                recommendation=(
                    'Give every uplink to the switch the same native network and the same tagged '
                    'set, and make the switch tag everything else. If one of these ports is a '
                    "management-only port outside the switch's bridge, it is not a second path "
                    'and this does not apply to it.'
                ),
            )
        )

    for p in live:
        if p.media_speed_mbps and p.speed_mbps and p.speed_mbps < p.media_speed_mbps:
            forced = ''
            if p.forced_speed_mbps:
                forced = f' while the profile forces {p.forced_speed_mbps} Mbps'
            out.append(
                SwitchFinding(
                    severity='WARNING' if p.speed_mbps >= 1000 else 'CRITICAL',
                    code='LINKED_BELOW_MEDIA',
                    message=(
                        f'{_port_label(p)} is a {p.media} port linked at {p.speed_mbps} Mbps'
                        f'{forced} (remote port {p.remote_port_id or "unknown"}).'
                    ),
                    recommendation=(
                        'A 1000 Mbps link on a 10GE port is fine for a management port but wastes '
                        'a 10G port; a 2500/5000 Mbps link means 10GBASE-T training failed: '
                        'compare autoneg on both ends and try another cable or port.'
                    ),
                )
            )

    if report.stale_placements:
        where_stale = ', '.join(
            f'{s.name or s.mac} on {s.switch} p{s.port_idx}' for s in report.stale_placements
        )
        out.append(
            SwitchFinding(
                severity='INFO',
                code='STALE_CLIENT_PLACEMENT',
                message=(
                    f'The controller still places {len(report.stale_placements)} client(s) on a '
                    f'DOWN port ({where_stale}). stat/sta keeps sw_mac/sw_port until the client '
                    f'is seen again somewhere else.'
                ),
                recommendation=(
                    'Ignore these placements; use the live facing ports and the switch itself.'
                ),
            )
        )

    if live and not out:
        out.append(
            SwitchFinding(
                severity='INFO',
                code='SINGLE_HOMED_OK',
                message=f'{label} has one live attachment ({where}).',
                recommendation='Nothing to do.',
            )
        )
    return out


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _port_label(p: FacingPort) -> str:
    remote = f' <- {p.remote_port_id}' if p.remote_port_id else ''
    return f'{p.switch} p{p.port_idx}{remote}'


def _network_label(n: Optional[NetworkRef]) -> str:
    if n is None:
        return 'unknown'
    if n.vlan is not None:
        return f'{n.name or n.id} (VLAN {n.vlan})'
    return f'{n.name or n.id} (untagged)'


def _client_name(record: Optional[dict[str, Any]]) -> Optional[str]:
    if not record:
        return None
    for key in ('name', 'hostname'):
        value = record.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _port_table(device: dict[str, Any]) -> list[dict[str, Any]]:
    value = device.get('port_table')
    if not isinstance(value, list):
        return []
    items = cast(list[object], value)
    return [cast(dict[str, Any], item) for item in items if isinstance(item, dict)]


def _mac(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    digits = re.sub(r'[^0-9a-f]', '', value.lower())
    if len(digits) != 12:
        return None
    return ':'.join(digits[i : i + 2] for i in range(0, 12, 2))


def _oui(mac: str) -> str:
    return mac[:8]


def _mac_int(mac: str) -> int:
    return int(mac.replace(':', ''), 16)


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
