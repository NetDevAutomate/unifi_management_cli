"""Construct typed client facts directly from the planning inputs."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from unifi_mapper.diagnostics.ap_room.evidence import AssociationObservation, ClientObservation
from unifi_mapper.diagnostics.ap_room.request import normalized_mac


def client_case(case_id):
    path = Path(__file__).parents[3] / 'docs/superpowers/plans/ap-room-audit/upgrade-cases.json'
    return next(case for case in json.loads(path.read_text())['cases'] if case['id'] == case_id)


def client_input(case_id):
    data = client_case(case_id)['input']
    end = datetime.fromisoformat(data['time'].replace('Z', '+00:00'))
    clients = tuple(
        ClientObservation(
            site=row['site'],
            mac=row['mac'],
            name=row.get('hostname'),
            ap_mac=row.get('ap_mac'),
            band=str(row['band_ghz']) if row.get('band_ghz') is not None else None,
            protocol=row.get('radio_proto'),
            observed_at=datetime.fromisoformat(row['time'].replace('Z', '+00:00')),
            raw=row,
            evidence_refs=(f'clients:{normalized_mac(row["mac"])}',),
        )
        for row in data['clients']
    )
    associations = tuple(
        AssociationObservation(
            site=row['site'],
            client_mac=row['client_mac'],
            ap_mac=row['ap_mac'],
            observed_at=datetime.fromisoformat(row['time'].replace('Z', '+00:00')),
            event_kind='connected',
            evidence_refs=(f'history:{index}',),
        )
        for index, row in enumerate(data['history']['associations'])
    )
    return {
        'clients': clients,
        'associations': associations,
        'site': data['request']['site'],
        'target_mac': data['request']['current_ap_mac'],
        'since': end - timedelta(hours=data['request']['history_hours']),
        'until': end,
        'history_status': data['history'].get('status', 'Unknown'),
    }


def analyze_client_case(case_id):
    from unifi_mapper.diagnostics.ap_room.clients import ClientEvidenceAnalyzer

    return ClientEvidenceAnalyzer().analyze(**client_input(case_id))
