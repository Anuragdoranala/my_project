# NIFTY 50 EMA 9/21 Crossover Options Strategy: Specification

Source of truth for the backtester. Evaluate the rules exactly as written.

## Instrument and data

- Underlying: NIFTY 50 spot index.
- Signal timeframe: 5-minute spot candles.
- Trade instrument: NIFTY current-week weekly options.
- Direction: BUY only. Long CALL or long PUT, never both at once.
- Stop-loss and trailing stop: monitored on 1-minute option data.
- Lot size: 65.

## Indicators

- EMA 9, EMA 21, EMA 50 on the 5-minute spot close.
- One continuous series across all days. Never reset at the open.
- Standard EMA: alpha = 2 / (n + 1). No re-centring.
- Warm-up: about 30 trading days before the window (Jan-Feb 2026).
- Trades are taken only inside the backtest window.

## Signal

- Trigger is confirmed only on a candle close, never intrabar.
- Bullish crossover: EMA 9 crosses above EMA 21.
- Bearish crossover: EMA 9 crosses below EMA 21.
- Filter: a bullish trigger needs close > EMA 50. A bearish trigger needs close < EMA 50.
- If a trigger fires on the wrong side of EMA 50, the signal is PENDING.
- A PENDING signal confirms on the first later 5-minute close on the correct side of EMA 50.
- A PENDING signal is CANCELLED if the opposite 9/21 crossover fires before it confirms.
- A PENDING signal EXPIRES (dead for the day) if not confirmed by the 2:30 PM close.

## Entry

- Entry is allowed only when the confirming candle's close time is between 10:00 AM and 2:30 PM inclusive.
- A signal that confirms outside that window is discarded. It is not carried forward. A fresh crossover is required.
- Maximum 3 executed entries per day.
- A signal skipped by the sizing rule does not count toward the 3.
- ATM strike = spot close at confirmation, rounded to the nearest 50. A value of exactly 0.5 rounds up.
- The strike is frozen for the life of the trade.
- Entry fill: OPEN of the 1-minute option bar whose timestamp equals the confirming candle's close time.
- If that bar is missing, use the OPEN of the next available 1-minute bar within 5 minutes.

## Exits

Checked on every 1-minute option bar from entry through 3:10 PM, in this order.

- High-water mark (HWM): the maximum 1-minute bar HIGH since entry, including the entry bar.
- Initial stop: exit when the bar LOW <= 0.70 x entry fill.
  - If the bar OPENS at or below the level (gap), fill at the bar open.
  - Otherwise fill at the 0.70 x entry fill level.
- Breakeven: once HWM >= 1.30 x entry fill, the stop moves up to the entry fill.
  - It fills when the bar LOW touches the stop, under the same gap rule.
- Trailing stop: once HWM >= 1.35 x entry fill, the stop = HWM - 0.10 x entry fill.
  - The stop ratchets up only, with no upper cap.
  - It fills when a later bar's LOW touches the level, at the level (or the bar open if the bar gapped below it).
  - It never fills at the bar high.
- Reverse-crossover exit: a confirmed opposite 9/21 crossover on a 5-minute close exits the position.
  - Only while the trailing stop is not active (HWM < 1.35 x entry fill).
  - Once trailing is active, reverse crossovers are ignored.
  - Fill at the OPEN of the 1-minute option bar at that 5-minute close timestamp.
- A reverse crossover that closes a position is also evaluated as a fresh entry for the opposite side, under the same filter, entry-window and 3-per-day rules.
- Hard square-off at 3:10 PM: fill at the OPEN of the 3:10 PM 1-minute option bar.
  - If that bar is a frozen or padded feed bar, use the last real bar at or before 3:10 PM.
- Within one 1-minute bar, a stop or trailing breach takes priority over a reverse crossover on the same timestamp.

## Position sizing

- Capital base: Rs 1,00,000 fixed. Context only, never compounded.
- Maximum loss per trade: Rs 10,000.
- lots = min(10, floor(10000 / (0.30 x entry_premium x 65)))
- entry_premium = quoted (pre-slippage) OPEN of the entry 1-minute bar.
- If lots < 1, skip the signal entirely. It consumes no daily slot.

