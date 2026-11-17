"""What pins the source network: a pure reading of one snapshot.

Owns :func:`build_inventory` and the small port and reference helpers the planner and the
checks share. Every object that names the source network's ``_id`` is an :class:`Item` with a
stable ``key``:

* port profiles whose native or voice network is the source, or that tag or exclude it
  (built-in profiles are listed and tagged ``built-in``: the controller does not let them be
  edited, and the ports that inherit them are the next item);
* per-port overrides that set the source as native or voice network, or tag or exclude it;
* ports with no profile of their own: no ``portconf_id`` in the override and the port table
  naming the built-in ``All`` profile (or nothing), so they follow the default network.
  Uplinks and ports facing another UniFi device are included and tagged;
* WLANs, settings (every key walked), fixed-IP users (bound by ``network_id``, or by an
  address in the source subnet when the entry names no network), clients pinned to the source
  by a network override, and firewall policies naming the source;
* devices that manage on the source (``mgmt_network_id``, or inferred from the address when
  the controller does not say), and the clients on it.
"""

from __future__ import annotations

import ipaddress
from pydantic import BaseModel, Field
from typing import Any, cast
from unifi_mapper.analysis import link_settings
from unifi_mapper.migrate.snapshot import Snapshot
from unifi_mapper.migrate.spec import find_source


#: Network references a profile or override holds as one id.
SCALAR_NETWORK_FIELDS = ('native_networkconf_id', 'voice_networkconf_id')
#: Network references held as a list: tagged (carried) and excluded (not carried).
LIST_NETWORK_FIELDS = ('tagged_networkconf_ids', 'excluded_networkconf_ids')
NETWORK_FIELDS = SCALAR_NETWORK_FIELDS + LIST_NETWORK_FIELDS
FIELD_TAGS = {
    'native_networkconf_id': 'native',
    'voice_networkconf_id': 'voice',
    'tagged_networkconf_ids': 'tagged',
    'excluded_networkconf_ids': 'excluded',
}
#: ``attr_hidden_id`` of the profile a port without one runs.
INHERITED_PROFILE_HIDDEN_ID = 'All'
GATEWAY_TYPES = frozenset({'ugw', 'udm', 'uxg'})

Path = tuple[str | int, ...]


class Item(BaseModel):
    """One object that names the source network."""

    key: str
    kind: str
    label: str
    object_id: str | None = None
    fields: list[str] = Field(default_factory=list, description='where the source is named')
    tags: list[str] = Field(default_factory=list)
    detail: dict[str, Any] = Field(default_factory=dict)


class Inventory(BaseModel):
    """Everything that pins the source network, by kind."""

    source_id: str
    source_name: str
    source_subnet: str | None = None
    profiles: list[Item] = Field(default_factory=list)
    overrides: list[Item] = Field(default_factory=list)
    unprofiled_ports: list[Item] = Field(default_factory=list)
    wlans: list[Item] = Field(default_factory=list)
    settings: list[Item] = Field(default_factory=list)
    fixed_ips: list[Item] = Field(default_factory=list)
    client_overrides: list[Item] = Field(default_factory=list)
    firewall_policies: list[Item] = Field(default_factory=list)
    managed_devices: list[Item] = Field(default_factory=list)
    clients: list[Item] = Field(default_factory=list)

    def counts(self) -> dict[str, int]:
        """How many of each kind (profiles split into editable and built-in)."""
        editable = [p for p in self.profiles if 'built-in' not in p.tags]
        return {
            'profiles': len(editable),
            'profiles_in_use': sum(1 for p in editable if p.detail.get('ports_using', 0) > 0),
            'built_in_profiles': len(self.profiles) - len(editable),
            'overrides': len(self.overrides),
            'unprofiled_ports': len(self.unprofiled_ports),
            'wlans': len(self.wlans),
            'settings': len(self.settings),
            'fixed_ips': len(self.fixed_ips),
            'fixed_ips_by_id': sum(1 for i in self.fixed_ips if 'by-network-id' in i.tags),
            'client_overrides': len(self.client_overrides),
            'firewall_policies': len(self.firewall_policies),
            'managed_devices': len(self.managed_devices),
            'clients': len(self.clients),
        }

    def items(self) -> list[Item]:
        """Every item, in the order of the fields above."""
        return [
            *self.profiles,
            *self.overrides,
            *self.unprofiled_ports,
            *self.wlans,
            *self.settings,
            *self.fixed_ips,
            *self.client_overrides,
            *self.firewall_policies,
            *self.managed_devices,
            *self.clients,
        ]


