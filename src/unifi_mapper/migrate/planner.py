"""``plan_migration``: turn one snapshot and a spec into the ordered, reversible step list.

Pure: it reads the snapshot, never the controller. It works on a simulated copy of the site
and applies each step to it as it goes, so every step's ``before`` is what the earlier steps
leave behind (a setting the prestage phase extended is read by the cutover phase extended).

The order is the runbook's, and the stub controller enforces why (two networks cannot share a
subnet, a name or a VLAN id):

* **prestage** (no client impact): checklist items; ``create-network`` (the target, on the
  temporary subnet, every DHCP, DNS, NTP, domain, IGMP, mDNS, IPv6 and netboot field copied
  from the source); ``tag-profile`` / ``tag-override`` (the target added wherever the source
  is tagged or excluded, so inter-switch trunks with an explicit VLAN list carry the target
  before any client moves); ``assign-profile`` per switch for the ports with no profile (the
  explicit source-native profile whose forward mode and link settings match what the port
  inherits; ``blocked`` when none or several unlike ones fit, never guessed); ``setting-add``
  (the target added to IGMP-snooping network lists that hold the source).
* **cutover** (the outage): ``park-source`` and ``promote-target`` back to back, then
  ``repoint-profile``, ``repoint-override``, ``repoint-wlan``, ``repoint-setting`` and
  ``repoint-fixed-ip``; firewall policies that name the source are checklist items.
* **cleanup**: the zone membership checklist item; optionally ``delete-profile`` (unused
  profiles that were source-native) and ``rename-profile`` (``VLAN 1`` -> ``VLAN <vid>``).
"""

from __future__ import annotations

import copy
import re
from typing import Any, cast
from unifi_mapper.analysis.vlan_diagnostics import PROFILE_VLAN_FIELDS
from unifi_mapper.migrate.inventory import (
    LIST_NETWORK_FIELDS,
    SCALAR_NETWORK_FIELDS,
    Inventory,
    build_inventory,
    built_in,
    effective_profile_id,
    inherited_profile_ids,
    is_unprofiled,
    network_fields,
    port_override,
    ports,
    profile_usage,
    references,
)
from unifi_mapper.migrate.plan import (
    TARGET_ID,
    MigrationPlan,
    Phase,
    Step,
    StepStatus,
    Target,
)
from unifi_mapper.migrate.snapshot import Snapshot
from unifi_mapper.migrate.spec import MigrationSpec, ResolvedSpec, rebase, resolve_spec


#: Source fields the target never copies: identity (``legacy_id`` too, found on Network 11),
#: the built-in markers, what the step sets itself, and the IPv6 prefix id (unique per
#: network; the controller assigns a new one).
NOT_COPIED = frozenset(
    {
        '_id',
        'site_id',
        'attr_hidden_id',
        'attr_no_delete',
        'external_id',
        'legacy_id',
        'name',
        'vlan',
        'vlan_enabled',
        'ip_subnet',
        'dhcpd_start',
        'dhcpd_stop',
        'dhcpd_gateway',
        'ipv6_pd_prefixid',
    }
)
#: Address fields always rebased with the subnet: the DHCP range and the DHCP gateway (any
#: other field holding the gateway address moves too; see :func:`rebased_fields`).
REBASED = ('dhcpd_start', 'dhcpd_stop', 'dhcpd_gateway')
#: What the re-read of a created target must show; the controller may normalise the rest.
CREATE_VERIFY = (
    'name',
    'vlan',
    'vlan_enabled',
    'ip_subnet',
    'purpose',
    'dhcpd_enabled',
    'dhcpd_start',
    'dhcpd_stop',
)
#: Profile fields that rank candidates (fewest differences from what the port runs wins).
SECONDARY = (
    'poe_mode',
    'isolation',
    'stp_port_mode',
    'stp_edge_state',
    'stp_bpdu_guard_enabled',
    'lldpmed_enabled',
    'port_security_enabled',
    'dot1x_ctrl',
    'egress_rate_limit_kbps_enabled',
    'stormctrl_bcast_enabled',
    'stormctrl_mcast_enabled',
    'stormctrl_ucast_enabled',
    'multicast_router_mode',
    'eee_enabled',
    'flow_control_enabled',
    'port_keepalive_enabled',
)
IDENTITY = frozenset({'_id', 'name', 'site_id', 'attr_hidden_id', 'attr_no_delete'})
_VLAN_1 = re.compile(r'\bVLAN 1\b(?!\d)')


