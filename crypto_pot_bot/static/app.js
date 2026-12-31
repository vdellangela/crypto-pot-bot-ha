const $ = id => document.getElementById(id);
const fmt = n => "$" + Number(n || 0).toLocaleString("en-AU", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const fmtSigned = n => { const v = Number(n || 0); return (v >= 0 ? "+" : "-") + fmt(Math.abs(v)); };
const fmtP = n => { const v = Number(n || 0); return v !== 0 && Math.abs(v) < 1 ? "$" + v.toPrecision(4) : fmt(v); };

// --- Australian date/time helpers (DD/MM/YYYY) ---
const pad2 = n => String(n).padStart(2, "0");
const daysAgoIso = days => {
  const d = new Date(Date.now() - days * 86400000);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
};
const fmtDateAU = iso => {
  if (!iso) return "–";
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return `${m[3]}/${m[2]}/${m[1]}`;
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : `${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}/${d.getFullYear()}`;
};
const fmtShortAU = iso => {
  if (!iso) return "–";
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return `${m[3]}/${m[2]}`;
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : `${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}`;
};
const fmtDateTimeAU = iso => {
  if (!iso) return "–";
  const d = new Date(iso);
  if (isNaN(d)) return fmtDateAU(iso);
  return `${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}/${d.getFullYear()} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
};
const fmtTimeShortAU = iso => {
  const d = new Date(iso);
  return isNaN(d) ? String(iso).slice(11, 16) : `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
};
const parseAUDate = str => {
  const s = String(str || "").trim();
  let y, m, d;
  let mAU = s.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})$/);
  let mISO = s.match(/^(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})$/);
  if (mAU) { d = +mAU[1]; m = +mAU[2]; y = +mAU[3]; }
  else if (mISO) { y = +mISO[1]; m = +mISO[2]; d = +mISO[3]; }
  else return null;
  if (m < 1 || m > 12 || d < 1 || d > 31 || y < 2010 || y > 2100) return null;
  const dt = new Date(y, m - 1, d);
  if (dt.getFullYear() !== y || dt.getMonth() !== m - 1 || dt.getDate() !== d) return null;
  return `${y}-${pad2(m)}-${pad2(d)}`;
};
const bindAUDateInput = el => {
  if (!el) return;
  el.addEventListener("input", () => {
    const digits = el.value.replace(/\D/g, "").slice(0, 8);
    if (el.value.includes("-") && /^\d{4}-/.test(el.value)) return;
    let out = digits;
    if (digits.length > 4) out = `${digits.slice(0, 2)}/${digits.slice(2, 4)}/${digits.slice(4)}`;
    else if (digits.length > 2) out = `${digits.slice(0, 2)}/${digits.slice(2)}`;
    if (out !== el.value) el.value = out;
  });
};

const setField = (id, val) => { const el = $(id); if (el && document.activeElement !== el) el.value = val; };
const PAL = ["#f7931a","#627eea","#b083f0","#3fb950","#e3b341","#f85149","#58a6ff","#39c5cf","#ff7eb6","#7ee787"];
const coinColor = c => c === "CASH" ? "#8b98a5" : PAL[[...c].reduce((a, ch) => a + ch.charCodeAt(0), 0) % PAL.length];

let lastData = null;
let chartMode = localStorage.getItem("potChartMode") || "live";

function drawChart(canvas, series, opts = {}) {
  const dpr = devicePixelRatio || 1, W = canvas.clientWidth, H = canvas.clientHeight;
  if (W < 10 || H < 10) return null;
  canvas.width = W * dpr; canvas.height = H * dpr;
  const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr); ctx.clearRect(0, 0, W, H);
  const padL = 62, padR = 14, padT = 14, padB = 26, iw = W - padL - padR, ih = H - padT - padB;
  let min = Infinity, max = -Infinity, n = 0;
  series.forEach(s => s.points.forEach(p => {
    if (isFinite(p.v)) { min = Math.min(min, p.v); max = Math.max(max, p.v); }
    n = Math.max(n, s.points.length);
  }));
  if (!isFinite(min) || n === 0) {
    ctx.fillStyle = "#8b98a5"; ctx.font = "13px sans-serif";
    ctx.fillText("No chart data yet", padL, H / 2);
    return null;
  }
  if (opts.zeroBase) min = Math.min(min, 0);
  const span = (max - min) || Math.max(1, Math.abs(max) * 0.05);
  min -= span * .08; max += span * .08;
  const X = i => padL + iw * (n <= 1 ? 0.5 : i / (n - 1));
  const Y = v => padT + ih - (v - min) / (max - min) * ih;
  ctx.strokeStyle = "#22304d"; ctx.fillStyle = "#8b98a5"; ctx.font = "11px sans-serif";
  const dec = (max - min) < 2 ? 2 : (max - min) < 20 ? 1 : 0;
  for (let g = 0; g <= 4; g++) {
    const v = min + (max - min) * g / 4, y = Y(v);
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + iw, y); ctx.stroke();
    ctx.fillText(opts.money === false ? v.toFixed(dec) : "$" + v.toFixed(dec), 4, y + 4);
  }
  const labels = series[0].points;
  const ticks = n <= 1 ? [0] : [0, .25, .5, .75, 1];
  ticks.forEach(f => {
    const i = Math.floor((n - 1) * f);
    if (labels[i]) ctx.fillText(String(labels[i].label || labels[i].t), X(i) - 16, H - 6);
  });
  series.forEach(s => {
    ctx.strokeStyle = s.color; ctx.fillStyle = s.color; ctx.lineWidth = 2;
    if (s.points.length === 1) {
      const y = Y(s.points[0].v);
      ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(padL + iw, y); ctx.stroke();
      ctx.setLineDash([]);
      ctx.beginPath(); ctx.arc(X(0), y, 4.5, 0, Math.PI * 2); ctx.fill();
    } else {
      ctx.beginPath();
      s.points.forEach((p, i) => i ? ctx.lineTo(X(i), Y(p.v)) : ctx.moveTo(X(i), Y(p.v)));
      ctx.stroke();
    }
  });
  return { X, Y, iw, padL };
}

function drawDonut(canvas, segs, totalVal) {
  const dpr = devicePixelRatio || 1, W = canvas.clientWidth, H = canvas.clientHeight;
  if (W < 10 || H < 10) return;
  canvas.width = W * dpr; canvas.height = H * dpr;
  const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr); ctx.clearRect(0, 0, W, H);
  const cx = W / 2, cy = H / 2, r = Math.min(W, H) / 2 - 10, inner = r * 0.62;
  if (!totalVal || !segs.length) {
    ctx.strokeStyle = "#22304d"; ctx.lineWidth = r - inner;
    ctx.beginPath(); ctx.arc(cx, cy, (r + inner) / 2, 0, Math.PI * 2); ctx.stroke();
    ctx.fillStyle = "#8b98a5"; ctx.font = "12px sans-serif"; ctx.textAlign = "center";
    ctx.fillText("Empty pot", cx, cy + 4);
    return;
  }
  let ang = -Math.PI / 2;
  segs.forEach(s => {
    const slice = (s.v / totalVal) * Math.PI * 2;
    ctx.beginPath();
    ctx.arc(cx, cy, (r + inner) / 2, ang, ang + slice);
    ctx.strokeStyle = s.color;
    ctx.lineWidth = r - inner;
    ctx.stroke();
    ang += slice;
  });
  ctx.fillStyle = "#e6edf3"; ctx.textAlign = "center";
  ctx.font = "700 15px Segoe UI, sans-serif";
  ctx.fillText(fmt(totalVal), cx, cy + 2);
  ctx.fillStyle = "#8b98a5"; ctx.font = "11px sans-serif";
  ctx.fillText("Total pot", cx, cy + 18);
}

