"""Tests for the read-only RouterOS reader: config, client guard, collection and verification.

Everything runs against the in-process fake in ``fake_routeros.py`` (a ``requests`` adapter
mounted on the client's session); no test opens a socket.
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr
from tests.routeros.fake_routeros import (
    BASE_URL,
    CRS_MAC,
    MGMT_PEER,
    NAS_NIC_A,
    NAS_NIC_B,
    PASSWORD,
    TABLES,
    UPLINK_PEER,
    USER,
    fake_routeros,
)
from unifi_mapper.core.utils.errors import ErrorCodes
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.routeros.client import RouterOSClient, RouterOSError, assert_read_only
from unifi_mapper.routeros.collect import (
    collect_overview,
    expand_vlan_spec,
    merge_links,
    rate_to_mbps,
    ros_bool,
    ros_int,
    split_list,
)
from unifi_mapper.routeros.config import RouterOSConfig, normalise_base_url
from unifi_mapper.routeros.verify import LinkExpectation, verify_links


def _config(base_url: str = BASE_URL, **overrides: object) -> RouterOSConfig:
    values: dict[str, object] = {
        'base_url': base_url,
        'username': USER,
        'password': SecretStr(PASSWORD),
        'timeout': 5,
    }
    values.update(overrides)
    return RouterOSConfig(**values)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


def test_from_env_reads_url_user_password_and_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('ROUTEROS_URL', 'https://192.0.2.252')
    monkeypatch.setenv('ROUTEROS_USERNAME', 'reader')
    monkeypatch.setenv('ROUTEROS_PASSWORD', 'unit-test-reader-value')
    monkeypatch.setenv('ROUTEROS_VERIFY_SSL', 'TRUE')
    monkeypatch.setenv('ROUTEROS_TIMEOUT', '2.5')
    config = RouterOSConfig.from_env()
    assert config.base_url == 'https://192.0.2.252'
    assert config.host == '192.0.2.252'
    assert config.username == 'reader'
    assert config.password.get_secret_value() == 'unit-test-reader-value'
    assert config.verify_ssl is True
    assert config.timeout == 2.5
    assert config.transport_security == 'verified'
    assert 'unit-test-reader-value' not in repr(config)


def test_from_env_refuses_plain_http_without_the_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP basic auth over plain http sends the password in clear text: opt in to it."""
    monkeypatch.setenv('ROUTEROS_URL', 'http://192.0.2.252')
    monkeypatch.setenv('ROUTEROS_USERNAME', 'reader')
    monkeypatch.setenv('ROUTEROS_PASSWORD', 'unit-test-reader-value')
    monkeypatch.delenv('ROUTEROS_ALLOW_HTTP', raising=False)
    with pytest.raises(ValueError, match='ROUTEROS_ALLOW_HTTP') as info:
        RouterOSConfig.from_env()
    assert '192.0.2.252' not in str(info.value)  # names the variable, never a value
    assert 'unit-test-reader-value' not in str(info.value)
    monkeypatch.setenv('ROUTEROS_ALLOW_HTTP', 'false')
    with pytest.raises(ValueError, match='ROUTEROS_ALLOW_HTTP'):
        RouterOSConfig.from_env()


def test_from_env_accepts_plain_http_with_the_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('ROUTEROS_URL', 'http://192.0.2.252/rest/')
    monkeypatch.setenv('ROUTEROS_USERNAME', 'reader')
    monkeypatch.setenv('ROUTEROS_PASSWORD', 'unit-test-reader-value')
    monkeypatch.setenv('ROUTEROS_ALLOW_HTTP', 'True')
    config = RouterOSConfig.from_env()
    assert config.base_url == 'http://192.0.2.252'
    assert config.transport_security == 'none'


@pytest.mark.parametrize(
    ('base_url', 'verify_ssl', 'expected'),
    [
        ('https://192.0.2.252', True, 'verified'),
        ('https://192.0.2.252', False, 'unverified'),
        ('http://192.0.2.252', False, 'none'),
        ('http://192.0.2.252', True, 'none'),
    ],
)
def test_transport_security(base_url: str, verify_ssl: bool, expected: str) -> None:
    assert _config(base_url, verify_ssl=verify_ssl).transport_security == expected


def test_from_env_accepts_a_bare_host_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('ROUTEROS_URL', '192.0.2.252:8443')
    monkeypatch.setenv('ROUTEROS_USERNAME', 'reader')
    monkeypatch.setenv('ROUTEROS_PASSWORD', 'unit-test-reader-value')
    monkeypatch.delenv('ROUTEROS_VERIFY_SSL', raising=False)
    monkeypatch.delenv('ROUTEROS_TIMEOUT', raising=False)
    config = RouterOSConfig.from_env()
    assert config.base_url == 'https://192.0.2.252:8443'
    assert config.verify_ssl is False
    assert config.transport_security == 'unverified'
    assert config.timeout == 10.0


