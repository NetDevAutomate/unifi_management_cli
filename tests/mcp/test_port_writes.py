"""The one plan-bound write over MCP, behind ``UNIFI_MCP_ALLOW_PORT_WRITES`` (issue 019).

The 2026-11-15 write-policy council (trunk ``docs/council/2026-11-15-mcp-write-policy``)
allowed exactly one write shape over MCP: ``apply_port_plan(plan_id)``, a real tool that is
registered only when the server starts with the opt-in, that the server itself gates with
elicitation, and that ``execute_tool`` never reaches. ``list_port_profiles`` and
``plan_port_change`` are ordinary read-side catalog tools. Every test here loads the real
manifests and a fake controller.
"""

from __future__ import annotations

import asyncio
import json
import pytest
import re
from loguru import logger
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.fastmcp import Context
from mcp.shared.exceptions import McpError
from mcp.types import (
    ClientCapabilities,
    ElicitationCapability,
    ErrorData,
    Implementation,
    InitializeRequestParams,
)
from pathlib import Path
from tests.fake_controller import CREDENTIALS, FakeController, serving
from tests.fixtures_unifi import FAKE_TOKEN
from tests.ports.conftest import ACCESS_HOME, SWITCH_ID, SWITCH_MAC, TRUNK_ALL, Site
from typing import Any
from unifi_mapper.core.utils.client import UniFiClient
from unifi_mapper.core.utils.readonly import ReadOnlyViolation
from unifi_mapper.mcp import server
from unifi_mapper.mcp.call_audit import CallAuditSetting
from unifi_mapper.mcp.config import (
    PORT_WRITES_ENV,
    PortWritesSettingError,
    ServerSettings,
    load_server_settings,
    parse_port_writes,
    port_writes_allowed,
)
from unifi_mapper.mcp.registry import ToolRegistry
from unifi_mapper.mcp.tools import ports as mcp_ports
from unifi_mapper.ports import apply as apply_mod
from unifi_mapper.ports.apply import Decision
from unifi_mapper.ports.held import HeldPorts
from unifi_mapper.ports.overrides import merge_port_override
from unifi_mapper.ports.plan import PlanStatus, PortPlanStore


PORT_TOOLS = ('list_port_profiles', 'plan_port_change', 'apply_port_plan')
WRITE_TOOL = 'apply_port_plan'
DEVICE_PATH = f'/proxy/network/api/s/default/rest/device/{SWITCH_ID}'


def _use(monkeypatch: pytest.MonkeyPatch, settings: ServerSettings) -> None:
    """Make the server build its registry, runner and servers from ``settings``."""
    monkeypatch.setattr(server, '_settings', settings)
    monkeypatch.setattr(server, '_registry', None)
    monkeypatch.setattr(server, '_runner', None)


def _names(tools: list[Any]) -> set[str]:
    return {tool.name for tool in tools}


def _error(out: Any) -> dict[str, Any]:
    envelope = out.structuredContent
    assert out.isError is True and envelope is not None and envelope['ok'] is False, envelope
    return envelope


@pytest.fixture
def writes_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The default server: port writes off; the call log at a known path."""
    log = tmp_path / 'calls.jsonl'
    _use(monkeypatch, ServerSettings(call_audit=CallAuditSetting('path', log)))
    return log


@pytest.fixture
def writes_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Port writes on; the call log at a known path."""
    log = tmp_path / 'calls.jsonl'
    _use(monkeypatch, ServerSettings(port_writes=True, call_audit=CallAuditSetting('path', log)))
    return log


# ---------------------------------------------------------------------------
# The setting: the same value table as UNIFI_MCP_ALLOW_ACTIVE_PROBES
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(('raw', 'expected'), [(None, False), ('', False), ('1', True)])
def test_unset_and_empty_are_off_and_exactly_1_is_on(raw: str | None, expected: bool) -> None:
    assert parse_port_writes(raw) is expected
    env = {} if raw is None else {PORT_WRITES_ENV: raw}
    assert load_server_settings(env, warn=pytest.fail).port_writes is expected
    assert port_writes_allowed(env) is expected


