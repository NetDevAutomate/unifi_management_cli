"""The network-wide VLAN naming standard, as applied to UniFi objects.

Canonical VLAN names are lower-kebab (``management``, ``cctv``, ``home-lan``). The same
algorithm lives in the ``trunk-port`` host tool, so a host sub-interface label
(``vlan255-management``), a UniFi network and a UniFi port profile all derive from one
name. Keep the two copies identical; neither repo depends on the other.

Port profiles created by this package are named deterministically from their VLAN
content, so a second run finds and reuses the profile instead of creating a duplicate:

    trunk-<native-name>-n<native-vid>[-t<vid>-<vid>...][-<speed>]

Examples: ``trunk-home-lan-n1-t10-255``, ``trunk-iot-n20``. The ``-<speed>`` suffix (the
link speed in Mbps, ``-2500``) is present only when the profile pins the link speed
(``autoneg: false`` with a ``speed``); an autoneg trunk and a 2.5 Gbps-pinned trunk with the
same VLANs are different controller objects and keep different names, and a rerun on a
pinned port still finds its own. ``trunk-port``'s ``naming.py`` must carry the same rule.
"""

from __future__ import annotations

import re
from collections.abc import Iterable


MAX_NAME_LEN = 32


def canonical_vlan_name(raw: str) -> str:
    """Return the lower-kebab canonical form of a VLAN or network name.

    A leading ``vlan``, a leading VID and the words ``vlan``/``network`` are noise and are
    dropped, so ``"VLAN 20 - IoT"`` and ``"vlan20-iot"`` both become ``iot``.

    Raises:
        ValueError: nothing usable is left (for example ``"VLAN 10"``).
    """
    text = raw.strip().lower()
    text = re.sub(r'^vlan[\s_-]*\d{0,4}[\s_-]*', '', text)
    text = re.sub(r'^\d{1,4}[\s_-]+', '', text)
    text = re.sub(r'\b(vlan|network)\b', ' ', text)
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-')
    text = re.sub(r'-{2,}', '-', text)
    if not text:
        raise ValueError(f'no usable name in {raw!r}')
    return text[:MAX_NAME_LEN].rstrip('-')


def trunk_profile_name(
    native: tuple[str, int], tagged: Iterable[tuple[str, int]], *, speed: int | None = None
) -> str:
    """The standard name for a trunk profile with ``native`` and the ``tagged`` networks.

    Args:
        native: ``(network name, vid)`` of the native (untagged) network.
        tagged: ``(network name, vid)`` pairs tagged on the trunk; order is irrelevant.
        speed: The pinned link speed in Mbps when the profile fixes one (``autoneg: false``);
            None for an autoneg profile, which keeps the suffix-free name.
    """
    name, vid = native
    parts = [f'trunk-{canonical_vlan_name(name)}-n{vid}']
    vids = sorted({v for _, v in tagged})
    if vids:
        parts.append('t' + '-'.join(str(v) for v in vids))
    if speed is not None:
        parts.append(str(int(speed)))
    return '-'.join(parts)
