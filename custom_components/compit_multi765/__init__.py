"""Compit MULTI 765 (iNext) – odczyt, bezpieczny zapis nastaw i sterowanie pogodowe.

Stan pochodzi z chmury iNext (API mobilne co 2 min, pełny stan co 10 min).
Jeśli działa lokalny most „Compit C14 Bridge” (MQTT), integracja dodatkowo:
  * bierze świeże wartości wprost ze sterownika,
  * zapisuje przez niego parametry potwierdzone zapisem (szybciej, bez chmury),
  * działa dalej na danych lokalnych, gdy chmura iNext nie odpowiada.
"""

from __future__ import annotations

from datetime import timedelta
import json
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.event import async_call_later

import time
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import async_get_integration

import aiohttp
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import CompitApi, CompitAuthError, CompitError
from .const import (
    CONF_DEVICE_ID,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_PREFIX,
    DEFAULT_LOCAL_PREFIX,
    DOMAIN,
    DUMP_FILENAME,
    FULL_READ_WAIT_S,
    FULL_STATE_INTERVAL_S,
    MIN_CYCLE_GAP_S,
    NUMBERS,
    SWITCHES,
    REFRESH_AFTER_WRITE_S,
    WRITE_HOLD_S,
    CONTROLLER_READ_INTERVAL_S,
    SCAN_INTERVAL_SECONDS,
)
from .fuel import FuelTracker
from .local import LocalBridge
from .power import PowerProfiles
from .weather import WeatherControl
from .web import CompitFullState

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.SELECT,
]


class CompitCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Łączy stan podstawowy (API mobilne, co 2 min) z pełnym stanem (co 10 min)."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: CompitApi,
        device_id: int,
        full: CompitFullState | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{device_id}",
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.api = api
        self.device_id = device_id
        self.full = full
        self._full_params: dict[str, dict[str, Any]] = {}
        self._full_meta: dict[str, Any] = {}
        self._full_ts: float = 0.0
        self._force_full = True
        self._base_codes: set[str] = set()
        self._pending: dict[str, tuple[Any, float]] = {}
        self._last_ctrl_read: float = 0.0
        self.local: LocalBridge | None = None
        self._cloud: dict[str, Any] | None = None  # ostatni stan z chmury (bez nakładek)
        self.cloud_ok = True

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            state = await self.api.get_state(self.device_id)
        except CompitAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except CompitError as err:
            if self._cloud is not None and self.local is not None and self.local.active:
                if self.cloud_ok:
                    _LOGGER.warning(
                        "Compit MULTI765: chmura iNext nie odpowiada (%s) – praca na danych z mostu lokalnego",
                        err,
                    )
                self.cloud_ok = False
                return self._compose()
            raise UpdateFailed(str(err)) from err
        if not self.cloud_ok:
            _LOGGER.warning("Compit MULTI765: chmura iNext znów odpowiada")
        self.cloud_ok = True

        if self.full is not None and (
            self._force_full or time.monotonic() - self._full_ts > FULL_STATE_INTERVAL_S
        ):
            try:
                full = await self.full.get_full_state()
                self._full_params = {
                    p["code"]: p for p in full.get("params", []) if p and "code" in p
                }
                self._full_meta = {"last_full_update_at": full.get("last_full_update_at")}
                self._full_ts = time.monotonic()
                self._force_full = False
            except CompitError as err:
                # Pełny stan jest dodatkiem – jego brak nie wyłącza integracji.
                _LOGGER.warning("Compit MULTI765: pełny stan niedostępny: %s", err)

        base = [p for p in state.get("params", []) if p and "code" in p]
        self._base_codes = {p["code"] for p in base}
        merged = dict(self._full_params)
        for p in base:  # stan podstawowy jest świeższy – nadpisuje kopię pełną
            merged[p["code"]] = p
        self._cloud = {
            **state,
            **self._full_meta,
            "full_mode": self.full.mode if self.full else None,
            "params": list(merged.values()),
        }
        self._maybe_controller_read()
        return self._compose()

    def _compose(self) -> dict[str, Any]:
        """Stan z chmury + świeże odczyty z mostu lokalnego + świeżo zapisane wartości."""
        cloud = self._cloud or {}
        merged = {p["code"]: dict(p) for p in cloud.get("params", []) if p and "code" in p}
        local = self.local
        source = "cloud" if self.cloud_ok else "local"
        if local is not None:
            overlay = local.fresh_params()
            if not self.cloud_ok:
                # bez chmury temperatury bierzemy z ramki stanu (pełne stopnie)
                overlay = {**local.status_params(), **overlay}
            for code, value in overlay.items():
                if code in merged:
                    merged[code]["value"] = value
            if overlay and self.cloud_ok:
                source = "cloud+local"
        self._apply_pending(merged)
        return {
            **cloud,
            "source": source,
            "local_bridge": local.diagnostics() if local is not None else None,
            "params": list(merged.values()),
        }

    @callback
    def _local_updated(self) -> None:
        """Nowe dane z mostu – przeliczamy stan bez ruszania harmonogramu odpytywania chmury."""
        if self._cloud is None:
            return
        self.data = self._compose()
        self.async_update_listeners()

    def _apply_pending(self, merged: dict[str, dict[str, Any]]) -> None:
        """Świeżo zapisane wartości wygrywają z nieaktualną kopią w chmurze."""
        now = time.monotonic()
        for code, (value, ts) in list(self._pending.items()):
            p = merged.get(code)
            if now - ts > WRITE_HOLD_S or p is None:
                if p is not None and p.get("value") != value:
                    _LOGGER.warning(
                        "Compit MULTI765: %s – po zapisie %s sterownik nadal zgłasza %s",
                        code, value, p.get("value"),
                    )
                self._pending.pop(code, None)
            elif p.get("value") == value:
                self._pending.pop(code, None)  # potwierdzone
            else:
                merged[code] = {**p, "value": value}

    @callback
    def _maybe_controller_read(self) -> None:
        """Co godzinę zleca bramce odczyt wszystkich parametrów (kopia w chmurze się starzeje)."""
        if self.full is None or time.monotonic() - self._last_ctrl_read < CONTROLLER_READ_INTERVAL_S:
            return
        self._last_ctrl_read = time.monotonic()
        self.hass.async_create_background_task(self._async_quiet_controller_read(), f"{DOMAIN}_controller_read")

    async def _async_quiet_controller_read(self) -> None:
        try:
            await self.full.request_controller_read()
        except CompitError as err:
            _LOGGER.debug("Compit MULTI765: odczyt ze sterownika nieudany: %s", err)
            return
        for delay in FULL_READ_WAIT_S:
            async_call_later(self.hass, delay, self._delayed_full_refresh)

    async def async_controller_read(self) -> None:
        """„Pobierz grupę”: bramka czyta parametry ze sterownika, potem odświeżamy."""
        if self.full is None:
            raise HomeAssistantError("Pełny stan niedostępny")
        try:
            await self.full.request_controller_read()
        except CompitError as err:
            raise HomeAssistantError(str(err)) from err
        for delay in FULL_READ_WAIT_S:
            async_call_later(self.hass, delay, self._delayed_full_refresh)

    async def _delayed_full_refresh(self, _now: Any) -> None:
        self._force_full = True
        await self.async_request_refresh()

    def param(self, code: str) -> dict[str, Any] | None:
        """Zwraca słownik parametru o danym kodzie (albo None)."""
        for p in (self.data or {}).get("params", []):
            if p and p.get("code") == code:
                return p
        return None

    def value(self, code: str) -> Any:
        p = self.param(code)
        return None if p is None else p.get("value")

    def _validate(self, code: str, value: float) -> None:
        """Sprawdza zakres i reguły DTR. Rzuca HomeAssistantError, gdy zapis jest niebezpieczny."""
        spec = NUMBERS.get(code) or SWITCHES.get(code)
        if spec is None:
            raise HomeAssistantError(f"Parametr {code} nie jest dopuszczony do zapisu")
        if not spec["min"] <= value <= spec["max"]:
            raise HomeAssistantError(
                f"{code}: wartość {value} poza bezpiecznym zakresem {spec['min']}–{spec['max']}"
            )
        p = self.param(code)
        if p is None or not p.get("write"):
            raise HomeAssistantError(f"Sterownik nie pozwala zapisać {code}")

        def other(c: str) -> float:
            v = self.value(c)
            if v is None:
                raise HomeAssistantError(f"Brak aktualnej wartości {c} – zapis wstrzymany")
            return float(v)

        if code == "__pidwentylatorpmax" and value <= other("__pidwentylatorpmin"):
            raise HomeAssistantError("Obroty went. Pmax muszą być wyższe niż Pmin (DTR)")
        if code == "__pidwentylatorpmin" and value >= other("__pidwentylatorpmax"):
            raise HomeAssistantError("Obroty went. Pmin muszą być niższe niż Pmax (DTR)")
        if code == "__pidczascyklu" and value + MIN_CYCLE_GAP_S > other("__pidczascyklumin"):
            raise HomeAssistantError(
                f"Czas cyklu Pmax musi być krótszy od Pmin o min. {MIN_CYCLE_GAP_S} s (DTR)"
            )
        if code == "__pidczascyklumin" and value - MIN_CYCLE_GAP_S < other("__pidczascyklu"):
            raise HomeAssistantError(
                f"Czas cyklu Pmin musi być dłuższy od Pmax o min. {MIN_CYCLE_GAP_S} s (DTR)"
            )
        if code == "__obrotywent2mocmax" and value <= other("__pidobrotywent2mocmin"):
            raise HomeAssistantError("Obroty went. 2 Pmax muszą być wyższe niż Pmin (DTR)")
        if code == "__pidobrotywent2mocmin" and value >= other("__obrotywent2mocmax"):
            raise HomeAssistantError("Obroty went. 2 Pmin muszą być niższe niż Pmax (DTR)")

    async def async_write(self, code: str, value: float) -> None:
        """Bezpieczny zapis: walidacja → most lokalny albo chmura → odświeżenie po chwili."""
        value = int(round(value))
        self._validate(code, value)
        if self.value(code) == value:
            return
        old = self.value(code)
        if self.local is not None and self.local.can_write(code):
            self._pending[code] = (value, time.monotonic())
            self._announce_write(code, old, value)
            self.hass.async_create_background_task(
                self._async_local_write(code, value), f"{DOMAIN}_local_write_{code}"
            )
            return
        await self._async_cloud_write(code, value, old)

    async def _async_local_write(self, code: str, value: int) -> None:
        """Zapis przez most (potwierdzenie w ciągu ~20–60 s); przy porażce – chmura."""
        if await self.local.async_write(code, value):
            if code not in self._base_codes and self.full is not None and self.cloud_ok:
                # kopia pełnego stanu w chmurze dowie się o zmianie po odczycie ze sterownika
                self._last_ctrl_read = time.monotonic()
                await self._async_quiet_controller_read()
            self._local_updated()
            return
        if not self.cloud_ok:
            self._pending.pop(code, None)
            _LOGGER.error("Compit MULTI765: zapis %s = %s nieudany (most i chmura)", code, value)
            self._local_updated()
            return
        _LOGGER.warning("Compit MULTI765: %s = %s – ponawiam przez chmurę", code, value)
        try:
            await self._async_cloud_write(code, value, None, announce=False)
        except HomeAssistantError as err:
            self._pending.pop(code, None)
            _LOGGER.error("Compit MULTI765: zapis %s = %s nieudany: %s", code, value, err)
            await self.async_request_refresh()

    def _announce_write(self, code: str, old: Any, value: int) -> None:
        self.hass.bus.async_fire(
            f"{DOMAIN}_parameter_set",
            {"device_id": self.device_id, "code": code, "old": old, "new": value},
        )
        p = self.param(code)
        if p is not None:
            p["value"] = value
        self.async_update_listeners()

    async def _async_cloud_write(self, code: str, value: int, old: Any, announce: bool = True) -> None:
        try:
            if code in self._base_codes or self.full is None:
                await self.api.set_parameter(self.device_id, code, value)
            else:
                await self.full.set_parameter(code, value)
        except CompitError as err:
            raise HomeAssistantError(str(err)) from err
        self._pending[code] = (value, time.monotonic())
        if code not in self._base_codes and self.full is not None:
            # Kopia w chmurze zna nową wartość dopiero po odczycie ze sterownika.
            self._last_ctrl_read = time.monotonic()
            self.hass.async_create_background_task(
                self._async_quiet_controller_read(), f"{DOMAIN}_controller_read"
            )

        if announce:
            self._announce_write(code, old, value)

        for delay in REFRESH_AFTER_WRITE_S:
            async_call_later(self.hass, delay, self._delayed_refresh)

    async def _delayed_refresh(self, _now: Any) -> None:
        await self.async_request_refresh()


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
CARD_URL = f"/{DOMAIN}/compit-boiler-card.js"


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Udostępnia kartę Lovelace „Kocioł Compit” (custom:compit-boiler-card)."""
    integration = await async_get_integration(hass, DOMAIN)
    path = Path(__file__).parent / "frontend" / "compit-boiler-card.js"
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(path), True)])
    add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    api = CompitApi(
        async_get_clientsession(hass),
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
    )
    device_id = entry.data[CONF_DEVICE_ID]
    full: CompitFullState | None = None
    try:
        await api.authenticate()
    except CompitAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except CompitError as err:
        raise ConfigEntryNotReady(str(err)) from err
    try:
        gates = await api.get_gates()
        for gate in gates.get("gates", []):
            if any(d.get("id") == device_id for d in gate.get("devices", [])):
                web_session = async_create_clientsession(
                    hass, cookie_jar=aiohttp.CookieJar()
                )
                full = CompitFullState(
                    api,
                    web_session,
                    entry.data[CONF_EMAIL],
                    entry.data[CONF_PASSWORD],
                    gate_id=gate["id"],
                    gate_code=gate["code"],
                    device_id=device_id,
                )
                break
        if full is not None:
            await full.detect()
    except CompitError as err:
        _LOGGER.warning("Compit MULTI765: pełny stan wyłączony: %s", err)
        full = None

    coordinator = CompitCoordinator(hass, api, device_id, full)
    if entry.options.get(CONF_LOCAL_ENABLED, True):
        coordinator.local = LocalBridge(
            hass,
            entry.options.get(CONF_LOCAL_PREFIX) or DEFAULT_LOCAL_PREFIX,
            coordinator._local_updated,
        )
        await coordinator.local.async_start()
        entry.async_on_unload(coordinator.local.async_stop)
    await coordinator.async_config_entry_first_refresh()
    coordinator.weather = WeatherControl(hass, coordinator, dict(entry.options))
    coordinator.fuel = FuelTracker(hass, coordinator, entry.entry_id)
    await coordinator.fuel.async_load()
    coordinator.fuel.handle_update()
    entry.async_on_unload(coordinator.async_add_listener(coordinator.fuel.handle_update))
    coordinator.power = PowerProfiles(hass, coordinator, entry.entry_id)
    await coordinator.power.async_load()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.weather.async_start()
    entry.async_on_unload(coordinator.weather.async_stop)
    coordinator.power.async_start()
    entry.async_on_unload(coordinator.power.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async def handle_dump(call: ServiceCall) -> dict[str, Any]:
        """Zapisuje pełną odpowiedź API (bramki + stan) do pliku w /config."""
        gates = await api.get_gates()
        state = await api.get_state(coordinator.device_id)
        dump = {
            "created": dt_util.now().isoformat(),
            "device_id": coordinator.device_id,
            "gates": gates.get("gates", gates) if isinstance(gates, dict) else gates,
            "state": state,
        }
        path = hass.config.path(DUMP_FILENAME)

        def _write() -> None:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(dump, fh, ensure_ascii=False, indent=2)

        await hass.async_add_executor_job(_write)
        params = state.get("params", []) if isinstance(state, dict) else []
        _LOGGER.warning(
            "Compit MULTI765: zapisano %d parametrów do %s", len(params), path
        )
        return {"file": path, "params": len(params)}

    if not hass.services.has_service(DOMAIN, "dump_parameters"):
        hass.services.async_register(
            DOMAIN,
            "dump_parameters",
            handle_dump,
            supports_response=SupportsResponse.OPTIONAL,
        )
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and not hass.config_entries.async_loaded_entries(DOMAIN):
        hass.services.async_remove(DOMAIN, "dump_parameters")
    return unloaded
