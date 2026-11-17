"""plan_migration: step order, the symbolic target id, inverses, blocked steps and options."""

from __future__ import annotations

import pytest
from tests.migrate.conftest import (
    ACCESS_HOME_AUTO,
    IOT,
    PARKING,
    SRC,
    SWITCH_2,
    TEMP,
    TRUNK_HOME_AUTO,
    site,
)
from unifi_mapper.migrate.plan import TARGET_ID, Phase, StepStatus
from unifi_mapper.migrate.planner import (
    apply_overrides,
    choose_profile,
    plan_migration,
    replace_network,
)
from unifi_mapper.migrate.spec import MigrationSpec, SpecError


SPEC = MigrationSpec(temp_subnet=TEMP, parking_subnet=PARKING)


def kinds(plan, phase: Phase) -> list[str]:  # noqa: ANN001
    return [s.kind for s in plan.phase_steps(phase)]


def test_the_phases_run_in_the_runbook_order() -> None:
    plan = plan_migration(site(), SPEC)
    assert kinds(plan, Phase.PRESTAGE) == [
        'backup',
        'third-party-switches',
        'inform-host',
        'create-network',
        'tag-profile',
        'tag-profile',
        'tag-profile',
        'tag-profile',
        'assign-profile',
        'setting-add',
    ]
    assert kinds(plan, Phase.CUTOVER) == [
        'park-source',
        'promote-target',
        *['repoint-profile'] * 10,
        'repoint-override',
        'repoint-wlan',
        'repoint-setting',
        'repoint-setting',
        'repoint-setting',
        'repoint-fixed-ip',
        'repoint-fixed-ip',
        'repoint-fixed-ip',
        'firewall-policy',
    ]
    assert kinds(plan, Phase.CLEANUP) == ['remove-zone-member']
    assert plan.blocked() == []
    assert plan.source_clients_at_plan == 2


def test_create_network_copies_the_source_and_rebases_dhcp_into_the_temp_subnet() -> None:
    plan = plan_migration(site(), SPEC)
    create = next(s for s in plan.steps if s.kind == 'create-network')
    assert create.target.describe() == 'POST rest/networkconf'
    assert create.before == {}
    after = create.after
    assert (after['name'], after['vlan'], after['vlan_enabled']) == ('Home', 125, True)
    assert after['ip_subnet'] == TEMP
    assert (after['dhcpd_start'], after['dhcpd_stop']) == ('192.0.2.202', '192.0.2.243')
    assert after['dhcpd_enabled'] is True and after['purpose'] == 'corporate'
    assert 'attr_hidden_id' not in after and '_id' not in after
    assert create.inverse is not None and create.inverse.target.describe() == (
        f'DELETE rest/networkconf/{TARGET_ID}'
    )


def test_park_and_promote_are_adjacent_and_restore_each_other() -> None:
    plan = plan_migration(site(), SPEC)
    park, promote = plan.phase_steps(Phase.CUTOVER)[:2]
    assert park.target.describe() == f'PUT rest/networkconf/{SRC}'
    assert park.before == {
        'ip_subnet': '192.0.2.1/26',
        'dhcpd_enabled': True,
        'name': 'Home LAN',
        'dhcpd_start': '192.0.2.10',
        'dhcpd_stop': '192.0.2.51',
    }
    assert park.after['ip_subnet'] == PARKING and park.after['dhcpd_enabled'] is False
    assert park.after['name'] == 'Default-stub'
    assert park.inverse is not None and park.inverse.after == park.before
    assert promote.target.object_id == TARGET_ID
    assert promote.before['ip_subnet'] == TEMP
    assert promote.after == {
        'ip_subnet': '192.0.2.1/26',
        'dhcpd_start': '192.0.2.10',
        'dhcpd_stop': '192.0.2.51',
    }


def test_steps_name_the_target_symbolically() -> None:
    plan = plan_migration(site(), SPEC)
    wlan = next(s for s in plan.steps if s.kind == 'repoint-wlan')
    assert wlan.after == {'networkconf_id': TARGET_ID}
    assert wlan.before == {'networkconf_id': SRC}
    user = next(s for s in plan.steps if s.kind == 'repoint-fixed-ip')
    assert user.after == {'network_id': TARGET_ID}


