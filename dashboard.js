const $ = (id) => document.getElementById(id);
const canvas = $("chart");
const context = canvas.getContext("2d");

const lists = {
  NSE: [["NIFTY50", "NIFTY 50"], ["BANKNIFTY", "NIFTY Bank"], ["NSEALL", "All NSE stocks"]],
  BSE: [["SENSEX", "SENSEX"], ["BANKEX", "BANKEX"], ["BSEALL", "All BSE stocks"]],
};

const indices = [
  ["NSE:NIFTY50-INDEX", "NIFTY 50"],
  ["NSE:NIFTYBANK-INDEX", "BANK NIFTY"],
  ["BSE:SENSEX-INDEX", "SENSEX"],
  ["BSE:BANKEX-INDEX", "BANKEX"],
  ["NSE:FINNIFTY-INDEX", "FIN NIFTY"],
  ["NSE:MIDCPNIFTY-INDEX", "MIDCAP SELECT"],
  ["NSE:NIFTYNXT50-INDEX", "NIFTY NEXT 50"],
  ["NSE:NIFTY500-INDEX", "NIFTY 500"],
  ["NSE:NIFTYIT-INDEX", "NIFTY IT"],
  ["NSE:NIFTYAUTO-INDEX", "NIFTY AUTO"],
  ["NSE:NIFTYPHARMA-INDEX", "NIFTY PHARMA"],
  ["NSE:NIFTYFMCG-INDEX", "NIFTY FMCG"],
  ["NSE:NIFTYMETAL-INDEX", "NIFTY METAL"],
  ["NSE:INDIAVIX-INDEX", "INDIA VIX"],
].map(([symbol, ticker]) => ({ symbol, ticker, name: `${ticker} index` }));

const state = {
  exchange: "NSE",
  timeframe: "D",
  stocks: [],
  selected: null,
  candles: [],
  hover: null,
  slot: 8,
  offset: 0, // candles scrolled back from the newest
  step: 8,
  drag: null,
  ltp: {},
  scanRows: [],
  scanSkipped: "", // why the last scan left stocks out
  listRequest: 0,
  chartRequest: 0,
  scanRequest: 0,
};

const number = (value) =>
  value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const percent = (value) => `${value >= 0 ? "+" : ""}${value.toFixed(2)}%`;
const tone = (value) => (value >= 0 ? "up" : "down");
// Volume in Indian units: thousand, lakh and crore.
function shortVolume(value) {
  for (const [size, unit] of [[1e7, "Cr"], [1e5, "L"], [1e3, "K"]]) {
    if (value >= size) return `${(value / size).toFixed(2)}${unit}`;
  }
  return String(value);
}

async function api(path, params) {
  const response = await fetch(`/api/${path}?${new URLSearchParams(params)}`);
  const result = await response.json();
  if (response.status === 401) {
    const link = document.createElement("a");
    link.href = "/";
    link.textContent = "Log in to FYERS";
    $("message").replaceChildren(link);
    throw new Error("login");
  }
  if (!response.ok) {
    throw new Error(result.error || "Request failed.");
  }
  return result;
}

function showError(error) {
  if (error.message !== "login") {
    $("message").textContent = error.message;
  }
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className || "";
  return node;
}

function stockRow(stock, value, detail, detailClass) {
  const item = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.classList.toggle("active", state.selected?.symbol === stock.symbol);
  button.dataset.symbol = stock.symbol;
  const left = element("span", "");
  left.append(element("strong", stock.ticker), element("span", stock.name, "name"));
  const right = element("span", "", "value");
  right.append(element("div", value), element("div", detail, detailClass));
  button.append(left, right);
  button.addEventListener("click", () => select(stock));
  item.append(button);
  return item;
}

