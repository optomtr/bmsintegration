"""Code shared between all platforms."""

import asyncio
import inspect
import logging
import re
import time
from typing import Any, Coroutine, Callable

from homeassistant.core import HomeAssistant, State, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError

from homeassistant.const import (
    CONF_DEVICES,
    CONF_DEVICE_CLASS,
    CONF_ENTITIES,
    CONF_ENTITY_CATEGORY,
    CONF_FRIENDLY_NAME,
    CONF_HOST,
    CONF_ICON,
    CONF_ID,
    CONF_PLATFORM,
    EntityCategory,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.helpers.device_registry import DeviceInfo, async_get as async_get_dev_reg
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)

from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .core import pytuya
from .registry_compat import device_by_identifier
from .coordinator import HassLocalTuyaData, TuyaDevice
from .const import (
    device_registry_fields,
    ATTR_STATE,
    CONF_DEFAULT_VALUE,
    CONF_ID,
    CONF_NODE_ID,
    CONF_OFFSET,
    CONF_OPTIMISTIC,
    CONF_PASSIVE_ENTITY,
    CONF_RESTORE_ON_RECONNECT,
    CONF_SCALING,
    DEFAULT_OPTIMISTIC,
    DOMAIN,
    RESTORE_STATES,
    DeviceConfig,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    domain: str,
    entity_class: Any,
    flow_schema: Callable,
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    async_setup_services: Coroutine[HomeAssistant, list, None] = None,
):
    """Set up a Tuya platform based on a config entry.

    This is a generic method and each platform should lock domain and
    entity_class with functools.partial.
    """
    entities = []
    hass_entry_data: HassLocalTuyaData = hass.data[DOMAIN][config_entry.entry_id]

    for dev_id in config_entry.data[CONF_DEVICES]:
        dev_entry: dict = config_entry.data[CONF_DEVICES][dev_id]

        host = dev_entry.get(CONF_HOST)
        node_id = dev_entry.get(CONF_NODE_ID)
        device_key = f"{host}_{node_id}" if node_id else host

        if device_key not in hass_entry_data.devices:
            continue

        entities_to_setup = [
            entity
            for entity in dev_entry[CONF_ENTITIES]
            if entity[CONF_PLATFORM] == domain
        ]

        if entities_to_setup:
            device: TuyaDevice = hass_entry_data.devices[device_key]
            device_entities = []
            dps_config_fields = list(get_dps_for_platform(flow_schema))

            for entity_config in entities_to_setup:
                # Add DPS used by this platform to the request list
                for dp_conf in dps_config_fields:
                    if dp_conf in entity_config:
                        device.dps_to_request[entity_config[dp_conf]] = None

                device_entities.append(
                    entity_class(
                        device,
                        dev_entry,
                        entity_config[CONF_ID],
                        # we need add_entites_callback in-case we want to add sub-entites, such as electric sensor "phase_a"
                        add_entites_callback=async_add_entities,
                    )
                )
            device.add_entities(device_entities)
            entities.extend(device_entities)
    # Once the entities have been created, add to the TuyaDevice instance
    if entities:
        async_add_entities(entities)

        if async_setup_services:
            await async_setup_services(hass, entities)


def get_dps_for_platform(flow_schema):
    """Return config keys for all platform keys that depends on a datapoint."""
    for key, value in flow_schema(None).items():
        if hasattr(value, "container") and value.container is None:
            yield key.schema


def get_entity_config(config_entry, dp_id) -> dict:
    """Return entity config for a given DPS id."""
    for entity in config_entry[CONF_ENTITIES]:
        if entity[CONF_ID] == dp_id:
            return entity
    raise Exception(f"missing entity config for id {dp_id}")



def _core_takes_via_device_id() -> bool:
    """Знает ли регистр устройств этого ядра ключ via_device_id.

    Минимальная версия Home Assistant у интеграции - 2025.1, а ключ появился
    только с 2026.9; спрашиваем само ядро, а не номер версии.
    """
    try:
        from homeassistant.helpers.device_registry import DeviceRegistry

        return "via_device_id" in inspect.signature(
            DeviceRegistry.async_get_or_create
        ).parameters
    except (ImportError, AttributeError, TypeError, ValueError):
        return False