function chartHover(canvas, geom, series, boxEl, opts) {
  if (!geom || !series.length || !series[0].points.length) {
    canvas.onmousemove = null; canvas.onmouseleave = null;
    return;
  }
  const box = boxEl || $("hoverBox");
  canvas.onmousemove = e => {
    const r = canvas.getBoundingClientRect(), x = e.clientX - r.left;
    const n = series[0].points.length;
    let i = n <= 1 ? 0 : Math.round((x - geom.padL) / geom.iw * (n - 1));
    i = Math.max(0, Math.min(n - 1, i));
    box.classList.remove("hidden");
    const lines = [series[0].points[i].t];
    series.forEach(s => {
      const pt = s.points[i];
      if (!pt) return;
      if (opts && opts.money === false) {
        const diff = pt.v - 100;
        lines.push(`${s.name}: ${pt.v.toFixed(1)} (${diff >= 0 ? "+" : ""}${diff.toFixed(1)}%)`);
      } else {
        lines.push(`${s.name}: ${fmt(pt.v)}`);
      }
    });
    if (opts && opts.showGain && series.length >= 2 && series[0].points[i] && series[1].points[i]) {
      const gain = series[0].points[i].v - series[1].points[i].v;
      const base = series[1].points[i].v;
      const pct = base > 0 ? (gain / base * 100).toFixed(2) : "0.00";
      lines.push(`Gain vs cash: ${fmtSigned(gain)} (${gain >= 0 ? "+" : ""}${pct}%)`);
    }
    box.textContent = lines.join("\n");
    box.style.left = Math.min(Math.max(8, x + 14), Math.max(10, r.width - 210)) + "px";
    box.style.top = "12px";
    drawChart(canvas, series, opts || {});
    const ctx = canvas.getContext("2d");
    ctx.strokeStyle = "#58a6ff55"; ctx.beginPath(); ctx.moveTo(geom.X(i), 14);
    ctx.lineTo(geom.X(i), canvas.clientHeight - 26); ctx.stroke();
    series.forEach(s => {
      if (s.points[i]) {
        ctx.fillStyle = s.color; ctx.beginPath();
        ctx.arc(geom.X(i), geom.Y(s.points[i].v), 4, 0, 7); ctx.fill();
      }
    });
  };
  canvas.onmouseleave = () => { box.classList.add("hidden"); drawChart(canvas, series, opts || {}); };
}

async function api(path, opts) {
  const r = await fetch(path.replace(/^\//, ""), opts);  // relative: works under HA ingress too
  return r.json();
}

function renderCharts(d) {
  const snaps = d.snapshots || [];
  const replay = d.replay_series || [];
  const useLive = chartMode === "live";

  document.querySelectorAll("#chartModeSeg .seg-btn").forEach(b =>
    b.classList.toggle("active", b.dataset.cmode === chartMode));

  if (useLive) {
    $("mainChartDesc").textContent = "Real-time simulated equity curve from your live paper snapshots vs total contributed cash (hover for exact gain).";
    $("breakdownDesc").textContent = "Live per-coin value across your simulation snapshots (white = total pot, grey = cash).";
    $("mainLegend").innerHTML = `<span class="sw" style="background:#58a6ff"></span>Live portfolio <span class="sw" style="background:#8b98a5"></span>Cash put in`;

    if (snaps.length) {
      $("emptyHint").style.display = "none";
      const liveSeries = [
        {name: "Live portfolio", color: "#58a6ff", points: snaps.map(p => ({t: fmtDateTimeAU(p.ts), label: fmtTimeShortAU(p.ts), v: p.value}))},
        {name: "Cash put in", color: "#8b98a5", points: snaps.map(p => ({t: fmtDateTimeAU(p.ts), label: fmtTimeShortAU(p.ts), v: d.cum_contributed}))},
      ];
      const g = drawChart($("mainChart"), liveSeries, {zeroBase: false});
      chartHover($("mainChart"), g, liveSeries, $("hoverBox"), {zeroBase: false, showGain: true});

      const lastH = snaps[snaps.length - 1].holdings_usd || {};
      const coinNames = [...new Set(snaps.flatMap(p => Object.keys(p.holdings_usd || {})))];
      const ranked = coinNames.sort((a, b) => (lastH[b] || 0) - (lastH[a] || 0)).slice(0, 8);
      const pseries = [
        {name: "TOTAL pot", color: "#e6edf3", points: snaps.map(p => ({t: fmtDateTimeAU(p.ts), label: fmtTimeShortAU(p.ts), v: p.value}))},
        {name: "Cash", color: "#8b98a5", points: snaps.map(p => ({t: fmtDateTimeAU(p.ts), label: fmtTimeShortAU(p.ts), v: p.cash}))},
        ...ranked.map(c => ({name: c, color: coinColor(c), points: snaps.map(p => ({t: fmtDateTimeAU(p.ts), label: fmtTimeShortAU(p.ts), v: (p.holdings_usd || {})[c] || 0}))})),
      ];
      const pg = drawChart($("portfolioChart"), pseries, {zeroBase: true});
      chartHover($("portfolioChart"), pg, pseries, $("hoverBox2"), {zeroBase: true});
      $("portfolioLegend").innerHTML = ranked.map(c =>
        `<span class="sw" style="background:${coinColor(c)}"></span>${c}: ${fmt(lastH[c] || 0)}`).join("") +
        `<span class="sw" style="background:#8b98a5"></span>Cash: ${fmt(snaps[snaps.length - 1].cash)}`;
    } else {
      $("emptyHint").style.display = "block";
      drawChart($("mainChart"), [], {});
      drawChart($("portfolioChart"), [], {});
      $("portfolioLegend").textContent = "Waiting for first simulation snapshot.";
    }
  } else {
    $("mainChartDesc").textContent = "Day-by-day strategy backtest (signals on closed candles, fills at NEXT candle open net of fees+slippage, no look-ahead, no historical news) vs benchmarks bought at contribution-day open.";
    $("breakdownDesc").textContent = "Each coloured line is the simulated value of that coin inside your pot day by day (white = total pot, grey = cash).";
    $("mainLegend").innerHTML = `<span class="sw" style="background:#58a6ff"></span>Bot strategy <span class="sw" style="background:#8b98a5"></span>Cash put in <span class="sw" style="background:#e3b341"></span>Hold basket <span class="sw" style="background:#f7931a"></span>Hold BTC`;
    $("emptyHint").style.display = replay.length ? "none" : "block";
    if (replay.length) {
      const mainSeries = [
        {name: "Bot strategy", color: "#58a6ff", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.value}))},
        {name: "Cash put in", color: "#8b98a5", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.cash_in}))},
        {name: "Hold basket", color: "#e3b341", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.basket_hold ?? p.btc_hold}))},
        {name: "DCA into BTC (contribution dates)", color: "#f7931a", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.btc_hold}))},
      ];
      const g = drawChart($("mainChart"), mainSeries, {zeroBase: replay.length > 1});
      chartHover($("mainChart"), g, mainSeries, $("hoverBox"), {zeroBase: replay.length > 1, showGain: true});

      const lastH = replay[replay.length - 1].holdings_usd || {};
      const ranked = Object.entries(lastH).sort((a, b) => b[1] - a[1]);
      const top = ranked.slice(0, 8).map(([c]) => c), rest = ranked.slice(8).map(([c]) => c);
      const hasOther = replay.some(p => rest.some(c => (p.holdings_usd || {})[c] > 0));
      const pseries = [
        {name: "TOTAL pot", color: "#e6edf3", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.value}))},
        {name: "Cash", color: "#8b98a5", points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: p.cash}))},
        ...top.map(c => ({name: c, color: coinColor(c), points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: (p.holdings_usd || {})[c] || 0}))})),
      ];
      if (hasOther) pseries.push({name: "Other rotated coins", color: "#a371f7",
        points: replay.map(p => ({t: fmtDateAU(p.date), label: fmtShortAU(p.date), v: rest.reduce((s, c) => s + ((p.holdings_usd || {})[c] || 0), 0)}))});
      const pg = drawChart($("portfolioChart"), pseries, {zeroBase: true});
      chartHover($("portfolioChart"), pg, pseries, $("hoverBox2"), {zeroBase: true});
      $("portfolioLegend").innerHTML = ranked.map(([c, v]) =>
        `<span class="sw" style="background:${coinColor(c)}"></span>${c}: ${fmt(v)}`).join("") +
        `<span class="sw" style="background:#8b98a5"></span>Cash: ${fmt(replay[replay.length - 1].cash)}`;
    } else {
      $("portfolioLegend").textContent = "Add a contribution to see the historical per-coin breakdown.";
    }
  }
}

