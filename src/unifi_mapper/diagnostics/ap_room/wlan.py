"""WLAN and radio feature prerequisites with explicitly independent groups."""

import re
from pydantic import Field, FiniteFloat, StrictBool, StrictInt
from unifi_mapper.diagnostics.ap_room.attachment import AtomStatus, _same_mac, atom
from unifi_mapper.diagnostics.ap_room.catalogue import CatalogueEntry, RadioFeatureRule
from unifi_mapper.diagnostics.ap_room.evidence import FrozenJSON, Subject
from unifi_mapper.diagnostics.ap_room.report import Requirement, WlanAssessment
from unifi_mapper.diagnostics.ap_room.request import FrozenModel


def version_satisfies(actual: str | None, minimum: str | None) -> bool | None:
    """Compare numeric version components only when both versions are explicit."""
    if actual is None or minimum is None:
        return None
    if not re.fullmatch(r'\d+(?:\.\d+)*', actual) or not re.fullmatch(r'\d+(?:\.\d+)*', minimum):
        return None
    left, right = tuple(map(int, actual.split('.'))), tuple(map(int, minimum.split('.')))
    size = max(len(left), len(right))
    return left + (0,) * (size - len(left)) >= right + (0,) * (size - len(right))


class APSelection(FrozenModel):
    """Explicit WLAN selection; a replacement never inherits old membership."""

    mode: str | None = None
    explicit: StrictBool | None = None
    group_ids: tuple[str, ...] | None = None
    groups: FrozenJSON = Field(default_factory=FrozenJSON)
    ap_macs: tuple[str, ...] | None = None


class VlanPath(FrozenModel):
    """Only a complete evaluated path can prove VLAN continuity."""

    complete: StrictBool | None = None
    carried_vlans: tuple[StrictInt, ...] | None = None


class WlanInput(FrozenModel):
    """One normalized WLAN, with missing controller fields preserved as missing."""

    id: str | None = None
    enabled: StrictBool | None = None
    bands_ghz: tuple[FiniteFloat, ...] | None = None
    security_mode: str | None = None
    pmf: StrictBool | None = None
    mlo_enabled: StrictBool | None = None
    ap_selection: APSelection = Field(default_factory=APSelection)
    vlan_id: StrictInt | None = Field(default=None, ge=0, le=4094)
    vlan_path: VlanPath = Field(default_factory=VlanPath)
    conflicted: StrictBool = False
    evidence_refs: tuple[str, ...] = ()
    membership_evidence_refs: tuple[str, ...] = ()
    vlan_evidence_refs: tuple[str, ...] = ()


def reconcile_wlans(wlans: tuple[WlanInput, ...]) -> tuple[WlanInput, ...]:
    """Deduplicate exact identities, retaining disputed identities as unknown evidence."""
    identified: dict[str, list[WlanInput]] = {}
    anonymous: list[WlanInput] = []
    for wlan in wlans:
        if wlan.id is None:
            anonymous.append(wlan)
        else:
            identified.setdefault(wlan.id, []).append(wlan)
    resolved: list[WlanInput] = []
    for identity in sorted(identified):
        records = identified[identity]
        proof_fields: tuple[str, ...] = (
            'evidence_refs',
            'membership_evidence_refs',
            'vlan_evidence_refs',
        )
        proofs = {
            field: tuple(sorted({ref for row in records for ref in getattr(row, field)}))
            for field in proof_fields
        }
        empty_proofs: dict[str, tuple[str, ...]] = {
            'evidence_refs': (),
            'membership_evidence_refs': (),
            'vlan_evidence_refs': (),
        }
        first = records[0].model_copy(update=empty_proofs)
        conflict = any(
            row.conflicted or row.model_copy(update=empty_proofs) != first for row in records
        )
        resolved.append(
            WlanInput(id=identity, conflicted=True, evidence_refs=proofs['evidence_refs'])
            if conflict
            else first.model_copy(update=proofs)
        )
    return (*resolved, *sorted(anonymous, key=lambda row: row.model_dump_json()))


