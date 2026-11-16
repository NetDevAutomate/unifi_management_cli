"""Pure attachment, Ethernet and comparable-power prerequisite evaluation."""

from datetime import datetime
from math import isfinite
from pydantic import Field, StrictBool, StrictInt, field_validator
from typing import Literal
from unifi_mapper.analysis.link_settings import effective_port_settings
from unifi_mapper.diagnostics.ap_room.catalogue import CatalogueEntry, PowerAmount
from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON, SourceStatus, Subject
from unifi_mapper.diagnostics.ap_room.freshness import observation_time
from unifi_mapper.diagnostics.ap_room.report import AttachmentAssessment, Requirement
from unifi_mapper.diagnostics.ap_room.request import (
    AuditPolicy,
    FrozenModel,
    UTCDateTime,
    normalized_mac,
)


AtomStatus = Literal['Met', 'NotMet', 'Unknown', 'NotApplicable']


def atom(
    feature: str,
    key: str,
    status: AtomStatus,
    reason: str,
    subject: Subject,
    refs: tuple[str, ...] = (),
    action: str | None = None,
) -> Requirement:
    """Build an explicit prerequisite, retaining its proof and action."""
    return Requirement(
        feature=feature,
        key=key,
        subject=subject,
        status=status,
        applicability='NotApplicable' if status == 'NotApplicable' else 'Applicable',
        reason=reason,
        evidence_refs=refs,
        required_action=action,
    )


def fresh(observed_at: datetime | None, now: datetime | None, policy: AuditPolicy) -> bool:
    """Require a dated observation inside the stated freshness window."""
    if observed_at is None or now is None:
        return False
    age = (now - observed_at).total_seconds()
    return -policy.future_skew_seconds <= age <= policy.freshness_seconds


class AttachmentInput(FrozenModel):
    """Explicit supplying port facts; capability and negotiation remain separate."""

    switch_mac: str | None = None
    port: StrictInt | None = Field(default=None, ge=0)
    current_ap_attachment_confirmed: StrictBool | None = None
    identity_conflict: StrictBool = False
    supply_family: str | None = None
    poe_enabled: StrictBool | None = None
    per_port_limit: PowerAmount | None = None
    local_port_max_mbps: StrictInt | None = Field(default=None, gt=0)
    port_table: FrozenJSON = Field(default_factory=FrozenJSON)
    profiles: FrozenJSON = Field(default_factory=FrozenJSON)
    port_overrides: tuple[FrozenJSON, ...] = ()
    physical_link_proof: FrozenJSON | None = None
    observed_at: UTCDateTime | None = None
    evidence_refs: tuple[str, ...] = ()
    capability_evidence_refs: tuple[str, ...] = ()
    supply_family_evidence_refs: tuple[str, ...] = ()


class ObservedPower(PowerAmount):
    """An explicitly complete or incomplete measured total."""

    complete: StrictBool | None = None


class OldAPDraw(PowerAmount):
    """Measured power at the exact supplying switch port."""

    switch_mac: str
    port: StrictInt = Field(ge=0)


class PowerInput(FrozenModel):
    """Comparable power observations with a proven replacement relationship."""

    budget: PowerAmount | None = None
    observed_total: ObservedPower | None = None
    old_ap_draw: OldAPDraw | None = None
    replacement_relationship_confirmed: StrictBool | None = None
    observation_time: UTCDateTime | None = None
    evidence_refs: tuple[str, ...] = ()


class TopologyEdge(FrozenModel):
    """An explicitly observed parent/child relationship."""

    child_mac: str
    parent_mac: str
    peer_family: str | None = None
    medium: Literal['wired', 'mesh', 'unknown'] = 'mesh'
    max_mbps: StrictInt | None = Field(default=None, gt=0)
    time: UTCDateTime | None = None
    evidence_refs: tuple[str, ...] = ()

    @field_validator('child_mac', 'parent_mac')
    @classmethod
    def normalize_address(cls, value: str) -> str:
        """Require exact identities so cycles cannot hide behind MAC formatting."""
        return normalized_mac(value)


class MeshInput(FrozenModel):
    """Separate current graph inventory from historical former associations."""

    inventory_status: SourceStatus = 'Unknown'
    hop_limit: StrictInt = Field(default=16, ge=1)
    current_edges: tuple[TopologyEdge, ...] = ()
    historical_edges: tuple[TopologyEdge, ...] = ()


