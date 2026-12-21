"""Аварии, которые случаются в домах, - от начала до конца, по настоящему сокету.

Обычные тесты проверяют кусочки. Здесь проверяется дом: шлюз с шестью
устройствами за ним, настоящий клиент протокола, настоящий TuyaDevice, а вместо
железа - эмулятор шлюза. С домом случается то, что случалось на объектах, и в
конце он обязан работать сам, без рук:

* пропал свет, Home Assistant проснулся раньше шлюза;
* шлюз перезагрузился и забыл состояние своих устройств;
* шлюз перепривязали в Smart Life - у всех сменился ключ (18.12.2026);
* роутер выдал шлюзу другой адрес;
* одно устройство выключили из розетки;
* устройство принимает команды и не выполняет их (кондиционеры, 18.12.2026).

Заодно в каждой аварии проверяется честность: состояние и причина, которые
увидит человек, должны называть то, что случилось на самом деле.
"""

import asyncio
import importlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ha_stubs  # noqa: E402,F401
import test_coordinator as tc  # noqa: E402
import test_end_to_end as e2e  # noqa: E402
from test_key_sweep import Cloud, Entry  # noqa: E402

coordinator = tc.coordinator
sim_module = e2e.sim_module
replace = importlib.import_module("custom_components.bms_integration.replace")
honest = importlib.import_module("custom_components.bms_integration.honest_state")

HOST = "192.0.2.14"
NEW_HOST = "192.0.2.77"
KEY = sim_module.LOCAL_KEY
NEW_KEY = "newKeyAfterPair1"
CIDS = list(sim_module.build_scenario()[e2e.GATEWAY_ID]["sub_devices"])
LAMP, OTHER = CIDS[0], CIDS[1]
GRACE = 120


