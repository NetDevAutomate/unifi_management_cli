"""Regression tests for source-verified council findings."""

import asyncio
import pytest
import threading
from decimal import Decimal
from pydantic import ValidationError
from unifi_mapper.diagnostics.ap_room.evidence import ControllerQuery, FrozenJSON, Subject
from unifi_mapper.diagnostics.ap_room.report import Measurement
from unifi_mapper.diagnostics.ap_room.request import Money


@pytest.mark.parametrize('value', ['1e1000000000', '1e-1000000000'])
def test_money_rejects_expansion_exponents_before_serialization(value):
    with pytest.raises(ValidationError):
        Money(amount=Decimal(value), currency='GBP')


def test_published_frozen_json_cannot_be_reinitialized_or_deleted():
    item = FrozenJSON({'count': 1})
    with pytest.raises(TypeError):
        item.__init__({'count': 2})
    with pytest.raises(TypeError):
        del item._items
    assert item['count'] == 1


def test_nonfinite_raw_marker_cannot_be_parsed_as_a_number():
    item = FrozenJSON({'value': float('inf')})
    with pytest.raises(ValueError):
        float(item['value'])


def test_a_valid_measurement_requires_a_value():
    with pytest.raises(ValidationError):
        Measurement(name='bytes', subject=Subject(kind='port'), unit='bytes', validity='Valid')


async def test_reader_owns_its_deadline_while_worker_can_finish_later(monkeypatch):
    from unifi_mapper.diagnostics import port_diagnostics_tools as tools
    from unifi_mapper.diagnostics.ap_room.read_adapter import GuardedControllerReader

    entered, release = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        entered.set()
        release.wait(timeout=2)
        return {
            'site': 'default',
            'path': '/read',
            'ok': True,
            'http_status': 200,
            'data': [],
            'error': None,
        }

    monkeypatch.setattr(tools, 'read_controller_query', blocked)
    reader = GuardedControllerReader()
    task = asyncio.create_task(
        reader.read(
            ControllerQuery(source_id='test', path='stat/device'), reader.clock.monotonic() + 0.03
        )
    )
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        assert task.done(), 'deadline must belong to the reader, not the test timeout'
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_direct_client_evidence_does_not_coerce_boolean_signal_or_keep_secrets():
    from unifi_mapper.diagnostics.ap_room.evidence import ClientObservation

    with pytest.raises(ValidationError):
        ClientObservation(site='default', mac='02:00:00:00:01:01', signal=True)
    client = ClientObservation(
        site='default',
        mac='02:00:00:00:01:01',
        raw={'x_passphrase': 'fictional', 'hostname': 'client'},
    )
    assert 'x_passphrase' not in client.raw