def _membership(
    wlan: WlanInput, replacement: str | None, replacement_observed: bool
) -> tuple[AtomStatus, str, str | None]:
    selection = wlan.ap_selection
    if selection.mode == 'all' and selection.explicit is True:
        return 'Met', 'EXPLICIT_ALL_AP_SELECTION', None
    if selection.mode not in ('selected_groups', 'selected_aps'):
        return 'Unknown', 'AP_SELECTION_UNVERIFIED', None
    action = 'INCLUDE_REPLACEMENT_AP_IN_SELECTED_GROUP'
    addresses: list[str] = []
    if selection.mode == 'selected_groups':
        if not selection.group_ids:
            return 'Unknown', 'SELECTED_AP_GROUPS_UNVERIFIED', action
        for group_id in selection.group_ids:
            group = selection.groups.get(group_id)
            if not isinstance(group, FrozenJSON) or group.get('ap_macs') is None:
                return 'Unknown', 'SELECTED_AP_GROUPS_UNVERIFIED', action
            addresses.extend(group['ap_macs'])
    elif selection.ap_macs is None:
        return 'Unknown', 'SELECTED_AP_MEMBERSHIP_UNVERIFIED', action
    else:
        addresses.extend(selection.ap_macs)
    if replacement is None or not any(_same_mac(replacement, address) for address in addresses):
        return 'NotMet', 'REPLACEMENT_NOT_IN_SELECTED_AP_GROUP', action
    if not replacement_observed:
        return 'Unknown', 'REPLACEMENT_IDENTITY_NOT_OBSERVED', None
    return 'Met', 'EXACT_REPLACEMENT_AP_MEMBERSHIP', None


def _rule_atoms(
    feature: str,
    rule: RadioFeatureRule | None,
    wlan: WlanInput,
    subject: Subject,
    network_version: str | None,
    firmware: str | None,
    region: str | None,
    refs: tuple[str, ...],
) -> list[Requirement]:
    requirements: list[Requirement] = []
    for suffix, actual, minimum in (
        ('network_version', network_version, rule.minimum_network_version if rule else None),
        ('firmware', firmware, rule.minimum_firmware_version if rule else None),
    ):
        result = version_satisfies(actual, minimum)
        requirements.append(
            atom(
                feature,
                f'{feature}_{suffix}',
                'Unknown' if result is None else 'Met' if result else 'NotMet',
                'VERSION_OR_FEATURE_RULE_MISSING'
                if result is None
                else 'KNOWN_RULE_SATISFIED'
                if result
                else 'VERSION_BELOW_FEATURE_MINIMUM',
                subject,
                refs,
            )
        )
    security: AtomStatus = 'Unknown'
    security_reason = 'SECURITY_OR_FEATURE_RULE_MISSING'
    if rule and rule.accepted_security_modes is not None and wlan.security_mode is not None:
        security = 'Met' if wlan.security_mode in rule.accepted_security_modes else 'NotMet'
        security_reason = 'KNOWN_RULE_SATISFIED' if security == 'Met' else 'INCOMPATIBLE_SECURITY'
    requirements.append(
        atom(feature, f'{feature}_security', security, security_reason, subject, refs)
    )
    pmf: AtomStatus = 'Unknown'
    reason = 'PMF_OR_FEATURE_RULE_MISSING'
    if rule and rule.requires_pmf is False:
        pmf, reason = 'NotApplicable', 'PMF_NOT_REQUIRED_BY_RULE'
    elif rule and rule.requires_pmf is True and wlan.pmf is not None:
        pmf, reason = ('Met', 'KNOWN_RULE_SATISFIED') if wlan.pmf else ('NotMet', 'PMF_REQUIRED')
    requirements.append(atom(feature, f'{feature}_pmf', pmf, reason, subject, refs))
    regional: AtomStatus = 'Unknown'
    reason = 'REGION_OR_FEATURE_RULE_MISSING'
    if region is not None and rule and rule.allowed_regions is not None:
        regional = 'Met' if region in rule.allowed_regions else 'NotMet'
        reason = 'KNOWN_RULE_SATISFIED' if regional == 'Met' else 'REGION_NOT_IN_VERIFIED_RULE'
    requirements.append(atom(feature, f'{feature}_region', regional, reason, subject, refs))
    return requirements


