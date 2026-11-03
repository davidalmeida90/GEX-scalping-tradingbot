"""Gamma scalping on the IBKR paper account: buy an SPX at the money straddle, hedge its delta with MES inside a
band of +/-1 MES, go flat at 15:55 New York. The numbers follow the video script (gamma_core.py).

    python gamma_engine.py --check                 account, market, filter and the straddle it would buy; no orders
    python gamma_engine.py                         dry run: the whole session with simulated fills
    python gamma_engine.py --paper                 orders on the paper account (port 7497/4002 only)
    python gamma_engine.py --paper --demo          trade even when the Goyal-Saretto filter says no (said on screen)
    python gamma_engine.py --paper --minutes 30    go flat after 30 minutes instead of 15:55
    python gamma_engine.py --paper --resume        reattach to the open session in out/gamma_session.json

Data: this account has no API market data subscription (index, CME and OPRA ticks come back "not subscribed"),
so the SPX level comes from Yahoo (^GSPC, real time, refreshed about every 10 s), implied vol before the trade from
the VIX (Yahoo, about 15 min late), realized vol from IB's daily SPX closes, and the straddle's own implied vol
from its fill. Orders and fills are IB's. Marks in the terminal are the model at the fill's implied vol; TWS shows
IB's marks.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import yfinance as yf
from ib_async import Index, Option
from rich.panel import Panel
from rich.text import Text

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))            # ib_engine.py sits at the repo root
from gamma_core import (MES_MULT, SPX_MULT, TRADING_DAYS, breakeven_move, first_hedge, hedge_order,  # noqa: E402
                        implied_vol, net_delta, next_levels, realized_vol, straddle)
from ib_engine import (BLUE, DIM, GOLD, MADRID, RED, account_info, con, connect, event, mask, money,  # noqa: E402
                       now_et, pick_contract, place, row, say, section)

OUT = HERE.parent / "out"
LOG = OUT / "gamma_trades.csv"
SESSION = OUT / "gamma_session.json"
HOLIDAYS = ["2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15"]
TARGET_DAYS = 21
FLAT_AT = (15, 55)
DIV_YIELD = 0.012
MARK_EVERY = 60                      # seconds between permanent mark lines
STALE_AFTER = 90                     # seconds without a new SPX print: hold, do not hedge
logging.getLogger("yfinance").setLevel(logging.CRITICAL)


# ---------------------------------------------------------------- data
class Spx:
    """SPX from Yahoo (^GSPC): the API has no index data on this account."""

    def __init__(self) -> None:
        self.t = yf.Ticker("^GSPC")
        self.px, self.at, self.minutes = float("nan"), None, []

    def poll(self) -> float:
        try:
            h = self.t.history(period="1d", interval="1m")
            md = self.t.history_metadata
            self.px = float(md.get("regularMarketPrice") or h.iloc[-1]["Close"])
            self.at = datetime.fromtimestamp(md["regularMarketTime"], now_et().tzinfo)
            self.minutes = [float(c) for c in h["Close"].tolist()]
        except Exception:                                           # noqa: BLE001
            pass                                                    # keep the last print; age() says how old
        return self.px

    def age(self) -> float:
        return (now_et() - self.at).total_seconds() if self.at else 1e9


def yahoo_last(sym: str) -> tuple[float, datetime | None]:
    try:
        h = yf.Ticker(sym).history(period="5d", interval="1m")
        return float(h.iloc[-1]["Close"]), h.index[-1].tz_convert("America/New_York").to_pydatetime()
    except Exception:                                               # noqa: BLE001
        return float("nan"), None


def straddle_mid(exp: date, k: float) -> tuple[float, float, float]:
    """Mid of the call and the put on Yahoo's SPXW chain (about 15 min late): straddle, call, put. nan if missing."""
    try:
        ch = yf.Ticker("^SPX").option_chain(exp.isoformat())
        mids = []
        for df in (ch.calls, ch.puts):
            q = df[df.strike == k].iloc[0]
            mids.append((float(q.bid) + float(q.ask)) / 2 if q.bid > 0 and q.ask > 0 else float(q.lastPrice))
        return mids[0] + mids[1], mids[0], mids[1]
    except Exception:                                               # noqa: BLE001
        return float("nan"), float("nan"), float("nan")


def realized_20d(ib, spx_index) -> float:
    bars = ib.reqHistoricalData(spx_index, "", "60 D", "1 day", "TRADES", useRTH=True, formatDate=1)
    today = now_et().date()
    closes = [b.close for b in bars if b.date < today]
    return realized_vol(closes[-21:])


