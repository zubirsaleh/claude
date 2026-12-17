"use strict";

const REFRESH_MS = 30000;
const REGIME_COLORS = {
  TREND: "--trend", RANGE: "--range", VOLATILE_CHOP: "--chop",
  NEWS_SHOCK: "--shock", UNKNOWN: "--unknown",
};

const $ = (id) => document.getElementById(id);
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const money = (v, sign = false) =>
  v == null ? "—" : (sign && v > 0 ? "+" : "") + v.toLocaleString("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
const num = (v, d = 2) => (v == null ? "—" : Number(v).toFixed(d));
const cls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const hhmm = (iso) => (iso ? new Date(iso).toISOString().slice(11, 16) : "—");

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else node.setAttribute(k, v);
  }
  for (const c of children) node.append(c instanceof Node ? c : document.createTextNode(String(c ?? "")));
  return node;
}

async function getJSON(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}

/* ---------------- chart ---------------- */
let chart = null, candles, ema20, ema300, regimeBars, priceLines = [];
let vwapSegments = [];  // one line per session, so VWAP resets are not joined by a fake move
let rangeMinutes = 360;

function initChart() {
  const box = $("chart");
  if (!window.LightweightCharts) {
    box.append(el("div", { class: "chart-msg" },
      "Chart library could not load (no internet?). Everything else still works."));
    return;
  }
  chart = LightweightCharts.createChart(box, {
    autoSize: true,
    layout: { background: { type: "solid", color: "transparent" }, textColor: css("--muted") },
    grid: { vertLines: { color: css("--line") }, horzLines: { color: css("--line") } },
    rightPriceScale: { borderColor: css("--line") },
    timeScale: { borderColor: css("--line"), timeVisible: true, secondsVisible: false },
    crosshair: { mode: 0 },
  });
  candles = chart.addCandlestickSeries({
    upColor: css("--up"), downColor: css("--down"), borderVisible: false,
    wickUpColor: css("--up"), wickDownColor: css("--down"),
  });
  const line = (color, width = 1) => chart.addLineSeries({
    color, lineWidth: width, priceLineVisible: false, lastValueVisible: false,
    crosshairMarkerVisible: false,
  });
  ema20 = line(css("--info"));
  ema300 = line("#a371f7");
  regimeBars = chart.addHistogramSeries({
    priceScaleId: "regime", priceLineVisible: false, lastValueVisible: false,
  });
  chart.priceScale("regime").applyOptions({ scaleMargins: { top: 0.95, bottom: 0 }, visible: false });
  candles.priceScale().applyOptions({ scaleMargins: { top: 0.05, bottom: 0.08 } });
}

async function loadChart() {
  const data = await getJSON(`/api/bars?minutes=${rangeMinutes}`);
  if (data.last) {
    $("kpi-price").textContent = num(data.last.close);
    $("kpi-price-sub").textContent =
      `${hhmm(data.last.time)} UTC · ${data.last.regime} · ATR ${num(data.last.atr)}`;
  }
  if (!chart) return;
  candles.setData(data.bars);
  setVwap(data.lines.vwap || []);
  ema20.setData(data.lines.ema_fast || []);
  ema300.setData(data.lines.ema_slow || []);
  regimeBars.setData(data.regimes.map((r) => ({
    time: r.time, value: 1, color: css(REGIME_COLORS[r.regime] || "--unknown"),
  })));
  chart.timeScale().fitContent();
}

function setVwap(points) {
  // The API marks each session start with a value-less point; split there.
  const segments = [[]];
  for (const p of points) {
    if (p.value == null) { if (segments.at(-1).length) segments.push([]); }
    else segments.at(-1).push(p);
  }
  while (vwapSegments.length < segments.length) {
    vwapSegments.push(chart.addLineSeries({
      color: css("--gold"), lineWidth: 2, priceLineVisible: false, lastValueVisible: false,
      crosshairMarkerVisible: false,
    }));
  }
  vwapSegments.forEach((s, i) => s.setData(segments[i] || []));
}

function drawTradeLines(active) {
  if (!chart) return;
  priceLines.forEach((p) => candles.removePriceLine(p));
  priceLines = [];
  for (const t of active) {
    const entry = t.fill ?? t.entry;
    const add = (price, color, title, style = 2) => price != null && priceLines.push(
      candles.createPriceLine({ price, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title }));
    add(entry, css("--info"), `#${t.id} ${t.side}`, 0);
    add(t.stop, css("--down"), `#${t.id} SL`);
    add(t.take_profit, css("--up"), `#${t.id} TP`);
  }
}