@pytest.mark.parametrize('raw', ['0', 'true', 'yes', 'TRUE', ' 1 ', 'on', '2'])
def test_any_other_present_value_is_a_named_startup_error(raw: str) -> None:
    pattern = re.escape(f'{PORT_WRITES_ENV}={raw!r} is not exactly 1')
    with pytest.raises(PortWritesSettingError, match=pattern) as info:
        parse_port_writes(raw)
    assert 'controller' in str(info.value)
    with pytest.raises(PortWritesSettingError, match=pattern):
        load_server_settings({PORT_WRITES_ENV: raw}, warn=pytest.fail)
    assert port_writes_allowed({PORT_WRITES_ENV: raw}) is False


@pytest.mark.parametrize('argv', [[], ['--check']])
def test_main_refuses_to_start_on_a_bad_value(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[object] = []
    monkeypatch.setattr(server.UnifiFastMCP, 'run', lambda self, *a, **k: ran.append(a))
    monkeypatch.setattr(server, '_settings', None)
    monkeypatch.setitem(server.os.environ, PORT_WRITES_ENV, 'yes')
    with pytest.raises(SystemExit) as exc:
        server.main(argv)
    assert exc.value.code == 2
    assert f"{PORT_WRITES_ENV}='yes' is not exactly 1" in capsys.readouterr().err
    assert ran == []


def test_check_reports_the_gate(writes_off: Path) -> None:
    config = server.resolve_mcp_config(None)
    assert server.check_report(config, 'direct', ServerSettings())['port_writes'] is False
    on = ServerSettings(port_writes=True)
    assert server.check_report(config, 'direct', on)['port_writes'] is True


# ---------------------------------------------------------------------------
# The manifest: three entries, one of them the plan-bound write
# ---------------------------------------------------------------------------


def test_the_shipped_manifest_declares_the_three_tools() -> None:
    registry = ToolRegistry(strict=True)
    assert set(registry.get_categories()['ports']) == set(PORT_TOOLS)
    profiles, plan, apply = (registry.get_metadata(n) for n in PORT_TOOLS)
    assert profiles is not None and plan is not None and apply is not None
    assert (profiles.mutates, profiles.writes_local, profiles.plan_bound) == (False, False, False)
    assert (plan.mutates, plan.writes_local, plan.plan_bound) == (False, True, False)
    assert (apply.mutates, apply.plan_bound, apply.active_probe) == (True, True, False)
    assert apply.cli == 'ports apply' and set(apply.parameters) == {'plan_id'}


# ---------------------------------------------------------------------------
# Opt-in off: not listed, execute_tool refuses with PORT_WRITES_DISABLED
# ---------------------------------------------------------------------------


async def test_off_neither_surface_lists_the_write_tool(writes_off: Path) -> None:
    for surface in server.SURFACES:
        listed = _names(await server.create_server(surface).list_tools())
        assert WRITE_TOOL not in listed
        if surface == 'direct':
            assert {'list_port_profiles', 'plan_port_change'} <= listed


async def test_off_execute_tool_refuses_with_port_writes_disabled(writes_off: Path) -> None:
    out = await server.execute_tool(WRITE_TOOL, {'plan_id': 'port-20260101T000000-dead'})
    envelope = _error(out)
    assert envelope['error_code'] == 'PORT_WRITES_DISABLED'
    assert PORT_WRITES_ENV in envelope['message']
    assert f'{PORT_WRITES_ENV}=1' in envelope['suggestion']
    assert 'unifi-mapper ports apply --plan port-20260101T000000-dead' in envelope['suggestion']
    assert json.loads(out.content[0].text) == envelope  # type: ignore[union-attr]
    [line] = [json.loads(raw) for raw in writes_off.read_text(encoding='utf-8').splitlines()]
    assert (line['tool'], line['outcome']) == (WRITE_TOOL, 'PORT_WRITES_DISABLED')


async def test_off_the_direct_surface_does_not_know_the_tool(writes_off: Path) -> None:
    out = await server.create_server('direct').call_tool(WRITE_TOOL, {'plan_id': 'port-x'})
    assert out.isError is True
    assert 'PORT_WRITES_DISABLED' in out.content[0].text  # type: ignore[union-attr]


async def test_search_and_info_show_the_write_tool_as_mutating(writes_off: Path) -> None:
    hits = {hit['name']: hit for hit in await server.search_tools(query='port plan')}
    assert hits[WRITE_TOOL]['mutates'] is True
    assert 'mutates' not in hits['plan_port_change']
    info = await server.get_tool_info(WRITE_TOOL)
    assert info is not None and info['mutates'] is True and info['annotations'] is None


def test_the_startup_log_says_port_writes_are_off(writes_off: Path) -> None:
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level='INFO', format='{level} {message}')
    try:
        server.log_port_writes(server.current_settings())
    finally:
        logger.remove(sink)
    assert len(seen) == 1
    assert seen[0].startswith('INFO apply_port_plan is not registered')
    assert f'{PORT_WRITES_ENV}=1' in seen[0]


