const test = require("node:test");
const assert = require("node:assert");
const { sma, ema, rsi, bollinger, macd, vwap, crossovers } = require("../indicators.js");

const rising = Array.from({ length: 60 }, (_, i) => 100 + i);

test("averages wait for a full period", () => {
  assert.deepStrictEqual(sma([1, 2, 3, 4], 3), [null, null, 2, 3]);
  assert.deepStrictEqual(ema([2, 2, 2, 2], 3), [null, null, 2, 2]);
});

test("RSI of a steady rise is 100", () => {
  assert.strictEqual(rsi(rising, 14).at(-1), 100);
});

test("Bollinger bands close up on flat prices", () => {
  const bands = bollinger(Array(25).fill(5), 20, 2);
  assert.strictEqual(bands.upper.at(-1), 5);
  assert.strictEqual(bands.lower.at(-1), 5);
  assert.strictEqual(bands.upper[18], null);
});

test("MACD signal starts 9 candles after the line", () => {
  const { line, signal, histogram } = macd(rising);
  assert.strictEqual(line.findIndex((v) => v !== null), 25);
  assert.strictEqual(signal.findIndex((v) => v !== null), 33);
  assert.strictEqual(histogram.length, rising.length);
  assert.ok(line.at(-1) > 0);
  assert.ok(macd([1, 2, 3]).signal.every((v) => v === null));
});

test("VWAP restarts each India day", () => {
  const morning = 1704080700; // 1 January 2024, 09:15 India time
  const values = vwap([
    [morning, 0, 12, 9, 9, 100],
    [morning + 60, 0, 22, 19, 19, 100],
    [morning + 86400, 0, 33, 27, 30, 50],
  ]);
  assert.deepStrictEqual(values, [10, 15, 30]);
});

test("crossovers are marked once and ties do not count", () => {
  assert.deepStrictEqual(crossovers([null, 1, 2, 3, 3, 1], [1, 2, 2, 2, 2, 2]), [0, 0, 0, 1, 0, -1]);
});
