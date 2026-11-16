"""Independent feature readiness from immutable audit evidence."""

from collections.abc import Mapping
from math import isfinite
from pydantic import Field, FiniteFloat
from typing import Any, Literal
from unifi_mapper.analysis.link_settings import effective_port_settings
from unifi_mapper.diagnostics.ap_room.attachment import (
    AttachmentInput,
    MeshInput,
    ObservedPower,
    OldAPDraw,
    PowerInput,
    TopologyEdge,
    TopologyGraph,
    atom,
    evaluate_attachment,
    evaluate_mesh,
    fresh,
    port_occupant_conflicts,
)
from unifi_mapper.diagnostics.ap_room.catalogue import CatalogueEntry, PowerAmount
from unifi_mapper.diagnostics.ap_room.evidence import AuditEvidence, FrozenJSON, Subject
from unifi_mapper.diagnostics.ap_room.freshness import evaluate_freshness, observation_time
from unifi_mapper.diagnostics.ap_room.ports import CapabilityCatalogue
from unifi_mapper.diagnostics.ap_room.report import (
    ClientAssessment,
    FeatureReadiness,
    GoalAssessment,
    Requirement,
    UpgradeAssessment,
)
from unifi_mapper.diagnostics.ap_room.request import (
    AuditPolicy,
    AuditRequest,
    FrozenModel,
    InstallationIntent,
    Money,
    PriceQuote,
    UTCDateTime,
    normalized_mac,
)
from unifi_mapper.diagnostics.ap_room.wlan import (
    APSelection,
    VlanPath,
    WlanInput,
    evaluate_wlans,
    reconcile_wlans,
    version_satisfies,
)


class WanInput(FrozenModel):
    """An already recorded WAN test, not a request to run one."""

    run_time: UTCDateTime | None = None
    status: str | None = None
    down_mbps: FiniteFloat | None = Field(default=None, ge=0)
    up_mbps: FiniteFloat | None = Field(default=None, ge=0)
    evidence_refs: tuple[str, ...] = ()


class UpgradeInput(FrozenModel):
    """Normalized facts used by the pure upgrade evaluator."""

    site: str = 'default'
    current_ap_mac: str | None = None
    current_model: str | None = None
    candidate_model: str | None = None
    replacement_ap_mac: str | None = None
    candidate_firmware: str | None = None
    now: UTCDateTime | None = None
    network_version: str | None = None
    region: str | None = None
    attachment: AttachmentInput = Field(default_factory=AttachmentInput)
    power: PowerInput = Field(default_factory=PowerInput)
    candidate_power: PowerAmount | None = None
    current_health: FrozenJSON = Field(default_factory=FrozenJSON)
    wlans: tuple[WlanInput, ...] = ()
    replacement_observed: bool = False
    mesh: MeshInput = Field(default_factory=MeshInput)
    wan: WanInput = Field(default_factory=WanInput)
    price_quote: PriceQuote | None = None
    budget: Money | None = None
    clients: ClientAssessment = Field(default_factory=ClientAssessment)
    firmware_source: Literal['caller', 'observed', 'unknown'] = 'unknown'
    topology_edges: tuple[TopologyEdge, ...] = ()
    topology_roots: tuple[str, ...] = ()
    lan_destination: str | None = None
    power_observations: FrozenJSON = Field(default_factory=FrozenJSON)
    installation: InstallationIntent | None = None
    evidence_refs: tuple[str, ...] = ()


def readiness(feature: str, requirements: tuple[Requirement, ...]) -> FeatureReadiness:
    """Reduce one independent group without discarding any unknown atoms."""
    scoped = tuple(item for item in requirements if item.feature == feature)
    active = tuple(item.status for item in scoped if item.status != 'NotApplicable')
    status = (
        'NotApplicable'
        if not active
        else 'NotReady'
        if 'NotMet' in active
        else 'Unconfirmed'
        if 'Unknown' in active
        else 'Ready'
    )
    return FeatureReadiness(feature=feature, status=status, requirements=scoped)


def hardware_facts(
    current: CatalogueEntry | None, candidate: CatalogueEntry | None
) -> tuple[FrozenJSON, tuple[FrozenJSON, ...]]:
    """Compare documented ceilings and stream counts, never achievable throughput."""
    added = (
        tuple(band for band in candidate.bands_ghz if band not in current.bands_ghz)
        if current
        and candidate
        and current.bands_ghz is not None
        and candidate.bands_ghz is not None
        else None
    )

    def streams(entry: CatalogueEntry | None) -> int | None:
        return (
            next(
                (item.streams for item in entry.spatial_streams_by_band if item.band_ghz == 5),
                None,
            )
            if entry and entry.spatial_streams_by_band is not None
            else None
        )

    old_streams, new_streams = streams(current), streams(candidate)
    old_rate = current.ethernet_max_mbps if current else None
    new_rate = candidate.ethernet_max_mbps if candidate else None
    tradeoffs = (
        ('FEWER_FIVE_GHZ_SPATIAL_STREAMS',)
        if old_streams is not None and new_streams is not None and new_streams < old_streams
        else ()
    )
    facts = FrozenJSON(
        {
            'added_bands_ghz': added,
            'ethernet_max_mbps': {'current': old_rate, 'candidate': new_rate},
            'spatial_streams_5_ghz': {'current': old_streams, 'candidate': new_streams},
            'advertised_coverage_m2': {
                'current': current.advertised_coverage_m2 if current else None,
                'candidate': candidate.advertised_coverage_m2 if candidate else None,
            },
            'tradeoff_reasons': tradeoffs,
            'comparison_available': candidate is not None,
        }
    )
    opportunities = (
        FrozenJSON(
            {
                'new_band_available_in_hardware': bool(added) if added is not None else None,
                'higher_ethernet_ceiling_in_hardware': (
                    new_rate > old_rate if new_rate is not None and old_rate is not None else None
                ),
                'coverage_improvement': 'Unknown',
            }
        ),
    )
    return facts, opportunities