function renderIndices(quotes) {
  const focused = document.activeElement?.closest("#indices button")?.dataset.symbol;
  $("indices").replaceChildren(
    ...indices.map((index) => {
      const quote = quotes[index.symbol];
      const button = element("button", "");
      button.type = "button";
      button.dataset.symbol = index.symbol;
      button.classList.toggle("active", state.selected?.symbol === index.symbol);
      button.append(
        element("strong", index.ticker),
        element("span", quote ? number(quote.price) : "-"),
        element("span", quote ? percent(quote.percent) : "", quote ? tone(quote.percent) : "")
      );
      button.addEventListener("click", () => select(index));
      return button;
    })
  );
  if (focused) {
    $("indices").querySelector(`[data-symbol="${CSS.escape(focused)}"]`)
      ?.focus({ preventScroll: true });
  }
}

async function refreshIndices() {
  const quotes = await api("quotes", { symbols: indices.map((i) => i.symbol).join(",") });
  remember(quotes);
  renderIndices(quotes);
  draw();
}

function renderStocks(quotes) {
  const focused = document.activeElement?.closest("#stocks button")?.dataset.symbol;
  $("stocks").replaceChildren(
    ...state.stocks.map((stock) => {
      const quote = quotes[stock.symbol];
      return quote
        ? stockRow(
            stock,
            number(quote.price),
            percent(quote.percent) + (quote.volume ? `  Vol ${shortVolume(quote.volume)}` : ""),
            tone(quote.percent)
          )
        : stockRow(stock, "-", "", "");
    })
  );
  if (focused) {
    $("stocks").querySelector(`[data-symbol="${CSS.escape(focused)}"]`)
      ?.focus({ preventScroll: true });
  }
}

function remember(quotes) {
  for (const [symbol, quote] of Object.entries(quotes)) state.ltp[symbol] = quote.price;
  updateLastCandle();
}

// Moves the newest candle with the live price, only while its interval is still open.
function updateLastCandle() {
  const candle = state.candles[state.candles.length - 1];
  const price = state.ltp[state.selected?.symbol];
  if (!candle || price === undefined) return;
  const longer = { D: 1, W: 7, M: 31 }[state.timeframe]; // length in days
  const seconds = longer ? longer * 86400 : Number(state.timeframe) * 60;
  if (Date.now() / 1000 >= candle[0] + seconds) return;
  candle[2] = Math.max(candle[2], price);
  candle[3] = Math.min(candle[3], price);
  candle[4] = price;
}

async function refreshQuotes(request) {
  const symbols = state.stocks.map((stock) => stock.symbol);
  if (!symbols.length) return;
  const quotes = await api("quotes", { symbols: symbols.join(",") });
  if (request !== state.listRequest) return;
  remember(quotes);
  renderStocks(quotes);

  const selected = state.selected?.symbol;
  if (selected && !symbols.includes(selected)) {
    remember(await api("quotes", { symbols: selected }));
  }
  draw();
  const time = new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false });
  $("updated").textContent = `Updated ${time} IST`;
}

async function loadList() {
  const request = ++state.listRequest;
  $("message").textContent = "";
  $("count").textContent = "Loading...";
  try {
    const result = await api("stocks", { list: $("list").value, search: $("search").value });
    if (request !== state.listRequest) return;
    state.stocks = result.stocks;
    $("count").textContent =
      result.total > result.stocks.length
        ? `Showing ${result.stocks.length} of ${result.total}. Search to narrow.`
        : `${result.total} stocks`;
    renderStocks({});
    clearScan();
    if (!state.selected && state.stocks.length) select(state.stocks[0]);
    await refreshQuotes(request);
  } catch (error) {
    if (request === state.listRequest) {
      $("count").textContent = "";
      showError(error);
    }
  }
}

