const $ = (id) => document.getElementById(id);
const form = $("settings");
const canvas = $("chart");
let state = null;
let formLoaded = false;
let hoverX = null; // pointer position over the EMA chart
let emaResultsStamp = null;

const money = (v) => (v === null || v === undefined ? "-" :
  v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const clock = (t) => new Date(t * 1000).toLocaleTimeString("en-IN",
  { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });

async function post(path, data) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed.");
  return result;
}

function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  td.className = className || "";
  return td;
}

const tone = (v) => (v === null ? "" : v >= 0 ? "up" : "down");

function showAlert(text) {
  if (state && !state.logged_in) {
    const link = document.createElement("a");
    link.href = "http://localhost:5000/";
    link.textContent = "Log in to FYERS";
    $("alert").replaceChildren(link);
  } else {
    $("alert").textContent = text;
  }
}

const strategyNames = { orb: "ORB", ema: "EMA 9/21" };

function renderStrategy() {
  const open = state.trades.some((t) => t.state !== "closed");
  document.querySelectorAll("[data-strategy]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.strategy === state.strategy));
    button.disabled = open && button.dataset.strategy !== state.strategy;
  });
  document.querySelectorAll("[data-for]").forEach((part) => {
    part.hidden = part.dataset.for !== state.strategy;
  });
  $("switch-note").textContent = open ? "Locked while a trade is open." : "";
}

function tile(name, value, className) {
  const box = document.createElement("div");
  const label = document.createElement("dt");
  const text = document.createElement("dd");
  label.textContent = name;
  text.textContent = value;
  text.className = className || "";
  box.append(label, text);
  return box;
}

const sideName = (direction) => (direction === "buy" ? "Bullish (Call)" : "Bearish (Put)");
const dayAndTime = (t) => new Date(t * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata",
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });

function renderCross(trade) {
  const cross = state.cross;
  if (!cross) return;
  const last = cross.last;
  if (!last) {
    $("levels").textContent = "Loading past candles for the averages.";
    $("cross-tiles").replaceChildren();
    return;
  }
  const up = last.fast >= last.slow;
  const tiles = [
    tile("EMA 9 against EMA 21", up ? "Above" : "Below", up ? "up" : "down"),
    tile("Gap (points)", money(last.fast - last.slow), tone(last.fast - last.slow)),
    tile("Close against EMA 50", last.close >= last.trend ? "Above" : "Below",
      tone(last.close - last.trend)),
    tile("Last crossover", cross.crossed
      ? `${sideName(cross.crossed.direction)}, ${dayAndTime(cross.crossed.time)}` : "None",
      cross.crossed ? (cross.crossed.direction === "buy" ? "up" : "down") : ""),
    tile("Waiting for EMA 50", cross.pending ? sideName(cross.pending) : "Nothing"),
    tile("Trades used", `${cross.used} of ${state.settings.ema_max_trades}`),
    tile("Daily loss room", `₹${money(cross.room)}`),
  ];
  if (trade && trade.state !== "closed" && trade.strategy === "ema") {
    tiles.push(tile("Option stop now", `₹${money(trade.premium_stop)} (${trade.stop_kind ?? "-"})`),
      tile("Highest option price", `₹${money(trade.peak)}`),
      tile("Open P&L", `₹${money(trade.profit)}`, tone(trade.profit)));
  }
  $("cross-tiles").replaceChildren(...tiles);
  $("levels").textContent = `Last finished candle ${dayAndTime(last.time)}  ·  Close ${money(last.close)}` +
    `  ·  EMA 9 ${money(last.fast)}  ·  EMA 21 ${money(last.slow)}  ·  EMA 50 ${money(last.trend)}`;
}

