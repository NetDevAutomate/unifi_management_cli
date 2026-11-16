"""Independent interval arithmetic over the collector's one accepted pair."""

from collections.abc import Mapping
from decimal import Decimal, localcontext
from math import isfinite
from typing import Any
from unifi_mapper.diagnostics.ap_room.evidence import ChangeObservation, DeviceSnapshot, Subject
from unifi_mapper.diagnostics.ap_room.freshness import evaluate_freshness, observation_time
from unifi_mapper.diagnostics.ap_room.report import Measurement, SamplingAssessment
from unifi_mapper.diagnostics.ap_room.request import AuditPolicy, normalized_mac


class SampleEvaluator:
    """Derive metrics without performing reads or scheduling a second capture."""

    def __init__(self, policy: AuditPolicy | None = None) -> None:
        """Keep the explicit central freshness policy."""
        self.policy = policy or AuditPolicy()

    def evaluate(
        self,
        baseline: DeviceSnapshot,
        followup: DeviceSnapshot | None,
        target_mac: str,
        *,
        changes: tuple[ChangeObservation, ...] = (),
        missing_reason: str = 'source_timeout',
    ) -> SamplingAssessment:
        """Evaluate the same immutable pair for AP and attachment owners."""
        target_mac = normalized_mac(target_mac)
        if followup is None:
            return SamplingAssessment(
                status='Unknown', snapshot_ids=(baseline.id,), reasons=(missing_reason,)
            )
        if baseline.site != followup.site:
            return SamplingAssessment(
                status='Unknown',
                snapshot_ids=(baseline.id, followup.id),
                reasons=('owner_identity_changed',),
            )
        before, old_duplicates = _device_index(baseline)
        after, new_duplicates = _device_index(followup)
        duplicates = old_duplicates | new_duplicates
        owner = before.get(target_mac, {})
        newer_owner = after.get(target_mac, {})
        metrics: list[Measurement] = []
        elapsed, owner_reason = _owner_interval(
            owner, newer_owner, baseline, followup, self.policy
        )
        if target_mac in duplicates:
            elapsed, owner_reason = None, 'duplicate_identity'
        vap_before = _vap_index(owner)
        vap_after = _vap_index(newer_owner)
        section_gaps = () if vap_before or vap_after else ('vap_observation_missing',)
        for key in sorted(vap_before.keys() | vap_after.keys()):
            old_rows, new_rows = vap_before.get(key, ()), vap_after.get(key, ())
            old_row = old_rows[0] if old_rows else None
            new_row = new_rows[0] if new_rows else None
            row = old_row if old_row is not None else new_row
            assert row is not None
            reason = owner_reason
            if len(old_rows) > 1 or len(new_rows) > 1:
                reason = reason or 'duplicate_identity'
            elif not all(key):
                reason = reason or 'vap_identity_missing'
            elif old_row is None:
                reason = reason or 'vap_baseline_missing'
            elif new_row is None:
                reason = reason or 'vap_disappeared'
            elif any(
                row.get(field) is None
                for row in (old_row, new_row)
                for field in ('channel', 'channel_width_mhz')
            ):
                reason = reason or 'radio_configuration_missing'
            elif any(
                old_row.get(key) != new_row.get(key) for key in ('channel', 'channel_width_mhz')
            ):
                reason = reason or 'radio_configuration_changed'
            subject = Subject(
                kind='vap',
                site=baseline.site,
                owner_mac=target_mac,
                bssid=key[2] or None,
                band=key[1] or None,
                id=key[3] or None,
            )
            affected = _relevant_change(changes, subject, key[0], baseline, followup)
            if affected:
                reason = reason or 'radio_configuration_changed'
            refs = _owner_refs(target_mac, baseline, followup, before, after)
            refs += _change_proof(affected)
            metrics.extend(
                _vap_metrics(
                    old_row or {},
                    new_row or {},
                    subject,
                    elapsed,
                    tuple(dict.fromkeys(refs)),
                    reason,
                )
            )
        uplink = owner.get('uplink', {})
        uplink = uplink if isinstance(uplink, Mapping) else {}
        switch_mac = _mac(uplink.get('uplink_mac'))
        if switch_mac in before:
            switch = before[switch_mac]
            newer = after.get(switch_mac, {})
            elapsed, owner_reason = _owner_interval(switch, newer, baseline, followup, self.policy)
            if switch_mac in duplicates:
                elapsed, owner_reason = None, 'duplicate_identity'
            port_index = parse_counter(uplink.get('uplink_remote_port'))
            old_ports, old_port_duplicates = _port_index(switch)
            new_ports, new_port_duplicates = _port_index(newer)
            if port_index is not None:
                old_port, new_port = old_ports.get(port_index, {}), new_ports.get(port_index, {})
                reason = owner_reason
                if port_index in old_port_duplicates | new_port_duplicates:
                    reason = reason or 'duplicate_identity'
                elif not old_port or not new_port:
                    reason = reason or 'port_observation_missing'
                attachment_refs: tuple[str, ...] = ()
                for ap, port, snapshot, conflicts in (
                    (owner, old_port, baseline, old_duplicates),
                    (newer_owner, new_port, followup, new_duplicates),
                ):
                    attachment_reason, proof_refs = _attachment_proof(
                        ap,
                        port,
                        snapshot,
                        switch_mac,
                        port_index,
                        target_mac,
                        self.policy,
                        target_mac in conflicts,
                    )
                    reason = reason or attachment_reason
                    attachment_refs += proof_refs
                subject = Subject(
                    kind='switch_port',
                    site=baseline.site,
                    owner_mac=switch_mac,
                    port_index=port_index,
                )
                affected = _relevant_change(changes, subject, None, baseline, followup)
                if affected:
                    reason = reason or 'port_configuration_changed'
                refs = _owner_refs(switch_mac, baseline, followup, before, after)
                refs += attachment_refs
                refs += _change_proof(affected)
                metrics.extend(
                    _counter_metrics(
                        old_port,
                        new_port,
                        subject,
                        elapsed,
                        tuple(dict.fromkeys(refs)),
                        ('rx_errors', 'rx_bytes', 'tx_bytes'),
                        reason,
                    )
                )
        if vap_before or vap_after:
            metrics.append(_aggregate_retries(metrics, target_mac, baseline.site))
        unknown = bool(section_gaps) or any(
            metric.validity == 'Unknown' and metric.reason != 'no_traffic' for metric in metrics
        )
        any_valid = any(metric.validity == 'Valid' for metric in metrics)
        return SamplingAssessment(
            status='Unknown' if not any_valid else 'Partial' if unknown else 'Complete',
            reasons=tuple(
                sorted(
                    set(section_gaps)
                    | {
                        metric.reason
                        for metric in metrics
                        if metric.validity == 'Unknown' and metric.reason
                    }
                )
            ),
            snapshot_ids=(baseline.id, followup.id),
            metrics=tuple(metrics),
            partial_coverage=unknown,
        )


