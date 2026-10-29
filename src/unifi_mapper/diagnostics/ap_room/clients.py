"""Exact identity joins for demonstrated client capability and target visits."""

from datetime import datetime
from typing import Literal
from unifi_mapper.diagnostics.ap_room.evidence import (
    AssociationObservation,
    ClientObservation,
    FrozenJSON,
    SourceStatus,
    Subject,
)
from unifi_mapper.diagnostics.ap_room.report import ClientAssessment, Requirement
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, normalized_mac, utc_datetime
from unifi_mapper.diagnostics.ap_room.sampling import normalize_band


class ClientEvidenceAnalyzer:
    """Join independently timed observations without inferring physical occupancy."""

    def __init__(self, policy: AuditPolicy | None = None) -> None:
        """Use the audit's explicit limits for current observation freshness."""
        self.policy = policy or AuditPolicy()

    def analyze(
        self,
        clients: tuple[ClientObservation, ...],
        associations: tuple[AssociationObservation, ...],
        *,
        site: str,
        target_mac: str,
        since: datetime,
        until: datetime,
        include_clients: tuple[str, ...] = (),
        history_status: SourceStatus = 'Unknown',
        clients_status: SourceStatus = 'Complete',
        as_of: datetime | None = None,
    ) -> ClientAssessment:
        """Keep current, historical and caller-asserted client populations separate."""
        target_mac = normalized_mac(target_mac)
        since, until = utc_datetime(since), utc_datetime(until)
        as_of = utc_datetime(as_of) if as_of is not None else until
        if since > until:
            raise ValueError('history start must not follow its end')
        candidates = tuple(
            item
            for item in associations
            if item.site == site and since <= item.observed_at <= until
        )
        history = tuple(
            item.model_copy(
                update={
                    'client_mac': normalized_mac(item.client_mac),
                    'ap_mac': normalized_mac(item.ap_mac),
                }
            )
            for item in candidates
            if _valid_mac(item.client_mac) and _valid_mac(item.ap_mac)
        )
        invalid_history = len(history) < len(candidates)
        live_candidates = [item for item in clients if item.site == site]
        live = [
            item.model_copy(
                update={
                    'mac': normalized_mac(item.mac),
                    'ap_mac': normalized_mac(item.ap_mac) if item.ap_mac else None,
                }
            )
            for item in live_candidates
            if _valid_mac(item.mac) and (item.ap_mac is None or _valid_mac(item.ap_mac))
        ]
        invalid_clients = len(live) < len(live_candidates)
        if invalid_history:
            history_status = 'Partial' if history else 'Unknown'
        if invalid_clients:
            clients_status = 'Partial' if live else 'Unknown'
        visitors = {
            normalized_mac(item.client_mac)
            for item in history
            if normalized_mac(item.ap_mac) == target_mac
        }
        history_clients = [
            ClientObservation(
                site=item.site,
                mac=item.client_mac,
                ap_mac=item.ap_mac,
                band=item.band,
                protocol=item.protocol,
                wired=False,
                observed_at=item.observed_at,
                source_id=item.source_id,
                evidence_refs=item.evidence_refs,
            )
            for item in history
        ]
        known = live + history_clients
        known.sort(
            key=lambda item: (
                item.mac,
                item.observed_at.isoformat() if item.observed_at else '',
                item.source_id,
                item.ap_mac or '',
                item.band or '',
                item.protocol or '',
            )
        )
        reliable = [
            item
            for item in known
            if _timing(item, as_of, self.policy)[0] in ('Current', 'Historical')
        ]
        time_reasons = tuple(
            sorted(
                {
                    {
                        'Unknown': 'client_observation_missing',
                        'Future': 'client_observation_future',
                        'Historical': 'client_observation_stale',
                    }[timing]
                    for item in live
                    if (timing := _timing(item, as_of, self.policy)[0]) != 'Current'
                }
            )
        )
        six_ghz = {
            normalized_mac(item.mac)
            for item in reliable
            if item.wired is not True and normalize_band(item.band) == '6GHz'
        }
        wifi7 = {
            normalized_mac(item.mac)
            for item in reliable
            if item.wired is not True and normalize_protocol(item.protocol) == 'be'
        }
        current = {
            normalized_mac(item.mac)
            for item in live
            if item.ap_mac is not None
            and normalized_mac(item.ap_mac) == target_mac
            and item.active is True
            and item.wired is False
            and _timing(item, as_of, self.policy)[0] == 'Current'
        }
        population = visitors | current | set(map(normalized_mac, include_clients))
        requirements: list[Requirement] = []
        records: list[FrozenJSON] = []
        all_refs: set[str] = set()
        for mac in sorted(population):
            observations = [row for row in known if normalized_mac(row.mac) == mac]
            proof = [row for row in reliable if normalized_mac(row.mac) == mac]
            visits = [
                row for row in history_clients if row.mac == mac and row.ap_mac == target_mac
            ]
            latest = _latest(observations)
            latest_reliable = _latest(proof)
            context = latest_reliable or latest
            visit_proof = _latest(visits)
            six_proof = _latest(
                [
                    row
                    for row in proof
                    if row.wired is not True and normalize_band(row.band) == '6GHz'
                ]
            )
            mlo_proof = _latest(
                [row for row in proof if row.mlo is True and row.wired is not True]
            )
            wifi7_proof = _latest(
                [
                    row
                    for row in proof
                    if row.wired is not True and normalize_protocol(row.protocol) == 'be'
                ]
            )
            current_proof = _latest(
                [
                    row
                    for row in live
                    if row.mac == mac
                    and row.ap_mac == target_mac
                    and row.active is True
                    and row.wired is False
                    and _timing(row, as_of, self.policy)[0] == 'Current'
                ]
            )
            channel_proof = _latest(
                [
                    row
                    for row in observations
                    if normalize_band(row.band) is None and row.raw.get('channel') is not None
                ]
            )
            # Eight independent semantic purposes bound detail without losing a
            # late supporting observation among thousands of unrelated visits.
            selected: list[ClientObservation] = []
            for row in (
                visit_proof,
                six_proof,
                mlo_proof,
                wifi7_proof,
                current_proof,
                latest,
                latest_reliable,
                channel_proof,
            ):
                if row is not None and row not in selected:
                    selected.append(row)
            selected.sort(key=_observation_order)
            refs = tuple(sorted({ref for row in selected for ref in _representative_ref(row)}))
            all_refs.update(refs)
            six_reason = (
                'EXACT_ADDRESS_EXPLICIT_BAND'
                if mac in six_ghz
                else 'CHANNEL_ONLY_BAND_EVIDENCE'
                if channel_proof is not None
                else 'NO_EXACT_ADDRESS_SIX_GHZ_EVIDENCE'
            )
            mlo = mlo_proof is not None
            subject = Subject(kind='client', owner_mac=mac, site=site)
            atoms: tuple[tuple[str, Literal['Met', 'Unknown'], str, tuple[str, ...]], ...] = (
                (
                    'target_visit',
                    'Met' if visits else 'Unknown',
                    'EXPLICIT_TARGET_ASSOCIATION' if visits else 'NO_EXPLICIT_TARGET_ASSOCIATION',
                    _representative_ref(visit_proof or context),
                ),
                (
                    'six_ghz_demonstrated',
                    'Met' if mac in six_ghz else 'Unknown',
                    six_reason,
                    _representative_ref(six_proof or channel_proof or context),
                ),
                (
                    'mlo_demonstrated',
                    'Met' if mlo else 'Unknown',
                    'EXPLICIT_MLO_EVIDENCE' if mlo else 'PROTOCOL_IS_NOT_MLO_EVIDENCE',
                    _representative_ref(mlo_proof or wifi7_proof or context),
                ),
            )
            for key, status, reason, claim_refs in atoms:
                requirements.append(
                    Requirement(
                        feature='client_evidence',
                        key=f'client.{mac}.{key}',
                        subject=subject,
                        status=status,
                        reason=reason,
                        evidence_refs=claim_refs,
                    )
                )
            records.append(
                FrozenJSON(
                    {
                        'site': site,
                        'mac': mac,
                        'band_ghz': _band_number(normalize_band(proof[-1].band))
                        if proof
                        else None,
                        'observations': tuple(
                            {
                                'observed_at': row.observed_at.isoformat()
                                if row.observed_at
                                else None,
                                'band': normalize_band(row.band),
                                'protocol': normalize_protocol(row.protocol),
                                'source_id': row.source_id,
                                'ap_mac': row.ap_mac,
                                'wired': row.wired,
                                'active': row.active,
                                'freshness': _timing(row, as_of, self.policy)[0],
                                'age_seconds': _timing(row, as_of, self.policy)[1],
                                'evidence_refs': _representative_ref(row),
                            }
                            for row in selected
                        ),
                        'observation_count': len(observations),
                        'observations_omitted': len(observations) - len(selected),
                        'evidence_refs': refs,
                    }
                )
            )
        history_usable = bool(history) or history_status == 'Complete'
        useful = bool(known or population) or 'Complete' in (history_status, clients_status)
        observed = bool(reliable) or 'Complete' in (history_status, clients_status)
        return ClientAssessment(
            status=(
                'Complete'
                if history_status == clients_status == 'Complete' and not time_reasons
                else 'Partial'
                if useful
                else 'Unknown'
            ),
            reasons=(('history_incomplete',) if history_status != 'Complete' else ())
            + (('client_observations_incomplete',) if clients_status != 'Complete' else ())
            + (('invalid_client_identity',) if invalid_clients else ())
            + (('invalid_association_identity',) if invalid_history else ())
            + time_reasons
            + ('associations_do_not_measure_room_occupancy', 'sources_are_not_atomic'),
            current_on_target=tuple(sorted(current)),
            recent_visitors=tuple(sorted(visitors)),
            caller_included=tuple(sorted(set(map(normalized_mac, include_clients)))),
            demonstrated_recent_visitor_count=len(visitors & six_ghz) if history_usable else None,
            unknown_recent_visitor_count=len(visitors - six_ghz) if history_usable else None,
            count_is_lower_bound=history_status != 'Complete',
            wifi7_demonstrated_addresses=tuple(sorted(wifi7 & population)),
            six_ghz_opportunity=(
                'ObservedOpportunity'
                if population & six_ghz
                else 'NoObservedOpportunity'
                if observed
                else 'Unknown'
            ),
            requirements=tuple(requirements),
            records=tuple(records),
            evidence_refs=tuple(sorted(all_refs)),
        )