function render() {
  const trade = state.trades[state.trades.length - 1];
  renderStrategy();
  $("status").textContent = state.status;
  $("status").className = `pill ${state.status.split(" ")[0]}`;
  $("price").textContent = state.price === null ? "" : `NIFTY ${money(state.price)}`;
  const live = state.mode === "live" || (trade?.state !== "closed" && trade?.mode === "live");
  $("live").textContent = live ? "Back to PAPER" : "Go LIVE";
  $("mode").textContent = live ? "LIVE: REAL ORDERS" : "PAPER";
  document.body.classList.toggle("live", live);
  showAlert(state.warning || state.error || state.notice || state.message);
  const trouble = Boolean(state.warning || state.error);
  document.title = `${trouble ? "⚠ " : ""}FYERS · ${strategyNames[state.strategy]}`;
  $("alert").classList.toggle("danger", Boolean(state.warning));

  $("login").hidden = state.logged_in;
  $("checked").textContent = state.checked ? `Last checked ${clock(state.checked)} IST` : "";
  $("conditions").replaceChildren(...state.conditions.map((c) => {
    const item = document.createElement("li");
    item.textContent = `${c.ok ? "✔" : "✖"} ${c.label}${c.detail ? ` (${c.detail})` : ""}`;
    item.className = c.ok ? "up" : "muted";
    return item;
  }));
  $("strike").textContent = state.atm
    ? `ATM strike ${state.atm}. A buy signal uses ${state.atm} CE, a sell signal ${state.atm} PE.` +
      (trade ? ` Your trade: ${trade.strike} ${trade.type}.` : "")
    : "The strike appears once the NIFTY price is known.";

  if (!formLoaded) {
    for (const [name, value] of Object.entries(state.settings)) {
      if (form.elements[name]) form.elements[name].value = value;
    }
    formLoaded = true;
  }

  const open = trade && trade.state !== "closed";
  $("exit").hidden = !open;
  $("option").textContent = trade
    ? `${trade.strike} ${trade.type === "CE" ? "Call" : "Put"}, expiry ${trade.expiry}, ` +
      `${trade.lots} lot(s) = ${trade.quantity}. ` +
      (open ? `Live price ₹${money(state.option_price)}` : `Sold at ₹${money(trade.option_exit)}`) +
      (trade.note ? ` (${trade.note})` : "")
    : "Nothing bought yet.";

  $("trades").replaceChildren(...state.trades.map((t) => {
    const row = document.createElement("tr");
    row.append(
      cell(clock(t.time)), cell(strategyNames[t.strategy ?? "orb"]), cell(t.mode), cell(t.direction), cell(`${t.strike} ${t.type}`),
      cell(t.quantity), cell(money(t.option_entry)), cell(money(t.option_exit)),
      cell(t.state === "closed" ? t.reason : t.reason ? `closing: ${t.reason}` : t.state),
      cell(money(t.points), tone(t.points)), cell(money(t.profit), tone(t.profit)));
    return row;
  }));
  $("total").textContent = money(state.total);
  $("total").className = tone(state.total);

  const box = state.range;
  const parts = [];
  if (box) {
    parts.push(`Range ${money(box.low)} to ${money(box.high)}`,
      `Buy line ${money(box.buy)}`, `Sell line ${money(box.sell)}`);
  }
  if (trade?.target) {
    parts.push(`Entry ${money(trade.entry)}`, `Stop ${money(trade.stop)}`,
      `Target ${money(trade.target)}`);
  }
  $("levels").textContent = parts.join("  ·  ") || "Waiting for the opening range.";
  renderCross(trade);
  renderEma(state.ema);
  renderTune(open);
  draw();
}

