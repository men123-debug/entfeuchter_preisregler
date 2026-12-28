
from __future__ import annotations

import logging
import math
from datetime import timedelta

import homeassistant.util.dt as dt_util

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    DOMAIN,
    CONF_HUMIDITY_ENTITY,
    CONF_SWITCH_ENTITY,
    CONF_PRICE_ENTITY,
    KEY_SETPOINT_MIN,
    KEY_SETPOINT_MAX,
    KEY_HYSTERESIS,
    KEY_PRICE_LOW,
    KEY_PRICE_HIGH,
    KEY_DRY_RATE_THRESHOLD,
    DEFAULT_SETPOINT_MIN,
    DEFAULT_SETPOINT_MAX,
    DEFAULT_HYSTERESIS,
    DEFAULT_PRICE_LOW,
    DEFAULT_PRICE_HIGH,
    DEFAULT_DRY_RATE_THRESHOLD,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["number", "sensor"]

# Vorläufige Einstellungen für die natürliche Trocknung
DRY_TREND_WINDOW = timedelta(minutes=30)
DRY_TREND_MIN_DURATION = timedelta(minutes=10)


def _float_state(hass: HomeAssistant, entity_id: str) -> float | None:
    """Liefert einen gültigen numerischen Sensorwert."""

    if not entity_id:
        return None

    state = hass.states.get(entity_id)

    if state is None or state.state in ("unknown", "unavailable"):
        return None

    try:
        value = float(state.state)
    except (ValueError, TypeError):
        return None

    return value if math.isfinite(value) else None


