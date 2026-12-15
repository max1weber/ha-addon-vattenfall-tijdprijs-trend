# SPDX-License-Identifier: AGPL-3.0-only

"""EPEX day-ahead prices (EnergyZero) and the all-in price of a dynamic contract."""

from datetime import datetime, timedelta, timezone

from .const import BTW, ENERGYZERO_URL
from .pricing_data import BELASTING

UTC = timezone.utc  # noqa: UP017 - datetime.UTC needs Python 3.11, the test matrix includes 3.10


def all_in_price(epex: float, markup: float, belasting: float = BELASTING) -> float:
    """Price per kWh on a dynamic contract, including VAT.

    Args:
        epex: EPEX day-ahead price excluding VAT (€/kWh)
        markup: Supplier markup including VAT (€/kWh)
        belasting: Energy tax including VAT (€/kWh)
    """
    return epex * BTW + markup + belasting


def parse_prices(payload: dict) -> dict[datetime, float]:
    """Turn an EnergyZero response into {hour start (UTC): EPEX price excl. VAT}."""
    prices = {}
    for record in payload.get("Prices", []):
        start = datetime.strptime(record["readingDate"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        prices[start] = float(record["price"])
    return prices


async def async_fetch_epex(session, start: datetime, end: datetime) -> dict[datetime, float]:
    """Fetch hourly EPEX prices for [start, end) from EnergyZero.

    Both datetimes must be timezone-aware. Raises on HTTP or parse errors.
    """
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC) - timedelta(seconds=1)
    params = {
        "fromDate": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "tillDate": end_utc.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
        "interval": 4,
        "usageType": 1,
        "inclBtw": "false",
    }
    async with session.get(ENERGYZERO_URL, params=params) as response:
        response.raise_for_status()
        return parse_prices(await response.json())
