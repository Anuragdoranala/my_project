# FYERS Market Dashboard

A local FYERS login and market dashboard. It only reads data and never places orders.

## Setup

1. `python -m venv .venv`, then `.venv\Scripts\activate`
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill in your FYERS app ID and secret.
   Set `FYERS_REDIRECT_URI=http://localhost:5000/` and register the same address in your FYERS app.
4. `python fyers_login.py`

The access token stays in memory only, so log in again after a restart or when it expires.

## Dashboard

- NSE and BSE lists, index strip and live prices
- Candles from 1 minute to 1 month, kept in `market_cache.db`
- SMA 20, EMA 50, Bollinger bands, VWAP, RSI 14 and MACD
- Scanner: breakouts, averages, trend, RSI, MACD, Bollinger, volume and movers, with CSV download
- Keys on the chart: left/right to move, +/- to zoom

## algo_bot: Nifty opening range breakout

    python -m algo_bot

Uses the same `.env` and login, on the same port, so stop the dashboard first.

**Another port**

Both apps use the port in `FYERS_REDIRECT_URI` (5000 if unset). To use 5001, set
`FYERS_REDIRECT_URI=http://localhost:5001/` in `.env` and register exactly that address
in your FYERS app.
It starts in **paper** mode every time.

**Rules**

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

**Before going live**

- FYERS accepts API orders only from a static IP registered for your app.
- Market orders become price-protected orders and can stay unfilled.
- Paper trade for several days and compare with your chart.

## Tests

    python -m unittest discover -s tests -t .
    node --test tests/test_indicators.js
