"""Adapt the reviewed semantic evidence fixtures to production value types."""

import copy
import json
from decimal import Decimal
from pathlib import Path


def case_input(case_id):
    """Expand fixture inheritance without consulting any expected results."""
    data = json.loads((Path(__file__).parent / 'fixtures' / 'upgrade-cases.json').read_text())
    case = next(item for item in data['cases'] if item['id'] == case_id)
    value = copy.deepcopy(data['fixtures'].get(case.get('fixture'), {}))
    value.update(copy.deepcopy(case.get('input', {})))
    for path, replacement in case.get('set', {}).items():
        target = value
        parts = path.split('.')
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = copy.deepcopy(replacement)
    return value, data


def requirement(result, key):
    """Find an emitted public atom; absent requirements fail the test."""
    return next(item for item in result.requirements if item.key == key)


def feature(result, key):
    """Find an emitted public independent feature group."""
    return next(item for item in result.features if item.feature == key)


def evaluate_case(case_id, mutate=None, client_assessment=None):
    """Adapt synthetic input fields into the immutable public evaluator input."""
    from unifi_mapper.diagnostics.ap_room.catalogue import BundledCatalogue
    from unifi_mapper.diagnostics.ap_room.upgrade import UpgradeEvaluator, UpgradeInput

    value, data = case_input(case_id)
    if mutate:
        mutate(value)
    evidence = build_input(value, UpgradeInput)
    if client_assessment is not None:
        evidence = evidence.model_copy(update={'clients': client_assessment})
    catalogue = BundledCatalogue()
    if value.get('catalogue_ref') == 'synthetic-feature-rules':
        from unifi_mapper.diagnostics.ap_room.catalogue import InMemoryCatalogue

        entries = []
        for model, fields in data['catalogues']['synthetic-feature-rules']['entries'].items():
            entries.append({'model': model, **fields})
        catalogue = InMemoryCatalogue({'version': 1, 'entries': entries})
    return UpgradeEvaluator(catalogue).evaluate(evidence)


def build_input(value, input_type):
    """Translate fixture vocabulary; expected results never enter this adapter."""
    from unifi_mapper.diagnostics.ap_room.attachment import AttachmentInput, MeshInput, PowerInput
    from unifi_mapper.diagnostics.ap_room.catalogue import PowerAmount
    from unifi_mapper.diagnostics.ap_room.request import Money, PriceQuote
    from unifi_mapper.diagnostics.ap_room.wlan import WlanInput

    request = value.get('request', {})
    attachment = value.get('attachment', {})
    return input_type(
        site=request.get('site', 'default'),
        current_ap_mac=request.get('current_ap_mac'),
        current_model=request.get('current_model'),
        candidate_model=request.get('candidate_model'),
        replacement_ap_mac=request.get('replacement_ap_mac'),
        candidate_firmware=value.get('replacement', {}).get('firmware_version'),
        now=value.get('time'),
        network_version=value.get('controller', {}).get('network_version'),
        region=value.get('controller', {}).get('region'),
        attachment=AttachmentInput(
            switch_mac=attachment.get('switch_mac'),
            port=attachment.get('port'),
            current_ap_attachment_confirmed=attachment.get('current_ap_attachment_confirmed'),
            supply_family=attachment.get('supply_family'),
            poe_enabled=attachment.get('poe_enabled'),
            per_port_limit=attachment.get('per_port_limit'),
            local_port_max_mbps=attachment.get('local_port_max_mbps'),
            port_table=attachment.get('port_table', {}),
            profiles=attachment.get('profiles', {}),
            port_overrides=attachment.get('port_overrides', []),
            physical_link_proof=attachment.get('physical_link_proof'),
            observed_at=attachment.get('observed_at', value.get('time')),
        ),
        power=PowerInput.model_validate(
            {
                key: item
                for key, item in value.get('power', {}).items()
                if key != 'old_ap_nameplate_max_w'
            }
        ),
        candidate_power=(
            PowerAmount(
                watts=value['candidate_power_evidence']['watts'],
                boundary=value['candidate_power_evidence']['boundary'],
            )
            if value.get('candidate_power_evidence', {}).get('replaces_catalogue_reservation')
            else None
        ),
        current_health=value.get('current_health', {}),
        wlans=(WlanInput.model_validate(value['wlan']),) if value.get('wlan') else (),
        mesh=MeshInput.model_validate(value.get('mesh', {})),
        wan=value.get('wan', {}),
        price_quote=(
            PriceQuote(
                amount=Decimal(value['price']['amount_minor']) / 100,
                currency=value['price']['currency'],
                quoted_at=value['price'].get('quoted_at'),
                includes_tax=value['price'].get('tax_included'),
                includes_delivery=value['price'].get('shipping_included'),
            )
            if value.get('price')
            else None
        ),
        budget=(
            Money(
                amount=Decimal(value['budget']['amount_minor']) / 100,
                currency=value['budget']['currency'],
            )
            if value.get('budget')
            else None
        ),
    )


def assert_case_expected(case_id, result):
    """Check the reviewed literal expectations through the public result."""
    _, data = case_input(case_id)
    expected = next(item['expected'] for item in data['cases'] if item['id'] == case_id)
    for key, wanted in expected.get('atoms', {}).items():
        actual = requirement(result, key)
        assert actual.status == wanted['status'], key
        assert actual.reason == wanted['reason'], key
    for key, wanted in expected.get('features', {}).items():
        assert feature(result, key).status == wanted, key
    facts = result.facts.to_dict()
    for key, wanted in expected.get('observations', {}).items():
        actual = facts.get(key)
        if key == 'quoted_amount_over_budget_minor':
            amount = facts.get('quoted_amount_over_budget')
            actual = int(Decimal(amount) * 100) if amount is not None else None
        if key == 'client_band_ghz':
            actual = facts['client_records'][0]['band_ghz']
        assert actual == wanted, key
    opportunities = {key: item for entry in result.opportunities for key, item in entry.items()}
    for key, wanted in expected.get('opportunities', {}).items():
        assert opportunities[key] == wanted, key
    for reason in expected.get('tradeoff_reasons', []):
        assert reason in facts['tradeoff_reasons']
    actions = {item.required_action for item in result.requirements}
    for action in expected.get('actions', []):
        assert action in actions
    output = result.model_dump_json()
    for excluded in expected.get('excluded_claims', []):
        assert f'"{excluded}"' not in output