async function loadChart(silent = false) {
  if (!state.selected) return;
  const request = ++state.chartRequest;
  if (!silent) {
    state.candles = [];
    state.hover = null;
    state.offset = 0;
    $("chart-empty").textContent = "Loading chart...";
    draw();
  }
  try {
    const result = await api("history", {
      symbol: state.selected.symbol,
      timeframe: state.timeframe,
      // A refresh only asks for the newest candles, not the whole year again.
      ...(silent && state.candles.length
        ? { since: state.candles[state.candles.length - 1][0] }
        : {}),
    });
    if (request !== state.chartRequest) return;
    if (silent) {
      if (result.candles.length) {
        const older = state.candles.filter((c) => c[0] < result.candles[0][0]);
        const added = older.length + result.candles.length - state.candles.length;
        if (state.offset) state.offset += added;
        state.candles = older.concat(result.candles);
      }
    } else {
      state.candles = result.candles;
    }
    $("chart-empty").textContent = "No candles for this period";
    draw();
  } catch (error) {
    if (request === state.chartRequest) {
      if (!silent) $("chart-empty").textContent = "Chart unavailable";
      showError(error);
    }
  }
}

function select(stock) {
  state.selected = stock;
  $("title").textContent = stock.ticker;
  $("subtitle").textContent = `${stock.name} (${stock.symbol})`;
  document.querySelectorAll(".rows button, #indices button").forEach((button) => {
    button.classList.toggle("active", button.dataset.symbol === stock.symbol);
  });
  loadChart();
}

function label(timestamp, withTime) {
  const options = { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "2-digit" };
  if (withTime) Object.assign(options, { hour: "2-digit", minute: "2-digit", hour12: false });
  return new Date(timestamp * 1000).toLocaleString("en-IN", options);
}

function clock(timestamp) {
  return new Date(timestamp * 1000).toLocaleTimeString("en-IN", {
    timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false,
  });
}

function drawLine(values, color, step, y) {
  context.strokeStyle = color;
  context.lineWidth = 1.5;
  context.beginPath();
  let started = false;
  values.forEach((value, i) => {
    if (value === null) return;
    const x = i * step + step / 2;
    if (started) context.lineTo(x, y(value));
    else context.moveTo(x, y(value));
    started = true;
  });
  context.stroke();
  context.lineWidth = 1;
}