def test_the_cutover_reads_what_the_prestage_left() -> None:
    plan = plan_migration(site(), SPEC)
    add = next(s for s in plan.steps if s.kind == 'setting-add')
    assert add.after['igmp_snooping']['network_ids'] == [SRC, IOT, TARGET_ID]
    assert add.after['igmp_snooping']['fast_leave_network_ids'] == [SRC, TARGET_ID]
    repoint = next(
        s for s in plan.steps if s.kind == 'repoint-setting' and s.key == 'setting:global_switch'
    )
    assert repoint.before == add.after
    assert repoint.after['igmp_snooping']['network_ids'] == [IOT, TARGET_ID]
    ips = next(s for s in plan.steps if s.key == 'setting:ips' and s.kind == 'repoint-setting')
    assert ips.after['dns_filters'][0]['network_id'] == TARGET_ID
    assert ips.after['enabled_networks'] == [TARGET_ID, IOT]


def test_tagged_trunks_carry_the_target_from_prestage_and_drop_the_source_at_cutover() -> None:
    plan = plan_migration(site(), SPEC)
    tag = next(s for s in plan.steps if s.kind == 'tag-profile')
    assert tag.after['tagged_networkconf_ids'][-1] == TARGET_ID
    pid = tag.target.object_id
    repoint = next(
        s for s in plan.steps if s.kind == 'repoint-profile' and s.target.object_id == pid
    )
    assert repoint.before == tag.after
    assert SRC not in repoint.after['tagged_networkconf_ids']
    assert TARGET_ID in repoint.after['tagged_networkconf_ids']


def test_unprofiled_ports_get_the_matching_explicit_profile() -> None:
    plan = plan_migration(site(), SPEC)
    [assign] = [s for s in plan.steps if s.kind == 'assign-profile']
    assert assign.target.describe() == f'PUT rest/device/{SWITCH_2}'
    assert assign.before == {'port_overrides': {'1': None, '2': None}}
    assert assign.after == {
        'port_overrides': {
            '1': {'portconf_id': TRUNK_HOME_AUTO},
            '2': {'portconf_id': TRUNK_HOME_AUTO},
        }
    }
    assert assign.inverse is not None
    assert assign.inverse.after == {'port_overrides': {'1': None, '2': None}}


def test_no_fitting_profile_blocks_the_step_with_a_reason() -> None:
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_overrides'].append(
        {'port_idx': 2, 'setting_preference': 'manual', 'autoneg': False, 'speed': 100}
    )
    plan = plan_migration(snap, SPEC)
    [assign] = [s for s in plan.steps if s.kind == 'assign-profile']
    assert assign.blocked is not None
    assert 'port 2: no editable profile' in assign.blocked and '100 Mbps pinned' in assign.blocked
    assert plan.blocked() == [assign]
    assert plan.summary()['prestage']['blocked'] == [assign.id]


def test_two_unlike_profiles_that_fit_equally_are_ambiguous() -> None:
    snap = site()
    twin = dict(next(p for p in snap.portconf if p['_id'] == TRUNK_HOME_AUTO))
    twin.update({'_id': '65b000000000000000000099', 'name': 'Twin', 'isolation': True})
    snap.portconf.append(twin)
    original = next(p for p in snap.portconf if p['_id'] == TRUNK_HOME_AUTO)
    original['isolation'] = False
    inherited = next(p for p in snap.portconf if p['_id'] == '65b000000000000000000001')
    inherited.pop('isolation', None)
    chosen, reason = choose_profile(snap.portconf, SRC, inherited, None, {}, {})
    assert chosen is None and '2 profiles fit equally' in reason


