"""Pure control logic for Balcony Battery Manager (no Home Assistant imports).

Everything here is deterministic and unit-testable without a running HA. The
coordinator feeds live measurements + config in and applies the returned
setpoints to the Solarbank actor entities.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

# Discharge modes decided each cycle.
MODE_IDLE = "idle"
MODE_DISCHARGE = "discharge"
MODE_CHARGE = "charge"
MODE_GRID_SUPPORT = "grid_support"
MODE_FAILSAFE = "failsafe"


def clamp(value: float, low: float, high: float) -> float:
    """Clamp value into [low, high]."""
    return max(low, min(high, value))


def corrected_demand(p_batt_draw: float, p_anker_out: float) -> float:
    """Corrected main-battery demand D = P_batt_draw + P_anker_out.

    The house energy meter understates the main-battery draw because the
    Solarbank feed-in is already subtracted. Adding the current Solarbank
    output back yields the *actual* demand D, which is independent of our own
    feed-in setpoint. All discharge thresholds are evaluated against D.
    """
    return p_batt_draw + p_anker_out


@dataclass
class DischargeState:
    """Persistent state of the discharge staircase controller.

    Each threshold gets an independent "continuously above" timer (up_timers)
    and an independent "continuously below (threshold - hysteresis)" timer
    (down_timers). This makes the two rules independent, e.g. "D>800 for 10 min
    -> at least stage 1" still fires even if D briefly crossed 1600 in between.
    """

    step_index: int = 0  # index into `steps` (0 = off)
    up_timers: list[float] = field(default_factory=list)  # per threshold
    down_timers: list[float] = field(default_factory=list)  # per threshold


def update_discharge(
    state: DischargeState,
    demand: float,
    dt_s: float,
    steps: list[int],
    thresholds: list[float],
    hysteresis: float,
    dwell_s: float,
) -> int:
    """Advance the staircase controller by dt_s seconds; return step power (W).

    thresholds ascending, len == number of steps - 1; thresholds[i] is the
    demand above which step i+1 qualifies. For every threshold we track how
    long demand has held continuously ABOVE it (up) and continuously BELOW
    (threshold - hysteresis) (down). An upshift commits to the highest step
    whose up-timer reached the dwell (may jump multiple steps); a downshift
    moves one step once the current step's lower-threshold down-timer reached
    the dwell. Between the band nothing changes (stable, no flapping).
    """
    n = len(thresholds)
    if len(state.up_timers) != n:
        state.up_timers = [0.0] * n
        state.down_timers = [0.0] * n
    for i, th in enumerate(thresholds):
        state.up_timers[i] = state.up_timers[i] + dt_s if demand > th else 0.0
        state.down_timers[i] = state.down_timers[i] + dt_s if demand < th - hysteresis else 0.0

    # Upshift: highest threshold whose "above" timer reached the dwell.
    desired_up = 0
    for i in range(n):
        if state.up_timers[i] >= dwell_s:
            desired_up = i + 1
    if desired_up > state.step_index:
        state.step_index = desired_up
    elif state.step_index > 0 and state.down_timers[state.step_index - 1] >= dwell_s:
        # Downshift one step once demand has stayed below (threshold - hyst).
        state.step_index -= 1
    return steps[state.step_index]


def rest_pv_energy_wh(
    now: datetime,
    sunset: datetime,
    p_anker_pv: float,
    nominal_w: float,
    afternoon_hour: int,
    afternoon_factor: float,
    step_min: int = 5,
) -> float:
    """Estimate remaining Solarbank PV energy (Wh) from now until sunset.

    Heuristic from live power only (no external forecast): expected power at a
    given time = min(current P_anker_pv, cap), where cap = nominal_w before the
    afternoon boundary and nominal_w * afternoon_factor from it on. Integrated
    in small steps up to sunset.
    """
    if sunset <= now:
        return 0.0
    total = 0.0
    t = now
    step = timedelta(minutes=step_min)
    hours = step_min / 60.0
    while t < sunset:
        cap = nominal_w if t.hour < afternoon_hour else nominal_w * afternoon_factor
        total += min(max(p_anker_pv, 0.0), cap) * hours
        t += step
    return total


def charge_need_wh(soc: float, target_soc: float, capacity_kwh: float) -> float:
    """Energy (Wh) needed to reach target_soc from soc."""
    return max(0.0, (target_soc - soc)) / 100.0 * capacity_kwh * 1000.0


def charge_release(
    now: datetime,
    sunset: datetime,
    soc: float,
    p_anker_pv: float,
    *,
    target_soc: float,
    capacity_kwh: float,
    nominal_w: float,
    afternoon_hour: int,
    afternoon_factor: float,
) -> tuple[bool, float, float]:
    """Predictive charge gate. Returns (release, need_wh, rest_pv_wh).

    Release charging from house surplus only if the estimated remaining PV
    energy is smaller than the energy needed to hit the target SoC by sunset.
    """
    need = charge_need_wh(soc, target_soc, capacity_kwh)
    rest = rest_pv_energy_wh(now, sunset, p_anker_pv, nominal_w, afternoon_hour, afternoon_factor)
    return (rest < need and need > 0.0), need, rest


def charge_power(
    prev_charge: float, grid_export: float, *, reserve: float, max_charge: float
) -> float:
    """Closed-loop charge power from live export surplus.

    grid_export is the *live* export (positive = exporting). We nudge the
    charge power so the export settles at ~reserve: raise charge while there is
    export above the reserve, lower it as export shrinks. Strictly bounded to
    [0, max_charge] so we never pull from grid or the main battery.
    """
    return clamp(prev_charge + (grid_export - reserve), 0.0, max_charge)


def grid_support_power(
    prev_feed: float, relief_demand: float, *, margin: float, max_feed: float
) -> float:
    """Closed-loop discharge that covers the house when the main battery is empty.

    `relief_demand` = main-battery draw + grid import (both positive) = everything
    the Solarbank is NOT yet covering. We raise the feed until relief_demand drops
    to ~`margin` (default 100 W), i.e. the Solarbank supplies the house except a
    small residual grid import; the near-empty main battery then draws ~0.

    Both terms are needed: a house battery like the E3DC keeps discharging down to
    ~0 % SoC (so watching grid import alone fed nothing while it was drained flat),
    AND once it is current-limited near empty the remaining load comes from the
    grid (so watching the battery draw alone left the grid importing while a full
    Solarbank sat idle). Summing them covers both. Raising the feed lowers
    relief_demand 1:1, so the loop self-converges; bounded to [0, max_feed].
    """
    return clamp(prev_feed + (relief_demand - margin), 0.0, max_feed)


def grid_support_active(
    prev_active: bool,
    main_soc: float | None,
    soc_anker: float | None,
    *,
    empty_soc: float,
    soc_hyst: float,
    min_discharge_soc: float,
    enabled: bool,
) -> bool:
    """Decide whether the main-battery-empty grid support should run.

    Turns ON when the main battery SoC drops to `empty_soc`, OFF again only
    above `empty_soc + soc_hyst` (SoC hysteresis against flapping). Requires the
    Solarbank to still have charge (soc_anker > min_discharge_soc). Disabled if
    the feature is off or no main SoC is available.
    """
    if not enabled or main_soc is None:
        return False
    if soc_anker is not None and soc_anker <= min_discharge_soc:
        return False
    if prev_active:
        return main_soc <= empty_soc + soc_hyst
    return main_soc <= empty_soc


@dataclass
class Decision:
    """Result of one coordination cycle."""

    mode: str
    grid_flow: str  # "discharge" | "charge" | "" (idle)
    target_power: float  # W for number.target_grid_power
    demand: float = 0.0
    surplus: float = 0.0
    charge_release: bool = False
    need_wh: float = 0.0
    rest_pv_wh: float = 0.0
    reason: str = ""  # German
    reason_en: str = ""


@dataclass
class ControllerState:
    """Full persistent controller state (owned by the coordinator)."""

    discharge: DischargeState = field(default_factory=DischargeState)
    last_charge_w: float = 0.0
    grid_support_on: bool = False
    last_support_w: float = 0.0


def decide(
    state: ControllerState,
    *,
    now: datetime,
    sunset: datetime,
    p_batt_draw: float,
    p_anker_out: float,
    grid_export: float,
    soc: float,
    p_anker_pv: float,
    dt_s: float,
    cfg: dict,
    main_soc: float | None = None,
) -> Decision:
    """Single coordination cycle: pick exactly one mode and its setpoint.

    Priority: grid support (main battery empty) > discharge staircase (high
    demand) > charging > idle. No discharge mode runs while the Solarbank SoC
    is at/below ``min_discharge_soc``. All setpoints are clamped to the device limits
    by the caller. `cfg` carries the tunable parameters (see const.DEFAULTS).
    """
    demand = corrected_demand(p_batt_draw, p_anker_out)

    # --- Grid support: main battery empty -> cover the house except `margin` ---
    state.grid_support_on = grid_support_active(
        state.grid_support_on,
        main_soc,
        soc,
        empty_soc=cfg["main_empty_soc"],
        soc_hyst=cfg["main_empty_soc_hyst"],
        min_discharge_soc=cfg["min_discharge_soc"],
        enabled=cfg["grid_support_enabled"],
    )
    if state.grid_support_on:
        # Grid support overrides the staircase; keep its timer clean.
        state.discharge = DischargeState()
        state.last_charge_w = 0.0
        # Cover the house: main-battery draw + grid import (an empty E3DC keeps
        # discharging AND, once current-limited, leaves the rest on the grid).
        grid_import = -grid_export
        relief = p_batt_draw + grid_import
        feed = grid_support_power(
            state.last_support_w,
            relief,
            margin=cfg["grid_support_margin"],
            max_feed=cfg["grid_support_max"],
        )
        state.last_support_w = feed
        if feed > 0:
            return Decision(
                mode=MODE_GRID_SUPPORT,
                grid_flow="discharge",
                target_power=feed,
                demand=demand,
                surplus=grid_export,
                reason=(
                    f"Hauptakku leer (SoC {main_soc}%), decke Haus mit "
                    f"{feed:.0f}W (Akku {p_batt_draw:.0f}W + Netz {grid_import:.0f}W)"
                ),
                reason_en=(
                    f"Main battery empty (SoC {main_soc}%), covering the house with "
                    f"{feed:.0f}W (battery {p_batt_draw:.0f}W + grid {grid_import:.0f}W)"
                ),
            )
        return Decision(
            mode=MODE_IDLE,
            grid_flow="",
            target_power=0.0,
            demand=demand,
            surplus=grid_export,
            reason="Hauptakku leer, aber Haus gedeckt (kein Netzbezug/keine Entladung)",
            reason_en="Main battery empty, but house covered (no grid import/no discharge)",
        )
    state.last_support_w = 0.0

    # --- Discharge staircase (evaluated against corrected demand D) ---
    # The Solarbank must stay above its minimum SoC in EVERY discharge mode, not
    # only in grid support. At/below it the staircase is reset (timers too), so
    # after recovering it has to qualify again for the full dwell time.
    soc_ok = soc > cfg["min_discharge_soc"]
    if soc_ok:
        step_w = update_discharge(
            state.discharge,
            demand,
            dt_s,
            steps=cfg["discharge_steps"],
            thresholds=cfg["discharge_thresholds"],
            hysteresis=cfg["hysteresis"],
            dwell_s=cfg["dwell_s"],
        )
    else:
        state.discharge = DischargeState()
        step_w = 0.0

    if step_w > 0:
        # Discharging wins; do not accumulate charge power.
        state.last_charge_w = 0.0
        return Decision(
            mode=MODE_DISCHARGE,
            grid_flow="discharge",
            target_power=step_w,
            demand=demand,
            surplus=grid_export,
            reason=f"D={demand:.0f}W -> Stufe {step_w:.0f}W",
            reason_en=f"D={demand:.0f}W -> stage {step_w:.0f}W",
        )

    # --- Predictive PV-surplus charging ---
    release, need_wh, rest_wh = charge_release(
        now,
        sunset,
        soc,
        p_anker_pv,
        target_soc=cfg["target_soc"],
        capacity_kwh=cfg["capacity_kwh"],
        nominal_w=cfg["pv_nominal_w"],
        afternoon_hour=cfg["afternoon_hour"],
        afternoon_factor=cfg["afternoon_factor"],
    )
    if release:
        c = charge_power(
            state.last_charge_w,
            grid_export,
            reserve=cfg["surplus_reserve"],
            max_charge=cfg["max_charge"],
        )
        state.last_charge_w = c
        if c > 0:
            return Decision(
                mode=MODE_CHARGE,
                grid_flow="charge",
                target_power=c,
                demand=demand,
                surplus=grid_export,
                charge_release=True,
                need_wh=need_wh,
                rest_pv_wh=rest_wh,
                reason=f"Defizit {need_wh - rest_wh:.0f}Wh, laden {c:.0f}W",
                reason_en=f"Deficit {need_wh - rest_wh:.0f}Wh, charging {c:.0f}W",
            )
        # Deficit exists but currently no surplus -> hold at 0 (still charge mode intent)
        return Decision(
            mode=MODE_IDLE,
            grid_flow="",
            target_power=0.0,
            demand=demand,
            surplus=grid_export,
            charge_release=True,
            need_wh=need_wh,
            rest_pv_wh=rest_wh,
            reason="Defizit, aber kein Überschuss",
            reason_en="Deficit, but no surplus",
        )

    state.last_charge_w = 0.0
    return Decision(
        mode=MODE_IDLE,
        grid_flow="",
        target_power=0.0,
        demand=demand,
        surplus=grid_export,
        need_wh=need_wh,
        rest_pv_wh=rest_wh,
        reason="Leerlauf (PV deckt Bedarf)",
        reason_en="Idle (PV covers the need)",
    )


def sync_applied(state: ControllerState, mode: str, applied_w: float) -> None:
    """Anti-wind-up: make the integrators track what the device really got.

    The charge and grid-support loops integrate from their previous setpoint.
    If that setpoint was clamped by the device, skipped by the deadband or the
    write failed, the device did not change and the measured error stays the
    same, so the internal value would keep running away (integrator wind-up).
    Re-anchoring the integrator on the power actually in effect freezes it
    while nothing is written and caps it at the effective device limit.
    """
    if mode == MODE_CHARGE:
        state.last_charge_w = max(0.0, applied_w)
    elif mode == MODE_GRID_SUPPORT:
        state.last_support_w = max(0.0, applied_w)


def failsafe_decision(demand: float = 0.0) -> Decision:
    """Sensor outage -> feed-in AND charging to 0."""
    return Decision(
        mode=MODE_FAILSAFE,
        grid_flow="",
        target_power=0.0,
        demand=demand,
        reason="Fail-safe: Sensor nicht verfügbar -> 0W",
        reason_en="Fail-safe: sensor unavailable -> 0W",
    )
