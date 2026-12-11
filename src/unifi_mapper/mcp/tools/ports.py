"""MCP tool wrappers for :mod:`unifi_mapper.ports`: profiles, the port-change plan, apply.

``list_port_profiles`` and ``plan_port_change`` are reads (the plan is a local file) and run
like every other catalog tool, borrowing the server's shared read-only client.
``apply_port_plan`` is the one controller write reachable over MCP (write-policy council
2026-11-15, issue 019). FastMCP hands it the request :class:`Context`, from which this module
builds the :class:`~unifi_mapper.ports.apply.Confirmer` that asks the human through
elicitation; a client that declared no elicitation capability yields
``Decision.UNAVAILABLE`` and the gate refuses with ``ELICITATION_UNAVAILABLE`` before
anything is written. The write itself runs on a fresh client built from explicit credentials
(``default_write_client``), never on the shared guarded one.
"""

from __future__ import annotations

from mcp.server.fastmcp import Context
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, Field
from typing import Any
from unifi_mapper.ports import apply as _apply
from unifi_mapper.ports import planner as _planner
from unifi_mapper.ports import profiles as _profiles
from unifi_mapper.ports.apply import Decision
from unifi_mapper.ports.plan import PortChangePlan, describe_diff


class Confirm(BaseModel):
    """The elicitation schema: one boolean the human sets."""

    apply: bool = Field(description='true to write the plan to the controller, false to stop')


async def list_port_profiles() -> list[dict[str, Any]]:
    """Every port profile on the site, summarised. Read-only."""
    return await _profiles.list_port_profiles()


async def plan_port_change(
    switch: str,
    port: int,
    profile_id: str | None = None,
    native_network: str | None = None,
    tagged_networks: list[str] | None = None,
    allow_held: bool = False,
) -> dict[str, Any]:
    """Plan moving one switch port to a profile; reads the controller, writes a plan file.

    Args:
        switch: Switch name (exact or unique substring), MAC, IP or ``_id``.
        port: Port index (1-based).
        profile_id: An existing profile ``_id``; or give the networks instead.
        native_network: Native network by name, VLAN id or ``_id`` (with ``tagged_networks``).
        tagged_networks: Networks tagged on the trunk, by name, VLAN id or ``_id``.
        allow_held: Let apply proceed on a port listed in ``UNIFI_HELD_PORTS``.

    Returns:
        The plan summary: ``plan_id``, ``path``, the switch and port, ``profile_name``,
        ``creates_profile``, ``carries`` (native, tagged networks and link mode as text),
        ``held``, ``noop``, ``diff``, ``changes`` (the diff with profile names in place of
        ids), ``profile_names``, ``rollback_profile_id``, ``notes`` and ``cli_apply``.
    """
    return await _planner.plan_port_change(
        switch,
        port,
        profile_id=profile_id,
        native_network=native_network,
        tagged_networks=tagged_networks,
        allow_held=allow_held,
    )


def render_confirmation(summary: dict[str, Any]) -> str:
    """The elicitation message: what the human must see before saying yes.

    Args:
        summary: :func:`unifi_mapper.ports.apply.confirmation_summary` of the plan.

    Returns:
        Plain text: switch, port, profile, whether a profile is created, what the profile
        carries (native, tagged networks by name and VLAN, link mode), the held flag, the
        whole-array diff with profile names in place of ids (``<new: name>`` for a profile
        the apply creates) and the rollback command.
    """
    lines = [
        f'Apply port plan {summary["plan_id"]} to the UniFi controller?',
        f'Switch: {summary["switch"]} ({summary["switch_mac"]})',
        f'Port: {summary["port"]}',
        f'Profile: {summary["profile"]}'
        + (' (a new profile is created first)' if summary['creates_profile'] else ''),
    ]
    if summary.get('carries'):
        lines.append(f'Carries: {summary["carries"]}')
    if summary['held']:
        lines.append(
            f'HELD: port {summary["port"]} is listed in UNIFI_HELD_PORTS; the plan was made '
            'with allow_held=true'
        )
    changes = describe_diff(summary['diff'], summary.get('profile_names') or {})
    lines.append('Port overrides that change (every other port is kept field-identical):')
    if changes:
        lines.extend(
            f'  port {entry["port_idx"]}: {entry["before"]} -> {entry["after"]}'
            for entry in changes
        )
    else:
        lines.append('  none (the plan is a no-op)')
    for note in summary.get('notes', []):
        lines.append(f'Note: {note}')
    lines.append(f'Rollback afterwards: {summary["rollback"]}')
    return '\n'.join(lines)


def client_can_elicit(ctx: Context[Any, Any, Any]) -> bool:
    """Return whether the connected client declared the elicitation capability.

    Args:
        ctx: The request context.

    Returns:
        True only when ``initialize`` carried ``capabilities.elicitation``.
    """
    try:
        params = ctx.session.client_params
    except (AttributeError, ValueError):
        return False
    if params is None:
        return False
    return getattr(params.capabilities, 'elicitation', None) is not None


def elicitation_confirmer(ctx: Context[Any, Any, Any]) -> _apply.Confirmer:
    """Build the Confirmer that asks the human through the client's elicitation.

    Args:
        ctx: The request context FastMCP injected.

    Returns:
        A confirmer returning ``UNAVAILABLE`` when the client cannot ask (no capability, or
        the request is refused as unsupported), ``ACCEPTED`` only for an accepted form with
        ``apply`` true, and ``DECLINED`` for anything else.
    """

    async def confirm(plan: PortChangePlan, summary: dict[str, Any]) -> Decision:
        if not client_can_elicit(ctx):
            return Decision.UNAVAILABLE
        try:
            result = await ctx.elicit(message=render_confirmation(summary), schema=Confirm)
        except McpError:
            return Decision.UNAVAILABLE
        if result.action == 'accept' and result.data is not None and result.data.apply:
            return Decision.ACCEPTED
        return Decision.DECLINED

    return confirm


async def apply_port_plan(plan_id: str, ctx: Context[Any, Any, Any]) -> dict[str, Any]:
    """Apply a stored plan to the controller after the human confirms through elicitation.

    Args:
        plan_id: The id ``plan_port_change`` returned.
        ctx: The request context (injected by FastMCP; not a tool argument).

    Returns:
        ``applied``, ``plan_id``, ``profile_id``, ``profile_created``, ``rollback_plan_id``,
        ``cli_rollback`` and ``requests``.

    Raises:
        ToolError: One of the gate codes (nothing was written), ``PROFILE_CREATE_UNVERIFIED``
            (the profile POST was answered without an id; the port was not changed),
            ``VERIFY_FAILED`` (the write landed but the re-read differs; the rollback plan
            exists), or a controller error, which can arrive after the profile POST or the
            device PUT has been sent: read the audit line's ``requests`` before retrying.
    """
    return await _apply.apply_port_plan(plan_id, elicitation_confirmer(ctx))