class TopologyGraph:
    """One bounded explicit graph for descendant and destination-path queries."""

    def __init__(self, edges: tuple[TopologyEdge, ...], hop_limit: int = 16) -> None:
        """Own immutable graph evidence and a traversal bound."""
        self.edges = edges
        self.hop_limit = hop_limit

    def descendants(self, target: str) -> tuple[tuple[str, ...], str | None]:
        """Find reachable children, stopping at conflicts, cycles or the hop limit."""
        found: set[str] = set()
        gap: str | None = None
        pending: list[tuple[str, tuple[str, ...]]] = [(target, (target,))]
        while pending:
            parent, path = pending.pop()
            children = sorted({edge.child_mac for edge in self.edges if edge.parent_mac == parent})
            for child in children:
                if child in path:
                    gap = 'MESH_GRAPH_CYCLE'
                    continue
                if len(path) > self.hop_limit:
                    if gap != 'MESH_GRAPH_CYCLE':
                        gap = 'TOPOLOGY_HOP_LIMIT'
                    continue
                parents = {edge.parent_mac for edge in self.edges if edge.child_mac == child}
                if len(parents) > 1 and gap != 'MESH_GRAPH_CYCLE':
                    gap = 'CONFLICTING_TOPOLOGY_PARENTS'
                if child not in found:
                    found.add(child)
                    pending.append((child, (*path, child)))
        return tuple(sorted(found - {target})), gap

    def ancestors(self, target: str) -> tuple[tuple[str, ...], str | None]:
        """Follow explicit parent links without inventing a missing root."""
        path = [target]
        while True:
            parents = {edge.parent_mac for edge in self.edges if edge.child_mac == path[-1]}
            if not parents:
                return tuple(path), None
            if len(parents) != 1:
                return tuple(path), 'CONFLICTING_TOPOLOGY_PARENTS'
            parent = next(iter(parents))
            if parent in path:
                return tuple(path), 'TOPOLOGY_CYCLE'
            if len(path) > self.hop_limit:
                return tuple(path), 'TOPOLOGY_HOP_LIMIT'
            path.append(parent)

    def path_between(self, target: str, destination: str) -> tuple[tuple[str, ...], str | None]:
        """Find the explicit path through a common ancestor, or retain the gap."""
        start, start_gap = self.ancestors(target)
        end, end_gap = self.ancestors(destination)
        if start_gap or end_gap:
            return (), start_gap or end_gap
        common = next((node for node in start if node in end), None)
        if common is None:
            return (), 'DESTINATION_PATH_UNVERIFIED'
        return (
            (*start[: start.index(common) + 1], *reversed(end[: end.index(common)])),
            None,
        )


