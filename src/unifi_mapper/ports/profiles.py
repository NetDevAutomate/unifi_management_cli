"""Port profiles (``rest/portconf``): list, summarise, and build a new trunk profile payload.

The controller's profile record has ~40 keys. The summary this module returns keeps the
ones an operator needs to pick a profile: id, name, forward mode, native network, tagged
networks (resolved to VLAN ids), speed and how many ports use it. ``list_port_profiles``
closes issue 019's gap D3: there was no first-class profile listing over MCP.
"""

from __future__ import annotations

from typing import Any, cast
from unifi_mapper.analysis.vlan_diagnostics import is_trunk_profile
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.ports.naming import trunk_profile_name


#: ``portconf_id`` a plan writes for a profile that does not exist until apply creates it.
NEW_PROFILE_PLACEHOLDER = '__new_profile__'

#: Defaults for a profile this package creates. Taken from the operator-created trunk
#: profiles on a live Network 10.x controller; only the VLAN keys and the name vary.
TRUNK_PROFILE_DEFAULTS: dict[str, Any] = {
    'autoneg': True,
    'dot1x_ctrl': 'force_authorized',
    'dot1x_idle_timeout': 300,
    'eee_enabled': False,
    'egress_rate_limit_kbps_enabled': False,
    'flow_control_enabled': True,
    'isolation': False,
    'link_debounce_auto': True,
    'lldpmed_enabled': True,
    'lldpmed_notify_enabled': False,
    'multicast_router_mode': 'NONE',
    'op_mode': 'switch',
    'poe_mode': 'auto',
    'port_keepalive_enabled': False,
    'port_security_enabled': False,
    'port_security_mac_address': [],
    'setting_preference': 'manual',
    'stormctrl_bcast_enabled': False,
    'stormctrl_mcast_enabled': False,
    'stormctrl_ucast_enabled': False,
    'stp_bpdu_guard_enabled': False,
    'stp_edge_state': 'disabled',
    'stp_port_mode': True,
    'stp_uplink': False,
}


def network_vlan(network: dict[str, Any]) -> int:
    """A network's VLAN id; the untagged default network reads as 1."""
    if network.get('vlan_enabled') and isinstance(network.get('vlan'), int):
        return int(network['vlan'])
    return 1


def summarise_profile(
    profile: dict[str, Any],
    networks_by_id: dict[str, dict[str, Any]],
    ports_using: int,
) -> dict[str, Any]:
    """Reduce one ``rest/portconf`` record to the keys an operator picks a profile by.

    ``tagged`` is ``'all'`` for a forward-all trunk, a sorted VLAN id list otherwise;
    ``standard_name`` is what the naming standard would call it, or None when it is not
    a trunk shape this package models.
    """
    native = networks_by_id.get(str(profile.get('native_networkconf_id') or ''))
    native_summary = (
        {'name': native.get('name', ''), 'vlan': network_vlan(native)} if native else None
    )
    forward = str(profile.get('forward') or '')
    mgmt = str(profile.get('tagged_vlan_mgmt') or '')
    tagged: Any
    if forward == 'all' and mgmt != 'block_all':
        tagged = 'all'
    elif mgmt == 'block_all':
        tagged = []
    else:
        tagged = sorted(
            network_vlan(networks_by_id[nid])
            for nid in cast(list[str], profile.get('tagged_networkconf_ids') or [])
            if nid in networks_by_id
        )
    standard = None
    if native_summary is not None and tagged != 'all':
        tagged_pairs = [
            (networks_by_id[nid].get('name', ''), network_vlan(networks_by_id[nid]))
            for nid in cast(list[str], profile.get('tagged_networkconf_ids') or [])
            if nid in networks_by_id and mgmt != 'block_all'
        ]
        try:
            standard = trunk_profile_name(
                (native_summary['name'], native_summary['vlan']), tagged_pairs
            )
        except ValueError:
            standard = None
    return {
        'id': profile.get('_id'),
        'name': profile.get('name', ''),
        'forward': forward,
        'native': native_summary,
        'tagged': tagged,
        'is_trunk': is_trunk_profile(profile),
        'speed': profile.get('speed'),
        'autoneg': profile.get('autoneg'),
        'poe_mode': profile.get('poe_mode'),
        'ports_using': ports_using,
        'standard_name': standard,
    }


def profile_usage(devices: list[dict[str, Any]]) -> dict[str, int]:
    """How many port overrides point at each profile id, across every device."""
    usage: dict[str, int] = {}
    for device in devices:
        for override in cast(list[dict[str, Any]], device.get('port_overrides') or []):
            pid = override.get('portconf_id')
            if pid:
                usage[pid] = usage.get(pid, 0) + 1
    return usage


async def list_port_profiles() -> list[dict[str, Any]]:
    """Every port profile on the site, summarised. Read-only."""
    async with UniFiClient() as client:
        profiles = cast(list[dict[str, Any]], await client.get(client.build_path('rest/portconf')))
        networks = cast(list[dict[str, Any]], await client.get_networks())
        devices = await client.get_devices()
    by_id = {str(n['_id']): n for n in networks if n.get('_id')}
    usage = profile_usage(devices)
    return sorted(
        (summarise_profile(p, by_id, usage.get(str(p.get('_id')), 0)) for p in profiles),
        key=lambda s: s['name'].lower(),
    )


def trunk_profile_payload(
    name: str, native_network_id: str, tagged_network_ids: list[str]
) -> dict[str, Any]:
    """A ``POST rest/portconf`` body for a trunk with an explicit tagged set.

    ``forward: customize`` with ``tagged_vlan_mgmt: custom`` is the controller's "allow
    these tagged VLANs" mode; ``all``/``auto`` would carry every VLAN, which this package
    never creates.
    """
    payload = dict(TRUNK_PROFILE_DEFAULTS)
    payload.update(
        {
            'name': name,
            'forward': 'customize',
            'native_networkconf_id': native_network_id,
            'tagged_networkconf_ids': sorted(set(tagged_network_ids)),
            'tagged_vlan_mgmt': 'custom',
        }
    )
    return payload


def find_profile(
    profiles: list[dict[str, Any]], *, profile_id: str | None = None, name: str | None = None
) -> dict[str, Any] | None:
    """Return the profile with ``profile_id`` or (case-insensitively) ``name``, else None."""
    for profile in profiles:
        if profile_id is not None and profile.get('_id') == profile_id:
            return profile
        if name is not None and str(profile.get('name', '')).lower() == name.lower():
            return profile
    return None
