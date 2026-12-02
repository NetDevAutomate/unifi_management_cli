"""UniFi Network Inventory and Firmware Management CLI.

Provides inventory listing, firmware version reporting, and firmware update capabilities.
Integrated into the main unifi-mapper CLI as subcommands.
"""

import json
import logging
import os
import tempfile
import time
import typer
from . import firmware_push
from .api_client import UnifiApiClient
from .cli import get_default_config_path, load_env_from_config
from .config import UnifiConfig
from .core.utils.redact import redact_text
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table
from typing import Optional
from unifi_mapper.analysis.device_inventory import (  # noqa: F401 - re-exported names
    categorize_devices,
    find_firmware_skew,
    firmware_drift,
    get_device_type,
)


log = logging.getLogger(__name__)
console = Console()

# Create Typer app for inventory commands
inventory_app = typer.Typer(
    name='inventory',
    help='📦 Device inventory and firmware management',
    # Typer < 0.23 prints each frame's locals in a traceback; a config holds credentials.
    pretty_exceptions_show_locals=False,
)


def parse_filter(filter_str: str) -> set[str]:
    """Parse comma-separated filter string into set of device types."""
    if not filter_str or filter_str.lower() == 'all':
        return {'all'}

    types = set()
    for item in filter_str.lower().split(','):
        item = item.strip()
        # Normalize aliases
        if item in ('firewall', 'router', 'gateway', 'udm'):
            types.add('firewall')
        elif item in ('switch', 'usw', 'switches'):
            types.add('switch')
        elif item in ('ap', 'accesspoint', 'access_point', 'aps', 'uap'):
            types.add('ap')
        elif item == 'other':
            types.add('other')
        elif item == 'all':
            types.add('all')
        else:
            console.print(f"[yellow]Warning: Unknown device type '{item}', ignoring[/yellow]")

    return types if types else {'all'}


def _config_from_root(ctx: typer.Context, own: Optional[str]) -> Optional[str]:
    """The sub-command's own ``--config`` if given, else the root ``--config``/``UNIFI_CONFIG``.

    ``inventory_app`` is mounted under ``unifi-mapper``, whose root callback takes ``--config``
    (envvar ``UNIFI_CONFIG``). Without this, ``unifi-mapper --config site-b.env inventory
    list`` read the default config and acted on that controller (issue 043).
    """
    if own is not None:
        return own
    root = ctx.find_root().params.get('config')
    return str(root) if root else None


def get_api_client(config_path: Optional[str] = None) -> tuple[UnifiApiClient, str]:
    """Create and authenticate API client."""
    if config_path is None:
        config_path = str(get_default_config_path())

    load_env_from_config(config_path)

    if not os.environ.get('UNIFI_URL'):
        console.print('[red]Error: UNIFI_URL not configured[/red]')
        raise typer.Exit(1)

    # The same construction as typer_cli._readonly_client: UnifiConfig owns the timeout and
    # retry settings, so UNIFI_TIMEOUT / UNIFI_MAX_RETRIES / UNIFI_RETRY_DELAY reach this
    # client exactly as they reach every other command's (issue 087).
    try:
        unifi_config = UnifiConfig.from_env(config_path)
    except ValueError as e:
        console.print(f'[red]Error: {escape(redact_text(e))}[/red]')
        raise typer.Exit(1) from e
    site = unifi_config.site

    client = UnifiApiClient(
        base_url=unifi_config.base_url,
        site=site,
        verify_ssl=unifi_config.verify_ssl,
        username=unifi_config.username,
        password=unifi_config.password,
        api_token=unifi_config.api_token,
        timeout=unifi_config.timeout,
        max_retries=unifi_config.max_retries,
        retry_delay=unifi_config.retry_delay,
    )

    if not client.login():
        console.print('[red]Error: Failed to authenticate with UniFi controller[/red]')
        raise typer.Exit(1)

    return client, site


