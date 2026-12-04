"""Slot 0 must be priced at Amber's live price, not a stale forecast.

Incident 2026-12-04 17:40 AEDT: the 5-min row for 06:40-06:45 UTC was
fetched at 06:37:30 as a ForecastInterval with perKwh -97.8 / feed-in
-103.6 (the price that settled) and advancedPrice.predicted +37.1 / +19.0.
The resolver prefers `predicted`, so for the first three minutes of the
interval the LP saw +19 c export and exported 5 kW into -104 c.

Once an interval has started, Amber's perKwh is the live dispatch price and
the advancedPrice forecast is stale. Forecasts stay in use for intervals
that have not started.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from optimiser.lp.scenarios import (
    PriceScenarioMode,
    build_price_scenarios,
    live_prices_for_started,
)
from optimiser.types import PriceInterval

T0 = datetime(2026, 12, 4, 6, 40, tzinfo=UTC)


def _interval(start: datetime, *, live: float, live_exp: float, pred: float, pred_exp: float):
    return PriceInterval(
        start=start,
        end=start + timedelta(minutes=5),
        import_per_kwh=live,
        export_per_kwh=live_exp,
        spot_per_kwh=0.0,
        renewables_pct=0.0,
        spike_status="none",
        descriptor="neutral",
        forecast_low=pred - 5,
        forecast_high=pred + 5,
        forecast_predicted=pred,
        export_forecast_low=pred_exp - 5,
        export_forecast_high=pred_exp + 5,
        export_forecast_predicted=pred_exp,
    )


def _point():
    (scenario,) = build_price_scenarios(PriceScenarioMode.POINT)
    return scenario


class TestLivePricesForStarted:
    def test_started_interval_resolves_to_live_price(self) -> None:
        current = _interval(T0, live=-97.8, live_exp=-103.6, pred=37.1, pred_exp=19.0)

        (resolved,) = live_prices_for_started([current], now=T0 + timedelta(seconds=5))

        assert _point().resolve_ip(resolved) == -97.8
        assert _point().resolve_ep(resolved) == -103.6

    def test_future_interval_keeps_forecast(self) -> None:
        upcoming = _interval(
            T0 + timedelta(minutes=5), live=37.2, live_exp=19.1, pred=71.7, pred_exp=50.5
        )

        (resolved,) = live_prices_for_started([upcoming], now=T0 + timedelta(seconds=5))

        assert _point().resolve_ip(resolved) == 71.7
        assert _point().resolve_ep(resolved) == 50.5

    def test_interval_starting_exactly_now_counts_as_started(self) -> None:
        current = _interval(T0, live=-97.8, live_exp=-103.6, pred=37.1, pred_exp=19.0)

        (resolved,) = live_prices_for_started([current], now=T0)

        assert _point().resolve_ep(resolved) == -103.6
