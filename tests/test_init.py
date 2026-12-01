"""Setting up, unloading and removing a strip."""

from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from unittest.mock import patch

from bleak.exc import BleakError

from custom_components.nanoleaf_ble.const import CONF_FIRMWARE, DATA_STORE, DOMAIN
from custom_components.nanoleaf_ble.lib import parse_advertisement
from custom_components.nanoleaf_ble.library import StripSceneRecord
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .common import (
    ADDRESS,
    TOKEN,
    FakeLegacyStrip,
    FakeV3Strip,
    StripState,
    advertisement_bytes,
    make_service_info,
)
from .conftest import Bluetooth, entry_data
from .harness import (
    MockConfigEntry,
    async_fire_time_changed,
)


async def test_setup_and_unload(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    entry = init_integration
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.connected
    assert coordinator.device_information.serial_number == "N00000A0000"
    assert not coordinator.supports_colour_temperature

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not bluetooth.connected.is_connected


async def test_not_in_range(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    bluetooth.in_range = False
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_cannot_connect(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    bluetooth.connect_error = BleakError("out of slots")
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_token_refused_starts_reauth(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    bluetooth.tokens = set()
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_first_refresh_failure_disconnects(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    bluetooth.state.statuses["di"] = 1
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert not bluetooth.connected.is_connected


async def test_setup_writes_nothing_to_the_strip(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Setting up, and the polls after it, leave the strip exactly as it was.

    Even with default scenes missing: those are written only when the user
    presses Restore default scenes or calls the action.
    """
    state = bluetooth.state
    for scene_id in (244, 245):
        del state.scenes[scene_id]
    before = asdict(state)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert asdict(state) == before
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_setup_clears_the_old_default_scenes_notice(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """Earlier versions raised it after writing the defaults by themselves."""
    issue_id = f"default_scenes_incomplete_{config_entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="default_scenes_incomplete",
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_firmware_5_is_experimental(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    v3 = FakeV3Strip(StripState(), tokens={TOKEN: 0x42})
    bluetooth.queued = [v3]
    bluetooth.service_info = make_service_info(advertisement_bytes("NL55", (5, 0, 1)))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Nanoleaf Essentials Lightstrip BE3A",
        unique_id=bluetooth.service_info.address,
        data=entry_data(model="NL55", firmware="5.0.1", client_id=0x42),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"experimental_firmware_{entry.entry_id}"
    )
    assert issue.translation_placeholders["issues_url"].startswith("https://")
    assert not entry.runtime_data.supports_scenes

    # Removal unpairs, over a fresh connection.
    bluetooth.queued = [FakeV3Strip(v3.state, tokens={TOKEN: 0x42})]
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert v3.disconnect_messages == 1
    assert bluetooth.connected.unpaired
    assert not ir.async_get(hass).async_get_issue(
        DOMAIN, f"experimental_firmware_{entry.entry_id}"
    )


async def test_unpair_failure_is_only_logged(
    hass: HomeAssistant, bluetooth: Bluetooth, caplog
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="v3",
        unique_id="AA:BB:CC:DD:EE:FF",
        data=entry_data(model="NL55", firmware="5.0.1", client_id=0x42),
    )
    entry.add_to_hass(hass)
    bluetooth.connect_error = BleakError("gone")
    await hass.config_entries.async_remove(entry.entry_id)
    assert "Could not unpair" in caplog.text


async def test_legacy_removal_forgets_scene_names(
    hass: HomeAssistant, config_entry: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    store = hass.data[DATA_STORE]
    store.async_set_strip_scene(ADDRESS, 3, StripSceneRecord("Mine", "fp"))
    connections = bluetooth.connections
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert not store.strip_scenes(ADDRESS)
    # Legacy firmware cannot unpair, so removal does not even connect.
    assert bluetooth.connections == connections


async def test_firmware_update_in_advertisement(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    """New firmware reloads the entry: firmware 5 means another protocol."""
    coordinator = init_integration.runtime_data
    data = bytearray(bluetooth.service_info.manufacturer_data[0x080B])
    data[4:7] = bytes([1, 7, 0])
    bluetooth.advertise(make_service_info(bytes(data), rssi=-71))
    assert coordinator.rssi == -71
    await hass.async_block_till_done()
    assert init_integration.data[CONF_FIRMWARE] == "1.7.0"
    assert init_integration.state is ConfigEntryState.LOADED
    assert init_integration.runtime_data is not coordinator


async def test_damaged_firmware_is_replaced_by_the_advertised_one(
    hass: HomeAssistant, bluetooth: Bluetooth
) -> None:
    """A stored firmware that is not a version doesn't stop setup."""
    # Heard already: its last advertisement corrects it before connecting.
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(firmware="1.6.x"))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_FIRMWARE] == "1.6.49"
    await hass.config_entries.async_unload(entry.entry_id)

    # Not heard yet: 0.0.0 (legacy) until it advertises, then a reload.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_FIRMWARE: "1.6.x"}
    )
    with patch(
        "homeassistant.components.bluetooth.async_last_service_info",
        return_value=None,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.advertisement.firmware == (0, 0, 0)

    bluetooth.advertise(bluetooth.service_info)
    await hass.async_block_till_done()
    assert entry.data[CONF_FIRMWARE] == "1.6.49"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.advertisement.firmware == (1, 6, 49)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_unrelated_advertisements_are_ignored(
    hass: HomeAssistant, init_integration: MockConfigEntry, bluetooth: Bluetooth
) -> None:
    bluetooth.advertise(make_service_info(b"", company_id=76))
    bluetooth.advertise(make_service_info(b"NL"))
    assert init_integration.data[CONF_FIRMWARE] == "1.6.49"


async def test_v2_strip(hass: HomeAssistant, bluetooth: Bluetooth) -> None:
    bluetooth.queued = [FakeLegacyStrip(bluetooth.state, v2=True)]
    bluetooth.service_info = make_service_info(advertisement_bytes("NL68", (1, 2, 3)))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="NL68",
        unique_id=bluetooth.service_info.address,
        data=entry_data(model="NL68", firmware="1.2.3"),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.runtime_data.protocol == "legacy v2"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_unverified_model(hass: HomeAssistant, bluetooth: Bluetooth) -> None:
    """A Matter Essentials sibling sets up like the NL68, with a repair notice."""
    bluetooth.queued = [FakeLegacyStrip(bluetooth.state, v2=True)]
    bluetooth.service_info = make_service_info(advertisement_bytes("NL53", (1, 2, 3)))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Nanoleaf Essentials NL53 BE3A",
        unique_id=bluetooth.service_info.address,
        data=entry_data(model="NL53", firmware="1.2.3"),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.protocol == "legacy v2"
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, f"unverified_model_{entry.entry_id}"
    )
    assert issue.translation_placeholders["model"] == "NL53"
    assert issue.translation_placeholders["device_report_url"].endswith(
        "template=device_report.yml"
    )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"unverified_model_{entry.entry_id}")
        is None
    )


def test_nl67_is_verified() -> None:
    """Tested on firmware 5.1.45 (issue #46)."""
    advertisement = parse_advertisement(advertisement_bytes("NL67", (5, 1, 45)))
    assert advertisement.supported
    assert not advertisement.unverified
    assert advertisement.ltpdu_v3
    assert advertisement.matter
    assert advertisement.product_name == "Nanoleaf Essentials A19 (Matter)"


async def test_verified_model_has_no_notice(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"unverified_model_{init_integration.entry_id}"
        )
        is None
    )


async def test_setup_forgets_strips_no_entry_uses(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A reset strip's old address leaves records behind; they are dropped."""
    store = hass.data[DATA_STORE]
    store.async_set_strip_scene("AA:BB:CC:DD:EE:FF", 3, StripSceneRecord("Old", "fp"))
    # 250 is on the strip, so the current strip's record stays.
    store.async_set_strip_scene(ADDRESS, 250, StripSceneRecord("Mine", "fp"))
    assert await hass.config_entries.async_reload(init_integration.entry_id)
    assert not store.strip_scenes("AA:BB:CC:DD:EE:FF")
    assert store.strip_scenes(ADDRESS)
