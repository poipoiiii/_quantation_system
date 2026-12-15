/* Quanty 看板 — 审计底稿世界：每个数字带来源代号，缺口永久留痕。
   路由：账户收益率 / K 线购买 / 模拟盘 / 实盘 / 模型训练计划 / 研究底账 / 远程投放。
   模拟盘与实盘是两个独立视图与两条独立接口，前端不混用状态。 */
"use strict";

const SVG = {
  check: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8.6l3.2 3L13 5.2"/></svg>',
  cross: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>',
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const S = {
  overview: null,
  market: null,
  paper: null,
  live: null,
  altcoin: null,
  altAt: 0, // 最近一次收到山寨异动数据的本地时刻，用于兜底轮询
  altPoll: null,
  altDetail: "", // 明细弹窗当前展示的标的（或成交 ts）；空 = 弹窗关闭
  altDetailKind: "", // "pos" 持仓明细 | "fill" 成交明细 | "history" 本次重置后全部成交
  altHistory: null, // 历史明细缓存（按需拉 /api/altcoin/fills）
  altChartEvery: Number(localStorage.getItem("quanty.alt.chart")) || 3, // 持仓图刷新间隔（秒）
  altChartIv: localStorage.getItem("quanty.alt.interval") || "1m", // 持仓图周期
  altChartAt: 0,
  altChartCache: {},
  altChartData: {}, // 非 1m 周期的 K 线缓存（按需拉 REST）
  altChartPending: {},
  altClockTimer: null,
  altPollAt: 0,
  altSplitResize: false, // 窗口 resize 监听只挂一次：视图重建后仍指向当前的 #alt-grid
  optimize: null,
  upload: null,
  upBusy: false,
  upWindowBound: false,
  marks: {},
  draft: { symbol: "BTCUSDT", side: "BUY", quantity: "0.001", order_type: "MARKET", limit_price: "", confirm: "" },
  poll: null,
  current: "account",
  paperMode: "chart", // 模拟盘的展示方式：表格 / 图表（默认图表）
  boardBook: localStorage.getItem("quanty.board.book") === "paper" ? "paper" : "live", // 大屏默认看实盘
  signal: null,
  ladder: null, // 持仓敞口的上一帧位置，用于逐帧平移而不是跳变
  ladderFull: false,
  ladderMore: { long: false, short: false }, // 每组默认只展开前 5 笔，其余折叠成「+N 笔」
  fillsSig: "",
  schedSig: "",
};

/* ---- 格式化 ---- */

function fmtMoney(v) {
  if (v == null || Number.isNaN(v)) return "—";
  const sign = v > 0 ? "+" : "";
  return sign + (Math.abs(v) >= 1 ? v.toFixed(2) : v.toFixed(4));
}
const fmtUsd = (v) => (v == null ? "—" : fmtMoney(v) + " USDT");
const fmtLevel = (v) => (v == null ? "—" : Math.abs(v) >= 1 ? v.toFixed(2) : v.toFixed(4));
// 实盘账户只有十几 USDT：两位小数会把 10.061 和 10.067 显示成同一个数，
// 看着就是「数字一直不动」。小于 100 USDT 时给三位。
const lvUsd = (v) => {
  if (v == null || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  return `${n.toFixed(Math.abs(n) < 100 ? 3 : 2)} USDT`;
};

// 大屏每 2 秒收一次推送，直接 innerHTML= 会让里面的入场动画重播一遍：
// 内容没变就不碰 DOM，数字变了才重绘（阶梯图的点位移画也因此只在真正移动时出现）。
const _painted = new WeakMap();
function paintHtml(el, html) {
  if (!el) return;
  if (_painted.get(el) === html) return;
  _painted.set(el, html);
  el.innerHTML = html;
}
const fmtPct = (v) => (v == null ? "—" : (v > 0 ? "+" : "") + (v * 100).toFixed(2) + "%");
// 数量去掉尾随零：0.640000 在手机一列里纯粹占位，有效位一个不少
const fmtQty = (v) => {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  const s = (Math.abs(n) >= 1 ? n.toFixed(4) : n.toFixed(6)).replace(/0+$/, "").replace(/\.$/, "");
  return s === "" || s === "-" ? "0" : s;
};
// 固定宽度 "YYYY-MM-DD HH:mm:ss"：zh-CN 不加前导零会让日期段长度不定，
// 各处统一用 slice(11) 取时间时会把 16:52 切成 6:52，看着像时区错了。
const BJ_FMT = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const bjDateTime = (ms) => {
  const p = {};
  BJ_FMT.formatToParts(new Date(ms)).forEach((x) => {
    p[x.type] = x.value;
  });
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
};
const bjDay = (ms) => bjDateTime(ms).slice(0, 10);
const signOf = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "flat");
// 面板里的成句（对账、告警）用缩写标的：手机上一行只放得下二十几个字
const shortSym = (s) => String(s || "").replace(/USDT$/, "");
const esc = (s) =>
  String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts) {
  const res = await fetch(path, opts);
  let data = null;
  try {
    data = await res.json();
  } catch (_) {
    data = null;
  }
  if (!res.ok) {
    const detail = data && (data.detail || data.message);
    throw new Error(typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : `HTTP ${res.status}`);
  }
  return data;
}

/* ---- 共用片段 ---- */

function stamp(text) {
  return `<span class="stamp">${esc(text)}</span>`;
}
function emptyBox(html) {
  return `<div class="empty">${html}</div>`;
}
function refTag(ref, ok = true) {
  return `<span class="verify${ok ? "" : " verify-bad"}">${ok ? SVG.check : SVG.cross}<span class="ref">${esc(ref)}</span></span>`;
}
function chip(state, text) {
  if (state === "done") return `<span class="state-chip" data-state="done">${SVG.check}${esc(text || "已核对")}</span>`;
  if (state === "empty") return `<span class="state-chip" data-state="empty">${SVG.cross}${esc(text || "缺口")}</span>`;
  return `<span class="state-chip" data-state="unimplemented">${esc(text || "未实现")}</span>`;
}
function heroNum({ value, label, sign = "flat", ref, verified = true, sub = false, unitNote = "" }) {
  const verify = ref
    ? `<span class="verify${verified ? "" : " verify-bad"}">${verified ? SVG.check : SVG.cross}<span class="ref">${esc(ref)}</span></span>`
    : "";
  return `
    <div class="hero-num${sub ? " sub" : ""}" data-sign="${sign}">
      <span class="value">${value}</span>
      <span class="label">${esc(label)} ${verify}${unitNote ? `<span class="unit-note">${esc(unitNote)}</span>` : ""}</span>
    </div>`;
}

function setAccountBadge(acc) {
  const badge = $("#account-badge");
  if (!acc) return;
  if (acc.connected) {
    badge.textContent = "账户已连接";
    badge.dataset.state = "on";
  } else {
    badge.textContent = acc.error ? "账户读取失败" : "账户未连接";
    badge.dataset.state = acc.error ? "error" : "off";
  }
}

/* ---- 图表（纯 SVG，细线规；未闭合 K 线由后端剔除） ---- */

function candleChart(candles) {
  if (!candles || !candles.length) {
    return emptyBox(`行情快照为空，未生成图表${stamp("缺口")}`);
  }
  const W = 1000;
  const H = 320;
  const padL = 8;
  const padR = 78;
  const padT = 12;
  const padB = 22;
  const volH = 50;
  const gap = 16;
  const priceH = H - padT - padB - volH - gap;
  const n = candles.length;

  let hi = -Infinity;
  let lo = Infinity;
  let vmax = 0;
  for (const c of candles) {
    hi = Math.max(hi, c[2]);
    lo = Math.min(lo, c[3]);
    vmax = Math.max(vmax, c[5]);
  }
  const margin = (hi - lo) * 0.06 || 1;
  hi += margin;
  lo -= margin;
  const step = (W - padL - padR) / n;
  const bodyW = Math.max(1.2, Math.min(8, step * 0.62));
  const x = (i) => padL + step * (i + 0.5);
  const y = (p) => padT + ((hi - p) / (hi - lo)) * priceH;
  const vy = (v) => padT + priceH + gap + volH - (v / (vmax || 1)) * volH;
  const px = (p) => Number(p).toFixed(p >= 1000 ? 1 : p >= 100 ? 2 : p >= 1 ? 4 : 6);

  const grid = [];
  for (let g = 0; g <= 4; g += 1) {
    const price = lo + ((hi - lo) * g) / 4;
    const gy = y(price).toFixed(1);
    grid.push(
      `<line x1="${padL}" y1="${gy}" x2="${W - padR}" y2="${gy}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>` +
        `<text x="${W - padR + 8}" y="${Number(gy) + 3.5}" class="axis">${px(price)}</text>`
    );
  }

  const last = candles[n - 1][4];
  const lastY = y(last).toFixed(1);
  const lastLine =
    `<line x1="${padL}" y1="${lastY}" x2="${W - padR}" y2="${lastY}" stroke="var(--ink-2)" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>` +
    `<text x="${W - padR + 8}" y="${Number(lastY) + 3.5}" class="axis axis-last">${px(last)}</text>`;

  const marks = candles
    .map((c, i) => {
      const [t, o, h, l, close, v] = c;
      const up = close >= o;
      const color = up ? "var(--ok)" : "var(--bad)";
      const cx = x(i);
      const bw = Math.max(1, bodyW);
      const top = y(Math.max(o, close));
      const bottom = y(Math.min(o, close));
      const bh = Math.max(1, bottom - top);
      const wick = `<line x1="${cx.toFixed(1)}" y1="${y(h).toFixed(1)}" x2="${cx.toFixed(1)}" y2="${y(l).toFixed(1)}" stroke="${color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`;
      const body = up
        ? `<rect x="${(cx - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" fill="var(--paper)" stroke="${color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`
        : `<rect x="${(cx - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" fill="${color}" stroke="${color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`;
      const vbar = `<rect x="${(cx - bw / 2).toFixed(1)}" y="${vy(v).toFixed(1)}" width="${bw.toFixed(1)}" height="${(padT + priceH + gap + volH - vy(v)).toFixed(1)}" fill="var(--line-strong)" opacity="0.55"/>`;
      const tip = `${bjDateTime(t)}  开 ${px(o)}  高 ${px(h)}  低 ${px(l)}  收 ${px(close)}  量 ${Number(v).toFixed(2)}`;
      return `<g><title>${esc(tip)}</title>${wick}${body}${vbar}</g>`;
    })
    .join("");

  const labels = [0, Math.floor(n / 2), n - 1]
    .map((i) => {
      const anchor = i === 0 ? "start" : i === n - 1 ? "end" : "middle";
      return `<text x="${x(i).toFixed(1)}" y="${H - 6}" text-anchor="${anchor}" class="axis">${bjDay(candles[i][0]).slice(5)}</text>`;
    })
    .join("");

  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="K 线图，共 ${n} 根已闭合 K 线">
    <line x1="${padL}" y1="${padT + priceH + gap}" x2="${W - padR}" y2="${padT + priceH + gap}" stroke="var(--line-strong)" stroke-width="1" vector-effect="non-scaling-stroke"/>
    ${grid.join("")}${lastLine}${marks}${labels}
  </svg>`;
}

/* ---- 下单票据 ---- */

function ticketHTML(mode) {
  const isLive = mode === "live";
  const isDraft = mode === "draft";
  const d = S.draft;
  return `
  <form class="ticket" data-ticket="${mode}" autocomplete="off">
    <div class="ticket-grid">
      <label class="field"><span>标的</span><input name="symbol" class="mono" value="${esc(d.symbol)}" spellcheck="false"></label>
      <div class="field"><span>方向</span>
        <div class="seg" role="group" aria-label="方向">
          <button type="button" class="seg-btn${d.side === "BUY" ? " is-on" : ""}" data-side="BUY">买入 / 多</button>
          <button type="button" class="seg-btn${d.side === "SELL" ? " is-on" : ""}" data-side="SELL">卖出 / 空</button>
        </div>
      </div>
      <label class="field"><span>数量（币）</span><input name="quantity" class="mono" inputmode="decimal" value="${esc(d.quantity)}"></label>
      <label class="field"><span>类型</span>
        <select name="order_type" class="mono">
          <option value="MARKET"${d.order_type === "MARKET" ? " selected" : ""}>MARKET</option>
          ${isLive ? "" : `<option value="LIMIT"${d.order_type === "LIMIT" ? " selected" : ""}>LIMIT</option>`}
        </select>
      </label>
      <label class="field" data-limit-field${isLive || d.order_type === "MARKET" ? " hidden" : ""}><span>限价（USDT）</span><input name="limit_price" class="mono" inputmode="decimal" value="${esc(d.limit_price)}"></label>
      ${isLive ? `<label class="field"><span>确认串（如 BTCUSDT:BUY）</span><input name="confirm" class="mono" value="${esc(d.confirm)}" spellcheck="false"></label>` : ""}
    </div>
    <div class="ticket-read mono">
      <span>标记价 <b data-mark>—</b></span>
      <span>估算名义 <b data-notional>—</b> USDT</span>
      <span>费用 <b data-fee>—</b></span>
      <span>最小名义 5 · ${isLive ? "单笔上限 20" : "演练不设上限"}</span>
    </div>
    <div class="ticket-actions">
      ${
        isDraft
          ? `<span class="annot">草稿不执行；用下方按钮带到对应账本，模拟与实盘互不相通。</span>`
          : `<button class="btn${isLive ? " btn-danger" : ""}" type="submit">${isLive ? "提交实盘市价单" : "写入模拟成交"}</button>
             <span class="annot">${isLive ? "交易所实际成交，扣真实资金" : "按标记价立即成交，手续费照扣"}</span>`
      }
      <span class="ticket-note" data-ticket-note></span>
    </div>
    <pre class="receipt mono" data-receipt hidden></pre>
  </form>`;
}

function ticketValues(form) {
  return {
    symbol: ($('[name="symbol"]', form).value || "").trim().toUpperCase(),
    side: $(".seg-btn.is-on", form)?.dataset.side || "BUY",
    quantity: Number($('[name="quantity"]', form).value || 0),
    order_type: $('[name="order_type"]', form).value,
    limit_price: $('[name="limit_price"]', form) ? Number($('[name="limit_price"]', form).value || 0) : null,
    confirm: $('[name="confirm"]', form) ? $('[name="confirm"]', form).value.trim().toUpperCase() : "",
  };
}

function updateTicketReadout(form) {
  const v = ticketValues(form);
  const mode = form.dataset.ticket;
  const mark = S.marks[v.symbol];
  const price = v.order_type === "LIMIT" && v.limit_price > 0 ? v.limit_price : mark;
  const markEl = $("[data-mark]", form);
  const notionalEl = $("[data-notional]", form);
  const feeEl = $("[data-fee]", form);
  if (markEl) markEl.textContent = mark ? fmtLevel(mark) : "未读取";
  if (price && v.quantity > 0) {
    const notional = price * v.quantity;
    if (notionalEl) notionalEl.textContent = notional.toFixed(2);
    if (feeEl) feeEl.textContent = mode === "live" ? "以回执为准" : (notional * (S.paper?.fee_rate ?? 0.0005)).toFixed(4);
  } else {
    if (notionalEl) notionalEl.textContent = "—";
    if (feeEl) feeEl.textContent = "—";
  }
  const limitField = $("[data-limit-field]", form);
  if (limitField) limitField.hidden = v.order_type !== "LIMIT";
  const hint = $("[data-confirm-hint]", form);
  if (hint) hint.textContent = `${v.symbol}:${v.side}`;
}

function bindTicket(form, onSubmit) {
  const symInput = $('[name="symbol"]', form);
  if (symInput) {
    symInput.addEventListener("change", () => ensureMarks(symInput.value.trim().toUpperCase()));
  }
  $$(".seg-btn", form).forEach((btn) => {
    btn.addEventListener("click", () => {
      $$(".seg-btn", form).forEach((b) => b.classList.toggle("is-on", b === btn));
      updateTicketReadout(form);
    });
  });
  form.addEventListener("input", () => updateTicketReadout(form));
  form.addEventListener("change", () => updateTicketReadout(form));
  if (onSubmit) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const note = $("[data-ticket-note]", form);
      note.textContent = "提交中…";
      note.classList.remove("is-error");
      try {
        const receipt = await onSubmit(ticketValues(form), form);
        if (receipt) {
          const pre = $("[data-receipt]", form);
          pre.hidden = false;
          pre.textContent = JSON.stringify(receipt, null, 2);
        }
        note.textContent = "";
      } catch (err) {
        note.textContent = err.message;
        note.classList.add("is-error");
        const pre = $("[data-receipt]", form);
        pre.hidden = true;
      }
    });
  } else {
    form.addEventListener("submit", (e) => e.preventDefault());
  }
  updateTicketReadout(form);
}

/* ================= 账户收益率 ================= */

function accountLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>账户收益率</h1>
        <p class="view-sub">币安 U 本位账户 · 交易口径 = 已实现盈亏 + 资金费 + 手续费；日收益率 = 权益变化剔除转账</p>
      </div>
      <div class="view-refs"><span class="ref mono">A-01</span><span class="annot">源：/fapi/v2/account · /fapi/v1/income · data/meta/account_equity.jsonl</span></div>
    </header>
    <div id="acc-hero" class="hero"><div class="annot">读取账户中…</div></div>
    <div id="acc-annot" class="hero-annot"></div>
    <div id="acc-bars" class="bars"></div>
    <div id="acc-holdings" class="annot holdings"></div>
    <p id="acc-error" class="annot annot-error" hidden></p>
    <div class="block">
      <div class="block-head">
        <h2>日度底账</h2>
        <span class="annot">没有相邻两日权益快照的日子不计算收益率，标红色缺口</span>
      </div>
      <div id="acc-table"></div>
    </div>
  </section>`;
}

function renderAccount(acc) {
  const hero = $("#acc-hero");
  const bars = $("#acc-bars");
  const errEl = $("#acc-error");
  const holdings = $("#acc-holdings");
  const annot = $("#acc-annot");
  const table = $("#acc-table");
  if (!acc) return;
  setAccountBadge(acc);

  errEl.hidden = true;
  errEl.textContent = "";
  holdings.textContent = "";
  annot.textContent = "";

  if (!acc.connected) {
    if (acc.error) {
      errEl.hidden = false;
      errEl.textContent = acc.error;
    }
    hero.innerHTML = emptyBox(`${esc(acc.reason || "暂无账户数据")}${stamp("缺口")}`);
    bars.innerHTML = "";
    table.innerHTML = emptyBox("没有流水与权益快照，日度底账为空。");
    return;
  }

  const days = acc.days || [];
  const today = acc.today;
  const todayPnl = today ? today.pnl : 0;
  const todayRet = today ? today.return_pct : null;

  hero.innerHTML = [
    heroNum({ value: fmtUsd(todayPnl), label: today && today.pnl !== 0 ? "今日交易口径盈亏" : "今日暂无交易流水", sign: signOf(todayPnl), ref: acc.ref }),
    heroNum({ value: todayRet != null ? fmtPct(todayRet) : "—", label: "今日收益率", sign: todayRet != null ? signOf(todayRet) : "flat", ref: "A-02", verified: todayRet != null, sub: true, unitNote: todayRet != null ? "" : "权益快照不足" }),
    heroNum({ value: fmtLevel(acc.equity_usdt), label: "合约账户权益", ref: "A-03", sub: true, unitNote: "USDT" }),
    heroNum({ value: fmtMoney(acc.unrealized_usdt), label: "未实现盈亏", sign: signOf(acc.unrealized_usdt), ref: "A-04", sub: true }),
  ].join("");

  annot.innerHTML = `<span class="ref mono">${esc(acc.ref || "A-01")}</span><span>${esc(acc.scope || "")}</span>`;
  if (acc.clock_skew_ms != null && Math.abs(acc.clock_skew_ms) > 2000) {
    annot.innerHTML += `<span class="annot-warn">本机与交易所时钟偏差 ${Math.round(acc.clock_skew_ms / 1000)}s</span>`;
  }

  const posCount = (acc.positions || []).length;
  const posText = posCount
    ? acc.positions.map((p) => `${esc(p.symbol)} ${p.amount > 0 ? "多" : "空"} ${fmtQty(Math.abs(p.amount))}`).join(" · ")
    : "空仓";
  holdings.innerHTML = `可用 <span class="mono">${fmtLevel(acc.available_usdt)}</span> USDT · 持仓：${posText}
    · 权益快照 <span class="mono">${acc.snapshot_days}</span> 天${
      acc.snapshot_days < 2 ? `<span class="gap-note">收益率需连续两日权益快照${stamp("缺口")}</span>` : ""
    }`;

  const recent = days.slice(-14);
  if (!recent.length) {
    bars.innerHTML = "";
  } else {
    const maxAbs = Math.max(...recent.map((d) => Math.abs(d.pnl)), 1e-9);
    bars.innerHTML = recent
      .map((d) => {
        const h = Math.max(4, Math.round((Math.abs(d.pnl) / maxAbs) * 64));
        const label = d.return_pct != null ? fmtPct(d.return_pct) : fmtMoney(d.pnl);
        const tip = `${d.date} · 交易盈亏 ${fmtMoney(d.pnl)} USDT · 已实现 ${fmtMoney(d.realized)} · 资金费 ${fmtMoney(d.funding)} · 手续费 ${fmtMoney(d.commission)}${
          d.return_pct != null ? " · 日收益率 " + fmtPct(d.return_pct) : " · 无相邻权益快照，不计算收益率"
        }`;
        return `<div class="bar" data-sign="${signOf(d.pnl)}" title="${esc(tip)}">
          <span class="val">${label}</span>
          <div class="col" style="height:${h}px"></div>
          <span class="day">${esc(d.date.slice(5))}</span>
        </div>`;
      })
      .join("");
  }

  if (!days.length) {
    table.innerHTML = emptyBox("近 30 日无资金流水。");
    return;
  }
  const rows = [...days].reverse().map((d) => {
    const verified = d.return_pct != null;
    return `<tr>
      <td class="mono">${esc(d.date)}</td>
      <td class="mono" data-sign="${signOf(d.pnl)}">${fmtMoney(d.pnl)}</td>
      <td class="mono">${fmtMoney(d.realized)}</td>
      <td class="mono">${fmtMoney(d.funding)}</td>
      <td class="mono">${fmtMoney(d.commission)}</td>
      <td class="mono">${d.equity != null ? fmtLevel(d.equity) : "—"}</td>
      <td class="mono">${verified ? fmtPct(d.return_pct) : `<span class="miss">${SVG.cross} 无相邻快照</span>`}</td>
      <td>${verified ? refTag("A-02") : `<span class="miss">缺口</span>`}</td>
    </tr>`;
  }).join("");
  table.innerHTML = `<table class="ledger dense">
    <thead><tr><th>日期（UTC）</th><th>交易盈亏</th><th>已实现</th><th>资金费</th><th>手续费</th><th>权益</th><th>日收益率</th><th>核销</th></tr></thead>
    <tbody>${rows}</tbody></table>`;
}

/* ================= K 线购买 ================= */

function marketLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>K 线购买</h1>
        <p class="view-sub">行情为单次 REST 快照：不翻页、不抓长历史，最后一根未闭合 K 线由后端剔除。本页只生成下单草稿，执行在模拟盘或实盘各自的页面。</p>
      </div>
      <div class="view-refs"><span class="ref mono">M-01</span><span class="annot">源：/fapi/v1/klines · premiumIndex · ticker/24hr</span></div>
    </header>
    <div class="market-controls">
      <label class="field inline"><span>标的</span><input id="mk-symbol" class="mono" value="BTCUSDT" spellcheck="false"></label>
      <label class="field inline"><span>周期</span>
        <select id="mk-interval" class="mono"><option>15m</option><option selected>1h</option><option>4h</option><option>1d</option></select>
      </label>
      <label class="field inline"><span>根数</span>
        <select id="mk-limit" class="mono"><option>90</option><option selected>180</option><option>300</option></select>
      </label>
      <button class="btn" id="mk-load" type="button">读取行情</button>
      <span class="annot" id="mk-meta"></span>
    </div>
    <div id="mk-headline" class="market-headline mono"><span class="annot">读取中…</span></div>
    <div id="mk-chart" class="chart-wrap"><div class="annot">读取中…</div></div>
    <p id="mk-note" class="annot"></p>
    <div class="block">
      <div class="block-head"><h2>下单草稿</h2><span class="annot">价格取标记价；数量按标的币计。草稿不落任何账本</span></div>
      <div id="mk-ticket">${ticketHTML("draft")}</div>
      <div class="draft-actions">
        <button class="btn" type="button" data-goto="paper">带到模拟盘演练</button>
        <button class="btn btn-danger" type="button" data-goto="live">带到实盘（需二次开闸）</button>
      </div>
    </div>
  </section>`;
}

function renderMarket(m) {
  const meta = $("#mk-meta");
  const head = $("#mk-headline");
  const chart = $("#mk-chart");
  const note = $("#mk-note");
  if (!m) return;

  meta.innerHTML = `${m.cached ? `缓存 ${m.age_s}s` : "实时快照"} · ${m.candles.length} 根 · 剔除未闭合 ${m.dropped_unclosed} 根 ${refTag(m.ref)}`;
  head.innerHTML = `
    <span class="mk-price" data-sign="${signOf(m.change_24h_pct)}">${fmtLevel(m.mark_price)}</span>
    <span class="mk-symbol">${esc(m.symbol)} · ${esc(m.interval)}</span>
    <span class="mk-cell">24h <b data-sign="${signOf(m.change_24h_pct)}">${fmtPct(m.change_24h_pct)}</b></span>
    <span class="mk-cell">24h 高低 <b>${fmtLevel(m.low_24h)} / ${fmtLevel(m.high_24h)}</b></span>
    <span class="mk-cell">资金费率 <b>${fmtPct(m.funding_rate)}</b></span>
    <span class="mk-cell">下次结算 <b>${m.next_funding_ms ? bjDateTime(m.next_funding_ms) : "—"}</b></span>
    <span class="mk-cell">24h 成交额 <b>${(m.quote_volume_24h / 1e6).toFixed(1)}M</b></span>`;
  chart.innerHTML = candleChart(m.candles);
  note.textContent = `图表仅供下单前观察：${m.candles.length} 根已闭合 K 线，北京时间标注，底层 UTC。来源 ${m.source}。`;
  S.marks[m.symbol] = m.mark_price;
  const form = $(".ticket", $("#mk-ticket"));
  if (form) updateTicketReadout(form);
}

function bindMarket() {
  $("#mk-load").addEventListener("click", () => loadMarket(true));
  $("#mk-symbol").addEventListener("keydown", (e) => {
    if (e.key === "Enter") loadMarket(true);
  });
  $("#mk-interval").addEventListener("change", () => loadMarket(true));
  $("#mk-limit").addEventListener("change", () => loadMarket(true));
  const form = $(".ticket");
  bindTicket(form, null);
  $$("[data-goto]").forEach((btn) => {
    btn.addEventListener("click", () => {
      S.draft = { ...ticketValues(form), confirm: "" };
      location.hash = `#${btn.dataset.goto}`;
    });
  });
}