def evaluate_mesh(
    candidate: CatalogueEntry | None, mesh: MeshInput, subject: Subject
) -> AttachmentAssessment:
    """Retain current, former and incomplete mesh facts as different evidence."""
    target = subject.owner_mac
    if target is None:
        return AttachmentAssessment(
            requirements=(
                atom(
                    'mesh',
                    'mesh_descendants_complete',
                    'Unknown',
                    'TARGET_IDENTITY_UNVERIFIED',
                    subject,
                ),
            )
        )
    target = normalized_mac(target)
    graph = TopologyGraph(mesh.current_edges, mesh.hop_limit)
    descendants, gap = graph.descendants(target)
    current = tuple(
        sorted(
            {
                edge.child_mac
                for edge in mesh.current_edges
                if edge.parent_mac == target and edge.child_mac != target
            }
        )
    )
    former = tuple(
        sorted(
            {
                edge.child_mac
                for edge in mesh.historical_edges
                if edge.parent_mac == target
                and edge.child_mac not in current
                and any(
                    now.child_mac == edge.child_mac and now.parent_mac != target
                    for now in mesh.current_edges
                )
            }
        )
    )
    relevant = tuple(
        edge
        for edge in mesh.current_edges
        if edge.child_mac in descendants or edge.child_mac == target
    )
    complete = gap is None and mesh.inventory_status == 'Complete'
    active = bool(relevant)
    refs = tuple(sorted({ref for edge in relevant for ref in edge.evidence_refs}))
    requirements = [
        atom(
            'mesh',
            'mesh_descendants_complete',
            'Met' if complete and active else 'NotApplicable' if complete else 'Unknown',
            gap or ('COMPLETE_MESH_INVENTORY' if complete else 'MESH_INVENTORY_INCOMPLETE'),
            subject,
            refs,
        )
    ]
    rule = candidate.mesh if candidate else None
    peer_status: AtomStatus = 'Unknown'
    reason = 'MESH_COMPATIBILITY_RULE_OR_PEER_MISSING'
    if complete and not active:
        peer_status, reason = 'NotApplicable', 'NO_CURRENT_MESH_DEPENDENCY'
    elif rule and rule.supported is False:
        peer_status, reason = 'NotMet', 'MESH_UNSUPPORTED'
    elif rule and rule.supported is True and rule.accepted_peer_families and relevant:
        families = tuple(edge.peer_family for edge in relevant)
        if all(family is not None for family in families):
            peer_status = (
                'Met'
                if all(family in rule.accepted_peer_families for family in families)
                else 'NotMet'
            )
            reason = 'KNOWN_RULE_SATISFIED' if peer_status == 'Met' else 'MESH_PEER_INCOMPATIBLE'
    requirements.append(
        atom('mesh', 'mesh_peer_compatibility', peer_status, reason, subject, refs)
    )
    requirements.append(
        atom(
            'mesh',
            'mesh_replacement_association',
            'NotApplicable' if complete and not active else 'Unknown',
            'NO_CURRENT_MESH_DEPENDENCY'
            if complete and not active
            else 'POST_REPLACEMENT_ASSOCIATION_UNOBSERVED',
            subject,
            refs,
            'VERIFY_CURRENT_MESH_DEPENDANTS_AFTER_REPLACEMENT' if active else None,
        )
    )
    return AttachmentAssessment(
        status='Complete' if complete else 'Partial' if descendants else 'Unknown',
        reasons=(gap,) if gap else (),
        requirements=tuple(requirements),
        facts=FrozenJSON(
            {
                'direct_current_dependants': current,
                'current_mesh_descendants': descendants,
                'former_dependants_now_elsewhere': former,
                'traversal_complete': complete,
                'target_in_its_own_descendants': target in descendants,
            }
        ),
    )