class _Site:
    """The simulated site the planner mutates step by step."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.networks = copy.deepcopy(snapshot.networkconf)
        self.profiles = copy.deepcopy(snapshot.portconf)
        self.wlans = copy.deepcopy(snapshot.wlanconf)
        self.settings = copy.deepcopy(snapshot.setting)
        self.users = copy.deepcopy(snapshot.user)
        self.devices = copy.deepcopy(snapshot.device)

    def network(self, network_id: str) -> dict[str, Any]:
        return next(n for n in self.networks if n.get('_id') == network_id)

    def profile(self, profile_id: str) -> dict[str, Any]:
        return next(p for p in self.profiles if p.get('_id') == profile_id)


class _Builder:
    """Collects steps with stable ids, applying each one to the simulated site."""

    def __init__(self, site: _Site) -> None:
        self.site = site
        self.steps: list[Step] = []
        self._count: dict[Phase, int] = {}

    def _id(self, phase: Phase, kind: str) -> str:
        n = self._count.get(phase, 0) + 1
        self._count[phase] = n
        return f'{phase.value}-{n:02d}-{kind}'

    def add(self, phase: Phase, kind: str, **fields: Any) -> Step:
        step = Step(id=self._id(phase, kind), phase=phase, kind=kind, **fields)
        if step.manual:
            step.status = StepStatus.MANUAL
        if step.inverse is not None:
            step.inverse.id = f'{step.id}-inverse'
        self.steps.append(step.seal())
        return step

    def manual(self, phase: Phase, kind: str, title: str, *instructions: str, key: str) -> Step:
        return self.add(
            phase,
            kind,
            key=key,
            title=title,
            target=Target(method='NONE'),
            instructions=list(instructions),
        )

    # -- object steps: before = what the site holds now, after = what the step sets ---------

    def put(
        self,
        phase: Phase,
        kind: str,
        *,
        collection: str,
        obj: dict[str, Any],
        after: dict[str, Any],
        key: str,
        title: str,
        object_id: str | None = None,
        notes: list[str] | None = None,
    ) -> Step:
        oid = object_id or str(obj['_id'])
        before = {k: copy.deepcopy(obj.get(k)) for k in after}
        if collection == 'setting':
            path = f'rest/setting/{obj.get("key")}/{oid}'
        else:
            path = f'rest/{collection}/{oid}'
        target = Target(
            method='PUT',
            path=path,
            collection=cast(Any, collection),
            object_id=oid,
            setting_key=str(obj.get('key')) if collection == 'setting' else None,
        )
        inverse = Step(
            id='',
            phase=phase,
            kind=f'undo-{kind}',
            key=key,
            title=f'undo: {title}',
            target=target,
            before=copy.deepcopy(after),
            after=copy.deepcopy(before),
        )
        step = self.add(
            phase,
            kind,
            key=key,
            title=title,
            target=target,
            before=before,
            after=copy.deepcopy(after),
            inverse=inverse,
            notes=notes or [],
        )
        obj.update(copy.deepcopy(after))
        return step

    def device(
        self,
        phase: Phase,
        kind: str,
        *,
        device: dict[str, Any],
        patches: dict[int, dict[str, Any]],
        title: str,
        notes: list[str] | None = None,
        blocked: str | None = None,
    ) -> Step:
        """One PUT of a device's whole override array, changing the ports in ``patches``."""
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        for idx, patch in sorted(patches.items()):
            entry = port_override(device, idx)
            before[str(idx)] = None if entry is None else {k: entry.get(k) for k in patch}
            after[str(idx)] = dict(patch)
        did = str(device['_id'])
        target = Target(
            method='PUT', path=f'rest/device/{did}', collection='device', object_id=did
        )
        key = f'device:{device.get("mac")}'
        inverse = Step(
            id='',
            phase=phase,
            kind=f'undo-{kind}',
            key=key,
            title=f'undo: {title}',
            target=target,
            before={'port_overrides': copy.deepcopy(after)},
            after={'port_overrides': copy.deepcopy(before)},
        )
        step = self.add(
            phase,
            kind,
            key=key,
            title=title,
            target=target,
            before={'port_overrides': before},
            after={'port_overrides': after},
            inverse=inverse,
            notes=notes or [],
            blocked=blocked,
        )
        if blocked is None:
            apply_overrides(device, after)
        return step