def test_the_startup_log_warns_when_port_writes_are_on(writes_on: Path) -> None:
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level='INFO', format='{level} {message}')
    try:
        server.log_port_writes(server.current_settings())
    finally:
        logger.remove(sink)
    assert len(seen) == 1
    assert seen[0].startswith(f'WARNING {PORT_WRITES_ENV}=1: apply_port_plan is registered')


async def test_the_lifespan_writes_the_startup_log(writes_off: Path) -> None:
    seen: list[str] = []
    sink = logger.add(lambda m: seen.append(str(m)), level='INFO', format='{message}')
    try:
        async with server.lifespan(server.mcp):
            pass
    finally:
        logger.remove(sink)
    assert any('apply_port_plan is not registered' in line for line in seen)


# ---------------------------------------------------------------------------
# Opt-in on: a real tool on both surfaces, still never through execute_tool
# ---------------------------------------------------------------------------


async def test_on_both_surfaces_list_the_write_tool_with_its_trust_class(writes_on: Path) -> None:
    for surface in server.SURFACES:
        listed = {tool.name: tool for tool in await server.create_server(surface).list_tools()}
        tool = listed[WRITE_TOOL]
        assert tool.annotations is not None
        a = tool.annotations
        assert (a.readOnlyHint, a.destructiveHint, a.idempotentHint, a.openWorldHint) == (
            False,
            True,
            False,
            True,
        )
        assert tool.title == 'Apply Port Plan'
        assert set(tool.inputSchema['properties']) == {'plan_id'}
        assert tool.description and 'ELICITATION_UNAVAILABLE' in tool.description


async def test_on_execute_tool_refuses_with_plan_bound_direct_only(writes_on: Path) -> None:
    out = await server.execute_tool(WRITE_TOOL, {'plan_id': 'port-20260101T000000-dead'})
    envelope = _error(out)
    assert envelope['error_code'] == 'PLAN_BOUND_DIRECT_ONLY'
    assert 'apply_port_plan' in envelope['suggestion']
    assert 'unifi-mapper ports apply --plan port-20260101T000000-dead' in envelope['suggestion']
    [line] = [json.loads(raw) for raw in writes_on.read_text(encoding='utf-8').splitlines()]
    assert (line['tool'], line['outcome']) == (WRITE_TOOL, 'PLAN_BOUND_DIRECT_ONLY')


async def test_the_catalog_never_builds_the_write_tool(writes_on: Path) -> None:
    runner = server.get_runner()
    assert runner.catalog.find(WRITE_TOOL) is None
    assert runner.is_direct(WRITE_TOOL) is False
    assert WRITE_TOOL not in _names(runner.catalog.direct_tools())


