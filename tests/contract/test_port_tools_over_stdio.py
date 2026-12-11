"""The ports tools over real MCP stdio against a recorded controller (issue 109).

Two bugs reached a live controller with every unit test green: a fixture that lacked the
VPN networks that read as VLAN 1, and a transport seam (the real ``mcp`` stdio client) that
no test drove. This module closes both: ``unifi-mcp`` runs as a **real subprocess** on the
direct surface, pointed by ``UNIFI_CONFIG`` at a localhost HTTPS stub serving the scrubbed
recordings (``controller_stub.py``), and the tests speak to it with the real ``mcp`` client.
Every assertion about writes reads the stub's request log, never a tool's return value.

The subprocess starts in under a second, so each test gets its own server and a fresh stub;
the module stays well inside its 60 s budget. It needs no network and no credentials
(``isolated_env``: a scratch ``HOME``, no Keychain, no 1Password).
"""

from __future__ import annotations

import asyncio
import json
import pytest
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.context import RequestContext
from pathlib import Path
from tests.contract.controller_stub import (
    API,
    CLIENT_MAC,
    SWITCH_ID,
    SWITCH_MAC,
    TOKEN,
    UPLINK_PORT,
    ControllerStub,
)
from tests.credential_isolation import isolated_env
from typing import Any


pytestmark = pytest.mark.contract

TRUNK_25 = '65b000000000000000000004'  # 'Trunk VLAN 1 Home 2.5 Gbps' in portconf.json
PORTCONF = f'{API}/rest/portconf'
DEVICE = f'{API}/rest/device/{SWITCH_ID}'
NEW_TRUNK = {'native_network': '1', 'tagged_networks': ['10', '20', '255']}
CALL_TIMEOUT = 45

Elicit = Callable[
    [RequestContext[ClientSession, Any], types.ElicitRequestParams],
    Awaitable[types.ElicitResult | types.ErrorData],
]


@dataclass
class Answerer:
    """An elicitation callback with one scripted answer; records what the server showed."""

    action: str = 'accept'
    apply: bool = True
    shown: list[str] = field(default_factory=list)

    async def __call__(
        self, context: RequestContext[ClientSession, Any], params: types.ElicitRequestParams
    ) -> types.ElicitResult | types.ErrorData:
        self.shown.append(params.message)
        if self.action == 'accept':
            return types.ElicitResult(action='accept', content={'apply': self.apply})
        return types.ElicitResult(action=self.action)


@dataclass
class Harness:
    """One stub, one ``unifi-mcp`` subprocess and the client session that talks to it."""

    stub: ControllerStub
    session: ClientSession
    plan_dir: Path
    audit_path: Path

    async def call(self, name: str, **arguments: Any) -> types.CallToolResult:
        return await self.session.call_tool(name, arguments)

    async def ok(self, name: str, **arguments: Any) -> Any:
        """Call a tool that must succeed; return its structured payload."""
        result = await self.call(name, **arguments)
        assert result.isError is False, _text(result)
        return payload(result)

    async def refused(self, name: str, code: str, **arguments: Any) -> str:
        """Call a direct-surface tool that must fail with ``[code]``; return the error text."""
        result = await self.call(name, **arguments)
        assert result.isError is True, _text(result)
        text = _text(result)
        assert text.startswith(f'[{code}]'), text
        return text

    async def plan(self, port: int = 1, **spec: Any) -> dict[str, Any]:
        spec = spec or NEW_TRUNK
        return await self.ok('plan_port_change', switch=SWITCH_MAC, port=port, **spec)

    def audit_lines(self) -> list[dict[str, Any]]:
        if not self.audit_path.is_file():
            return []
        return [json.loads(line) for line in self.audit_path.read_text().splitlines()]


def _text(result: types.CallToolResult) -> str:
    return ' '.join(c.text for c in result.content if isinstance(c, types.TextContent))


def payload(result: types.CallToolResult) -> Any:
    """The structured content, unwrapped from FastMCP's ``{'result': ...}`` for non-dicts."""
    structured = result.structuredContent
    if structured is None:
        return json.loads(_text(result))
    if set(structured) == {'result'}:
        return structured['result']
    return structured