async function loadMarket(force) {
  if (!force && S.market) {
    renderMarket(S.market);
    return;
  }
  const symbol = ($("#mk-symbol")?.value || "BTCUSDT").trim().toUpperCase();
  const interval = $("#mk-interval")?.value || "1h";
  const limit = Number($("#mk-limit")?.value || 180);
  $("#mk-meta").textContent = "读取中…";
  try {
    const m = await api(`/api/market?symbol=${encodeURIComponent(symbol)}&interval=${interval}&limit=${limit}`);
    S.market = m;
    renderMarket(m);
  } catch (err) {
    $("#mk-meta").textContent = "";
    $("#mk-headline").innerHTML = emptyBox(`${esc(err.message)}${stamp("缺口")}`);
    $("#mk-chart").innerHTML = emptyBox("没有真实行情就不画图，避免用示意数据冒充（红线 5.10）。");
    $("#mk-note").textContent = "";
  }
}

/* ================= 模拟盘 ================= */

/* 模拟盘图表：只画账本里真实存在的字段。
   权益历史没有落盘，就不画权益曲线；现金轨迹只覆盖账本保留的最近 40 笔流水。
   缺数据一律留缺口，不用示意数据补点（红线 5.10）。 */

const ppNum = (v, d = 2) => (v == null || Number.isNaN(v) ? "—" : (v > 0 ? "+" : "") + v.toFixed(d));
const ppPrice = (v) => (v == null ? "—" : Math.abs(v) >= 1000 ? v.toFixed(1) : v.toFixed(2));
const ppClock = (ms) => {
  const d = new Date(ms + 8 * 3_600_000); // 北京时间，用 UTC getter 避开本地时区
  const p2 = (n) => String(n).padStart(2, "0");
  return `${p2(d.getUTCMonth() + 1)}-${p2(d.getUTCDate())} ${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}`;
};

function ppBullet(p) {
  const W = 460;
  const padL = 44;
  const padR = 104;
  const padT = 32;
  const rowH = 32;
  const rows = [
    { name: "净值", v: p.equity_usdt, fill: "var(--ink)" },
    { name: "现金", v: p.cash_usdt, fill: "var(--line-strong)" },
  ];
  const start = p.start_cash_usdt;
  const vals = [start, ...rows.map((r) => r.v)];
  let lo = Math.min(...vals);
  let hi = Math.max(...vals);
  const pad = (hi - lo || Math.abs(hi) * 0.01 || 1) * 0.18;
  lo -= pad;
  hi += pad;
  const H = padT + rows.length * rowH + 24;
  const x = (v) => padL + ((v - lo) / (hi - lo)) * (W - padL - padR);

  const bars = rows
    .map((r, i) => {
      const cy = padT + i * rowH + 10;
      const bw = Math.max(1, x(r.v) - padL);
      return `<text x="0" y="${cy + 4}" class="axis">${r.name}</text>
        <line x1="${padL}" y1="${cy}" x2="${W - padR}" y2="${cy}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>
        <rect x="${padL}" y="${cy - 7}" width="${bw.toFixed(1)}" height="14" fill="${r.fill}"/>
        <text x="${W - padR + 8}" y="${cy + 4}" class="axis val-ink">${fmtLevel(r.v)}</text>`;
    })
    .join("");

  const sx = x(start);
  const anchor = sx < padL + 56 ? "start" : sx > W - padR - 48 ? "end" : "middle";
  const delta = p.equity_usdt - start;
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="净值与现金相对初始资金的位置">
    ${bars}
    <line x1="${sx.toFixed(1)}" y1="${padT - 8}" x2="${sx.toFixed(1)}" y2="${padT + rows.length * rowH}" stroke="var(--ink-2)" stroke-width="1" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>
    <text x="${sx.toFixed(1)}" y="${padT - 14}" text-anchor="${anchor}" class="axis val-ink">初始 ${fmtLevel(start)}</text>
    <text x="0" y="${H - 4}" class="axis ${signOf(delta) === "pos" ? "val-pos" : signOf(delta) === "neg" ? "val-neg" : ""}">相对初始 ${ppNum(delta)} USDT · ${fmtPct(p.return_pct)}</text>
  </svg>`;
}

function ppPnl(p) {
  const W = 460;
  const padL = 56;
  const padR = 92;
  const padT = 20;
  const rowH = 34;
  const items = [
    { name: "已实现", v: p.realized_pnl },
    { name: "未实现", v: p.unrealized_usdt },
    { name: "手续费", v: -Math.abs(p.fees_paid) },
  ];
  const H = padT + items.length * rowH + 20;
  const plotL = padL;
  const plotR = W - padR;
  const zero = (plotL + plotR) / 2;
  const maxAbs = Math.max(...items.map((i) => Math.abs(i.v)), 1e-9);
  const sx = (v) => zero + (v / maxAbs) * ((plotR - plotL) / 2 - 4);

  const bars = items
    .map((it, i) => {
      const cy = padT + i * rowH + 12;
      const a = sx(it.v);
      const x1 = Math.min(zero, a);
      const w = Math.max(1.5, Math.abs(a - zero));
      const tone = it.v > 0 ? { rect: "var(--ok)", text: "val-pos" } : it.v < 0 ? { rect: "var(--bad)", text: "val-neg" } : { rect: "var(--line-strong)", text: "val-ink" };
      return `<text x="0" y="${cy + 4}" class="axis">${it.name}</text>
        <rect x="${x1.toFixed(1)}" y="${cy - 7}" width="${w.toFixed(1)}" height="14" fill="${tone.rect}"/>
        <text x="${plotR + 8}" y="${cy + 4}" class="axis ${tone.text}">${ppNum(it.v)}</text>`;
    })
    .join("");

  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="已实现、未实现与手续费的盈亏拆解">
    ${bars}
    <line x1="${zero.toFixed(1)}" y1="${padT - 2}" x2="${zero.toFixed(1)}" y2="${padT + items.length * rowH}" stroke="var(--line-strong)" stroke-width="1" vector-effect="non-scaling-stroke"/>
    <text x="${plotL}" y="${H - 4}" class="axis">−${maxAbs.toFixed(2)}</text>
    <text x="${zero.toFixed(1)}" y="${H - 4}" text-anchor="middle" class="axis">0</text>
    <text x="${plotR}" y="${H - 4}" text-anchor="end" class="axis">+${maxAbs.toFixed(2)}</text>
  </svg>`;
}

function ppCapital(p) {
  return `
    <div class="chart-panel">
      <div class="chart-cap">净值与现金相对初始资金 <span class="ref">P-01</span> <span class="ref">P-04</span></div>
      <div class="chart-wrap">${ppBullet(p)}</div>
    </div>
    <div class="chart-panel">
      <div class="chart-cap">盈亏拆解 · 手续费单列为支出 <span class="ref">P-02</span> <span class="ref">P-03</span> <span class="ref">P-05</span></div>
      <div class="chart-wrap">${ppPnl(p)}</div>
      <p class="chart-note">已实现 + 未实现 − 手续费 = 相对初始的净变动，三项与上方大数字同源。</p>
    </div>`;
}

function ppLadder(p, full) {
  const list = p.positions || [];
  if (!list.length) {
    return emptyBox("空仓，画不出敞口。演练下单后这里显示相对开仓价的涨跌幅。");
  }
  const W = 1000;
  const labelW = 138;
  const rightW = 254;
  const padT = 46;
  const rowH = full ? 76 : 52;
  // 多头与空头分开展示：两边混排时正负方向混在一屏，很难看出哪边在赚钱
  const longs = list.filter((q) => q.qty > 0).sort((a, b) => b.notional_usdt - a.notional_usdt);
  const shorts = list.filter((q) => q.qty < 0).sort((a, b) => b.notional_usdt - a.notional_usdt);
  const sections = [
    { key: "long", name: "多", items: longs },
    { key: "short", name: "空", items: shorts },
  ].filter((s) => s.items.length);
  const groupH = full ? 44 : 34;
  const moreH = full ? 42 : 30;
  // 每组超过 5 笔只画前 5 行，其余折成「+N 笔」；展开态补一行「收起」
  const FOLD_AT = 5;
  const shownOf = (sec) => (S.ladderMore[sec.key] ? sec.items : sec.items.slice(0, FOLD_AT));
  const foldedOf = (sec) => (sec.items.length > FOLD_AT ? 1 : 0);
  const H = padT + sections.reduce((h, sec) => h + groupH + shownOf(sec).length * rowH + foldedOf(sec) * moreH, 0) + 16;
  const plotL = labelW;
  const plotR = W - rightW;
  const mid = (plotL + plotR) / 2;
  const half = (plotR - plotL) / 2 - 8;

  const key = list.map((q) => `${q.symbol}:${q.side}`).join("|");
  if (!S.ladder || S.ladder.key !== key) S.ladder = { key, x: {}, pnl: {} };
  const pctOf = (price, base) => (base && price != null ? ((price - base) / base) * 100 : NaN);
  const moveOf = (q) =>
    q.entry_price ? ((q.mark_price - q.entry_price) / q.entry_price) * 100 * (q.qty > 0 ? 1 : -1) : 0;
  // 量程按每条自己的止盈止损取：共用刻度时止损点被挤到条外贴边，看不出离止损还有多远。
  // 代价是条长不能跨行比幅度，所以每行右侧都给出带符号的百分比读数。
  const rowSpan = (q) => {
    const spans = [Math.abs(moveOf(q)), 0.4];
    [q.tp_price, q.sl_price].forEach((price) => {
      const pct = pctOf(price, q.entry_price);
      if (Number.isFinite(pct)) spans.push(Math.abs(pct));
    });
    return Math.max(...spans) * 1.12;
  };

  let cursor = padT;
  const rows = sections
    .map((sec) => {
      const upl = sec.items.reduce((a, q) => a + q.unrealized_usdt, 0);
      const isLong = sec.name === "多";
      const glyph = isLong ? "▲" : "▼";
      const gy = cursor + 2;
      const ty = cursor + Math.round(groupH * 0.62);
      // 多空要靠形状而不是颜色区分：颜色已经用来表达盈亏，再用红绿标方向就会读混
      const head = `<line x1="${plotL}" y1="${gy}" x2="${plotR}" y2="${gy}" stroke="var(--ink)" stroke-width="${isLong ? 2 : 1.5}"${isLong ? "" : ' stroke-dasharray="7 4"'} vector-effect="non-scaling-stroke"/>
        <text x="0" y="${ty}" class="axis lab">${glyph} ${sec.name} · ${sec.items.length} 笔</text>
        <text x="${W}" y="${ty}" text-anchor="end" class="axis ${upl >= 0 ? "val-pos" : "val-neg"}">未实现 ${ppNum(upl)}</text>`;
      cursor += groupH;
      const shown = shownOf(sec);
      const band = isLong
        ? ""
        : `<rect x="${plotL}" y="${cursor}" width="${plotR - plotL}" height="${shown.length * rowH}" fill="url(#ld-hatch)" opacity="0.45"/>`;
      const body = shown
        .map((q, rowIdx) => {
          const cy = cursor + rowIdx * rowH + 16;
          const movePct = moveOf(q);
          const span = rowSpan(q);
          const xOf = (pct) => mid + (pct / span) * half;
          const px = xOf(movePct);
          const slDist = q.sl_price != null && q.mark_price
            ? (Math.abs(q.sl_price - q.mark_price) / q.mark_price) * 100
            : null;
          const tone = q.unrealized_usdt > 0
            ? { stroke: "var(--ok)", text: "val-pos" }
            : q.unrealized_usdt < 0
              ? { stroke: "var(--bad)", text: "val-neg" }
              : { stroke: "var(--line-strong)", text: "val-ink" };
          const from = S.ladder.x[q.symbol] ?? mid; // 首次出现从 0 点飞出来
          S.ladder.x[q.symbol] = px;
          const prevPnl = S.ladder.pnl[q.symbol];
          S.ladder.pnl[q.symbol] = q.unrealized_usdt;
          // 只有显示出来的数字真的变了才闪：价格在千分位上抖，2 秒闪一次纯属噪声
          const flash = prevPnl != null && ppNum(prevPnl) !== ppNum(q.unrealized_usdt)
            ? q.unrealized_usdt > prevPnl ? " is-flash-up" : " is-flash-down"
            : "";
          const vars = `--ld-from:${from.toFixed(1)}px;--ld-to:${px.toFixed(1)}px`;
          const bar = `<line x1="${Math.min(mid, px).toFixed(1)}" y1="${cy}" x2="${Math.max(mid, px).toFixed(1)}" y2="${cy}" stroke="${tone.stroke}" stroke-width="3" vector-effect="non-scaling-stroke"/>`;
          const head = q.repriced
            ? `<g class="ld-dot" style="${vars}"><circle cy="${cy}" r="4" fill="${tone.stroke}" stroke="var(--paper)" stroke-width="1.5"/></g>
               <g class="ld-mark" style="${vars}"><text y="${cy - 13}" text-anchor="middle" class="axis val-ink">${ppPrice(q.mark_price)}</text></g>`
            : `<g class="ld-dot" style="${vars}"><circle cy="${cy}" r="5" fill="none" stroke="var(--bad)" stroke-width="1.5" stroke-dasharray="2 2"/></g>
               <g class="ld-mark" style="${vars}"><text y="${cy - 13}" text-anchor="middle" class="axis val-neg">未重估</text></g>`;
          // 止盈止损刻度：量程按本行自身算，两点必然落在条内，不再贴边加箭头
          const stopTick = (price, kind) => {
            const rawPct = pctOf(price, q.entry_price);
            if (!Number.isFinite(rawPct)) return "";
            const sx = xOf(rawPct);
            const color = kind === "TP" ? "var(--ok)" : "var(--bad)";
            return `<line x1="${sx.toFixed(1)}" y1="${cy - 8}" x2="${sx.toFixed(1)}" y2="${cy + 8}" stroke="${color}" stroke-width="1" stroke-dasharray="3 2" vector-effect="non-scaling-stroke"/>
              <text x="${sx.toFixed(1)}" y="${cy + 24}" text-anchor="middle" class="axis ${kind === "TP" ? "val-pos" : "val-neg"}">${kind} ${rawPct > 0 ? "+" : ""}${rawPct.toFixed(2)}%</text>`;
          };
          return `<line x1="${plotL}" y1="${cy}" x2="${plotR}" y2="${cy}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>
            <line x1="${mid.toFixed(1)}" y1="${cy - 10}" x2="${mid.toFixed(1)}" y2="${cy + 10}" stroke="var(--line-strong)" stroke-width="1" vector-effect="non-scaling-stroke"/>
            ${bar}${stopTick(q.tp_price, "TP")}${stopTick(q.sl_price, "SL")}${head}
            <text x="0" y="${cy - 1}" class="axis lab">${glyph} ${esc(q.symbol)}</text>
            <text x="0" y="${cy + 15}" class="axis">数量 ${fmtQty(Math.abs(q.qty))}</text>
            <text x="${W}" y="${cy - 1}" text-anchor="end" class="axis ${tone.text}${flash}">${ppNum(q.unrealized_usdt)} · ${(movePct > 0 ? "+" : "") + movePct.toFixed(3)}%</text>
            <text x="${W}" y="${cy + 15}" text-anchor="end" class="axis">开 ${ppPrice(q.entry_price)} · 名义 ${q.notional_usdt.toFixed(2)} · ${(q.leverage || 1).toFixed(0)}× · ${
              slDist == null ? "无止损" : `距SL ${slDist.toFixed(2)}%`
            }</text>`;
        })
        .join("");
      const hidden = sec.items.length - shown.length;
      const more = sec.items.length > FOLD_AT
        ? (() => {
            const cy = cursor + shown.length * rowH + Math.round(moreH * 0.55);
            const label = S.ladderMore[sec.key] ? "收起" : `+${hidden} 笔`;
            return `<g class="ladder-more" data-pp-more="${sec.key}" role="button" tabindex="0" aria-label="${S.ladderMore[sec.key] ? "收起" : `展开其余 ${hidden} 笔`}">
              <line x1="${plotL}" y1="${cy - Math.round(moreH * 0.55)}" x2="${plotR}" y2="${cy - Math.round(moreH * 0.55)}" stroke="var(--line)" stroke-width="1" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>
              <text x="0" y="${cy}" class="axis lab">${label}</text>
              <text x="${W}" y="${cy}" text-anchor="end" class="axis">${S.ladderMore[sec.key] ? "只看前 5 笔" : `另有 ${hidden} 笔未画进这张图`}</text>
            </g>`;
          })()
        : "";
      cursor += shown.length * rowH + (sec.items.length > FOLD_AT ? moreH : 0);
      return head + band + body + more;
    })
    .join("");

  return `<svg class="chart ladder${full ? " ladder-full" : ""}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="持仓敞口：相对开仓价的涨跌幅，共 ${list.length} 个持仓">
    <defs><pattern id="ld-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <line x1="0" y1="0" x2="0" y2="6" stroke="var(--line-strong)" stroke-width="1"/>
    </pattern></defs>
    <text x="${plotL}" y="${padT - 24}" class="axis">← 跌</text>
    <text x="${mid.toFixed(1)}" y="${padT - 24}" text-anchor="middle" class="axis">0 · 开仓价</text>
    <text x="${plotR}" y="${padT - 24}" text-anchor="end" class="axis">涨 →</text>
    ${rows}
  </svg>`;
}

function ppCashTrace(p) {
  const flows = (p.fills || []).slice().reverse(); // 账本内是倒序，取回时间正序
  if (!flows.length) {
    return emptyBox("账本没有成交流水，画不出现金轨迹。");
  }
  const pts = [];
  if (p.created_ms && p.created_ms < flows[0].ts_ms) {
    pts.push({ t: p.created_ms, v: p.start_cash_usdt, ev: "START" });
  }
  for (const f of flows) {
    const v = f.event === "RESET" ? f.cash_usdt : f.cash_after_usdt;
    if (typeof v !== "number") continue; // 早期流水缺该字段就不画，不猜
    pts.push({ t: f.ts_ms, v, ev: f.event, f });
  }
  if (pts.length < 2) {
    return emptyBox(`账本里只有 ${pts.length} 个带现金余额的流水点，画不出轨迹${stamp("缺口")}`);
  }

  const W = 1000;
  const H = 300;
  const padL = 18;
  const padR = 84;
  const padT = 20;
  const padB = 26;
  const vals = [...pts.map((q) => q.v), p.start_cash_usdt];
  let lo = Math.min(...vals);
  let hi = Math.max(...vals);
  const pad = (hi - lo || Math.abs(hi) * 0.002 || 1) * 0.1;
  lo -= pad;
  hi += pad;
  const t0 = pts[0].t;
  const t1 = pts[pts.length - 1].t;
  const byTime = t1 - t0 > 600_000; // 跨度不足 10 分钟时点会挤成一列，改按流水顺序排
  const xs = pts.map((q, i) =>
    byTime ? padL + ((q.t - t0) / (t1 - t0)) * (W - padL - padR) : padL + (i / (pts.length - 1)) * (W - padL - padR)
  );
  const y = (v) => padT + ((hi - v) / (hi - lo)) * (H - padT - padB);
  // 小数位跟金额跨度走：跨度小于 1 USDT 时保留 4 位，否则刻度会全挤成同一个数
  const dec = hi - lo >= 100 ? 1 : hi - lo >= 1 ? 2 : 4;
  const px = (v) => v.toFixed(dec);

  const grid = [0, 1, 2, 3]
    .map((g) => {
      const v = lo + ((hi - lo) * g) / 3;
      const gy = y(v).toFixed(1);
      return `<line x1="${padL}" y1="${gy}" x2="${W - padR}" y2="${gy}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>
        <text x="${W - padR + 8}" y="${Number(gy) + 3.5}" class="axis">${px(v)}</text>`;
    })
    .join("");

  let d = `M ${xs[0].toFixed(1)} ${y(pts[0].v).toFixed(1)}`;
  for (let i = 1; i < pts.length; i += 1) {
    d += ` H ${xs[i].toFixed(1)} V ${y(pts[i].v).toFixed(1)}`;
  }

  const dots = pts
    .map((q, i) => {
      const hit = q.ev === "FILL" && Math.abs(q.f.realized_pnl_usdt || 0) > 1e-12;
      const tone = hit ? (q.f.realized_pnl_usdt > 0 ? "var(--ok)" : "var(--bad)") : "var(--ink)";
      const label =
        q.ev === "START"
          ? `账本起点 ${bjDateTime(q.t)} · 初始现金 ${px(q.v)}`
          : q.ev === "RESET"
            ? `重置 ${bjDateTime(q.t)} · 现金回到 ${px(q.v)}`
            : `${bjDateTime(q.t)} ${q.f.side} ${q.f.symbol} ${fmtQty(q.f.quantity)} @ ${fmtLevel(q.f.price)} · 手续费 ${(q.f.fee_usdt || 0).toFixed(4)} · 已实现 ${fmtMoney(q.f.realized_pnl_usdt)} · 现金 → ${px(q.v)}`;
      return `<g><title>${esc(label)}</title><circle cx="${xs[i].toFixed(1)}" cy="${y(q.v).toFixed(1)}" r="${hit ? 3.6 : 2.4}" fill="${tone}"/></g>`;
    })
    .join("");

  const startY = y(p.start_cash_usdt).toFixed(1);
  const marks = [...new Set([0, Math.floor(pts.length / 2), pts.length - 1])]
    .map((i) => {
      const anchor = i === 0 ? "start" : i === pts.length - 1 ? "end" : "middle";
      const text = byTime ? ppClock(pts[i].t) : `第 ${i + 1} 笔`;
      return `<text x="${xs[i].toFixed(1)}" y="${H - 8}" text-anchor="${anchor}" class="axis">${text}</text>`;
    })
    .join("");

  const svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="现金余额随流水变化，共 ${pts.length} 个点">
    ${grid}
    <line x1="${padL}" y1="${startY}" x2="${W - padR}" y2="${startY}" stroke="var(--ink-2)" stroke-width="1" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>
    <text x="${padL + 2}" y="${Number(startY) - 5}" class="axis val-ink">初始 ${fmtLevel(p.start_cash_usdt)}</text>
    <path d="${d}" fill="none" stroke="var(--ink)" stroke-width="1.5" vector-effect="non-scaling-stroke"/>
    ${dots}${marks}
  </svg>`;

  return `<div class="chart-wrap">${svg}</div>
    <p class="chart-note">横轴${byTime ? "为流水时间" : "按流水顺序排列（时间跨度不足 10 分钟）"}，纵轴为现金余额（<span class="ref">P-04</span>），不含未实现（<span class="ref">P-03</span>），所以它不是净值曲线。
    账本只保留最近 40 笔流水，左端不一定是账户起点；权益历史未落盘，暂不画净值走势。${flows.length >= 40 ? stamp("窗口截断") : ""}</p>`;
}

function paperLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>模拟盘</h1>
        <p class="view-sub">本地演练账本：按标记价立即成交、照扣手续费、逐笔落盘。不接交易所撮合，不动真实资金。</p>
      </div>
      <div class="view-refs">
        <span class="rail-mark">演练</span>
        <span class="annot">账本：data/paper/state.json · fills.jsonl</span>
        <div class="seg seg-view" role="group" aria-label="展示方式">
          <button type="button" class="seg-btn" data-pp-mode="table">表格</button>
          <button type="button" class="seg-btn" data-pp-mode="chart">图表</button>
        </div>
      </div>
    </header>
    <div id="pp-hero" class="hero"><div class="annot">读取模拟账本中…</div></div>
    <div id="pp-meta" class="hero-annot"></div>
    <div class="block" id="pp-capital-block" hidden>
      <div class="block-head"><h2>资金视图</h2><span class="annot">同一份账本换个看法：数值与来源代号都不变</span></div>
      <div id="pp-capital" class="chart-grid"></div>
    </div>
    <div class="block" id="pp-pos-block">
      <div class="block-head"><h2 id="pp-pos-title">持仓</h2><span class="annot" id="pp-pos-note">按标记价重估；取不到标记价时用开仓价并标缺口</span>
        <button class="btn btn-quiet" type="button" id="pp-pos-full">全屏</button></div>
      <div id="pp-positions"></div>
    </div>
    <div class="block">
      <div class="block-head"><h2>演练下单</h2><span class="annot">限价单只在可立即成交时接受，不假装挂单已成交</span></div>
      <div id="pp-ticket">${ticketHTML("paper")}</div>
    </div>
    <div class="block">
      <div class="block-head"><h2>按因子建仓（演练）</h2><span class="annot">白名单内按截面方向持有（每边最多 6 个，总 6 个）· 每笔 1000 USDT 保证金 × 模型杠杆 = 名义 · 保护价 1.5×ATR 止损 / 5×ATR 止盈 · 排名 40%–60% 为缓冲带，不换向</span></div>
      <div id="pp-signal"><div class="annot">读取因子截面…</div></div>
    </div>
    <div class="block">
      <div class="block-head"><h2>自动调度（演练）</h2><span class="annot">1h 收盘后对齐目标仓位 · 保护价 5 秒采样、触达即平 · 只写纸面账本</span></div>
      <div id="pp-sched"><div class="annot">读取调度状态…</div></div>
    </div>
    <div class="block">
      <div class="block-head"><h2 id="pp-flow-title">成交底账</h2><button class="btn btn-quiet" type="button" id="pp-reset">重置模拟盘</button></div>
      <div id="pp-fills"></div>
    </div>
    <p class="annot annot-foot">限制：1 倍全额保证金口径，不模拟杠杆、强平、滑点与资金费；模拟结果不能当作实盘预期（红线 5.9 同类口径）。</p>
  </section>`;
}

