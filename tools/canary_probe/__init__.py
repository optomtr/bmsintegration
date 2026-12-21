"""Зонд канарейки: что интеграция показала на этом ядре Home Assistant.

Ставится только на стенд tools/core_canary.py. После запуска ядра ждёт, пока
устройства подключатся, переключает одну лампу через обычную службу (команда
проходит весь путь до симулятора и обратно) и пишет итог в canary.json - без
входа в Home Assistant и без сети.
"""

import asyncio
import inspect
import json

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.helpers import entity_registry as er

DOMAIN = "canary_probe"
TARGET = "bms_integration"
SETTLE_SECONDS = 25


async def _menu(hass, registry):
    """Меню панели (setup_ws) на настоящих схемах этого ядра.

    Открыть форму каждой сущности, завести датчик, поправить масштаб на ходу,
    удалить. Команды вызываются без обёртки соединения: проверяется дело, а не
    вход в Home Assistant.
    """
    from custom_components.bms_integration import setup_ws

    class Connection:
        user = None

    async def call(command, **msg):
        return await inspect.unwrap(command)(hass, Connection(), msg)

    steps, forms = {}, 0
    entry = hass.config_entries.async_entries(TARGET)[0]
    for dev_id, config in entry.data["devices"].items():
        for entity in config["entities"]:
            form = await call(setup_ws.ws_entity_form, device_id=dev_id,
                              platform=entity["platform"], dp=str(entity["id"]))
            json.dumps(form["fields"], default=str)
            forms += bool(form["fields"])
        device = await call(setup_ws.ws_device_form, device_id=dev_id)
        steps["ключ не уходит в браузер"] = config["local_key"] not in json.dumps(device, default=str)
    steps["форм открыто"] = forms

    dev_id, dp = next(
        (d, str(e["current_temperature_dp"]))
        for d, c in entry.data["devices"].items() for e in c["entities"]
        if e["platform"] == "climate" and e.get("current_temperature_dp")
    )
    new = {"id": dp, "friendly_name": "Проба", "unit_of_measurement": "°C", "scaling": 0.01}
    added = await call(setup_ws.ws_entity_save, device_id=dev_id, platform="sensor", dp=None, values=new)
    await asyncio.sleep(8)
    unique = f"local_{dev_id}_{dp}"
    entity_id = registry.async_get_entity_id("sensor", TARGET, unique)
    before = hass.states.get(entity_id).state if entity_id else None
    new.pop("id")
    saved = await call(setup_ws.ws_entity_save, device_id=dev_id, platform="sensor", dp=dp,
                       values={**new, "scaling": 0.1})
    after = hass.states.get(entity_id).state if entity_id else None
    steps["датчик добавлен"] = added["changed"] and before not in (None, "unknown", "unavailable")
    steps["масштаб сразу, без перезагрузки"] = (
        saved["reload"] is False and before != after and abs(float(after) - 10 * float(before)) < 0.1
    )
    steps["показание"] = f"{before} -> {after}"
    await call(setup_ws.ws_entity_remove, device_id=dev_id, platform="sensor", dp=dp)
    steps["датчик удалён"] = registry.async_get_entity_id("sensor", TARGET, unique) is None
    return steps


async def async_setup(hass, config):
    async def _report(_event=None):
        await asyncio.sleep(SETTLE_SECONDS)
        registry = er.async_get(hass)
        entities = [e for e in registry.entities.values() if e.platform == TARGET]
        states = {
            e.entity_id: (state.state if (state := hass.states.get(e.entity_id)) else None)
            for e in entities
        }
        result = {
            "entries": {
                entry.title: str(entry.state).rsplit(".", 1)[-1].lower()
                for entry in hass.config_entries.async_entries(TARGET)
            },
            "states": states,
            "command": None,
        }
        try:
            result["menu"] = await _menu(hass, registry)
        except Exception as ex:  # noqa: BLE001 - итог пишем в любом случае
            result["menu"] = {"ошибка": repr(ex), "выполнено": False}
        await asyncio.sleep(8)
        light = next(
            (eid for eid, st in sorted(states.items()) if eid.startswith("light.") and st in ("on", "off")),
            None,
        )
        if light:
            before = states[light]
            service = "turn_off" if before == "on" else "turn_on"
            try:
                await hass.services.async_call("light", service, {"entity_id": light}, blocking=True)
                await asyncio.sleep(3)
                after = hass.states.get(light).state
                result["command"] = {"entity": light, "before": before, "after": after, "ok": after != before}
            except Exception as ex:  # noqa: BLE001 - итог пишем в любом случае
                result["command"] = {"entity": light, "before": before, "error": repr(ex), "ok": False}

        def _write():
            with open(hass.config.path("canary.json"), "w", encoding="utf-8") as fh:
                json.dump(result, fh, ensure_ascii=False, indent=1)

        await hass.async_add_executor_job(_write)

    # Слушатель - сама сопрограмма: обычную функцию без @callback ядро
    # выполняет в потоке, а создавать задачи оттуда нельзя.
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _report)
    return True