function draw() {
  const { width, height } = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.clearRect(0, 0, width, height);

  const right = 76;
  const top = 24;
  const bottom = 38;
  const intraday = !["D", "W", "M"].includes(state.timeframe);
  const count = Math.max(20, Math.floor((width - right) / state.slot));
  state.offset = Math.max(0, Math.min(state.offset, state.candles.length - count));
  const end = state.candles.length - state.offset;
  const candles = state.candles.slice(Math.max(0, end - count), end);
  $("chart-empty").hidden = candles.length > 0;
  $("ohlc").textContent = "\u00a0";
  if (!candles.length) return;

  const step = (width - right) / candles.length;
  state.step = step;
  const ltp = state.ltp[state.selected?.symbol] ?? candles[candles.length - 1][4];
  // The live price only belongs on the scale while the newest candle is in view.
  const live = state.offset === 0;
  const extra = live ? [ltp] : [];
  const high = Math.max(...extra, ...candles.map((c) => c[2]));
  const low = Math.min(...extra, ...candles.map((c) => c[3]));
  const span = high - low || 1;
  const showRsi = $("rsi").checked;
  const showMacd = $("macd").checked;
  // RSI and MACD each take a pane under the volume bars.
  const panes = showRsi + showMacd;
  const paneHeight = panes ? height * (panes === 2 ? 0.17 : 0.24) : 0;
  const volumeBase = height - bottom - panes * paneHeight - (panes ? 8 : 0);
  const volumeHeight = height * (panes === 2 ? 0.08 : 0.12);
  const priceBottom = volumeBase - volumeHeight - 8;
  // Indicators use the full history, then are cut to the visible candles.
  const closes = state.candles.map((c) => c[4]);
  const visible = (values) => values.slice(end - candles.length, end);
  const y = (price) => top + ((high - price) / span) * (priceBottom - top);
  const maxVolume = Math.max(...candles.map((c) => c[5])) || 1;

  context.font = "11px Segoe UI, sans-serif";
  context.strokeStyle = "#232c47";
  context.fillStyle = "#9aa6bf";
  context.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const price = high - (span * i) / 4;
    context.beginPath();
    context.moveTo(0, y(price));
    context.lineTo(width - right, y(price));
    context.stroke();
    if (!live || Math.abs(y(price) - y(ltp)) > 14) {
      context.fillText(number(price), width - right + 8, y(price) + 4);
    }
  }

  context.fillText("LTP (\u20b9)", width - right + 8, 12);
  context.fillText("Time (IST)", width - right + 8, height - 4);

  candles.forEach(([time, open, peak, trough, close, volume], i) => {
    const x = i * step + step / 2;
    const color = close >= open ? "#22c7a9" : "#ff6b6b";
    const body = Math.max(1, step * 0.65);
    context.fillStyle = context.strokeStyle = color;
    context.beginPath();
    context.moveTo(x, y(peak));
    context.lineTo(x, y(trough));
    context.stroke();
    context.fillRect(x - body / 2, y(Math.max(open, close)), body,
      Math.max(1, Math.abs(y(open) - y(close))));
    const bar = (volume / maxVolume) * volumeHeight;
    context.globalAlpha = 0.45;
    context.fillRect(x - body / 2, volumeBase - bar, body, bar);
    context.globalAlpha = 1;
  });

  // Averages can leave the price range, so keep them inside the price area.
  context.save();
  context.beginPath();
  context.rect(0, top, width - right, priceBottom - top);
  context.clip();
  if ($("sma").checked) drawLine(visible(sma(closes, 20)), "#ffc857", step, y);
  if ($("ema").checked) drawLine(visible(ema(closes, 50)), "#6ea8ff", step, y);
  if ($("ema921").checked) {
    const fast = ema(closes, 9);
    const slow = ema(closes, 21);
    drawLine(visible(fast), "#ff9f43", step, y);
    drawLine(visible(slow), "#4dd0e1", step, y);
    const marks = visible(crossovers(fast, slow));
    marks.forEach((mark, i) => {
      if (!mark) return;
      const x = i * step + step / 2;
      const tip = mark > 0 ? y(candles[i][3]) + 5 : y(candles[i][2]) - 5;
      context.fillStyle = mark > 0 ? "#22c7a9" : "#ff6b6b";
      context.beginPath();
      context.moveTo(x, tip);
      context.lineTo(x - 5, tip + mark * 9);
      context.lineTo(x + 5, tip + mark * 9);
      context.fill();
    });
  }
  if ($("bb").checked) {
    const bands = bollinger(closes, 20, 2);
    drawLine(visible(bands.upper), "#8b93b8", step, y);
    drawLine(visible(bands.lower), "#8b93b8", step, y);
  }
  // VWAP restarts every day, so it means nothing on daily or longer candles.
  if (intraday && $("vwap").checked) drawLine(visible(vwap(state.candles)), "#f78fb3", step, y);
  context.restore();

  const strength = visible(rsi(closes, 14));
  if (showRsi) {
    const rsiTop = height - bottom - panes * paneHeight;
    const rsiY = (value) => rsiTop + ((100 - value) / 100) * paneHeight;
    context.fillStyle = "#9aa6bf";
    context.strokeStyle = "#232c47";
    // In a short pane only 40, 50 and 60 are numbered, so the labels don't collide.
    const roomy = paneHeight >= 110;
    for (const level of [70, 60, 50, 40, 30]) {
      context.beginPath();
      context.moveTo(0, rsiY(level));
      context.lineTo(width - right, rsiY(level));
      context.stroke();
      if (roomy || (level >= 40 && level <= 60)) {
        context.fillText(level, width - right + 8, rsiY(level) + 4);
      }
    }
    drawLine(strength, "#c792ea", step, rsiY);
  }

  if (showMacd) {
    const all = macd(closes);
    const line = visible(all.line);
    const signal = visible(all.signal);
    const histogram = visible(all.histogram);
    const limit = Math.max(...[...line, ...signal, ...histogram].map((v) => Math.abs(v ?? 0))) || 1;
    const middle = height - bottom - paneHeight / 2;
    const macdY = (value) => middle - (value / limit) * (paneHeight / 2 - 4);
    context.strokeStyle = "#232c47";
    context.beginPath();
    context.moveTo(0, middle);
    context.lineTo(width - right, middle);
    context.stroke();
    context.fillStyle = "#9aa6bf";
    context.fillText("MACD", width - right + 8, middle + 4);
    context.globalAlpha = 0.45;
    histogram.forEach((value, i) => {
      if (value === null) return;
      context.fillStyle = value >= 0 ? "#22c7a9" : "#ff6b6b";
      context.fillRect(i * step + step * 0.2, Math.min(middle, macdY(value)),
        Math.max(1, step * 0.6), Math.abs(macdY(value) - middle));
    });
    context.globalAlpha = 1;
    drawLine(line, "#4fc3f7", step, macdY);
    drawLine(signal, "#ffc857", step, macdY);
  }

  context.fillStyle = "#9aa6bf";
  const every = Math.max(1, Math.ceil(80 / step));
  for (let i = Math.ceil(16 / step); i < candles.length; i += every) {
    const x = i * step + step / 2;
    if (x > width - right - 30) break;
    if (intraday) {
      context.fillText(clock(candles[i][0]), x - 14, height - 20);
    }
    context.fillText(label(candles[i][0], false), x - 14, height - (intraday ? 6 : 16));
  }

  if (live) {
    const rising = ltp >= candles[candles.length - 1][1];
    context.strokeStyle = context.fillStyle = rising ? "#22c7a9" : "#ff6b6b";
    context.setLineDash([2, 3]);
    context.beginPath();
    context.moveTo(0, y(ltp));
    context.lineTo(width - right, y(ltp));
    context.stroke();
    context.setLineDash([]);
    context.fillRect(width - right + 2, y(ltp) - 9, right - 2, 18);
    context.fillStyle = "#0b1020";
    context.fillText(number(ltp), width - right + 8, y(ltp) + 4);
  }

  let shown = candles[candles.length - 1];
  let shownIndex = candles.length - 1;
  if (state.hover !== null) {
    const i = Math.min(candles.length - 1, Math.max(0, Math.floor(state.hover / step)));
    shown = candles[i];
    shownIndex = i;
    context.strokeStyle = "#9aa6bf";
    context.setLineDash([4, 4]);
    context.beginPath();
    context.moveTo(i * step + step / 2, 0);
    context.lineTo(i * step + step / 2, height - bottom);
    context.stroke();
    context.setLineDash([]);
    const tag = label(shown[0], intraday);
    const tagWidth = context.measureText(tag).width + 12;
    const tagLeft = Math.min(width - right - tagWidth, Math.max(0, i * step - tagWidth / 2));
    context.fillStyle = "#4f7cff";
    context.fillRect(tagLeft, height - bottom + 2, tagWidth, 18);
    context.fillStyle = "#fff";
    context.fillText(tag, tagLeft + 6, height - bottom + 15);
  }
  const [time, open, peak, trough, close, volume] = shown;
  // Names the volume bars and gives the figure for the hovered (or newest) candle.
  context.fillStyle = "#9aa6bf";
  context.fillText(`Volume ${shortVolume(volume)}`, 4, volumeBase - volumeHeight + 8);
  context.fillText(shortVolume(maxVolume), width - right + 8, volumeBase - volumeHeight + 10);
  $("ohlc").textContent =
    `${label(time, intraday)}   O ${number(open)}   H ${number(peak)}` +
    `   L ${number(trough)}   C ${number(close)}   Vol ${volume.toLocaleString("en-IN")}` +
    `   LTP ${number(ltp)}` +
    (showRsi && strength[shownIndex] !== null ? `   RSI ${strength[shownIndex].toFixed(1)}` : "");
}

