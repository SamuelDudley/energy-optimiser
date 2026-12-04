"""The fallback never exports unless the export price is known and >= 0.

Never export when it costs money. With no price to check (startup before
the first fetch, shutdown, a failed state read) the fallback cannot know,
so it holds the export limit at 0 and curtails surplus PV instead.
"""

from __future__ import annotations

import pytest

from optimiser.clients.sigenergy import REG_GRID_EXPORT_LIMIT, SigenergyController
from optimiser.config import BatteryConfig, SigenergyConfig


def _controller(monkeypatch: pytest.MonkeyPatch) -> tuple[SigenergyController, list]:
    ctrl = SigenergyController(SigenergyConfig(host="127.0.0.1"), BatteryConfig())
    ctrl._connected = True
    ctrl._remote_ems_enabled = True
    writes: list[tuple[int, int]] = []

    async def _w(address: int, value: int) -> bool:
        writes.append((address, value))
        return True

    monkeypatch.setattr(ctrl, "_write_u16", _w)
    monkeypatch.setattr(ctrl, "_write_u32", _w)
    return ctrl, writes


def _export_limit_written(writes: list) -> int:
    (value,) = [v for a, v in writes if a == REG_GRID_EXPORT_LIMIT]
    return value


class TestFallbackExportLimit:
    async def test_blocks_export_when_price_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ctrl, writes = _controller(monkeypatch)

        assert await ctrl.set_fallback()

        assert _export_limit_written(writes) == 0

    async def test_blocks_export_at_negative_price(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ctrl, writes = _controller(monkeypatch)

        assert await ctrl.set_fallback(export_price_ckwh=-103.6)

        assert _export_limit_written(writes) == 0

    async def test_allows_export_at_known_positive_price(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctrl, writes = _controller(monkeypatch)

        assert await ctrl.set_fallback(export_price_ckwh=19.0)

        assert _export_limit_written(writes) == 5000
