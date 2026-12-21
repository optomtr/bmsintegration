"""Команды панели, заменяющие меню «Настроить» Home Assistant.

Владелец: «нам постоянно приходится пользоваться этим разделом… абсолютно все
с этого меню перенести в наш интерфейс, просто и понятно». Правка одного
датчика там требовала пройти по очереди формы ВСЕХ сущностей устройства.

Здесь - правка устройства и любой его сущности напрямую. Поля берутся из тех
же схем, что и у мастера (config_flow.platform_schema), поэтому новый параметр
платформы появляется в панели сам. Добавление устройств, учётная запись и
облачный замок идут самим мастером: панель показывает его шаги у себя.

Ключи и секреты отсюда в браузер не уходят: форма говорит только, есть ли в
облаке ключ новее, а пустое поле означает «оставить прежний».
"""

from __future__ import annotations

import copy
import functools
import logging
import time
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.const import (
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_ID,
    CONF_PLATFORM,
    CONF_SCAN_INTERVAL,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from .const import (
    ATTR_UPDATED_AT,
    CONF_DEVICE_SLEEP_TIME,
    CONF_DPS_STRINGS,
    CONF_ENABLE_DEBUG,
    CONF_GATEWAY_ID,
    CONF_LOCAL_KEY,
    CONF_MANUAL_DPS,
    CONF_OFFSET,
    CONF_PROTOCOL_VERSION,
    CONF_RESET_DPIDS,
    CONF_SCALING,
    DOMAIN,
    PLATFORMS,
)

_LOGGER = logging.getLogger(__name__)

LANGUAGE = "ru"

# Поля устройства, которые форма показывает и принимает. Ключ - отдельно.
DEVICE_FIELDS = (
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_PROTOCOL_VERSION,
    CONF_SCAN_INTERVAL,
    CONF_MANUAL_DPS,
    CONF_RESET_DPIDS,
    CONF_DEVICE_SLEEP_TIME,
    CONF_ENABLE_DEBUG,
)

# Правка только этих полей применяется к живому датчику без перезагрузки
# записи: поправить показание не должно стоить переподключения всего дома.
LIVE_SENSOR_FIELDS = {CONF_SCALING, CONF_OFFSET}


class SetupError(Exception):
    """Правку нельзя выполнить; текст показывается человеку как есть."""

    def __init__(self, text: str, code: str = "invalid") -> None:
        super().__init__(text)
        self.code = code


# --------------------------------------------------------------------------- #
# Чистые функции
# --------------------------------------------------------------------------- #
def dp_of(line: str) -> str:
    """«2 ( code: x , value: 7 )» -> «2»."""
    return str(line).split(" ", 1)[0]


def dp_options(config: dict, live: dict[str, Any]) -> list[str]:
    """Датапоинты устройства в том виде, который понимают схемы платформ.

    К сохранённому списку добавляется то, что устройство сообщает сейчас, и то,
    на что уже ссылаются сущности: иначе датчик с датапоинтом, которого не было
    при добавлении, нельзя было бы даже открыть.
    """
    lines = {dp_of(line): str(line) for line in config.get(CONF_DPS_STRINGS) or []}
    for dp, value in (live or {}).items():
        lines.setdefault(str(dp), f"{dp} ( value: {value} )")
    for entity in config.get(CONF_ENTITIES) or []:
        for key, value in entity.items():
            if (key == CONF_ID or key.endswith("_dp")) and str(value).isdigit():
                lines.setdefault(str(value), f"{value} ( value: ? )")
    return sorted(
        lines.values(),
        key=lambda i: (not dp_of(i).isdigit(), int(dp_of(i)) if dp_of(i).isdigit() else 0),
    )


def find_entity(config: dict, platform: str, dp: str) -> dict | None:
    """Настройки сущности устройства по платформе и датапоинту."""
    for entity in config.get(CONF_ENTITIES) or []:
        if entity.get(CONF_PLATFORM) == platform and str(entity.get(CONF_ID)) == str(dp):
            return entity
    return None


def schema_keys(schema: vol.Schema) -> set[str]:
    return {str(key.schema if hasattr(key, "schema") else key) for key in schema.schema}


def schema_defaults(schema: vol.Schema) -> dict[str, Any]:
    """Значения, которые схема подставляет сама, если поле не прислали."""
    found = {}
    for key in schema.schema:
        default = getattr(key, "default", None)
        if callable(default):
            found[str(key.schema)] = default()
    return found


def without_new_defaults(old: dict, clean: dict, defaults: dict) -> dict:
    """Не записывать умолчания, которых у сущности не было.

    Схема дописывает их к каждой правке. У датчика это ничего не меняет, но
    делало бы «изменённым» всё подряд: сдвинул запятую - переподключился дом.
    """
    return {
        k: v for k, v in clean.items()
        if k in old or k not in defaults or v != defaults[k]
    }


def merged_entity(old: dict | None, clean: dict, keys: set[str]) -> dict:
    """Новые настройки сущности: поля формы - из формы, остальное - как было.

    Панель и сама интеграция хранят у сущности то, чего в форме нет: калибровку
    цвета, ручные точки, значок. Правка масштаба не должна их стирать.
    """
    kept = {k: v for k, v in (old or {}).items() if k not in keys}
    return {**kept, **clean}


def changed_fields(old: dict, new: dict) -> set[str]:
    return {k for k in set(old) | set(new) if old.get(k) != new.get(k)}


def readable_invalid(err: Exception, labels: dict[str, str]) -> str:
    """Ошибка проверки словами: какое поле и что не так."""
    errors = getattr(err, "errors", None) or [err]
    parts = []
    for item in errors:
        path = getattr(item, "path", None) or []
        name = str(path[0]) if path else ""
        text = str(getattr(item, "msg", None) or item)
        for english, russian in (
            ("expected float", "нужно число"),
            ("expected int", "нужно целое число"),
            ("required key not provided", "поле обязательно"),
            ("value must be at least", "значение не меньше"),
            ("value must be at most", "значение не больше"),
            ("not a valid option", "такого варианта нет"),
        ):
            text = text.replace(english, russian)
        parts.append(f"{labels.get(name) or name}: {text}" if name else text)
    return "; ".join(parts)


# --------------------------------------------------------------------------- #
# Home Assistant
# --------------------------------------------------------------------------- #
def _serialize(schema: vol.Schema) -> list[dict]:
    """Поля схемы в том же виде, в каком их получает мастер в браузере."""
    try:
        # Ядро с 2026.11 перешло на probatio; прежней библиотеки там нет.
        from probatio import to_field_list as convert
    except ImportError:
        from voluptuous_serialize import convert

    return convert(schema, custom_serializer=cv.custom_serializer)


def _find(hass: HomeAssistant, dev_id: str):
    """(запись, настройки устройства)."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        config = (entry.data.get(CONF_DEVICES) or {}).get(dev_id)
        if config is not None:
            return entry, config
    raise SetupError("Устройство не найдено в настройках", "not_found")


def _live_values(hass: HomeAssistant, dev_id: str) -> dict[str, Any]:
    from .websocket import _dps_values, _entries, _running_index

    for _entry_id, data in _entries(hass):
        for device in _running_index(data).values():
            if device.id == dev_id:
                return _dps_values(device)
    return {}


async def _labels(hass: HomeAssistant) -> dict[str, str]:
    """Подписи мастера на русском, без общего префикса."""
    prefix = f"component.{DOMAIN}.options."
    found = await async_get_translations(hass, LANGUAGE, "options", [DOMAIN])
    return {k[len(prefix):]: v for k, v in found.items() if k.startswith(prefix)}


def _field_labels(labels: dict[str, str]) -> dict[str, str]:
    prefix = "step.configure_entity.data."
    return {k[len(prefix):]: v for k, v in labels.items() if k.startswith(prefix)}


async def _device_class_labels(hass: HomeAssistant, platform: str) -> dict[str, str]:
    """Названия классов устройства - из самого Home Assistant."""
    prefix = f"component.{platform}.entity_component."
    found = await async_get_translations(hass, LANGUAGE, "entity_component", [platform])
    return {
        key[len(prefix):-len(".name")]: value
        for key, value in found.items()
        if key.startswith(prefix) and key.endswith(".name") and key.count(".") == 4
    }


def _store(hass: HomeAssistant, entry, mutate, *, without_reload: bool = False) -> None:
    """Записать правку; запись перезагрузится сама, если не просили иначе."""
    data = copy.deepcopy(dict(entry.data))
    mutate(data[CONF_DEVICES])
    stamp = str(int(time.time() * 1000))
    data[ATTR_UPDATED_AT] = stamp
    if without_reload:
        from . import _applied_without_reload

        _applied_without_reload[entry.entry_id] = stamp
    hass.config_entries.async_update_entry(entry, data=data)


def _registered(hass: HomeAssistant, entry, dev_id: str, platform: str, dp: str) -> list:
    """Записи реестра этой сущности и того, что она завела себе сама."""
    unique = f"local_{dev_id}_{dp}"
    own = []
    for reg in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if reg.unique_id == unique and reg.domain == platform:
            own.append(reg)
        elif platform == "cover" and reg.unique_id == f"{unique}_calibrate":
            own.append(reg)
    return own


def _live_sensor(hass: HomeAssistant, entry, dev_id: str, dp: str):
    component = hass.data.get("sensor")
    for reg in _registered(hass, entry, dev_id, "sensor", dp):
        entity = component.get_entity(reg.entity_id) if component is not None else None
        if entity is not None:
            return entity
    return None


async def _entity_schema(hass, config: dict, platform: str, dps: list[str], create: bool):
    from .config_flow import platform_schema

    if create:
        used = {str(e.get(CONF_ID)) for e in config.get(CONF_ENTITIES) or []}
        dps_free = [line for line in dps if dp_of(line) not in used]
        schema = await platform_schema(hass, platform, dps, True)
        # Главный датапоинт новой сущности - только свободный, остальные поля
        # могут ссылаться и на занятые (термостат и его датчик).
        from .config_flow import col_to_select

        return vol.Schema({
            key: col_to_select(dps_free, is_dps=True) if str(key) == CONF_ID else value
            for key, value in schema.schema.items()
        })
    return await platform_schema(hass, platform, dps, False)


def _who(connection) -> str:
    return connection.user.name if connection.user else "?"


def _answers(func):
    """Общий ответ на отказ: причина словами, а не «неизвестная ошибка»."""

    @functools.wraps(func)
    async def wrapper(hass: HomeAssistant, connection, msg: dict) -> None:
        try:
            connection.send_result(msg["id"], await func(hass, connection, msg))
        except SetupError as err:
            connection.send_error(msg["id"], err.code, str(err))
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Панель: %s не выполнено", msg.get("type"))
            connection.send_error(msg["id"], "failed", str(err) or type(err).__name__)

    return wrapper


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/setup/labels"})
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_labels(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Подписи мастера и список типов сущностей."""
    return {
        "labels": await _labels(hass),
        "platforms": [str(getattr(p, "value", p)) for p in PLATFORMS.values()],
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/setup/entity_form",
        vol.Required("device_id"): str,
        vol.Required("platform"): str,
        vol.Optional("dp"): vol.Any(str, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_entity_form(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Поля одной сущности. Без dp - форма новой."""
    _entry, config = _find(hass, msg["device_id"])
    platform, dp = msg["platform"], msg.get("dp")
    if platform not in {str(getattr(p, "value", p)) for p in PLATFORMS.values()}:
        raise SetupError(f"Неизвестный тип сущности: {platform}")
    entity = None
    if dp is not None:
        entity = find_entity(config, platform, dp)
        if entity is None:
            raise SetupError("Такой сущности у устройства нет", "not_found")
    live = _live_values(hass, msg["device_id"])
    dps = dp_options(config, live)
    schema = await _entity_schema(hass, config, platform, dps, entity is None)
    return {
        "fields": _serialize(schema),
        "values": {k: v for k, v in (entity or {}).items() if k in schema_keys(schema)},
        "live": live,
        "device_classes": await _device_class_labels(hass, platform),
        "last": bool(entity) and len(config.get(CONF_ENTITIES) or []) == 1,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/setup/entity_save",
        vol.Required("device_id"): str,
        vol.Required("platform"): str,
        vol.Optional("dp"): vol.Any(str, None),
        vol.Required("values"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_entity_save(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Сохранить одну сущность, не трогая остальные."""
    from .config_flow import strip_dps_values

    dev_id, platform, dp = msg["device_id"], msg["platform"], msg.get("dp")
    entry, config = _find(hass, dev_id)
    create = dp is None
    old = None if create else find_entity(config, platform, dp)
    if not create and old is None:
        raise SetupError("Такой сущности у устройства нет", "not_found")

    dps = dp_options(config, _live_values(hass, dev_id))
    schema = await _entity_schema(hass, config, platform, dps, create)
    try:
        clean = schema(dict(msg["values"]))
    except vol.Invalid as err:
        raise SetupError(readable_invalid(err, _field_labels(await _labels(hass)))) from err
    clean = strip_dps_values(clean, dps)
    if old is not None and platform == "sensor":
        edited = without_new_defaults(old, clean, schema_defaults(schema))
        if changed_fields(old, merged_entity(old, edited, schema_keys(schema))) <= LIVE_SENSOR_FIELDS:
            clean = edited
    new = merged_entity(old, clean, schema_keys(schema))
    new[CONF_PLATFORM] = platform
    new[CONF_ID] = clean[CONF_ID] if create else old[CONF_ID]
    dp = str(new[CONF_ID])

    changed = changed_fields(old or {}, new)
    if not changed:
        return {"ok": True, "changed": False, "dp": dp}

    def mutate(devices: dict) -> None:
        entities = devices[dev_id][CONF_ENTITIES]
        if create:
            entities.append(new)
            return
        for index, item in enumerate(entities):
            if item.get(CONF_PLATFORM) == platform and str(item.get(CONF_ID)) == dp:
                entities[index] = new

    sensor = None
    if platform == "sensor" and not create and changed <= LIVE_SENSOR_FIELDS:
        sensor = _live_sensor(hass, entry, dev_id, dp)
    _LOGGER.warning(
        "Панель: %s сущность %s (DP %s) устройства %s: %s (пользователь %s)",
        "добавлена" if create else "изменена", platform, dp, dev_id,
        ", ".join(sorted(changed)), _who(connection),
    )
    if not create and CONF_FRIENDLY_NAME in changed:
        # Имя, заданное когда-то в самом Home Assistant, перекрывало бы новое:
        # человек переименовал - а на экране осталось прежнее.
        registry = er.async_get(hass)
        for reg in _registered(hass, entry, dev_id, platform, dp):
            if reg.name and reg.domain == platform:
                registry.async_update_entity(reg.entity_id, name=None)
    _store(hass, entry, mutate, without_reload=sensor is not None)
    if sensor is not None:
        sensor._config = new
        sensor.status_updated()
        sensor.async_write_ha_state()
    return {"ok": True, "changed": True, "dp": dp, "reload": sensor is None}


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/setup/entity_remove",
        vol.Required("device_id"): str,
        vol.Required("platform"): str,
        vol.Required("dp"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_entity_remove(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Убрать одну сущность устройства."""
    dev_id, platform, dp = msg["device_id"], msg["platform"], msg["dp"]
    entry, config = _find(hass, dev_id)
    if find_entity(config, platform, dp) is None:
        raise SetupError("Такой сущности у устройства нет", "not_found")
    if len(config[CONF_ENTITIES]) == 1:
        raise SetupError(
            "Это единственная сущность устройства. Чтобы убрать само устройство, "
            "нажмите «Убрать» в его карточке."
        )
    _LOGGER.warning(
        "Панель: удалена сущность %s (DP %s) устройства %s (пользователь %s)",
        platform, dp, dev_id, _who(connection),
    )
    registry = er.async_get(hass)
    for reg in _registered(hass, entry, dev_id, platform, dp):
        registry.async_remove(reg.entity_id)

    def mutate(devices: dict) -> None:
        devices[dev_id][CONF_ENTITIES] = [
            item for item in devices[dev_id][CONF_ENTITIES]
            if not (item.get(CONF_PLATFORM) == platform and str(item.get(CONF_ID)) == dp)
        ]

    _store(hass, entry, mutate)
    return {"ok": True}


def _device_schema() -> vol.Schema:
    from .config_flow import options_schema

    return vol.Schema({
        key: value for key, value in options_schema([]).schema.items()
        if str(key) in DEVICE_FIELDS
    })


def _cloud_key(hass: HomeAssistant, entry, dev_id: str) -> str | None:
    runtime = (hass.data.get(DOMAIN) or {}).get(entry.entry_id)
    cloud = getattr(runtime, "cloud_data", None)
    return ((getattr(cloud, "device_list", None) or {}).get(dev_id) or {}).get(CONF_LOCAL_KEY)


def children_on_host(entry, dev_id: str) -> list[str]:
    """Дочерние устройства хаба, записанные на тот же адрес."""
    devices = entry.data[CONF_DEVICES]
    host = devices[dev_id].get(CONF_HOST)
    return [
        other for other, config in devices.items()
        if other != dev_id
        and config.get(CONF_GATEWAY_ID) == dev_id
        and config.get(CONF_HOST) == host
    ]


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/setup/device_form", vol.Required("device_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_device_form(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Параметры подключения устройства. Ключ не передаётся - только признаки."""
    entry, config = _find(hass, msg["device_id"])
    cloud_key = _cloud_key(hass, entry, msg["device_id"])
    return {
        "fields": _serialize(_device_schema()),
        "values": {k: config[k] for k in DEVICE_FIELDS if config.get(k) is not None},
        "has_key": bool(config.get(CONF_LOCAL_KEY)),
        "newer_key_in_cloud": bool(cloud_key) and cloud_key != config.get(CONF_LOCAL_KEY),
        "children": len(children_on_host(entry, msg["device_id"])),
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/setup/device_save",
        vol.Required("device_id"): str,
        vol.Required("values"): dict,
        vol.Optional("new_key"): vol.Any(str, None),
        vol.Optional("use_cloud_key", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_device_save(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Сохранить параметры подключения устройства."""
    from .config_flow import merge_dps_manual_strings

    dev_id = msg["device_id"]
    entry, config = _find(hass, dev_id)
    schema = _device_schema()
    try:
        clean = schema(dict(msg["values"]))
    except vol.Invalid as err:
        labels = {
            k.removeprefix("step.configure_device.data."): v
            for k, v in (await _labels(hass)).items()
        }
        raise SetupError(readable_invalid(err, labels)) from err
    for name, text in ((CONF_FRIENDLY_NAME, "Название"), (CONF_HOST, "IP-адрес")):
        clean[name] = str(clean.get(name) or "").strip()
        if not clean[name]:
            raise SetupError(f"{text}: поле обязательно")

    key = (msg.get("new_key") or "").strip()
    if not key and msg["use_cloud_key"]:
        key = _cloud_key(hass, entry, dev_id) or ""

    new = {k: v for k, v in config.items() if k not in DEVICE_FIELDS} | clean
    if key:
        new[CONF_LOCAL_KEY] = key
    if clean.get(CONF_MANUAL_DPS):
        new[CONF_DPS_STRINGS] = merge_dps_manual_strings(
            clean[CONF_MANUAL_DPS], list(config.get(CONF_DPS_STRINGS) or [])
        )
    changed = changed_fields(dict(config), new)
    if not changed:
        return {"ok": True, "changed": False}

    # Новый адрес хаба - новый адрес и всех, кто за ним: иначе хаб переехал бы
    # один, а его устройства продолжили бы стучаться по старому.
    children = children_on_host(entry, dev_id) if CONF_HOST in changed else []

    def mutate(devices: dict) -> None:
        devices[dev_id] = new
        for child in children:
            devices[child][CONF_HOST] = clean[CONF_HOST]

    _LOGGER.warning(
        "Панель: изменено устройство %s: %s (пользователь %s)",
        dev_id, ", ".join(sorted(changed)), _who(connection),
    )
    _store(hass, entry, mutate)
    return {"ok": True, "changed": True, "children": len(children)}


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/setup/export_template", vol.Required("device_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
@_answers
async def ws_export_template(hass: HomeAssistant, connection, msg: dict) -> dict:
    """Сохранить набор сущностей устройства шаблоном для таких же изделий."""
    from .core.helpers import templates

    _entry, config = _find(hass, msg["device_id"])
    name = config.get(CONF_FRIENDLY_NAME) or msg["device_id"]
    _LOGGER.warning(
        "Панель: сохранён шаблон «%s» (пользователь %s)", name, _who(connection)
    )
    await hass.async_add_executor_job(
        templates.export_config, copy.deepcopy(dict(config)), name
    )
    return {"ok": True, "name": name}


COMMANDS: tuple[Any, ...] = (
    ws_labels,
    ws_entity_form,
    ws_entity_save,
    ws_entity_remove,
    ws_device_form,
    ws_device_save,
    ws_export_template,
)
