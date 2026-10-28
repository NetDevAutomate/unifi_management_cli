"""Rich rendering for the RouterOS overview and link verification (CLI only).

Kept apart from :mod:`collect` and :mod:`verify` so those stay UI-free and testable without
a terminal, the same split as ``port_diagnostics`` / ``port_diagnostics_render``.
"""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape
from rich.table import Table
from typing import Optional
from unifi_mapper.routeros.collect import LinkView, RouterOSOverview
from unifi_mapper.routeros.verify import LinkVerification


def _yes_no(value: Optional[bool], yes: str = 'yes', no: str = 'no') -> str:
    if value is None:
        return '—'
    return yes if value else no


def _link_cell(view: LinkView) -> str:
    if view.running is True:
        rate = view.rate or (f'{view.rate_mbps} Mbps' if view.rate_mbps else 'up')
        return f'[green]{escape(rate)}[/green]'
    if view.running is False:
        return '[red]down[/red]'
    return '—'


def _vlans(view: LinkView) -> str:
    tagged = ','.join(view.tagged_vlan_specs) or '—'
    untagged = ','.join(view.untagged_vlan_specs) or '—'
    return f'T {tagged} / U {untagged}'


def render_overview(console: Console, overview: RouterOSOverview) -> None:
    """Print identity, bridges, one row per interface and any table errors."""
    identity = overview.identity
    console.print(
        f'[bold]{escape(identity.name or overview.host)}[/bold]  '
        f'{escape(identity.model or identity.board_name or "?")}  '
        f'RouterOS {escape(identity.version or "?")}  up {escape(identity.uptime or "?")}  '
        f'({escape(overview.host)}, collected {escape(overview.collected_at)})'
    )
    if overview.transport_security == 'none':
        console.print(
            '[yellow]⚠ plain http: the password crossed the network in clear text; '
            'use https:// (the www-ssl service)[/yellow]'
        )
    elif overview.transport_security == 'unverified':
        console.print(
            '[yellow]⚠ TLS certificate not verified (ROUTEROS_VERIFY_SSL=false); install a '
            'trusted certificate and set it to true[/yellow]'
        )
    for bridge in overview.bridges:
        mode = bridge.protocol_mode or '?'
        style = 'green' if mode in ('rstp', 'mstp', 'stp') else 'yellow'
        console.print(
            f'bridge [cyan]{escape(bridge.name)}[/cyan]: protocol-mode [{style}]{escape(mode)}[/] '
            f'vlan-filtering {_yes_no(bridge.vlan_filtering)} pvid {bridge.pvid or "—"} '
            f'ports {escape(", ".join(bridge.ports) or "—")}'
        )

    table = Table(title='Interfaces', show_header=True)
    table.add_column('Port', style='cyan')
    table.add_column('Link')
    table.add_column('Autoneg')
    table.add_column('Bridge / pvid')
    table.add_column('STP role')
    table.add_column('VLANs (tagged / untagged)')
    table.add_column('Neighbour (LLDP)')
    table.add_column('Hosts')
    table.add_column('Comment')
    for view in overview.interfaces:
        neighbour = '—'
        if view.neighbour:
            neighbour = escape(
                f'{view.neighbour.identity or view.neighbour.mac or "?"}'
                + (f' {view.neighbour.interface_name}' if view.neighbour.interface_name else '')
            )
        autoneg = _yes_no(view.auto_negotiation, 'auto', f'forced {view.configured_speed or "?"}')
        bridge = f'{view.bridge} / {view.pvid}' if view.bridge else 'not bridged'
        hosts = ', '.join(h.mac for h in view.hosts[:3])
        if len(view.hosts) > 3:
            hosts += f' (+{len(view.hosts) - 3})'
        table.add_row(
            escape(view.name),
            _link_cell(view),
            escape(autoneg),
            escape(bridge),
            escape(view.stp_role or '—'),
            escape(_vlans(view)),
            neighbour,
            escape(hosts or '—'),
            escape(view.comment or ''),
        )
    console.print(table)
    for error in overview.errors:
        console.print(f'[yellow]⚠ {escape(error.section)}: {escape(error.error)}[/yellow]')


def render_verification(console: Console, result: LinkVerification) -> None:
    """Print one table per declared port: check, expected, observed, note."""
    style = 'green' if result.passed else 'red'
    console.print(
        f'[{style}][bold]{escape(result.summary)}[/bold][/{style}]  ({escape(result.host)})'
    )
    for verdict in result.verdicts:
        label = verdict.interface + (f' ({verdict.description})' if verdict.description else '')
        state = '[green]PASS[/green]' if verdict.passed else '[red]FAIL[/red]'
        table = Table(title=f'{escape(label)}: {state}', show_header=True)
        table.add_column('Check', style='cyan')
        table.add_column('Expected')
        table.add_column('Observed')
        table.add_column('Result')
        table.add_column('Note')
        for check in verdict.checks:
            if check.passed is True:
                outcome = '[green]ok[/green]'
            elif check.passed is False:
                outcome = '[red]FAIL[/red]'
            else:
                outcome = '[yellow]unknown[/yellow]'
            table.add_row(
                escape(check.check),
                escape(str(check.expected)),
                escape(str(check.observed)),
                outcome,
                escape(check.note or ''),
            )
        console.print(table)