async def test_main_builds_a_fresh_server_when_writes_are_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[Any] = []
    monkeypatch.setattr(server.UnifiFastMCP, 'run', lambda self, *a, **k: built.append(self))
    monkeypatch.setattr(server, '_settings', None)
    monkeypatch.setattr(server, '_registry', None)
    monkeypatch.setattr(server, '_runner', None)
    monkeypatch.setitem(server.os.environ, PORT_WRITES_ENV, '1')
    server.main([])
    [ran] = built
    assert ran is not server.mcp
    assert WRITE_TOOL in _names(await ran.list_tools())


# ---------------------------------------------------------------------------
# The elicitation confirmer built from the request context
# ---------------------------------------------------------------------------


class FakeSession:
    def __init__(self, params: InitializeRequestParams | None) -> None:
        self.client_params = params


class FakeContext:
    """Enough of FastMCP's Context for the confirmer: a session and ``elicit``."""

    def __init__(
        self,
        *,
        capable: bool = True,
        initialised: bool = True,
        action: str = 'accept',
        apply: bool = True,
        error: Exception | None = None,
    ) -> None:
        capabilities = ClientCapabilities(elicitation=ElicitationCapability() if capable else None)
        params = InitializeRequestParams(
            protocolVersion='2025-06-18',
            capabilities=capabilities,
            clientInfo=Implementation(name='test', version='0'),
        )
        self.session = FakeSession(params if initialised else None)
        self.action, self.apply, self.error = action, apply, error
        self.messages: list[str] = []
        self.schemas: list[type[Any]] = []

    async def elicit(self, message: str, schema: type[Any]) -> Any:
        self.messages.append(message)
        self.schemas.append(schema)
        if self.error is not None:
            raise self.error
        if self.action == 'accept':
            return AcceptedElicitation(data=schema(apply=self.apply))
        if self.action == 'decline':
            return DeclinedElicitation()
        return CancelledElicitation()


def _plan(**overrides: Any) -> Any:
    from unifi_mapper.ports.overrides import fingerprint
    from unifi_mapper.ports.plan import PortChangePlan, ProfileSpec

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
        'notes': ['reusing existing profile'],
    }
    data.update(overrides)
    return PortChangePlan(**data)


@pytest.mark.parametrize(
    ('ctx', 'expected'),
    [
        (FakeContext(), Decision.ACCEPTED),
        (FakeContext(apply=False), Decision.DECLINED),
        (FakeContext(action='decline'), Decision.DECLINED),
        (FakeContext(action='cancel'), Decision.DECLINED),
        (FakeContext(capable=False), Decision.UNAVAILABLE),
        (FakeContext(initialised=False), Decision.UNAVAILABLE),
        (
            FakeContext(error=McpError(ErrorData(code=-32601, message='Method not found'))),
            Decision.UNAVAILABLE,
        ),
    ],
    ids=[
        'accept',
        'accept-apply-false',
        'decline',
        'cancel',
        'no-capability',
        'no-init',
        'mcp-error',
    ],
)
async def test_the_confirmer_maps_every_client_answer(
    ctx: FakeContext, expected: Decision
) -> None:
    plan = _plan()
    confirm = mcp_ports.elicitation_confirmer(ctx)  # type: ignore[arg-type]
    decision = await confirm(plan, apply_mod.confirmation_summary(plan))
    assert decision is expected
    if expected is Decision.UNAVAILABLE and ctx.error is None:
        assert ctx.messages == []  # never asked a client that cannot answer
    else:
        assert ctx.schemas == [mcp_ports.Confirm]


def test_the_message_shows_everything_the_council_required() -> None:
    plan = _plan(held=True, allow_held=True)
    text = mcp_ports.render_confirmation(apply_mod.confirmation_summary(plan))
    assert f'Apply port plan {plan.id}' in text
    assert f'Switch: Office Desk ({SWITCH_MAC})' in text
    assert 'Port: 4' in text
    assert 'Profile: Trunk VLAN 1 Home 2.5 Gbps' in text and 'new profile' not in text
    assert 'HELD: port 4 is listed in UNIFI_HELD_PORTS' in text
    # a plan without resolved names still shows the ids, labelled
    assert f'port 4: profile {ACCESS_HOME} -> profile {TRUNK_ALL}' in text
    assert 'Note: reusing existing profile' in text
    assert 'Rollback afterwards: unifi-mapper ports apply --plan <rollback plan id>' in text