function ppPositionsTable(p) {
  if (!p.positions.length) {
    return emptyBox("空仓。演练下单后在此显示带符号持仓与逐笔重估。");
  }
  const dist = (lvl, mark) => (lvl ? `${lvl > mark ? "+" : ""}${((lvl / mark - 1) * 100).toFixed(2)}%` : "—");
  return `<table class="ledger dense">
      <thead><tr><th>标的</th><th>方向</th><th>数量</th><th>开仓价</th><th>标记价</th><th>名义</th><th>杠杆 / 保证金</th><th>未实现</th><th>止盈</th><th>止损</th><th>核销</th></tr></thead>
      <tbody>${p.positions.map((x) => `<tr>
        <td class="mono">${esc(x.symbol)}</td><td>${x.side}</td><td class="mono">${fmtQty(Math.abs(x.qty))}</td>
        <td class="mono">${fmtLevel(x.entry_price)}</td><td class="mono">${fmtLevel(x.mark_price)}</td>
        <td class="mono">${x.notional_usdt.toFixed(2)}</td>
        <td class="mono">${(x.leverage || 1).toFixed(0)}× <span class="annot">${fmtLevel(x.margin_usdt)}</span></td>
        <td class="mono" data-sign="${signOf(x.unrealized_usdt)}">${fmtMoney(x.unrealized_usdt)}</td>
        <td class="mono" title="到触发价的距离">${x.tp_price ? `${fmtLevel(x.tp_price)} <span class="annot">${dist(x.tp_price, x.mark_price)}</span>` : "—"}</td>
        <td class="mono" title="到触发价的距离">${x.sl_price ? `${fmtLevel(x.sl_price)} <span class="annot">${dist(x.sl_price, x.mark_price)}</span>` : "—"}</td>
        <td>${x.repriced ? refTag("P-03") : `<span class="miss">未重估</span>`}</td>
      </tr>`).join("")}</tbody></table>`;
}

function ppFillsTable(p) {
  const fills = p.fills || [];
  if (!fills.length) {
    return emptyBox("尚无成交。");
  }
  const head = `<thead><tr><th>时间</th><th>事件</th><th>标的</th><th>方向</th><th>数量</th><th>成交价</th><th>手续费</th><th>已实现</th></tr></thead>`;
  const row = (f) => f.event === "RESET"
    ? `<tr><td class="mono">${bjDateTime(f.ts_ms)}</td><td colspan="7">账本重置，现金回到 ${fmtLevel(f.cash_usdt)} USDT</td></tr>`
    : `<tr>
        <td class="mono">${bjDateTime(f.ts_ms)}</td><td>${f.type}</td><td class="mono">${esc(f.symbol)}</td>
        <td>${f.side === "BUY" ? "买" : "卖"}</td><td class="mono">${fmtQty(f.quantity)}</td>
        <td class="mono">${fmtLevel(f.price)}</td><td class="mono">${(f.fee_usdt || 0).toFixed(4)}</td>
        <td class="mono" data-sign="${signOf(f.realized_pnl_usdt)}">${fmtMoney(f.realized_pnl_usdt)}</td>
      </tr>`;
  const recent = fills.slice(0, 8);
  const rest = fills.slice(8);
  return `<table class="ledger dense">${head}<tbody>${recent.map(row).join("")}</tbody></table>
    ${rest.length
      ? `<details class="more"><summary>再看 ${rest.length} 条更早成交</summary>
          <table class="ledger dense"><tbody>${rest.map(row).join("")}</tbody></table></details>`
      : ""}`;
}

function signalPassed(ev) {
  const th = ev.thresholds || {};
  const okIc = ev.ic_mean != null && th.ic_min != null && ev.ic_mean >= th.ic_min;
  const okIr = ev.ic_ir != null && th.ir_min != null && ev.ic_ir >= th.ir_min;
  return okIc && okIr && ev.passed === true;
}

// 保护价的单位是 ATR，不是拍脑袋的百分比：1R = 1.5×ATR 止损，止盈 5×ATR ≈ 3.33R。
// 表里先给 R 倍数（和持仓复核的 +1R/+2R/+3R 同一把尺），再给 ATR 倍数与百分距离当明细。
function exitCell(pct, atr, slPct) {
  if (pct == null) return "—";
  const r = slPct ? Math.abs(pct) / Math.abs(slPct) : null;
  const atrMult = atr ? Math.abs(pct) / atr : null;
  const detail = [atrMult ? `${atrMult.toFixed(1)}×ATR` : null, `${(Math.abs(pct) * 100).toFixed(2)}%`]
    .filter(Boolean).join(" · ");
  return `${r ? r.toFixed(2) + "R" : "—"} <span class="annot">${detail}</span>`;
}

// 因子截面：指标只在实测报告里拿；报告没写或没跑过就显示 —，不自己算出好看的数
function renderSignal(sig, note) {
  const el = $("#pp-signal");
  if (!el) return;
  if (!sig) {
    el.innerHTML = emptyBox("因子截面未读取。");
    return;
  }
  S.signal = sig;
  const ev = sig.evidence || {};
  const th = ev.thresholds || {};
  const rows = sig.rows || [];
  const visible = rows.filter((r) => r.tradable !== false);
  const tradableRows = visible;
  const f6 = (v) => (v == null ? "—" : v.toFixed(6));
  const body = visible
    .map(
      (r) => `<tr>
        <td class="mono">${r.rank}</td>
        <td class="mono">${esc(r.symbol)}</td>
        <td class="mono">${f6(r.factor)}</td>
        <td>${r.side === "BUY" ? "多" : "空"}</td>
        <td class="mono">${fmtLevel(r.notional_usdt)}</td>
        <td class="mono">${(r.leverage || 1).toFixed(0)}×</td>
        <td class="mono">${exitCell(r.tp_pct, r.atr_pct, r.sl_pct)}</td>
        <td class="mono">${exitCell(r.sl_pct, r.atr_pct, r.sl_pct)}</td>
      </tr>`
    )
    .join("");
  el.innerHTML = `
    <div class="signal-meta mono">
      <span>IC <b>${ev.ic_mean == null ? "—" : ev.ic_mean.toFixed(4)}</b></span>
      <span>IR <b>${ev.ic_ir == null ? "—" : ev.ic_ir.toFixed(4)}</b></span>
      <span>IC 正比例 <b>${ev.ic_positive_ratio == null ? "—" : (ev.ic_positive_ratio * 100).toFixed(1) + "%"}</b></span>
      <span>门槛 IC≥${th.ic_min ?? "—"} · IR≥${th.ir_min ?? "—"}</span>
      ${signalPassed(ev) ? chip("done", "已达门槛") : chip("empty", "未达门槛")}
    </div>
    <p class="annot">截面时点 <span class="mono">${sig.as_of_ms ? bjDateTime(sig.as_of_ms) : "—"}</span>
      · 因子 <span class="mono">${esc(sig.factor)}</span>
      · 证据 <span class="mono">${esc(ev.evidence_factor || sig.factor)}</span>${ev.direction === "negative" ? "（预登记方向为负，指标已取反）" : ""}
      · 报告 <span class="mono">${esc(ev.report || "—")}</span>（${ev.n_periods ?? "—"} 期）
      · 取 data/processed/1h 本地已入库最后一根，未补最近几天
      · 全池 <span class="mono">${rows.length}/${sig.universe_size ?? rows.length}</span> 参与排序，表内只列白名单 <span class="mono">${visible.length}</span> 个
      ${sig.excluded_count ? `<span class="annot-warn">剔除 ${sig.excluded_count} 个零波动/缺 ATR 的标的</span>` : ""}
      ${sig.aligned ? "" : `<span class="annot-warn">各标的时间不一致，截面口径可疑</span>`}
      ${sig.missing_count ? `<span class="annot-warn">另有 ${sig.missing_count} 个标的缺本地 parquet（${(sig.missing_sample || []).join("、")}…）${stamp("缺口")}</span>` : ""}</p>
    ${
      rows.length
        ? `<table class="ledger dense">
            <thead><tr><th>#</th><th>标的</th><th>因子值</th><th>方向</th><th>名义</th><th>杠杆</th><th title="5×ATR ≈ 3.33R">止盈</th><th title="1R = 1.5×ATR">止损</th></tr></thead>
            <tbody>${body}</tbody></table>`
        : emptyBox("本地没有可用截面。")
    }
    <form class="signal-form" data-signal-form>
      <button class="btn" type="submit"${tradableRows.length ? "" : " disabled"}>按信号建仓（${tradableRows.length} 笔）</button>
      <label class="signal-check"><input type="checkbox" name="reset"> 建仓前重置账本</label>
      <span class="ticket-note" data-signal-note>${note || "白名单内标的按标记价市价成交，止盈止损按 ATR 自动挂上；只写纸面账本。"}</span>
    </form>`;
}

// 调度状态：定时轨（1h 收盘对齐目标）与事件轨（TP/SL）分开陈述，
// 不能把两者混成一句「模型在自动跑」——事件轨只减仓，定时轨才换方向。
function renderSched(s) {
  const el = $("#pp-sched");
  if (!el) return;
  if (!s) {
    el.innerHTML = emptyBox("调度状态未读取。");
    return;
  }
  const last = s.last || null;
  let line;
  if (!last) {
    line = `${chip("unimplemented", "尚未运行")}<span class="annot">进程启动后 60 秒内会跑第一次，之后由定时与价格异动共同驱动。</span>`;
  } else if (last.blocked) {
    line = `${chip("empty", "已阻塞")}<span class="annot">${esc(last.blocked)}</span>`;
  } else if (last.skipped) {
    line = `${chip("done", "已检查")}<span class="annot">${esc(last.skipped)}，本次无动作。</span>`;
  } else {
    const acts = last.actions || [];
    const errs = last.errors || [];
    line = `${errs.length ? chip("empty", "有失败") : chip("done", "已对齐")}
      <span class="annot">${acts.length ? acts.map((a) => `${a.action} ${a.symbol}${a.side ? " " + a.side : ""}`).join(" · ") : "目标与持仓一致，无动作"}
      ${errs.length ? `；失败 ${errs.length} 笔：${errs.map((e) => `${e.symbol} ${e.error}`).join("；")}` : ""}</span>`;
  }
  const g = s.guard || {};
  el.innerHTML = `
    <div class="signal-meta mono">
      <span>状态 <b>${s.enabled ? "已启用" : "已停用"}</b></span>
      <span>上次驱动 <b>${s.last_ms ? bjDateTime(s.last_ms) : "—"}</b></span>
      <span>下次定时 <b>${s.next_ms ? bjDateTime(s.next_ms) : "—"}</b></span>
      <span>截面时点 <b>${s.last_as_of_ms ? bjDateTime(s.last_as_of_ms) : "—"}</b></span>
      <span>单笔风险 <b>${fmtLevel(s.risk?.r_usdt)}</b> USDT</span>
      <span>组合风险上限 <b>${fmtLevel(s.risk?.total_risk_usdt)}</b> USDT</span>
      <span>回撤 <b>${((s.risk?.drawdown_pct || 0) * 100).toFixed(2)}%</b>${s.risk?.halted ? "（只平不开）" : ""}</span>
    </div>
    <p class="annot">${line}</p>
    ${((last && last.notes) || []).length ? `<p class="annot">${last.notes.map(esc).join("；")}</p>` : ""}
    <p class="annot">驱动轨：定时 <span class="mono">${s.tick_s || 60}</span> 秒 + 价格异动 <span class="mono">≥${((s.price_move || 0.01) * 100).toFixed(1)}%</span>（单标的冷却 5 分钟）；两条轨都走同一个幂等对齐，方向已对就不下单。
      风控轨独立于上表且常开：${g.immediate
        ? `标记价触达止损/止盈即整笔市价平仓，<span class="mono">5</span> 秒采样、不确认、不补仓，该标的在本帧内禁止重开`
        : `止损越线要连续 <span class="mono">${g.confirm_ticks || 3}</span> 拍、且已收盘 <span class="mono">${g.confirm_bar || "1m"}</span> K 线仍在越线侧才动作，首次确认只平 <span class="mono">${Math.round((g.first_reduce || 0.5) * 100)}%</span>，未通过确认的插针只观察不动作`}；
      浮盈 <span class="mono">+1R</span> 止损移到保本、<span class="mono">+2R</span> 平掉一半、<span class="mono">+3R</span> 清仓，峰值回吐 <span class="mono">0.5R</span> 提前执行下一档。</p>
    ${(g.watching || []).length
      ? `<p class="annot">观察中：${g.watching.slice().reverse().map((w) => `${esc(w.symbol)} ${esc(w.reason)}`).join("；")}</p>`
      : ""}
    ${(s.drivers || []).length
      ? `<table class="ledger dense"><thead><tr><th>时间</th><th>触发</th><th>原因</th><th>结果</th></tr></thead><tbody>${
          s.drivers.slice().reverse().map((d) => `<tr>
            <td class="mono">${bjDateTime(d.ts_ms)}</td>
            <td>${d.trigger === "price" ? "价格异动" : d.trigger === "timer" ? "定时" : esc(d.trigger || "—")}</td>
            <td class="mono">${esc(d.reason || "—")}</td>
            <td>${d.blocked ? esc(d.blocked) : d.actions && d.actions.length ? d.actions.map((a) => `${a.action} ${a.symbol}`).join(" · ") : esc(d.skipped || "无动作")}</td>
          </tr>`).join("")
        }</tbody></table>`
      : ""}`;
}

function renderPaper(p) {
  if (!p) return;
  S.paper = p;
  const heroEl = $("#pp-hero");
  // 推送每 2 秒一次：首次进入才播盖章入场，后续只换数值，避免大数字反复闪
  heroEl.classList.toggle("hero-live", heroEl.dataset.painted === "1");
  heroEl.innerHTML = [
    heroNum({ value: fmtLevel(p.equity_usdt), label: "模拟净值", sign: signOf(p.equity_usdt - p.start_cash_usdt), ref: "P-01", unitNote: "USDT" }),
    heroNum({ value: fmtMoney(p.realized_pnl), label: "已实现盈亏", sign: signOf(p.realized_pnl), ref: "P-02", sub: true }),
    heroNum({ value: fmtMoney(p.unrealized_usdt), label: "未实现盈亏", sign: signOf(p.unrealized_usdt), ref: "P-03", sub: true }),
    heroNum({ value: fmtLevel(p.cash_usdt), label: "现金", ref: "P-04", sub: true }),
    heroNum({ value: fmtLevel(p.fees_paid), label: "累计手续费", ref: "P-05", sub: true }),
  ].join("");
  heroEl.dataset.painted = "1";
  $("#pp-meta").innerHTML = `初始 <span class="mono">${fmtLevel(p.start_cash_usdt)}</span> USDT · 收益率 <span class="mono" data-sign="${signOf(p.return_pct)}">${fmtPct(p.return_pct)}</span>
    · 成交 <span class="mono">${p.fill_count}</span> 笔 · 费率 <span class="mono">${(p.fee_rate * 100).toFixed(3)}%</span>
    · 总杠杆 <span class="mono">${p.account_leverage ? p.account_leverage.toFixed(2) + "×" : "—"}</span>
    · 占用保证金 <span class="mono">${fmtLevel(p.margin_used_usdt)}</span> / 可用 <span class="mono">${fmtLevel(p.available_margin_usdt)}</span>
    · 账本更新 ${p.updated_ms ? bjDateTime(p.updated_ms) : "—"}`;

  const chart = S.paperMode === "chart";
  $("#pp-capital-block").hidden = !chart;
  if (chart) $("#pp-capital").innerHTML = ppCapital(p);

  $("#pp-pos-title").textContent = chart ? "持仓敞口" : "持仓";
  $("#pp-pos-note").textContent = chart
    ? "横轴是相对开仓价的涨跌幅，0 点即开仓价；点位每 2 秒跟着标记价平移，刻度只放大不缩小"
    : "按标记价重估；取不到标记价时用开仓价并标缺口";
  $("#pp-positions").innerHTML = chart ? `<div class="chart-wrap">${ppLadder(p, S.ladderFull)}</div>` : ppPositionsTable(p);

  // 底账与调度状态只在真的变了才重绘：2 秒一次的推送不该把整页表格反复拆了重建
  const fillsSig = `${S.paperMode}:${p.fills.length}:${(p.fills[0] || {}).ts_ms || 0}:${p.cash_usdt}`;
  if (fillsSig !== S.fillsSig) {
    S.fillsSig = fillsSig;
    $("#pp-flow-title").textContent = chart ? "现金轨迹" : "成交底账";
    $("#pp-fills").innerHTML = chart ? ppCashTrace(p) : ppFillsTable(p);
  }
  const sched = p.scheduler || null;
  const schedSig = `${sched && sched.enabled}:${sched && sched.last_ms}:${sched && sched.last ? sched.last.actions.length + ":" + sched.last.errors.length : 0}`;
  if (schedSig !== S.schedSig) {
    S.schedSig = schedSig;
    renderSched(sched);
  }

  $$("[data-pp-mode]").forEach((btn) => {
    const on = btn.dataset.ppMode === S.paperMode;
    btn.classList.toggle("is-on", on);
    btn.setAttribute("aria-pressed", String(on));
  });

  const form = $(".ticket", $("#pp-ticket"));
  if (form) updateTicketReadout(form);
}

function applyLadderFull() {
  const block = $("#pp-pos-block");
  const btn = $("#pp-pos-full");
  if (!block || !btn) return;
  block.classList.toggle("is-full", S.ladderFull);
  document.body.classList.toggle("no-scroll", S.ladderFull);
  btn.textContent = S.ladderFull ? "退出全屏" : "全屏";
  if (S.paper) renderPaper(S.paper);
}

function bindPaper() {
  $("#pp-pos-full").addEventListener("click", () => {
    S.ladderFull = !S.ladderFull;
    applyLadderFull();
  });
  $("#pp-positions").addEventListener("click", (e) => {
    const hit = e.target.closest("[data-pp-more]");
    if (!hit) return;
    e.preventDefault();
    const key = hit.dataset.ppMore;
    S.ladderMore[key] = !S.ladderMore[key];
    if (S.paper) renderPaper(S.paper);
  });
  $("#pp-positions").addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const hit = e.target.closest("[data-pp-more]");
    if (!hit) return;
    e.preventDefault();
    hit.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
  if (!S.escBound) {
    S.escBound = true;
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && S.ladderFull) {
        S.ladderFull = false;
        applyLadderFull();
      }
    });
  }
  applyLadderFull();
  const form = $(".ticket", $("#pp-ticket"));
  bindTicket(form, async (v) => {
    if (!(v.quantity > 0)) throw new Error("数量必须大于 0");
    const res = await api("/api/paper/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: v.symbol, side: v.side, quantity: v.quantity, order_type: v.order_type, limit_price: v.order_type === "LIMIT" ? v.limit_price : null }),
    });
    renderPaper(res.paper);
    return res.receipt;
  });
  $$("[data-pp-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      S.paperMode = btn.dataset.ppMode === "chart" ? "chart" : "table";
      if (S.paper) renderPaper(S.paper);
    });
  });
  $("#pp-signal").addEventListener("submit", async (e) => {
    const sigForm = e.target.closest("[data-signal-form]");
    if (!sigForm) return;
    e.preventDefault();
    const btn = $('button[type="submit"]', sigForm);
    const note = $("[data-signal-note]", sigForm);
    btn.disabled = true;
    note.classList.remove("is-error");
    note.textContent = "建仓中…";
    try {
      const res = await api("/api/paper/signal-build", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          reset: $('[name="reset"]', sigForm).checked,
        }),
      });
      renderPaper(res.paper);
      const bad = res.errors || [];
      renderSignal(
        res.signal,
        `已成交 ${res.receipts.length} 笔${bad.length ? `，失败 ${bad.length} 笔：${bad.map((x) => `${x.symbol} ${x.error}`).join("；")}` : ""}。持仓与现金见上方。`
      );
    } catch (err) {
      note.classList.add("is-error");
      note.textContent = `建仓失败：${err.message}`;
      btn.disabled = false;
    }
  });
  $("#pp-reset").addEventListener("click", async () => {
    if (!window.confirm("重置模拟盘会把现金恢复到初始值，并清空持仓；成交底账保留一条重置记录。继续？")) return;
    const reason = window.prompt("这一轮为什么重开？（写入流水，便于按轮统计）", "");
    if (reason === null) return;
    const qs = reason.trim() ? `?reason=${encodeURIComponent(reason.trim())}` : "";
    const res = await api(`/api/paper/reset${qs}`, { method: "POST" });
    renderPaper(res.paper);
  });
}

async function loadPaper() {
  try {
    S.fillsSig = ""; // 重新进入视图时 DOM 是新的，缓存签名必须失效
    S.schedSig = "";
    S.ladderMore = { long: false, short: false }; // 重新进入按默认折叠
    const p = await api("/api/paper");
    renderPaper(p);
    loadSignal();
    const form = $(".ticket", $("#pp-ticket"));
    const symbol = form ? ticketValues(form).symbol : S.draft.symbol;
    await ensureMarks(symbol);
  } catch (err) {
    $("#pp-hero").innerHTML = emptyBox(`${esc(err.message)}${stamp("缺口")}`);
  }
}

async function loadSignal() {
  try {
    renderSignal(await api("/api/paper/signal"));
  } catch (err) {
    const el = $("#pp-signal");
    if (el) el.innerHTML = emptyBox(`因子截面读取失败：${esc(err.message)}${stamp("缺口")}`);
  }
}

/* ================= 实盘 ================= */

function liveLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>实盘</h1>
        <p class="view-sub">真实资金通道。默认锁死；额度上限写死在代码里，不接受请求覆盖。与模拟盘账本完全隔离。</p>
      </div>
      <div class="view-refs"><span class="rail-mark rail-mark-danger">真钱</span><span class="annot">账本：data/live/orders.jsonl</span></div>
    </header>
    <div class="hazard">
      <div class="hazard-title">真实资金 · 默认关闭</div>
      <p>开闸需要两件事同时成立：.env 里 <span class="mono">LIVE_TRADING_ENABLED=1</span>，且表单确认串精确等于 <span class="mono">标的:方向</span>。</p>
      <p class="mono" id="lv-venue">通道：读取中…</p>
    </div>
    <div class="block">
      <div class="block-head"><h2>额度闸门</h2><span class="annot">任一闸不满足即拒单，拒单原因原样返回</span></div>
      <div id="lv-gates"></div>
    </div>
    <div class="block">
      <div class="block-head"><h2>持仓成本</h2><span class="annot">资金费按当前费率外推；已付金额来自交易所 income 流水（正数 = 付出）</span></div>
      <div id="lv-funding"></div>
    </div>
    <div class="block">
      <div class="block-head"><h2>实盘下单</h2><span class="annot">只允许 MARKET，避免挂单留下未计入额度的名义</span></div>
      <div id="lv-ticket">${ticketHTML("live")}</div>
    </div>
    <div class="block">
      <div class="block-head"><h2>订单回执</h2><span class="annot">意图与交易所回执都留痕；ERROR 也记录，不吞掉失败</span></div>
      <div id="lv-receipts"></div>
    </div>
    <p class="annot annot-foot">未决项：数量需符合交易所 stepSize / minQty 过滤规则，本页不做自动取整；账户若为双向持仓模式需显式 positionSide；若为测试网，需在 .env 设置 BINANCE_BASE_URL=https://testnet.binancefuture.com。这些由使用者判断后配置。</p>
  </section>`;
}

function renderLive(live) {
  if (!live) return;
  S.live = live;
  const venue = $("#lv-venue");
  venue.textContent = `通道：${live.base_url || "未知"} · ${live.is_mainnet == null ? "未知环境" : live.is_mainnet ? "主网（真实资金）" : "测试网"} · 密钥${live.has_keys ? "已配置" : "未配置"}`;

  const lim = live.limits || {};
  const today = live.today || {};
  const rows = [
    ["环境开关", live.enabled ? "已开闸" : "锁定", live.enabled, `LIVE_TRADING_ENABLED=${live.enabled ? "1" : "未设置"}`],
    ["请求确认串", "必需", true, "标的:方向，例如 BTCUSDT:BUY"],
    ["单笔保证金上限", `≤ ${lim.max_order_margin} USDT`, true, `名义 = 保证金 × 交易所杠杆（上限 ${lim.max_leverage ?? "—"}×）`],
    ["占用保证金上限", `${(today.open_margin_usdt || 0).toFixed(2)} / ${lim.max_daily_margin} USDT`, true, `可再投 ${today.remaining_margin_usdt} USDT · 今日已开 ${today.orders} 笔 / 累计 ${(today.margin_usdt || 0).toFixed(2)} USDT`],
    ["下单频次", `≤ ${lim.max_orders_per_minute} 次/分钟`, true, "跨重启按流水统计"],
    ["订单类型", "MARKET", true, "不接受 LIMIT / 挂单"],
    ["最小名义", `≥ ${lim.min_notional} USDT`, true, "交易所口径"],
  ];
  $("#lv-gates").innerHTML = `<table class="kv gates">${rows.map(([k, v, ok, note]) => `
    <tr><td>${esc(k)}<br><span class="detail">${esc(note)}</span></td>
        <td class="mono">${esc(v)}</td>
        <td>${chip(ok ? "done" : "empty", ok ? "通过" : "未满足")}</td></tr>`).join("")}</table>`;

  const orders = live.recent || [];
  const fund = live.funding || {};
  const fundItems = fund.items || [];
  const num = (v, d = 4) => (v == null ? "—" : Number(v).toFixed(d));
  $("#lv-funding").innerHTML = fundItems.length
    ? `<table class="ledger dense">
        <thead><tr><th>标的</th><th>方向</th><th>名义 USDT</th><th>费率 / 8h</th><th>成本 / 8h</th></tr></thead>
        <tbody>${fundItems.map((f) => `<tr>
          <td class="mono">${esc(f.symbol)}</td>
          <td>${f.side === "LONG" ? "多" : "空"}</td>
          <td class="mono">${num(f.notional_usdt, 2)}</td>
          <td class="mono">${num(f.rate_8h_pct, 4)}%</td>
          <td class="mono ${Number(f.cost_8h_usdt) > 0 ? "miss" : ""}">${num(f.cost_8h_usdt)}</td>
        </tr>`).join("")}</tbody></table>
        <p class="annot">每 8h ${num(fund.cost_8h_usdt)} · 每天 ${num(fund.cost_day_usdt)} · 占权益 ${num(fund.cost_day_pct_equity, 3)}% · 年化 ${num(fund.annual_pct_equity, 1)}%
          · 今日已付 ${num(fund.paid_today_usdt)} · 近 7 日已付 ${num(fund.paid_7d_usdt)} USDT</p>`
    : emptyBox("当前无持仓，没有资金费敞口。");
  $("#lv-receipts").innerHTML = orders.length
    ? `<table class="ledger dense">
        <thead><tr><th>时间</th><th>状态</th><th>标的</th><th>方向</th><th>数量</th><th>名义</th><th>回执 / 错误</th></tr></thead>
        <tbody>${orders.map((o) => `<tr>
          <td class="mono">${bjDateTime(o.ts_ms)}</td>
          <td class="mono ${o.status === "ERROR" ? "miss" : ""}">${esc(o.status)}</td>
          <td class="mono">${esc(o.symbol)}</td><td>${o.side === "BUY" ? "买" : "卖"}</td>
          <td class="mono">${fmtQty(o.quantity || 0)}</td><td class="mono">${(o.notional_usdt || 0).toFixed(2)}</td>
          <td class="mono small">${esc(o.error || (o.exchange_response ? JSON.stringify(o.exchange_response) : "—"))}</td>
        </tr>`).join("")}</tbody></table>`
    : emptyBox("尚无实盘订单。默认锁定状态下不会产生任何记录。");

  const form = $(".ticket", $("#lv-ticket"));
  if (form) updateTicketReadout(form);
  const acc = S.overview?.account;
  if (acc?.connected) {
    $("#lv-venue").textContent += ` · 账户权益 ${fmtLevel(acc.equity_usdt)} USDT · 可用 ${fmtLevel(acc.available_usdt)}`;
  }
}

function bindLive() {
  const form = $(".ticket", $("#lv-ticket"));
  bindTicket(form, async (v) => {
    if (!(v.quantity > 0)) throw new Error("数量必须大于 0");
    const res = await api("/api/live/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol: v.symbol, side: v.side, quantity: v.quantity, confirm: v.confirm }),
    });
    renderLive(res.live);
    return res.order;
  });
}

async function loadLive() {
  try {
    const live = await api("/api/live");
    renderLive(live);
    const form = $(".ticket", $("#lv-ticket"));
    const symbol = form ? ticketValues(form).symbol : S.draft.symbol;
    await ensureMarks(symbol);
  } catch (err) {
    $("#lv-gates").innerHTML = emptyBox(`${esc(err.message)}${stamp("缺口")}`);
  }
}

/* ================= 模型训练计划 ================= */

function trainLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>模型训练计划</h1>
        <p class="view-sub">递归寻优：每轮训练 → 验证 → 门槛筛选 → 依结果收窄搜索域 → 下一轮；测试集只在收尾打开一次。</p>
      </div>
      <div class="view-refs"><span class="ref mono">R-01</span><span class="annot">产物：experiments/opt_&lt;run&gt;/round_&lt;n&gt;/</span></div>
    </header>
    <div id="tr-state" class="run-state"><span class="annot">读取寻优状态中…</span></div>
    <div class="block">
      <div class="block-head"><h2>递归协议</h2><span class="annot">协议不随结果变通；未过门槛即拒绝进入组合</span></div>
      <ol class="protocol">
        <li><span class="step mono">R1</span><div><b>训练</b> — train 段（60%）拟合 Ridge，特征只含 T 及之前数据，标准化统计量只取训练段。</div></li>
        <li><span class="step mono">R2</span><div><b>验证</b> — valid 段（20%）算预测与标签的滚动 IC / IR / 正 IC 占比，不碰测试集。</div></li>
        <li><span class="step mono">R3</span><div><b>门槛</b> — 对照 config.yaml 的 factor_thresholds（IC &gt; 0.03、IR &gt; 0.5、正 IC &gt; 55%），寻优过程不得回调门槛。</div></li>
        <li><span class="step mono">R4</span><div><b>收窄</b> — 以本轮最优点为中心缩小标签前瞻、IC 窗口、正则强度三项搜索域，进入下一轮。</div></li>
        <li><span class="step mono">R5</span><div><b>终评</b> — train+valid 重拟合，test 段（20%）只打开一次；验证段与测试集同时过关才算 PASS。</div></li>
      </ol>
    </div>
    <div class="block">
      <div class="block-head"><h2>启动</h2><span class="annot">同一时刻只允许一个寻优任务</span></div>
      <form class="run-form" id="tr-form">
        <label class="field inline"><span>标的</span><input name="symbol" class="mono" value="BTCUSDT" spellcheck="false"></label>
        <label class="field inline"><span>周期</span><select name="freq" class="mono"><option>1h</option><option>4h</option><option>1d</option></select></label>
        <label class="field inline"><span>轮次</span><input name="rounds" class="mono" type="number" min="2" max="5" value="3"></label>
        <button class="btn" type="submit" id="tr-start">开始递归寻优</button>
        <button class="btn btn-quiet" type="button" id="tr-stop" hidden>中止</button>
        <span class="ticket-note" id="tr-note"></span>
      </form>
      <div id="tr-blocker"></div>
    </div>
    <div class="block">
      <div class="block-head"><h2>轮次记录</h2><span class="annot">每轮搜索域与最优参数都落盘，可回溯</span></div>
      <div id="tr-rounds"></div>
    </div>
    <div id="tr-holdout" class="block"></div>
    <div class="block">
      <div class="block-head"><h2>历史运行</h2><span class="annot">读 experiments/opt_*/run.json</span></div>
      <div id="tr-history"></div>
    </div>
  </section>`;
}

function renderOptimize(opt) {
  if (!opt) return;
  S.optimize = opt;
  const running = opt.state === "running";
  const stateText = { idle: "空闲", running: "运行中", done: "已完成", failed: "失败", aborted: "已中止" }[opt.state] || opt.state;

  const pct = running && opt.rounds_planned
    ? Math.min(99, Math.round(((opt.rounds_done + (opt.candidates_total ? opt.candidates_done / opt.candidates_total : 0)) / opt.rounds_planned) * 100))
    : opt.state === "done" || opt.state === "aborted" ? 100 : 0;

  $("#tr-state").innerHTML = `
    <div class="run-line">
      ${chip(running ? "done" : opt.state === "failed" ? "empty" : opt.state === "idle" ? "unimplemented" : "done", stateText)}
      <span class="mono">${esc(opt.run_id || "无运行")}</span>
      <span>${esc(opt.symbol || "—")} · ${esc(opt.freq || "—")} · ${opt.rounds_done || 0}/${opt.rounds_planned || 0} 轮</span>
      <span class="annot">${esc(opt.current_step || "")}${opt.current_candidate ? ` · ${esc(opt.current_candidate.label)}` : ""}</span>
    </div>
    <div class="progress"><div class="progress-fill" style="width:${pct}%"></div></div>
    <div class="run-meta mono">${opt.candidates_total ? `候选 ${opt.candidates_done}/${opt.candidates_total}` : ""}${opt.started_ms ? ` · 起 ${bjDateTime(opt.started_ms)}` : ""}${opt.finished_ms ? ` · 止 ${bjDateTime(opt.finished_ms)}` : ""}</div>`;

  $("#tr-start").disabled = running || !!opt.blocker;
  $("#tr-stop").hidden = !running;
  $("#tr-note").textContent = opt.blocker ? "先补齐数据再启动" : running ? "运行中，页面每 2 秒刷新一次" : "";

  $("#tr-blocker").innerHTML = opt.blocker
    ? `<div class="blocker"><div class="blocker-title">${esc(opt.blocker.message)}${stamp("受阻")}</div>
        <p class="mono small">${esc(opt.blocker.hint)}</p>
        <p class="annot">寻优不允许用近似样本凑数：先按 agents.md §3 从归档站建数据集。</p></div>`
    : "";

  const rounds = opt.rounds || [];
  $("#tr-rounds").innerHTML = rounds.length
    ? `<table class="ledger dense">
        <thead><tr><th>轮</th><th>搜索域</th><th>最优参数</th><th>valid IC</th><th>valid IR</th><th>正 IC</th><th>门槛</th><th>决策</th></tr></thead>
        <tbody>${rounds.map((r) => {
          const best = r.best || {};
          const m = best.metrics || {};
          const p = best.params || {};
          const space = r.search_space || {};
          return `<tr>
            <td class="mono">R${r.round}</td>
            <td class="mono small">h ${(space.horizons || []).join("/")} · w ${(space.windows || []).join("/")} · a ${(space.alphas || []).map((a) => Number(a).toPrecision(3)).join("/")}</td>
            <td class="mono">h${p.horizon} · w${p.ic_window} · a${p.alpha}</td>
            <td class="mono">${m.ic != null ? m.ic.toFixed(4) : "—"}</td>
            <td class="mono">${m.ir != null ? m.ir.toFixed(3) : "—"}</td>
            <td class="mono">${m.ic_positive_ratio != null ? (m.ic_positive_ratio * 100).toFixed(0) + "%" : "—"}</td>
            <td>${chip(r.gate_passed ? "done" : "empty", r.gate_passed ? "达标" : "未达标")}</td>
            <td class="small">${esc(r.decision || "")}</td>
          </tr>`;
        }).join("")}</tbody></table>`
    : emptyBox(opt.state === "idle" ? "尚无寻优运行。补齐数据后点「开始递归寻优」，每轮都会落盘。" : "等待第一轮结果…");

  const holdout = opt.test_holdout;
  $("#tr-holdout").innerHTML = holdout
    ? `<div class="block-head"><h2>测试集终评（只打开一次）</h2><span class="annot">train+valid 重拟合后评估</span></div>
       <div class="holdout">
         <div class="holdout-item"><span class="annot">test IC</span><b class="mono">${holdout.ic.toFixed(4)}</b></div>
         <div class="holdout-item"><span class="annot">test IR</span><b class="mono">${holdout.ir.toFixed(3)}</b></div>
         <div class="holdout-item"><span class="annot">正 IC 占比</span><b class="mono">${(holdout.ic_positive_ratio * 100).toFixed(0)}%</b></div>
         <div class="holdout-item"><span class="annot">结论</span>${chip(holdout.passed ? "done" : "empty", holdout.passed ? "通过" : "未通过")}</div>
         <div class="holdout-item"><span class="annot">测试样本</span><b class="mono">${holdout.rows} 行</b></div>
       </div>`
    : opt.state === "aborted"
      ? emptyBox("已中止：未打开测试集。")
      : opt.state === "failed"
        ? emptyBox(`运行失败，测试集未打开。见下方说明。`)
        : "";

  if (opt.notes && opt.notes.length) {
    $("#tr-holdout").innerHTML += `<p class="annot annot-foot">${opt.notes.map(esc).join("<br>")}</p>`;
  }

  const history = opt.history || [];
  $("#tr-history").innerHTML = history.length
    ? `<table class="ledger dense">
        <thead><tr><th>运行</th><th>标的</th><th>周期</th><th>状态</th><th>结论</th><th>轮次</th><th>完成时间</th><th>valid IC / IR</th></tr></thead>
        <tbody>${history.map((h) => `<tr>
          <td class="mono">${esc(h.run_id)}</td><td class="mono">${esc(h.symbol)}</td><td class="mono">${esc(h.freq)}</td>
          <td>${esc(h.status)}</td><td class="mono">${esc(h.verdict || "—")}</td><td class="mono">${h.rounds_done ?? "—"}</td>
          <td class="mono">${h.finished_ms ? bjDateTime(h.finished_ms) : "—"}</td>
          <td class="mono">${h.metrics && h.metrics.ic != null ? `${h.metrics.ic.toFixed(4)} / ${h.metrics.ir.toFixed(3)}` : "—"}</td>
        </tr>`).join("")}</tbody></table>`
    : emptyBox("experiments/ 下还没有 opt_* 运行记录。");
}

function bindTrain() {
  $("#tr-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    $("#tr-note").textContent = "启动中…";
    try {
      const res = await api("/api/optimize/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ symbol: fd.get("symbol"), freq: fd.get("freq"), rounds: Number(fd.get("rounds")) }),
      });
      renderOptimize(res.optimize);
      schedulePoll();
    } catch (err) {
      $("#tr-note").textContent = err.message;
    }
  });
  $("#tr-stop").addEventListener("click", async () => {
    try {
      const res = await api("/api/optimize/stop", { method: "POST" });
      renderOptimize(res.optimize);
    } catch (err) {
      $("#tr-note").textContent = err.message;
    }
  });
}

function schedulePoll() {
  clearInterval(S.poll);
  S.poll = setInterval(async () => {
    if (S.current !== "train") {
      clearInterval(S.poll);
      return;
    }
    try {
      const opt = await api("/api/optimize");
      renderOptimize(opt);
      if (opt.state !== "running") clearInterval(S.poll);
    } catch (_) {
      /* 轮询失败不打断页面，下个周期再试 */
    }
  }, 2000);
}

async function loadTrain() {
  try {
    const opt = await api("/api/optimize");
    renderOptimize(opt);
    if (opt.state === "running") schedulePoll();
  } catch (err) {
    $("#tr-state").innerHTML = emptyBox(`${esc(err.message)}${stamp("缺口")}`);
  }
}

/* ================= 研究底账 ================= */

function researchLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>研究底账</h1>
        <p class="view-sub">管道健康、因子门槛、数据缺口与实验留痕；只呈现磁盘与接口事实。</p>
      </div>
      <div class="view-refs"><span class="annot">源：experiments/ · data/meta/ · config.yaml</span></div>
    </header>
    <div class="col3">
      <section class="panel"><h2>因子研究 · 最新 IC/IR</h2><div id="rs-factors"></div></section>
      <section class="panel"><h2>数据覆盖</h2><div id="rs-coverage"></div></section>
      <section class="panel"><h2>任务状态</h2><div id="rs-tasks"></div></section>
    </div>
    <div class="block">
      <div class="block-head"><h2>实验记录</h2><span class="annot">缺 params.json / metrics.json 的实验标红</span></div>
      <div id="rs-experiments"></div>
    </div>
  </section>`;
}

function renderFactors(factors) {
  const el = $("#rs-factors");
  if (!factors) {
    el.innerHTML = emptyBox(`暂无实验产出：运行 <span class="mono">src/research.py</span> 或发起一次递归寻优${stamp("空")}`);
    return;
  }
  const t = factors.thresholds || {};
  const icPass = factors.ic > (t.ic_min ?? 0.03);
  const irPass = factors.ir > (t.ir_min ?? 0.5);
  const row = (name, num, pass) => `<div class="factor-row" data-pass="${pass}"><span class="num">${num.toFixed(4)}</span><span class="name">${name}</span></div>`;
  el.innerHTML =
    row("IC", factors.ic, icPass) +
    row("IR", factors.ir, irPass) +
    `<p class="threshold-line">门槛：IC &gt; <span class="mono">${t.ic_min}</span> ${icPass ? "达标" : "未达标"}
      · IR &gt; <span class="mono">${t.ir_min}</span> ${irPass ? "达标" : "未达标"}
      ${factors.ic_positive_ratio != null ? `· 正 IC 占比 <span class="mono">${(factors.ic_positive_ratio * 100).toFixed(0)}%</span>` : ""}
      <br>样本：<span class="mono">${esc(factors.experiment)}</span></p>`;
}

function renderCoverage(coverage) {
  const el = $("#rs-coverage");
  if (!coverage.length) {
    el.innerHTML = emptyBox(`尚未入库：先运行 <span class="mono">src/download.py</span> 与 <span class="mono">src/ingest.py</span>${stamp("缺口")}`);
    return;
  }
  el.innerHTML = coverage.map((c) => `
    <table class="kv">
      <tr><td>${esc(c.symbol)} · ${esc(c.freq)}${c.n_gaps > 0 ? stamp("断档") : ""}</td><td class="mono">${c.n_rows.toLocaleString()} 行</td></tr>
      <tr><td>区间（北京时间）</td><td class="mono">${bjDateTime(c.first_open)}<br>${bjDateTime(c.last_open)}</td></tr>
      <tr><td>核销</td><td>${c.n_gaps > 0 ? `<span class="miss">${SVG.cross} ${esc(c.ref)}</span>` : refTag(c.ref)}</td></tr>
    </table>`).join("");
}

function renderTasks(tasks) {
  const el = $("#rs-tasks");
  el.innerHTML = tasks.map((t) => `<div class="task-row">
      <div>${esc(t.name)}<br><span class="detail">${esc(t.detail)}</span></div>
      ${chip(t.state, t.state === "done" ? "已核对" : t.state === "empty" ? "未运行" : "未实现")}
    </div>`).join("");
}

function renderExperiments(experiments) {
  const el = $("#rs-experiments");
  if (!experiments.length) {
    el.innerHTML = emptyBox(`暂无实验：运行 <span class="mono">src/research.py</span> 后在此落盘可复核记录（红线 5.11）`);
    return;
  }
  const summarize = (obj) =>
    obj == null ? "—" : Object.entries(obj).slice(0, 4)
      .map(([k, v]) => `${k}=${typeof v === "number" ? Number(v.toFixed(4)) : typeof v === "object" ? "…" : JSON.stringify(v)}`).join(" · ");
  el.innerHTML = `<table class="ledger dense">
    <thead><tr><th>实验</th><th>更新时间</th><th>参数</th><th>指标</th><th>核销</th></tr></thead>
    <tbody>${experiments.slice(0, 20).map((e) => `<tr>
      <td class="mono">${esc(e.name)}</td>
      <td class="mono">${bjDateTime(e.mtime_ms)}</td>
      <td class="mono small">${esc(summarize(e.params))}</td>
      <td class="mono small">${esc(summarize(e.metrics))}</td>
      <td>${e.missing.length ? `<span class="miss">${SVG.cross} ${esc(e.missing.join("；"))}</span>` : refTag("已留痕")}</td>
    </tr>`).join("")}</tbody></table>`;
}

/* ================= 实时推送 =================
   后端按订阅主题推快照（账户 60s、模拟/实盘 8s），下单成功另有即时推送。
   页面隐藏时退订，避免后台标签页白吃 weight；断线按 1→2→4…15s 退避重连。 */

const VIEW_TOPICS = {
  // 大屏能在模拟/实盘之间切换，两个主题都要订，否则切到实盘后拿不到推送
  board: ["paper", "live"],
  account: ["account"],
  market: [],
  paper: ["paper"],
  live: ["live"],
  altcoin: ["altcoin"],
  train: [],
  research: [],
};

const WS = { sock: null, retry: 0, timer: null, fallback: null, topics: [] };

/* WS 不可用时（后端没起、代理拦截、旧进程没有 /ws）按同一节奏降级轮询，
   间隔与服务端推送间隔对齐，不额外增加 weight。 */
const FALLBACK_S = { account: 15, paper: 8, live: 8, altcoin: 20 };

function setWsBadge(state) {
  const el = $("#ws-badge");
  if (!el) return;
  el.dataset.state = state;
  el.textContent = state === "on" ? "实时已连" : state === "locked" ? "实时连接中" : "实时断开";
}

async function refreshView(name) {
  if (S.current !== name) return;
  if (name === "account") {
    const data = await api("/api/overview");
    S.overview = data;
    renderBadges(data);
    if (S.current === "account") renderAccount(data.account);
  } else if (name === "paper") {
    renderPaper(await api("/api/paper"));
  } else if (name === "live") {
    renderLive(await api("/api/live"));
  } else if (name === "altcoin") {
    renderAltcoin(await api("/api/altcoin"));
  }
}

function syncFallback() {
  clearInterval(WS.fallback);
  WS.fallback = null;
  if (WS.sock && WS.sock.readyState === 1) return; // 推送可用，不轮询
  const every = FALLBACK_S[S.current];
  if (!every) return;
  WS.fallback = setInterval(() => {
    if (document.hidden || (WS.sock && WS.sock.readyState === 1)) return;
    refreshView(S.current).catch(() => {});
  }, every * 1000);
}

function wsSend(payload) {
  if (WS.sock && WS.sock.readyState === 1) {
    WS.sock.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

function wsConnect() {
  clearTimeout(WS.timer);
  if (WS.sock && WS.sock.readyState <= 1) return;
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  // Cookie 在跨主机名访问（localhost / 127.0.0.1 / 域名反代）时不会共享，
  // 只靠 cookie 会让 WS 握手被 403 拒绝。这里把 URL 上的 token 也带进握手，
  // 服务端 ws_stream 已支持 ?token= 校验（与 HTTP 同一把钥匙）。
  let query = "";
  try {
    const t = new URLSearchParams(location.search).get("token");
    if (t) query = `?token=${encodeURIComponent(t)}`;
  } catch (_) {
    query = "";
  }
  let sock;
  try {
    sock = new WebSocket(`${proto}//${location.host}/ws${query}`);
  } catch (_) {
    return;
  }
  WS.sock = sock;
  sock.onopen = () => {
    WS.retry = 0;
    setWsBadge("on");
    wsSend({ type: "subscribe", topics: document.hidden ? [] : WS.topics });
    syncFallback();
  };
  sock.onmessage = (e) => {
    let msg = null;
    try {
      msg = JSON.parse(e.data);
    } catch (_) {
      return;
    }
    if (msg && msg.type) wsApply(msg);
  };
  sock.onclose = () => {
    WS.sock = null;
    setWsBadge("off");
    syncFallback();
    const delay = Math.min(15000, 1000 * 2 ** WS.retry);
    WS.retry += 1;
    WS.timer = setTimeout(wsConnect, delay);
  };
  sock.onerror = () => {
    try {
      sock.close();
    } catch (_) {
      /* 交给 onclose 重连 */
    }
  };
}

function wsSubscribe(name) {
  WS.topics = VIEW_TOPICS[name] || [];
  if (!wsSend({ type: "subscribe", topics: document.hidden ? [] : WS.topics })) wsConnect();
  syncFallback();
}

function wsApply(msg) {
  const data = msg.data || null;
  if (!data) return;
  if (msg.type === "paper") {
    S.paper = data;
    if (data.marks) Object.assign(S.marks, data.marks);
    if (S.current === "paper") renderPaper(data);
    else if (S.current === "board") renderBoard(data);
    else $$(".ticket").forEach(updateTicketReadout);
  } else if (msg.type === "live") {
    if (S.current === "live") renderLive(data);
    else if (S.current === "board") {
      S.live = data;
      if (S.boardBook === "live") renderBoardLive(data);
    }
  } else if (msg.type === "account") {
    setAccountBadge(data);
    if (S.overview) S.overview.account = data;
    if (S.current === "account") renderAccount(data);
  } else if (msg.type === "altcoin") {
    S.altcoin = data;
    S.altAt = Date.now();
    if (S.current === "altcoin") renderAltcoin(data);
  }
}

/* ================= 路由 ================= */

/* ================= 大屏看板（只读聚合，不产生任何交易动作） ================= */

