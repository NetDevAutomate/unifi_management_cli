"""The recordings are pinned: an unreviewed fixture edit fails here, not in a consumer."""

from __future__ import annotations

import pytest
from pathlib import Path
from tests.contract.controller_stub import FIXTURE_FILES, FIXTURES
from tests.script_modules import load_script


MANIFEST = Path(__file__).parent / 'MANIFEST.sha256'


@pytest.fixture
def manifest_script(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201 - a loaded module
    return load_script('contract_manifest', monkeypatch)


def test_the_manifest_pins_every_recording_as_it_is(manifest_script) -> None:  # noqa: ANN001
    assert MANIFEST.is_file(), 'run: uv run python scripts/contract_manifest.py --write'
    assert manifest_script.drift() == []
    pinned = manifest_script.parse(MANIFEST.read_text(encoding='utf-8'))
    assert sorted(pinned) == sorted(f'fixtures/controller/{name}' for name in FIXTURE_FILES)
    assert manifest_script.render(pinned) == MANIFEST.read_text(encoding='utf-8')


def test_drift_names_a_changed_missing_and_unpinned_recording(
    manifest_script, tmp_path: Path
) -> None:  # noqa: ANN001
    fixtures = tmp_path / 'fixtures' / 'controller'
    fixtures.mkdir(parents=True)
    for name in FIXTURE_FILES:
        (fixtures / name).write_bytes((FIXTURES / name).read_bytes())
    manifest = tmp_path / 'MANIFEST.sha256'
    manifest.write_text(manifest_script.render(manifest_script.fixture_hashes(fixtures)))
    assert manifest_script.drift(fixtures, manifest) == []

    (fixtures / 'sta.json').write_text('[]\n')
    (fixtures / 'device.json').unlink()
    (fixtures / 'extra.json').write_text('[]\n')
    problems = manifest_script.drift(fixtures, manifest)
    assert [p.split(':')[0] for p in problems] == [
        'fixtures/controller/device.json',
        'fixtures/controller/extra.json',
        'fixtures/controller/sta.json',
    ]
    assert 'missing' in problems[0] and 'not in the manifest' in problems[1]
    assert 'changed' in problems[2]


def test_check_mode_exits_one_on_drift_and_zero_when_pinned(
    manifest_script,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:  # noqa: ANN001
    assert manifest_script.main([]) == 0
    assert 'recordings pinned' in capsys.readouterr().out
    fixtures = tmp_path / 'fixtures' / 'controller'
    fixtures.mkdir(parents=True)
    (fixtures / 'sta.json').write_text('[]\n')
    monkeypatch.setattr(manifest_script, 'FIXTURES', fixtures)
    assert manifest_script.main([]) == 1
    err = capsys.readouterr().err
    assert 'sta.json: changed' in err and '--write' in err


def test_parse_rejects_a_malformed_line(manifest_script) -> None:  # noqa: ANN001
    with pytest.raises(ValueError, match='not a manifest line'):
        manifest_script.parse('abc  fixtures/controller/sta.json\n')
    assert manifest_script.parse('# comment\n\n') == {}