# -- helpers the planner and the checks share --------------------------------------------------


def references(value: Any, needle: str, path: Path = ()) -> list[Path]:
    """Every path under ``value`` where ``needle`` is a string value, a list member or a key."""
    found: list[Path] = []
    if isinstance(value, dict):
        for key, item in cast(dict[Any, Any], value).items():
            if key == needle:
                found.append((*path, key))
            found.extend(references(item, needle, (*path, key)))
    elif isinstance(value, list):
        for index, item in enumerate(cast(list[Any], value)):
            found.extend(references(item, needle, (*path, index)))
    elif value == needle:
        found.append(path)
    return found


def network_fields(obj: dict[str, Any], network_id: str) -> list[str]:
    """Which of :data:`NETWORK_FIELDS` name ``network_id`` in a profile or override."""
    named: list[str] = []
    for key in SCALAR_NETWORK_FIELDS:
        if obj.get(key) == network_id:
            named.append(key)
    for key in LIST_NETWORK_FIELDS:
        if network_id in (obj.get(key) or []):
            named.append(key)
    return named


def built_in(profile: dict[str, Any]) -> bool:
    """A controller-owned profile (``All``, ``Disabled``): not editable or deletable."""
    return bool(profile.get('attr_hidden_id') or profile.get('attr_no_delete'))


def inherited_profile_ids(profiles: list[dict[str, Any]]) -> set[str]:
    """Ids of the profile a port with no profile runs (the built-in ``All``)."""
    return {
        str(p['_id'])
        for p in profiles
        if p.get('attr_hidden_id') == INHERITED_PROFILE_HIDDEN_ID and p.get('_id')
    }


def port_override(device: dict[str, Any], port_idx: Any) -> dict[str, Any] | None:
    """The ``port_overrides`` entry for ``port_idx``, or None."""
    for entry in cast(list[dict[str, Any]], device.get('port_overrides') or []):
        if entry.get('port_idx') == port_idx:
            return entry
    return None


def effective_profile_id(device: dict[str, Any], port: dict[str, Any]) -> str | None:
    """The override's ``portconf_id``, else the port table's (the one precedence rule)."""
    return link_settings.effective_profile_id(device, port, port.get('port_idx'))[0]


def is_unprofiled(device: dict[str, Any], port: dict[str, Any], inherited: set[str]) -> bool:
    """Follows the default network: no profile, and no native network set inline.

    No ``portconf_id`` in the override, the port table naming the built-in ``All`` profile
    or nothing, and no ``native_networkconf_id`` in the override (a port configured inline,
    as Network 9 and later write it, is an override item instead: it names its network).
    """
    override = port_override(device, port.get('port_idx')) or {}
    if override.get('native_networkconf_id'):
        return False
    profile_id, source = link_settings.effective_profile_id(device, port, port.get('port_idx'))
    return profile_id is None or (source == 'port_table' and profile_id in inherited)


def ports(device: dict[str, Any]) -> list[dict[str, Any]]:
    """The port table rows that have a ``port_idx``."""
    return [
        p
        for p in cast(list[dict[str, Any]], device.get('port_table') or [])
        if isinstance(p.get('port_idx'), int)
    ]


def profile_usage(devices: list[dict[str, Any]]) -> dict[str, int]:
    """Ports per effective profile id, across every device."""
    usage: dict[str, int] = {}
    for device in devices:
        for port in ports(device):
            pid = effective_profile_id(device, port)
            if pid:
                usage[pid] = usage.get(pid, 0) + 1
    return usage


