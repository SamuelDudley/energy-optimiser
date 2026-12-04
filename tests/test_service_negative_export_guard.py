"""Never export when the export price is negative.

Whatever the LP plans, the service clamps the grid export limit (40038) to
0 while the live feed-in price is below zero: exporting would cost money.
The check covers the current interval and any interval starting before the
next tick, so the inverter is not still exporting when a negative interval
begins. It holds even when the LP sets no export limit, because the
inverter keeps whatever limit was last written.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from optimiser.service import Service
from optimiser.types import EventType, PriceInterval

T0 = datetime(2026, 12, 4, 6, 40, tzinfo=UTC)
TICK_S = 60


def _price(start: datetime, export_c: float, minutes: int = 5) -> PriceInterval:
    return PriceInterval(
        start=start,
        end=start + timedelta(minutes=minutes),
        import_per_kwh=export_c + 6,
        export_per_kwh=export_c,
        spot_per_kwh=0.0,
        renewables_pct=0.0,
        spike_status="none",
        descriptor="neutral",
    )


def _stub_service(
    prices_5min: list[PriceInterval], prices_30min: list[PriceInterval] | None = None
) -> Service:
    svc = Service.__new__(Service)
    svc._amber = MagicMock()
    svc._amber.prices_5min_age = timedelta(seconds=30)  # fresh
    svc._amber.last_5min_prices = prices_5min
    svc._amber.last_prices = prices_30min or []
    svc._config = MagicMock()
    svc._config.planner.tick_interval_s = TICK_S
    svc._export_blocked_negative = False
    return svc


class TestNegativeExportGuard:
    def test_blocks_export_while_current_price_negative(self) -> None:
        svc = _stub_service([_price(T0, export_c=-103.6)])

        assert svc._resolve_export_limit_kw(5.0, "t", now=T0 + timedelta(seconds=10)) == 0.0

    def test_blocks_export_when_lp_sets_no_limit(self) -> None:
        svc = _stub_service([_price(T0, export_c=-103.6)])

        assert svc._resolve_export_limit_kw(None, "t", now=T0 + timedelta(seconds=10)) == 0.0

    def test_blocks_export_ahead_of_negative_interval_starting_before_next_tick(self) -> None:
        svc = _stub_service(
            [_price(T0 - timedelta(minutes=5), export_c=27.6), _price(T0, export_c=-103.6)]
        )

        assert svc._resolve_export_limit_kw(5.0, "t", now=T0 - timedelta(seconds=30)) == 0.0

    def test_allows_export_when_negative_interval_is_after_next_tick(self) -> None:
        svc = _stub_service(
            [_price(T0 - timedelta(minutes=5), export_c=27.6), _price(T0, export_c=-103.6)]
        )

        assert svc._resolve_export_limit_kw(5.0, "t", now=T0 - timedelta(minutes=2)) == 5.0

    def test_allows_export_at_positive_price(self) -> None:
        svc = _stub_service([_price(T0, export_c=19.0)])

        assert svc._resolve_export_limit_kw(5.0, "t", now=T0 + timedelta(seconds=10)) == 5.0

    def test_uses_30min_price_when_no_5min_covers_now(self) -> None:
        svc = _stub_service([], [_price(T0, export_c=-20.4, minutes=30)])

        assert svc._resolve_export_limit_kw(5.0, "t", now=T0 + timedelta(minutes=2)) == 0.0

    def test_emits_event_once_per_negative_run(self, capsys: pytest.CaptureFixture) -> None:
        svc = _stub_service([_price(T0, export_c=-103.6)])

        svc._resolve_export_limit_kw(5.0, "t1", now=T0 + timedelta(seconds=10))
        svc._resolve_export_limit_kw(5.0, "t2", now=T0 + timedelta(seconds=70))

        out = capsys.readouterr().out
        assert out.count(EventType.EXPORT_BLOCKED_NEGATIVE_PRICE.value) == 1


class TestFallbackExportPrice:
    """The price handed to every fallback: the negative one if export
    would cost money before the next tick, else the live price now, else
    None (unknown — the fallback then blocks export)."""

    def test_negative_upcoming_interval_wins(self) -> None:
        svc = _stub_service(
            [_price(T0 - timedelta(minutes=5), export_c=27.6), _price(T0, export_c=-103.6)]
        )

        assert svc._fallback_export_price_ckwh(T0 - timedelta(seconds=30)) == -103.6

    def test_live_price_now_when_not_negative(self) -> None:
        svc = _stub_service(
            [_price(T0 - timedelta(minutes=5), export_c=27.6), _price(T0, export_c=19.0)]
        )

        assert svc._fallback_export_price_ckwh(T0 + timedelta(seconds=10)) == 19.0

    def test_uses_30min_when_no_5min_covers_now(self) -> None:
        svc = _stub_service([], [_price(T0, export_c=7.3, minutes=30)])

        assert svc._fallback_export_price_ckwh(T0 + timedelta(minutes=2)) == 7.3

    def test_unknown_when_nothing_covers_now(self) -> None:
        svc = _stub_service([_price(T0 - timedelta(minutes=30), export_c=27.6)])

        assert svc._fallback_export_price_ckwh(T0) is None