def fetch_and_categorize_devices(client: UnifiApiClient, site: str) -> dict[str, list[dict]]:
    """Fetch all devices and categorize by type (``categorize_devices`` does the grouping)."""
    devices_response = client.get_devices(site)

    if not devices_response or 'data' not in devices_response:
        console.print('[red]Error: Failed to retrieve devices from controller[/red]')
        raise typer.Exit(1)

    return categorize_devices(devices_response['data'])


def display_device_table(devices: list[dict], title: str, show_upgrade: bool = False):
    """Display devices in a rich table."""
    if not devices:
        return

    table = Table(
        title=title,
        box=box.ROUNDED,
        show_header=True,
        header_style='bold cyan',
    )

    table.add_column('Name', style='white', max_width=30)
    table.add_column('Model', style='green')
    table.add_column('Firmware', style='yellow')
    table.add_column('IP Address', style='blue')

    if show_upgrade:
        table.add_column('Upgrade Available', style='magenta')

    for device in devices:
        name = device['name'][:29] if len(device['name']) > 29 else device['name']
        model = device['model']
        version = device['version']
        ip = device['ip']

        if show_upgrade:
            if device['upgradable'] and device['upgrade_to_firmware']:
                upgrade_info = f'✓ {device["upgrade_to_firmware"]}'
                upgrade_style = 'green'
            elif device['upgradable']:
                upgrade_info = '✓ Available'
                upgrade_style = 'yellow'
            else:
                upgrade_info = '—'
                upgrade_style = 'dim'

            table.add_row(
                name, model, version, ip, f'[{upgrade_style}]{upgrade_info}[/{upgrade_style}]'
            )
        else:
            table.add_row(name, model, version, ip)

    console.print(table)
    console.print()


def display_firmware_summary(devices: list[dict], device_type: str):
    """Display firmware version summary for a device category."""
    if not devices:
        return

    firmware_counts: dict[str, list[str]] = defaultdict(list)
    for device in devices:
        firmware_counts[device['version']].append(device['name'])

    console.print(f'[bold]{device_type.upper()} Firmware Summary:[/bold]')
    for version, names in sorted(firmware_counts.items()):
        console.print(f'  • {version}: {len(names)} device(s)')

    console.print()


def display_model_summary(devices: list[dict], device_type: str):
    """Display model summary for a device category."""
    if not devices:
        return

    model_counts: dict[str, list[str]] = defaultdict(list)
    for device in devices:
        model_counts[device['model']].append(device['name'])

    console.print(f'[bold]{device_type.upper()} Model Summary:[/bold]')
    for model, names in sorted(model_counts.items()):
        console.print(f'  • {model}: {len(names)} device(s)')

    console.print()


def _save_inventory_report(categorized: dict, filter_types: set, output_path: str, show_all: bool):
    """Save inventory report to markdown file."""
    lines = []
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    base_url = os.environ.get('UNIFI_URL', 'Unknown')
    site = os.environ.get('UNIFI_SITE', 'default')

    lines.append('# UniFi Network Inventory Report')
    lines.append(f'\n**Generated:** {timestamp}')
    lines.append(f'**Controller:** {base_url}')
    lines.append(f'**Site:** {site}')
    lines.append('')

    # Summary
    total = sum(len(devices) for devices in categorized.values())
    lines.append('## Summary')
    lines.append('')
    lines.append('| Device Type | Count |')
    lines.append('|-------------|-------|')
    lines.append(f'| Firewalls/Routers | {len(categorized["firewall"])} |')
    lines.append(f'| Switches | {len(categorized["switch"])} |')
    lines.append(f'| Access Points | {len(categorized["ap"])} |')
    lines.append(f'| Other | {len(categorized["other"])} |')
    lines.append(f'| **Total** | **{total}** |')
    lines.append('')

    type_titles = {
        'firewall': 'Firewalls / Routers',
        'switch': 'Switches',
        'ap': 'Access Points',
        'other': 'Other Devices',
    }

    for device_type, title in type_titles.items():
        if show_all or device_type in filter_types:
            devices = categorized[device_type]
            if devices:
                lines.append(f'## {title}')
                lines.append('')
                lines.append('| Name | Model | Firmware | IP |')
                lines.append('|------|-------|----------|-----|')
                for d in devices:
                    lines.append(f'| {d["name"]} | {d["model"]} | {d["version"]} | {d["ip"]} |')
                lines.append('')

    Path(output_path).write_text('\n'.join(lines))


