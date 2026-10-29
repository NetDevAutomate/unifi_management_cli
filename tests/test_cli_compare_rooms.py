"""The comparison command and room convenience flag share one implementation."""

import json
import pytest
from typer.testing import CliRunner
from types import SimpleNamespace
from unifi_mapper import typer_cli


@pytest.fixture
def paired(monkeypatch):
    from unifi_mapper.diagnostics.ap_room import compare

    calls = []

    async def call(ap, reference_ap, history_hours=24, sample_seconds=0):
        calls.append((ap, reference_ap, history_hours, sample_seconds))
        return SimpleNamespace(
            execution='finished',
            to_json_dict=lambda: {
                'left': {'name': ap},
                'right': {'name': reference_ap},
                'shared_snapshots': True,
            },
        )

    monkeypatch.setattr(compare, 'compare_ap_rooms', call)
    monkeypatch.setattr(typer_cli, 'load_env_from_config', lambda path: None)
    return calls


@pytest.mark.parametrize(
    'args',
    [
        ['diagnose', 'compare-rooms', 'Office AP', 'Reference AP'],
        ['diagnose', 'room', 'Office AP', '--compare-ap', 'Reference AP'],
        ['diagnose', 'ap-room', 'Office AP', '--compare-ap', 'Reference AP'],
    ],
)
def test_both_comparison_spellings_use_the_same_pair_service(paired, args):
    result = CliRunner().invoke(typer_cli.app, [*args, '--sample-seconds', '100', '--json'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['shared_snapshots'] is True
    assert paired == [('Office AP', 'Reference AP', 24, 100)]


def test_model_and_real_ap_comparisons_are_not_silently_combined(paired):
    result = CliRunner().invoke(
        typer_cli.app,
        [
            'diagnose',
            'room',
            'AP A',
            '--compare',
            'U7-Pro',
            '--compare-ap',
            'AP B',
        ],
    )
    assert result.exit_code == 2
    assert 'cannot combine' in result.output.lower()
    assert paired == []


@pytest.mark.parametrize('format_args', [[], ['--markdown']])
def test_presentation_budget_failure_exits_cleanly(paired, monkeypatch, format_args):
    from unifi_mapper.core.utils.errors import ToolError
    from unifi_mapper.diagnostics.ap_room import compare

    def oversized(*args, **kwargs):
        raise ToolError(message='Presentation exceeds byte budget', error_code='RESULT_TOO_LARGE')

    monkeypatch.setattr(compare, 'render_comparison', oversized)
    result = CliRunner().invoke(
        typer_cli.app, ['diagnose', 'compare-rooms', 'Lounge', 'Office', *format_args]
    )
    assert result.exit_code == 1
    assert result.stdout == ''
    assert 'Presentation exceeds byte budget' in result.stderr
    assert 'Traceback' not in result.output