def wan_context(
    evidence: UpgradeInput, subject: Subject
) -> tuple[FrozenJSON, tuple[Requirement, ...]]:
    """Retain a test date and age while withholding a current-capacity claim."""
    wan = evidence.wan
    age = (
        (evidence.now - wan.run_time).total_seconds()
        if evidence.now is not None and wan.run_time is not None
        else None
    )
    valid_time = wan.run_time is not None and (age is None or age >= 0)
    facts = FrozenJSON(
        {
            'wan_run_time': wan.run_time.isoformat() if wan.run_time else None,
            'wan_age_seconds': age if valid_time else None,
            'wan_reference_historical': True if valid_time else None,
            'wan_reference_status': wan.status,
            'recorded_down_mbps': wan.down_mbps,
            'recorded_up_mbps': wan.up_mbps,
        }
    )
    return facts, (
        atom(
            'wan_reference',
            'wan_reference_dated',
            'Met' if valid_time else 'Unknown',
            'VALID_RECORDED_RUN_TIME' if valid_time else 'WAN_RUN_TIME_UNVERIFIED',
            subject,
            wan.evidence_refs,
        ),
        atom(
            'wan_reference',
            'current_wan_capacity',
            'Unknown',
            'HISTORICAL_TEST_IS_NOT_CURRENT_CAPACITY',
            subject,
            wan.evidence_refs,
        ),
    )


ValueResult = Literal['NotAssessed', 'InsufficientEvidence', 'WithinBudget', 'ExceedsBudget']


def value_context(
    price: PriceQuote | None, budget: Money | None, subject: Subject
) -> tuple[FrozenJSON, Requirement, GoalAssessment]:
    """Compare exact caller amounts only when currencies and total scope permit."""
    result: ValueResult = 'NotAssessed' if price is None else 'InsufficientEvidence'
    status: Literal['Met', 'Unknown', 'NotApplicable'] = 'Unknown'
    reason = 'PRICE_OR_BUDGET_MISSING'
    difference: str | None = None
    if price is None:
        status = 'NotApplicable'
    elif budget is not None:
        if price.currency != budget.currency:
            reason = 'CURRENCY_MISMATCH'
        else:
            status, reason = 'Met', 'MATCHING_CURRENCY'
            delta = price.amount - budget.amount
            difference = format(delta, 'f')
            if delta > 0:
                result = 'ExceedsBudget'
            elif price.includes_tax is True and price.includes_delivery is True:
                result = 'WithinBudget'
    delivered = price.includes_tax is True and price.includes_delivery is True if price else None
    facts = FrozenJSON(
        {
            'value_context': result,
            'quote': price.model_dump(mode='json') if price else None,
            'budget': budget.model_dump(mode='json') if budget else None,
            'quoted_amount_over_budget': difference,
            'delivery_cost_known': price.includes_delivery is True if price else None,
            'delivered_total_known': delivered,
            'source': 'caller' if price else None,
        }
    )
    return (
        facts,
        atom('value', 'price_budget_comparable', status, reason, subject),
        GoalAssessment(
            goal='value',
            result=result,
            explanation='Only supplied prices and budgets are compared in their stated currency.',
            limitations=() if delivered else ('Tax or delivery may be additional or unknown.',),
        ),
    )