const filters = {
  breakout: (row) => row.breakout,
  cross: (row) => row.cross,
  oversold: (row) => row.rsi < 30,
  overbought: (row) => row.rsi > 70,
  volume: (row) => row.volume >= 2,
  gainers: (row) => row.percent >= 2,
  losers: (row) => row.percent <= -2,
  high1y: (row) => row.high_1y,
  uptrend: (row) => row.uptrend,
  macdUp: (row) => row.macd_up,
  macdDown: (row) => row.macd_down,
  bbUpper: (row) => row.bb_upper,
  bbLower: (row) => row.bb_lower,
};

function matchingRows() {
  return state.scanRows
    .filter(filters[$("scan-type").value])
    .sort((a, b) => Math.abs(b.percent) - Math.abs(a.percent));
}

function renderScan() {
  if (!state.scanRows.length) return;
  const type = $("scan-type").value;
  const matches = matchingRows();
  $("export").disabled = !matches.length;
  $("scan-note").textContent = `${matches.length} of ${state.scanRows.length} stocks match.${state.scanSkipped}`;
  $("results").replaceChildren(
    ...matches.map((row) => {
      const stock = state.stocks.find((s) => s.symbol === row.symbol);
      const detail =
        type === "volume"
          ? `${row.volume.toFixed(1)}x volume`
          : `${percent(row.percent)}  RSI ${row.rsi.toFixed(0)}`;
      return stockRow(stock, number(row.price), detail, tone(row.percent));
    })
  );
}