HEX24 = re.compile(r'\b[0-9a-f]{24}\b')


def test_the_message_names_the_profiles_and_what_the_new_one_carries() -> None:
    """S3 (pre-live review 2026-11-16): the human judges names and VLANs, not 24-hex ids."""
    from unifi_mapper.ports.plan import NetworkRef, ProfileSpec, TrunkContent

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
            tagged=[
                NetworkRef(name='CCTV', vlan=10),
                NetworkRef(name='IoT', vlan=20),
                NetworkRef(name='Management', vlan=255),
            ],
            link='keeps 2.5 Gbps pinned',
        ),
        notes=[],
    )
    text = mcp_ports.render_confirmation(apply_mod.confirmation_summary(plan))
    assert f'Profile: {new_name} (a new profile is created first)' in text
    assert (
        'Carries: native Home LAN (1); tagged CCTV (10), IoT (20), Management (255); '
        'keeps 2.5 Gbps pinned' in text
    )
    assert f"port 1: profile 'Trunk VLAN 1 Home 2.5 Gbps' -> <new: {new_name}>" in text
    assert '__new_profile__' not in text
    assert HEX24.findall(text) == []


def test_the_message_marks_a_created_profile_and_a_noop() -> None:
    from unifi_mapper.ports.plan import ProfileSpec

    created = _plan(
        profile=ProfileSpec(create={'name': 'trunk-home-n1-t10'}), profile_name='trunk-home-n1-t10'
    )
    assert '(a new profile is created first)' in mcp_ports.render_confirmation(
        apply_mod.confirmation_summary(created)
    )
    noop = _plan(after_overrides=_plan().before_overrides)
    text = mcp_ports.render_confirmation(apply_mod.confirmation_summary(noop))
    assert 'none (the plan is a no-op)' in text and 'HELD' not in text


def test_the_confirm_schema_is_one_boolean() -> None:
    schema = mcp_ports.Confirm.model_json_schema()
    assert set(schema['properties']) == {'apply'}
    assert schema['properties']['apply']['type'] == 'boolean'
    assert schema['required'] == ['apply']


# ---------------------------------------------------------------------------
# The write path end to end: the council's three tests, through the server
# ---------------------------------------------------------------------------


class Scripted:
    """A confirmer the server tests install in place of the elicitation one."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.shown: list[dict[str, Any]] = []

    async def __call__(self, plan: Any, summary: dict[str, Any]) -> Decision:
        self.shown.append(summary)
        return self.decision


@pytest.fixture
def site() -> Site:
    """One switch with overrides on ports 1, 5 (held) and 8, as the council's test says."""
    site = Site()
    site.device['port_table'] = [{'port_idx': i, 'name': f'Port {i}'} for i in range(1, 9)]
    site.device['port_overrides'] = [
        {
            'port_idx': 1,
            'setting_preference': 'manual',
            'name': 'Port 1',
            'portconf_id': TRUNK_ALL,
        },
        {
            'port_idx': 5,
            'setting_preference': 'manual',
            'name': 'Uplink',
            'portconf_id': TRUNK_ALL,
            'speed': 10000,
        },
        {
            'port_idx': 8,
            'setting_preference': 'manual',
            'name': 'Dock',
            'portconf_id': ACCESS_HOME,
        },
    ]
    return site


