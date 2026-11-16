"""`radio auto-channel` explains its plan and refuses to apply into an IoT channel lock.

On 2026-10-29 an SSID's IoT Optimization ("Lock 2.4 GHz to Channel 6 (All APs)") had pinned
every AP to channel 6. `radio auto-channel --apply` snapshotted, then sent seven PUTs the
controller refused with ``api.err.RadioChannelLockedByIot``. The lock is a WLAN field
(``iot_channel_lock``) that is readable before anything is written, so the command now reads
it first: a dry run warns, an apply stops before the snapshot. The same incident showed a
plan with no reasons, so the tables gained a Why column and a scoring-basis panel.

Every test runs under ``isolated_credentials`` and patches the two controller reads the
command makes, so nothing here needs a controller.
"""

from __future__ import annotations

import httpx
import pytest
from tests.fixtures_unifi import FAKE_TOKEN
from typer.testing import CliRunner
from unifi_mapper import typer_cli
from unifi_mapper.analysis import channel_optimiser
from unifi_mapper.core.utils.auth import Credentials
from unifi_mapper.core.utils.client import SharedControllerClient
from unifi_mapper.typer_cli import app


pytestmark = pytest.mark.usefixtures('isolated_credentials')

runner = CliRunner()
API = '/proxy/network/api/s/default'


