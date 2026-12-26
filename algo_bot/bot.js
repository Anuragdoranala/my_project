const $ = (id) => document.getElementById(id);
const form = $("settings");
const canvas = $("chart");
let state = null;
let formLoaded = false;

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
    link.href = "/";
    link.textContent = "Log in to FYERS";
    $("alert").replaceChildren(link);
  } else {
    $("alert").textContent = text;
  }
}

function render() {
  const trade = state.trades[state.trades.length - 1];
  $("status").textContent = state.status;
  $("status").className = `pill ${state.status.split(" ")[0]}`;
  $("price").textContent = state.price === null ? "" : `NIFTY ${money(state.price)}`;
  const live = state.mode === "live" || (trade?.state !== "closed" && trade?.mode === "live");
  $("live").textContent = live ? "Back to PAPER" : "Go LIVE";
  $("mode").textContent = live ? "LIVE: REAL ORDERS" : "PAPER";
  document.body.classList.toggle("live", live);
  showAlert(state.warning || state.error || state.notice || state.message);
  const trouble = Boolean(state.warning || state.error);
  document.title = `${trouble ? "⚠ " : ""}algo_bot · Nifty ORB`;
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
    for (const [name, value] of Object.entries(state.settings)) form.elements[name].value = value;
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
      cell(clock(t.time)), cell(t.mode), cell(t.direction), cell(`${t.strike} ${t.type}`),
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
  if (trade) {
    parts.push(`Entry ${money(trade.entry)}`, `Stop ${money(trade.stop)}`,
      `Target ${money(trade.target)}`);
  }
  $("levels").textContent = parts.join("  ·  ") || "Waiting for the opening range.";
  renderTune(open);
  draw();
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
  const result = tune.result;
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

function draw() {
  const { width, height } = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const g = canvas.getContext("2d");
  g.setTransform(ratio, 0, 0, ratio, 0, 0);
  g.font = "11px Segoe UI, sans-serif";
  if (!state?.candles.length) {
    g.fillStyle = "#9aa6bf";
    g.fillText("No candles yet today.", 12, 24);
    return;
  }
  const candles = state.candles;
  const trade = state.trades[state.trades.length - 1];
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
    "Each trade has a fixed stop-loss and 1:3 target on the Nifty index. The bot watches them itself, " +
    "so it must stay running: no stop order rests at the exchange.")) {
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

async function refresh() {
  try {
    state = await (await fetch("/api/state")).json();
    render();
  } catch {
    $("alert").textContent = "The bot is not running. Restart it with: python -m algo_bot";
  }
  setTimeout(refresh, 1000);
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