@pytest.mark.parametrize(
    ('missing', 'expected'),
    [
        ('ROUTEROS_URL', 'ROUTEROS_URL'),
        ('ROUTEROS_USERNAME', 'ROUTEROS_USERNAME'),
        ('ROUTEROS_PASSWORD', 'ROUTEROS_PASSWORD'),
    ],
)
def test_from_env_names_the_missing_variable(
    monkeypatch: pytest.MonkeyPatch, missing: str, expected: str
) -> None:
    for key, value in (
        ('ROUTEROS_URL', 'https://192.0.2.252'),
        ('ROUTEROS_USERNAME', 'reader'),
        ('ROUTEROS_PASSWORD', 'unit-test-reader-value'),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.delenv(missing)
    with pytest.raises(ValueError, match=expected):
        RouterOSConfig.from_env()


def test_from_env_rejects_a_bad_timeout_without_echoing_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('ROUTEROS_URL', 'https://192.0.2.252')
    monkeypatch.setenv('ROUTEROS_USERNAME', 'reader')
    monkeypatch.setenv('ROUTEROS_PASSWORD', 'unit-test-reader-value')
    monkeypatch.setenv('ROUTEROS_TIMEOUT', 'soon')
    with pytest.raises(ValueError, match='ROUTEROS_TIMEOUT must be a number'):
        RouterOSConfig.from_env()
    monkeypatch.setenv('ROUTEROS_TIMEOUT', '0')
    with pytest.raises(ValueError, match='greater than zero'):
        RouterOSConfig.from_env()


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('192.0.2.1', 'https://192.0.2.1'),
        ('192.0.2.1:8443', 'https://192.0.2.1:8443'),
        ('http://192.0.2.1/rest/', 'http://192.0.2.1'),
        (' https://switch.example.test/ ', 'https://switch.example.test'),
    ],
)
def test_normalise_base_url(value: str, expected: str) -> None:
    assert normalise_base_url(value) == expected


# ---------------------------------------------------------------------------
# client: read-only guard and error mapping
# ---------------------------------------------------------------------------


def test_only_get_and_one_shot_monitor_pass_the_guard() -> None:
    assert_read_only('GET', '/rest/interface', None)
    assert_read_only(
        'POST', '/rest/interface/ethernet/monitor', {'numbers': 'ether1', 'once': 'true'}
    )
    with pytest.raises(ReadOnlyViolation):
        assert_read_only('POST', '/rest/interface/ethernet/monitor', {'numbers': 'ether1'})
    with pytest.raises(ReadOnlyViolation):
        assert_read_only('POST', '/rest/interface/ethernet/set', {'numbers': 'ether1'})
    for method in ('PUT', 'PATCH', 'DELETE'):
        with pytest.raises(ReadOnlyViolation):
            assert_read_only(method, '/rest/interface/ethernet', {})


def test_client_refuses_writes_before_any_io() -> None:
    with fake_routeros() as (session, seen):
        with RouterOSClient(_config(), session=session) as ros:
            with pytest.raises(ReadOnlyViolation):
                ros._request('PUT', '/rest/interface/ethernet/*1', json_body={'disabled': 'true'})
            with pytest.raises(ReadOnlyViolation):
                ros._request('POST', '/rest/interface/ethernet/set', json_body={'.id': '*1'})
            assert ros.request_audit == []
        assert seen == []


def test_client_get_and_monitor_hit_the_rest_paths_with_basic_auth() -> None:
    with fake_routeros() as (session, seen):
        with RouterOSClient(_config(), session=session) as ros:
            rows = ros.get('interface/ethernet')
            assert [r['name'] for r in rows] == ['ether1', 'ether2', 'ether3', 'ether4', 'ether5']
            sample = ros.monitor('interface/ethernet', 'ether1,ether3')
            assert [r['name'] for r in sample] == ['ether1', 'ether3']
            assert ros.request_audit == [
                'GET /rest/interface/ethernet',
                'POST /rest/interface/ethernet/monitor',
            ]
        assert [m for m, _ in seen] == ['GET', 'POST']


def test_client_maps_auth_failure_without_the_password() -> None:
    with fake_routeros() as (session, _seen):
        bad = _config(password=SecretStr('wrong-value-for-the-test'))
        with RouterOSClient(bad, session=session) as ros:
            with pytest.raises(RouterOSError) as info:
                ros.get('system/identity')
    assert info.value.code == ErrorCodes.AUTHENTICATION_FAILED
    assert info.value.status == 401
    assert 'wrong-value-for-the-test' not in str(info.value)
    assert 'reader' in str(info.value)


