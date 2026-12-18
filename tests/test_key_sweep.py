"""Смена local_key после перепривязки хаба: интеграция обновляет ключи сама.

Случай с объекта (18.12.2026): три хаба перепривязали в Smart Life, ключ
сменился у 79 устройств. Хаб принимал TCP-соединение и обрывал его, не ответив
на рукопожатие; обрыв отменял задачу подключения, и до запроса ключа у облака
дело не доходило - тихий вечный круг без единой строки в журнале.

Проверяется настоящий TuyaDevice поверх заглушек Home Assistant.
"""

import asyncio
import importlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ha_stubs  # noqa: E402
import test_coordinator as tc  # noqa: E402

coordinator = tc.coordinator
replace = importlib.import_module("custom_components.bms_integration.replace")

FIRST_PAUSE = 900.0


class Entry(tc.FakeEntry):
    def __init__(self, no_cloud=False):
        super().__init__()
        self.data = {"no_cloud": no_cloud}
        self.background = []

    def async_create_background_task(self, hass, coro, name=None):
        task = asyncio.get_running_loop().create_task(coro)
        self.background.append(task)
        return task


class Cloud:
    lockdown = False

    def __init__(self, answers=("ok",)):
        self.answers = list(answers)
        self.calls = 0

    async def async_get_devices_list(self, force_update=False):
        self.calls += 1
        return self.answers.pop(0) if self.answers else "ok"


class RejectingInterface(tc.FakeInterface):
    """Хаб со старым ключом: сбрасывает соединение на первом же запросе."""

    def __init__(self, device):
        super().__init__()
        self.device = device

    async def status(self, cid=None):
        self.status_calls.append(cid)
        self.device.disconnected(ConnectionResetError(104, "Connection reset by peer"))
        # Обрыв отменил задачу подключения - как в настоящем цикле.
        await asyncio.sleep(0)
        return {}


class Base(tc.Base):
    def setUp(self):
        super().setUp()
        self.entry = Entry()
        self.cloud = Cloud()
        self.hass.data = {
            tc.DOMAIN: {
                self.entry.entry_id: coordinator.HassLocalTuyaData(
                    cloud_data=self.cloud, devices={}
                )
            }
        }
        coordinator._KEY_SWEEPS.clear()
        self.addCleanup(coordinator._KEY_SWEEPS.clear)

        self.sweeps = []
        self.applied = True

        async def fake_refresh(hass, entry, apply=False):
            self.sweeps.append(apply)
            return {"applied": self.applied, "will_change": 28 if self.applied else 0}

        original = replace.async_refresh_keys
        replace.async_refresh_keys = fake_refresh
        self.addCleanup(setattr, replace, "async_refresh_keys", original)

    async def asyncTearDown(self):
        await tc._drain(self.entry.background)
        await super().asyncTearDown()

    async def settle(self):
        for task in list(self.entry.background):
            await task

    def device(self):
        dev = self.make_device(name="hub")
        dev._reconnect_started = []
        dev._ensure_reconnect_task = lambda: dev._reconnect_started.append(1)
        return dev


class HandshakeRejection(Base):
    async def test_one_rejection_is_not_enough(self):
        dev = self.device()
        dev._note_key_rejection("Connection reset by peer")
        await self.settle()
        self.assertEqual(self.sweeps, [])
        self.assertEqual(self.cloud.calls, 0)

    async def test_two_rejections_in_a_row_refresh_the_keys(self):
        dev = self.device()
        dev._note_key_rejection("Connection reset by peer")
        dev._note_key_rejection("Connection reset by peer")
        await self.settle()
        self.assertEqual(self.sweeps, [True])

    async def test_the_real_connect_loop_reaches_the_cloud(self):
        """Ровно круг с объекта: подключились - хаб сбросил - и так дважды."""
        dev = self.device()

        async def fake_connect(*args, **kwargs):
            return RejectingInterface(dev)

        original = coordinator.pytuya_connect
        coordinator.pytuya_connect = fake_connect
        self.addCleanup(setattr, coordinator, "pytuya_connect", original)

        for _ in range(2):
            dev._task_connect = asyncio.get_running_loop().create_task(
                dev._make_connection()
            )
            self._aux_tasks.append(dev._task_connect)
            try:
                await dev._task_connect
            except asyncio.CancelledError:
                pass
            dev._task_connect = None

        await self.settle()
        self.assertEqual(self.sweeps, [True])

    async def test_a_reply_between_two_drops_resets_the_count(self):
        dev = self.device()
        dev._note_key_rejection("Connection reset by peer")

        iface = tc.FakeInterface()

        async def fake_connect(*args, **kwargs):
            return iface

        original = coordinator.pytuya_connect
        coordinator.pytuya_connect = fake_connect
        self.addCleanup(setattr, coordinator, "pytuya_connect", original)
        await dev._make_connection()
        self.assertFalse(dev._handshake_pending)

        dev._note_key_rejection("Connection reset by peer")
        await self.settle()
        self.assertEqual(self.sweeps, [])

    async def test_drop_after_a_working_session_is_not_a_rejection(self):
        """Обычный обрыв связи с рабочим устройством ключей не касается."""
        dev = self.device()
        for _ in range(3):
            dev._interface = tc.FakeInterface()
            dev._handshake_pending = False
            dev.disconnected("Connection lost")
        await self.settle()
        self.assertEqual(self.sweeps, [])
        self.assertEqual(self.cloud.calls, 0)

    async def test_our_own_abort_is_not_a_rejection(self):
        dev = self.device()
        for _ in range(3):
            dev._interface = tc.FakeInterface()
            dev._handshake_pending = True
            await dev.abort_connect()
            self.assertFalse(dev._handshake_pending)
        await self.settle()
        self.assertEqual(self.sweeps, [])