class LoginOnlyTransport(httpx.MockTransport):
    """A controller that answers only the token login and records every request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        super().__init__(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if request.method == 'GET' and request.url.path == '/api/system':
            return httpx.Response(200, json={})
        if request.method == 'GET' and request.url.path == f'{API}/self':
            return httpx.Response(200, json={'meta': {'rc': 'ok'}, 'data': []})
        raise AssertionError(f'unexpected request {request.method} {request.url.path}')


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> LoginOnlyTransport:
    mock = LoginOnlyTransport()
    credentials = Credentials(host='192.0.2.1', api_token=FAKE_TOKEN)
    monkeypatch.setattr(
        typer_cli,
        '_shared_client_factory',
        lambda: SharedControllerClient(credentials, inner_transport=mock),
    )
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)
    # Rich wraps table cells and plain lines to the terminal width; a wide console keeps the
    # phrases the assertions look for on one line. Rich freezes the width from COLUMNS when
    # the Console is built (at import), so setting the env var here is too late when the
    # invoking shell exported COLUMNS (CI, agent sandboxes); pin the module console too.
    monkeypatch.setenv('COLUMNS', '250')
    monkeypatch.setenv('TERM', 'xterm-256color')  # a dumb TERM pins Rich to 80 columns
    monkeypatch.setattr(typer_cli.console, '_width', 250)
    return mock


def _locked_state() -> dict:
    """Three APs, all on 2.4 GHz channel 6 — what an IoT channel lock leaves behind."""
    aps = []
    for name, util in (('Charlie U6-Pro', 95), ('Alpha U6-Pro', 92), ('Bravo U6 Pro', 88)):
        aps.append(
            {
                'device_id': f'id-{name}',
                'name': name,
                'mac': f'mac-{name}',
                'radios': {
                    '2.4GHz': {
                        'channel': 6,
                        'utilization': util,
                        'interference': 0,
                        'num_sta': 4,
                        'ht': '20',
                    }
                },
            }
        )
    return {
        'timestamp': '2026-10-29T13:21:25',
        'aps': aps,
        'neighbour_scores': {'5ghz': {}, '24ghz': {1: 6.0, 6: 13.0, 11: 6.0, 13: 2.0}},
    }


IOT_LOCK = [{'name': 'IoT', 'wlan_id': '0560b644', 'bands': ['2g']}]


@pytest.fixture
def locked_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _state() -> dict:
        return _locked_state()

    async def _locks() -> list[dict]:
        return list(IOT_LOCK)

    monkeypatch.setattr(channel_optimiser, 'analyze_channels', _state)
    monkeypatch.setattr(channel_optimiser, 'read_iot_channel_locks', _locks)


def test_dry_run_explains_each_choice_and_warns_about_the_lock(
    transport: LoginOnlyTransport, locked_controller: None
) -> None:
    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '2.4GHz'])

    assert result.exit_code == 0, result.output
    assert 'Why' in result.output
    assert 'lowest score' in result.output
    assert 'unmeasured' in result.output  # channels 1 and 11 have no AP on them
    assert 'scoring basis' in result.output
    assert 'cannot be applied yet' in result.output
    assert "'IoT'" in result.output
    assert 'DRY RUN' in result.output
    assert all(method != 'PUT' for method, _ in transport.calls)


def test_apply_refuses_before_the_snapshot_while_the_lock_is_on(
    transport: LoginOnlyTransport, locked_controller: None
) -> None:
    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '2.4ghz', '--apply'])

    assert result.exit_code == 1, result.output
    assert 'Refusing to apply' in result.stderr
    assert "'IoT'" in result.stderr
    assert '--unlock-iot' in result.stderr  # the way out is named
    assert 'Saving snapshot' not in result.output
    assert all(method != 'PUT' for method, _ in transport.calls)


def test_dry_run_with_unlock_iot_says_what_the_apply_would_clear(
    transport: LoginOnlyTransport, locked_controller: None
) -> None:
    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '2.4ghz', '--unlock-iot'])

    assert result.exit_code == 0, result.output
    assert 'need the IoT channel lock cleared first' in result.output
    assert 'would set iot_channel_lock=False' in result.output
    assert "'IoT'" in result.output
    assert 'DRY RUN' in result.output
    assert all(method != 'PUT' for method, _ in transport.calls)


def test_apply_with_unlock_iot_clears_the_lock_then_writes_through_one_site(
    monkeypatch: pytest.MonkeyPatch, transport: LoginOnlyTransport, locked_controller: None
) -> None:
    """The unlock and the radio writes go through `apply_auto_channel`, unlock first."""
    from pathlib import Path
    from unifi_mapper.analysis import radio_config

    seen: dict[str, object] = {}

    async def _no_snapshot(output_path: Path | None = None, **_: object) -> dict:
        seen['snapshot'] = output_path
        return {'aps': []}

    async def _fake_apply_auto_channel(
        changes: list[dict], unlock: list[dict] | None = None
    ) -> dict:
        seen['changes'] = changes
        seen['unlock'] = unlock
        return {
            'unlocked': [
                {
                    'ssid': 'IoT',
                    'diff': {'iot_channel_lock': (True, False)},
                    'applied': True,
                    'verification': {'ok': True, 'applied': {}, 'not_applied': {}, 'drifted': {}},
                }
            ],
            'results': [
                {
                    'device_id': c['device_id'],
                    'name': c['device_id'],
                    'radio': c['radio'],
                    'status': 'APPLIED',
                }
                for c in changes
            ],
        }

    monkeypatch.setattr(radio_config, 'snapshot_radio_config', _no_snapshot)
    monkeypatch.setattr(channel_optimiser, 'apply_auto_channel', _fake_apply_auto_channel)

    result = runner.invoke(
        app, ['radio', 'auto-channel', '--band', '2.4ghz', '--apply', '--unlock-iot']
    )

    assert result.exit_code == 0, result.output
    assert seen['unlock'] == IOT_LOCK
    assert seen['snapshot'] is not None  # snapshot still taken before the write
    assert {c['radio'] for c in seen['changes']} == {'ng'}
    assert len(seen['changes']) == 2  # Charlie and Alpha move, Bravo keeps channel 6
    assert 'Clearing iot_channel_lock' in result.output
    assert 'iot_channel_lock True -> False' in result.output
    assert 'other WLAN fields verified unchanged' in result.output
    assert 'APPLIED' in result.output
    assert 're-tick' in result.output  # the unlock is not in the radio snapshot
    assert all(method != 'PUT' for method, _ in transport.calls)


def test_apply_with_unlock_iot_reports_a_failed_unlock_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, transport: LoginOnlyTransport, locked_controller: None
) -> None:
    from pathlib import Path
    from unifi_mapper.analysis import radio_config
    from unifi_mapper.core.utils.errors import ErrorCodes, ToolError

    async def _no_snapshot(output_path: Path | None = None, **_: object) -> dict:
        return {'aps': []}

    async def _drifted(changes: list[dict], unlock: list[dict] | None = None) -> dict:
        raise ToolError(
            message="WLAN 'IoT' write did not verify — drifted={'wpa3_transition': (False, True)}",
            error_code=ErrorCodes.API_ERROR,
        )

    monkeypatch.setattr(radio_config, 'snapshot_radio_config', _no_snapshot)
    monkeypatch.setattr(channel_optimiser, 'apply_auto_channel', _drifted)

    result = runner.invoke(
        app, ['radio', 'auto-channel', '--band', '2.4ghz', '--apply', '--unlock-iot']
    )

    assert result.exit_code == 1, result.output
    assert 'IoT channel lock not cleared, no radio written' in result.stderr
    assert 'wpa3_transition' in result.stderr


def test_no_explain_hides_the_why_column(
    transport: LoginOnlyTransport, locked_controller: None
) -> None:
    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '2.4ghz', '--no-explain'])

    assert result.exit_code == 0, result.output
    assert 'Why' not in result.output
    assert 'scoring basis' not in result.output
    assert 'cannot be applied yet' in result.output  # the lock warning does not depend on it


def test_unknown_band_fails_loudly_instead_of_reporting_zero_changes(
    transport: LoginOnlyTransport, locked_controller: None
) -> None:
    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '6ghz'])

    assert result.exit_code == 1, result.output
    assert 'band must be one of' in result.stderr
    assert transport.calls == []  # rejected before any controller read


def test_unlocked_controller_does_not_read_or_warn(
    monkeypatch: pytest.MonkeyPatch, transport: LoginOnlyTransport
) -> None:
    # Already spread 1/6/11 with equal load: every AP keeps its channel, so there is
    # nothing to apply and the lock is never read.
    state = _locked_state()
    for ap in state['aps']:
        ap['radios']['2.4GHz']['channel'] = {'Charlie U6-Pro': 1, 'Alpha U6-Pro': 6}.get(
            ap['name'], 11
        )
        ap['radios']['2.4GHz']['utilization'] = 60
    state['neighbour_scores']['24ghz'] = {1: 6.0, 6: 6.0, 11: 6.0, 13: 2.0}

    async def _state() -> dict:
        return state

    async def _unexpected() -> list[dict]:
        raise AssertionError('the lock must only be read when there are 2.4GHz changes')

    monkeypatch.setattr(channel_optimiser, 'analyze_channels', _state)
    monkeypatch.setattr(channel_optimiser, 'read_iot_channel_locks', _unexpected)

    result = runner.invoke(app, ['radio', 'auto-channel', '--band', '2.4ghz'])

    assert result.exit_code == 0, result.output
    assert '0 changes needed' in result.output
    assert 'cannot be applied yet' not in result.output