def sessions_left(exp: date, now: datetime) -> float:
    """Trading days to the 16:00 New York settlement on `exp`, counting what is left of today's session."""
    today = now.date()
    n = int(np.busday_count(today, exp, holidays=HOLIDAYS))
    if not np.is_busday(today, holidays=HOLIDAYS):
        return n + 1.0
    close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    f = min(1.0, max(0.0, (close - now).total_seconds() / (6.5 * 3600)))
    return (n - 1) + f + 1


def expiry_kind(e: date) -> str:
    """Fridays and month ends carry most of the SPXW volume; the days in between trade far less."""
    nxt = np.busday_offset(np.datetime64(e), 1, roll="forward", holidays=HOLIDAYS).astype(object)
    if nxt.month != e.month:
        return "month end"
    return "Friday" if e.weekday() == 4 else ""


def pick_straddle(ib, spx_index, s: float, expiry: str | None = None):
    chains = ib.reqSecDefOptParams("SPX", "", "IND", spx_index.conId)
    ch = next(c for c in chains if c.tradingClass == "SPXW" and c.exchange == "SMART")
    now = now_et()
    exps = [date(int(e[:4]), int(e[4:6]), int(e[6:])) for e in ch.expirations]
    later = [e for e in exps if e > now.date()]
    if expiry:
        exp = date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]))
        if exp not in later:
            raise SystemExit(f"no SPXW expiry on {exp}")
    else:
        pool = [e for e in later if expiry_kind(e)] or later
        exp = min(pool, key=lambda e: abs(sessions_left(e, now) - TARGET_DAYS))
    k = min(ch.strikes, key=lambda x: abs(x - s))
    legs = [Option("SPX", exp.strftime("%Y%m%d"), k, r, "SMART", tradingClass="SPXW", currency="USD")
            for r in ("C", "P")]
    ib.qualifyContracts(*legs)
    return exp, k, legs


# ---------------------------------------------------------------- book keeping
def log_fill(kind: str, action: str, qty: int, sym: str, price: float, spx: float, comm: float, note: str = "") -> None:
    OUT.mkdir(exist_ok=True)
    new = not LOG.exists()
    with LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_et", "kind", "action", "qty", "symbol", "price", "spx", "commission", "note"])
        w.writerow([now_et().strftime("%Y-%m-%d %H:%M:%S"), kind, action, qty, sym, f"{price:.2f}", f"{spx:.2f}",
                    f"{comm:.2f}", note])


def save(st: dict) -> None:
    OUT.mkdir(exist_ok=True)
    SESSION.write_text(json.dumps(st, indent=1, default=str), encoding="utf-8")


def pnl(st: dict, s: float, t: float) -> dict:
    """Straddle at the model (fill implied vol), hedges marked at SPX + the basis seen on the first MES fill."""
    g = straddle(s, st["k"], t, st["iv"], st["r"], DIV_YIELD, st["qty"])
    opt = (g.price * SPX_MULT * st["qty"]) - st["cost"]
    mes_px = s + st["basis"]
    hedge = st["cash"] + st["mes"] * MES_MULT * mes_px
    rent = (straddle(st["s0"], st["k"], t, st["iv"], st["r"], DIV_YIELD).price
            - straddle(st["s0"], st["k"], st["t0"], st["iv"], st["r"], DIV_YIELD).price) * SPX_MULT * st["qty"]
    total = opt + hedge - st["costs"]
    return dict(g=g, opt=opt, hedge=hedge, rent=rent, moves=opt + hedge - rent, total=total)


