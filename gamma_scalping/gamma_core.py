"""Gamma scalping math, no broker: Black-Scholes greeks for an SPX straddle, implied vol from its price,
the hedge band rule and the next hedge levels. Units follow the video script: deltas in dollars per index point,
so 1 SPX option contract has a $100 multiplier and 1 MES is $5 a point ("1 MES = 5 SPX deltas").
"""
from __future__ import annotations

import math
from dataclasses import dataclass

SPX_MULT = 100.0
MES_MULT = 5.0
TRADING_DAYS = 252


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


@dataclass
class Greeks:
    price: float      # straddle price, index points
    delta: float      # dollars per index point for `n` straddles (call + put, x $100)
    gamma: float      # change of that delta per index point
    theta_day: float  # dollars per TRADING day, negative = paid (time is measured in trading days, t = days / 252)
    vega: float       # dollars per 1 vol point


def straddle(s: float, k: float, t: float, vol: float, r: float, q: float, n: int = 1) -> Greeks:
    """1 call + 1 put, European, continuous dividend yield q; t in trading-day years (trading days / 252), as in the
    video script, so theta is per trading day: the bot only hedges while the market is open."""
    t = max(t, 1e-6)
    sd = vol * math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * vol * vol) * t) / sd
    d2 = d1 - sd
    dq, dr = math.exp(-q * t), math.exp(-r * t)
    call = s * dq * _ncdf(d1) - k * dr * _ncdf(d2)
    put = k * dr * _ncdf(-d2) - s * dq * _ncdf(-d1)
    delta = dq * (_ncdf(d1) - _ncdf(-d1))                       # call delta + put delta
    gamma = 2 * dq * _npdf(d1) / (s * sd)
    # theta of call + put (per year), then per trading day
    common = -s * dq * _npdf(d1) * vol / (2 * math.sqrt(t))
    th_call = common + q * s * dq * _ncdf(d1) - r * k * dr * _ncdf(d2)
    th_put = common - q * s * dq * _ncdf(-d1) + r * k * dr * _ncdf(-d2)
    vega = 2 * s * dq * _npdf(d1) * math.sqrt(t) / 100.0
    m = SPX_MULT * n
    return Greeks(price=call + put, delta=delta * m, gamma=gamma * m, theta_day=(th_call + th_put) / TRADING_DAYS * m, vega=vega * m)


def implied_vol(price: float, s: float, k: float, t: float, r: float, q: float) -> float:
    """Vol that prices the straddle at `price` index points (bisection, robust)."""
    lo, hi = 0.01, 3.0
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if straddle(s, k, t, mid, r, q).price > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def net_delta(straddle_delta: float, mes_position: float) -> float:
    """Dollars per point: options plus the MES hedge."""
    return straddle_delta + MES_MULT * mes_position


def hedge_order(net: float, band_mes: float = 1.0) -> int:
    """MES contracts to trade (+ buy, - sell) when net delta leaves the band; 0 inside it.
    Outside the band, trade back to the nearest whole contract of zero."""
    if abs(net) < band_mes * MES_MULT:
        return 0
    return -int(round(net / MES_MULT))


def first_hedge(net: float) -> int:
    """At entry: flatten to the nearest whole MES (delta 1.1 MES -> sell 1)."""
    return -int(round(net / MES_MULT))


def next_levels(s: float, net: float, gamma: float, band_mes: float = 1.0) -> tuple[float, float]:
    """Index levels where net delta reaches -band and +band (linear in gamma)."""
    edge = band_mes * MES_MULT
    if gamma <= 0:
        return float("nan"), float("nan")
    return s + (-edge - net) / gamma, s + (edge - net) / gamma


def breakeven_move(g: Greeks, s: float = 0.0) -> float:
    """Daily index move (points) whose gamma P&L, 1/2 gamma dS^2, pays one day of theta."""
    return math.sqrt(2 * abs(g.theta_day) / g.gamma) if g.gamma > 0 else float("nan")


def realized_vol(closes: list[float]) -> float:
    """Annualised close to close volatility."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return float("nan")
    m = sum(rets) / len(rets)
    var = sum((x - m) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var * TRADING_DAYS)


def spx_from_mes(mes: float, r: float, q: float, t_fut: float) -> float:
    """Fair value: MES = SPX x exp((r - q) t), so SPX = MES x exp(-(r - q) t)."""
    return mes * math.exp(-(r - q) * t_fut)