function clearScan() {
  state.scanRequest++;
  state.scanRows = [];
  state.scanSkipped = "";
  $("results").replaceChildren();
  $("export").disabled = true;
  $("scan").disabled = false;
  $("scan-note").textContent = "Scans the stocks shown on the left, using daily candles.";
}

$("scan").addEventListener("click", async () => {
  if (!state.stocks.length) return;
  clearScan();
  const request = state.scanRequest;
  $("scan").disabled = true;
  $("scan-note").textContent = `Scanning ${state.stocks.length} stocks...`;
  try {
    const result = await api("scan", { symbols: state.stocks.map((s) => s.symbol).join(",") });
    if (request !== state.scanRequest) return;
    state.scanRows = result.rows;
    const why = Object.entries(result.reasons)
      .map(([reason, count]) => `${reason} (${count})`)
      .join("; ");
    state.scanSkipped = result.skipped ? ` ${result.skipped} skipped: ${why}` : "";
    renderScan();
    if (!result.rows.length) {
      $("scan-note").textContent = `No data came back for these stocks.${state.scanSkipped}`;
    }
  } catch (error) {
    if (request === state.scanRequest) {
      $("scan-note").textContent = "Scan failed.";
      showError(error);
    }
  } finally {
    if (request === state.scanRequest) $("scan").disabled = false;
  }
});

$("export").addEventListener("click", () => {
  const rows = matchingRows().map((row) => [
    row.symbol, row.price, row.percent.toFixed(2), row.rsi.toFixed(1),
    row.volume.toFixed(2), row.atr.toFixed(2),
  ]);
  const header = ["Symbol", "Price", "Change %", "RSI 14", "Volume x average", "ATR %"];
  const csv = [header, ...rows].map((row) => row.join(",")).join("\r\n");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
  link.download = `scan-${$("scan-type").value}-${new Date().toISOString().slice(0, 10)}.csv`;
  link.click();
  URL.revokeObjectURL(link.href);
});

// Chart and scanner choices are remembered between visits.
const toggles = ["sma", "ema", "ema921", "rsi", "bb", "vwap", "macd"];

function savedSettings() {
  try {
    return JSON.parse(localStorage.getItem("dashboard")) || {};
  } catch {
    return {};
  }
}

function saveSettings() {
  localStorage.setItem("dashboard", JSON.stringify({
    exchange: state.exchange,
    list: $("list").value,
    timeframe: state.timeframe,
    scan: $("scan-type").value,
    toggles: Object.fromEntries(toggles.map((id) => [id, $(id).checked])),
  }));
}

function setTimeframe(timeframe) {
  state.timeframe = timeframe;
  document.querySelectorAll("[data-timeframe]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.timeframe === timeframe));
  });
}

