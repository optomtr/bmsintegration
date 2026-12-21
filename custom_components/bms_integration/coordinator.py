"""Tuya Device API"""

from __future__ import annotations
import asyncio
import errno
import json
import logging
import re
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple


from homeassistant.core import HomeAssistant, CALLBACK_TYPE, callback, State
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import (
    CONF_ID,
    CONF_DEVICES,
    CONF_HOST,
    CONF_DEVICE_ID,
    CONF_PLATFORM,
    Platform,
)
from homeassistant.components import persistent_notification
from homeassistant.helpers.event import async_track_time_interval, async_call_later
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    dispatcher_send,
)

from .core.cloud_api import TuyaCloudApi
from .core.pytuya import (
    ContextualLogger,
    HEARTBEAT_INTERVAL,
    TIMEOUT_CONNECT,
    SubdeviceState,
    TuyaListener,
    TuyaProtocol,
    connect as pytuya_connect,
)
from .core.pytuya.parser import DecodeError

from .honest_state import (
    CONFIRM_DELAY,
    HUB_OFFLINE_REPORTS,
    CommandWatch,
    confirmable_dps,
)
from .const import (
    ATTR_UPDATED_AT,
    DEFAULT_GRACE_PERIOD,
    DEFAULT_STARTUP_GRACE,
    OPT_GRACE_PERIOD,
    OPT_STARTUP_GRACE,
    CONF_GATEWAY_ID,
    CONF_LOCAL_KEY,
    CONF_NODE_ID,
    CONF_NO_CLOUD,
    CONF_TUYA_IP,
    DATA_DISCOVERY,
    DOMAIN,
    DeviceConfig,
    RESTORE_STATES,
)

_LOGGER = logging.getLogger(__name__)
RECONNECT_INTERVAL = timedelta(seconds=5)
# Keep entities available while a device is in a short reconnect window. This
# filters Wi-Fi micro-outages from HA history without hiding longer outages.
# Значения по умолчанию; на установку переопределяются в настройках записи
# (см. OPT_GRACE_PERIOD / OPT_STARTUP_GRACE), поэтому читаются через свойства.
AVAILABILITY_GRACE_PERIOD = DEFAULT_GRACE_PERIOD
STARTUP_AVAILABILITY_GRACE_PERIOD = DEFAULT_STARTUP_GRACE
RECONNECT_BACKOFF_SECONDS = (1, 2, 5, 10, 20, 30, 60)
# Пока шлюз не подключился, стоит вся установка: его дети сами не
# подключаются и ждут его. Поэтому шлюзу нельзя разгоняться до двухминутной
# паузы между попытками, как обычному устройству.
#
# На объекте это стоило суток простоя. Шлюз пускал к себе только короткими
# окнами: опрос раз в 5 секунд входил почти сразу, а интеграция с шагом в две
# минуты (60 с потолка, удвоенные за долгую недоступность) в эти окна не
# попадала часами. Дом поднялся не потому, что починили шлюз, а потому что
# попытку сделали в нужную секунду.
GATEWAY_RECONNECT_MAX_SECONDS = 15
# Лежащий шлюз спрашивать часто стоит недолго. Дальше это уже не помощь, а шум:
# на объекте два мёртвых хаба дали 156 записей в журнал доступности за 23
# минуты - около 5000 в сутки, при том что журнал ротируется на 2 МиБ и
# настоящая диагностика из него вытесняется.
GATEWAY_FAST_RETRY_WINDOW = 300
GATEWAY_RECONNECT_SLOW_SECONDS = 60
# Одно и то же событие с той же причиной пишется в журнал не чаще этого.
AVAILABILITY_REPEAT_INTERVAL = 300.0
# Сколько разных событий одного устройства помним для отсева повторов.
AVAILABILITY_REPORT_MEMORY = 16
# Не больше стольких записей одного устройства в час, что бы с ним ни было.
AVAILABILITY_REPORTS_PER_HOUR = 20
_NUMBERS = re.compile(r"\d+")
# Пауза между фоновыми сверками состояния. Интеграция живёт на «толчках» от
# устройств, периодического опроса нет ни у одного устройства на объекте
# (scan_interval = 0 у всех 238). Потерянный толчок означает неверный показ
# НАВСЕГДА - а этот хаб, как записано ниже, состаривает записи о детях в своей
# LAN-таблице. Медленный обход по кругу лечит такие расхождения сам, по одному
# устройству за раз, чтобы не толкаться в очереди на общей рации.
BACKGROUND_VERIFY_SPACING = 5.0
# Сколько шлюз должен не подключаться, прежде чем сказать об этом человеку.
# Перезагрузить железку по питанию интеграция не может - это единственное,
# что тут остаётся сделать руками, и молчать об этом нельзя.
GATEWAY_DOWN_NOTIFY_SECONDS = 15 * 60
# How many commands in a row must fail before the shared transport is judged
# broken. A gateway socket carries every sub-device behind it, so a single
# child that stopped answering must not be able to reconnect the whole hub.
COMMAND_FAILURES_BEFORE_RESET = 3
# Насколько свежим должен быть удачный обмен по общему сокету, чтобы считать
# шлюз живым, а не сломанным. Занятый шлюз отвечает соседям, пока наши ответы
# стоят в очереди; мёртвый молчит всем.
TRANSPORT_ALIVE_WINDOW = 10.0
# Через сколько после неподтверждённой команды спросить у устройства настоящее
# состояние. Пауза нужна, чтобы шлюз успел разгрести очередь: спрашивать сразу
# - значит добавить свой запрос в ту же пробку.
STATUS_VERIFY_DELAY = 6.0
# The cloud is only a helper for key rotation, and a rotated key is rare. Ask
# at most this often per device so an unreachable device cannot turn into a
# steady stream of cloud requests.
CLOUD_KEY_REFRESH_INTERVAL = 3600.0