def _price_as_eur_per_mwh(
    hass: HomeAssistant, entity_id: str
) -> float | None:
    """Konvertiert Strompreise in EUR/MWh."""

    state = hass.states.get(entity_id)

    if state is None or state.state in ("unknown", "unavailable"):
        return None

    try:
        value = float(state.state)
    except (ValueError, TypeError):
        return None

    if not math.isfinite(value):
        return None

    raw_unit = state.attributes.get("unit_of_measurement")
    unit = str(raw_unit or "").strip().lower().replace(" ", "")

    if unit in {"€/mwh", "eur/mwh", "euro/mwh"}:
        return value

    if unit in {"€/kwh", "eur/kwh", "euro/kwh"}:
        return value * 1000.0

    if unit in {"ct/kwh", "cent/kwh", "c€/kwh"}:
        return value * 10.0

    _LOGGER.warning(
        "Unbekannte Preiseinheit bei %s: %s",
        entity_id,
        raw_unit,
    )

    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:

    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})

    await hass.config_entries.async_forward_entry_setups(
        entry, PLATFORMS
    )

    humidity_entity = entry.data[CONF_HUMIDITY_ENTITY]
    switch_entity = entry.data[CONF_SWITCH_ENTITY]
    price_entity = entry.data[CONF_PRICE_ENTITY]

    store = hass.data[DOMAIN][entry.entry_id]

    def _get_number(key: str, default: float) -> float:

        entity = store.get("numbers", {}).get(key)

        if entity is not None and entity.native_value is not None:
            try:
                value = float(entity.native_value)

                if math.isfinite(value):
                    return value

            except (ValueError, TypeError):
                pass

        return default

    setpoint_min = _get_number(
        KEY_SETPOINT_MIN, DEFAULT_SETPOINT_MIN
    )

    setpoint_max = _get_number(
        KEY_SETPOINT_MAX, DEFAULT_SETPOINT_MAX
    )

    if setpoint_min <= setpoint_max:
        store.setdefault(
            "current_setpoint",
            (setpoint_min + setpoint_max) / 2,
        )
    else:
        _LOGGER.error(
            "Sollwert-Minimum ist größer als Sollwert-Maximum."
        )

        store.setdefault(
            "current_setpoint",
            (DEFAULT_SETPOINT_MIN + DEFAULT_SETPOINT_MAX) / 2,
        )

    # Neue Trendhistorie beim Start
    store["humidity_samples"] = []

    def _is_switch_on() -> bool:

        state = hass.states.get(switch_entity)

        return state is not None and state.state == "on"

    async def _apply_switch(turn_on: bool) -> None:

        entity_domain = switch_entity.split(".", 1)[0]

        service = "turn_on" if turn_on else "turn_off"

        await hass.services.async_call(
            entity_domain,
            service,
            {"entity_id": switch_entity},
            blocking=False,
        )

        _LOGGER.info(
            "Entfeuchter %s: %s",
            switch_entity,
            service,
        )

    # Feuchtigkeitsmessungen speichern
    def _record_humidity_sample(humidity: float) -> None:

        now = dt_util.utcnow()

        samples = store.setdefault("humidity_samples", [])

        samples.append((now, humidity))

        cutoff = now - DRY_TREND_WINDOW

        samples[:] = [
            (stamp, value)
            for stamp, value in samples
            if stamp >= cutoff
        ]

        if len(samples) > 100:
            del samples[:-100]

    # Natürliche Trocknungsrate berechnen
    def _natural_drying_rate() -> float | None:

        now = dt_util.utcnow()

        cutoff = now - DRY_TREND_WINDOW

        samples = [
            (stamp, value)
            for stamp, value in store.get("humidity_samples", [])
            if stamp >= cutoff
        ]

        if len(samples) < 2:
            return None

        first_time, first_value = samples[0]
        last_time, last_value = samples[-1]

        elapsed = last_time - first_time

        if elapsed < DRY_TREND_MIN_DURATION:
            return None

        elapsed_hours = elapsed.total_seconds() / 3600

        if elapsed_hours <= 0:
            return None

        return (last_value - first_value) / elapsed_hours

    # Feuchtigkeitsregelung
    async def _evaluate_humidity() -> None:

        humidity = _float_state(hass, humidity_entity)

        if humidity is None:
            _LOGGER.warning(
                "Kein gültiger Feuchtigkeitswert vorhanden."
            )
            return

        setpoint = float(store["current_setpoint"])

        hysteresis = max(
            0.0,
            _get_number(KEY_HYSTERESIS, DEFAULT_HYSTERESIS),
        )

        dry_rate_threshold = _get_number(
            KEY_DRY_RATE_THRESHOLD,
            DEFAULT_DRY_RATE_THRESHOLD,
        )

        switch_is_on = _is_switch_on()

        # Natürliche Trocknung nur erkennen,
        # solange der Entfeuchter ausgeschaltet ist.
        rate = _natural_drying_rate()

        if (
            not switch_is_on
            and rate is not None
            and rate <= dry_rate_threshold
            and humidity >= setpoint
        ):

            _LOGGER.info(
                "Natürliche Trocknung erkannt: %.2f %%/h. "
                "Entfeuchter bleibt im Standby.",
                rate,
            )

            return

        # Einschalten am Sollwert
        # Ausschalten unterhalb des Sollwerts minus Hysterese
        switch_off_threshold = setpoint - hysteresis

        if humidity >= setpoint and not switch_is_on:

            _LOGGER.info(
                "Feuchtigkeit %.1f%% erreicht Sollwert %.1f%%.",
                humidity,
                setpoint,
            )

            await _apply_switch(True)

        elif (
            humidity <= switch_off_threshold
            and switch_is_on
        ):

            _LOGGER.info(
                "Feuchtigkeit %.1f%% unterschreitet "
                "Abschaltgrenze %.1f%%.",
                humidity,
                switch_off_threshold,
            )

            await _apply_switch(False)

    # Strompreis auswerten
    async def _evaluate_price() -> None:

        price = _price_as_eur_per_mwh(
            hass, price_entity
        )

        price_low = _get_number(
            KEY_PRICE_LOW, DEFAULT_PRICE_LOW
        )

        price_high = _get_number(
            KEY_PRICE_HIGH, DEFAULT_PRICE_HIGH
        )

        setpoint_min = _get_number(
            KEY_SETPOINT_MIN, DEFAULT_SETPOINT_MIN
        )

        setpoint_max = _get_number(
            KEY_SETPOINT_MAX, DEFAULT_SETPOINT_MAX
        )

        if price_low >= price_high:

            _LOGGER.error(
                "Günstige Preisgrenze muss kleiner "
                "als teure Preisgrenze sein."
            )

        elif setpoint_min > setpoint_max:

            _LOGGER.error(
                "Sollwert-Minimum darf nicht "
                "größer als Sollwert-Maximum sein."
            )

        elif price is not None:

            if price < price_low:

                store["current_setpoint"] = setpoint_min

                _LOGGER.info(
                    "Strom günstig: %.2f EUR/MWh. "
                    "Sollwert: %.1f%%.",
                    price,
                    setpoint_min,
                )

            elif price > price_high:

                store["current_setpoint"] = setpoint_max

                _LOGGER.info(
                    "Strom teuer: %.2f EUR/MWh. "
                    "Sollwert: %.1f%%.",
                    price,
                    setpoint_max,
                )

            else:

                _LOGGER.info(
                    "Strompreis im mittleren Bereich. "
                    "Sollwert bleibt bei %.1f%%.",
                    store["current_setpoint"],
                )

        # Aktuellen Sollwert aktualisieren
        sensor = store.get("setpoint_sensor")

        if sensor is not None:
            sensor.update_value(
                store["current_setpoint"]
            )

        await _evaluate_humidity()

    # Änderungen der Sensoren überwachen
    @callback
    def _on_price_change(event):
        hass.async_create_task(_evaluate_price())

    @callback
    def _on_humidity_change(event):

        humidity = _float_state(hass, humidity_entity)

        if humidity is not None:
            _record_humidity_sample(humidity)

        hass.async_create_task(_evaluate_humidity())

    @callback
    def _on_parameter_change(event):
        hass.async_create_task(_evaluate_price())

    # Erste Feuchtigkeitsmessung speichern
    initial_humidity = _float_state(
        hass, humidity_entity
    )

    if initial_humidity is not None:
        _record_humidity_sample(initial_humidity)

    unsubscribers = [
        async_track_state_change_event(
            hass, [price_entity], _on_price_change
        ),
        async_track_state_change_event(
            hass, [humidity_entity], _on_humidity_change
        ),
    ]

    # Auch Änderungen der einstellbaren Parameter überwachen
    number_entity_ids = [
        entity.entity_id
        for entity in store.get("numbers", {}).values()
        if getattr(entity, "entity_id", None)
    ]

    if number_entity_ids:

        unsubscribers.append(
            async_track_state_change_event(
                hass,
                number_entity_ids,
                _on_parameter_change,
            )
        )

    store["unsub"] = unsubscribers

    # Initiale Berechnung beim Start
    await _evaluate_price()

    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:

    store = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})

    for unsub in store.get("unsub", []):
        unsub()

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unload_ok