function sidePill(side, reason) {
  const r = String(reason || "").toUpperCase();
  const isStop = side === "SELL" && r.includes("STOP");
  const cls = side === "BUY" ? "buy" : (isStop ? "stop" : "sell");
  const label = isStop ? "STOP" : side;
  return `<span class="side-pill ${cls}">${label}</span>`;
}

function renderLiveLog(d) {
  const el = $("liveLog"); if (!el) return;
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const lines = [];
  const push = (ts, tag, cls, msg) => lines.push({ts: String(ts || ""), tag, cls, msg});
  const nowTs = new Date().toISOString();
  const rg = d.regime || {};
  const rgLabel = rg.label || "scanning…";
  const rgScale = rg.scale != null ? rg.scale : 1;
  push(nowTs, rgScale === 0 ? "WARN" : "INFO", rgScale === 0 ? "warn" : "info",
       `Regime: ${rgLabel} (breadth ${rg.breadth != null ? Math.round(rg.breadth*100)+"%" : "–"}, scale ${rgScale})`);
  (d.alerts || []).forEach(a => push(a.ts, String(a.kind || "alert").toUpperCase().slice(0, 6), a.kind === "stop" ? "stop" : "warn", `${a.coin ? a.coin + " · " : ""}${a.message || ""}`));
  (d.data_skips || []).forEach(a => push(a.ts, "SKIP", "skip", `${a.coin ? a.coin + " · " : ""}${a.message || ""}`));
  (d.trades || []).slice(0, 18).forEach(t => {
    const isStop = t.side === "SELL" && String(t.reason || "").toUpperCase().includes("STOP");
    const tag = isStop ? "STOP" : t.side;
    const cls = t.side === "BUY" ? "buy" : (isStop ? "stop" : "sell");
    const pnl = t.realized_pnl != null ? ` · P&L ${fmtSigned(t.realized_pnl)}` : "";
    push(t.ts, tag, cls, `${t.coin} ${fmt(t.usd)} @ ${fmtP(t.price)}${pnl}${t.reason ? " · " + t.reason : ""}`);
  });
  (d.cooldowns || []).forEach(c => push(nowTs, "WAIT", "skip", `${c.coin} stop cooldown until ${fmtDateAU(c.until)}`));
  lines.sort((a, b) => b.ts.localeCompare(a.ts));
  el.innerHTML = lines.slice(0, 40).map(l => {
    const t = l.ts ? l.ts.slice(11, 19) : "--:--:--";
    return `<div class="log-line"><span class="log-ts">${esc(t)}</span><span class="log-tag ${l.cls}">${esc(l.tag)}</span><span class="log-msg">${esc(l.msg)}</span></div>`;
  }).join("") || `<div class="muted">No events yet — waiting for next poll.</div>`;
}

function renderTradeRows(trades) {
  const sideF = $("tradeSideFilter").value || "ALL";
  const coinF = $("tradeCoinFilter").value || "ALL";
  const filtered = trades.filter(t =>
    (sideF === "ALL" || t.side === sideF) &&
    (coinF === "ALL" || t.coin === coinF));
  $("tradeTable").querySelector("tbody").innerHTML =
    filtered.map(t => `<tr>
      <td>${fmtDateTimeAU(t.ts)}</td>
      <td><strong>${t.coin}</strong></td>
      <td>${sidePill(t.side, t.reason)}</td>
      <td>${fmt(t.usd)}</td>
      <td class="muted">${fmt(t.fee || 0)}</td>
      <td>${t.qty}</td>
      <td>${fmtP(t.price)}</td>
      <td class="${t.realized_pnl == null ? "muted" : (t.realized_pnl >= 0 ? "pos" : "neg")}">${t.realized_pnl == null ? "–" : fmtSigned(t.realized_pnl)}</td>
      <td class="muted">${t.reason || ""}</td>
    </tr>`).join("") || '<tr><td colspan="9" class="muted">No matching paper trades.</td></tr>';
}

function updateFeePreview() {
  const bf = parseFloat($("buyFeePct").value || 0);
  const sf = parseFloat($("sellFeePct").value || 0);
  const sl = parseFloat($("slippagePct").value || 0);
  const tot = (bf + sf + 2 * sl).toFixed(2);
  $("feeHurdlePreview").innerHTML = `<strong>Round-trip cost hurdle: ${tot}%</strong> (${bf.toFixed(2)}% buy fee + ${sf.toFixed(2)}% sell fee + ${sl.toFixed(2)}% slippage per side ×2). Slippage is also charged in fill prices (buys pay up, sells receive less) in both replay and paper trading.`;
}

