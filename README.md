# FYERS Market Dashboard

A local FYERS login and market dashboard. It only reads data and never places orders.

## Setup

1. `python -m venv .venv`, then `.venv\Scripts\activate`
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill in your FYERS app ID and secret.
   Set `FYERS_REDIRECT_URI=http://localhost:5000/` and register the same address in your FYERS app.
4. To use the EMA options backtest and strategy control page, also run
   `pip install -r backtest\requirements.txt`.
5. Run `.venv\Scripts\python.exe -m algo_bot` to open the unified FYERS
   dashboard. `.venv\Scripts\python.exe fyers_login.py` starts the same app.

The login app keeps the access token in memory and saves a local, ignored
`fyers_session.json` so the backtest can reuse today's login. Treat that file as
private. FYERS tokens expire; log in again when the app asks.

## Dashboard

- NSE and BSE lists, index strip and live prices
- Candles from 1 minute to 1 month, kept in `market_cache.db`
- SMA 20, EMA 50, EMA 9/21 crossovers, Bollinger bands, VWAP, RSI 14 and MACD
- Scanner: breakouts, averages, trend, RSI, MACD, Bollinger, volume and movers, with CSV download
- Keys on the chart: left/right to move, +/- to zoom

## Local dashboard

Run `.venv\Scripts\python.exe -m algo_bot` from the project folder. The login
page, market dashboard, ORB dashboard, and EMA backtest controls run on port
5000: `/`, `/market`, and `/dashboard`. Register only
`http://localhost:5000/` as the redirect URI in your FYERS app. ORB starts in
**paper** mode every time.

**Two strategies**

Choose the strategy with the buttons at the top of `/dashboard`: opening range breakout
(ORB) or EMA 9/21 crossover. One runs at a time, the choice is remembered, and it cannot
change while a trade is open.

**EMA 9/21 rules** (the same signals as `backtest/strategy.md`)

1. 5-minute Nifty candles; signals count only on a finished candle.
2. EMA 9 crossing above EMA 21 buys the at-the-money Call, crossing below buys the Put.
3. The close must be on the right side of EMA 50. If not, the signal waits until it is,
   or until the opposite crossover or the end of the entry window cancels it.
4. Entries from 10:00 to 14:30, at most 3 a day.
5. Stop 30% below the option price paid. At +30% it moves to the price paid; from +35% it
   trails 10% of the price paid below the highest price.
6. The opposite crossover also exits, unless the stop is already trailing.
7. Everything is closed at 15:10.
8. Lots are cut, or the trade skipped, when the stop would cost more than what is left of
   the daily loss limit. This differs from the backtest, which risks up to ₹10,000 a trade.

Option prices are checked every 2 seconds, so a fast touch between checks can be missed.
The signal check on the dashboard replays past index candles without option prices or stops.

**ORB rules**

1. 1-minute candles of the Nifty 50 index.
2. Opening range: 9:15 to 9:45.
3. Buy line = high + 40% of the range. Sell line = low - 40% of the range.
4. A candle must close beyond a line; entry is at the next candle's open.
5. Stop = other side of the range, fixed. Target = 3 x the index risk (fixed 1:3).
6. One trade a day, none from 3:00 PM.
7. Exit at stop, target or 3:15 PM.
8. 1.5 points cost per trade.

Buy signals buy the at-the-money Call, sell signals the Put.

**How it behaves**

- If it starts after the day's breakout, or sees it more than 20 seconds late, it does not trade.
- If one candle touches both stop and target, the stop is assumed to come first.
- The open trade is saved in `algo_bot/data/`, so a restart carries on with it.
  Paper mode is restored on restart, but an open live trade is still exited with real orders.
- Exits happen only while the app is running and logged in. Keep the computer awake.
- Stops are watched by the bot; no stop order rests at the exchange.

**Auto-tune**

The dashboard button tests 288 setting combinations on the past year of index candles.
The best one is picked on the older 70% of days and checked on the newest 30%. It is
recommended only if it still makes money there and beats your settings. You approve it
before anything changes. It measures index points, not option profit, and assumes
every order fills at the level.

**Request limit**

The FYERS Standard plan allows 50 requests a minute. The bot checks prices every 2 seconds
and holds price requests at 38 a minute, keeping room for orders. Anything else using the
same FYERS app counts towards the same limit.

**Optional settings in `.env`**

- `ALGO_BOT_PAPER_ONLY=1` refuses live mode outright.
- `ALGO_BOT_NO_BROWSER=1` stops a browser tab opening at every start.

**Before going live**

- FYERS accepts API orders only from a static IP registered for your app.
- Market orders become price-protected orders and can stay unfilled.
- Paper trade for several days and compare with your chart.

## EMA 9/21 options backtest

The EMA controls are on `http://localhost:5000/dashboard` beside the ORB
dashboard. The run button needs today's FYERS login and packages from
`backtest\requirements.txt`. Progress, pause/error details, and completed
results appear there. The historical run uses FYERS expired F&O history, so it
can take time and can fail if the account does not have access to that data.
FYERS Standard allows 10 expired intraday F&O requests per day. If that limit is
reached, the app marks the run as paused. Rerun after the quota resets; it reuses
saved responses and continues with the remaining contracts. A higher quota is
needed to finish in one day.
Use **Reset backtest** on the dashboard to clear the previous run status,
log, and reports. It keeps the downloaded FYERS data and does not reset FYERS's
daily request allowance.

The market dashboard provides NSE/BSE stock lists, charts, indicators, and a
scanner. The strategy dashboard also shows ORB range, entry, stop, target, and
ATM strike. This backtest only looks at past data; the EMA 9/21 strategy at the top of the
dashboard is what trades.

## Tests

    python -m unittest discover -s tests -t .
    python -m unittest discover -s backtest -t backtest
    node --test tests/test_indicators.js