def apply_overrides(device: dict[str, Any], fields: dict[str, Any]) -> None:
    """Apply ``{idx: fields | None}`` to a device record in place (the simulation's write)."""
    entries = cast(list[dict[str, Any]], device.setdefault('port_overrides', []))
    for idx_text, patch in fields.items():
        idx = int(idx_text)
        entry = next((e for e in entries if e.get('port_idx') == idx), None)
        if patch is None:
            if entry is not None:
                entries.remove(entry)
            continue
        if entry is None:
            entry = {'port_idx': idx, 'setting_preference': 'manual'}
            entries.append(entry)
        for key, value in patch.items():
            if value is None:
                entry.pop(key, None)
            else:
                entry[key] = copy.deepcopy(value)


def replace_network(value: Any, source: str, target: str) -> Any:
    """``value`` with ``source`` replaced by ``target``: as a value, a list member or a key.

    In a list that already holds ``target`` the source is dropped instead, so a list the
    prestage phase extended does not end up naming the target twice.
    """
    if isinstance(value, dict):
        return {
            (target if k == source else k): replace_network(v, source, target)
            for k, v in cast(dict[Any, Any], value).items()
        }
    if isinstance(value, list):
        items = cast(list[Any], value)
        out: list[Any] = []
        for item in items:
            if item == source:
                if target not in items:
                    out.append(target)
                continue
            out.append(replace_network(item, source, target))
        return out
    return target if value == source else value


def _igmp_lists(setting: dict[str, Any], source: str) -> list[tuple[str | int, ...]]:
    """Paths of lists in ``setting`` that hold ``source`` and are about IGMP snooping."""
    paths: list[tuple[str | int, ...]] = []
    for path in references(setting, source):
        parent = path[:-1]
        if not parent or not isinstance(path[-1], int):
            continue
        about_igmp = 'igmp' in str(setting.get('key', '')).lower() or any(
            'igmp' in str(part).lower() for part in parent
        )
        if about_igmp and parent not in paths:
            paths.append(parent)
    return paths


def _with_member(value: Any, path: tuple[str | int, ...], member: str) -> Any:
    """A copy of ``value`` with ``member`` appended to the list at ``path`` (if absent)."""
    copied = copy.deepcopy(value)
    node = copied
    for part in path:
        node = node[part]
    if member not in node:
        node.append(member)
    return copied


# -- un-profiled ports: which explicit profile replaces the inherited one --------------------


def _link(settings: dict[str, Any]) -> tuple[bool, Any]:
    autoneg = settings.get('autoneg')
    autoneg = True if autoneg is None else bool(autoneg)
    return autoneg, None if autoneg else settings.get('speed')


#: ``tagged_vlan_mgmt`` the controller implies when a record leaves it out, by forward mode.
IMPLIED_TAGGED_MGMT = {'all': 'auto', 'native': 'block_all', 'customize': 'custom'}


def _vlan_key(settings: dict[str, Any]) -> tuple[Any, ...]:
    forward = settings.get('forward') or 'all'
    mgmt = settings.get('tagged_vlan_mgmt') or IMPLIED_TAGGED_MGMT.get(str(forward))
    return (
        forward,
        mgmt,
        settings.get('voice_networkconf_id'),
        settings.get('op_mode') or 'switch',
        *(tuple(sorted(settings.get(k) or [])) for k in LIST_NETWORK_FIELDS),
    )