class UpgradeEvaluator:
    """Compose pure prerequisite checks against a validated, injected catalogue."""

    def __init__(self, catalogue: CapabilityCatalogue, policy: AuditPolicy | None = None) -> None:
        """Keep only source policy; no controller or credential access is needed."""
        self.catalogue = catalogue
        self.policy = policy or AuditPolicy()

    def evaluate(
        self, evidence: UpgradeInput, request: AuditRequest | None = None
    ) -> UpgradeAssessment:
        """Return independent prerequisite groups for the requested candidate."""
        if request and request.installation:
            intent = request.installation
            updates: dict[str, Any] = {'installation': intent}
            if intent.candidate_firmware is not None:
                updates.update(
                    candidate_firmware=intent.candidate_firmware, firmware_source='caller'
                )
            if intent.lan_destination is not None:
                updates['lan_destination'] = intent.lan_destination
            if intent.replacement_mac is not None:
                updates['replacement_ap_mac'] = intent.replacement_mac
                updates['replacement_observed'] = (
                    evidence.replacement_observed
                    and intent.replacement_mac == evidence.replacement_ap_mac
                )
            evidence = evidence.model_copy(update=updates)
        candidate_model = (
            request.compare_model
            if request and request.compare_model
            else evidence.candidate_model
        )
        match = self.catalogue.lookup(candidate_model or '')
        candidate = match.entry
        current_match = self.catalogue.lookup(evidence.current_model or '')
        intent = request.installation if request else evidence.installation
        subject = Subject(kind='ap', site=evidence.site, owner_mac=evidence.current_ap_mac)
        refs = (f'catalogue:{candidate.model}',) if candidate else ()
        requirements = [
            atom(
                'adoption',
                'candidate_known',
                'Met' if candidate else 'Unknown',
                'EXACT_CATALOGUE_MODEL' if candidate else match.reason,
                subject,
                refs,
            )
        ]
        version = version_satisfies(
            evidence.network_version, candidate.minimum_network_version if candidate else None
        )
        requirements.append(
            atom(
                'adoption',
                'network_version',
                'Unknown' if version is None else 'Met' if version else 'NotMet',
                'NETWORK_VERSION_OR_RULE_MISSING'
                if version is None
                else 'KNOWN_RULE_SATISFIED'
                if version
                else 'NETWORK_VERSION_TOO_OLD',
                subject,
                evidence.evidence_refs + refs,
            )
        )
        attachment = evaluate_attachment(
            candidate,
            evidence.attachment,
            evidence.power,
            subject,
            evidence.now,
            self.policy,
            evidence.candidate_power,
            evidence.replacement_ap_mac,
        )
        requirements.extend(attachment.requirements)
        mlo_witness = min(
            (
                item
                for item in evidence.clients.requirements
                if item.key.endswith('.mlo_demonstrated') and item.status == 'Met'
            ),
            key=lambda item: (item.subject.owner_mac or '', item.key, item.evidence_refs),
            default=None,
        )
        wlan = evaluate_wlans(
            candidate,
            evidence.wlans,
            evidence.site,
            evidence.replacement_ap_mac,
            evidence.replacement_observed,
            evidence.network_version,
            evidence.candidate_firmware,
            evidence.region,
            mlo_witness is not None,
            mlo_witness.evidence_refs if mlo_witness is not None else (),
        )
        requirements.extend(wlan.requirements)
        mesh = evaluate_mesh(candidate, evidence.mesh, subject)
        requirements.extend(mesh.requirements)
        hardware, opportunities = hardware_facts(current_match.entry, candidate)
        facts = attachment.facts.to_dict()
        facts.update(hardware.to_dict())
        facts.update(mesh.facts.to_dict())
        facts.update(evidence.power_observations.to_dict())
        topology, path_requirements = topology_context(evidence, candidate, subject, self.policy)
        facts.update(topology.to_dict())
        requirements.extend(path_requirements)
        physical, physical_requirements = physical_context(candidate, intent, subject)
        facts.update(physical.to_dict())
        requirements.extend(physical_requirements)
        facts['current_health_retained'] = bool(evidence.current_health)
        facts['current_health'] = evidence.current_health.to_dict()
        facts['candidate_firmware'] = evidence.candidate_firmware
        facts['candidate_firmware_source'] = evidence.firmware_source
        wan, wan_requirements = wan_context(evidence, subject)
        facts.update(wan.to_dict())
        requirements.extend(wan_requirements)
        price = request.price_quote if request else evidence.price_quote
        budget = request.budget if request else evidence.budget
        cost, price_requirement, value_goal = value_context(price, budget, subject)
        facts.update(cost.to_dict())
        requirements.append(price_requirement)
        client = evidence.clients
        requirements.extend(client.requirements)
        facts['wifi7_demonstrated_addresses'] = client.wifi7_demonstrated_addresses
        facts['client_records'] = tuple(record.to_dict() for record in client.records)
        opportunities = (
            *opportunities,
            FrozenJSON(
                {
                    'six_ghz': client.six_ghz_opportunity,
                    'demonstrated_recent_visitor_count': client.demonstrated_recent_visitor_count,
                    'unknown_recent_visitor_count': client.unknown_recent_visitor_count,
                    'count_is_lower_bound': client.count_is_lower_bound,
                }
            ),
        )
        speed = (
            client.six_ghz_opportunity
            if candidate and candidate.bands_ghz and 6 in candidate.bands_ghz
            else 'Unknown'
        )
        goals = (
            GoalAssessment(
                goal='speed',
                result=speed,
                explanation=(
                    'Exact-address client observations identify possible users of 6 GHz.'
                    if speed == 'ObservedOpportunity'
                    else 'Hardware ceilings alone do not establish a measured speed gain.'
                ),
                limitations=('Replacement link negotiation and destination path are unmeasured.',),
            ),
            GoalAssessment(
                goal='coverage',
                result='Unknown',
                explanation='Advertised coverage is not a measurement of this room.',
                limitations=('Placement and room coverage have not been measured.',),
            ),
            GoalAssessment(
                goal='reliability',
                result='Unknown',
                explanation='A hardware comparison does not establish a reliability improvement.',
                limitations=('No controlled before-and-after replacement evidence is available.',),
            ),
            value_goal,
        )
        return UpgradeAssessment(
            status='Partial' if candidate else 'Unknown',
            candidate_model=candidate_model or '',
            current_model=evidence.current_model,
            requirements=tuple(requirements),
            features=tuple(
                readiness(feature, tuple(requirements))
                for feature in (
                    'adoption',
                    'existing_wlan',
                    'multigig',
                    'six_ghz',
                    'mlo',
                    'mesh',
                    'physical_installation',
                )
            ),
            facts=FrozenJSON(facts),
            hardware_changes=(hardware,),
            opportunities=opportunities,
            cost_context=cost,
            goals=goals,
            catalogue=FrozenJSON(
                {
                    **match.model_dump(mode='json'),
                    'candidate': match.model_dump(mode='json'),
                    'current': current_match.model_dump(mode='json'),
                }
            ),
        )