/* ---------------- status ---------------- */
function setPill(id, text, state) {
  const p = $(id);
  p.textContent = text;
  p.className = `pill ${state || ""}`;
}

function setMeter(id, frac) {
  const m = $(id);
  const f = Math.max(0, Math.min(1, frac));
  m.style.width = `${(f * 100).toFixed(1)}%`;
  m.className = f >= 0.8 ? "bad" : f >= 0.5 ? "warn" : "";
}

function renderStatus(s) {
  const lim = s.limits;
  setPill("pill-session", s.session.replace("_", " "), s.session === "CLOSED" || s.session === "ROLLOVER" ? "warn" : "ok");
  setPill("pill-entries", s.entries_allowed ? "Entries allowed" : "No new entries", s.entries_allowed ? "ok" : "warn");
  setPill("pill-kill", s.kill_switch ? "KILL SWITCH ON" : "Kill switch off", s.kill_switch ? "bad" : "ok");
  const banner = $("kill-banner");
  banner.hidden = !s.kill_switch;
  banner.textContent = s.kill_switch ? `Kill switch is ON: ${s.kill_reason}. Reset only with /resume on Telegram.` : "";

  $("kpi-equity").textContent = money(s.equity);
  $("kpi-equity-sub").textContent = `Realized ${money(s.realized, true)} · start ${money(lim.account)}`;

  const day = $("kpi-day");
  day.textContent = money(s.day_pnl, true);
  day.className = `big ${cls(s.day_pnl)}`;
  setMeter("meter-day", Math.max(0, -s.day_pnl) / lim.daily_loss);
  $("kpi-day-sub").textContent = `Daily stop at −${money(lim.daily_loss)} (3 full losses) · ${s.trading_day}`;

  $("kpi-dd").textContent = `${num(s.drawdown_pct)}%`;
  setMeter("meter-dd", s.drawdown_pct / lim.max_drawdown_pct);
  $("kpi-dd-sub").textContent = `Kill switch at ${lim.max_drawdown_pct}% · peak ${money(s.peak_equity)}`;

  $("kpi-trades").textContent = `${s.trades_today} / ${lim.max_trades_per_day}`;
  $("kpi-streak").textContent =
    `Loss streak ${s.consecutive_losses} / ${lim.max_consecutive_losses} · ${lim.lot} lot · max risk ${money(lim.risk_per_trade)}`;

  const active = $("active");
  active.replaceChildren();
  if (!s.active.length) active.append(el("p", { class: "empty" }, "No open or alerted trades."));
  for (const t of s.active) {
    const px = t.fill ?? t.entry;
    active.append(el("div", { class: "card" },
      el("div", { class: "row" },
        el("span", {}, el("span", { class: `tag ${t.side}` }, t.side), " #", t.id),
        el("span", { class: `tag ${t.status}` }, t.status)),
      el("div", { class: "row" }, el("span", {}, `Entry ${num(px)}`), el("span", {}, `${t.units} oz`)),
      el("div", { class: "row" },
        el("span", { class: "neg" }, `SL ${num(t.stop)}`),
        el("span", { class: "pos" }, `TP ${num(t.take_profit)}`)),
      el("div", { class: "row muted" }, `Risk ~${money(Math.abs(px - t.stop) * t.units)} · alerted ${hhmm(t.alerted_at)} UTC`)));
  }
  drawTradeLines(s.active);

  const closed = $("closed");
  closed.replaceChildren();
  if (!s.closed.length) closed.append(el("tr", {}, el("td", { colspan: 6, class: "empty" }, "No closed trades yet.")));
  for (const t of s.closed) {
    closed.append(el("tr", {},
      el("td", {}, `#${t.id}`), el("td", {}, t.side), el("td", {}, num(t.fill)), el("td", {}, num(t.exit)),
      el("td", { class: cls(t.pnl) }, money(t.pnl, true)), el("td", {}, t.close_reason || "")));
  }
}

/* ---------------- backtest ---------------- */
function verdictBadge(v) {
  const kind = v.startsWith("CANDIDATE") ? "candidate" : v.startsWith("REJECT") ? "reject" : "insufficient";
  return el("span", { class: `verdict ${kind}`, title: v }, v.replace(/ \(.*\)$/, ""));
}