class House(tc.Base):
    """Дом: шлюз (не заведён отдельным устройством, как на объектах) и дети."""

    PROTOCOL = "3.4"

    async def asyncSetUp(self):
        self.entry = Entry()
        self.cloud = Cloud()
        self.cloud.device_list = {}
        self.runtime = coordinator.HassLocalTuyaData(cloud_data=self.cloud, devices={})
        self.hass.data = {tc.DOMAIN: {self.entry.entry_id: self.runtime}}
        coordinator._KEY_SWEEPS.clear()
        self.addCleanup(coordinator._KEY_SWEEPS.clear)

        # Паузы между попытками - те же решения, но без ожидания минутами.
        self.patch(coordinator.TuyaDevice, "_reconnect_delay", lambda dev, n: 0.05)
        self.patch(coordinator, "_idle_wait", lambda waits: 0.05)

        self.sim = sim_module.Simulator(
            sim_module.build_scenario(), offline=set(), protocol=self.PROTOCOL,
            reset_on_bad_key=True,
        )
        self.dps = {
            cid: child["dps"]
            for cid, child in self.sim.devices[e2e.GATEWAY_ID]["sub_devices"].items()
        }
        self.writers = set()
        self.server = None
        self.address = HOST
        real_connect = coordinator.pytuya_connect

        async def connect(host, dev_id, key, version, debug, listener):
            if host != self.address or self.server is None:
                raise OSError(113, f"Host is unreachable ('{host}', '6668')")
            port = self.server.sockets[0].getsockname()[1]
            return await real_connect(
                "127.0.0.1", dev_id, key, version, debug, listener, port
            )

        self.patch(coordinator, "pytuya_connect", connect)
        self.config = {
            f"child-{cid}": {
                **tc.make_config(name=f"устройство {cid[-1]}", node_id=cid, host=HOST,
                                 dev_id=f"child-{cid}", local_key=KEY),
                "protocol_version": self.PROTOCOL,
                "gateway_id": e2e.GATEWAY_ID,
                "entities": [{"id": "1", "platform": "switch"}],
            }
            for cid in CIDS
        }
        self.entry.data = {"no_cloud": False, "devices": self.config}

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await tc._drain(self.entry.background)
        await self.hub_off()

    def patch(self, owner, name, value):
        original = getattr(owner, name)
        setattr(owner, name, value)
        self.addCleanup(setattr, owner, name, original)

    # -- железо ------------------------------------------------------------
    async def hub_on(self):
        async def handle(reader, writer):
            self.writers.add(writer)
            try:
                await self.sim.handle(reader, writer)
            finally:
                self.writers.discard(writer)

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)

    async def hub_off(self):
        if self.server is None:
            return
        server, self.server = self.server, None
        server.close()
        for writer in list(self.writers):
            writer.transport.abort()
        await asyncio.wait_for(server.wait_closed(), 5)

    async def hub_asked(self, times=1):
        """Очередные опросы «кто в сети»; вживую - раз в 8 секунд."""
        for _ in range(times):
            await self.gateway._interface.subdevices_query()
            await asyncio.sleep(0.02)

    # -- Home Assistant ----------------------------------------------------
    def start_home_assistant(self):
        first = next(iter(self.entry.data["devices"].values()))
        self.gateway = coordinator.TuyaDevice(self.hass, self.entry, first, True)
        self._devices.append(self.gateway)
        self.children = {}
        for config in self.entry.data["devices"].values():
            child = coordinator.TuyaDevice(self.hass, self.entry, config)
            child.gateway = self.gateway
            self.gateway.sub_devices[config["node_id"]] = child
            self.children[config["node_id"]] = child
            self._devices.append(child)
        self._aux_tasks.append(asyncio.create_task(self.gateway.async_connect()))

    def state(self, cid):
        return honest.device_state(self.children[cid], GRACE)

    def reason(self, cid):
        return honest.device_reason(self.children[cid], self.state(cid))

    def states(self):
        return {cid: self.state(cid) for cid in CIDS}

    async def until(self, predicate, what, timeout=15):
        for _ in range(int(timeout / 0.02)):
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail(f"не дождались: {what}; состояния: {self.states()}")

    async def until_all_online(self, what):
        await self.until(lambda: set(self.states().values()) == {"online"}, what)

    async def assert_obeys(self, cid):
        """Команда из Home Assistant меняет само устройство."""
        wanted = not self.dps[cid]["1"]
        await self.children[cid].set_dp(wanted, "1")
        await self.until(lambda: self.dps[cid]["1"] is wanted, "команда дошла")
        await self.until(
            lambda: not self.children[cid]._command_watch.waiting, "отчёт пришёл"
        )