def fill(ib, paper: bool, contract, action: str, qty: int, sim_px: float) -> tuple[float, float]:
    if paper:
        return place(ib, contract, action, qty)
    event(f"{action} {qty} {contract.localSymbol}  simulated at {sim_px:,.2f}", BLUE if action == "BUY" else RED)
    return sim_px, 0.0


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper", action="store_true", help="place the orders on the paper account")
    ap.add_argument("--check", action="store_true", help="inputs and the straddle it would buy, then exit")
    ap.add_argument("--demo", action="store_true", help="trade even if realized vol is below implied")
    ap.add_argument("--minutes", type=float, default=None, help="go flat after this many minutes")
    ap.add_argument("--qty", type=int, default=1, help="straddles")
    ap.add_argument("--expiry", default=None, help="YYYYMMDD; default: the Friday or month end nearest a month")
    ap.add_argument("--band", type=float, default=1.0, help="half width of the hedge band, in MES")
    ap.add_argument("--poll", type=float, default=3.0, help="seconds between SPX checks")
    ap.add_argument("--resume", action="store_true", help="continue the session saved in out/gamma_session.json")
    ap.add_argument("--client-id", type=int, default=41)
    ap.add_argument("--start-delay", type=float, default=0.0)
    a = ap.parse_args()
    time.sleep(a.start_delay)

    mode = "PAPER ORDERS" if a.paper else ("CHECK, no orders" if a.check else "DRY RUN, simulated fills")
    head = Text()
    head.append("GAMMA SCALPING", style="bold")
    head.append(f"      {mode}", style=RED if a.paper else DIM)
    head.append(f"\nSPX straddle, hedged with MES\n{now_et():%a %d %b %Y}   {now_et():%H:%M:%S} New York   "
                f"{datetime.now(MADRID):%H:%M} Madrid", style=DIM)
    con.print(Panel(head, border_style=GOLD, padding=(0, 2)))
    if now_et().date().isoformat() in HOLIDAYS or not np.is_busday(now_et().date()):
        raise SystemExit("market closed today")

    # 1 account ------------------------------------------------------------
    section(1, "Account")
    ib = connect(a.client_id)
    acct, nlv = account_info(ib)
    row("Paper account", mask(acct), "", f"net liquidation ${nlv:,.0f}")
    mes_c, mes_exp = pick_contract(ib)
    held = [p for p in ib.positions() if p.contract.symbol in ("SPX", "MES") and p.position]
    row("SPX options and MES", "flat" if not held else ", ".join(f"{p.contract.localSymbol.strip()} {p.position:+.0f}"
                                                                  for p in held))
    if held and a.paper and not a.resume:
        ib.disconnect()
        raise SystemExit("refusing to start on top of open SPX/MES positions, close them or use --resume")
    spx_index = Index("SPX", "CBOE", "USD")
    ib.qualifyContracts(spx_index)
    spx = Spx()

    if a.resume:
        st = json.loads(SESSION.read_text(encoding="utf-8"))
        legs = [Option(conId=c, exchange="SMART") for c in st["legs"]]
        ib.qualifyContracts(*legs)
        exp = date.fromisoformat(st["exp"])
        say(f"resuming the session opened at {st['opened']}", GOLD)
    else:
        # 2 market --------------------------------------------------------
        section(2, "Market", "what the options price, what the index does")
        s = spx.poll()
        row("S&P 500", f"{s:,.2f}", "", f"Yahoo, real time, {spx.at:%H:%M:%S}" if spx.at else "Yahoo")
        irx, _ = yahoo_last("^IRX")
        r = irx / 100 if irx == irx and irx > 0 else 0.0397
        row("T-bill rate", f"{100 * r:.2f}%", "", f"dividend yield {100 * DIV_YIELD:.1f}%")
        vix, vix_at = yahoo_last("^VIX")
        row("VIX", f"{vix:.2f}%", "", f"{vix_at:%H:%M}, about 15 min late" if vix_at else "")
        exp, k, legs = pick_straddle(ib, spx_index, s, a.expiry)
        t = sessions_left(exp, now_et()) / TRADING_DAYS
        mid, c_mid, p_mid = straddle_mid(exp, k)
        iv0 = implied_vol(mid, s, k, t, r, DIV_YIELD) if mid == mid else vix / 100
        row("Straddle implied vol", f"{100 * iv0:.2f}%", "",
            f"SPXW {k:,.0f} {exp:%d %b}, mid of the quotes" if mid == mid else "quotes missing, VIX instead")
        rv = realized_20d(ib, spx_index)
        row("Realized vol, 20 days", f"{100 * rv:.2f}%", "", "close to close, IB daily SPX")

        # 3 filter --------------------------------------------------------
        section(3, "Filter", "Goyal and Saretto, 2009")
        ratio = rv / iv0
        row("Realized / implied", f"{ratio:.2f}", BLUE if ratio >= 1 else RED,
            "buy only when realized is at or above implied")
        if ratio >= 1:
            say("Recent moves are as big as the options price. Buy.", BLUE)
        elif a.demo:
            say("The filter says no trade today: the index moved less than the options price.", RED)
            say("Demo run for the video: buying anyway, so the costs of a bad day show.", GOLD)
        else:
            say("The filter says no trade today: the index moved less than the options price.", RED)
            if a.paper:
                ib.disconnect()
                return 0

        # 4 straddle ------------------------------------------------------
        section(4, "The straddle", "1 call + 1 put, same strike, same expiry")
        g = straddle(s, k, t, iv0, r, DIV_YIELD, a.qty)
        kind = expiry_kind(exp)
        row("Contracts", f"{a.qty} x SPXW {k:,.0f} straddle", "", f"expires {exp:%a %d %b}, {t * TRADING_DAYS:.1f} trading days")
        if kind:
            row("Why this expiry", f"{kind}", "", "more traded than the days around it")
        row("Price", f"{g.price:,.2f} pts", "", f"${g.price * SPX_MULT * a.qty:,.0f}")
        row("Delta", f"{g.delta / MES_MULT:+.2f} MES", "", f"{g.delta:+.1f} $ per point")
        row("Gamma", f"{g.gamma:.3f}", "", "delta change per point, in $ per point")
        row("Theta, the rent", f"{money(g.theta_day, 0)} a day")
        row("Breakeven move", f"{breakeven_move(g):,.0f} pts a day", "", f"{100 * breakeven_move(g) / s:.2f}%")
        row("Hedge band", f"+/-{a.band:g} MES", "", f"about {a.band * MES_MULT / g.gamma:,.0f} points of index")
        if a.check:
            ib.disconnect()
            return 0

        # 5 entry ---------------------------------------------------------
        section(5, "Entry", "buy the straddle")
        px, comm = 0.0, 0.0
        for leg in legs:
            sim = straddle(s, k, t, iv0, r, DIV_YIELD)
            sim_leg = sim.price / 2 + (1 if leg.right == "C" else -1) * (s - k) / 2
            p, c = fill(ib, a.paper, leg, "BUY", a.qty, sim_leg)
            if p != p:
                ib.disconnect()
                raise SystemExit(f"{leg.localSymbol} did not fill, check TWS before running again")
            log_fill("entry", "BUY", a.qty, leg.localSymbol, p, spx.poll(), c)
            px += p
            comm += c
        s = spx.poll()
        t = sessions_left(exp, now_et()) / TRADING_DAYS
        iv = implied_vol(px, s, k, t, r, DIV_YIELD)
        cost = px * SPX_MULT * a.qty
        row("Paid", f"{px:,.2f} pts", "", f"${cost:,.0f} plus ${comm:,.2f} commission")
        row("Implied vol of the fill", f"{100 * iv:.2f}%", "", f"quotes said {100 * iv0:.2f}%")
        st = dict(opened=now_et().strftime("%H:%M:%S"), legs=[x.conId for x in legs], exp=exp.isoformat(), k=k,
                  qty=a.qty, r=r, iv=iv, cost=cost, costs=comm, s0=s, t0=t, mes=0, cash=0.0,
                  basis=s * (math.exp((r - DIV_YIELD) * (mes_exp - now_et().date()).days / 365) - 1), basis_set=False,
                  hedges=0, paper=a.paper)
        save(st)

        # 6 first hedge -------------------------------------------------
        section(6, "First hedge", "start delta neutral")
        g = straddle(s, k, t, iv, r, DIV_YIELD, a.qty)
        n = first_hedge(g.delta)
        row("Straddle delta", f"{g.delta / MES_MULT:+.2f} MES")
        if n:
            p, c = fill(ib, a.paper, mes_c, "SELL" if n < 0 else "BUY", abs(n), s + st["basis"])
            st.update(mes=n, cash=-n * MES_MULT * p, costs=st["costs"] + c, basis=p - spx.poll(), basis_set=True,
                      hedges=1)
            log_fill("hedge", "SELL" if n < 0 else "BUY", abs(n), mes_c.localSymbol, p, spx.px, c, "first")
            save(st)
        net = net_delta(g.delta, st["mes"])
        row("Net delta now", f"{net / MES_MULT:+.2f} MES", BLUE)
        lo, hi = next_levels(s, net, g.gamma, a.band)
        row("Next hedge", f"{lo:,.0f}  or  {hi:,.0f}", GOLD, "buy 1 MES below, sell 1 above")

    # 7 the band -------------------------------------------------------------
    k, iv, r, qty = st["k"], st["iv"], st["r"], st["qty"]
    start = now_et()
    flat_at = start.replace(hour=FLAT_AT[0], minute=FLAT_AT[1], second=0, microsecond=0)
    end = min(flat_at, start + timedelta(minutes=a.minutes)) if a.minutes else flat_at
    section(7, "Hedging", f"band +/-{a.band:g} MES, flat at {end:%H:%M} New York")
    say("Delta at +1 MES: sell 1. At -1: buy 1 back. Sell high, buy low.", DIM)
    next_mark = time.time()
    try:
        with con.status("", spinner="dots") as live:
            while now_et() < end:
                s = spx.poll()
                t = sessions_left(exp, now_et()) / TRADING_DAYS
                if spx.age() > STALE_AFTER:
                    live.update(Text(f"  SPX feed {spx.age():.0f} s old, holding", style=RED))
                    ib.sleep(a.poll)
                    continue
                g = straddle(s, k, t, iv, r, DIV_YIELD, qty)
                net = net_delta(g.delta, st["mes"])
                q = hedge_order(net, a.band)
                if q:
                    live.stop()
                    side = "SELL" if q < 0 else "BUY"
                    event(f"SPX {s:,.2f}  Δ {net / MES_MULT:+.2f} MES, out of the band", GOLD)
                    p, c = fill(ib, a.paper, mes_c, side, abs(q), s + st["basis"])
                    if not st["basis_set"]:
                        st.update(basis=p - s, basis_set=True)
                    st.update(mes=st["mes"] + q, cash=st["cash"] - q * MES_MULT * p, costs=st["costs"] + c,
                              hedges=st["hedges"] + 1)
                    log_fill("hedge", side, abs(q), mes_c.localSymbol, p, s, c, f"net {net / MES_MULT:+.2f} MES")
                    save(st)
                    m = pnl(st, s, t)
                    lo, hi = next_levels(s, net_delta(g.delta, st["mes"]), g.gamma, a.band)
                    event(f"MES {st['mes']:+d}   next {lo:,.0f} / {hi:,.0f}   total {money(m['total'], 0)}", DIM)
                    live.start()
                m = pnl(st, s, t)
                lo, hi = next_levels(s, net, g.gamma, a.band)
                line = Text("  ")
                line.append(f"SPX {s:,.2f}", style="bold")
                line.append(f"  Δ {net / MES_MULT:+.2f} MES  Γ {g.gamma:.2f}  next {lo:,.0f}/{hi:,.0f}  ", style=DIM)
                line.append(money(m["total"], 0), style=BLUE if m["total"] >= 0 else RED)
                live.update(line)
                if time.time() >= next_mark:
                    next_mark = time.time() + MARK_EVERY
                    live.stop()
                    event(f"SPX {s:,.1f}  Δ {net / MES_MULT:+.2f}  Γ {g.gamma:.2f}  total {money(m['total'], 0)}",
                          BLUE if m["total"] >= 0 else RED)
                    live.start()
                ib.sleep(a.poll)
    except KeyboardInterrupt:
        event("stopped by hand, going flat", GOLD)

    # 8 flat -----------------------------------------------------------------
    section(8, "Going flat", now_et().strftime("%H:%M:%S New York"))
    s = spx.poll()
    t = sessions_left(exp, now_et()) / TRADING_DAYS
    m_model = pnl(st, s, t)
    out_px = 0.0
    for leg in legs:
        sim = straddle(s, k, t, iv, r, DIV_YIELD)
        sim_leg = sim.price / 2 + (1 if leg.right == "C" else -1) * (s - k) / 2
        p, c = fill(ib, a.paper, leg, "SELL", qty, sim_leg)
        log_fill("exit", "SELL", qty, leg.localSymbol, p, s, c)
        out_px += p
        st["costs"] += c
    if st["mes"]:
        side = "BUY" if st["mes"] < 0 else "SELL"
        p, c = fill(ib, a.paper, mes_c, side, abs(st["mes"]), s + st["basis"])
        log_fill("exit", side, abs(st["mes"]), mes_c.localSymbol, p, s, c)
        st.update(cash=st["cash"] + st["mes"] * MES_MULT * p, mes=0, costs=st["costs"] + c)
    st["closed"] = now_et().strftime("%H:%M:%S")
    save(st)

    # 9 result ---------------------------------------------------------------
    section(9, "Result", f"{st['opened']} to {st['closed']} New York")
    opt = (out_px * SPX_MULT * qty) - st["cost"]
    total = opt + st["cash"] - st["costs"]
    row("Straddle", money(opt, 0), BLUE if opt >= 0 else RED, f"bought {st['cost'] / SPX_MULT / qty:,.2f}, sold {out_px:,.2f}")
    row("Hedges", money(st["cash"], 0), BLUE if st["cash"] >= 0 else RED, f"{st['hedges']} MES trades")
    row("Commissions", money(-st["costs"], 2), RED)
    row("Total", money(total, 0), BLUE if total >= 0 else RED)
    row("Rent paid, model", money(m_model["rent"], 0), RED, "time decay at the entry level")
    row("What the moves earned", money(m_model["moves"], 0), BLUE if m_model["moves"] >= 0 else RED, "model")
    mins = spx.minutes
    if len(mins) > 30:
        rets = np.diff(np.log(np.array(mins[-390:])))
        row("Realized vol today", f"{100 * rets.std(ddof=1) * math.sqrt(390 * TRADING_DAYS):.1f}%", "",
            f"1 minute moves, against {100 * iv:.1f}% implied")
    ib.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