def evaluate_wlans(
    candidate: CatalogueEntry | None,
    wlans: tuple[WlanInput, ...],
    site: str,
    replacement_mac: str | None,
    replacement_observed: bool,
    network_version: str | None,
    firmware: str | None,
    region: str | None,
    mlo_client_demonstrated: bool = False,
    mlo_client_refs: tuple[str, ...] = (),
) -> WlanAssessment:
    """Evaluate existing service, 6 GHz and MLO without cross-feature vetoes."""
    requirements: list[Requirement] = []
    wlans = reconcile_wlans(wlans)
    for wlan in wlans or (WlanInput(),):
        row_start = len(requirements)
        subject = Subject(kind='wlan', site=site, id=wlan.id)
        refs = wlan.evidence_refs
        membership_refs = tuple(dict.fromkeys((*refs, *wlan.membership_evidence_refs)))
        vlan_refs = tuple(dict.fromkeys((*refs, *wlan.vlan_evidence_refs)))
        membership = _membership(wlan, replacement_mac, replacement_observed)
        for feature in ('existing_wlan', 'six_ghz', 'mlo'):
            requirements.append(
                atom(
                    feature,
                    'replacement_ap_membership',
                    membership[0],
                    membership[1],
                    subject,
                    membership_refs,
                    membership[2],
                )
            )
            requirements.append(
                atom(
                    feature,
                    'wlan_enabled',
                    'Unknown' if wlan.enabled is None else 'Met' if wlan.enabled else 'NotMet',
                    'WLAN_ENABLEMENT_UNVERIFIED'
                    if wlan.enabled is None
                    else 'WLAN_ENABLED'
                    if wlan.enabled
                    else 'WLAN_DISABLED',
                    subject,
                    refs,
                )
            )
            vlan: AtomStatus = 'Unknown'
            reason = 'VLAN_PATH_INCOMPLETE'
            if (
                wlan.vlan_id is not None
                and wlan.vlan_path.complete is True
                and wlan.vlan_path.carried_vlans is not None
            ):
                vlan = 'Met' if wlan.vlan_id in wlan.vlan_path.carried_vlans else 'NotMet'
                reason = 'EXPLICIT_VLAN_PATH' if vlan == 'Met' else 'VLAN_NOT_CARRIED'
            requirements.append(atom(feature, 'wlan_vlan_path', vlan, reason, subject, vlan_refs))

        bands = candidate.bands_ghz if candidate else None
        compatible: AtomStatus = 'Unknown'
        if bands is not None and wlan.bands_ghz:
            compatible = 'Met' if set(wlan.bands_ghz).issubset(bands) else 'NotMet'
        requirements.append(
            atom(
                'existing_wlan',
                'existing_wlan_bands',
                compatible,
                'BANDS_UNVERIFIED'
                if compatible == 'Unknown'
                else 'EXPLICIT_SUPPORTED_BANDS'
                if compatible == 'Met'
                else 'UNSUPPORTED_WLAN_BAND',
                subject,
                refs,
            )
        )
        # For a WLAN already using 6 GHz, the verified 6 GHz security rule
        # is applicable to continuity of that same service.
        existing_rule = (
            candidate.six_ghz if candidate and wlan.bands_ghz and (6 in wlan.bands_ghz) else None
        )
        requirements.extend(
            item
            for item in _rule_atoms(
                'existing_wlan',
                existing_rule,
                wlan,
                subject,
                network_version,
                firmware,
                region,
                refs,
            )
            if item.key in ('existing_wlan_security', 'existing_wlan_pmf')
        )

        support: AtomStatus = 'Unknown' if bands is None else 'Met' if 6 in bands else 'NotMet'
        requirements.append(
            atom(
                'six_ghz',
                'six_ghz_hardware',
                support,
                'BANDS_UNVERIFIED'
                if bands is None
                else 'EXPLICIT_SIX_GHZ_SUPPORT'
                if support == 'Met'
                else 'SIX_GHZ_UNSUPPORTED',
                subject,
                refs,
            )
        )
        enabled: AtomStatus = (
            'Unknown' if wlan.bands_ghz is None else ('Met' if 6 in wlan.bands_ghz else 'NotMet')
        )
        requirements.append(
            atom(
                'six_ghz',
                'six_ghz_band_enabled',
                enabled,
                'WLAN_BANDS_UNVERIFIED'
                if enabled == 'Unknown'
                else 'EXPLICIT_SSID_BAND'
                if enabled == 'Met'
                else 'SIX_GHZ_NOT_ENABLED',
                subject,
                refs,
            )
        )
        requirements.extend(
            _rule_atoms(
                'six_ghz',
                candidate.six_ghz if candidate else None,
                wlan,
                subject,
                network_version,
                firmware,
                region,
                refs,
            )
        )
        mlo_rule = candidate.mlo if candidate else None
        supported = mlo_rule.supported if mlo_rule else None
        requirements.append(
            atom(
                'mlo',
                'mlo_hardware',
                'Unknown' if supported is None else 'Met' if supported else 'NotMet',
                'MLO_SUPPORT_RULE_MISSING'
                if supported is None
                else 'KNOWN_RULE_SATISFIED'
                if supported
                else 'MLO_UNSUPPORTED',
                subject,
                refs,
            )
        )
        requirements.append(
            atom(
                'mlo',
                'mlo_enabled',
                'Unknown' if wlan.mlo_enabled is None else 'Met' if wlan.mlo_enabled else 'NotMet',
                'MLO_CONFIGURATION_UNVERIFIED'
                if wlan.mlo_enabled is None
                else 'MLO_ENABLED'
                if wlan.mlo_enabled
                else 'MLO_DISABLED',
                subject,
                refs,
            )
        )
        required = mlo_rule.required_bands_ghz if mlo_rule else None
        mlo_bands: AtomStatus = 'Unknown'
        if required is not None and wlan.bands_ghz is not None:
            mlo_bands = 'Met' if set(required).issubset(wlan.bands_ghz) else 'NotMet'
        requirements.append(
            atom(
                'mlo',
                'mlo_bands',
                mlo_bands,
                'MLO_BAND_RULE_OR_CONFIGURATION_MISSING'
                if mlo_bands == 'Unknown'
                else 'KNOWN_RULE_SATISFIED'
                if mlo_bands == 'Met'
                else 'MLO_REQUIRED_BANDS_DISABLED',
                subject,
                refs,
            )
        )
        requirements.extend(
            _rule_atoms(
                'mlo',
                mlo_rule,
                wlan,
                subject,
                network_version,
                firmware,
                region,
                refs,
            )
        )
        requirements.append(
            atom(
                'mlo',
                'mlo_client_capability',
                'Met' if mlo_client_demonstrated else 'Unknown',
                'EXPLICIT_CLIENT_MLO_EVIDENCE'
                if mlo_client_demonstrated
                else 'CLIENT_MLO_CAPABILITY_UNVERIFIED',
                subject,
                refs + mlo_client_refs,
            )
        )
        if wlan.conflicted:
            # A conflicting source cannot prove either success or a current failure.
            requirements[row_start:] = [
                item.model_copy(
                    update={
                        'status': 'Unknown',
                        'applicability': 'Applicable',
                        'reason': 'CONFLICTING_WLAN_EVIDENCE',
                        'required_action': None,
                    }
                )
                for item in requirements[row_start:]
            ]
        elif wlan.enabled is False:
            requirements[row_start:] = [
                item.model_copy(
                    update={
                        'status': 'NotApplicable',
                        'applicability': 'NotApplicable',
                        'reason': 'DISABLED_WLAN_NOT_REQUIRED',
                        'required_action': None,
                    }
                )
                for item in requirements[row_start:]
            ]
    return WlanAssessment(
        status='Partial' if any(item.status == 'Unknown' for item in requirements) else 'Complete',
        requirements=tuple(requirements),
        facts=FrozenJSON({'wlan_count': len(wlans)}),
    )