function renderAlerts(d) {
  const el = $("alertsList"); if (!el) return;
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const rows = [...(d.alerts || []).map(a => ({...a, tag: a.kind})),
                ...(d.data_skips || []).map(a => ({...a, tag: "data_skip"}))]
    .sort((a, b) => String(b.ts).localeCompare(String(a.ts))).slice(0, 20);
  el.innerHTML = rows.length
    ? rows.map(a => `<div><strong>${esc(a.tag)}</strong> ${a.coin ? esc(a.coin) + " " : ""}${esc(a.message)} <span class="muted">(${esc(String(a.ts).slice(0, 19).replace("T", " "))})</span></div>`).join("")
    : "No alerts yet. Stops, kill-switch trips, failed scans and >15 min without a successful poll appear here (and optionally at $POT_BOT_WEBHOOK_URL).";
  const ks = d.kill_switch || {};
  $("killSwitchNote").textContent = ks.tripped
    ? `⛔ Drawdown kill switch TRIPPED (${ks.dd_pct}% ≥ ${ks.dd_limit_pct}% limit) — new buys blocked until manual reset via POST /api/kill-switch/reset.`
    : (ks.dd_limit_pct == null
      ? "Kill switch status unavailable — the running server predates this feature; restart python app.py."
      : `Kill switch: armed at ${ks.dd_limit_pct}% time-weighted drawdown (0% = off).`);
}

