"""T9, surface level: no secret value leaves an MCP surface (results or error text).

Each case asserts on ``structuredContent`` and on ``content[0].text`` (parsed and as a
raw substring search), on the execute_tool surface and on the direct surface.
"""

import json
import jsonschema
import pytest
from loguru import logger
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult
from pathlib import Path
from tests.mcp import fakes
from typing import Any, NoReturn
from unifi_mapper.mcp import runner as runner_module
from unifi_mapper.mcp import server
from unifi_mapper.mcp.config import ServerSettings
from unifi_mapper.mcp.runner import ExecuteResult, ToolRunner


REDACTED = '***redacted***'
SECRETS = (
    fakes.SECRET_TOKEN,
    fakes.SECRET_API_KEY,
    fakes.SECRET_PASSWORD,
    fakes.SECRET_ROUTEROS,
    fakes.AUTHKEY,
)


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolRunner:
    """A runner over the fakes, with credential values exported as a host would."""
    monkeypatch.setenv('UNIFI_CONSOLE_API_TOKEN', fakes.SECRET_TOKEN)
    monkeypatch.setenv('UNIFI_NETWORK_API_KEY', fakes.SECRET_API_KEY)
    monkeypatch.setenv('PROTECT_PASSWORD', fakes.SECRET_PASSWORD)
    monkeypatch.setenv('ROUTEROS_PASSWORD', fakes.SECRET_ROUTEROS)
    monkeypatch.setenv('FOO_TOKEN', 'true')  # unrelated: must not turn 'true' into a mask
    return ToolRunner(fakes.fake_registry(tmp_path), settings=ServerSettings())


def _assert_clean(out: CallToolResult) -> None:
    dumped = json.dumps(out.model_dump(mode='json'))
    for secret in SECRETS:
        assert secret not in dumped
    for block in out.content:
        text = getattr(block, 'text', '')
        for secret in SECRETS:
            assert secret not in text


async def _run(runner: ToolRunner, name: str, params: dict[str, Any] | None = None) -> Any:
    out = await runner.run(name, params, 'execute_tool')
    _assert_clean(out)
    assert json.loads(out.content[0].text) == out.structuredContent
    ExecuteResult.model_validate(out.structuredContent)
    return out.structuredContent


async def test_model_result_masks_x_keys(runner) -> None:
    out = await _run(runner, 'returns_device')
    assert out['result'] == {
        'name': 'USW Flex XG',
        'x_authkey': REDACTED,
        'x_has_ssh_hostkey': True,  # non-string: untouched
    }


async def test_list_result_masks_x_keys_and_env_values(runner) -> None:
    out = await _run(runner, 'returns_device_list')
    assert out['result'] == [{'name': 'sw', 'x_authkey': REDACTED, 'note': f'token is {REDACTED}'}]


async def test_untyped_result_is_masked(runner) -> None:
    out = await _run(runner, 'returns_untyped')
    assert out['result'] == {'x_authkey': REDACTED, 'echo': REDACTED}


async def test_env_values_in_free_text_are_masked_but_true_survives(runner) -> None:
    out = await _run(runner, 'returns_env_secrets')
    assert out['result'] == {
        'summary': f'used {REDACTED} and {REDACTED} and {REDACTED} and {REDACTED}',
        'flag': 'true',
    }


async def test_exception_text_with_env_secret_is_masked(runner) -> None:
    text = f'connect failed for {fakes.SECRET_API_KEY} / {fakes.SECRET_PASSWORD}'
    out = await _run(runner, 'raise_exc', {'kind': 'RuntimeError', 'text': text})
    assert out['message'] == f'RuntimeError: connect failed for {REDACTED} / {REDACTED}'


async def test_handler_validation_error_with_env_secret_is_masked(runner) -> None:
    out = await _run(runner, 'raise_validation', {'value': fakes.SECRET_TOKEN})
    assert out['error_code'] == 'TOOL_FAILED'


async def test_secret_written_after_the_runner_was_built_is_masked(runner, monkeypatch) -> None:
    late = 'LATE-RESOLVED-TOKEN-987654'  # pragma: allowlist secret
    monkeypatch.setenv('UNIFI_API_TOKEN', late)  # as apply_credentials_to_env would
    out = await runner.run('raise_exc', {'kind': 'RuntimeError', 'text': late}, 'execute_tool')
    assert late not in json.dumps(out.model_dump(mode='json'))


# ---------------------------------------------------------------------------
# The server's stderr log
# ---------------------------------------------------------------------------

LOG_SENTINEL = 'FAKE-STDERR-LOG-SENTINEL-55aa'  # pragma: allowlist secret
# An environment secret (masked by value) and a secret-shaped pair (masked by pattern).
FAILURE_TEXT = f'connect failed for {fakes.SECRET_API_KEY}, password={LOG_SENTINEL}'