@pytest.fixture
def controller(site: Site, monkeypatch: pytest.MonkeyPatch) -> FakeController:
    """The fake controller, with the controller family configured so the runner's gate passes."""
    monkeypatch.setenv('UNIFI_URL', 'https://192.0.2.1')
    monkeypatch.setenv('UNIFI_CONSOLE_API_TOKEN', FAKE_TOKEN)
    return FakeController(site.routes())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PortPlanStore:
    """The plan store both handlers use, in the test's directory."""
    from unifi_mapper.ports import planner as planner_mod

    store = PortPlanStore(tmp_path / 'plans')
    monkeypatch.setattr(planner_mod, 'PortPlanStore', lambda: store)
    monkeypatch.setattr(apply_mod, 'PortPlanStore', lambda: store)
    monkeypatch.setattr(apply_mod, 'DEFAULT_AUDIT_PATH', tmp_path / 'port-writes.jsonl')
    return store


@pytest.fixture
def write_client(monkeypatch: pytest.MonkeyPatch, controller: FakeController) -> None:
    async def factory() -> UniFiClient:
        return UniFiClient(CREDENTIALS, transport=controller)

    monkeypatch.setattr(apply_mod, 'default_write_client', factory)


@pytest.fixture
def confirm(monkeypatch: pytest.MonkeyPatch) -> Scripted:
    scripted = Scripted(Decision.ACCEPTED)
    monkeypatch.setattr(mcp_ports, 'elicitation_confirmer', lambda ctx: scripted)
    return scripted


def _writes(controller: FakeController) -> list[tuple[str, str]]:
    return [c for c in controller.calls if c[0] != 'GET']


async def _plan_port_8(controller: FakeController, **kw: Any) -> str:
    async with serving(controller):
        out = await server.execute_tool(
            'plan_port_change', {'switch': SWITCH_MAC, 'port': 8, 'profile_id': TRUNK_ALL, **kw}
        )
    envelope = out.structuredContent
    assert envelope is not None and envelope['ok'] is True, envelope
    return envelope['result']['plan_id']


def _direct_text(out: Any) -> str:
    assert out.isError is True
    return out.content[0].text


def _applied(out: Any) -> dict[str, Any]:
    """FastMCP returns a real tool's dict as ``(content, structured)``; the low-level server packages it."""
    assert isinstance(out, tuple), out
    _content, structured = out
    assert structured['applied'] is True, structured
    return structured


async def test_council_1_the_shared_guarded_client_still_refuses_the_put(
    writes_on: Path,
    controller: FakeController,
    store: PortPlanStore,
    write_client: None,
    confirm: Scripted,
    site: Site,
) -> None:
    plan_id = await _plan_port_8(controller)
    assert _writes(controller) == []  # planning is a read
    direct = server.create_server('direct')
    async with serving(controller):
        result = _applied(await direct.call_tool(WRITE_TOOL, {'plan_id': plan_id}))
        assert result['plan_id'] == plan_id
        assert _writes(controller) == [('PUT', DEVICE_PATH)]
        # The lifespan-style shared client, borrowed by UniFiClient(), is still guarded.
        async with UniFiClient() as borrowed:
            with pytest.raises(ReadOnlyViolation):
                await borrowed.put(borrowed.build_path(f'rest/device/{SWITCH_ID}'), {})
    assert _writes(controller) == [('PUT', DEVICE_PATH)]  # the guard never reached the mock
    assert confirm.shown[0]['port'] == 8
    assert store.load(plan_id).status is PlanStatus.APPLIED
    lines = [json.loads(raw) for raw in writes_on.read_text(encoding='utf-8').splitlines()]
    assert [(ln['tool'], ln['surface'], ln['outcome']) for ln in lines] == [
        ('plan_port_change', 'execute_tool', 'ok'),
        (WRITE_TOOL, 'direct', 'ok'),
    ]


