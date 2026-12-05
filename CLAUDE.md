# CLAUDE.md — Agentic Development Guide

This file provides context for AI-assisted development of the energy optimiser. Read this before making any changes.

## Project overview

A standalone Python service that optimises a Sigenergy hybrid inverter + 40kWh battery + solar against Amber Electric wholesale pricing. Runs as a Docker container (plus a watchdog sidecar). Controls battery charge/discharge and shiftable loads (hot water heat pump) via Modbus TCP and Shelly HTTP APIs.

**Spec document:** `SPEC-ENERGY-01.md` is the source of truth. Every design decision is documented there with rationale. Read relevant sections before modifying code.

**Known issues:** `KNOWN-ISSUES.md` tracks all bugs, gaps, and improvements with severity ratings. Check it before starting work — the issue you're about to fix may have context there.

## Architecture

```
service.py          # Spawns N wake loops via asyncio.gather; touches heartbeat
  ├── __main__.py       # Entry point; Service is constructed inside asyncio.run
  ├── wake_loop.py      # Wall-clock-aligned async wake loops (no drift)
  ├── state_machine.py  # Operational lifecycle: ACTIVE/DEGRADED/FALLBACK
  ├── profiler.py       # Builds load profiles from DuckDB historical data
  ├── store.py          # DuckDB persistence (telemetry, price/pv forecast logs)
  ├── validation.py     # Per-field validation before DuckDB writes
  ├── logging_utils.py  # Structured JSON events + NDJSON tick snapshots
  ├── time_utils.py     # NEM/local/UTC conversions — DST-aware
  ├── config.py         # TOML config loading
  ├── types.py          # All value types — frozen dataclasses, enums
  ├── replay.py         # Backtest LP configs against historical snapshots
  ├── watchdog.py       # Dead-man sidecar entry point (eo-watchdog)
  ├── lp/
  │   ├── constants.py      # Slot size, horizon, solver timeout, scenario weights
  │   ├── formulation.py    # LP/MILP builder (deterministic + stochastic)
  │   ├── solver.py         # PuLP + HiGHS wrapper, returns LPSolution
  │   ├── loads.py          # LPLoad protocol + implementations (HW heat pump, etc.)
  │   ├── dispatch.py       # LPDispatch: maps slot-0 → mode 3/4/6 + cap
  │   ├── runtime.py        # Shared state: CommandedState, CircuitBreaker, LPRuntime
  │   ├── watcher.py        # Post-write verification (10s poll of reg 30037)
  │   ├── fallback.py       # Paranoid fallback: mode 2 + relays off
  │   ├── snapshot_adapter.py  # LPSolution → PlannerOutput for snapshot compat
  │   └── result.py         # LPSolution, SlotDecision, SolveStatus
  └── clients/
      ├── amber.py      # Amber Electric REST API
      ├── solcast.py    # Solcast rooftop PV forecast REST API
      ├── bom.py        # BOM weather observations (JSON feed)
      ├── unifi.py      # UniFi WiFi client presence detection
      ├── sigenergy.py  # Modbus TCP read/write to inverter
      └── shelly.py     # Shelly Pro EM HTTP RPC (CT measurement + relay)
```

### Two-container deployment

The service is deployed as two containers managed by `docker-compose.yml`:

- **`energy-optimiser`** — runs `energy-optimiser` (the tick loop). Imports the full project.
- **`energy-optimiser-watchdog`** — runs `eo-watchdog`. Imports only `watchdog.py` (pymodbus + stdlib). Polls `/var/lib/energy-optimiser/heartbeat`; if the main service stops touching it, pins the inverter to an explicit safe state — three writes in order: `(40031=2, 40038=0, 40029=1)` — with a last-resort `40029=0` fallthrough if any write fails. Re-asserts every poll while stale (writes are idempotent). Separate failure domain from the main service — covers OOM, Python deadlock, container-runtime death.

Both containers are brought up at boot by `energy-optimiser.service` (systemd).

## Critical rules

### Safety