function renderBacktest(b) {
  const body = $("bt-rows");
  if (!b.available) return;
  $("bt-meta").textContent =
    `${b.trading_days} trading days · ${b.bars.toLocaleString()} bars · walk-forward ${b.train_days}/${b.test_days}` +
    `${b.walk_forward_ran ? "" : " (not enough days yet)"} · run ${b.generated_at.slice(0, 16).replace("T", " ")} UTC`;
  body.replaceChildren();
  for (const r of b.rows) {
    const td = (v, c = "") => el("td", { class: c }, v);
    body.append(el("tr", {},
      td(r.strategy), td(r.trades), td(money(r.net_usd, true), cls(r.net_usd)),
      td(money(r.exp_usd, true), cls(r.exp_usd)),
      td(r.win == null ? "—" : `${Math.round(r.win * 100)}%`), td(num(r.pf)),
      td(r["max_dd%"] == null ? "—" : `${num(r["max_dd%"])}%`),
      td(money(r["exp@2x"], true), cls(r["exp@2x"])),
      td(r.vs_random_pct == null ? "—" : `${r.vs_random_pct}%`),
      td(r.oos_trades), td(money(r.oos_exp, true), cls(r.oos_exp)),
      el("td", {}, verdictBadge(r.verdict))));
  }
}

/* ---------------- data health ---------------- */
function renderHealth(h) {
  const stats = [
    ["Bars", h.bars.toLocaleString()],
    ["Trading days", h.trading_days],
    ["Missing minutes", h.missing_in_session.toLocaleString()],
    ["Newest bar", h.end ? `${h.end.slice(0, 16).replace("T", " ")}` : "—"],
    ["Price revisions", h.revisions.price],
    ["Volume-only revisions", h.revisions.volume_only],
  ];
  const dl = $("health");
  dl.replaceChildren(...stats.map(([k, v]) => el("div", {}, el("dt", {}, k), el("dd", {}, v))));
  $("health-meta").textContent = h.start ? `since ${h.start.slice(0, 10)}` : "no data";

  const body = $("revisions");
  body.replaceChildren();
  const rows = [];
  for (const r of h.revisions.recent_price) {
    for (const f of ["open", "high", "low", "close"]) {
      if (r[`old_${f}`] !== r[`new_${f}`]) rows.push([r.time.slice(0, 16).replace("T", " "), f, r[`old_${f}`], r[`new_${f}`]]);
    }
  }
  if (!rows.length) body.append(el("tr", {}, el("td", { colspan: 3, class: "empty" }, "None.")));
  for (const [t, f, a, b] of rows.slice(0, 12)) {
    const d = b - a;
    body.append(el("tr", {}, el("td", {}, t), el("td", {}, f),
      el("td", { class: cls(d) }, `${num(a, 3)} → ${num(b, 3)} (${d > 0 ? "+" : ""}${num(d, 3)})`)));
  }
}

/* ---------------- journal ---------------- */
function summarize(e) {
  // Older journal lines hold Python repr strings instead of objects; show those as-is.
  const t = e.trade, d = e.decision;
  if (typeof t === "string" || typeof d === "string") return String(t ?? d);
  if (t) return `#${t.id} ${t.side} ${t.status}${t.pnl != null ? ` P&L ${num(t.pnl)}` : ""}`;
  if (d) return d.allowed ? "approved" : `rejected: ${(d.reasons || []).join("; ")}`;
  if (e.reason) return e.reason;
  return "";
}

function renderJournal(items) {
  const ul = $("journal");
  ul.replaceChildren();
  if (!items.length) ul.append(el("li", { class: "empty" }, "No journal entries yet."));
  for (const e of items) {
    ul.append(el("li", {},
      el("time", {}, hhmm(e.ts)),
      el("div", {}, el("div", { class: "ev" }, e.event.replaceAll("_", " ")), el("div", { class: "detail" }, summarize(e)))));
  }
}

/* ---------------- loop ---------------- */
async function refresh() {
  const jobs = [
    getJSON("/api/status").then(renderStatus),
    loadChart(),
    getJSON("/api/backtest").then(renderBacktest),
    getJSON("/api/health").then(renderHealth),
    getJSON("/api/journal?limit=60").then(renderJournal),
  ];
  const results = await Promise.allSettled(jobs);
  const failed = results.filter((r) => r.status === "rejected");
  failed.forEach((f) => console.error(f.reason));
  $("updated").textContent = failed.length
    ? `${failed.length} panel(s) failed to update · ${new Date().toISOString().slice(11, 19)} UTC`
    : `Updated ${new Date().toISOString().slice(11, 19)} UTC · refreshes every ${REFRESH_MS / 1000}s`;
}

function tick() {
  $("clock").textContent = `${new Date().toISOString().slice(11, 19)} UTC`;
}

document.querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".seg button").forEach((x) => x.classList.toggle("on", x === b));
  rangeMinutes = Number(b.dataset.min);
  loadChart().catch(console.error);
}));

initChart();
tick();
setInterval(tick, 1000);
refresh();
setInterval(refresh, REFRESH_MS);
