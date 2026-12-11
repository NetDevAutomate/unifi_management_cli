"""The migration's inputs: which network moves, onto which VLAN, through which subnets.

Owns :class:`MigrationSpec` (what the operator asks for, every field defaulted) and
:func:`resolve_spec`, which binds it to the controller's networks and refuses anything that
would make the cutover fail half-way: a VLAN id or name already in use, a temporary or
parking subnet that overlaps a network, a final subnet that is not the source's. Two
networks cannot share a subnet, so the order the planner uses (create the target on a
temporary subnet, park the source, promote the target) is only safe if these hold.

Default subnets are derived, never site literals: the temporary subnet is
``10.<vid>.0.254/24`` and the parking subnet is the source's address with its third octet set
to 254 (the source's prefix kept).
"""

from __future__ import annotations

import ipaddress
from pydantic import BaseModel, ConfigDict, Field
from typing import Any


#: ``attr_hidden_id`` of the built-in default network (undeletable, takes no VLAN id).
DEFAULT_NETWORK_HIDDEN_ID = 'LAN'
PARKING_OCTET = 254


class SpecError(ValueError):
    """The spec cannot be bound to this site; ``problems`` says why, one line each."""

    def __init__(self, problems: list[str]) -> None:
        """Keep every problem, so the operator fixes them in one pass."""
        super().__init__('; '.join(problems))
        self.problems = problems


class MigrationSpec(BaseModel):
    """What the operator asks for. ``None`` fields are derived from the site."""

    model_config = ConfigDict(frozen=True)

    source_id: str | None = Field(
        default=None, description="network to move; None: the one with attr_hidden_id 'LAN'"
    )
    target_name: str = 'Home'
    target_vid: int = Field(default=125, ge=2, le=4094)
    final_subnet: str | None = Field(default=None, description="None: the source's ip_subnet")
    temp_subnet: str | None = Field(default=None, description='None: 10.<vid>.0.254/24')
    parking_subnet: str | None = Field(
        default=None, description="None: the source's subnet with its third octet set to 254"
    )
    stub_name: str = 'Default-stub'


class ResolvedSpec(BaseModel):
    """A spec bound to one site: every field known and checked."""

    model_config = ConfigDict(frozen=True)

    source_id: str
    source_name: str
    target_name: str
    target_vid: int
    final_subnet: str
    temp_subnet: str
    parking_subnet: str
    stub_name: str


def default_temp_subnet(vid: int) -> str | None:
    """``10.<vid>.0.254/24`` for a VID that fits an octet; None otherwise."""
    if not 0 < vid <= 255:
        return None
    return f'10.{vid}.0.254/24'


def default_parking_subnet(source_subnet: str) -> str | None:
    """The source's address with its third octet set to 254; None when it already is 254."""
    try:
        iface = ipaddress.IPv4Interface(source_subnet)
    except ValueError:
        return None
    octets = str(iface.ip).split('.')
    if int(octets[2]) == PARKING_OCTET:
        return None
    octets[2] = str(PARKING_OCTET)
    return f'{".".join(octets)}/{iface.network.prefixlen}'


def parse_subnet(value: str) -> ipaddress.IPv4Interface:
    """``'gateway/prefix'`` as the controller writes ``ip_subnet``.

    Raises:
        ValueError: not an IPv4 address with a prefix.
    """
    if '/' not in str(value):
        raise ValueError(f'{value!r} is not an address/prefix')
    try:
        return ipaddress.IPv4Interface(str(value))
    except ValueError:
        raise ValueError(f'{value!r} is not an address/prefix') from None


def rebase(address: str, old_subnet: str, new_subnet: str) -> str:
    """Move ``address`` from ``old_subnet`` into ``new_subnet``, keeping its host offset.

    Raises:
        ValueError: the offset does not fit a usable host of ``new_subnet``.
    """
    old, new = parse_subnet(old_subnet).network, parse_subnet(new_subnet).network
    offset = int(ipaddress.IPv4Address(address)) - int(old.network_address)
    moved = ipaddress.IPv4Address(int(new.network_address) + offset)
    if offset <= 0 or moved >= new.broadcast_address:
        raise ValueError(f'{address} is outside the usable hosts of {new} once rebased')
    return str(moved)