def test_client_maps_not_found_and_unreachable() -> None:
    with fake_routeros() as (session, _seen):
        with RouterOSClient(_config(), session=session) as ros:
            with pytest.raises(RouterOSError) as info:
                ros.get('no/such/menu')
            assert info.value.code == ErrorCodes.API_ERROR
            assert info.value.status == 404
            assert 'no/such/menu' in str(info.value)
    with fake_routeros(unreachable=True) as (session, _seen):
        with RouterOSClient(_config(), session=session) as ros:
            with pytest.raises(RouterOSError) as info:
                ros.get('system/identity')
    assert info.value.code == ErrorCodes.CONTROLLER_UNREACHABLE


# ---------------------------------------------------------------------------
# coercion helpers
# ---------------------------------------------------------------------------


def test_coercion_helpers() -> None:
    assert ros_bool('true') is True and ros_bool('FALSE') is False and ros_bool('maybe') is None
    assert ros_bool(True) is True and ros_bool(None) is None
    assert ros_int('12') == 12 and ros_int(7) == 7
    assert ros_int('x') is None and ros_int(True) is None
    assert rate_to_mbps('10Gbps') == 10000
    assert rate_to_mbps('2.5Gbps') == 2500
    assert rate_to_mbps('5Gbps') == 5000
    assert rate_to_mbps('100Mbps') == 100
    assert rate_to_mbps('1Gbps') == 1000
    assert rate_to_mbps(None) is None and rate_to_mbps('no-link') is None
    assert split_list('ether1, ether2,,bridge') == ['ether1', 'ether2', 'bridge']
    assert split_list(None) == [] and split_list(['a', ' b ']) == ['a', 'b']
    assert expand_vlan_spec('10,20-22') == {10, 20, 21, 22}
    assert expand_vlan_spec('4090-5000') == {4090, 4091, 4092, 4093, 4094}
    assert expand_vlan_spec('x,30-20') == set()


# ---------------------------------------------------------------------------
# collection
# ---------------------------------------------------------------------------


def test_collect_overview_merges_every_table_per_interface() -> None:
    with fake_routeros() as (session, seen):
        with RouterOSClient(_config(), session=session) as ros:
            overview = collect_overview(ros, now=lambda: 1_800_000_000.0)

    assert overview.errors == []
    assert overview.identity.name == 'crs-test'
    assert overview.identity.model == 'CRS304-4XG-IN'
    assert overview.identity.version == '7.16.1 (stable)'
    assert overview.identity.cpu_load == 3
    assert [b.protocol_mode for b in overview.bridges] == ['rstp']
    assert overview.bridges[0].vlan_filtering is True
    assert overview.bridges[0].ports == ['ether1', 'ether2', 'ether3', 'ether4']
    assert [v.vlan_ids for v in overview.bridge_vlans] == ['255', '1']

    ether1 = overview.link('ether1')
    assert ether1 is not None
    assert ether1.running is True and ether1.link_status == 'link-ok'
    assert ether1.rate == '10Gbps' and ether1.rate_mbps == 10000
    assert ether1.auto_negotiation is True and ether1.negotiation == 'done'
    assert ether1.bridge == 'bridge' and ether1.pvid == 1
    assert ether1.stp_role == 'root-port' and ether1.stp_forwarding is True
    assert ether1.tagged_vlans() == {255} and ether1.untagged_vlans() == {1}
    assert [h.mac for h in ether1.hosts] == [UPLINK_PEER]
    assert ether1.neighbour is not None
    assert ether1.neighbour.identity == 'Flex XG A'
    assert ether1.neighbour.interface_name == 'te4'
    assert ether1.neighbour.mac == UPLINK_PEER
    assert ether1.link_downs == 3 and ether1.comment == 'uplink to Flex XG A'

    ether3 = overview.link('ether3')
    assert ether3 is not None
    assert ether3.rate_mbps == 5000 and ether3.auto_negotiation is False
    assert ether3.configured_speed == '10G-baseT'
    assert ether3.pvid == 255 and ether3.untagged_vlans() == {255}
    assert ether3.tagged_vlans() == set()
    assert [h.mac for h in ether3.hosts] == [NAS_NIC_B]

    ether4 = overview.link('ether4')
    assert ether4 is not None
    assert ether4.running is False and ether4.link_status == 'no-link' and ether4.rate_mbps is None
    assert ether4.tagged_vlans() == set(), 'configured tagged; current-tagged omits a down port'

    ether5 = overview.link('ether5')
    assert ether5 is not None
    assert ether5.bridge is None and ether5.pvid is None
    assert ether5.addresses == ['192.0.2.252/24']
    assert ether5.neighbour is not None and ether5.neighbour.mac == MGMT_PEER

    assert overview.link('bridge') is None, 'only ethernet interfaces become link views'
    assert overview.link('nope') is None
    assert 'POST /rest/interface/ethernet/monitor' in overview.request_audit
    assert all(m in ('GET', 'POST') for m, _ in seen)
    assert set(overview.raw) >= {'interface', 'interface/ethernet', 'interface/bridge/port'}
    assert overview.host == '192.0.2.252'
    assert overview.transport_security == 'none'  # the fake answers on http://
    assert overview.collected_at.startswith('2027-')  # 1_800_000_000 is January 2027