function boardLayout() {
  return `
  <section class="board" data-book="${S.boardBook}">
    <header class="board-head">
      <div class="bd-title">大屏看板<span class="bd-sub" id="bd-sub"></span><span class="bd-data" id="bd-data"></span></div>
      <div class="bd-tools">
        <div class="bd-seg" role="group" aria-label="账本来源">
          <button type="button" class="bd-seg-btn" data-book="paper">模拟盘</button>
          <button type="button" class="bd-seg-btn" data-book="live">实盘</button>
        </div>
        <button class="bd-full" type="button" id="bd-full" title="铺满显示器，Esc 退出">
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 2.5H2.5V6M10 2.5h3.5V6M6 13.5H2.5V10M10 13.5h3.5V10"/></svg>
          <span id="bd-full-label">全屏</span>
        </button>
      </div>
    </header>

    <div id="bd-paper">
    <div class="bd-strip" id="bd-strip"></div>

    <div class="bd-panel bd-log">
      <div class="bd-cap">模型最近行动 <span class="ref">P-07</span><span class="annot">只记真实下单与风控触发，空跑压成一行</span></div>
      <div id="bd-log" class="bd-body"></div>
    </div>

    <div class="board-grid">
      <div class="bd-panel bd-exposure">
        <div class="bd-cap">持仓敞口 <span class="ref">P-06</span><span class="annot">每条按自身止盈止损取量程 · 每 2 秒重估</span></div>
        <div id="bd-ladder" class="bd-body"></div>
      </div>
      <div class="bd-side">
        <div class="bd-panel">
          <div class="bd-cap">驱动节拍 <span class="ref">P-07</span></div>
          <div id="bd-sched" class="bd-body"></div>
        </div>
        <div class="bd-panel">
          <div class="bd-cap">持仓体检 <span class="ref">P-08</span></div>
          <div id="bd-audit" class="bd-body"></div>
        </div>
        <div class="bd-panel">
          <div class="bd-cap">截面 · 白名单 <span class="ref">P-04</span></div>
          <div id="bd-signal" class="bd-body"></div>
        </div>
        <div class="bd-panel">
          <div class="bd-cap">最近成交 <span class="ref">P-05</span></div>
          <div id="bd-fills" class="bd-body"></div>
        </div>
      </div>
    </div>
    </div>

    <div id="bd-live" hidden>
      <div class="bd-strip" id="lv-strip"></div>
      <div class="board-grid">
        <div class="bd-main">
          <div class="bd-panel bd-exposure">
            <div class="bd-cap">持仓敞口 <span class="ref">L-04</span><span class="annot">相对开仓价 · 刻度为 1.5×ATR 止损 / 5×ATR 止盈</span></div>
            <div id="lv-ladder" class="bd-body"></div>
          </div>
          <div class="bd-panel bd-equity">
            <div class="bd-cap">实盘净值 <span class="ref">L-06</span><span class="annot" title="每 5 分钟一条快照，与模拟盘净值曲线分开统计">5 分钟一档</span></div>
            <div id="lv-equity" class="bd-body"></div>
          </div>
        </div>
        <div class="bd-side">
          <div class="bd-panel">
            <div class="bd-cap">模型截面 <span class="ref">L-03</span></div>
            <div id="lv-rank" class="bd-body"></div>
          </div>
          <div class="bd-panel">
            <div class="bd-cap">交易所持仓 <span class="ref">L-01</span></div>
            <div id="lv-pos" class="bd-body"></div>
          </div>
          <div class="bd-panel">
            <div class="bd-cap">交易所巡检 <span class="ref">L-05</span><span class="annot" title="每 5 分钟核对一次 SL/TP 条件单，缺失即补挂并告警">5 分钟一核</span></div>
            <div id="lv-watch" class="bd-body"></div>
          </div>
          <div class="bd-panel">
            <div class="bd-cap">最近回执 <span class="ref">L-02</span></div>
            <div id="lv-orders" class="bd-body"></div>
          </div>
        </div>
      </div>
    </div>
  </section>`;
}

function bdKpi(label, value, sign, ref, emph) {
  return `<div class="bd-kpi" data-sign="${sign || "flat"}"${emph ? ' data-emph="1"' : ""}>
    <span class="v mono">${value}</span>
    <span class="k">${esc(label)}${ref ? ` <span class="ref">${esc(ref)}</span>` : ""}</span>
  </div>`;
}

function bdRow(cells) {
  return `<div class="bd-row mono">${cells.map((c) => `<span>${c}</span>`).join("")}</div>`;
}

const BD_ACTION_LABEL = {
  OPEN: "开仓",
  CLOSE: "清仓",
  FLIP_CLOSE: "反向平仓",
  RESTORE: "回补",
  PROTECT: "补保护价",
  WIDEN_TP: "外移止盈",
};

const BD_EXIT_LABEL = {
  TRAIL: "保本移损",
  TRIM: "止盈减半",
  CLOSE: "止盈清仓",
};

// 把驱动流水摊平成「一次动作一行」：风控触发的减仓/清仓在最前，
// 因为它是最该被看见的那类动作。
function bdActionRows(p, limit) {
  const drivers = (p.scheduler || {}).drivers || [];
  const out = [];
  for (let i = drivers.length - 1; i >= 0 && out.length < limit; i -= 1) {
    const d = drivers[i];
    (d.guard_fills || []).forEach((f) => {
      out.push({
        ts: d.ts_ms,
        what: f.kind === "TP" ? "止盈" : "止损",
        tone: f.kind === "TP" ? "pos" : "neg",
        symbol: f.symbol,
        why: `${f.action === "REDUCE" ? `首触减 ${Math.round((f.fraction || 0) * 100)}%` : "市价清仓"}${f.reason ? ` · ${f.reason}` : ""}`,
        detail: `${fmtQty(f.quantity)} @ ${ppPrice(f.price)}`,
      });
    });
    (d.exits || []).forEach((e) => {
      out.push({
        ts: d.ts_ms,
        what: BD_EXIT_LABEL[e.action] || e.action,
        tone: "pos",
        symbol: e.symbol,
        why: e.reason || "",
        detail: e.quantity != null
          ? `${fmtQty(e.quantity)} @ ${ppPrice(e.price)}`
          : e.sl_price != null ? `SL ${ppPrice(e.sl_price)}` : "",
      });
    });
    (d.actions || []).forEach((a) => {
      out.push({
        ts: d.ts_ms,
        what: BD_ACTION_LABEL[a.action] || a.action,
        tone: "",
        symbol: a.symbol,
        why: d.trigger === "price" ? `价格异动 · ${d.reason || ""}` : d.reason || "",
        detail: a.quantity != null
          ? `${fmtQty(a.quantity)}${a.leverage ? ` · ${a.leverage.toFixed(0)}×` : ""}`
          : a.sl_price != null ? `SL ${ppPrice(a.sl_price)}` : "",
      });
    });
  }
  return out.slice(0, limit);
}

function renderBoard(p) {
  if (!p) return;
  S.paper = p;
  const strip = $("#bd-strip");
  if (!strip) return;
  strip.innerHTML = [
    bdKpi("模拟净值 USDT", fmtLevel(p.equity_usdt), signOf(p.equity_usdt - p.start_cash_usdt), "P-01", true),
    bdKpi("收益率", fmtPct(p.return_pct), signOf(p.return_pct), "P-01", true),
    bdKpi("未实现 USDT", fmtMoney(p.unrealized_usdt), signOf(p.unrealized_usdt), "P-02"),
    bdKpi("已实现 USDT", fmtMoney(p.realized_pnl), signOf(p.realized_pnl), "P-02"),
    bdKpi("总杠杆", p.account_leverage ? p.account_leverage.toFixed(2) + "×" : "—", "flat"),
    bdKpi("占用保证金", fmtLevel(p.margin_used_usdt), "flat", "P-03"),
    bdKpi("可用保证金", fmtLevel(p.available_margin_usdt), "flat"),
    bdKpi("成交", String(p.fill_count), "flat", "P-05"),
  ].join("");

  const sc = p.scheduler || {};
  const dataEl = $("#bd-data");
  if (dataEl) {
    const d = sc.data || {};
    const newest = d.newest_open_ms ? d.newest_open_ms + 3600000 : null;
    const lagMs = newest ? Date.now() - newest : null;
    const bad = (d.behind || 0) > 0 || (lagMs != null && lagMs > 2 * 3600000);
    const lagText = lagMs == null
      ? "尚未检查"
      : lagMs < 3600000
        ? `${Math.max(0, Math.round(lagMs / 60000))} 分钟前`
        : `${(lagMs / 3600000).toFixed(1)} 小时前`;
    dataEl.dataset.state = bad ? "warn" : "ok";
    dataEl.innerHTML = `截面数据 <b class="mono">${newest ? bjDateTime(newest).slice(11) : "—"}</b> · ${lagText}${
      d.behind ? ` · ${d.behind} 个标的未跟上` : ""
    }`;
  }

  const logEl = $("#bd-log");
  if (logEl) {
    const acts = bdActionRows(p, 4);
    const s0 = p.scheduler || {};
    logEl.innerHTML = acts.length
      ? acts.map((a) => `<div class="bd-act">
          <span class="t mono">${bjDateTime(a.ts).slice(11)}</span>
          <span class="w${a.tone ? ` ${a.tone}` : ""}">${esc(a.what)}</span>
          <span class="sym mono">${esc(a.symbol || "—")}</span>
          <span class="why">${esc(a.why)}</span>
          <span class="d mono">${esc(a.detail)}</span>
        </div>`).join("")
      : `<div class="bd-log-idle">
          <span>暂无仓位动作</span>
          <span>${s0.last_as_of_ms ? `截面时点 ${bjDateTime(s0.last_as_of_ms)} 未变` : "截面尚未读取，驱动还没跑出第一拍"}</span>
          <span class="mono">持仓 ${(p.positions || []).length} · 成交 ${p.fill_count}${
            s0.next_ms ? ` · 下次 ${bjDateTime(s0.next_ms).slice(11)}` : ""
          }</span>
        </div>`;
  }

  $("#bd-ladder").innerHTML = ppLadder(p, true);

  const auditEl = $("#bd-audit");
  if (auditEl) {
    const audit = (p.scheduler && p.scheduler.last && p.scheduler.last.audit) || [];
    if (!audit.length) {
      auditEl.innerHTML = '<p class="bd-line bd-muted">驱动尚未产出体检</p>';
    } else {
      const bad = audit.filter((a) => a.verdict !== "OK").length;
      auditEl.innerHTML =
        `<div class="bd-audit-sum">${audit.length - bad}/${audit.length} 合规${
          bad ? ` · <span class="bd-neg">${bad} 项违背</span>` : ""
        }</div>` +
        audit
          .map((a) => {
            const ok = a.verdict === "OK";
            const tag = ok ? "合规" : a.verdict === "WATCH" ? "观察" : "违背";
            return `<div class="bd-audit-row${ok ? "" : " bad"}">
              <span class="v">${tag}</span>
              <span class="s"><b>${esc(a.symbol)}</b> ${a.side === "LONG" ? "多" : "空"}</span>
              <span class="d mono">${a.rank ? `R${a.rank} ` : ""}${a.size_pct}%</span>
              ${ok ? "" : `<span class="r">${esc(a.reason || "")}</span>`}
            </div>`;
          })
          .join("");
    }
  }

  const schedEl = $("#bd-sched");
  if (!schedEl) return; // 推送到达时视图可能已切走

  const s = p.scheduler || {};
  const last = s.last || {};
  const g = s.guard || {};
  const tickS = s.tick_s || 60;
  const nextIn = s.next_ms ? Math.max(0, Math.round((s.next_ms - Date.now()) / 1000)) : null;
  const cyclePct = nextIn == null ? 0 : Math.min(100, Math.max(0, 100 - (nextIn / tickS) * 100));
  const budget = s.max_per_hour || 12;
  const used = s.hour_count || 0;
  const watching = (g.watching || []).length;
  // 连续无动作的拍数：只从尾部往回数，遇到有动作或阻塞就停
  const log = s.drivers || [];
  let quiet = 0;
  for (let i = log.length - 1; i >= 0; i -= 1) {
    const d = log[i];
    if ((d.actions || []).length || (d.guard_fills || []).length || d.blocked) break;
    quiet += 1;
  }
  const lastWhy = last.blocked ? last.blocked
    : last.skipped ? last.skipped
    : last.actions && last.actions.length ? last.actions.map((a) => `${a.action} ${a.symbol}`).join(" · ")
    : "尚无动作记录";
  $("#bd-sched").innerHTML = `
    <div class="bd-track">
      <div class="tk-h"><span class="k">定时 ${tickS}s</span><span class="d mono">${nextIn == null ? "—" : `${nextIn}s 后`}</span></div>
      <div class="tk-bar"><i style="width:${cyclePct.toFixed(1)}%"></i></div>
    </div>
    <div class="bd-track">
      <div class="tk-h"><span class="k">异动 ≥${((s.price_move || 0.01) * 100).toFixed(1)}%</span><span class="d mono">${used}/${budget} 次</span></div>
      <div class="tk-bar"><i class="${used >= budget ? "at-limit" : ""}" style="width:${Math.min(100, (used / budget) * 100).toFixed(1)}%"></i></div>
    </div>
    <div class="bd-track">
      <div class="tk-h"><span class="k">风控 ${g.immediate ? "即时平仓" : `${g.confirm_ticks || 3} 拍 + ${esc(g.confirm_bar || "1m")}`}</span><span class="d mono${watching ? " neg" : ""}">观察 ${watching}</span></div>
    </div>
    <p class="bd-line bd-muted bd-why" title="${esc(lastWhy)}">${esc(lastWhy)}</p>
    <p class="bd-line bd-muted">${quiet ? `连续 ${quiet} 拍无动作` : "最近一拍有动作"} · 上次 ${s.last_ms ? bjDateTime(s.last_ms).slice(11) : "—"}</p>`;

  const sig = S.signal;
  if (sig) {
    const rows = (sig.rows || []).filter((r) => r.tradable !== false);
    const groups = [["多", rows.slice(0, 3)], ["空", rows.slice(-3).reverse()]];
    $("#bd-signal").innerHTML = groups.map(([name, list]) => `
      <div class="bd-group">${name === "多" ? "▲ 多" : "▼ 空"} · 前 3 名</div>
      ${list.map((r) => bdRow([
        String(r.rank),
        esc(r.symbol),
        r.factor.toFixed(5),
        `${(r.leverage || 1).toFixed(0)}×`,
        `TP ${r.tp_pct == null || !r.sl_pct ? "—" : (Math.abs(r.tp_pct / r.sl_pct)).toFixed(2) + "R"}`,
        `SL ${r.sl_pct == null ? "—" : "1R"}`,
      ])).join("") || '<p class="bd-muted">白名单内无标的</p>'}`).join("");
  }

  const fills = (p.fills || []).slice(0, 5);
  $("#bd-fills").innerHTML = fills.length
    ? fills.map((f) => bdRow([
        bjDateTime(f.ts_ms).slice(11),
        f.event === "RESET" ? "RESET" : f.type,
        esc(f.symbol),
        f.event === "RESET" ? fmtLevel(f.cash_usdt) + " USDT"
          : `<span class="${f.realized_pnl_usdt > 0 ? "bd-pos" : f.realized_pnl_usdt < 0 ? "bd-neg" : ""}">${fmtMoney(f.realized_pnl_usdt)}</span>`,
      ])).join("")
    : `<p class="bd-muted">尚无成交</p>`;
}

async function loadBoard() {
  $("#bd-ladder").innerHTML = '<div class="annot">读取账本中…</div>';
  try {
    const [p, sig, live] = await Promise.all([api("/api/paper"), api("/api/paper/signal"), api("/api/live")]);
    S.signal = sig;
    S.live = live;
    renderBoard(p);
    renderBoardLive(live);
    applyBoardBook();
  } catch (err) {
    $("#bd-ladder").innerHTML = emptyBox(`看板读取失败：${esc(err.message)}${stamp("缺口")}`);
  }
}

/* 账本切换：同一页、两套数据，视觉上必须分得清（PRODUCT.md「模拟与实盘视觉分离」）。
   默认实盘，选择记在 localStorage，刷新不跳回模拟盘。 */
