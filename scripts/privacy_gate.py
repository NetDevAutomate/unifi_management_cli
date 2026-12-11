#!/usr/bin/env python3
"""Refuse a commit or a push that adds a device name or identifier from the local captures.

``tests/test_docs_consistency.py`` already fails when the tracked tree holds a device or
client name, MAC, serial, ID or address found in ``reports/*.json``. That check looks at the
tree as it is now, runs only when someone runs the suite, and skips when ``reports/`` is
empty, which it is in every git worktree. A name can therefore be committed, replaced in a
later commit, and still be pushed inside the earlier one. This gate closes that gap:

- ``--staged`` (the pre-commit hook) checks the lines the staged change adds.
- ``--pushed`` (the pre-push hook) checks the lines each commit in the pushed range adds, so
  a name that a later commit removed is still found.
- ``--range A..B`` does the same for any range, by hand.

It uses the test module's own collectors and detectors, so "what counts" has one definition.
A name counts in any file; an identifier counts under ``tests/`` and ``scripts/``, as in the
tests. Only the commit, file, line number and kind are printed, never the value.

The captures are read from ``--captures``, else ``reports/`` in this checkout, else
``reports/`` in the main checkout a worktree belongs to. With none, the gate warns and
passes, unless ``git config unifi.requireCaptures true`` is set, when it fails. Set that on
a machine that holds captures, so losing them cannot turn the gate off without notice.

Exit 0 when nothing was found, 1 for a finding or for required captures that are missing.
"""

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import NamedTuple


