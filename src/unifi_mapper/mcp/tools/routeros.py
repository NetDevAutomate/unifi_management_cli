"""MCP tool wrappers for the read-only RouterOS reader (``routeros`` credential family).

Thin async wrappers over :mod:`unifi_mapper.routeros`: each call opens one
:class:`~unifi_mapper.routeros.client.RouterOSClient` (GET and one-shot ``monitor`` only;
anything else raises ``ReadOnlyViolation`` before any I/O), runs the blocking ``requests``
work in a worker thread, and returns the report's sanitised JSON. The runner has already
checked the ``ROUTEROS_*`` family before these run, so a config failure here is a bad
value (``CONFIG_INVALID``), not a missing one.

Failures are :class:`ToolError` with the RouterOS client's own code: ``AUTHENTICATION_FAILED``,
``CONTROLLER_UNREACHABLE`` (the device, in this family), ``TIMEOUT`` or ``API_ERROR``.
"""

from __future__ import annotations

import asyncio
from pydantic import Field, ValidationError
from typing import Annotated, Any, Optional
from unifi_mapper.core.utils.errors import ErrorCodes, ToolError
from unifi_mapper.core.utils.redact import redact_text


def _config() -> Any:
    from unifi_mapper.routeros.config import RouterOSConfig

    try:
        return RouterOSConfig.from_env()
    except ValueError as e:
        raise ToolError(
            message=str(e),
            error_code=ErrorCodes.CONFIG_INVALID,
            suggestion=(
                'Set ROUTEROS_URL (https://host), ROUTEROS_USERNAME and ROUTEROS_PASSWORD in '
                'the env file; ROUTEROS_TIMEOUT must be a positive number. An http:// URL '
                'also needs ROUTEROS_ALLOW_HTTP=true (the password then travels in clear text).'
            ),
        ) from e


def _session() -> Any:
    """Return the HTTP session the client sends through (the test seam).

    Tests replace this with a session whose adapter is an in-process fake device, the
    same way the network wrappers replace ``_inner_transport``.
    """
    import requests

    return requests.Session()


def _overview_sync() -> Any:
    from unifi_mapper.routeros.client import RouterOSClient, RouterOSError
    from unifi_mapper.routeros.collect import collect_overview

    config = _config()
    try:
        with RouterOSClient(config, session=_session()) as client:
            return collect_overview(client)
    except RouterOSError as e:
        raise ToolError(
            message=e.message,
            error_code=e.code,
            suggestion=_SUGGESTIONS.get(
                e.code, 'Run the equivalent unifi-mapper routeros command.'
            ),
        ) from e


_SUGGESTIONS = {
    ErrorCodes.AUTHENTICATION_FAILED: (
        'Check ROUTEROS_USERNAME/ROUTEROS_PASSWORD; a user in the RouterOS "read" group is '
        'enough. The www or www-ssl service must be enabled (/ip/service).'
    ),
    ErrorCodes.CONTROLLER_UNREACHABLE: (
        'Check ROUTEROS_URL, that the www (http) or www-ssl (https) service is enabled and '
        'not restricted by address, and that this host can reach the management VLAN.'
    ),
    ErrorCodes.TIMEOUT: 'Raise ROUTEROS_TIMEOUT, or check the path to the device.',
    ErrorCodes.API_ERROR: (
        'The REST API needs RouterOS 7.1 or later; an older build answers 404 for /rest.'
    ),
}


def _parse_expectations(expectations: list[dict[str, Any]]) -> list[Any]:
    from unifi_mapper.routeros.verify import LinkExpectation

    parsed = []
    for index, item in enumerate(expectations):
        try:
            parsed.append(LinkExpectation.model_validate(item))
        except ValidationError as e:
            raise ToolError(
                message=f'expectations[{index}]: {redact_text(e)}',
                error_code=ErrorCodes.CONFIG_INVALID,
                suggestion=(
                    'Each expectation needs "interface" (e.g. ether2); optional rate_mbps, '
                    'peer_mac, peer_name_contains, pvid, tagged_vlans, untagged_vlans, '
                    'stp_role, bridge, hosts_include, running, description.'
                ),
            ) from e
    return parsed