function applyBoardBook() {
  const paper = $("#bd-paper");
  const live = $("#bd-live");
  if (!paper || !live) return;
  const isLive = S.boardBook === "live";
  paper.hidden = isLive;
  live.hidden = !isLive;
  const sub = $("#bd-sub");
  if (sub) sub.textContent = isLive ? "实盘" : "模拟盘";
  const board = $(".board");
  if (board) board.dataset.book = S.boardBook;
  $$(".bd-seg-btn").forEach((b) => {
    const on = b.dataset.book === S.boardBook;
    b.classList.toggle("is-on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  if (isLive) {
    renderBoardLive(S.live);
    // 首屏或刚切过来时 S.live 为空：补一次拉取，之后交给 WS 的 live 推送
    if (!S.live) {
      api("/api/live")
        .then((d) => {
          S.live = d;
          if (S.boardBook === "live") renderBoardLive(d);
        })
        .catch(() => {});
    }
  } else if (S.paper) renderBoard(S.paper);
}

/* 实盘空状态必须能分辨「没 key / 通道锁着 / 读取失败 / 真没持仓」四种情况，
   否则一句「交易所无持仓」会把配置问题和空仓混成同一个结论（红线 5.10）。 */
function liveEmptyText(live) {
  const st = live.state || "";
  if (st === "no_keys") return "未配置密钥：.env 填 BINANCE_API_KEY / BINANCE_SECRET";
  if (st === "read_error") return `交易所读取失败：${live.error || "未知错误"}`;
  if (st === "locked") return "实盘通道未开启：.env 设 LIVE_TRADING_ENABLED=1";
  if (st === "no_positions") return "交易所无持仓（连接与密钥均正常）";
  return live.has_keys === false ? "未配置密钥" : "交易所无持仓";
}

function renderLiveWatch(live) {
  const el = $("#lv-watch");
  if (!el) return;
  const w = live.watch || {};
  if (!w.ts_ms) {
    paintHtml(el, emptyBox(`尚未巡检（每 5 分钟一次）${stamp("缺口")}`));
    return;
  }
  const when = bjDateTime(w.ts_ms).slice(5, 16);
  const src = w.source === "exchange" ? "交易所" : "本地";
  if (w.error) {
    el.innerHTML = emptyBox(`巡检读取失败：${esc(w.error)}${stamp("缺口")}`);
    return;
  }
  const items = w.items || [];
  if (!items.length) {
    paintHtml(el, `<div class="annot">巡检 ${when} · 无持仓，无需核对（${src}）</div>`);
    return;
  }
  const mark = (s) => {
    if (!s) return `<span class="mono">—</span>`;
    if (s.present === true) return `<span class="mono lv-ok">有</span>`;
    if (s.present === false) return `<span class="mono lv-miss">缺</span>`;
    return `<span class="mono lv-warn">?</span>`;
  };
  const note = (item) => {
    const parts = [];
    ["sl", "tp"].forEach((k) => {
      const s = item[k] || {};
      if (s.action) parts.push(`${k === "sl" ? "SL" : "TP"} ${s.action}`);
      else if (s.reason) parts.push(`${k === "sl" ? "SL" : "TP"} ${s.reason}`);
    });
    return parts.join(" · ") || "—";
  };
  const recon = w.recon || [];
  const alerts = (w.recent_alerts || []).slice(-4).reverse();
  paintHtml(el,
    `<div class="annot">巡检 ${when} · ${src}</div>` +
    `<div class="lv-head lv-watch"><span>标的</span><span>止损</span><span>止盈</span><span>处理</span></div>` +
    items.map((item) => `<div class="lv-row lv-watch">
        <span class="mono">${esc(item.symbol)}</span>
        <span>${mark(item.sl)}</span>
        <span>${mark(item.tp)}</span>
        <span class="annot">${esc(note(item))}</span>
      </div>`).join("") +
    (recon.length
      ? `<div class="annot lv-miss">对账 ${recon.map((r) => `${esc(shortSym(r.symbol))} ${r.local}≠${r.exchange}`).join(" · ")}</div>`
      : w.recon_checked
        ? `<div class="annot lv-ok">对账一致（${w.recon_checked} 个标的）</div>`
        : `<div class="annot">本地无成交流水，未对账</div>`) +
    (alerts.length
      ? `<div class="annot">告警 ${alerts
          .map((a) => `${a.ts_ms ? bjDateTime(a.ts_ms).slice(11, 16) : "—"} ${esc(shortSym(a.symbol))} ${esc(a.message || a.kind)}`)
          .join(" · ")}</div>`
      : ""));
}

function renderLiveEquity(live) {
  const el = $("#lv-equity");
  if (!el) return;
  const rows = live.equity_curve || [];
  if (rows.length < 2) {
    paintHtml(el, `<div class="annot">净值快照不足（每 5 分钟一条，当前 ${rows.length} 条）${stamp("缺口")}</div>`);
    return;
  }
  const vals = rows.map((r) => Number(r.equity_usdt)).filter((v) => Number.isFinite(v));
  if (vals.length < 2) {
    el.innerHTML = `<div class="annot">净值快照不可用${stamp("缺口")}</div>`;
    return;
  }
  const w = 100;
  const h = 34;
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const mid = (min + max) / 2;
  // 纵轴至少覆盖净值的 0.5%（且不小于 0.01 USDT）：10 USDT 的账户里 0.01 的波动
  // 铺满整张图会像剧烈震荡，实际只是噪声。轴范围写在脚注里，不靠视觉暗示。
  const half = Math.max((max - min) / 2, Math.abs(mid) * 0.005, 0.005);
  const lo = mid - half;
  const hi = mid + half;
  const x = (i) => (i / (vals.length - 1)) * w;
  const y = (v) => h - 1 - ((v - lo) / (hi - lo)) * (h - 2);
  const pts = vals.map((v, i) => `${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(" ");
  const baseY = y(vals[0]).toFixed(2);
  const delta = vals[vals.length - 1] - vals[0];
  const last = rows[rows.length - 1];
  const flat = max - min < Math.max(Math.abs(mid) * 0.0005, 1e-4);
  // 10 USDT 级别的账户，两位小数会把 10.061 和 10.067 显示成同一个数；
  // 这张图专门用三位小数，避免「图在动、数字没变」的错觉。
  const e3 = (v) => (Number.isFinite(Number(v)) ? Number(v).toFixed(3) : "—");
  // 手机端只留两行短句：末值/变动/点数/时间一行，起点与高低一行。
  // 纵轴范围与「低/高」完全重合时不重复写（区间决定轴范围时它们本来就是同一个数）。
  const axisNote = Math.abs(lo - min) > 1e-9 || Math.abs(hi - max) > 1e-9
    ? ` · 纵轴 ${e3(lo)}–${e3(hi)}`
    : "";
  paintHtml(el, `
    <svg class="lv-spark" data-sign="${delta > 0 ? "pos" : delta < 0 ? "neg" : "flat"}" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="实盘权益曲线">
      <line class="lv-spark-base" x1="0" y1="${baseY}" x2="${w}" y2="${baseY}"></line>
      <polyline points="${pts}" fill="none"></polyline>
    </svg>
    <div class="annot lv-note" data-sign="${delta > 0 ? "pos" : delta < 0 ? "neg" : "flat"}">
      末 <span class="lv-note-v">${e3(vals[vals.length - 1])}</span>
      <span class="${delta > 0 ? "bd-pos" : delta < 0 ? "bd-neg" : ""}">${(delta > 0 ? "+" : "") + e3(delta)}</span>
      · ${vals.length} 点 · ${bjDateTime(last.ts_ms).slice(11, 16)}
    </div>
    <div class="annot lv-note">
      起 ${e3(vals[0])} · 低 ${e3(min)} / 高 ${e3(max)}${flat ? " · 基本平线" : axisNote}
    </div>`);
}

function renderBoardLive(live) {
  if (!$("#bd-live")) return;
  const strip = $("#lv-strip");
  const pos = $("#lv-pos");
  const orders = $("#lv-orders");
  const rank = $("#lv-rank");
  if (!live) {
    paintHtml(strip, "");
    paintHtml(pos, emptyBox(`实盘状态未读取${stamp("缺口")}`));
    paintHtml(rank, "");
    paintHtml($("#lv-ladder"), "");
    paintHtml($("#lv-watch"), "");
    paintHtml($("#lv-equity"), "");
    paintHtml(orders, "");
    return;
  }
  const acc = live.account || {};
  const inc = live.today_income || {};
  const today = live.today || {};
  const limitations = live.error ? `<span class="annot">读取失败：${esc(live.error)}</span>` : "";
  paintHtml(strip, [
    bdKpi("账户权益", acc.equity_usdt == null ? "—" : lvUsd(acc.equity_usdt), signOf(acc.equity_usdt), "L-00", true),
    bdKpi("可用保证金", acc.available_usdt == null ? "—" : lvUsd(acc.available_usdt), "flat", "L-00"),
    bdKpi("未实现盈亏", acc.unrealized_usdt == null ? "—" : fmtMoney(acc.unrealized_usdt), signOf(acc.unrealized_usdt), "L-00"),
    bdKpi("已实现盈亏", inc.realized == null ? "—" : fmtMoney(inc.realized), signOf(inc.realized), "L-07"),
    bdKpi("手续费", inc.commission == null ? "—" : fmtMoney(inc.commission), "flat", "L-07"),
    bdKpi(
      "资金费",
      inc.funding == null ? "—" : fmtMoney(-inc.funding),
      inc.funding == null ? "flat" : -inc.funding > 0 ? "down" : "up",
      "L-07",
    ),
    bdKpi(
      "占用保证金",
      `${(Number(today.open_margin_usdt) || 0).toFixed(2)} / ${live.limits?.max_daily_margin ?? "—"} USDT · ${today.orders ?? "—"} 笔`,
      "flat",
      "L-02",
    ),
  ].join(""));

  const rows = live.positions || [];
  // 止损/止盈来自模型截面（1.5×ATR / 5×ATR），实盘挂的是交易所侧条件单，这里只做对照
  const bySig = {};
  ((S.signal || {}).rows || []).forEach((r) => {
    bySig[r.symbol] = r;
  });
  const guardOf = (p) => {
    const s = bySig[p.symbol];
    if (!s || p.entry_price == null) return { sl: null, tp: null };
    const dir = p.side === "LONG" ? 1 : -1;
    const base = Number(p.entry_price);
    return {
      // 多头的止损在开仓价下方、止盈在上方；空头相反。用 ±|pct| 而不是直接乘符号，
      // 否则多头的 SL 会跑到开仓价右边，和 TP 画在同一侧。
      sl: s.sl_pct == null ? null : base * (1 - dir * Math.abs(Number(s.sl_pct))),
      tp: s.tp_pct == null ? null : base * (1 + dir * Math.abs(Number(s.tp_pct))),
    };
  };
  if (!rows.length) {
    paintHtml(pos, emptyBox(`${liveEmptyText(live)}${limitations}`));
  } else {
    paintHtml(pos, `<div class="lv-head lv-pos"><span>标的</span><span>方向</span><span>数量</span><span>浮盈亏</span><span>强平</span></div>` +
      rows.map((p) => `<div class="lv-row lv-pos" data-sign="${signOf(p.unrealized_usdt)}">
        <span class="mono">${esc(p.symbol)}</span>
        <span class="lv-side" data-side="${esc(p.side)}">${p.side === "LONG" ? "多" : "空"}</span>
        <span class="mono">${fmtQty(p.qty)}</span>
        <span class="mono lv-pnl">${fmtMoney(p.unrealized_usdt)}</span>
        <span class="mono">${p.liq_price ? fmtLevel(p.liq_price) : "—"}</span>
      </div>`).join(""));
  }

  // 实盘没有账本里的 sl_price/tp_price，用截面的 1.5×/5×ATR 折算成同一张阶梯图
  const lad = rows.map((p) => {
    const g = guardOf(p);
    const dir = p.side === "LONG" ? 1 : -1;
    const qty = Math.abs(Number(p.qty) || 0);
    return {
      symbol: p.symbol,
      side: p.side === "LONG" ? "多" : "空",
      qty: dir * qty,
      entry_price: Number(p.entry_price),
      mark_price: Number(p.mark_price),
      sl_price: g.sl,
      tp_price: g.tp,
      unrealized_usdt: Number(p.unrealized_usdt || 0),
      notional_usdt: qty * Number(p.mark_price || 0),
      leverage: Number(p.leverage || 1),
      repriced: true,
    };
  });
  const ladderBox = $("#lv-ladder");
  if (ladderBox) paintHtml(ladderBox, ppLadder({ positions: lad }, true));

  // 模型对白名单标的的当前判断：实盘的下单依据就是这张表
  const targets = ((S.signal || {}).rows || []).filter((r) => r.tradable);
  const held = new Set(rows.map((p) => p.symbol));
  const advice = live.advice || {};
  paintHtml(rank, targets.length
    ? `<div class="annot">${bjDateTime((S.signal || {}).as_of_ms || Date.now()).slice(5, 16)} · ${targets.length} 个标的${
        live.auto && live.auto.enabled
          ? ` · <span class="lv-ok">自动开仓</span>`
          : ` · <span class="lv-miss">自动开仓关</span>`}</div>` +
      `<div class="lv-head lv-rank"><span>标的</span><span>排名</span><span>ATR</span><span>方向</span><span>建议</span></div>` +
      targets.map((r) => `<div class="lv-row lv-rank">
        <span class="mono">${esc(r.symbol)}</span>
        <span class="mono">${r.rank ?? "—"}</span>
        <span class="mono">${(Number(r.atr_pct) * 100).toFixed(2)}%</span>
        <span class="lv-side" data-side="${r.side === "BUY" ? "LONG" : "SHORT"}">${r.side === "BUY" ? "多" : "空"}</span>
        <span class="mono">${held.has(r.symbol)
          ? "已持有"
          : advice[r.symbol]
            ? `${fmtQty(advice[r.symbol].qty)} 手`
            : "未建"}</span>
      </div>`).join("")
    : emptyBox(`截面未读取${stamp("缺口")}`));

  // 只列真正成交的回执：ERROR 是交易所拒单，已经在「仓位异动」群里报过，
  // 留在面板上只会把列表撑长、把成交单挤出视野
  const recent = (live.recent || []).filter((o) => o.status === "SENT");
  const limits = live.limits || {};
  const head = `<div class="annot">单笔 ≤ ${limits.max_order_margin ?? "—"} · 占用 ≤ ${limits.max_daily_margin ?? "—"} · ${limits.max_orders_per_minute ?? "—"} 单/分</div>`;
  paintHtml(orders, head + (recent.length
    ? recent.map((o) => `<div class="lv-row lv-row-order">
        <span class="mono">${bjDateTime(o.ts_ms).slice(11)}</span>
        <span class="mono">${esc(o.symbol)}</span>
        <span class="lv-side" data-side="${esc(o.side)}">${o.side === "BUY" ? "买" : "卖"}</span>
        <span class="mono">${fmtQty(o.quantity)}</span>
        <span class="mono">${fmtUsd(o.notional_usdt)}</span>
        <span class="mono lv-ok">${esc(o.status)}</span>
      </div>`).join("")
    : `<div class="annot">今日没有实盘成交回执</div>`) + (limitations ? `<div class="annot">${limitations}</div>` : ""));
  renderLiveWatch(live);
  renderLiveEquity(live);
}

function bindBoard() {
  $$(".bd-seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const book = btn.dataset.book === "paper" ? "paper" : "live";
      if (book === S.boardBook) return;
      S.boardBook = book;
      localStorage.setItem("quanty.board.book", book);
      applyBoardBook();
    });
  });
  applyBoardBook();
  const btn = $("#bd-full");
  if (!btn) return;
  const board = $(".board");
  // 按钮里有图标，改文案只能动 label，不能整个 textContent 覆盖
  const paint = (text) => {
    const el = $("#bd-full-label");
    if (el) el.textContent = text;
  };
  const sync = () => paint(document.fullscreenElement === board ? "退出全屏" : "全屏");
  btn.addEventListener("click", async () => {
    try {
      if (document.fullscreenElement === board) await document.exitFullscreen();
      else await board.requestFullscreen();
    } catch (err) {
      paint("全屏不可用");
      btn.title = String(err && err.message ? err.message : err);
    }
  });
  if (!S.fsBound) {
    S.fsBound = true;
    document.addEventListener("fullscreenchange", () => {
      const b = $(".board");
      if (!b) return;
      const el = $("#bd-full-label");
      if (el) el.textContent = document.fullscreenElement === b ? "退出全屏" : "全屏";
      renderBoard(S.paper); // 尺寸变了，重排一次
    });
  }
  sync();
}

/* ---- 山寨异动（#altcoin）：独立模拟盘账本，只看 24h 涨幅榜前 50 的 1m 放量突破 ---- */

function altcoinLayout() {
  return `
  <section class="board alt-board">
    <header class="board-head">
      <div class="bd-title">山寨异动<span class="bd-sub">1m 放量突破 · 涨幅榜前 50</span><span class="bd-data" id="alt-data"></span></div>
      <div class="bd-tools">
        <span class="alt-clock mono" id="alt-clock">--:--:--</span>
        <span class="alt-flag">独立模拟盘</span>
        <button class="alt-reset" type="button" id="alt-reset" title="重置独立模拟盘（需填原因）">重置</button>
        <button class="bd-full" type="button" id="alt-full" title="铺满显示器，Esc 退出">
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 2.5H2.5V6M10 2.5h3.5V6M6 13.5H2.5V10M10 13.5h3.5V10"/></svg>
          <span id="alt-full-label">全屏</span>
        </button>
      </div>
    </header>

    <div class="bd-strip" id="alt-strip"></div>

    <div class="bd-panel alt-scan">
      <div class="bd-cap">扫描进度 <span class="ref">ALT-01</span><span class="annot" id="alt-rule"></span></div>
      <div id="alt-scan" class="bd-body"></div>
    </div>

    <div class="bd-panel alt-pos-panel">
      <div class="bd-cap">持仓 <span class="ref">ALT-03</span><span class="annot" id="alt-pos-cap"></span>
        <select id="alt-chart-iv" class="alt-select alt-select-first" title="K 线周期">
          <option value="1m">1m</option>
          <option value="3m">3m</option>
          <option value="5m">5m</option>
          <option value="15m">15m</option>
          <option value="1h">1h</option>
          <option value="4h">4h</option>
        </select>
        <select id="alt-chart-every" class="alt-select" title="K 线刷新间隔">
          <option value="1">图 1s</option>
          <option value="3">图 3s</option>
          <option value="5">图 5s</option>
          <option value="10">图 10s</option>
        </select>
      </div>
      <div id="alt-pos" class="bd-body alt-pos-row"></div>
    </div>

    <div class="board-grid alt-grid" id="alt-grid">
      <div class="bd-panel alt-universe">
        <div class="bd-cap">涨幅榜 · 前 50 <span class="ref">ALT-02</span><span class="annot">24h 成交额 ≥ 5M · 排除 BTC/ETH · 只做多</span></div>
        <div id="alt-universe" class="bd-body"></div>
      </div>
      <div class="alt-split" id="alt-split" role="separator" aria-orientation="vertical"
        aria-label="拖动调整左右宽度，双击恢复 1:1" tabindex="0"></div>
      <div class="bd-side alt-side">
        <div class="bd-panel">
          <div class="bd-cap">最近触发 <span class="ref">ALT-04</span></div>
          <div id="alt-signals" class="bd-body"></div>
        </div>
        <div class="bd-panel">
          <div class="bd-cap">模拟账本 <span class="ref">ALT-05</span><span class="annot">独立于主模拟盘</span>
            <button type="button" id="alt-history" class="alt-detail-btn">历史明细</button>
          </div>
          <div id="alt-book" class="bd-body"></div>
        </div>
      </div>
    </div>

    <dialog id="alt-detail" class="alt-dialog" aria-labelledby="alt-detail-title">
      <div class="alt-dialog-head">
        <h3 id="alt-detail-title">持仓明细</h3>
        <button type="button" id="alt-detail-close" class="alt-detail-btn">关闭</button>
      </div>
      <div id="alt-detail-body" class="alt-dialog-body"></div>
    </dialog>
  </section>`;
}

function altAgo(ms) {
  if (!ms) return "—";
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  return `${(s / 3600).toFixed(1)} 小时前`;
}

function paintAltDataBadge(data) {
  const dataEl = $("#alt-data");
  if (!dataEl || !data) return;
  const cfg = data.config || {};
  const last = data.last || {};
  const ts = last.ts_ms || data.universe_ts_ms;
  const lagS = ts ? Math.round((Date.now() - ts) / 1000) : null;
  const bad = !data.enabled || (lagS != null && lagS > Math.max(90, (cfg.scan_s || 20) * 4));
  dataEl.dataset.state = bad ? "warn" : "ok";
  dataEl.innerHTML = ts
    ? `最近一拍 <b class="mono">${bjDateTime(ts).slice(11)}</b> · ${altAgo(ts)}${data.enabled ? "" : " · 未启用"}`
    : "尚未跑出第一拍";
}

function altVol(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  return n >= 1e9 ? `${(n / 1e9).toFixed(1)}B` : `${(n / 1e6).toFixed(1)}M`;
}

// 老状态文件里 triggers/entries 存的是计数，新的一拍存的是标的列表：两种都要能渲染
function altCount(v) {
  return Array.isArray(v) ? v.length : Number(v || 0);
}

const ALT_FILL_LABEL = {
  ALT_BREAKOUT: "突破开仓",
  ALT_RANGE: "区间开仓",
  ALT_AMBUSH: "埋伏开仓",
  ALT_FAST: "急拉开仓",
  SL: "止损",
  TP: "止盈",
  TIME: "时间止损",
  FAIL03R: "0.3R 失效",
  STALL: "无波动离场",
  FAKE: "诱多回撤",
  UNHOLD: "突破失守",
  RESET: "重置",
};

// 四种入场路径：突破 / 区间 / 埋伏 / 5s 急拉。老账本没有 kind 时按突破显示。
const ALT_KIND_LABEL = { breakout: "突破", range: "区间", ambush: "埋伏", fast: "急拉" };
const altKind = (k) => ALT_KIND_LABEL[k] || "突破";

// 这一类入场到底在赌什么：参数从 /api/altcoin 的 config 读，改配置后这里跟着变
function altKindRule(kind, cfg) {
  const holdNote = cfg.fail_enabled === false
    ? "长线模式：不设 0.3R 失效、不设无波动离场，最多扛 24 小时"
    : `跌破开仓价 ${cfg.fail_r || 0.3}R 且 1m 收阴立即离场${cfg.stall_enabled === false ? "" : "，5 分钟无波动离场"}`;
  const holdTxt = (m) => (Number(m) >= 60 ? `${Math.round(Number(m) / 60)} 小时` : `${Number(m)} 分钟`);
  if (kind === "fast") {
    return `5s 单根涨幅 ≥${((cfg.fast_ret_5s || 0.0035) * 100).toFixed(2)}%（或 3 根累计 ≥0.6%，且最后一根 ≥${((cfg.fast_cum_last || 0.00175) * 100).toFixed(2)}%）、量比 ≥${cfg.fast_vol_ratio || 3}×、突破前 ${cfg.fast_level_bars || 12} 根 5s（60 秒）最高；最近两根 5s 主动买占比 ≥${((cfg.fast_buy_share || 0.6) * 100).toFixed(0)}%、单笔最大成交 ≤25%；并且必须过 1m 结构：最近 3 根 1m 低点/收盘抬高、站上前 5 根高、当前 1m ≥${((cfg.fast_one_m_ret || 0.01) * 100).toFixed(1)}%；突破后 5s 没跌回才进；入场 ${cfg.fast_hold_check || 15} 秒内跌回突破位立即撤；${holdNote}。`;
  }
  if (kind === "range") {
    return `60 分钟箱体宽度 ${((cfg.range_min_width || 0.022) * 100).toFixed(1)}%–${((cfg.range_max_width || 0.12) * 100).toFixed(0)}%，现价落在箱体底部 ${((cfg.range_entry_zone || 0.15) * 100).toFixed(0)}% 内才做多；止损 = 箱体下沿再低 0.6%；目标 = 下沿 + ${((cfg.range_tp_frac || 0.85) * 100).toFixed(0)}% 区间高度；${holdTxt(cfg.range_time_stop || 20)}没到目标撤；${holdNote}。`;
  }
  if (kind === "ambush") {
    return `日线收在 MA20 上方、1h MA20 上行、现价回踩到 1h MA20 的 −3%~+1%、且不破最近 24 根 1h 低点；最近一根 1m 收阳并站上 5 根均线才进场；止损 = 结构低点再低 0.5%；${holdTxt(cfg.ambush_time_stop || 240)}没走起来撤。`;
  }
  return `1m 实时涨幅 ≥${((cfg.min_ret_pct || 0) * 100).toFixed(1)}%、量比 ≥${cfg.volume_ratio || 0}×、最近 ${cfg.structure_bars || 3} 根 1m 低点与收盘都在抬高，且收盘站上前 ${cfg.breakout_lookback || 5} 根最高；1m 涨幅 ÷ 止损宽度 ≥${cfg.min_impulse_ratio || 1}，入场 ${cfg.break_hold_check || 20} 秒内跌回突破位立即撤；止损 = ${cfg.sl_atr_mult || 1.5}×5m ATR；不设固定止盈，峰值回撤 ${cfg.trail_r || 0.7}R 离场；${holdNote}。`;
}

// 山寨币价格可能只有 0.02 甚至 0.000001，两位小数会把不同价位显示成同一个数
function altPx(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  if (n === 0) return "0";
  const abs = Math.abs(n);
  const digits = abs >= 1000 ? 2 : abs >= 1 ? 4 : abs >= 0.01 ? 6 : 8;
  return n.toFixed(digits).replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
}

const ALT_IV_MS = { "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000 };

// 当前该画哪份 K 线：1m 用每拍推送里带的（WS 零 weight），其它周期用按需拉的缓存
function altChartOf(pos) {
  const iv = S.altChartIv || "1m";
  if (iv === "1m") return pos.chart || null;
  return S.altChartData[`${pos.symbol}:${iv}`] || null;
}

// 非 1m 周期走 REST：5 秒内不重复取，失败也留一条空记录等下一轮重试
function ensureAltCharts(positions) {
  const iv = S.altChartIv || "1m";
  if (iv === "1m" || !positions.length) return;
  const now = Date.now();
  positions.forEach((pos) => {
    const key = `${pos.symbol}:${iv}`;
    const hit = S.altChartData[key];
    if (hit && now - (hit.at || 0) < 5000) return;
    if (S.altChartPending[key]) return;
    S.altChartPending[key] = true;
    api(`/api/altcoin/chart?symbol=${encodeURIComponent(pos.symbol)}&interval=${encodeURIComponent(iv)}&limit=80`)
      .then((data) => {
        S.altChartData[key] = { ...data, at: Date.now() };
      })
      .catch(() => {
        S.altChartData[key] = { candles: [], at: Date.now() };
      })
      .finally(() => {
        delete S.altChartPending[key];
        if (S.altcoin && S.current === "altcoin") {
          S.altChartAt = 0; // 标记到期，下一拍立刻用新数据重绘
          renderAltcoin(S.altcoin);
        }
      });
  });
}

// 持仓标的的 K 线：带开仓/失效/止损三条线，量程把三条线一起包住。
// big = 明细弹窗放大版：画幅更高、少 20 根、刻度更大。
function altPosChart(pos, big = false) {
  const chart = altChartOf(pos);
  const all = (chart && chart.candles) || [];
  const candles = big ? all.slice(-60) : all;
  if (!candles.length) return "";
  const iv = (chart && chart.interval) || S.altChartIv || "1m";
  const W = big ? 860 : 640;
  const H = big ? 320 : 168;
  const axisFont = big ? 13 : 12;
  const padT = big ? 24 : 20;
  const padB = big ? 24 : 18;
  const n = candles.length;

  let hi = -Infinity;
  let lo = Infinity;
  candles.forEach((c) => {
    hi = Math.max(hi, c[2]);
    lo = Math.min(lo, c[3]);
  });
  const lines = [
    { p: Number(pos.entry_price || 0), label: "开仓", color: "var(--ink)", dash: "5 3" },
    { p: Number(pos.fail_price || 0), label: "失效", color: "var(--ink-2)", dash: "2 3" },
    { p: Number(pos.sl_price || 0), label: "止损", color: "var(--bad)", dash: "2 3" },
  ].filter((x) => x.p > 0);
  lines.forEach((x) => {
    hi = Math.max(hi, x.p);
    lo = Math.min(lo, x.p);
  });
  const margin = (hi - lo) * 0.06 || hi * 0.002 || 1;
  hi += margin;
  lo -= margin;

  // 左右边距按「实际要写的最长数字」算，而不是固定 54px：
  // 小币 0.00750767 这种 8 位小数不会再被裁掉，右侧价位标签也留够宽度。
  const px = altPx;
  const ticks = [0, 1, 2, 3].map((g) => lo + ((hi - lo) * g) / 3);
  const tickLen = Math.max(...ticks.map((t) => px(t).length));
  const padL = Math.max(big ? 64 : 46, Math.ceil(tickLen * axisFont * 0.62) + 12);
  const levelLen = Math.max(...lines.map((l) => `${l.label} ${px(l.p)}`.length), 1);
  const padR = Math.max(big ? 104 : 76, Math.ceil(levelLen * axisFont * 0.62) + 14);

  const ph = H - padT - padB;
  const step = (W - padL - padR) / n;
  const bw = Math.max(1.2, Math.min(big ? 9 : 6, step * 0.62));
  const x = (i) => padL + step * (i + 0.5);
  const y = (p) => padT + ((hi - p) / (hi - lo)) * ph;

  const marks = candles.map((c, i) => {
    const [, o, h, l, close] = c;
    const up = close >= o;
    const color = up ? "var(--ok)" : "var(--bad)";
    const cx = x(i);
    const top = y(Math.max(o, close));
    const bh = Math.max(1, y(Math.min(o, close)) - top);
    return `<line x1="${cx.toFixed(1)}" y1="${y(h).toFixed(1)}" x2="${cx.toFixed(1)}" y2="${y(l).toFixed(1)}" stroke="${color}" stroke-width="1" vector-effect="non-scaling-stroke"/>` +
      `<rect x="${(cx - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" fill="${up ? "var(--paper)" : color}" stroke="${color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`;
  }).join("");

  // 三条价位标签挤在一起会互相盖住：按 y 排序后强制拉开最小间距，线仍画在真实价位上
  const gap = big ? 18 : 14;
  const placed = lines.map((l) => ({ ...l, ty: y(l.p) })).sort((a, b) => a.ty - b.ty);
  for (let i = 1; i < placed.length; i += 1) {
    if (placed[i].ty - placed[i - 1].ty < gap) placed[i].ty = placed[i - 1].ty + gap;
  }
  const bottom = H - padB - 2;
  const over = placed.length ? placed[placed.length - 1].ty - bottom : 0;
  if (over > 0) placed.forEach((l) => { l.ty -= over; });
  if (placed.length && placed[0].ty < padT + 4) {
    const lift = padT + 4 - placed[0].ty;
    placed.forEach((l) => { l.ty += lift; });
  }

  const levels = placed.map((l) => {
    const yy = y(l.p).toFixed(1);
    return `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="${l.color}" stroke-width="1" stroke-dasharray="${l.dash}" vector-effect="non-scaling-stroke"/>` +
      `<text x="${W - padR + 8}" y="${(l.ty + 4).toFixed(1)}" class="axis">${l.label} ${px(l.p)}</text>`;
  }).join("");

  // 左侧价格纵轴：4 条细线 + 刻度，直接读出价位
  const grid = ticks.map((price) => {
    const yy = y(price).toFixed(1);
    return `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="var(--line)" stroke-width="1" vector-effect="non-scaling-stroke"/>` +
      `<text x="${padL - 6}" y="${(Number(yy) + 4).toFixed(1)}" class="axis" text-anchor="end">${px(price)}</text>`;
  }).join("");

  // 小时级周期只写 HH:mm 会分不清哪一天，改成 MM-DD HH:mm
  const longIv = (ALT_IV_MS[iv] || 0) >= 3_600_000;
  const fmtT = (ms) => (longIv ? bjDateTime(ms).slice(5, 16) : bjDateTime(ms).slice(11, 16));
  const t0 = fmtT(candles[0][0]);
  const t1 = fmtT(candles[n - 1][0]);
  const stampNow = bjDateTime(chart && chart.at ? chart.at : Date.now()).slice(11);
  return `<svg class="alt-chart${big ? " alt-chart-lg" : ""}" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(shortSym(pos.symbol))} 最近 ${n} 根 ${esc(iv)} K 线（含未收盘）">
    ${grid}
    <line x1="${padL}" y1="${padT + ph}" x2="${W - padR}" y2="${padT + ph}" stroke="var(--line-strong)" stroke-width="1" vector-effect="non-scaling-stroke"/>
    ${levels}${marks}
    <text x="${W - padR}" y="${big ? 14 : 12}" class="axis" text-anchor="end">${esc(iv)} · 更新 ${stampNow}</text>
    <text x="${padL}" y="${H - 4}" class="axis">${t0}</text>
    <text x="${W - padR}" y="${H - 4}" class="axis" text-anchor="end">${t1}</text>
  </svg>`;
}

function altStatus(symbol, ctx) {
  if (ctx.held.has(symbol)) return ["pos", "持仓"];
  const until = (ctx.cooldown[symbol] || 0) + ctx.cooldownS * 1000;
  if (until > ctx.now) return ["cool", `冷却 ${Math.ceil((until - ctx.now) / 60000)}m`];
  if (ctx.hot.has(symbol)) return ["hit", "触发"];
  return ["idle", "待机"];
}

function renderAltcoin(data) {
  if (!data) return;
  S.altcoin = data;
  const strip = $("#alt-strip");
  if (!strip) return;

  const p = data.paper || {};
  const cfg = data.config || {};
  const last = data.last || {};
  const now = Date.now();
  // 0 是合法值（不冷却），不能用 || 兜底成 1800
  const cooldownS = cfg.cooldown_s != null ? Number(cfg.cooldown_s) : 1800;
  const maxPos = (cfg.max_positions || 2) + (cfg.ambush_on ? cfg.ambush_max_positions || 1 : 0);
  const positions = p.positions || [];
  const universe = data.universe || [];
  const signals = data.signals || [];
  const held = new Set(positions.map((x) => x.symbol));

  const sigMap = {};
  signals.forEach((s) => {
    const prev = sigMap[s.symbol];
    if (!prev || (s.ts_ms || 0) > (prev.ts_ms || 0)) sigMap[s.symbol] = s;
  });
  // 10 分钟内触发过才算「正在异动」，更早的只留在触发台账里
  const hot = new Set();
  Object.entries(sigMap).forEach(([sym, s]) => {
    if (now - (s.ts_ms || 0) <= 10 * 60 * 1000) hot.add(sym);
  });
  const cooling = Object.values(data.cooldown || {}).filter((ts) => now - (ts || 0) < cooldownS * 1000).length;

  // 数据新鲜度：一拍 20 秒，落后超过 1.5 分钟就是停了
  paintAltDataBadge(data);

  const start = Number(p.start_cash_usdt || 100);
  paintHtml(strip, [
    bdKpi("模拟净值 USDT", fmtLevel(p.equity_usdt), signOf((p.equity_usdt || 0) - start), "A-01", true),
    bdKpi("收益率", fmtPct(p.return_pct), signOf(p.return_pct), "A-01", true),
    bdKpi("浮盈 USDT", fmtMoney(p.unrealized_usdt), signOf(p.unrealized_usdt), "A-02", positions.length > 0),
    bdKpi("已实现 USDT", fmtMoney(p.realized_pnl), signOf(p.realized_pnl), "A-02"),
    bdKpi("持仓", `${positions.length}/${maxPos}`, "flat", "A-03"),
    bdKpi("候选池", String(universe.length), "flat", "A-04"),
    bdKpi("本拍扫描", String(last.scanned || 0), "flat", "A-04"),
    bdKpi("冷却中", String(cooling), "flat"),
  ].join(""));

  const rule = $("#alt-rule");
  if (rule) {
    const exit = cfg.tp_r > 0
      ? `+${cfg.tp_r}R 止盈`
      : `不设止盈 · 峰值回撤 ${cfg.trail_r || 0.7}R 离场`;
    const ctx10 = cfg.context_10m_on
      ? `10m：≥${((cfg.context_ret_10m || 0) * 100).toFixed(1)}% · 量比 ≥${cfg.context_vol_10m || 0}× ｜ `
      : "10m 仅记录 ｜ ";
    rule.textContent = `60s：1m 实时 ≥${((cfg.min_ret_pct || 0) * 100).toFixed(1)}% · 量比 ≥${cfg.volume_ratio || 0}× · 最近 ${cfg.structure_bars || 3} 根 1m 抬高 · 前 ${cfg.breakout_lookback || 5} 根高点 ｜ ${ctx10}回抽 >${((cfg.max_slip_pct || 0) * 100).toFixed(1)}% 放弃 ｜ 冲击/止损 ≥${cfg.min_impulse_ratio || 1} ｜ 突破失守 ${cfg.break_hold_check || 20}s 内撤 ｜ 止损 ${cfg.sl_atr_mult || 0}×5m ATR ｜ ${exit} ｜ ${cfg.fail_enabled === false ? "长线扛单：无 0.3R 失效 / 无波动离场" : `跌破开仓价 ${cfg.fail_r || 0.3}R + 1m 收阴离场`} ｜ 最长 ${Math.round((cfg.time_stop_min || 60) / 60)}h${cfg.range_on ? ` ｜ 区间：箱体 ${((cfg.range_min_width || 0) * 100).toFixed(1)}–${((cfg.range_max_width || 0) * 100).toFixed(0)}% · 下沿 ${((cfg.range_entry_zone || 0) * 100).toFixed(0)}% 内做多 · 目标 ${((cfg.range_tp_frac || 0) * 100).toFixed(0)}% 高度` : ""}${cfg.ambush_on ? ` ｜ 埋伏：${((cfg.ambush_margin_pct || 0.1) * 100).toFixed(0)}% 权益 · 日线 + 1h MA20 回踩 · ${cfg.ambush_scan_s || 300}s 一扫 · 最多 ${cfg.ambush_max_positions || 1} 笔` : ""}${cfg.fast_on ? ` ｜ 急拉：5s ≥${((cfg.fast_ret_5s || 0.0035) * 100).toFixed(2)}% · 主动买 ≥${((cfg.fast_buy_share || 0.6) * 100).toFixed(0)}% · 站稳一根 5s` : ""}`;
  }

  const scanEl = $("#alt-scan");
  if (scanEl) {
    const total = last.universe || universe.length || 0;
    const scanned = last.scanned || 0;
    const pct = total ? Math.min(100, (scanned / total) * 100) : 0;
    const errs = (last.errors || []).length;
    scanEl.innerHTML = `
      <div class="bd-track">
        <div class="tk-h"><span class="k">本拍扫描 ${scanned}/${total}</span><span class="d mono">${(data.feed && data.feed.ready) ? "行情 WS" : "行情 REST"} · 巡检 ${cfg.manage_s || 1}s · 扫描 ${cfg.scan_s || 1}s · 榜单 ${cfg.rank_s || 20}s</span></div>
        <div class="tk-bar"><i style="width:${pct.toFixed(1)}%"></i></div>
      </div>
      <div class="alt-scan-line mono">
        <span>触发 <b>${altCount(last.triggers)}</b></span>
        <span>开仓 <b>${altCount(last.entries)}</b></span>
        <span>平仓 <b>${altCount(last.exits)}</b></span>
        <span>冷却 <b>${cooling}</b></span>
        <span class="${errs ? "bd-neg" : "bd-muted"}">错误 ${errs}</span>
      </div>`;
  }

  const ctx = { held, cooldown: data.cooldown || {}, cooldownS, now, hot };
  const uniEl = $("#alt-universe");
  if (uniEl) {
    if (!universe.length) {
      paintHtml(uniEl, emptyBox(`候选池尚未刷新，等下一拍（≤${cfg.rank_s || 60} 秒）${stamp("缺口")}`));
    } else {
      const rows = universe.map((r, i) => {
        const [kind, label] = altStatus(r.symbol, ctx);
        const sig = hot.has(r.symbol) ? sigMap[r.symbol] : null;
        const sigText = sig ? `+${(sig.ret_1m * 100).toFixed(2)}% ×${Number(sig.vol_ratio || 0).toFixed(1)}` : "—";
        return `<div class="alt-urow" data-held="${held.has(r.symbol) ? "1" : "0"}">
          <span class="r mono">${i + 1}</span>
          <span class="s mono" title="${esc(r.symbol)}">${esc(shortSym(r.symbol))}</span>
          <span class="c mono">${r.change_pct > 0 ? "+" : ""}${Number(r.change_pct || 0).toFixed(2)}%</span>
          <span class="v mono">${altVol(r.quote_vol_usdt)}</span>
          <span class="g mono">${sigText}</span>
          <span class="alt-st" data-k="${kind}">${label}</span>
        </div>`;
      }).join("");
      paintHtml(uniEl, `
        <div class="alt-uhead">
          <span>#</span><span>标的</span><span class="tr">24h</span><span class="tr">成交额</span><span class="tr">1m 触发</span><span class="tr">状态</span>
        </div>${rows}`);
    }
  }

  const posCap = $("#alt-pos-cap");
  if (posCap) posCap.textContent = `${positions.length}/${maxPos} · 单笔风险 ${((cfg.risk_per_trade_pct || 0) * 100).toFixed(1)}% · ${cfg.leverage || 8}x`;
  const posEl = $("#alt-pos");
  // 持仓图按用户选的间隔重绘；文字与浮盈仍随每拍推送更新
  const chartEveryMs = Math.max(1, Number(S.altChartEvery) || 3) * 1000;
  const chartDue = Date.now() - (S.altChartAt || 0) >= chartEveryMs;
  if (chartDue) {
    S.altChartAt = Date.now();
    if ((S.altChartIv || "1m") !== "1m") ensureAltCharts(positions);
  }
  const chartCache = {};
  if (posEl) {
    // 始终按仓位槽位数铺满：没持仓也保留两个空槽，一眼看出「现在是空仓」而不是版面缺一块
    const slots = Math.max(Number(cfg.max_positions) || 2, positions.length);
    const cards = positions.map((pos) => {
        const entry = Number(pos.entry_price || 0);
        const repriced = pos.repriced !== false;
        const mark = Number(pos.mark_price || entry);
        const baseSl = Number(pos.base_sl || 0);
        const unitR = baseSl > 0 ? Math.abs(entry - baseSl) : 0;
        const rNow = unitR > 0 ? (mark - entry) / unitR : null;
        const upl = repriced ? Number(pos.unrealized_usdt || 0) : null;
        const uplPct = upl == null || !pos.margin_usdt ? null : upl / Number(pos.margin_usdt);
        const ckey = `${pos.symbol}:${pos.opened_ms || 0}:${S.altChartIv || "1m"}`;
        let chartHtml = altPosChart(pos);
        if (!chartDue && S.altChartCache[ckey]) chartHtml = S.altChartCache[ckey];
        if (chartDue) chartCache[ckey] = chartHtml;
        if (!chartHtml) {
          chartHtml = `<div class="alt-chart-loading mono">${(S.altChartIv || "1m") === "1m"
            ? "暂无 1m K 线，等 WS 推送"
            : `读取 ${esc(S.altChartIv)} K 线…`}</div>`;
        }
        return `<div class="alt-pos">
          ${chartHtml}
          <div class="alt-pos-h">
            <span class="s mono">${esc(shortSym(pos.symbol))}</span>
            <span class="side mono">多 ${Number(pos.leverage || 1).toFixed(0)}x</span>
            <span class="alt-kind">${esc(altKind(pos.kind))}</span>
            <span class="pnl-wrap">
              <span class="pnl-k">浮盈</span>
              <span class="pnl mono ${upl == null ? "bd-neg" : signOf(upl)}">${upl == null ? "—" : fmtMoney(upl)}</span>
              <span class="pnl-pct mono ${upl == null ? "bd-neg" : signOf(upl)}">${upl == null ? "取价失败" : fmtPct(uplPct)}</span>
            </span>
            <button type="button" class="alt-detail-btn" data-detail="${esc(pos.symbol)}">明细</button>
          </div>
          <div class="alt-pos-l mono">
            <span>进 <b>${altPx(entry)}</b></span>
            <span>现 <b>${repriced ? altPx(mark) : "—"}</b></span>
            <span>${rNow == null ? "R —" : `R <b>${rNow >= 0 ? "+" : ""}${rNow.toFixed(2)}</b>`}</span>
            <span>保证金 <b>${fmtLevel(pos.margin_usdt)}</b></span>
            <span>名义 <b>${fmtLevel(pos.notional_usdt)}</b></span>
          </div>
          <div class="alt-pos-l mono">
            <span>止损 ${altPx(pos.sl_price)}${mark ? `（距 ${(((pos.sl_price - mark) / mark) * 100).toFixed(2)}%）` : ""}</span>
            ${pos.tp_price
              ? `<span>止盈 ${altPx(pos.tp_price)}</span>`
              : `<span class="bd-muted">止盈 不设 · 峰值回撤 ${cfg.trail_r || 0.7}R</span>`}
            ${unitR > 0 ? `<span>失效 <b>${altPx(pos.fail_price || entry - (cfg.fail_r || 0.3) * unitR)}</b>${mark ? `（距 ${(((pos.fail_price || entry - (cfg.fail_r || 0.3) * unitR) - mark) / mark * 100).toFixed(2)}%）` : ""}</span>` : ""}
            <span class="bd-muted">${pos.opened_ms ? `开于 ${bjDateTime(pos.opened_ms).slice(11)}` : ""}</span>
          </div>
        </div>`;
    });
    for (let i = positions.length; i < slots; i += 1) {
      cards.push(`<div class="alt-pos alt-pos-empty">
        <div class="alt-pos-empty-h mono">槽位 ${i + 1} · 空仓</div>
        <p class="alt-pos-empty-note">等 1m 放量突破 / 区间下沿（1m 收阳确认才进）</p>
      </div>`);
    }
    posEl.innerHTML = cards.join("");
    if (chartDue) S.altChartCache = chartCache;
  }

  const sigEl = $("#alt-signals");
  if (sigEl) {
    const rows = signals.slice(-6).reverse();
    sigEl.innerHTML = rows.length
      ? rows.map((s) => {
          const open = s.decision === "OPEN";
          const why = open ? "开仓" : `跳过 · ${s.reason || "未说明"}`;
          return `<div class="alt-sig" data-k="${open ? "OPEN" : "SKIP"}" title="${esc(s.why || "")}">
            <span class="t mono">${bjDateTime(s.ts_ms || 0).slice(11)}</span>
            <span class="s mono">${esc(shortSym(s.symbol))} ${s.kind === "range"
              ? `<b>区间 ${(Number(s.range_width || 0) * 100).toFixed(1)}%</b> @${(Number(s.range_pos || 0) * 100).toFixed(0)}%`
              : s.kind === "fast"
                ? `<b>5s +${(Number(s.ret_5s || 0) * 100).toFixed(2)}%</b> 买${(Number(s.buy_share || 0) * 100).toFixed(0)}%`
                : s.kind === "ambush"
                ? `<b>埋伏 回踩 ${(((Number(s.price || 0) / Number(s.hour_ma || 1)) - 1) * 100).toFixed(2)}%</b>`
                : `<b>+${(Number(s.ret_1m || 0) * 100).toFixed(2)}%</b> ×${Number(s.vol_ratio || 0).toFixed(1)}`}</span>
            <span class="d">${esc(why)}</span>
          </div>`;
        }).join("")
      : `<div class="bd-log-idle"><span>尚无触发</span><span>涨幅够但没突破前高、或量比不足时不会记录</span></div>`;
  }

  const bookEl = $("#alt-book");
  if (bookEl) {
    const fills = (p.fills || []).slice(0, 5);
    bookEl.innerHTML = `
      <div class="alt-book-row mono"><span class="k">现金</span><span class="v">${fmtLevel(p.cash_usdt)} USDT</span></div>
      <div class="alt-book-row mono"><span class="k">占用保证金</span><span class="v">${fmtLevel(p.margin_used_usdt)} USDT</span></div>
      <div class="alt-book-row mono"><span class="k">已实现 / 手续费</span><span class="v">${fmtMoney(p.realized_pnl)} / ${fmtLevel(p.fees_paid)}</span></div>
      <div class="alt-book-row mono"><span class="k">成交笔数</span><span class="v">${p.fill_count || 0}</span></div>
      ${fills.length
        ? fills.map((f) => `<div class="alt-fill mono">
            <span class="t">${bjDateTime(f.ts_ms || 0).slice(11)}</span>
            <span class="w">${esc(ALT_FILL_LABEL[f.type] || f.type || "成交")}</span>
            <span class="s">${esc(shortSym(f.symbol))}</span>
            <span class="d ${signOf(f.realized_pnl_usdt || 0)}">${f.event === "RESET" ? fmtLevel(f.cash_usdt) : fmtMoney(f.realized_pnl_usdt)}</span>
            <button type="button" class="alt-detail-btn" data-fill="${f.ts_ms}">明细</button>
          </div>`).join("")
        : '<p class="bd-muted">尚无成交</p>'}
    `;
  }

  if (S.altDetail) renderAltDetail();
}

function altDetailHtml(pos, p) {
  const cfg = p.config || {};
  const entry = Number(pos.entry_price || 0);
  const mark = Number(pos.mark_price || entry);
  const baseSl = Number(pos.base_sl || 0);
  const unitR = baseSl > 0 ? Math.abs(entry - baseSl) : 0;
  const rNow = unitR > 0 ? (mark - entry) / unitR : null;
  const upl = pos.repriced === false ? null : Number(pos.unrealized_usdt || 0);
  const uplPct = upl == null || !pos.margin_usdt ? null : upl / Number(pos.margin_usdt);
  const holdMin = pos.opened_ms ? Math.max(0, Math.round((Date.now() - pos.opened_ms) / 60000)) : null;
  const fail = Number(pos.fail_price || 0);
  const kind = altKind(pos.kind);
  const uni = (p.universe || []).find((r) => r.symbol === pos.symbol);
  const sig = (p.signals || [])
    .slice()
    .reverse()
    .find((s) => s.symbol === pos.symbol);

  const rows = [
    ["类型", `${kind} · 多 ${Number(pos.leverage || 1).toFixed(0)}x`],
    ["开仓价", altPx(entry)],
    ["标记价", pos.repriced === false ? "取价失败" : altPx(mark)],
    ["数量", fmtQty(pos.qty)],
    ["名义 / 保证金", `${fmtLevel(pos.notional_usdt)} / ${fmtLevel(pos.margin_usdt)} USDT`],
    ["浮盈", upl == null ? "—" : `${fmtMoney(upl)} USDT（占保证金 ${fmtPct(uplPct)}）`],
    ["R 进度", rNow == null ? "—" : `${rNow >= 0 ? "+" : ""}${rNow.toFixed(2)}R`],
    ["失效线（0.3R / 3% 封顶）", cfg.fail_enabled === false ? "长线模式：已关闭" : (fail ? `${altPx(fail)}（距现价 ${(((fail - mark) / mark) * 100).toFixed(2)}%）` : "—")],
    ["单笔亏损封顶", cfg.fail_enabled === false ? "长线模式：按结构止损（1R）" : `权益 ${((cfg.max_loss_pct || 0.03) * 100).toFixed(0)}%：0.3R 比这更远时按此距离截断`],
    ["止损价", `${altPx(pos.sl_price)}（距现价 ${mark ? (((pos.sl_price - mark) / mark) * 100).toFixed(2) : "—"}%）`],
    ["止盈价", pos.tp_price ? altPx(pos.tp_price) : `不设 · 峰值回撤 ${cfg.trail_r || 0.7}R`],
    ["强平价（估算）", pos.liq_price ? altPx(pos.liq_price) : "—"],
    ["开仓时间", pos.opened_ms ? bjDateTime(pos.opened_ms) : "—"],
    ["已持仓", holdMin == null ? "—" : `${holdMin} 分钟`],
  ];
  if (sig) {
    if (sig.kind === "range") {
      rows.push(["箱体", `宽 ${(Number(sig.range_width || 0) * 100).toFixed(2)}% · 入场分位 ${(Number(sig.range_pos || 0) * 100).toFixed(0)}%`]);
    } else if (sig.kind === "fast") {
      rows.push(["急拉结构", `5s ${(Number(sig.ret_5s || 0) * 100).toFixed(2)}% · 主动买 ${(Number(sig.buy_share || 0) * 100).toFixed(0)}% · 单笔最大 ${(Number(sig.max_trade_share || 0) * 100).toFixed(0)}%`]);
    } else if (sig.kind === "ambush") {
      rows.push(["埋伏结构", `日线 MA20 ${altPx(sig.day_ma)} · 1h MA20 ${altPx(sig.hour_ma)} · 结构低点 ${altPx(sig.swing_low)}`]);
    } else {
      rows.push(["触发", `1m ${(Number(sig.ret_1m || 0) * 100).toFixed(2)}% · 量比 ${Number(sig.vol_ratio || 0).toFixed(1)}×`]);
    }
  }
  if (uni) {
    rows.push(["24h 涨幅 / 成交额", `${uni.change_pct > 0 ? "+" : ""}${Number(uni.change_pct || 0).toFixed(2)}% / ${altVol(uni.quote_vol_usdt)}`]);
  }

  // 为什么开这一笔：优先用开仓时落盘的依据，老仓位退回到最近一条触发记录
  const why = String(pos.why || (sig && sig.why) || "").trim();
  const fact = why || (sig
    ? sig.kind === "range"
      ? `箱体宽 ${(Number(sig.range_width || 0) * 100).toFixed(2)}%，开仓时位于箱体底部 ${(Number(sig.range_pos || 0) * 100).toFixed(0)}% 分位（上下沿触碰次数未落盘）。`
      : sig.kind === "fast"
        ? `5s 涨 ${(Number(sig.ret_5s || 0) * 100).toFixed(2)}%、主动买占比 ${(Number(sig.buy_share || 0) * 100).toFixed(0)}%、单笔最大 ${(Number(sig.max_trade_share || 0) * 100).toFixed(0)}%。`
        : sig.kind === "ambush"
        ? `1h MA20 ${altPx(sig.hour_ma)}、结构低点 ${altPx(sig.swing_low)}、日线 MA20 ${altPx(sig.day_ma)}。`
        : `最近 1m 涨 ${(Number(sig.ret_1m || 0) * 100).toFixed(2)}%、量比 ${Number(sig.vol_ratio || 0).toFixed(1)}×。`
    : "开仓依据已随触发台账滚出最近 20 条，只剩规则说明。");

  const detailChart = altPosChart(pos, true)
    || `<div class="alt-chart-loading mono">${(S.altChartIv || "1m") === "1m"
      ? "暂无 1m K 线，等 WS 推送"
      : `读取 ${esc(S.altChartIv)} K 线…`}</div>`;
  return `
    ${detailChart}
    <div class="alt-why">
      <div class="alt-why-h">开仓逻辑 <span class="ref">${esc(altKind(pos.kind))}</span></div>
      <p class="alt-why-rule">${esc(altKindRule(pos.kind, cfg))}</p>
      <p class="alt-why-fact"><b>为什么开：</b>${esc(fact)}</p>
    </div>
    <dl class="alt-dl">
      ${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}
    </dl>
    <p class="alt-detail-note">数据每 ${cfg.manage_s || 1} 秒随推送刷新；平仓后本窗口保留最后一帧，可关闭。</p>`;
}

function altFillDetailHtml(f, p) {
  const isReset = f.event === "RESET";
  const sig = (p.signals || []).slice().reverse().find((s) => s.symbol === f.symbol);
  const uni = (p.universe || []).find((r) => r.symbol === f.symbol);
  const rows = isReset ? [
    ["事件", "账本重置"],
    ["重置后现金", `${fmtLevel(f.cash_usdt)} USDT`],
    ["原因", f.reason || "—"],
    ["时间", bjDateTime(f.ts_ms || 0)],
  ] : [
    ["类型", ALT_FILL_LABEL[f.type] || f.type || "成交"],
    ["方向", f.side === "BUY" ? "买入 · 开多" : "卖出 · 平多"],
    ["标的", f.symbol || "—"],
    ["数量", fmtQty(f.quantity)],
    ["成交价", altPx(f.price)],
    ["名义", `${fmtLevel(f.notional_usdt)} USDT`],
    ["手续费", `${fmtLevel(f.fee_usdt)} USDT`],
    ["已实现", `${fmtMoney(f.realized_pnl_usdt)} USDT`],
    ["杠杆", `${Number(f.leverage || 1).toFixed(0)}x`],
    ["成交后现金", `${fmtLevel(f.cash_after_usdt)} USDT`],
    ["时间", bjDateTime(f.ts_ms || 0)],
  ];
  if (!isReset && sig) {
    rows.push([
      "开仓信号",
      sig.kind === "range"
        ? `区间 宽 ${(Number(sig.range_width || 0) * 100).toFixed(2)}% · 分位 ${(Number(sig.range_pos || 0) * 100).toFixed(0)}%`
        : sig.kind === "fast"
          ? `急拉 · 5s ${(Number(sig.ret_5s || 0) * 100).toFixed(2)}% · 主动买 ${(Number(sig.buy_share || 0) * 100).toFixed(0)}%`
          : sig.kind === "ambush"
          ? `埋伏 · 1h MA20 ${altPx(sig.hour_ma)} · 结构低点 ${altPx(sig.swing_low)}`
          : sig.ret_1m != null
            ? `1m ${(Number(sig.ret_1m) * 100).toFixed(2)}% · 量比 ${Number(sig.vol_ratio || 0).toFixed(1)}×`
            : "—",
    ]);
  }
  if (!isReset && uni) {
    rows.push(["当前 24h", `${uni.change_pct > 0 ? "+" : ""}${Number(uni.change_pct || 0).toFixed(2)}% · ${altVol(uni.quote_vol_usdt)}`]);
  }
  return `<dl class="alt-dl">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
    <p class="alt-detail-note">回执来自本地模拟盘流水；平仓按标记价撮合，不含真实滑点。</p>`;
}

function altHistoryHtml() {
  const h = S.altHistory;
  if (!h) return '<p class="alt-detail-empty">正在读取本次重置后的流水…</p>';
  if (h.error) return `<p class="alt-detail-empty">读取失败：${esc(h.error)}</p>`;
  const rows = h.fills || [];
  const sum = `<div class="alt-hist-sum mono">
      <span>本次重置后 <b>${h.count || 0}</b> 笔</span>
      <span>已实现 <b class="${signOf(h.realized_usdt || 0)}">${fmtMoney(h.realized_usdt)}</b></span>
      <span>手续费 <b>${fmtLevel(h.fees_usdt)}</b></span>
      ${h.closed ? `<span>胜率 <b>${(Number(h.win_rate || 0) * 100).toFixed(0)}%</b>（${h.wins} 胜 / ${h.losses} 负）</span>` : ""}
      ${h.profit_factor != null ? `<span>盈亏比 <b>${Number(h.profit_factor).toFixed(2)}</b></span>` : ""}
      ${h.by_exit && Object.keys(h.by_exit).length
        ? `<span class="bd-muted">离场：${Object.entries(h.by_exit).map(([k, v]) => `${esc(ALT_FILL_LABEL[k] || k)} ${v}`).join(" · ")}</span>`
        : ""}
      ${h.reset ? `<span class="bd-muted">重置于 ${bjDateTime(h.reset.ts_ms || 0)}${h.reset.reason ? ` · ${esc(h.reset.reason)}` : ""}</span>` : ""}
    </div>`;
  if (!rows.length) return `${sum}<p class="alt-detail-empty">本次重置后尚无成交。</p>`;
  const head = `<div class="alt-hist-head mono">
      <span>时间</span><span>类型</span><span>标的</span><span>数量</span><span>成交价</span><span>名义</span><span>已实现</span>
    </div>`;
  const list = rows.map((f) => {
    const pnl = Number(f.realized_pnl_usdt || 0);
    return `<div class="alt-hist-row mono">
      <span class="t">${bjDateTime(f.ts_ms || 0).slice(5)}</span>
      <span class="w">${esc(ALT_FILL_LABEL[f.type] || f.type || "成交")}</span>
      <span class="s">${esc(shortSym(f.symbol))} ${f.side === "BUY" ? "买" : "卖"} ${Number(f.leverage || 1).toFixed(0)}x</span>
      <span>${fmtQty(f.quantity)}</span>
      <span>${altPx(f.price)}</span>
      <span>${fmtLevel(f.notional_usdt)}</span>
      <span class="${signOf(pnl)}">${fmtMoney(pnl)}</span>
    </div>`;
  }).join("");
  return `${sum}<div class="alt-hist">${head}${list}</div>
    ${h.truncated ? '<p class="alt-detail-note">只显示最近 2000 笔；更早的流水仍在 fills.jsonl 与 data 目录底账里。</p>' : ""}
    <p class="alt-detail-note">口径：本地模拟盘按标记价撮合，不含真实滑点；金额单位 USDT。</p>`;
}

function renderAltDetail() {
  const dlg = $("#alt-detail");
  const body = $("#alt-detail-body");
  if (!dlg || !body || !S.altDetail) return;
  const p = S.altcoin || {};
  const title = $("#alt-detail-title");
  if (S.altDetailKind === "history") {
    if (title) title.textContent = "本次重置后成交明细";
    body.innerHTML = altHistoryHtml();
    return;
  }
  if (S.altDetailKind === "fill") {
    const ts = Number(S.altDetail);
    const fill = (p.fills || []).find((f) => Number(f.ts_ms) === ts);
    if (title) title.textContent = fill ? `${shortSym(fill.symbol)} 成交明细` : "成交明细";
    body.innerHTML = fill
      ? altFillDetailHtml(fill, p)
      : '<p class="alt-detail-empty">该笔成交已滑出最近回执范围，可关闭窗口。</p>';
    return;
  }
  const pos = ((p.paper && p.paper.positions) || []).find((x) => x.symbol === S.altDetail);
  if (title) title.textContent = `${shortSym(S.altDetail)} 持仓明细`;
  body.innerHTML = pos
    ? altDetailHtml(pos, p)
    : '<p class="alt-detail-empty">该仓位已平仓，可关闭窗口。</p>';
}

function showAltDialog() {
  const dlg = $("#alt-detail");
  if (!dlg) return;
  renderAltDetail();
  if (!dlg.open) {
    try {
      dlg.showModal();
    } catch (_) {
      dlg.setAttribute("open", "");
    }
  }
}

function openAltDetail(symbol) {
  if (!symbol) return;
  S.altDetailKind = "pos";
  S.altDetail = symbol;
  showAltDialog();
}

function openAltFill(ts) {
  if (ts == null) return;
  S.altDetailKind = "fill";
  S.altDetail = String(ts);
  showAltDialog();
}

async function loadAltHistory() {
  try {
    S.altHistory = await api("/api/altcoin/fills?limit=2000");
  } catch (exc) {
    S.altHistory = { error: String((exc && exc.message) || exc) };
  }
  if (S.altDetailKind === "history") renderAltDetail();
}

function openAltHistory() {
  S.altDetailKind = "history";
  S.altDetail = "history";
  showAltDialog();
  loadAltHistory();
}

const ALT_SPLIT_KEY = "quanty.alt.split";
const ALT_SPLIT_MIN = 360; // 左右各留的最小像素，防止拖到看不见

function altSplitRatio() {
  const v = Number(localStorage.getItem(ALT_SPLIT_KEY));
  return Number.isFinite(v) && v > 0 && v < 1 ? v : 0.5;
}

// 按保存的比例把左栏宽度写回去；窄屏交给 CSS 单列，清掉 inline 样式
function altApplySplit() {
  const grid = $("#alt-grid");
  const handle = $("#alt-split");
  if (!grid || !handle) return;
  if (window.innerWidth < 1180) {
    grid.style.gridTemplateColumns = "";
    return;
  }
  const handleW = handle.offsetWidth || 14;
  const total = grid.clientWidth - handleW;
  if (total <= 0) return;
  const min = Math.min(ALT_SPLIT_MIN, total / 2);
  const left = Math.max(min, Math.min(altSplitRatio() * total, total - min));
  grid.style.gridTemplateColumns = `${left.toFixed(1)}px ${handleW}px minmax(0, 1fr)`;
}

function altDragTo(clientX) {
  const grid = $("#alt-grid");
  const handle = $("#alt-split");
  if (!grid || !handle) return;
  const rect = grid.getBoundingClientRect();
  const handleW = handle.offsetWidth || 14;
  const total = rect.width - handleW;
  if (total <= 0) return;
  const min = Math.min(ALT_SPLIT_MIN, total / 2);
  const left = Math.max(min, Math.min(clientX - rect.left, total - min));
  grid.style.gridTemplateColumns = `${left.toFixed(1)}px ${handleW}px minmax(0, 1fr)`;
  localStorage.setItem(ALT_SPLIT_KEY, (left / total).toFixed(4));
}

// 右上角当前时间（北京时间）：页面被切走时自动停表，回来重新挂上
function altStartClock() {
  const tick = () => {
    const el = $("#alt-clock");
    if (!el) {
      if (S.altClockTimer) clearInterval(S.altClockTimer);
      S.altClockTimer = null;
      return;
    }
    el.textContent = bjDateTime(Date.now()).slice(11);
  };
  tick();
  if (S.altClockTimer) clearInterval(S.altClockTimer);
  S.altClockTimer = setInterval(tick, 1000);
}

function bindAltSplit() {
  altApplySplit();
  if (!S.altSplitResize) {
    S.altSplitResize = true;
    window.addEventListener("resize", altApplySplit);
  }
  const handle = $("#alt-split");
  if (!handle) return;
  let dragging = false;
  const stop = (e) => {
    if (!dragging) return;
    dragging = false;
    delete handle.dataset.drag;
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    try {
      handle.releasePointerCapture(e.pointerId);
    } catch (_) {
      /* 指针已释放 */
    }
  };
  handle.addEventListener("pointerdown", (e) => {
    if (e.button) return;
    dragging = true;
    handle.dataset.drag = "1";
    handle.setPointerCapture(e.pointerId);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    e.preventDefault();
  });
  handle.addEventListener("pointermove", (e) => {
    if (dragging) altDragTo(e.clientX);
  });
  handle.addEventListener("pointerup", stop);
  handle.addEventListener("pointercancel", stop);
  // 双击回到默认 1:1
  handle.addEventListener("dblclick", () => {
    localStorage.setItem(ALT_SPLIT_KEY, "0.5");
    altApplySplit();
  });
  // 键盘也能调：聚焦分隔条后左右方向键各 32px
  handle.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    const grid = $("#alt-grid");
    if (!grid) return;
    const rect = grid.getBoundingClientRect();
    const handleW = handle.offsetWidth || 14;
    const total = rect.width - handleW;
    const min = Math.min(ALT_SPLIT_MIN, total / 2);
    const cur = handle.previousElementSibling
      ? handle.previousElementSibling.getBoundingClientRect().width
      : total / 2;
    const left = Math.max(min, Math.min(cur + (e.key === "ArrowRight" ? 32 : -32), total - min));
    altDragTo(rect.left + left);
    e.preventDefault();
  });
}

