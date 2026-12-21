"""Чем включать кондиционер, если хаб о нём ничего не знает.

Случай с объекта (18.12.2026): три хаба перепривязали в Smart Life. После
этого хаб на запрос состояния ребёнка отвечает пусто, интеграция подставляет в
датапоинт выключателя то, что помнит Home Assistant, - слово "off". По этому
слову термостат решал, что устройство включается строкой "on", и девять
кондиционеров с логическим выключателем молча игнорировали команду: из Smart
Life они работали, из Home Assistant нет.

Проверяется настоящий класс платформы через его connection_made() и
status_updated() - в том же порядке, в каком их вызывает entity.py.
"""

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ha_stubs  # noqa: E402

climate_mod = ha_stubs.load_platform("climate")

RESTORE = {"0": "restore"}


class RecordingDevice:
    is_connecting = False

    def __init__(self):
        self.sent = []

    async def set_dp(self, value, dp_id):
        self.sent.append({str(dp_id): value})

    async def set_dps(self, states):
        self.sent.append({str(k): v for k, v in states.items()})


class StoredState:
    def __init__(self, state="off", **attributes):
        self.state = state
        self.attributes = attributes


class ModeSet:
    names = ("heat", "cool")

    @staticmethod
    def to_tuya(mode):
        return {"heat": "hot", "cool": "cold"}[mode]

    @staticmethod
    def to_ha(value, default=None):
        return {"hot": "heat", "cold": "cool"}.get(value, default)


def make_climate(dps, stored=None):
    entity = climate_mod.LocalTuyaClimate.__new__(climate_mod.LocalTuyaClimate)
    entity._dp_id = "1"
    entity._status = dict(dps)
    entity._state = None
    entity._state_on, entity._state_off = True, False
    entity._target_temperature = None
    entity._current_temperature = None
    entity._min_temp, entity._max_temp = 16, 32
    entity._precision = 1.0
    entity._precision_target = 1.0
    entity._target_temp_forced_to_celsius = None
    entity._target_fallback = 0  # досылка уставки здесь не проверяется
    entity._seed_task = None
    entity._nudge_in_progress = False
    entity._nudge_on_command = False
    entity._nudge_desired = None
    entity._nudge_task = None
    entity._nudge_stop = asyncio.Event()
    entity._nudge_pushed = False
    entity._has_presets = False
    entity._preset_mode = None
    entity._swing_v_mode_dp = None
    entity._swing_h_mode_dp = None
    entity._hvac_mode = None
    entity._hvac_action = None
    entity._hvac_mode_dp = "4"
    entity._hvac_mode_set = ModeSet()
    entity._conf = {climate_mod.CONF_HVAC_MODE_DP: "4"}
    entity._config = entity._conf
    entity.has_config = lambda key: key in entity._conf
    entity._stored_states = stored

    def dp_value(key, default=None):
        return entity._status.get(str(entity._conf.get(key, key)), default)

    entity.dp_value = dp_value
    entity.debug = lambda *a, **kw: None
    entity.warning = lambda *a, **kw: None
    entity._device = RecordingDevice()
    return entity


def first_update(climate):
    """То же, что делает entity._update_handler на первом статусе."""
    had_status = bool(climate._status)
    climate.connection_made()
    if had_status:
        climate.status_updated()


def next_update(climate, dps):
    """Следующие статусы - зеркало того, что накопил шлюз."""
    climate._status = dict(dps)
    climate.status_updated()


def run(coro):
    return asyncio.run(coro)


class HubForgotTheChild(unittest.TestCase):
    def test_remembered_off_does_not_turn_the_switch_into_text(self):
        """Ровно случай с объекта: в памяти только слово "off"."""
        climate = make_climate(RESTORE, stored=StoredState("off"))
        first_update(climate)

        self.assertIs(climate._state_on, True)
        self.assertIs(climate._state_off, False)
        self.assertFalse(climate._is_on)
        self.assertEqual(climate.hvac_mode, climate_mod.HVACMode.OFF)

        run(climate.async_turn_on())
        self.assertEqual(climate._device.sent, [{"1": True}])

    def test_mode_command_also_switches_on_with_a_boolean(self):
        climate = make_climate(RESTORE, stored=StoredState("off"))
        first_update(climate)

        run(climate.async_set_hvac_mode(climate_mod.HVACMode.HEAT))
        self.assertEqual(climate._device.sent, [{"1": True, "4": "hot"}])

    def test_text_left_in_the_attribute_by_the_old_version_is_not_trusted(self):
        """Старая версия уже записала "off" в сохранённый raw_state."""
        climate = make_climate(RESTORE, stored=StoredState("off", raw_state="off"))
        first_update(climate)

        self.assertIs(climate._state_on, True)
        self.assertFalse(climate._is_on)

    def test_remembered_boolean_off_stays_off(self):
        climate = make_climate(RESTORE, stored=StoredState("off", raw_state=False))
        first_update(climate)
        self.assertFalse(climate._is_on)
        self.assertIs(climate._state_on, True)

    def test_real_report_after_the_restore_is_shown(self):
        """Включили из Smart Life - хаб прислал настоящий отчёт."""
        climate = make_climate(RESTORE, stored=StoredState("off"))
        first_update(climate)
        next_update(climate, {"0": "restore", "1": True, "4": "hot"})

        self.assertTrue(climate._is_on)
        self.assertEqual(climate.hvac_mode, climate_mod.HVACMode.HEAT)
        run(climate.async_turn_off())
        self.assertEqual(climate._device.sent[-1]["1"], False)


class RealReportsStillTeach(unittest.TestCase):
    def test_device_that_really_speaks_text_keeps_text(self):
        climate = make_climate({"1": "OFF"})
        first_update(climate)
        self.assertEqual((climate._state_on, climate._state_off), ("ON", "OFF"))
        self.assertFalse(climate._is_on)

        run(climate.async_turn_on())
        self.assertEqual(climate._device.sent, [{"1": "ON"}])

    def test_text_device_learns_from_a_report_that_comes_after_the_restore(self):
        climate = make_climate(RESTORE, stored=StoredState("off"))
        first_update(climate)
        next_update(climate, {"0": "restore", "1": "on"})

        self.assertEqual((climate._state_on, climate._state_off), ("on", "off"))
        self.assertTrue(climate._is_on)

    def test_numeric_switch(self):
        climate = make_climate({"1": 0})
        first_update(climate)
        self.assertEqual((climate._state_on, climate._state_off), (1, 0))
        self.assertFalse(climate._is_on)

    def test_boolean_report_heals_an_entity_that_guessed_text(self):
        """Сущность, ошибшаяся раньше, выздоравливает на первом же отчёте."""
        climate = make_climate({"1": False})
        first_update(climate)
        climate._state_on, climate._state_off = "on", "off"

        next_update(climate, {"1": False, "4": "hot"})
        self.assertIs(climate._state_on, True)
        self.assertIs(climate._state_off, False)


if __name__ == "__main__":
    unittest.main()
