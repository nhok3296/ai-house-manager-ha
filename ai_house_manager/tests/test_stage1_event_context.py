"""Stage 1 tests: EventEngine deduplication/batching/severity and ContextEngine snapshot."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from house_manager.engines.context_engine import ContextEngine
from house_manager.engines.event_engine import EventEngine


@pytest.mark.asyncio
async def test_event_engine_filters_noise_and_deduplicates() -> None:
    ctx = ContextEngine()
    ev = EventEngine(dedup_window_sec=10.0, batch_window_sec=0.05)
    ev.on_state_update(ctx.update_state)

    # Pure ignored attribute change (linkquality) -> dropped as noise
    noise_evt = {
        "event_type": "state_changed",
        "data": {
            "entity_id": "light.test_lamp",
            "old_state": {"state": "on", "attributes": {"linkquality": 100}},
            "new_state": {"state": "on", "attributes": {"linkquality": 105}},
        },
    }
    res = await ev.process_raw_event(noise_evt)
    assert res is None
    assert ev.stats["noise_dropped"] == 1
    assert ctx.get_state("light.test_lamp")["state"] == "on"


@pytest.mark.asyncio
async def test_event_engine_batches_important_and_flushes_critical() -> None:
    ev = EventEngine(dedup_window_sec=1.0, batch_window_sec=0.05)
    batches = []

    async def on_batch(batch):
        batches.append(batch)

    ev.on_batch(on_batch)

    # Critical offgrid event should flush immediately
    critical_evt = {
        "event_type": "state_changed",
        "data": {
            "entity_id": "input_boolean.inverter_offgrid_load_shed",
            "old_state": {"state": "off", "attributes": {"friendly_name": "Offgrid Shed"}},
            "new_state": {"state": "on", "attributes": {"friendly_name": "Offgrid Shed"}},
        },
    }
    norm = await ev.process_raw_event(critical_evt)
    assert norm is not None
    assert norm.severity == "critical"
    assert len(batches) == 1
    assert batches[0][0].entity_id == "input_boolean.inverter_offgrid_load_shed"

    # Important event (door/binary_sensor) should batch after batch_window_sec
    door_evt = {
        "event_type": "state_changed",
        "data": {
            "entity_id": "binary_sensor.cua_chinh_contact",
            "old_state": {"state": "off", "attributes": {"device_class": "door"}},
            "new_state": {"state": "on", "attributes": {"device_class": "door"}},
        },
    }
    norm2 = await ev.process_raw_event(door_evt)
    assert norm2 is not None
    assert norm2.severity == "important"
    await asyncio.sleep(0.1)
    assert len(batches) == 2


def test_context_engine_builds_structured_snapshot() -> None:
    ctx = ContextEngine()
    ctx.load_all_states(
        [
            {"entity_id": "person.chu_nha", "state": "home", "attributes": {"friendly_name": "Chủ nhà"}},
            {"entity_id": "light.phong_khach", "state": "on", "attributes": {"friendly_name": "Đèn phòng khách"}},
            {
                "entity_id": "sensor.inverter_battery_soc",
                "state": "78",
                "attributes": {"unit_of_measurement": "%", "device_class": "battery"},
            },
            {
                "entity_id": "binary_sensor.cua_chinh",
                "state": "off",
                "attributes": {"device_class": "door"},
            },
            {
                "entity_id": "sensor.nhiet_do_phong",
                "state": "28.5",
                "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"},
            },
        ]
    )
    snap = ctx.build_snapshot()
    assert snap["total_entities"] == 5
    assert len(snap["presence"]) == 1
    assert len(snap["active_devices"]) == 1
    assert len(snap["energy"]) == 1
    assert len(snap["security"]) == 1
    assert len(snap["environment"]) == 1