def _same_mac(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return False
    try:
        return normalized_mac(left) == normalized_mac(right)
    except ValueError:
        return False


def port_occupant_conflicts(occupant: object, target_mac: str | None) -> bool:
    """Recognize explicit contradictory identities without comparing display formats."""
    if not isinstance(occupant, str) or target_mac is None:
        return False
    try:
        return normalized_mac(occupant) != normalized_mac(target_mac)
    except ValueError:
        return False


def evaluate_power(
    candidate: CatalogueEntry | None,
    attachment: AttachmentInput,
    power: PowerInput,
    subject: Subject,
    now: datetime | None,
    policy: AuditPolicy,
    demand_override: PowerAmount | None = None,
) -> AttachmentAssessment:
    """Separate supply, enablement, port delivery and total-load projection."""
    refs = tuple(dict.fromkeys((*attachment.evidence_refs, *power.evidence_refs)))
    requirements: list[Requirement] = []
    facts: dict[str, object] = {
        'reclaimed_w': None,
        'other_observed_load_w': None,
        'projected_total_w': None,
        'projected_remaining_w': None,
        'projection_boundary': None,
        'projection_basis': 'observed_load',
    }
    identity_conflict = attachment.identity_conflict or port_occupant_conflicts(
        attachment.port_table.get('connected_device_mac'), subject.owner_mac
    )
    facts['attachment_identity_conflict'] = identity_conflict
    attachment_fresh = fresh(attachment.observed_at, now, policy) and not identity_conflict
    demand = demand_override or (candidate.reserved_power if candidate else None)
    facts['candidate_reported_demand_w'] = demand.watts if demand else None
    facts['candidate_demand_boundary'] = demand.boundary if demand else None

    def add(key: str, status: AtomStatus, reason: str) -> None:
        proof = (
            tuple(dict.fromkeys((*refs, *attachment.supply_family_evidence_refs)))
            if key == 'power_supply_family'
            else refs
        )
        requirements.append(atom('adoption', key, status, reason, subject, proof))

    supply_rules = candidate.accepted_supply_families if candidate else None
    if not attachment_fresh or not attachment.supply_family:
        add('power_supply_family', 'Unknown', 'PER_PORT_SUPPLY_UNVERIFIED')
    elif not supply_rules:
        add('power_supply_family', 'Unknown', 'SUPPLY_COMPATIBILITY_RULE_MISSING')
    else:
        matches = attachment.supply_family in supply_rules
        add(
            'power_supply_family',
            'Met' if matches else 'NotMet',
            'KNOWN_RULE_SATISFIED' if matches else 'INCOMPATIBLE_SUPPLY_FAMILY',
        )
    enabled = attachment.poe_enabled if attachment_fresh else None
    add(
        'power_enabled',
        'Unknown' if enabled is None else 'Met' if enabled else 'NotMet',
        'POWER_ENABLEMENT_UNVERIFIED'
        if enabled is None
        else 'POWER_ENABLED'
        if enabled
        else 'POWER_DISABLED',
    )
    limit = attachment.per_port_limit if attachment_fresh else None
    if limit is None or demand is None:
        add('power_port_limit', 'Unknown', 'PER_PORT_DELIVERY_OR_RESERVATION_MISSING')
    elif limit.boundary != demand.boundary:
        add('power_port_limit', 'Unknown', 'POWER_MEASUREMENT_BOUNDARY_MISMATCH')
    else:
        fits = limit.watts >= demand.watts
        add(
            'power_port_limit',
            'Met' if fits else 'NotMet',
            'PER_PORT_RESERVATION_FITS' if fits else 'PER_PORT_DELIVERY_INSUFFICIENT',
        )

    total, old, budget = power.observed_total, power.old_ap_draw, power.budget
    exact = (
        attachment.current_ap_attachment_confirmed is True
        and power.replacement_relationship_confirmed is True
        and old is not None
        and _same_mac(old.switch_mac, attachment.switch_mac)
        and attachment.port is not None
        and old.port == attachment.port
        and attachment_fresh
        and fresh(power.observation_time, now, policy)
    )
    if not exact:
        add(
            'replacement_draw_reclaim',
            'Unknown',
            'ATTACHMENT_IDENTITY_CONFLICT'
            if identity_conflict
            else 'EXACT_REPLACEMENT_DRAW_UNVERIFIED',
        )
    else:
        add('replacement_draw_reclaim', 'Met', 'EXACT_SUPPLYING_PORT_AND_REPLACEMENT')
        facts['reclaimed_w'] = old.watts if old else None

    reason = (
        'ATTACHMENT_IDENTITY_CONFLICT'
        if identity_conflict
        else 'COMPARABLE_POWER_OBSERVATIONS_MISSING'
    )
    status: AtomStatus = 'Unknown'
    if exact and total and old and total.complete is True:
        if total.boundary != old.boundary:
            reason = 'POWER_MEASUREMENT_BOUNDARY_MISMATCH'
        elif total.watts < old.watts:
            reason = 'INCONSISTENT_POWER_OBSERVATIONS'
        else:
            other = total.watts - old.watts
            facts['other_observed_load_w'] = other
            if budget and demand:
                if len({total.boundary, budget.boundary, demand.boundary}) != 1:
                    reason = 'POWER_MEASUREMENT_BOUNDARY_MISMATCH'
                else:
                    projected = other + demand.watts
                    remaining = budget.watts - projected
                    if not isfinite(projected) or not isfinite(remaining):
                        reason = 'POWER_PROJECTION_OVERFLOW'
                    else:
                        facts.update(
                            projected_total_w=projected,
                            projected_remaining_w=remaining,
                            projection_boundary=budget.boundary,
                        )
                        status = 'Met' if remaining >= 0 else 'NotMet'
                        reason = (
                            'COMPARABLE_REPLACEMENT_PROJECTION_WITHIN_BUDGET'
                            if remaining >= 0
                            else 'REPLACEMENT_PROJECTION_EXCEEDS_BUDGET'
                        )
    add('power_budget_projection', status, reason)
    return AttachmentAssessment(
        status='Partial' if any(item.status == 'Unknown' for item in requirements) else 'Complete',
        requirements=tuple(requirements),
        facts=FrozenJSON(facts),
    )


def evaluate_attachment(
    candidate: CatalogueEntry | None,
    attachment: AttachmentInput,
    power: PowerInput,
    subject: Subject,
    now: datetime | None,
    policy: AuditPolicy,
    demand_override: PowerAmount | None = None,
    replacement_mac: str | None = None,
) -> AttachmentAssessment:
    """Evaluate the effective port using the project's single precedence rule."""
    settings = effective_port_settings(
        {'port_overrides': [record.to_dict() for record in attachment.port_overrides]},
        attachment.port_table.to_dict(),
        attachment.port,
        attachment.profiles.to_dict(),
        {},
    )
    result = evaluate_power(candidate, attachment, power, subject, now, policy, demand_override)
    requirements = list(result.requirements)
    refs = attachment.evidence_refs
    facts = result.facts.to_dict()
    facts.update(
        negotiated_mbps=attachment.port_table.get('speed'),
        local_port_max_mbps=attachment.local_port_max_mbps,
        effective_autoneg=settings.autoneg,
        effective_autoneg_source=settings.sources.get('autoneg', 'unknown'),
        effective_forced_speed_mbps=settings.forced_speed_mbps,
        effective_profile_id=settings.profile_id,
    )
    maximum = candidate.ethernet_max_mbps if candidate else None
    current = (
        fresh(attachment.observed_at, now, policy) and not facts['attachment_identity_conflict']
    )
    known_port = attachment.port is not None and attachment.switch_mac is not None
    capability = attachment.local_port_max_mbps if current and known_port else None
    status: AtomStatus = 'Unknown'
    reason = 'PORT_CAPABILITY_UNVERIFIED'
    if maximum is not None and maximum <= 1000:
        status, reason = 'NotApplicable', 'CANDIDATE_HAS_NO_MULTIGIG_INTERFACE'
    elif capability is not None and maximum is not None:
        status = 'Met' if capability >= maximum else 'NotMet'
        reason = 'EXPLICIT_PORT_CAPABILITY' if status == 'Met' else 'PORT_RATE_BELOW_CANDIDATE'
    capability_refs = tuple(dict.fromkeys((*refs, *attachment.capability_evidence_refs)))
    requirements.append(
        atom('multigig', 'multigig_port_capable', status, reason, subject, capability_refs)
    )

    status, reason = 'Unknown', 'PORT_CONFIGURATION_UNVERIFIED'
    if maximum is not None and maximum <= 1000:
        status, reason = 'NotApplicable', 'CANDIDATE_HAS_NO_MULTIGIG_INTERFACE'
    elif current and known_port and settings.autoneg is True:
        status = 'Met'
        reason = f'{settings.sources.get("autoneg", "unknown").upper()}_AUTONEG_ENABLED'
    elif current and known_port and settings.autoneg is False:
        forced = settings.forced_speed_mbps
        if maximum is not None and forced is not None:
            status = 'Met' if forced >= maximum else 'NotMet'
            reason = (
                'CONFIGURED_RATE_SUFFICIENT'
                if status == 'Met'
                else ('FORCED_RATE_BELOW_CANDIDATE_CEILING')
            )
    requirements.append(
        atom(
            'multigig',
            'multigig_configuration',
            status,
            reason,
            subject,
            refs,
            'REVIEW_ATTACHMENT_PORT_RATE_CONFIGURATION' if status == 'NotMet' else None,
        )
    )
    physical_status: AtomStatus = 'Unknown'
    physical_reason = 'REPLACEMENT_LINK_NOT_MEASURED'
    if maximum is not None and maximum <= 1000:
        physical_status, physical_reason = 'NotApplicable', 'CANDIDATE_HAS_NO_MULTIGIG_INTERFACE'
    proof = attachment.physical_link_proof
    if proof and maximum and maximum > 1000:
        observed_rate = proof.get('negotiated_mbps')
        proven = (
            proof.get('quality') == 'observed'
            and _same_mac(proof.get('replacement_mac'), replacement_mac)
            and _same_mac(proof.get('switch_mac'), attachment.switch_mac)
            and proof.get('port') == attachment.port
            and isinstance(observed_rate, (int, float))
            and not isinstance(observed_rate, bool)
            and isfinite(observed_rate)
            and observed_rate > 0
            and fresh(observation_time(proof.get('observed_at')), now, policy)
        )
        if proven and isinstance(observed_rate, (int, float)):
            physical_status = 'Met' if observed_rate >= maximum else 'NotMet'
            physical_reason = (
                'OBSERVED_REPLACEMENT_LINK_AT_CANDIDATE_RATE'
                if physical_status == 'Met'
                else 'OBSERVED_REPLACEMENT_LINK_BELOW_CANDIDATE_RATE'
            )
    requirements.append(
        atom('multigig', 'multigig_physical_link', physical_status, physical_reason, subject, refs)
    )
    return AttachmentAssessment(
        status='Partial' if any(item.status == 'Unknown' for item in requirements) else 'Complete',
        requirements=tuple(requirements),
        facts=FrozenJSON(facts),
    )
