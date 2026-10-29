"""Bound rendered AP comparisons independently from their compact JSON representation."""

import html
import json
import pytest
from tests.diagnostics.ap_room.collection_helpers import (
    AP,
    EPOCH,
    ManualClock,
    ScriptedReader,
    inventory,
)
from unifi_mapper.core.utils.errors import ToolError
from unifi_mapper.diagnostics.ap_room.compare import RoomComparator
from unifi_mapper.diagnostics.ap_room.comparison_render import render_comparison
from unifi_mapper.diagnostics.ap_room.report import Truncation


REFERENCE_AP = '02:00:00:00:01:02'
LONG_NAMES = ('First ' + '&界' * 250, 'Second ' + '&界' * 250)


async def comparison(*, names=LONG_NAMES, vaps=90, invalid=False, policy=None):
    """Exercise the public comparator with synthetic controller data and no network."""
    snapshots = []
    for elapsed in (0, 100):
        devices = []
        for owner, (name, mac) in enumerate(zip(names, (AP, REFERENCE_AP), strict=True)):
            device = inventory(
                name=name,
                mac=mac,
                last_seen=EPOCH + elapsed - (5 if elapsed and invalid and owner else 0),
                uptime=1000 + elapsed,
            )[0]
            device['vap_table'] = [
                {
                    'radio': 'na',
                    'bssid': f'02:00:01:{owner:02x}:{index:02x}:01',
                    'wlanconf_id': f'wlan-{index}',
                    'channel': 36,
                    'channel_width_mhz': 80,
                    'tx_packets': 1000 + elapsed,
                    'tx_retries': 100 + elapsed // 10,
                }
                for index in range(vaps)
            ]
            if invalid and elapsed and owner:
                device['vap_table'][0].pop('tx_retries')
            device['radio_table_stats'] = [
                {'radio': 'na', 'channel': 36, 'cu_total': None, 'num_sta': owner + 1}
            ]
            devices.append(device)
        snapshots.append({'data': devices})
    clock = ManualClock()
    reader = ScriptedReader(clock, {'stat/device': snapshots})
    return await RoomComparator(reader=reader, clock=clock, policy=policy).compare(
        AP, REFERENCE_AP, sample_seconds=100
    )


@pytest.mark.parametrize('markdown', [False, True])
async def test_long_escape_heavy_names_and_many_metrics_fit_the_rendered_utf8_budget(markdown):
    report = await comparison()
    encoded = json.dumps(report.to_json_dict(), ensure_ascii=False, separators=(',', ':'))
    assert len(encoded.encode('utf-8')) <= 64 * 1024
    assert len(report.metrics) > 10

    rendered = render_comparison(report, markdown=markdown)

    assert len(rendered.encode('utf-8')) <= 64 * 1024
    for name in LONG_NAMES:
        label = html.escape(name) if markdown else name
        assert rendered.count(label) == 1
    assert AP in rendered and REFERENCE_AP in rendered
    assert 'First AP' in rendered and 'Second AP' in rendered
    assert 'Source clients: Complete / Complete' in rendered
    assert 'Optional detail omitted' in rendered
    assert 'different clients' in rendered and 'controlled benchmark' in rendered


@pytest.mark.parametrize('markdown', [False, True])
@pytest.mark.parametrize(('names', 'limit'), [(('AP A', 'AP B'), 4096), (LONG_NAMES, 8192)])
async def test_a_tighter_render_budget_omits_whole_optional_blocks_with_a_notice(
    markdown, names, limit
):
    report = await comparison(names=names)
    report = report.model_copy(
        update={'truncation': report.truncation.model_copy(update={'output_byte_limit': limit})}
    )
    original = report.to_json_dict()

    rendered = render_comparison(report, markdown=markdown)

    assert len(rendered.encode('utf-8')) <= limit
    assert 'Rendered detail omitted:' in rendered
    for name in names:
        assert (html.escape(name) if markdown else name) in rendered
    assert 'Observed clients:' in rendered
    assert 'Source clients: Complete / Complete' in rendered
    assert 'controlled benchmark' in rendered
    assert report.to_json_dict() == original


@pytest.mark.parametrize('markdown', [False, True])
async def test_mandatory_observations_that_cannot_fit_fail_explicitly(markdown):
    report = await comparison(names=('AP A', 'AP B'), vaps=1)
    report = report.model_copy(
        update={'truncation': report.truncation.model_copy(update={'output_byte_limit': 16})}
    )

    with pytest.raises(ToolError) as caught:
        render_comparison(report, markdown=markdown)

    assert caught.value.error_code == 'RESULT_TOO_LARGE'


@pytest.mark.parametrize('markdown', [False, True])
async def test_validity_and_owner_window_messages_survive_the_new_layout(markdown):
    report = await comparison(names=('AP A', 'AP B'), vaps=2, invalid=True)

    rendered = render_comparison(report, markdown=markdown)
    readable = rendered.replace('\\_', '_')

    assert 'Unknown' in readable and 'required_counter_missing' in readable
    assert 'Owner window:' in readable and 'owner_windows_differ' in readable
    assert 'Difference not calculated:' in readable
    assert 'None' not in rendered


@pytest.mark.parametrize('markdown', [False, True])
async def test_absent_render_limit_defaults_to_64_kib(markdown):
    report = await comparison()
    report = report.model_copy(
        update={'truncation': report.truncation.model_copy(update={'output_byte_limit': None})}
    )

    rendered = render_comparison(report, markdown=markdown)

    assert len(rendered.encode('utf-8')) <= 64 * 1024


@pytest.mark.parametrize('markdown', [False, True])
async def test_upstream_audit_omissions_are_distinct_from_comparison_omissions(markdown):
    report = await comparison(names=('AP A', 'AP B'))
    report = report.model_copy(
        update={
            'left': report.left.model_copy(
                update={
                    'upstream_truncation': Truncation(
                        rows_omitted=2, evidence_omitted=3, text_omitted=4
                    )
                }
            ),
            'right': report.right.model_copy(
                update={'upstream_truncation': Truncation(text_omitted=5)}
            ),
        }
    )

    rendered = render_comparison(report, markdown=markdown)

    assert (
        'First AP source audit omitted: 2 rows, 3 evidence references, 4 text characters.'
        in rendered
    )
    assert 'Second AP source audit omitted: 5 text characters.' in rendered
    assert 'Optional detail omitted:' in rendered