function renderEma(ema) {
  if (!ema) return;
  const status = ema.state || "idle";
  const labels = { idle: "off", running: "running", finished: "finished",
    paused: "paused", failed: "failed", stopped: "stopped" };
  $("ema-status").textContent = labels[status] || status;
  $("ema-status").className = `pill ${status}`;
  $("ema-phase").textContent = status === "running" ? (ema.phase || "Starting the backtest...")
    : status === "paused" ? "Paused at FYERS's daily expired-data limit. Saved downloads are kept; rerun after the quota resets."
    : status === "failed" ? (ema.error || `Backtest failed (exit code ${ema.returncode}). See the log below.`)
    : status === "finished" ? "Backtest finished. Results are below."
    : status === "stopped" ? "Backtest stopped. Saved downloads are kept."
    : state.logged_in ? "Ready to run."
    : "Log in to FYERS on this app before starting the backtest.";
  $("ema-start").disabled = status === "running" || !state.logged_in;
  $("ema-stop").hidden = status !== "running";
  $("ema-reset").disabled = status === "running";
  $("ema-log").textContent = ema.log?.length ? ema.log.join("\n") : "No EMA run yet.";
  $("ema-log").scrollTop = $("ema-log").scrollHeight;

  if (!ema.results_mtime) {
    emaResultsStamp = null;
    $("ema-results").hidden = true;
  } else if (emaResultsStamp !== ema.results_mtime) {
    emaResultsStamp = ema.results_mtime;
    loadEmaResults();
  }
}

const percent = (v, places = 1) => (v === null || v === undefined ? "-" : `${Number(v).toFixed(places)}%`);
const rupees = (v) => (v === null || v === undefined ? "-" : `₹${money(v)}`);

function resultTable(title, headings, rows) {
  const box = document.createElement("div");
  const heading = document.createElement("h3");
  const table = document.createElement("table");
  const top = document.createElement("tr");
  heading.textContent = title;
  box.className = "scroll";
  top.append(...headings.map((name) => {
    const th = document.createElement("th");
    th.textContent = name;
    return th;
  }));
  table.append(top, ...rows.map((cells) => {
    const row = document.createElement("tr");
    row.append(...cells);
    return row;
  }));
  box.append(heading, table);
  return box;
}

async function loadEmaResults() {
  const response = await fetch("/ema/reports/results.json");
  if (!response.ok) return;
  const data = await response.json();
  const m = data.metrics || {};
  const area = $("ema-results");
  const cards = document.createElement("dl");
  cards.className = "tiles";
  cards.append(
    tile("Net P&L", rupees(m.net), tone(m.net ?? null)),
    tile("Return on ₹1 lakh", percent(m.return_pct, 2), tone(m.return_pct ?? null)),
    tile("Largest drop", `${rupees(m.max_dd_rs)} (${percent(m.max_dd_pct)})`),
    tile("Win rate", percent(m.win_rate)),
    tile("Trades", m.trades ?? "-"),
    tile("Profit factor", m.profit_factor == null ? "-" : Number(m.profit_factor).toFixed(2)),
    tile("Average per trade", rupees(m.expectancy), tone(m.expectancy ?? null)),
    tile("Worst losing streak", m.worst_streak == null ? "-" : `${m.worst_streak} trades`));

  const charts = document.createElement("div");
  charts.className = "ema-charts";
  for (const [name, text] of [["net_equity", "Net profit over time"], ["drawdown", "Drawdown"],
    ["monthly_pnl", "Net profit by month"]]) {
    const image = document.createElement("img");
    image.alt = text;
    image.addEventListener("error", () => image.remove());
    image.src = `/ema/reports/${name}.png?v=${state.ema.results_mtime}`;
    charts.append(image);
  }

  const tables = document.createElement("div");
  tables.className = "ema-tables";
  tables.append(
    resultTable("Why trades ended", ["Reason", "Trades", "Average", "Total"],
      (data.exit_reasons ?? []).map((r) => [cell(r.reason), cell(r.count),
        cell(rupees(r.avg_net), tone(r.avg_net)), cell(rupees(r.total_net), tone(r.total_net))])),
    resultTable("By month", ["Month", "Trades", "Win rate", "Net P&L"],
      (data.monthly ?? []).map((r) => [cell(r.month), cell(r.trades), cell(percent(r.win_rate)),
        cell(rupees(r.net_pnl), tone(r.net_pnl))])));

  const links = document.createElement("div");
  links.className = "ema-links";
  for (const [label, name] of [["All trades (CSV)", "trade_log.csv"], ["Summary", "summary.txt"],
    ["Everything, with signal and data notes (JSON)", "results.json"]]) {
    const link = document.createElement("a");
    link.href = `/ema/reports/${name}`;
    link.textContent = label;
    links.append(link);
  }
  area.replaceChildren(cards, charts, tables, links);
  area.hidden = false;
}