def _settings_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    keys = (set(a) | set(b)) - IDENTITY
    return all(a.get(k) == b.get(k) for k in keys)


def choose_profile(
    profiles: list[dict[str, Any]],
    source: str,
    inherited: dict[str, Any],
    override: dict[str, Any] | None,
    port: dict[str, Any],
    usage: dict[str, int],
) -> tuple[dict[str, Any] | None, str]:
    """The explicit profile that runs a port exactly as its inherited one does, and why.

    The candidate must be an editable profile whose native network is the source, whose VLAN
    fields (forward mode, tagged-VLAN management, voice network, op mode, tagged and excluded
    lists) equal what the port runs (the inherited profile with its override on top), whose
    autoneg and pinned speed match, and that does not turn PoE off on a port powering a
    device. Of those, the one with the fewest other differences wins; a tie between profiles
    that are not identical is ambiguous.

    Returns:
        ``(profile, note)``; ``(None, reason)`` when none fits or the choice is ambiguous.
    """
    # With no profile the port runs its port table row's VLAN fields (issue 097's rule);
    # Network 11 serves no built-in ``All`` profile, so the row is all there is.
    row = {k: port[k] for k in PROFILE_VLAN_FIELDS + ('op_mode',) if k in port}
    if 'autoneg' in port:
        row['autoneg'] = port['autoneg']
    running = (
        {**row, **inherited, **(override or {})}
        if not inherited
        else {
            **inherited,
            **(override or {}),
        }
    )
    want_vlan, want_link = _vlan_key(running), _link(running)
    fits: list[tuple[int, dict[str, Any]]] = []
    for profile in profiles:
        if built_in(profile) or profile.get('native_networkconf_id') != source:
            continue
        if _vlan_key(profile) != want_vlan or _link(profile) != want_link:
            continue
        if port.get('poe_good') and profile.get('poe_mode') == 'off':
            continue
        differences = sum(
            1
            for k in SECONDARY
            if k in profile and k in running and profile.get(k) != running.get(k)
        )
        fits.append((differences, profile))
    if not fits:
        autoneg, speed = want_link
        link = 'autoneg' if autoneg else f'{speed} Mbps pinned'
        return None, (
            f'no editable profile native on the source with forward {running.get("forward")!r} '
            f'and {link}; create one or plan with --assign-profile ID'
        )
    best = min(d for d, _ in fits)
    tied = [p for d, p in fits if d == best]
    if any(not _settings_equal(tied[0], other) for other in tied[1:]):
        names = ', '.join(sorted(repr(p.get('name')) for p in tied))
        return None, f'{len(tied)} profiles fit equally ({names}); plan with --assign-profile ID'
    chosen = sorted(tied, key=lambda p: (-usage.get(str(p['_id']), 0), str(p.get('name'))))[0]
    note = f'{chosen.get("name")!r} ({best} secondary setting(s) differ from the inherited one)'
    return chosen, note


# -- the plan --------------------------------------------------------------------------------


def rebased_fields(source: dict[str, Any]) -> list[str]:
    """The fields that move with the subnet, in the order they are rebased.

    The DHCP range and gateway, and every field that holds the source's own gateway address
    (a DNS or router option pointing at the console).
    """
    final = str(source.get('ip_subnet') or '')
    gateway = final.split('/', 1)[0]
    fields = [k for k in REBASED if source.get(k)]
    fields += sorted(
        k for k, v in source.items() if k not in fields and k != 'ip_subnet' and v == gateway
    )
    return fields


