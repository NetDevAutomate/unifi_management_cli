"""``plan_port_change``: read the controller, write a reviewable plan, change nothing.

This is the read half of the only write path the MCP server has. It resolves the switch
and port, decides which profile the port should end up on (an existing id, or one to
create with the standard name), computes the whole ``port_overrides`` array after the
change with :func:`merge_port_override`, records the hold status, and saves the plan.
Nothing here touches ``POST``/``PUT``; it runs behind the read-only guard when borrowed
from the MCP server's shared client, and the tests assert only ``GET`` was sent.
"""

from __future__ import annotations

from typing import Any, cast
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.core.utils.overrides import normalise_mac
from unifi_mapper.ports.held import HeldPorts
from unifi_mapper.ports.naming import canonical_vlan_name, trunk_profile_name
from unifi_mapper.ports.overrides import fingerprint, merge_port_override, overrides_diff
from unifi_mapper.ports.plan import (
    NEW_PROFILE_PLACEHOLDER,
    NetworkRef,
    PortChangePlan,
    PortPlanStore,
    ProfileSpec,
    TrunkContent,
)
from unifi_mapper.ports.profiles import (
    find_profile,
    link_label,
    link_settings,
    network_vlan,
    pinned_speed,
    profile_content,
    trunk_profile_payload,
)


PORT_NOT_FOUND = 'PORT_NOT_FOUND'
PROFILE_NOT_FOUND = 'PROFILE_NOT_FOUND'
NETWORK_NOT_FOUND = 'NETWORK_NOT_FOUND'

#: ``purpose`` values of networks a switch port can carry natively or tagged. VPN servers
#: (``remote-user-vpn``, ``site-vpn``) and WANs have no VLAN of their own.
SWITCHED_PURPOSES = frozenset({'corporate', 'vlan-only', 'guest'})
INVALID_PARAMETERS = 'INVALID_PARAMETERS'


def resolve_switch(devices: list[dict[str, Any]], switch: str) -> dict[str, Any]:
    """Find a switch by name (case-insensitive substring), MAC, IP or ``_id``."""
    needle = switch.strip().lower()
    needle_mac = normalise_mac(switch)
    switches = [d for d in devices if d.get('port_table')]
    for d in switches:
        if d.get('_id') == switch or d.get('ip') == switch:
            return d
        if needle_mac and normalise_mac(str(d.get('mac', ''))) == needle_mac:
            return d
    exact = [d for d in switches if str(d.get('name', '')).lower() == needle]
    if len(exact) == 1:
        return exact[0]
    partial = [d for d in switches if needle in str(d.get('name', '')).lower()]
    if len(partial) == 1:
        return partial[0]
    raise ToolError(
        f'No switch matches {switch!r}'
        if not partial
        else f'{switch!r} matches {len(partial)} switches',
        ErrorCodes.DEVICE_NOT_FOUND,
        suggestion='Use get_device_inventory or find_device to get the exact name or MAC.',
    )


def resolve_network(networks: list[dict[str, Any]], ref: str) -> dict[str, Any]:
    """Find a network by VLAN id, exact name, canonical name or ``_id``."""
    text = ref.strip()
    for n in networks:
        if n.get('_id') == text:
            return n
    if text.isdigit():
        vid = int(text)
        # Only networks a switch port can carry. VPN servers and WANs have no VLAN and would
        # otherwise all read as VLAN 1 beside the untagged default network (found live).
        matches = [
            n for n in networks if network_vlan(n) == vid and n.get('purpose') in SWITCHED_PURPOSES
        ]
        if len(matches) == 1:
            return matches[0]
    lowered = text.lower()
    for n in networks:
        if str(n.get('name', '')).lower() == lowered:
            return n
    try:
        canon = canonical_vlan_name(text)
    except ValueError:
        canon = None
    if canon:
        matches = [n for n in networks if _safe_canonical(str(n.get('name', ''))) == canon]
        if len(matches) == 1:
            return matches[0]
    raise ToolError(
        f'No network matches {ref!r}',
        NETWORK_NOT_FOUND,
        suggestion='Use get_networks for the names and VLAN ids.',
    )