async function emaAction(action) {
  if (action === "reset" && !window.confirm(
    "Clear the EMA status, log, and reports? Downloaded FYERS candles will be kept.")) return;
  try {
    await post(`/api/ema/${action}`, {});
    if (action === "reset") {
      emaResultsStamp = null;
      $("ema-results").replaceChildren();
      $("ema-results").hidden = true;
    }
    await refresh();
  } catch (error) {
    window.alert(error.message);
  }
}

function tuneRow(name, row) {
  const s = row.settings;
  const tr = document.createElement("tr");
  const stop = { range: "Other side", middle: "Middle" }[s.stop_type] ?? `${s.stop_points} points`;
  tr.append(cell(name), cell(s.range_minutes), cell(s.buffer_percent), cell(stop),
    cell(s.exit_time),
    cell(row.train.trades), cell(money(row.train.points), tone(row.train.points)),
    cell(row.test.trades), cell(money(row.test.points), tone(row.test.points)));
  return tr;
}

function renderTune(tradeOpen) {
  const tune = state.tune;
  if (!tune) return;
  const isEma = state.strategy === "ema";
  $("tune-title").textContent = isEma ? "Check the crossovers on the past year" : "Auto-tune";
  $("tune-about").textContent = isEma
    ? "Runs your EMA entry times, exit time and daily trade count on a year of 5-minute Nifty candles. It leaves out the option stops."
    : "Tests many settings on the past year of 1-minute candles. Nothing changes until you approve it.";
  $("tune").textContent = isEma ? "Run signal check" : "Run auto-tune";
  // A result of the other strategy is not shown.
  const result = tune.result?.kind === state.strategy ? tune.result : null;
  $("month-table").hidden = !(isEma && result);
  if (isEma || !result) {
    $("tune").disabled = tune.status === "running" || tradeOpen || !state.logged_in;
    $("tune-note").textContent = result
      ? `${result.verdict} Largest drop: ${money(result.drawdown)} points.`
      : tune.status === "done" ? "" : tune.message;
    $("tune-table").hidden = $("apply").hidden = true;
    $("month-rows").replaceChildren(...(result?.months ?? []).map((m) => {
      const row = document.createElement("tr");
      row.append(cell(m.month), cell(m.trades), cell(m.wins), cell(money(m.points), tone(m.points)));
      return row;
    }));
    return;
  }
  $("tune").disabled = tune.status === "running" || tradeOpen || !state.logged_in;
  $("tune-note").textContent = tune.status === "done" ? result.verdict : tune.message;
  $("tune-table").hidden = !result;
  $("apply").hidden = !result?.recommended;
  $("apply").disabled = tradeOpen;
  if (!result) return;
  $("tune-rows").replaceChildren(
    tuneRow("Your settings", result.current),
    ...result.best.map((row, i) => tuneRow(i ? `Runner-up ${i}` : "Best on older data", row)));
}

