"""Честный статус устройства: что с ним на самом деле, а не только есть ли сокет.

«На связи» значило ровно одно - открыто соединение со шлюзом. Соединение общее
на всех, кто за шлюзом, поэтому «онлайн» показывали и лампа, которую шлюз сам
числит выключенной из розетки, и кондиционер, который принимает команды и не
выполняет их (объект 18.12.2026: девять кондиционеров «на связи», ни один не
включается). Здесь это разные состояния, и у каждого есть причина словами.
"""

from __future__ import annotations

import time

# Шлюз отдаёт список «в сети / не в сети» каждые 8 секунд. Один отчёт бывает
# заминкой Zigbee, три подряд - уже ответ.
HUB_OFFLINE_REPORTS = 3
# Сколько ждать, что устройство само сообщит о выполненной команде, прежде чем
# переспросить. Обычно отчёт приходит за доли секунды, на занятом шлюзе - за
# несколько секунд.
CONFIRM_DELAY = 10.0
# Одна невыполненная команда - случайность эфира. Две подряд без единого
# подтверждения между ними - устройство команд не слушается.
UNCONFIRMED_BEFORE_WARNING = 2
# Чьё «включить/выключить» обязано вернуться отчётом. Ворот, замков и кнопок
# здесь нет намеренно: их датапоинт - импульс, он сам падает обратно, и
# исправное устройство выглядело бы неслушающимся.
CONFIRMABLE_PLATFORMS = frozenset(
    {"switch", "light", "climate", "fan", "humidifier", "water_heater"}
)


def confirmable_dps(entities: list[dict] | None) -> frozenset[str]:
    """Датапоинты-выключатели устройства, выполнение которых можно проверить."""
    return frozenset(
        str(entity.get("id"))
        for entity in entities or ()
        if entity.get("platform") in CONFIRMABLE_PLATFORMS
    )


def _on_off(value) -> bool | None:
    """Включить или выключить; None - значение не про это."""
    if isinstance(value, (bool, int)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.lower() in ("on", "off"):
        return value.lower() == "on"
    return None


class CommandWatch:
    """Помнит команды «включить/выключить», на которые устройство не отозвалось."""

    def __init__(self, dps: frozenset[str]) -> None:
        self._dps = dps
        self._known: set[str] = set()
        self._pending: dict[str, bool] = {}
        self.unconfirmed = 0

    @property
    def waiting(self) -> bool:
        return bool(self._pending)

    @property
    def ignored(self) -> bool:
        return self.unconfirmed >= UNCONFIRMED_BEFORE_WARNING

    def sent(self, payload: dict) -> None:
        for dp, value in payload.items():
            dp = str(dp)
            wanted = _on_off(value)
            if dp not in self._dps or wanted is None:
                continue
            if not wanted and dp not in self._known:
                # Выключить то, о чём устройство ещё ничего не говорило: оно
                # может быть уже выключено, и тогда сообщать ему нечего.
                continue
            self._pending[dp] = wanted

    def reported(self, dps: dict) -> None:
        """Устройство (или шлюз за него) назвало значения датапоинтов."""
        for dp, value in dps.items():
            dp = str(dp)
            if dp not in self._dps:
                continue
            self._known.add(dp)
            if dp not in self._pending:
                continue
            # Сравниваем смысл, а не запись: одно устройство говорит True,
            # другое "ON". Кондиционер, которому велели "on", а он так и
            # отвечает False, команду не выполнил.
            if _on_off(value) == self._pending[dp]:
                del self._pending[dp]
                self.unconfirmed = 0

    def give_up(self) -> bool:
        """Переспросили, а команда так и не выполнена. True - пора говорить."""
        if not self._pending:
            return False
        self._pending.clear()
        self.unconfirmed += 1
        return self.unconfirmed == UNCONFIRMED_BEFORE_WARNING

    def forget_pending(self) -> None:
        """Связь оборвалась: судить о посланных командах больше не по чему."""
        self._pending.clear()


def device_state(device, grace_seconds: float) -> str:
    """Одно состояние устройства для панели.

    Порядок важен: устройство бывает сразу и «подключается», и «в окне
    ожидания», а показать надо то, с чем человек может что-то сделать.
    """
    if device is None:
        return "config"
    if device.hub_says_offline:
        return "hub_offline"
    if device.connected:
        return "ignoring" if device.commands_ignored else "online"
    if device.is_connecting:
        return "connecting"
    if device.reconnecting:
        started = device._disconnect_started_at
        if started is not None and (time.monotonic() - started) < grace_seconds:
            return "grace"
        return "reconnecting"
    if device.starting:
        return "connecting"
    return "unavailable"


def _gateway_label(gateway) -> str:
    """Имя шлюза; у шлюза, не заведённого отдельным устройством, - его адрес."""
    if gateway.is_fake_gateway:
        return f"Шлюз {gateway._device_config.host}"
    return f"Шлюз «{gateway.friendly_name}»"


def device_reason(device, state: str) -> str:
    """Почему устройство в этом состоянии - словами, для карточки и списка."""
    if device is None or state == "online":
        return ""
    gateway = device.gateway
    if state == "hub_offline":
        return (
            f"{_gateway_label(gateway)} на связи, но не видит это устройство: "
            "проверьте питание или батарейку"
        )
    if state == "ignoring":
        return (
            "Связь есть, но последние команды устройство не выполнило. Проверьте, "
            "слушается ли оно Smart Life; если да - обновите ключи или "
            "перезагрузите запись"
        )
    if gateway is not None and not gateway.connected:
        why = gateway._last_disconnect_reason
        return f"{_gateway_label(gateway)} не отвечает" + (f": {why}" if why else "")
    return device._last_disconnect_reason or ""
