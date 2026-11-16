"""AP audit MCP serialization and input errors at the real runner boundary."""

import pytest
from tests.diagnostics.ap_room.test_service import Clock, Reader
from unifi_mapper.diagnostics.ap_room import service
from unifi_mapper.mcp.registry import ToolRegistry
from unifi_mapper.mcp.runner import ToolRunner


@pytest.fixture
def runtime(monkeypatch):
    clock = Clock()
    reader = Reader(clock)
    monkeypatch.setenv('UNIFI_URL', 'https://192.0.2.1')
    monkeypatch.setenv('UNIFI_CONSOLE_API_TOKEN', 'FAKE-AP-TEST-TOKEN')  # pragma: allowlist secret
    monkeypatch.setattr(
        service, 'default_auditor', lambda: service.APRoomAuditor(reader=reader, clock=clock)
    )
    return ToolRunner(ToolRegistry()), reader


@pytest.mark.parametrize('surface', ['direct', 'execute_tool'])
async def test_real_mcp_runner_emits_safe_snapshot(runtime, surface):
    runner, reader = runtime
    result = await runner.run('audit_ap_room', {'ap': 'AP A'}, surface)
    assert not result.isError
    data = result.structuredContent
    report = data['result'] if surface == 'execute_tool' else data
    assert report['target']['mac'] == '02:00:00:00:01:01'
    assert report['sampling']['status'] == 'NotRequested'


async def test_mcp_cross_field_invalid_input_is_not_a_server_failure(runtime):
    runner, reader = runtime
    result = await runner.run('audit_ap_room', {'ap': 'AP A', 'sample_seconds': 1})
    assert result.isError
    assert result.structuredContent['error_code'] == 'INVALID_PARAMETERS'
    assert reader.calls == []