function drawCross(g, width, height) {
  const rows = state.cross?.chart ?? [];
  if (!rows.length) {
    g.fillStyle = "#9aa6bf";
    g.fillText("Loading candles for the averages.", 12, 24);
    return;
  }
  const right = 120;
  const top = 26;
  const bottom = 24;
  const values = rows.flatMap((r) => [r[2], r[3], r[5], r[6], r[7]]);
  const high = Math.max(...values);
  const low = Math.min(...values);
  const pad = (high - low) * 0.06 || 1;
  const step = (width - right) / rows.length;
  const x = (i) => i * step + step / 2;
  const y = (p) => top + ((high + pad - p) / (high - low + 2 * pad)) * (height - top - bottom);
  const dayOf = (t) => new Date(t * 1000).toLocaleDateString("en-IN",
    { timeZone: "Asia/Kolkata", day: "numeric", month: "short" });

  g.fillStyle = "#9aa6bf";
  g.strokeStyle = "#232c47";
  for (let i = 0; i <= 4; i++) {
    const price = low + ((high - low) * i) / 4;
    g.beginPath();
    g.moveTo(0, y(price));
    g.lineTo(width - right, y(price));
    g.stroke();
    g.fillText(money(price), 2, y(price) - 3);
  }
  let labelledTo = -100;
  rows.forEach((r, i) => {
    const newDay = !i || dayOf(r[0]) !== dayOf(rows[i - 1][0]);
    if (newDay && i) {
      g.strokeStyle = "#38446b";
      g.beginPath();
      g.moveTo(i * step, top);
      g.lineTo(i * step, height - bottom);
      g.stroke();
    }
    const text = newDay ? dayOf(r[0]) : clock(r[0]);
    if ((newDay || text.endsWith(":00")) && x(i) - labelledTo > 56 && x(i) < width - right - 30) {
      g.fillText(text, Math.max(0, x(i) - 14), height - 6);
      labelledTo = x(i);
    }
  });

  const body = Math.max(1, step * 0.6);
  rows.forEach(([, open, peak, trough, close], i) => {
    g.fillStyle = g.strokeStyle = close >= open ? "#22c7a9" : "#ff6b6b";
    g.beginPath();
    g.moveTo(x(i), y(peak));
    g.lineTo(x(i), y(trough));
    g.stroke();
    g.fillRect(x(i) - body / 2, y(Math.max(open, close)), body,
      Math.max(1, Math.abs(y(open) - y(close))));
  });

  const last = rows[rows.length - 1];
  const lines = [["EMA 9", 5, "#ffc857"], ["EMA 21", 6, "#6ea8ff"], ["EMA 50", 7, "#c792ea"]];
  g.lineWidth = 2;
  for (const [, column, color] of lines) {
    g.strokeStyle = color;
    g.beginPath();
    rows.forEach((r, i) => (i ? g.lineTo(x(i), y(r[column])) : g.moveTo(x(i), y(r[column]))));
    g.stroke();
  }
  g.lineWidth = 1;
  let labelAt = 0;
  for (const [name, column, color] of [...lines].sort((a, b) => last[b[1]] - last[a[1]])) {
    labelAt = Math.max(y(last[column]) + 4, labelAt + 13);
    g.fillStyle = color;
    g.fillText(`${name} ${money(last[column])}`, width - right + 6, labelAt);
  }

  // Crossovers: up triangle under the candle for bullish, down triangle above it for bearish.
  const triangle = (at, tip, down) => {
    const way = down ? -1 : 1;
    g.beginPath();
    g.moveTo(at, tip);
    g.lineTo(at - 5, tip + way * 9);
    g.lineTo(at + 5, tip + way * 9);
    g.fill();
  };
  rows.forEach((r, i) => {
    if (!r[8]) return;
    const buy = r[8] === "buy";
    g.fillStyle = buy ? "#22c7a9" : "#ff6b6b";
    triangle(x(i), buy ? y(r[3]) + 6 : y(r[2]) - 6, !buy);
  });
  // Trades: a ring where the bot went in and a cross where it came out.
  const column = (time) => rows.findIndex((r) => time > r[0] && time <= r[0] + 300);
  g.strokeStyle = "#e8ecf6";
  for (const t of state.trades.filter((item) => item.strategy === "ema")) {
    const start = column(t.time);
    if (start >= 0) {
      g.beginPath();
      g.arc(x(start), y(t.entry), 5, 0, Math.PI * 2);
      g.stroke();
    }
    const end = t.exit_time ? column(t.exit_time) : -1;
    if (end >= 0 && t.index_exit) {
      g.beginPath();
      for (const way of [-1, 1]) {
        g.moveTo(x(end) - 5, y(t.index_exit) - 5 * way);
        g.lineTo(x(end) + 5, y(t.index_exit) + 5 * way);
      }
      g.stroke();
    }
  }

  g.fillStyle = "#e8ecf6";
  if (hoverX !== null && hoverX < width - right) {
    const i = Math.min(rows.length - 1, Math.floor(hoverX / step));
    const r = rows[i];
    g.strokeStyle = "#9aa6bf";
    g.beginPath();
    g.moveTo(x(i), top);
    g.lineTo(x(i), height - bottom);
    g.stroke();
    g.fillText(`${dayOf(r[0])} ${clock(r[0])}  O ${money(r[1])}  H ${money(r[2])}  L ${money(r[3])}` +
      `  C ${money(r[4])}  |  EMA 9 ${money(r[5])}  21 ${money(r[6])}  50 ${money(r[7])}`, 8, 14);
  } else {
    g.fillText("5-minute candles. Triangles: 9/21 crossovers. Ring: bot entry. Cross: bot exit.", 8, 14);
  }
}