async function refresh() {
  let d; try { d = await api("api/overview"); } catch (e) { $("errorBox").textContent = "server unreachable"; return; }
  lastData = d; const st = d.settings, sim = st.simulation_on === "1";
  $("simToggle").classList.toggle("on", sim); $("simToggle").setAttribute("aria-checked", sim);
  $("simState").textContent = sim ? "ON" : "OFF"; $("simState").className = sim ? "pos" : "neg";
  const ld = $("liveDot"); if (ld) ld.className = "live-dot " + (sim ? "on" : "off");
  const hr = $("hdrRegime");
  if (hr) {
    const rg = d.regime || {};
    const sc = rg.scale;
    if (sc === 0) { hr.className = "regime-chip off"; hr.textContent = "RISK-OFF · CASH"; }
    else if (sc != null && sc < 1) { hr.className = "regime-chip mid"; hr.textContent = "MIXED REGIME"; }
    else { hr.className = "regime-chip on"; hr.textContent = "RISK-ON"; }
  }
  $("botStatus").textContent = sim ? "monitoring & paper-trading" : "paused — simulation off";
  $("pollCount").textContent = d.poll_count; $("source").textContent = d.source || "–";
  $("lastUpdated").textContent = fmtDateTimeAU(new Date().toISOString());
  $("modeReason").textContent = d.mode_reason || "";
  $("errorBox").textContent = d.last_error || "";
  renderAlerts(d);
  renderLiveLog(d);

  setField("pollSelect", st.poll_seconds); setField("watchlist", st.watchlist);
  setField("maxPer", st.max_per_coin); setField("reserve", st.cash_reserve);
  setField("allocMode", st.allocation_mode || "auto"); setField("maxPicks", st.max_picks || 5);
  setField("buyFeePct", st.buy_fee_pct || "0.10"); setField("sellFeePct", st.sell_fee_pct || "0.10");
  setField("slippagePct", st.slippage_pct || "0.10"); setField("driftBandPct", st.drift_band_pct || "8");
  setField("newsEnabled", st.news_enabled ?? "1");
  updateFeePreview();

  // KPI 1: Live simulation pot
  const ps = d.paper_stats || {};
  $("kLive").textContent = fmt(d.paper.value);
  $("kLivePnl").innerHTML = d.cum_contributed > 0
    ? `<span class="${(ps.net_pnl||0) >= 0 ? "pos" : "neg"}">${fmtSigned(ps.net_pnl)} (${(ps.net_pnl_pct||0) >= 0 ? "+" : ""}${ps.net_pnl_pct || 0}%)</span> vs ${fmt(d.cum_contributed)} put in`
    : "Add a contribution to start";
  const kCash = $("kCash");
  if (kCash) kCash.textContent = fmt(d.paper.cash);
  const cashPct = d.paper.value > 0 ? Math.round(d.paper.cash / d.paper.value * 100) : 100;
  $("kLiveDetail").textContent = `Invested ${fmt(d.paper.invested)} (${100 - cashPct}%) · ${cashPct}% cash`;
  const pd0 = d.pos_details || [];
  const maxPk = parseInt(st.max_picks || 5, 10);
  const kpc = $("kPosCount"); if (kpc) kpc.textContent = `${pd0.length} / ${maxPk}`;
  const opm = $("openPosMeta"); if (opm) opm.textContent = `${pd0.length} / ${maxPk} max`;

  // KPI 2: Net gain & fees breakdown
  $("kNetAfterFees").innerHTML = `<span class="${(ps.net_after_exit_fees||0)>=0?"pos":"neg"}">${fmtSigned(ps.net_after_exit_fees)}</span>`;
  $("kGainSplit").innerHTML = `Unrealized <span class="${(ps.unrealized_pnl||0)>=0?"pos":"neg"}">${fmtSigned(ps.unrealized_pnl)}</span> · Realized <span class="${(ps.realized_pnl||0)>=0?"pos":"neg"}">${fmtSigned(ps.realized_pnl)}</span>`;
  $("kFeesPaid").textContent = `Fees paid: ${fmt(ps.total_fees)} across ${ps.trade_count || 0} trades (net after exit fee shown above)`;

  // KPI 3 & 4: Strategy backtest (replay) & benchmarks
  const s = d.replay_summary || {};
  const firstDate = d.contributions.length ? fmtDateAU(d.contributions[0].date) : null;
  const sameDayOnly = d.replay_series.length <= 1 && firstDate;
  $("kValue").textContent = d.replay_series.length ? fmt(s.final_value) : "–";
  $("kPnl").innerHTML = sameDayOnly
    ? `<span class="muted">Same-day deposit (${firstDate})</span>`
    : (d.replay_series.length
        ? `<span class="${s.pnl >= 0 ? "pos" : "neg"}">${fmtSigned(s.pnl)} (${s.pnl_pct}%)</span> since ${firstDate}`
        : "No contributions");
  const annTxt = s.ann_return_pct == null ? "ann. n/a (<365d)" : `ann. ${s.ann_return_pct}%`;
  const synthWarn = (s.synthetic_coins && s.synthetic_coins.length)
    ? ` ⚠ Synthetic close-only candles: ${s.synthetic_coins.join(",")} (OHLCV indicators disabled)` : "";
  const univNote = s.assumptions && s.assumptions.universe_note ? ` Universe: ${s.assumptions.universe_note}` : "";
  $("kReplayMeta").textContent = sameDayOnly
    ? "Use Pot & What-If (e.g. 90d ago) to backtest past dates"
    : (d.replay_series.length ? `TW return ${s.total_return_pct ?? s.pnl_pct}% · ${annTxt} · Sharpe ${s.sharpe_ratio ?? "–"} · Sortino ${s.sortino_ratio ?? "–"} · Max DD ${s.max_drawdown_pct ?? 0}% · ${s.trade_count ?? 0} trades · fees ${fmt(s.total_fees)} · slippage ${fmt(s.total_slippage_usd)} · turnover ${fmt(s.turnover_usd)} · invested ${s.time_invested_pct ?? "–"}% of time · next-open fills, no news in replay${synthWarn}${univNote}` : "");

  $("kBtc").textContent = d.replay_series.length ? fmt(s.basket_hold ?? s.btc_hold) : "–";
  $("kBtcDiff").textContent = d.replay_series.length
    ? `DCA into BTC: ${fmt(s.btc_hold)} · Strategy vs Basket: ${fmtSigned((s.final_value||0)-((s.basket_hold ?? s.btc_hold)||0))}`
    : "";
  $("kPutIn").textContent = `Total put in: ${fmt(d.cum_contributed)}${firstDate ? ` (first: ${firstDate})` : ""}`;

  renderCharts(d);

  // Portfolio allocation donut, split bar, and detailed holdings table
  const hu = d.paper.holdings_usd || {}, liveVal = d.paper.value || 0;
  const segs = Object.entries(hu).sort((a, b) => b[1] - a[1]).map(([c, v]) => ({label: c, v, color: coinColor(c)}));
  if (d.paper.cash > 0.01) segs.push({label: "CASH", v: d.paper.cash, color: "#8b98a5"});
  drawDonut($("donutChart"), segs, liveVal);
  $("splitBar").innerHTML = liveVal > 0 ? segs.map(s =>
    `<div style="width:${(s.v/liveVal*100).toFixed(1)}%;background:${s.color}" title="${s.label} ${fmt(s.v)}">${(s.v/liveVal*100)>=6 ? `${s.label} ${(s.v/liveVal*100).toFixed(0)}%` : ""}</div>`).join("")
    : `<div style="width:100%;background:#22304d;color:#8b98a5">empty pot</div>`;
  $("splitLegend").textContent = segs.map(s => `${s.label} ${fmt(s.v)} (${liveVal ? (s.v/liveVal*100).toFixed(1) : 0}%)`).join(" · ");

  const pd = d.pos_details || [];
  const cpw = $("compactPosWrap");
  if (cpw) {
    cpw.innerHTML = pd.length
      ? `<table><thead><tr><th>Coin</th><th>Entry</th><th>Live</th><th>Stop</th><th>P&amp;L</th></tr></thead><tbody>` +
        pd.map(h => {
          const stopCls = h.stop_dist_pct <= 4 ? "neg" : (h.stop_dist_pct <= 8 ? "warn" : "muted");
          return `<tr>
            <td><span class="sw" style="background:${coinColor(h.coin)}"></span><strong>${h.coin}</strong></td>
            <td>${fmtP(h.entry)}</td>
            <td>${fmtP(h.price)}</td>
            <td class="${stopCls}">${fmtP(h.stop_price)}</td>
            <td class="${h.unrealized_pnl>=0?"pos":"neg"}">${fmtSigned(h.unrealized_pnl)}<br><span style="font-size:10.5px">${h.unrealized_pnl_pct>=0?"+":""}${h.unrealized_pnl_pct}%</span></td>
          </tr>`;
        }).join("") + `</tbody></table>`
      : `<p class="muted" style="padding:18px 0">100% cash (${fmt(d.paper.cash)}) — no open positions right now.</p>`;
  }
  const totCost = pd.reduce((a, h) => a + (h.cost_usd || 0), 0);
  const totUpnl = pd.reduce((a, h) => a + (h.unrealized_pnl || 0), 0);
  const totUpnlPct = totCost > 0 ? (totUpnl / totCost * 100) : 0;
  $("holdingsTable").innerHTML = pd.length
    ? `<table><thead><tr><th>Coin</th><th>Qty</th><th>Avg Entry</th><th>Live Price (24h)</th><th>Value</th><th>% Pot</th><th>Unrealized Gain (net)</th><th>Stop-Loss</th></tr></thead><tbody>` +
      pd.map(h => {
        const chg24 = (d.evals[h.coin] || {}).change24h;
        const chgHtml = chg24 != null ? ` <span class="${chg24>=0?"pos":"neg"}" style="font-size:11px">(${chg24>=0?"+":""}${chg24.toFixed(1)}%)</span>` : "";
        const stopCls = h.stop_dist_pct <= 4 ? "neg" : (h.stop_dist_pct <= 8 ? "warn" : "muted");
        return `<tr>
          <td><span class="sw" style="background:${coinColor(h.coin)}"></span><strong>${h.coin}</strong></td>
          <td>${h.qty}</td>
          <td>${fmtP(h.entry)}</td>
          <td>${fmtP(h.price)}${chgHtml}</td>
          <td>${fmt(h.value)}</td>
          <td>${h.weight_pct}%</td>
          <td class="${h.unrealized_pnl>=0?"pos":"neg"}">${fmtSigned(h.unrealized_pnl)} (${h.unrealized_pnl_pct>=0?"+":""}${h.unrealized_pnl_pct}%)</td>
          <td class="${stopCls}">${fmtP(h.stop_price)} (−${Math.abs(h.stop_dist_pct)}%)</td>
        </tr>`;
      }).join("") +
      (d.paper.cash > 0.01 ? `<tr><td><span class="sw" style="background:#8b98a5"></span><strong>CASH</strong></td><td>–</td><td>–</td><td>–</td><td>${fmt(d.paper.cash)}</td><td>${liveVal ? (d.paper.cash/liveVal*100).toFixed(1) : 0}%</td><td class="muted">dry powder</td><td class="muted">–</td></tr>` : "") +
      `<tr class="tot-row"><td colspan="4">Total Open Positions (${pd.length})</td><td>${fmt(d.paper.invested)}</td><td>${liveVal ? (d.paper.invested/liveVal*100).toFixed(1) : 0}%</td><td class="${totUpnl>=0?"pos":"neg"}">${fmtSigned(totUpnl)} (${totUpnlPct>=0?"+":""}${totUpnlPct.toFixed(2)}%)</td><td class="muted">–</td></tr>` +
      `</tbody></table>`
    : `<p class="muted">No coins held right now (100% cash: ${fmt(d.paper.cash)}). Click "Scan &amp; rebalance now" or wait for next check.</p>`;

  const maxCoin = segs.filter(s => s.label !== "CASH").sort((a, b) => b.v - a.v)[0];
  if (maxCoin && liveVal > 0) {
    const pct = maxCoin.v / liveVal * 100;
    $("riskNote").innerHTML = pct > 50
      ? `<span class="neg">⚠ Concentration: ${maxCoin.label} is ${pct.toFixed(0)}% of pot (above 50% high-conviction cap).</span>`
      : `<span class="pos">✓ Risk-managed: largest position ${maxCoin.label} at ${pct.toFixed(0)}% · ${liveVal ? Math.round(d.paper.invested/liveVal*100) : 0}% invested, ${liveVal ? Math.round(d.paper.cash/liveVal*100) : 0}% cash reserve.</span>`;
  } else $("riskNote").textContent = "";

  const cds = d.cooldowns || [];
  $("cooldownNote").innerHTML = cds.length
    ? `⏳ <strong>Stop-loss cooldown (7d):</strong> ${cds.map(x => `${x.coin} until ${fmtDateAU(x.until)}`).join(", ")}`
    : "";

  // Recent movements on main Portfolio tab (last 8 trades)
  const recent = (d.trades || []).slice(0, 8);
  $("recentMovementsWrap").innerHTML = recent.length
    ? `<table><thead><tr><th>When</th><th>Coin</th><th>Side</th><th>Gross $</th><th>Fee $</th><th>Price</th><th>Realized P&amp;L</th><th>Why</th></tr></thead><tbody>` +
      recent.map(t => `<tr>
        <td>${fmtDateTimeAU(t.ts)}</td>
        <td><strong>${t.coin}</strong></td>
        <td>${sidePill(t.side, t.reason)}</td>
        <td>${fmt(t.usd)}</td>
        <td class="muted">${fmt(t.fee || 0)}</td>
        <td>${fmtP(t.price)}</td>
        <td class="${t.realized_pnl == null ? "muted" : (t.realized_pnl >= 0 ? "pos" : "neg")}">${t.realized_pnl == null ? "–" : fmtSigned(t.realized_pnl)}</td>
        <td class="muted">${t.reason || ""}</td>
      </tr>`).join("") + `</tbody></table>`
    : `<p class="muted">No movements yet — trades will appear here as the bot buys or sells.</p>`;

  // Contributions
  $("contribSummary").textContent = d.contributions.length
    ? `${d.contributions.length} deposit(s) · Total ${fmt(d.cum_contributed)}`
    : "";
  $("contribTable").querySelector("tbody").innerHTML =
    d.contributions.map(c => `<tr><td>${fmtDateAU(c.date)}</td><td>${fmt(c.amount)}</td><td><button class="del" data-del="${c.id}">✕</button></td></tr>`).join("") || '<tr><td colspan="3" class="muted">none yet</td></tr>';
  document.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => { await api("api/contributions/" + b.dataset.del, {method: "DELETE"}); refresh(); });

  // Trade stats strip + filters + full ledger
  const wr = ps.win_rate_pct !== null && ps.win_rate_pct !== undefined ? `${ps.win_rate_pct}% (${ps.win_count}W/${ps.loss_count}L)` : "–";
  $("tradeStatsStrip").innerHTML = `
    <div class="stat-pill"><span>Trades</span><strong>${ps.trade_count || 0}</strong> (${ps.buy_count||0}B / ${ps.sell_count||0}S)</div>
    <div class="stat-pill"><span>Total Volume</span><strong>${fmt(ps.total_volume)}</strong></div>
    <div class="stat-pill"><span>Total Fees Paid</span><strong class="neg">${fmt(ps.total_fees)}</strong></div>
    <div class="stat-pill"><span>Realized P&amp;L</span><strong class="${(ps.realized_pnl||0)>=0?"pos":"neg"}">${fmtSigned(ps.realized_pnl)}</strong></div>
    <div class="stat-pill"><span>Closed Win Rate</span><strong>${wr}</strong></div>`;

  const coinSel = $("tradeCoinFilter");
  const prevCoin = coinSel.value;
  const tradedCoins = [...new Set((d.trades || []).map(t => t.coin))].sort();
  coinSel.innerHTML = `<option value="ALL">All coins</option>` + tradedCoins.map(c => `<option value="${c}">${c}</option>`).join("");
  if (tradedCoins.includes(prevCoin)) coinSel.value = prevCoin;
  renderTradeRows(d.trades || []);

  // Fee hurdle calculation for signals & picks
  const feeTotNum = parseFloat(st.buy_fee_pct || 0.1) + parseFloat(st.sell_fee_pct || 0.1) + 2 * parseFloat(st.slippage_pct || 0.1);
  const feeTot = feeTotNum.toFixed(2);

  // Signal cards
  $("signalCards").innerHTML = d.coins.map(cn => {
    const e = d.evals[cn] || {}, sc = e.score || 0;
    const cls = e.action === "BUY" ? "buy" : (e.action === "HOLD" ? "hold" : "sell");
    const pct = Math.round((sc + 1) / 2 * 100);
    const isPick = (d.picks || []).some(pk => pk.coin === cn);
    const est = e.estimate_7d_pct || 0, conf = e.confidence || 0;
    const netEst = est * (0.5 + 0.5 * conf) - feeTotNum;
    const hurdleBadge = netEst > 0
      ? `<span class="pill buy" title="Confidence-adjusted 7d estimate clears ${feeTot}% round-trip fees">Net +${netEst.toFixed(2)}% &gt; fees</span>`
      : `<span class="pill warn" title="Expected move does not clear ${feeTot}% buy+sell+slippage">Below ${feeTot}% fee hurdle</span>`;
    return `<div class="card"><div><span class="coin">${cn}${isPick ? ' <span title="Active auto-pick">★</span>' : ""}</span> <span class="pill ${cls}">${e.action || "HOLD"}</span> ${hurdleBadge}</div>
      <div style="font-size:20px;margin-top:4px">${fmtP(e.price || d.prices[cn])} <span class="${(e.change24h||0)>=0?"pos":"neg"}" style="font-size:13px">${(e.change24h||0).toFixed(1)}% 24h</span></div>
      <div class="meter"><i style="width:${pct}%;background:${sc>=0.35?'#3fb950':sc<=-0.35?'#f85149':'#58a6ff'}"></i></div>
      <div class="muted">score ${sc} · RSI ${e.rsi ?? "–"} · ADX ${e.adx ?? "–"} · ATR ${e.atr_daily_pct ?? e.atr_pct ?? "–"}% · 7d ${e.change7d ?? "–"}%</div>
      <div class="muted">📰 news ${e.news_score >= 0 ? "+" : ""}${e.news_score ?? 0} (${e.news_count ?? 0}) · est. 7d <span class="${est>=0?"pos":"neg"}">${est >= 0 ? "+" : ""}${est}%</span> (conf ${e.confidence ?? "–"})</div>
      ${(e.headlines && e.headlines[0]) ? `<div class="muted">🗞 <a href="${e.headlines[0].link}" target="_blank" rel="noopener" style="color:#8ab4f8">${e.headlines[0].title.slice(0,80)}</a></div>` : ""}
      <ul>${(e.reasons || []).map(r => `<li>${r}</li>`).join("")}</ul></div>`;
  }).join("");

  // Regime banner + Bot picks
  const reg = d.regime;
  $("regimeBanner").innerHTML = reg
    ? `<strong>Market Regime:</strong> ${reg.label} · Breadth: ${(reg.breadth*100).toFixed(0)}% positive · Budget scale: ${(reg.scale*100).toFixed(0)}%`
    : "Market regime will appear after first scan.";

  const picks = d.picks || [];
  const lastScanStr = d.picks_at ? new Date(d.picks_at * 1000).toLocaleString("en-AU", {day:"2-digit", month:"2-digit", year:"numeric", hour:"2-digit", minute:"2-digit", hour12:false}) : "";
  $("picksMeta").textContent = st.allocation_mode === "auto"
    ? `Scanned ${d.universe_count} liquid coins · hurdle ${feeTot}% round-trip (buy + sell + slippage) · drift band ${st.drift_band_pct || 8}%${lastScanStr ? " · Last scan " + lastScanStr : ""}`
    : "Auto-pick is OFF — bot uses only your watchlist. Switch in Settings.";
  $("picksTableWrap").innerHTML = picks.length
    ? `<table><thead><tr><th>#</th><th>Coin</th><th>Target %</th><th>Price</th><th>24h%</th><th>7d%</th><th>Signal</th><th>News</th><th>Est. 7d (net of ${feeTot}% fees)</th><th>Timing &amp; Stop</th><th>Why / top story</th></tr></thead><tbody>` +
      picks.map((pk, i) => `<tr><td>${i+1}</td><td><strong>${pk.coin}</strong></td><td>${(pk.weight*100).toFixed(0)}%</td><td>${fmtP(pk.price)}</td><td class="${pk.change24h>=0?"pos":"neg"}">${pk.change24h}%</td><td class="${pk.price_change_7d>=0?"pos":"neg"}">${pk.price_change_7d}%</td><td>${pk.score} (${pk.action})</td><td>${pk.news_score>=0?"+":""}${pk.news_score} · ${pk.news_count}</td><td class="${pk.net_expected_7d_pct>=0?"pos":"neg"}">${pk.net_expected_7d_pct>=0?"+":""}${pk.net_expected_7d_pct}%<br><span class="muted">gross ${pk.estimate_7d_pct>=0?"+":""}${pk.estimate_7d_pct}% · conf ${pk.confidence}</span></td><td class="muted">${pk.timing || ""}${pk.stop_pct ? `<br>stop ≈ −${pk.stop_pct}%` : ""}${pk.adx ? `<br>ADX ${pk.adx}` : ""}</td><td class="muted">${pk.reasons.join(" · ")}${pk.headlines && pk.headlines[0] ? `<br>🗞 <a href="${pk.headlines[0].link}" target="_blank" rel="noopener" style="color:#8ab4f8">${pk.headlines[0].title.slice(0,90)}</a>` : ""}</td></tr>`).join("") +
      `</tbody></table>` + (picks[0] && picks[0].dca_fallback ? `<p class="muted">No coin cleared the fee hurdle strongly — DCA floor mode: small positions in least-bad coins, rest stays cash.</p>` : "")
    : `<p class="muted">${st.allocation_mode === "auto"
        ? (d.regime ? `No picks — bot is holding 100% cash. Regime: ${d.regime.label}. It deploys cash when breadth recovers or an entry clears the ${feeTot}% fee hurdle.` : "Scanning market…")
        : "Auto-pick is off — picks panel inactive in watchlist mode."}</p>`;

  // Normalized 30d price chart with legend & hover
  const norm = await api("api/prices-norm?days=30");
  const normSeries = Object.entries(norm).map(([c, pts]) => ({
    name: c, color: coinColor(c),
    points: pts.map(p => {
      const iso = new Date(p.t).toISOString().slice(0, 10);
      return {t: fmtDateAU(iso), label: fmtShortAU(iso), v: p.v};
    }),
  }));
  $("priceLegend").innerHTML = normSeries.map(ns => `<span class="sw" style="background:${ns.color}"></span>${ns.name}`).join(" ");
  const ng = drawChart($("priceChart"), normSeries, {money: false});
  chartHover($("priceChart"), ng, normSeries, $("priceHover"), {money: false});
}