def target_payload(source: dict[str, Any], spec: ResolvedSpec) -> tuple[dict[str, Any], list[str]]:
    """The ``POST rest/networkconf`` body for the target, and notes for the reviewer."""
    payload = {k: copy.deepcopy(v) for k, v in source.items() if k not in NOT_COPIED}
    payload.update(
        {
            'name': spec.target_name,
            'vlan': spec.target_vid,
            'vlan_enabled': True,
            'ip_subnet': spec.temp_subnet,
        }
    )
    final = str(source['ip_subnet'])
    notes: list[str] = []
    moved = rebased_fields(source)
    for key in moved:
        payload[key] = rebase(str(source[key]), final, spec.temp_subnet)
    if 'ipv6_pd_prefixid' in source:
        notes.append('ipv6_pd_prefixid is not copied: the controller assigns the target its own')
    literal = sorted(
        k for k, v in payload.items() if isinstance(v, str) and k not in REBASED and _in(v, final)
    )
    if literal:
        notes.append(
            'copied as is (addresses in the final subnet, on-link again after promote-target): '
            + ', '.join(literal)
        )
    return payload, notes


def _in(value: str, subnet: str) -> bool:
    import ipaddress

    try:
        return ipaddress.IPv4Address(value) in ipaddress.IPv4Interface(subnet).network
    except ValueError:
        return False


