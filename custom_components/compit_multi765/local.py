"""Lokalny most C14 (aplikacja „Compit C14 Bridge”) przez MQTT.

Most stoi między modułem CPT-LAN a chmurą iNext i publikuje w MQTT:
  {prefix}/availability   online / offline
  {prefix}/status         ramka stanu sterownika (co ~20–40 s)
  {prefix}/param/<kod>    wartości parametrów odczytane ze sterownika
  {prefix}/registers      mapa kod → rejestr z flagą "confirmed"
  {prefix}/bridge         stan mostu i chmury
  {prefix}/write/result   wyniki zapisów
Zapis: {prefix}/write  {"register": "<kod>", "value": N}

Integracja używa mostu tylko gdy działa (świeża ramka stanu) i tylko dla
parametrów potwierdzonych zapisem. W każdym innym przypadku zostaje chmura.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .const import LOCAL_PARAM_MAX_AGE_S, LOCAL_STATUS_MAX_AGE_S, LOCAL_WRITE_TIMEOUT_S

_LOGGER = logging.getLogger(__name__)

# ramka stanu → kody iNext (temperatury w pełnych stopniach)
STATUS_CODES = {
    "boiler_temp": "__tkotla",
    "return_temp": "__tpowrotu",
    "setpoint": "__tkotzad",
    "fuel_level": "__poziompaliwa",
}


class LocalBridge:
    """Subskrypcje MQTT mostu i lokalny zapis parametrów."""

    def __init__(self, hass: HomeAssistant, prefix: str, on_update: Callable[[], None]) -> None:
        self.hass = hass
        self.prefix = prefix.strip().strip("/")
        self._on_update = on_update
        self._unsubs: list[Callable[[], None]] = []
        self.online = False
        self.status: dict[str, Any] = {}
        self.status_ts = 0.0
        self.params: dict[str, tuple[int, float]] = {}
        self.registers: dict[str, dict[str, Any]] = {}
        self.bridge: dict[str, Any] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._update_handle: asyncio.TimerHandle | None = None
        self.stats = {"local_writes": 0, "local_write_failures": 0}

    # ------------------------------------------------------------ start / stop
    async def async_start(self) -> None:
        if not self.prefix:
            return
        if not self.hass.config_entries.async_entries("mqtt"):
            _LOGGER.debug("Compit MULTI765: brak MQTT – most lokalny nieużywany")
            return
        from homeassistant.components import mqtt

        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            _LOGGER.warning("Compit MULTI765: MQTT niedostępne – most lokalny nieużywany")
            return
        topics = {
            "availability": self._on_availability,
            "status": self._on_status,
            "param/+": self._on_param,
            "registers": self._on_registers,
            "bridge": self._on_bridge,
            "write/result": self._on_write_result,
        }
        for sub, handler in topics.items():
            self._unsubs.append(
                await mqtt.async_subscribe(self.hass, f"{self.prefix}/{sub}", handler)
            )
        _LOGGER.info("Compit MULTI765: nasłuch mostu lokalnego na %s/#", self.prefix)

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._update_handle:
            self._update_handle.cancel()
        for fut in self._waiters.values():
            if not fut.done():
                fut.cancel()
        self._waiters.clear()

    # ------------------------------------------------------------ stan
    @property
    def active(self) -> bool:
        """Most działa i sterownik odpowiadał niedawno."""
        return self.online and time.monotonic() - self.status_ts < LOCAL_STATUS_MAX_AGE_S

    @property
    def cloud_state(self) -> str | None:
        return self.bridge.get("cloud")

    def can_write(self, code: str) -> bool:
        reg = self.registers.get(code)
        return self.active and bool(reg and reg.get("confirmed"))

    def fresh_params(self) -> dict[str, int]:
        """Parametry odczytane ze sterownika w ostatnich minutach."""
        if not self.active:
            return {}
        now = time.monotonic()
        return {c: v for c, (v, ts) in self.params.items() if now - ts < LOCAL_PARAM_MAX_AGE_S}

    def status_params(self) -> dict[str, int]:
        if not self.active:
            return {}
        return {code: self.status[key] for key, code in STATUS_CODES.items() if self.status.get(key) is not None}

    def diagnostics(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "online": self.online,
            "active": self.active,
            "cloud": self.cloud_state,
            "status_age_s": round(time.monotonic() - self.status_ts) if self.status_ts else None,
            "fresh_params": len(self.fresh_params()),
            "writable": sorted(c for c, r in self.registers.items() if r.get("confirmed")),
            **self.stats,
        }

    # ------------------------------------------------------------ MQTT
    @callback
    def _notify(self) -> None:
        """Zbiera serię wiadomości (po sesji przychodzi ich kilkanaście) w jedno odświeżenie."""
        if self._update_handle is None:
            self._update_handle = self.hass.loop.call_later(2, self._fire_update)

    @callback
    def _fire_update(self) -> None:
        self._update_handle = None
        self._on_update()

    @staticmethod
    def _json(payload: Any) -> Any:
        try:
            return json.loads(payload)
        except (TypeError, ValueError):
            return None

    @callback
    def _on_availability(self, msg) -> None:
        self.online = msg.payload == "online"
        self._notify()

    @callback
    def _on_status(self, msg) -> None:
        data = self._json(msg.payload)
        if not isinstance(data, dict):
            return
        self.status = data
        # wiadomość zachowana (retain) może być stara – liczy się tylko świeża
        ts = data.get("ts")
        age = time.time() - ts if isinstance(ts, (int, float)) else (1e9 if msg.retain else 0)
        self.status_ts = time.monotonic() - max(age, 0)
        # Ramka stanu przychodzi co ~20 s prosto ze sterownika – to najświeższa
        # temperatura zadana (także po zmianie na panelu kotła).
        setpoint = data.get("setpoint")
        if isinstance(setpoint, (int, float)) and age < LOCAL_STATUS_MAX_AGE_S:
            self.params["__tkotzad"] = (int(setpoint), self.status_ts)
        self._notify()

    @callback
    def _on_param(self, msg) -> None:
        if msg.retain:
            return  # nie wiadomo, jak stara – czekamy na świeży odczyt
        code = msg.topic.rsplit("/", 1)[-1]
        try:
            value = int(msg.payload)
        except (TypeError, ValueError):
            return
        self.params[code] = (value, time.monotonic())
        self._notify()

    @callback
    def _on_registers(self, msg) -> None:
        data = self._json(msg.payload)
        if isinstance(data, dict):
            self.registers = data

    @callback
    def _on_bridge(self, msg) -> None:
        data = self._json(msg.payload)
        if isinstance(data, dict):
            self.bridge = data

    @callback
    def _on_write_result(self, msg) -> None:
        data = self._json(msg.payload)
        if not isinstance(data, dict):
            return
        status = data.get("status")
        code = data.get("code") or (data.get("request") or {}).get("register")
        if status == "queued" or code not in self._waiters:
            return
        fut = self._waiters.pop(code)
        if not fut.done():
            fut.set_result(data)

    # ------------------------------------------------------------ zapis
    async def async_write(self, code: str, value: int) -> bool:
        """Zapis przez most; True gdy sterownik potwierdził wartość."""
        from homeassistant.components import mqtt

        if (old := self._waiters.pop(code, None)) and not old.done():
            old.cancel()
        fut: asyncio.Future = self.hass.loop.create_future()
        self._waiters[code] = fut
        await mqtt.async_publish(
            self.hass, f"{self.prefix}/write", json.dumps({"register": code, "value": value})
        )
        try:
            async with asyncio.timeout(LOCAL_WRITE_TIMEOUT_S):
                result = await fut
        except TimeoutError:
            self._waiters.pop(code, None)
            result = {"status": "timeout"}
        except asyncio.CancelledError:
            return False
        ok = result.get("status") == "ok"
        if ok:
            self.stats["local_writes"] += 1
            self.params[code] = (value, time.monotonic())
            _LOGGER.warning("Compit MULTI765: zapisano lokalnie %s = %s", code, value)
        else:
            self.stats["local_write_failures"] += 1
            _LOGGER.warning(
                "Compit MULTI765: zapis lokalny %s = %s nieudany (%s)", code, value, result
            )
        return ok
