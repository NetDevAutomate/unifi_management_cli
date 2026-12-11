"""The read-only checks run before and after each phase.

Owns :class:`Check`, :class:`Report` and one pure function per check set, each over a
snapshot the caller captured (behind the read-only guard): ``preflight`` (the spec is valid,
nothing manages on the source, what pins it, blocked steps, firewall policies, backup age,
controller version, the operator's seat), ``post-prestage``, ``post-cutover`` and
``post-cleanup``. A check is PASS, WARN or FAIL with one line of evidence; a report FAILs when
any check does, so ``verify`` exits 1, and WARN rows are shown but do not fail it.

The admin-seat check reads this machine's IPv4 addresses (``ifconfig``, else ``ip -4 addr``,
else the host name's addresses) and warns when every one is on the source subnet: the
operator would be standing on the network being moved.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from pydantic import BaseModel, Field
from typing import Any, Literal, cast
from unifi_mapper.migrate.apply import StepFailed, find_target
from unifi_mapper.migrate.inventory import (
    LIST_NETWORK_FIELDS,
    Inventory,
    build_inventory,
    built_in,
    profile_usage,
)
from unifi_mapper.migrate.plan import (
    TARGET_ID,
    CheckSet,
    MigrationPlan,
    Phase,
    StepStatus,
    object_matches,
    overrides_match,
    resolve_symbols,
)
from unifi_mapper.migrate.planner import plan_migration, rebased_fields
from unifi_mapper.migrate.snapshot import Snapshot
from unifi_mapper.migrate.spec import MigrationSpec, SpecError, parse_subnet, resolve_spec


Status = Literal['PASS', 'WARN', 'FAIL']
BACKUP_MAX_AGE_S = 24 * 3600
_INET = re.compile(r'\binet (?:addr:)?((?:\d{1,3}\.){3}\d{1,3})')


class Check(BaseModel):
    """One check: its name, PASS / WARN / FAIL and one line of evidence."""

    name: str
    status: Status
    evidence: str
    detail: Any = None


class Report(BaseModel):
    """One check set's result."""

    phase: CheckSet
    snapshot_label: str | None = None
    plan_id: str | None = None
    checks: list[Check] = Field(default_factory=list)
    counts: dict[str, int] | None = None
    inventory: Inventory | None = None

    @property
    def status(self) -> Status:
        """FAIL if any check fails, else WARN if any warns, else PASS."""
        statuses = {c.status for c in self.checks}
        return 'FAIL' if 'FAIL' in statuses else 'WARN' if 'WARN' in statuses else 'PASS'

    def add(self, name: str, status: Status, evidence: str, detail: Any = None) -> None:
        """Append one check."""
        self.checks.append(Check(name=name, status=status, evidence=evidence, detail=detail))

    def as_dict(self) -> dict[str, Any]:
        """The JSON form (``status`` included)."""
        return {'status': self.status, **self.model_dump(mode='json')}


# -- local addresses (the admin seat) --------------------------------------------------------