def network_vid(network: dict[str, Any]) -> int | None:
    """The VLAN id a network is tagged with, or None (untagged, VPN, WAN)."""
    if network.get('vlan_enabled') and isinstance(network.get('vlan'), int):
        return int(network['vlan'])
    return None


def find_source(networks: list[dict[str, Any]], source_id: str | None) -> dict[str, Any]:
    """The network to move: ``source_id``, else the one built-in default network.

    Raises:
        SpecError: no such network, or not exactly one default.
    """
    if source_id is not None:
        for network in networks:
            if network.get('_id') == source_id:
                return network
        raise SpecError([f'no network with id {source_id!r}'])
    defaults = [n for n in networks if n.get('attr_hidden_id') == DEFAULT_NETWORK_HIDDEN_ID]
    if len(defaults) != 1:
        raise SpecError(
            [f"{len(defaults)} networks have attr_hidden_id 'LAN'; give --source NETWORK_ID"]
            if defaults
            else ["no network has attr_hidden_id 'LAN'; give --source NETWORK_ID"]
        )
    return defaults[0]


def resolve_spec(spec: MigrationSpec, networks: list[dict[str, Any]]) -> ResolvedSpec:
    """Bind ``spec`` to ``networks`` and check it. Pure.

    Raises:
        SpecError: every problem found, not only the first.
    """
    source = find_source(networks, spec.source_id)
    source_id = str(source['_id'])
    problems: list[str] = []
    source_subnet = source.get('ip_subnet')
    if not source_subnet:
        raise SpecError([f'source {source.get("name")!r} has no ip_subnet'])
    final = spec.final_subnet or str(source_subnet)
    temp = spec.temp_subnet or default_temp_subnet(spec.target_vid)
    parking = spec.parking_subnet or default_parking_subnet(str(source_subnet))
    if temp is None:
        problems.append(f'VLAN {spec.target_vid} has no default temp subnet: give --temp-subnet')
    if parking is None:
        problems.append('the source subnet has no default parking subnet: give --parking-subnet')

    others = [n for n in networks if n.get('_id') != source_id]
    for network in others:
        if network_vid(network) == spec.target_vid:
            problems.append(f'VLAN {spec.target_vid} is used by {network.get("name")}')
        name = str(network.get('name') or '').strip().lower()
        if name and name == spec.target_name.strip().lower():
            problems.append(f'{spec.target_name!r} is already a network name')
        if name and name == spec.stub_name.strip().lower():
            problems.append(f'stub name {spec.stub_name!r} is already a network name')
    if spec.target_name.strip().lower() == spec.stub_name.strip().lower():
        problems.append('the target and stub names are the same')

    try:
        if parse_subnet(final) != parse_subnet(str(source_subnet)):
            problems.append(f'final subnet {final} is not the source subnet {source_subnet}')
    except ValueError as exc:
        problems.append(f'final subnet: {exc}')

    parsed: dict[str, ipaddress.IPv4Interface] = {}
    for label, value in (('temp', temp), ('parking', parking)):
        if value is None:
            continue
        try:
            parsed[label] = parse_subnet(value)
        except ValueError as exc:
            problems.append(f'{label} subnet: {exc}')
            continue
        for network in networks:
            theirs = network.get('ip_subnet')
            try:
                other = parse_subnet(str(theirs)) if theirs else None
            except ValueError:
                other = None
            if other is not None and parsed[label].network.overlaps(other.network):
                problems.append(
                    f'{label} subnet {value} overlaps {network.get("name")} ({theirs})'
                )
        for key in ('dhcpd_start', 'dhcpd_stop'):
            if source.get(key):
                try:
                    rebase(str(source[key]), str(source_subnet), value)
                except ValueError as exc:
                    problems.append(f'{label} subnet cannot hold the DHCP range: {exc}')
    if 'temp' in parsed and 'parking' in parsed:
        if parsed['temp'].network.overlaps(parsed['parking'].network):
            problems.append('the temp and parking subnets overlap')
    if problems:
        raise SpecError(problems)
    assert temp is not None and parking is not None
    return ResolvedSpec(
        source_id=source_id,
        source_name=str(source.get('name') or ''),
        target_name=spec.target_name,
        target_vid=spec.target_vid,
        final_subnet=final,
        temp_subnet=temp,
        parking_subnet=parking,
        stub_name=spec.stub_name,
    )