async function scanNow(btn) {
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = "Scanning…";
  try { await api("api/scan-now", {method: "POST"}); await refresh(); }
  finally { btn.disabled = false; btn.textContent = old; }
}

$("scanNowBtn").onclick = () => scanNow($("scanNowBtn"));
$("scanNowBtn2").onclick = () => scanNow($("scanNowBtn2"));
$("viewAllTradesBtn").onclick = () => applyTab("trades");
$("tradeSideFilter").onchange = () => lastData && renderTradeRows(lastData.trades || []);
$("tradeCoinFilter").onchange = () => lastData && renderTradeRows(lastData.trades || []);
["buyFeePct", "sellFeePct", "slippagePct"].forEach(id => $(id).addEventListener("input", updateFeePreview));

document.querySelectorAll("#chartModeSeg .seg-btn").forEach(b => b.onclick = () => {
  chartMode = b.dataset.cmode;
  localStorage.setItem("potChartMode", chartMode);
  if (lastData) renderCharts(lastData);
});

$("simToggle").onclick = async () => {
  const cur = lastData && lastData.settings.simulation_on === "1";
  await api("api/settings", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({simulation_on: cur ? "0" : "1"})}); refresh();
};

$("cTodayBtn").onclick = () => { $("date").value = fmtDateAU(daysAgoIso(0)); };
$("addBtn").onclick = async () => {
  const amount = parseFloat($("amt").value);
  const date = parseAUDate($("date").value || fmtDateAU(daysAgoIso(0)));
  if (!amount || amount <= 0) return alert("Enter a valid USD amount");
  if (!date) return alert("Enter date in DD/MM/YYYY format (e.g. 23/12/2026)");
  await api("api/contributions", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({amount, date})});
  $("amt").value = ""; refresh();
};
$("demoBtn").onclick = async () => { if (!confirm("Replace ALL contributions and paper history with a $1,000 demo from 90 days ago?")) return; await api("api/demo", {method: "POST"}); refresh(); };
$("resetPaperBtn").onclick = async () => { if (!confirm("Reset the paper account to your total contributions (clears paper trades)?")) return; await api("api/reset-paper", {method: "POST"}); refresh(); };
$("saveSettings").onclick = async () => {
  await api("api/settings", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({
      poll_seconds: $("pollSelect").value,
      watchlist: $("watchlist").value.toUpperCase(),
      max_per_coin: $("maxPer").value,
      cash_reserve: $("reserve").value,
      allocation_mode: $("allocMode").value,
      max_picks: $("maxPicks").value,
      buy_fee_pct: $("buyFeePct").value,
      sell_fee_pct: $("sellFeePct").value,
      slippage_pct: $("slippagePct").value,
      drift_band_pct: $("driftBandPct").value,
      news_enabled: $("newsEnabled").value,
    })});
  refresh();
};