async def test_council_2_other_ports_stay_identical_and_a_moved_device_is_stale(
    writes_on: Path,
    controller: FakeController,
    store: PortPlanStore,
    write_client: None,
    confirm: Scripted,
    site: Site,
) -> None:
    before = [dict(e) for e in site.device['port_overrides']]
    plan_id = await _plan_port_8(controller)
    direct = server.create_server('direct')
    _applied(await direct.call_tool(WRITE_TOOL, {'plan_id': plan_id}))
    by_idx = {o['port_idx']: o for o in site.puts[0]['port_overrides']}
    assert by_idx[1] == before[0] and by_idx[5] == before[1]  # field-identical, speed kept
    assert by_idx[8]['portconf_id'] == TRUNK_ALL

    # A second plan, then someone changes port 5 between plan and apply.
    second = await _plan_port_8(controller, profile_id=ACCESS_HOME)
    site.device['port_overrides'] = merge_port_override(
        site.device['port_overrides'], 5, {'portconf_id': ACCESS_HOME}
    )
    writes_before = list(_writes(controller))
    out = await direct.call_tool(WRITE_TOOL, {'plan_id': second})
    text = _direct_text(out)
    assert text.startswith('[PLAN_STALE] ')
    assert 'Plan again with plan_port_change' in text
    assert _writes(controller) == writes_before  # zero new writes
    assert store.load(second).status is PlanStatus.SUPERSEDED
    lines = [json.loads(raw) for raw in writes_on.read_text(encoding='utf-8').splitlines()]
    assert [line['outcome'] for line in lines if line['tool'] == WRITE_TOOL] == [
        'ok',
        'PLAN_STALE',
    ]


async def test_council_3_every_refusal_sends_no_write(
    monkeypatch: pytest.MonkeyPatch,
    controller: FakeController,
    store: PortPlanStore,
    write_client: None,
    tmp_path: Path,
    site: Site,
) -> None:
    held = HeldPorts(((SWITCH_MAC.replace(':', ''), 5),))
    from unifi_mapper.ports import planner as planner_mod

    monkeypatch.setattr(planner_mod.HeldPorts, 'from_env', classmethod(lambda cls: held))

    # (a) opt-in off: execute_tool refuses before anything reads the plan or the controller.
    _use(monkeypatch, ServerSettings(call_audit=CallAuditSetting('off')))
    plan_id = await _plan_port_8(controller)
    reads = len(controller.calls)
    out = await server.execute_tool(WRITE_TOOL, {'plan_id': plan_id})
    assert _error(out)['error_code'] == 'PORT_WRITES_DISABLED'
    assert len(controller.calls) == reads and _writes(controller) == []
    out = await server.create_server('direct').call_tool(WRITE_TOOL, {'plan_id': plan_id})
    assert _direct_text(out).startswith('[PORT_WRITES_DISABLED] ')
    assert len(controller.calls) == reads

    # (b) opt-in on, but the host cannot ask the human.
    _use(monkeypatch, ServerSettings(port_writes=True, call_audit=CallAuditSetting('off')))
    direct = server.create_server('direct')
    scripted = Scripted(Decision.UNAVAILABLE)
    monkeypatch.setattr(mcp_ports, 'elicitation_confirmer', lambda ctx: scripted)
    out = await direct.call_tool(WRITE_TOOL, {'plan_id': plan_id})
    assert _direct_text(out).startswith('[ELICITATION_UNAVAILABLE] ')
    assert f'unifi-mapper ports apply --plan {plan_id}' in _direct_text(out)
    assert _writes(controller) == []

    # (c) the human declined.
    scripted.decision = Decision.DECLINED
    out = await direct.call_tool(WRITE_TOOL, {'plan_id': plan_id})
    assert _direct_text(out).startswith('[APPLY_DECLINED] ')
    assert _writes(controller) == []
    assert store.load(plan_id).status is PlanStatus.PLANNED

    # (d) a held port, planned without allow_held: refused before the human is asked.
    scripted.decision = Decision.ACCEPTED
    scripted.shown = []
    async with serving(controller):
        out = await server.execute_tool(
            'plan_port_change', {'switch': SWITCH_MAC, 'port': 5, 'profile_id': ACCESS_HOME}
        )
    plan = out.structuredContent
    assert plan is not None and plan['result']['held'] is True
    out = await direct.call_tool(WRITE_TOOL, {'plan_id': plan['result']['plan_id']})
    assert _direct_text(out).startswith('[HELD_CONFIG_BLOCKED] ')
    assert scripted.shown == []
    assert _writes(controller) == []

    # The plan the controller never saw: nothing but GETs in the whole test.
    assert controller.methods <= {'GET'}


