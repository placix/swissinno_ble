"""Exercise the experimental battery status through the BLE entity platform."""

import importlib
import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

COMPONENT = Path(__file__).parents[1] / "custom_components" / "swissinno_ble"
PACKAGE = "swissinno_battery_status_test"
ADDRESS = "00:00:00:00:00:01"
OTHER_ADDRESS = "00:00:00:00:00:02"
SECOND_TRAP_ADDRESS = "00:00:00:00:00:03"
WARNING = bytes.fromhex("60 00 21 00 07 00 02 C2 01 00")
STARTUP = bytes.fromhex("00 00 21 00 07 00 02 00 01 00")
RECOVERY = bytes.fromhex("10 00 21 00 07 00 02 D3 01 00")
OTHER_NORMAL_SAMPLE = RECOVERY[:7] + b"\xd4" + RECOVERY[8:]
ZERO_NORMAL_SAMPLE = RECOVERY[:7] + b"\x00" + RECOVERY[8:]
UNKNOWN = bytes.fromhex("44 00 21 00 07 00 02 D3 01 02")
CAUGHT = bytes.fromhex("40 00 21 00 07 00 02 C8 01 01")
OTHER_READY = bytes.fromhex("10 00 68 07 07 00 02 E3 04 00")
OTHER_DEVICE_CHECK = bytes.fromhex("44 00 68 07 07 00 02 E3 04 02")
# A distinct capture of an ordinary reset without battery replacement.
DEVICE_RESET = (
    bytes.fromhex("40 00 21 00 07 00 02 D3 01 02"),
    STARTUP,
    bytes.fromhex("00 00 21 00 07 00 02 D3 01 00"),
    RECOVERY,
)


class BinarySensorStub:
    writes = 0

    @property
    def device_info(self):
        return self._attr_device_info

    @property
    def is_on(self):
        return self._attr_is_on

    @property
    def available(self):
        return self._attr_available

    def async_write_ha_state(self):
        self.writes += 1


class BatteryStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = 100.0
        self.history = {}
        self.callbacks = []
        self.timers = []
        self.unavailability = {}
        self.unloads = []
        self.entities = []
        self.observations = []
        modules = {
            name: ModuleType(name)
            for name in (
                PACKAGE,
                "homeassistant",
                "homeassistant.components",
                "homeassistant.components.binary_sensor",
                "homeassistant.components.bluetooth",
                "homeassistant.config_entries",
                "homeassistant.core",
                "homeassistant.helpers",
                "homeassistant.helpers.entity",
                "homeassistant.helpers.entity_registry",
                "homeassistant.helpers.event",
            )
        }
        modules[PACKAGE].__path__ = [str(COMPONENT)]
        binary = modules["homeassistant.components.binary_sensor"]
        binary.BinarySensorEntity = BinarySensorStub
        binary.BinarySensorDeviceClass = SimpleNamespace(BATTERY="battery")
        bluetooth = modules["homeassistant.components.bluetooth"]
        modules["homeassistant.components"].bluetooth = bluetooth
        bluetooth.BluetoothServiceInfoBleak = SimpleNamespace
        bluetooth.BluetoothScanningMode = SimpleNamespace(PASSIVE=object())
        bluetooth.async_register_callback = self.register
        bluetooth.async_track_unavailable = self.track_unavailable
        bluetooth.async_clear_advertisement_history = self.clear_history
        bluetooth.async_discovered_service_info = self.discovered
        modules["homeassistant.config_entries"].ConfigEntry = object
        modules["homeassistant.core"].HomeAssistant = object
        modules["homeassistant.core"].callback = lambda function: function
        entity = modules["homeassistant.helpers.entity"]
        entity.DeviceInfo = SimpleNamespace
        entity.EntityCategory = SimpleNamespace(DIAGNOSTIC="diagnostic")
        registry = modules["homeassistant.helpers.entity_registry"]
        modules["homeassistant.helpers"].entity_registry = registry
        registry.async_get = Mock(
            return_value=SimpleNamespace(async_get_entity_id=Mock(return_value=None))
        )
        modules[
            "homeassistant.helpers.event"
        ].async_track_time_interval = self.track_timer
        self.enterContext(patch.dict(sys.modules, modules))

        self.platform = importlib.import_module(f"{PACKAGE}.binary_sensor")
        self.advertisements = sys.modules.get(f"{PACKAGE}.advertisements")
        self.enterContext(patch.object(self.platform, "monotonic", lambda: self.clock))
        if self.advertisements is not None:
            self.enterContext(
                patch.object(self.advertisements, "monotonic", lambda: self.clock)
            )
        self.identities = self.platform.TrapIdentityMap({}, Mock())

    def register(self, _hass, callback, _matcher, _mode):
        self.callbacks.append(callback)
        for info in list(self.history.values()):
            callback(info, None)
        return lambda: self.callbacks.remove(callback)

    def discovered(self, _hass, *, connectable):
        self.assertFalse(connectable)
        return self.history.values()

    def clear_history(self, _hass, address):
        self.history.pop(address, None)

    def track_unavailable(self, _hass, callback, address, *, connectable):
        self.assertFalse(connectable)
        self.unavailability[address] = callback
        return lambda: self.unavailability.pop(address)

    def track_timer(self, _hass, callback, _interval):
        self.timers.append(callback)
        return lambda: self.timers.remove(callback)

    async def setup_platform(self):
        coordinator = self.platform.TrapObservationCoordinator()
        coordinator.register_listener(lambda _id, item: self.observations.append(item))
        self.hass = SimpleNamespace(
            data={
                "swissinno_ble": {
                    "coordinator": coordinator,
                    "identity": self.identities,
                }
            }
        )
        await self.platform.async_setup_entry(
            self.hass,
            SimpleNamespace(async_on_unload=self.unloads.append),
            lambda entities, **_kwargs: self.entities.extend(entities),
        )

    def receive(self, payload, address=ADDRESS, *, received_at=None):
        self.clock += 1
        info = SimpleNamespace(
            address=address,
            manufacturer_data={3003: payload},
            rssi=-74,
            time=self.clock if received_at is None else received_at,
        )
        previous = self.history.get(address)
        self.history[address] = info
        if previous is None or previous.manufacturer_data != info.manufacturer_data:
            for callback in self.callbacks:
                callback(info, None)
        return info

    def refresh(self):
        for timer in self.timers:
            timer(datetime.now(UTC))

    def expire(self, info):
        self.history.pop(info.address, None)
        self.unavailability[info.address](info)

    def unload(self):
        for callback in self.unloads:
            callback()
        self.unloads.clear()
        self.entities.clear()

    async def test_warning_creates_separate_opt_in_diagnostic_without_changing_alarm(
        self,
    ):
        await self.setup_platform()
        self.receive(WARNING)
        alarm, diagnostic = self.entities
        self.assertEqual(alarm._attr_translation_key, "trap_status")
        self.assertEqual(alarm._attr_unique_id, "swissinno_trap_000000000001")
        self.assertIs(alarm.is_on, False)
        self.assertTrue(diagnostic.is_on)
        self.assertIs(diagnostic.device_info, alarm.device_info)
        self.assertEqual(diagnostic._attr_device_class, "battery")
        self.assertEqual(diagnostic._attr_entity_category, "diagnostic")
        self.assertEqual(diagnostic._attr_translation_key, "battery_status")
        self.assertEqual(
            diagnostic._attr_unique_id, "swissinno_trap_000000000001_battery_status"
        )
        self.assertFalse(diagnostic._attr_entity_registry_enabled_default)
        self.assertEqual(self.observations[-1].battery_v, 4.56)
        self.assertEqual(self.observations[-1].rssi, -74)
        self.assertIsNotNone(self.observations[-1].last_seen)

    async def test_signature_does_not_depend_on_address_id_or_battery_reading(self):
        await self.setup_platform()
        synthetic = bytes.fromhex("60 00 AB CD 01 00 02 E0 03 00")
        self.receive(synthetic, OTHER_ADDRESS)
        self.assertTrue(self.entities[-1].is_on)
        self.assertEqual(
            self.entities[-1]._attr_unique_id,
            "swissinno_trap_000000000002_battery_status",
        )

    async def test_startup_ready_and_unknown_remain_unknown_without_warning(self):
        await self.setup_platform()
        for payload in (STARTUP, RECOVERY, UNKNOWN):
            with self.subTest(payload=payload.hex()):
                self.receive(payload)
                diagnostic = self.entities[-1]
                self.assertIsNone(diagnostic.is_on)
                self.assertTrue(diagnostic.available)

    async def test_other_bit_patterns_and_long_frames_do_not_raise_warning(self):
        await self.setup_platform()
        self.assertIsNone(
            self.platform.electronic_battery_status_candidate(WARNING[:-1])
        )
        ambiguous = (
            b"\x20" + WARNING[1:],
            b"\x62" + WARNING[1:],
            b"\x70" + WARNING[1:],
            WARNING[:-1] + b"\x01",
            WARNING[:-1] + b"\x04",
            WARNING + b"\x00",
        )
        for payload in ambiguous:
            with self.subTest(payload=payload.hex()):
                self.receive(payload)
                self.assertIsNone(self.entities[-1].is_on)

    async def test_non_electronic_traps_only_get_existing_alarm(self):
        await self.setup_platform()
        self.receive(bytes.fromhex("60 00 AB CD 01 00 01 C2 01 00"))
        self.receive(bytes.fromhex("60 00 31 00 00 00 00 C2"), OTHER_ADDRESS)
        self.assertEqual(
            [entity._attr_translation_key for entity in self.entities],
            ["trap_status", "trap_status"],
        )

    async def test_initialization_and_ambiguous_frames_interrupt_normal_confirmation(
        self,
    ):
        await self.setup_platform()
        self.receive(WARNING)
        diagnostic = self.entities[-1]
        await diagnostic.async_added_to_hass()
        for interruption in (
            STARTUP,
            ZERO_NORMAL_SAMPLE,
            UNKNOWN,
            CAUGHT,
            WARNING,
            RECOVERY + b"\x00",
            RECOVERY[:8],
        ):
            with self.subTest(payload=interruption.hex()):
                self.receive(WARNING)
                self.receive(RECOVERY)
                self.receive(interruption)
                self.refresh()
                self.receive(RECOVERY)
                self.refresh()
                self.assertTrue(diagnostic.is_on)
                self.assertEqual(diagnostic.writes, 0)

    async def test_normal_requires_two_fresh_candidates_and_warning_is_immediate(self):
        await self.setup_platform()
        # Any nonzero byte qualifies, independently of estimated voltage.
        self.receive(RECOVERY[:7] + b"\x01" + RECOVERY[8:])
        alarm, diagnostic = self.entities
        await diagnostic.async_added_to_hass()
        self.assertIsNone(diagnostic.is_on)
        self.receive(OTHER_NORMAL_SAMPLE)
        self.assertIs(diagnostic.is_on, False)
        self.assertEqual(diagnostic.writes, 1)

        # A warning still takes precedence if its battery measurement is zero.
        self.receive(WARNING[:7] + b"\x00" + WARNING[8:])
        self.assertIs(diagnostic.is_on, True)
        self.assertEqual(diagnostic.writes, 2)
        self.assertIs(alarm.is_on, False)
        self.assertEqual(self.observations[-1].trigger_count, 0)

    async def test_repeated_history_reads_do_not_confirm_normal_but_a_fresh_repeat_does(
        self,
    ):
        await self.setup_platform()
        self.receive(WARNING)
        diagnostic = self.entities[-1]
        await diagnostic.async_added_to_hass()
        first = self.receive(RECOVERY)
        for _ in range(3):
            self.refresh()
            self.assertIs(diagnostic.is_on, True)
        self.assertEqual(diagnostic.writes, 0)

        second = self.receive(RECOVERY)
        self.assertGreater(second.time, first.time)
        self.assertIs(diagnostic.is_on, True)
        self.refresh()
        self.assertIs(diagnostic.is_on, False)
        self.assertEqual(diagnostic.writes, 1)

    async def test_reset_trace_contributes_only_one_normal_candidate(self):
        await self.setup_platform()
        self.receive(WARNING)
        diagnostic = self.entities[-1]
        for payload in DEVICE_RESET:
            self.receive(payload)
            self.refresh()
            self.assertIs(diagnostic.is_on, True)
        self.receive(RECOVERY)
        self.refresh()
        self.assertIs(diagnostic.is_on, False)

    async def test_old_or_same_timestamp_packets_cannot_confirm_normal(self):
        await self.setup_platform()
        self.receive(WARNING)
        diagnostic = self.entities[-1]
        first = self.receive(RECOVERY)
        same_time_sample = RECOVERY[:7] + b"\xd5" + RECOVERY[8:]
        for payload, timestamp in (
            (OTHER_NORMAL_SAMPLE, first.time - 1),
            (same_time_sample, first.time),
        ):
            self.receive(payload, received_at=timestamp)
            self.refresh()
            self.assertIs(diagnostic.is_on, True)
        self.receive(OTHER_NORMAL_SAMPLE)
        self.refresh()
        self.assertIs(diagnostic.is_on, False)

    async def test_same_timestamp_candidate_cannot_start_new_pair_after_warning(self):
        await self.setup_platform()
        first = self.receive(RECOVERY)
        diagnostic = self.entities[-1]
        self.receive(WARNING, received_at=first.time)
        self.assertIs(diagnostic.is_on, True)
        self.receive(OTHER_NORMAL_SAMPLE, received_at=first.time)
        self.receive(RECOVERY)
        self.assertIs(diagnostic.is_on, True)
        self.receive(RECOVERY)
        self.refresh()
        self.assertIs(diagnostic.is_on, False)

    async def test_connection_loss_and_fresh_reappearance_follow_existing_tracker(self):
        await self.setup_platform()
        self.receive(WARNING)
        alarm, diagnostic = self.entities
        await diagnostic.async_added_to_hass()
        info = self.receive(RECOVERY)
        self.expire(info)
        self.assertFalse(alarm.available)
        self.assertFalse(diagnostic.available)
        self.assertFalse(self.observations[-1].available)
        self.refresh()
        self.history[ADDRESS] = info
        self.refresh()
        self.assertFalse(diagnostic.available)
        self.receive(RECOVERY)
        self.refresh()
        self.assertTrue(alarm.available)
        self.assertTrue(diagnostic.available)
        self.assertTrue(diagnostic.is_on)
        self.assertEqual(diagnostic.writes, 2)
        self.receive(RECOVERY)
        self.refresh()
        self.assertIs(diagnostic.is_on, False)
        self.assertEqual(diagnostic.writes, 3)

    async def test_reload_ignores_stale_warning_until_fresh_signature(self):
        await self.setup_platform()
        cached_warning = self.receive(WARNING)
        self.unload()
        self.assertFalse(self.unavailability or self.callbacks or self.timers)
        self.history[ADDRESS] = cached_warning
        self.clock += 10
        await self.setup_platform()
        self.refresh()
        self.assertEqual(self.entities, [])
        self.receive(RECOVERY)
        self.assertIsNone(self.entities[-1].is_on)
        self.receive(WARNING)
        self.assertTrue(self.entities[-1].is_on)

    async def test_reload_discards_pending_normal_confirmation_and_confirmed_state(
        self,
    ):
        await self.setup_platform()
        self.receive(WARNING)
        self.receive(RECOVERY)
        self.assertIs(self.entities[-1].is_on, True)
        self.unload()
        self.clock += 10
        await self.setup_platform()
        self.refresh()
        self.assertEqual(self.entities, [])
        self.receive(RECOVERY)
        self.refresh()
        self.assertIsNone(self.entities[-1].is_on)
        self.receive(RECOVERY)
        self.refresh()
        self.assertIs(self.entities[-1].is_on, False)

        self.unload()
        self.clock += 10
        await self.setup_platform()
        self.receive(RECOVERY)
        self.refresh()
        self.assertIsNone(self.entities[-1].is_on)

    async def test_address_change_retains_diagnostic_and_moves_tracker(self):
        await self.setup_platform()
        self.receive(WARNING)
        diagnostic = self.entities[-1]
        self.receive(OTHER_READY, SECOND_TRAP_ADDRESS)
        other_diagnostic = self.entities[-1]
        self.receive(OTHER_DEVICE_CHECK, SECOND_TRAP_ADDRESS)
        new_info = self.receive(RECOVERY, OTHER_ADDRESS)
        self.assertEqual(len(self.entities), 4)
        self.assertEqual(
            diagnostic._attr_unique_id, "swissinno_trap_000000000001_battery_status"
        )
        self.assertTrue(diagnostic.is_on)
        self.assertIsNone(other_diagnostic.is_on)
        self.assertEqual(set(self.unavailability), {OTHER_ADDRESS, SECOND_TRAP_ADDRESS})
        self.expire(new_info)
        self.assertFalse(diagnostic.available)
        self.assertTrue(other_diagnostic.available)

    async def test_disabled_diagnostic_does_not_write_and_triggers_still_count(self):
        await self.setup_platform()
        self.receive(RECOVERY)
        diagnostic = self.entities[-1]
        self.receive(WARNING)
        self.assertTrue(diagnostic.is_on)
        self.assertEqual(diagnostic.writes, 0)
        self.receive(CAUGHT)
        captured = self.observations[-1]
        self.assertEqual(captured.trigger_count, 1)
        self.assertEqual(captured.last_triggered, captured.last_seen)
        self.receive(CAUGHT)
        self.refresh()
        self.assertEqual(self.observations[-1].trigger_count, 1)
        await diagnostic.async_added_to_hass()
        await diagnostic.async_will_remove_from_hass()
        self.expire(self.receive(CAUGHT))
        self.assertEqual(diagnostic.writes, 0)

    def test_all_languages_define_name_without_overriding_native_battery_states(self):
        paths = sorted((COMPONENT / "translations").glob("*.json"))
        self.assertEqual(len(paths), 24)
        names = {}
        for path in paths:
            entry = json.loads(path.read_bytes())["entity"]["binary_sensor"][
                "battery_status"
            ]
            self.assertEqual(set(entry), {"name"}, path.stem)
            self.assertTrue(entry["name"].strip(), path.stem)
            names[path.stem] = entry["name"]
        self.assertEqual(names["en"], "Battery status")
        self.assertEqual(names["de"], "Batteriestatus")

    async def test_retained_identical_warning_is_processed_only_by_history_timer(self):
        cached = self.receive(WARNING)
        self.clock += 10
        await self.setup_platform()
        self.assertEqual(len(self.timers), 1)
        self.refresh()
        self.assertEqual(self.entities, [])

        fresh = self.receive(WARNING)
        self.assertGreater(fresh.time, cached.time)
        self.assertEqual(self.entities, [])
        self.refresh()
        diagnostic = self.entities[-1]
        self.assertTrue(diagnostic.is_on)
        count = len(self.observations)
        self.refresh()
        self.assertEqual(len(self.observations), count)

        self.expire(fresh)
        self.refresh()
        self.history[ADDRESS] = fresh
        self.refresh()
        self.assertFalse(diagnostic.available)
        self.receive(RECOVERY)
        self.assertTrue(diagnostic.available)
        self.assertTrue(diagnostic.is_on)

    async def test_out_of_order_warning_cannot_latch_a_newer_unknown_state(self):
        await self.setup_platform()
        ready = self.receive(RECOVERY)
        self.receive(UNKNOWN)
        diagnostic = self.entities[-1]
        self.receive(WARNING, received_at=ready.time)
        self.refresh()
        self.assertIsNone(diagnostic.is_on)

        self.receive(WARNING)
        self.assertIsNone(diagnostic.is_on)
        self.refresh()
        self.assertTrue(diagnostic.is_on)