def test_collect_overview_records_a_failed_table_and_keeps_the_rest() -> None:
    tables = {k: v for k, v in TABLES.items() if k != 'ip/neighbor'}
    with fake_routeros(tables) as (session, _seen):
        with RouterOSClient(_config(), session=session) as ros:
            overview = collect_overview(ros)
    assert [e.section for e in overview.errors] == ['ip/neighbor']
    assert 'API_ERROR' in overview.errors[0].error
    ether1 = overview.link('ether1')
    assert ether1 is not None and ether1.neighbour is None and ether1.rate_mbps == 10000


def test_collect_overview_raises_on_refused_credentials_or_an_unreachable_device() -> None:
    """One clear error, not an overview made of twelve recorded failures."""
    with fake_routeros() as (session, seen):
        bad = _config(password=SecretStr('wrong-value'))
        with RouterOSClient(bad, session=session) as ros:
            with pytest.raises(RouterOSError) as info:
                collect_overview(ros)
        assert info.value.code == ErrorCodes.AUTHENTICATION_FAILED
        assert len(seen) == 1, 'it stopped at the first refused read'
    with fake_routeros(unreachable=True) as (session, _seen):
        with RouterOSClient(_config(), session=session) as ros:
            with pytest.raises(RouterOSError) as info:
                collect_overview(ros)
    assert info.value.code == ErrorCodes.CONTROLLER_UNREACHABLE


def test_collect_overview_monitors_bridge_ports_when_print_has_no_role() -> None:
    ports = [
        {k: v for k, v in row.items() if k != 'role'} for row in TABLES['interface/bridge/port']
    ]
    monitor = [
        {'.id': row['.id'], 'role': 'alternate-port', 'status': 'in-bridge'} for row in ports
    ]
    tables = {**TABLES, 'interface/bridge/port': ports, 'interface/bridge/port/monitor': monitor}
    with fake_routeros(tables) as (session, seen):
        with RouterOSClient(_config(), session=session) as ros:
            overview = collect_overview(ros)
    assert ('POST', '/rest/interface/bridge/port/monitor') in seen
    ether1 = overview.link('ether1')
    assert ether1 is not None and ether1.stp_role == 'alternate-port'


def test_merge_links_is_pure_and_tolerates_missing_tables() -> None:
    views = merge_links(
        interfaces=[],
        ethernet=[{'name': 'ether1', 'auto-negotiation': 'true'}],
        monitor=[],
        bridge_ports=[],
        bridge_vlans=[],
        hosts=[],
        neighbours=[],
        addresses=[],
    )
    assert len(views) == 1
    view = views[0]
    assert view.name == 'ether1' and view.running is None and view.rate_mbps is None
    assert view.bridge is None and view.hosts == [] and view.neighbour is None


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------


def _overview():
    with fake_routeros() as (session, _seen):
        with RouterOSClient(_config(), session=session) as ros:
            return collect_overview(ros)


def test_verify_links_passes_when_every_declared_field_matches() -> None:
    expectations = [
        LinkExpectation(
            interface='ether1',
            description='uplink',
            rate_mbps=10000,
            peer_mac=UPLINK_PEER,
            peer_name_contains='flex xg',
            pvid=1,
            tagged_vlans=[255],
            untagged_vlans=[1],
            stp_role='root-port',
            bridge='bridge',
        ),
        LinkExpectation(
            interface='ether2',
            description='NAS eth0',
            rate_mbps=10000,
            pvid=1,
            untagged_vlans=[1],
            hosts_include=[NAS_NIC_A.upper()],
        ),
        LinkExpectation(
            interface='ether5',
            description='management',
            rate_mbps=1000,
            running=True,
            peer_mac=MGMT_PEER,
        ),
    ]
    result = verify_links(_overview(), expectations)
    assert result.passed is True
    assert result.summary == '3 link(s) verified, all passed'
    assert [v.passed for v in result.verdicts] == [True, True, True]
    checks = {c.check: c for c in result.verdicts[0].checks}
    assert checks['peer_mac'].note == 'LLDP'
    assert checks['rate_mbps'].observed == 10000
    hosts = {c.check: c for c in result.verdicts[1].checks}['hosts_include']
    assert hosts.passed is True and hosts.expected == [NAS_NIC_A]


