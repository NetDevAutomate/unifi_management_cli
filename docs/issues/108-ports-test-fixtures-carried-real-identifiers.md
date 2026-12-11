---
title: "The ports test fixtures carried a real switch MAC, name and address in one local commit"
date: 2026-11-15
status: resolved (history rewritten 2026-11-15 before any push)
severity: medium
components: [tests/ports]
found_by: tests/test_docs_consistency.py privacy detectors, while wiring the ports package
---

# The ports test fixtures carried a real switch MAC, name and address

## Problem

`tests/ports/conftest.py` as first written (commit `0f7f7dc`, local, never pushed) used the
site's real switch MAC, device name and management address as fixture values, and
`tests/ports/test_apply.py`, `test_planner.py` and `test_pure.py` repeated them. The repository
rule (`CONTRIBUTING.md`) is that fixtures use documentation values only: RFC 5737 addresses,
`02:00:00:…` MACs and generic device names. `tests/test_docs_consistency.py` has detectors for
exactly this (`test_tests_and_scripts_hold_no_identifier_from_the_local_captures`,
`test_no_device_name_from_the_local_captures`); they were not run before that commit because
only `tests/ports` was.

## Impact

The values are in one local commit's history. Nothing was pushed, so nothing left the machine.
If the branch is pushed as is, the identifiers reach GitHub's history even though the tip is
clean.

## Fix

The working tree was fixed in the commit after `0f7f7dc`: `02:00:00:00:00:0a`, `Desk Switch
5-port`, `192.0.2.182`, and the partial-name lookup test uses `desk switch`. The privacy
detectors pass.

## Decision needed

Before the branch is pushed: squash or rewrite `0f7f7dc` so the identifiers never reach the
remote (history rewriting needs the operator's say-so, so it was not done automatically), or
accept that one local-only commit holds them. The checklist item to add: run the whole suite,
not just the new package's tests, before the first commit of a new test tree.

## Resolution (2026-11-15)

The operator chose the rewrite. The fixture-fix commit was squashed into the first ports commit
with `git rebase -i` (`fixup`), so no revision on the branch ever held the identifiers;
verified with `git grep` over every commit since `d31f4a3`. The pre-rewrite tip is kept locally
as `backup/pre-108-rewrite` until the operator deletes it.
