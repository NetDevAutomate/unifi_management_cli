"""Read-only views of a MikroTik RouterOS switch that sits inside the UniFi L2 domain.

Why this package exists
-----------------------
The UniFi controller only sees a third-party switch from the outside: the UniFi ports
that face it (speed, VLAN profile, LLDP chassis and port name) and the client MACs it
learns behind it. It cannot see the links on the far side of that switch, whether the
switch runs RSTP, or which of its ports a host is on. For a MikroTik CRS used as a 10G
"adapter" between a NAS and UniFi Flex XG switches, the half of the picture that matters
most (NAS NIC to CRS port, negotiated rate, bridge VLAN membership, STP role) lives only
in RouterOS.

RouterOS 7 exposes that state over its REST API (``/rest/<menu>/<path>``, HTTP Basic
auth, JSON). This package reads it and nothing else:

* :mod:`~unifi_mapper.routeros.config` -- ``RouterOSConfig.from_env`` reads
  ``ROUTEROS_URL``, ``ROUTEROS_USERNAME``, ``ROUTEROS_PASSWORD`` and the optional
  ``ROUTEROS_VERIFY_SSL`` / ``ROUTEROS_TIMEOUT``.
* :mod:`~unifi_mapper.routeros.client` -- :class:`RouterOSClient` allows ``GET`` and the
  read-only ``POST .../monitor`` command form only; anything else raises
  :class:`~unifi_mapper.core.utils.readonly.ReadOnlyViolation` before any I/O.
* :mod:`~unifi_mapper.routeros.collect` -- :func:`collect_overview` reads identity,
  interfaces, ethernet negotiation (``monitor``), bridges, bridge ports, bridge VLANs, the
  bridge host (MAC) table, neighbours (LLDP/CDP/MNDP) and IP addresses, and merges them
  into one :class:`LinkView` per interface.
* :mod:`~unifi_mapper.routeros.verify` -- :func:`verify_links` checks those views against
  declared expectations (rate, peer, pvid, VLANs, running) and reports pass/fail with the
  observed value next to the expected one.

RouterOS REST facts the code depends on (RouterOS 7.x):

* every value is a string: ``"true"``/``"false"``, ``"10Gbps"``, ``"1500"``; the
  collectors coerce, never assume;
* ``GET /rest/interface/ethernet`` reports the *configured* ``speed``; the negotiated
  rate comes only from ``POST /rest/interface/ethernet/monitor`` with
  ``{"numbers": "ether1,ether2", "once": "true"}``;
* ``GET /rest/interface/bridge/port`` includes the RSTP ``role`` and ``status`` of each
  port in 7.x, so no bridge ``monitor`` call is needed;
* ``GET /rest/ip/neighbor`` is the LLDP/CDP/MNDP neighbour table: ``interface`` is the
  local port, ``interface-name`` the remote port, ``mac-address`` the remote chassis.
"""