def test_verify_links_explains_a_slow_link_and_a_wrong_vlan() -> None:
    expectations = [
        LinkExpectation(
            interface='ether3',
            description='NAS eth1',
            rate_mbps=10000,
            pvid=255,
            untagged_vlans=[255],
            tagged_vlans=[1],
            hosts_include=[NAS_NIC_B, NAS_NIC_A],
        ),
    ]
    result = verify_links(_overview(), expectations)
    assert result.passed is False
    assert result.summary == '0/1 link(s) passed; failing: ether3'
    checks = {c.check: c for c in result.verdicts[0].checks}
    assert checks['rate_mbps'].passed is False
    assert checks['rate_mbps'].observed == 5000
    assert checks['rate_mbps'].note == (
        'linked at 5Gbps (speed forced to 10G-baseT); negotiation done'
    )
    assert checks['pvid'].passed is True
    assert checks['untagged_vlans'].passed is True
    assert checks['tagged_vlans'].passed is False
    assert checks['tagged_vlans'].note == 'not carried: [1]'
    assert checks['hosts_include'].passed is False
    assert checks['hosts_include'].note == f'not learned here: {NAS_NIC_A}'


def test_verify_links_reports_unknown_rather_than_pass_or_fail() -> None:
    expectations = [
        LinkExpectation(
            interface='ether4', description='spare', rate_mbps=10000, peer_mac=CRS_MAC
        ),
        LinkExpectation(interface='ether9', description='typo'),
    ]
    result = verify_links(_overview(), expectations)
    assert result.passed is False
    down, missing = result.verdicts
    checks = {c.check: c for c in down.checks}
    assert checks['running'].passed is False and checks['running'].note == 'no-link'
    assert checks['rate_mbps'].passed is None
    assert checks['rate_mbps'].note == 'no negotiated rate (link down?)'
    assert checks['peer_mac'].passed is None
    assert missing.found is False and missing.passed is False
    assert missing.checks[0].check == 'interface'
    assert 'ether1' in missing.checks[0].observed


def test_verify_links_peer_mac_mismatch_shows_what_answered() -> None:
    result = verify_links(_overview(), [LinkExpectation(interface='ether1', peer_mac=NAS_NIC_A)])
    check = {c.check: c for c in result.verdicts[0].checks}['peer_mac']
    assert check.passed is False
    assert check.observed == {'neighbour': UPLINK_PEER, 'hosts': [UPLINK_PEER]}


def test_verify_links_with_no_expectations_is_not_a_pass() -> None:
    result = verify_links(_overview(), [])
    assert result.passed is False
    assert 'none declared' in result.summary


def test_link_expectation_defaults_to_running_only() -> None:
    expectation = LinkExpectation(interface='ether2')
    result = verify_links(_overview(), [expectation])
    assert result.passed is True
    assert [c.check for c in result.verdicts[0].checks] == ['running']


@pytest.mark.parametrize(
    ('transport', 'expected'),
    [
        ('none', 'plain http: the password crossed the network in clear text'),
        ('unverified', 'TLS certificate not verified'),
    ],
)
def test_render_overview_warns_when_the_transport_is_not_verified_tls(
    transport: str, expected: str
) -> None:
    from rich.console import Console
    from unifi_mapper.routeros.collect import RouterOSOverview
    from unifi_mapper.routeros.render import render_overview

    console = Console(record=True, width=200)
    overview = RouterOSOverview(
        collected_at='2026-10-28T14:00:00', host='192.0.2.252', transport_security=transport
    )
    render_overview(console, overview)
    assert expected in console.export_text()


def test_render_overview_is_quiet_about_verified_tls() -> None:
    from rich.console import Console
    from unifi_mapper.routeros.collect import RouterOSOverview
    from unifi_mapper.routeros.render import render_overview

    console = Console(record=True, width=200)
    overview = RouterOSOverview(
        collected_at='2026-10-28T14:00:00', host='192.0.2.252', transport_security='verified'
    )
    render_overview(console, overview)
    text = console.export_text()
    assert 'clear text' not in text and 'not verified' not in text