def plan_migration(
    snapshot: Snapshot,
    spec: MigrationSpec | ResolvedSpec,
    *,
    include_deletes: bool = False,
    include_renames: bool = False,
    assign_profile_id: str | None = None,
) -> MigrationPlan:
    """The whole migration as ordered steps. Pure.

    Args:
        snapshot: The site as captured.
        spec: What to do; a :class:`MigrationSpec` is resolved (and checked) here.
        include_deletes: Plan ``delete-profile`` for unused source-native profiles.
        include_renames: Plan ``rename-profile`` (``VLAN 1`` -> ``VLAN <vid>``).
        assign_profile_id: The profile every un-profiled port gets, instead of the matched one.

    Raises:
        SpecError: the spec does not fit the site.
        ValueError: ``assign_profile_id`` is not an editable source-native profile.
    """
    resolved = spec if isinstance(spec, ResolvedSpec) else resolve_spec(spec, snapshot.networkconf)
    sid = resolved.source_id
    inventory = build_inventory(snapshot, sid)
    site = _Site(snapshot)
    b = _Builder(site)
    source = site.network(sid)
    original = copy.deepcopy(source)
    pre, cut, clean = Phase.PRESTAGE, Phase.CUTOVER, Phase.CLEANUP

    forced: dict[str, Any] | None = None
    if assign_profile_id is not None:
        forced = next((p for p in site.profiles if p.get('_id') == assign_profile_id), None)
        if forced is None or built_in(forced) or forced.get('native_networkconf_id') != sid:
            raise ValueError(
                f'--assign-profile {assign_profile_id}: not an editable profile native on '
                f'{resolved.source_name}'
            )

    # -- prestage ---------------------------------------------------------------------------
    b.manual(
        pre,
        'backup',
        'Download a controller backup and copy it off the console',
        'UniFi UI: Settings > System > Backups > Download. Keep it off the console.',
        key='manual:backup',
    )
    b.manual(
        pre,
        'third-party-switches',
        'Read the VLAN table of every non-UniFi switch on the source network',
        f'A port that carries VLAN 1 untagged follows the native change; one that lists VLANs '
        f'explicitly needs VLAN {resolved.target_vid} added before the cutover.',
        key='manual:third-party-switches',
    )
    b.manual(
        pre,
        'inform-host',
        'If the console offers an inform-host override, set it to a management address',
        'This closes the inform gap between park-source and promote-target.',
        key='manual:inform-host',
    )
    payload, create_notes = target_payload(original, resolved)
    delete_check = {k: payload[k] for k in ('name', 'vlan', 'ip_subnet')}
    create_target = Target(method='POST', path='rest/networkconf', collection='networkconf')
    b.add(
        pre,
        'create-network',
        key='network:target',
        title=(
            f'Create {resolved.target_name} (VLAN {resolved.target_vid}) on the temporary '
            f'subnet {resolved.temp_subnet}, settings copied from {resolved.source_name}'
        ),
        target=create_target,
        before={},
        after=payload,
        verify_fields=list(CREATE_VERIFY),
        inverse=Step(
            id='',
            phase=pre,
            kind='delete-network',
            key='network:target',
            title=f'Delete {resolved.target_name}',
            target=Target(
                method='DELETE',
                path=f'rest/networkconf/{TARGET_ID}',
                collection='networkconf',
                object_id=TARGET_ID,
            ),
            before=delete_check,
            after={},
        ),
        notes=create_notes,
    )
    site.networks.append({**copy.deepcopy(payload), '_id': TARGET_ID})

    for item in inventory.profiles:
        if 'built-in' in item.tags:
            continue
        profile = site.profile(str(item.object_id))
        lists = {
            k: [*profile[k], TARGET_ID]
            for k in LIST_NETWORK_FIELDS
            if sid in (profile.get(k) or []) and TARGET_ID not in profile[k]
        }
        if lists:
            b.put(
                pre,
                'tag-profile',
                collection='portconf',
                obj=profile,
                after=lists,
                key=item.key,
                title=f'Profile {item.label!r}: add {resolved.target_name} beside the source in '
                + ', '.join(lists),
            )
    for device in site.devices:
        patches: dict[int, dict[str, Any]] = {}
        for entry in cast(list[dict[str, Any]], device.get('port_overrides') or []):
            lists = {
                k: [*entry[k], TARGET_ID]
                for k in LIST_NETWORK_FIELDS
                if sid in (entry.get(k) or []) and TARGET_ID not in entry[k]
            }
            if lists:
                patches[int(entry['port_idx'])] = lists
        if patches:
            b.device(
                pre,
                'tag-override',
                device=device,
                patches=patches,
                title=f'{device.get("name")}: add {resolved.target_name} beside the source on '
                f'port(s) {", ".join(str(i) for i in sorted(patches))}',
            )

    usage = profile_usage(snapshot.device)
    inherited_ids = inherited_profile_ids(site.profiles)
    chosen_ids: set[str] = set()
    for device in site.devices:
        unprofiled = [p for p in ports(device) if is_unprofiled(device, p, inherited_ids)]
        if not unprofiled:
            continue
        patches = {}
        notes: list[str] = []
        problems: list[str] = []
        for port in unprofiled:
            idx = int(port['port_idx'])
            table_id = str(effective_profile_id(device, port) or '')
            inherited = next(
                (p for p in site.profiles if str(p.get('_id')) == table_id),
                next((p for p in site.profiles if str(p.get('_id')) in inherited_ids), {}),
            )
            override = port_override(device, idx)
            if forced is not None:
                chosen, note = forced, f'{forced.get("name")!r} (--assign-profile)'
            else:
                chosen, note = choose_profile(site.profiles, sid, inherited, override, port, usage)
            if chosen is None:
                problems.append(f'port {idx}: {note}')
                continue
            patches[idx] = {'portconf_id': str(chosen['_id'])}
            chosen_ids.add(str(chosen['_id']))
            notes.append(f'port {idx}: {note}')
        blocked = '; '.join(problems) if problems else None
        b.device(
            pre,
            'assign-profile',
            device=device,
            patches=patches or {int(p['port_idx']): {'portconf_id': None} for p in unprofiled},
            title=f'{device.get("name")}: give port(s) '
            f'{", ".join(str(p["port_idx"]) for p in unprofiled)} an explicit profile',
            notes=notes,
            blocked=blocked,
        )

    for setting in site.settings:
        paths = _igmp_lists(setting, sid)
        if not paths:
            continue
        updated = copy.deepcopy(setting)
        for path in paths:
            updated = _with_member(updated, path, TARGET_ID)
        changed = {k: updated[k] for k in {str(p[0]) for p in paths}}
        b.put(
            pre,
            'setting-add',
            collection='setting',
            obj=setting,
            after=changed,
            key=f'setting:{setting.get("key")}',
            title=f'Setting {setting.get("key")!r}: add {resolved.target_name} to '
            + ', '.join('.'.join(str(x) for x in p) for p in paths),
        )

    # -- cutover ----------------------------------------------------------------------------
    park = {
        'ip_subnet': resolved.parking_subnet,
        'dhcpd_enabled': False,
        'name': resolved.stub_name,
    }
    moved = rebased_fields(original)
    for key in moved:
        park[key] = rebase(str(original[key]), resolved.final_subnet, resolved.parking_subnet)
    b.put(
        cut,
        'park-source',
        collection='networkconf',
        obj=source,
        after=park,
        key=f'network:{sid}',
        title=f'Park {resolved.source_name}: {resolved.parking_subnet}, DHCP off, renamed '
        f'{resolved.stub_name} (the outage starts)',
    )
    target = site.network(TARGET_ID)
    promote = {'ip_subnet': resolved.final_subnet}
    for key in moved:
        promote[key] = original[key]
    b.put(
        cut,
        'promote-target',
        collection='networkconf',
        obj=target,
        object_id=TARGET_ID,
        after=promote,
        key='network:target',
        title=f'Promote {resolved.target_name} to {resolved.final_subnet} with the source DHCP '
        'range',
    )
    for item in inventory.profiles:
        if 'built-in' in item.tags:
            continue
        profile = site.profile(str(item.object_id))
        change = _repoint(profile, sid)
        if change:
            b.put(
                cut,
                'repoint-profile',
                collection='portconf',
                obj=profile,
                after=change,
                key=item.key,
                title=f'Profile {item.label!r} ({item.detail.get("ports_using", 0)} port(s)): '
                + ', '.join(f'{k} -> {resolved.target_name}' for k in change),
            )
    for device in site.devices:
        patches = {}
        for entry in cast(list[dict[str, Any]], device.get('port_overrides') or []):
            change = _repoint(entry, sid)
            if change:
                patches[int(entry['port_idx'])] = change
        if patches:
            b.device(
                cut,
                'repoint-override',
                device=device,
                patches=patches,
                title=f'{device.get("name")}: port override(s) '
                f'{", ".join(str(i) for i in sorted(patches))} -> {resolved.target_name}',
            )
    for wlan in site.wlans:
        if wlan.get('networkconf_id') == sid:
            b.put(
                cut,
                'repoint-wlan',
                collection='wlanconf',
                obj=wlan,
                after={'networkconf_id': TARGET_ID},
                key=f'wlan:{wlan.get("_id")}',
                title=f'SSID {wlan.get("name")!r} -> {resolved.target_name}',
            )
    for setting in site.settings:
        fields = sorted({str(p[0]) for p in references(setting, sid)} - {'_id', 'key'})
        if fields:
            b.put(
                cut,
                'repoint-setting',
                collection='setting',
                obj=setting,
                after={k: replace_network(setting[k], sid, TARGET_ID) for k in fields},
                key=f'setting:{setting.get("key")}',
                title=f'Setting {setting.get("key")!r}: {", ".join(fields)} -> '
                f'{resolved.target_name}',
            )
    for user in site.users:  # entries bound by address follow the subnet: nothing to write
        if user.get('use_fixedip') and user.get('network_id') == sid:
            b.put(
                cut,
                'repoint-fixed-ip',
                collection='user',
                obj=user,
                after={'network_id': TARGET_ID},
                key=f'user:{user.get("_id")}',
                title=f'Fixed IP {user.get("fixed_ip")} ({user.get("name") or user.get("mac")}) '
                f'-> {resolved.target_name}',
            )
    for user in site.users:
        if user.get('virtual_network_override_enabled') and (
            user.get('virtual_network_override_id') == sid
        ):
            b.put(
                cut,
                'repoint-client-override',
                collection='user',
                obj=user,
                after={'virtual_network_override_id': TARGET_ID},
                key=f'client-override:{user.get("_id")}',
                title=f'Client {user.get("name") or user.get("mac")}: network override -> '
                f'{resolved.target_name}',
            )
    for item in inventory.firewall_policies:
        b.manual(
            cut,
            'firewall-policy',
            f'Firewall policy {item.label!r} names {resolved.source_name}',
            f'It references the source at {", ".join(item.detail["paths"])}. In the UI, point it '
            f'at {resolved.target_name} (or confirm it is zone-based and needs nothing).',
            key=item.key,
        )

    # -- cleanup ----------------------------------------------------------------------------
    zones = [
        z
        for z in snapshot.firewall_zones or []
        if sid in cast(list[str], z.get('network_ids') or [])
    ]
    zone_names = ', '.join(repr(z.get('name')) for z in zones) or 'its firewall zone'
    b.manual(
        clean,
        'remove-zone-member',
        f'Remove {resolved.stub_name} from {zone_names}',
        'Zone membership is a v2 API object this tool does not write. In the UI: Settings > '
        f'Security > Zones, take {resolved.stub_name} out; keep {resolved.target_name} in.',
        key='manual:zone',
    )
    if include_deletes:
        for item in inventory.profiles:
            pid = str(item.object_id)
            if (
                'built-in' in item.tags
                or 'native' not in item.tags
                or item.detail.get('ports_using', 0)
                or pid in chosen_ids
            ):
                continue
            profile = site.profile(pid)
            recreate = {k: copy.deepcopy(v) for k, v in profile.items() if k not in ('_id',)}
            recreate.pop('site_id', None)
            check = {'name': profile.get('name'), 'native_networkconf_id': TARGET_ID}
            b.add(
                clean,
                'delete-profile',
                key=item.key,
                title=f'Delete unused profile {item.label!r}',
                target=Target(
                    method='DELETE',
                    path=f'rest/portconf/{pid}',
                    collection='portconf',
                    object_id=pid,
                ),
                before=check,
                after={},
                optional=True,
                inverse=Step(
                    id='',
                    phase=clean,
                    kind='restore-profile',
                    key=item.key,
                    title=f'Re-create profile {item.label!r} (it gets a new id)',
                    target=Target(method='POST', path='rest/portconf', collection='portconf'),
                    before={},
                    after=recreate,
                    verify_fields=['name', 'native_networkconf_id', 'forward'],
                ),
            )
            site.profiles.remove(profile)
    if include_renames:
        taken = {str(p.get('name') or '').lower() for p in site.profiles}
        for item in inventory.profiles:
            if 'built-in' in item.tags or not ({'native', 'voice'} & set(item.tags)):
                continue
            profile = next((p for p in site.profiles if p.get('_id') == item.object_id), None)
            if profile is None or not _VLAN_1.search(str(profile.get('name') or '')):
                continue
            new = _VLAN_1.sub(f'VLAN {resolved.target_vid}', str(profile['name']))
            if new.lower() in taken:
                continue
            taken.add(new.lower())
            step = b.put(
                clean,
                'rename-profile',
                collection='portconf',
                obj=profile,
                after={'name': new},
                key=item.key,
                title=f'Rename profile {item.label!r} -> {new!r}',
            )
            step.optional = True

    return MigrationPlan(
        migration_id=snapshot.migration_id,
        snapshot_label=snapshot.label,
        spec=resolved,
        include_deletes=include_deletes,
        include_renames=include_renames,
        steps=b.steps,
        source_clients_at_plan=len(inventory.clients),
        notes=_plan_notes(inventory),
    )


def _repoint(obj: dict[str, Any], source: str) -> dict[str, Any]:
    """The cutover change for a profile or override: native/voice -> target, untag source.

    An excluded source stays excluded (the prestage phase excluded the target beside it).
    """
    change: dict[str, Any] = {}
    for key in network_fields(obj, source):
        if key in SCALAR_NETWORK_FIELDS:
            change[key] = TARGET_ID
        elif key == 'tagged_networkconf_ids':
            change[key] = replace_network(obj[key], source, TARGET_ID)
    return change


def _plan_notes(inventory: Inventory) -> list[str]:
    notes: list[str] = []
    if inventory.managed_devices:
        notes.append(
            f'{len(inventory.managed_devices)} device(s) manage on the source network; '
            'move their management first'
        )
    return notes