class Accidents(House):
    async def test_power_cut_home_assistant_wakes_before_the_hub(self):
        self.start_home_assistant()
        await self.until(lambda: self.gateway._last_disconnect_reason, "первая неудача")
        self.assertEqual(self.state(LAMP), "connecting")

        # Окно старта прошло, шлюза всё нет: это уже авария, и причина - шлюз.
        self.fake_time.advance(400)
        await self.until(lambda: self.state(LAMP) == "unavailable", "признали аварию")
        self.assertIn(HOST, self.reason(LAMP))
        self.assertIn("не отвечает", self.reason(LAMP))
        self.children[LAMP]._startup_window_closed()
        self.assertIn(
            (f"{tc.DOMAIN}_{self.children[LAMP].id}", (None,)), ha_stubs.DISPATCH_LOG,
            "сущности обязаны стать «недоступно», а не остаться «неизвестно»",
        )

        await self.hub_on()
        await self.until_all_online("дом поднялся сам")
        await self.assert_obeys(LAMP)

    async def test_hub_reboots_and_forgets_its_children(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")

        await self.hub_off()
        await self.until(lambda: not self.gateway.connected, "обрыв замечен")
        self.assertNotIn("online", self.states().values())
        self.sim.forgotten_cids = set(CIDS)
        await self.hub_on()

        await self.until_all_online("дом поднялся сам")
        for cid in (LAMP, OTHER):
            await self.assert_obeys(cid)

    async def test_hub_is_paired_again_and_every_key_changes(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")

        await self.hub_off()
        self.patch(sim_module, "LOCAL_KEY", NEW_KEY)
        self.cloud.device_list = {
            dev_id: {"id": dev_id, "local_key": NEW_KEY, "node_id": config["node_id"]}
            for dev_id, config in self.config.items()
        }
        await self.hub_on()

        # Настоящая сверка ключей: шлюз отверг старый - взяли новые из облака.
        await self.until(
            lambda: {c["local_key"] for c in self.entry.data["devices"].values()}
            == {NEW_KEY},
            "ключи всей записи обновлены",
        )
        # Запись изменилась - Home Assistant её перезагружает.
        await self.gateway.close()
        self.start_home_assistant()
        await self.until_all_online("дом поднялся с новыми ключами")
        await self.assert_obeys(LAMP)

    async def test_router_gives_the_hub_another_address(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")

        await self.hub_off()
        self.address = NEW_HOST
        await self.hub_on()
        await self.until(lambda: not self.gateway.connected, "обрыв замечен")
        # Шлюз объявил себя с нового адреса (discovery.py).
        await self.gateway.async_apply_new_host(NEW_HOST)

        await self.until_all_online("дом переехал на новый адрес")
        await self.assert_obeys(LAMP)

    async def test_one_device_is_unplugged(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")

        self.sim.offline_cids = {LAMP}
        await self.hub_asked(2)
        self.assertEqual(self.state(LAMP), "online", "один-два отчёта - ещё заминка")
        await self.hub_asked(2)
        self.assertEqual(self.state(LAMP), "hub_offline")
        self.assertIn("проверьте питание", self.reason(LAMP))
        self.assertEqual(self.state(OTHER), "online", "соседи ни при чём")

        self.sim.offline_cids = set()
        await self.hub_asked(1)
        self.assertEqual(self.state(LAMP), "online")
        self.assertEqual(self.reason(LAMP), "")

    async def test_unplugged_device_is_not_blamed_when_the_hub_itself_is_down(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        self.sim.offline_cids = {LAMP}
        await self.hub_asked(4)

        await self.hub_off()
        await self.until(lambda: not self.gateway.connected, "обрыв замечен")
        self.assertNotEqual(self.state(LAMP), "hub_offline")
        self.assertIn("не отвечает", self.reason(LAMP))

    async def test_device_accepts_commands_and_does_nothing(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        lamp = self.children[LAMP]
        self.sim.ignoring_cids = {LAMP}

        await lamp.set_dp(True, "1")
        await lamp._async_check_command()
        self.assertEqual(self.state(LAMP), "online", "один промах - случайность")
        await lamp.set_dp(True, "1")
        await lamp._async_check_command()
        self.assertEqual(self.state(LAMP), "ignoring")
        self.assertIn("не выполнило", self.reason(LAMP))
        self.assertEqual(self.state(OTHER), "online")

        self.sim.ignoring_cids = set()
        await self.assert_obeys(LAMP)
        self.assertEqual(self.state(LAMP), "online", "послушалось - вопрос снят")

    async def test_a_lost_report_is_not_disobedience(self):
        """Лампа включилась, но её отчёт потерялся: на вопрос она отвечает."""
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        lamp = self.children[LAMP]
        self.sim.ignoring_cids = {LAMP}  # отчёта не будет
        for value in (True, False, True):
            await lamp.set_dp(value, "1")
            self.dps[LAMP]["1"] = value  # а лампа послушалась
            await lamp._async_check_command()
            self.assertEqual(lamp._command_watch.unconfirmed, 0)
        self.assertEqual(self.state(LAMP), "online")

    async def test_wrong_language_command_is_noticed(self):
        """Кондиционеры 18.12: «on» вместо True принято и не выполнено, а
        шлюз после перепривязки о выключателе вообще ничего не говорит."""
        await self.hub_on()
        del self.dps[LAMP]["1"]
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        self.sim.ignoring_cids = {LAMP}
        for _ in range(2):
            await self.children[LAMP].set_dp("on", "1")
            await self.children[LAMP]._async_check_command()
        self.assertEqual(self.state(LAMP), "ignoring")

    async def test_a_working_house_is_not_accused(self):
        """Весь дом разом туда-обратно: никого не подозреваем и не переспрашиваем."""
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        switches = [cid for cid in CIDS if isinstance(self.dps[cid].get("1"), bool)]
        for value in (True, False, True):
            await asyncio.gather(
                *(self.children[cid].set_dp(value, "1") for cid in switches)
            )
        for cid in switches:
            await self.until(
                lambda: not self.children[cid]._command_watch.waiting, "отчёты пришли"
            )
            self.assertIsNone(self.children[cid]._unsub_command_check)
            self.assertIs(self.dps[cid]["1"], True)
        self.assertEqual(set(self.states().values()), {"online"})

    async def test_connection_lost_while_the_command_waits_its_turn(self):
        """Стенд, 21.12: вместо «нет связи» вылетало внутреннее исключение."""
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        lamp = self.children[LAMP]
        pacer = lamp._interface.command_pacer
        real_turn = pacer.turn

        async def turn():
            answered = await real_turn()
            lamp._interface = None
            return answered

        pacer.turn = turn
        with self.assertRaises(ConnectionError):
            await lamp.set_dp(True, "1")
        self.assertFalse(lamp._command_watch.waiting)

    async def test_lost_connection_is_not_disobedience(self):
        await self.hub_on()
        self.start_home_assistant()
        await self.until_all_online("дом работает")
        lamp = self.children[LAMP]
        self.sim.ignoring_cids = {LAMP}
        for _ in range(3):
            await lamp.set_dp(True, "1")
            await self.hub_off()
            await self.until(lambda: not lamp.connected, "обрыв замечен")
            self.assertFalse(lamp._command_watch.waiting)
            await self.hub_on()
            await self.until_all_online("дом поднялся сам")
        self.assertFalse(lamp.commands_ignored)


class Accidents35(Accidents):
    """То же на протоколе 3.5 (шлюзы X5)."""

    PROTOCOL = "3.5"


class WhichCommandsCanBeChecked(unittest.TestCase):
    def watch(self, *platforms):
        return honest.CommandWatch(
            honest.confirmable_dps(
                [{"id": str(i + 1), "platform": p} for i, p in enumerate(platforms)]
            )
        )

    def test_a_pulse_is_not_a_disobeyed_command(self):
        """Ворота, замок, кнопка: датапоинт падает обратно сам."""
        watch = self.watch("cover", "lock", "button")
        watch.sent({"1": True, "2": True, 3: True})
        self.assertFalse(watch.waiting)

    def test_only_on_and_off_are_checked(self):
        watch = self.watch("climate")
        watch.sent({"1": 24})
        watch.sent({"1": "cool"})
        self.assertFalse(watch.waiting)

    def test_another_spelling_of_on_counts_as_done(self):
        watch = self.watch("climate")
        for command, report in ((True, "ON"), ("on", True), (1, True)):
            watch.sent({"1": command})
            self.assertTrue(watch.waiting)
            watch.reported({"1": report})
            self.assertFalse(watch.waiting)

    def test_switching_off_the_unknown_proves_nothing(self):
        """Устройство могло быть уже выключено - сообщать ему нечего."""
        watch = self.watch("climate")
        watch.sent({"1": False})
        self.assertFalse(watch.waiting)
        watch.reported({"1": True})
        watch.sent({"1": False})
        self.assertTrue(watch.waiting)


if __name__ == "__main__":
    unittest.main()