REPO = Path(__file__).resolve().parents[1]
IDENTIFIER_PREFIXES = ('tests/', 'scripts/')
HUNK = re.compile(r'^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
COMMIT_MARK = '\x00commit '
PATCH_MARK = '\x00patch'
MESSAGE = '(commit message)'
# -U0: added lines only need their own text. remerge shows, for a merge, what its author
# changed by hand on top of the automatic merge, in ordinary two-way diff syntax.
DIFF_OPTIONS = ('-U0', '--no-color', '--no-ext-diff', '--no-textconv')
LOG_FORMAT = '--format=%x00commit %H%n%B%n%x00patch'


class AddedLine(NamedTuple):
    """One line a change adds: where it is and what it says."""

    commit: str
    path: str
    line: int
    text: str


def _git(args: Sequence[str], cwd: Path) -> str:
    """Return the output of ``git <args>`` run in ``cwd``; raise when git fails."""
    result = subprocess.run(
        ['git', *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=True,
    )
    return result.stdout


def added_lines(patch: str) -> Iterator[AddedLine]:
    """Yield every line that ``git diff`` or ``git log -p`` output, made with ``-U0``, adds.

    A commit's message lines are yielded too, under the path ``(commit message)``: a name in
    a message is published with the commit.

    Args:
        patch: The diff text. ``pushed_patch`` marks each commit with a NUL, ``commit`` and
            the hash, then its message, then a NUL and ``patch``; a plain diff has no marks
            and its lines are reported as ``staged``.

    Yields:
        The added lines in order, each with the line number it has in the new file.
    """
    commit, path, number = 'staged', '', 0
    removed_left = added_left = 0
    in_message = False
    for raw in patch.split('\n'):
        if raw.startswith(COMMIT_MARK):
            commit, path, number = raw[len(COMMIT_MARK) :][:9], '', 0
            removed_left = added_left = 0
            in_message = True
        elif raw.startswith(PATCH_MARK):
            in_message = False
        elif in_message:
            number += 1
            yield AddedLine(commit, MESSAGE, number, raw)
        elif added_left and raw.startswith('+'):
            # Counted from the hunk header, so an added line that itself starts with '++ '
            # is not taken for a file header.
            yield AddedLine(commit, path, number, raw[1:])
            number += 1
            added_left -= 1
        elif removed_left and raw.startswith('-'):
            removed_left -= 1
        elif raw.startswith('+++ '):
            target = raw[4:].strip('"')
            path = target[2:] if target.startswith('b/') else ''
        elif match := HUNK.match(raw):
            removed_left = int(match.group(1) or 1)
            number = int(match.group(2))
            added_left = int(match.group(3) or 1) if path else 0


def find_captures(explicit: Path | None, checkout: Path) -> Path | None:
    """Return the directory holding ``*.json`` captures, or None when there is none.

    Args:
        explicit: The ``--captures`` directory, used alone when given.
        checkout: The checkout the gate runs in.

    Returns:
        ``explicit``, else ``checkout/reports``, else ``reports`` next to the git directory
        the checkout shares (the main checkout of a worktree); None when none has a capture.
    """
    if explicit is not None:
        candidates = [explicit]
    else:
        common = Path(_git(['rev-parse', '--path-format=absolute', '--git-common-dir'], checkout))
        candidates = [checkout / 'reports', Path(str(common).strip()).parent / 'reports']
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob('*.json')):
            return candidate
    return None


def captures_required(checkout: Path) -> bool:
    """True when ``git config unifi.requireCaptures`` is set to a true value."""
    result = subprocess.run(
        ['git', 'config', '--type=bool', '--get', 'unifi.requireCaptures'],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() == 'true'


def pushed_revisions(environ: dict[str, str]) -> list[str]:
    """Return the ``git log`` revision arguments for the commits a push sends.

    pre-commit exports the range as ``PRE_COMMIT_FROM_REF`` and ``PRE_COMMIT_TO_REF``. It
    exports neither when the remote has nothing in common with the pushed branch; then every
    commit that is on no remote-tracking branch is checked.
    """
    start, end = environ.get('PRE_COMMIT_FROM_REF'), environ.get('PRE_COMMIT_TO_REF')
    if start and end:
        return [f'{start}..{end}']
    return [end or 'HEAD', '--not', '--remotes']


def staged_patch(checkout: Path) -> str:
    """Return the diff of the staged change."""
    return _git(['diff', '--cached', *DIFF_OPTIONS], checkout)


def pushed_patch(checkout: Path, revisions: Sequence[str]) -> str:
    """Return the diff of every commit in ``revisions``, merges included."""
    return _git(
        ['log', '-p', '--diff-merges=remerge', LOG_FORMAT, *DIFF_OPTIONS, *revisions],
        checkout,
    )


def problems(lines: Iterator[AddedLine], captures: Path) -> list[str]:
    """Return ``commit path:line: kind`` for each added line the captures identify.

    Args:
        lines: The added lines to check.
        captures: The directory holding the captures.

    Returns:
        The findings in input order, without the value that matched.
    """
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from tests import test_docs_consistency as checks

    pattern = checks._names_pattern(checks.local_device_names(captures))
    captured = checks.captured_identifiers(captures)
    found = []
    for added in lines:
        where = f'{added.commit} {added.path}:{added.line}'
        if pattern is not None and pattern.search(added.text):
            found.append(f'{where}: device name from the local captures')
        if captured and added.path.startswith(IDENTIFIER_PREFIXES):
            for problem in checks.captured_identifier_problems('', added.text, captured):
                found.append(f'{where}: {problem.split(": ", 1)[1]}')
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """Run the gate; return the process exit code."""
    parser = argparse.ArgumentParser(description=(__doc__ or '').splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--staged', action='store_true', help='check the staged change')
    mode.add_argument('--pushed', action='store_true', help='check the commits a push sends')
    mode.add_argument('--range', metavar='A..B', help='check the commits in a range')
    parser.add_argument('--captures', type=Path, help='directory of *.json captures')
    args = parser.parse_args(argv)

    checkout = Path(_git(['rev-parse', '--show-toplevel'], Path.cwd()).strip())
    captures = find_captures(args.captures, checkout)
    if captures is None:
        if captures_required(checkout):
            print(
                'privacy gate: no captures found, and unifi.requireCaptures is set. Restore '
                'reports/*.json (or pass --captures) before committing or pushing.',
                file=sys.stderr,
            )
            return 1
        print(
            'privacy gate: no captures in reports/, so nothing was checked.',
            file=sys.stderr,
        )
        return 0

    if args.staged:
        patch = staged_patch(checkout)
    elif args.pushed:
        patch = pushed_patch(checkout, pushed_revisions(dict(os.environ)))
    else:
        patch = pushed_patch(checkout, [args.range])
    found = problems(added_lines(patch), captures)
    for line in found:
        print(f'privacy gate: {line}', file=sys.stderr)
    if not found:
        return 0
    advice = (
        'Replace each with a placeholder ("Office AP", a 02:00:00:... MAC, 192.0.2.x) and '
        'stage the file again.'
        if args.staged
        else 'These lines are in commits, so a later fix does not remove them: rewrite the '
        'commits named above before pushing.'
    )
    print(
        f'privacy gate: {len(found)} line(s) refused (values not shown). {advice}',
        file=sys.stderr,
    )
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