def test_identical_twins_are_interchangeable() -> None:
    snap = site()
    twin = dict(next(p for p in snap.portconf if p['_id'] == TRUNK_HOME_AUTO))
    twin.update({'_id': '65b000000000000000000099', 'name': 'A twin'})
    snap.portconf.append(twin)
    inherited = next(p for p in snap.portconf if p['_id'] == '65b000000000000000000001')
    chosen, _ = choose_profile(snap.portconf, SRC, inherited, None, {}, {TRUNK_HOME_AUTO: 3})
    assert chosen is not None and chosen['_id'] == TRUNK_HOME_AUTO


def test_poe_off_is_unfit_for_a_port_powering_a_device() -> None:
    snap = site()
    profile = next(p for p in snap.portconf if p['_id'] == TRUNK_HOME_AUTO)
    profile['poe_mode'] = 'off'
    inherited = next(p for p in snap.portconf if p['_id'] == '65b000000000000000000001')
    chosen, _ = choose_profile(snap.portconf, SRC, inherited, None, {'poe_good': True}, {})
    assert chosen is None


def test_assign_profile_option_forces_the_choice_and_is_checked() -> None:
    plan = plan_migration(site(), SPEC, assign_profile_id=ACCESS_HOME_AUTO)
    [assign] = [s for s in plan.steps if s.kind == 'assign-profile']
    assert assign.after['port_overrides']['1'] == {'portconf_id': ACCESS_HOME_AUTO}
    with pytest.raises(ValueError, match='not an editable profile'):
        plan_migration(site(), SPEC, assign_profile_id='65b000000000000000000010')


def test_cleanup_options_add_deletes_and_renames() -> None:
    plan = plan_migration(site(), SPEC, include_deletes=True, include_renames=True)
    cleanup = plan.phase_steps(Phase.CLEANUP)
    deletes = [s for s in cleanup if s.kind == 'delete-profile']
    renames = [s for s in cleanup if s.kind == 'rename-profile']
    deleted = {s.target.object_id for s in deletes}
    assert TRUNK_HOME_AUTO not in deleted  # prestage assigns it
    assert ACCESS_HOME_AUTO not in deleted  # in use
    assert deleted == {
        '65b000000000000000000006',
        '65b000000000000000000007',
        '65b00000000000000000000e',
    }
    assert all(s.optional and s.inverse and s.inverse.kind == 'restore-profile' for s in deletes)
    names = {s.after['name'] for s in renames}
    assert 'Trunk VLAN 125 Home Auto' in names and 'Access Port VLAN 125 Home Auto' in names
    assert all('VLAN 10 CCTV' not in n for n in names)


def test_every_step_is_sealed_and_manual_steps_are_marked() -> None:
    plan = plan_migration(site(), SPEC)
    assert all(s.intact() for s in plan.steps)
    assert all(s.status is StepStatus.MANUAL for s in plan.steps if s.manual)
    assert all(s.inverse is not None for s in plan.steps if not s.manual)
    ids = [s.id for s in plan.steps]
    assert len(ids) == len(set(ids)) and ids[0] == 'prestage-01-backup'
    plan.steps[3].before['x'] = 1
    assert not plan.steps[3].intact()


def test_a_bad_spec_is_refused() -> None:
    with pytest.raises(SpecError):
        plan_migration(site(), MigrationSpec(target_vid=20, temp_subnet=TEMP))


def test_no_firewall_read_means_no_policy_items_and_a_generic_zone_item() -> None:
    plan = plan_migration(site(firewall_policies=None, firewall_zones=None), SPEC)
    assert 'firewall-policy' not in kinds(plan, Phase.CUTOVER)
    [zone] = plan.phase_steps(Phase.CLEANUP)
    assert 'its firewall zone' in zone.title


def test_replace_network_and_apply_overrides() -> None:
    assert replace_network({SRC: [SRC, 'x', TARGET_ID]}, SRC, TARGET_ID) == {
        TARGET_ID: ['x', TARGET_ID]
    }
    device = {'port_overrides': [{'port_idx': 1, 'a': 1, 'b': 2}]}
    apply_overrides(device, {'1': {'b': None, 'c': 3}, '2': {'portconf_id': 'p'}})
    assert device['port_overrides'] == [
        {'port_idx': 1, 'a': 1, 'c': 3},
        {'port_idx': 2, 'setting_preference': 'manual', 'portconf_id': 'p'},
    ]
    apply_overrides(device, {'2': None})
    assert [e['port_idx'] for e in device['port_overrides']] == [1]


