"""Offline checks for gamma_core, no broker:
1. the script's numbers (30 Oct 2026 close): SPX 7,580.07, VIX 19.42, T-bill 3.97%, dividend 1.2%, 21 trading days
   -> straddle 338.6 pts, delta 1.1 MES, gamma 0.187, theta about -$804/day, breakeven about 93 pts;
2. the band rule (sell 1 MES at the open, a hedge each ~27 points);
3. a replay through the band: real SPY one minute bars x 10 as SPX if out/scalp_data.json exists, otherwise
   three seeded simulated days (390 one minute steps at 15% vol, implied vol 15%).
    python test_offline.py
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from gamma_core import (MES_MULT, breakeven_move, first_hedge, hedge_order, implied_vol, net_delta, next_levels,
                        realized_vol, straddle)

HERE = Path(__file__).resolve().parent
S, K, R, Q = 7580.07, 7580.0, 0.0397, 0.012
T = 21 / 252
ok = True


def check(name, got, want, tol):
    global ok
    good = abs(got - want) <= tol
    ok &= good
    print(f"{'OK ' if good else 'BAD'} {name:34s} {got:12.4f}   want {want} +/- {tol}")


g = straddle(S, K, T, 0.1942, R, Q)
check("straddle price (pts)", g.price, 338.57, 1.0)
check("delta in MES", g.delta / MES_MULT, 1.10, 0.05)
check("gamma ($/pt per pt)", g.gamma, 0.1871, 0.005)
check("theta $/day", g.theta_day, -804, 25)
check("breakeven move (pts/day)", breakeven_move(g, S), 92.7, 3)
check("implied vol back from price", implied_vol(g.price, S, K, T, R, Q), 0.1942, 1e-4)
check("first hedge (MES)", first_hedge(g.delta), -1, 0)
net = net_delta(g.delta, -1)
lo, hi = next_levels(S, net, g.gamma)
check("points to the upper band edge", hi - S, (MES_MULT - net) / g.gamma, 1e-9)
check("band width (pts per MES)", MES_MULT / g.gamma, 26.7, 0.5)
check("inside the band -> no trade", hedge_order(4.9), 0, 0)
check("outside the band -> sell 1", hedge_order(5.1), -1, 0)
check("realized vol of a zigzag (sample sd)", realized_vol([100, 101, 100, 101, 100]), 0.1824, 0.001)

# 3 replay real days of minute bars through the band (SPY x 10 as the index level, that minute's VIX as implied vol)
src = HERE.parent / "out" / "scalp_data.json"
if src.exists():
    days = json.loads(src.read_text(encoding="utf-8"))["days"]
else:
    import random
    rnd = random.Random(7)
    days = {}
    for n in range(3):
        px, step = [758.0], 0.15 / math.sqrt(252 * 390)
        for _ in range(389):
            px.append(px[-1] * math.exp(rnd.gauss(0, step)))
        days[f"simulated day {n + 1}"] = {"c": px, "vix": [15.0] * 390}
for date, day in days.items():
    px = [10 * c for c in day["c"]]
    s0, k = px[0], round(px[0] / 5) * 5
    iv0 = day["vix"][0] / 100
    g0 = straddle(s0, k, T, iv0, R, Q)
    mes = first_hedge(g0.delta)
    hedges, cash = 1, -mes * MES_MULT * s0
    for i, s in enumerate(px[1:], 1):
        if i >= len(px) - 5:                       # 15:55: stop hedging
            break
        q_ = hedge_order(net_delta(straddle(s, k, T - i / (390 * 252), iv0, R, Q).delta, mes))
        if q_:
            mes += q_
            cash -= q_ * MES_MULT * s
            hedges += 1
    s1 = px[len(px) - 6]
    hedge_pnl = cash + mes * MES_MULT * s1
    opt_pnl = (straddle(s1, k, T - 1 / 252, iv0, R, Q).price - g0.price) * 100     # same IV: gamma vs theta only
    rng = 100 * (max(px) - min(px)) / s0
    print(f"replay {date}: range {rng:.2f}%, {hedges:2d} hedges, straddle {opt_pnl:+7,.0f}, hedges {hedge_pnl:+7,.0f}, "
          f"total {opt_pnl + hedge_pnl:+7,.0f} before costs (theta {g0.theta_day:,.0f})")
    ok &= hedges >= 1 and math.isfinite(hedge_pnl)
print("ALL OK" if ok else "SOME CHECKS FAILED")
