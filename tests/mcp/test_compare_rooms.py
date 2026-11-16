"""Actual room comparison through the public MCP registry and runner."""

import json
import jsonschema
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from tests.diagnostics.ap_room.collection_helpers import ManualClock, ScriptedReader
from tests.diagnostics.ap_room.test_compare import pair_inventory
from unifi_mapper.diagnostics.ap_room import compare
from unifi_mapper.mcp import server
from unifi_mapper.mcp.registry import ToolRegistry
from unifi_mapper.mcp.runner import ToolRunner


@pytest.fixture
def runtime(monkeypatch):
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': [{'data': pair_inventory()}]})
    monkeypatch.setenv('UNIFI_URL', 'https://192.0.2.1')
    monkeypatch.setenv(
        'UNIFI_CONSOLE_API_TOKEN', 'FAKE-PAIR-TEST-TOKEN'
    )  # pragma: allowlist secret
    monkeypatch.setattr(
        compare, 'default_comparator', lambda: compare.RoomComparator(reader=reader, clock=clock)
    )
    return ToolRunner(ToolRegistry()), reader


@pytest.mark.parametrize('surface', ['direct', 'execute_tool'])
async def test_room_comparison_round_trips_both_mcp_surfaces(runtime, surface):
    runner, reader = runtime
    result = await runner.run(
        'compare_ap_rooms', {'ap': 'Lounge', 'reference_ap': 'Office'}, surface
    )
    assert not result.isError
    data = result.structuredContent
    report = data['result'] if surface == 'execute_tool' else data
    assert report['left']['target']['name'] == 'Lounge'
    assert report['right']['target']['name'] == 'Office'
    assert report['capture']['accepted_device_snapshots'] == 1
    assert sum(query.path == 'stat/device' for query, _, _ in reader.calls) == 1
    assert json.loads(result.content[0].text) == result.structuredContent


async def test_comparison_direct_protocol_publishes_matching_output_schema(runtime, monkeypatch):
    runner, _ = runtime
    monkeypatch.setattr(server, 'get_registry', lambda: runner.registry)
    app = server.create_server('direct')
    async with create_connected_server_and_client_session(app._mcp_server) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        result = await session.call_tool(
            'compare_ap_rooms', {'ap': 'Lounge', 'reference_ap': 'Office'}
        )
    assert result.isError is False
    tool = tools['compare_ap_rooms']
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.idempotentHint is False
    jsonschema.validate(result.structuredContent, tool.outputSchema)


@pytest.mark.parametrize(
    'parameters',
    [
        {'ap': 'Lounge', 'reference_ap': 'Office', 'sample_seconds': 1},
        {'ap': 'Lounge'},
        {'ap': 'Lounge', 'reference_ap': 'Office', 'history_hours': 0},
    ],
)
async def test_comparison_rejects_invalid_input_without_controller_reads(runtime, parameters):
    runner, reader = runtime
    result = await runner.run('compare_ap_rooms', parameters)
    assert result.isError
    assert result.structuredContent['error_code'] == 'INVALID_PARAMETERS'
    assert reader.calls == []