def _verify_sync(expectations: list[dict[str, Any]]) -> dict[str, Any]:
    from unifi_mapper.routeros.verify import verify_links

    parsed = _parse_expectations(expectations)
    overview = _overview_sync()
    result = verify_links(overview, parsed)
    views = [overview.link(e.interface) for e in parsed]
    return {
        'host': overview.host,
        'identity': overview.identity.model_dump(mode='json'),
        'passed': result.passed,
        'summary': result.summary,
        'verdicts': [v.model_dump(mode='json') for v in result.verdicts],
        'links': [view.model_dump(mode='json') for view in views if view is not None],
        'errors': [e.model_dump(mode='json') for e in overview.errors],
        'request_audit': overview.request_audit,
    }


async def get_routeros_overview() -> dict[str, Any]:
    """Read a RouterOS switch: links, negotiation, bridge VLANs, STP, hosts, LLDP. Read-only.

    When to use this tool:
    - A UniFi-side audit (audit_third_party_switch) shows the switch dual-homed and you
      need its own RSTP state: protocol-mode and the per-port role
    - Confirming the links on the far side of the switch, which the controller cannot see
      (a NAS NIC to a CRS port, its negotiated rate, which VLAN it is untagged in)
    - Mapping the switch's port names (ether1..) to the UniFi ports that face them,
      through the neighbour table

    What it reports:
    - identity: name, model, RouterOS version, uptime
    - interfaces: one view per ethernet port with running/link status, negotiated rate
      (ethernet monitor), configured autoneg/speed, link-downs, bridge membership, pvid,
      RSTP role and forwarding state, VLANs tagged/untagged (bridge VLAN table), MACs
      learned on the port (bridge host table), the LLDP/CDP neighbour and IP addresses
    - bridges (protocol-mode, vlan-filtering), bridge VLAN rows, neighbours, raw rows
    - errors per table that failed, and request_audit as proof of read-only collection

    Returns:
        RouterOSOverview as a dict.

    Raises:
        ToolError: CONFIG_INVALID, AUTHENTICATION_FAILED, CONTROLLER_UNREACHABLE, TIMEOUT
            or API_ERROR.
    """
    overview = await asyncio.to_thread(_overview_sync)
    return overview.to_json_dict()


async def check_routeros_links(
    expectations: Annotated[
        list[dict[str, Any]],
        Field(
            description=(
                'One object per port: {"interface": "ether2", "description": "NAS eth0", '
                '"rate_mbps": 10000, "pvid": 1, "untagged_vlans": [1], "peer_mac": "...", '
                '"peer_name_contains": "...", "tagged_vlans": [...], "stp_role": "root-port", '
                '"bridge": "bridge", "hosts_include": ["..."], "running": true}; every field '
                'but interface is optional'
            )
        ),
    ],
    description: Annotated[
        Optional[str], Field(description='Free-text label for this check run, echoed back')
    ] = None,
) -> dict[str, Any]:
    """Check a RouterOS switch's ports against declared expectations. Read-only.

    When to use this tool:
    - After re-cabling: "is ether2 up at 10G with the NAS NIC behind it, untagged in
      VLAN 1, and ether3 the same in VLAN 255?"
    - As the far-side half of a link verification whose UniFi half is
      audit_third_party_switch

    Each declared field is compared with the collected link view; undeclared fields are
    skipped. A check the device could not answer (no neighbour yet, a table that failed)
    is reported as passed=null and fails the verdict, because unknown is not verified.
    The observed value sits next to the expected one in every check.

    Args:
        expectations: One object per port; see the parameter description.
        description: Optional label echoed in the result.

    Returns:
        host, identity, passed, summary, verdicts (per port: checks with expected,
        observed, note), the matching link views, errors and request_audit.

    Raises:
        ToolError: CONFIG_INVALID for a malformed expectation, or the reader's codes.
    """
    result = await asyncio.to_thread(_verify_sync, expectations)
    if description:
        result['description'] = description
    return result