def _safe_canonical(name: str) -> str | None:
    try:
        return canonical_vlan_name(name)
    except ValueError:
        return None


def current_profile(
    device: dict[str, Any], port: int, profiles: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The profile ``port`` runs today: its override's ``portconf_id``, else the port table's.

    A port without an override runs the profile the controller reports in ``port_table``
    (the device default). None when neither names a profile that exists.
    """
    override = next(
        (
            e
            for e in cast(list[dict[str, Any]], device.get('port_overrides') or [])
            if e.get('port_idx') == port
        ),
        {},
    )
    table = next(
        (
            e
            for e in cast(list[dict[str, Any]], device.get('port_table') or [])
            if e.get('port_idx') == port
        ),
        {},
    )
    for source in (override, table):
        pid = source.get('portconf_id')
        if pid:
            found = find_profile(profiles, profile_id=str(pid))
            if found is not None:
                return found
    return None


async def plan_port_change(
    switch: str,
    port: int,
    *,
    profile_id: str | None = None,
    native_network: str | None = None,
    tagged_networks: list[str] | None = None,
    allow_held: bool = False,
    store: PortPlanStore | None = None,
    held: HeldPorts | None = None,
) -> dict[str, Any]:
    """Plan moving ``port`` on ``switch`` to a profile. Reads only; writes a plan file.

    Give either ``profile_id`` (an existing profile) or ``native_network`` plus
    ``tagged_networks`` (names, VLAN ids or network ids). With the latter, an existing
    profile whose name is the standard ``trunk-<native>-n<vid>-t<vids>[-<speed>]`` is
    reused; otherwise the plan carries the payload to create one. The created profile keeps
    the link settings of the profile the port runs today (a pinned speed, the PoE mode;
    :func:`~unifi_mapper.ports.profiles.link_settings`), and a pinned speed is part of the
    name, so a 2.5 Gbps-pinned trunk and an autoneg trunk with the same VLANs coexist.

    Returns:
        A summary dict: ``plan_id``, ``path``, the switch and port, ``profile_name``,
        ``creates_profile``, ``carries`` (what the profile carries, as text), ``held``,
        ``noop``, ``diff`` (changed ports only), ``changes`` (the diff with profile names in
        place of ids), ``profile_names``, ``rollback_profile_id`` and ``cli_apply``.
    """
    if profile_id is None and not (native_network and tagged_networks is not None):
        raise ToolError(
            'Give profile_id, or native_network with tagged_networks',
            INVALID_PARAMETERS,
            suggestion='list_port_profiles shows the ids; get_networks the network names.',
        )
    store = store or PortPlanStore()
    held = held or HeldPorts.from_env()

    async with UniFiClient() as client:
        devices = await client.get_devices()
        profiles = cast(list[dict[str, Any]], await client.get(client.build_path('rest/portconf')))
        networks = cast(list[dict[str, Any]], await client.get_networks())

    device = resolve_switch(devices, switch)
    ports = {int(p['port_idx']) for p in device.get('port_table', []) if 'port_idx' in p}
    if port not in ports:
        raise ToolError(
            f'{device.get("name")} has no port {port} (ports {min(ports)}-{max(ports)})',
            PORT_NOT_FOUND,
        )

    networks_by_id = {str(n['_id']): n for n in networks if n.get('_id')}
    notes: list[str] = []
    carries: TrunkContent
    if profile_id is not None:
        profile = find_profile(profiles, profile_id=profile_id)
        if profile is None:
            raise ToolError(
                f'No port profile with id {profile_id!r}',
                PROFILE_NOT_FOUND,
                suggestion='list_port_profiles shows every profile id.',
            )
        spec = ProfileSpec(existing_id=profile_id)
        profile_name = str(profile.get('name', ''))
        target_id = profile_id
        carries = profile_content(profile, networks_by_id)
    else:
        assert native_network is not None and tagged_networks is not None
        native = resolve_network(networks, native_network)
        tagged = [resolve_network(networks, ref) for ref in tagged_networks]
        if any(t['_id'] == native['_id'] for t in tagged):
            raise ToolError(
                f'{native.get("name")} is the native network; it cannot also be tagged',
                INVALID_PARAMETERS,
            )
        running = current_profile(device, port, profiles)
        link = link_settings(running)
        profile_name = trunk_profile_name(
            (str(native.get('name', '')), network_vlan(native)),
            [(str(t.get('name', '')), network_vlan(t)) for t in tagged],
            speed=pinned_speed(running),
        )
        existing = find_profile(profiles, name=profile_name)
        if existing is not None:
            spec = ProfileSpec(existing_id=str(existing['_id']))
            target_id = str(existing['_id'])
            carries = profile_content(existing, networks_by_id)
            notes.append(f'reusing existing profile {profile_name!r} ({carries.link})')
        else:
            carries = TrunkContent(
                native=NetworkRef(name=str(native.get('name', '')), vlan=network_vlan(native)),
                tagged=[
                    NetworkRef(name=str(t.get('name', '')), vlan=network_vlan(t))
                    for t in sorted(tagged, key=network_vlan)
                ],
                link=link_label(link),
            )
            payload = trunk_profile_payload(
                profile_name, str(native['_id']), [str(t['_id']) for t in tagged], link=link
            )
            spec = ProfileSpec(create=payload)
            target_id = NEW_PROFILE_PLACEHOLDER
            notes.append(
                f'profile {profile_name!r} will be created at apply time: {carries.describe()}'
            )

    before = cast(list[dict[str, Any]], device.get('port_overrides') or [])
    after = merge_port_override(before, port, {'portconf_id': target_id})
    mac = str(device.get('mac', ''))
    name = str(device.get('name', ''))
    is_held = held.is_held(mac=mac, name=name, port=port)
    if is_held:
        notes.append(
            f'port {port} on {name} is held (UNIFI_HELD_PORTS); apply needs allow_held=true'
        )

    # Every profile id the diff shows, resolved now so the confirmation (MCP elicitation or
    # the terminal prompt) can name profiles without another read.
    diff_ids = {
        str(side.get('portconf_id'))
        for entry in overrides_diff(before, after)
        for side in (entry['before'], entry['after'])
        if side.get('portconf_id')
    }
    profile_names = {
        pid: str(found.get('name', ''))
        for pid in diff_ids
        if (found := find_profile(profiles, profile_id=pid)) is not None
    }
    if target_id == NEW_PROFILE_PLACEHOLDER:
        profile_names[NEW_PROFILE_PLACEHOLDER] = profile_name

    plan = PortChangePlan(
        switch_mac=mac,
        switch_id=str(device.get('_id', '')),
        switch_name=name,
        port_idx=port,
        before_overrides=before,
        after_overrides=after,
        baseline_fingerprint=fingerprint(before),
        profile=spec,
        profile_name=profile_name,
        profile_names=profile_names,
        carries=carries,
        held=is_held,
        allow_held=allow_held,
        notes=notes,
    )
    path = store.save(plan)
    diff = plan.diff()
    before_entry = next((e for e in before if e.get('port_idx') == port), {})
    return {
        'plan_id': plan.id,
        'path': str(path),
        'switch': {'name': name, 'mac': mac, 'id': plan.switch_id},
        'port': port,
        'profile_name': profile_name,
        'creates_profile': spec.creates,
        'carries': carries.describe(),
        'held': is_held,
        'allow_held': allow_held,
        'noop': not diff,
        'diff': diff,
        'changes': plan.describe_diff(),
        'profile_names': profile_names,
        'rollback_profile_id': before_entry.get('portconf_id'),
        'notes': notes,
        'cli_apply': plan.cli_apply_command(),
    }
