"""CLI and MCP use the same typed AP audit facade."""

import json
import pytest
from tests.diagnostics.ap_room.test_service import Clock, Reader
from typer.testing import CliRunner
from unifi_mapper import typer_cli
from unifi_mapper.diagnostics.ap_room import service
from unifi_mapper.mcp.registry import ToolRegistry


@pytest.fixture
def auditor(monkeypatch):
    clock = Clock()
    reader = Reader(clock)
    monkeypatch.setattr(
        service, 'default_auditor', lambda: service.APRoomAuditor(reader=reader, clock=clock)
    )
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)
    return reader


def test_snapshot_command_emits_one_safe_json_document(auditor):
    result = CliRunner().invoke(typer_cli.app, ['diagnose', 'ap-room', 'AP A', '--json'])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report['target']['mac'] == '02:00:00:00:01:01'
    assert report['sampling']['status'] == 'NotRequested'
    assert report['comparison'] is None


def test_invalid_sample_is_rejected_without_reads(auditor):
    result = CliRunner().invoke(
        typer_cli.app, ['diagnose', 'ap-room', 'AP A', '--sample-seconds', '1']
    )
    assert result.exit_code == 2
    assert auditor.calls == []


def test_mcp_registered_schema_and_annotations():
    from unifi_mapper.mcp.catalog import annotations_for, build_tool

    registry = ToolRegistry()
    meta = registry.get_metadata('audit_ap_room')
    assert meta is not None
    assert meta.cli == 'diagnose ap-room'
    assert annotations_for(meta).readOnlyHint is True
    assert annotations_for(meta).idempotentHint is False
    assert build_tool(service.audit_ap_room, meta).output_schema
