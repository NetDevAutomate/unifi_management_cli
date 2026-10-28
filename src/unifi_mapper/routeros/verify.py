"""Check RouterOS link views against declared expectations.

An expectation says what a port *should* look like once the cabling is right: "ether2 is
up at 10 Gbit/s, untagged in VLAN 1, with the NAS's first NIC behind it". The verifier
compares each field that was declared, skips the ones that were not, and reports the
observed value next to the expected one, so a failing check reads as evidence rather than
as a verdict to take on trust.

A check that cannot be judged (the table it needs failed to load, the port has no
neighbour yet) is reported as ``passed: None`` and counts as a failure of the verdict,
because "unknown" is not "verified".
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from typing import Any, Optional
from unifi_mapper.diagnostic_reads import normalise_mac
from unifi_mapper.routeros.collect import LinkView, RouterOSOverview


class LinkExpectation(BaseModel):
    """What one RouterOS port should look like. Every field but ``interface`` is optional."""

    interface: str = Field(description='RouterOS interface name, e.g. ether2')
    description: Optional[str] = Field(default=None, description='Label, e.g. "NAS eth0"')
    running: Optional[bool] = Field(default=True, description='Link must be up (default)')
    rate_mbps: Optional[int] = Field(default=None, description='Negotiated rate, e.g. 10000')
    peer_mac: Optional[str] = Field(
        default=None,
        description='MAC expected at the far end: the LLDP neighbour or a host learned there',
    )
    peer_name_contains: Optional[str] = Field(
        default=None, description='Substring of the LLDP neighbour identity'
    )
    pvid: Optional[int] = Field(default=None, description='Bridge port pvid')
    tagged_vlans: Optional[list[int]] = Field(
        default=None, description='VLAN ids the port must carry tagged'
    )
    untagged_vlans: Optional[list[int]] = Field(
        default=None, description='VLAN ids the port must carry untagged'
    )
    stp_role: Optional[str] = Field(
        default=None, description='RSTP role, e.g. root-port, designated-port, alternate-port'
    )
    bridge: Optional[str] = Field(default=None, description='Bridge the port must belong to')
    hosts_include: Optional[list[str]] = Field(
        default=None, description='MACs that must be learned on this port'
    )


class CheckResult(BaseModel):
    """One compared field."""

    check: str
    passed: Optional[bool] = Field(description='None when the field could not be judged')
    expected: Any = None
    observed: Any = None
    note: Optional[str] = None


class LinkVerdict(BaseModel):
    """All checks for one expectation."""

    interface: str
    description: Optional[str] = None
    found: bool = True
    passed: bool = False
    checks: list[CheckResult] = Field(default_factory=lambda: [])


class LinkVerification(BaseModel):
    """The result of :func:`verify_links`."""

    host: str
    passed: bool
    verdicts: list[LinkVerdict] = Field(default_factory=lambda: [])
    summary: str = ''


def verify_links(
    overview: RouterOSOverview, expectations: list[LinkExpectation]
) -> LinkVerification:
    """Compare every expectation with the matching :class:`LinkView`.

    Args:
        overview: A collected overview.
        expectations: What each port should look like.

    Returns:
        One verdict per expectation; ``passed`` is True only when every check of every
        verdict passed.
    """
    verdicts = [_verdict(overview, expectation) for expectation in expectations]
    passed = bool(verdicts) and all(v.passed for v in verdicts)
    failed = [v.interface for v in verdicts if not v.passed]
    summary = (
        f'{len(verdicts)} link(s) verified, all passed'
        if passed
        else f'{len(verdicts) - len(failed)}/{len(verdicts)} link(s) passed; '
        f'failing: {", ".join(failed) or "none declared"}'
    )
    return LinkVerification(host=overview.host, passed=passed, verdicts=verdicts, summary=summary)


def _verdict(overview: RouterOSOverview, expectation: LinkExpectation) -> LinkVerdict:
    view = overview.link(expectation.interface)
    verdict = LinkVerdict(interface=expectation.interface, description=expectation.description)
    if view is None:
        verdict.found = False
        verdict.checks.append(
            CheckResult(
                check='interface',
                passed=False,
                expected=expectation.interface,
                observed=sorted(v.name for v in overview.interfaces),
                note='no such interface in the overview',
            )
        )
        return verdict
    verdict.checks = _checks(view, expectation)
    verdict.passed = all(c.passed is True for c in verdict.checks)
    return verdict


def _checks(view: LinkView, expectation: LinkExpectation) -> list[CheckResult]:
    checks: list[CheckResult] = []
    if expectation.running is not None:
        checks.append(
            _compare('running', expectation.running, view.running, note=view.link_status)
        )
    if expectation.rate_mbps is not None:
        checks.append(
            _compare(
                'rate_mbps',
                expectation.rate_mbps,
                view.rate_mbps,
                note=_rate_note(view, expectation.rate_mbps),
            )
        )
    if expectation.bridge is not None:
        checks.append(_compare('bridge', expectation.bridge, view.bridge))
    if expectation.pvid is not None:
        checks.append(_compare('pvid', expectation.pvid, view.pvid))
    if expectation.tagged_vlans is not None:
        checks.append(
            _vlan_check('tagged_vlans', expectation.tagged_vlans, view.tagged_vlans(), view)
        )
    if expectation.untagged_vlans is not None:
        checks.append(
            _vlan_check(
                'untagged_vlans', expectation.untagged_vlans, view.untagged_vlans(), view
            )
        )
    if expectation.stp_role is not None:
        checks.append(_compare('stp_role', expectation.stp_role, view.stp_role))
    if expectation.peer_mac is not None:
        checks.append(_peer_mac_check(view, expectation.peer_mac))
    if expectation.peer_name_contains is not None:
        identity = view.neighbour.identity if view.neighbour else None
        passed: Optional[bool]
        if identity is None:
            passed = None
        else:
            passed = expectation.peer_name_contains.lower() in identity.lower()
        checks.append(
            CheckResult(
                check='peer_name_contains',
                passed=passed,
                expected=expectation.peer_name_contains,
                observed=identity,
                note=None if identity else 'no LLDP/CDP neighbour seen on this port',
            )
        )
    if expectation.hosts_include is not None:
        wanted = [normalise_mac(m) or m for m in expectation.hosts_include]
        seen = {h.mac for h in view.hosts}
        missing = [m for m in wanted if m not in seen]
        checks.append(
            CheckResult(
                check='hosts_include',
                passed=not missing,
                expected=wanted,
                observed=sorted(seen),
                note=f'not learned here: {", ".join(missing)}' if missing else None,
            )
        )
    return checks


def _compare(
    name: str, expected: Any, observed: Any, *, note: Optional[str] = None
) -> CheckResult:
    if observed is None:
        return CheckResult(
            check=name,
            passed=None,
            expected=expected,
            observed=None,
            note=note or 'not reported by the device',
        )
    if isinstance(expected, str) and isinstance(observed, str):
        passed = expected.lower() == observed.lower()
    else:
        passed = expected == observed
    return CheckResult(check=name, passed=passed, expected=expected, observed=observed, note=note)


def _rate_note(view: LinkView, expected: int) -> Optional[str]:
    if view.rate_mbps is None:
        return 'no negotiated rate (link down?)' if view.running is not True else None
    if view.rate_mbps < expected:
        if view.auto_negotiation:
            hint = 'autoneg on'
        else:
            hint = f'speed forced to {view.configured_speed}'
        return f'linked at {view.rate} ({hint}); negotiation {view.negotiation or "unknown"}'
    return None


def _vlan_check(
    name: str, expected: list[int], observed: set[int], view: LinkView
) -> CheckResult:
    missing = sorted(set(expected) - observed)
    note = None
    if missing:
        note = f'not carried: {missing}'
        if not view.tagged_vlan_specs and not view.untagged_vlan_specs:
            note += ' (port is in no bridge VLAN entry: vlan-filtering off, or not a bridge port)'
    return CheckResult(
        check=name,
        passed=not missing,
        expected=sorted(expected),
        observed=sorted(observed),
        note=note,
    )


def _peer_mac_check(view: LinkView, peer_mac: str) -> CheckResult:
    wanted = normalise_mac(peer_mac) or peer_mac.lower()
    neighbour_mac = view.neighbour.mac if view.neighbour else None
    hosts = {h.mac for h in view.hosts}
    if neighbour_mac == wanted:
        return CheckResult(
            check='peer_mac', passed=True, expected=wanted, observed=neighbour_mac, note='LLDP'
        )
    if wanted in hosts:
        return CheckResult(
            check='peer_mac',
            passed=True,
            expected=wanted,
            observed=wanted,
            note='learned in the bridge host table on this port',
        )
    if neighbour_mac is None and not hosts:
        return CheckResult(
            check='peer_mac',
            passed=None,
            expected=wanted,
            observed=None,
            note='no neighbour and no learned host on this port yet',
        )
    return CheckResult(
        check='peer_mac',
        passed=False,
        expected=wanted,
        observed={'neighbour': neighbour_mac, 'hosts': sorted(hosts)},
        note='a different device answers on this port',
    )
