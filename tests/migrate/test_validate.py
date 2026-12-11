"""The check sets: each check's PASS and FAIL (or WARN), over snapshots built offline."""

from __future__ import annotations

import copy
import os
import pytest
import time
from pathlib import Path
from tests.migrate.conftest import ACCESS_HOME_AUTO, MGMT, PARKING, SRC, SWITCH_2, TEMP, site
from typing import Any
from unifi_mapper.migrate import validate
from unifi_mapper.migrate.plan import MigrationPlan, Phase, StepStatus, resolve_symbols
from unifi_mapper.migrate.planner import apply_overrides, plan_migration
from unifi_mapper.migrate.snapshot import Gap, Snapshot
from unifi_mapper.migrate.spec import MigrationSpec
from unifi_mapper.migrate.validate import (
    Report,
    admin_seat_check,
    post_cleanup,
    post_cutover,
    post_prestage,
    preflight,
    record,
)


SPEC = MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING)
TARGET = '65a0000000000000000000ff'
SEAT = ['198.51.100.200']


def checks(report: Report) -> dict[str, str]:
    return {c.name: c.status for c in report.checks}


def evidence(report: Report, name: str) -> str:
    return next(c.evidence for c in report.checks if c.name == name)


def simulate(snapshot: Snapshot, plan: MigrationPlan, *phases: Phase) -> Snapshot:
    """``snapshot`` as the controller would hold it after ``phases``; marks their steps done."""
    data = copy.deepcopy(snapshot.model_dump())
    rows = {
        'networkconf': data['networkconf'],
        'portconf': data['portconf'],
        'wlanconf': data['wlanconf'],
        'setting': data['setting'],
        'user': data['user'],
        'device': data['device'],
    }
    for step in plan.steps:
        if step.phase not in phases or step.manual:
            continue
        step.status = StepStatus.DONE
        after = resolve_symbols(step.after, TARGET)
        target = step.target
        if step.kind == 'create-network':
            rows['networkconf'].append({**after, '_id': TARGET})
            for zone in data['firewall_zones'] or []:
                if SRC in zone['network_ids']:
                    zone['network_ids'].append(TARGET)
            continue
        if target.method == 'DELETE':
            oid = resolve_symbols(target.object_id, TARGET)
            rows[target.collection].remove(
                next(r for r in rows[target.collection] if r['_id'] == oid)
            )
            continue
        oid = resolve_symbols(target.object_id, TARGET)
        obj = next(r for r in rows[target.collection] if r['_id'] == oid)
        if target.collection == 'device':
            apply_overrides(obj, after['port_overrides'])
        else:
            obj.update(after)
    if Phase.CUTOVER in phases:
        for client in data['sta']:
            client['network_id'] = TARGET
    return Snapshot.model_validate(data)


def test_preflight_on_the_recorded_site_has_no_fail() -> None:
    report = preflight(site(), SPEC, addresses=SEAT)
    assert report.status == 'WARN'  # the backup is not readable; nothing fails
    status = checks(report)
    assert status['spec'] == 'PASS'
    assert status['device management'] == 'PASS'
    assert status["firewall policy 'Home to IoT'"] == 'WARN'
    assert status['controller backup'] == 'WARN'
    assert status['admin seat'] == 'PASS'
    assert status['plan'] == 'PASS'
    assert 'Lab Switch 4-port port 2 [desktop]' in evidence(report, 'un-profiled ports')
    assert '(uplink)' in evidence(report, 'un-profiled ports')
    assert report.counts is not None and report.counts['fixed_ips'] == 3
    assert 'trunks that list the source' in status


def test_preflight_fails_a_bad_spec_and_a_device_managing_on_the_source() -> None:
    snap = site()
    snap.device[0]['mgmt_network_id'] = SRC
    report = preflight(snap, MigrationSpec(target_vid=20, temp_subnet=TEMP), addresses=SEAT)
    status = checks(report)
    assert status['spec'] == 'FAIL' and status['device management'] == 'FAIL'
    assert report.status == 'FAIL'
    assert 'plan' not in status  # an invalid spec cannot be planned


def test_preflight_warns_for_an_address_inferred_management() -> None:
    snap = site()
    del snap.device[0]['mgmt_network_id']
    assert checks(preflight(snap, SPEC, addresses=SEAT))['device management'] == 'WARN'


def test_preflight_fails_a_blocked_step() -> None:
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_overrides'].append({'port_idx': 2, 'autoneg': False, 'speed': 100})
    report = preflight(snap, SPEC, addresses=SEAT)
    assert checks(report)['plan'] == 'FAIL'
    assert any(c.name.startswith('step prestage-') and c.status == 'FAIL' for c in report.checks)


def test_preflight_fails_a_bad_assign_profile() -> None:
    report = preflight(site(), SPEC, addresses=SEAT, assign_profile_id='nope')
    assert checks(report)['plan'] == 'FAIL'