def _trigger_firmware_upgrade(client: UnifiApiClient, site: str, device_mac: str) -> bool:
    """Trigger firmware upgrade for a device via the UniFi API."""
    import requests

    # Determine the correct endpoint based on controller type
    if client.is_unifi_os:
        endpoints = [
            f'{client.base_url}/proxy/network/api/s/{site}/cmd/devmgr',
        ]
    else:
        endpoints = [
            f'{client.base_url}/api/s/{site}/cmd/devmgr',
        ]

    upgrade_payload = {
        'cmd': 'upgrade',
        'mac': device_mac.lower(),
    }

    for endpoint in endpoints:
        try:
            response = client.session.post(
                endpoint,
                json=upgrade_payload,
                timeout=30,
            )

            if response.status_code == 200:
                result = response.json()
                meta = result.get('meta', {})
                if meta.get('rc') == 'ok':
                    return True

        except requests.exceptions.RequestException:
            continue

    return False


@inventory_app.command('list')
def inventory_list(
    ctx: typer.Context,
    filter: str = typer.Option(
        'all',
        '--filter',
        '-f',
        help='Device types: all, switch, ap, firewall, other (comma-separated)',
    ),
    config: Optional[str] = typer.Option(
        None,
        '--config',
        '-c',
        help='Path to .env config file',
    ),
    show_summary: bool = typer.Option(
        True,
        '--summary/--no-summary',
        help='Show firmware and model summaries',
    ),
    show_upgrade: bool = typer.Option(
        False,
        '--show-upgrade',
        '-u',
        help='Show available firmware upgrades',
    ),
    output: Optional[str] = typer.Option(
        None,
        '--output',
        '-o',
        help='Save report to file (markdown format)',
    ),
):
    """📦 Display inventory of UniFi network devices.

    Filter options:
    - all: Show all devices
    - switch: Show switches only
    - ap: Show access points only
    - firewall: Show routers/gateways/firewalls
    - other: Show uncategorized devices

    Examples:
        unifi-mapper inventory list --filter switch
        unifi-mapper inventory list --filter switch,ap
        unifi-mapper inventory list --filter all --show-upgrade
    """
    filter_types = parse_filter(filter)

    with Progress(
        SpinnerColumn(),
        TextColumn('[progress.description]{task.description}'),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task('Connecting to UniFi controller...', total=None)
        client, site = get_api_client(_config_from_root(ctx, config))

        progress.add_task('Fetching devices...', total=None)
        categorized = fetch_and_categorize_devices(client, site)

    # Header
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    base_url = os.environ.get('UNIFI_URL', 'Unknown')

    console.print(
        Panel.fit(
            f'[bold]UniFi Network Inventory[/bold]\n'
            f'Controller: {base_url}\n'
            f'Site: {site}\n'
            f'Generated: {timestamp}',
            border_style='blue',
        )
    )
    console.print()

    # Summary counts
    total = sum(len(devices) for devices in categorized.values())
    console.print('[bold]Device Summary:[/bold]')
    console.print(f'  Firewalls/Routers: {len(categorized["firewall"])}')
    console.print(f'  Switches:          {len(categorized["switch"])}')
    console.print(f'  Access Points:     {len(categorized["ap"])}')
    console.print(f'  Other:             {len(categorized["other"])}')
    console.print(f'  [bold]Total:             {total}[/bold]')
    console.print()

    # Display requested device types
    show_all = 'all' in filter_types

    type_titles = {
        'firewall': '🔥 Firewalls / Routers / Gateways',
        'switch': '🔌 Switches',
        'ap': '📡 Access Points',
        'other': '📦 Other Devices',
    }

    for device_type, title in type_titles.items():
        if show_all or device_type in filter_types:
            devices = categorized[device_type]
            if devices:
                display_device_table(devices, title, show_upgrade=show_upgrade)

                if show_summary:
                    display_firmware_summary(devices, device_type)
                    display_model_summary(devices, device_type)

    # Check for upgrades available
    if show_upgrade:
        upgradable_devices = []
        for device_type, devices in categorized.items():
            if show_all or device_type in filter_types:
                for device in devices:
                    if device['upgradable']:
                        upgradable_devices.append(device)

        if upgradable_devices:
            console.print(
                f'[bold yellow]⚠️  {len(upgradable_devices)} device(s) have firmware updates available[/bold yellow]'
            )
            console.print(
                "Run 'unifi-mapper inventory update-firmware --filter all' to preview the "
                'upgrades; add --apply to trigger them'
            )
        else:
            console.print('[bold green]✅ All devices are up to date[/bold green]')

    # Save to file if requested
    if output:
        _save_inventory_report(categorized, filter_types, output, show_all)
        console.print(f'\n[green]Report saved to: {output}[/green]')

    client.logout()


@inventory_app.command('check-updates')
def check_updates(
    ctx: typer.Context,
    filter: str = typer.Option(
        'all',
        '--filter',
        '-f',
        help='Device types: all, switch, ap, firewall (comma-separated)',
    ),
    config: Optional[str] = typer.Option(
        None,
        '--config',
        '-c',
        help='Path to .env config file',
    ),
):
    """🔍 Check for available firmware updates.

    Quick way to see which devices have updates available.

    Examples:
        unifi-mapper inventory check-updates
        unifi-mapper inventory check-updates --filter switch
    """
    filter_types = parse_filter(filter)
    show_all = 'all' in filter_types

    with Progress(
        SpinnerColumn(),
        TextColumn('[progress.description]{task.description}'),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task('Connecting to UniFi controller...', total=None)
        client, site = get_api_client(_config_from_root(ctx, config))

        progress.add_task('Checking for updates...', total=None)
        categorized = fetch_and_categorize_devices(client, site)

    # Find devices with available upgrades
    updates_by_type: dict[str, list[dict]] = defaultdict(list)
    total_updates = 0

    for device_type, devices in categorized.items():
        if show_all or device_type in filter_types:
            for device in devices:
                if device['upgradable']:
                    updates_by_type[device_type].append(device)
                    total_updates += 1

    if total_updates == 0:
        console.print('[bold green]✅ All devices are running the latest firmware![/bold green]')
        client.logout()
        return

    console.print(
        f'[bold yellow]⚠️  {total_updates} device(s) have firmware updates available[/bold yellow]'
    )
    console.print()

    for device_type in ['firewall', 'switch', 'ap', 'other']:
        devices = updates_by_type.get(device_type, [])
        if devices:
            type_name = {
                'firewall': 'Firewalls/Routers',
                'switch': 'Switches',
                'ap': 'Access Points',
                'other': 'Other',
            }[device_type]

            console.print(f'[bold]{type_name}:[/bold]')
            for device in devices:
                current = device['version']
                new_ver = device['upgrade_to_firmware'] or 'Update Available'
                console.print(f'  • {device["name"]}: {current} → {new_ver}')
            console.print()

    console.print(
        "Run 'unifi-mapper inventory update-firmware --filter <type>' to preview the upgrades; "
        'add --apply to trigger them'
    )
    client.logout()


@inventory_app.command('firmware-skew')
def firmware_skew(
    ctx: typer.Context,
    filter: str = typer.Option(
        'all',
        '--filter',
        '-f',
        help='Device types: all, switch, ap, firewall (comma-separated)',
    ),
    stp_window: bool = typer.Option(
        False,
        '--stp-window',
        help='Warn when firmware changes overlap an STP maintenance window',
    ),
    config: Optional[str] = typer.Option(
        None,
        '--config',
        '-c',
        help='Path to .env config file',
    ),
    as_json: bool = typer.Option(
        False, '--json', help='Print the drift report as JSON (the MCP get_firmware_drift shape)'
    ),
):
    """📦 Report firmware version skew by model.

    Per model running more than one version: each version's devices. --json prints the full
    drift report (fleet-newest version, devices behind it, offered upgrades, offline devices),
    the same shape as the MCP tool `get_firmware_drift`.
    """
    filter_types = parse_filter(filter)

    with Progress(
        SpinnerColumn(),
        TextColumn('[progress.description]{task.description}'),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task('Connecting to UniFi controller...', total=None)
        client, site = get_api_client(_config_from_root(ctx, config))

        progress.add_task('Fetching devices...', total=None)
        categorized = fetch_and_categorize_devices(client, site)

    if as_json:
        client.logout()
        report = firmware_drift(categorized, filter_types, timestamp=datetime.now().isoformat())
        print(json.dumps(report.model_dump(mode='json'), indent=2))
        return

    skew = find_firmware_skew(categorized, filter_types)

    console.print('[bold]Firmware Skew Report[/bold]')
    console.print(f'Site: {site}')

    if stp_window:
        console.print(
            '[yellow]Maintenance guard: do not combine firmware upgrades with STP root or priority changes.[/yellow]'
        )

    if not skew:
        console.print('[bold green]✅ No firmware skew detected by model[/bold green]')
        client.logout()
        return

    table = Table(title='Firmware Skew By Model', show_header=True)
    table.add_column('Model', style='cyan')
    table.add_column('Version', style='yellow')
    table.add_column('Devices')

    for model, versions in sorted(skew.items()):
        first = True
        for version, names in sorted(versions.items()):
            table.add_row(
                model if first else '',
                version,
                ', '.join(sorted(names)),
            )
            first = False

    console.print(table)

    if stp_window:
        console.print(
            '[bold yellow]Recommendation:[/bold yellow] finish STP convergence work first, then schedule firmware updates in a separate window.'
        )

    client.logout()


@inventory_app.command('update-firmware')
def update_firmware(
    ctx: typer.Context,
    filter: str = typer.Option(
        ...,
        '--filter',
        '-f',
        help='Device types to update: all, switch, ap, firewall (comma-separated)',
    ),
    config: Optional[str] = typer.Option(
        None,
        '--config',
        '-c',
        help='Path to .env config file',
    ),
    dry_run: Optional[bool] = typer.Option(
        None,
        '--dry-run',
        '-n',
        help='Preview the upgrades without making changes (the default)',
    ),
    apply: bool = typer.Option(
        False,
        '--apply',
        help='Trigger the upgrades; asks for confirmation unless --force is given',
    ),
    force: bool = typer.Option(
        False,
        '--force',
        '-y',
        help='Skip the confirmation prompt (only with --apply)',
    ),
    wait: bool = typer.Option(
        True,
        '--wait/--no-wait',
        help='Wait between device upgrades (recommended)',
    ),
    delay: int = typer.Option(
        30,
        '--delay',
        '-d',
        help='Seconds to wait between device upgrades',
    ),
):
    """⬆️ Update firmware on UniFi devices.

    Previews the devices that have updates available. Only --apply triggers the
    upgrades, after a confirmation prompt that --force skips. Updates are staggered
    to avoid overwhelming the network.

    ⚠️  WARNING: Firmware updates will cause device reboots!
    Plan maintenance window accordingly.

    Examples:
        # Preview what would be updated (the default)
        unifi-mapper inventory update-firmware --filter switch

        # Update all switches, after confirming
        unifi-mapper inventory update-firmware --filter switch --apply

        # Update all devices without a prompt (use with caution!)
        unifi-mapper inventory update-firmware --filter all --apply --force
    """
    if dry_run and apply:
        console.print('[red]--dry-run and --apply contradict each other; pass one of them[/red]')
        raise typer.Exit(code=2)
    preview = not apply
    if force and preview:
        console.print(
            '[yellow]--force without --apply has no effect: previewing. '
            'Add --apply to trigger the upgrades.[/yellow]'
        )

    filter_types = parse_filter(filter)
    show_all = 'all' in filter_types

    with Progress(
        SpinnerColumn(),
        TextColumn('[progress.description]{task.description}'),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task('Connecting to UniFi controller...', total=None)
        client, site = get_api_client(_config_from_root(ctx, config))

        progress.add_task('Fetching devices...', total=None)
        categorized = fetch_and_categorize_devices(client, site)

    # Find devices with available upgrades
    upgradable_devices = []
    for device_type, devices in categorized.items():
        if show_all or device_type in filter_types:
            for device in devices:
                if device['upgradable']:
                    upgradable_devices.append(device)

    if not upgradable_devices:
        console.print(
            '[green]✅ No firmware updates available for the selected device types[/green]'
        )
        client.logout()
        return

    # Display upgrade plan
    console.print(
        Panel.fit(
            f'[bold]Firmware Update Plan[/bold]\n'
            f'Devices to update: {len(upgradable_devices)}\n'
            f'Mode: {"PREVIEW" if preview else "LIVE"}',
            border_style='yellow' if preview else 'red',
        )
    )
    console.print()

    # Group by type for display
    by_type: dict[str, list[dict]] = defaultdict(list)
    for device in upgradable_devices:
        by_type[device['type']].append(device)

    table = Table(
        title='Devices to Update',
        box=box.ROUNDED,
        show_header=True,
        header_style='bold cyan',
    )
    table.add_column('Type', style='cyan')
    table.add_column('Name', style='white')
    table.add_column('Model', style='green')
    table.add_column('Current', style='yellow')
    table.add_column('New Version', style='green bold')

    for device_type in ['firewall', 'switch', 'ap', 'other']:
        for device in by_type.get(device_type, []):
            new_ver = device['upgrade_to_firmware'] or 'Available'
            table.add_row(
                device_type.upper(),
                device['name'],
                device['model'],
                device['version'],
                new_ver,
            )

    console.print(table)
    console.print()

    if preview:
        console.print(
            '[yellow]Preview only: no changes were made. '
            'Add --apply to trigger these upgrades.[/yellow]'
        )
        client.logout()
        return

    # Confirmation
    if not force:
        console.print(
            '[bold red]⚠️  WARNING: Firmware updates will cause device reboots![/bold red]'
        )
        console.print('Devices may be offline for several minutes during update.')
        console.print()

        confirm = typer.confirm(
            f'Are you sure you want to update {len(upgradable_devices)} device(s)?',
            default=False,
        )

        if not confirm:
            console.print('[yellow]Update cancelled[/yellow]')
            client.logout()
            return

    # Perform updates
    console.print()
    console.print('[bold]Starting firmware updates...[/bold]')

    success_count = 0
    fail_count = 0

    for i, device in enumerate(upgradable_devices, 1):
        device_name = device['name']
        device_mac = device['mac']

        console.print(f'\n[{i}/{len(upgradable_devices)}] Upgrading {device_name}...')

        try:
            success = _trigger_firmware_upgrade(client, site, device_mac)

            if success:
                success_count += 1
                console.print('  [green]✓ Upgrade triggered successfully[/green]')
            else:
                fail_count += 1
                console.print('  [red]✗ Failed to trigger upgrade[/red]')

        except Exception as e:
            fail_count += 1
            console.print(f'  [red]✗ Error: {escape(redact_text(e))}[/red]')

        # Wait between upgrades
        if wait and i < len(upgradable_devices):
            console.print(f'  Waiting {delay}s before next upgrade...')
            time.sleep(delay)

    # Summary
    console.print()
    console.print(
        Panel.fit(
            f'[bold]Update Summary[/bold]\n'
            f'[green]Successful: {success_count}[/green]\n'
            f'[red]Failed: {fail_count}[/red]',
            border_style='green' if fail_count == 0 else 'yellow',
        )
    )

    if success_count > 0:
        console.print()
        console.print('[yellow]Note: Devices will reboot to apply updates.[/yellow]')
        console.print('Monitor the UniFi Controller for progress.')

    client.logout()


def _find_device(categorized: dict[str, list[dict]], wanted: str) -> dict | None:
    """The one device whose name (case-insensitive) or MAC is ``wanted``; None if no or many."""
    key = wanted.strip().lower()
    matches = [
        device
        for devices in categorized.values()
        for device in devices
        if key in (str(device['name']).lower(), str(device['mac']).lower())
    ]
    return matches[0] if len(matches) == 1 else None


def _reported_version(client: UnifiApiClient, site: str, mac: str) -> str | None:
    """The firmware version the controller reports for ``mac``; None when it cannot say."""
    try:
        devices = (client.get_devices(site) or {}).get('data', [])
    except Exception:
        return None
    for device in devices:
        if str(device.get('mac', '')).lower() == mac.lower():
            return device.get('version') or None
    return None


@inventory_app.command('push-firmware')
def push_firmware(
    ctx: typer.Context,
    device: str = typer.Option(
        ...,
        '--device',
        '-D',
        help='Name or MAC address of the one device to upgrade',
    ),
    config: Optional[str] = typer.Option(
        None,
        '--config',
        '-c',
        help='Path to .env config file',
    ),
    apply: bool = typer.Option(
        False,
        '--apply',
        help='Download, serve and trigger the upgrade; asks for confirmation unless --force',
    ),
    force: bool = typer.Option(
        False,
        '--force',
        '-y',
        help='Skip the confirmation prompt (only with --apply)',
    ),
    bind: Optional[str] = typer.Option(
        None,
        '--bind',
        help='Local address to serve the image on (default: the interface that routes to the device)',
    ),
    port: int = typer.Option(
        0,
        '--port',
        min=0,
        max=65535,
        help='Local port to serve the image on (default: any free port)',
    ),
    timeout: int = typer.Option(
        firmware_push.DEFAULT_WAIT_SECONDS,
        '--timeout',
        min=30,
        help='Seconds to wait for the device to report the new version',
    ),
):
    """📤 Upgrade one device from an image served by this host.

    For a device that will not upgrade the normal way: it enters upgrade mode, then reboots
    on its old firmware (seen on the USW Flex Mini, whose bootloader cannot fetch from
    Ubiquiti's CDN). This downloads the image the controller offers, checks its MD5, serves
    it over HTTP from this host, and sends the controller's custom-upgrade command with that
    URL. The server stops when the device reports the new version or the timeout passes.

    The device must be able to reach this host over HTTP, and this host needs internet
    access for the download. Previews unless --apply is given.

    ⚠️  WARNING: the device reboots.

    Examples:
        # Preview: the device, the image and the URL it would be served from
        unifi-mapper inventory push-firmware --device "USW Flex Mini"

        # Push it, after confirming
        unifi-mapper inventory push-firmware --device "USW Flex Mini" --apply
    """
    if force and not apply:
        console.print(
            '[yellow]--force without --apply has no effect: previewing. '
            'Add --apply to push the firmware.[/yellow]'
        )

    with Progress(
        SpinnerColumn(),
        TextColumn('[progress.description]{task.description}'),
        console=console,
        transient=True,
    ) as progress:
        progress.add_task('Connecting to UniFi controller...', total=None)
        client, site = get_api_client(_config_from_root(ctx, config))
        progress.add_task('Fetching devices...', total=None)
        categorized = fetch_and_categorize_devices(client, site)

    def fail(message: str) -> typer.Exit:
        console.print(f'[red]{escape(message)}[/red]')
        client.logout()
        return typer.Exit(code=1)

    target = _find_device(categorized, device)
    if target is None:
        raise fail(f'No single device is named, or has the MAC, {device!r}')
    new_version = target['upgrade_to_firmware']
    if not target['upgradable'] or not new_version:
        console.print(
            f'[green]✅ {escape(str(target["name"]))} has no firmware update available[/green]'
        )
        client.logout()
        return

    try:
        image = firmware_push.find_firmware_image(client, site, target['model'], new_version)
        bind_ip = bind or firmware_push.local_address_for(str(target['ip']))
    except firmware_push.FirmwarePushError as error:
        raise fail(str(error)) from error

    console.print(
        Panel.fit(
            f'[bold]Firmware Push Plan[/bold]\n'
            f'Device: {escape(str(target["name"]))} ({target["model"]}, {target["ip"]})\n'
            f'Version: {target["version"]} → {new_version}\n'
            f'Image: {escape(image.url)}\n'
            f'MD5: {image.md5}\n'
            f'Served from: http://{bind_ip}:{port or "<free port>"}/\n'
            f'Mode: {"LIVE" if apply else "PREVIEW"}',
            border_style='red' if apply else 'yellow',
        )
    )

    if not apply:
        console.print(
            '[yellow]Preview only: no changes were made. '
            'Add --apply to push the firmware.[/yellow]'
        )
        client.logout()
        return

    if not force:
        console.print('[bold red]⚠️  WARNING: the device will reboot![/bold red]')
        if not typer.confirm(f'Push {new_version} to {target["name"]}?', default=False):
            console.print('[yellow]Push cancelled[/yellow]')
            client.logout()
            return

    try:
        with tempfile.TemporaryDirectory(prefix='unifi-firmware-') as workdir:
            console.print('Downloading the image...')
            path = firmware_push.download_firmware(image, Path(workdir))
            console.print(f'  [green]✓ {path.stat().st_size} bytes, MD5 verified[/green]')
            with firmware_push.serve_firmware(path, bind_ip, port) as server:
                console.print(f'Serving it at {server.url}')
                if not firmware_push.trigger_external_upgrade(
                    client, site, target['mac'], server.url
                ):
                    raise firmware_push.FirmwarePushError(
                        'the controller did not accept the custom-upgrade command'
                    )
                console.print('  [green]✓ Upgrade triggered[/green]')
                console.print(f'Waiting up to {timeout}s for {new_version}...')
                outcome = firmware_push.wait_for_version(
                    lambda: _reported_version(client, site, target['mac']), new_version, timeout
                )
                fetched = target['ip'] in server.fetched_by
    except firmware_push.FirmwarePushError as error:
        raise fail(str(error)) from error

    if outcome.upgraded:
        console.print(
            f'[green]✅ {escape(str(target["name"]))} now runs {outcome.version}[/green]'
        )
        client.logout()
        return
    if fetched:
        raise fail(
            f'{target["name"]} fetched the image but still reports '
            f'{outcome.version or "no version"} after {timeout}s: it may still be flashing, '
            f'or it rejected the image'
        )
    raise fail(
        f'{target["name"]} never fetched the image from {bind_ip} in {timeout}s: check that '
        f'the device can reach this host over HTTP (host firewall, VLAN rules)'
    )


def _print_version_and_exit(value: bool) -> None:
    """``--version``: print ``unifi-inventory <version>`` and stop."""
    if value:
        import importlib.metadata

        console.print(f'unifi-inventory {importlib.metadata.version("unifi-management-cli")}')
        raise typer.Exit()


@inventory_app.callback(invoke_without_command=True)
def _inventory_root(
    ctx: typer.Context,
    version: Optional[bool] = typer.Option(
        None,
        '--version',
        help='Show the installed version and exit',
        callback=_print_version_and_exit,
        is_eager=True,
    ),
) -> None:
    """Device inventory and firmware management (the same commands as `unifi-mapper inventory`)."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


# Standalone entry point for direct execution
def main():
    """Standalone entry point."""
    from .core.utils.logging import replace_default_loguru_handler

    replace_default_loguru_handler()  # before anything logs: loguru's default has diagnose on
    inventory_app()


if __name__ == '__main__':
    main()
