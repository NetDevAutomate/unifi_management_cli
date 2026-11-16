"""CLI twins of the plan-bound port change: ``ports profiles|plan|apply|plans`` (issue 019).

The async functions in ``unifi_mapper.ports`` are replaced with recorders: these tests pin
the command shapes, the exit codes and the terminal confirmer, not the planner (which
``tests/ports`` covers).
"""

from __future__ import annotations

import json
import pytest
from pathlib import Path
from tests.ports.conftest import ACCESS_HOME, SWITCH_ID, SWITCH_MAC, TRUNK_ALL
from typer.testing import CliRunner
from typing import Any
from unifi_mapper import typer_cli
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.ports import apply as apply_mod
from unifi_mapper.ports import planner as planner_mod
from unifi_mapper.ports import profiles as profiles_mod
from unifi_mapper.ports.apply import APPLY_DECLINED, ELICITATION_UNAVAILABLE, Decision
from unifi_mapper.ports.overrides import fingerprint, merge_port_override
from unifi_mapper.ports.plan import PlanStatus, PortChangePlan, PortPlanStore, ProfileSpec
from unifi_mapper.typer_cli import app


pytestmark = pytest.mark.usefixtures('block_network')

runner = CliRunner()


@pytest.fixture(autouse=True)
def _wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rich wraps table cells at the terminal width; a wide one keeps ids on one line."""
    monkeypatch.setenv('COLUMNS', '200')


def _squashed(result: Any) -> str:
    return ''.join(result.stdout.split())


PROFILES = [
    {
        'id': ACCESS_HOME,
        'name': 'Access Port VLAN 1 Home Auto',
        'forward': 'native',
        'native': {'name': 'Home LAN', 'vlan': 1},
        'tagged': [],
        'is_trunk': False,
        'speed': None,
        'autoneg': True,
        'poe_mode': 'auto',
        'ports_using': 2,
        'standard_name': 'trunk-home-lan-n1',
    },
    {
        'id': TRUNK_ALL,
        'name': 'Trunk VLAN 1 Home 2.5 Gbps',
        'forward': 'all',
        'native': {'name': 'Home LAN', 'vlan': 1},
        'tagged': 'all',
        'is_trunk': True,
        'speed': 2500,
        'autoneg': False,
        'poe_mode': 'auto',
        'ports_using': 3,
        'standard_name': None,
    },
]


def _plan(**overrides: Any) -> PortChangePlan:
    before = [{'port_idx': 4, 'setting_preference': 'manual', 'portconf_id': ACCESS_HOME}]
    after = merge_port_override(before, 4, {'portconf_id': TRUNK_ALL})
    data: dict[str, Any] = {
        'switch_mac': SWITCH_MAC,
        'switch_id': SWITCH_ID,
        'switch_name': 'Office Desk',
        'port_idx': 4,
        'before_overrides': before,
        'after_overrides': after,
        'baseline_fingerprint': fingerprint(before),
        'profile': ProfileSpec(existing_id=TRUNK_ALL),
        'profile_name': 'Trunk VLAN 1 Home 2.5 Gbps',
    }
    data.update(overrides)
    return PortChangePlan(**data)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PortPlanStore:
    store = PortPlanStore(tmp_path / 'plans')
    monkeypatch.setattr(typer_cli, '_port_plan_store', lambda: store)
    return store


@pytest.fixture
def no_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch, no_config: None) -> list[dict[str, Any]]:
    async def fake() -> list[dict[str, Any]]:
        return PROFILES

    monkeypatch.setattr(profiles_mod, 'list_port_profiles', fake)
    return PROFILES


@pytest.fixture
def planner(monkeypatch: pytest.MonkeyPatch, no_config: None, store: PortPlanStore) -> list[Any]:
    calls: list[dict[str, Any]] = []

    async def fake(switch: str, port: int, **kw: Any) -> dict[str, Any]:
        calls.append({'switch': switch, 'port': port, **kw})
        plan = _plan(held=bool(kw.get('allow_held')), allow_held=bool(kw.get('allow_held')))
        store.save(plan)
        return {
            'plan_id': plan.id,
            'path': str(store._path(plan.id)),
            'switch': {'name': plan.switch_name, 'mac': plan.switch_mac, 'id': plan.switch_id},
            'port': port,
            'profile_name': plan.profile_name,
            'creates_profile': False,
            'held': plan.held,
            'allow_held': plan.allow_held,
            'noop': False,
            'diff': plan.diff(),
            'rollback_profile_id': ACCESS_HOME,
            'notes': ['reusing existing profile'],
            'cli_apply': plan.cli_apply_command(),
        }

    monkeypatch.setattr(planner_mod, 'plan_port_change', fake)
    return calls


@pytest.fixture
def applier(
    monkeypatch: pytest.MonkeyPatch, no_config: None, store: PortPlanStore
) -> dict[str, Any]:
    """Replace apply_port_plan with one that runs the real confirmer and records the decision."""
    seen: dict[str, Any] = {}

    async def fake(plan_id: str, confirmer: Any, **kw: Any) -> dict[str, Any]:
        plan = store.load(plan_id)
        decision = await confirmer(plan, apply_mod.confirmation_summary(plan))
        seen['decision'] = decision
        if decision is Decision.UNAVAILABLE:
            raise ToolError(
                'cannot ask', ELICITATION_UNAVAILABLE, suggestion=plan.cli_apply_command()
            )
        if decision is Decision.DECLINED:
            raise ToolError('declined', APPLY_DECLINED, suggestion=plan.cli_apply_command())
        store.mark(plan, PlanStatus.APPLIED)
        return {
            'applied': True,
            'plan_id': plan_id,
            'switch': plan.switch_name,
            'port': plan.port_idx,
            'profile_id': TRUNK_ALL,
            'profile_name': plan.profile_name,
            'profile_created': False,
            'rollback_plan_id': 'port-20260101T000000-beef',
            'cli_rollback': 'unifi-mapper ports apply --plan port-20260101T000000-beef',
            'requests': [['PUT', f'/proxy/network/api/s/default/rest/device/{SWITCH_ID}']],
        }

    monkeypatch.setattr(apply_mod, 'apply_port_plan', fake)
    return seen


def _json(result: Any) -> Any:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


# --- help ---------------------------------------------------------------------------


def test_ports_help_lists_the_four_new_commands() -> None:
    result = runner.invoke(app, ['ports', '--help'])
    assert result.exit_code == 0
    for command in ('profiles', 'plan', 'apply', 'plans'):
        assert command in result.stdout


# --- profiles -----------------------------------------------------------------------


def test_profiles_json(profiles: list[dict[str, Any]]) -> None:
    data = _json(runner.invoke(app, ['ports', 'profiles', '--json']))
    assert data == PROFILES


def test_profiles_table(profiles: list[dict[str, Any]]) -> None:
    result = runner.invoke(app, ['ports', 'profiles'])
    assert result.exit_code == 0, result.output
    text = _squashed(result)
    assert 'TrunkVLAN1Home2.5Gbps' in text and 'all' in text
    assert 'trunk-home-lan-n1' in text


# --- plan ---------------------------------------------------------------------------


def test_plan_with_a_profile_id(planner: list[dict[str, Any]], store: PortPlanStore) -> None:
    data = _json(
        runner.invoke(app, ['ports', 'plan', SWITCH_MAC, '4', '--profile', TRUNK_ALL, '--json'])
    )
    assert planner == [
        {
            'switch': SWITCH_MAC,
            'port': 4,
            'profile_id': TRUNK_ALL,
            'native_network': None,
            'tagged_networks': None,
            'allow_held': False,
            'store': store,
        }
    ]
    assert data['plan_id'].startswith('port-') and data['diff'][0]['port_idx'] == 4
    assert data['cli_apply'] == f'unifi-mapper ports apply --plan {data["plan_id"]}'


def test_plan_with_networks_splits_tagged_on_commas(planner: list[dict[str, Any]]) -> None:
    result = runner.invoke(
        app,
        [
            'ports',
            'plan',
            'Office Desk',
            '4',
            '--native',
            'Home LAN',
            '--tagged',
            '255,10',
            '--tagged',
            'CCTV',
            '--allow-held',
        ],
    )
    assert result.exit_code == 0, result.output
    [call] = planner
    assert call['profile_id'] is None
    assert call['native_network'] == 'Home LAN'
    assert call['tagged_networks'] == ['255', '10', 'CCTV']
    assert call['allow_held'] is True
    assert 'HELD' in result.stdout.upper()
    assert 'unifi-mapper ports apply --plan port-' in result.stdout


def test_plan_with_a_native_and_no_tagged_is_an_empty_tagged_list(
    planner: list[dict[str, Any]],
) -> None:
    result = runner.invoke(app, ['ports', 'plan', SWITCH_MAC, '4', '--native', 'Home LAN'])
    assert result.exit_code == 0, result.output
    assert planner[0]['tagged_networks'] == []


@pytest.mark.parametrize(
    'args',
    [
        [SWITCH_MAC, '4'],
        [SWITCH_MAC, '4', '--profile', TRUNK_ALL, '--native', 'Home LAN'],
        [SWITCH_MAC, '4', '--tagged', '255'],
    ],
)
def test_plan_needs_a_profile_or_a_native_network(
    planner: list[dict[str, Any]], args: list[str]
) -> None:
    result = runner.invoke(app, ['ports', 'plan', *args])
    assert result.exit_code == 2, result.output
    assert planner == []


def test_plan_tool_error_exits_1(
    monkeypatch: pytest.MonkeyPatch, no_config: None, store: PortPlanStore
) -> None:
    async def fake(*a: Any, **kw: Any) -> dict[str, Any]:
        raise ToolError('No switch matches', 'DEVICE_NOT_FOUND', suggestion='use find_device')

    monkeypatch.setattr(planner_mod, 'plan_port_change', fake)
    result = runner.invoke(app, ['ports', 'plan', 'nope', '4', '--profile', TRUNK_ALL])
    assert result.exit_code == 1
    assert 'No switch matches' in result.stderr


# --- apply --------------------------------------------------------------------------


def test_apply_yes_skips_the_prompt(applier: dict[str, Any], store: PortPlanStore) -> None:
    plan = _plan()
    store.save(plan)
    data = _json(runner.invoke(app, ['ports', 'apply', '--plan', plan.id, '--yes', '--json']))
    assert applier['decision'] is Decision.ACCEPTED
    assert data['applied'] is True and data['rollback_plan_id']
    assert store.load(plan.id).status is PlanStatus.APPLIED


def test_apply_asks_and_a_y_applies(
    applier: dict[str, Any], store: PortPlanStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan()
    store.save(plan)
    monkeypatch.setattr(typer_cli, '_stdin_is_a_tty', lambda: True)
    result = runner.invoke(app, ['ports', 'apply', '--plan', plan.id], input='y\n')
    assert result.exit_code == 0, result.output
    assert applier['decision'] is Decision.ACCEPTED
    # The summary table came before the question.
    assert 'Office Desk' in result.stdout and 'Apply?' in result.stdout
    assert 'rollback' in result.stdout.lower()


def test_apply_asks_and_anything_else_declines_with_exit_3(
    applier: dict[str, Any], store: PortPlanStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan()
    store.save(plan)
    monkeypatch.setattr(typer_cli, '_stdin_is_a_tty', lambda: True)
    result = runner.invoke(app, ['ports', 'apply', '--plan', plan.id], input='n\n')
    assert result.exit_code == 3, result.output
    assert applier['decision'] is Decision.DECLINED
    assert store.load(plan.id).status is PlanStatus.PLANNED


def test_apply_without_a_tty_and_without_yes_exits_3(
    applier: dict[str, Any], store: PortPlanStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan()
    store.save(plan)
    monkeypatch.setattr(typer_cli, '_stdin_is_a_tty', lambda: False)
    result = runner.invoke(app, ['ports', 'apply', '--plan', plan.id])
    assert result.exit_code == 3, result.output
    assert applier['decision'] is Decision.UNAVAILABLE
    assert 'no terminal to confirm on' in result.stderr
    assert 'apply_port_plan' in result.stderr


def test_apply_a_tty_prompt_reaches_the_human(
    applier: dict[str, Any], store: PortPlanStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(held=True, allow_held=True)
    store.save(plan)
    monkeypatch.setattr(typer_cli, '_stdin_is_a_tty', lambda: True)
    result = runner.invoke(app, ['ports', 'apply', '--plan', plan.id], input='y\n')
    assert result.exit_code == 0, result.output
    assert 'HELD' in result.stdout.upper()


def test_apply_unknown_plan_exits_1(no_config: None, store: PortPlanStore) -> None:
    result = runner.invoke(app, ['ports', 'apply', '--plan', 'port-20260101T000000-dead', '--yes'])
    assert result.exit_code == 1, result.output
    assert 'PLAN_NOT_FOUND' in result.stderr


def test_apply_a_bad_plan_id_never_names_a_path(no_config: None, store: PortPlanStore) -> None:
    # The store rejects anything that is not a plan id shape before touching the filesystem;
    # apply reports it as a plan that does not exist.
    result = runner.invoke(app, ['ports', 'apply', '--plan', '../etc/passwd', '--yes'])
    assert result.exit_code == 1, result.output
    assert 'PLAN_NOT_FOUND' in result.stderr


# --- plans --------------------------------------------------------------------------


def test_plans_list_and_show(no_config: None, store: PortPlanStore) -> None:
    first, second = _plan(), _plan(port_idx=5)
    store.save(first)
    store.save(store.mark(second, PlanStatus.APPLIED))
    result = runner.invoke(app, ['ports', 'plans'])
    assert result.exit_code == 0, result.output
    text = _squashed(result)
    assert first.id in text and second.id in text
    assert 'planned' in text and 'applied' in text

    data = _json(runner.invoke(app, ['ports', 'plans', 'list', '--json']))
    assert [p['id'] for p in data] == sorted([first.id, second.id])

    shown = _json(runner.invoke(app, ['ports', 'plans', 'show', first.id, '--json']))
    assert shown['id'] == first.id and shown['diff'][0]['port_idx'] == 4
    result = runner.invoke(app, ['ports', 'plans', 'show', first.id])
    assert result.exit_code == 0, result.output
    assert 'OfficeDesk' in _squashed(result) and TRUNK_ALL in _squashed(result)


def test_plans_show_needs_an_id_and_an_unknown_id_exits_1(
    no_config: None, store: PortPlanStore
) -> None:
    assert runner.invoke(app, ['ports', 'plans', 'show']).exit_code == 2
    result = runner.invoke(app, ['ports', 'plans', 'show', 'port-20260101T000000-dead'])
    assert result.exit_code == 1, result.output


def test_plans_unknown_action_is_a_usage_error(no_config: None, store: PortPlanStore) -> None:
    assert runner.invoke(app, ['ports', 'plans', 'delete']).exit_code == 2


def test_plans_with_no_directory_is_empty(no_config: None, store: PortPlanStore) -> None:
    assert _json(runner.invoke(app, ['ports', 'plans', '--json'])) == []
    result = runner.invoke(app, ['ports', 'plans'])
    assert result.exit_code == 0 and 'no plans' in result.stdout.lower()


def test_apply_reports_a_noop_plan_without_claiming_a_write(
    monkeypatch: pytest.MonkeyPatch, no_config: None, store: PortPlanStore
) -> None:
    plan = _plan()
    store.save(plan)

    async def fake(plan_id: str, confirmer: Any, **kw: Any) -> dict[str, Any]:
        return {
            'applied': False,
            'noop': True,
            'plan_id': plan_id,
            'switch': plan.switch_name,
            'port': plan.port_idx,
            'profile_id': TRUNK_ALL,
            'profile_name': plan.profile_name,
            'profile_created': False,
            'requests': [],
        }

    monkeypatch.setattr(apply_mod, 'apply_port_plan', fake)
    result = runner.invoke(app, ['ports', 'apply', '--plan', plan.id, '--yes'])
    assert result.exit_code == 0, result.output
    assert 'Nothing to do' in result.stdout and 'not written' in result.stdout
    assert 'Applied plan' not in result.stdout


# --- S3 (pre-live review 2026-11-16): the terminal summary names profiles, not ids ----------


def test_plans_show_names_the_profiles_and_what_the_new_one_carries(
    no_config: None, store: PortPlanStore
) -> None:
    import re
    from unifi_mapper.ports.plan import NetworkRef, TrunkContent

    old_id, new_name = '65b000000000000000000004', 'trunk-home-lan-n1-t10-20-255-2500'
    before = [{'port_idx': 1, 'setting_preference': 'manual', 'portconf_id': old_id}]
    after = merge_port_override(before, 1, {'portconf_id': '__new_profile__'})
    plan = _plan(
        port_idx=1,
        before_overrides=before,
        after_overrides=after,
        profile=ProfileSpec(create={'name': new_name}),
        profile_name=new_name,
        profile_names={old_id: 'Trunk VLAN 1 Home 2.5 Gbps', '__new_profile__': new_name},
        carries=TrunkContent(
            native=NetworkRef(name='Home LAN', vlan=1),
            tagged=[NetworkRef(name='CCTV', vlan=10), NetworkRef(name='Management', vlan=255)],
            link='keeps 2.5 Gbps pinned',
        ),
    )
    store.save(plan)
    result = runner.invoke(app, ['ports', 'plans', 'show', plan.id])
    assert result.exit_code == 0, result.output
    text = result.stdout
    assert "profile 'Trunk VLAN 1 Home 2.5 Gbps'" in text
    assert f'<new: {new_name}>' in text
    assert 'native Home LAN (1); tagged CCTV (10), Management (255); keeps 2.5 Gbps pinned' in text
    assert '__new_profile__' not in text
    assert re.findall(r'\b[0-9a-f]{24}\b', text) == []