def test_preflight_firewall_and_gaps_and_version() -> None:
    snap = site(firewall_policies=None, controller_version=None)
    snap.gaps.append(Gap(endpoint='v2 firewall-policies', error='HTTP 404'))
    status = checks(preflight(snap, SPEC, addresses=SEAT))
    assert status['firewall policies'] == 'WARN'
    assert status['controller version'] == 'WARN'
    assert status['read v2 firewall-policies'] == 'WARN'
    clean = site(firewall_policies=[])
    assert checks(preflight(clean, SPEC, addresses=SEAT))['firewall policies'] == 'PASS'


def test_preflight_backup_age(tmp_path: Path) -> None:
    backup = tmp_path / 'site.unf'
    backup.write_bytes(b'x')
    fresh = preflight(site(), SPEC, addresses=SEAT, backup=backup)
    assert checks(fresh)['controller backup'] == 'PASS'
    old = time.time() - 3 * 24 * 3600
    os.utime(backup, (old, old))
    assert (
        checks(preflight(site(), SPEC, addresses=SEAT, backup=backup))['controller backup']
        == 'WARN'
    )
    missing = preflight(site(), SPEC, addresses=SEAT, backup=tmp_path / 'none.unf')
    assert 'does not exist' in evidence(missing, 'controller backup')


def test_preflight_without_a_default_network() -> None:
    snap = site()
    snap.networkconf = [n for n in snap.networkconf if n['_id'] != SRC]
    report = preflight(snap, SPEC, addresses=SEAT)
    assert checks(report)['source network'] == 'FAIL'


def test_admin_seat() -> None:
    report = Report(phase='preflight')
    admin_seat_check(report, ['192.0.2.20'], '192.0.2.1/26')
    admin_seat_check(report, [], '192.0.2.1/26')
    admin_seat_check(report, ['192.0.2.20', '198.51.100.9'], '192.0.2.1/26')
    assert [c.status for c in report.checks] == ['WARN', 'WARN', 'PASS']


def test_local_addresses_parse_ifconfig(monkeypatch: pytest.MonkeyPatch) -> None:
    class Done:
        stdout = 'lo0: flags\n\tinet 127.0.0.1 netmask\nen0: flags\n\tinet 198.51.100.7 netmask\n'

    monkeypatch.setattr(validate.subprocess, 'run', lambda *a, **k: Done())
    assert validate.local_ipv4_addresses() == ['198.51.100.7']

    def missing(*_a: object, **_k: object) -> Any:
        raise OSError('no ifconfig')

    monkeypatch.setattr(validate.subprocess, 'run', missing)
    monkeypatch.setattr(
        validate.socket, 'getaddrinfo', lambda *a, **k: [(0, 0, 0, '', ('203.0.113.4', 0))]
    )
    assert validate.local_ipv4_addresses() == ['203.0.113.4']


def test_post_prestage_passes_after_the_phase() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, Phase.PRESTAGE)
    report = post_prestage(after, plan)
    assert report.status == 'PASS', [c for c in report.checks if c.status != 'PASS']


def test_post_prestage_fails_when_nothing_ran() -> None:
    plan = plan_migration(site(), SPEC)
    report = post_prestage(site(), plan)
    status = checks(report)
    assert status['prestage steps'] == 'FAIL'
    assert status['target network'] == 'FAIL'
    assert status['every port has a profile'] == 'FAIL'


def test_post_prestage_finds_a_copy_difference_a_zone_and_a_missing_tag() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, Phase.PRESTAGE)
    target = next(n for n in after.networkconf if n['_id'] == TARGET)
    target['igmp_snooping'] = True
    target['ip_subnet'] = PARKING
    for zone in after.firewall_zones or []:
        if TARGET in zone['network_ids']:
            zone['network_ids'].remove(TARGET)
    trunk = next(p for p in after.portconf if p['name'] == 'Trunk VLAN 255 Management')
    trunk['tagged_networkconf_ids'].remove(TARGET)
    after.device[0]['state'] = 0
    status = checks(post_prestage(after, plan))
    assert status['target copies the source'] == 'FAIL'
    assert status['target network'] == 'FAIL'
    assert status['firewall zone'] == 'FAIL'
    assert status['trunks carry the target'] == 'FAIL'
    assert status['devices connected'] == 'FAIL'
    unread = simulate(site(firewall_zones=None), plan, Phase.PRESTAGE)
    assert checks(post_prestage(unread, plan))['firewall zone'] == 'WARN'


