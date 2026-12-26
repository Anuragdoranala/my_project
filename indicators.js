// Chart indicators. Each returns one value per candle, or null until it has enough data.

function sma(values, period) {
  let sum = 0;
  return values.map((value, i) => {
    sum += value - (i >= period ? values[i - period] : 0);
    return i >= period - 1 ? sum / period : null;
  });
}

function ema(values, period) {
  let average = null;
  return values.map((value, i) => {
    if (i === period - 1) average = values.slice(0, period).reduce((a, b) => a + b) / period;
    else if (i >= period) average += (value - average) * (2 / (period + 1));
    return average;
  });
}

function rsi(values, period) {
  let gain = 0;
  let loss = 0;
  return values.map((value, i) => {
    if (i === 0) return null;
    const change = value - values[i - 1];
    const weight = Math.min(i, period);
    gain += (Math.max(change, 0) - gain) / weight;
    loss += (Math.max(-change, 0) - loss) / weight;
    if (i < period) return null;
    return loss ? 100 - 100 / (1 + gain / loss) : gain ? 100 : 50;
  });
}

function bollinger(values, period, width) {
  const middle = sma(values, period);
  const band = (side) => middle.map((average, i) => {
    if (average === null) return null;
    let squares = 0;
    for (let j = i - period + 1; j <= i; j++) squares += (values[j] - average) ** 2;
    return average + side * width * Math.sqrt(squares / period);
  });
  return { middle, upper: band(1), lower: band(-1) };
}

function macd(values) {
  const fast = ema(values, 12);
  const slow = ema(values, 26);
  const line = values.map((_, i) => (slow[i] === null ? null : fast[i] - slow[i]));
  // The signal is an EMA of the line, starting where the line starts.
  const start = line.findIndex((value) => value !== null);
  const signal = start < 0
    ? line
    : line.slice(0, start).concat(ema(line.slice(start), 9));
  const histogram = line.map((value, i) => (signal[i] === null ? null : value - signal[i]));
  return { line, signal, histogram };
}

// Volume-weighted average price of [time, open, high, low, close, volume] candles,
// restarting at each new day in India time.
function vwap(candles) {
  let day = null;
  let traded = 0;
  let volume = 0;
  return candles.map(([time, , high, low, close, size]) => {
    const today = Math.floor((time + 19800) / 86400);
    if (today !== day) {
      day = today;
      traded = 0;
      volume = 0;
    }
    traded += ((high + low + close) / 3) * size;
    volume += size;
    return volume ? traded / volume : null;
  });
}

// Lets the tests load this file with Node; browsers skip it.
// 1 where `fast` crossed above `slow`, -1 where it crossed below, 0 elsewhere.
function crossovers(fast, slow) {
  let side = 0;
  return fast.map((value, i) => {
    if (value === null || slow[i] === null) return 0;
    const now = Math.sign(value - slow[i]);
    const crossed = now && side && now !== side ? now : 0;
    side = now || side;
    return crossed;
  });
}

if (typeof module !== "undefined") {
  module.exports = { sma, ema, rsi, bollinger, macd, vwap, crossovers };
}