def physical_context(
    candidate: CatalogueEntry | None, intent: InstallationIntent | None, subject: Subject
) -> tuple[FrozenJSON, tuple[Requirement, ...]]:
    """Evaluate physical compatibility only against explicit sourced catalogue rules."""
    requirements: list[Requirement] = []
    for dimension, value, permitted in (
        (
            'mounting',
            intent.mounting if intent else None,
            candidate.supported_mountings if candidate else None,
        ),
        (
            'environment',
            intent.environment if intent else None,
            candidate.supported_environments if candidate else None,
        ),
    ):
        status: Literal['Met', 'NotMet', 'Unknown'] = 'Unknown'
        reason = 'PHYSICAL_SETTING_OR_RULE_MISSING'
        if value is not None and permitted is not None:
            status = 'Met' if value in permitted else 'NotMet'
            reason = 'KNOWN_RULE_SATISFIED' if status == 'Met' else 'PHYSICAL_SETTING_INCOMPATIBLE'
        requirements.append(
            atom(
                'physical_installation',
                f'{dimension}_compatibility',
                status,
                reason,
                subject,
                (f'catalogue:{candidate.model}',) if candidate else (),
            )
        )
    return FrozenJSON(
        {
            'intended_mounting': intent.mounting if intent else None,
            'intended_environment': intent.environment if intent else None,
            'physical_setting_source': 'caller' if intent else 'unknown',
            'attachment_intent': {
                'kind': 'replacement_on_same_known_attachment',
                'source': 'assumption',
            },
        }
    ), tuple(requirements)


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def topology_context(
    evidence: UpgradeInput, candidate: CatalogueEntry | None, subject: Subject, policy: AuditPolicy
) -> tuple[FrozenJSON, tuple[Requirement, ...]]:
    """Expose known topology and link ceilings without predicting application speed."""
    graph = TopologyGraph(evidence.topology_edges, policy.max_topology_hops)
    target = evidence.current_ap_mac
    path, gap = graph.ancestors(target) if target else ((), 'TARGET_IDENTITY_UNVERIFIED')
    complete = gap is None and bool(path) and path[-1] in evidence.topology_roots
    if not complete and gap is None:
        gap = 'ATTACHMENT_PATH_INCOMPLETE'
    rates: list[int] = []
    rate_gap = False
    for child, parent in zip(path, path[1:]):
        edges = tuple(
            edge
            for edge in evidence.topology_edges
            if edge.child_mac == child and edge.parent_mac == parent
        )
        maxima = {edge.max_mbps for edge in edges if edge.medium == 'wired'}
        if len(maxima) == 1 and None not in maxima:
            rates.append(next(rate for rate in maxima if rate is not None))
        else:
            rate_gap = True
    ceiling = min(rates) if rates and not rate_gap and complete else None
    maximum = candidate.ethernet_max_mbps if candidate else None
    path_status: Literal['Met', 'NotMet', 'Unknown', 'NotApplicable'] = 'Unknown'
    reason = gap or 'PATH_CAPABILITY_UNVERIFIED'
    if maximum is not None and maximum <= 1000:
        path_status, reason = 'NotApplicable', 'CANDIDATE_HAS_NO_MULTIGIG_INTERFACE'
    elif maximum is not None and ceiling is not None:
        path_status = 'Met' if ceiling >= maximum else 'NotMet'
        reason = 'EXPLICIT_PATH_CAPACITY' if path_status == 'Met' else 'PATH_LINK_LIMITS_MULTIGIG'
    requirements = [
        atom(
            'multigig',
            'multigig_path_capability',
            path_status,
            reason,
            subject,
            tuple(
                dict.fromkeys(
                    (*evidence.evidence_refs, *_path_evidence_refs(path, evidence.topology_edges))
                )
            ),
        )
    ]
    destination_path: tuple[str, ...] = ()
    destination_gap: str | None = 'DESTINATION_NOT_SUPPLIED'
    if target and evidence.lan_destination:
        destination_path, destination_gap = graph.path_between(target, evidence.lan_destination)
        requirements.append(
            atom(
                'destination',
                'lan_destination_path',
                'Met' if destination_gap is None else 'Unknown',
                destination_gap or 'EXPLICIT_DESTINATION_PATH',
                subject,
                tuple(
                    dict.fromkeys(
                        (
                            *evidence.evidence_refs,
                            *_path_evidence_refs(destination_path, evidence.topology_edges),
                        )
                    )
                ),
            )
        )
    return FrozenJSON(
        {
            'attachment_path': path,
            'attachment_path_complete': complete,
            'attachment_path_gap': gap,
            'path_ethernet_ceiling_mbps': ceiling,
            'destination_path': destination_path,
            'destination_path_complete': destination_gap is None,
            'destination_path_gap': destination_gap,
        }
    ), tuple(requirements)


def _path_evidence_refs(path: tuple[str, ...], edges: tuple[TopologyEdge, ...]) -> tuple[str, ...]:
    """Retain every contributing link proof, including reverse destination-path edges."""
    links = {frozenset((left, right)) for left, right in zip(path, path[1:])}
    return tuple(
        sorted(
            {
                reference
                for edge in edges
                if frozenset((edge.child_mac, edge.parent_mac)) in links
                for reference in edge.evidence_refs
            }
        )
    )