async function runWhatIf() {
  const amount = parseFloat($("wAmt").value);
  const date = parseAUDate($("wDate").value);
  if (!amount || amount <= 0) return alert("Enter a valid USD amount");
  if (!date) return alert("Enter date in DD/MM/YYYY format (e.g. 24/09/2026)");
  const btn = $("whatifBtn"), old = btn.textContent;
  btn.disabled = true; btn.textContent = "Simulating…";
  $("whatifOut").textContent = "Fetching historical candles and running day-by-day replay…";
  try {
    const r = await api("api/whatif", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({amount, date})});
    if (r.error) { $("whatifOut").innerHTML = `<span class="neg">${r.error}</span>`; return; }
    const s = r.summary || {};
    if (!r.series || !r.series.length) {
      $("whatifOut").innerHTML = `<span class="neg">No candle history on or after ${fmtDateAU(date)}. Choose a past date within the last 365 days.</span>`;
      $("whatifCards").innerHTML = ""; $("whatifHoldings").innerHTML = ""; $("whatifLegend").innerHTML = "";
      drawChart($("whatifChart"), [], {});
      return;
    }
    $("whatifOut").innerHTML = `<strong>${fmt(amount)} on ${fmtDateAU(date)} → ${fmt(s.final_value)} today</strong>`;
    $("whatifCards").innerHTML = `
      <div class="stat-pill"><span>Bot Net Gain</span><strong class="${s.pnl>=0?"pos":"neg"}">${fmtSigned(s.pnl)} (${s.pnl_pct}%)</strong></div>
      <div class="stat-pill"><span>Hold Basket</span><strong>${fmt(s.basket_hold ?? s.btc_hold)}</strong></div>
      <div class="stat-pill"><span>Hold BTC</span><strong>${fmt(s.btc_hold)}</strong></div>
      <div class="stat-pill"><span>Fees Modelled</span><strong>${fmt(s.total_fees)}</strong> (${s.trade_count || 0} trades)</div>
      <div class="stat-pill"><span>Slippage Est.</span><strong>${fmt(s.total_slippage_usd)}</strong></div>
      <div class="stat-pill"><span>Win Rate</span><strong>${s.win_rate_pct ?? "–"}%</strong> (avg win ${fmt(s.avg_winning_trade_usd)} / avg loss ${fmt(s.avg_losing_trade_usd)})</div>
      <div class="stat-pill"><span>Sharpe / Sortino</span><strong>${s.sharpe_ratio ?? "–"} / ${s.sortino_ratio ?? "–"}</strong></div>
      <div class="stat-pill"><span>Max Drawdown</span><strong>${s.max_drawdown_pct ?? 0}%</strong></div>` +
      (s.assumptions ? `<p class="muted" style="width:100%">Execution: ${s.assumptions.execution}. News in replay: ${s.assumptions.news_in_replay ? "yes" : "no (disabled — no historical news data)"}. ${s.assumptions.universe_note || ""}${s.synthetic_coins && s.synthetic_coins.length ? ` ⚠ Synthetic candles: ${s.synthetic_coins.join(",")}` : ""}</p>` : "");

    const last = r.series[r.series.length - 1] || {}, fh = Object.entries(last.holdings_usd || {}).sort((a, b) => b[1] - a[1]);
    const ever = {};
    r.series.forEach(p => Object.entries(p.holdings_usd || {}).forEach(([c, v]) => { ever[c] = Math.max(ever[c] || 0, v); }));
    const rotated = Object.entries(ever).sort((a, b) => b[1] - a[1]);
    $("whatifHoldings").innerHTML = `<h3>It would hold today</h3>` +
      (fh.length ? `<table><thead><tr><th>Coin</th><th>Value today</th><th>% of pot</th><th>Peak value</th></tr></thead><tbody>` +
        fh.map(([c, v]) => `<tr><td><span class="sw" style="background:${coinColor(c)}"></span><strong>${c}</strong></td><td>${fmt(v)}</td><td>${s.final_value ? (v/s.final_value*100).toFixed(1) : 0}%</td><td class="muted">${fmt(ever[c])}</td></tr>`).join("") +
        `<tr><td><strong>Cash</strong></td><td>${fmt(last.cash)}</td><td>${s.final_value ? (last.cash/s.final_value*100).toFixed(1) : 0}%</td><td class="muted">—</td></tr></tbody></table>` +
        `<p class="muted">Rotated through: ${rotated.map(([c,v])=>`${c} (peak ${fmt(v)})`).join(", ")}.</p>`
        : (rotated.length
            ? `<p class="muted">Currently <strong>100% cash (${fmt(last.cash)})</strong> — bot exited to cash during market risk-off to ${((s.final_value ?? last.cash) >= (s.cash_in ?? amount) ? "protect gains" : "limit losses")}.<br>Rotated through earlier: ${rotated.map(([c,v])=>`${c} (peak ${fmt(v)})`).join(", ")}.</p>`
            : `<p class="muted">It would have held cash the whole period (no coin cleared the fee/risk hurdle).</p>`));
    const wSeries = [
      {name:"Bot total", color:"#58a6ff", points: r.series.map(p=>({t:fmtDateAU(p.date), label:fmtShortAU(p.date), v:p.value}))},
      {name:"Hold basket", color:"#e3b341", points: r.series.map(p=>({t:fmtDateAU(p.date), label:fmtShortAU(p.date), v:p.basket_hold ?? p.btc_hold}))},
      {name:"Hold BTC", color:"#f7931a", points: r.series.map(p=>({t:fmtDateAU(p.date), label:fmtShortAU(p.date), v:p.btc_hold}))},
      ...fh.slice(0, 5).map(([c]) => ({name: c, color: coinColor(c), points: r.series.map(p=>({t:fmtDateAU(p.date), label:fmtShortAU(p.date), v:(p.holdings_usd||{})[c]||0}))})),
    ];
    $("whatifLegend").innerHTML = wSeries.map(ws => `<span class="sw" style="background:${ws.color}"></span>${ws.name}`).join(" ");
    const wg = drawChart($("whatifChart"), wSeries, {zeroBase: r.series.length > 1});
    chartHover($("whatifChart"), wg, wSeries, $("whatifHover"), {zeroBase: r.series.length > 1, showGain: false});
  } catch (e) {
    $("whatifOut").innerHTML = `<span class="neg">Failed to run what-if: ${e.message || "server unreachable"}</span>`;
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}