@asynccontextmanager
async def server(tmp_path: Path, *, writes: bool, elicit: Elicit | None) -> AsyncIterator[Harness]:
    """Start a stub and a ``unifi-mcp`` subprocess pointed at it; yield an initialised session."""
    plan_dir, audit_path = tmp_path / 'plans', tmp_path / 'port-writes.jsonl'
    with ControllerStub() as stub:
        env_file = tmp_path / 'stub.env'
        env_file.write_text(stub.env_file_text())
        env = isolated_env(
            tmp_path,
            UNIFI_CONFIG=str(env_file),
            UNIFI_MCP_TOOL_SURFACE='direct',
            UNIFI_MCP_CALL_AUDIT=str(tmp_path / 'calls.jsonl'),
            UNIFI_PORT_PLAN_DIR=str(plan_dir),
            UNIFI_PORT_WRITE_AUDIT=str(audit_path),
        )
        if writes:
            env['UNIFI_MCP_ALLOW_PORT_WRITES'] = '1'
        params = StdioServerParameters(
            command=sys.executable,
            args=['-m', 'unifi_mapper.mcp.server'],
            env=env,
            cwd=str(tmp_path),
        )
        async with asyncio.timeout(CALL_TIMEOUT):
            async with stdio_client(params, errlog=sys.stderr) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicit) as session:
                    await session.initialize()
                    yield Harness(stub, session, plan_dir, audit_path)


# ---------------------------------------------------------------------------
# Reads: what the consumer's first trunk relies on
# ---------------------------------------------------------------------------


async def test_find_mac_locates_the_client_on_its_port(tmp_path: Path) -> None:
    async with server(tmp_path, writes=False, elicit=None) as h:
        found = await h.ok('find_mac', mac=CLIENT_MAC)
    assert found['connected_to'] == SWITCH_MAC
    assert found['port_number'] == 1
    assert found['vlan'] == 1  # the client's VLAN, which is not the port's native
    assert h.stub.writes == []


async def test_inspect_switch_port_reports_native_profile_switch_and_uplink(
    tmp_path: Path,
) -> None:
    async with server(tmp_path, writes=False, elicit=None) as h:
        port1 = await h.ok('inspect_switch_port', switch=SWITCH_MAC, port=1)
        uplink = await h.ok('inspect_switch_port', switch=SWITCH_MAC, port=UPLINK_PORT)
    assert port1['switch']['name'] == 'Desk Switch 5-port'
    assert port1['network']['name'] == 'Home LAN'
    assert port1['network']['vlan'] is None  # untagged default network: no vlan key
    assert port1['profile']['id'] == TRUNK_25
    assert port1['profile']['name'] == 'Trunk VLAN 1 Home 2.5 Gbps'
    assert port1['link']['is_uplink'] is False
    assert uplink['link']['is_uplink'] is True
    assert h.stub.writes == []


async def test_list_port_profiles_rows_carry_native_tagged_and_standard_name(
    tmp_path: Path,
) -> None:
    async with server(tmp_path, writes=False, elicit=None) as h:
        rows = await h.ok('list_port_profiles')
    by_name = {row['name']: row for row in rows}
    assert len(rows) >= 20
    trunk = by_name['Trunk VLAN 1 Home 2.5 Gbps']
    assert trunk['native'] == {'name': 'Home LAN', 'vlan': 1}
    assert trunk['tagged'] == 'all' and trunk['speed'] == 2500
    mgmt = by_name['Trunk VLAN 255 Management + CCTV']
    assert mgmt['native'] == {'name': 'Management', 'vlan': 255}
    assert mgmt['tagged'] == [1, 10]
    assert mgmt['standard_name'] == 'trunk-management-n255-t1-10'
    assert all({'native', 'tagged', 'standard_name'} <= set(row) for row in rows)
    assert h.stub.writes == []


