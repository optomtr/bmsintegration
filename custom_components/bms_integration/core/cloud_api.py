"""Class to perform requests to Tuya Cloud APIs."""

import aiohttp
import asyncio
import hashlib
import hmac
import json
import logging
import time


DEVICES_UPDATE_INTERVAL = 300
DEVICES_UPDATE_INTERVAL_FORCED = 10
# Without an explicit timeout a stalled cloud connection could hang a
# config flow step or a key refresh indefinitely.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Изолированный режим. Облако для этой интеграции - вспомогательное: оно нужно
# только чтобы подтянуть ключи и список устройств при настройке. Управление
# всегда идёт по локальной сети. На объектах, где выход наружу недопустим,
# режим запрещает обмен целиком, в единственной точке, откуда интеграция
# ходит в интернет.
LOCKDOWN_REASON = "Изолированный режим: обмен с облаком Tuya запрещён настройками"
LOCKDOWN_LOG_INTERVAL = 3600.0

# Облако отвергло токен раньше его срока: его отозвали или заменили (тот же
# облачный проект на другом Home Assistant входит заново и гасит наш токен -
# на объекте он жил минуту-две). Без сброса клиент считал токен живым до его
# собственного срока, и каждый запрос падал до перезагрузки записи.
TOKEN_INVALID_CODES = ("1010", "1011")

_LOGGER = logging.getLogger(__name__)

TUYA_ENDPOINTS = {
    # Regions code
    "Central Europe Data Center": "eu",
    "China Data Center": "cn",
    "Eastern America Data Center": "ea",
    "India Data Center": "in",
    "Western America Data Center": "us",
    "Western Europe Data Center": "we",
    "Singapore Data Center": "sg",
}


# Signature algorithm.
def calc_sign(msg, key):
    """Calculate signature for request."""
    sign = (
        hmac.new(
            msg=bytes(msg, "latin-1"),
            key=bytes(key, "latin-1"),
            digestmod=hashlib.sha256,
        )
        .hexdigest()
        .upper()
    )
    return sign


class CustomAdapter(logging.LoggerAdapter):
    """Adapter logger for cloud api."""

    def process(self, msg, kwargs):
        return f"[{self.extra.get('prefix', '')}] {msg}", kwargs


class AioHttpSession:
    """
    A class to manage a shared aiohttp.ClientSession.
    Ensures that only one session is created, based on active usage counts.
    """

    _session: aiohttp.ClientSession = None
    _active_requests = 0

    async def __get_session(self):
        """
        Create ClientSession if it doesn't exist yet.
        Increases the active requests to keep track of current session uses.

        Returns: aiohttp.ClientSession
        """
        if self._session is None:
            self._session = aiohttp.ClientSession()
        self._active_requests += 1
        return self._session

    async def __close_session(self):
        """Close session only if this is the last used of session."""
        self._active_requests -= 1

        if self._session and self._active_requests <= 0:
            # Сессия отцепляется ДО await: пока закрытие ждёт, новый запрос
            # уже успевал взять ту же закрываемую сессию, и aiohttp отвечал
            # RuntimeError("Session is closed") мимо обработки ошибок сети.
            # Теперь такой запрос заводит себе новую.
            session, self._session = self._session, None
            await session.close()

    async def __aenter__(self):
        return await self.__get_session()

    async def __aexit__(self, exc_type, exc, tb):
        await self.__close_session()


