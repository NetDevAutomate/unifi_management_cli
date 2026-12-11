"""Held ports: switch ports no plan may change without the operator saying so.

Issue 019 named one in prose ("port 5 on 'USW Flex XG' is held on its forced 10 Gbps profile
for an open vendor case"). The 2026-11-15 council made the point that a hold is only
enforceable as data, so it is: ``UNIFI_HELD_PORTS`` in the config file, a comma-separated
list of ``<switch>:<port>`` where ``<switch>`` is a MAC (any separator style) or the
device's name. ``plan_port_change`` marks a plan that targets a held port, and
``apply_port_plan`` refuses it with ``HELD_CONFIG_BLOCKED`` unless the plan was made with
``allow_held=true`` and the confirmation showed the hold.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from unifi_mapper.core.utils.overrides import normalise_mac


HELD_PORTS_ENV = 'UNIFI_HELD_PORTS'


@dataclass(frozen=True)
class HeldPorts:
    """The parsed ``UNIFI_HELD_PORTS`` list: ``(switch key, port)`` pairs."""

    entries: tuple[tuple[str, int], ...]

    @classmethod
    def from_env(cls) -> HeldPorts:
        """Parse ``UNIFI_HELD_PORTS`` from the process environment."""
        return parse_held_ports(os.environ.get(HELD_PORTS_ENV))

    def is_held(self, *, mac: str, name: str, port: int) -> bool:
        """Return True if ``port`` on the switch with ``mac`` or ``name`` is held."""
        keys = {normalise_mac(mac), name.strip().lower()}
        return any(switch in keys and port == held_port for switch, held_port in self.entries)


def parse_held_ports(raw: str | None) -> HeldPorts:
    """Parse ``UNIFI_HELD_PORTS``; MACs are normalised, names lower-cased.

    Raises:
        ValueError: an item is not ``<switch>:<port>`` with an integer port.
    """
    if not raw or not raw.strip():
        return HeldPorts(())
    entries: list[tuple[str, int]] = []
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        switch, sep, port_text = item.rpartition(':')
        if not sep or not switch:
            raise ValueError(f'{HELD_PORTS_ENV}: {item!r} is not switch:port')
        if not port_text.strip().isdigit():
            raise ValueError(f'{HELD_PORTS_ENV}: {item!r} has no integer port')
        key = normalise_mac(switch) if _looks_like_mac(switch) else switch.strip().lower()
        entries.append((key, int(port_text)))
    return HeldPorts(tuple(entries))


def _looks_like_mac(text: str) -> bool:
    cleaned = normalise_mac(text)
    return len(cleaned) == 12 and all(c in '0123456789abcdef' for c in cleaned)