async def test_plan_port_change_by_vlan_ids_survives_the_vpn_networks(tmp_path: Path) -> None:
    async with server(tmp_path, writes=False, elicit=None) as h:
        plan = await h.plan()
    assert plan['creates_profile'] is True
    # Port 1 runs 'Trunk VLAN 1 Home 2.5 Gbps' (speed 2500, autoneg false): the created trunk
    # keeps the pin and the name says so (pre-live review 2026-11-16, S1).
    assert plan['profile_name'] == 'trunk-home-lan-n1-t10-20-255-2500'
    assert any('keeps 2.5 Gbps pinned' in note for note in plan['notes'])
    assert plan['noop'] is False
    [change] = plan['diff']
    assert change['port_idx'] == 1
    assert change['before'] == {'portconf_id': TRUNK_25}
    assert change['after'] == {'portconf_id': '__new_profile__'}
    assert plan['profile_names'] == {
        TRUNK_25: 'Trunk VLAN 1 Home 2.5 Gbps',
        '__new_profile__': 'trunk-home-lan-n1-t10-20-255-2500',
    }
    assert plan['changes'] == [
        {
            'port_idx': 1,
            'before': "profile 'Trunk VLAN 1 Home 2.5 Gbps'",
            'after': '<new: trunk-home-lan-n1-t10-20-255-2500>',
        }
    ]
    assert plan['rollback_profile_id'] == TRUNK_25
    assert Path(plan['path']).parent == h.plan_dir
    assert (h.plan_dir / f'{plan["plan_id"]}.json').is_file()
    assert h.stub.writes == []
    assert all(method == 'GET' for method, _ in h.stub.reads)


# ---------------------------------------------------------------------------
# The opt-in off: not listed, refused by name before anything is read
# ---------------------------------------------------------------------------


async def test_without_the_opt_in_the_write_is_unlisted_and_refused(tmp_path: Path) -> None:
    async with server(tmp_path, writes=False, elicit=Answerer()) as h:
        listed = {tool.name for tool in (await h.session.list_tools()).tools}
        assert 'apply_port_plan' not in listed
        assert {'list_port_profiles', 'plan_port_change', 'execute_tool'} <= listed
        plan = await h.plan()
        via_execute = await h.call(
            'execute_tool', tool_name='apply_port_plan', params={'plan_id': plan['plan_id']}
        )
        direct = await h.call('apply_port_plan', plan_id=plan['plan_id'])
    assert via_execute.isError is True
    envelope = via_execute.structuredContent
    assert envelope is not None and envelope['error_code'] == 'PORT_WRITES_DISABLED'
    assert f'unifi-mapper ports apply --plan {plan["plan_id"]}' in envelope['suggestion']
    assert direct.isError is True and _text(direct).startswith('[PORT_WRITES_DISABLED]')
    assert h.stub.writes == []


# ---------------------------------------------------------------------------
# The opt-in on: the human decides, and the stub's log is the proof
# ---------------------------------------------------------------------------


async def test_with_the_opt_in_the_tool_is_listed_as_destructive(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer()) as h:
        tools = {tool.name: tool for tool in (await h.session.list_tools()).tools}
    tool = tools['apply_port_plan']
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is False and tool.annotations.destructiveHint is True
    assert set(tool.inputSchema['properties']) == {'plan_id'}


