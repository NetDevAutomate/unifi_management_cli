"""``scripts/privacy_gate.py``: the commit and push hooks that refuse captured names.

Three commits reached ``main`` in 2026-11 with real access-point names in tests and a spec.
The tree check in ``test_docs_consistency.py`` did not stop them: it skips where ``reports/``
is empty (every git worktree), and a later commit had replaced the names, so the tree was
clean while the earlier commits still held them. They were rewritten before any push.

These tests build a throwaway repository and synthetic captures; no real name or identifier
appears here. Git runs without the system and user configuration, so no hook from the host
runs inside the throwaway repository.
"""

import json
import pytest
import subprocess
import yaml
from pathlib import Path
from tests.script_modules import load_script
from typing import Any


REPO = Path(__file__).resolve().parents[1]
NAME = 'Synthetic Lounge Switch'
# Built at run time, so this file holds no literal a privacy scan could take for real.
CAPTURED_MAC = ':'.join(['3c', '22', 'fb', '12', '34', '56'])


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Any:
    return load_script('privacy_gate', monkeypatch)


@pytest.fixture
def captures(tmp_path: Path) -> Path:
    """A captures directory naming one device and holding its MAC address."""
    directory = tmp_path / 'captures'
    directory.mkdir()
    capture = {'devices': [{'name': NAME, 'mac': CAPTURED_MAC}]}
    (directory / 'capture.json').write_text(json.dumps(capture), encoding='utf-8')
    return directory


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(['git', *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty repository with one commit; the test's working directory."""
    empty = tmp_path / 'gitconfig'
    empty.write_text('', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(empty))
    for variable in ('PRE_COMMIT_FROM_REF', 'PRE_COMMIT_TO_REF', 'GIT_DIR', 'GIT_WORK_TREE'):
        monkeypatch.delenv(variable, raising=False)
    directory = tmp_path / 'repo'
    directory.mkdir()
    _git(directory, 'init', '-q', '-b', 'main')
    _git(directory, 'config', 'user.name', 'Test Author')
    _git(directory, 'config', 'user.email', 'author@example.invalid')
    _commit(directory, 'README.md', 'A project.\n', 'docs: start')
    monkeypatch.chdir(directory)
    return directory


def _commit(repo: Path, path: str, text: str, message: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    _git(repo, 'add', path)
    _git(repo, 'commit', '-q', '-m', message)
    return _git(repo, 'rev-parse', '--short=9', 'HEAD')


def _run(gate: Any, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = gate.main(list(args))
    captured = capsys.readouterr()
    assert captured.out == ''  # everything the gate says goes to stderr
    return code, captured.err


# ---------------------------------------------------------------------------
# Reading a diff
# ---------------------------------------------------------------------------


def test_added_lines_counts_from_the_hunk_header(gate: Any) -> None:
    """An added line that starts with ``++ `` is content, and a deleted file adds nothing."""
    patch = '\n'.join(
        [
            'diff --git a/notes.md b/notes.md',
            '--- a/notes.md',
            '+++ b/notes.md',
            '@@ -3 +3,2 @@ heading',
            '-old line',
            '+new line',
            '+++ b/not-a-header.md',
            '@@ -9,0 +11 @@',
            '+eleventh',
            'diff --git a/gone.md b/gone.md',
            '--- a/gone.md',
            '+++ /dev/null',
            '@@ -1 +0,0 @@',
            '-removed',
            '',
        ]
    )
    assert list(gate.added_lines(patch)) == [
        gate.AddedLine('staged', 'notes.md', 3, 'new line'),
        gate.AddedLine('staged', 'notes.md', 4, '++ b/not-a-header.md'),
        gate.AddedLine('staged', 'notes.md', 11, 'eleventh'),
    ]


def test_added_lines_reports_the_commit_and_its_message(gate: Any) -> None:
    patch = '\n'.join(
        [
            '\x00commit 0123456789abcdef0123456789abcdef01234567',
            'feat: a subject',
            '',
            'A body line.',
            '',
            '\x00patch',
            '',
            'diff --git a/a.py b/a.py',
            '--- a/a.py',
            '+++ b/a.py',
            '@@ -0,0 +1 @@',
            '+x = 1',
            '',
        ]
    )
    lines = list(gate.added_lines(patch))
    assert lines[0] == gate.AddedLine('012345678', gate.MESSAGE, 1, 'feat: a subject')
    assert lines[-1] == gate.AddedLine('012345678', 'a.py', 1, 'x = 1')
    assert [line.path for line in lines[:-1]] == [gate.MESSAGE] * 4


def test_pushed_revisions_follow_what_pre_commit_exports(gate: Any) -> None:
    both = {'PRE_COMMIT_FROM_REF': 'aaa', 'PRE_COMMIT_TO_REF': 'bbb'}
    assert gate.pushed_revisions(both) == ['aaa..bbb']
    # Nothing in common with the remote: every commit that is on no remote-tracking branch.
    assert gate.pushed_revisions({}) == ['HEAD', '--not', '--remotes']
    assert gate.pushed_revisions({'PRE_COMMIT_TO_REF': 'bbb'}) == ['bbb', '--not', '--remotes']


# ---------------------------------------------------------------------------
# The staged change (pre-commit)
# ---------------------------------------------------------------------------


def test_staged_name_is_refused_without_printing_it(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / 'guide.md').write_text(f'Intro.\nPlug it into the {NAME}, port 4.\n', encoding='utf-8')
    _git(repo, 'add', 'guide.md')

    code, err = _run(gate, capsys, '--staged', '--captures', str(captures))

    assert code == 1
    assert 'staged guide.md:2: device name from the local captures' in err
    assert '1 line(s) refused' in err
    assert NAME not in err


def test_staged_placeholder_passes(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / 'guide.md').write_text('Plug it into the Office AP, port 4.\n', encoding='utf-8')
    _git(repo, 'add', 'guide.md')

    assert _run(gate, capsys, '--staged', '--captures', str(captures)) == (0, '')


def test_identifiers_count_under_tests_and_scripts_only(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The tree tests check identifiers in tests/ and scripts/; the gate keeps that scope."""
    line = f"MAC = '{CAPTURED_MAC}'\n"
    for path in ('tests/test_x.py', 'scripts/tool.py', 'docs/guide.md'):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(line, encoding='utf-8')
    _git(repo, 'add', '.')

    code, err = _run(gate, capsys, '--staged', '--captures', str(captures))

    assert code == 1
    assert 'staged tests/test_x.py:1: MAC address from the local captures' in err
    assert 'staged scripts/tool.py:1: MAC address from the local captures' in err
    assert 'docs/guide.md' not in err
    assert CAPTURED_MAC not in err


# ---------------------------------------------------------------------------
# Pushed commits (pre-push)
# ---------------------------------------------------------------------------


def test_a_name_replaced_by_a_later_commit_is_still_found(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The 2026-11 case: the tip is clean, the earlier commit is not."""
    base = _git(repo, 'rev-parse', 'HEAD')
    leaked = _commit(repo, 'tests/test_room.py', f"AP = '{NAME}'\n", 'test: room')
    _commit(repo, 'tests/test_room.py', "AP = 'Office AP'\n", 'test: use a placeholder')
    assert NAME not in (repo / 'tests/test_room.py').read_text(encoding='utf-8')

    code, err = _run(gate, capsys, '--range', f'{base}..HEAD', '--captures', str(captures))

    assert code == 1
    assert f'{leaked} tests/test_room.py:1: device name from the local captures' in err
    assert 'rewrite the commits named above before pushing' in err
    assert NAME not in err


def test_pushed_mode_reads_the_range_pre_commit_exports(
    gate: Any,
    repo: Path,
    captures: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = _git(repo, 'rev-parse', 'HEAD')
    leaked = _commit(repo, 'guide.md', f'See the {NAME}.\n', 'docs: guide')
    clean = _commit(repo, 'other.md', 'Nothing here.\n', 'docs: other')
    monkeypatch.setenv('PRE_COMMIT_FROM_REF', base)
    monkeypatch.setenv('PRE_COMMIT_TO_REF', _git(repo, 'rev-parse', 'HEAD'))

    code, err = _run(gate, capsys, '--pushed', '--captures', str(captures))
    assert code == 1 and f'{leaked} guide.md:1' in err

    # The same push after the first commit already reached the remote: nothing left to refuse.
    monkeypatch.setenv('PRE_COMMIT_FROM_REF', _git(repo, 'rev-parse', 'HEAD~1'))
    assert clean == _git(repo, 'rev-parse', '--short=9', 'HEAD')
    assert _run(gate, capsys, '--pushed', '--captures', str(captures)) == (0, '')


def test_a_name_in_a_commit_message_is_found(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, 'rev-parse', 'HEAD')
    commit = _commit(repo, 'notes.md', 'Fixed.\n', f'fix: the {NAME} dropped its uplink')

    code, err = _run(gate, capsys, '--range', f'{base}..HEAD', '--captures', str(captures))

    assert code == 1
    assert f'{commit} (commit message):1: device name from the local captures' in err
    assert NAME not in err


def test_a_name_typed_into_a_merge_resolution_is_found(
    gate: Any, repo: Path, captures: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A merge's own edits belong to no ordinary commit; the remerge diff shows them."""
    base = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'checkout', '-q', '-b', 'side')
    _commit(repo, 'side.md', 'Side.\n', 'docs: side')
    _git(repo, 'checkout', '-q', 'main')
    _commit(repo, 'main.md', 'Main.\n', 'docs: main')
    _git(repo, 'merge', '-q', '--no-ff', '--no-commit', 'side')
    (repo / 'main.md').write_text(f'Main, next to the {NAME}.\n', encoding='utf-8')
    _git(repo, 'add', 'main.md')
    _git(repo, 'commit', '-q', '-m', 'Merge side')
    merge = _git(repo, 'rev-parse', '--short=9', 'HEAD')

    code, err = _run(gate, capsys, '--range', f'{base}..HEAD', '--captures', str(captures))

    assert code == 1
    assert f'{merge} main.md:1: device name from the local captures' in err
    assert err.count('device name') == 1  # the merged commits themselves are clean


# ---------------------------------------------------------------------------
# Where the captures come from
# ---------------------------------------------------------------------------


def _capture_into(directory: Path) -> None:
    directory.mkdir(parents=True)
    capture = {'devices': [{'name': NAME, 'mac': CAPTURED_MAC}]}
    (directory / 'capture.json').write_text(json.dumps(capture), encoding='utf-8')


def test_a_worktree_reads_the_main_checkouts_captures(
    gate: Any,
    repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reports/ is untracked, so a worktree has none: that is how the names got in."""
    _capture_into(repo / 'reports')
    worktree = tmp_path / 'worktree'
    _git(repo, 'worktree', 'add', '-q', '-b', 'lane', str(worktree))
    assert not (worktree / 'reports').exists()
    (worktree / 'guide.md').write_text(f'See the {NAME}.\n', encoding='utf-8')
    _git(worktree, 'add', 'guide.md')
    monkeypatch.chdir(worktree)

    code, err = _run(gate, capsys, '--staged')

    assert code == 1
    assert 'staged guide.md:1: device name from the local captures' in err


def test_without_captures_the_gate_warns_and_passes(
    gate: Any, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / 'guide.md').write_text(f'See the {NAME}.\n', encoding='utf-8')
    _git(repo, 'add', 'guide.md')

    code, err = _run(gate, capsys, '--staged')

    assert code == 0
    assert 'no captures in reports/, so nothing was checked' in err


def test_required_captures_that_are_missing_fail(
    gate: Any, repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A machine that holds captures sets the switch, so losing them is not a silent pass."""
    _git(repo, 'config', 'unifi.requireCaptures', 'true')

    code, err = _run(gate, capsys, '--staged')

    assert code == 1
    assert 'unifi.requireCaptures is set' in err


# ---------------------------------------------------------------------------
# The hooks
# ---------------------------------------------------------------------------


def test_the_hooks_run_the_gate_at_commit_and_at_push() -> None:
    config = yaml.safe_load((REPO / '.pre-commit-config.yaml').read_text(encoding='utf-8'))
    hooks = {hook['id']: hook for repository in config['repos'] for hook in repository['hooks']}

    staged, pushed = hooks['privacy-gate'], hooks['privacy-gate-push']
    assert staged['entry'] == 'uv run python scripts/privacy_gate.py --staged'
    assert staged['stages'] == ['pre-commit']
    assert pushed['entry'] == 'uv run python scripts/privacy_gate.py --pushed'
    assert pushed['stages'] == ['pre-push']
    for hook in (staged, pushed):
        # Every commit and push is checked, whatever files it touches.
        assert hook['always_run'] is True and hook['pass_filenames'] is False
        assert hook['language'] == 'system'