class TuyaCloudApi:
    """Class to send API calls."""

    def __init__(self, region_code, client_id, secret, user_id):
        """Initialize the class."""
        # user_id can be missing when the user submitted an empty cloud form.
        uid = str(user_id or "")
        self._logger = CustomAdapter(
            logging.getLogger(__name__),
            {"prefix": f"{uid[:3]}...{uid[-3:]}" if uid else "no-uid"},
        )

        self._session = AioHttpSession()
        self._client_id = client_id
        self._secret = secret
        self._user_id = user_id
        self._access_token = ""
        # Сроки токена и списка устройств - по монотонным часам: стенные
        # часы коробки без интернета могут уйти вперёд, а после NTP вернуться
        # назад, и тогда токен «жил» годами, а список устройств не обновлялся.
        self._token_expire_time: float = 0
        # Изолированный режим: жёсткий запрет любого обмена с облаком.
        self._lockdown = False
        self._lockdown_last_log = 0.0
        self.blocked_requests = 0

        if region_code == "ea":
            self._base_url = "https://openapi-ueaz.tuyaus.com"
        elif region_code == "we":
            self._base_url = "https://openapi-weaz.tuyaeu.com"
        elif region_code == "sg":
            self._base_url = "https://openapi-sg.iotbing.com"
        else:
            self._base_url = f"https://openapi.tuya{region_code}.com"

        self.device_list = {}
        self.cached_device_list = {}

        self._last_devices_update = time.monotonic()

    def generate_payload(self, method, timestamp, url, headers, body=None):
        """Generate signed payload for requests."""
        payload = self._client_id + self._access_token + timestamp

        payload += method + "\n"
        # Content-SHA256
        payload += hashlib.sha256(bytes((body or "").encode("utf-8"))).hexdigest()
        payload += (
            "\n"
            + "".join(
                [
                    "%s:%s\n" % (key, headers[key])  # Headers
                    for key in headers.get("Signature-Headers", "").split(":")
                    if key in headers
                ]
            )
            + "\n/"
            + url.split("//", 1)[-1].split("/", 1)[-1]  # Url
        )
        # self._logger.debug("PAYLOAD: %s", payload)
        return payload

    # Замок общий на процесс, а не только на экземпляр: мастер настройки
    # создаёт СВОЙ клиент облака, и позаписной флаг его бы не остановил. Если
    # хотя бы одна запись объявила объект изолированным, наружу не ходит
    # никто - это и есть смысл режима.
    _global_lockdown = False

    @classmethod
    def set_global_lockdown(cls, enabled: bool) -> None:
        """Запретить обмен с облаком всем клиентам этого процесса."""
        if enabled != cls._global_lockdown:
            _LOGGER.warning(
                "Изолированный режим %s для всей интеграции",
                "включён" if enabled else "снят",
            )
        cls._global_lockdown = enabled

    @property
    def lockdown(self) -> bool:
        """Запрещён ли обмен с облаком."""
        return self._lockdown or TuyaCloudApi._global_lockdown

    def set_lockdown(self, enabled: bool) -> None:
        """Включить или снять изолированный режим для этого клиента."""
        if enabled != self._lockdown:
            self._logger.warning(
                "Изолированный режим %s: обмен с облаком Tuya %s",
                "включён" if enabled else "снят",
                "запрещён" if enabled else "разрешён",
            )
        self._lockdown = enabled
        if not enabled:
            self._lockdown_last_log = 0.0

    def _note_blocked(self, method: str, url: str) -> None:
        """Посчитать и, не заливая журнал, сообщить о заблокированном запросе."""
        self.blocked_requests += 1
        now = time.time()
        if now - self._lockdown_last_log < LOCKDOWN_LOG_INTERVAL:
            self._logger.debug("Изолированный режим: запрос %s %s не отправлен", method, url)
            return
        self._lockdown_last_log = now
        self._logger.warning(
            "Изолированный режим: запрос к облаку не отправлен (%s %s). "
            "Заблокировано с момента запуска: %d",
            method,
            url,
            self.blocked_requests,
        )

    async def async_make_request(self, method, url, body=None, headers={}):
        """Perform requests."""
        # Единственная точка, из которой интеграция выходит в интернет: и
        # обновление токена, и все запросы идут через неё. Проверка стоит
        # первой, до обновления токена - оно тоже сетевой запрос.
        if self.lockdown:
            self._note_blocked(method, url)
            # Форма ответа как у ошибки Tuya: вызывающие уже умеют её разбирать.
            return {"success": False, "code": "lockdown", "msg": LOCKDOWN_REASON}

        # obtain new token if expired.
        if not self.token_validate and self._token_expire_time != -1:
            if (res := await self.async_get_access_token()) and res != "ok":
                return self._logger.debug(f"Refresh Token failed due to: {res}")

        timestamp = str(int(time.time() * 1000))
        # Подписывается и отправляется ОДНА и та же строка. Раньше подпись
        # считалась от пустого тела, а уходило json.dumps(None) == "null", и
        # облако отвечало «sign invalid» (1004) на первый же POST - запрос
        # билета для открытия замка. Словарь в подпись не шёл вовсе: .encode()
        # у него нет. До облачного замка интеграция ходила только GET-ами.
        body_text = "" if body is None else json.dumps(body)
        if body_text:
            headers = {**headers, "Content-Type": "application/json"}
        payload = self.generate_payload(method, timestamp, url, headers, body_text)
        default_par = {
            "client_id": self._client_id,
            "access_token": self._access_token,
            "sign": calc_sign(payload, self._secret),
            "t": timestamp,
            "sign_method": "HMAC-SHA256",
        }
        full_url = self._base_url + url

        async def _read_json(resp):
            """Return the JSON body, tolerating non-JSON error pages."""
            if resp.status >= 400:
                self._logger.debug(
                    "Tuya cloud returned HTTP %s for %s", resp.status, url
                )
            # Gateways and CDNs answer with HTML on 5xx: do not let the
            # content-type check raise.
            data = await resp.json(content_type=None)
            if (
                isinstance(data, dict)
                and str(data.get("code")) in TOKEN_INVALID_CODES
                and self._token_expire_time != -1
            ):
                # Следующий запрос обновит токен сам. Во время обновления
                # (-1) не трогаем: метку снимает async_get_access_token.
                self._token_expire_time = 0
                self._access_token = ""
            return data

        async with self._session as session:
            try:
                if method == "GET":
                    async with session.get(
                        full_url,
                        headers=dict(default_par, **headers),
                        timeout=REQUEST_TIMEOUT,
                    ) as resp:
                        return await _read_json(resp)

                if method == "POST":
                    async with session.post(
                        full_url,
                        headers=dict(default_par, **headers),
                        data=body_text,
                        timeout=REQUEST_TIMEOUT,
                    ) as resp:
                        return await _read_json(resp)

                if method == "PUT":
                    async with session.put(
                        full_url,
                        headers=dict(default_par, **headers),
                        data=body_text,
                        timeout=REQUEST_TIMEOUT,
                    ) as resp:
                        return await _read_json(resp)
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, TimeoutError, ValueError) as ex:
                # ValueError covers a body that is not valid JSON. Anything
                # escaping here would leave the token sentinel below stuck.
                self._logger.debug(f"Failed to send request to tuya cloud: {ex}")
                return False

    async def async_get_access_token(self) -> str | None:
        """Obtain a valid access token."""
        # The -1 sentinel suppresses re-entrant refreshes while this request
        # is in flight. The try/finally guarantees it is cleared even on an
        # unexpected error: leaving it set permanently disabled every future
        # refresh, so all later cloud calls went out with an empty token.
        self._token_expire_time = -1
        self._access_token = ""
        succeeded = False
        try:
            if not (
                resp := await self.async_make_request("GET", "/v1.0/token?grant_type=1")
            ):
                return self._logger.debug(f"Failed to retrieve a valid token")

            if not isinstance(resp, dict) or not resp.get("success"):
                code = resp.get("code") if isinstance(resp, dict) else "unknown"
                msg = resp.get("msg") if isinstance(resp, dict) else resp
                return f"Error {code}: {msg}"

            req_results = resp.get("result") or {}
            if not (access_token := req_results.get("access_token")):
                return self._logger.debug("Token response contained no access token")

            expire_time = int(req_results.get("expire_time", 3600))
            self._token_expire_time = time.monotonic() + expire_time
            self._access_token = access_token
            succeeded = True
            return "ok"
        finally:
            if not succeeded:
                # 0 means "expired": the next request retries the refresh.
                self._token_expire_time = 0

    async def async_get_devices_list(self, force_update=False) -> str | None:
        """Obtain the list of devices associated to a user. - force_update will ignore last update check."""
        interval = (
            DEVICES_UPDATE_INTERVAL_FORCED if force_update else DEVICES_UPDATE_INTERVAL
        )
        if (
            self.device_list
            and time.monotonic() - (self._last_devices_update + interval) < 0
        ):
            return self._logger.debug(f"Devices has been updated a minutes ago.")

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v1.0/users/{self._user_id}/devices"
            )
        ):
            return self._logger.debug(f"Failed to retrieve a devices list")

        if not resp["success"]:
            return f"Error {resp['code']}: {resp['msg']}"

        self.device_list.update({dev["id"]: dev for dev in resp["result"]})

        self._last_devices_update = time.monotonic()
        return "ok"

    async def async_get_devices_dps_query(self):
        """Update All the devices dps_data."""
        # asyncio.wait() raises on an empty set, and swallowed task
        # exceptions used to surface as "Task exception was never retrieved".
        if not self.device_list:
            return "ok"

        await asyncio.gather(
            *(
                self.async_get_device_functions(devid)
                for devid in list(self.device_list)
            ),
            return_exceptions=True,
        )
        return "ok"

    async def async_get_device_specifications(self, device_id) -> dict[str, dict]:
        """Obtain the DP ID mappings for a device."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v1.1/devices/{device_id}/specifications"
            )
        ):
            return self._logger.debug(f"Failed to retrieve a device specifications")

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_groups_raw(self, device_id) -> dict:
        """Группы, в которых состоит устройство, и подробности каждой - как есть.

        Отдаём сырой ответ облака намеренно: документация Tuya не перечисляет
        поля ответа, а нам нужно увидеть, есть ли среди них localId - адрес
        Zigbee-группы внутри шлюза. Без него групповую команду не собрать, а
        приложение получает его через свой мобильный API, которого у нас нет.
        """
        out: dict = {"device_id": device_id, "groups": []}
        resp = await self.async_make_request(
            "GET", url=f"/v2.0/cloud/thing/group/device/{device_id}"
        )
        out["by_device"] = resp
        if not resp or not resp.get("success"):
            return out
        result = resp.get("result")
        items = result if isinstance(result, list) else (result or {}).get("list") or []
        for item in items:
            group_id = item.get("id") or item.get("group_id") if isinstance(item, dict) else item
            if not group_id:
                continue
            detail = await self.async_make_request(
                "GET", url=f"/v2.0/cloud/thing/group/{group_id}"
            )
            out["groups"].append({"group_id": group_id, "detail": detail})
        return out

    async def async_get_device_query_properties(self, device_id) -> dict[dict, str]:
        """Obtain the DP ID mappings for a device correctly! Note: This won't works if the subscription expired."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v2.0/cloud/thing/{device_id}/shadow/properties"
            )
        ):
            return self._logger.debug(f"Failed to retrieve a device properties")

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_query_things_data_model(
        self, device_id
    ) -> dict[str, dict]:
        """Obtain the DP ID mappings for a device."""

        if not (
            resp := await self.async_make_request(
                "GET", url=f"/v2.0/cloud/thing/{device_id}/model"
            )
        ):
            return self._logger.debug(f"Failed to retrieve a device data model")

        if not resp["success"]:
            return {}, f"Error {resp['code']}: {resp['msg']}"

        return resp["result"], "ok"

    async def async_get_device_functions(self, device_id) -> dict[str, dict]:
        """Pull Devices Properties and Specifications to devices_list"""
        cached = device_id in self.cached_device_list
        if cached and (dps_data := self.cached_device_list[device_id].get("dps_data")):
            self.device_list[device_id]["dps_data"] = dps_data
            return dps_data

        device_data = {}
        get_data = [
            self.async_get_device_specifications(device_id),
            self.async_get_device_query_properties(device_id),
            self.async_get_device_query_things_data_model(device_id),
        ]
        try:
            specs, query_props, query_model = await asyncio.gather(*get_data)
        except (Exception,) as ex:
            self._logger.debug(f"Failed to get DPS functions for {device_id} - {ex}")
            return

        # Each helper returns None (not a tuple) when its request fails, so
        # unpacking or indexing it used to raise TypeError and abort the whole
        # auto-configure step.
        def _result(value):
            """Return (data, status) for a helper result, tolerating None."""
            if isinstance(value, tuple) and len(value) == 2:
                return value
            return {}, "failed"

        specs, query_props, query_model = (
            _result(specs),
            _result(query_props),
            _result(query_model),
        )

        if query_props[1] == "ok":
            device_data = {
                str(p["dp_id"]): p
                for p in (query_props[0].get("properties") or [])
                if p.get("dp_id") is not None
            }
        if specs[1] == "ok":
            for func in specs[0].get("functions", {}):
                if str(func.get("dp_id")) in device_data:
                    device_data[str(func["dp_id"])].update(func)
                elif dp_id := func.get("dp_id"):
                    device_data[str(dp_id)] = func
        if query_model[1] == "ok":
            try:
                model_data = json.loads(query_model[0]["model"])
            except (KeyError, TypeError, ValueError) as ex:
                self._logger.debug(f"Invalid data model for {device_id}: {ex}")
                model_data = {}
            services = (model_data.get("services") or [{}])[0]
            properties = services.get("properties")
            for dp_data in properties if properties else {}:
                refactored = {
                    "id": dp_data.get("abilityId"),
                    # "code": dp_data.get("code"),
                    "accessMode": dp_data.get("accessMode"),
                    # values: json.loads later
                    # json.dumps instead of str().replace("'", '"'): the old
                    # form produced the literal "None" (invalid JSON) for a
                    # missing typeSpec and corrupted any value containing a
                    # quote or apostrophe (e.g. a unit of "'C").
                    "values": json.dumps(dp_data.get("typeSpec") or {}),
                }
                if str(dp_data["abilityId"]) in device_data:
                    device_data[str(dp_data["abilityId"])].update(refactored)
                else:
                    refactored["code"] = dp_data.get("code")
                    device_data[str(dp_data["abilityId"])] = refactored

        if "28841002" in str(query_props[1]):
            # No permissions This affect auto configure feature.
            self.device_list[device_id]["localtuya_note"] = str(query_props[1])

        if device_data:
            self.device_list[device_id]["dps_data"] = device_data
            self.cached_device_list.update({device_id: self.device_list[device_id]})

        return device_data

    async def async_connect(self):
        """Connect to cloudAPI"""
        if (res := await self.async_get_access_token()) and res != "ok":
            self._logger.warning("Cloud API connection failed: %s", res)
            return "authentication_failed", res
        if res and (res := await self.async_get_devices_list()) and res != "ok":
            self._logger.warning("Cloud API connection failed: %s", res)
            return "device_list_failed", res
        if res:
            self._logger.info("Cloud API connection succeeded.")
        return True, res

    @property
    def token_validate(self):
        """Return whether token is expired or not"""
        cur_time = time.monotonic()
        expire_time = self._token_expire_time - 30

        return expire_time >= cur_time