async def test_accepting_writes_one_post_and_one_put_and_returns_the_rollback(
    tmp_path: Path,
) -> None:
    answerer = Answerer()
    async with server(tmp_path, writes=True, elicit=answerer) as h:
        plan = await h.plan()
        h.stub.clear()
        applied = await h.ok('apply_port_plan', plan_id=plan['plan_id'])
    assert applied['applied'] is True and applied['profile_created'] is True
    assert applied['rollback_plan_id'].startswith('port-')
    assert applied['requests'] == [['POST', PORTCONF], ['PUT', DEVICE]]
    assert h.stub.writes == [('POST', PORTCONF), ('PUT', DEVICE)]
    post, put = (r for r in h.stub.requests if r.method != 'GET')
    assert post.body['name'] == 'trunk-home-lan-n1-t10-20-255-2500'
    assert post.body['forward'] == 'customize'
    assert post.body['speed'] == 2500 and post.body['autoneg'] is False
    assert post.body['poe_mode'] == 'auto'
    assert put.body['_id'] == SWITCH_ID and put.body['cfgversion']
    port1 = next(e for e in put.body['port_overrides'] if e['port_idx'] == 1)
    assert port1['portconf_id'] == applied['profile_id'] != '__new_profile__'
    assert [e['port_idx'] for e in put.body['port_overrides']] == [1, 3, 5]
    # The human saw the plan, the port and the rollback before anything was sent.
    [message] = answerer.shown
    assert f'Apply port plan {plan["plan_id"]}' in message
    assert 'a new profile is created first' in message
    assert 'keeps 2.5 Gbps pinned' in message
    # S3: the human reads names and VLANs, not ids or the placeholder.
    assert (
        "port 1: profile 'Trunk VLAN 1 Home 2.5 Gbps' -> <new: trunk-home-lan-n1-t10-20-255-2500>"
        in message
    )
    assert 'Carries: native Home LAN (1); tagged CCTV (10), IoT (20), Management (255)' in message
    assert TRUNK_25 not in message and '__new_profile__' not in message
    assert 'Rollback afterwards' in message
    # The rollback plan is in the shared store, usable from the CLI.
    assert (h.plan_dir / f'{applied["rollback_plan_id"]}.json').is_file()
    [line] = h.audit_lines()
    assert line['outcome'] == 'applied' and line['rollback_plan_id'] == applied['rollback_plan_id']


async def test_declining_writes_nothing(tmp_path: Path) -> None:
    answerer = Answerer(action='decline')
    async with server(tmp_path, writes=True, elicit=answerer) as h:
        plan = await h.plan()
        h.stub.clear()
        text = await h.refused('apply_port_plan', 'APPLY_DECLINED', plan_id=plan['plan_id'])
    assert f'unifi-mapper ports apply --plan {plan["plan_id"]}' in text
    assert len(answerer.shown) == 1
    assert h.stub.writes == []
    assert h.stub.requests == []  # declined before the device was even re-read
    assert h.audit_lines() == []


async def test_accepting_with_apply_false_is_a_decline(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer(apply=False)) as h:
        plan = await h.plan()
        h.stub.clear()
        await h.refused('apply_port_plan', 'APPLY_DECLINED', plan_id=plan['plan_id'])
    assert h.stub.writes == []


async def test_a_client_without_elicitation_cannot_apply(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=None) as h:
        plan = await h.plan()
        h.stub.clear()
        text = await h.refused(
            'apply_port_plan', 'ELICITATION_UNAVAILABLE', plan_id=plan['plan_id']
        )
    assert f'unifi-mapper ports apply --plan {plan["plan_id"]}' in text
    assert h.stub.writes == [] and h.stub.requests == []


async def test_a_plan_goes_stale_when_another_port_changes(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer()) as h:
        plan = await h.plan()
        h.stub.mutate_port(3, name='Camera (moved)')
        h.stub.clear()
        await h.refused('apply_port_plan', 'PLAN_STALE', plan_id=plan['plan_id'])
        again = await h.refused('apply_port_plan', 'PLAN_ALREADY_USED', plan_id=plan['plan_id'])
    assert 'superseded' in again
    assert h.stub.writes == []
    assert [line['outcome'] for line in h.audit_lines()] == ['stale']


async def test_a_put_that_does_not_apply_is_verify_failed_with_a_rollback(
    tmp_path: Path,
) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer()) as h:
        plan = await h.plan()
        h.stub.set_put_does_not_apply()
        h.stub.clear()
        await h.refused('apply_port_plan', 'VERIFY_FAILED', plan_id=plan['plan_id'])
    assert h.stub.writes == [('POST', PORTCONF), ('PUT', DEVICE)]
    [line] = h.audit_lines()
    assert line['outcome'] == 'verify_failed'
    assert line['rollback_plan_id'].startswith('port-')
    assert (h.plan_dir / f'{line["rollback_plan_id"]}.json').is_file()
    assert line['requests'] == [['POST', PORTCONF], ['PUT', DEVICE]]


