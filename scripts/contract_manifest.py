#!/usr/bin/env python3
"""Pin the contract recordings: ``tests/contract/MANIFEST.sha256`` (issue 109).

The recordings under ``tests/contract/fixtures/controller/`` are the controller the contract
suite runs against, in this repository and (as a subprocess pinned to a git ref) in the
consumer's. A fixture edit that is not meant is a contract change nobody reviewed, so their
SHA-256 hashes are pinned in a manifest the test suite checks. Regenerate it on purpose::

    uv run python scripts/contract_manifest.py --write   # after a reviewed re-capture
    uv run python scripts/contract_manifest.py           # check; exit 1 on drift

The manifest has one ``<sha256>  <path>`` line per recording, in path order, so ``shasum -a 256
-c`` reads it too.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / 'tests' / 'contract'
FIXTURES = CONTRACT / 'fixtures' / 'controller'
MANIFEST = CONTRACT / 'MANIFEST.sha256'


def fixture_hashes(fixtures: Path | None = None) -> dict[str, str]:
    """Return ``{path relative to tests/contract: sha256 hex}`` for every recording, sorted."""
    fixtures = FIXTURES if fixtures is None else fixtures
    hashes: dict[str, str] = {}
    for path in sorted(fixtures.glob('*.json')):
        relative = path.relative_to(fixtures.parent.parent).as_posix()
        hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def render(hashes: dict[str, str]) -> str:
    """The manifest text for ``hashes``: ``shasum`` format, one line per file."""
    return ''.join(f'{digest}  {path}\n' for path, digest in sorted(hashes.items()))


def parse(text: str) -> dict[str, str]:
    """Read a manifest back into ``{path: sha256}``; blank lines and ``#`` comments are skipped."""
    hashes: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        digest, _, path = line.partition('  ')
        if len(digest) != 64 or not path:
            raise ValueError(f'not a manifest line: {line!r}')
        hashes[path] = digest
    return hashes


def drift(fixtures: Path | None = None, manifest: Path | None = None) -> list[str]:
    """Return one line per recording that is missing, unpinned or changed; empty when pinned."""
    manifest = MANIFEST if manifest is None else manifest
    pinned = parse(manifest.read_text(encoding='utf-8')) if manifest.is_file() else {}
    actual = fixture_hashes(fixtures)
    problems = [f'{path}: not in the manifest' for path in actual if path not in pinned]
    problems += [f'{path}: in the manifest but missing' for path in pinned if path not in actual]
    problems += [
        f'{path}: changed (manifest {pinned[path][:12]}, file {actual[path][:12]})'
        for path in actual
        if path in pinned and pinned[path] != actual[path]
    ]
    return sorted(problems)


def main(argv: list[str] | None = None) -> int:
    """Check the manifest (exit 1 on drift) or rewrite it with ``--write``."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--write', action='store_true', help='regenerate the manifest')
    args = parser.parse_args(argv)
    if args.write:
        MANIFEST.write_text(render(fixture_hashes()), encoding='utf-8')
        print(f'wrote {MANIFEST.relative_to(REPO)} ({len(fixture_hashes())} recordings)')
        return 0
    problems = drift()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print('run: uv run python scripts/contract_manifest.py --write', file=sys.stderr)
        return 1
    print(f'{MANIFEST.relative_to(REPO)}: {len(fixture_hashes())} recordings pinned')
    return 0


if __name__ == '__main__':
    sys.exit(main())
