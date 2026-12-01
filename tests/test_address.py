"""A strip that shows up at another Bluetooth address.

The NL62 gets a new address when it is factory-reset, and one seems to have
advertised its device ID from an address that then went silent.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from custom_components.nanoleaf_ble.const import (
    CONF_ADVANCED,
    CONF_LOCAL_NAME,
    CONF_SETUP_CODE,
    DATA_STORE,
    DOMAIN,
)
from custom_components.nanoleaf_ble.lib.advertisement import MIN_LENGTH
from custom_components.nanoleaf_ble.library import StripSceneRecord
from homeassistant.config_entries import SOURCE_BLUETOOTH, ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr

from .common import (
    ADDRESS,
    EUI,
    LOCAL_NAME,
    NL62_MANUFACTURER_DATA,
    make_service_info,
)
from .conftest import Bluetooth, entry_data
from .harness import MockConfigEntry

#: Where the strip advertised for a moment, accepting no connection.
FLEETING = "3E:00:00:00:00:01"
NEW = "F5:00:00:00:00:02"
OTHER = "C1:00:00:00:00:03"


def _entry(address: str = ADDRESS) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title=LOCAL_NAME,
        unique_id=EUI,
        data=entry_data(address=address),
    )


async def _discover(hass: HomeAssistant, info) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=info
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done()


def _device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


def _bluetooth_connections(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    device = _device(hass, entry)
    return {address for kind, address in device.connections if kind == "bluetooth"}


async def test_fleeting_address_is_never_stored(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """The strip drops, advertises elsewhere without connecting, and returns."""
    coordinator = init_integration.runtime_data
    bluetooth.unreachable = {FLEETING}
    bluetooth.service_info = make_service_info(address=FLEETING, time=10)
    await bluetooth.connected.disconnect()
    await _discover(hass, bluetooth.service_info)
    await coordinator.async_refresh()
    assert FLEETING in bluetooth.tried
    assert not coordinator.last_update_success
    assert coordinator.last_exception.translation_placeholders["address"] == FLEETING
    assert init_integration.data[CONF_ADDRESS] == ADDRESS
    assert init_integration.state is ConfigEntryState.LOADED

    # Back where it was. Home Assistant has discovered that address already, so
    # it starts no flow.
    bluetooth.service_info = make_service_info(time=20)
    await coordinator.async_refresh()
    assert coordinator.connected
    assert init_integration.data[CONF_ADDRESS] == ADDRESS
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


@pytest.mark.parametrize("still_heard", [False, True])
async def test_stale_address_recovers(
    hass: HomeAssistant, bluetooth: Bluetooth, still_heard: bool
) -> None:
    """An entry left at an address that went silent finds the strip by itself."""
    bluetooth.unreachable = {FLEETING}
    if still_heard:
        bluetooth.others = [make_service_info(address=FLEETING, time=5)]
    entry = _entry(FLEETING)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_ADDRESS] == ADDRESS
    assert entry.runtime_data.connected
    assert bluetooth.tried == ([FLEETING, ADDRESS] if still_heard else [ADDRESS])
    assert _bluetooth_connections(hass, entry) == {ADDRESS}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_setup_retries_until_the_strip_answers(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """A strip that answers nowhere keeps its address and is not paired again."""
    bluetooth.unreachable = {NEW}
    bluetooth.service_info = make_service_info(address=NEW)
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_placeholders["address"] == NEW
    assert entry.data[CONF_ADDRESS] == ADDRESS
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)

    # Discovery makes it try again at once.
    bluetooth.unreachable = set()
    await _discover(hass, bluetooth.service_info)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_ADDRESS] == NEW
    await hass.config_entries.async_unload(entry.entry_id)


async def test_refused_token_at_the_new_address(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """A refusal is an answer: the entry moves, and asks to pair again there."""
    bluetooth.tokens.clear()
    bluetooth.service_info = make_service_info(address=NEW)
    entry = _entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_ADDRESS] == NEW
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_moves_while_loaded(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    bluetooth: Bluetooth,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The entry follows in place, with its scene names and its device."""
    coordinator = init_integration.runtime_data
    store = hass.data[DATA_STORE]
    record = StripSceneRecord("Mine", "fingerprint", None)
    store.async_set_strip_scene(ADDRESS, 1, record)
    bluetooth.service_info = make_service_info(
        address=NEW, name="Renamed 40G8", rssi=-44
    )
    with (
        caplog.at_level(logging.INFO),
        # The scene does not exist on the strip; leave its record alone.
        patch.object(coordinator.scenes, "async_check"),
    ):
        await bluetooth.connected.disconnect()
        await coordinator.async_refresh()
        # A reload caused by the new address would run here.
        await hass.async_block_till_done()
    assert coordinator.connected
    assert init_integration.runtime_data is coordinator
    assert coordinator.address == NEW
    assert coordinator.rssi == -44
    assert init_integration.data[CONF_ADDRESS] == NEW
    assert init_integration.data[CONF_LOCAL_NAME] == "Renamed 40G8"
    assert store.strip_scenes(NEW)[1] == record
    assert store.strip_scenes(ADDRESS) == {}
    assert _bluetooth_connections(hass, init_integration) == {NEW}
    assert f"answered at {NEW}" in caplog.text
    assert coordinator.name == f"{DOMAIN} {NEW}"

    # Its advertisements are followed at the new address, once.
    assert len(bluetooth.callbacks) == 1
    bluetooth.advertise(make_service_info(address=NEW, rssi=-71))
    assert coordinator.rssi == -71