def _objects(value: Any) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (tuple, list)):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _mac(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalized_mac(value)
    except ValueError:
        return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
        return number if isfinite(number) and number >= 0 else None
    except (ValueError, OverflowError):
        return None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _power_amount(watts: Any, boundary: Any) -> PowerAmount | None:
    amount = _number(watts)
    if amount is None or boundary not in ('PSE', 'PD'):
        return None
    return PowerAmount(watts=amount, boundary=boundary)


def _observed_power(
    switch: Mapping[str, Any], port: Mapping[str, Any], attachment: AttachmentInput
) -> tuple[PowerInput, FrozenJSON]:
    raw_rows = switch.get('port_table')
    rows = _objects(raw_rows)
    total = 0.0
    complete = bool(rows) and isinstance(raw_rows, (tuple, list)) and len(rows) == len(raw_rows)
    ports: dict[int, Mapping[str, Any]] = {}
    conflicts: set[int] = set()
    for row in rows:
        index = _integer(row.get('port_idx'))
        if index is None:
            complete = False
            continue
        normalized = {**row, 'port_idx': index}
        if index not in ports:
            ports[index] = normalized
        elif normalized != ports[index]:
            conflicts.add(index)
    complete = complete and not conflicts
    boundaries: set[str] = set()
    for index, row in sorted(ports.items()):
        if index in conflicts:
            continue
        if row.get('poe_enable') is False:
            continue
        power = _number(row.get('poe_power'))
        if row.get('poe_enable') is not True or power is None:
            complete = False
            continue
        total += power
        boundaries.add(str(row.get('poe_power_boundary')))
    complete = complete and isfinite(total)
    budget = _power_amount(switch.get('total_max_power'), switch.get('total_max_power_boundary'))
    old = _power_amount(port.get('poe_power'), port.get('poe_power_boundary'))
    observed = None
    if len(boundaries) == 1:
        amount = _power_amount(total, next(iter(boundaries)))
        if amount:
            observed = ObservedPower(**amount.model_dump(), complete=complete)
    old_draw = None
    if (
        old
        and attachment.switch_mac is not None
        and attachment.port is not None
        and attachment.current_ap_attachment_confirmed is True
        and not attachment.identity_conflict
    ):
        old_draw = OldAPDraw(
            **old.model_dump(), switch_mac=attachment.switch_mac, port=attachment.port
        )
    return (
        PowerInput(
            budget=budget,
            observed_total=observed,
            old_ap_draw=old_draw,
            replacement_relationship_confirmed=attachment.current_ap_attachment_confirmed,
            observation_time=attachment.observed_at,
            evidence_refs=attachment.evidence_refs,
        ),
        FrozenJSON(
            {
                'observed_old_ap_power_w': (
                    _number(port.get('poe_power'))
                    if attachment.current_ap_attachment_confirmed is True
                    and not attachment.identity_conflict
                    else None
                ),
                'observed_port_power_w': _number(port.get('poe_power')),
                'observed_total_power_w': total if rows and complete else None,
                'power_observation_complete': complete,
                'conflicting_power_ports': tuple(sorted(conflicts)),
                'reported_power_budget_w': _number(switch.get('total_max_power')),
                'observed_power_boundary': next(iter(boundaries))
                if len(boundaries) == 1 and next(iter(boundaries)) in ('PSE', 'PD')
                else None,
            }
        ),
    )


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _unique_record(
    records: tuple[Mapping[str, Any], ...], key: str, value: Any
) -> Mapping[str, Any]:
    matching = tuple(item for item in records if item.get(key) == value)
    if not matching or any(item != matching[0] for item in matching[1:]):
        return {}
    return matching[0]


def _device_index(records: tuple[Mapping[str, Any], ...]) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    conflicts: set[str] = set()
    for record in records:
        mac = _mac(record.get('mac'))
        if mac is not None:
            if mac in indexed and record != indexed[mac]:
                conflicts.add(mac)
            indexed[mac] = record
    return {mac: record for mac, record in indexed.items() if mac not in conflicts}


def _integration_port(
    evidence: AuditEvidence, switch_mac: str | None, port_index: int | None
) -> Mapping[str, Any]:
    details = _object(evidence.records.get(f'integration_device:{switch_mac}'))
    ports = _objects(_object(details.get('interfaces')).get('ports'))
    return _unique_record(ports, 'idx', port_index) if port_index is not None else {}


def _integration_port_refs(
    evidence: AuditEvidence, switch_mac: str | None, port_index: int | None, field: str
) -> tuple[str, ...]:
    """Find the accepted Integration object and exact field proofs for this port."""
    port = _integration_port(evidence, switch_mac, port_index)
    if field not in port:
        return ()
    source_id = f'integration_device:{switch_mac}'
    details = _object(evidence.records.get(source_id))
    raw_ports = _object(details.get('interfaces')).get('ports')
    if not isinstance(raw_ports, (tuple, list)):
        return ()
    paths = {'', 'data'}
    for index, row in enumerate(raw_ports):
        if isinstance(row, Mapping) and row.get('idx') == port_index:
            prefix = f'interfaces.ports[{index}]'
            paths.update((prefix, f'{prefix}.{field}', f'data.{prefix}', f'data.{prefix}.{field}'))
    return tuple(
        sorted(
            reference.id
            for reference in evidence.evidence
            if reference.source_id == source_id and reference.field_path in paths
        )
    )


def _source_refs(evidence: AuditEvidence, source_ids: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(item.id for item in evidence.evidence if item.source_id in source_ids)


def _record_refs(
    evidence: AuditEvidence, source: str, record: Mapping[str, Any]
) -> tuple[str, ...]:
    """Resolve the collector's exact row reference without retaining unrelated rows."""
    if not record:
        return ()
    rows = getattr(evidence, source)
    identifiers = {
        f'{source}:{row.get("_id", index)}' for index, row in enumerate(rows) if row == record
    }
    return tuple(
        sorted(
            reference.id
            for reference in evidence.evidence
            if reference.source_id == source and reference.id in identifiers
        )
    )


def _observed_wlans(
    evidence: AuditEvidence,
    attachment: AttachmentInput,
    devices: dict[str, Mapping[str, Any]],
    graph: TopologyGraph,
    policy: AuditPolicy,
) -> tuple[WlanInput, ...]:
    groups = {
        str(item.get('_id')): {
            'ap_macs': tuple(
                address
                for value in item.get('device_macs', item.get('ap_macs', ()))
                if (address := _mac(value)) is not None
            )
        }
        for item in evidence.ap_groups
        if item.get('_id') is not None
        and isinstance(item.get('device_macs', item.get('ap_macs')), (tuple, list))
    }
    networks = {str(item.get('_id')): item for item in evidence.networks}
    output = []
    aliases = {
        '2g': 2.4,
        'ng': 2.4,
        '2.4': 2.4,
        '5g': 5.0,
        'na': 5.0,
        '5': 5.0,
        '6g': 6.0,
        '6e': 6.0,
        '6': 6.0,
    }
    unique: dict[str, FrozenJSON] = {}
    anonymous: list[FrozenJSON] = []
    conflicts: set[str] = set()
    for row in evidence.wlans:
        identity = _text(row.get('_id'))
        if identity is None:
            anonymous.append(row)
        elif identity not in unique:
            unique[identity] = row
        elif row != unique[identity]:
            conflicts.add(identity)
    for row in (*unique.values(), *anonymous):
        identity = _text(row.get('_id'))
        if identity in conflicts:
            output.append(
                WlanInput(
                    id=identity,
                    conflicted=True,
                    evidence_refs=_record_refs(evidence, 'wlans', row),
                )
            )
            continue
        raw_bands = row.get('wlan_bands')
        bands = None
        if isinstance(raw_bands, (tuple, list)) and raw_bands:
            parsed = tuple(aliases.get(str(band).lower()) for band in raw_bands)
            if all(band is not None for band in parsed):
                bands = tuple(band for band in parsed if band is not None)
        selected_ids = row.get('ap_group_ids')
        selection: dict[str, Any] = {}
        if row.get('ap_group_mode') == 'all' or row.get('all_ap') is True:
            selection = {'mode': 'all', 'explicit': True}
        elif isinstance(selected_ids, (tuple, list)):
            selection = {'mode': 'selected_groups', 'group_ids': selected_ids, 'groups': groups}
        security = _text(row.get('security_mode'))
        if security is None and row.get('security') == 'wpapsk':
            if row.get('wpa3_support') is True and row.get('wpa3_transition') is False:
                security = 'WPA3-Personal'
            elif row.get('wpa3_support') is True and row.get('wpa3_transition') is True:
                security = 'WPA2/WPA3-Personal'
            elif row.get('wpa_mode') == 'wpa2' and row.get('wpa3_support') is False:
                security = 'WPA2-Personal'
        pmf = {'required': True, 'optional': False, 'disabled': False}.get(
            str(row.get('pmf_mode'))
        )
        network = networks.get(str(row.get('networkconf_id')), {})
        vlan = _integer(network.get('vlan'))
        vlan_path, vlan_refs = _vlan_path(
            evidence, devices, graph, row.get('networkconf_id'), vlan, policy
        )
        group_refs = tuple(
            sorted(
                {
                    reference
                    for group_id in (
                        selected_ids if isinstance(selected_ids, (list, tuple)) else ()
                    )
                    for reference in _record_refs(
                        evidence, 'ap_groups', _unique_record(evidence.ap_groups, '_id', group_id)
                    )
                }
            )
        )
        output.append(
            WlanInput(
                id=_text(row.get('_id')),
                enabled=_bool(row.get('enabled')),
                bands_ghz=bands,
                security_mode=security,
                pmf=pmf,
                mlo_enabled=_bool(row.get('mlo_enabled')),
                ap_selection=APSelection.model_validate(selection),
                vlan_id=vlan if vlan is not None and vlan <= 4094 else None,
                vlan_path=VlanPath.model_validate(vlan_path),
                evidence_refs=_record_refs(evidence, 'wlans', row),
                membership_evidence_refs=group_refs,
                vlan_evidence_refs=vlan_refs,
            )
        )
    return reconcile_wlans(tuple(output))


def _vlan_path(
    evidence: AuditEvidence,
    devices: dict[str, Mapping[str, Any]],
    graph: TopologyGraph,
    network_id: Any,
    vlan: int | None,
    policy: AuditPolicy,
) -> tuple[VlanPath, tuple[str, ...]]:
    """Check access and uplink ports all the way to an observed gateway."""
    network_record = _unique_record(evidence.networks, '_id', network_id)
    refs = set(_record_refs(evidence, 'networks', network_record))
    if vlan is None or not isinstance(network_id, str) or not evidence.snapshots:
        return VlanPath(), tuple(sorted(refs))
    path, gap = graph.ancestors(evidence.target.mac)
    refs.update(
        reference.id
        for reference in evidence.evidence
        if reference.source_id == evidence.snapshots[-1].source_id
        and reference.subject.owner_mac in path
    )
    gateway = devices.get(path[-1], {})
    if gap or gateway.get('type') not in ('ugw', 'udm', 'udmpro', 'uxg'):
        return VlanPath(complete=False), tuple(sorted(refs))
    profiles = {str(row['_id']): row.to_dict() for row in evidence.profiles if '_id' in row}
    networks = {str(row['_id']): row.to_dict() for row in evidence.networks if '_id' in row}
    now = evidence.snapshots[-1].received_at
    decisions: list[bool | None] = []
    for index, address in enumerate(path[1:-1], start=1):
        device = devices.get(address, {})
        if evaluate_freshness(device, now, policy).validity != 'Valid':
            decisions.append(None)
            continue
        child = devices.get(path[index - 1], {})
        incoming = _integer(_object(child.get('uplink')).get('uplink_remote_port'))
        outgoing = _integer(_object(device.get('uplink')).get('port_idx'))
        for port_index in (incoming, outgoing):
            if port_index is None:
                decisions.append(None)
                continue
            port = _unique_record(_objects(device.get('port_table')), 'port_idx', port_index)
            settings = effective_port_settings(
                dict(device), dict(port), port_index, profiles, networks
            )
            profile = _unique_record(evidence.profiles, '_id', settings.profile_id)
            refs.update(_record_refs(evidence, 'profiles', profile))
            if settings.forward == 'all':
                decisions.append(True)
            elif settings.forward == 'disabled':
                decisions.append(False)
            elif settings.native_network_id == network_id:
                decisions.append(True)
            elif vlan in (settings.tagged_vlans or ()):
                decisions.append(True)
                refs.update(
                    reference
                    for tagged_id in profile.get('tagged_networkconf_ids', ())
                    for tagged in (_unique_record(evidence.networks, '_id', tagged_id),)
                    if tagged.get('vlan') == vlan
                    for reference in _record_refs(evidence, 'networks', tagged)
                )
            elif settings.tagged_vlans is not None and settings.native_network_id is not None:
                decisions.append(False)
                refs.update(
                    reference
                    for tagged_id in profile.get('tagged_networkconf_ids', ())
                    for reference in _record_refs(
                        evidence,
                        'networks',
                        _unique_record(evidence.networks, '_id', tagged_id),
                    )
                )
            else:
                decisions.append(None)
    complete = bool(decisions) and all(value is not None for value in decisions)
    return VlanPath(
        complete=complete,
        carried_vlans=(vlan,) if complete and all(decisions) else (),
    ), tuple(sorted(refs))


def from_audit_evidence(
    evidence: AuditEvidence,
    clients: ClientAssessment | None = None,
    policy: AuditPolicy | None = None,
) -> UpgradeInput:
    """Project actual controller records into immutable evaluator evidence.

    Only documented explicit fields are projected. Opaque capability bitmaps,
    SSID/model names and the old AP's negotiated link never prove capability.
    """
    policy = policy or AuditPolicy()
    snapshot = evidence.snapshots[-1] if evidence.snapshots else None
    records = _objects(snapshot.devices) if snapshot else ()
    devices = _device_index(records)
    target = devices.get(evidence.target.mac, {})
    now = snapshot.received_at if snapshot else None
    uplink = _object(target.get('uplink'))
    switch_mac = _mac(uplink.get('uplink_mac'))
    port_index = _integer(uplink.get('uplink_remote_port'))
    switch = devices.get(switch_mac or '', {})
    port = _unique_record(_objects(switch.get('port_table')), 'port_idx', port_index)
    capabilities = _integration_port(evidence, switch_mac, port_index)
    profiles = {str(row['_id']): row for row in evidence.profiles if row.get('_id') is not None}
    settings = effective_port_settings(
        dict(switch),
        dict(port),
        port_index,
        {key: dict(value) for key, value in profiles.items()},
        {},
    )
    poe_enabled = (
        False
        if settings.poe_mode == 'off'
        else True
        if settings.poe_mode in ('auto', 'passthrough', '24v')
        else _bool(port.get('poe_enable'))
    )
    freshness = evaluate_freshness(switch, now, policy) if now is not None else None
    target_freshness = evaluate_freshness(target, now, policy) if now is not None else None
    observed_at = freshness.observed_at if freshness and freshness.validity == 'Valid' else None
    identity_conflict = port_occupant_conflicts(
        port.get('connected_device_mac'), evidence.target.mac
    )
    switch_refs = tuple(
        item.id
        for item in evidence.evidence
        if item.subject.owner_mac == switch_mac
        and snapshot is not None
        and item.source_id == snapshot.source_id
    )
    maximum = _integer(capabilities.get('maxSpeedMbps'))
    capability_refs = _integration_port_refs(evidence, switch_mac, port_index, 'maxSpeedMbps')
    supply_refs = _integration_port_refs(evidence, switch_mac, port_index, 'supplyFamily')
    attachment = AttachmentInput(
        switch_mac=switch_mac,
        port=port_index,
        current_ap_attachment_confirmed=(
            True
            if target
            and switch
            and port
            and target_freshness
            and target_freshness.validity == 'Valid'
            and observed_at is not None
            and not identity_conflict
            else None
        ),
        identity_conflict=identity_conflict,
        supply_family=_text(capabilities.get('supplyFamily')) if supply_refs else None,
        poe_enabled=poe_enabled,
        per_port_limit=_power_amount(
            port.get('poe_max_power'), port.get('poe_max_power_boundary')
        ),
        local_port_max_mbps=maximum if maximum and maximum > 0 and capability_refs else None,
        port_table=FrozenJSON(port),
        profiles=FrozenJSON(profiles),
        port_overrides=tuple(FrozenJSON(row) for row in _objects(switch.get('port_overrides'))),
        observed_at=observed_at,
        evidence_refs=switch_refs,
        capability_evidence_refs=capability_refs,
        supply_family_evidence_refs=supply_refs,
    )
    power, power_observations = _observed_power(switch, port, attachment)
    edges: list[TopologyEdge] = []
    historical_edges: list[TopologyEdge] = []
    topology_edges: list[TopologyEdge] = []
    unknown_mesh = False
    for address, device in devices.items():
        parent = _object(device.get('uplink'))
        parent_mac = _mac(parent.get('uplink_mac'))
        device_fresh = (
            now is not None and evaluate_freshness(device, now, policy).validity == 'Valid'
        )
        if not device_fresh:
            if device.get('type') == 'uap':
                unknown_mesh = True
                if parent_mac and parent.get('type') == 'wireless':
                    historical_edges.append(
                        TopologyEdge(
                            child_mac=address,
                            parent_mac=parent_mac,
                            time=observation_time(device.get('last_seen')),
                        )
                    )
            continue
        if parent_mac:
            remote_port = _integer(parent.get('uplink_remote_port'))
            parent_port = _unique_record(
                _objects(devices.get(parent_mac, {}).get('port_table')), 'port_idx', remote_port
            )
            if port_occupant_conflicts(parent_port.get('connected_device_mac'), address):
                if device.get('type') == 'uap':
                    unknown_mesh = True
                continue
            capability = _integration_port(evidence, parent_mac, remote_port)
            maximum = _integer(capability.get('maxSpeedMbps'))
            capability_refs = _integration_port_refs(
                evidence, parent_mac, remote_port, 'maxSpeedMbps'
            )
            link_refs = tuple(
                reference.id
                for reference in evidence.evidence
                if reference.subject.owner_mac == address
                and snapshot is not None
                and reference.source_id == snapshot.source_id
            )
            topology_edges.append(
                TopologyEdge(
                    child_mac=address,
                    parent_mac=parent_mac,
                    medium='mesh' if parent.get('type') == 'wireless' else 'wired',
                    max_mbps=maximum if maximum and maximum > 0 and capability_refs else None,
                    evidence_refs=tuple(dict.fromkeys((*link_refs, *capability_refs))),
                )
            )
        if parent_mac and parent.get('type') == 'wireless':
            edges.append(
                TopologyEdge(
                    child_mac=address,
                    parent_mac=parent_mac,
                    peer_family=_text(parent.get('peer_family')),
                    evidence_refs=tuple(
                        item.id for item in evidence.evidence if item.subject.owner_mac == address
                    ),
                )
            )
        elif device.get('type') == 'uap' and not (
            parent.get('type') == 'wire' or _integer(parent.get('uplink_remote_port')) is not None
        ):
            unknown_mesh = True
    mesh = MeshInput(
        inventory_status='Unknown' if unknown_mesh or not snapshot else 'Complete',
        hop_limit=policy.max_topology_hops,
        current_edges=tuple(edges),
        historical_edges=tuple(historical_edges),
    )
    for client in evidence.clients:
        if (
            client.site != evidence.target.site
            or client.active is not True
            or not fresh(client.observed_at, now, policy)
        ):
            continue
        client_mac = _mac(client.mac)
        if client_mac is None:
            continue
        parent_mac = (
            _mac(client.raw.get('sw_mac')) if client.wired is True else _mac(client.ap_mac)
        )
        if parent_mac is not None:
            topology_edges.append(
                TopologyEdge(
                    child_mac=client_mac,
                    parent_mac=parent_mac,
                    medium='wired' if client.wired is True else 'unknown',
                    evidence_refs=client.evidence_refs,
                )
            )
    graph = TopologyGraph(tuple(topology_edges), policy.max_topology_hops)
    health = _objects(evidence.records.get('health'))
    www = _unique_record(health, 'subsystem', 'www')
    wan = WanInput(
        run_time=observation_time(www.get('speedtest_lastrun')),
        status=_text(www.get('speedtest_status')),
        down_mbps=_number(www.get('xput_down')),
        up_mbps=_number(www.get('xput_up')),
        evidence_refs=_source_refs(evidence, ('health',)),
    )
    intent = evidence.request.installation
    replacement_mac = intent.replacement_mac if intent else None
    replacement = devices.get(replacement_mac or '', {})
    replacement_fresh = (
        now is not None and evaluate_freshness(replacement, now, policy).validity == 'Valid'
    )
    caller_firmware = intent.candidate_firmware if intent else None
    firmware = caller_firmware or (
        _text(replacement.get('version')) if replacement_fresh else None
    )
    source = 'caller' if caller_firmware else 'observed' if firmware else 'unknown'
    target_refs = tuple(
        item.id
        for item in evidence.evidence
        if item.subject.owner_mac == evidence.target.mac
        and snapshot is not None
        and item.source_id == snapshot.source_id
    )
    return UpgradeInput(
        site=evidence.target.site,
        current_ap_mac=evidence.target.mac,
        current_model=_text(target.get('model')) or evidence.target.model,
        candidate_model=evidence.request.compare_model,
        replacement_ap_mac=replacement_mac,
        replacement_observed=replacement_fresh,
        candidate_firmware=firmware,
        firmware_source=source,
        network_version=_text(evidence.controller.get('network_version')),
        region=_text(evidence.controller.get('region'))
        or _text(evidence.controller.get('country_code')),
        now=now,
        attachment=attachment,
        power=power,
        power_observations=power_observations,
        mesh=mesh,
        wan=wan,
        wlans=_observed_wlans(evidence, attachment, devices, graph, policy),
        topology_edges=tuple(topology_edges),
        topology_roots=tuple(
            address
            for address, device in devices.items()
            if device.get('type') in ('ugw', 'udm', 'udmpro', 'uxg')
            and now is not None
            and evaluate_freshness(device, now, policy).validity == 'Valid'
        ),
        lan_destination=intent.lan_destination if intent else None,
        price_quote=evidence.request.price_quote,
        budget=evidence.request.budget,
        clients=clients or ClientAssessment(),
        installation=intent,
        current_health=FrozenJSON(
            {
                'state': target.get('state'),
                'last_seen': target.get('last_seen'),
            }
        ),
        evidence_refs=target_refs,
    )