class Sweep(Base):
    async def test_stale_token_is_retried_once(self):
        self.cloud.answers = ["Error 1010: token invalid", "ok"]
        dev = self.device()
        await dev._async_sweep_keys("reset")
        self.assertEqual(self.cloud.calls, 2)
        self.assertEqual(self.sweeps, [True])

    async def test_cloud_refusing_twice_changes_nothing(self):
        self.cloud.answers = ["Error 1010: token invalid", "Error 1010: token invalid"]
        dev = self.device()
        await dev._async_sweep_keys("reset")
        self.assertEqual(self.sweeps, [])

    async def test_fruitless_sweeps_back_off(self):
        """Облако отвечает теми же ключами - спрашивать всё реже."""
        self.applied = False
        dev = self.device()

        await dev._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 1)

        self.fake_time.advance(FIRST_PAUSE - 1)
        await dev._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 1)

        self.fake_time.advance(2)
        await dev._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 2)

        # Вторая пауза длиннее первой.
        self.fake_time.advance(FIRST_PAUSE + 1)
        await dev._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 2)

        self.fake_time.advance(3600)
        await dev._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 3)

    async def test_successful_sweep_starts_the_count_over(self):
        dev = self.device()
        await dev._async_sweep_keys("reset")
        self.assertEqual(coordinator._KEY_SWEEPS[self.entry.entry_id][1], 0)

    async def test_one_sweep_serves_every_hub_of_the_entry(self):
        """Три хаба одной записи отвергли ключ разом - запрос в облако один."""
        self.applied = False
        first, second = self.device(), self.device()
        await first._async_sweep_keys("reset")
        await second._async_sweep_keys("reset")
        self.assertEqual(len(self.sweeps), 1)

    async def test_entry_without_cloud_never_calls_it(self):
        self.entry.data = {"no_cloud": True}
        dev = self.device()
        await dev._async_sweep_keys("reset")
        self.assertEqual(self.cloud.calls, 0)
        self.assertEqual(self.sweeps, [])

    async def test_lockdown_never_calls_the_cloud(self):
        self.cloud.lockdown = True
        dev = self.device()
        await dev._async_sweep_keys("reset")
        self.assertEqual(self.cloud.calls, 0)
        self.assertEqual(self.sweeps, [])


class RealSocket(Base):
    """Настоящий клиент протокола против симулятора, который ведёт себя как
    хаб с объекта: на кадр с чужим ключом сбрасывает соединение."""

    async def asyncSetUp(self):
        import test_end_to_end as e2e

        self.sim_module = e2e.sim_module
        self.sim = self.sim_module.Simulator(
            self.sim_module.build_scenario(),
            offline=set(),
            protocol="3.4",
            reset_on_bad_key=True,
        )
        self.server = await asyncio.start_server(self.sim.handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]

        real_connect = coordinator.pytuya_connect

        async def connect_to_sim(host, dev_id, key, version, debug, listener):
            return await real_connect(host, dev_id, key, version, debug, listener, port)

        coordinator.pytuya_connect = connect_to_sim
        self.addCleanup(setattr, coordinator, "pytuya_connect", real_connect)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.server.close()
        await self.server.wait_closed()

    def hub(self, local_key):
        config = tc.make_config(
            name="hub", host="127.0.0.1", dev_id=e2e_gateway_id(), local_key=local_key
        )
        config["protocol_version"] = "3.4"
        dev = coordinator.TuyaDevice(self.hass, self.entry, config)
        self._devices.append(dev)
        dev._ensure_reconnect_task = lambda: None
        return dev

    async def attempt(self, dev):
        dev._task_connect = asyncio.get_running_loop().create_task(
            dev._make_connection()
        )
        self._aux_tasks.append(dev._task_connect)
        try:
            await asyncio.wait_for(dev._task_connect, 20)
        except asyncio.CancelledError:
            pass
        dev._task_connect = None

    async def test_old_key_is_noticed_after_two_resets(self):
        dev = self.hub("staleKey00000001")
        await self.attempt(dev)
        self.assertFalse(dev.connected)
        self.assertEqual(self.sweeps, [])

        await self.attempt(dev)
        await self.settle()
        self.assertEqual(self.sweeps, [True])

    async def test_polite_refusal_counts_too(self):
        """Устройство не рвёт соединение, а отвечает чужой подписью."""
        self.sim.reset_on_bad_key = False
        dev = self.hub("staleKey00000001")

        async def no_single_update():
            return None

        dev._update_local_key = no_single_update
        await self.attempt(dev)
        await self.attempt(dev)
        await self.settle()
        self.assertEqual(self.sweeps, [True])

    async def test_right_key_connects_and_asks_nothing(self):
        dev = self.hub(self.sim_module.LOCAL_KEY)
        await self.attempt(dev)
        await self.settle()
        self.assertTrue(dev.connected)
        self.assertFalse(dev._handshake_pending)
        self.assertEqual(self.sweeps, [])
        self.assertEqual(self.cloud.calls, 0)


def e2e_gateway_id():
    import test_end_to_end as e2e

    return e2e.GATEWAY_ID


class TokenReset(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_token_answer_forces_a_new_login(self):
        ha_stubs.install()
        cloud_api = importlib.import_module(
            "custom_components.bms_integration.core.cloud_api"
        )
        self.assertIn("1010", cloud_api.TOKEN_INVALID_CODES)


if __name__ == "__main__":
    unittest.main()
