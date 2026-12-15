# SPDX-License-Identifier: AGPL-3.0-only

"""Tests for EPEX prices and the dynamic price sensor."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.vattenfall_tijdprijs.const import DEFAULT_UNIT_PRICE
from custom_components.vattenfall_tijdprijs.epex import (
    UTC,
    all_in_price,
    async_fetch_epex,
    parse_prices,
)
from custom_components.vattenfall_tijdprijs.pricing_data import BELASTING
from custom_components.vattenfall_tijdprijs.sensor import DynamicPriceSensor

CET = timezone(timedelta(hours=1))
PAYLOAD = {
    "Prices": [
        {"readingDate": "2026-12-14T23:00:00Z", "price": 0.10},  # 00:00 CET
        {"readingDate": "2026-12-15T09:00:00Z", "price": 0.25},  # 10:00 CET
        {"readingDate": "2026-12-15T10:00:00Z", "price": -0.02},  # 11:00 CET
    ]
}


def fake_session(payload=PAYLOAD, error=None):
    """Return a session whose get() works as an async context manager."""
    response = MagicMock()
    response.raise_for_status = MagicMock(side_effect=error)
    response.json = AsyncMock(return_value=payload)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=context)
    return session


def run_update(sensor, now):
    """Run async_update with datetime.now() frozen at `now` (aware)."""
    with patch("custom_components.vattenfall_tijdprijs.sensor.datetime") as mock_datetime:
        mock_datetime.now.return_value = MagicMock(astimezone=MagicMock(return_value=now))
        asyncio.run(sensor.async_update())


class TestAllInPrice:
    """Test the dynamic contract price calculation."""

    def test_adds_vat_markup_and_tax(self):
        assert all_in_price(0.10, 0.02) == pytest.approx(0.10 * 1.21 + 0.02 + BELASTING)

    def test_negative_epex(self):
        assert all_in_price(-0.50, 0.0, 0.0) == pytest.approx(-0.605)


class TestParsePrices:
    """Test parsing an EnergyZero response."""

    def test_keys_are_utc_hours(self):
        prices = parse_prices(PAYLOAD)
        assert prices[datetime(2026, 12, 15, 9, tzinfo=UTC)] == 0.25
        assert len(prices) == 3

    def test_empty_response(self):
        assert parse_prices({}) == {}


class TestFetch:
    """Test the EnergyZero request."""

    def test_requests_utc_window_excl_vat(self):
        session = fake_session()
        start = datetime(2026, 12, 15, tzinfo=CET)
        prices = asyncio.run(async_fetch_epex(session, start, start + timedelta(days=2)))

        params = session.get.call_args.kwargs["params"]
        assert params["fromDate"] == "2026-12-14T23:00:00.000Z"
        assert params["tillDate"] == "2026-12-16T22:59:59.999Z"
        assert params["inclBtw"] == "false"
        assert len(prices) == 3

    def test_http_error_raises(self):
        session = fake_session(error=RuntimeError("503"))
        start = datetime(2026, 12, 15, tzinfo=CET)
        with pytest.raises(RuntimeError):
            asyncio.run(async_fetch_epex(session, start, start + timedelta(days=2)))


class TestDynamicPriceSensor:
    """Test the dynamic price sensor."""

    def test_initialization(self):
        sensor = DynamicPriceSensor(fake_session(), 0.02, "entry", "Dynamische importprijs", "dynamic_price")
        assert sensor._attr_unique_id == "entry_dynamic_price"
        assert sensor._attr_native_unit_of_measurement == DEFAULT_UNIT_PRICE
        assert sensor.native_value is None

    def test_state_is_current_hour(self):
        sensor = DynamicPriceSensor(fake_session(), 0.02, "entry", "Test", "dynamic_price")
        run_update(sensor, datetime(2026, 12, 15, 10, 30, tzinfo=CET))

        assert sensor.native_value == pytest.approx(all_in_price(0.25, 0.02), abs=1e-6)
        attrs = sensor.extra_state_attributes
        assert [entry["epex"] for entry in attrs["hourly_prices"]] == [0.10, 0.25, -0.02]
        assert attrs["hourly_prices"][1]["time"] == "2026-12-15T10:00:00+01:00"
        assert attrs["apexcharts_data"][1] == ["2026-12-15T10:00:00+01:00", sensor.native_value]
        assert attrs["markup"] == 0.02

    def test_fetches_once_per_hour(self):
        session = fake_session()
        sensor = DynamicPriceSensor(session, 0.02, "entry", "Test", "dynamic_price")
        now = datetime(2026, 12, 15, 10, 0, tzinfo=CET)
        run_update(sensor, now)
        run_update(sensor, now + timedelta(minutes=30))
        assert session.get.call_count == 1

    def test_retries_for_tomorrow_after_publication(self):
        session = fake_session()
        sensor = DynamicPriceSensor(session, 0.02, "entry", "Test", "dynamic_price")
        now = datetime(2026, 12, 15, 13, 0, tzinfo=CET)
        run_update(sensor, now)
        run_update(sensor, now + timedelta(minutes=61))  # tomorrow still missing
        assert session.get.call_count == 2

    def test_no_retry_when_tomorrow_present(self):
        payload = {"Prices": PAYLOAD["Prices"] + [{"readingDate": "2026-12-15T23:00:00Z", "price": 0.2}]}
        session = fake_session(payload)
        sensor = DynamicPriceSensor(session, 0.02, "entry", "Test", "dynamic_price")
        now = datetime(2026, 12, 15, 14, 0, tzinfo=CET)
        run_update(sensor, now)
        run_update(sensor, now + timedelta(hours=2))
        assert session.get.call_count == 1

    def test_refetches_on_new_day(self):
        session = fake_session()
        sensor = DynamicPriceSensor(session, 0.02, "entry", "Test", "dynamic_price")
        run_update(sensor, datetime(2026, 12, 15, 23, 50, tzinfo=CET))
        run_update(sensor, datetime(2026, 12, 16, 0, 5, tzinfo=CET))
        assert session.get.call_count == 2

    def test_keeps_prices_on_error(self):
        sensor = DynamicPriceSensor(fake_session(), 0.02, "entry", "Test", "dynamic_price")
        run_update(sensor, datetime(2026, 12, 15, 10, 0, tzinfo=CET))
        before = sensor.native_value

        sensor._session = fake_session(error=RuntimeError("down"))
        run_update(sensor, datetime(2026, 12, 15, 11, 30, tzinfo=CET))
        assert before is not None
        assert sensor.native_value == pytest.approx(all_in_price(-0.02, 0.02), abs=1e-6)