function bindAltcoin() {
  bindAltSplit();
  // 明细弹窗：持仓卡片上的「明细」按钮打开，Esc / 点遮罩 / 关闭按钮都能退出
  const posBox = $("#alt-pos");
  if (posBox) {
    posBox.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-detail]");
      if (btn) openAltDetail(btn.dataset.detail);
    });
  }
  const bookBox = $("#alt-book");
  if (bookBox) {
    bookBox.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-fill]");
      if (btn) openAltFill(btn.dataset.fill);
    });
  }
  const histBtn = $("#alt-history");
  if (histBtn) histBtn.addEventListener("click", openAltHistory);
  const resetBtn = $("#alt-reset");
  if (resetBtn) {
    resetBtn.addEventListener("click", async () => {
      if (!window.confirm("确认把山寨异动模拟盘重置为 100 USDT？当前持仓会按标记价平掉。")) return;
      const reason = window.prompt("填写重置原因（必填，会写进 RESET 流水）", "手动重置");
      if (reason == null) return;
      if (!reason.trim()) {
        window.alert("重置原因不能为空");
        return;
      }
      resetBtn.disabled = true;
      try {
        await api(`/api/altcoin/reset?cash=100&reason=${encodeURIComponent(reason.trim())}`, { method: "POST" });
        S.altChartCache = {};
        S.altChartData = {};
        S.altChartPending = {};
        S.altDetail = "";
        await loadAltcoin(true);
      } catch (exc) {
        window.alert(`重置失败：${(exc && exc.message) || exc}`);
      } finally {
        resetBtn.disabled = false;
      }
    });
  }
  const ivSel = $("#alt-chart-iv");
  if (ivSel) {
    ivSel.value = S.altChartIv || "1m";
    ivSel.addEventListener("change", () => {
      S.altChartIv = ivSel.value || "1m";
      localStorage.setItem("quanty.alt.interval", S.altChartIv);
      S.altChartData = {};
      S.altChartPending = {};
      S.altChartCache = {};
      S.altChartAt = 0;
      renderAltcoin(S.altcoin);
    });
  }
  altStartClock();
  const chartSel = $("#alt-chart-every");
  if (chartSel) {
    chartSel.value = String(Math.max(1, Number(S.altChartEvery) || 3));
    chartSel.addEventListener("change", () => {
      S.altChartEvery = Math.max(1, Number(chartSel.value) || 3);
      localStorage.setItem("quanty.alt.chart", String(S.altChartEvery));
      S.altChartAt = 0;
      S.altChartCache = {};
      renderAltcoin(S.altcoin);
    });
  }
  const dlg = $("#alt-detail");
  if (dlg) {
    const closeBtn = $("#alt-detail-close");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        dlg.close();
        S.altDetail = "";
      });
    }
    dlg.addEventListener("close", () => {
      S.altDetail = "";
    });
    dlg.addEventListener("click", (e) => {
      if (e.target === dlg) {
        dlg.close();
        S.altDetail = "";
      }
    });
  }

  const btn = $("#alt-full");
  const board = $(".alt-board");
  if (!btn || !board) return;
  const paint = (text) => {
    const el = $("#alt-full-label");
    if (el) el.textContent = text;
  };
  btn.addEventListener("click", async () => {
    try {
      if (document.fullscreenElement === board) await document.exitFullscreen();
      else await board.requestFullscreen();
    } catch (err) {
      paint("全屏不可用");
      btn.title = String(err && err.message ? err.message : err);
    }
  });
  if (!S.altFsBound) {
    S.altFsBound = true;
    document.addEventListener("fullscreenchange", () => {
      const b = $(".alt-board");
      if (!b) return;
      const el = $("#alt-full-label");
      if (el) el.textContent = document.fullscreenElement === b ? "退出全屏" : "全屏";
      renderAltcoin(S.altcoin);
    });
  }
  paint(document.fullscreenElement === board ? "退出全屏" : "全屏");
}