def _in_subnet(address: Any, subnet: str | None) -> bool:
    try:
        return subnet is not None and ipaddress.IPv4Address(str(address)) in (
            ipaddress.IPv4Interface(subnet).network
        )
    except ValueError:
        return False


def port_tags(device: dict[str, Any], port: dict[str, Any], device_macs: set[str]) -> list[str]:
    """``uplink``, ``faces-unifi-device``, then ``up`` or ``down``."""
    tags: list[str] = []
    uplink = cast(dict[str, Any], device.get('uplink') or {})
    if port.get('is_uplink') or uplink.get('port_idx') == port.get('port_idx'):
        tags.append('uplink')
    peer = str(cast(dict[str, Any], port.get('last_connection') or {}).get('mac') or '').lower()
    lldp = {
        str(e.get('chassis_id') or '').lower()
        for e in cast(list[dict[str, Any]], device.get('lldp_table') or [])
        if e.get('local_port_idx') == port.get('port_idx')
    }
    if (peer and peer in device_macs) or (lldp & device_macs):
        tags.append('faces-unifi-device')
    tags.append('up' if port.get('up') else 'down')
    return tags


def clients_on_port(
    clients: list[dict[str, Any]], device: dict[str, Any], port_idx: int
) -> list[str]:
    """Names (hostname, else MAC) of the clients the controller places on one switch port."""
    mac = str(device.get('mac') or '').lower()
    return [
        str(c.get('hostname') or c.get('name') or c.get('mac'))
        for c in clients
        if str(c.get('sw_mac') or '').lower() == mac and c.get('sw_port') == port_idx
    ]


# -- the inventory ---------------------------------------------------------------------------