def local_ipv4_addresses() -> list[str]:
    """This machine's IPv4 addresses, loopback and link-local excluded. Best effort."""
    found: list[str] = []
    for command in (['ifconfig'], ['ip', '-4', '-o', 'addr', 'show']):
        try:
            out = subprocess.run(
                command, capture_output=True, text=True, timeout=5, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        found = _INET.findall(out)
        if found:
            break
    if not found:
        try:
            found = [
                str(i[4][0])
                for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            ]
        except OSError:
            found = []
    usable: list[str] = []
    for address in found:
        try:
            ip = ipaddress.IPv4Address(address)
        except ValueError:
            continue
        if not (ip.is_loopback or ip.is_link_local) and address not in usable:
            usable.append(address)
    return usable


def admin_seat_check(report: Report, addresses: list[str], source_subnet: str | None) -> None:
    """WARN when every local address is on the source subnet (or none is known)."""
    if not addresses:
        report.add('admin seat', 'WARN', 'no local IPv4 address found; check the seat by hand')
        return
    network = parse_subnet(source_subnet).network if source_subnet else None
    off = [a for a in addresses if network is None or ipaddress.IPv4Address(a) not in network]
    if off:
        report.add(
            'admin seat',
            'PASS',
            f'this machine has {", ".join(off)} off the source subnet',
            detail={'addresses': addresses},
        )
    else:
        report.add(
            'admin seat',
            'WARN',
            'every local address is on the source subnet: run the cutover from a seat on '
            'another network (management)',
            detail={'addresses': addresses},
        )


# -- shared pieces ---------------------------------------------------------------------------


def _gaps(report: Report, snapshot: Snapshot) -> None:
    for gap in snapshot.gaps:
        report.add(f'read {gap.endpoint}', 'WARN', f'not read: {gap.error}')


def _devices_connected(report: Report, snapshot: Snapshot) -> None:
    down = [str(d.get('name') or d.get('mac')) for d in snapshot.device if d.get('state') != 1]
    if down:
        report.add('devices connected', 'FAIL', f'{len(down)} not connected: {", ".join(down)}')
    else:
        report.add('devices connected', 'PASS', f'all {len(snapshot.device)} devices state 1')


def _network(snapshot: Snapshot, network_id: str) -> dict[str, Any] | None:
    return next((n for n in snapshot.networkconf if n.get('_id') == network_id), None)


def _target(report: Report, snapshot: Snapshot, plan: MigrationPlan) -> dict[str, Any] | None:
    try:
        return find_target(snapshot.networkconf, plan.spec)
    except StepFailed as exc:
        report.add('target network', 'FAIL', str(exc))
        return None


def _phase_done(report: Report, plan: MigrationPlan, phase: Phase) -> None:
    state = plan.phase_state(phase)
    status: Status = 'PASS' if state == 'done' else 'FAIL'
    report.add(f'{phase.value} steps', status, f'{phase.value} is {state} in plan {plan.id}')


def _zone_of(snapshot: Snapshot, network_id: str) -> list[str]:
    return [
        str(z.get('name'))
        for z in snapshot.firewall_zones or []
        if network_id in cast(list[str], z.get('network_ids') or [])
    ]


def _references(report: Report, inventory: Inventory) -> None:
    """FAIL for anything that still carries the source after the cutover."""
    left: list[str] = []
    for item in inventory.profiles:
        if 'built-in' in item.tags:
            continue
        if set(item.tags) & {'native', 'voice', 'tagged'}:
            left.append(f'profile {item.label!r}')
    for item in inventory.overrides:
        if set(item.fields) - {'excluded_networkconf_ids'}:
            left.append(f'override {item.label}')
    left += [f'port {i.label} (no profile)' for i in inventory.unprofiled_ports]
    left += [f'WLAN {i.label!r}' for i in inventory.wlans]
    left += [f'setting {i.label!r}' for i in inventory.settings]
    left += [f'fixed IP {i.label!r}' for i in inventory.fixed_ips if i.fields]
    left += [f'client override {i.label!r}' for i in inventory.client_overrides]
    if left:
        report.add(
            'nothing references the source',
            'FAIL',
            f'{len(left)} object(s) still name it: {"; ".join(left[:10])}'
            + (' ...' if len(left) > 10 else ''),
            detail=left,
        )
    else:
        report.add(
            'nothing references the source',
            'PASS',
            'no profile, override, port, WLAN, setting or fixed IP names it',
        )
    if inventory.firewall_policies:
        report.add(
            'firewall policies',
            'WARN',
            f'{len(inventory.firewall_policies)} still name the source: '
            + ', '.join(repr(i.label) for i in inventory.firewall_policies),
        )


def _references_or_fail(report: Report, snapshot: Snapshot, source_id: str) -> None:
    try:
        inventory = build_inventory(snapshot, source_id)
    except SpecError as exc:
        report.add('nothing references the source', 'FAIL', '; '.join(exc.problems))
        return
    _references(report, inventory)


def _fixed_ips_honoured(report: Report, snapshot: Snapshot, final_subnet: str) -> None:
    """WARN for a reserved client on the final subnet that came back on another address."""
    network = parse_subnet(final_subnet).network
    clients = {str(c.get('mac') or '').lower(): c for c in snapshot.sta}
    reserved = [
        u
        for u in snapshot.user
        if u.get('use_fixedip')
        and u.get('fixed_ip')
        and ipaddress.IPv4Address(str(u['fixed_ip'])) in network
    ]
    seen = [u for u in reserved if str(u.get('mac') or '').lower() in clients]
    moved: list[str] = []
    for user in seen:
        actual = clients[str(user['mac']).lower()].get('ip')
        if actual != user['fixed_ip']:
            name = user.get('name') or user.get('hostname') or user.get('mac')
            moved.append(f'{name} ({actual} not {user["fixed_ip"]})')
    report.add(
        'fixed IPs honoured',
        'WARN' if moved else 'PASS',
        ('; '.join(moved))
        if moved
        else f'{len(seen)} of {len(reserved)} reserved client(s) online, each on its fixed IP',
    )


def _unclear_trunks(snapshot: Snapshot, source_id: str) -> list[str]:
    """In-use ``customize`` profiles that list no VLANs: their reach is the controller's call."""
    usage = profile_usage(snapshot.device)
    found: list[str] = []
    for profile in snapshot.portconf:
        if (
            profile.get('forward') == 'customize'
            and profile.get('native_networkconf_id') != source_id
            and not any(profile.get(k) for k in LIST_NETWORK_FIELDS)
            and profile.get('tagged_vlan_mgmt') not in ('block_all', 'custom')
            and usage.get(str(profile.get('_id')), 0)
        ):
            found.append(f'{profile.get("name")!r} ({usage[str(profile["_id"])]} port(s))')
    return found


def _counts_evidence(counts: dict[str, int]) -> str:
    return (
        f'profiles {counts["profiles"]} ({counts["profiles_in_use"]} in use, '
        f'{counts["built_in_profiles"]} built-in), overrides {counts["overrides"]}, '
        f'un-profiled ports {counts["unprofiled_ports"]}, WLANs {counts["wlans"]}, settings '
        f'{counts["settings"]}, fixed IPs {counts["fixed_ips"]}, firewall policies '
        f'{counts["firewall_policies"]}, clients {counts["clients"]}'
    )


# -- the check sets --------------------------------------------------------------------------


def preflight(
    snapshot: Snapshot,
    spec: MigrationSpec,
    *,
    addresses: list[str] | None = None,
    backup: Path | None = None,
    clock: Callable[[], float] = time.time,
    include_deletes: bool = False,
    include_renames: bool = False,
    assign_profile_id: str | None = None,
) -> Report:
    """Everything that must hold before the prestage phase. Pure but for ``addresses``."""
    report = Report(phase=CheckSet.PREFLIGHT, snapshot_label=snapshot.label)
    try:
        resolved = resolve_spec(spec, snapshot.networkconf)
    except SpecError as exc:
        report.add('spec', 'FAIL', '; '.join(exc.problems), detail=exc.problems)
        resolved = None
    else:
        report.add(
            'spec',
            'PASS',
            f'{resolved.source_name} -> {resolved.target_name} (VLAN {resolved.target_vid}): '
            f'VLAN and name free; temp {resolved.temp_subnet} and parking '
            f'{resolved.parking_subnet} overlap nothing',
        )
    try:
        inventory = build_inventory(snapshot, spec.source_id)
    except SpecError as exc:
        report.add('source network', 'FAIL', '; '.join(exc.problems))
        return report
    report.inventory = inventory
    report.counts = inventory.counts()
    report.add('what pins the source', 'PASS', _counts_evidence(report.counts))

    by_id = [m for m in inventory.managed_devices if 'mgmt_network_id' in m.tags]
    inferred = [m for m in inventory.managed_devices if 'mgmt_network_id' not in m.tags]
    if by_id:
        report.add(
            'device management',
            'FAIL',
            f'{len(by_id)} device(s) manage on the source: {", ".join(m.label for m in by_id)}',
        )
    elif inferred:
        report.add(
            'device management',
            'WARN',
            f'{len(inferred)} device(s) have an address on the source subnet and no '
            f'mgmt_network_id: {", ".join(m.label for m in inferred)}',
        )
    else:
        report.add(
            'device management',
            'PASS',
            f'none of {len(snapshot.device)} devices manages on the source',
        )

    ports = inventory.unprofiled_ports
    report.add(
        'un-profiled ports',
        'PASS',
        f'{len(ports)} port(s) inherit the default profile; prestage gives each one: '
        + ', '.join(
            f'{p.label}'
            + (f' [{", ".join(p.detail["clients"])}]' if p.detail.get('clients') else '')
            + (
                f' ({", ".join(t for t in p.tags if t not in ("up", "down"))})'
                if set(p.tags) - {'up', 'down'}
                else ''
            )
            for p in ports
        )
        if ports
        else 'every port has a profile of its own',
        detail=[p.model_dump(mode='json') for p in ports],
    )
    tagged = [p for p in inventory.profiles if {'tagged', 'excluded'} & set(p.tags)]
    if tagged:
        report.add(
            'trunks that list the source',
            'PASS',
            f'{len(tagged)} profile(s) tag or exclude the source; prestage adds the target '
            'beside it: ' + ', '.join(repr(p.label) for p in tagged),
        )

    unclear = _unclear_trunks(snapshot, inventory.source_id)
    if unclear:
        report.add(
            'trunks of unclear reach',
            'WARN',
            f'{len(unclear)} in-use profile(s) are forward customize with no VLAN list '
            '(tagged_vlan_mgmt auto): whether they carry the new VLAN cannot be read; confirm '
            'in the UI that each carries it, or add it: ' + ', '.join(unclear),
        )
    if snapshot.firewall_policies is None:
        report.add('firewall policies', 'WARN', 'not readable on this controller: check by hand')
    elif inventory.firewall_policies:
        for item in inventory.firewall_policies:
            report.add(
                f'firewall policy {item.label!r}',
                'WARN',
                f'names the source at {", ".join(item.detail["paths"])}: re-point it in the UI',
            )
    else:
        report.add(
            'firewall policies', 'PASS', f'none of {len(snapshot.firewall_policies)} names it'
        )

    if resolved is not None:
        try:
            plan = plan_migration(
                snapshot,
                resolved,
                include_deletes=include_deletes,
                include_renames=include_renames,
                assign_profile_id=assign_profile_id,
            )
        except ValueError as exc:
            report.add('plan', 'FAIL', str(exc))
        else:
            blocked = plan.blocked()
            for step in blocked:
                report.add(f'step {step.id}', 'FAIL', f'blocked: {step.blocked}')
            summary = plan.summary()
            report.add(
                'plan',
                'PASS' if not blocked else 'FAIL',
                ', '.join(
                    f'{phase} {s["writes"]} write(s) + {s["manual"]} manual'
                    for phase, s in summary.items()
                ),
                detail=summary,
            )

    if backup is None:
        auto = next((st for st in snapshot.setting if st.get('key') == 'super_mgmt'), {})
        schedule = (
            f' (autobackup is {"on" if auto.get("autobackup_enabled") else "off"}'
            + (f', {auto["autobackup_cron_expr"]}' if auto.get('autobackup_cron_expr') else '')
            + ')'
            if 'autobackup_enabled' in auto
            else ''
        )
        report.add(
            'controller backup',
            'WARN',
            'backup age is not readable through the read-only API'
            + schedule
            + ': download one (Settings > System > Backups) and pass it with --backup',
        )
    elif not backup.is_file():
        report.add('controller backup', 'WARN', f'{backup} does not exist')
    else:
        age = clock() - backup.stat().st_mtime
        status: Status = 'PASS' if age <= BACKUP_MAX_AGE_S else 'WARN'
        report.add('controller backup', status, f'{backup.name} is {age / 3600:.1f} h old')

    if snapshot.controller_version:
        report.add('controller version', 'PASS', f'Network {snapshot.controller_version}')
    else:
        report.add('controller version', 'WARN', 'stat/sysinfo gave no version')
    admin_seat_check(
        report,
        local_ipv4_addresses() if addresses is None else addresses,
        inventory.source_subnet,
    )
    _gaps(report, snapshot)
    return report


def post_prestage(snapshot: Snapshot, plan: MigrationPlan) -> Report:
    """The target exists on the temp subnet, copies the source and is carried everywhere."""
    report = Report(phase=CheckSet.POST_PRESTAGE, snapshot_label=snapshot.label, plan_id=plan.id)
    spec = plan.spec
    _phase_done(report, plan, Phase.PRESTAGE)
    target = _target(report, snapshot, plan)
    source = _network(snapshot, spec.source_id)
    if target is None:
        if not any(c.name == 'target network' for c in report.checks):
            report.add(
                'target network',
                'FAIL',
                f'no network {spec.target_name!r} on VLAN {spec.target_vid}',
            )
    elif target.get('ip_subnet') != spec.temp_subnet:
        report.add(
            'target network',
            'FAIL',
            f'{spec.target_name} is on {target.get("ip_subnet")}, not {spec.temp_subnet}',
        )
    else:
        report.add(
            'target network',
            'PASS',
            f'{spec.target_name} VLAN {spec.target_vid} on {spec.temp_subnet} ({target["_id"]})',
        )
    if target is not None and source is not None:
        create = next((s for s in plan.steps if s.kind == 'create-network'), None)
        own = {'name', 'vlan', 'vlan_enabled', 'ip_subnet', *rebased_fields(source)}
        copied = sorted(set(create.after if create else {}) - own)
        differ = [k for k in copied if target.get(k) != source.get(k)]
        if differ:
            report.add(
                'target copies the source',
                'FAIL',
                f'{len(differ)} field(s) differ from {spec.source_name}: {", ".join(differ)}',
                detail={k: {'source': source.get(k), 'target': target.get(k)} for k in differ},
            )
        else:
            report.add(
                'target copies the source',
                'PASS',
                f'{len(copied)} DHCP/DNS/NTP/IGMP/IPv6 field(s) equal the source',
            )
    inventory = build_inventory(snapshot, spec.source_id)
    if inventory.unprofiled_ports:
        report.add(
            'every port has a profile',
            'FAIL',
            ', '.join(p.label for p in inventory.unprofiled_ports),
        )
    else:
        report.add('every port has a profile', 'PASS', 'no port inherits the default profile')
    if target is not None:
        tid = str(target['_id'])
        missing = [
            p.label
            for p in inventory.profiles
            if 'built-in' not in p.tags
            and any(
                spec.source_id in (prof.get(k) or []) and tid not in (prof.get(k) or [])
                for prof in snapshot.portconf
                if prof.get('_id') == p.object_id
                for k in LIST_NETWORK_FIELDS
            )
        ]
        report.add(
            'trunks carry the target',
            'FAIL' if missing else 'PASS',
            ('not yet: ' + ', '.join(missing))
            if missing
            else 'every list naming the source names the target',
        )
        if snapshot.firewall_zones is None:
            report.add(
                'firewall zone',
                'WARN',
                'zones not readable: check the target is in the source zone',
            )
        else:
            source_zones, target_zones = (
                _zone_of(snapshot, spec.source_id),
                _zone_of(snapshot, tid),
            )
            same = bool(set(source_zones) & set(target_zones))
            report.add(
                'firewall zone',
                'PASS' if same else 'FAIL',
                f'source in {source_zones or "no zone"}, target in {target_zones or "no zone"}',
            )
    _devices_connected(report, snapshot)
    _gaps(report, snapshot)
    return report


def post_cutover(
    snapshot: Snapshot, plan: MigrationPlan, *, client_tolerance: int | None = None
) -> Report:
    """The source is parked, the target is on the final subnet and nothing names the source."""
    report = Report(phase=CheckSet.POST_CUTOVER, snapshot_label=snapshot.label, plan_id=plan.id)
    spec = plan.spec
    _phase_done(report, plan, Phase.CUTOVER)
    source = _network(snapshot, spec.source_id)
    if source is None:
        report.add('source parked', 'FAIL', f'source {spec.source_id} not found')
    else:
        problems = []
        if source.get('ip_subnet') != spec.parking_subnet:
            problems.append(f'subnet {source.get("ip_subnet")}')
        if source.get('dhcpd_enabled'):
            problems.append('DHCP on')
        if source.get('name') != spec.stub_name:
            problems.append(f'named {source.get("name")!r}')
        report.add(
            'source parked',
            'FAIL' if problems else 'PASS',
            ', '.join(problems)
            if problems
            else f'{spec.stub_name} on {spec.parking_subnet}, DHCP off',
        )
    target = _target(report, snapshot, plan)
    if target is not None:
        ok = target.get('ip_subnet') == spec.final_subnet
        report.add(
            'target promoted',
            'PASS' if ok else 'FAIL',
            f'{spec.target_name} on {target.get("ip_subnet")}'
            + ('' if ok else f', not {spec.final_subnet}'),
        )
    elif not any(c.name == 'target network' for c in report.checks):
        report.add('target promoted', 'FAIL', f'no network {spec.target_name!r}')
    on_source = [c for c in snapshot.sta if c.get('network_id') == spec.source_id]
    report.add(
        'clients on the source',
        'FAIL' if on_source else 'PASS',
        f'{len(on_source)} client(s): '
        + ', '.join(str(c.get('hostname') or c.get('mac')) for c in on_source)
        if on_source
        else 'none',
    )
    if target is not None:
        count = sum(1 for c in snapshot.sta if c.get('network_id') == target['_id'])
        expected = plan.source_clients_at_plan
        tolerance = client_tolerance if client_tolerance is not None else max(2, expected // 10)
        status: Status = 'PASS' if count >= expected - tolerance else 'WARN'
        report.add(
            'clients on the target',
            status,
            f'{count} on {spec.target_name}; {expected} were on the source at plan time '
            f'(tolerance {tolerance}: sleeping devices reconnect later)',
        )
    _references_or_fail(report, snapshot, spec.source_id)
    _fixed_ips_honoured(report, snapshot, spec.final_subnet)
    _devices_connected(report, snapshot)
    if plan.inform_gap_s is None:
        report.add('inform gap', 'WARN', 'not recorded (park and promote ran in separate runs?)')
    else:
        report.add('inform gap', 'PASS', f'{plan.inform_gap_s:.1f} s between park and promote')
    _gaps(report, snapshot)
    return report


def post_cleanup(snapshot: Snapshot, plan: MigrationPlan) -> Report:
    """Cleanup ran, every done step still holds and the stub stays parked."""
    report = Report(phase=CheckSet.POST_CLEANUP, snapshot_label=snapshot.label, plan_id=plan.id)
    spec = plan.spec
    _phase_done(report, plan, Phase.CLEANUP)
    target = _target(report, snapshot, plan)
    tid = str(target['_id']) if target else None
    collections: dict[str, list[dict[str, Any]]] = {
        'networkconf': snapshot.networkconf,
        'portconf': snapshot.portconf,
        'wlanconf': snapshot.wlanconf,
        'setting': snapshot.setting,
        'user': snapshot.user,
        'device': snapshot.device,
    }
    # Fold the done steps per object: a later step's fields win over an earlier one's (the
    # cutover's repoint over the prestage's tag), so only what should hold now is compared.
    expected: dict[tuple[str, str | None], dict[str, Any] | None] = {}
    touched: dict[tuple[str, str | None], list[str]] = {}
    for step in plan.steps:
        if step.status is not StepStatus.DONE or step.manual or step.target.collection is None:
            continue
        after = cast(dict[str, Any], resolve_symbols(step.after, tid))
        if step.verify_fields:
            after = {k: after[k] for k in step.verify_fields if k in after}
        oid = (
            tid
            if step.kind == 'create-network' or step.target.object_id == TARGET_ID
            else (step.target.object_id)
        )
        key = (step.target.collection, oid)
        touched.setdefault(key, []).append(step.id)
        if step.target.method == 'DELETE':
            expected[key] = None
            continue
        current = expected.get(key) or {}
        if step.target.collection == 'device':
            ports = dict(cast(dict[str, Any], current.get('port_overrides') or {}))
            for idx, fields in cast(dict[str, Any], after['port_overrides']).items():
                ports[idx] = None if fields is None else {**(ports.get(idx) or {}), **fields}
            current = {'port_overrides': ports}
        else:
            current = {**current, **after}
        expected[key] = current
    drifted: list[str] = []
    for (collection, oid), fields in expected.items():
        obj = next((r for r in collections[collection] if r.get('_id') == oid), None)
        if fields is None:
            holds = obj is None
        elif collection == 'device':
            holds = obj is not None and overrides_match(
                cast(list[dict[str, Any]], obj.get('port_overrides') or []), fields
            )
        else:
            holds = object_matches(obj, fields)
        if not holds:
            drifted.append(touched[(collection, oid)][-1])
    report.add(
        'every done step holds',
        'FAIL' if drifted else 'PASS',
        ('changed since: ' + ', '.join(drifted))
        if drifted
        else 'the controller holds every applied change',
    )
    source = _network(snapshot, spec.source_id)
    parked = (
        source is not None
        and source.get('ip_subnet') == spec.parking_subnet
        and not source.get('dhcpd_enabled')
    )
    report.add(
        'source parked', 'PASS' if parked else 'FAIL', 'stub on the parking subnet, DHCP off'
    )
    _references_or_fail(report, snapshot, spec.source_id)
    if snapshot.firewall_zones is not None:
        zones = _zone_of(snapshot, spec.source_id)
        report.add(
            'stub out of its zone',
            'WARN' if zones else 'PASS',
            f'{spec.stub_name} still in {zones} (the manual cleanup item)'
            if zones
            else 'in no zone',
        )
    usage = profile_usage(snapshot.device)
    unused = [
        str(p.get('name'))
        for p in snapshot.portconf
        if not built_in(p)
        and tid
        and p.get('native_networkconf_id') == tid
        and not usage.get(str(p.get('_id')))
    ]
    if unused and not plan.include_deletes:
        report.add(
            'unused target profiles',
            'WARN',
            f'{len(unused)} unused profile(s) are native on the target (plan --include-deletes): '
            + ', '.join(repr(n) for n in unused),
        )
    _devices_connected(report, snapshot)
    _gaps(report, snapshot)
    return report


def record(plan: MigrationPlan, report: Report, at: str) -> None:
    """Keep ``report``'s outcome on the plan (the phase gates read it)."""
    from unifi_mapper.migrate.plan import CheckRecord

    plan.checks[report.phase.value] = CheckRecord(
        at=at,
        status=report.status,
        fails=[f'{c.name}: {c.evidence}' for c in report.checks if c.status == 'FAIL'],
        warns=[f'{c.name}: {c.evidence}' for c in report.checks if c.status == 'WARN'],
    )