- **The LP must never crash the tick loop.** All LP code runs in `asyncio.to_thread` with a wall-clock timeout. If the solver fails, times out, or returns infeasible, the service falls back to `SELF_CONSUME` mode via the paranoid fallback path (mode 2 + relays off). The circuit breaker latches for 5 minutes before re-attempting.
- **Modbus writes are real-world actuations.** A wrong value to register 40031 changes the physical behaviour of a 10kW inverter. Triple-check register addresses, gain values, and sign conventions.
- **The Sigenergy firmware has NO Modbus-comms watchdog.** Verified on live hardware (KNOWN-ISSUES #0d). A crash of the main service leaves the inverter executing the last commanded mode indefinitely. Fallback is enforced by three layers: (1) `set_fallback()` on clean shutdown, (2) Docker `restart: unless-stopped` for Python-level crashes, (3) the dead-man watchdog sidecar (`watchdog.py`) for OOM/deadlock/container-runtime failures. Don't break any of these layers without understanding which failure modes fall through.
- **Never write to Modbus registers that aren't in the spec.** The register map in `SPEC-ENERGY-01.md §7` and `types.py` is the approved set. Register 40001 (continuous power setpoint) is documented but deliberately not used — see §7.2 for rationale.
- **Mode 0 (PCS Remote Control) is deliberately not used.** It doesn't track dynamic house load. Use modes 3/4/6 with magnitude caps via `apply_lp_dispatch()`. See `lp/dispatch.py` for the mapping.
- **Discharge cap writes the physical max, not the LP's point estimate.** `dispatch_from_slot` sets reg 40034 to `battery_config.max_discharge_kw` on discharge so transient house loads (kettle, AC, oven) stay on battery instead of leaking to grid. The LP's signed magnitude is preserved on the dispatch as `signed_intent_kw` for the watcher's direction check. Charge cap is still the LP's intended rate — charge is directly controllable and over-charging past the plan spends too much from grid.

### Battery & charge rates

The inverter has **two different charge rate limits** depending on source:

| Path | Limit | Config field | Used when |
|---|---|---|---|
| AC charge (grid → battery) | 10 kW | `max_ac_charge_kw` | `CHARGE_GRID` action |
| DC charge (solar → battery) | 13 kW | `max_dc_charge_kw` | `CHARGE_PV` action |
| Discharge (battery → house/grid) | 10 kW | `max_discharge_kw` | All discharge actions |

The LP formulation uses separate charge rate limits for AC (grid) and DC (PV) paths. The dispatch module (`lp/dispatch.py`) writes the total intended charge/discharge rate as the cap to register 40032 or 40034. The PV array is ~13kW nameplate — DC charge is bounded by available solar, not by the battery's acceptance rate (which may be higher).

The Modbus register `REG_ESS_MAX_CHARGING_LIMIT` (40032) sets the limit the inverter enforces. The LP dispatch writes the cap each tick via `apply_lp_dispatch()`.

### Data integrity

- **Never write derived values when inputs are suspect.** If the grid sensor is offline (register 30004 ≠ 1), `grid_power_kw` and `house_load_kw` are nulled at the read layer (`clients/sigenergy.py::read_state`) before any downstream code sees them. `validation.py` is a defence-in-depth second check at the telemetry-row layer.
- **Don't poison the load profile.** The load profiler (§6.7) builds slowly over months. Bad data corrupts it silently. Always validate before writing to DuckDB.
- **Null over wrong.** A missing data point is recoverable. A wrong data point fed into a 90-day rolling average is not.

### Time

- **All storage is UTC.** The `ts` column in DuckDB is `TIMESTAMPTZ`. Never store NEM time or local time.
- **NEM time is NOT local time.** NEM is always UTC+10. Canberra is UTC+10 in winter (AEST) and UTC+11 in summer (AEDT). A 1-hour error in the evening reserve window costs real money. See `time_utils.py` and spec §6.8.
- **Config times are local.** `deadline_hour_local = 22` means 10pm Canberra time, not NEM time. Conversion happens in `lp/loads.py` and `time_utils.py`.
- **"Local" is `[site] timezone`, never the process or DuckDB session zone.** `load_config` sets it in `time_utils` (default `Australia/Canberra`); `local_tz()` reads it. SQL that needs a household hour or weekday converts explicitly with `timezone(<zone>, ts)`: bare `EXTRACT(HOUR FROM ts)` on a TIMESTAMPTZ uses the session TimeZone, which is Etc/UTC in the container and the host zone elsewhere. Until 2026-12 the load profile did exactly that and was shifted 10–11 h against the planner's `slot_index` in production only.

## Code conventions

- Python 3.12+. Full type hints on all functions, including return types.
- All value types are frozen dataclasses with `slots=True` in `types.py`. Don't scatter dataclass definitions across modules.
- Async throughout. All I/O (Modbus, HTTP, DuckDB) is async. The LP solver is synchronous (runs in `asyncio.to_thread`).
- No global state. All state lives in the `Service` class or in individual client instances. Exception: the household timezone in `time_utils`, process-wide configuration set once by `load_config`.
- Structured logging only. Use `logging_utils.emit()` for events, `logger.info/warning/exception` for operational messages. Never `print()`.

## Testing

```bash
cd energy-optimiser
uv sync                  # installs project + dev group (pytest, ruff, freezegun)
uv run pytest tests/ -v  # full suite
```

If uv isn't installed, see https://docs.astral.sh/uv/getting-started/installation/.
The project pins Python 3.12 via `.python-version`; `uv sync` will use the
interpreter specified there. Install-mode is PEP 660 editable by default, so
source edits take effect without reinstall.

- Full suite currently passes at ~250+ tests. All must pass before committing; check the latest count with `pytest tests/ -q`.
- LP tests use synthetic fixtures from `tests/conftest.py`. Add new test helpers there, not in individual test files.
- DuckDB tests use in-memory databases (`:memory:`) — no disk I/O, no cleanup needed.
- Service LP tests use `Service.__new__` + hand-injected mocks to avoid standing up real clients. See `tests/test_service_lp.py` for the pattern.
- LP solver tests run actual HiGHS solves (~200ms each). Watcher tests mock the Modbus read.

### Adding tests

When fixing a bug or adding a feature, write the test first. The test should:
1. Map to a spec acceptance criterion where possible (§9.x)
2. Use the existing fixture helpers in `conftest.py`
3. Test behaviour, not implementation — assert on `LPSolution.slot_0.battery_kw` or `LPDispatch.mode`, not internal method calls

## Common tasks

### Adding a new managed load

1. Add a `[[managed_load]]` entry to `config.toml`
2. No code changes needed — `ManagedLoadManager` auto-discovers from config
3. If it's a new `LoadCategory`, add the category to `types.py` and add an `LPLoad` implementation to `lp/loads.py`

### Modifying LP behaviour

1. Read the current formulation in spec §5.2
2. Write a failing test in `tests/test_lp_scaffolding.py` or `tests/test_lp_stochastic.py`
3. Modify `lp/formulation.py` (constraints/objective) or `lp/dispatch.py` (mode mapping)
4. Run the full test suite
5. **Always run replay against historical snapshots** before deploying:
   ```bash
   python -m optimiser.replay_cli \
     --snapshots '/var/lib/energy-optimiser/snapshots/2026-*.ndjson.gz' \
     --config config.toml -v
   ```
   This tells you whether the change would have saved or lost money historically.

### Adding a new data source

1. Create a client in `clients/` following the pattern of `bom.py` (simplest)
2. Add config dataclass to `config.py`
3. Add to `Service.__init__()` and wire into the tick loop in `service.py`
4. If it feeds the LP, add to `SystemState` or as a new solver input in `lp/formulation.py`
5. If persisted, add column to telemetry DDL in `store.py` and update `TelemetryRow`

### Fixing a Modbus register issue

1. Cross-reference with `Sigenergy-Local-Modbus-main/custom_components/sigen/modbusregisterdefinitions.py`
2. Check the register type (READ_ONLY = input register FC4, HOLDING = FC3/FC6/FC16)
3. Check gain and data type (U16, S32, U32) — wrong gain means values off by 10x or 1000x
4. Test with a single read before deploying a write change
5. Update `SPEC-ENERGY-01.md §7` register map if the address changes

## Replay workflow

The replay engine is the primary tool for validating LP configuration changes. It works by:

1. Every tick writes a `TickSnapshot` to NDJSON (full LP input + output)
2. The replay engine reads these snapshots and runs a candidate `solve_stochastic` with the same inputs but different parameters (battery config, scenario weights, managed load configs)
3. It compares decisions and estimates cost deltas

```bash
# Compare candidate LP config against last 30 days
python -m optimiser.replay_cli \
  -s '/var/lib/energy-optimiser/snapshots/2026-03-*.ndjson.gz' \
  -c candidate-config.toml \
  -o results.ndjson \
  -v

# Analyse with DuckDB
duckdb -c "
  SELECT
    DATE_TRUNC('day', timestamp) AS day,
    SUM(delta_cents)/100 AS daily_delta_aud,
    COUNT(*) FILTER (WHERE candidate_action != original_action) AS changed,
    AVG(solve_ms) AS avg_solve_ms
  FROM read_json('results.ndjson')
  GROUP BY day ORDER BY day
"
```

**Rule:** never deploy a config change that shows negative delta (costs more) over the historical window without understanding why. Also check `solve_ms` for performance regressions — the stochastic solve must stay under 10s mean.

## Slash commands (project skills)

These live in `.claude/skills/<name>/SKILL.md` and run read-only against the deployed container. Lead with the right one before grep'ing the codebase — the framing they enforce (snapshot-and-query for DB locks, host-side `jq` because the image has none, etc.) is hard-won.

- **`/explain-plan`** — *"why is the system doing X right now?"* Reads the current `TickSnapshot` from `/plan/current` plus the live 5-min Amber row, decodes mode 2/3/5/6 dispatch, flags red flags (battery→export at non-negative price, stale price guard, fallback active). Doesn't re-solve.
- **`/diagnose-lp-decision <ts>`** — *"why did the LP do X at HH:MM yesterday?"* Historical post-mortem on one tick. Walks H1 (numerical) → H4 (SOC sensitivity) → H2 (stochastic hedge via non-anti) using `replay_cli --filter-timestamp/--override-soc` and `optimiser.lp.diagnose_cli --force-bat-net`. Surfaces which scenario / future slot is binding the slot-0 choice. Worked example in `INVESTIGATION-evening-slot-skip.md`.
- **`/review-replay`** — snapshot inventory + 7-day replay solve against the current `config.toml`. Catches gap days, daily-tick deficits (<1400 = service was down), and per-day cost delta from the deployed config. Read this before tuning constants or shipping LP changes. Per-tick independent — does NOT roll SOC forward.
- **`/sim-sweep`** — closed-loop multi-tick simulator. A/B a candidate LP config (wear cost, scenario weights, floor, etc.) against historical snapshots WITH SOC physics evolving across ticks. Used 2026-04-26 to validate the wear=2.5→5 c/kWh lift (worst-case daily cost $2.90 → $0.85 under PV-bust scenarios). Heavier than `/review-replay` (~3 min/sim/day). Use for strategy changes whose impact compounds across ticks.
- **`/review-db`** — DuckDB sanity audit: data freshness, null rates, 5-min gap detection, load-profile health. Uses the snapshot-and-query pattern (the live service holds the DB lock).
- **`/review-services`** — Docker health check on `energy-optimiser` + `energy-optimiser-watchdog`. State machine, circuit breaker, recent fallback / `EXPORT_BLOCKED_STALE_PRICE` events from logs.

## Environment

- **Runtime:** Docker (host network mode for Modbus/LAN access)
- **Python:** 3.12+
- **Key deps:** httpx (async HTTP), pymodbus (Modbus TCP), duckdb (analytics DB)
- **Data volumes:** `/var/lib/energy-optimiser/` contains `telemetry.duckdb` and `snapshots/`
- **DuckDB concurrency:** only one process can hold `telemetry.duckdb` at a time — DuckDB takes a file lock on open, even for `read_only=True`. The running service holds it; ad-hoc queries must `cp` the file aside first and open the copy. See DEPLOY.md "Phase 2" for the snapshot-and-query pattern. **Always copy `telemetry.duckdb.wal` alongside the main file** — DuckDB checkpoints infrequently (default threshold 16 MB of WAL), so between checkpoints everything recent lives only in the WAL. Copying the main file alone silently drops hours of data. DuckDB replays the WAL in-memory on open (read-only is fine). If you add a second process that needs live data, prefer reading the NDJSON tick snapshots (append-only, concurrent-safe) over opening the DuckDB.
- **`pytz` is a direct dep even though the service never imports it.** DuckDB imports pytz lazily when materialising TIMESTAMPTZ columns to Python. The service's own queries only fetch aggregates (COUNT, AVG) and never hit that path, but operators running ad-hoc queries inside the container do. We pin pytz so `docker exec ... python` works first-try.
- **Config:** `/etc/energy-optimiser/config.toml`
- **Logs:** stdout (JSON structured events), collected by Docker log driver

## Decision log

| Decision | Rationale | Spec ref |
|---|---|---|
| DuckDB over SQLite | Analytical read pattern (load profiles = columnar aggregation). Write rate is trivial (1 row/5 min). | §6 |
| NDJSON snapshots separate from DuckDB | Append-only, write-once. Keeps telemetry table lean. DuckDB reads NDJSON natively for replay. | §6.9 |
| Greedy → stochastic MILP | Greedy couldn't coordinate battery+loads optimally — discrete planners fight each other. LP handles all resources in a single objective with stochastic PV scenarios (P10/P50/P90). | §5.2 |
| Load-following modes over mode 0 | Mode 0 (PCS_REMOTE_CONTROL + reg 40001) doesn't track house load — every transient leaks grid import/export (~$300/yr). Modes 2/3/5/6 let the inverter handle sub-second load following within our cap. Mode 4 is retired (its 40032 cap is a target, not a ceiling — see SIGENERGY-MODES.md). | §5.4, §7.2 |
| Null over wrong for validation | Bad data in a 90-day rolling profile is worse than missing data. Profiler queries filter `IS NOT NULL`. | §6.5 |
| Local time in config, UTC in storage | Users think in local time. DST errors cost money. Internal consistency requires UTC. | §6.8 |
| Managed loads as a generalised system | Hot water was first, but aircon, EV, oven all fit the same pattern with different scheduling strategies. | §11, types.py |
| Host network mode in Docker | Needs direct access to Modbus (TCP 502), Shelly (HTTP), and UniFi (HTTPS) on the LAN. Bridge mode would need port mapping for each device. | docker-compose.yml |
| AC/DC charge rate split | Grid import is AC-coupled (10kW inverter limit). Solar is DC-coupled directly to battery (13kW, bounded by PV array MPPT). LP formulation uses different limits per charge path. | config.py, lp/formulation.py |
| Wall-clock-aligned wake loops over sleep-based loop | Sleep-based loops drift; wake loops fire at exact UTC second boundaries. Each cadence (60s tick, 5-min telemetry, 30-min BOM, etc.) runs as an independent loop via asyncio.gather. Slow tasks don't delay other loops, overruns are skipped not queued. | wake_loop.py, §4.2.1 |
| Dual-resolution Amber polling, merged for the LP | 5-min and 30-min prices are merged into a single `prices_planning` list (5-min first → wins in `_price_at` linear scan, 30-min fills the rest of the horizon). The LP sees 5-min granularity within Amber's 5-min coverage window (~current + 30 min ahead) and falls through to 30-min for the rest of the planning horizon. Without the merge, intra-30-min spikes (negative export sub-window inside a flat-priced half-hour) were invisible to the LP. | service.py, amber.py, lp/formulation.py, §5.1.1 |
| SIGNAL_DRIVEN load category | Hot water HP runs in PV mode triggered by a continuously-held dry contact — the appliance manages its own internal cycles. The original SHIFTABLE one-shot model didn't fit. SIGNAL_DRIVEN is now an LP binary variable with daily-target-by-deadline constraint. Same pattern fits future EV charging. | types.py, lp/loads.py, §5.5 |
| 5-min slot resolution in the LP | LP uses 5-min slots over a horizon that's the lesser of `HORIZON_HOURS` (48h ceiling) and the actual priced coverage from Amber (currently up to ~36h). Never extrapolates: if prices end at hour 36, the LP ends at hour 36, with a terminal SOC floor at the last slot to preserve reserve into the unpriced tail. Negative 5-min spikes inside an otherwise-expensive 30-min interval are visible and exploitable. | lp/formulation.py, lp/constants.py `TERMINAL_SOC_FLOOR_PCT`, §5.2 |
| Discharge cap = physical max, not LP point estimate | The LP's `battery_kw` is its expected load (e.g. 2 kW from a default load profile). Writing that as the discharge cap meant any transient above the forecast (kettle, AC) leaked to grid import at retail. Writing `max_discharge_kw` lets mode 6 load-follow up to the physical limit while the LP still controls direction via `signed_intent_kw`. | lp/dispatch.py:109 |
| External dead-man watchdog sidecar | Sigenergy firmware has no Modbus watchdog (verified on hardware, KNOWN-ISSUES #0d). Without a sidecar, a main-service crash leaves the inverter executing the last command forever. The watchdog is a tiny pymodbus-only process in a separate container watching a heartbeat file; on staleness it pins the inverter explicitly (mode=2, export=0, remote_ems=1) rather than just disabling remote control — a deterministic safe state that doesn't depend on whatever local EMS the operator had configured. Separate dep surface + separate container = separate failure domain. | watchdog.py, docker-compose.yml |
| Normalise Amber NEM 1-sec gap at parse time | Amber's API returns intervals offset by +1s (10:30:01→11:00:00, 11:00:01→11:30:00) producing 1-second gaps between intervals that the LP's slot grid falls into. Normalising to wall-clock boundaries at the client layer is cleaner than making the LP gap-tolerant. | clients/amber.py |
| Solcast startup seed from DuckDB | Solcast has a hard 10/day quota. A crashloop before this change burned through it. On startup, if `pv_forecast_log` has a fetch <60 min old, restore the in-memory cache from it and skip the initial API call. Next scheduled poll refreshes normally. | service.py startup path, store.read_latest_pv_forecast |
| Mode-2 adaptive trim on 40032 (replaces per-tick cutoff write) | Mode 2's cascade is `PV → house → battery (up to 40032) → export → curtail`. With `40032=max`, the battery saturates before any export flows, killing the daytime split. Adaptive dispatch writes 40032=max + mode 2, sleeps 5 s, reads measured PV, then writes `40032 = max(LP_rate, pv − export_cap − headroom)` so the cascade splits cleanly. The earlier "mode 2 + per-tick cutoff = soc_pct_end" design (shipped acea3f5, retired 1f363a7) is gone — `probe_no_cutoff.py` confirmed 40032 alone is a sufficient rate knob, and pinning cutoff at the ceiling avoids interaction with periodic SOC re-assertion. | clients/sigenergy.py `_apply_mode2_adaptive_charge`, lp/dispatch.py, probe_two_phase.py, probe_no_cutoff.py |
| Adaptive trim on every mode-2 dispatch (CHARGE *and* SELF_CONSUME) | Earlier the adaptive Phase-A/Phase-B path only ran when `kind=CHARGE`; SELF_CONSUME (idle) wrote `40032=0` directly. Symptom (observed 2026-04-25 13:36/13:42): with cap=0 in force the cascade still leaves any unforecast PV surplus to be curtailed rather than stored — battery sat idle with PV being thrown away. Now SELF_CONSUME runs the same adaptive trim with `lp_rate=0`, collapsing the formula to "soak whatever PV is left after the export cap". Supersedes the previous "Idle dispatch via `40032=0`" entry. | clients/sigenergy.py `apply_lp_dispatch` |
| Trim formula uses PV alone, not `pv − house` | The cascade serves house at priority 1 from PV sub-second; including house in the trim made the 5-second Phase-A sample fragile to load transients (kettle/microwave cycling) — a bad sample collapsed trim to ~0 and curtailed PV for the rest of the slot. Trimming on PV alone gives up roughly `house` kW of nominal export (mid-day baseline ~0.5 kW, a few cents per slot) for immunity to load-side noise. | clients/sigenergy.py `_apply_mode2_adaptive_charge` |
| Slot-aligned mid-slot Amber 5-min poll | The 5-min fetch was wired into the per-tick path (60s cadence, 5 calls per Amber slot) — burned through Amber's 50/300s bucket and caused mid-slot LP plan flips when prices wobbled. Moved to a dedicated `WakeLoop("prices_5min", 300, offset_s=150)` firing at `:02:30/:07:30/:12:30…` UTC: one fetch per slot, late enough that the new slot's price has published, early enough that 2.5 min of slot remain to use it. On failure, `last_5min_prices` is preserved and `current_5min_price(now)` does time-based lookup so a stale cache doesn't smuggle in an obsolete `[0]` slot. | service.py wake-loop wiring, clients/amber.py `current_5min_price`, wake_loop.py `next_aligned_wake(offset_s=...)` |
| Phase-A / trim observability via structured event | Per-tick mode-2 trim emits `MODE2_TRIM` (or `MODE2_TRIM_BLIND` on telemetry failure) with the Phase-A measurements (pv, house, grid, battery, soc), the LP rate, the export cap, the headroom and the resulting trim. Lands in NDJSON event stream so replay / DuckDB can answer "why did 40032 land at X this tick?" without parsing log text. | types.py `EventType.MODE2_TRIM`, clients/sigenergy.py `_apply_mode2_adaptive_charge` |
| Post-dispatch state read in TickSnapshot | The state read at tick start is what the LP solved against — correct for replay but it captures the inverter's *previous* mode/cap. At slot transitions the snapshot's `system_state` then looked like there was a 60s lag (e.g. `bat=-0.5` when we'd just commanded discharge). Added a second `read_state()` after dispatch + load commands and stash it on `TickSnapshot.system_state_post_dispatch`. Replay still uses `system_state` (pre-dispatch); observability tooling reads the new field. Best-effort — None if the second read fails. | service.py `_tick_body` step 9b, types.py `TickSnapshot.system_state_post_dispatch` |
| PV curtail penalty in LP objective (1 c/kWh) | Without it, `pv_curtailed` is free in the objective while `bat_charge_pv` carries wear cost — on a flat-priced midday the LP would prefer to throw surplus PV away rather than store it. The penalty is below wear so genuine forced-curtail cases (battery hard-full, scenario PV exceeds all sinks) still resolve correctly. | lp/constants.py `PV_CURTAIL_PENALTY_PER_KWH`, lp/formulation.py |
| Wear cost held at 2.5 c/kWh one-way (5 c/kWh round-trip); hard floor is the safety mechanism | The 2026-04-25 overnight drain was caused by **two** missing constraints, not one. Initial fix lifted wear to 5 c/kWh as a redundant safety hedge on top of the new hard SOC floor. Closed-loop simulator (2026-04-26) showed wear=5c was over-corrective: max SOC capped at ~52% on a normal day (battery half-used), $0.78/day of evening-peak revenue forfeited, no overnight peak shaving — empirically "might as well be in manual mode 2". The hard floor at `battery_config.soc_floor_pct` already bounds the drain catastrophe in all sweep scenarios (PV-bust-30, etc.) — wear cost reverted to the true marginal-degradation value (2.5 c/kWh). Trade-off: ~$0.78/day upside on normal days vs ~$2.05/day downside on heavy PV-bust (rare in Canberra). Regression tests: `test_grid_charges_on_cloudy_day_for_evening_peak`, `test_exports_over_curtail_at_low_positive_export_price`, `TestLPSOCBoundsTrajectory`. | lp/constants.py `WEAR_COST_PER_KWH`, hard floor in `lp/formulation.py` |
| Export tie-break penalty at non-positive prices (0.05 c/kWh) | At `ep ≤ 0`, the export term in the objective contributes 0 or positive cost — LP indifferent between exporting at break-even and storing for later use. HiGHS picks arbitrarily, slot-0 plan flips noisily across ticks. The tiny conditional penalty deterministically biases toward storage; it doesn't apply at `ep > 0` so peak-period revenue is unaffected. | lp/constants.py `EXPORT_TIE_BREAK_PENALTY_PER_KWH`, lp/formulation.py |
| Symmetric `advancedPrice.predicted` for export | The v0.2.1 import-side fix only parsed `advancedPrice` off the `general` channel; the in-code comment claimed "advancedPrice is on the general channel only". Live API verification 2026-04-28 disproved this — `feedIn.ForecastInterval` rows carry the same block. Parser now reads both channels; LP's `ep` is symmetric with `ip` (predicted preferred, fall back to point price). `low/high` captured on both sides for future scenario calibration (KNOWN-ISSUES #24); replay deserialises old snapshots safely (`.get()` defaults to None → falls back to `export_per_kwh`). DDL grew three columns via idempotent ALTER TABLE migration. | clients/amber.py `_fetch`, lp/formulation.py `ep` resolver, types.py `PriceInterval.export_forecast_*`, store.py `PRICE_FORECAST_LOG_MIGRATIONS`, replay.py `_reconstruct_price_interval` |
| Compound (PV × price) scenarios infrastructure (default-off) | The LP's stochastic axis was PV-only — Amber's confidence band was ignored even after the parser captured it. Added `lp/scenarios.py` with three modes: POINT (1 price scenario; reproduces today's deterministic LP exactly), SHARED (3, NEM-coupled), CROSS (9, treats import × export as independent). `build_stochastic_lp` iterates compound `(pv, price)` scenarios with multiplicative weights; non-anticipativity ties slot-0 across all 27 in CROSS mode; the `pv_scenario(name)` helper preserves backward-compatible access by PV percentile. Default is POINT pending sweep evidence — `lp_price_scenario_mode` config knob and the `analysis/price_band_calibration.py` script unblock the calibration → sweep → flip-default pipeline. See KNOWN-ISSUES #24 for the remaining steps. | lp/scenarios.py, lp/formulation.py `build_stochastic_lp`, lp/constants.py `PRICE_SCENARIO_MODE` and timeout headroom note, config.py `PlannerConfig.parsed_price_scenario_mode`, analysis/price_band_calibration.py |
| Wear cost made config-tunable; deployed at 2.0 c/kWh one-way (round-trip 4.0) to compensate for `advancedPrice.predicted` mean-reversion bias | `/explain-plan` on 2026-04-29 surfaced a tomorrow-midday plan exporting ~5 kW PV while SOC capped at 50.8%. Root cause: LP-perceived midday→evening export spread on `advancedPrice.predicted` was 4.76 c/kWh (predicted=2.32 midday, 7.08 evening) — *below* the 5 c/kWh round-trip wear, so the LP correctly declined the arbitrage. Spot prices for the same intervals showed a 7.33 c spread (UI-visible value) — the bias is the predictor smoothing peaks/troughs toward the daily mean. Two fixes possible: (a) flip to a non-POINT price scenario mode (proper fix, KNOWN-ISSUES #24, gated on calibration data not accumulating until ~2026-05-03); (b) lower wear to compensate. Picked (b) as a temporary measure pending (a). 5-day sim-sweep: wear=2.0 vs 2.5 baseline = +$0.05/day mean, +$0.23 best day (PV-rich, the failure-mode day), worst day −$0.02 (well under the $0.50 safety threshold). Sub-marginal-degradation by design — labelled as a forecast-bias correction, not a degradation re-estimate. Plumbing: `PlannerConfig.lp_wear_cost_per_kwh` (None ⇒ falls back to `lp.constants.WEAR_COST_PER_KWH = 2.5`); service forwards to `solve_stochastic`. | config.py `PlannerConfig.lp_wear_cost_per_kwh`, service.py `solve_stochastic` call, config.toml `[planner]`, lp/constants.py `WEAR_COST_PER_KWH` (unchanged default) |
| Full-horizon non-anticipativity tie on relay loads (cuts MILP binary count ~3×) | The HW heat-pump relay was the binding cost on evening-peak ticks: every minute between 19:00–23:00 local was hitting the 20 s `SOLVER_TIMEOUT_S`, leaving only 2 s of headroom against the 22 s wall-clock fallback. Profiling the worst tick (12:21 UTC 2026-05-02) showed 1068 binary-relay variables — 356 slots × 3 PV scenarios — with min-on/min-off block constraints per scenario forcing every slot to be binary. The HP schedule, however, has no genuine stochastic dependency on PV: HP draw is constant and the only LP coupling to PV is the export-price arbitrage at HP-on slots, which under POINT price mode is identical across scenarios. Treating the full HP schedule as a *first-stage* decision (tying every slot's relay across scenarios in `_add_non_anticipativity`, not just slot 0) is therefore decision-equivalent under POINT mode but lets HiGHS presolve fold (N-1)/N of the binary-relay variables. Worst-case solve dropped from 20.4 s to 4.7 s on the same 10 ticks (8.4×) with bit-identical slot-0 commitments and "optimal" status on every tick. Decisions against alternatives: gap tolerance (`gapRel=0.05`) gave 4.7× but at up to 1% objective cost; binary-horizon-limit (D, 6 h) compounded with A to 31× but broke the min-on/min-off block invariant past slot 72 (test failures `test_runs_in_blocks_meeting_min_on`, `test_off_gaps_meet_min_off`) — not worth the model fidelity loss when A is already comfortable. If price scenarios become non-deterministic (CROSS mode, KNOWN-ISSUES #24), this constraint must be relaxed back to slot-0-only. | lp/formulation.py `_add_non_anticipativity`, tests/test_lp_stochastic.py `test_relay_tied_across_scenarios_at_every_slot` |
| Ops dashboard observability via uniform `API_CALL` + batched `MODBUS_READ_BATCH` events, persisted to a daily NDJSON event log | The existing dashboard pulls from in-memory state + DuckDB telemetry; an Ops tab needs *event-shaped* signals (LP solve ms, per-client API health, Modbus read/write health, state machine transitions) which previously only went to stdout. Two design choices worth recording: (1) **One `API_CALL` event per HTTP call**, schema `{client, op, http_status, ms, ok, extra}`. Implemented as a single `api_call(client, op)` context manager in `logging_utils.py` that wraps every `httpx.get/post` site across amber/shelly/solcast/bom/unifi clients — bare `except Exception` blocks were replaced so silent failures are now visible in NDJSON. Per-call event volume is ~10-20/min total, fine. (2) **One `MODBUS_READ_BATCH` per `read_state()`** rather than per-register events. Per-register would be ~1200/min (~20 reads × 60s); the batch carries `{ms, reg_count, err_count, reconnected, grid_sensor_ok}` — enough to feed the read latency p95 panel and the per-tick error rate. Writes already had per-call events (MODBUS_WRITE/MODBUS_ERROR); added `ms` to both. The persistence layer is a new `EventLogWriter` (plain NDJSON, daily rotation by event date) at `storage.event_log_dir`; `set_event_log_writer()` installs it as a global sink so all `emit()` call sites benefit without threading. /ops/* handlers (`api/handlers/ops.py`) DuckDB-read the event glob with `asyncio.to_thread` + 30s in-memory TTL cache. Dashboard frontend lazy-loads the Ops tab — fetches only fire on tab activation, polling pauses via `document.visibilityState`. | logging_utils.py `api_call` / `EventLogWriter`, types.py `EventType.API_CALL` / `MODBUS_READ_BATCH`, clients/{amber,shelly,solcast,bom,unifi}.py call sites, clients/sigenergy.py `read_state` + write helpers, api/handlers/ops.py, api/static/{ops.js,dashboard.html,dashboard.css} |
| Load statistic flipped to mean (was median, 2026-05 to 2026-08) | Winter telemetry showed sum-of-slot-medians forecast 24-25 kWh/day of baseload against 37 realised: winter load is right-skewed and per-slot medians discard recurring heating mass, so the LP under-reserved and the battery hit the SOC floor on 39 of 72 winter days. Mean-of-slots matches realised daily energy. Validated closed-loop with the new `--load-profile-mult` simulator modifier (1.35 = measured cold-bucket mean/median ratio): cheaper on 3 of 4 sim days and in total ($33.99 vs $34.97), cheaper under a 40% PV bust, no new floor days. The single-heavy-day outlier concern that motivated median is now carried by profile smoothing plus the hard SOC floor. | config.toml `lp_load_statistic`, profiler.py, simulate.py `ScenarioModifier.load_profile_multiplier` |
| HP HW daily target as **time-on-window** (`daily_run_minutes`), not energy (`daily_target_kwh`) | 2026-05-03 obs: relay held on for 7.7 h while energy_today_kwh accumulated 0.005 kWh — the Haier HP330M1-U1 self-regulates internally (compressor cycles on tank temperature), so LP energy-equivalence (`relay × draw_kw × hours`) decoupled from real energy delivered when the tank was warm. The LP saw `energy_today ≈ 0` and held the relay on indefinitely chasing 4 kWh that the appliance refused to draw. Right model: time-window — give the HP a cheap N-min window per day, trust it to draw hard if cold and idle if warm; the tank is the integrator over multi-day standing loss. EVs keep the energy-target model (a contactor delivers its configured rate when closed). Plumbing: `ManagedLoadConfig.daily_run_minutes` (mutually exclusive with `daily_target_kwh`, parser-time validated); `ManagedLoadStatus.relay_on_minutes_today` populated by a parallel `ShellyClient` accumulator (right-Riemann across status() polls, local-midnight reset to align with `deadline_hour_local`); `BinarySignalDrivenLoad.add_to` factors the per-day daily-target loop on `unit_per_slot` (kWh/slot vs min/slot) so both modes share the windowing, schedule-override, roll-forward and feasibility logic. Dashboard `/dashboard/config` now exposes the configured target so load cards render `120 / 240 min today` vs `0.50 / 4.00 kWh today`. Live HW config: `daily_run_minutes = 240`, `min_on_slots = 48` → forces one contiguous 4 h block per day (appliance must be in HP-only mode via DIP/panel). Slot-0-turn-on min_on enforcement is a known existing limitation of `BinarySignalDrivenContinuousLoad` (the carry-over branch covers the in-production case where prior relay state is known); not addressed here. | config.py `ManagedLoadConfig.daily_run_minutes` + `_validate_signal_driven_target`, types.py `ManagedLoadStatus.relay_on_minutes_today`, clients/shelly.py `_track_relay_on_minutes` + cycle-state branch, lp/loads.py `BinarySignalDrivenLoad.add_to` unit-agnostic windowing, api/probe.py + service.py + api/handlers/dashboard.py expose `managed_load_configs`, api/static/dashboard.js `renderLoads` mode-aware progress text, config.toml hot_water block |