# Хаб принял TCP-соединение и оборвал его, не ответив на рукопожатие. Так ведёт
# себя устройство с протоколом 3.4/3.5, которому предъявили старый local_key:
# после перепривязки в Smart Life ключ меняется у хаба и у всех, кто за ним.
# Один обрыв - ещё не довод (занятый хаб тоже рвёт соединения), два подряд без
# единого удачного обмена между ними - повод сверить ключи с облаком.
KEY_REJECTIONS_BEFORE_SWEEP = 2
# Сверка - это запрос в облако за всю запись сразу. Если облако ответило теми же
# ключами, дело не в ключе, и спрашивать снова незачем: паузы растут до суток.
KEY_SWEEP_BACKOFF = (900.0, 3600.0, 21600.0, 86400.0)
# entry_id -> (когда сверяли, сколько раз подряд впустую). На уровне модуля:
# запись перезагружается после каждой удачной сверки, а счёт должен пережить
# перезагрузку.
_KEY_SWEEPS: dict[str, tuple[float, int]] = {}
AVAILABILITY_REPORT_FILE = "bms_integration_availability.jsonl"
# The report is a troubleshooting aid, not an archive: rotate it so a
# flapping device cannot fill the (often SD-card) disk over months.
AVAILABILITY_REPORT_MAX_BYTES = 2 * 1024 * 1024
# A gateway may leave its TCP socket open after its Zigbee service has stopped.
# Probe the gateway periodically so that a stale session is re-created instead
# of leaving its sub-devices apparently available but unable to receive commands.
GATEWAY_WATCHDOG_INTERVAL = timedelta(seconds=30)
GATEWAY_WATCHDOG_STAGGER_SECONDS = 0.5
# A single missed status reply must not tear down an otherwise healthy session.
GATEWAY_WATCHDOG_FAILURE_THRESHOLD = 2
# Дочернее устройство, не отдавшее датапоинты при подключении, переспрашивается
# с нарастающей паузой: сразу после старта - часто, дальше редко, чтобы десятки
# спящих датчиков не превратились в постоянный поток запросов к общему шлюзу.
EMPTY_STATUS_RETRY_FIRST = 60
EMPTY_STATUS_RETRY_MAX = 600
# Subdevice: Offline events before disconnecting the device, around 5 minutes.
# int(): HEARTBEAT_INTERVAL is a float, so "//" yielded a float that never
# compared equal to the integer offline counter.
MIN_OFFLINE_EVENTS = int(5 * 60 // HEARTBEAT_INTERVAL)
# Cap for the reconnect loop's idle poll (waiting for a gateway to come back,
# or for a sub-device the gateway reports as offline).
RECONNECT_IDLE_MAX_SECONDS = 30.0


def _idle_wait(waits: int) -> float:
    """Backoff for a reconnect loop that is only waiting on a precondition."""
    return min(RECONNECT_IDLE_MAX_SECONDS, float(2 ** min(waits - 1, 5)))


class HassLocalTuyaData(NamedTuple):
    """LocalTuya data stored in homeassistant data object."""

    cloud_data: TuyaCloudApi
    devices: dict[str, TuyaDevice]
    # Замки, которыми управляют только через облако (cloud_lock.CloudLocks).
    cloud_locks: Any = None
    # Устройства, не запущенные из-за чужого хаба на их адресе: id -> id хаба,
    # которому адрес отдан (см. __init__._host_owners).
    parked: Any = None


class TuyaDevice(TuyaListener, ContextualLogger):
    """Cache wrapper for pytuya.TuyaInterface."""

    # Сокет открыт, но устройство ещё ни разу не ответило (см.
    # KEY_REJECTIONS_BEFORE_SWEEP).
    _handshake_pending = False
    _key_rejections = 0
    _task_key_sweep: asyncio.Task | None = None
    # Выполняет ли устройство команды (см. honest_state.CommandWatch).
    _command_watch: CommandWatch | None = None
    _unsub_command_check: CALLBACK_TYPE | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        device_config: dict,
        fake_gateway=False,
    ):
        """Initialize the cache."""
        super().__init__()
        self.hass = hass

        self._entry = entry
        self._hass_entry: HassLocalTuyaData = hass.data[DOMAIN][entry.entry_id]
        self._device_config = DeviceConfig(device_config.copy())
        self.id = self._device_config.id
        self.local_key = self._device_config.local_key

        self._status = {}
        self._interface: TuyaProtocol = None

        # For SubDevices
        self.gateway: TuyaDevice = None
        self.sub_devices: dict[str, TuyaDevice] = {}
        self.subdevice_state = None
        self._fake_gateway = fake_gateway
        self._node_id: str = self._device_config.node_id
        self._subdevice_off_count: int = 0
        self._command_failures: int = 0
        self._last_key_refresh: float = -CLOUD_KEY_REFRESH_INTERVAL
        self._command_watch = CommandWatch(
            confirmable_dps(self._device_config.entities)
        )

        # last_update_time: Sleep timer, a device that reports the status every x seconds then goes into sleep.
        self._last_update_time = time.monotonic() - 5
        self._last_successful_update_time: float | None = None
        self._startup_started_at: float = time.monotonic()
        self._disconnect_started_at: float | None = None
        self._last_disconnect_reason: str | None = None
        self._consecutive_connection_failures = 0
        self._pending_status: dict[str, dict[str, Any]] = {}

        self.is_closing = False
        self._task_connect: asyncio.Task | None = None
        self._task_reconnect: asyncio.Task | None = None
        self._task_shutdown_entities: asyncio.Task | None = None
        self._task_subdevices: asyncio.Task | None = None
        self._health_check_lock = asyncio.Lock()
        self._health_check_failures = 0
        self._unsub_refresh: CALLBACK_TYPE | None = None
        self._created_at: float = time.monotonic()
        # (событие, причина без чисел) -> когда записано в отчёт.
        self._reports_seen: dict[tuple, float] = {}
        # [начало часа, записано, пропущено]
        self._report_budget: list = [time.monotonic(), 0, 0]
        self._gateway_down_notified = False
        self._unsub_status_verify: CALLBACK_TYPE | None = None
        self._unsub_empty_status: CALLBACK_TYPE | None = None
        self._empty_status_delay = EMPTY_STATUS_RETRY_FIRST
        self._unsub_new_entity: CALLBACK_TYPE | None = None

        self._entities = []

        self._default_reset_dpids: list | None = None
        dev = self._device_config
        if reset_dps := dev.reset_dps:
            self._default_reset_dpids = [int(id.strip()) for id in reset_dps.split(",")]

        # This has to be done in case the device type is type_0d
        self.dps_to_request = {}
        for dp in dev.dps_strings:
            self.dps_to_request[dp.split(" ")[0]] = None

        self.set_logger(_LOGGER, dev.id, dev.enable_debug, self.friendly_name)

        # Когда закроется окно старта, сущностям надо об этом сказать (см.
        # _startup_window_closed). Объект создаётся в async_setup_entry, то
        # есть в цикле событий.
        self._unsub_startup_window: CALLBACK_TYPE | None = async_call_later(
            self.hass, self._startup_grace + 1, self._startup_window_closed
        )

    @callback
    def _startup_window_closed(self, _now=None) -> None:
        """Окно старта кончилось, а устройство на связь так и не вышло.

        Сущности не опрашиваются - состояние они пишут по сигналу устройства.
        Устройство, которое не подключилось ни разу, сигнала не даёт вовсе,
        и его сущности оставались «неизвестно» навсегда: по панели оно
        «нет связи», а в карточке - будто просто ещё не сообщило состояние.
        С объекта (ноябрь 2026): семь устройств за лежащим шлюзом. Тот же
        сигнал, что при обрыве, заставляет сущности записать «недоступно».
        """
        self._unsub_startup_window = None
        # Двойник-шлюз делит id (и сигнал) с настоящим дочерним устройством.
        if self.is_closing or self._fake_gateway or self._status or self.available:
            return
        dispatcher_send(self.hass, f"{DOMAIN}_{self._device_config.id}", None)

    @property
    def friendly_name(self):
        """Name string for log prefixes."""
        name = self._device_config.name
        return name if not self._fake_gateway else (name + "/G")

    @property
    def connected(self):
        """Return if connected to device."""
        return self._interface and self._interface.is_connected

    @property
    def _grace_period(self) -> float:
        """Окно недоступности; настраивается на установку, по умолчанию 120 с."""
        return float(
            (self._entry.options or {}).get(OPT_GRACE_PERIOD, DEFAULT_GRACE_PERIOD)
        )

    @property
    def _startup_grace(self) -> float:
        """Окно при старте; настраивается на установку, по умолчанию 300 с."""
        return float(
            (self._entry.options or {}).get(OPT_STARTUP_GRACE, DEFAULT_STARTUP_GRACE)
        )

    @property
    def reconnecting(self):
        """Return if the device is inside the availability grace period."""
        if self.connected or self.is_closing or self._disconnect_started_at is None:
            return False
        return (time.monotonic() - self._disconnect_started_at) < self._grace_period

    @property
    def starting(self):
        """Return if the device is still inside the initial startup grace period."""
        if self.connected or self.is_closing or self._status:
            return False
        return (time.monotonic() - self._startup_started_at) < self._startup_grace

    @property
    def available(self):
        """Return if entities should still be considered available."""
        return self.connected or self.reconnecting or self.starting

    @property
    def is_connecting(self):
        """Return whether device is currently connecting."""
        # Завершённая задача - не подключение. Задача, отменённая до первого
        # шага, свою ссылку не снимает, и по одному `is not None` устройство
        # числилось бы «подключается» вечно: сторож его не спасает
        # (needs_recovery), цикл переподключения ждёт задачу, которой нет.
        return self._task_connect is not None and not self._task_connect.done()

    @property
    def is_subdevice(self):
        """Return whether this is a subdevice or not."""
        return self._node_id and not self._fake_gateway

    @property
    def is_fake_gateway(self):
        """Return whether this device is used as a stand-in gateway."""
        return self._fake_gateway

    @property
    def needs_recovery(self):
        """Return if the device is disconnected with no recovery task running.

        A device must never be in this state: it would stay unavailable until
        the integration is reloaded manually.
        """
        if self.is_closing or self.connected or self.is_connecting:
            return False
        if self._task_reconnect is not None and not self._task_reconnect.done():
            return False
        if self.gateway and (not self.gateway.connected or self.gateway.is_connecting):
            # The gateway recovers first; connecting it brings sub-devices back.
            return False
        return True

    @property
    def device_config(self) -> DeviceConfig:
        """Конфигурация устройства - только для чтения."""
        return self._device_config

    @property
    def carries_dependents(self) -> bool:
        """Есть ли устройства, которые без этого подключения не живут."""
        return bool(self.sub_devices) or self._fake_gateway

    @property
    def is_sleep(self):
        """Return whether the device is sleep or not."""
        if (device_sleep := self._device_config.sleep_time) > 0:
            setattr(self, "low_power", True)
            last_update = time.monotonic() - self._last_update_time
            return last_update < device_sleep

        return False

    @property
    def is_command_only(self) -> bool:
        """Устройству нечего сообщать о себе - оно только отправляет команды.

        ИК/РЧ-передатчик так и устроен: его датапоинты на запись, своего
        состояния у него нет, и на запрос статуса он честно отвечает пустотой.
        На объекте это кончалось тем, что пульт не подключался НИКОГДА -
        соединение устанавливалось, устройство отвечало пустым статусом, и
        рукопожатие объявлялось неудачным:

            Connected attempt to detect the device DPS
            Total DPS: {}
            Handshake with 192.168.1.15 failed due to: Failed to retrieve status

        Сущность при этом показывала "включено", а команды уйти не могли.
        Проверено: ключ устройства совпадал с облачным, то есть пустой ответ
        был не про расшифровку, а нормальным ответом такой железки.

        Проверка узкая - только когда ВСЕ сущности устройства командные.
        У выключателя или лампы пустой статус по-прежнему повод отказать:
        там он означает либо сменившийся ключ, либо кадр с ошибкой.
        """
        entities = self._device_config.entities or []
        return bool(entities) and all(
            e.get(CONF_PLATFORM) == Platform.REMOTE for e in entities
        )

    def add_entities(self, entities):
        """Set the entities associated with this device."""
        self._entities.extend(entities)

    def _availability_report(self, event: str, reason: str = "", **extra):
        """Write a local availability report entry for troubleshooting."""
        now = time.monotonic()
        # Одно и то же событие с той же причиной подряд - это не новая
        # информация. Мёртвый шлюз давал 80 одинаковых записей за 23 минуты и
        # вытеснял из журнала всё остальное: журнал ротируется на 2 МиБ, и
        # разбирать в нём потом нечего. Разные события по-прежнему пишутся
        # всегда - именно смена событий и есть картина обрыва.
        #
        # Помнить надо не одно последнее событие, а несколько, и без чисел в
        # причине. Шлюз с живым TCP и мёртвым Zigbee ходит по кругу «сторож не
        # дождался - обрыв - переподключился» каждые полторы минуты, три разных
        # события подряд, и память на одно событие не срабатывала ни разу:
        # 3-4 тысячи строк в сутки, журнал на 2 МиБ оборачивался за день.
        # А таймаут несёт в тексте номер кадра и поэтому «новый» каждый раз.
        key = (event, _NUMBERS.sub("#", str(reason or "")))
        seen = self._reports_seen
        last = seen.pop(key, None)
        if last is not None and (now - last) < AVAILABILITY_REPEAT_INTERVAL:
            seen[key] = last
            return
        if event == "reconnect_succeeded":
            # Связь вернулась: следующий обрыв - новый случай, а не повтор.
            seen.clear()
        elif len(seen) >= AVAILABILITY_REPORT_MEMORY:
            seen.pop(next(iter(seen)))
        seen[key] = now
        # И потолок на устройство в час. Обрыв с возвратом каждые полторы
        # минуты - каждый раз честно новый случай, и отсев повторов его не
        # берёт; без потолка одно такое устройство за сутки вытесняет из
        # журнала всех остальных.
        budget = self._report_budget
        if now - budget[0] >= 3600:
            skipped = budget[2]
            budget[:] = [now, 0, 0]
            if skipped:
                extra = {**extra, "skipped_last_hour": skipped}
        if budget[1] >= AVAILABILITY_REPORTS_PER_HOUR:
            budget[2] += 1
            return
        budget[1] += 1
        last_success_age = (
            round(now - self._last_successful_update_time, 3)
            if self._last_successful_update_time is not None
            else None
        )
        disconnect_age = (
            round(now - self._disconnect_started_at, 3)
            if self._disconnect_started_at is not None
            else None
        )
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "reason": str(reason or ""),
            "device_id": self.id,
            "name": self._device_config.name,
            "host": self._device_config.host,
            "node_id": self._node_id,
            "gateway_id": self._device_config.device_config.get(CONF_GATEWAY_ID),
            "is_subdevice": self.is_subdevice,
            "connected": bool(self.connected),
            "reconnecting": bool(self.reconnecting),
            "starting": bool(self.starting),
            "last_success_age_sec": last_success_age,
            "disconnect_age_sec": disconnect_age,
            "connection_failures": self._consecutive_connection_failures,
            "subdevice_state": str(self.subdevice_state),
            **extra,
        }
        self.hass.async_create_task(self._async_write_availability_report(payload))

    async def _async_write_availability_report(self, payload: dict[str, Any]):
        """Append an availability report entry to a JSONL file."""

        def _append_report():
            path = self.hass.config.path(AVAILABILITY_REPORT_FILE)
            try:
                if os.path.getsize(path) >= AVAILABILITY_REPORT_MAX_BYTES:
                    # Keep exactly one previous generation.
                    os.replace(path, f"{path}.1")
            except FileNotFoundError:
                pass
            with open(path, "a", encoding="utf-8") as report_file:
                report_file.write(json.dumps(payload, ensure_ascii=False, default=str))
                report_file.write("\n")

        try:
            await self.hass.async_add_executor_job(_append_report)
        except OSError as ex:
            # A full or read-only disk must never break device handling.
            self.debug(f"Failed to write the availability report: {ex}", force=True)

    async def async_connect(self, _now=None) -> None:
        """Connect to device if not already connected."""
        if self.is_closing or self.is_connecting:
            return

        if self.connected:
            return self._dispatch_status()

        self._task_connect = asyncio.create_task(self._make_connection())
        if not self.is_sleep:
            await self._task_connect

    async def _connect_subdevices(self):
        """Gateway: connect to sub-devices one by one."""
        if not self.sub_devices:
            return

        for subdevice in self.sub_devices.values():
            if not self.connected or self.is_closing:
                break
            await subdevice.async_connect()

    async def _make_connection(self):
        """Subscribe localtuya entity events."""
        if self.is_sleep and not self._status:
            self.status_updated(RESTORE_STATES)

        name, host = self._device_config.name, self._device_config.host
        retry = 0
        max_retries = 3
        update_localkey = False

        self.debug(f"Trying to connect to: {host}...", force=True)
        # Connect to the device, interface should be connected for next steps.
        while retry < max_retries and not self.is_closing:
            retry += 1
            try:
                if self.is_subdevice:
                    gateway = self._get_gateway()
                    if not gateway:
                        update_localkey = True
                        break
                    if not gateway.connected and gateway.is_connecting:
                        # Fall through to the failure handling below, so that a
                        # reconnect task is scheduled to retry once the gateway
                        # has finished connecting.
                        await self.abort_connect()
                        break
                    self._interface = gateway._interface
                    if not self._interface:
                        break
                    if self._device_config.enable_debug:
                        self._interface.enable_debug(True, gateway.friendly_name)
                else:
                    self._interface = await pytuya_connect(
                        self._device_config.host,
                        self._device_config.id,
                        self.local_key,
                        float(self._device_config.protocol_version),
                        self._device_config.enable_debug,
                        self,
                    )
                    self._interface.enable_debug(
                        self._device_config.enable_debug, self.friendly_name
                    )
                    self._handshake_pending = True
                self._interface.add_dps_to_request(self.dps_to_request)
                break  # Succeed break while loop
            except asyncio.CancelledError:
                await self.abort_connect()
                self._clear_connect_task()
                return
            except OSError as e:
                await self.abort_connect()
                # Причина видна ВСЕГДА. Раньше логировалась ровно одна ошибка -
                # EHOSTUNREACH, - а всё остальное уходило в тишину: отказ в
                # соединении, обрыв, таймаут (TimeoutError - тоже OSError).
                # На объекте это стоило суток простоя: шлюз отвечал "connection
                # refused", а в журнале не было ни строки, только бесконечное
                # "Trying to connect", и понять причину было нечем.
                reason = (
                    f"{errno.errorcode.get(e.errno, e.errno)}: {e}"
                    if e.errno is not None
                    else f"{type(e).__name__}: {e}"
                )
                self._last_disconnect_reason = reason
                self._availability_report("connect_failed", reason)
                # Мгновенный и однозначный отказ: повторять его подряд ещё
                # дважды в пределах миллисекунд бессмысленно - ответ не
                # изменится, а на железку это тройная нагрузка. Именно ею
                # интеграция и била по шлюзу, который и так захлёбывался.
                # Настойчивость - дело внешнего цикла переподключения, у него
                # для этого есть пауза.
                instant_refusal = e.errno in (errno.ECONNREFUSED, errno.EHOSTUNREACH)
                # Одно сообщение на попытку подключения, а не на каждый из трёх
                # повторов подряд: причина у них одна и та же.
                if not self.is_sleep and (instant_refusal or retry >= max_retries):
                    self.warning(f"Не удалось подключиться к {host} - {reason}")
                if instant_refusal:
                    break
            except Exception as ex:  # pylint: disable=broad-except
                await self.abort_connect()
                if not self.is_sleep:
                    self.warning(f"Failed to connect to {host}: {str(ex)}")
                if "key" in str(ex):
                    update_localkey = True
                    break

        # Get device status and configure DPS.
        if self.connected and not self.is_closing:
            try:
                # If reset dpids set - then assume reset is needed before status.
                reset_dpids = self._default_reset_dpids
                if (reset_dpids is not None) and (len(reset_dpids) > 0):
                    self.debug(f"Resetting cmd for DP IDs: {reset_dpids}")
                    # Assume we want to request status updated for the same set of DP_IDs as the reset ones.
                    self._interface.set_updatedps_list(reset_dpids)

                    # Reset the interface
                    await self._interface.reset(reset_dpids, cid=self._node_id)

                self.debug("Retrieving initial state")
                status = await self._interface.status(cid=self._node_id)
                # Ответ пришёл, пусть и пустой: рукопожатие состоялось, ключ
                # устройство приняло.
                self._handshake_pending = False
                self._key_rejections = 0
                if not status and self.dps_to_request:
                    # status() returns {} (never None) when the reply could
                    # not be decrypted or the device answered with an error
                    # frame - typically a rotated local key. Treating that as
                    # a successful connect left a permanent "zombie" session
                    # with an empty status and no key refresh.
                    if self.sub_devices:
                        # ...but a Zigbee hub commonly answers nothing at all:
                        # its own datapoints are cloud-pull only. Failing its
                        # handshake takes every sub-device behind it offline,
                        # so keep the session - the sub-devices carry the real
                        # state, and a bad key surfaces on them instead.
                        self.warning(
                            "Gateway reported no status of its own; keeping the "
                            "session for its sub-devices"
                        )
                    elif self.is_subdevice:
                        # A sub-device shares the gateway's already-validated
                        # session key, so an empty reply here is not a rotated
                        # key: the gateway simply aged this cid out of its LAN
                        # status table (the Zigbee child is still reachable, as
                        # the cloud app shows). Failing the handshake left it
                        # permanently disconnected until a cloud press refreshed
                        # the gateway table. Keep the session: commands travel
                        # over the shared socket and real state arrives via the
                        # gateway's sub-device poll or the next device push. A
                        # genuinely departed child is still caught by the
                        # off_devs/ABSENT disconnect path.
                        self.debug(
                            "Sub-device gave no initial status; keeping the "
                            "shared gateway session"
                        )
                    elif self.is_command_only:
                        self.debug(
                            "Устройство только отправляет команды и своего "
                            "состояния не имеет - пустой ответ это норма"
                        )
                    else:
                        # Слово local_key в тексте не случайно: по нему ниже
                        # решается, идти ли в облако за свежим ключом. У 3.4 и
                        # 3.5 смену ключа выдаёт согласование сессии, а 3.3 и
                        # 3.1 просто не расшифровывают ответ - и раньше
                        # перепривязанное в приложении устройство оставалось
                        # со старым ключом навсегда, даже при настроенном облаке.
                        raise Exception(
                            "Failed to retrieve status: the reply was empty or "
                            "could not be decrypted - check the local_key"
                        )

                self.status_updated(status)
            except (UnicodeDecodeError, DecodeError) as e:
                self.exception(f"Handshake with {host} failed: due to {type(e)}: {e}")
                await self.abort_connect()
                update_localkey = True
            except asyncio.CancelledError as e:
                await self.abort_connect()
                self._clear_connect_task()
            except Exception as e:
                # Устройство не сбросило соединение, а ответило чужой подписью
                # или промолчало: тот же отказ принять ключ, только вежливый.
                if self._handshake_pending and (
                    "local_key" in str(e) or "key negotiation" in str(e).lower()
                ):
                    self._note_key_rejection(str(e))
                if not (self._fake_gateway and "Not found" in str(e)):
                    # Настоящую причину сохраняем. Раньше её у дочерних
                    # устройств затирали словами "Sub device is not connected",
                    # и в карточке у всех детей шлюза стояла одна и та же
                    # надпись вместо того, что произошло на самом деле.
                    detail = str(e) or type(e).__name__
                    reason = (
                        f"Sub device is not connected: {detail}"
                        if self.is_subdevice
                        else detail
                    )
                    self.warning(f"Handshake with {host} failed due to: {reason}")
                    # Запомнить причину. Без этого устройство, которое ни разу
                    # не поднялось, показывало в панели пустую строку ошибки -
                    # на объекте так и было: 72 недоступных без единого слова о
                    # том, почему. Причина видна в карточке и попадает в отчёт.
                    self._last_disconnect_reason = reason
                    self._availability_report("handshake_failed", reason)
                    await self.abort_connect()
                    # В облако за ключом - только если дело действительно в
                    # ключе. Дочернее устройство работает на УЖЕ проверенном
                    # ключе сессии шлюза и своим ключом сессию не открывает,
                    # поэтому неудача из-за неподнявшегося шлюза к ключу
                    # отношения не имеет. Раньше сюда попадала ЛЮБАЯ неудача
                    # ребёнка: на объекте с 70 детьми на одном шлюзе одна
                    # заминка превращалась в 70 запросов к облаку Tuya, и
                    # восстановление растягивалось на десятки секунд.
                    # Настоящая смена ключа ловится не здесь, а сверкой с
                    # ключом шлюза в _get_gateway().
                    if "key" in detail:
                        update_localkey = True
            except:
                if self._fake_gateway:
                    self.warning(f"Failed to use {name} as gateway.")
                    await self.abort_connect()
                    update_localkey = True

        # Connect and configure the entities, at this point the device should be ready to get commands.
        if self.connected and not self.is_closing:
            # The transport can drop at any await point in here. Contain both the
            # cancellation and any error, so they never leak into whoever awaits
            # this task (the reconnect loop): failure handling below recovers.
            try:
                self.debug(f"Success: connected to: {host}", force=True)
                # Attempt to restore status for all entities that need to first set
                # the DPS value before the device will respond with status.
                for entity in self._entities:
                    await entity.restore_state_when_connected()

                if self._unsub_new_entity is None:

                    def _new_entity_handler(entity_id):
                        self.debug(f"New entity {entity_id} was added to {host}")
                        self._dispatch_status()

                    signal = f"{DOMAIN}_entity_{self._device_config.id}"
                    self._unsub_new_entity = async_dispatcher_connect(
                        self.hass, signal, _new_entity_handler
                    )

                if (scan_inv := int(self._device_config.scan_interval)) > 0:
                    # Прежний таймер снять, а не затереть: соединение дочернего
                    # устройства бывает сброшено мимо disconnected(), и каждое
                    # следующее подключение добавляло ещё один опрос, который
                    # жил до конца процесса и держал старые объекты в памяти.
                    if self._unsub_refresh:
                        self._unsub_refresh()
                    self._unsub_refresh = async_track_time_interval(
                        self.hass, self._async_refresh, timedelta(seconds=scan_inv)
                    )

                self._schedule_empty_status_retry()

                self._clear_connect_task()
                self._health_check_failures = 0
                # Ensure the connected sub-device is in its gateway's sub_devices
                # and reset offline/absent counters
                if self.gateway:
                    self.gateway.sub_devices[self._node_id] = self
                if self.is_subdevice:
                    self.subdevice_state_updated(SubdeviceState.ONLINE)

                # Устройство за хабом, о котором хаб ничего не знает, - показать
                # последнее известное состояние. Хаб по сети отдаёт только то,
                # что устройство сообщило ему с момента включения хаба, и давно
                # не тронутый выключатель приходит пустым. Раньше так
                # восстанавливались лишь устройства с «0» в ручных DP, а
                # остальные стояли «неизвестно» (две молнии вместо
                # переключателя) до первого нажатия. Собственный отчёт
                # устройства поправит показ, как только придёт.
                if not self._status and (
                    self.is_subdevice
                    or "0" in self._device_config.manual_dps.split(",")
                ):
                    self.status_updated(RESTORE_STATES)

                if self._pending_status:
                    try:
                        await self.set_status()
                    except Exception as ex:  # pylint: disable=broad-except
                        # Flushing a queued command must not abort the
                        # connection that just succeeded; set_status has
                        # already logged and handled the failure.
                        self.debug(f"Queued command failed after connect: {ex}")

                if self.sub_devices:
                    # Keep a reference: a bare create_task can be garbage
                    # collected mid-flight, and close() must be able to
                    # cancel it.
                    self._task_subdevices = asyncio.create_task(
                        self._connect_subdevices()
                    )

                self._interface.keep_alive(len(self.sub_devices) > 0)
            except asyncio.CancelledError:
                await self.abort_connect()
            except Exception as ex:  # pylint: disable=broad-except
                self.warning(f"Failed to configure {host} after connect: {ex}")
                await self.abort_connect()

        # If not connected try to handle the errors.
        if not self.connected and not self.is_closing:
            if update_localkey:
                # Check if the cloud device info has changed!
                try:
                    await self._update_local_key()
                except asyncio.CancelledError:
                    pass
                except Exception as ex:  # pylint: disable=broad-except
                    self.debug(f"Failed to refresh the local key: {ex}", force=True)
            self._ensure_reconnect_task()

        self._clear_connect_task()

    def _clear_connect_task(self) -> None:
        """Drop the connect-task reference, but only from the task that owns it.

        Both directions of this bookkeeping used to go wrong. A connect
        attempt that was cancelled cleared the reference of the *live* one
        that had already replaced it, so `is_connecting` stayed False while a
        connection was in progress; and a stale reference left behind meant
        `needs_recovery` never fired, which is precisely the "unavailable
        until you reload the integration" state.
        """
        try:
            current = asyncio.current_task()
        except RuntimeError:  # pragma: no cover - no running loop
            current = None
        if self._task_connect is None or self._task_connect is current:
            self._task_connect = None

    async def abort_connect(self):
        """Abort the connect process to the interface[device]"""
        # Соединение закрываем мы сами: это не отказ устройства.
        self._handshake_pending = False
        if self.is_subdevice:
            self._interface = None
            self._clear_connect_task()

        if self._interface is not None:
            await self._interface.close()
            self._interface = None

    async def check_connection(self):
        """Ensure that the device is not still connecting; if it is, wait for it."""
        # This can be reached from within the connect task itself (e.g. while
        # restoring entity states); a task must never await itself.
        current_task = asyncio.current_task()
        task_connect = self._task_connect
        if not self.connected and task_connect and task_connect is not current_task:
            await task_connect
        if not self.connected and self.gateway:
            gw_task_connect = self.gateway._task_connect
            if gw_task_connect and gw_task_connect is not current_task:
                await gw_task_connect
        if not self.connected:
            self.error(f"Not connected to device {self._device_config.name}")

    async def close(self):
        """Close connection and stop re-connect loop."""
        if self.is_closing:
            return

        self.is_closing = True

        tasks = [
            self._task_shutdown_entities,
            self._task_reconnect,
            self._task_connect,
            self._task_subdevices,
        ]
        pending_tasks = [task for task in tasks if task and task.cancel()]
        await asyncio.gather(*pending_tasks, return_exceptions=True)

        # Close subdevices first, to prevent them try to reconnect
        # after gateway disconnected.
        for subdevice in self.sub_devices.values():
            await subdevice.close()

        if self._unsub_new_entity:
            self._unsub_new_entity()
            self._unsub_new_entity = None

        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        self._cancel_empty_status_retry()

        if self._unsub_status_verify is not None:
            self._unsub_status_verify()
            self._unsub_status_verify = None

        self._cancel_command_check()

        if getattr(self, "_unsub_startup_window", None) is not None:
            self._unsub_startup_window()
            self._unsub_startup_window = None

        await self.abort_connect()

        # Уведомление «шлюз не отвечает» принадлежит этому объекту. После
        # перезагрузки записи его создаёт заново новый объект (если шлюз всё
        # ещё лежит), а снять старое уже некому: оно висело до перезапуска
        # Home Assistant, хотя шлюз давно поднялся.
        self._clear_gateway_down_notice()

        if self.gateway:
            self.gateway.filter_subdevices()
        self.debug("Closed connection", force=True)

    async def set_status(self):
        """Send self._pending_status payload to device."""
        await self.check_connection()
        if self._interface and self._pending_status:
            answered = None
            pacer = getattr(self._interface, "command_pacer", None)
            if self._node_id and pacer is not None:
                # Через шлюз - в общую очередь (см. CommandPacer). Пока ждём,
                # каналы того же устройства копятся в _pending_status и уходят
                # одной командой.
                answered = await pacer.turn()
                if not self._pending_status:
                    # Наши значения уже отправил тот, кто встал в очередь раньше.
                    answered.set()
                    return
            payload, self._pending_status = self._pending_status.copy(), {}
            # До отправки: отчёт устройства может обогнать подтверждение шлюза.
            if self._command_watch is not None and not self._fake_gateway:
                self._command_watch.sent(payload)
            try:
                if (interface := self._interface) is None:
                    # Пока команда ждала очереди, соединение оборвалось.
                    raise ConnectionError(
                        f"Device {self._device_config.name} is not connected"
                    )
                await interface.set_dps(payload, cid=self._node_id)
                self._schedule_command_check()
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # pylint: disable=broad-except
                if isinstance(ex, TimeoutError):
                    # Подтверждения нет, но команда могла и дойти - проверим.
                    self._schedule_command_check()
                elif self._command_watch is not None:
                    self._command_watch.forget_pending()
                self.warning(f"Failed to set values {payload} --> {ex}")
                await self._async_handle_command_failure(ex)
                # The caller has to know the command was lost: the optimistic
                # value is already showing in the interface and only an
                # exception here triggers its rollback.
                raise
            finally:
                if answered is not None:
                    answered.set()
            self._command_failures = 0
            # Команда сама по себе не становится состоянием. Раньше «0» в ручных
            # DP значил «Bluetooth» и подставлял отправленное в статус - но «0»
            # вписывали, чтобы обойти проверку при добавлении (так на объекте
            # заведены 55 Zigbee-устройств), и неисполненная команда
            # показывалась исполненной. Показ сразу после нажатия даёт
            # оптимистичный режим, а подтверждает - отчёт устройства.
        elif not self.connected:
            self.error(f"Device is not connected.")

    async def _async_handle_command_failure(self, ex: Exception) -> None:
        """Decide whether one failed command means the transport is broken."""
        # TimeoutError is a subclass of OSError, so it has to be excluded
        # explicitly - otherwise every reply timeout takes the reset path and
        # nothing below this line ever runs.
        transport_gone = isinstance(ex, (ConnectionError, OSError)) and not isinstance(
            ex, TimeoutError
        )
        if transport_gone or not self.connected:
            # The socket itself is gone: reconnect at once.
            self._command_failures = 0
            await self._async_reset_stale_connection(
                f"Command failed: {ex}", "command_failed"
            )
            return

        # A reply timeout for one datapoint is not proof that the socket is
        # dead, and on a Zigbee hub that socket is shared by every sub-device
        # behind it. Resetting it here turned a single unresponsive child - a
        # flat battery, a curtain out of range - into a reconnect for the
        # whole floor: the pilot site logged 29 lost commands and 138 gateway
        # handshakes in one day this way. Reset only once the failures repeat.
        self._command_failures += 1
        if self._command_failures < COMMAND_FAILURES_BEFORE_RESET:
            self.debug(
                "Command failed (%d/%d) but the session still looks healthy",
                self._command_failures,
                COMMAND_FAILURES_BEFORE_RESET,
            )
            return

        # Три неполученных ответа подряд - это ещё не мёртвый сокет. На
        # загруженном шлюзе это чаще всего очередь: десятки команд идут через
        # одну Zigbee-рацию, и ответы опаздывают. Сброс общего сокета в такой
        # момент убивает ВСЕ команды, которые в нём летят, и порождает новые
        # неудачи - сброс вызывает сброс. На объекте так и было: один резкий
        # проход по 36 лампам дал 297 таймаутов, 88 закрытых сессий и 69
        # переподключений, а свет остался гореть.
        if self._transport_recently_alive():
            self._command_failures = 0
            self.debug(
                "Шлюз занят, а не сломан: по общему сокету только что был "
                "успешный обмен - соединение не трогаем"
            )
            return

        self._command_failures = 0
        await self._async_reset_stale_connection(
            f"{COMMAND_FAILURES_BEFORE_RESET} commands in a row failed: {ex}",
            "command_failed",
        )

    async def async_apply_new_host(self, host: str) -> None:
        """Переехать на новый адрес, не перезагружая запись целиком.

        Раньше смена адреса ЛЮБОГО устройства переписывала запись
        конфигурации, а это перезагрузка всей интеграции: на объекте с 238
        устройствами на десяти шлюзах один новый адрес по DHCP ронял весь дом
        на минуту-полторы. Перевести нужно только само устройство и тех, кто
        сидит на его соединении.
        """
        if self._device_config.host == host:
            return
        self.info(f"Адрес сменился: {self._device_config.host} -> {host}")
        self._device_config.device_config[CONF_HOST] = host
        self._device_config.host = host
        for subdevice in self.sub_devices.values():
            subdevice._device_config.device_config[CONF_HOST] = host
            subdevice._device_config.host = host
        # Соединение открыто на старый адрес: его надо пересоздать. Дети
        # поднимутся вслед за шлюзом, у них общий сокет.
        await self.abort_connect()
        if self._interface is not None:
            await self.close_interface()
        self._ensure_reconnect_task()

    async def close_interface(self) -> None:
        """Закрыть текущее соединение, оставив устройство работающим."""
        interface, self._interface = self._interface, None
        if interface is None:
            return
        try:
            await interface.close()
        except Exception as ex:  # pylint: disable=broad-except
            self.debug(f"Не удалось закрыть соединение: {ex}")

    @property
    def hub_says_offline(self) -> bool:
        """Шлюз на связи и сам говорит, что этого устройства в сети нет."""
        return bool(
            self.is_subdevice
            and self.gateway is not None
            and self.gateway.connected
            and self._subdevice_off_count >= HUB_OFFLINE_REPORTS
        )

    @property
    def commands_ignored(self) -> bool:
        """Связь есть, а команды устройство не выполняет."""
        return self._command_watch is not None and self._command_watch.ignored

    @callback
    def dps_reported(self, dps: dict) -> None:
        """Устройство назвало свои значения - сверить с тем, что ему велели."""
        if self._command_watch is None:
            return
        self._command_watch.reported(dps)
        if not self._command_watch.waiting:
            self._cancel_command_check()

    @callback
    def _cancel_command_check(self) -> None:
        if self._unsub_command_check is not None:
            self._unsub_command_check()
            self._unsub_command_check = None

    @callback
    def _schedule_command_check(self) -> None:
        """Переспросить устройство, если о выполнении оно само не сообщит.

        Исправное устройство отчитывается за доли секунды и проверку снимает,
        поэтому лишнего запроса на каждую команду нет - только на те, о
        которых устройство промолчало.
        """
        if self._command_watch is None:
            return
        self._cancel_command_check()
        if self.is_closing or not self._command_watch.waiting:
            return
        self._unsub_command_check = async_call_later(
            self.hass, CONFIRM_DELAY, self._async_check_command
        )

    async def _async_check_command(self, _now=None) -> None:
        self._unsub_command_check = None
        if not await self.async_verify_status():
            # Не ответил никто: это обрыв или затор, а не отказ выполнять.
            self._command_watch.forget_pending()
            return
        if self._command_watch.give_up():
            reason = "Команды приняты, но устройство их не выполняет"
            self.warning(reason)
            self._availability_report("command_ignored", reason)

    @callback
    def schedule_status_verify(self) -> None:
        """Переспросить у устройства настоящее состояние после команды без ответа.

        Таймаут ответа - это «не услышал подтверждения», а не «команда не
        прошла»: шлюз выполняет её и опаздывает с ответом. Раньше интерфейс в
        этот момент откатывался на прежнее значение и оставался врать - свет
        физически гас, а Home Assistant показывал «включено».

        Сверка одна на устройство и с задержкой: если спросить сразу и за
        каждую команду, десятки запросов встанут в ту же очередь, из-за
        которой всё и случилось.
        """
        if self.is_closing:
            return
        if self._unsub_status_verify is not None:
            self._unsub_status_verify()
        self._unsub_status_verify = async_call_later(
            self.hass, STATUS_VERIFY_DELAY, self._async_status_verify
        )

    async def _async_status_verify(self, _now) -> None:
        self._unsub_status_verify = None
        await self.async_verify_status()

    async def async_verify_status(self) -> bool:
        """Спросить у устройства настоящее состояние и принять его.

        True - на вопрос ответили (пусть даже пустотой).
        """
        interface = self._interface
        if self.is_closing or interface is None or not interface.is_connected:
            return False
        try:
            status = await interface.status(cid=self._node_id)
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            self.debug(f"Сверка состояния не удалась: {ex}")
            return False
        if status:
            self.status_updated(status)
        return True

    def _transport_recently_alive(self) -> bool:
        """Был ли на общем сокете свежий успешный обмен.

        Смотрим не на себя, а на всех, кто делит это соединение: пока шлюз
        разгребает очередь, ответы соседям приходят как обычно. Если по сокету
        только что шли данные - он живой, просто занят.
        """
        owner = self.gateway or self
        newest = owner._last_successful_update_time
        for sibling in owner.sub_devices.values():
            other = sibling._last_successful_update_time
            if other is not None and (newest is None or other > newest):
                newest = other
        if newest is None:
            return False
        return (time.monotonic() - newest) < TRANSPORT_ALIVE_WINDOW

    async def set_dp(self, state, dp_index):
        """Change value of a DP of the Tuya device."""
        if self._interface is not None:
            self._pending_status.update({dp_index: state})
            await asyncio.sleep(0.001)
            await self.set_status()
        elif self.is_sleep:
            # Queue it: the device gets the value when it next wakes up.
            self._pending_status.update({str(dp_index): state})
        else:
            # Do not drop the command silently - the entity may still look
            # available during the reconnect grace period.
            raise HomeAssistantError(
                f"Device {self._device_config.name} is not connected"
            )

    async def set_dps(self, states):
        """Change value of a DPs of the Tuya device."""
        if self._interface is not None:
            self._pending_status.update(states)
            await asyncio.sleep(0.001)
            await self.set_status()
        elif self.is_sleep:
            self._pending_status.update(states)
        else:
            raise HomeAssistantError(
                f"Device {self._device_config.name} is not connected"
            )

    def _protocol_dps_cache(self) -> dict | None:
        """Return the protocol-level cache this device's reports are built from."""
        if self._interface is None:
            return None
        return self._interface.dps_cache.setdefault(self._node_id or "parent", {})

    @callback
    def forget_dp(self, dp_id) -> None:
        """Забыть значение датапоинта - в устройстве и в кэше протокола.

        Для датчиков со сбросом по таймеру (движение): устройство шлёт «pir» и
        никогда не шлёт «нет движения». Каждый отчёт устройства несёт ВЕСЬ кэш,
        поэтому значение, оставшееся в кэше, приезжало к датчику снова с
        любым соседним отчётом - заряд батареи, освещённость - и он
        срабатывал повторно, запуская автоматизации без всякого движения.
        """
        dp = str(dp_id)
        if (cache := self._protocol_dps_cache()) is not None:
            cache.pop(dp, None)
        self._status.pop(dp, None)

    @callback
    def apply_optimistic_status(self, status: dict) -> tuple[dict, dict]:
        """Record the values a command is expected to produce.

        The expected values must land in the device and protocol caches, not
        only in the entity that sent the command: the device confirms one
        datapoint at a time, but every report it triggers carries the WHOLE
        cached payload, so an entity-only optimistic state was overwritten by
        the stale cached values of the sibling datapoints changed by the same
        user action - turning several lights on at once made the first
        confirmation bounce the other tiles back to their old state.

        Returns (applied, previous) for a later rollback.
        """
        applied = {str(dp): value for dp, value in status.items()}
        if not applied:
            return {}, {}

        previous = {dp: self._status[dp] for dp in applied if dp in self._status}

        if (cache := self._protocol_dps_cache()) is not None:
            cache.update(applied)
        self._status.update(applied)
        self._dispatch_status()

        return applied, previous

    @callback
    def restore_optimistic_status(self, applied: dict, previous: dict) -> None:
        """Roll back expected values of a command that never reached the device."""
        cache = self._protocol_dps_cache()
        reverted = False

        for dp, expected in applied.items():
            if self._status.get(dp) != expected:
                # A newer command already replaced this value - keep the newer one.
                continue

            reverted = True
            if dp in previous:
                self._status[dp] = previous[dp]
                if cache is not None:
                    cache[dp] = previous[dp]
            else:
                self._status.pop(dp, None)
                if cache is not None:
                    cache.pop(dp, None)

        if reverted:
            self._dispatch_status()

    async def async_update_dps(self, dps: list[int] | None = None) -> None:
        """Request a device to publish the current values of its DPS."""
        await self.check_connection()
        interface = self._interface
        if interface is None or not self.connected:
            raise ConnectionError(f"Device {self._device_config.name} is not connected")

        try:
            await interface.update_dps(dps=dps, cid=self._node_id)
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            await self._async_reset_stale_connection(
                f"DPS refresh failed: {ex}", "dps_refresh_failed"
            )
            raise

    @callback
    def _cancel_empty_status_retry(self) -> None:
        if self._unsub_empty_status is not None:
            self._unsub_empty_status()
            self._unsub_empty_status = None
        self._empty_status_delay = EMPTY_STATUS_RETRY_FIRST

    def _has_reported(self) -> bool:
        """Прислало ли устройство хоть один датапоинт.

        Метка восстановления (RESTORE_STATES) - не ответ устройства: с ней
        переспрашивать молчащее устройство всё равно нужно.
        """
        return any(dp != "0" for dp in self._status)

    @callback
    def _schedule_empty_status_retry(self) -> None:
        """Переспросить дочернее устройство, у которого нет ни одного датапоинта.

        Пустой ответ на запрос статуса больше не валит рукопожатие - иначе один
        спящий датчик рвал общую сессию шлюза всем соседям. Но настоящий запрос
        статуса делался ровно один раз, при подключении: у кого он вышел
        пустым, тот оставался пустым навсегда. На объекте так и было - датчик
        температуры показывал «неизвестно», а штора «закрыто» при нуле
        датапоинтов, тогда как у соседей по тому же шлюзу было по пять.

        Периодическое обновление тут не помогает по двум причинам: интервал
        опроса по умолчанию выключен, а update_dps ответа не требует, и
        молчащее устройство им не поднять.
        """
        if (
            self.is_closing
            or not self.is_subdevice
            or self._has_reported()
            or self._unsub_empty_status is not None
        ):
            return

        async def _retry(_now):
            self._unsub_empty_status = None
            if self.is_closing or self._has_reported() or not self.connected:
                return
            interface = self._interface
            if interface is not None and interface.is_connected:
                try:
                    status = await interface.status(cid=self._node_id)
                except asyncio.CancelledError:
                    raise
                except Exception as ex:  # pylint: disable=broad-except
                    self.debug(f"Silent sub-device did not answer a retry: {ex}")
                else:
                    if status:
                        self.debug("Silent sub-device answered a retry", force=True)
                        self.status_updated(status)
                        return
            self._empty_status_delay = min(
                self._empty_status_delay * 2, EMPTY_STATUS_RETRY_MAX
            )
            self._schedule_empty_status_retry()

        self._unsub_empty_status = async_call_later(
            self.hass, self._empty_status_delay, _retry
        )

    async def _async_refresh(self, _now):
        if self.connected:
            self.debug("Refreshing dps for device")
            # This a workaround for >= 3.4 devices, since there is an issue on waiting for the correct seqno
            try:
                await self._interface.update_dps(cid=self._node_id)
            except TimeoutError:
                pass

    async def async_gateway_health_check(self) -> bool:
        """Verify that a connected gateway can still answer a real status query.

        A TCP transport may remain open even when a gateway's Zigbee service has
        stopped responding.  The normal socket state would then report connected,
        but commands to every child device fail until a manual integration reload.
        """
        if (
            self.is_closing
            or self.is_subdevice
            # A fake gateway would be probed with the node_id of one of its
            # sub-devices; a sleeping/offline sub-device would then reset a
            # healthy shared connection over and over. Its own heartbeat loop
            # already validates the link.
            or self.is_fake_gateway
            or self.is_connecting
            or self._task_reconnect is not None
            or not self.connected
        ):
            return self.connected

        async with self._health_check_lock:
            interface = self._interface
            if (
                interface is None
                or interface is not self._interface
                or not interface.is_connected
                or self.is_closing
            ):
                return False

            try:
                # Use the same query that validates a freshly connected gateway.
                # It requires a response, unlike an update-DPS write-only refresh.
                await interface.status(cid=self._node_id)
                self._health_check_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # pylint: disable=broad-except
                self._health_check_failures += 1
                reason = (
                    f"Gateway watchdog status probe failed "
                    f"({self._health_check_failures}): {ex}"
                )
                if self._health_check_failures < GATEWAY_WATCHDOG_FAILURE_THRESHOLD:
                    # Do not reset a possibly healthy session on a single miss.
                    self.info(reason)
                    return False
                self.warning(reason)
                self._health_check_failures = 0
                await self._async_reset_stale_connection(
                    reason, "gateway_watchdog_failed"
                )
                return False

        return True

    async def async_recover(self, reason: str) -> None:
        """Restart the recovery loop for a device stuck without any active task."""
        if not self.needs_recovery:
            return
        self.warning(f"Connection recovery was stalled: restarting it ({reason})")
        self._availability_report("stalled_recovery", reason)
        self._ensure_reconnect_task()

    async def _async_reset_stale_connection(self, reason: str, event: str) -> None:
        """Close a stale transport and start the existing reconnect flow."""
        # Sub-devices share the gateway transport, so only a gateway can reset it.
        if self.gateway:
            await self.gateway._async_reset_stale_connection(reason, event)
            return

        interface = self._interface
        if interface is None:
            return

        self._availability_report(event, reason)
        try:
            await interface.close()
        except asyncio.CancelledError:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            self.debug(f"Failed to close stale connection: {ex}", force=True)

        # A transport close normally calls disconnected() asynchronously.  Calling
        # it here too guarantees that reconnect starts even if that callback is late.
        if self._interface is interface:
            self.disconnected(reason)

    def _ensure_reconnect_task(self) -> None:
        """Start the reconnect loop, unless one is already running."""
        if self.is_closing:
            return
        # Check done() too: a dead task must never block starting a new loop,
        # otherwise the device stays unavailable until an integration reload.
        if self._task_reconnect is not None and not self._task_reconnect.done():
            return
        self._task_reconnect = asyncio.create_task(self._async_reconnect())

    @property
    def _gateway_notification_id(self) -> str:
        return f"{DOMAIN}_gateway_down_{self._device_config.id}"

    def _seconds_disconnected(self) -> float | None:
        """Сколько секунд устройство недоступно.

        Отсчёт идёт от начала обрыва, а если устройство не поднималось НИ
        РАЗУ с запуска - от появления самого объекта. Без этого шлюз, который
        лежит с самого старта, отсчёт не начинал вовсе и молчал навсегда:
        ровно тот случай, ради которого уведомление и делалось. На объекте
        так и вышло - два хаба лежали больше получаса, 54 устройства
        недоступны, уведомлений ноль.
        """
        if self._disconnect_started_at is not None:
            return time.monotonic() - self._disconnect_started_at
        if self._last_successful_update_time is None and not self.connected:
            return time.monotonic() - self._created_at
        return None

    def _notify_gateway_down(self, seconds_down: float) -> None:
        """Сказать человеку, что шлюз не поднимается и нужны его руки.

        Всё, что можно сделать программно, к этому моменту уже перепробовано:
        попытки идут по кругу с коротким шагом. Перезагрузить железку по
        питанию интеграция не может, а именно это обычно и помогает - значит
        надо не молчать, а сказать. Молчание здесь и стоило суток простоя.
        """
        if self._gateway_down_notified or not self.carries_dependents:
            return
        self._gateway_down_notified = True
        name = self._device_config.name
        persistent_notification.async_create(
            self.hass,
            f"Шлюз «{name}» ({self._device_config.host}) не подключается "
            f"{int(seconds_down // 60)} мин. Пока он молчит, не работают все "
            f"{len(self.sub_devices)} устройств за ним.\n\n"
            f"Причина последней попытки: {self._last_disconnect_reason or 'неизвестна'}.\n\n"
            "Обычно помогает выключить шлюз из розетки на 15 секунд. "
            "Если адрес шлюза меняется сам по себе, закрепите его в роутере.",
            title="BMS: шлюз не отвечает",
            notification_id=self._gateway_notification_id,
        )

    def _clear_gateway_down_notice(self) -> None:
        if not self._gateway_down_notified:
            return
        self._gateway_down_notified = False
        persistent_notification.async_dismiss(self.hass, self._gateway_notification_id)

    def _reconnect_delay(self, attempts: int) -> float:
        """Return the backoff delay before the next reconnect attempt."""
        scale = (
            2
            if (self.subdevice_state == SubdeviceState.ABSENT)
            or (attempts > MIN_OFFLINE_EVENTS)
            else 1
        )
        if attempts <= len(RECONNECT_BACKOFF_SECONDS):
            delay = RECONNECT_BACKOFF_SECONDS[attempts - 1]
        else:
            # Stay at the last (longest) step instead of dropping back to the
            # much shorter RECONNECT_INTERVAL: a device that has been offline
            # for hours was otherwise polled every 5 seconds forever.
            delay = max(RECONNECT_BACKOFF_SECONDS[-1], RECONNECT_INTERVAL.total_seconds())
        if self.carries_dependents:
            # Пока обрыв свежий - часто: реже значит дольше держать весь дом
            # отключённым. Но если шлюз лежит давно, частота уже ничего не
            # даёт, а журнал забивает, поэтому переходим на редкий шаг -
            # всё равно вчетверо чаще прежних двух минут.
            down = self._seconds_disconnected()
            if down is not None and down >= GATEWAY_FAST_RETRY_WINDOW:
                return GATEWAY_RECONNECT_SLOW_SECONDS
            return min(delay, GATEWAY_RECONNECT_MAX_SECONDS)
        return scale * delay

    async def _async_reconnect(self):
        """Task: continuously attempt to reconnect to the device."""
        attempts = 0
        # Waiting on a precondition is not a failed attempt, so it must not
        # move `attempts` (that would corrupt the reconnect report). It must
        # not spin at 1 Hz for years either: a sub-device that is genuinely
        # gone kept this loop turning every second for the life of the
        # installation. Back the idle poll off instead.
        idle_waits = 0
        try:
            while not self.is_closing:
                try:
                    # for sub-devices, if it is reported as offline then no need for reconnect.
                    if (
                        self.is_subdevice
                        and self._subdevice_off_count >= MIN_OFFLINE_EVENTS
                    ):
                        idle_waits += 1
                        await asyncio.sleep(_idle_wait(idle_waits))
                        continue

                    # for sub-devices, if the gateway isn't connected then no need for reconnect.
                    if self.gateway and (
                        not self.gateway.connected or self.gateway.is_connecting
                    ):
                        idle_waits += 1
                        await asyncio.sleep(_idle_wait(idle_waits))
                        continue

                    idle_waits = 0
                    if not self._task_connect:
                        await self.async_connect()
                    if self._task_connect:
                        await self._task_connect

                    if self.connected:
                        self._clear_gateway_down_notice()
                        if not self.is_sleep and attempts > 0:
                            # clear_warning: связь вернулась, значит следующий
                            # обрыв - новый случай и должен быть виден в журнале,
                            # а не считаться повтором вчерашнего.
                            self.info(
                                f"Reconnect succeeded on attempt: {attempts}",
                                clear_warning=True,
                            )
                            self._availability_report(
                                "reconnect_succeeded",
                                self._last_disconnect_reason or "",
                                attempts=attempts,
                            )
                        break

                    if self.is_closing:
                        break

                    attempts += 1
                    self._consecutive_connection_failures = attempts
                    if (down := self._seconds_disconnected()) is not None and (
                        down >= GATEWAY_DOWN_NOTIFY_SECONDS
                    ):
                        self._notify_gateway_down(down)
                    await asyncio.sleep(self._reconnect_delay(attempts))
                except asyncio.CancelledError:
                    # Only closing the device cancels this task. Any other
                    # cancellation leaked from awaiting a connect attempt that
                    # was cancelled by a mid-connect disconnect: the loop has to
                    # survive it and keep retrying.
                    if self.is_closing:
                        self.debug("Reconnect task has been canceled", force=True)
                        break
                    attempts += 1
                    self._consecutive_connection_failures = attempts
                    await asyncio.sleep(self._reconnect_delay(attempts))
                except Exception as ex:  # pylint: disable=broad-except
                    # A failed attempt must never kill the reconnect loop.
                    attempts += 1
                    self._consecutive_connection_failures = attempts
                    self.warning(f"Reconnect attempt {attempts} failed: {ex}")
                    await asyncio.sleep(self._reconnect_delay(attempts))
        finally:
            self._task_reconnect = None

    async def _shutdown_entities(self, exc=""):
        """Shutdown device entities"""
        # Delay shutdown.
        if not self.is_closing:
            try:
                base_delay = TIMEOUT_CONNECT + self._device_config.sleep_time
                delay = max(base_delay, AVAILABILITY_GRACE_PERIOD)
                await asyncio.sleep(delay)
            except asyncio.CancelledError as e:
                self.debug(f"Shutdown entities task has been canceled: {e}", force=True)
                return

            if self.connected or self.is_sleep or self.reconnecting:
                self._task_shutdown_entities = None
                return

        signal = f"{DOMAIN}_{self._device_config.id}"
        self._availability_report(
            "marked_unavailable",
            exc,
            grace_period_sec=AVAILABILITY_GRACE_PERIOD,
        )
        dispatcher_send(self.hass, signal, None)

        if self.is_closing:
            return

        if self.is_subdevice:
            self.info(f"Sub-device disconnected due to: {exc}")
        elif hasattr(self, "low_power"):
            m, s = divmod((int(time.monotonic() - self._last_update_time)), 60)
            h, m = divmod(m, 60)
            self.info(f"The device is still out of reach since: {h}h:{m}m:{s}s")
        else:
            self.info(f"Disconnected due to: {exc}")

        self._task_shutdown_entities = None

    def _note_key_rejection(self, reason: str) -> None:
        """Устройство оборвало соединение, не ответив на рукопожатие.

        Раньше это был тихий вечный круг: подключились, хаб сбросил соединение,
        задача подключения отменена обрывом - и до строки, которая просит ключ
        у облака, дело не доходило. На объекте три хаба перепривязали в Smart
        Life, ключ сменился у 79 устройств, а в журнале не было ни слова:
        ключи пришлось обновлять руками.
        """
        self._handshake_pending = False
        self._key_rejections += 1
        if self._key_rejections < KEY_REJECTIONS_BEFORE_SWEEP or self.is_closing:
            return
        self._key_rejections = 0
        if self._task_key_sweep is not None and not self._task_key_sweep.done():
            return
        # Задача записи, а не устройства: её снимет выгрузка записи, и её не
        # отменит очередной обрыв соединения.
        self._task_key_sweep = self._entry.async_create_background_task(
            self.hass,
            self._async_sweep_keys(reason),
            f"{DOMAIN}-key-sweep-{self._entry.entry_id}",
        )

    async def _async_sweep_keys(self, reason: str) -> None:
        """Сверить ключи всей записи с облаком и заменить сменившиеся.

        Всей записи, а не одного устройства: ключ хаба общий для всех, кто за
        ним, и каждая правка записи - её перезагрузка. Поштучное обновление
        перезагружало запись по разу на устройство.
        """
        entry = self._entry
        if entry.data.get(CONF_NO_CLOUD, True):
            return self.info(
                "Устройство обрывает соединение на рукопожатии - похоже, сменился "
                "local_key. Облако к записи не привязано, обновить ключ нечем."
            )
        cloud = self._hass_entry.cloud_data
        if cloud is None or cloud.lockdown:
            return self.info(
                "Устройство обрывает соединение на рукопожатии - похоже, сменился "
                "local_key. Изолированный режим: ключ из облака не запрашивается."
            )

        now = time.monotonic()
        last, fruitless = _KEY_SWEEPS.get(entry.entry_id, (None, 0))
        # После первой пустой сверки ждём первую паузу, после второй - вторую.
        pause = KEY_SWEEP_BACKOFF[
            min(max(fruitless - 1, 0), len(KEY_SWEEP_BACKOFF) - 1)
        ]
        if last is not None and (now - last) < pause:
            return self.debug("Сверка ключей была недавно - пропускаем")
        _KEY_SWEEPS[entry.entry_id] = (now, fruitless + 1)

        self.warning(
            f"Устройство обрывает соединение на рукопожатии ({reason}) - похоже, "
            "сменился local_key. Сверяю ключи с облаком."
        )
        # Отказ с первого раза - чаще всего устаревший токен: клиент сбрасывает
        # его на таком ответе, и второй запрос входит в облако заново.
        result = await cloud.async_get_devices_list(force_update=True)
        if isinstance(result, str) and result != "ok":
            result = await cloud.async_get_devices_list(force_update=True)
        if isinstance(result, str) and result != "ok":
            return self.warning(f"Облако не отдало список устройств: {result}")

        # Импорт по месту: replace.py нужен только здесь, а этот модуль
        # загружается раньше всех остальных.
        from . import replace as replace_mod

        try:
            summary = await replace_mod.async_refresh_keys(self.hass, entry, apply=True)
        except replace_mod.ReplaceError as err:
            return self.warning(f"Сверить ключи с облаком не удалось: {err}")

        if summary.get("applied"):
            # Ключи заменены, запись сейчас перезагрузится. Счёт пустых сверок
            # начинаем заново: следующая перепривязка - новый случай.
            _KEY_SWEEPS[entry.entry_id] = (now, 0)
            return
        self.info(
            "В облаке ключи те же, что в настройках: дело не в ключе. "
            "Проверьте версию протокола устройства и не занято ли оно другим клиентом."
        )

    async def _update_local_key(self):
        """Retrieve updated local_key from Cloud API and update the config_entry."""
        if self._entry.data.get(CONF_NO_CLOUD, True):
            return self.info("Ensure that localkey hasn't changed and it's correct")

        cloud = self._hass_entry.cloud_data
        if cloud is not None and cloud.lockdown:
            # Замок стоит и в самом клиенте, но незачем гонять запрос до него:
            # заодно в журнале будет видно причину, а не «ошибка облака».
            return self.info(
                "Изолированный режим: ключ из облака не запрашивается. "
                "Если ключ действительно сменился, замените устройство в панели."
            )

        # This runs after every failed connect. The cloud client's forced
        # refresh interval is shorter than any reconnect backoff, so a device
        # that is simply switched off produced a cloud request per attempt -
        # around a thousand a day, for as long as it stayed off.
        now = time.monotonic()
        if (now - self._last_key_refresh) < CLOUD_KEY_REFRESH_INTERVAL:
            return self.debug("Skipping the cloud key refresh: asked recently")
        self._last_key_refresh = now

        self.info(f"Trying to update local-key...")
        dev_id = self._device_config.id
        cloud_api = self._hass_entry.cloud_data
        await cloud_api.async_get_devices_list(force_update=True)

        cloud_devs = cloud_api.device_list
        if dev_id in cloud_devs:
            cloud_localkey = cloud_devs[dev_id].get(CONF_LOCAL_KEY)
            if not cloud_localkey or self.local_key == cloud_localkey:
                return

            new_data = self._entry.data.copy()
            self.local_key = cloud_localkey

            if self._node_id:
                from .core.helpers import get_gateway_by_deviceid

                # Update Node ID.
                if new_node_id := cloud_devs[dev_id].get(CONF_NODE_ID):
                    new_data[CONF_DEVICES][dev_id][CONF_NODE_ID] = new_node_id

                # Update Gateway ID and IP
                if new_gw := get_gateway_by_deviceid(dev_id, cloud_devs):
                    self.info(f"Gateway ID has been updated to: {new_gw.id}")
                    new_data[CONF_DEVICES][dev_id][CONF_GATEWAY_ID] = new_gw.id

                    discovery = self.hass.data[DOMAIN].get(DATA_DISCOVERY)
                    if discovery and (local_gw := discovery.devices.get(new_gw.id)):
                        new_ip = local_gw.get(CONF_TUYA_IP, self._device_config.host)
                        new_data[CONF_DEVICES][dev_id][CONF_HOST] = new_ip
                        self.info(f"IP has been updated to: {new_ip}")

            new_data[CONF_DEVICES][dev_id][CONF_LOCAL_KEY] = self.local_key
            new_data[ATTR_UPDATED_AT] = str(int(time.time() * 1000))
            self.hass.config_entries.async_update_entry(self._entry, data=new_data)
            self.info(f"Local-key has been updated")

    def filter_subdevices(self):
        """Remove closed subdevices that are closed."""
        self.sub_devices = {
            k: v for k, v in self.sub_devices.items() if not v.is_closing
        }

    def _dispatch_status(self):
        signal = f"{DOMAIN}_{self._device_config.id}"
        dispatcher_send(self.hass, signal, self._status)

    def _handle_event(self, old_status: dict, new_status: dict):
        """Handle events in HA when devices updated."""

        def fire_event(event, data: dict):
            """Fire events."""
            if f"{DOMAIN}_{event}" not in self.hass.bus.async_listeners():
                return
            event_data = {CONF_DEVICE_ID: self.id, **data}
            if len(event_data) > 1:
                self.hass.bus.async_fire(f"{DOMAIN}_{event}", event_data)

        event_status_update = "status_update"
        event_device_dp_triggered = "device_dp_triggered"

        if self._interface and old_status and new_status:
            # A massive number of events that can be triggered when some devices update too quickly such as temp sensors,
            # - We want only to update if status changed except for 1 DP trigger, for scene controls.
            if len(self._interface.dispatched_dps) == 1:
                dp, value = next(iter(self._interface.dispatched_dps.items()))
                data = {"dp": dp, "value": value}  # scalars: safe to publish
                fire_event(event_device_dp_triggered, data)
            if old_status != new_status:
                # Snapshot both sides. old_status IS self._status and
                # new_status IS the protocol's live cache bucket for this cid,
                # and both are mutated immediately after this call - an
                # automation reading the event later saw old_status equal to
                # new_status and could never tell what had changed.
                data = {
                    "old_status": dict(old_status),
                    "new_status": dict(new_status),
                }
                fire_event(event_status_update, data)

    def _get_gateway(self):
        """Return the gateway device of this sub device.

        Every rejection is logged: this returning None aborts the connect
        attempt silently, which left a sub-device retrying forever with
        nothing in the log but "Trying to update local-key...".
        """
        if not self._node_id:
            self.warning("Sub-device has no node id")
            return None

        if (gateway := self.gateway) is None:
            self.warning("Sub-device has no gateway device")
            return None

        # Ensure that sub-device still on the same gateway device.
        if gateway.local_key != self.local_key:
            self.warning("Sub-device localkey doesn't match the gateway localkey")
            # This will become ONLINE after successful connect
            self.subdevice_state = SubdeviceState.ABSENT
            return None
        else:
            return gateway

    @callback
    def status_updated(self, status: dict):
        """Device updated status."""
        if self._fake_gateway:
            # Fake gateways are only used to pass commands no need to update status.
            return

        self._last_update_time = time.monotonic()
        self._last_successful_update_time = self._last_update_time
        self._disconnect_started_at = None
        self._last_disconnect_reason = None
        self._consecutive_connection_failures = 0
        if self._task_shutdown_entities is not None:
            self._task_shutdown_entities.cancel()
            self._task_shutdown_entities = None
        self._handle_event(self._status, status)
        self._status.update(status)
        if self._has_reported():
            self._cancel_empty_status_retry()

        if self._unsub_status_verify is not None:
            self._unsub_status_verify()
            self._unsub_status_verify = None
        self._dispatch_status()

    @callback
    def disconnected(self, exc=""):
        """Device disconnected."""
        if not self._interface:
            # Already flagged as disconnected: make sure recovery is running,
            # e.g. for a sub-device that never connected before its gateway
            # dropped, so it can never get stuck unavailable without one.
            if not self.is_closing and not self.connected and not self.is_connecting:
                self._ensure_reconnect_task()
            return
        self._interface = None
        self._cancel_command_check()
        if self._command_watch is not None:
            self._command_watch.forget_pending()
        if self._handshake_pending:
            self._note_key_rejection(str(exc or "Connection lost"))
        if self._disconnect_started_at is None:
            self._disconnect_started_at = time.monotonic()
            self._last_disconnect_reason = str(exc or "Connection lost")
            self._availability_report("disconnect_detected", exc)

        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        self._cancel_empty_status_retry()

        if self._unsub_status_verify is not None:
            self._unsub_status_verify()
            self._unsub_status_verify = None

        for subdevice in self.sub_devices.values():
            subdevice.disconnected("Gateway disconnected")

        if self._task_connect is not None:
            self._task_connect.cancel()
            self._task_connect = None

        # If it disconnects unexpectedly.
        if self.is_closing:
            return

        self._ensure_reconnect_task()

        if self._task_shutdown_entities is not None:
            self._task_shutdown_entities.cancel()
        self._task_shutdown_entities = asyncio.create_task(
            self._shutdown_entities(exc=exc)
        )

    @callback
    def subdevice_state_updated(self, state: SubdeviceState):
        """Handle the reported states for Sub-Devices."""
        node_id = self._node_id
        old_state = self.subdevice_state
        self.subdevice_state = state

        # This will trigger if state is absent twice.
        if state == SubdeviceState.ABSENT:
            if old_state == state:
                delay = time.monotonic() - self._last_update_time
                if delay >= (HEARTBEAT_INTERVAL * 2):
                    self._subdevice_off_count = 0
                    self.disconnected("Device is absent")
                # Can be >2 subsequent payloads per one request
                elif delay > HEARTBEAT_INTERVAL:
                    self.debug(f"Sub-device is absent for {delay:.03f}s")
            return
        elif old_state == SubdeviceState.ABSENT and not self.connected:
            self.info(f"Sub-device is back {node_id}")

        is_online = state == SubdeviceState.ONLINE
        off_count = self._subdevice_off_count
        self._subdevice_off_count = 0 if is_online else off_count + 1
        # For sub-devices, the last time it is known as not absent
        self._last_update_time = time.monotonic()

        if is_online:
            return self.info(f"Sub-device is online {node_id}") if off_count else None
        else:
            off_count += 1
            if off_count == 1:
                self.warning(f"Sub-device is offline {node_id}")
            elif off_count == MIN_OFFLINE_EVENTS:
                self.disconnected("Device is offline")