function draw() {
  const { width, height } = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const g = canvas.getContext("2d");
  g.setTransform(ratio, 0, 0, ratio, 0, 0);
  g.font = "11px Segoe UI, sans-serif";
  if (state?.strategy === "ema") {
    drawCross(g, width, height);
    return;
  }
  if (!state?.candles.length) {
    g.fillStyle = "#9aa6bf";
    g.fillText("No candles yet today.", 12, 24);
    return;
  }
  const candles = state.candles;
  const trade = state.trades.findLast((t) => t.target);
  const box = state.range;
  const lines = [];
  if (box) lines.push(["Buy line", box.buy, "#22c7a9"], ["Sell line", box.sell, "#ff6b6b"]);
  if (trade) {
    lines.push(["Entry", trade.entry, "#e8ecf6"], ["Stop", trade.stop, "#ff9f43"],
      ["Target 1:3", trade.target, "#c792ea"]);
  }
  const values = [...candles.flatMap((c) => [c[2], c[3]]), ...lines.map((l) => l[1])];
  const high = Math.max(...values);
  const low = Math.min(...values);
  const pad = (high - low) * 0.04 || 1;
  const right = 130;
  // The axis always spans 9:15 to 15:30, so the day fills in from the left.
  const start = Date.parse(`${state.day}T09:15:00+05:30`) / 1000;
  const x = (t) => ((t - start) / (375 * 60)) * (width - right);
  const y = (p) => 10 + ((high + pad - p) / (high - low + 2 * pad)) * (height - 36);
  const body = Math.max(1, (width - right) / 375 - 1);

  if (box) {
    g.fillStyle = "rgba(79, 124, 255, 0.18)";
    g.strokeStyle = "#4f7cff";
    g.fillRect(x(box.start), y(box.high), x(box.end) - x(box.start), y(box.low) - y(box.high));
    g.strokeRect(x(box.start), y(box.high), x(box.end) - x(box.start), y(box.low) - y(box.high));
  }
  for (const [time, open, peak, trough, close] of candles) {
    g.fillStyle = g.strokeStyle = close >= open ? "#22c7a9" : "#ff6b6b";
    const middle = x(time + 30);
    g.beginPath();
    g.moveTo(middle, y(peak));
    g.lineTo(middle, y(trough));
    g.stroke();
    g.fillRect(middle - body / 2, y(Math.max(open, close)), body,
      Math.max(1, Math.abs(y(open) - y(close))));
  }
  let labelAt = 0;
  // Highest first, so that labels of close prices can be pushed apart.
  for (const [name, price, color] of [...lines].sort((a, b) => b[1] - a[1])) {
    g.strokeStyle = g.fillStyle = color;
    g.setLineDash([6, 4]);
    g.beginPath();
    g.moveTo(box ? x(box.end) : 0, y(price));
    g.lineTo(width - right, y(price));
    g.stroke();
    g.setLineDash([]);
    labelAt = Math.max(y(price) + 4, labelAt + 13);
    g.fillText(`${name} ${money(price)}`, width - right + 6, labelAt);
  }
  g.fillStyle = "#9aa6bf";
  for (let hour = 10; hour <= 15; hour++) {
    const at = start + (hour - 9) * 3600 - 900;
    g.fillText(`${hour}:00`, x(at) - 14, height - 6);
  }
}

