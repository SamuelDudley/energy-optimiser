"""The household clock: `[site] timezone`.

Storage and arithmetic are UTC. The load profile is indexed by the
household's half-hour of day and weekday, and the planner reads it the
same way, so both sides must convert with the one configured zone. The
DuckDB session's own TimeZone (Etc/UTC in the container, the host's zone
elsewhere) must not leak into the profile.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from optimiser.config import StorageConfig, load_config
from optimiser.lp.formulation import _house_load_at
from optimiser.profiler import build_load_profile
from optimiser.store import TelemetryStore
from optimiser.time_utils import (
    DEFAULT_LOCAL_TIMEZONE,
    local_tz,
    set_local_timezone,
    slot_index,
    utc_to_local,
)
from optimiser.types import TelemetryRow

CANBERRA = ZoneInfo("Australia/Canberra")
PERTH = ZoneInfo("Australia/Perth")


@pytest.fixture(autouse=True)
def _restore_default_zone() -> Iterator[None]:
    yield
    set_local_timezone(DEFAULT_LOCAL_TIMEZONE)


def _store(session_tz: str) -> TelemetryStore:
    store = TelemetryStore(StorageConfig(db_path=":memory:", snapshot_dir="/tmp/test-snapshots"))
    store._db.execute(f"SET TimeZone = '{session_tz}'")
    return store


def _seed(
    store: TelemetryStore,
    start: datetime,
    days: int,
    load_at: Callable[[datetime], float],
    zone: ZoneInfo,
) -> None:
    # Batched under the store's 500-row buffer cap; one row at a time is slow.
    for i in range(days * 96):
        ts = start + timedelta(minutes=15 * i)
        load = load_at(ts.astimezone(zone))
        store._pending_telemetry.append(
            TelemetryRow(
                ts=ts,
                soc_pct=50.0,
                battery_kw=0.0,
                pv_kw=0.0,
                grid_kw=load,
                grid_kw_shelly=load,
                house_load_kw=load,
                import_price=20.0,
                export_price=5.0,
                spot_price=6.0,
                renewables_pct=40.0,
                spike_status="none",
                pv_forecast_kw=0.0,
                outdoor_temp_c=25.0,
                occupied=True,
                ems_mode=2,
                planner_action="self_consume",
                planner_reason="test",
            )
        )
        if len(store._pending_telemetry) >= 400:
            store._flush_telemetry()
    store._flush_telemetry()


def _evening_peak(local: datetime) -> float:
    return 5.0 if local.hour == 18 else 0.5


class TestProfileFollowsHouseholdClock:
    @pytest.mark.parametrize("session_tz", ["UTC", "Asia/Tokyo", "Australia/Canberra"])
    def test_evening_peak_seen_at_local_evening(self, session_tz: str) -> None:
        store = _store(session_tz)
        _seed(store, datetime(2026, 11, 17, tzinfo=UTC), 14, _evening_peak, CANBERRA)

        profile = build_load_profile(
            store,
            outdoor_temp_c=25.0,
            occupied=True,
            timestamp=datetime(2026, 12, 1, tzinfo=UTC),
            smoothing_slots=1,
        )

        at_1830 = datetime(2026, 12, 1, 18, 30, tzinfo=CANBERRA).astimezone(UTC)
        at_0530 = datetime(2026, 12, 1, 5, 30, tzinfo=CANBERRA).astimezone(UTC)
        assert _house_load_at(profile, at_1830) == pytest.approx(5.0)
        assert _house_load_at(profile, at_0530) == pytest.approx(0.5)

    def test_each_reading_lands_in_its_own_half_hour(self) -> None:
        # 18:15-18:29 belongs to the 18:00 slot; rounding put it in 18:30.
        store = _store("UTC")
        _seed(
            store,
            datetime(2026, 11, 17, tzinfo=UTC),
            14,
            lambda local: 5.0 if (local.hour, local.minute // 30) == (18, 0) else 0.5,
            CANBERRA,
        )

        slots = store.get_load_profile_slots(min_samples=1)

        assert slots is not None
        assert slots[36] == pytest.approx(5.0)
        assert slots[37] == pytest.approx(0.5)
        assert slots[35] == pytest.approx(0.5)

    def test_peak_stays_put_across_daylight_saving_change(self) -> None:
        # Canberra moves to AEDT on 2026-10-04, mid-window; the 18:00 peak is 08:00 UTC
        # before and 07:00 UTC after.
        store = _store("UTC")
        _seed(store, datetime(2026, 9, 27, tzinfo=UTC), 14, _evening_peak, CANBERRA)

        slots = store.get_load_profile_slots(
            min_samples=1, as_of=datetime(2026, 10, 11, tzinfo=UTC)
        )

        assert slots is not None
        assert slots[36] == pytest.approx(5.0)
        assert slots[37] == pytest.approx(5.0)
        assert slots[34] == pytest.approx(0.5)
        assert slots[38] == pytest.approx(0.5)

    @pytest.mark.parametrize(("weekday", "expected"), [(True, 1.0), (False, 3.0)])
    def test_weekday_split_uses_local_day(self, weekday: bool, expected: float) -> None:
        # Saturday 00:00-11:00 AEDT is still Friday in UTC.
        store = _store("UTC")
        _seed(
            store,
            datetime(2026, 11, 17, tzinfo=UTC),
            14,
            lambda local: 3.0 if local.weekday() >= 5 else 1.0,
            CANBERRA,
        )

        slots = store.get_load_profile_slots(weekday=weekday, min_samples=1)

        assert slots is not None
        assert slots == pytest.approx([expected] * 48)


class TestConfiguredZone:
    def test_default_is_canberra(self) -> None:
        assert local_tz().key == "Australia/Canberra"

    def test_other_zone_moves_profile_and_planner_together(self) -> None:
        set_local_timezone("Australia/Perth")
        store = _store("Australia/Canberra")
        _seed(store, datetime(2026, 11, 17, tzinfo=UTC), 14, _evening_peak, PERTH)

        profile = build_load_profile(
            store,
            outdoor_temp_c=25.0,
            occupied=True,
            timestamp=datetime(2026, 12, 1, tzinfo=UTC),
            smoothing_slots=1,
        )

        at_1830 = datetime(2026, 12, 1, 18, 30, tzinfo=PERTH).astimezone(UTC)
        assert _house_load_at(profile, at_1830) == pytest.approx(5.0)
        assert utc_to_local(at_1830).hour == 18

    def test_slot_index_converts_any_aware_time(self) -> None:
        set_local_timezone("Australia/Perth")
        noon_perth = datetime(2026, 12, 1, 12, 0, tzinfo=PERTH)
        assert slot_index(noon_perth.astimezone(CANBERRA)) == 24
        assert slot_index(noon_perth.astimezone(UTC)) == 24

    def test_unknown_zone_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="Mars/Olympus"):
            set_local_timezone("Mars/Olympus")


_CONFIG = """
[amber]
api_key = "k"
site_id = "s"
[solcast]
enabled = false
[sigenergy]
host = "192.0.2.1"
[battery]
capacity_kwh = 40.0
[weather]
[occupancy]
[storage]
[planner]
"""


def _load(extra: str):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
        f.write(_CONFIG + extra)
        f.flush()
        return load_config(f.name)


class TestSiteConfig:
    def test_timezone_defaults_to_canberra(self) -> None:
        config = _load("")
        assert config.site.timezone == "Australia/Canberra"
        assert local_tz().key == "Australia/Canberra"

    def test_timezone_from_config_is_applied(self) -> None:
        config = _load('[site]\ntimezone = "Australia/Perth"\n')
        assert config.site.timezone == "Australia/Perth"
        assert local_tz().key == "Australia/Perth"

    def test_bad_timezone_fails_loading(self) -> None:
        with pytest.raises(ValueError, match="Mars/Olympus"):
            _load('[site]\ntimezone = "Mars/Olympus"\n')