$("whatifBtn").onclick = runWhatIf;
const _rfBtn = $("refreshNowBtn");
if (_rfBtn) _rfBtn.onclick = () => refresh();
document.querySelectorAll(".w-preset").forEach(b => b.onclick = () => {
  $("wDate").value = fmtDateAU(daysAgoIso(parseInt(b.dataset.days, 10)));
  runWhatIf();
});

bindAUDateInput($("date"));
bindAUDateInput($("wDate"));
$("date").value = fmtDateAU(daysAgoIso(0));
$("wDate").value = fmtDateAU(daysAgoIso(90));

// ---- tabs ----
let activeTab = localStorage.getItem("potTab") || "portfolio";
function applyTab(tab, redraw = true) {
  activeTab = tab; localStorage.setItem("potTab", tab);
  document.querySelectorAll("#tabbar .tab").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll("[data-panel]").forEach(el => { el.hidden = el.dataset.panel !== tab; });
  if (redraw) requestAnimationFrame(() => lastData && refresh());
}
document.querySelectorAll("#tabbar .tab").forEach(b =>
  b.onclick = () => applyTab(b.dataset.tab));
applyTab(activeTab, false);

refresh();
setInterval(() => {
  if (lastData && lastData.next_in > 0) { lastData.next_in--; $("countdown").textContent = lastData.next_in + "s"; }
}, 1000);
setInterval(refresh, 10000);
addEventListener("resize", () => lastData && renderCharts(lastData));