def _attachment_proof(
    ap: Mapping[str, Any],
    port: Mapping[str, Any],
    snapshot: DeviceSnapshot,
    switch_mac: str,
    port_index: int,
    target_mac: str,
    policy: AuditPolicy,
    ap_conflicted: bool,
) -> tuple[str | None, tuple[str, ...]]:
    occupant = _mac(port.get('connected_device_mac'))
    if occupant is not None and occupant != target_mac:
        return 'attachment_changed', ()
    if port.get('connected_device_mac') is not None and occupant is None:
        return 'attachment_observation_missing', ()
    current_ap = (
        bool(ap)
        and not ap_conflicted
        and evaluate_freshness(ap, snapshot.received_at, policy).validity == 'Valid'
    )
    uplink = ap.get('uplink') if current_ap else None
    if isinstance(uplink, Mapping):
        peer = _mac(uplink.get('uplink_mac'))
        peer_port = parse_counter(uplink.get('uplink_remote_port'))
        if (peer is not None and peer != switch_mac) or (
            peer_port is not None and peer_port != port_index
        ):
            return 'attachment_changed', ()
        if peer == switch_mac and peer_port == port_index:
            # The switch snapshots already carry a matching port occupant.
            # Cite AP snapshots only when their uplink supplies the proof.
            return None, () if occupant == target_mac else (f'{snapshot.id}:{target_mac}',)
    if occupant == target_mac:
        return None, ()
    return 'attachment_observation_missing', ()


