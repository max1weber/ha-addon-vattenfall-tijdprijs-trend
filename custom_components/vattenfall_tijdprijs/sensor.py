# SPDX-License-Identifier: AGPL-3.0-only

import inspect
import logging
from datetime import datetime, timedelta

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_DYNAMIC_MARKUP,
    CONF_EXPORT_COMPENSATION,
    CONF_EXPORT_COSTS,
    CONF_FIXED_DELIVERY,
    CONF_FIXED_GRID,
    CONF_FIXED_TAX_REDUCTION,
    DEFAULT_DYNAMIC_MARKUP,
    DEFAULT_UNIT_FIXED,
    DEFAULT_UNIT_PRICE,
    EPEX_RETRY_MINUTES,
    EPEX_TOMORROW_HOUR,
)
from .epex import all_in_price, async_fetch_epex
from .pricing_data import get_hourly_prices, get_import_price, get_period, get_season

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Vattenfall Tijdprijs sensors."""
    data = entry.data
    entry_id = entry.entry_id

    sensors = [
        # Current price sensor
        CurrentPriceSensor(data, entry_id, "Huidige Importprijs", "import_price"),

        # Hourly forecast sensor
        HourlyPriceSensor(data, entry_id, "Importprijs per uur", "hourly_prices"),

        # Dynamic contract price (EPEX day-ahead) for comparison
        DynamicPriceSensor(
            async_get_clientsession(hass),
            data.get(CONF_DYNAMIC_MARKUP, DEFAULT_DYNAMIC_MARKUP),
            entry_id,
            "Dynamische importprijs",
            "dynamic_price",
        ),

        # Export sensors
        PriceSensor(entry_id, "Terugleververgoeding", data[CONF_EXPORT_COMPENSATION], DEFAULT_UNIT_PRICE, "export_compensation"),
        PriceSensor(entry_id, "Terugleverkosten", data[CONF_EXPORT_COSTS], DEFAULT_UNIT_PRICE, "export_costs"),

        # Fixed cost sensors
        FixedCostSensor(entry_id, "Vaste leveringskosten", data[CONF_FIXED_DELIVERY], "fixed_delivery"),
        FixedCostSensor(entry_id, "Vaste belastingvermindering", data[CONF_FIXED_TAX_REDUCTION], "fixed_tax_reduction"),
        FixedCostSensor(entry_id, "Vaste netbeheerkosten", data[CONF_FIXED_GRID], "fixed_grid"),
    ]

    result = async_add_entities(sensors)
    if inspect.isawaitable(result):
        await result


class CurrentPriceSensor(SensorEntity):
    """Sensor for current import price based on time-of-use."""
    
    _attr_should_poll = True
    
    def __init__(self, config_data, entry_id, name, sensor_type):
        """Initialize the sensor."""
        self._config_data = config_data
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{sensor_type}"
        self._attr_native_unit_of_measurement = DEFAULT_UNIT_PRICE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:currency-eur"
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        
    @property
    def native_value(self):
        """Return the current price."""
        return self._attr_native_value
    
    async def async_update(self):
        """Update the sensor every minute."""
        now = datetime.now()
        season = get_season(now)
        period = get_period(now, season)
        self._attr_native_value = round(get_import_price(self._config_data, season, period), 6)
        self._attr_extra_state_attributes = {
            "season": season,
            "period": period,
            "hour": now.hour,
        }
    
    @property
    def extra_state_attributes(self):
        """Return additional state attributes."""
        return self._attr_extra_state_attributes


class HourlyPriceSensor(SensorEntity):
    """Sensor with hourly price forecast for next 48 hours."""
    
    _attr_should_poll = True
    
    def __init__(self, config_data, entry_id, name, sensor_type):
        """Initialize the sensor."""
        self._config_data = config_data
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{sensor_type}"
        self._attr_native_unit_of_measurement = DEFAULT_UNIT_PRICE
        self._attr_icon = "mdi:chart-line"
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        
    @property
    def native_value(self):
        """Return the current hour price."""
        return self._attr_native_value
    
    async def async_update(self):
        """Update hourly forecast every hour."""
        now = datetime.now()
        season = get_season(now)
        period = get_period(now, season)
        current_price = round(get_import_price(self._config_data, season, period), 6)
        self._attr_native_value = current_price
        
        # Update forecast data
        hourly_data = get_hourly_prices(self._config_data, now, hours=48)
        
        # Calculate median price for determining high/low tariffs
        prices = [entry["price"] for entry in hourly_data]
        sorted_prices = sorted(prices)
        median_price = sorted_prices[len(sorted_prices) // 2]
        
        # Format data for ApexCharts
        apexcharts_data = []
        apexcharts_data_colored = []
        for entry in hourly_data:
            price = entry["price"]
            # Color: green for low tariffs, red for high tariffs
            color = "#27ae60" if price <= median_price else "#e74c3c"

            # ApexCharts-card expects a list of [timestamp, value]
            apexcharts_data.append([entry["time"], round(price, 6)])

            # Optional richer format for custom cards/scripts
            apexcharts_data_colored.append({
                "x": entry["time"],
                "y": round(price, 6),
                "fillColor": color,
            })
        
        self._attr_extra_state_attributes = {
            "hourly_prices": hourly_data,
            "forecast_hours": 48,
            "last_update": now.isoformat(),
            "apexcharts_data": apexcharts_data,
            "apexcharts_data_colored": apexcharts_data_colored,
            "median_price": round(median_price, 6),
        }
    
    @property
    def extra_state_attributes(self):
        """Return hourly forecast as attributes."""
        return self._attr_extra_state_attributes


class DynamicPriceSensor(SensorEntity):
    """All-in price of a dynamic contract per hour, from EPEX day-ahead prices.

    State is the price of the current hour; attributes hold today and tomorrow
    (once published) in the same shape as the hourly TijdPrijs sensor.
    """

    _attr_should_poll = True

    def __init__(self, session, markup, entry_id, name, sensor_type):
        """Initialize the sensor."""
        self._session = session
        self._markup = float(markup)
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{sensor_type}"
        self._attr_native_unit_of_measurement = DEFAULT_UNIT_PRICE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:chart-bell-curve-cumulative"
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        self._epex = {}  # {hour start (UTC): EPEX excl. VAT}
        self._last_fetch = None

    @property
    def native_value(self):
        """Return the price of the current hour."""
        return self._attr_native_value

    @property
    def extra_state_attributes(self):
        """Return hourly prices as attributes."""
        return self._attr_extra_state_attributes

    def _needs_fetch(self, now: datetime, today: datetime) -> bool:
        """Fetch on a new day, or retry hourly while today or tomorrow is missing."""
        if self._last_fetch is None or self._last_fetch < today:
            return True
        if now - self._last_fetch < timedelta(minutes=EPEX_RETRY_MINUTES):
            return False
        tomorrow = today + timedelta(days=1)
        has_today = any(today <= hour < tomorrow for hour in self._epex)
        has_tomorrow = any(hour >= tomorrow for hour in self._epex)
        return not has_today or (now.hour >= EPEX_TOMORROW_HOUR and not has_tomorrow)

    async def async_update(self):
        """Refresh EPEX prices when needed and recalculate the all-in prices."""
        now = datetime.now().astimezone()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if self._needs_fetch(now, today):
            self._last_fetch = now
            try:
                self._epex = await async_fetch_epex(self._session, today, today + timedelta(days=2))
            except Exception as err:  # noqa: BLE001 - keep the previous prices on any network or API error
                _LOGGER.warning("EPEX-prijzen ophalen mislukt: %s", err)

        current_hour = now.replace(minute=0, second=0, microsecond=0)
        hourly = []
        self._attr_native_value = None
        for hour, epex in sorted(self._epex.items()):
            if hour < today:
                continue
            price = round(all_in_price(epex, self._markup), 6)
            local = hour.astimezone(now.tzinfo)
            hourly.append({"time": local.isoformat(), "epex": epex, "price": price})
            if local == current_hour:
                self._attr_native_value = price

        self._attr_extra_state_attributes = {
            "hourly_prices": hourly,
            "apexcharts_data": [[entry["time"], entry["price"]] for entry in hourly],
            "markup": self._markup,
            "last_fetch": self._last_fetch.isoformat() if self._last_fetch else None,
        }


class PriceSensor(SensorEntity):
    def __init__(self, entry_id, name, value, unit, sensor_type):
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{sensor_type}"
        self._attr_native_value = value
        self._attr_native_unit_of_measurement = unit


class FixedCostSensor(SensorEntity):
    def __init__(self, entry_id, name, value, sensor_type):
        self._entry_id = entry_id
        self._attr_name = name
        self._attr_unique_id = f"{entry_id}_{sensor_type}"
        self._attr_native_value = value
        self._attr_native_unit_of_measurement = DEFAULT_UNIT_FIXED