def _observation_order(observation: ClientObservation) -> tuple[str, ...]:
    return (
        observation.observed_at.isoformat() if observation.observed_at else '',
        observation.source_id,
        observation.ap_mac or '',
        observation.band or '',
        observation.protocol or '',
        str(observation.mlo),
        *sorted(observation.evidence_refs),
    )


def _latest(observations: list[ClientObservation]) -> ClientObservation | None:
    return max(observations, key=_observation_order, default=None)


def _representative_ref(observation: ClientObservation | None) -> tuple[str, ...]:
    if observation is None or not observation.evidence_refs:
        return ()
    # All attached references describe this already-selected observation.
    # Prefer its declared source; extra corroborating sources are optional.
    return (
        min(
            observation.evidence_refs,
            key=lambda ref: (not ref.startswith(f'{observation.source_id}:'), ref),
        ),
    )


def _timing(
    observation: ClientObservation, as_of: datetime, policy: AuditPolicy
) -> tuple[Literal['Unknown', 'Future', 'Historical', 'Current'], float | None]:
    if observation.observed_at is None:
        return 'Unknown', None
    age = (as_of - observation.observed_at).total_seconds()
    if age < -policy.future_skew_seconds:
        return 'Future', age
    if age > policy.freshness_seconds:
        return 'Historical', age
    return 'Current', age


def _band_number(value: str | None) -> float | int | None:
    return {'2.4GHz': 2.4, '5GHz': 5, '6GHz': 6}.get(value or '')


def _valid_mac(value: str) -> bool:
    try:
        normalized_mac(value)
    except ValueError:
        return False
    return True


def normalize_protocol(value: object) -> str | None:
    """Normalize explicit Wi-Fi generations without inferring band or active MLO."""
    if not isinstance(value, str):
        return None
    label = value.lower().replace(' ', '').replace('-', '')
    return {
        'be': 'be',
        '802.11be': 'be',
        'wifi7': 'be',
        'ax': 'ax',
        '802.11ax': 'ax',
        'wifi6': 'ax',
        'wifi6e': 'ax',
        'ac': 'ac',
        '802.11ac': 'ac',
        'wifi5': 'ac',
        'n': 'n',
        '802.11n': 'n',
        'wifi4': 'n',
        'a': 'a',
        '802.11a': 'a',
        'b': 'b',
        '802.11b': 'b',
        'g': 'g',
        '802.11g': 'g',
    }.get(label)