@pytest.mark.parametrize('level', ['INFO', 'DEBUG'])
@pytest.mark.parametrize('site', ['tool', 'tool TimeoutError', 'credential check', 'packaging'])
async def test_a_tool_failure_logs_no_secret_on_stderr(
    runner: ToolRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    site: str,
) -> None:
    """Review finding: each of the runner's four ``logger.exception`` sites printed
    ``str(e)``, and the traceback that repeats it, to the stderr an MCP client keeps."""
    kind = 'TimeoutError' if site == 'tool TimeoutError' else 'RuntimeError'
    name, params = 'raise_exc', {'kind': kind, 'text': FAILURE_TEXT}
    if site == 'credential check':

        async def broken(timeout: float, tried: Any = ()) -> NoReturn:
            raise RuntimeError(FAILURE_TEXT)

        monkeypatch.setattr(runner_module, 'ensure_controller_credentials', broken)
        registry = fakes.fake_registry(tmp_path, credentials='controller')
        runner = ToolRunner(registry, settings=ServerSettings())
        name, params = 'no_params', {}
    elif site == 'packaging':

        def unpackable(*_: Any) -> NoReturn:
            raise RuntimeError(FAILURE_TEXT)

        monkeypatch.setattr(ToolRunner, '_success', staticmethod(unpackable))
        name, params = 'no_params', {}
    seen: list[str] = []
    handler = logger.add(seen.append, level=level, diagnose=False)  # as the server's stderr
    try:
        out = await runner.run(name, params, 'execute_tool')
    finally:
        logger.remove(handler)
    _assert_clean(out)
    assert out.isError is True
    text = ''.join(seen)
    assert f'MCP tool {name} failed: {kind}: connect failed for {REDACTED}' in text
    assert f'password={REDACTED}' in text
    for secret in (*SECRETS, LOG_SENTINEL):
        assert secret not in text
    assert ('Traceback (most recent call last)' in text) == (level == 'DEBUG')


# ---------------------------------------------------------------------------
# Direct surface, over the in-memory protocol
# ---------------------------------------------------------------------------


@pytest.fixture
def direct(runner: ToolRunner, monkeypatch: pytest.MonkeyPatch):
    """A direct-surface server over the fakes, with the runner fixture's secrets exported."""
    monkeypatch.setattr(server, 'get_registry', lambda: runner.registry)
    return server.create_server('direct')


async def _direct_call(direct, name: str, args: dict[str, Any] | None = None):
    async with create_connected_server_and_client_session(direct._mcp_server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
        out = await session.call_tool(name, args or {})
    _assert_clean(out)
    return out, tools.get(name)


async def test_direct_model_result_is_masked_and_still_validates(direct) -> None:
    out, tool = await _direct_call(direct, 'returns_device')
    assert out.isError is False
    assert out.structuredContent == {
        'name': 'USW Flex XG',
        'x_authkey': REDACTED,
        'x_has_ssh_hostkey': True,
    }
    jsonschema.validate(out.structuredContent, tool.outputSchema)
    assert json.loads(out.content[0].text) == out.structuredContent


async def test_direct_wrap_output_list_is_masked_and_still_validates(direct) -> None:
    out, tool = await _direct_call(direct, 'returns_device_list')
    assert out.isError is False
    assert out.structuredContent == {
        'result': [{'name': 'sw', 'x_authkey': REDACTED, 'note': f'token is {REDACTED}'}]
    }
    jsonschema.validate(out.structuredContent, tool.outputSchema)


async def test_direct_untyped_result_is_masked(direct) -> None:
    out, tool = await _direct_call(direct, 'returns_untyped')
    assert tool.outputSchema is None
    assert out.isError is False and out.structuredContent is None
    assert json.loads(out.content[0].text) == {'x_authkey': REDACTED, 'echo': REDACTED}


async def test_direct_exception_text_is_masked(direct) -> None:
    text = f'connect failed for {fakes.SECRET_API_KEY}'
    out, _ = await _direct_call(direct, 'raise_exc', {'kind': 'RuntimeError', 'text': text})
    assert out.isError is True
    assert out.content[0].text.startswith(
        f'[TOOL_FAILED] RuntimeError: connect failed for {REDACTED}'
    )


async def test_direct_handler_validation_error_is_masked(direct) -> None:
    out, _ = await _direct_call(direct, 'raise_validation', {'value': fakes.SECRET_TOKEN})
    assert out.isError is True
    assert out.content[0].text.startswith('[TOOL_FAILED] ValidationError: ')


async def test_config_status_resource_has_key_names_only(direct) -> None:
    async with create_connected_server_and_client_session(direct._mcp_server) as session:
        status = await session.read_resource('unifi://config/status')  # type: ignore[arg-type]
    text = status.contents[0].text  # type: ignore[union-attr]
    for secret in SECRETS:
        assert secret not in text
    families = json.loads(text)['families']
    assert 'UNIFI_CONSOLE_API_TOKEN' in families['controller']['present']
    assert 'UNIFI_NETWORK_API_KEY' in families['network_api']['present']
    assert 'PROTECT_PASSWORD' in families['protect']['present']
    assert 'ROUTEROS_PASSWORD' in families['routeros']['present']
