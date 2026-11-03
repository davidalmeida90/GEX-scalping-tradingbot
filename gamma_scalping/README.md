# Gamma scalping bot for Interactive Brokers

Buys an at the money SPX straddle (1 put + 1 call, same strike, same expiry) and keeps its delta close to zero by trading Micro E-mini S&P 500 futures (MES) inside a band. Every time the index moves far enough for delta to reach plus or minus 1 MES, it trades 1 MES back toward zero: it sells after a rally and buys after a selloff, so each round trip locks in a small profit that has to pay the option's time decay. Paper accounts only.

[![Gamma Scalping Trading Bot in Python: Live on Interactive Brokers](../docs/gamma_video.jpg)](https://www.youtube.com/watch?v=1nN3H9Rl820)

**[Gamma Scalping Trading Bot in Python: Live on Interactive Brokers](https://www.youtube.com/watch?v=1nN3H9Rl820)** (15 min, subtitles in English, Portuguese and Spanish). It explains the straddle, gamma, theta and the hedge band, then runs this engine on a paper account for an afternoon and takes the P&L apart.

> [!WARNING]
> **A study of the mechanics, not a proven strategy.** It has only run on an Interactive Brokers paper account, where fills are simulated, and has never traded real money. Research on buying these straddles is not encouraging: Coval and Shumway (2001) find at the money S&P 500 straddles lose about 3% a week on average, because implied volatility usually sits above the volatility that actually happens. Options can lose their entire value. Research and education only, not investment advice.

## How it trades

| Step | What the bot does |
|---|---|
| 1. Market | SPX level, VIX, the straddle's implied vol, realized vol over the last 20 days |
| 2. Filter | Goyal and Saretto (2009): buy only when realized vol is at or above implied. `--demo` trades anyway, for a demonstration |
| 3. Straddle | the expiry nearest a month out (a Friday or month end, the most traded), the strike at the money |
| 4. First hedge | a straddle starts slightly long delta (the call is a bit above 0.5), so it sells MES until net delta is inside the band |
| 5. Band | trade 1 MES each time net delta reaches plus or minus 1 MES. With gamma about 0.25 that is about 20 S&P points |
| 6. Close | flat before 15:55 New York, or after `--minutes` |

Delta is counted in MES: 1 MES is $5 a point, so 5 SPX deltas. A straddle's gamma of 0.25 means its delta changes by 0.25 for every point the index moves, so 20 points move delta by 5 SPX deltas, one MES. Whalley and Wilmott (1997) give the band that balances hedging cost against hedging error; for this straddle it lands at about 1 contract.

The breakeven: with implied vol at 15%, the options price a move of about 72 S&P points a day (0.94%). Gamma scalping wins when the index moves more than that, as in the days after Liberation Day in April 2025, and loses to time decay when it moves less (Carr and Madan, 1998).

## The run in the video (2 Nov 2026, paper account)

| | |
|---|---|
| Straddle | SPXW 7,615, 30 Nov expiry (28 days), call 136.60 + put 117.00 = 253.6 points ($25,360) |
| Hedges | sold 1 MES at 7,647.00 (first hedge), bought 1 at 7,623.25 (14:00), bought 1 at 7,602.75 (14:21) |
| Result | +$900 in about 2.5 hours: call minus $1,570, put +$2,340, futures +$139, costs minus $9 |
| Where it came from | implied vol rose from 15.0% to 15.6% as the S&P fell (+$1,010). The scalping itself lost about $110: realized vol was 10.9% against 15% implied |

One afternoon proves nothing about the strategy. It shows how the mechanics work with real fills.

## Files

| File | What it does |
|---|---|
| `gamma_engine.py` | the engine and the terminal desk: market, filter, straddle, fills, the hedge band, the live log |
| `gamma_core.py` | Black and Scholes straddle greeks, implied vol, the band rule, breakeven, realized vol |
| `test_offline.py` | checks the math and replays days through the band, no broker needed |

It reuses `ib_engine.py` from the repository root (connection, contracts, orders, the terminal look).

## Run

Setup as in the [main README](../README.md): TWS or IB Gateway on a **paper** account with the API enabled, then `pip install -r requirements.txt` from the repository root.

```
python test_offline.py                          # the math and three replayed days, no TWS
python gamma_engine.py --check                  # market, filter and the straddle it would buy; no orders
python gamma_engine.py                          # dry run: a whole session with simulated fills
python gamma_engine.py --paper                  # orders on the paper account
python gamma_engine.py --paper --demo           # trade even when the filter says no
python gamma_engine.py --paper --minutes 30     # go flat after 30 minutes
python gamma_engine.py --paper --resume         # reattach to the session in out/gamma_session.json
```

Options: `--expiry YYYYMMDD`, `--band 1.0` (half width in MES), `--qty 1`, `--poll 3` (seconds between checks).

Every trade is appended to `out/gamma_trades.csv`.

## Data and known limits

- **No API market data on a paper account without subscriptions.** Index, CME and OPRA ticks come back "not subscribed", so the SPX level comes from Yahoo (`^GSPC`, about 10 seconds fresh), the straddle's implied vol from the Yahoo `^SPX` option chain, and realized vol from IB's daily SPX closes. Orders and fills are IB's.
- **Closing the options.** On a paper account without market data, TWS can hold API option orders in PreSubmitted (no market data, price outside its reference band). The entry went through; the exit did not. In the video the straddle was closed by hand in TWS (Portfolio, Close, then Override and Transmit). A version with market data subscriptions avoids this.
- **TWS's own SPX quote is delayed** (about 15 to 20 points behind on the run day); the engine's Yahoo level was the right one.

## Papers

- Coval and Shumway (2001), *Expected Option Returns*, Journal of Finance
- Carr and Madan (1998), *Towards a Theory of Volatility Trading*
- Whalley and Wilmott (1997), *An Asymptotic Analysis of an Optimal Hedging Model for Option Pricing with Transaction Costs*, Mathematical Finance
- Goyal and Saretto (2009), *Cross-section of Option Returns and Volatility*, Journal of Financial Economics

## Disclaimer

Research and education only, not investment advice. Tested on paper, never with real money. Options and futures carry substantial risk.