def build_inventory(snapshot: Snapshot, source_id: str | None = None) -> Inventory:
    """Everything in ``snapshot`` that names the source network. Pure.

    Raises:
        SpecError: the source network cannot be found.
    """
    source = find_source(snapshot.networkconf, source_id)
    sid = str(source['_id'])
    subnet = str(source['ip_subnet']) if source.get('ip_subnet') else None
    inventory = Inventory(source_id=sid, source_name=str(source.get('name') or ''))
    inventory.source_subnet = subnet
    devices = snapshot.device
    device_macs = {str(d.get('mac') or '').lower() for d in devices if d.get('mac')}
    usage = profile_usage(devices)

    for profile in snapshot.portconf:
        named = network_fields(profile, sid)
        if not named:
            continue
        pid = str(profile.get('_id'))
        tags = [FIELD_TAGS[f] for f in named]
        if built_in(profile):
            tags.append('built-in')
        if usage.get(pid, 0) == 0:
            tags.append('unused')
        inventory.profiles.append(
            Item(
                key=f'profile:{pid}',
                kind='profile',
                label=str(profile.get('name') or pid),
                object_id=pid,
                fields=named,
                tags=tags,
                detail={'ports_using': usage.get(pid, 0), 'forward': profile.get('forward')},
            )
        )

    inherited = inherited_profile_ids(snapshot.portconf)
    for device in devices:
        mac = str(device.get('mac') or '')
        name = str(device.get('name') or mac)
        for entry in cast(list[dict[str, Any]], device.get('port_overrides') or []):
            named = network_fields(entry, sid)
            if named:
                idx = entry.get('port_idx')
                inventory.overrides.append(
                    Item(
                        key=f'override:{mac}:{idx}',
                        kind='override',
                        label=f'{name} port {idx}',
                        object_id=str(device.get('_id')),
                        fields=named,
                        detail={'switch': name, 'switch_mac': mac, 'port_idx': idx},
                    )
                )
        for port in ports(device):
            if not is_unprofiled(device, port, inherited):
                continue
            idx = int(port['port_idx'])
            inventory.unprofiled_ports.append(
                Item(
                    key=f'port:{mac}:{idx}',
                    kind='unprofiled-port',
                    label=f'{name} port {idx}',
                    object_id=str(device.get('_id')),
                    tags=port_tags(device, port, device_macs - {mac.lower()}),
                    detail={
                        'switch': name,
                        'switch_mac': mac,
                        'port_idx': idx,
                        'port_name': port.get('name'),
                        'clients': clients_on_port(snapshot.sta, device, idx),
                        'inherited_profile_id': effective_profile_id(device, port),
                    },
                )
            )
        managed_by = None
        if device.get('mgmt_network_id') == sid:
            managed_by = 'mgmt_network_id'
        elif (
            not device.get('mgmt_network_id')
            and str(device.get('type') or '') not in GATEWAY_TYPES
            and _in_subnet(device.get('ip'), subnet)
        ):
            managed_by = 'inferred from its address'
        if managed_by:
            inventory.managed_devices.append(
                Item(
                    key=f'device:{mac}',
                    kind='device',
                    label=name,
                    object_id=str(device.get('_id')),
                    tags=[managed_by],
                    detail={'ip': device.get('ip'), 'type': device.get('type')},
                )
            )

    for wlan in snapshot.wlanconf:
        if wlan.get('networkconf_id') == sid:
            inventory.wlans.append(
                Item(
                    key=f'wlan:{wlan.get("_id")}',
                    kind='wlan',
                    label=str(wlan.get('name') or wlan.get('_id')),
                    object_id=str(wlan.get('_id')),
                    fields=['networkconf_id'],
                )
            )
    for setting in snapshot.setting:
        paths = references(setting, sid)
        if paths:
            inventory.settings.append(
                Item(
                    key=f'setting:{setting.get("key")}',
                    kind='setting',
                    label=str(setting.get('key')),
                    object_id=str(setting.get('_id')),
                    fields=sorted({str(p[0]) for p in paths}),
                    detail={'paths': ['.'.join(str(part) for part in p) for p in paths]},
                )
            )
    for user in snapshot.user:
        if user.get('virtual_network_override_enabled') and (
            user.get('virtual_network_override_id') == sid
        ):
            inventory.client_overrides.append(
                Item(
                    key=f'client-override:{user.get("_id")}',
                    kind='client-override',
                    label=str(user.get('name') or user.get('hostname') or user.get('mac')),
                    object_id=str(user.get('_id')),
                    fields=['virtual_network_override_id'],
                    detail={'mac': user.get('mac')},
                )
            )
        if not user.get('use_fixedip'):
            continue
        # Bound by id, or (no network_id, as Network 11 writes most entries) by address: the
        # latter follows the subnet to the target at the cutover and needs no write.
        bound = 'network_id' if user.get('network_id') == sid else None
        if (
            bound is None
            and not user.get('network_id')
            and _in_subnet(user.get('fixed_ip'), subnet)
        ):
            bound = 'subnet'
        if bound:
            inventory.fixed_ips.append(
                Item(
                    key=f'user:{user.get("_id")}',
                    kind='fixed-ip',
                    label=str(user.get('name') or user.get('hostname') or user.get('mac')),
                    object_id=str(user.get('_id')),
                    fields=['network_id'] if bound == 'network_id' else [],
                    tags=[f'by-{bound.replace("_", "-")}'],
                    detail={'mac': user.get('mac'), 'fixed_ip': user.get('fixed_ip')},
                )
            )
    for policy in snapshot.firewall_policies or []:
        paths = references(policy, sid)
        if paths:
            inventory.firewall_policies.append(
                Item(
                    key=f'firewall-policy:{policy.get("_id")}',
                    kind='firewall-policy',
                    label=str(policy.get('name') or policy.get('_id')),
                    object_id=str(policy.get('_id')),
                    detail={'paths': ['.'.join(str(part) for part in p) for p in paths]},
                )
            )
    for client in snapshot.sta:
        if client.get('network_id') == sid:
            inventory.clients.append(
                Item(
                    key=f'client:{client.get("mac")}',
                    kind='client',
                    label=str(client.get('hostname') or client.get('name') or client.get('mac')),
                    detail={
                        'mac': client.get('mac'),
                        'ip': client.get('ip'),
                        'wired': client.get('is_wired'),
                    },
                )
            )
    return inventory