async def test_the_real_tool_runs_without_a_request_context_as_unavailable(
    writes_on: Path,
    controller: FakeController,
    store: PortPlanStore,
    write_client: None,
    site: Site,
) -> None:
    # Outside a request FastMCP's Context has no session: the confirmer must say UNAVAILABLE,
    # never guess, so the gate refuses with the CLI command and writes nothing.
    plan_id = await _plan_port_8(controller)
    out = await server.create_server('direct').call_tool(WRITE_TOOL, {'plan_id': plan_id})
    assert _direct_text(out).startswith('[ELICITATION_UNAVAILABLE] ')
    assert _writes(controller) == []


async def test_a_non_tool_error_from_the_real_tool_propagates(
    writes_on: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(plan_id: str, ctx: Context[Any, Any, Any]) -> dict[str, Any]:
        raise RuntimeError('unexpected')

    monkeypatch.setattr(mcp_ports, 'apply_port_plan', boom)
    direct = server.create_server('direct')
    with pytest.raises(Exception, match='unexpected'):
        await direct.call_tool(WRITE_TOOL, {'plan_id': 'port-20260101T000000-dead'})
    [line] = [json.loads(raw) for raw in writes_on.read_text(encoding='utf-8').splitlines()]
    assert (line['tool'], line['outcome']) == (WRITE_TOOL, 'TOOL_FAILED')


async def test_list_port_profiles_and_plan_are_ordinary_reads(
    writes_off: Path, controller: FakeController, store: PortPlanStore, site: Site
) -> None:
    async with serving(controller):
        out = await server.execute_tool('list_port_profiles', {})
        envelope = out.structuredContent
        assert envelope is not None and envelope['ok'] is True, envelope
        assert {p['id'] for p in envelope['result']} == {ACCESS_HOME, TRUNK_ALL}
        direct = server.create_server('direct')
        out = await direct.call_tool(
            'plan_port_change',
            {
                'switch': SWITCH_MAC,
                'port': 8,
                'native_network': 'Home LAN',
                'tagged_networks': ['255'],
            },
        )
    assert out.isError is not True
    result = out.structuredContent
    assert result is not None and result['creates_profile'] is True
    assert result['profile_name'] == 'trunk-home-lan-n1-t255'
    assert controller.methods == {'GET'}
    assert store.load(result['plan_id']).status is PlanStatus.PLANNED


# ---------------------------------------------------------------------------
# B2 (pre-live review 2026-11-16): the client disconnects while the elicitation is pending
# ---------------------------------------------------------------------------


class HangingContext(FakeContext):
    """A capable client whose answer never arrives (the server task is cancelled instead)."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = asyncio.Event()
        self.answer = asyncio.Event()

    async def elicit(self, message: str, schema: type[Any]) -> Any:
        self.messages.append(message)
        self.asked.set()
        await self.answer.wait()
        return AcceptedElicitation(data=schema(apply=True))


async def test_a_cancelled_elicitation_gives_the_plan_back(
    controller: FakeController, tmp_path: Path
) -> None:
    from tests.ports.test_apply import writer

    store = PortPlanStore(tmp_path / 'plans')
    plan = _plan()
    store.save(plan)
    ctx = HangingContext()
    confirm = mcp_ports.elicitation_confirmer(ctx)  # type: ignore[arg-type]
    task = asyncio.create_task(
        apply_mod.apply_port_plan(
            plan.id,
            confirm,
            store=store,
            client_factory=writer(controller),
            audit_path=tmp_path / 'w.jsonl',
        )
    )
    await asyncio.wait_for(ctx.asked.wait(), 5)
    assert store.load(plan.id).status is PlanStatus.APPLYING
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.load(plan.id).status is PlanStatus.PLANNED
    assert not store.lock_path(plan.id).exists()
    assert controller.methods <= {'GET'}
