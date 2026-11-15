"""Tests for re-asserting Remote EMS when the inverter has left it.

Incident 2026-11-14 13:17 UTC: a Modbus outage tripped the watchdog, whose
last-resort fallback wrote REMOTE_EMS_ENABLE (40029) = 0. The main service
had cached "remote EMS enabled" from its startup and never rewrote 40029,
so for ~21 h the inverter ran local self-consumption and ignored every
40031 write — no export, while the 40031 readback still looked correct.

The tell is 30003 (plant EMS work mode): it reads 7 while remote EMS is
enabled, whatever the sub-mode (SPEC-ENERGY-01 §7). Anything else means
the inverter is in local control and 40029 must be rewritten.
"""

from __future__ import annotations

import pytest

from optimiser.clients.sigenergy import (
    REG_EMS_WORK_MODE,
    REG_GRID_ACTIVE_POWER,
    REG_GRID_SENSOR_STATUS,
    REG_PLANT_ESS_POWER,
    REG_PLANT_ESS_SOC,
    REG_PLANT_PV_POWER,
    REG_REMOTE_EMS_ENABLE,
    SigenergyController,
)
from optimiser.config import BatteryConfig, SigenergyConfig
from optimiser.lp.dispatch import DispatchKind, LPDispatch
from optimiser.types import EventType, RemoteEMSControlMode


def _enabled_controller() -> SigenergyController:
    """A controller that believes it enabled remote EMS earlier."""
    ctrl = SigenergyController(SigenergyConfig(host="127.0.0.1"), BatteryConfig())
    ctrl._connected = True
    ctrl._remote_ems_enabled = True
    return ctrl


def _patch_reads(
    ctrl: SigenergyController, monkeypatch: pytest.MonkeyPatch, *, ems_mode: int
) -> None:
    u16 = {
        REG_EMS_WORK_MODE: ems_mode,
        REG_GRID_SENSOR_STATUS: 1,
        REG_PLANT_ESS_SOC: 800,
    }
    s32 = {
        REG_GRID_ACTIVE_POWER: 0.0,
        REG_PLANT_ESS_POWER: 1.7,
        REG_PLANT_PV_POWER: 2.0,
    }

    async def _u16(address: int) -> int | None:
        return u16.get(address)

    async def _s32(address: int) -> float | None:
        return s32.get(address)

    monkeypatch.setattr(ctrl, "_read_input_u16", _u16)
    monkeypatch.setattr(ctrl, "_read_input_s32", _s32)


def _record_writes(ctrl: SigenergyController, monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list[tuple[int, int]] = []

    async def _w(address: int, value: int) -> bool:
        calls.append((address, value))
        return True

    monkeypatch.setattr(ctrl, "_write_u16", _w)
    monkeypatch.setattr(ctrl, "_write_u32", _w)
    return calls


def _record_events(monkeypatch: pytest.MonkeyPatch) -> list:
    events: list[tuple] = []
    monkeypatch.setattr(
        "optimiser.clients.sigenergy.emit",
        lambda evt_type, payload, **_kw: events.append((evt_type, payload)),
    )
    return events


def _discharge() -> LPDispatch:
    return LPDispatch(
        mode=RemoteEMSControlMode.COMMAND_DISCHARGING_PV_FIRST,
        cap_kw=10.0,
        signed_intent_kw=-3.0,
        kind=DispatchKind.DISCHARGE,
    )


class TestReassertRemoteEMS:
    async def test_dispatch_rewrites_enable_after_inverter_reports_local_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctrl = _enabled_controller()
        _patch_reads(ctrl, monkeypatch, ems_mode=0)  # local max self-consumption
        _record_events(monkeypatch)
        writes = _record_writes(ctrl, monkeypatch)

        await ctrl.read_state()
        assert await ctrl.apply_lp_dispatch(_discharge())

        assert writes[0] == (REG_REMOTE_EMS_ENABLE, 1)

    async def test_dispatch_skips_enable_while_inverter_reports_remote_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctrl = _enabled_controller()
        _patch_reads(ctrl, monkeypatch, ems_mode=7)  # REMOTE_EMS
        _record_events(monkeypatch)
        writes = _record_writes(ctrl, monkeypatch)

        await ctrl.read_state()
        assert await ctrl.apply_lp_dispatch(_discharge())

        assert (REG_REMOTE_EMS_ENABLE, 1) not in writes

    async def test_loss_of_remote_ems_emits_one_event_per_occurrence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctrl = _enabled_controller()
        _patch_reads(ctrl, monkeypatch, ems_mode=0)
        events = _record_events(monkeypatch)
        _record_writes(ctrl, monkeypatch)

        await ctrl.read_state()
        await ctrl.read_state()

        lost = [e for e in events if e[0] == EventType.REMOTE_EMS_LOST]
        assert len(lost) == 1
        assert lost[0][1]["ems_mode"] == 0