async def test_a_failed_put_after_the_profile_post_records_the_orphan(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer()) as h:
        plan = await h.plan()
        h.stub.set_fail_put()
        h.stub.clear()
        text = await h.refused('apply_port_plan', 'API_ERROR', plan_id=plan['plan_id'])
    assert 'InvalidPayload' in text
    assert h.stub.writes == [('POST', PORTCONF), ('PUT', DEVICE)]
    [line] = h.audit_lines()
    assert line['outcome'] == 'error' and line['error'] == 'API_ERROR'
    assert line['created_profile_id'] and line['rollback_plan_id']


async def test_a_noop_plan_is_consumed_without_asking_or_writing(tmp_path: Path) -> None:
    answerer = Answerer()
    async with server(tmp_path, writes=True, elicit=answerer) as h:
        plan = await h.plan(profile_id=TRUNK_25)  # port 1 is already on it
        assert plan['noop'] is True and plan['diff'] == []
        h.stub.clear()
        applied = await h.ok('apply_port_plan', plan_id=plan['plan_id'])
        await h.refused('apply_port_plan', 'PLAN_ALREADY_USED', plan_id=plan['plan_id'])
    assert applied == {
        'applied': False,
        'noop': True,
        'plan_id': plan['plan_id'],
        'switch': 'Desk Switch 5-port',
        'port': 1,
        'profile_id': TRUNK_25,
        'profile_name': 'Trunk VLAN 1 Home 2.5 Gbps',
        'profile_created': False,
        'requests': [],
    }
    assert answerer.shown == []
    assert h.stub.requests == []
    assert [line['outcome'] for line in h.audit_lines()] == ['noop']


async def test_credentials_never_reach_the_protocol_stream(tmp_path: Path) -> None:
    async with server(tmp_path, writes=True, elicit=Answerer()) as h:
        plan = await h.plan()
        result = await h.call('apply_port_plan', plan_id=plan['plan_id'])
        tools = await h.session.list_tools()
    for blob in (result.model_dump_json(), tools.model_dump_json(), json.dumps(plan)):
        assert TOKEN not in blob


# ---------------------------------------------------------------------------
# B2 (pre-live review 2026-11-16): the client disconnects while the human is being asked
# ---------------------------------------------------------------------------


@dataclass
class Hangs:
    """An elicitation callback that never answers; records that the question arrived."""

    shown: list[str] = field(default_factory=list)
    asked: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(
        self, context: RequestContext[ClientSession, Any], params: types.ElicitRequestParams
    ) -> types.ElicitResult | types.ErrorData:
        self.shown.append(params.message)
        self.asked.set()
        await asyncio.Event().wait()  # never
        raise AssertionError('unreachable')


async def test_a_client_that_disconnects_at_the_prompt_leaves_the_plan_usable(
    tmp_path: Path,
) -> None:
    """The real server, cancelled by the transport closing, releases the claim before it exits."""
    hangs = Hangs()
    async with server(tmp_path, writes=True, elicit=hangs) as h:
        plan = await h.plan()
        plan_id = plan['plan_id']
        h.stub.clear()
        pending = asyncio.create_task(h.call('apply_port_plan', plan_id=plan_id))
        await asyncio.wait_for(hangs.asked.wait(), CALL_TIMEOUT)
        claimed = json.loads((h.plan_dir / f'{plan_id}.json').read_text())
        assert claimed['status'] == 'applying'
        assert (h.plan_dir / f'{plan_id}.applying').is_file()
        pending.cancel()
        with pytest.raises((asyncio.CancelledError, Exception)):
            await pending
        # leaving the block closes the server's stdin: the SDK cancels the in-flight handler
    released = json.loads((h.plan_dir / f'{plan_id}.json').read_text())
    assert released['status'] == 'planned'
    assert not (h.plan_dir / f'{plan_id}.applying').exists()
    assert h.stub.writes == []
    assert h.audit_lines() == []
    assert len(hangs.shown) == 1