## Costs and slippage

- Slippage: 0.5% adverse per leg.
  - Entry fills at quoted x 1.005.
  - Every exit (stop, trailing, reverse, square-off) fills at its reference price x 0.995.
- Statutory charges per round trip:
  - Brokerage: Rs 20 per order, Rs 40 per round trip.
  - STT: 0.10% of sell-side premium value (premium x quantity).
  - Exchange transaction charge: 0.03503% of (buy premium value + sell premium value).
  - SEBI turnover fee: 0.0001% of (buy premium value + sell premium value).
  - Stamp duty: 0.003% of buy-side premium value.
  - GST: 18% of (brokerage + exchange transaction charge + SEBI fee).
- Net P&L = (exit fill - entry fill) x lots x 65 - total statutory charges.
- Return = net P&L / 1,00,000. Not compounded.

## Backtest window

- 2026-03-01 to 2026-08-31, inclusive.

## Reports

1. Headline:
   - trades
   - win rate
   - gross P&L (before slippage and charges)
   - total slippage cost
   - total statutory charges
   - net P&L
   - return % on Rs 1 lakh
   - profit factor
   - expectancy per trade
   - average win
   - average loss
   - max drawdown (Rs and % of Rs 1 lakh)
   - worst losing streak
   - largest win
   - largest loss
2. Exit-reason breakdown, for initial-stop, breakeven-stop, trailing-stop, reverse-crossover and 3:10 square-off:
   - count
   - average net P&L
   - total net P&L
3. Signal noise:
   - raw crossover count
   - cancelled before confirmation
   - expired unconfirmed by 2:30 PM
   - confirmed inside the entry window
   - confirmed outside the entry window
4. Monthly breakdown, for each of the 6 months:
   - trades
   - win rate
   - net P&L
5. Charts saved as PNG:
   - cumulative net equity curve
   - drawdown curve
   - monthly net P&L bars
   - hero summary image (equity curve with return, max drawdown and win rate)
6. Trade log CSV, one row per trade:
   - entry time, exit time, direction, strike
   - entry premium, exit premium
   - lots, points, net P&L
   - exit reason
   - peak favourable % reached

## Deliberately excluded

- No optimisation or parameter sweeps of any kind.

## Conventions for gaps

Where the rules above leave a choice open, the backtester uses the following and reports them.

- Crossovers are detected as the sign change of (EMA 9 - EMA 21) between consecutive 5-minute closes. Ties count as no change.
- The EMA series is continuous across days. The first candle of a day is compared with the last candle of the prior day.
- Exit and entry checks on a 1-minute bar use the bar's own open, high and low. The stop and trailing levels come from the HWM before that bar. The bar's high then updates the HWM for later bars. This avoids using a bar's high before its low is known.
- The entry bar is included in stop and trailing monitoring from its open.
- The reverse-crossover trailing check uses the trailing state at the bar open, before that bar's high is applied.
- If a crossover occurs while a position is open and reverse exit does not apply, the crossover is ignored. No pending signal is created. No second position is opened.
- A crossover after 2:30 PM is not a pending signal. If it confirms on the right side it is discarded as outside the window.
- At 3:10 PM, the square-off takes priority over a reverse crossover on the same bar.
- The 3:10 PM square-off and a stop on the same bar: the stop is checked first.
- A crossover that is opposite to a pending signal and lands on the same candle as that pending signal's confirmation cancels the pending signal. The new trigger is then evaluated on the same candle.
- If an entry bar is missing and no bar exists within 5 minutes, the signal is skipped and counted as a data skip. No slot is consumed.
- Frozen-bar rule: a bar where open = high = low = close, equals the previous close, and has the same volume as the previous bar, is dropped. It is treated as missing.
- Monthly breakdown is by exit month. Trade log times are IST.
- Gross P&L = (reference exit - quoted entry) x quantity. Slippage cost = (fill entry - quoted entry) x quantity + (reference exit - fill exit) x quantity.
