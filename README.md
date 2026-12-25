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

## Tests

    python -m unittest discover -s tests -t .
    node --test tests/test_indicators.js
