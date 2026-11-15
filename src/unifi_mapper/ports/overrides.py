"""Pure functions over a device's ``port_overrides`` array.

``port_overrides`` is written back to the controller as a whole array (``PUT
rest/device/{id}``), so a change to one port is a rewrite of every port's override. The
risk that makes this module exist is collateral loss: an entry for another port dropped or
altered on the way through. :func:`merge_port_override` therefore copies every untouched
entry field-for-field (the only exception is an invalid ``speed`` on the *target* entry,
which the controller rejects), and :func:`fingerprint` lets a plan prove at apply time that
the array it read is the array still on the device.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any


VALID_SPEEDS = frozenset({10, 100, 1000, 2500, 5000, 10000, 20000, 25000, 40000, 50000, 100000})


def merge_port_override(
    existing: list[dict[str, Any]], port_idx: int, patch: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return ``existing`` with ``patch`` applied to the entry for ``port_idx``.

    Entries for other ports are deep-copied unchanged. A missing entry is created with
    ``setting_preference: manual`` so the controller treats it as an operator override.
    An invalid ``speed`` on the target entry is dropped. Order is preserved; a new entry
    goes last.
    """
    merged: list[dict[str, Any]] = []
    found = False
    for entry in existing:
        if entry.get('port_idx') == port_idx:
            found = True
            updated = copy.deepcopy(entry)
            updated.update(patch)
            if 'speed' in updated and updated['speed'] not in VALID_SPEEDS:
                del updated['speed']
            merged.append(updated)
        else:
            merged.append(copy.deepcopy(entry))
    if not found:
        new_entry: dict[str, Any] = {'port_idx': port_idx, 'setting_preference': 'manual'}
        new_entry.update(patch)
        merged.append(new_entry)
    return merged


def fingerprint(overrides: list[dict[str, Any]]) -> str:
    """SHA-256 of the array, independent of entry order and key order."""
    canonical = sorted(
        (json.dumps(entry, sort_keys=True, separators=(',', ':')) for entry in overrides),
    )
    return hashlib.sha256('\n'.join(canonical).encode()).hexdigest()


def overrides_diff(
    before: list[dict[str, Any]], after: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Per-port ``{port_idx, before, after}`` for every entry that differs; empty if none."""
    before_by = {e.get('port_idx'): e for e in before}
    after_by = {e.get('port_idx'): e for e in after}
    diff: list[dict[str, Any]] = []
    for idx in sorted(set(before_by) | set(after_by), key=lambda i: (i is None, i)):
        b, a = before_by.get(idx, {}), after_by.get(idx, {})
        if b == a:
            continue
        keys = sorted(set(b) | set(a) - {'port_idx'})
        diff.append(
            {
                'port_idx': idx,
                'before': {k: b[k] for k in keys if k in b and b.get(k) != a.get(k)},
                'after': {k: a[k] for k in keys if k in a and b.get(k) != a.get(k)},
            }
        )
    return diff