async function loadAltcoin(silent = false) {
  const el = $("#alt-universe");
  if (el && !silent) el.innerHTML = '<div class="annot">读取候选池中…</div>';
  try {
    const data = await api("/api/altcoin");
    S.altAt = Date.now();
    renderAltcoin(data);
    startAltHeartbeat();
  } catch (err) {
    if (!silent && el) el.innerHTML = emptyBox(`山寨异动读取失败：${esc(err.message)}${stamp("缺口")}`);
  }
}

// 秒级心跳：更新「x 秒前」，并在 12 秒收不到推送时兜底轮询。
// WS 主题对不上（后端旧进程）时，页面也不会僵在进入时的那一帧。
function startAltHeartbeat() {
  if (S.altPoll) return;
  S.altPoll = setInterval(() => {
    if (S.current !== "altcoin") return;
    // WS 正常时不会走到这里；只有 30 秒没收到推送、且距上次兜底 ≥10 秒才拉一次，
    // 避免把接口刷成每秒一次。
    if (!S.altAt || Date.now() - S.altAt > 30000) {
      if (!S.altPollAt || Date.now() - S.altPollAt >= 10000) {
        S.altPollAt = Date.now();
        loadAltcoin(true);
      }
      return;
    }
    paintAltDataBadge(S.altcoin);
  }, 1000);
}

/* ---- 远程投放（#upload） ---- */

function upBytes(n) {
  if (n == null || !isFinite(n)) return "—";
  const unit = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < unit.length - 1) {
    n /= 1024;
    i++;
  }
  return `${i ? n.toFixed(n >= 10 ? 0 : 1) : Math.round(n)} ${unit[i]}`;
}

function uploadLayout() {
  return `
  <section class="view">
    <header class="view-head">
      <div>
        <h1>远程投放</h1>
        <p class="view-sub">手机或公网浏览器里选图片 / 视频，流式写进本机目录；文件名加时间戳前缀，同名自动加序号，不覆盖旧文件。</p>
      </div>
      <div class="view-refs"><span class="ref mono">T-01</span><span class="annot" id="up-dir">读取目录…</span></div>
    </header>
    <div class="block">
      <div class="block-head"><h2>拖入或选择文件</h2><span class="annot" id="up-cap">读取上限…</span></div>
      <button type="button" class="dropzone" id="up-drop">
        <svg class="dz-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 16V4M7 9l5-5 5 5"/><path d="M4 16v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
        <span class="dz-title">拖进来，或点一下选文件</span>
        <span class="dz-hint">图片 / 视频，可多选 · 也可直接 <span class="mono">Ctrl+V</span> 粘贴截图</span>
      </button>
      <input type="file" id="up-picker" accept="image/*,video/*" multiple hidden>
    </div>
    <div class="block">
      <div class="block-head"><h2>本次上传</h2><span class="annot">逐条落盘，失败就地记缺口</span></div>
      <div id="up-queue"></div>
    </div>
    <div class="block">
      <div class="block-head">
        <h2>最近文件</h2>
        <div class="block-tools"><span class="annot" id="up-count"></span><button type="button" class="btn btn-quiet" id="up-refresh">刷新</button></div>
      </div>
      <div id="up-recent"></div>
    </div>
  </section>`;
}

function renderUploadRecent(items) {
  const box = $("#up-recent");
  if (!box) return;
  const list = items || [];
  const count = $("#up-count");
  if (count) count.textContent = list.length ? `${list.length} 个` : "";
  if (!list.length) {
    box.innerHTML = emptyBox(`还没有上传记录。投放的文件落进 <span class="mono">${esc((S.upload && S.upload.dir) || "")}</span>`);
    return;
  }
  box.innerHTML = `<div class="up-grid">${list
    .map((it) => {
      const url = `/api/upload/media/${encodeURIComponent(it.name)}`;
      const ext = (it.name.split(".").pop() || "").toUpperCase();
      const shot =
        it.kind === "video"
          ? `<div class="up-shot"><div class="placeholder">视频</div><span class="kind">${esc(ext)}</span></div>`
          : `<div class="up-shot"><img loading="lazy" alt="${esc(it.name)}" src="${url}"></div>`;
      return `<div class="up-cell"><a href="${url}" target="_blank" rel="noopener" title="${esc(it.name)}">${shot}
        <div class="cap"><span class="n">${esc(it.name)}</span><span>${upBytes(it.size)}</span></div></a></div>`;
    })
    .join("")}</div>`;
}

async function loadUpload() {
  try {
    const st = await api("/api/upload/state");
    S.upload = st;
    const cap = $("#up-cap");
    if (cap) {
      const free = st.free_gb == null ? "" : ` · 磁盘剩余 ${st.free_gb} GB`;
      cap.textContent = `单文件上限 ${upBytes(st.max_mb * 1024 * 1024)}${free}`;
    }
    const dir = $("#up-dir");
    if (dir) dir.textContent = st.dir;
    const queue = $("#up-queue");
    if (queue && !st.dir_exists) {
      queue.innerHTML = emptyBox(`目标目录不存在：<span class="mono">${esc(st.dir)}</span>${stamp("缺口")}`);
    }
    renderUploadRecent(st.recent || []);
  } catch (err) {
    const queue = $("#up-queue");
    if (queue) queue.innerHTML = emptyBox(`读取投放状态失败：${esc(err.message)}`);
  }
}

function upRow(file) {
  const row = document.createElement("div");
  row.className = "up-row";
  row.dataset.state = "uploading";
  row.innerHTML = `<span class="up-name">${esc(file.name)}<span class="up-size">${upBytes(file.size)}</span></span>
    <span class="up-track"><i></i></span>
    <span class="up-state">等待</span>`;
  const queue = $("#up-queue");
  if (queue) {
    queue.querySelectorAll(".empty").forEach((el) => el.remove());
    queue.append(row);
  }
  return row;
}

function upFail(row, text) {
  if (!row.isConnected) return;
  row.dataset.state = "error";
  const state = row.querySelector(".up-state");
  if (state) state.textContent = "未落盘";
  const err = document.createElement("p");
  err.className = "up-err";
  err.textContent = text;
  row.append(err);
}

function uploadOne(file, row) {
  return new Promise((resolve) => {
    const bar = row.querySelector(".up-track i");
    const state = row.querySelector(".up-state");
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", `/api/upload?name=${encodeURIComponent(file.name)}`);
    xhr.upload.onprogress = (ev) => {
      if (!ev.lengthComputable || !row.isConnected) return;
      const pct = Math.min(100, Math.round((ev.loaded / ev.total) * 100));
      bar.style.width = `${pct}%`;
      state.textContent = `${pct}%`;
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        if (row.isConnected) {
          bar.style.width = "100%";
          row.dataset.state = "done";
          state.textContent = "已核对";
        }
        resolve(true);
        return;
      }
      let detail = `HTTP ${xhr.status}`;
      try {
        detail = JSON.parse(xhr.responseText).detail || detail;
      } catch (_) {
        /* 非 JSON 响应就保留状态码 */
      }
      upFail(row, detail);
      resolve(false);
    };
    xhr.onerror = () => {
      upFail(row, "网络中断：文件可能过大或连接被关闭");
      resolve(false);
    };
    xhr.send(file);
  });
}

function clipName(file, index, total) {
  const now = new Date();
  const pad = (v) => String(v).padStart(2, "0");
  const base = `粘贴_${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const ext = (file.name.split(".").pop() || (String(file.type).indexOf("mp4") >= 0 ? "mp4" : "png")).toLowerCase();
  return new File([file], `${base}${total > 1 ? `_${index + 1}` : ""}.${ext}`, { type: file.type });
}

async function handleUploadFiles(files) {
  const list = [...(files || [])].filter((f) => f && f.name);
  if (!list.length) return;
  if (S.upBusy) return;
  S.upBusy = true;
  let ok = 0;
  for (const file of list) {
    if (await uploadOne(file, upRow(file))) ok++;
  }
  S.upBusy = false;
  if (ok) await loadUpload();
}

function bindUpload() {
  const drop = $("#up-drop");
  const picker = $("#up-picker");
  if (!drop || !picker) return;
  drop.addEventListener("click", () => picker.click());
  picker.addEventListener("change", () => {
    handleUploadFiles(picker.files);
    picker.value = "";
  });

  let depth = 0;
  ["dragenter", "dragover"].forEach((type) => {
    drop.addEventListener(type, (ev) => {
      ev.preventDefault();
      if (type === "dragenter") depth++;
      drop.classList.add("is-hot");
    });
  });
  drop.addEventListener("dragleave", (ev) => {
    ev.preventDefault();
    depth = Math.max(0, depth - 1);
    if (!depth) drop.classList.remove("is-hot");
  });
  drop.addEventListener("drop", (ev) => {
    ev.preventDefault();
    depth = 0;
    drop.classList.remove("is-hot");
    handleUploadFiles(ev.dataTransfer ? ev.dataTransfer.files : null);
  });

  // window 级的拖放与粘贴只挂一次，切视图不重复绑
  if (!S.upWindowBound) {
    S.upWindowBound = true;
    ["dragover", "drop"].forEach((type) => {
      window.addEventListener(type, (ev) => {
        if (S.current !== "upload") return;
        if (ev.target instanceof Element && ev.target.closest("#up-drop")) return;
        ev.preventDefault(); // 别让浏览器把文件当成导航目标
      });
    });
    document.addEventListener("paste", (ev) => {
      if (S.current !== "upload") return;
      const items = [...((ev.clipboardData && ev.clipboardData.items) || [])];
      const files = items.filter((it) => it.kind === "file").map((it) => it.getAsFile()).filter(Boolean);
      if (!files.length) return;
      handleUploadFiles(files.map((f, i) => clipName(f, i, files.length)));
    });
  }

  const refresh = $("#up-refresh");
  if (refresh) refresh.addEventListener("click", loadUpload);
}

const VIEWS = {
  board: { layout: boardLayout, bind: bindBoard, load: loadBoard },
  account: { layout: accountLayout, bind: null, load: loadOverviewView },
  market: { layout: marketLayout, bind: bindMarket, load: () => loadMarket(true) },
  paper: { layout: paperLayout, bind: bindPaper, load: loadPaper },
  altcoin: { layout: altcoinLayout, bind: bindAltcoin, load: loadAltcoin },
  live: { layout: liveLayout, bind: bindLive, load: loadLive },
  train: { layout: trainLayout, bind: bindTrain, load: loadTrain },
  research: { layout: researchLayout, bind: null, load: loadResearchView },
  upload: { layout: uploadLayout, bind: bindUpload, load: loadUpload },
};

function currentName() {
  const name = (location.hash || "#account").replace(/^#\/?/, "");
  return VIEWS[name] ? name : "account";
}

function setActiveNav(name) {
  $$("[data-nav]").forEach((a) => a.classList.toggle("is-active", a.getAttribute("href") === `#${name}`));
}

async function route() {
  clearInterval(S.poll);
  clearInterval(S.altPoll);
  S.altPoll = null;
  S.altDetail = "";
  S.altDetailKind = "";
  const name = currentName();
  S.current = name;
  setActiveNav(name);
  wsSubscribe(name);
  const view = VIEWS[name];
  $("#view").innerHTML = view.layout();
  window.scrollTo({ top: 0 });
  view.bind?.();
  await view.load?.();
}

async function loadOverviewView() {
  if (S.overview) {
    renderAccount(S.overview.account);
    return;
  }
  $("#acc-hero").innerHTML = '<div class="annot">读取账户中…</div>';
  try {
    const data = await api("/api/overview");
    S.overview = data;
    renderBadges(data);
    renderAccount(data.account);
  } catch (err) {
    $("#acc-hero").innerHTML = emptyBox(`看板服务异常：${esc(err.message)}${stamp("缺口")}`);
  }
}

async function loadResearchView() {
  try {
    const data = S.overview || (await api("/api/overview"));
    S.overview = data;
    renderBadges(data);
    renderFactors(data.factors);
    renderCoverage(data.coverage);
    renderTasks(data.tasks);
    renderExperiments(data.experiments);
  } catch (err) {
    $("#rs-factors").innerHTML = emptyBox(`读取失败：${esc(err.message)}`);
  }
}

function renderBadges(data) {
  const live = data.live || {};
  const venue = $("#venue-badge");
  if (live.enabled) {
    venue.textContent = "实盘已开闸";
    venue.dataset.state = "error";
  } else {
    venue.textContent = "实盘锁定";
    venue.dataset.state = "locked";
  }
  $("#rail-state").textContent = live.enabled ? "实盘开闸" : "实盘锁定";

  setAccountBadge(data.account);
}

async function ensureMarks(symbol) {
  const s = (symbol || "BTCUSDT").toUpperCase();
  if (S.marks[s]) {
    $$(".ticket").forEach(updateTicketReadout);
    return S.marks[s];
  }
  try {
    const m = await api(`/api/market?symbol=${encodeURIComponent(s)}&interval=1h&limit=20`);
    S.marks[s] = m.mark_price;
    $$(".ticket").forEach(updateTicketReadout);
  } catch (_) {
    /* 标记价缺失时票据显示「未读取」，不猜价格 */
  }
}

/* ---- 时钟与启动 ---- */

function initClock() {
  const el = $("#clock");
  const tick = () => {
    const now = new Date();
    el.textContent =
      now.toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai" }) +
      " " +
      now.toLocaleTimeString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
  };
  tick();
  setInterval(tick, 1000);
}

async function refreshAll() {
  S.overview = null;
  S.market = null;
  if (S.current === "market") await loadMarket(true);
  else await route();
}

function initTheme() {
  const btn = $("#theme-toggle");
  if (!btn) return;
  const sync = () => {
    const dark = document.documentElement.dataset.theme === "dark";
    btn.textContent = dark ? "亮色" : "暗色";
    btn.setAttribute("aria-pressed", String(dark));
    btn.title = dark ? "切换到亮色" : "切换到暗色";
  };
  btn.addEventListener("click", () => {
    const dark = document.documentElement.dataset.theme === "dark";
    document.documentElement.dataset.theme = dark ? "light" : "dark";
    try {
      localStorage.setItem("quanty-theme", dark ? "light" : "dark");
    } catch (e) {
      /* 隐私模式下写不进去也不影响本次切换 */
    }
    sync();
  });
  sync();
}

window.addEventListener("hashchange", route);
$("#refresh").addEventListener("click", () => refreshAll().catch(console.error));
document.addEventListener("visibilitychange", () => {
  wsSend({ type: "subscribe", topics: document.hidden ? [] : WS.topics });
});
if (!location.hash) history.replaceState(null, "", "#account");
initTheme();
initClock();
wsConnect();
route().catch((err) => {
  $("#view").innerHTML = emptyBox(`看板初始化失败：${esc(err.message)}${stamp("缺口")}`);
});