async def test_unload_during_the_move_follows_nothing(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """A login that ends after the unload leaves no callback behind."""
    coordinator = init_integration.runtime_data
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    assert bluetooth.callbacks == []
    bluetooth.service_info = make_service_info(address=NEW)
    await coordinator._async_ensure_connected()
    assert bluetooth.callbacks == []
    await coordinator.async_disconnect()


async def test_unnamed_advertisement_keeps_the_name(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """Home Assistant gives the address for a name it has not heard."""
    bluetooth.service_info = make_service_info(address=NEW, name=NEW)
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.data[CONF_ADDRESS] == NEW
    assert entry.data[CONF_LOCAL_NAME] == LOCAL_NAME
    await hass.config_entries.async_unload(entry.entry_id)


async def test_connected_strip_stays(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Hearing the device ID elsewhere does not disturb a working link."""
    connections = bluetooth.connections
    bluetooth.others = [make_service_info(address=NEW, time=10)]
    await _discover(hass, bluetooth.others[0])
    await init_integration.runtime_data.async_refresh()
    assert bluetooth.connections == connections
    assert init_integration.data[CONF_ADDRESS] == ADDRESS


async def test_two_live_addresses_do_not_alternate(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """The stored address is kept as long as it answers."""
    coordinator = init_integration.runtime_data
    bluetooth.others = [make_service_info(address=NEW, time=10)]
    for _ in range(3):
        await bluetooth.connected.disconnect()
        await coordinator.async_refresh()
        assert coordinator.connected
    assert set(bluetooth.tried) == {ADDRESS}


async def test_the_most_recent_addresses_are_tried(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Two at most, the stored one first."""
    coordinator = init_integration.runtime_data
    bluetooth.unreachable = {ADDRESS, NEW, OTHER}
    bluetooth.others = [
        make_service_info(address=OTHER, time=10),
        make_service_info(address=NEW, time=20),
    ]
    await bluetooth.connected.disconnect()
    await hass.async_block_till_done()
    bluetooth.tried.clear()
    await coordinator.async_refresh()
    assert bluetooth.tried == [ADDRESS, NEW]


async def test_another_strip_is_not_tried(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Only the strip's own device ID counts."""
    other = NL62_MANUFACTURER_DATA.replace(
        bytes.fromhex(EUI), bytes.fromhex("aabbccfffe003344")
    )
    bluetooth.service_info = make_service_info(other, address=NEW)
    bluetooth.others = [make_service_info(b"", address=OTHER, company_id=76)]
    await bluetooth.connected.disconnect()
    await init_integration.runtime_data.async_refresh()
    assert not init_integration.runtime_data.last_update_success
    assert not {NEW, OTHER} & set(bluetooth.tried)


async def test_old_addresses_leave_the_device(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Earlier versions left them there; connections of other kinds stay."""
    registry = dr.async_get(hass)
    device = _device(hass, init_integration)
    registry.async_update_device(
        device.id,
        new_connections={
            ("bluetooth", ADDRESS),
            ("bluetooth", FLEETING),
            ("zigbee", "kept"),
        },
    )
    assert await hass.config_entries.async_reload(init_integration.entry_id)
    device = registry.async_get(device.id)
    assert device.connections == {("bluetooth", ADDRESS), ("zigbee", "kept")}


async def test_device_collision_does_not_stop_the_move(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Another device may hold the new address."""
    with patch.object(
        dr.DeviceRegistry,
        "async_update_device",
        side_effect=dr.DeviceConnectionCollisionError({("bluetooth", NEW)}, None),
    ):
        bluetooth.service_info = make_service_info(address=NEW)
        await bluetooth.connected.disconnect()
        await init_integration.runtime_data.async_refresh()
    assert init_integration.runtime_data.connected
    assert init_integration.data[CONF_ADDRESS] == NEW


@pytest.mark.parametrize("loaded", [False, True])
async def test_pairing_again_finds_the_strip(
    hass: HomeAssistant, bluetooth: Bluetooth, loaded: bool
) -> None:
    """Reconfigure pairs where the strip is, and stores that address."""
    entry = _entry(FLEETING)
    entry.add_to_hass(hass)
    if loaded:
        bluetooth.others = [make_service_info(address=FLEETING)]
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data[CONF_ADDRESS] == FLEETING
    bluetooth.unreachable = {FLEETING}
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_CODE: "12345678", CONF_ADVANCED: {}}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_ADDRESS] == ADDRESS
    assert entry.state is ConfigEntryState.LOADED
    assert bluetooth.overlaps == 0
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_pairing_stores_no_address(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """No link opens anywhere."""
    bluetooth.unreachable = {ADDRESS}
    entry = _entry(FLEETING)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_CODE: "12345678", CONF_ADVANCED: {}}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_ADDRESS] == FLEETING


async def _pair_again(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SETUP_CODE: "12345678", CONF_ADVANCED: {}}
    )
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    return result["reason"]


async def test_pairing_again_refuses_another_strip(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """The entry's address advertises another device ID."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=LOCAL_NAME, unique_id="ffffffffffffffff", data=entry_data()
    )
    entry.add_to_hass(hass)
    before = dict(entry.data)
    assert await _pair_again(hass, entry) == "wrong_device"
    assert dict(entry.data) == before


@pytest.mark.parametrize("unique_id", [EUI, ADDRESS])
@pytest.mark.parametrize(
    "manufacturer_data",
    [NL62_MANUFACTURER_DATA[:MIN_LENGTH], b""],
    ids=["no_device_id", "unreadable"],
)
async def test_pairing_again_without_a_device_id(
    hass: HomeAssistant,
    bluetooth: Bluetooth,
    unique_id: str,
    manufacturer_data: bytes,
) -> None:
    """A strip that does not say its ID now is not taken for another one."""
    bluetooth.service_info = make_service_info(manufacturer_data)
    entry = MockConfigEntry(
        domain=DOMAIN, title=LOCAL_NAME, unique_id=unique_id, data=entry_data()
    )
    entry.add_to_hass(hass)
    assert await _pair_again(hass, entry) == "reconfigure_successful"
    assert entry.unique_id == unique_id
    assert entry.data[CONF_ADDRESS] == ADDRESS
    await hass.config_entries.async_unload(entry.entry_id)