VIA_DEVICE_ID_SUPPORTED = _core_takes_via_device_id()

# Пауза между слитыми командами одному Zigbee-устройству (см. _send_queued).
ZIGBEE_COMMAND_GAP = 0.5

# Как часто повторять в журнале ту же ошибку разбора отчёта (см.
# _status_updated_contained). Реже - неисправность не видна, чаще - журнал
# пухнет: отчёты идут всё время, пока прибор включён.
STATUS_ERROR_REPEAT_SECONDS = 3600
# Сколько разных ошибок одна сущность помнит. Больше не бывает: это дыры в
# разборе, а не поток данных; предел - чтобы память не росла годами.
STATUS_ERROR_MEMORY = 16
_DIGITS = re.compile(r"\d+")


class LocalTuyaEntity(RestoreEntity, pytuya.ContextualLogger):
    """Representation of a Tuya entity."""

    _attr_device_class = None
    _attr_has_entity_name = True
    _attr_should_poll = False
    # Сливать ли команды, пока предыдущая в пути (см. _queue_latest). Только
    # для состояний: у кнопки и ИК-пульта пять нажатий - это пять команд.
    _latest_command_wins = False
    _queued_command: tuple | None = None
    _command_sender = None
    _status_errors: dict | None = None

    def __init__(
        self, device: TuyaDevice, device_config: dict, dp_id: str, logger, **kwargs
    ):
        """Initialize the Tuya entity."""
        super().__init__()
        self._device = device
        self._device_config = DeviceConfig(device_config)
        self._config = get_entity_config(device_config, dp_id)
        self._dp_id = dp_id
        self._status = {}
        self._state = None
        self._last_state = None
        self._stored_states: State | None = None
        self.hass = device.hass
        self.componet_add_entities: AddEntitiesCallback = kwargs.get(
            "add_entites_callback"
        )
        self._loaded = False

        # Default value is available to be provided by Platform entities if required
        self._default_value = self._config.get(CONF_DEFAULT_VALUE)

        """ Restore on connect setting is available to be provided by Platform entities
        if required"""
        dev = self._device_config
        self.set_logger(logger, dev.id, dev.enable_debug, dev.name)
        self.debug(f"Initialized {self._config.get(CONF_PLATFORM)} [{self.name}]")

    async def async_added_to_hass(self):
        """Subscribe localtuya events."""
        await super().async_added_to_hass()

        self.debug(f"Adding {self.entity_id} with configuration: {self._config}")

        stored_data = await self.async_get_last_state()
        if stored_data:
            self._stored_states = stored_data
            self.status_restored(stored_data)

        def _update_handler(status: dict | None):
            """Update entity state when status was updated."""
            if status is None:
                # Device was reported unavailable: drop the cached status so
                # the `available` property reflects it.
                self._status = {}
            else:
                # Mirror the device cache instead of merging into ours. The
                # device always dispatches its whole status, so a merge could
                # only ever add keys - which made the optimistic rollback
                # unreachable: rolling back a first-ever command pops the
                # datapoint from the device cache, and a merge kept the
                # optimistic value here forever.
                self._status = dict(status)

            if not self._loaded:
                self._loaded = True
                self.connection_made()

            if status:
                self._status_updated_contained()

            # Always write the state: HA's state machine deduplicates identical
            # state+attribute writes on its own. Suppressing writes here froze
            # platform attributes (climate temperatures, light brightness,
            # cover positions, the entire fan state, lock/water_heater/vacuum
            # state) and stranded entities in `unavailable` after a reconnect
            # whenever DP values had not changed while the device was offline.
            self.schedule_update_ha_state()

        signal = f"{DOMAIN}_{self._device_config.id}"

        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal, _update_handler)
        )

        signal = f"{DOMAIN}_entity_{self._device_config.id}"
        async_dispatcher_send(self.hass, signal, self.entity_id)

    def _status_updated_contained(self) -> None:
        """status_updated, ошибка которого не уходит в ядро.

        Обработчик отчётов зовёт ядро на каждый толчок устройства. Ошибка
        разбора, выпущенная наружу, - это ERROR с трассировкой в журнале на
        КАЖДЫЙ отчёт, а запись состояния после неё не происходила, и сущность
        замирала. Одно странное значение от прибора - и годы журнала по
        несколько килобайт на отчёт. Здесь та же ошибка пишется один раз (и
        снова через час, чтобы длящаяся неисправность оставалась видна),
        повторы - на уровне debug, а состояние записывается всё равно.
        """
        try:
            self.status_updated()
        except Exception as ex:  # pylint: disable=broad-except
            # Числа в тексте ошибки - это значения из отчёта: без них «то же
            # самое» никогда не совпало бы.
            key = f"{type(ex).__name__}: {_DIGITS.sub('#', str(ex))}"
            now = time.monotonic()
            if self._status_errors is None:
                self._status_errors = {}
            last = self._status_errors.get(key)
            if last is not None and now - last < STATUS_ERROR_REPEAT_SECONDS:
                self._logger.debug(
                    "Отчёт устройства не разобран для %s (повтор): %s",
                    self.entity_id,
                    key,
                )
                return
            if key not in self._status_errors and (
                len(self._status_errors) >= STATUS_ERROR_MEMORY
            ):
                self._status_errors.pop(next(iter(self._status_errors)))
            self._status_errors[key] = now
            self._logger.error(
                "Отчёт устройства не разобран для %s, состояние может отставать: %s",
                self.entity_id,
                ex,
                exc_info=True,
            )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Переименование entity_id - на месте, без снятия и повторного добавления.

        Ничего у сущности не привязано к entity_id: подписка на отчёты идёт по
        id устройства, состояние для восстановления переносит ядро. Без этого
        хука ядро 2026.11 переименовывает класс с собственными
        async_added_to_hass/async_will_remove_from_hass, снимая сущность и
        добавляя заново, а в 2027.11 этот путь уберёт. Хук ядра появился в
        2026.11 - на старом ядре его никто не зовёт, но и падать он не должен.
        """
        parent = getattr(super(), "async_entity_id_changed", None)
        if parent is not None:
            parent(old_entity_id)

    @property
    def extra_state_attributes(self):
        """Return entity specific state attributes to be saved.

        These attributes are then available for restore when the
        entity is restored at startup.
        """
        attributes = {}
        if self._state is not None:
            attributes[ATTR_STATE] = self._state
        elif self._last_state is not None:
            attributes[ATTR_STATE] = self._last_state

        self.debug(f"Entity {self.name} - Additional attributes: {attributes}")
        return attributes

    @property
    def device_info(self):
        """Return device information for the device registry."""
        device_config = self._device_config
        # Поля собираем заранее: с 2026.12 DeviceInfo - dataclass, и запись по
        # ключу (device_info["..."]) ядро уберёт в 2027.12. Создание с
        # именованными полями одинаково работает и на старых ядрах.
        fields = {
            # Serial numbers are unique identifiers within a specific domain
            "identifiers": {(DOMAIN, f"local_{device_config.id}")},
            **device_registry_fields(device_config),
        }
        if self._device.is_subdevice and self._device.id != self._device.gateway.id:
            # Only claim a parent that actually exists. Nothing registers a
            # device directly - a registry entry appears because an entity
            # declares it - so a hub whose datapoints are cloud-only has no
            # entities and therefore no registry entry, and pointing at it
            # left every child orphaned in the device tree.
            #
            # Родитель ставится через via_device_id - номер записи шлюза в
            # реестре. Прежний ключ via_device (кортеж идентификатора) ядро
            # выводит из оборота: с 2026.9 предупреждает о нём при каждом
            # запуске, при переименовании сущности через реестр уже падает с
            # RuntimeError - и сущность не добавляется до перезагрузки записи
            # (с объекта: так отвалились light.lk_lenta_local и
            # switch.lk_lenta_dnd), а в 2027.8 его уберут совсем. Запись
            # шлюза к этому моменту есть: async_setup_entry регистрирует
            # шлюзы до того, как поднимаются платформы.
            #
            # Поиск - через registry_compat: async_get_device в 2027.8
            # перестанет работать, а на 2026.1 нового поиска ещё нет. Шлюз
            # регистрируется в той же записи конфигурации, что и мы.
            gateway_ident = (DOMAIN, f"local_{self._device.gateway.id}")
            entry = getattr(self._device, "_entry", None)
            gateway = device_by_identifier(
                async_get_dev_reg(self.hass),
                gateway_ident,
                getattr(entry, "entry_id", None),
            )
            if gateway is not None:
                if VIA_DEVICE_ID_SUPPORTED:
                    fields["via_device_id"] = gateway.id
                else:
                    # Ядро до 2026.9 ключа via_device_id не знает: регистр
                    # падал с TypeError на каждой сущности за шлюзом (с
                    # объекта на 2026.6.4 - 121 сущность из 136 без
                    # состояния). Там работает прежний via_device.
                    fields["via_device"] = gateway_ident
        return DeviceInfo(**fields)

    @property
    def name(self) -> str:
        """Get name of Tuya entity."""
        return getattr(self, "_attr_name", self._config.get(CONF_FRIENDLY_NAME))

    @property
    def icon(self) -> str | None:
        """Icon of the entity."""
        return self._config.get(CONF_ICON, None)

    @property
    def unique_id(self) -> str:
        """Return unique device identifier."""
        if getattr(self, "_attr_unique_id") is not None:
            return self._attr_unique_id

        return f"local_{self._device_config.id}_{self._dp_id}"

    @property
    def available(self) -> bool:
        """Return if device is available or not."""
        # A sleeping device is only reachable in short windows, so cached
        # values keep it available. For every other device the connection
        # decides: having a (possibly restored) status must not keep a dead
        # device available forever.
        if self._device.is_sleep and self._status:
            return True
        return self._device.available

    @property
    def entity_category(self) -> str:
        """Return the category of the entity."""
        if category := self._config.get(CONF_ENTITY_CATEGORY):
            return EntityCategory(category) if category != "None" else None
        else:
            # Set Default values for unconfigured devices.
            if platform := self._config.get(CONF_PLATFORM):
                # Call default_category from config_flow  to set default values!
                # This will be removed after a while, this is only made to convert who came from main integration.
                # new users will be forced to choose category from config_flow.
                from .config_flow import default_category

                return default_category(platform)
        return None

    @property
    def device_class(self):
        """Return the class of this device."""
        attr_device_class = getattr(self, "_attr_device_class")
        return attr_device_class or self._config.get(CONF_DEVICE_CLASS)

    def has_config(self, attr) -> bool:
        """Return if a config parameter has a valid value."""
        value = self._config.get(attr, "-1")
        return value is not None and value != "-1"

    def dp_value(self, key, default=None) -> Any | None:
        """Return cached value for DPS index or Entity Config Key. else default None"""
        requested_dp = str(key)
        # If requested_dp in DP ID, get cached value.
        if (value := self._status.get(requested_dp)) or value is not None:
            return value

        # If requested_dp is an config key get config dp then get cached value.
        if (conf_key := self._config.get(requested_dp)) or conf_key is not None:
            if (value := self._status.get(conf_key)) or value is not None:
                return value

        if value is None:
            value = default
            # self.debug(f"{self.name}: is requesting unknown DP Value {key}", force=True)

        return value

    def status_updated(self) -> None:
        """Device status was updated.

        Override in subclasses and update entity specific state.
        """
        state = self.dp_value(self._dp_id)
        if state is None and self._state is not None:
            # Отчёт по СОСЕДНЕМУ датапоинту будит все сущности устройства.
            # Если нашего в отчёте нет - это молчание, а не новое значение:
            # затирать известное состояние нельзя. Батарейные приборы шлют
            # часть своих датапоинтов раз в сутки, а шлюз держит в кэше
            # только то, что от них получил.
            return
        self._state = state

        # Keep record in last_state as long as not during connection/re-connection,
        # as last state will be used to restore the previous state
        if (state is not None) and (not self._device.is_connecting):
            self._last_state = state

    def status_restored(self, stored_state: State) -> None:
        """Device status was restored.

        Override in subclasses and update entity specific state.
        """
        raw_state = stored_state.attributes.get(ATTR_STATE)
        if raw_state is not None:
            self._last_state = raw_state
            self.debug(
                f"Restoring state for entity: {self.name} - state: {str(self._last_state)}"
            )

    def connection_made(self):
        """The connection has made with the device and status retrieved. configure entity based on it.

        Override in subclasses and update entity initialization based on detected DPS.
        """
        stored_data = self._stored_states
        if self._status == RESTORE_STATES and stored_data:
            self._status.pop("0", True)
            if self._dp_id in self._status:
                return
            if stored_data.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                # Prefer the raw DP value kept in the attributes: the HA state
                # is a string ("on"/"off"), and writing that into the DP cache
                # made bool("off") true - a restored "off" switch showed as ON,
                # and the string was later sent back to a device expecting a
                # native value.
                raw_value = stored_data.attributes.get(ATTR_STATE)
                value = raw_value if raw_value is not None else stored_data.state
                self.debug(f"{self.name}: Restore state: {value}")
                self._status[self._dp_id] = value

    def default_value(self):
        """Return default value of this entity.

        Override in subclasses to specify the default value for the entity.
        """
        # Check if default value has been set - if not, default to the entity defaults.
        if self._default_value is None:
            self._default_value = self.entity_default_value()

        return self._default_value

    def entity_default_value(self):  # pylint: disable=no-self-use
        """Return default value of the entity type.

        Override in subclasses to specify the default value for the entity.
        """
        return 0

    def scale(self, value, scale_only=False):
        """Return the scaled factor of the value, else same value."""
        scale_factor = self._config.get(CONF_SCALING)
        offset = self._config.get(CONF_OFFSET)
        if isinstance(value, (int, float)):
            if scale_factor is not None:
                value = value * scale_factor
            if not scale_only and offset is not None:
                value = value + offset
            value = round(value, 2)

        return value

    async def restore_state_when_connected(self) -> None:
        """Restore if restore_on_reconnect is set, or if no status has been yet found.

        Which indicates a DPS that needs to be set before it starts returning
        status.
        """
        restore_on_reconnect = self._config.get(CONF_RESTORE_ON_RECONNECT, False)
        passive_entity = self._config.get(CONF_PASSIVE_ENTITY, False)
        dp_id = str(self._dp_id)

        if not restore_on_reconnect and (dp_id in self._status or not passive_entity):
            self.debug(
                f"Entity {self.name} (DP {self._dp_id}) - Not restoring as restore on reconnect is "
                + "disabled for this entity and the entity has an initial status "
                + "or it is not a passive entity"
            )
            return

        self.debug(f"Attempting to restore state for entity: {self.name}")
        # Attempt to restore the current state - in case reset.
        restore_state = self._state

        # If no state stored in the entity currently, go from last saved state
        if (restore_state == STATE_UNKNOWN) | (restore_state is None):
            self.debug("No current state for entity")
            restore_state = self._last_state

        # If no current or saved state, then use the default value
        if restore_state is None:
            if passive_entity:
                self.debug("No last restored state - using default")
                restore_state = self.default_value()
            else:
                self.debug("Not a passive entity and no state found - aborting restore")
                return

        self.debug(
            f"Entity {self.name} (DP {self._dp_id}) - Restoring state: {str(restore_state)}"
        )

        # Manually initialise
        await self._device.set_dp(restore_state, self._dp_id)

    @property
    def optimistic(self) -> bool:
        """Return whether commands should assume success immediately."""
        return bool(self._config.get(CONF_OPTIMISTIC, DEFAULT_OPTIMISTIC))

    async def _send_dps_background(self, status: dict, applied: dict, previous: dict) -> None:
        """Send DPS in the background, restoring the state if it fails."""
        try:
            await self._device.set_dps(status)
        except TimeoutError as ex:
            # Ответ не пришёл - это НЕ отказ. Занятый шлюз выполняет команду и
            # опаздывает с подтверждением. Откат здесь превращал удавшееся
            # действие в неверный показ: на объекте свет фактически гас, а
            # Home Assistant возвращал «включено» и оставался врать, потому что
            # исправлять его было нечему - устройство ведь изменилось, просто
            # промолчало. Держим ожидаемое значение и идём переспрашивать.
            self.debug(f"Подтверждение не пришло, сверимся с устройством: {ex}")
            self._device.schedule_status_verify()
        except Exception as ex:  # pylint: disable=broad-except
            self.warning(f"Optimistic command failed: {ex}")
            # Отказ, обрыв, закрытая сессия: устройство действительно не
            # изменилось и поправить нас ему нечем - откатываемся сами.
            self._device.restore_optimistic_status(applied, previous)

    async def async_set_dps(self, status: dict, optimistic_status: dict | None = None):
        """Set DPS, optionally returning to Home Assistant optimistically."""
        # Sleeping devices are handled by the device layer, which queues the
        # command until the device wakes up. Going through the optimistic
        # path would reject the command instead.
        if not self.optimistic or self._device.is_sleep:
            await self._device.set_dps(status)
            return

        if not self._device.connected:
            raise HomeAssistantError(f"Device {self._device_config.name} is not connected")

        optimistic_status = optimistic_status or status
        # The device records the expectation in its own and the protocol's
        # caches and dispatches it to every entity of the device, so a partial
        # confirmation from the device cannot bounce sibling datapoints back
        # to their stale cached values.
        applied, previous = self._device.apply_optimistic_status(optimistic_status)
        if self._latest_command_wins:
            self._queue_latest(status, applied, previous)
            return
        self._run_in_background(self._send_dps_background(status, applied, previous))

    def _run_in_background(self, coro):
        # Tie the task to the config entry so it is cancelled on unload
        # instead of outliving the integration.
        entry = getattr(self, "platform", None) and self.platform.config_entry
        if entry is not None:
            return entry.async_create_background_task(
                self.hass, coro, f"{DOMAIN}-optimistic-{self.unique_id}"
            )
        return self.hass.async_create_task(coro)

    def _queue_latest(self, status: dict, applied: dict, previous: dict) -> None:
        """Пока команда в пути, новые сливаются в одну - уходит последняя.

        С объекта: цвет купола «очень долго меняется», хотя из Smart Life
        через тот же хаб - сразу. Круг выбора цвета шлёт команду на каждое
        движение пальца, и все они уходили разом: пять за 90 мс. Zigbee-лента
        переваривает их по одной, отвечала на старые ещё секунды, а три
        последних не выполнила вовсе - купол остался зелёным при выбранном
        красном. Для состояния света промежуточные значения не нужны: важно
        только последнее.
        """
        if self._queued_command is None:
            self._queued_command = (dict(status), dict(applied), dict(previous))
        else:
            queued_status, queued_applied, queued_previous = self._queued_command
            queued_status.update(status)
            queued_applied.update(applied)
            # Откатывать слитую команду - к тому, что было до первой из них.
            for dp, value in previous.items():
                queued_previous.setdefault(dp, value)
        if self._command_sender is None or self._command_sender.done():
            self._command_sender = self._run_in_background(self._send_queued())

    async def _send_queued(self) -> None:
        while self._queued_command is not None:
            queued, self._queued_command = self._queued_command, None
            await self._send_dps_background(*queued)
            if self._queued_command is not None and self._device.is_subdevice:
                # «Принято» от шлюза - это «шлюз получил», а не «лампа
                # выполнила»: по Zigbee это ещё 0,2-0,5 с. Следующая команда,
                # посланная сразу, налезала на незаконченную, и лента теряла
                # её отчёт, а бывало и саму команду.
                await asyncio.sleep(ZIGBEE_COMMAND_GAP)

    async def async_set_dp(self, value, dp_id):
        """Set a single DP, optionally returning to Home Assistant optimistically."""
        await self.async_set_dps({dp_id: value}, {dp_id: value})
