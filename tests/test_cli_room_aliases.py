"""Compatibility spellings execute the same guarded AP audit command."""

import pytest
from tests.diagnostics.ap_room.test_service import Clock, Reader
from typer.testing import CliRunner
from unifi_mapper import typer_cli
from unifi_mapper.diagnostics.ap_room import service


@pytest.fixture
def fake_auditor(monkeypatch):
    class Auditor:
        def __init__(self):
            self.requests = []

        async def run(self, request):
            self.requests.append(request)
            clock = Clock()
            auditor = service.APRoomAuditor(reader=Reader(clock), clock=clock)
            return await auditor.run(request.model_copy(update={'ap': 'AP A'}))

    auditor = Auditor()
    monkeypatch.setattr(service, 'default_auditor', lambda: auditor)
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)
    return auditor


def test_previously_suggested_room_command_runs(fake_auditor):
    result = CliRunner().invoke(
        typer_cli.app,
        ['diagnose', 'room', 'Office AP', '--compare', 'U7-Pro'],
    )
    assert result.exit_code == 0, result.output
    assert fake_auditor.requests[0].ap == 'Office AP'
    assert fake_auditor.requests[0].compare_model == 'U7-Pro'
    assert 'Upgrade: U7-Pro' in result.stdout


@pytest.mark.parametrize('command', ['ap-room', 'room'])
@pytest.mark.parametrize('compare_option', ['--compare-model', '--compare'])
@pytest.mark.parametrize('output_option', ['--json', '--markdown'])
def test_aliases_preserve_all_audit_options(command, compare_option, output_option, fake_auditor):
    options = [
        '--history-hours',
        '12',
        '--sample-seconds',
        '30',
        '--include-client',
        '02:00:00:00:02:01',
        '--include-client',
        '02:00:00:00:02:02',
        '--price',
        'GBP:185.00',
        '--quote-date',
        '2026-10-29',
        '--price-includes-tax',
        '--price-excludes-delivery',
        '--budget',
        'GBP:200.00',
        '--replacement-mac',
        '02:00:00:00:03:01',
        '--candidate-firmware',
        'test-firmware',
        '--lan-destination',
        '02:00:00:00:02:02',
        '--mounting',
        'ceiling',
        '--environment',
        'indoor',
        output_option,
    ]
    runner = CliRunner()
    canonical = runner.invoke(
        typer_cli.app,
        ['diagnose', 'ap-room', 'AP A', '--compare-model', 'U7-Pro', *options],
    )
    aliased = runner.invoke(
        typer_cli.app,
        ['diagnose', command, 'AP A', compare_option, 'U7-Pro', *options],
    )
    assert canonical.exit_code == 0, canonical.output
    assert aliased.exit_code == 0, aliased.output
    assert fake_auditor.requests[-1] == fake_auditor.requests[-2]
    assert aliased.stdout == canonical.stdout


@pytest.mark.parametrize('command', ['ap-room', 'room'])
def test_alias_help_never_loads_config_or_authenticates(command, monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail('help must not load configuration or create a controller client')

    monkeypatch.setattr(typer_cli, 'load_env_from_config', unexpected_call)
    monkeypatch.setattr(typer_cli, '_shared_client_factory', unexpected_call)
    monkeypatch.setattr(service, 'default_auditor', unexpected_call)
    result = CliRunner().invoke(typer_cli.app, ['diagnose', command, '--help'])
    assert result.exit_code == 0, result.output
    assert '--compare-model' in result.stdout
    assert '--compare' in result.stdout


@pytest.mark.parametrize('command', ['ap-room', 'room'])
@pytest.mark.parametrize(
    ('options', 'error'),
    [
        (['--sample-seconds', '1'], 'sample_seconds must be 0'),
        (['--history-hours', '169'], '169 is not in the range'),
        (['--compare'], 'requires an argument'),
        (['--compare', ''], 'String should have at least 1 character'),
        (['--compare', ' '], 'selector must not be blank'),
        (['--json', '--markdown'], 'mutually exclusive'),
        (['--price-includes-tax'], 'quote metadata requires --price'),
        (['--unexpected-option'], 'No such option: --unexpected-option'),
    ],
)
def test_aliases_reject_bad_options_before_auditing(command, options, error, fake_auditor):
    result = CliRunner().invoke(typer_cli.app, ['diagnose', command, 'AP A', *options])
    assert result.exit_code == 2, result.output
    assert error in result.output
    assert fake_auditor.requests == []