def _vap_metrics(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    subject: Subject,
    elapsed: float | None,
    refs: tuple[str, ...],
    reason: str | None,
) -> list[Measurement]:
    counters = ('tx_packets', 'tx_retries') + tuple(
        counter
        for counter in ('rx_bytes', 'tx_bytes', 'rx_packets', 'rx_errors', 'tx_errors')
        if counter in before or counter in after
    )
    metrics = _counter_metrics(before, after, subject, elapsed, refs, counters, reason)
    packets, packet_reason = _counter_delta(before, after, 'tx_packets')
    retries, retry_reason = _counter_delta(before, after, 'tx_retries')
    ratio_reason = reason or packet_reason or retry_reason
    if ratio_reason is None and packets == 0 and retries and retries > 0:
        ratio_reason = 'inconsistent_counters'
    quiet = packets == 0 and retries == 0 and ratio_reason is None
    ratio = (
        _safe_ratio(100 * retries, packets)
        if not ratio_reason and retries is not None and packets
        else None
    )
    if not ratio_reason and packets and ratio is None:
        ratio_reason = 'nonfinite_derivation'
    metrics.append(
        Measurement(
            name='retry_attempt_ratio_percent',
            subject=subject,
            value=ratio,
            unit='percent',
            validity='Valid' if ratio is not None else 'Unknown',
            reason=ratio_reason or ('no_traffic' if quiet else 'fresh_continuous_counters'),
            elapsed_seconds=None if ratio_reason else elapsed,
            evidence_refs=refs,
        )
    )
    return metrics