def test_an_override_with_a_tagged_source_is_tagged_then_repointed() -> None:
    snap = site()
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    second['port_overrides'][1]['tagged_networkconf_ids'] = [SRC]
    plan = plan_migration(snap, SPEC)
    tag = next(s for s in plan.steps if s.kind == 'tag-override')
    assert tag.after == {'port_overrides': {'4': {'tagged_networkconf_ids': [SRC, TARGET_ID]}}}
    repoint = next(s for s in plan.steps if s.kind == 'repoint-override')
    assert repoint.after['port_overrides']['4'] == {'tagged_networkconf_ids': [TARGET_ID]}
    assert repoint.after['port_overrides']['3'] == {'native_networkconf_id': TARGET_ID}


def test_network_11_shape_matches_on_the_port_row() -> None:
    """No built-in All profile is served and the row leaves tagged_vlan_mgmt out."""
    snap = site()
    snap.portconf = [p for p in snap.portconf if not p.get('attr_hidden_id')]
    second = next(d for d in snap.device if d['_id'] == SWITCH_2)
    for port in second['port_table'][:2]:
        del port['portconf_id']
    plan = plan_migration(snap, SPEC)
    [assign] = [s for s in plan.steps if s.kind == 'assign-profile']
    assert assign.blocked is None
    assert assign.after['port_overrides']['1'] == {'portconf_id': TRUNK_HOME_AUTO}


def test_fixed_ips_bound_by_address_get_no_step() -> None:
    users = [{'_id': 'u1', 'use_fixedip': True, 'fixed_ip': '192.0.2.30', 'name': 'x'}]
    plan = plan_migration(site(user=users), SPEC)
    assert 'repoint-fixed-ip' not in kinds(plan, Phase.CUTOVER)


def test_a_client_network_override_is_repointed_at_cutover() -> None:
    users = [
        {
            '_id': 'u1',
            'name': 'pinned',
            'virtual_network_override_enabled': True,
            'virtual_network_override_id': SRC,
        }
    ]
    plan = plan_migration(site(user=users), SPEC)
    [step] = [s for s in plan.steps if s.kind == 'repoint-client-override']
    assert step.after == {'virtual_network_override_id': TARGET_ID}


def test_fields_holding_the_gateway_address_move_with_the_subnet() -> None:
    snap = site()
    source = next(n for n in snap.networkconf if n['_id'] == SRC)
    source.update(
        {'dhcpd_gateway': '192.0.2.1', 'dhcpd_dns_1': '192.0.2.1', 'dhcpd_ntp_1': '192.0.2.2'}
    )
    plan = plan_migration(snap, SPEC)
    create = next(s for s in plan.steps if s.kind == 'create-network')
    assert create.after['dhcpd_gateway'] == '192.0.2.193'
    assert create.after['dhcpd_dns_1'] == '192.0.2.193'
    assert create.after['dhcpd_ntp_1'] == '192.0.2.2'  # a host: on-link again after promote
    assert any('dhcpd_ntp_1' in n for n in create.notes)
    park, promote = plan.phase_steps(Phase.CUTOVER)[:2]
    assert park.after['dhcpd_dns_1'] == '198.51.100.193'
    assert promote.after['dhcpd_dns_1'] == '192.0.2.1'


def test_identity_fields_are_never_copied_to_the_target() -> None:
    snap = site()
    source = next(n for n in snap.networkconf if n['_id'] == SRC)
    source.update({'legacy_id': 'L', 'external_id': 'E', 'ipv6_pd_prefixid': '1'})
    create = next(s for s in plan_migration(snap, SPEC).steps if s.kind == 'create-network')
    assert not {'legacy_id', 'external_id', 'ipv6_pd_prefixid'} & set(create.after)
    assert any('ipv6_pd_prefixid' in n for n in create.notes)
