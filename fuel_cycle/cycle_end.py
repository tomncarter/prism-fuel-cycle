# fuel_cycle/cycle_end.py
"""
When to end a cycle (campaign 2, S1.2): the design length, or earlier if the bank runs out first.

T1.2(b) needs the bank-out EOC k, minus 2 sigma, at or above `limit` (1.002).  During the cycle the
runner measures bank-out k on the search model at some step starts, adds the current pin/search
offset, and fits a line through the latest points.  The cycle ends on the day the line, minus
2 sigma, meets the limit.  Sigma covers the fit, the offset, and the statistics of the EOC check
that will judge the result, so a cycle ended this way should pass that check.

Pure Python: no OpenMC dependency.
"""
from __future__ import annotations

import math

FIT_POINTS = 4          # latest points in the line
FIRST_POINT_DAY = 30.0  # Xe/Sm and the first days' transient are over
MIN_STEP_DAYS = 5.0     # shortest step worth a transport


def fit_line(points: list[tuple]) -> tuple:
    """Weighted straight line through (day, k, sigma) points: (t_mean, k_mean, slope, var_mean, var_slope)."""
    w = [1.0 / max(s, 1e-6) ** 2 for _, _, s in points]
    sw = sum(w)
    tm = sum(wi * p[0] for wi, p in zip(w, points)) / sw
    km = sum(wi * p[1] for wi, p in zip(w, points)) / sw
    sxx = sum(wi * (p[0] - tm) ** 2 for wi, p in zip(w, points))
    slope = sum(wi * (p[0] - tm) * (p[1] - km) for wi, p in zip(w, points)) / sxx
    return tm, km, slope, 1.0 / sw, 1.0 / sxx


def predict_end(points: list[tuple], t_now: float, t_max: float, limit: float,
                other_sd: float = 0.0) -> dict:
    """
    Day the bank-out k, minus 2 sigma, reaches `limit`, between t_now and t_max.  points: (day, k,
    sigma) of this cycle.  other_sd: errors a longer fit doesn't average out (offset, EOC check).
    Fewer than two points: no prediction, t_max.
    """
    pts = sorted(points)[-FIT_POINTS:]
    if len(pts) < 2:
        return {"t_end": t_max, "reason": "design", "slope_pcm_per_day": None}
    tm, km, b, vm, vb = fit_line(pts)

    def low(t: float) -> float:
        return km + b * (t - tm) - 2.0 * math.sqrt(vm + vb * (t - tm) ** 2 + other_sd ** 2)

    out = {"slope_pcm_per_day": b * 1e5, "k_low_at_max": low(t_max)}
    if low(t_now) < limit:
        return {"t_end": t_now, "reason": "late", **out}
    if low(t_max) >= limit:
        return {"t_end": t_max, "reason": "design", **out}
    lo, hi = t_now, t_max
    while hi - lo > 0.05:
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if low(mid) >= limit else (lo, mid)
    return {"t_end": lo, "reason": "k", **out}


def point_wanted(points: list[tuple], t_now: float, t_end: float, dt: float) -> bool:
    """Measure bank-out k at this step start?  For the first slope, near the end, and every third step."""
    if t_now < FIRST_POINT_DAY - 1e-6:
        return False
    return len(points) < 2 or t_end - t_now < 2.5 * dt or t_now - max(p[0] for p in points) > 2.5 * dt


def next_step(t_now: float, t_end: float, dt: float) -> tuple[float, bool]:
    """(length, last step?) of the next depletion step, given the standard step dt.  Never leaves a
    remainder too short to be a step of its own."""
    left = t_end - t_now
    if left <= MIN_STEP_DAYS:
        return MIN_STEP_DAYS, True       # the end-of-cycle solve needs a step to follow
    if left <= dt * (1.0 + 1e-9):
        return left, True
    return (dt if left >= 1.5 * dt else 0.5 * left), False