def _owner_refs(
    mac: str,
    baseline: DeviceSnapshot,
    followup: DeviceSnapshot,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> tuple[str, ...]:
    return tuple(
        f'{snapshot.id}:{mac}'
        for snapshot, records in ((baseline, before), (followup, after))
        if mac in records
    )


def _device_index(
    snapshot: DeviceSnapshot,
) -> tuple[dict[str, Mapping[str, Any]], set[str]]:
    rows: dict[str, Mapping[str, Any]] = {}
    duplicates: set[str] = set()
    for row in snapshot.devices:
        mac = _mac(row.get('mac'))
        if mac is not None:
            if mac in rows and rows[mac] != row:
                duplicates.add(mac)
            rows.setdefault(mac, row)
    return rows, duplicates


def _port_index(
    owner: Mapping[str, Any],
) -> tuple[dict[int, Mapping[str, Any]], set[int]]:
    rows: dict[int, Mapping[str, Any]] = {}
    duplicates: set[int] = set()
    table = owner.get('port_table', ())
    if isinstance(table, (list, tuple)):
        for row in table:
            if (
                isinstance(row, Mapping)
                and (index := parse_counter(row.get('port_idx'))) is not None
            ):
                if index in rows:
                    duplicates.add(index)
                rows.setdefault(index, row)
    return rows, duplicates


def _aggregate_retries(metrics: list[Measurement], target_mac: str, site: str) -> Measurement:
    groups: dict[Subject, dict[str, Measurement]] = {}
    for metric in metrics:
        if metric.subject.kind == 'vap':
            groups.setdefault(metric.subject, {})[metric.name] = metric
    compatible = [
        values
        for values in groups.values()
        if values['retry_attempt_ratio_percent'].validity == 'Valid'
        or values['retry_attempt_ratio_percent'].reason == 'no_traffic'
    ]
    intervals = {values['delta_tx_packets'].elapsed_seconds for values in compatible}
    refs = tuple(
        sorted(
            {ref for values in compatible for row in values.values() for ref in row.evidence_refs}
        )
    )
    reason = None
    if not compatible:
        reason = 'no_valid_intervals'
    elif len(intervals) != 1:
        reason = 'incompatible_owner_intervals'
    packets = sum(int(values['delta_tx_packets'].value or 0) for values in compatible)
    retries = sum(int(values['delta_tx_retries'].value or 0) for values in compatible)
    ratio = _safe_ratio(100 * retries, packets) if packets and reason is None else None
    if reason is None and packets and ratio is None:
        reason = 'nonfinite_derivation'
    return Measurement(
        name='aggregate_retry_attempt_ratio_percent',
        subject=Subject(kind='ap', owner_mac=target_mac, site=site),
        value=ratio,
        unit='percent',
        validity='Valid' if ratio is not None else 'Unknown',
        reason=reason or ('no_traffic' if not packets else 'weighted_compatible_intervals'),
        elapsed_seconds=next(iter(intervals)) if len(intervals) == 1 and not reason else None,
        evidence_refs=refs,
    )


def normalize_band(value: object) -> str | None:
    """Use only an explicit band label; channels and PHY protocols are not bands."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    label = str(value).lower().replace(' ', '')
    return {
        '2': '2.4GHz',
        '2.0': '2.4GHz',
        '2.4': '2.4GHz',
        '2g': '2.4GHz',
        'ng': '2.4GHz',
        '2ghz': '2.4GHz',
        '2.4ghz': '2.4GHz',
        '5': '5GHz',
        '5.0': '5GHz',
        '5g': '5GHz',
        'na': '5GHz',
        '5ghz': '5GHz',
        '6': '6GHz',
        '6.0': '6GHz',
        '6g': '6GHz',
        '6e': '6GHz',
        '6ghz': '6GHz',
    }.get(label)


def _mac(value: object) -> str | None:
    try:
        return normalized_mac(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _vap_index(
    owner: Mapping[str, Any],
) -> dict[tuple[str, str, str, str], tuple[Mapping[str, Any], ...]]:
    result: dict[tuple[str, str, str, str], tuple[Mapping[str, Any], ...]] = {}
    table = owner.get('vap_table', ())
    if not isinstance(table, (tuple, list)):
        return result
    radios = owner.get('radio_table', ())
    for row in table:
        if not isinstance(row, Mapping):
            continue
        radio = row.get('radio')
        radio = radio.lower() if isinstance(radio, str) else ''
        band = normalize_band(row.get('band')) or normalize_band(radio)
        wlan = row.get('wlanconf_id', row.get('wlan_id'))
        key = (radio, band or '', _mac(row.get('bssid')) or '', str(wlan) if wlan else '')
        config = (
            [
                item
                for item in radios
                if isinstance(item, Mapping) and _radio_name(item.get('radio')) == radio
            ]
            if isinstance(radios, (tuple, list))
            else []
        )
        radio_row = config[0] if len(config) == 1 else {}
        normalized = dict(row)
        normalized['channel'] = parse_counter(row.get('channel', radio_row.get('channel')))
        normalized['channel_width_mhz'] = parse_counter(
            row.get('channel_width_mhz', row.get('ht', radio_row.get('ht')))
        )
        result[key] = (*result.get(key, ()), normalized)
    return result


def _relevant_change(
    changes: tuple[ChangeObservation, ...],
    subject: Subject,
    radio: str | None,
    baseline: DeviceSnapshot,
    followup: DeviceSnapshot,
) -> ChangeObservation | None:
    owner_times = []
    for snapshot in (baseline, followup):
        owner = next(
            (row for row in snapshot.devices if _mac(row.get('mac')) == subject.owner_mac), {}
        )
        owner_times.append(observation_time(owner.get('last_seen')) or snapshot.received_at)
    matches = (
        change
        for change in changes
        if change.site == subject.site
        and _mac(change.owner_mac) == subject.owner_mac
        and owner_times[0] < change.observed_at <= owner_times[1]
        and (change.radio is None or _radio_name(change.radio) == _radio_name(radio))
        and (change.band is None or normalize_band(change.band) == subject.band)
        and (change.bssid is None or _mac(change.bssid) == subject.bssid)
        and (change.port_index is None or change.port_index == subject.port_index)
    )
    # One scoped interval witness proves invalidation. Keep the latest one;
    # source identity breaks equal-time ties independently of incoming order.
    return max(
        matches,
        key=lambda change: (
            change.observed_at,
            change.source_id,
            change.kind,
            _radio_name(change.radio),
            normalize_band(change.band) or '',
            _mac(change.bssid) or '',
            -1 if change.port_index is None else change.port_index,
            tuple(sorted(change.evidence_refs)),
        ),
        default=None,
    )


def _change_proof(change: ChangeObservation | None) -> tuple[str, ...]:
    if change is None or not change.evidence_refs:
        return ()
    return (
        min(
            change.evidence_refs,
            key=lambda ref: (not ref.startswith(f'{change.source_id}:'), ref),
        ),
    )


def _radio_name(value: object) -> str:
    return value.lower() if isinstance(value, str) else ''


def _counter_metrics(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    subject: Subject,
    elapsed: float | None,
    refs: tuple[str, ...],
    counters: tuple[str, ...],
    interval_reason: str | None = None,
) -> list[Measurement]:
    metrics = []
    for counter in counters:
        delta, reason = _counter_delta(before, after, counter)
        reason = interval_reason or reason
        if interval_reason:
            delta = None
        common = {
            'subject': subject,
            'validity': 'Unknown' if reason else 'Valid',
            'reason': reason or 'fresh_continuous_counters',
            'elapsed_seconds': None if reason else elapsed,
            'evidence_refs': refs,
        }
        unit = 'bytes' if counter.endswith('_bytes') else 'count'
        metrics.append(Measurement(name=f'delta_{counter}', value=delta, unit=unit, **common))
        rate = _safe_ratio(delta, elapsed) if delta is not None and elapsed else None
        rate_common = dict(common)
        if rate is None and delta is not None and elapsed:
            rate_common.update(
                validity='Unknown', reason='nonfinite_derivation', elapsed_seconds=None
            )
        metrics.append(
            Measurement(
                name=f'{counter}_per_second',
                value=rate,
                unit=f'{unit}/s',
                **rate_common,
            )
        )
        if counter.endswith('_bytes'):
            bit_rate = _safe_ratio(delta * 8, elapsed) if delta is not None and elapsed else None
            bit_common = dict(common)
            if bit_rate is None and delta is not None and elapsed:
                bit_common.update(
                    validity='Unknown', reason='nonfinite_derivation', elapsed_seconds=None
                )
            metrics.append(
                Measurement(
                    name=f'{counter[:-6]}_bits_per_second',
                    value=bit_rate,
                    unit='bit/s',
                    **bit_common,
                )
            )
    return metrics


def _safe_ratio(numerator: int, denominator: int | float) -> float | None:
    try:
        # Divide before converting: a huge integral numerator can still yield a
        # finite rate. The local context avoids changing caller decimal policy.
        with localcontext() as context:
            context.prec = 50
            result = float(Decimal(numerator) / Decimal(str(denominator)))
    except ArithmeticError:
        return None
    return result if isfinite(result) else None


def _owner_interval(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    baseline: DeviceSnapshot,
    followup: DeviceSnapshot,
    policy: AuditPolicy,
) -> tuple[float | None, str | None]:
    if not before or not after:
        return None, 'owner_observation_missing'
    old_uptime, new_uptime = (
        parse_counter(before.get('uptime')),
        parse_counter(after.get('uptime')),
    )
    if old_uptime is not None and new_uptime is not None and new_uptime < old_uptime:
        return None, 'owner_reboot'
    for key in ('boot_id', 'boot_time'):
        if before.get(key) is not None and after.get(key) is not None:
            if before[key] != after[key]:
                return None, 'owner_reboot'
    old = evaluate_freshness(before, baseline.received_at, policy)
    new = evaluate_freshness(after, followup.received_at, policy)
    if old.validity == 'Unknown' or new.validity == 'Unknown':
        return None, old.reason if old.validity == 'Unknown' else new.reason
    assert old.observed_at is not None and new.observed_at is not None
    elapsed = (new.observed_at - old.observed_at).total_seconds()
    if elapsed <= 0:
        return None, 'owner_observation_not_advancing'
    return elapsed, None


def parse_counter(value: object) -> int | None:
    """Parse exact integral counters, never round a decimal string through a float."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            return None
    if isinstance(value, float) and isfinite(value) and 0 <= value <= 2**53:
        return int(value) if value.is_integer() else None
    if isinstance(value, Decimal) and value.is_finite() and value >= 0:
        return int(value) if value == value.to_integral_value() else None
    return None


def _counter_delta(
    before: Mapping[str, Any], after: Mapping[str, Any], counter: str
) -> tuple[int | None, str | None]:
    if before.get(counter) is None or after.get(counter) is None:
        return None, 'required_counter_missing'
    old, new = parse_counter(before[counter]), parse_counter(after[counter])
    if old is None or new is None:
        return None, 'invalid_counter'
    if new < old:
        return None, 'counter_regression'
    return new - old, None