$("live").addEventListener("click", async () => {
  // The button changes only after the app agrees.
  const wanted = document.body.classList.contains("live") ? "paper" : "live";
  if (wanted === "live" && !window.confirm(
    "Switch to LIVE trading? The bot will place REAL orders with real money in your FYERS account. " +
    (state.strategy === "ema"
      ? "EMA 9/21 can trade several times a day. The bot watches the trailing stop itself. "
      : "Each trade has a fixed stop-loss and 1:3 target on the Nifty index, which the bot watches itself. ") +
    "Only a wider safety stop-loss order rests at FYERS, so the bot must stay running.")) {
    return;
  }
  try {
    state = { ...(await post("/api/mode", { mode: wanted, confirm: wanted === "live" ? "LIVE" : "" })),
      logged_in: true };
    render();
  } catch (error) {
    window.alert(error.message);
  }
});

document.querySelectorAll("[data-strategy]").forEach((button) => {
  button.addEventListener("click", async () => {
    if (button.dataset.strategy === state?.strategy) return;
    if (document.body.classList.contains("live") && !window.confirm(
      "You are in LIVE mode. Trade the other strategy with real money?")) return;
    try {
      await post("/api/settings", { strategy: button.dataset.strategy });
      $("saved").textContent = "";
    } catch (error) {
      window.alert(error.message);
    }
  });
});

canvas.addEventListener("pointermove", (event) => { hoverX = event.offsetX; draw(); });
canvas.addEventListener("pointerleave", () => { hoverX = null; draw(); });

$("exit").addEventListener("click", async () => {
  if (!window.confirm("Close the open trade now?")) return;
  try {
    await post("/api/exit", {});
  } catch (error) {
    window.alert(error.message);
  }
});

$("tune").addEventListener("click", async () => {
  try {
    await post("/api/tune", {});
  } catch (error) {
    window.alert(error.message);
  }
});

$("apply").addEventListener("click", async () => {
  const best = state.tune.result.recommended;
  if (!window.confirm("Replace your range, buffer, stop and exit time with the recommended ones?")) return;
  // Lots and expiry stay as they are.
  const settings = { ...best, lots: state.settings.lots, expiry: state.settings.expiry,
    max_loss: state.settings.max_loss };
  try {
    await post("/api/settings", settings);
    formLoaded = false; // show the new values in the form
    $("saved").textContent = "Recommended settings saved.";
  } catch (error) {
    window.alert(error.message);
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await post("/api/settings", Object.fromEntries(new FormData(form)));
    $("saved").textContent = "Saved.";
  } catch (error) {
    $("saved").textContent = error.message;
  }
});

$("ema-start").addEventListener("click", () => emaAction("start"));
$("ema-stop").addEventListener("click", () => emaAction("stop"));
$("ema-reset").addEventListener("click", () => emaAction("reset"));

let refreshTimer;
async function refresh() {
  clearTimeout(refreshTimer); // called by a button too: keep a single loop
  try {
    state = await (await fetch("/api/state")).json();
  } catch {
    $("alert").textContent = "The bot is not running. Restart it with: python -m algo_bot";
    refreshTimer = setTimeout(refresh, 1000);
    return;
  }
  try {
    render();
  } catch (error) { // a page fault, not a stopped bot
    console.error(error);
    $("alert").textContent = `This page could not show the bot's state: ${error.message}. Reload it.`;
  }
  refreshTimer = setTimeout(refresh, 1000);
}
const fullscreen = $("fullscreen");
if (!document.documentElement.requestFullscreen) {
  fullscreen.hidden = true;
} else {
  // A page cannot make the browser window maximize; full screen fills the screen.
  fullscreen.addEventListener("click", () => {
    if (document.fullscreenElement) {
      document.exitFullscreen();
    } else {
      document.documentElement.requestFullscreen().catch(() =>
        window.alert("The browser blocked full screen. Press F11 instead."));
    }
  });
  document.addEventListener("fullscreenchange", () => {
    fullscreen.textContent = document.fullscreenElement ? "Exit full screen" : "Full screen";
  });
}
new ResizeObserver(draw).observe(canvas);
refresh();