def test_post_cutover_passes_after_the_phase() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, Phase.PRESTAGE, Phase.CUTOVER)
    plan.inform_gap_s = 1.5
    report = post_cutover(after, plan)
    assert report.status == 'WARN'  # the firewall policy still names the source
    status = checks(report)
    assert status['nothing references the source'] == 'PASS'
    assert status['source parked'] == 'PASS' and status['target promoted'] == 'PASS'
    assert status['clients on the source'] == 'PASS'
    assert status['clients on the target'] == 'PASS'
    assert status['inform gap'] == 'PASS'


def test_post_cutover_fails_what_is_left_behind() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, Phase.PRESTAGE)  # the cutover never ran
    status = checks(post_cutover(after, plan, client_tolerance=0))
    assert status['cutover steps'] == 'FAIL'
    assert status['source parked'] == 'FAIL'
    assert status['target promoted'] == 'FAIL'
    assert status['clients on the source'] == 'FAIL'
    assert status['clients on the target'] == 'WARN'
    assert status['nothing references the source'] == 'FAIL'
    assert status['inform gap'] == 'WARN'


def test_post_cutover_without_the_target_or_the_source() -> None:
    plan = plan_migration(site(), SPEC)
    snap = site()
    snap.networkconf = [n for n in snap.networkconf if n['_id'] != SRC]
    status = checks(post_cutover(snap, plan))
    assert status['source parked'] == 'FAIL' and status['target promoted'] == 'FAIL'


def test_post_cleanup_passes_and_finds_drift() -> None:
    plan = plan_migration(site(), SPEC, include_deletes=True, include_renames=True)
    after = simulate(site(firewall_policies=[]), plan, *Phase)
    for zone in after.firewall_zones or []:
        if SRC in zone['network_ids']:
            zone['network_ids'].remove(SRC)
    report = post_cleanup(after, plan)
    assert report.status == 'PASS', [c for c in report.checks if c.status != 'PASS']
    profile = next(p for p in after.portconf if p['_id'] == ACCESS_HOME_AUTO)
    profile['name'] = 'renamed by hand'
    after.firewall_zones[0]['network_ids'].append(SRC)  # type: ignore[index]
    status = checks(post_cleanup(after, plan))
    assert status['every done step holds'] == 'FAIL'
    assert status['stub out of its zone'] == 'WARN'


def test_post_cleanup_warns_about_unused_target_profiles() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, *Phase)
    assert checks(post_cleanup(after, plan))['unused target profiles'] == 'WARN'


def test_record_keeps_the_outcome_on_the_plan() -> None:
    plan = plan_migration(site(), SPEC)
    report = post_prestage(site(), plan)
    record(plan, report, 'at')
    kept = plan.checks['post-prestage']
    assert kept.status == 'FAIL' and kept.fails and kept.at == 'at'
    assert report.as_dict()['status'] == 'FAIL'


def test_management_network_is_ignored_for_other_ids() -> None:
    snap = site()
    snap.device[0]['mgmt_network_id'] = MGMT
    assert checks(preflight(snap, SPEC, addresses=SEAT))['device management'] == 'PASS'


def test_preflight_warns_about_customize_trunks_with_no_vlan_list() -> None:
    snap = site()
    trunk = next(p for p in snap.portconf if p['_id'] == '65b000000000000000000008')
    trunk['tagged_networkconf_ids'] = []
    trunk['tagged_vlan_mgmt'] = 'auto'
    snap.device[0]['port_overrides'][2]['portconf_id'] = trunk['_id']
    report = preflight(snap, SPEC, addresses=SEAT)
    assert checks(report)['trunks of unclear reach'] == 'WARN'
    assert "'Trunk VLAN 255 Management' (1 port(s))" in evidence(report, 'trunks of unclear reach')


def test_post_cutover_checks_reserved_clients_kept_their_address() -> None:
    plan = plan_migration(site(), SPEC)
    after = simulate(site(), plan, Phase.PRESTAGE, Phase.CUTOVER)
    after.user.append(
        {
            '_id': 'u9',
            'mac': '02:00:00:00:00:0b',
            'use_fixedip': True,
            'fixed_ip': '192.0.2.50',
            'name': 'laptop',
        }
    )
    report = post_cutover(after, plan)
    assert checks(report)['fixed IPs honoured'] == 'PASS'
    after.user[-1]['fixed_ip'] = '192.0.2.49'
    report = post_cutover(after, plan)
    assert checks(report)['fixed IPs honoured'] == 'WARN'
    assert '192.0.2.50 not 192.0.2.49' in evidence(report, 'fixed IPs honoured')


def test_preflight_names_the_autobackup_schedule() -> None:
    snap = site()
    snap.setting.append(
        {
            '_id': 's',
            'key': 'super_mgmt',
            'autobackup_enabled': True,
            'autobackup_cron_expr': '30 0 * * *',
        }
    )
    report = preflight(snap, SPEC, addresses=SEAT)
    assert 'autobackup is on, 30 0 * * *' in evidence(report, 'controller backup')