function setExchange(exchange, list) {
  state.exchange = exchange;
  document.querySelectorAll("[data-exchange]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.exchange === exchange));
  });
  $("list").replaceChildren(...lists[exchange].map(([id, name]) => new Option(name, id)));
  if (lists[exchange].some(([id]) => id === list)) $("list").value = list;
  $("search").value = "";
  state.selected = null;
  saveSettings();
  loadList();
}

document.querySelectorAll("[data-exchange]").forEach((button) => {
  button.addEventListener("click", () => setExchange(button.dataset.exchange));
});

document.querySelectorAll("[data-timeframe]").forEach((button) => {
  button.addEventListener("click", () => {
    setTimeframe(button.dataset.timeframe);
    saveSettings();
    loadChart();
  });
});

let searchTimer;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadList, 300);
});
$("list").addEventListener("change", () => {
  state.selected = null;
  saveSettings();
  loadList();
});
$("scan-type").addEventListener("change", () => {
  saveSettings();
  renderScan();
});
canvas.addEventListener("keydown", (event) => {
  if (event.key === "ArrowLeft") state.offset += 5;
  else if (event.key === "ArrowRight") state.offset -= 5;
  else if (event.key === "+" || event.key === "=") zoom(1.15);
  else if (event.key === "-") zoom(1 / 1.15);
  else return;
  event.preventDefault();
  draw();
});
canvas.addEventListener("pointerdown", (event) => {
  state.drag = { x: event.clientX, offset: state.offset };
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener("pointermove", (event) => {
  if (state.drag) {
    state.offset = state.drag.offset + Math.round((event.clientX - state.drag.x) / state.step);
  }
  state.hover = event.offsetX;
  draw();
});
["pointerup", "pointercancel"].forEach((type) =>
  canvas.addEventListener(type, () => (state.drag = null))
);
$("goto").addEventListener("change", () => {
  if (!$("goto").value || !state.candles.length) return;
  const start = Date.parse(`${$("goto").value}T00:00:00+05:30`) / 1000;
  const index = state.candles.findIndex((c) => c[0] >= start);
  const count = Math.floor((canvas.clientWidth - 76) / state.slot);
  state.offset = index < 0 ? 0 : state.candles.length - index - count;
  draw();
});
canvas.addEventListener("mouseleave", () => {
  state.hover = null;
  draw();
});
new ResizeObserver(draw).observe(canvas);
toggles.forEach((id) => $(id).addEventListener("change", () => {
  saveSettings();
  draw();
}));
canvas.addEventListener("wheel", (event) => {
  event.preventDefault();
  zoom(event.deltaY < 0 ? 1.15 : 1 / 1.15);
  draw();
}, { passive: false });

function zoom(factor) {
  state.slot = Math.min(30, Math.max(3, state.slot * factor));
}

// Prices every 5 seconds, candles every 10. Paused while the tab is hidden.
let tick = 0;
async function refresh() {
  if (!document.hidden && state.stocks.length) {
    try {
      await refreshIndices();
      await refreshQuotes(state.listRequest);
      // The connection is back, so the offline notice no longer applies.
      if ($("message").textContent.startsWith("Could not reach FYERS")) {
        $("message").textContent = "";
      }
      if (++tick % 2 === 0 && state.candles.length) await loadChart(true);
    } catch (error) {
      showError(error);
    }
  }
  setTimeout(refresh, 5000);
}
setTimeout(refresh, 5000);

// This page is also served without the bot; the link only works beside it.
$("bot-link").hidden = location.pathname !== "/market";
renderIndices({});
refreshIndices().catch(showError);
const saved = savedSettings();
toggles.forEach((id) => {
  if (typeof saved.toggles?.[id] === "boolean") $(id).checked = saved.toggles[id];
});
if (saved.timeframe && document.querySelector(`[data-timeframe="${CSS.escape(saved.timeframe)}"]`)) {
  setTimeframe(saved.timeframe);
}
if (Object.hasOwn(filters, saved.scan)) $("scan-type").value = saved.scan;
setExchange(Object.hasOwn(lists, saved.exchange) ? saved.exchange : "NSE", saved.list);
