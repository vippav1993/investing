"use strict";

/* Quant Terminal (ADR-0024) — vanilla JS, CSP-compliant (no inline styles / no eval),
   server-confirmed POSTs only, honest N / CI / model banners, drill-down to cycles. */

(function () {
  const STORAGE_KEY = "moex_agent_dash_api_key";
  const THEME_KEY = "moex_agent_dash_theme";
  const SVG_NS = "http://www.w3.org/2000/svg";

  const mskFmt = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit"
  });
  const mskShortFmt = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit"
  });

  const RISK_LABELS_RU = {
    RECONCILE_NOT_READY: "Сверка с брокером не подтверждена",
    KILL_SWITCH_BLOCKS_ORDER: "Kill-switch блокирует ордер",
    SIGNAL_COOLDOWN: "Пауза cooldown между сигналами (300 с)",
    QUOTE_STALE: "Котировка устарела",
    SHORT_LIST_UNAVAILABLE: "Бумаги нет в актуальном списке шорта",
    SESSION_NOT_ENABLED: "Сессия не разрешена для новых входов",
    SPREAD_ABOVE_MAX: "Спред выше лимита",
    PRICE_DEVIATION_ABOVE_MAX: "Цена ушла от цены сигнала дальше лимита",
    TICKER_CAP_REACHED: "Лимит тикера исчерпан",
    SECTOR_CAP_REACHED: "Лимит сектора исчерпан",
    MIN_FREE_CASH_LIMIT: "Минимальный запас свободных денег",
    RISK_BUDGET_INSUFFICIENT_FOR_LOT: "Риск-бюджета мало на 1 лот",
    SIGNAL_EXPIRED: "Сигнал истёк по TTL"
  };

  const SUBTABS = [
    { key: "overview", label: "1. Обзор портфеля" },
    { key: "strategy", label: "2. Стратегия и версии" },
    { key: "risk", label: "3. Риск и экспозиция" },
    { key: "l2", label: "4. Исполнение и L2" },
    { key: "pipeline", label: "5. Конвейер и лаборатория" },
    { key: "approvals", label: "6. Одобрения и изменения" }
  ];

  const DEEP_TABS = [
    { key: "versions", label: "Эффективность и версии" },
    { key: "mae", label: "MAE/MFE и стопы" },
    { key: "slices", label: "Срезы рынка" },
    { key: "journal", label: "Журнал циклов" }
  ];

  const qt = {
    activeSub: "overview",
    period: "all",
    deepStrategy: "all",
    deepTab: "versions",
    overviewData: null,
    deepData: null,
    riskData: null,
    l2Data: null,
    pipelineData: null,
    inFlight: {},
    lastFetchOkAt: 0,
    lastFetchError: "",
    eqScale: "rub",
    eqBasis: "mtm",
    showS0: true,
    heatDim: "direction",
    corrWindow: "20",
    corrMode: "all",
    expandedCycles: new Set(),
    selectedPoints: new Set(),
    brushRange: null,
    journalFilters: {
      dateFrom: "", dateTo: "", ticker: "", version: "", sign: "all",
      phase: "", regime: "", source: "", direction: "", weekday: "", preset: ""
    },
    journalComments: {},
    decisionComment: {},
    confirmArm: {},
    reconOpen: {},
    pipelineTab: "board",
    cemeteryQuery: "",
    candidateFormOpen: false,
    candidateFormDraft: {},
    manualPropOpen: false,
    manualDraft: null,
    stageDraft: {},
    gateInputs: {},
    deployDraft: {},
    calcMults: {
      M_regime: "1.05", M_htf: "1.0", M_vol: "1.0", M_volume: "1.1",
      M_session: "1.0", M_extra: "1.0"
    },
    calcVeto: false,
    calcShadow: false,
    latestCycleFilterIds: null,
    deferRenderDueToTyping: false
  };

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, className, text) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function svgEl(tag, attrs, text) {
    const n = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        const v = attrs[k];
        if (v !== undefined && v !== null) n.setAttribute(k, String(v));
      });
    }
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function clearNode(n) {
    if (!n) return;
    while (n.firstChild) n.removeChild(n.firstChild);
  }

  function isNil(v) {
    return v === null || v === undefined || v === "";
  }

  function toFin(v) {
    if (isNil(v)) return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  // Exact decimal string formatting (avoids binary float rounding on money strings).
  function formatDecimalString(value, digits, useComma, signedPlus) {
    if (isNil(value)) return "—";
    const raw = String(value).trim();
    const m = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(raw);
    if (!m) {
      const f = toFin(raw);
      return f === null ? "—" : String(f);
    }
    const neg = m[1] === "-";
    let intPart = m[2].replace(/^0+(?=\d)/, "");
    let fracPart = m[3] || "";
    const want = Math.max(0, digits || 0);
    if (fracPart.length > want) {
      const keep = fracPart.slice(0, want).split("").map(Number);
      const roundUp = Number(fracPart.charAt(want)) >= 5;
      let carry = roundUp ? 1 : 0;
      for (let i = keep.length - 1; i >= 0 && carry > 0; i--) {
        const s = keep[i] + carry;
        keep[i] = s % 10;
        carry = s >= 10 ? 1 : 0;
      }
      if (carry > 0) intPart = (BigInt(intPart) + 1n).toString();
      fracPart = keep.join("");
    } else {
      while (fracPart.length < want) fracPart += "0";
    }
    const groups = [];
    let p = intPart;
    while (p.length > 3) {
      groups.unshift(p.slice(-3));
      p = p.slice(0, -3);
    }
    groups.unshift(p);
    const intGrouped = groups.join(" ");
    const body = want > 0 ? intGrouped + (useComma ? "," : ".") + fracPart : intGrouped;
    const isZero = /^0+$/.test(intPart) && /^0*$/.test(fracPart);
    if (neg && !isZero) return "−" + body;
    if (isZero) return body;
    return signedPlus ? "+" + body : body;
  }

  function fmtRub(v, signed) {
    if (isNil(v)) return "—";
    return formatDecimalString(v, 2, true, !!signed) + " ₽";
  }

  function fmtPrice(v, digits) {
    if (isNil(v)) return "—";
    return formatDecimalString(v, digits === undefined ? 2 : digits, true, false);
  }

  function fmtR(v, digits) {
    const n = toFin(v);
    if (n === null) return "—";
    const d = digits === undefined ? 2 : digits;
    return formatDecimalString(n.toFixed(d), d, false, true) + "R";
  }

  function fmtPctRatio(r, digits) {
    const n = toFin(r);
    if (n === null) return "—";
    const d = digits === undefined ? 1 : digits;
    const pctVal = (n * 100).toFixed(d);
    return formatDecimalString(pctVal, d, true, false) + "%";
  }

  function fmtPctVal(p, digits) {
    const n = toFin(p);
    if (n === null) return "—";
    const d = digits === undefined ? 1 : digits;
    return formatDecimalString(n.toFixed(d), d, true, false) + "%";
  }

  function fmtSignedNum(v, digits) {
    const n = toFin(v);
    if (n === null) return "—";
    const d = digits === undefined ? 2 : digits;
    return formatDecimalString(n.toFixed(d), d, false, true);
  }

  function fmtSeconds(s) {
    const n = toFin(s);
    if (n === null) return "—";
    const whole = Math.max(0, Math.round(n));
    const h = Math.floor(whole / 3600);
    const m = Math.floor((whole % 3600) / 60);
    const sec = whole % 60;
    if (h > 0) return h + " ч " + m + " мин " + sec + " с";
    if (m > 0) return m + " мин " + sec + " с";
    return sec + " с";
  }

  function fmtShortDur(sec) {
    const n = toFin(sec);
    if (n === null) return "—";
    const h = Math.floor(n / 3600);
    const m = Math.floor((n % 3600) / 60);
    if (h > 0) return h + "ч " + m + "м";
    if (m > 0) return m + "м";
    return Math.round(n) + "с";
  }

  function fmtTimeMsk(iso, shortOnly) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return (shortOnly ? mskShortFmt : mskFmt).format(d);
  }

  function currentToken() {
    const fromInput = ($("api-token") && $("api-token").value ? $("api-token").value : "").trim();
    if (fromInput) return fromInput;
    try {
      return (sessionStorage.getItem(STORAGE_KEY) || "").trim();
    } catch (e) {
      return "";
    }
  }

  async function requestJson(method, path, params, bodyObj) {
    const qs = new URLSearchParams();
    if (params) {
      Object.keys(params).forEach(function (k) {
        const v = params[k];
        if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
      });
    }
    const url = path + (qs.toString() ? "?" + qs.toString() : "");
    const headers = { Accept: "application/json" };
    const token = currentToken();
    if (token) headers["X-API-Key"] = token;
    if (bodyObj !== undefined) headers["Content-Type"] = "application/json";
    const controller = new window.AbortController();
    const timer = window.setTimeout(function () { controller.abort(); }, 90000);
    let resp;
    let data = null;
    try {
      resp = await fetch(url, {
        method: method,
        headers: headers,
        cache: "no-store",
        credentials: "omit",
        signal: controller.signal,
        body: bodyObj !== undefined ? JSON.stringify(bodyObj) : undefined
      });
      try { data = await resp.json(); } catch (pe) { data = null; }
    } catch (netErr) {
      const aborted = netErr && netErr.name === "AbortError";
      throw {
        status: 0,
        code: aborted ? "timeout" : "network_error",
        message: aborted
          ? "Сервер не ответил за 90 сек — запрос отменён, повторите позже."
          : "Нет соединения с API сервера (проверьте туннель/сервер; показан последний полученный снимок)."
      };
    } finally {
      window.clearTimeout(timer);
    }
    if (!resp.ok) {
      let code = "http_" + resp.status;
      let msg = "Ошибка HTTP " + resp.status;
      const detail = data ? data.detail : null;
      if (typeof detail === "string") {
        msg = detail;
      } else if (Array.isArray(detail)) {
        msg = detail.map(function (d) {
          const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
          return (loc ? loc + ": " : "") + (d.msg || JSON.stringify(d));
        }).join("; ");
        code = "validation_422";
      } else if (detail && typeof detail === "object") {
        code = detail.code || detail.reason_code || code;
        msg = detail.message_ru || detail.reason_code || detail.code || JSON.stringify(detail).slice(0, 400);
      }
      throw { status: resp.status, code: code, message: msg };
    }
    return data;
  }

  function riskCodeRu(code) {
    const base = RISK_LABELS_RU[code];
    return base ? base + " [" + code + "]" : String(code);
  }

  function pill(text, tone, title, onClick) {
    const t = tone || "neutral";
    const n = el(onClick ? "button" : "span", "qt-pill qt-pill-" + t + (onClick ? " qt-pill-click" : ""), text);
    if (onClick) n.type = "button";
    if (title) n.title = title;
    if (onClick) n.addEventListener("click", onClick);
    return n;
  }

  function badge(text, cls) {
    return el("span", "badge " + (cls || "badge-neutral"), text);
  }

  function maturityBadge(sm) {
    if (!sm) return pill("Зрелость н/д", "neutral", "Нет сводки зрелости");
    const tone = sm.tone === "ok" ? "ok" : sm.tone === "warn" ? "warn" : sm.tone === "info" ? "info" : "neutral";
    return pill(sm.label_ru + " · N=" + String(sm.n !== undefined ? sm.n : 0), tone, "Бейдж зрелости выборки: N=0 «Нет данных»; 1–29 «Шум, не выводы»; 30–99 «Предварительно»; 100–199 «Умеренная выборка»; >=200 «Достаточная выборка».");
  }

  function winRateText(m) {
    if (!m || isNil(m.win_rate)) return "— (н/д)";
    return fmtPctRatio(m.win_rate, 1) + " (" + (m.win_rate_ratio || "—") + ")";
  }

  function pfNode(m) {
    const wrap = el("span");
    if (!m) { wrap.appendChild(el("span", "qt-num", "—")); return wrap; }
    const pfVal = isNil(m.profit_factor_net) ? m.profit_factor : m.profit_factor_net;
    const isInf = !!(m.pf_infinite || m.pf_net_infinite);
    const grossPf = m.profit_factor_gross;
    const tip = "Profit Factor после комиссий (сумма прибыльных закрытых циклов / |сумма убыточных|)." +
      (grossPf !== undefined ? " До комиссий: " + (isNil(grossPf) ? "—" : grossPf) : "") +
      " При 0 убытках показывается ∞ и бейдж малой выборки, без зелёной подсветки.";
    if (isInf) {
      const sp = el("span", "qt-pill qt-pill-neutral", "∞ (убытков: 0)");
      sp.title = tip;
      wrap.appendChild(sp);
      wrap.appendChild(el("span", "muted", " малая выборка"));
    } else {
      const sp = el("span", "qt-num", isNil(pfVal) ? "—" : formatDecimalString(Number(pfVal).toFixed(2), 2, true, false));
      sp.title = tip;
      wrap.appendChild(sp);
    }
    return wrap;
  }

  function pfPlainText(m) {
    if (!m) return "—";
    if (m.pf_infinite || m.pf_net_infinite) return "∞ (убытков: 0)";
    const pfVal = isNil(m.profit_factor_net) ? m.profit_factor : m.profit_factor_net;
    return isNil(pfVal) ? "—" : formatDecimalString(Number(pfVal).toFixed(2), 2, true, false);
  }

  function expRciNode(m) {
    const wrap = el("span");
    if (!m || isNil(m.expectancy_r)) {
      wrap.appendChild(el("div", "qt-kpi-value", "—"));
      wrap.appendChild(el("div", "qt-kpi-sub", "R не определён (N=" + (m ? String(m.closed_cycles || 0) : "0") + ")"));
      if (m) wrap.appendChild(maturityBadge(m.sample_maturity));
      return wrap;
    }
    const boot = m.bootstrap_expectancy_r || {};
    const n = m.closed_cycles || 0;
    let toneCls = "";
    if (n >= 30 && boot.covers_zero === false) {
      if (typeof boot.ci_low === "number" && boot.ci_low > 0) toneCls = "qt-pos-text";
      else if (typeof boot.ci_high === "number" && boot.ci_high < 0) toneCls = "qt-neg-text";
    }
    const main = el("div", "qt-kpi-value " + toneCls, fmtR(m.expectancy_r));
    const ciText = (boot.ci_low !== null && boot.ci_low !== undefined && boot.ci_high !== null && boot.ci_high !== undefined)
      ? ("[ДИ 95%: " + fmtR(boot.ci_low) + " … " + fmtR(boot.ci_high) + "]")
      : ("[ДИ: — (мало дней/данных)]");
    const sub = el("div", "qt-kpi-sub " + toneCls, ciText);
    sub.title = "Блочный бутстрэп по целым торговым дням (" + (boot.iterations || 0) + " итераций, дней " + (boot.days || 0) + "). " +
      (boot.covers_zero ? "ДИ захватывает 0 — цвет намеренно нейтральный, это не доказанный плюс." : "");
    wrap.appendChild(main);
    wrap.appendChild(sub);
    wrap.appendChild(maturityBadge(m.sample_maturity));
    return wrap;
  }

  function metricCard(label, valueContent, subText, borderCls, titleText) {
    const card = el("div", "metric-card " + (borderCls || ""));
    if (titleText) card.title = titleText;
    card.appendChild(el("div", "metric-label", label));
    const v = el("div");
    if (valueContent instanceof Node) {
      v.appendChild(valueContent);
    } else {
      v.appendChild(el("div", "qt-kpi-value", valueContent === undefined || valueContent === null ? "—" : String(valueContent)));
    }
    card.appendChild(v);
    if (subText) card.appendChild(el("div", "qt-kpi-sub", subText));
    return card;
  }

  function kvItem(key, value, titleText) {
    const item = el("div", "kv-item");
    if (titleText) item.title = titleText;
    item.appendChild(el("span", "kv-key", key + ": "));
    item.appendChild(el("span", "qt-num", value === undefined || value === null || value === "" ? "—" : String(value)));
    return item;
  }

  function kvGrid(pairs) {
    const g = el("div", "kv-grid");
    pairs.forEach(function (p) { g.appendChild(kvItem(p[0], p[1], p[2])); });
    return g;
  }

  function makeTable(headers, opts) {
    const wrap = el("div", "table-wrap qt-table-wrap");
    if (opts && opts.scrollY) wrap.classList.add("qt-scroll-y");
    const table = el("table", "data-table qt-table");
    const thead = el("thead");
    const tr = el("tr");
    headers.forEach(function (h) {
      const th = el("th", h.cls || null, h.label);
      if (h.title) th.title = h.title;
      tr.appendChild(th);
    });
    thead.appendChild(tr);
    table.appendChild(thead);
    const tbody = el("tbody");
    table.appendChild(tbody);
    wrap.appendChild(table);
    return { wrap: wrap, table: table, tbody: tbody };
  }

  function tdText(text, cls, title) {
    const td = el("td", cls || null, text === undefined || text === null || text === "" ? "—" : text);
    if (title) td.title = title;
    return td;
  }

  function tdNode(node, cls, title) {
    const td = el("td", cls || null);
    if (title) td.title = title;
    if (node instanceof Node) td.appendChild(node);
    else td.textContent = node === undefined || node === null ? "—" : String(node);
    return td;
  }

  function emptyRow(tbody, cols, text) {
    const tr = el("tr");
    const td = el("td", "empty-cell", text);
    td.colSpan = cols;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function infoBanner(text, kind) {
    const cls = kind === "warn" ? "qt-warn-banner" : kind === "danger" ? "qt-danger-banner" : kind === "ok" ? "qt-ok-banner" : "qt-info-banner";
    return el("div", cls, text);
  }

  function toneBorderForSummary(s) {
    if (!s) return "card-neutral";
    const n = s.closed_cycles || 0;
    if (n < 30) return "";  // never paint small samples as proven green/red
    const val = toFin(s.net_pnl_rub);
    if (val === null || val === 0) return "";
    return val > 0 ? "card-pos" : "card-neg";
  }

  function barSvgRow(label, ratioUsed, valueText, title, onClick) {
    const row = el("div", "qt-bar-row");
    if (title) row.title = title;
    if (onClick) { row.classList.add("qt-row-click"); row.addEventListener("click", onClick); }
    row.appendChild(el("div", "qt-bar-label", label));
    const track = el("div", "qt-bar-track");
    const svg = svgEl("svg", { viewBox: "0 0 120 12", width: "100%", height: "12", class: "qt-meter-svg" }, null);
    svg.appendChild(svgEl("rect", { x: 0, y: 0, width: 120, height: 12, rx: 4, class: "qt-svg-track" }));
    const r = toFin(ratioUsed);
    if (r !== null && r > 0) {
      const w = Math.max(1.5, Math.min(120, r * 120));
      const cls = r >= 1.0 ? "qt-svg-neg" : r >= 0.7 ? "qt-svg-warn" : "qt-svg-accent";
      svg.appendChild(svgEl("rect", { x: 0, y: 0, width: w, height: 12, rx: 4, class: cls }));
    }
    track.appendChild(svg);
    row.appendChild(track);
    row.appendChild(el("div", "qt-bar-value", valueText));
    return row;
  }

  function heatClass(val, maxAbs) {
    if (val === null || val === undefined || !Number.isFinite(val) || maxAbs <= 0) return "qt-hc-z";
    const t = val / maxAbs;
    if (Math.abs(t) < 1e-9) return "qt-hc-z";
    const a = Math.abs(t);
    const lvl = a >= 0.8 ? 4 : a >= 0.55 ? 3 : a >= 0.28 ? 2 : 1;
    return t > 0 ? "qt-hc-p" + lvl : "qt-hc-n" + lvl;
  }

  function sparklineSvg(points, width, height) {
    const w = width || 320;
    const h = height || 54;
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box", preserveAspectRatio: "none" }, null);
    if (!points || points.length < 2) {
      svg.appendChild(svgEl("text", { x: 8, y: h / 2 + 4, class: "qt-svg-axis-text" }, "Кривой пока нет (меньше 2 точек)"));
      return svg;
    }
    const vals = points.map(function (p) { return toFin(p.v); }).filter(function (v) { return v !== null; });
    if (vals.length < 2) {
      svg.appendChild(svgEl("text", { x: 8, y: h / 2 + 4, class: "qt-svg-axis-text" }, "Нет числовых точек"));
      return svg;
    }
    const minV = Math.min.apply(null, vals);
    const maxV = Math.max.apply(null, vals);
    const span = (maxV - minV) || 1;
    const n = points.length;
    const coords = [];
    points.forEach(function (p, i) {
      const v = toFin(p.v);
      if (v === null) return;
      const x = (i / Math.max(1, n - 1)) * (w - 8) + 4;
      const y = h - 6 - ((v - minV) / span) * (h - 12);
      coords.push(x.toFixed(1) + "," + y.toFixed(1));
    });
    svg.appendChild(svgEl("polyline", { points: coords.join(" "), class: "qt-svg-act-line" }));
    return svg;
  }

  function showGlobalAlert(text, kind) {
    const host = $("qt-global-alert");
    if (!host) return;
    clearNode(host);
    host.removeAttribute("data-stale-banner");
    if (!text) return;
    host.appendChild(infoBanner(text, kind));
  }

  function handleSubTabClick(key) {
    qt.activeSub = key;
    renderSubTabBar();
    renderScreen();
    loadForActiveSub(false);
  }

  function openFilteredJournal(filterPatch, strategyId) {
    qt.deepStrategy = strategyId || qt.deepStrategy || "all";
    qt.deepTab = "journal";
    qt.latestCycleFilterIds = null;
    const base = { dateFrom: "", dateTo: "", ticker: "", version: "", sign: "all", phase: "", regime: "", source: "", direction: "", weekday: "", preset: "" };
    Object.keys(filterPatch || {}).forEach(function (k) { base[k] = filterPatch[k]; });
    qt.journalFilters = base;
    qt.activeSub = "strategy";
    qt.deepData = null;
    renderSubTabBar();
    renderScreen();
    loadForActiveSub(true);
  }

  function renderSubTabBar() {
    const bar = $("qt-subtabs-bar");
    if (!bar) return;
    clearNode(bar);
    SUBTABS.forEach(function (st) {
      const b = el("button", "qt-subtab-btn" + (qt.activeSub === st.key ? " qt-subtab-active" : ""), st.label);
      b.type = "button";
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", qt.activeSub === st.key ? "true" : "false");
      b.addEventListener("click", function () { handleSubTabClick(st.key); });
      if (st.key === "approvals" && qt.pipelineData && qt.pipelineData.approvals && qt.pipelineData.approvals.stats) {
        const pc = Number(qt.pipelineData.approvals.stats.pending_now || 0);
        if (pc > 0) b.textContent = st.label + " (" + pc + ")";
      }
      bar.appendChild(b);
    });
  }

  function mountShell() {
    const root = $("quant-root");
    if (!root || root.getAttribute("data-qt-mounted") === "1") return;
    root.setAttribute("data-qt-mounted", "1");
    clearNode(root);

    const bar = el("div", "qt-sticky-bar");
    bar.id = "qt-sticky-bar";
    const top = el("div", "qt-sticky-top");
    const envB = el("span", "qt-env-sandbox", "ПЕСОЧНИЦА");
    envB.id = "qt-env-badge";
    top.appendChild(envB);
    const hbB = el("span", "qt-pill qt-pill-neutral", "Контур: загрузка…");
    hbB.id = "qt-hb-pill";
    top.appendChild(hbB);
    const ksB = el("span", "qt-pill qt-pill-neutral", "Kill-switch: —");
    ksB.id = "qt-ks-pill";
    top.appendChild(ksB);
    const riskWrap = el("div", "qt-risk-meter");
    riskWrap.id = "qt-risk-meter";
    riskWrap.title = "Открытый риск до стопов портфеля к консолидированному эквити (ориентир v3 — лимит 2.0%)";
    top.appendChild(riskWrap);
    const pendWrap = el("span");
    pendWrap.id = "qt-pending-wrap";
    top.appendChild(pendWrap);
    top.appendChild(el("div", "qt-spacer"));

    const stopBtn = el("button", "btn", "СТОП ТОРГОВЛИ");
    stopBtn.type = "button";
    stopBtn.disabled = true;
    stopBtn.title = "Требуется эндпоинт аварийной остановки: этот терминал не исполняет торговлю, кнопка намеренно задизейблена и не имитирует остановку. Kill-switch управляется штатным контуром исполнения/оператора.";
    top.appendChild(stopBtn);
    top.appendChild(el("span", "muted", "Стоп-кнопка без API аварийного стопа (задизейблена)"));

    const bottom = el("div", "qt-sticky-bottom");
    const dayPnlSpan = el("span", null, "PnL дня: —");
    dayPnlSpan.id = "qt-day-pnl";
    bottom.appendChild(dayPnlSpan);
    const freshSpan = el("span", "muted", "Свежесть: —");
    freshSpan.id = "qt-freshness";
    bottom.appendChild(freshSpan);
    bottom.appendChild(el("div", "qt-spacer"));

    bottom.appendChild(el("label", "muted", "X-API-Key: "));
    bottom.lastChild.setAttribute("for", "qt-api-token");
    const tokInput = el("input", "qt-inline-input");
    tokInput.type = "password";
    tokInput.id = "qt-api-token";
    tokInput.placeholder = "внутренний ключ X-API-Key";
    tokInput.autocomplete = "off";
    bottom.appendChild(tokInput);
    const connBtn = el("button", "btn btn-primary", "Подключить");
    connBtn.type = "button";
    connBtn.addEventListener("click", function () { connectTokenFromQt(); });
    bottom.appendChild(connBtn);
    const themeBtn = el("button", "btn", "Тёмная тема");
    themeBtn.type = "button";
    themeBtn.id = "qt-theme-btn";
    themeBtn.addEventListener("click", function () { toggleTheme(); });
    bottom.appendChild(themeBtn);
    const refBtn = el("button", "btn", "Обновить экран");
    refBtn.type = "button";
    refBtn.addEventListener("click", function () { loadForActiveSub(true); });
    bottom.appendChild(refBtn);

    bar.appendChild(top);
    bar.appendChild(bottom);
    root.appendChild(bar);
    const alertDiv = el("div");
    alertDiv.id = "qt-global-alert";
    root.appendChild(alertDiv);
    const subtabs = el("div", "qt-subtabs");
    subtabs.id = "qt-subtabs-bar";
    subtabs.setAttribute("role", "tablist");
    root.appendChild(subtabs);
    const content = el("div");
    content.id = "qt-screen-host";
    root.appendChild(content);

    renderSubTabBar();
    updateStickyDynamic();
    startTimersOnce();

    try {
      if (sessionStorage.getItem(THEME_KEY) === "dark") {
        document.body.classList.add("theme-dark");
        updateThemeBtnLabel();
      }
    } catch (e) { /* ignore */ }
  }

  function toggleTheme() {
    const isDark = document.body.classList.toggle("theme-dark");
    try { sessionStorage.setItem(THEME_KEY, isDark ? "dark" : "light"); } catch (e) { /* ignore */ }
    updateThemeBtnLabel();
  }

  function updateThemeBtnLabel() {
    const b = $("qt-theme-btn");
    if (b) b.textContent = document.body.classList.contains("theme-dark") ? "Светлая тема" : "Тёмная тема";
  }

  function connectTokenFromQt() {
    const inp = $("qt-api-token");
    const val = inp ? inp.value.trim() : "";
    if (!val) {
      showGlobalAlert("Введите внутренний токен X-API-Key — без него API возвращает 401.", "warn");
      return;
    }
    try { sessionStorage.setItem(STORAGE_KEY, val); } catch (e) { /* ignore */ }
    const mainInp = $("api-token");
    if (mainInp) mainInp.value = val;
    const mainBtn = $("btn-connect");
    if (mainBtn) mainBtn.click();
    showGlobalAlert("Токен передан в контур аутентификации — загрузка квант-терминала…", "info");
    loadForActiveSub(true);
  }

  function updateStickyDynamic() {
    const ov = qt.overviewData;
    const hb = $("qt-hb-pill");
    const ks = $("qt-ks-pill");
    const dayEl = $("qt-day-pnl");
    const rm = $("qt-risk-meter");
    const pw = $("qt-pending-wrap");
    if (!hb || !rm || !pw || !dayEl) return;

    const h = ov ? ov.health : null;
    if (h) {
      hb.textContent = h.agent_label_ru || "—";
      hb.className = "qt-pill " + (h.stale ? "qt-pill-danger" : h.agent_state === "RUNNING" ? "qt-pill-ok" : "qt-pill-neutral");
      hb.title = h.outside_window_note_ru || h.stale_banner_ru || "Heartbeat из audit_log runtime_health_snapshot";
      ks.textContent = "Kill-switch: " + (h.kill_switch_mode || "—");
      ks.className = "qt-pill " + (h.kill_switch_normal ? "qt-pill-ok" : "qt-pill-danger");
      ks.title = "Нерешённых инцидентов сверки: " + String(h.unresolved_reconcile_incidents);
    }

    if (ov && ov.portfolio) {
      const p = ov.portfolio;
      dayEl.textContent = "Эквити: " + fmtRub(p.equity_rub) + " · PnL дня (по балансу): " + fmtRub(p.day_pnl_rub, true) +
        " · реализ. закрытых сегодня: " + fmtRub(p.day_pnl_realized_closed_only_rub, true) +
        " · нереализ. открытых: " + fmtRub(p.unrealized_open_pnl_rub, true);
      clearNode(rm);
      const ors = p.open_risk_summary || {};
      const pctVal = toFin(ors.open_risk_pct);
      const limitVal = toFin(ors.limit_pct) || 2.0;
      const ratio = pctVal !== null && limitVal > 0 ? pctVal / limitVal : 0;
      rm.appendChild(el("span", "qt-num", "Риск до стопов: " + (pctVal !== null ? fmtPctVal(pctVal, 2) : "—") + " / лимит " + fmtPctVal(limitVal, 1)));
      rm.appendChild(progressInlineSvg(ratio));
      if (!ors.complete) rm.appendChild(badge("без стопа!", "badge-warn"));
    }

    clearNode(pw);
    let pend = 0;
    if (qt.pipelineData && qt.pipelineData.approvals && qt.pipelineData.approvals.stats) {
      pend = Number(qt.pipelineData.approvals.stats.pending_now || 0);
    } else if (ov && ov.pending_proposals !== undefined) {
      pend = Number(ov.pending_proposals || 0);
    }
    pw.appendChild(pill("Ожидают решения: " + String(pend), pend > 0 ? "warn" : "neutral", "Перейти к заявкам оператора (Human-in-the-Loop)", function () {
      handleSubTabClick("approvals");
    }));
    updateFreshnessLabel();
  }

  function progressInlineSvg(ratioUsed) {
    const svg = svgEl("svg", { viewBox: "0 0 120 12", width: 88, height: 12, class: "qt-meter-svg" }, null);
    svg.appendChild(svgEl("rect", { x: 0, y: 0, width: 120, height: 12, rx: 4, class: "qt-svg-track" }));
    const r = toFin(ratioUsed);
    if (r !== null && r > 0) {
      const w = Math.max(2, Math.min(120, r * 120));
      const cls = r >= 0.95 ? "qt-svg-neg" : r >= 0.7 ? "qt-svg-warn" : "qt-svg-accent";
      svg.appendChild(svgEl("rect", { x: 0, y: 0, width: w, height: 12, rx: 4, class: cls }));
    }
    return svg;
  }

  function updateFreshnessLabel() {
    const f = $("qt-freshness");
    const host = $("qt-screen-host");
    if (!f) return;
    const nowMs = Date.now();
    const ageSec = qt.lastFetchOkAt > 0 ? Math.floor((nowMs - qt.lastFetchOkAt) / 1000) : null;
    const ovHealth = qt.overviewData ? qt.overviewData.health : null;
    const staleConn = ageSec !== null && ageSec > 30;
    const bannerHost = $("qt-global-alert");

    let connMsg = "";
    if (staleConn) {
      connMsg = "Нет связи с API больше 30 с: показан последний снимок (" + Math.round(ageSec) + " с назад). Цифры приглушены — это состояние связи дашборда с сервером, а не статус стратегии.";
    } else if (ovHealth && ovHealth.stale && ovHealth.stale_banner_ru) {
      connMsg = ovHealth.stale_banner_ru;
    }

    f.textContent = (ageSec !== null ? " · снимок получен " + ageSec + " с назад" : " · данные ещё не загружены") +
      (qt.lastFetchError ? " · последняя ошибка: " + qt.lastFetchError : "");
    if (host) host.classList.toggle("qt-content-dim", staleConn || !!(ovHealth && ovHealth.stale));

    if (bannerHost) {
      if (connMsg) {
        if (bannerHost.getAttribute("data-stale-banner") !== "1") {
          clearNode(bannerHost);
          bannerHost.appendChild(infoBanner(connMsg, "danger"));
          bannerHost.setAttribute("data-stale-banner", "1");
        }
      } else if (bannerHost.getAttribute("data-stale-banner") === "1") {
        clearNode(bannerHost);
        bannerHost.removeAttribute("data-stale-banner");
      }
    }
  }

  function startTimersOnce() {
    if (qt.tickTimerStarted) return;
    qt.tickTimerStarted = true;
    window.setInterval(function () {
      updateFreshnessLabel();
      updateTtlCountdownsLocal();
    }, 1000);
  }

  function updateTtlCountdownsLocal() {
    const nodes = document.querySelectorAll("[data-ttl-expires]");
    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      const expIso = n.getAttribute("data-ttl-expires");
      const expMs = expIso ? Date.parse(expIso) : NaN;
      if (!isFinite(expMs)) { n.textContent = "TTL н/д"; continue; }
      const remMs = expMs - Date.now();
      if (remMs <= 0) {
        n.textContent = "ПРОСРОЧЕНА (только пересчёт)";
        n.className = "qt-neg-text qt-mono";
        const card = n.closest(".qt-proposal-card");
        if (card && card.getAttribute("data-exp-local") !== "1") {
          card.setAttribute("data-exp-local", "1");
          const disBtns = card.querySelectorAll("[data-ttl-guard='approve']");
          for (let j = 0; j < disBtns.length; j++) disBtns[j].disabled = true;
          const expMsg = card.querySelector("[data-ttl-exp-message]");
          if (expMsg) expMsg.textContent = "Время истекло: кнопки одобрения заблокированы (сервер также отклонит). Доступен только «Попросить пересчёт» или «Отклонить» с комментарием.";
        }
      } else {
        n.textContent = "Осталось до истечения: " + fmtSeconds(Math.floor(remMs / 1000));
        n.className = (remMs < 2 * 3600 * 1000 ? "qt-warn-text " : "qt-pos-text ") + "qt-mono";
      }
    }
  }

  function isUserTypingInQuant() {
    const active = document.activeElement;
    if (!active) return false;
    const root = $("quant-root");
    if (!root || !root.contains(active)) return false;
    const tag = active.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  function safeRenderScreen() {
    if (isUserTypingInQuant()) {
      qt.deferRenderDueToTyping = true;
      return;
    }
    qt.deferRenderDueToTyping = false;
    renderScreen();
  }

  async function loadForActiveSub(force) {
    if (!currentToken()) {
      showGlobalAlert("Введите внутренний X-API-Key в поле вверху (или на общей панели) и нажмите «Подключить» — без токена API не отдаёт данные (401).", "info");
      return;
    }
    if (qt.activeSub === "overview") await loadOverview(force);
    else if (qt.activeSub === "strategy") await loadStrategyDeep(force);
    else if (qt.activeSub === "risk") await loadRisk(force);
    else if (qt.activeSub === "l2") await loadL2(force);
    else if (qt.activeSub === "pipeline" || qt.activeSub === "approvals") await loadPipeline(force);
    if (!qt.overviewData && qt.activeSub !== "overview") loadOverview(false).catch(function () {});
  }

  function guardedLoad(key, fn) {
    if (qt.inFlight[key]) return qt.inFlight[key];
    const p = fn().finally(function () { qt.inFlight[key] = null; });
    qt.inFlight[key] = p;
    return p;
  }

  function recordFetchSuccess() {
    qt.lastFetchOkAt = Date.now();
    qt.lastFetchError = "";
    updateStickyDynamic();
  }

  function recordFetchError(err, hostEl, titlePrefix) {
    qt.lastFetchError = (err && err.message) ? String(err.message).slice(0, 160) : "ошибка сети";
    updateStickyDynamic();
    if (hostEl) {
      const b = infoBanner((titlePrefix || "Не удалось загрузить данные") + ": " + (err && err.message ? err.message : String(err)) +
        ((err && err.code) ? " [" + err.code + "]" : ""), "danger");
      hostEl.insertBefore(b, hostEl.firstChild);
    }
  }

  function renderScreen() {
    const host = $("qt-screen-host");
    if (!host) return;
    clearNode(host);
    if (!currentToken() && !qt.overviewData && !qt.pipelineData) {
      host.appendChild(el("div", "empty-state", "Введите X-API-Key выше и нажмите «Подключить» (тот же ключ, что и на остальных вкладках). После подключения откроются 6 экранов квант-терминала."));
      return;
    }
    if (qt.activeSub === "overview") renderOverviewScreen(host);
    else if (qt.activeSub === "strategy") renderStrategyScreen(host);
    else if (qt.activeSub === "risk") renderRiskScreen(host);
    else if (qt.activeSub === "l2") renderL2Screen(host);
    else if (qt.activeSub === "pipeline") renderPipelineScreen(host);
    else if (qt.activeSub === "approvals") renderApprovalsScreen(host);
  }

  window.addEventListener("error", function (ev) {
    const host = $("qt-screen-host");
    if (host && ev && ev.message) {
      host.insertBefore(infoBanner("Внутренняя ошибка JS квант-терминала: " + String(ev.message).slice(0, 200), "danger"), host.firstChild);
    }
  });

  // -------------------------------------------------------------------------
  // Data loaders
  // -------------------------------------------------------------------------

  function loadPipelineBackground() {
    return guardedLoad("pipeline-bg", async function () {
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/pipeline", {});
        qt.pipelineData = data;
        renderSubTabBar();
        updateStickyDynamic();
      } catch (e) { /* keep last pending count */ }
    });
  }

  function loadOverview(force) {
    if (!force && qt.overviewData) return Promise.resolve();
    return guardedLoad("overview", async function () {
      const host = $("qt-screen-host");
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/overview", {});
        if (!data || data.configured === false) throw { message: (data && data.note_ru) || "Контур трёх стратегий не сконфигурирован" };
        qt.overviewData = data;
        recordFetchSuccess();
        if (qt.activeSub === "overview") safeRenderScreen();
        else updateStickyDynamic();
        if (!qt.pipelineData) loadPipelineBackground();
      } catch (err) {
        recordFetchError(err, qt.activeSub === "overview" ? host : null, "Обзор портфеля недоступен");
        if (qt.activeSub === "overview" && !qt.overviewData && host) {
          clearNode(host);
          host.appendChild(el("p", "empty-state", "Обзор не загружен: " + (err && err.message ? err.message : String(err))));
        }
      }
    });
  }

  function loadStrategyDeep(force) {
    if (!force && qt.deepData) return Promise.resolve();
    const targetStrategy = qt.deepStrategy;
    return guardedLoad("deep", async function () {
      const host = $("qt-screen-host");
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/strategy-deep", {
          strategy_id: targetStrategy === "all" ? null : targetStrategy,
          limit: 2000,
          offset: 0
        });
        qt.deepData = data;
        recordFetchSuccess();
        if (qt.activeSub === "strategy") safeRenderScreen();
      } catch (err) {
        recordFetchError(err, qt.activeSub === "strategy" ? host : null, "Аналитика стратегии/версий недоступна");
        if (qt.activeSub === "strategy") safeRenderScreen();
      }
    });
  }

  function loadRisk(force) {
    if (!force && qt.riskData) return Promise.resolve();
    return guardedLoad("risk", async function () {
      const host = $("qt-screen-host");
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/risk-exposure", {});
        qt.riskData = data;
        recordFetchSuccess();
        if (qt.activeSub === "risk") safeRenderScreen();
      } catch (err) {
        recordFetchError(err, qt.activeSub === "risk" ? host : null, "Риск и экспозиция недоступны");
        if (qt.activeSub === "risk") safeRenderScreen();
      }
    });
  }

  function loadL2(force) {
    if (!force && qt.l2Data) return Promise.resolve();
    return guardedLoad("l2", async function () {
      const host = $("qt-screen-host");
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/l2-execution", {});
        qt.l2Data = data;
        recordFetchSuccess();
        if (qt.activeSub === "l2") safeRenderScreen();
      } catch (err) {
        recordFetchError(err, qt.activeSub === "l2" ? host : null, "Аналитика L2 недоступна");
        if (qt.activeSub === "l2") safeRenderScreen();
      }
    });
  }

  function loadPipeline(force) {
    if (!force && qt.pipelineData) { safeRenderScreen(); return Promise.resolve(); }
    return guardedLoad("pipeline", async function () {
      const host = $("qt-screen-host");
      try {
        const data = await requestJson("GET", "/internal/v1/analytics/quant/pipeline", {});
        qt.pipelineData = data;
        recordFetchSuccess();
        renderSubTabBar();
        updateStickyDynamic();
        if (qt.activeSub === "pipeline" || qt.activeSub === "approvals") safeRenderScreen();
      } catch (err) {
        recordFetchError(err, qt.activeSub === "pipeline" || qt.activeSub === "approvals" ? host : null, "Конвейер / журнал заявок недоступен");
        if (qt.activeSub === "pipeline" || qt.activeSub === "approvals") safeRenderScreen();
      }
    });
  }

  // -------------------------------------------------------------------------
  // Screen 1: Portfolio overview
  // -------------------------------------------------------------------------

  function periodMetrics(mbp) {
    if (!mbp) return null;
    return mbp[qt.period] || mbp.all || null;
  }

  function labelPeriodRu(p) {
    return p === "day" ? "сегодня" : p === "week" ? "7 дней" : p === "month" ? "30 дней" : "всё время";
  }

  function drillAttention(targetView) {
    const tv = String(targetView || "");
    if (tv === "risk") handleSubTabClick("risk");
    else if (tv === "l2") handleSubTabClick("l2");
    else if (tv === "pipeline") handleSubTabClick("approvals");
    else if (tv.indexOf("strategy:") === 0) openFilteredJournal({}, tv.slice(9));
    else handleSubTabClick("overview");
  }

  function renderOverviewScreen(host) {
    const ov = qt.overviewData;
    if (!ov) {
      host.appendChild(el("p", "empty-state", currentToken() ? "Загрузка обзора портфеля…" : "Ожидание токена X-API-Key."));
      if (currentToken()) loadOverview(false);
      return;
    }

    const toolbar = el("div", "qt-subtabs");
    [["day", "День"], ["week", "Неделя (7 дн.)"], ["month", "Месяц (30 дн.)"], ["all", "Всё время"]].forEach(function (p) {
      const b = el("button", "qt-inner-tab-btn" + (qt.period === p[0] ? " qt-inner-tab-active" : ""), p[1]);
      b.type = "button";
      b.addEventListener("click", function () { qt.period = p[0]; renderScreen(); });
      toolbar.appendChild(b);
    });
    toolbar.appendChild(el("span", "qt-spacer"));
    const basisBtn = el("button", "qt-inner-tab-btn", qt.eqBasis === "mtm" ? "Кривая: MTM по дням" : "Кривая: реализ. по циклам");
    basisBtn.type = "button";
    basisBtn.title = "MTM — полная переоценка эквити по дневным срезам; Реализованная — кумулятивный Net PnL закрытых циклов.";
    basisBtn.addEventListener("click", function () { qt.eqBasis = qt.eqBasis === "mtm" ? "realized" : "mtm"; renderScreen(); });
    toolbar.appendChild(basisBtn);
    [["rub", "₽"], ["r", "R"], ["pct", "%"]].forEach(function (sc) {
      const b = el("button", "qt-inner-tab-btn" + (qt.eqScale === sc[0] ? " qt-inner-tab-active" : ""), sc[1]);
      b.type = "button";
      b.title = "Шкала оси Y графика капитала";
      b.addEventListener("click", function () { qt.eqScale = sc[0]; renderScreen(); });
      toolbar.appendChild(b);
    });
    const s0Btn = el("button", "qt-inner-tab-btn" + (qt.showS0 ? " qt-inner-tab-active" : ""), "S0 на графике: " + (qt.showS0 ? "да" : "нет"));
    s0Btn.type = "button";
    s0Btn.addEventListener("click", function () { qt.showS0 = !qt.showS0; renderScreen(); });
    toolbar.appendChild(s0Btn);
    host.appendChild(toolbar);

    const m = periodMetrics(ov.portfolio.metrics_by_period) || {};
    const p = ov.portfolio;
    const kpis = el("div", "cards-grid");

    const pnlCard = metricCard(
      "Net PnL за период (" + labelPeriodRu(qt.period) + ")",
      fmtRub(m.net_pnl_rub, true),
      "Лонг: " + fmtRub(m.long_net_pnl_rub, true) + " · Шорт: " + fmtRub(m.short_net_pnl_rub, true) + " · N циклов: " + String(m.closed_cycles || 0),
      toneBorderForSummary(m),
      "Сумма Net PnL закрытых циклов за выбранный период (по дате закрытия МСК). Реализованный и нереализованный PnL также раздельно показаны в шапке."
    );
    pnlCard.appendChild(maturityBadge(m.sample_maturity));
    kpis.appendChild(pnlCard);

    const expCard = el("div", "metric-card " + toneBorderForSummary(m));
    expCard.title = "Средний R по циклам с валидным начальным стопом (N_r) и ДИ 95% блочного бутстрэпа по торговым дням";
    expCard.appendChild(el("div", "metric-label", "Expectancy на цикл (R и ДИ 95%)"));
    expCard.appendChild(expRciNode(m));
    kpis.appendChild(expCard);

    const pfCard = el("div", "metric-card");
    pfCard.title = "PF после комиссий. При 0 убытках ∞ (убытков: 0) с бейджем малой выборки, не зелёный. В тултипе у PF также есть PF до комиссий.";
    pfCard.appendChild(el("div", "metric-label", "Profit Factor после комиссий"));
    const pfV = el("div", "qt-kpi-value");
    pfV.appendChild(pfNode(m));
    pfCard.appendChild(pfV);
    const bpf = m.bootstrap_pf || {};
    const pfCi = (bpf.ci_low !== null && bpf.ci_low !== undefined && bpf.ci_high !== null && bpf.ci_high !== undefined)
      ? (formatDecimalString(Number(bpf.ci_low).toFixed(2), 2, true, false) + " … " + formatDecimalString(Number(bpf.ci_high).toFixed(2), 2, true, false))
      : "—";
    pfCard.appendChild(el("div", "qt-kpi-sub", "ДИ PF: " + pfCi + " · PF до комиссий: " + (m.pf_gross_infinite ? "∞" : (isNil(m.profit_factor_gross) ? "—" : Number(m.profit_factor_gross).toFixed(2)))));
    kpis.appendChild(pfCard);

    kpis.appendChild(metricCard(
      "Max Drawdown (₽ / % / R)",
      (isNil(m.max_drawdown_pct) ? "—" : fmtPctVal(m.max_drawdown_pct, 2)) + " · " + fmtRub(m.max_drawdown_rub),
      "MaxDD R: " + (isNil(m.max_drawdown_r) ? "—" : fmtR(m.max_drawdown_r)) + " · текущая просадка " + fmtRub(m.current_drawdown_rub) + ", длит.: " + fmtShortDur(m.current_drawdown_duration_seconds),
      "",
      "Просадка по кривой реализованного Net PnL от пикового эквити; R = MaxDD ₽ / средний начальный риск цикла. Макс. длительность ниже пика: " + fmtShortDur(m.max_drawdown_duration_seconds)
    ));

    const s0 = ov.s0 || {};
    const s0Warn = !!(s0.common_window && s0.common_window.small_sample_warning);
    kpis.appendChild(metricCard(
      "Отклонение от S0 (одно окно)",
      s0.available ? fmtRub(s0.portfolio_delta_actual_minus_s0_rub, true) : "—",
      s0.available
        ? "Факт " + fmtRub(s0.portfolio_actual_net_on_window_rub, true) + " / S0 " + fmtRub(s0.portfolio_s0_net_on_window_rub, true) + " (" + (s0.common_window ? s0.common_window.date_from_msk + "…" + s0.common_window.date_to_msk : "—") + ")"
        : "Снимок S0 ещё не построен",
      s0.available && !s0Warn ? "" : "card-warn",
      (s0.model_assumption_ru || "S0 — теневой модельный пересчёт") + (s0.common_window ? " " + s0.common_window.warning_ru : "")
    ));

    kpis.appendChild(metricCard(
      "Издержечный груз (комиссии / валовая прибыль)",
      isNil(m.cost_drag_pct) ? "—" : fmtPctVal(m.cost_drag_pct, 1),
      "Комиссии: " + fmtRub(m.commission_rub) + " · на оборот: " + (isNil(m.cost_bps_of_turnover) ? "—" : fmtSignedNum(m.cost_bps_of_turnover, 2) + " б.п.") + (isNil(m.cost_drag_pct) ? " · валовый результат ≤0" : ""),
      m.cost_drag_red_40 ? "card-neg" : m.cost_drag_warn_30 ? "card-warn" : "",
      m.cost_drag_note_ru || "Cost Drag = комиссии / (Net PnL + комиссии) × 100%. Флаг предупреждения >30%, красный >40%."
    ));
    host.appendChild(kpis);

    if (s0.available && s0.common_window) {
      host.appendChild(infoBanner(s0.common_window.warning_ru + " " + (s0.model_assumption_ru || "").slice(0, 260) + "…", s0Warn ? "warn" : "info"));
    }

    const det = el("details", "sub-panel");
    det.appendChild(el("summary", null, "Формулы, бейджи зрелости N и числовая гигиена (почему прочерки вместо 0%)"));
    const fk = el("div", "kv-grid");
    Object.keys(ov.methodology_kpi_ru || {}).forEach(function (k) { fk.appendChild(kvItem(k, ov.methodology_kpi_ru[k])); });
    det.appendChild(fk);
    host.appendChild(det);

    if (p.reconciliation) {
      const rec = p.reconciliation;
      const rDiv = el("div");
      rDiv.appendChild(infoBanner("Сверка учёта: " + rec.status_label_ru + " — расхождения по счетам не сальдируются.", rec.all_accounts_reconciled ? "ok" : "danger"));
      const openRiskBtn = el("button", "btn", "Открыть риски и сверку по счетам →");
      openRiskBtn.type = "button";
      openRiskBtn.addEventListener("click", function () { handleSubTabClick("risk"); });
      rDiv.appendChild(openRiskBtn);
      host.appendChild(rDiv);
    }

    const grid = el("div", "qt-grid-2");
    const leftCard = el("div", "qt-card");
    leftCard.appendChild(el("div", "qt-card-title", "Кривая капитала портфеля и S0 Frozen Baseline + Underwater просадки"));
    leftCard.appendChild(el("p", "qt-kpi-sub", (qt.eqBasis === "mtm" ? "MTM по дневным срезам закрытия основной сессии" : "Реализованный кумулятивный Net PnL по времени закрытия циклов") + ". Пунктир фиолетовый — теневой расчёт S0 (не реальный счёт). Вертикальные янтарные линии — маркеры смен Version ID и автостопов (наведите курсор)."));
    leftCard.appendChild(buildMainEquityChart(ov));
    leftCard.appendChild(el("p", "qt-kpi-sub", "Всего маркеров событий в окне: " + String((ov.chart_markers || []).length)));

    const rightCol = el("div");
    rightCol.appendChild(buildRegimeCard(ov));
    rightCol.appendChild(buildAttentionCard(ov));
    grid.appendChild(leftCard);
    grid.appendChild(rightCol);
    host.appendChild(grid);

    host.appendChild(el("div", "subsection-title", "Стратегии песочницы S1–S3 — раздельная аналитика (каждый счёт 1 000 000 ₽, независимый RiskKernel)"));
    const sg = el("div", "qt-strategy-grid");
    (ov.strategies || []).forEach(function (s) { sg.appendChild(buildStrategyOverviewCard(s)); });
    host.appendChild(sg);
  }

  function buildRegimeCard(ov) {
    const card = el("div", "qt-card");
    const head = el("div", "qt-card-head");
    card.appendChild(head);
    head.appendChild(el("span", "qt-card-title", "Режим рынка сейчас (MCFTR, PIT без lookahead)"));
    const reg = ov.regime || {};
    const m = reg.market || {};
    const code = m.regime_code || "UNKNOWN";
    const tone = code === "SHOCK" ? "danger" : code === "UNKNOWN" ? "neutral" : code === "RANGE" ? "neutral" : "info";
    head.appendChild(pill(m.regime_ru || code, tone));
    const br = (reg.breadth || {});
    card.appendChild(kvGrid([
      ["ADX(14) дневной", isNil(m.mcftr_adx) ? "—" : m.mcftr_adx, "ADX ≥22 — порог тренда"],
      ["+DI / −DI", (isNil(m.mcftr_plus_di) ? "—" : m.mcftr_plus_di) + " / " + (isNil(m.mcftr_minus_di) ? "—" : m.mcftr_minus_di)],
      ["MCFTR / SMA20 / SMA50", (m.mcftr_last_close || "—") + " / " + (m.mcftr_sma20 || "—") + " / " + (m.mcftr_sma50 || "—")],
      ["ATR14 % / перцентиль 120д", (isNil(m.atr14_pct) ? "—" : m.atr14_pct + "%") + " / " + (isNil(m.atr_percentile_120d) ? "—" : m.atr_percentile_120d + "%")],
      ["Ширина рынка (>SMA20 5m)", isNil(br.breadth_above_sma20_pct) ? "— (мало баров)" : fmtPctVal(br.breadth_above_sma20_pct, 1) + " (" + br.above_sma20_5m_count + "/" + br.tickers_with_5m_history + ")"],
      ["Медианный RVOL 5m", isNil(br.median_rvol_5m) ? "—" : String(br.median_rvol_5m) + "×"],
      ["Дневной бар до", fmtTimeMsk(m.last_daily_bar_end, true)]
    ]));
    card.appendChild(el("p", "qt-kpi-sub", m.methodology_ru || ""));
    const tilt = reg.weight_tilt_suggestion;
    if (tilt) {
      card.appendChild(el("div", "subsection-title", "Рекомендуемый перекос риска тренд / возврат (расчёт, не применён)"));
      card.appendChild(el("p", "qt-kpi-sub", tilt.rationale_ru + " · Масштаб общего риск-бюджета: " + String(tilt.risk_budget_scale_float)));
      Object.keys(tilt.factors || {}).forEach(function (k) {
        const short = k.indexOf("trend_pullback") >= 0 ? "S1 (отскок в тренде)" : k.indexOf("donchian") >= 0 ? "S2 (пробой Дончиана)" : k.indexOf("bb_rsi") >= 0 ? "S3 (Боллинджер/RSI)" : k;
        card.appendChild(el("div", "qt-kpi-sub", short + ": множитель режима " + tilt.factors[k]));
      });
    }
    return card;
  }

  function buildAttentionCard(ov) {
    const card = el("div", "qt-card");
    card.appendChild(el("div", "qt-card-title", "События внимания (клик ведёт в разрез)"));
    const items = ov.attention || [];
    if (!items.length) card.appendChild(el("p", "empty-state", "Пороговых событий внимания не сработало."));
    items.forEach(function (ev) {
      const item = el("div", "qt-attention-item qt-attention-" + (ev.severity || "info"));
      item.appendChild(el("div", "qt-card-title", ev.title_ru || ""));
      item.appendChild(el("div", "qt-kpi-sub", ev.detail_ru || ""));
      item.title = "Нажмите, чтобы перейти в соответствующий раздел";
      item.addEventListener("click", function () { drillAttention(ev.target_view); });
      card.appendChild(item);
    });
    return card;
  }

  function buildStrategyOverviewCard(s) {
    const card = el("div", "qt-card");
    const m = periodMetrics(s.metrics_by_period) || s.metrics_all || {};
    const head = el("div", "qt-card-head");
    head.appendChild(el("span", "qt-card-title", s.label_ru || s.strategy_id));
    head.appendChild(badge(s.stage_chip || "Базовая", "badge-accent"));
    head.appendChild(el("span", "badge badge-neutral qt-mono", s.version_id || "—"));
    card.appendChild(head);
    card.appendChild(el("div", "qt-kpi-sub", "Период KPI: " + labelPeriodRu(qt.period) + " · базовый вес счёта 1/3"));

    const netN = toFin(m.net_pnl_rub);
    const pnlCls = (m.closed_cycles || 0) >= 30 ? (netN > 0 ? "qt-pos-text" : netN < 0 ? "qt-neg-text" : "") : "";
    card.appendChild(el("div", "qt-kpi-value " + pnlCls, fmtRub(m.net_pnl_rub, true)));
    card.appendChild(el("div", "qt-kpi-sub", "Лонг: " + fmtRub(m.long_net_pnl_rub, true) + " · Шорт: " + fmtRub(m.short_net_pnl_rub, true) + " · Эквити счёта: " + fmtRub(s.equity_rub) + " (день " + fmtRub(s.day_pnl_rub, true) + ")"));
    card.appendChild(kvGrid([
      ["Expectancy R", isNil(m.expectancy_r) ? "—" : fmtR(m.expectancy_r) + " (N_r=" + (m.n_r_cycles || 0) + ")"],
      ["PF после комиссий", pfPlainText(m)],
      ["Win-rate", winRateText(m)],
      ["Комиссии", fmtRub(m.commission_rub)]
    ]));
    const mw = el("div");
    mw.appendChild(maturityBadge(m.sample_maturity));
    card.appendChild(mw);

    const spPts = (s.sparkline_daily_mtm || []).map(function (p) { return { v: toFin(p.equity_rub) }; });
    card.appendChild(sparklineSvg(spPts, 340, 52));

    card.appendChild(el("div", "subsection-title", "Состояние позиции сейчас"));
    const op = s.open_positions || [];
    if (!op.length) {
      card.appendChild(el("p", "qt-kpi-sub", "Плоская позиция • ожидание сигнала"));
      card.appendChild(el("p", "qt-kpi-sub", s.empty_reason_note_ru || ""));
    } else {
      const t = makeTable([{ label: "Тикер" }, { label: "L/S" }, { label: "Лоты" }, { label: "Стоп" }, { label: "Нереал. ₽" }]);
      op.forEach(function (p) {
        const tr = el("tr");
        tr.appendChild(tdText(p.ticker, "qt-mono"));
        tr.appendChild(tdText(p.direction === "LONG" ? "▲ Лонг" : "▼ Шорт", p.direction === "LONG" ? "qt-pos-text" : "qt-neg-text"));
        tr.appendChild(tdText(Math.abs(p.qty_lots_signed || p.open_lots || 0), "qt-num"));
        tr.appendChild(tdText(fmtPrice(p.stop_price, 2), "qt-num"));
        tr.appendChild(tdText(fmtRub(p.unrealized_pnl_rub, true), "qt-num"));
        t.tbody.appendChild(tr);
      });
      card.appendChild(t.wrap);
    }

    const ld = s.l2_cards_day || {};
    const sd = s.signals_day || {};
    card.appendChild(el("p", "qt-kpi-sub", "L2 за день: выдано " + (ld.issued || 0) + " / нажато (used_at) " + (ld.used || 0) + " / истекло " + (ld.expired || 0) + " · точная воронка на вкладке «Исполнение и L2»"));
    card.appendChild(el("p", "qt-kpi-sub", "Сигналы дня L/S/выход: " + (sd.LONG || 0) + "/" + (sd.SHORT || 0) + "/" + (sd.FLAT || 0) + " · автостопы день/всего: " + (s.auto_stops_day || 0) + "/" + (s.auto_stops_total || 0) + " · ордеров в работе: " + (s.open_orders_count || 0)));
    const tr = s.top_risk_reject_codes_day || [];
    const rejTxt = tr.slice(0, 2).map(function (r) { return riskCodeRu(String(r.code)).split(" [")[0] + " ×" + r.count; }).join("; ") || "отказов нет";
    card.appendChild(el("p", "qt-kpi-sub", "Топ отказов риска: " + rejTxt));

    if (s.reconciliation) {
      card.appendChild(pill(s.reconciliation.status_label_ru, s.reconciliation.reconciled ? "ok" : "danger", "Сверка баланса счёта с суммой циклов и прочими проводками", function () { handleSubTabClick("risk"); }));
    }
    const btnRow = el("div", "qt-subtabs");
    const goDeep = el("button", "btn", "Стратегия и версии →");
    goDeep.type = "button";
    goDeep.addEventListener("click", function () {
      qt.deepStrategy = s.strategy_id;
      qt.deepTab = "versions";
      handleSubTabClick("strategy");
    });
    btnRow.appendChild(goDeep);
    const goJournal = el("button", "btn", "Журнал циклов");
    goJournal.type = "button";
    goJournal.addEventListener("click", function () { openFilteredJournal({}, s.strategy_id); });
    btnRow.appendChild(goJournal);
    card.appendChild(btnRow);
    return card;
  }

  function buildMainEquityChart(ov) {
    const w = 880, h = 360, padL = 70, padR = 18, p1Top = 18, p1Bot = 218, p2Top = 244, p2Bot = 322;
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box", role: "img", "aria-label": "Кривая капитала портфеля и просадки" }, null);
    const p = ov.portfolio || {};
    const s0 = ov.s0 || {};
    const initCash = toFin(p.initial_cash_total_rub) || 3000000;
    const s0ByDate = {};
    ((s0.s0_combined_daily_pnl_curve || [])).forEach(function (r) { s0ByDate[String(r.date_msk)] = toFin(r.pnl_since_start_rub); });
    const avgRisk = toFin((p.metrics_all || {}).avg_initial_risk_rub);

    function convertPnl(pnlVal) {
      if (qt.eqScale === "r") return (avgRisk === null || avgRisk <= 0 || pnlVal === null) ? null : pnlVal / avgRisk;
      if (qt.eqScale === "pct") return (pnlVal === null || initCash <= 0) ? null : (pnlVal / initCash) * 100;
      return pnlVal;
    }

    const rawPoints = [];
    if (qt.eqBasis === "mtm") {
      (p.equity_curve_daily_mtm || []).forEach(function (r) {
        const ts = Date.parse(String(r.date_msk) + "T15:40:00Z");
        if (isNaN(ts)) return;
        rawPoints.push({
          t: ts,
          pnl: toFin(r.pnl_since_start_rub),
          s0pnl: s0ByDate[String(r.date_msk)] !== undefined ? s0ByDate[String(r.date_msk)] : null,
          eq: toFin(r.equity_rub)
        });
      });
    } else {
      const s0Dates = Object.keys(s0ByDate).sort();
      (p.equity_curve_closed_realized || []).forEach(function (pt) {
        const ts = Date.parse(String(pt.ts || ""));
        const eq = toFin(pt.equity_rub);
        if (isNaN(ts) || eq === null) return;
        let s0Pnl = null;
        s0Dates.forEach(function (d) {
          if (Date.parse(d + "T15:40:00Z") <= ts && s0ByDate[d] !== null) s0Pnl = s0ByDate[d];
        });
        rawPoints.push({ t: ts, pnl: eq - initCash, s0pnl: s0Pnl, eq: eq });
      });
    }
    rawPoints.sort(function (a, b) { return a.t - b.t; });
    const dedup = [];
    rawPoints.forEach(function (r) {
      if (dedup.length && dedup[dedup.length - 1].t === r.t) dedup[dedup.length - 1] = r;
      else dedup.push(r);
    });

    let peak = qt.eqBasis === "mtm" ? initCash : 0;
    dedup.forEach(function (r) {
      const eqNow = qt.eqBasis === "mtm" ? (r.eq !== null ? r.eq : initCash) : (initCash + (r.pnl || 0));
      if (eqNow > peak) peak = eqNow;
      r.ddPct = peak > 0 ? Math.max(0, (peak - eqNow) / peak * 100) : 0;
    });

    if (dedup.length < 2) {
      svg.appendChild(svgEl("text", { x: 30, y: 90, class: "qt-svg-axis-text" }, "Пока меньше 2 точек кривой — кривая появится после первых торговых дней/закрытий. Позиции, N и причины отсутствия входов показаны ниже."));
      return svg;
    }

    const tMin = dedup[0].t;
    const tMax = dedup[dedup.length - 1].t;
    const tSpan = Math.max(3600 * 1000, tMax - tMin);
    const xOf = function (t) { return padL + ((t - tMin) / tSpan) * (w - padL - padR); };

    const allY = [];
    dedup.forEach(function (r) {
      const yv = convertPnl(r.pnl);
      if (yv !== null) allY.push(yv);
      if (qt.showS0 && s0.available && r.s0pnl !== null && r.s0pnl !== undefined) {
        const sv = convertPnl(r.s0pnl);
        if (sv !== null) allY.push(sv);
      }
    });
    if (!allY.length) {
      svg.appendChild(svgEl("text", { x: 30, y: 100, class: "qt-svg-axis-text" }, "Шкала R недоступна: средний начальный риск циклов не определён (переключите на ₽ или %)."));
      return svg;
    }
    let minY = Math.min.apply(null, allY);
    let maxY = Math.max.apply(null, allY);
    if (minY === maxY) { minY -= 1; maxY += 1; }
    const padS = (maxY - minY) * 0.08;
    minY -= padS;
    maxY += padS;
    const yOf = function (v) { return p1Bot - ((v - minY) / (maxY - minY)) * (p1Bot - p1Top); };

    for (let i = 0; i <= 4; i++) {
      const gv = minY + ((maxY - minY) * i) / 4;
      const gy = yOf(gv);
      svg.appendChild(svgEl("line", { x1: padL, y1: gy, x2: w - padR, y2: gy, class: "qt-svg-grid-line" }));
      const lbl = qt.eqScale === "rub" ? formatDecimalString(gv.toFixed(0), 0, true, false) : qt.eqScale === "pct" ? gv.toFixed(2) + "%" : gv.toFixed(2) + "R";
      svg.appendChild(svgEl("text", { x: 4, y: gy + 3, class: "qt-svg-axis-text" }, lbl));
    }

    (ov.chart_markers || []).forEach(function (mk) {
      const mt = Date.parse(String(mk.ts || ""));
      if (isNaN(mt) || mt < tMin - 3600e3 || mt > tMax + 3600e3) return;
      const mx = Math.max(padL, Math.min(w - padR, xOf(mt)));
      const line = svgEl("line", { x1: mx, y1: p1Top, x2: mx, y2: p1Bot, class: "qt-svg-marker" });
      line.appendChild(svgEl("title", null, fmtTimeMsk(mk.ts) + " · " + (mk.label_ru || mk.kind || "событие")));
      svg.appendChild(line);
    });

    const actPts = [];
    dedup.forEach(function (r) {
      const yv = convertPnl(r.pnl);
      if (yv !== null) actPts.push(xOf(r.t).toFixed(1) + "," + yOf(yv).toFixed(1));
    });
    if (actPts.length >= 2) svg.appendChild(svgEl("polyline", { points: actPts.join(" "), class: "qt-svg-act-line" }));

    if (qt.showS0 && s0.available) {
      let seg = [];
      const flush = function () {
        if (seg.length >= 2) svg.appendChild(svgEl("polyline", { points: seg.join(" "), class: "qt-svg-s0-line" }));
        seg = [];
      };
      dedup.forEach(function (r) {
        if (r.s0pnl === null || r.s0pnl === undefined) { flush(); return; }
        const sv = convertPnl(r.s0pnl);
        if (sv === null) { flush(); return; }
        seg.push(xOf(r.t).toFixed(1) + "," + yOf(sv).toFixed(1));
      });
      flush();
    }

    const maxDDp = Math.max(1, Math.max.apply(null, dedup.map(function (r) { return r.ddPct || 0; })) * 1.1);
    svg.appendChild(svgEl("text", { x: 4, y: p2Top + 4, class: "qt-svg-axis-text" }, "0%"));
    svg.appendChild(svgEl("text", { x: 4, y: p2Bot, class: "qt-svg-axis-text" }, "-" + maxDDp.toFixed(1) + "%"));
    const uwCoords = [xOf(dedup[0].t).toFixed(1) + "," + p2Top];
    dedup.forEach(function (r) {
      const y = p2Top + ((r.ddPct || 0) / maxDDp) * (p2Bot - p2Top);
      uwCoords.push(xOf(r.t).toFixed(1) + "," + y.toFixed(1));
    });
    uwCoords.push(xOf(dedup[dedup.length - 1].t).toFixed(1) + "," + p2Top);
    svg.appendChild(svgEl("polygon", { points: uwCoords.join(" "), class: "qt-svg-under" }));

    svg.appendChild(svgEl("text", { x: padL, y: h - 6, class: "qt-svg-axis-text" }, fmtTimeMsk(new Date(tMin).toISOString(), true)));
    svg.appendChild(svgEl("text", { x: w - padR - 90, y: h - 6, class: "qt-svg-axis-text" }, fmtTimeMsk(new Date(tMax).toISOString(), true)));
    svg.appendChild(svgEl("text", { x: padL + 10, y: p1Top + 10, class: "qt-svg-axis-text" }, "Синяя сплошная — факт портфеля; фиолетовый пунктир — S0 (модель, теневой)"));
    return svg;
  }

  // -------------------------------------------------------------------------
  // Screen 2: Strategy and versions
  // -------------------------------------------------------------------------

  function renderStrategyScreen(host) {
    const bar = el("div", "qt-filter-bar");
    const lbl = el("label", "qt-field", "Стратегия");
    const sel = el("select");
    const opts = [{ id: "all", label: "Все три стратегии (консолидированно)" }];
    const listForOpts = qt.deepData && qt.deepData.selected_strategies_labels
      ? qt.deepData.selected_strategies_labels
      : (qt.overviewData && qt.overviewData.strategies
        ? qt.overviewData.strategies.map(function (s) { return { strategy_id: s.strategy_id, label_ru: s.label_ru }; })
        : []);
    listForOpts.forEach(function (s) { opts.push({ id: s.strategy_id, label: s.label_ru }); });
    opts.forEach(function (o) {
      const op = el("option", null, o.label);
      op.value = o.id;
      if (qt.deepStrategy === o.id) op.selected = true;
      sel.appendChild(op);
    });
    sel.addEventListener("change", function () {
      qt.deepStrategy = sel.value || "all";
      qt.deepData = null;
      qt.selectedPoints = new Set();
      qt.expandedCycles = new Set();
      renderScreen();
      loadStrategyDeep(true);
    });
    lbl.appendChild(sel);
    bar.appendChild(lbl);
    const refreshBtn = el("button", "btn", "Обновить раздел");
    refreshBtn.type = "button";
    refreshBtn.addEventListener("click", function () { loadStrategyDeep(true); });
    bar.appendChild(refreshBtn);
    host.appendChild(bar);

    const d = qt.deepData;
    const validData = d && (d.strategy_id === qt.deepStrategy || (qt.deepStrategy === "all" && d.is_aggregate));

    const inner = el("div", "qt-inner-tabs");
    DEEP_TABS.forEach(function (t) {
      const label = t.key === "journal" && validData ? t.label + " (" + d.journal.total_count + ")" : t.label;
      const b = el("button", "qt-inner-tab-btn" + (qt.deepTab === t.key ? " qt-inner-tab-active" : ""), label);
      b.type = "button";
      b.addEventListener("click", function () { qt.deepTab = t.key; renderScreen(); });
      inner.appendChild(b);
    });
    host.appendChild(inner);

    if (!validData) {
      host.appendChild(el("p", "empty-state", "Загрузка аналитики выбранной стратегии… (при ошибке сети сообщение появится вверху)"));
      return;
    }
    if (qt.deepTab === "versions") renderDeepVersions(host, d);
    else if (qt.deepTab === "mae") renderDeepMae(host, d);
    else if (qt.deepTab === "slices") renderDeepSlices(host, d);
    else renderDeepJournal(host, d);
  }

  function versionDiffText(verId) {
    if (!qt.pipelineData || !verId) return "Базовый конфиг стратегии";
    const ap = qt.pipelineData.approvals || {};
    const allP = (ap.pending || []).concat(ap.expired || [], ap.history || []);
    for (let i = 0; i < allP.length; i++) {
      const p = allP[i];
      const depVer = p.deployment && p.deployment.deployed_version_id;
      if (depVer === verId || p.proposed_version_id === verId) {
        return shortJsonDiff(p.diff) + (p.deployment ? " (внедрено подтверждённо)" : " (заявка в журнале)");
      }
    }
    return "Базовый конфиг (diff заявки в новом журнале не записан)";
  }

  function shortJsonDiff(diff) {
    if (!diff || typeof diff !== "object") return "—";
    const keys = Object.keys(diff).slice(0, 4);
    return keys.map(function (k) {
      const v = diff[k];
      if (v && typeof v === "object" && ("old" in v || "new" in v)) return k + ": " + String(v.old) + " → " + String(v.new);
      return k + " = " + (typeof v === "object" ? JSON.stringify(v).slice(0, 30) : String(v));
    }).join("; ");
  }

  function renderDeepVersions(host, d) {
    const m = d.metrics_all || {};
    const kpis = el("div", "cards-grid");
    kpis.appendChild(metricCard("Net PnL (все закрытые циклы)", fmtRub(m.net_pnl_rub, true), "Комиссии " + fmtRub(m.commission_rub)));
    const ec = el("div", "metric-card");
    ec.appendChild(el("div", "metric-label", "Expectancy R [ДИ 95%]"));
    ec.appendChild(expRciNode(m));
    kpis.appendChild(ec);
    const pfc = el("div", "metric-card");
    pfc.appendChild(el("div", "metric-label", "PF после комиссий"));
    pfc.appendChild(pfNode(m));
    kpis.appendChild(pfc);
    kpis.appendChild(metricCard("Циклов без начального стопа", (isNil(m.initial_stop_missing_pct) ? "—" : fmtPctVal(m.initial_stop_missing_pct, 1)) + " (" + String(m.initial_stop_missing_count || 0) + ")", "Исключены из R, но НЕ удалены из PnL (N циклов = " + String(m.closed_cycles || 0) + ")", "", "Требование ТЗ: R только от первоначального стопа"));
    host.appendChild(kpis);

    const vtPanel = el("div", "qt-card");
    vtPanel.appendChild(el("div", "qt-card-title", "Таблица версий Version ID (версии разных стратегий не склеиваются)"));
    const t = makeTable([
      { label: "Version ID" }, { label: "Период жизни (МСК)" }, { label: "Что изменено" },
      { label: "N циклов" }, { label: "Net PnL" }, { label: "Expectancy R [ДИ]" },
      { label: "PF" }, { label: "MaxDD %" }, { label: "Комиссии/вал.приб." }, { label: "Статус" }
    ], { scrollY: true });
    const vRows = d.versions || [];
    if (!vRows.length) emptyRow(t.tbody, 10, "Циклов пока нет — таблица версий наполнится после первых закрытых циклов.");
    vRows.forEach(function (v) {
      const s = v.summary || {};
      const tr = el("tr", "qt-row-click");
      tr.title = "Нажмите, чтобы открыть сделки этой версии в журнале";
      tr.addEventListener("click", function () {
        openFilteredJournal({ version: v.version_id === "unknown-version" ? "" : v.version_id }, d.is_aggregate ? v.strategy_id : qt.deepStrategy);
      });
      tr.appendChild(tdText(v.display_label || v.version_id, "qt-mono"));
      tr.appendChild(tdText(v.period_label_ru));
      tr.appendChild(tdText(versionDiffText(v.version_id)));
      tr.appendChild(tdText(String(v.closed_cycles) + (v.open_cycles ? " (+" + v.open_cycles + " откр.)" : ""), "qt-num"));
      tr.appendChild(tdText(fmtRub(s.net_pnl_rub, true), "qt-num"));
      const eNode = el("div");
      eNode.appendChild(el("span", "qt-num", isNil(s.expectancy_r) ? "—" : fmtR(s.expectancy_r)));
      const b = s.bootstrap_expectancy_r || {};
      eNode.appendChild(el("div", "qt-kpi-sub", b.ci_low !== null && b.ci_low !== undefined ? "[" + fmtR(b.ci_low) + " … " + fmtR(b.ci_high) + "]" : "[ДИ: —]"));
      tr.appendChild(tdNode(eNode));
      tr.appendChild(tdNode(pfNode(s)));
      tr.appendChild(tdText(isNil(s.max_drawdown_pct) ? "—" : fmtPctVal(s.max_drawdown_pct, 2), "qt-num"));
      tr.appendChild(tdText(isNil(s.cost_drag_pct) ? "— (вал.≤0)" : fmtPctVal(s.cost_drag_pct, 1), "qt-num", "Комиссии: " + fmtRub(s.commission_rub)));
      const stCell = el("span");
      stCell.appendChild(pill(v.status_ru, v.is_current ? "info" : "neutral"));
      tr.appendChild(tdNode(stCell));
      t.tbody.appendChild(tr);
    });
    vtPanel.appendChild(t.wrap);

    vtPanel.appendChild(el("div", "subsection-title", "Сравнение версий на общем окне дат"));
    const cw = d.common_window_versions || {};
    if (cw.available) {
      vtPanel.appendChild(el("p", "qt-kpi-sub", "Общее окно: " + cw.date_from_msk + " … " + cw.date_to_msk + ". " + cw.note_ru));
      const ct = makeTable([{ label: "Version ID" }, { label: "N" }, { label: "Net PnL" }, { label: "Expectancy R" }, { label: "PF" }, { label: "MaxDD %" }]);
      (cw.versions || []).forEach(function (row) {
        const s = row.summary || {};
        const r = el("tr");
        r.appendChild(tdText(row.version_id, "qt-mono"));
        r.appendChild(tdText(s.closed_cycles, "qt-num"));
        r.appendChild(tdText(fmtRub(s.net_pnl_rub, true), "qt-num"));
        r.appendChild(tdText(fmtR(s.expectancy_r), "qt-num"));
        r.appendChild(tdText(pfPlainText(s), "qt-num"));
        r.appendChild(tdText(fmtPctVal(s.max_drawdown_pct, 2), "qt-num"));
        ct.tbody.appendChild(r);
      });
      vtPanel.appendChild(ct.wrap);
    } else {
      vtPanel.appendChild(infoBanner(cw.note_ru || "Общее окно не применимо.", "info"));
    }
    host.appendChild(vtPanel);

    const s0p = el("div", "qt-card");
    s0p.appendChild(el("div", "qt-card-title", "Champion vs S0 Frozen Baseline (на общем окне баров)"));
    s0p.appendChild(el("p", "qt-kpi-sub", d.s0_note_ru || ""));
    if (d.s0 && d.s0.available) {
      s0p.appendChild(infoBanner((d.s0.model_assumption_ru || "Теневой расчёт S0 — модель.") + " " + (d.s0.common_window ? d.s0.common_window.warning_ru : ""), d.s0.common_window && d.s0.common_window.small_sample_warning ? "warn" : "info"));
    }
    if (d.champion_vs_s0_table && d.champion_vs_s0_table.length) {
      const st = makeTable([{ label: "Метрика" }, { label: "Факт (песочница)" }, { label: "S0 (контроль, модель)" }, { label: "Δ разница" }, { label: "95% ДИ / комментарий" }, { label: "Вывод" }]);
      d.champion_vs_s0_table.forEach(function (r) {
        const tr = el("tr");
        tr.appendChild(tdText(r.metric_ru));
        tr.appendChild(tdText(r.left_value_ru, "qt-num"));
        tr.appendChild(tdText(r.right_value_ru, "qt-num"));
        tr.appendChild(tdText(r.delta_ru, "qt-num"));
        tr.appendChild(tdText(r.ci95_note_ru));
        tr.appendChild(tdText(r.verdict_ru));
        st.tbody.appendChild(tr);
      });
      s0p.appendChild(st.wrap);
    } else {
      s0p.appendChild(el("p", "empty-state", (d.s0 && d.s0.note_ru) || "Сравнение с S0 пока недоступно."));
    }
    host.appendChild(s0p);
  }

  function renderDeepMae(host, d) {
    const mm = d.mae_mfe || {};
    host.appendChild(infoBanner(mm.methodology_note_ru || "", "info"));

    const grid = el("div", "qt-grid-2");
    const left = el("div", "qt-card");
    left.appendChild(el("div", "qt-card-title", "Диаграмма рассеяния MAE (R, ось X) × MFE (R, ось Y)"));
    left.appendChild(el("p", "qt-kpi-sub", "Точка = закрытый цикл (зелёная = прибыльная, красная = убыточная, размер = лоты). Пунктир X=1.0R — начальный стоп. Выделите область мышью (drag) или кликайте точки. Всего точек: " + (mm.points || []).length + ", исключено без R/баров: " + (mm.excluded_no_r_or_bars_count || 0)));
    left.appendChild(buildMaeScatterSvg(mm));
    const selBtns = el("div", "qt-subtabs");
    const clearSel = el("button", "btn", "Сбросить выделение точек");
    clearSel.type = "button";
    clearSel.addEventListener("click", function () { qt.selectedPoints = new Set(); qt.brushRange = null; renderScreen(); });
    selBtns.appendChild(clearSel);
    const toJournalSel = el("button", "btn", "Показать выбранные в журнале");
    toJournalSel.type = "button";
    toJournalSel.disabled = qt.selectedPoints.size === 0 && !qt.brushRange;
    toJournalSel.addEventListener("click", function () {
      qt.latestCycleFilterIds = selectedMaeCycleIds(mm);
      qt.deepTab = "journal";
      renderScreen();
    });
    selBtns.appendChild(toJournalSel);
    left.appendChild(selBtns);
    grid.appendChild(left);

    const right = el("div", "qt-card");
    right.appendChild(el("div", "qt-card-title", "Сводка по выделенным сделкам (или по всем, если ничего не выбрано)"));
    const selIds = selectedMaeCycleIds(mm);
    const pts = (mm.points || []).filter(function (p) { return selIds === null ? true : selIds.has(String(p.cycle_id)); });
    const selSummary = summarizePointSubset(pts);
    right.appendChild(kvGrid([
      ["Сделок в выборке", selSummary.n],
      ["Средний give-back", selSummary.avgGiveBack === null ? "—" : fmtRub(selSummary.avgGiveBack)],
      ["Средняя MAE (R)", selSummary.avgMaeR === null ? "—" : fmtR(selSummary.avgMaeR)],
      ["Средняя MFE (R)", selSummary.avgMfeR === null ? "—" : fmtR(selSummary.avgMfeR)],
      ["Дошли до +1.5R, но закрылись в минус", selSummary.reached15Neg]
    ]));
    right.appendChild(el("p", "qt-kpi-sub", selIds !== null ? "Сводка по выбранным точкам (N=" + pts.length + ")." : "Выделение пусто — показаны все точки scatter."));

    const gb = mm.giveback_summary || {};
    right.appendChild(el("div", "subsection-title", "Give-back (MFE_rub − NetCyclePnLRub) — отданная прибыль"));
    right.appendChild(kvGrid([
      ["Средний по всем", isNil(gb.avg_all_rub) ? "—" : fmtRub(gb.avg_all_rub)],
      ["Средний по прибыльным", isNil(gb.avg_winners_rub) ? "—" : fmtRub(gb.avg_winners_rub)],
      ["По выходу сигналом/тайм-стопом", isNil(gb.avg_signal_exit_rub) ? "—" : fmtRub(gb.avg_signal_exit_rub)],
      ["+1.5R → минус (всего)", String(gb.reached_1_5r_closed_negative_count || 0)]
    ]));
    right.appendChild(buildHistogramSvg(gb.histogram_r || [], "bucket", "count", 340, 130));
    right.appendChild(el("p", "qt-kpi-sub", gb.histogram_formula_ru || ""));
    grid.appendChild(right);
    host.appendChild(grid);

    const tr = mm.trailing_1r_model || {};
    const tc = el("div", "qt-card");
    tc.appendChild(el("div", "qt-card-title", "Модель: «Что было бы при трейлинге от 1R» (модельный пересчёт, не факт)"));
    tc.appendChild(infoBanner(tr.rule_ru || "Модельный пересчёт трейлинга.", "warn"));
    tc.appendChild(kvGrid([
      ["Циклов в парном расчёте", tr.n_pairs_computed],
      ["Средний факт R (на тех же парах)", isNil(tr.mean_actual_r_on_pairs) ? "—" : fmtR(tr.mean_actual_r_on_pairs)],
      ["Средний модель R трейлинга", isNil(tr.mean_model_trailing_r_on_pairs) ? "—" : fmtR(tr.mean_model_trailing_r_on_pairs)],
      ["Средняя разница (модель − факт)", isNil(tr.mean_delta_r) ? "—" : fmtR(tr.mean_delta_r)],
      ["Трейлинг активировался / сработал на выходе", (tr.trail_activated_count || 0) + " / " + (tr.trail_exit_triggered_count || 0)],
      ["Лучше факта / хуже факта циклов", (tr.better_than_actual_count || 0) + " / " + (tr.worse_than_actual_count || 0)]
    ]));
    tc.appendChild(el("p", "qt-kpi-sub", (tr.small_sample_note_ru || "") + " Бейдж N пар:"));
    tc.appendChild(maturityBadge({ label_ru: tr.n_pairs_computed >= 30 ? "Предварительно — см. ДИ" : "Шум, не выводы", tone: tr.n_pairs_computed >= 30 ? "warn" : "neutral", n: tr.n_pairs_computed || 0 }));
    if ((tr.pairs || []).length) {
      const t = makeTable([{ label: "Тикер" }, { label: "Факт R" }, { label: "Модель R" }, { label: "Δ R" }, { label: "Трейлинг активир." }, { label: "Выход по трейлу" }], { scrollY: true });
      (tr.pairs || []).slice(0, 30).forEach(function (p) {
        const r = el("tr");
        r.appendChild(tdText(p.ticker, "qt-mono"));
        r.appendChild(tdText(fmtR(p.actual_r), "qt-num"));
        r.appendChild(tdText(fmtR(p.model_trailing_r), "qt-num"));
        r.appendChild(tdText(fmtR(p.delta_r), "qt-num"));
        r.appendChild(tdText(p.trail_activated ? "да" : "нет"));
        r.appendChild(tdText(p.trail_exit_triggered ? "да" : "нет"));
        t.tbody.appendChild(r);
      });
      tc.appendChild(t.wrap);
    }
    host.appendChild(tc);
  }

  function selectedMaeCycleIds(mm) {
    if (qt.selectedPoints && qt.selectedPoints.size > 0) {
      const s = new Set();
      qt.selectedPoints.forEach(function (v) { s.add(String(v)); });
      return s;
    }
    if (qt.brushRange) {
      const b = qt.brushRange;
      const s = new Set();
      (mm.points || []).forEach(function (p) {
        const x = toFin(p.mae_r);
        const y = toFin(p.mfe_r);
        if (x !== null && y !== null && x >= b.x0 && x <= b.x1 && y >= b.y0 && y <= b.y1) s.add(String(p.cycle_id));
      });
      return s;
    }
    return null;
  }

  function summarizePointSubset(pts) {
    const n = pts.length;
    let gbSum = 0, gbCnt = 0, maeSum = 0, maeCnt = 0, mfeSum = 0, mfeCnt = 0, r15neg = 0;
    pts.forEach(function (p) {
      const gb = toFin(p.give_back_rub);
      if (gb !== null) { gbSum += gb; gbCnt++; }
      const mx = toFin(p.mae_r);
      if (mx !== null) { maeSum += mx; maeCnt++; }
      const my = toFin(p.mfe_r);
      if (my !== null) { mfeSum += my; mfeCnt++; }
      if (my !== null && my >= 1.5 && toFin(p.net_pnl_rub) !== null && toFin(p.net_pnl_rub) < 0) r15neg++;
    });
    return {
      n: n,
      avgGiveBack: gbCnt ? gbSum / gbCnt : null,
      avgMaeR: maeCnt ? maeSum / maeCnt : null,
      avgMfeR: mfeCnt ? mfeSum / mfeCnt : null,
      reached15Neg: r15neg
    };
  }

  function buildMaeScatterSvg(mm) {
    const w = 600, h = 380, padL = 52, padB = 42, padT = 20, padR = 18;
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box" }, null);
    const pts = (mm.points || []).map(function (p) { return { p: p, x: toFin(p.mae_r), y: toFin(p.mfe_r) }; }).filter(function (o) { return o.x !== null && o.y !== null; });
    if (!pts.length) {
      svg.appendChild(svgEl("text", { x: 20, y: 80, class: "qt-svg-axis-text" }, "Точек MAE/MFE с валидным R пока нет — график не заполняется выдуманными значениями."));
      return svg;
    }
    const maxX = Math.max(1.4, Math.max.apply(null, pts.map(function (o) { return o.x; })) * 1.12);
    const maxY = Math.max(1.5, Math.max.apply(null, pts.map(function (o) { return o.y; })) * 1.12);
    const xOf = function (v) { return padL + (v / maxX) * (w - padL - padR); };
    const yOf = function (v) { return h - padB - (v / maxY) * (h - padB - padT); };
    for (let i = 0; i <= 5; i++) {
      const xv = (maxX * i) / 5;
      const gx = xOf(xv);
      svg.appendChild(svgEl("line", { x1: gx, y1: padT, x2: gx, y2: h - padB, class: "qt-svg-grid-line" }));
      svg.appendChild(svgEl("text", { x: gx - 10, y: h - padB + 14, class: "qt-svg-axis-text" }, xv.toFixed(1) + "R"));
      const yv = (maxY * i) / 5;
      const gy = yOf(yv);
      svg.appendChild(svgEl("line", { x1: padL, y1: gy, x2: w - padR, y2: gy, class: "qt-svg-grid-line" }));
      svg.appendChild(svgEl("text", { x: 4, y: gy + 3, class: "qt-svg-axis-text" }, "+" + yv.toFixed(1) + "R"));
    }
    if (maxX >= 1.0) {
      const sx = xOf(1.0);
      svg.appendChild(svgEl("line", { x1: sx, y1: padT, x2: sx, y2: h - padB, class: "qt-svg-stop-line" }));
      svg.appendChild(svgEl("text", { x: sx + 3, y: padT + 10, class: "qt-svg-axis-text" }, "Стоп 1.0R"));
    }
    if (mm.avg_exit_mfe_r !== null && mm.avg_exit_mfe_r !== undefined) {
      const ty = yOf(Math.min(maxY, mm.avg_exit_mfe_r));
      svg.appendChild(svgEl("line", { x1: padL, y1: ty, x2: w - padR, y2: ty, class: "qt-svg-tgt-line" }));
      svg.appendChild(svgEl("text", { x: padL + 4, y: ty - 3, class: "qt-svg-axis-text" }, "средний MFE " + Number(mm.avg_exit_mfe_r).toFixed(2) + "R"));
    }

    pts.forEach(function (o) {
      const r = Math.max(3.5, Math.min(9, 3 + Math.sqrt(Math.max(1, Number(o.p.lots || 1)))));
      const net = toFin(o.p.net_pnl_rub) || 0;
      const isSel = qt.selectedPoints.has(String(o.p.cycle_id));
      const c = svgEl("circle", { cx: xOf(o.x), cy: yOf(o.y), r: r, class: (net > 0 ? "qt-svg-pos " : "qt-svg-neg ") + "qt-svg-pt" + (isSel ? " qt-svg-pt-sel" : "") });
      c.appendChild(svgEl("title", null, o.p.ticker + " · " + (o.p.direction || "") + " · MAE " + o.x.toFixed(2) + "R, MFE " + o.y.toFixed(2) + "R, Net " + fmtRub(o.p.net_pnl_rub, true)));
      c.addEventListener("click", function (ev) {
        ev.stopPropagation();
        const id = String(o.p.cycle_id);
        if (qt.selectedPoints.has(id)) qt.selectedPoints.delete(id);
        else qt.selectedPoints.add(id);
        renderScreen();
      });
      svg.appendChild(c);
    });

    const brushRect = svgEl("rect", { x: 0, y: 0, width: 0, height: 0, class: "qt-svg-brush", visibility: "hidden" });
    svg.appendChild(brushRect);
    let dragStart = null;

    function toData(clientX, clientY) {
      const rect = svg.getBoundingClientRect();
      const sx = ((clientX - rect.left) / Math.max(1, rect.width)) * w;
      const sy = ((clientY - rect.top) / Math.max(1, rect.height)) * h;
      const xVal = Math.max(0, Math.min(maxX, ((sx - padL) / (w - padL - padR)) * maxX));
      const yVal = Math.max(0, Math.min(maxY, ((h - padB - sy) / (h - padB - padT)) * maxY));
      return { sx: sx, sy: sy, x: xVal, y: yVal };
    }
    svg.addEventListener("mousedown", function (ev) {
      if (ev.target && ev.target.tagName === "circle") return;
      dragStart = toData(ev.clientX, ev.clientY);
      brushRect.setAttribute("x", String(dragStart.sx));
      brushRect.setAttribute("y", String(dragStart.sy));
      brushRect.setAttribute("width", "0");
      brushRect.setAttribute("height", "0");
      brushRect.setAttribute("visibility", "visible");
    });
    svg.addEventListener("mousemove", function (ev) {
      if (!dragStart) return;
      const p = toData(ev.clientX, ev.clientY);
      brushRect.setAttribute("x", String(Math.min(dragStart.sx, p.sx)));
      brushRect.setAttribute("y", String(Math.min(dragStart.sy, p.sy)));
      brushRect.setAttribute("width", String(Math.abs(p.sx - dragStart.sx)));
      brushRect.setAttribute("height", String(Math.abs(p.sy - dragStart.sy)));
    });
    svg.addEventListener("mouseup", function (ev) {
      if (!dragStart) return;
      const p = toData(ev.clientX, ev.clientY);
      const dx = Math.abs(p.sx - dragStart.sx);
      const dy = Math.abs(p.sy - dragStart.sy);
      brushRect.setAttribute("visibility", "hidden");
      const start = dragStart;
      dragStart = null;
      if (dx > 5 || dy > 5) {
        qt.brushRange = {
          x0: Math.min(start.x, p.x), x1: Math.max(start.x, p.x),
          y0: Math.min(start.y, p.y), y1: Math.max(start.y, p.y)
        };
        qt.selectedPoints = new Set();
        renderScreen();
      }
    });
    svg.addEventListener("mouseleave", function () {
      dragStart = null;
      brushRect.setAttribute("visibility", "hidden");
    });
    return svg;
  }

  function buildHistogramSvg(buckets, labelKey, countKey, w, h) {
    const width = w || 360, height = h || 140;
    const svg = svgEl("svg", { viewBox: "0 0 " + width + " " + height, class: "qt-svg-box" }, null);
    const vals = buckets.map(function (b) { return toFin(b[countKey]) || 0; });
    const maxC = Math.max(1, Math.max.apply(null, vals.length ? vals : [0]));
    const n = buckets.length || 1;
    const bw = (width - 20) / n;
    buckets.forEach(function (b, i) {
      const c = vals[i] || 0;
      const bh = (c / maxC) * (height - 48);
      const x = 10 + i * bw;
      const y = height - 32 - bh;
      const rect = svgEl("rect", { x: x + 2, y: y, width: Math.max(2, bw - 4), height: Math.max(c > 0 ? 2 : 0, bh), class: "qt-svg-accent" });
      rect.appendChild(svgEl("title", null, String(b[labelKey]) + ": " + c));
      svg.appendChild(rect);
      svg.appendChild(svgEl("text", { x: x + bw / 2, y: height - 18, "text-anchor": "middle", class: "qt-svg-axis-text" }, String(c)));
      svg.appendChild(svgEl("text", { x: x + bw / 2, y: height - 4, "text-anchor": "middle", class: "qt-svg-axis-text" }, String(b[labelKey]).slice(0, 9)));
    });
    return svg;
  }

  function renderDeepSlices(host, d) {
    const hm = d.heatmaps || {};
    const hCard = el("div", "qt-card");
    const hHead = el("div", "qt-card-head");
    hHead.appendChild(el("span", "qt-card-title", "Тепловая карта Expectancy R: Фаза сессии × " + (qt.heatDim === "direction" ? "Направление" : "День недели")));
    const tgl = el("button", "btn", "Переключить колонки на " + (qt.heatDim === "direction" ? "день недели" : "направление L/S"));
    tgl.type = "button";
    tgl.addEventListener("click", function () { qt.heatDim = qt.heatDim === "direction" ? "weekday" : "direction"; renderScreen(); });
    hHead.appendChild(tgl);
    hCard.appendChild(hHead);
    const activeHm = qt.heatDim === "direction" ? hm.phase_direction : hm.phase_weekday;
    if (activeHm) {
      hCard.appendChild(infoBanner(activeHm.scale_note_ru, "info"));
      hCard.appendChild(buildHeatmapDom(activeHm));
    }
    host.appendChild(hCard);

    const slices = d.slices || {};
    [["regime", "Срез по режиму рынка на входе (без lookahead)"], ["session_phase", "Срез по фазе сессии"], ["direction", "Лонг / Шорт"], ["entry_source", "Источник входа (L2 человек / авто)"], ["version", "Версия стратегии (Version ID)"], ["weekday", "День недели входа"], ["ticker", "Тикеры"]].forEach(function (pair) {
      const key = pair[0];
      const rows = slices[key] || [];
      const panel = el("div", "qt-card");
      panel.appendChild(el("div", "qt-card-title", pair[1] + " (клик по строке открывает сделки среза)"));
      const t = makeTable([{ label: "Срез" }, { label: "N" }, { label: "Net PnL" }, { label: "Expectancy R" }, { label: "PF" }, { label: "Win-rate" }, { label: "Зрелость N" }], { scrollY: key === "ticker" });
      if (!rows.length) emptyRow(t.tbody, 7, "Закрытых циклов в этом срезе пока нет (N=0 — показатель не 0%).");
      rows.forEach(function (r) {
        const tr = el("tr", "qt-row-click" + (r.dim_out ? " qt-row-dim" : ""));
        if (r.dim_out) tr.title = "N < 10 — срез затенён как статистически малый";
        tr.addEventListener("click", function () { applySliceFilterToJournal(key, r.key); });
        tr.appendChild(tdText(r.label_ru));
        tr.appendChild(tdText(r.n, "qt-num"));
        tr.appendChild(tdText(fmtRub(r.net_pnl_rub, true), "qt-num"));
        tr.appendChild(tdText(fmtR(r.expectancy_r), "qt-num"));
        tr.appendChild(tdNode(pfNode(r)));
        tr.appendChild(tdText(isNil(r.win_rate) ? "— (н/д)" : fmtPctRatio(r.win_rate, 1) + " (" + r.win_rate_ratio + ")", "qt-num"));
        tr.appendChild(tdNode(maturityBadge(r.sample_maturity)));
        t.tbody.appendChild(tr);
      });
      panel.appendChild(t.wrap);
      host.appendChild(panel);
    });
  }

  function applySliceFilterToJournal(sliceKey, value) {
    const f = { preset: "" };
    if (sliceKey === "regime") f.regime = String(value);
    else if (sliceKey === "session_phase") f.phase = String(value);
    else if (sliceKey === "ticker") f.ticker = String(value);
    else if (sliceKey === "version") f.version = String(value);
    else if (sliceKey === "direction") f.direction = String(value);
    else if (sliceKey === "entry_source") f.source = String(value);
    else if (sliceKey === "weekday") f.weekday = String(value);
    openFilteredJournal(f, qt.deepStrategy);
  }

  function buildHeatmapDom(hm) {
    const wrap = el("div", "qt-heat-wrap");
    const cols = hm.columns || [];
    const maxAbs = Math.max(0, toFin(hm.max_abs_r) || 0);
    const colsCls = "qt-heat-grid-cols-" + String(Math.max(2, Math.min(8, cols.length)));
    const headRow = el("div", "qt-heat-row " + colsCls);
    headRow.appendChild(el("div", "qt-heat-head-cell", "Фаза сессии \\ срез"));
    cols.forEach(function (c) { headRow.appendChild(el("div", "qt-heat-head-cell", c.label_ru)); });
    wrap.appendChild(headRow);
    (hm.rows || []).forEach(function (row) {
      const rr = el("div", "qt-heat-row " + colsCls);
      rr.appendChild(el("div", "qt-heat-label", row.phase_ru));
      (row.cells || []).forEach(function (cell) {
        const v = toFin(cell.expectancy_r);
        const txt = v !== null ? fmtR(v) + " (n=" + cell.n + ")" : "— (n=" + cell.n + ")";
        const cls = "qt-heat-cell " + heatClass(v, maxAbs) + (cell.dim_out ? " qt-cell-dim" : "");
        const b = el("button", cls);
        b.type = "button";
        b.title = (cell.dim_out ? "ВНИМАНИЕ: N < 10 — шумовая ячейка (затенена).\n" : "") + "Expectancy R = " + (v !== null ? fmtR(v) : "—") + ", N циклов = " + cell.n + ", Net PnL = " + fmtRub(cell.net_pnl_rub, true) + ". Нажмите для сделок.";
        b.textContent = txt;
        b.addEventListener("click", function () {
          const f = { phase: row.phase, preset: "" };
          if (hm.dimension === "direction") f.direction = cell.key;
          else f.weekday = cell.key;
          openFilteredJournal(f, qt.deepStrategy);
        });
        rr.appendChild(b);
      });
      wrap.appendChild(rr);
    });
    return wrap;
  }

  // -------------------------------------------------------------------------
  // Journal of cycles (sub-tab of Strategy Deep)
  // -------------------------------------------------------------------------

  function filteredJournalItems(items) {
    const f = qt.journalFilters;
    return (items || []).filter(function (c) {
      if (qt.latestCycleFilterIds && qt.latestCycleFilterIds.size && !qt.latestCycleFilterIds.has(String(c.cycle_id))) return false;
      const oDate = String(c.opened_date_msk || c.closed_date_msk || "");
      if (f.dateFrom && oDate < f.dateFrom) return false;
      if (f.dateTo && oDate > f.dateTo) return false;
      if (f.ticker && c.ticker !== f.ticker) return false;
      if (f.version && String(c.version_id || "") !== f.version) return false;
      const net = toFin(c.net_pnl_rub) || 0;
      if (f.sign === "plus" && net <= 0) return false;
      if (f.sign === "minus" && net >= 0) return false;
      if (f.phase && c.session_phase !== f.phase) return false;
      if (f.regime && c.entry_regime !== f.regime) return false;
      if (f.source && c.entry_source !== f.source) return false;
      if (f.direction && c.direction !== f.direction) return false;
      if (f.weekday && String(c.entry_weekday) !== String(f.weekday)) return false;
      if (f.preset === "flat_loss" && !(c.entry_regime === "RANGE" && net < 0)) return false;
      if (f.preset === "high_giveback") {
        const gb = c.mae_mfe ? toFin(c.mae_mfe.give_back_rub) : null;
        const risk = toFin(c.initial_risk_rub);
        if (gb === null || risk === null || risk <= 0 || gb / risk <= 1.0) return false;
      }
      if (f.preset === "no_stop" && c.has_initial_stop) return false;
      return true;
    });
  }

  function renderDeepJournal(host, d) {
    const j = d.journal || {};
    const opts = j.filter_options || {};
    const f = qt.journalFilters;

    if (qt.latestCycleFilterIds && qt.latestCycleFilterIds.size) {
      const info = el("div", "qt-info-banner", "Фильтр из выделения на графике MAE/MFE: выбрано циклов " + qt.latestCycleFilterIds.size + ". ");
      const cb = el("button", "btn", "Сбросить выделение");
      cb.type = "button";
      cb.addEventListener("click", function () { qt.latestCycleFilterIds = null; renderScreen(); });
      info.appendChild(cb);
      host.appendChild(info);
    }

    const bar = el("div", "qt-filter-bar");
    function mkInputFilter(label, key, type) {
      const wrap = el("label", "qt-field", label);
      const inp = el("input");
      inp.type = type || "text";
      inp.value = f[key] || "";
      inp.addEventListener("change", function () {
        qt.journalFilters[key] = inp.value;
        qt.journalFilters.preset = "";
        renderScreen();
      });
      wrap.appendChild(inp);
      bar.appendChild(wrap);
    }
    function mkSelectFilter(label, key, choices) {
      const wrap = el("label", "qt-field", label);
      const sel = el("select");
      choices.forEach(function (ch) {
        const o = el("option", null, ch[1]);
        o.value = ch[0];
        if (String(f[key] || "") === String(ch[0])) o.selected = true;
        sel.appendChild(o);
      });
      sel.addEventListener("change", function () {
        qt.journalFilters[key] = sel.value;
        if (key !== "preset") qt.journalFilters.preset = "";
        renderScreen();
      });
      wrap.appendChild(sel);
      bar.appendChild(wrap);
    }

    mkInputFilter("Дата с (МСК)", "dateFrom", "date");
    mkInputFilter("Дата по (МСК)", "dateTo", "date");
    mkSelectFilter("Тикер", "ticker", [["", "Все тикеры"]].concat((opts.tickers || []).map(function (t) { return [t, t]; })));
    mkSelectFilter("Version ID", "version", [["", "Все версии"]].concat((opts.versions || []).map(function (v) { return [v, v]; })));
    mkSelectFilter("Знак PnL", "sign", [["all", "Все"], ["plus", "Прибыльные (>0)"], ["minus", "Убыточные (<0)"]]);
    mkSelectFilter("Фаза сессии", "phase", [["", "Все фазы"]].concat((opts.phases || []).map(function (p) { return [p.key, p.label_ru]; })));
    mkSelectFilter("Режим входа", "regime", [["", "Все режимы"]].concat((opts.regimes || []).map(function (r) { return [r, r]; })));
    mkSelectFilter("Источник входа", "source", [["", "Любой"], ["L2_HUMAN", "L2: нажата человеком"], ["AUTO", "Автоматический"], ["UNKNOWN", "Не определён"]]);

    const presetsWrap = el("div", "qt-field", "Пресеты");
    const pwBtns = el("div");
    [["flat_loss", "Слившие во флэте"], ["high_giveback", "Give-back > 1R"], ["no_stop", "Без начального стопа"]].forEach(function (pr) {
      const b = el("button", "qt-inner-tab-btn" + (f.preset === pr[0] ? " qt-inner-tab-active" : ""), pr[1]);
      b.type = "button";
      b.addEventListener("click", function () {
        qt.journalFilters = { dateFrom: "", dateTo: "", ticker: "", version: "", sign: "all", phase: "", regime: "", source: "", direction: "", weekday: "", preset: pr[0] };
        if (pr[0] === "flat_loss") qt.journalFilters.regime = "RANGE";
        renderScreen();
      });
      pwBtns.appendChild(b);
    });
    presetsWrap.appendChild(pwBtns);
    bar.appendChild(presetsWrap);

    const clearBtn = el("button", "btn", "Сбросить фильтры");
    clearBtn.type = "button";
    clearBtn.addEventListener("click", function () {
      qt.journalFilters = { dateFrom: "", dateTo: "", ticker: "", version: "", sign: "all", phase: "", regime: "", source: "", direction: "", weekday: "", preset: "" };
      qt.latestCycleFilterIds = null;
      renderScreen();
    });
    bar.appendChild(clearBtn);
    host.appendChild(bar);

    const allItems = j.items || [];
    const filtered = filteredJournalItems(allItems);
    host.appendChild(el("p", "qt-kpi-sub", j.columns_note_ru || ""));
    host.appendChild(el("p", "qt-kpi-sub", "Показано " + filtered.length + " из загруженных " + allItems.length + " циклов (всего в выборке " + (j.total_count || 0) + "). Сумма Net показанных: " + fmtRub(sumNetOf(filtered), true)));

    const headers = [
      { label: "Время откр. / закр. (МСК)" }, { label: "Тикер" }, { label: "L/S" }, { label: "Лоты" },
      { label: "Вход / выход VWAP" }, { label: "Нач. стоп / стоп вых." }, { label: "PnL Gross" },
      { label: "Комиссии" }, { label: "PnL Net" }, { label: "R", title: "Только первоначальный стоп" },
      { label: "MAE (R)" }, { label: "MFE (R)" }, { label: "Длит., мин" }, { label: "Режим / фаза" },
      { label: "Версия" }, { label: "Источник" }, { label: "Почему вошёл" }
    ];
    const t = makeTable(headers, { scrollY: true });
    if (!filtered.length) emptyRow(t.tbody, headers.length, allItems.length === 0 ? "Циклов пока нет — журнал начнёт заполняться с первой сделкой." : "Ни один цикл не проходит фильтры — сбросьте фильтры выше.");
    filtered.forEach(function (c) {
      const cid = String(c.cycle_id);
      const expanded = qt.expandedCycles.has(cid);
      const net = toFin(c.net_pnl_rub) || 0;
      const tr = el("tr", "qt-row-click");
      tr.addEventListener("click", function () {
        if (qt.expandedCycles.has(cid)) qt.expandedCycles.delete(cid);
        else qt.expandedCycles.add(cid);
        renderScreen();
      });
      tr.appendChild(tdText(fmtTimeMsk(c.opened_at, true) + " / " + (c.closed_at ? fmtTimeMsk(c.closed_at, true) : "открыта"), "qt-mono", "Открыта: " + fmtTimeMsk(c.opened_at) + "; закрыта: " + (c.closed_at ? fmtTimeMsk(c.closed_at) : "ещё открыта")));
      tr.appendChild(tdText(c.ticker, "qt-mono"));
      tr.appendChild(tdText(c.direction === "LONG" ? "▲ L" : "▼ S", c.direction === "LONG" ? "qt-pos-text" : "qt-neg-text"));
      tr.appendChild(tdText(String(c.peak_lots || c.opened_lots || 0), "qt-num", "Пиковый размер в лотах внутри цикла: " + (c.peak_lots || 0)));
      tr.appendChild(tdText(fmtPrice(c.entry_vwap, 4) + " / " + (c.exit_vwap ? fmtPrice(c.exit_vwap, 4) : (c.mark_price ? fmtPrice(c.mark_price, 4) + " (марк)" : "—")), "qt-num"));
      tr.appendChild(tdText((c.initial_stop_price ? fmtPrice(c.initial_stop_price, 4) : "—") + " / " + (c.exit_stop_price ? fmtPrice(c.exit_stop_price, 4) : "—"), "qt-num", c.stop_tracking_note_ru));
      tr.appendChild(tdText(fmtRub(c.gross_pnl_rub, true), "qt-num"));
      tr.appendChild(tdText(fmtRub(c.commission_rub), "qt-num"));
      tr.appendChild(tdText(fmtRub(c.net_pnl_rub, true), "qt-num " + (net > 0 ? "qt-pos-text" : net < 0 ? "qt-neg-text" : ""), c.status === "OPEN" ? "Позиция ОТКРЫТА: частичный реализованный PnL; нереализованный отдельно: " + fmtRub(c.unrealized_pnl_rub, true) : "Закрытый цикл Net PnL"));
      tr.appendChild(tdText(c.r_multiple !== null && c.r_multiple !== undefined ? fmtR(c.r_multiple) : "—", "qt-num", c.has_initial_stop ? "R от первоначального стопа" : "Исключён из R (" + (c.stop_exclusion_reason || "") + ") — в PnL учтён"));
      const mm = c.mae_mfe || {};
      tr.appendChild(tdText(mm.mae_r !== null && mm.mae_r !== undefined ? Number(mm.mae_r).toFixed(2) : "—", "qt-num", "MAE в R; в ₽: " + fmtRub(mm.mae_rub)));
      tr.appendChild(tdText(mm.mfe_r !== null && mm.mfe_r !== undefined ? "+" + Number(mm.mfe_r).toFixed(2) : "—", "qt-num", "MFE в R; give-back: " + fmtRub(mm.give_back_rub, true)));
      tr.appendChild(tdText(c.duration_seconds !== null && c.duration_seconds !== undefined ? (Number(c.duration_seconds) / 60).toFixed(1) : "—", "qt-num"));
      tr.appendChild(tdText((c.entry_regime_ru || "—") + " / " + (c.session_phase_ru || "—").split(" (")[0]));
      tr.appendChild(tdText(c.version_id || "—", "qt-mono"));
      tr.appendChild(tdText(c.entry_source === "L2_HUMAN" ? "L2" : c.entry_source === "AUTO" ? "Авто" : "—", null, c.entry_source_ru));
      const whyBtn = el("button", "btn", expanded ? "Скрыть" : "ПОЧЕМУ?");
      whyBtn.type = "button";
      whyBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (qt.expandedCycles.has(cid)) qt.expandedCycles.delete(cid);
        else qt.expandedCycles.add(cid);
        renderScreen();
      });
      tr.appendChild(tdNode(whyBtn));
      t.tbody.appendChild(tr);

      if (expanded) {
        const dtr = el("tr");
        const dtd = el("td", "qt-detail-cell");
        dtd.colSpan = headers.length;
        dtd.appendChild(buildCycleDetailBlock(c));
        dtr.appendChild(dtd);
        t.tbody.appendChild(dtr);
      }
    });
    host.appendChild(t.wrap);
  }

  function sumNetOf(items) {
    return items.reduce(function (acc, c) { const v = toFin(c.net_pnl_rub); return acc + (v !== null ? v : 0); }, 0).toFixed(2);
  }

  function buildCycleDetailBlock(c) {
    const box = el("div");
    box.appendChild(el("div", "subsection-title", "ПОЧЕМУ агент вошёл — данные сигнала, риск-ядра и L2 на момент входа"));
    const w = c.why_entered || {};
    box.appendChild(infoBanner("Основание сигнала: " + (w.invalidation_note_ru || "не записано в сигнале") + " · Источник: " + (w.entry_source_ru || c.entry_source_ru || "—") + " · Режим: " + (w.entry_regime_ru || c.entry_regime_ru || "—") + " · Фаза: " + (w.session_phase_ru || c.session_phase_ru || "—"), "info"));
    box.appendChild(kvGrid([
      ["Цена сигнала ref_price", isNil(w.signal_ref_price) ? "—" : fmtPrice(w.signal_ref_price, 4)],
      ["Лимит входа (max/min)", (w.max_entry_price || "—") + " / " + (w.min_entry_price || "—")],
      ["Начальный стоп", isNil(w.stop_price || c.initial_stop_price) ? "—" : fmtPrice(w.stop_price || c.initial_stop_price, 4)],
      ["ATR(14) 5m на входе", isNil(w.entry_atr_5m || c.entry_atr) ? "—" : fmtPrice(w.entry_atr_5m || c.entry_atr, 4)],
      ["Риск-бюджет сигнала ₽", isNil(w.risk_budget_rub) ? "—" : fmtRub(w.risk_budget_rub)],
      ["Одобрено RiskKernel лотов", w.risk_qty_lots_approved !== null && w.risk_qty_lots_approved !== undefined ? w.risk_qty_lots_approved : "—"],
      ["Лимитная цена RiskKernel", w.risk_limit_price || "—"],
      ["Автономия риска", w.risk_autonomy || "—"],
      ["Version ID цикла", w.version_id || c.version_id || "—"],
      ["Переносов стопа в БД", String(c.stop_moves_count || 0)],
      ["Исключение из R", c.has_initial_stop ? "нет (R валиден)" : (c.stop_exclusion_reason || "да")]
    ]));
    box.appendChild(el("p", "qt-kpi-sub", w.multipliers_note_ru || "Снимок множителей v3 не логируется в ядре."));

    if (c.l2) {
      const l = c.l2;
      box.appendChild(el("div", "subsection-title", "Карточка L2 этой сделки"));
      box.appendChild(kvGrid([
        ["Nonce L2", l.nonce || "—"],
        ["Цена карточки", fmtPrice(l.card_price, 4)],
        ["Лимит ордера", fmtPrice(l.order_limit_price, 4)],
        ["Выдана (МСК)", fmtTimeMsk(l.card_created_at)],
        ["Нажата (МСК)", fmtTimeMsk(l.click_ts)],
        ["Время реакции / TTL", (!isNil(l.reaction_seconds) ? fmtPrice(l.reaction_seconds, 2) + " с" : "—") + " / " + (l.ttl_seconds || "—") + " с"],
        ["Проскальзывание vs карточка", (l.slippage_bps_vs_card !== null ? l.slippage_bps_vs_card.toFixed(2) + " б.п." : "—") + " · " + fmtRub(l.slippage_rub_vs_card, true) + " · в ATR: " + (l.slippage_atr !== null ? l.slippage_atr : "—")]
      ]));
    } else {
      box.appendChild(el("p", "qt-kpi-sub", "Карточка L2 к циклу не привязана (" + (c.entry_source_ru || "не L2") + ") — цена карточки не выдумывается."));
    }

    const fills = c.fills || [];
    box.appendChild(el("div", "subsection-title", "Все fills цикла (" + fills.length + ")"));
    if (fills.length) {
      const t = makeTable([{ label: "Время (МСК)" }, { label: "Сторона" }, { label: "Лотов" }, { label: "Цена" }, { label: "Комиссия ₽" }]);
      fills.forEach(function (f) {
        const tr = el("tr");
        tr.appendChild(tdText(fmtTimeMsk(f.ts), "qt-mono"));
        tr.appendChild(tdText(f.side === "BUY" ? "BUY (покупка)" : "SELL (продажа)", f.side === "BUY" ? "qt-pos-text" : "qt-neg-text"));
        tr.appendChild(tdText(f.qty_lots, "qt-num"));
        tr.appendChild(tdText(fmtPrice(f.price, 4), "qt-num"));
        tr.appendChild(tdText(fmtRub(f.commission_rub), "qt-num"));
        t.tbody.appendChild(tr);
      });
      box.appendChild(t.wrap);
      const fillCommSum = fills.reduce(function (acc, f) { return acc + (toFin(f.commission_rub) || 0); }, 0);
      const cycleComm = toFin(c.commission_rub);
      if (cycleComm !== null && Math.abs(fillCommSum - cycleComm) > 0.01) {
        box.appendChild(el("p", "qt-kpi-sub", "Комиссия цикла (" + fmtRub(c.commission_rub) + ") списана на уровне ордера и полностью учтена в Net PnL и KPI цикла; в отдельных строках fills поле commission_rub равно 0, поэтому сумма колонки «Комиссия ₽» выше может быть 0,00 ₽."));
      }
    }

    const tech = el("details");
    tech.appendChild(el("summary", null, "Технические идентификаторы (cycle_id, account_id, signal_id)"));
    tech.appendChild(kvGrid([
      ["cycle_id", c.cycle_id], ["account_id", c.account_id], ["signal_id", w.signal_id || "—"], ["evidence_refs", JSON.stringify(w.evidence_refs || [])]
    ]));
    box.appendChild(tech);
    return box;
  }

  // -------------------------------------------------------------------------
  // Screen 3: Risk and exposure
  // -------------------------------------------------------------------------

  function renderRiskScreen(host) {
    const r = qt.riskData;
    if (!r) {
      host.appendChild(el("p", "empty-state", currentToken() ? "Загрузка риска и экспозиции…" : "Ожидание токена."));
      return;
    }
    const ex = r.exposure || {};
    const kpis = el("div", "cards-grid");
    kpis.appendChild(metricCard(
      "Потеря при закрытии всех по стопам",
      fmtRub(ex.open_risk_to_stops_rub) + " (" + (isNil(ex.open_risk_pct_of_equity) ? "—" : fmtPctVal(ex.open_risk_pct_of_equity, 2)) + ")",
      "Эквити консолидированная: " + fmtRub(ex.portfolio_equity_rub) + (ex.open_risk_complete ? "" : " · НЕПОЛНО: позиции без стопа/марки!"),
      (toFin(ex.open_risk_pct_of_equity) || 0) > 2.0 ? "card-neg" : "",
      ex.open_risk_formula_ru
    ));
    kpis.appendChild(metricCard("Макс. риск до стопов на тикер", isNil(ex.max_ticker_stop_risk_pct) ? "—" : fmtPctVal(ex.max_ticker_stop_risk_pct, 2) + (ex.max_ticker_stop_risk_ticker ? " (" + ex.max_ticker_stop_risk_ticker + ")" : ""), "Рамка v3 на тикер: 0.6% эквити (цель Meta-Allocator, не RiskKernel)", (toFin(ex.max_ticker_stop_risk_pct) || 0) > 0.6 ? "card-warn" : ""));
    kpis.appendChild(metricCard("Объём в локе (самозапирание)", fmtRub(ex.total_lock_rub), "Тикеров с локом: " + (ex.lock_positions_count || 0) + " · гросс-лонг " + fmtRub(ex.gross_long_rub) + " / гросс-шорт " + fmtRub(ex.gross_short_rub), ex.has_locks ? "card-warn" : "", ex.lock_cost_note_ru));
    kpis.appendChild(metricCard("Нетто и гросс экспозиция", "Нетто " + fmtRub(ex.net_exposure_rub) + " / гросс " + fmtRub(ex.gross_exposure_rub), "Нетто = гросс-лонг − гросс-шорт", ""));
    host.appendChild(kpis);

    (ex.limits || []).forEach(function (lm) {
      const ratio = toFin(lm.used_of_limit_pct);
      const valTxt = (isNil(lm.current_pct) ? "—" : fmtPctVal(lm.current_pct, 2)) + " / лимит " + fmtPctVal(lm.limit_pct, 1) + " (использовано " + (ratio !== null ? fmtPctVal(ratio, 0) : "—") + ")" + (!lm.complete ? " — НЕПОЛНО" : "");
      host.appendChild(barSvgRow(lm.label_ru, ratio !== null ? ratio / 100 : 0, valTxt, lm.scope));
    });

    const tp = el("div", "qt-card");
    tp.appendChild(el("div", "qt-card-title", "Матрица экспозиции по тикерам (локи подсвечены янтарным)"));
    const tt = makeTable([{ label: "Тикер" }, { label: "Сектор" }, { label: "Лонг (стратегии/лоты)" }, { label: "Шорт" }, { label: "Нетто ₽" }, { label: "Лок ₽" }, { label: "Риск до стопов ₽" }, { label: "Риск тикера % / 0.6% (v3)" }, { label: "Экспозиция % лимита ядра" }, { label: "Сделки" }], { scrollY: true });
    const tRows = ex.tickers || [];
    if (!tRows.length) emptyRow(tt.tbody, 10, "Открытых позиций сейчас нет (лонг 0 / шорт 0 / лок 0 ₽) — текущий открытый риск 0 ₽.");
    tRows.forEach(function (row) {
      const tr = el("tr");
      tr.appendChild(tdText(row.ticker, "qt-mono"));
      tr.appendChild(tdText(row.sector || "—"));
      const longLegs = (row.legs || []).filter(function (l) { return l.direction === "LONG"; }).map(function (l) { return l.strategy_label_ru.split("—")[0].trim() + " " + Math.abs(l.qty_lots) + " л."; }).join(", ");
      const shortLegs = (row.legs || []).filter(function (l) { return l.direction === "SHORT"; }).map(function (l) { return l.strategy_label_ru.split("—")[0].trim() + " " + Math.abs(l.qty_lots) + " л."; }).join(", ");
      tr.appendChild(tdText(fmtRub(row.long_rub) + (longLegs ? " (" + longLegs + ")" : "")));
      tr.appendChild(tdText(fmtRub(row.short_rub) + (shortLegs ? " (" + shortLegs + ")" : "")));
      tr.appendChild(tdText(fmtRub(row.net_rub, true), "qt-num"));
      const lockNode = el("div");
      lockNode.appendChild(el("div", "qt-num", fmtRub(row.lock_rub)));
      if (row.in_lock) lockNode.appendChild(el("div", "qt-kpi-sub", "Двойная комиссия оценочно: " + fmtRub(row.lock_extra_comm_est_rub) + " (+спред)"));
      tr.appendChild(tdNode(lockNode, row.in_lock ? "qt-lock-cell" : null, row.lock_note_ru || "Лока нет"));
      tr.appendChild(tdText(fmtRub(row.open_risk_to_stops_rub), "qt-num"));
      tr.appendChild(tdText((isNil(row.open_risk_pct_of_equity) ? "—" : fmtPctVal(row.open_risk_pct_of_equity, 2)) + " / " + row.ticker_stop_risk_pct_limit_v3 + "%", "qt-num" + (row.ticker_stop_risk_exceeds_v3 ? " qt-neg-text" : "")));
      tr.appendChild(tdText(isNil(row.ticker_notional_pct_of_equity) ? "—" : fmtPctVal(row.ticker_notional_pct_of_equity, 2) + " / " + row.ticker_notional_cap_pct_kernel + "%", "qt-num"));
      const b = el("button", "btn", "Сделки");
      b.type = "button";
      b.addEventListener("click", function () { openFilteredJournal({ ticker: row.ticker }, "all"); });
      tr.appendChild(tdNode(b));
      tt.tbody.appendChild(tr);
    });
    tp.appendChild(tt.wrap);
    host.appendChild(tp);

    const sp = el("div", "qt-card");
    sp.appendChild(el("div", "qt-card-title", "Экспозиция по секторам (вправо лонг / влево шорт от нуля)"));
    sp.appendChild(buildSectorBarsSvg(ex.sectors || []));
    host.appendChild(sp);

    const corr = r.correlations_and_mcr || {};
    const cp = el("div", "qt-card");
    const ch = el("div", "qt-card-head");
    ch.appendChild(el("span", "qt-card-title", "Корреляции дневных доходностей стратегий и вклад в риск MCR"));
    const ctl = el("div");
    ["20", "60"].forEach(function (w) {
      const b = el("button", "qt-inner-tab-btn" + (qt.corrWindow === w ? " qt-inner-tab-active" : ""), w + " дней");
      b.type = "button";
      b.addEventListener("click", function () { qt.corrWindow = w; renderScreen(); });
      ctl.appendChild(b);
    });
    [["all", "Все дни"], ["loss", "Только убыточные дни"]].forEach(function (m) {
      const b = el("button", "qt-inner-tab-btn" + (qt.corrMode === m[0] ? " qt-inner-tab-active" : ""), m[1]);
      b.type = "button";
      b.addEventListener("click", function () { qt.corrMode = m[0]; renderScreen(); });
      ctl.appendChild(b);
    });
    ch.appendChild(ctl);
    cp.appendChild(ch);
    cp.appendChild(el("p", "qt-kpi-sub", corr.interpretation_ru || ""));
    const wObj = (corr.windows || {})[qt.corrWindow] || null;
    if (wObj) {
      cp.appendChild(buildCorrMatrixDom(corr, wObj, qt.corrMode));
      cp.appendChild(el("div", "subsection-title", "Вклад в риск MCR vs целевой вес W_i (окно " + qt.corrWindow + " дней)"));
      if (wObj.mcr_note_ru) cp.appendChild(infoBanner(wObj.mcr_note_ru, "info"));
      const mt = makeTable([{ label: "Стратегия" }, { label: "Целевой вес W_i" }, { label: "Доля в риске (MCR)" }, { label: "Δ (п.п.)" }, { label: "Полосы" }]);
      (wObj.mcr_vs_target || []).forEach(function (m) {
        const tr = el("tr");
        tr.appendChild(tdText(m.label_ru));
        tr.appendChild(tdText(fmtPctRatio(m.target_weight, 1), "qt-num"));
        tr.appendChild(tdText(isNil(m.component_risk_share) ? "—" : fmtPctRatio(m.component_risk_share, 1), "qt-num"));
        tr.appendChild(tdText(isNil(m.delta_share_minus_target_pp) ? "—" : fmtSignedNum(m.delta_share_minus_target_pp, 1) + " п.п.", "qt-num"));
        const svg = svgEl("svg", { viewBox: "0 0 220 22", width: 220, height: 22 }, null);
        const tw = (toFin(m.target_weight) || 0) * 200;
        const crw = (toFin(m.component_risk_share) || 0) * 200;
        svg.appendChild(svgEl("rect", { x: 0, y: 2, width: Math.min(220, tw), height: 8, class: "qt-svg-accent" }));
        svg.appendChild(svgEl("rect", { x: 0, y: 12, width: Math.min(220, crw), height: 8, class: isNil(m.component_risk_share) ? "qt-svg-muted" : "qt-svg-warn" }));
        tr.appendChild(tdNode(svg, null, "Синий — целевой вес, янтарный — доля в дисперсии портфеля"));
        mt.tbody.appendChild(tr);
      });
      cp.appendChild(mt.wrap);
    }
    host.appendChild(cp);

    const ma = r.meta_allocator || {};
    const mp = el("div", "qt-card");
    mp.appendChild(el("div", "qt-card-title", "Meta-Allocator: рекомендуемые веса W_i (гистерезис ≤10 п.п., потолок 60%)"));
    mp.appendChild(infoBanner(ma.current_basis_note_ru || "", "info"));
    mp.appendChild(el("p", "qt-kpi-sub", (ma.tilt_rationale_ru || "") + " Масштаб риск-бюджета портфеля: " + (ma.risk_budget_scale_recommended !== undefined ? ma.risk_budget_scale_recommended : "—")));
    const wt = makeTable([{ label: "Стратегия" }, { label: "Базовый 1/3" }, { label: "Цель по режиму" }, { label: "Рекоменд. W_i" }, { label: "Δ, п.п." }]);
    (ma.weights_table || []).forEach(function (w) {
      const tr = el("tr");
      tr.appendChild(tdText(w.label_ru));
      tr.appendChild(tdText(fmtPctRatio(w.current_base_weight, 1), "qt-num"));
      tr.appendChild(tdText(fmtPctRatio(w.regime_target_weight, 1), "qt-num"));
      tr.appendChild(tdText(fmtPctRatio(w.proposed_weight_with_hysteresis, 1), "qt-num"));
      tr.appendChild(tdText(fmtSignedNum(w.delta_pp, 2), "qt-num"));
      wt.tbody.appendChild(tr);
    });
    mp.appendChild(wt.wrap);
    mp.appendChild(el("p", "qt-kpi-sub", ma.weekly_review_rule_ru || ""));
    const sendWBtn = el("button", "btn btn-primary", "Создать заявку на эти веса в «Одобрениях»");
    sendWBtn.type = "button";
    sendWBtn.disabled = !!qt.inFlight.createProposal;
    sendWBtn.addEventListener("click", function () { submitProposalBody(ma.suggested_weight_proposal, sendWBtn); });
    mp.appendChild(sendWBtn);
    host.appendChild(mp);

    const st = r.stress_tests || {};
    const stp = el("div", "qt-card");
    stp.appendChild(el("div", "qt-card-title", "Стресс-тесты портфеля (−1%, −3%, −5%, +3% и кризис с корреляциями 0.9)"));
    stp.appendChild(infoBanner(st.methodology_ru || "", "info"));
    stp.appendChild(el("p", "qt-kpi-sub", st.beta_note_ru || ""));
    const stt = makeTable([{ label: "Сценарий" }, { label: "PnL с учётом стопов ₽" }, { label: "% эквити" }, { label: "Гэп без стопов ₽" }, { label: "% эквити" }, { label: "Стопов сработает" }, { label: "По стратегиям ₽" }]);
    (st.scenarios || []).forEach(function (sc) {
      const tr = el("tr");
      tr.appendChild(tdText(sc.label_ru));
      tr.appendChild(tdText(fmtRub(sc.pnl_with_stop_rub, true), "qt-num"));
      tr.appendChild(tdText(fmtPctVal(sc.pnl_with_stop_pct, 2), "qt-num"));
      tr.appendChild(tdText(fmtRub(sc.pnl_gap_unmitigated_rub, true), "qt-num"));
      tr.appendChild(tdText(fmtPctVal(sc.pnl_gap_unmitigated_pct, 2), "qt-num"));
      tr.appendChild(tdText(String(sc.stops_triggered_count || 0), "qt-num"));
      const byS = Object.keys(sc.by_strategy_pnl_with_stop_rub || {}).map(function (k) {
        const short = k.indexOf("trend_pullback") >= 0 ? "S1" : k.indexOf("donchian") >= 0 ? "S2" : k.indexOf("bb_rsi") >= 0 ? "S3" : k.slice(0, 6);
        return short + ": " + fmtRub(sc.by_strategy_pnl_with_stop_rub[k], true);
      }).join(" · ");
      tr.appendChild(tdText(byS || "позиций нет (0 ₽)"));
      stt.tbody.appendChild(tr);
    });
    stp.appendChild(stt.wrap);
    host.appendChild(stp);

    const rp = el("div", "qt-card");
    rp.appendChild(el("div", "qt-card-title", "Сверка учёта по счетам (расхождения не сальдируются и не прячутся)"));
    (r.reconciliations || []).forEach(function (rec) {
      const sub = el("div", "qt-sub-panel");
      const line = el("div");
      line.appendChild(pill(rec.status_label_ru, rec.tone === "ok" ? "ok" : rec.tone === "warn" ? "warn" : "danger", rec.formula_ru));
      sub.appendChild(line);
      const btn = el("button", "btn", qt.reconOpen[rec.account_id] ? "Скрыть проводки" : "Просмотр состава и необъяснённой разницы");
      btn.type = "button";
      btn.addEventListener("click", function () { qt.reconOpen[rec.account_id] = !qt.reconOpen[rec.account_id]; renderScreen(); });
      sub.appendChild(btn);
      sub.appendChild(el("p", "qt-kpi-sub", "Эквити " + fmtRub(rec.equity_rub) + " vs ожидаемая " + fmtRub(rec.expected_equity_rub) + " → расхождение " + fmtRub(rec.discrepancy_rub, true)));
      if (qt.reconOpen[rec.account_id]) {
        const c = rec.components || {};
        sub.appendChild(kvGrid([
          ["Внешние вводы/выводы", fmtRub(c.external_flows_net_rub, true)],
          ["Прочие операции итого", fmtRub(c.other_cash_adjustments_rub, true)],
          ["Закрытые циклы Net PnL", fmtRub(c.closed_cycles_net_pnl_rub, true)],
          ["Частичный реализ. PnL открытых", fmtRub(c.open_cycles_partial_realized_net_rub, true)],
          ["Нереализованный PnL открытых", fmtRub(c.open_positions_unrealized_pnl_rub, true)],
          ["Без марк-прайса позиций", rec.unrealized_missing_mark_count]
        ]));
        const ob = c.other_cash_breakdown || [];
        if (ob.length) {
          const ot = makeTable([{ label: "Тип проводки cash_ledger" }, { label: "Кол-во" }, { label: "Сумма ₽" }]);
          ob.forEach(function (o) {
            const r2 = el("tr");
            r2.appendChild(tdText(o.entry_type, "qt-mono"));
            r2.appendChild(tdText(o.count, "qt-num"));
            r2.appendChild(tdText(fmtRub(o.amount_rub, true), "qt-num"));
            ot.tbody.appendChild(r2);
          });
          sub.appendChild(ot.wrap);
        }
        sub.appendChild(el("p", "qt-kpi-sub", rec.formula_ru));
      }
      rp.appendChild(sub);
    });
    host.appendChild(rp);

    const rcp = el("div", "qt-card");
    rcp.appendChild(el("div", "qt-card-title", "Топ отказов риска и проверка «не блокирует ли риск хорошие сигналы?» (модель)"));
    const rrTop = r.top_risk_reject_codes_open || [];
    if (!rrTop.length) rcp.appendChild(el("p", "qt-kpi-sub", "Отказов риска по OPEN-сигналам трио не зафиксировано."));
    rrTop.forEach(function (x) {
      rcp.appendChild(barSvgRow(x.label_ru, Math.min(1, (x.count || 0) / Math.max(1, rrTop[0] ? rrTop[0].count : 1)), String(x.count) + " отказов", x.code));
    });
    const cf = r.risk_reject_counterfactual || {};
    rcp.appendChild(infoBanner(cf.model_banner_ru || "Модельный пересчёт.", "warn"));
    rcp.appendChild(infoBanner(cf.verdict_ru || "", "info"));
    const cm = cf.model_metrics || {};
    rcp.appendChild(kvGrid([
      ["Всего отклонённых OPEN", cf.total_rejected_open_count],
      ["В модельной выборке последних", cf.evaluated_sample_count],
      ["Закрыто модельно (N)", cm.n_cycles],
      ["Expectancy R модели", isNil(cm.expectancy_r) ? "—" : fmtR(cm.expectancy_r)],
      ["PF модели", isNil(cm.profit_factor) ? (cm.pf_infinite ? "∞" : "—") : Number(cm.profit_factor).toFixed(2)],
      ["Win-rate модели", isNil(cm.win_rate) ? "—" : fmtPctRatio(cm.win_rate, 1) + " (" + cm.win_rate_ratio + ")"]
    ]));
    rcp.appendChild(maturityBadge(cm.sample_maturity));
    const bcr = cf.by_primary_reject_reason || [];
    if (bcr.length) {
      const bt = makeTable([{ label: "Первичная причина отказа" }, { label: "Модель N" }, { label: "Exp R" }, { label: "PF" }, { label: "Win-rate" }], { scrollY: true });
      bcr.forEach(function (b) {
        const tr = el("tr");
        tr.appendChild(tdText(b.primary_reject_reason_ru));
        tr.appendChild(tdText(b.n_model_closed, "qt-num"));
        tr.appendChild(tdText(fmtR(b.expectancy_r), "qt-num"));
        tr.appendChild(tdText(isNil(b.pf) ? "—" : Number(b.pf).toFixed(2), "qt-num"));
        tr.appendChild(tdText(isNil(b.win_rate) ? "—" : fmtPctRatio(b.win_rate, 1), "qt-num"));
        bt.tbody.appendChild(tr);
      });
      rcp.appendChild(bt.wrap);
    }
    host.appendChild(rcp);
  }

  function buildCorrMatrixDom(corr, wObj, mode) {
    const block = wObj[mode] || { matrix: [], n_days: [] };
    const sids = corr.strategy_ids || [];
    const lbls = corr.labels_ru || {};
    const n = Math.max(2, sids.length);
    const wrap = el("div", "qt-heat-wrap");
    const colsCls = "qt-heat-grid-cols-" + Math.min(8, n);
    const head = el("div", "qt-heat-row " + colsCls);
    head.appendChild(el("div", "qt-heat-head-cell", "Пара (ниже N дней)"));
    sids.forEach(function (sid) { head.appendChild(el("div", "qt-heat-head-cell", (lbls[sid] || sid).split(" · ")[0])); });
    wrap.appendChild(head);
    sids.forEach(function (si, i) {
      const r = el("div", "qt-heat-row " + colsCls);
      r.appendChild(el("div", "qt-heat-label", lbls[si] || si));
      sids.forEach(function (_sj, j) {
        const v = (block.matrix[i] || [])[j];
        const nd = ((block.n_days || [])[i] || [])[j];
        const cls = "qt-heat-cell " + heatClass(toFin(v), 1) + (nd !== undefined && nd < 5 && i !== j ? " qt-cell-dim" : "");
        const b = el("div", cls);
        b.textContent = (isNil(v) ? "—" : formatDecimalString(Number(v).toFixed(2), 2, true, false)) + (nd !== undefined ? " (n=" + nd + ")" : "");
        b.title = "Корреляция = " + (isNil(v) ? "н/д (мало наблюдений / нулевая дисперсия)" : Number(v).toFixed(3)) + "; общих дней: " + nd + ". Ориентир диверсификации < 0.4.";
        r.appendChild(b);
      });
      wrap.appendChild(r);
    });
    return wrap;
  }

  function buildSectorBarsSvg(sectors) {
    const rows = sectors || [];
    const w = 640, rowH = 34, h = Math.max(60, rows.length * rowH + 40);
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box" }, null);
    if (!rows.length) {
      svg.appendChild(svgEl("text", { x: 12, y: 32, class: "qt-svg-axis-text" }, "Секторных экспозиций сейчас нет (открытых позиций нет)."));
      return svg;
    }
    const maxV = Math.max.apply(null, rows.map(function (r) { return Math.max(toFin(r.long_rub) || 0, toFin(r.short_rub) || 0); })) || 1;
    const zeroX = w / 2;
    const halfW = w / 2 - 120;
    svg.appendChild(svgEl("line", { x1: zeroX, y1: 4, x2: zeroX, y2: h - 20, class: "qt-svg-grid-line" }));
    rows.forEach(function (r, i) {
      const y = 8 + i * rowH;
      svg.appendChild(svgEl("text", { x: 6, y: y + 15, class: "qt-svg-axis-text" }, String(r.sector).slice(0, 22)));
      const lw = ((toFin(r.long_rub) || 0) / maxV) * halfW;
      const sw = ((toFin(r.short_rub) || 0) / maxV) * halfW;
      svg.appendChild(svgEl("rect", { x: zeroX, y: y, width: lw, height: 11, class: "qt-svg-bar-pos" }));
      svg.appendChild(svgEl("rect", { x: zeroX - sw, y: y + 12, width: sw, height: 11, class: "qt-svg-bar-neg" }));
    });
    return svg;
  }

  // -------------------------------------------------------------------------
  // Screen 4: Execution and L2
  // -------------------------------------------------------------------------

  function renderL2Screen(host) {
    const d = qt.l2Data;
    if (!d) {
      host.appendChild(el("p", "empty-state", currentToken() ? "Загрузка воронки L2 и расчёта Selection Bias…" : "Ожидание токена."));
      return;
    }
    host.appendChild(infoBanner(d.scope_note_ru || "", "info"));
    const sc = d.summary_counts || {};
    const k = el("div", "cards-grid");
    k.appendChild(metricCard("Доставлено оператору", String(sc.delivered || 0), "Выдано по трио в БД: " + (sc.issued_total || 0) + ", сбой отправки: " + (sc.revoked_undelivered || 0)));
    k.appendChild(metricCard("Нажато вовремя / истекло", (sc.clicked || 0) + " / " + (sc.expired_no_click || 0), "Поздних попыток после TTL среди истёкших: " + (sc.expired_with_late_attempt || 0), "", "«Нажато вовремя» — used_at проставлен атомарным потреблением до expires_at; отозванные при сбое доставки записи исключены"));
    k.appendChild(metricCard("Ордеров / исполнено", (sc.submitted || 0) + " / " + (sc.executed || 0), "Ожидают нажатия сейчас: " + (sc.pending_active || 0)));
    k.appendChild(metricCard("Циклов закрыто / ещё открыто", (sc.closed_cycles || 0) + " / " + (sc.open_cycles_still_open || 0), "Циклы не смешиваются с числом ордеров"));
    host.appendChild(k);

    const fp = el("div", "qt-card");
    fp.appendChild(el("div", "qt-card-title", "Воронка L2 с конверсией шагов и 95% интервалом Уилсона"));
    const maxF = Math.max(1, sc.delivered || 0);
    (d.funnel || []).forEach(function (st, idx) {
      const stepC = st.step_conversion || {};
      const delC = st.of_delivered || {};
      const txt = String(st.count) + " · переход " + (isNil(stepC.pct) ? "—" : fmtPctVal(stepC.pct, 1)) +
        " (Wilson: " + (stepC.ci95_low_pct !== null && stepC.ci95_low_pct !== undefined ? stepC.ci95_low_pct + "%…" + stepC.ci95_high_pct + "%" : "—") + ")" +
        (idx > 1 ? " · от доставленных " + (isNil(delC.pct) ? "—" : fmtPctVal(delC.pct, 1)) : "");
      fp.appendChild(barSvgRow(st.label_ru, st.count / maxF, txt, "Переход k=" + stepC.k + "/" + stepC.n + "; от доставленных " + delC.k + "/" + delC.n));
    });
    fp.appendChild(el("div", "subsection-title", "Ветки потерь и их количество"));
    const lt = makeTable([{ label: "Причина / ветка" }, { label: "Кол-во" }, { label: "Доля от доставленных" }]);
    (d.loss_branches || []).forEach(function (b) {
      const tr = el("tr");
      tr.appendChild(tdText(b.label_ru));
      tr.appendChild(tdText(b.count, "qt-num"));
      tr.appendChild(tdText(isNil(b.of_delivered_pct) ? "— (вне знаменателя)" : fmtPctVal(b.of_delivered_pct, 1), "qt-num"));
      lt.tbody.appendChild(tr);
    });
    fp.appendChild(lt.wrap);
    host.appendChild(fp);

    const orx = d.operator_reaction || {};
    const rp = el("div", "qt-card");
    rp.appendChild(el("div", "qt-card-title", "Реакция оператора: click_ts − card_created_ts"));
    rp.appendChild(kvGrid([
      ["Медиана / P90", (isNil(orx.median_seconds) ? "—" : fmtPrice(orx.median_seconds, 1) + " с") + " / " + (isNil(orx.p90_seconds) ? "—" : fmtPrice(orx.p90_seconds, 1) + " с")],
      ["Мин / Макс", (isNil(orx.min_seconds) ? "—" : fmtPrice(orx.min_seconds, 1) + " с") + " / " + (isNil(orx.max_seconds) ? "—" : fmtPrice(orx.max_seconds, 1) + " с")],
      ["Средний TTL / диапазон", (isNil(orx.mean_ttl_seconds) ? "—" : fmtPrice(orx.mean_ttl_seconds, 1) + " с") + " · " + (isNil(orx.min_ttl_seconds) ? "—" : fmtPrice(orx.min_ttl_seconds, 1)) + "–" + (isNil(orx.max_ttl_seconds) ? "—" : fmtPrice(orx.max_ttl_seconds, 1)) + " с"],
      ["В последние 20% TTL", (orx.clicked_in_last_20pct_ttl_count || 0) + " (" + (isNil(orx.clicked_in_last_20pct_ttl_share) ? "—" : fmtPctRatio(orx.clicked_in_last_20pct_ttl_share, 1)) + ")"],
      ["Цена ушла > 0.3 ATR до клика", (orx.clicked_after_price_moved_0_3_atr_count || 0) + " из " + (orx.clicked_price_evaluable_count || 0) + " (" + (isNil(orx.clicked_after_price_moved_0_3_atr_share) ? "—" : fmtPctRatio(orx.clicked_after_price_moved_0_3_atr_share, 1)) + ")"],
      ["Поздние попытки после TTL", (orx.late_attempts_count || 0) + " (медиана: " + (isNil(orx.late_attempt_median_seconds_after_created) ? "—" : orx.late_attempt_median_seconds_after_created + " с") + ")"]
    ]));
    rp.appendChild(buildTtlHistogramSvg(orx));
    rp.appendChild(el("p", "qt-kpi-sub", (orx.ttl_note_ru || "") + " " + (orx.price_runaway_note_ru || "")));
    host.appendChild(rp);

    const sl = d.slippage || {};
    const sp = el("div", "qt-card");
    sp.appendChild(el("div", "qt-card-title", "Проскальзывание и Implementation Shortfall"));
    const stSide = makeTable([{ label: "Сторона" }, { label: "N" }, { label: "Среднее, б.п." }, { label: "Медиана, б.п." }, { label: "P90, б.п." }, { label: "В долях ATR" }]);
    (sl.by_side || []).forEach(function (s) {
      const tr = el("tr");
      tr.appendChild(tdText(s.label_ru));
      tr.appendChild(tdText(s.n, "qt-num"));
      tr.appendChild(tdText(isNil(s.mean_bps) ? "—" : fmtSignedNum(s.mean_bps, 2), "qt-num", s.note));
      tr.appendChild(tdText(isNil(s.median_bps) ? "—" : Number(s.median_bps).toFixed(2), "qt-num"));
      tr.appendChild(tdText(isNil(s.p90_bps) ? "—" : Number(s.p90_bps).toFixed(2), "qt-num"));
      tr.appendChild(tdText(isNil(s.mean_atr) ? "—" : s.mean_atr, "qt-num"));
      stSide.tbody.appendChild(tr);
    });
    sp.appendChild(stSide.wrap);
    sp.appendChild(el("div", "subsection-title", "Боксплоты проскальзывания (б.п.) по фазам сессии"));
    sp.appendChild(buildSlipBoxplotSvg(sl.by_phase_boxplot || []));

    const is = sl.implementation_shortfall || {};
    sp.appendChild(el("div", "subsection-title", "Implementation Shortfall (от цены решения карточки)"));
    sp.appendChild(kvGrid([
      ["IS суммарно", isNil(is.total_rub) ? "—" : fmtRub(is.total_rub, true)],
      ["Проскальзывание", fmtRub(is.slippage_component_rub, true)],
      ["Невыполненный остаток (упущенная выгода)", fmtRub(is.unfilled_opportunity_component_rub, true)],
      ["Комиссии fills", fmtRub(is.commission_component_rub, true)],
      ["Ордеров учтено / исключено", (is.orders_included || 0) + " / " + (is.orders_excluded_missing_mark_or_price || 0)]
    ]));
    sp.appendChild(el("p", "qt-kpi-sub", is.methodology_ru || ""));
    host.appendChild(sp);

    const sb = d.selection_bias || {};
    const mm = sb.model_meta || {};
    const sbp = el("div", "qt-card");
    sbp.appendChild(el("div", "qt-card-title", "Эффективность решений оператора: Selection Bias («не отбирает ли человек худшие карточки?»)"));
    sbp.appendChild(infoBanner(mm.rule_ru || "Модельная оценка несостоявшихся сделок.", "warn"));
    const g2 = el("div", "qt-grid-1-1");
    g2.appendChild(buildSbGroupCard("Нажатые и исполненные (ФАКТ песочницы)", sb.group_clicked_actual || {}, false, mm));
    g2.appendChild(buildSbGroupCard("Истёкшие без нажатия (МОДЕЛЬНЫЙ пересчёт)", sb.group_expired_model || {}, true, mm));
    sbp.appendChild(g2);
    sbp.appendChild(infoBanner(sb.verdict_ru || "", sb.verdict_tone === "warn" ? "warn" : "info"));
    sbp.appendChild(kvGrid([
      ["Δ Expectancy R (нажатые − модель истёкших)", isNil(sb.delta_expectancy_r_clicked_minus_model) ? "—" : fmtR(sb.delta_expectancy_r_clicked_minus_model)],
      ["Истёкших карточек всего", mm.expired_total],
      ["Закрыто модельно", mm.expired_closed_model_n],
      ["Не закрылись к срезу (MTM исключён из PF)", mm.expired_unresolved_mtm_excluded_from_pf],
      ["Исключены из расчёта", Object.keys(mm.expired_skipped_by_reason || {}).map(function (k) { return k + ": " + mm.expired_skipped_by_reason[k]; }).join("; ") || "0"]
    ]));
    host.appendChild(sbp);

    const rp2 = el("div", "qt-card");
    rp2.appendChild(el("div", "qt-card-title", "Причины потерь после клика и неисполненных ордеров"));
    const r2t = makeTable([{ label: "Причина" }, { label: "Кол-во" }]);
    const allR = (d.click_failure_reasons || []).concat(d.unfilled_order_reasons || []);
    if (!allR.length) emptyRow(r2t.tbody, 2, "Потерь на этапах после нажатия в этой выборке нет.");
    allR.forEach(function (x) {
      const tr = el("tr");
      tr.appendChild(tdText(x.reason_ru));
      tr.appendChild(tdText(x.count, "qt-num"));
      r2t.tbody.appendChild(tr);
    });
    rp2.appendChild(r2t.wrap);
    host.appendChild(rp2);

    const rop = el("div", "qt-card");
    rop.appendChild(el("div", "qt-card-title", "Последние ордера L2 и отказы исполнения"));
    const rot = makeTable([{ label: "Время" }, { label: "Тикер" }, { label: "Сторона" }, { label: "Исп./лоты" }, { label: "Статус" }, { label: "Лимит" }, { label: "VWAP" }, { label: "Цена карточки" }, { label: "Slip б.п." }, { label: "Причина (рус.)" }], { scrollY: true });
    const roItems = d.recent_orders || [];
    if (!roItems.length) emptyRow(rot.tbody, 10, "Ордеров L2 от трёх стратегий пока нет.");
    roItems.forEach(function (o) {
      const tr = el("tr");
      tr.appendChild(tdText(fmtTimeMsk(o.created_at, true), "qt-mono"));
      tr.appendChild(tdText(o.ticker, "qt-mono"));
      tr.appendChild(tdText(o.side, o.side === "BUY" ? "qt-pos-text" : "qt-neg-text"));
      tr.appendChild(tdText(String(o.filled_qty_lots) + "/" + String(o.qty_lots), "qt-num"));
      tr.appendChild(tdText(o.status, "qt-mono"));
      tr.appendChild(tdText(fmtPrice(o.limit_price, 4), "qt-num"));
      tr.appendChild(tdText(fmtPrice(o.fill_vwap, 4), "qt-num"));
      tr.appendChild(tdText(fmtPrice(o.card_price, 4), "qt-num"));
      tr.appendChild(tdText(isNil(o.slippage_vs_card_bps) ? "—" : fmtSignedNum(o.slippage_vs_card_bps, 2), "qt-num", "Положительное = хуже цены карточки для трейдера"));
      tr.appendChild(tdText(o.reason_ru, null, o.spread_note));
      rot.tbody.appendChild(tr);
    });
    rop.appendChild(rot.wrap);
    host.appendChild(rop);
  }

  function buildTtlHistogramSvg(orx) {
    const hist = orx.histogram || [];
    const w = 720, h = 230, padL = 40, padB = 38, padT = 26, padR = 20;
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box" }, null);
    const maxC = Math.max(1, Math.max.apply(null, hist.map(function (b) { return b.count || 0; })));
    const xSec = function (s) { return padL + (Math.min(210, Math.max(0, s)) / 210) * (w - padL - padR); };
    const bw = (w - padL - padR) / Math.max(1, hist.length);
    hist.forEach(function (b, i) {
      const c = b.count || 0;
      const bh = (c / maxC) * (h - padT - padB);
      const x = padL + i * bw;
      const y = h - padB - bh;
      svg.appendChild(svgEl("rect", { x: x + 4, y: y, width: Math.max(2, bw - 8), height: Math.max(0, bh), class: "qt-svg-accent" }));
      svg.appendChild(svgEl("text", { x: x + bw / 2, y: y - 4, "text-anchor": "middle", class: "qt-svg-axis-text" }, String(c)));
      svg.appendChild(svgEl("text", { x: x + bw / 2, y: h - padB + 14, "text-anchor": "middle", class: "qt-svg-axis-text" }, b.bucket));
    });
    const x180 = xSec(180);
    svg.appendChild(svgEl("line", { x1: x180, y1: 8, x2: x180, y2: h - padB, class: "qt-svg-stop-line" }));
    svg.appendChild(svgEl("text", { x: x180 - 95, y: 14, class: "qt-svg-axis-text" }, "Текущий TTL = 180 с"));
    if (!isNil(orx.mean_ttl_seconds) && orx.mean_ttl_seconds > 0) {
      const xm = xSec(Number(orx.mean_ttl_seconds));
      svg.appendChild(svgEl("line", { x1: xm, y1: 18, x2: xm, y2: h - padB, class: "qt-svg-tgt-line" }));
      svg.appendChild(svgEl("text", { x: xm + 4, y: 24, class: "qt-svg-axis-text" }, "средний TTL выборки: " + orx.mean_ttl_seconds + " с"));
    }
    return svg;
  }

  function buildSlipBoxplotSvg(rows) {
    const w = 760, h = 240, padL = 52, padB = 48, padT = 22, padR = 20;
    const svg = svgEl("svg", { viewBox: "0 0 " + w + " " + h, class: "qt-svg-box" }, null);
    const withData = (rows || []).filter(function (r) { return (r.n || 0) > 0 && toFin(r.median) !== null; });
    const allVals = [];
    (rows || []).forEach(function (r) { [r.min, r.p25, r.median, r.p75, r.max].forEach(function (v) { if (!isNil(v)) allVals.push(Number(v)); }); });
    if (!withData.length || !allVals.length) {
      svg.appendChild(svgEl("text", { x: 20, y: 90, class: "qt-svg-axis-text" }, "Исполненных сделок L2 с ценой карточки для боксплота пока нет — боксы не рисуются по нулям."));
      return svg;
    }
    let minV = Math.min.apply(null, allVals.concat([0]));
    let maxV = Math.max.apply(null, allVals.concat([0]));
    if (minV === maxV) { minV -= 1; maxV += 1; }
    const yOf = function (v) { return padT + ((maxV - v) / (maxV - minV)) * (h - padB - padT); };
    const slotW = (w - padL - padR) / (rows.length || 1);
    (rows || []).forEach(function (r, i) {
      const cx = padL + slotW * i + slotW / 2;
      if ((r.n || 0) > 0 && toFin(r.median) !== null) {
        const yMin = yOf(Number(r.min)), yMax = yOf(Number(r.max));
        const y25 = yOf(Number(r.p25)), y75 = yOf(Number(r.p75)), yMed = yOf(Number(r.median));
        svg.appendChild(svgEl("line", { x1: cx, y1: yMin, x2: cx, y2: yMax, class: "qt-svg-act-line" }));
        svg.appendChild(svgEl("rect", { x: cx - 18, y: y75, width: 36, height: Math.max(2, y25 - y75), class: "qt-svg-box" }));
        svg.appendChild(svgEl("line", { x1: cx - 18, y1: yMed, x2: cx + 18, y2: yMed, class: "qt-svg-stop-line" }));
      } else {
        svg.appendChild(svgEl("text", { x: cx - 18, y: h / 2, class: "qt-svg-axis-text" }, "n=0"));
      }
      svg.appendChild(svgEl("text", { x: cx - 30, y: h - padB + 15, class: "qt-svg-axis-text" }, String(r.phase_ru).split(" (")[0].slice(0, 11)));
      svg.appendChild(svgEl("text", { x: cx - 12, y: h - padB + 30, class: "qt-svg-axis-text" }, "n=" + (r.n || 0)));
    });
    return svg;
  }

  function buildSbGroupCard(title, g, isModel, mm) {
    const card = el("div", "qt-card");
    const head = el("div", "qt-card-head");
    card.appendChild(head);
    head.appendChild(el("span", "qt-card-title", title));
    head.appendChild(isModel ? pill("МОДЕЛЬ", "warn") : pill("ФАКТ", "info"));
    card.appendChild(kvGrid([
      ["N закрытых циклов", g.n_cycles],
      ["N с валидным R", g.n_r],
      ["Expectancy R", isNil(g.expectancy_r) ? "—" : fmtR(g.expectancy_r)],
      [isModel ? "Условный ₽ на сделку" : "Фактический Net PnL на цикл", isNil(g.expectancy_rub) ? "—" : fmtRub(g.expectancy_rub, true)],
      ["Profit Factor", isNil(g.profit_factor) ? (g.pf_infinite ? "∞ (убытков: 0)" : "—") : Number(g.profit_factor).toFixed(2)],
      ["Win-rate", isNil(g.win_rate) ? "— (н/д)" : fmtPctRatio(g.win_rate, 1) + " (" + (g.win_rate_ratio || "") + ")"]
    ]));
    card.appendChild(maturityBadge(g.sample_maturity));
    if (isModel) card.appendChild(el("p", "qt-kpi-sub", "Условный ₽ масштабирован к риску " + (mm.virtual_initial_risk_rub || "—") + " ₽ на сделку (не рублёвый размер реальной позиции)."));
    return card;
  }

  // -------------------------------------------------------------------------
  // Shared server-confirmed POST helpers (no optimistic success ever)
  // -------------------------------------------------------------------------

  async function submitProposalBody(bodyObj, btnEl) {
    if (!bodyObj) return;
    if (qt.inFlight.createProposal) return;
    qt.inFlight.createProposal = true;
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = "Запись в журнал сервера…"; }
    showGlobalAlert("Отправка заявки на сервер — ждём подтверждённого ответа записи в audit_log…", "info");
    try {
      const res = await requestJson("POST", "/internal/v1/quant-governance/proposals", {}, bodyObj);
      if (!res || res.ok !== true || res.server_confirmed !== true) {
        throw { message: "Ответ сервера не содержит server_confirmed — заявка НЕ считается созданной." };
      }
      qt.pipelineData = null;
      qt.activeSub = "approvals";
      renderSubTabBar();
      showGlobalAlert("Сервер подтвердил запись заявки (ID " + String(res.proposal.proposal_id).slice(0, 8) + "…, Version ID " + (res.proposal.proposed_version_id || "—") + "). Она добавлена в «Одобрения». Автоматического изменения торговли не произошло.", "ok");
      await loadPipeline(true);
    } catch (err) {
      showGlobalAlert("Сервер НЕ принял заявку: " + (err && err.message ? err.message : String(err)) + (err && err.code ? " [" + err.code + "]" : ""), "danger");
      if (btnEl) { btnEl.disabled = false; btnEl.textContent = "Создать заявку"; }
      renderScreen();
    } finally {
      qt.inFlight.createProposal = false;
    }
  }

  // -------------------------------------------------------------------------
  // Screen 5: Pipeline and Lab
  // -------------------------------------------------------------------------

  const STAGE_LABELS_RU = {
    IDEA: "Идея", BACKTEST: "Бэктест", SHADOW: "Shadow", CANARY: "Canary",
    PROMOTION: "Promotion", PROBATION: "Probation", RETIREMENT: "Retirement"
  };

  const SPEC_FIELDS_UI = [
    ["universe", "Вселенная и мин. дневной оборот", "Топ-100 MOEX TQBR, дневной оборот >= 100 млн ₽ (PIT)"],
    ["entry_rule", "Правило входа (с числами)", "LONG при возврате цены внутрь диапазона 20 баров после выхода > 1.2×ATR и закрытии бара выше low пробоя"],
    ["exit_rule", "Правило выхода по сигналу", "Выход при закрытии 5m бара ниже середины диапазона 20 баров (SMA20) или противоположном сигнале"],
    ["stop_rule", "Правило стопа", "Стоп 1.8×ATR(14) от входа, строго на стороне убытка, перенос только в безубыток после +1R"],
    ["take_or_time_stop", "Тейк или тайм-стоп", "Тейк 2.2R или выход через 24 бара (120 мин) без достижения цели"],
    ["timeframe", "Таймфрейм", "5m"],
    ["regime_filter", "Фильтр режима рынка", "Только флэт ADX(14) < 22 по MCFTR и перцентиль ATR14% < 85"],
    ["alpha_rationale", "Причина альфы (почему рынок платит)", "Сбор стопов розничных пробойных трейдеров возвращает цену к средней из-за дисбаланса ликвидности внешних уровней"],
    ["expected_frequency", "Ожидаемая частота сделок", "8 сделок в день на вселенную 100 тикеров"]
  ];

  function renderPipelineScreen(host) {
    const p = qt.pipelineData;
    if (!p) {
      host.appendChild(el("p", "empty-state", currentToken() ? "Загрузка конвейера, реестра испытаний и журнала изменений…" : "Ожидание токена X-API-Key."));
      return;
    }
    const adl = p.active_dev_limit || { current: 0, max: 3 };
    const topBar = el("div", "qt-filter-bar");
    topBar.appendChild(pill("Новых идей в работе: " + adl.current + " / " + adl.max, adl.current >= adl.max ? "danger" : adl.current >= 2 ? "warn" : "neutral", adl.rule_ru));
    const tabs = [
      ["board", "Канбан стадий"],
      ["cemetery", "Retirement и Кладбище гипотез (" + String((p.cemetery || []).length) + ")"],
      ["trials", "Журнал бэктестов и N_trials"],
      ["calc", "Калькулятор множителей v3"]
    ];
    tabs.forEach(function (t) {
      const b = el("button", "qt-inner-tab-btn" + (qt.pipelineTab === t[0] ? " qt-inner-tab-active" : ""), t[1]);
      b.type = "button";
      b.addEventListener("click", function () { qt.pipelineTab = t[0]; renderScreen(); });
      topBar.appendChild(b);
    });
    const newCandBtn = el("button", "btn btn-primary", qt.candidateFormOpen ? "Скрыть форму идеи" : "+ Новая механическая идея");
    newCandBtn.type = "button";
    newCandBtn.addEventListener("click", function () { qt.candidateFormOpen = !qt.candidateFormOpen; renderScreen(); });
    topBar.appendChild(newCandBtn);
    host.appendChild(topBar);

    host.appendChild(infoBanner(p.stage_machine_ru || "", "info"));

    if (qt.candidateFormOpen) host.appendChild(buildCandidateForm());

    if (qt.pipelineTab === "board") renderKanbanBoard(host, p);
    else if (qt.pipelineTab === "cemetery") renderCemeteryTab(host, p);
    else if (qt.pipelineTab === "trials") renderLabTrials(host, p);
    else renderMultiplierCalculator(host);
  }

  function renderKanbanBoard(host, p) {
    const wrapScroll = el("div", "qt-kanban-scroll");
    const board = el("div", "qt-kanban");
    const cols = (p.kanban || []).filter(function (c) { return c.stage !== "RETIREMENT"; });
    cols.forEach(function (col) {
      const colEl = el("div", "qt-kanban-col");
      const h = el("div", "qt-kanban-col-head");
      h.appendChild(el("span", null, col.label_ru));
      h.appendChild(pill(String(col.items ? col.items.length : 0), col.items && col.items.length ? "info" : "neutral"));
      colEl.appendChild(h);
      if (!col.items || !col.items.length) {
        colEl.appendChild(el("div", "qt-kpi-sub", "Пусто — ни одной карточки на этой стадии."));
      }
      (col.items || []).forEach(function (item) {
        colEl.appendChild(buildKanbanCard(item));
      });
      board.appendChild(colEl);
    });
    wrapScroll.appendChild(board);
    host.appendChild(wrapScroll);
    host.appendChild(el("p", "qt-kpi-sub", "Перетаскивание карточек мышью намеренно не двигает их мгновенно. Переход стадии выполняется через заявку: сначала показаны критерии (зелёные/красные), затем заявка уходит оператору в «Одобрения», а сервер повторно проверяет критерии при одобрении. Карточки Retirement смотрите во вкладке «Retirement и Кладбище гипотез»."));
  }

  function buildKanbanCard(item) {
    const card = el("div", "qt-kanban-card");
    const h = el("div", "qt-card-head");
    h.appendChild(el("span", "qt-card-title", item.name_ru || item.strategy_id));
    h.appendChild(badge(item.is_base ? "Базовая" : "Кандидат", item.is_base ? "badge-accent" : "badge-neutral"));
    card.appendChild(h);
    card.appendChild(el("div", "qt-mono", "Version ID: " + (item.version_id || "—")));
    if (item.hypothesis_short_ru) card.appendChild(el("p", "qt-clamp-2", item.hypothesis_short_ru));

    if (item.progress) {
      card.appendChild(el("p", "qt-kpi-sub", item.progress.label_ru || ""));
      if (item.progress.target > 0 && item.stage !== "SHADOW" && item.stage !== "CANARY") {
        const ratio = Math.min(1, (item.progress.current || 0) / item.progress.target);
        card.appendChild(progressInlineSvg(ratio));
      }
    } else if (item.progress_note_ru) {
      card.appendChild(el("p", "qt-kpi-sub", item.progress_note_ru));
    }

    const kv = el("div", "kv-grid");
    if (item.is_base) {
      kv.appendChild(kvItem("Циклы закрытые / PnL", String(item.closed_cycles || 0) + " / " + fmtRub(item.net_pnl_rub, true)));
      kv.appendChild(kvItem("Exp R / PF", fmtR(item.expectancy_r) + " / " + (item.pf_infinite ? "∞" : (isNil(item.pf_net) ? "—" : item.pf_net))));
      if (item.hard_kill_check && item.hard_kill_check.triggered) {
        card.appendChild(infoBanner("Сигнал Hard Kill (без автоприменения): " + (item.hard_kill_check.reasons || []).join("; "), "danger"));
      }
      if (item.probation_trigger_gate && item.probation_trigger_gate.all_passed) {
        card.appendChild(infoBanner("Сработал триггер Probation (карантина): проверьте условия ниже — решение принимает человек, вес 0.25 от нормы рекомендуется.", "warn"));
      }
    } else {
      const m = item.metrics || {};
      kv.appendChild(kvItem("OOS циклы / мес. истории", (m.oos_trades !== null && m.oos_trades !== undefined ? m.oos_trades : "—") + " / " + (m.history_months !== null && m.history_months !== undefined ? m.history_months : "—")));
      kv.appendChild(kvItem("OOS PF / Exp Sharpe", (m.oos_pf !== null && m.oos_pf !== undefined ? m.oos_pf : "—") + " / " + (m.oos_sharpe !== null && m.oos_sharpe !== undefined ? m.oos_sharpe : "—")));
      kv.appendChild(kvItem("PSR / DSR", (isNil(m.psr) ? "—" : Number(m.psr).toFixed(3)) + " / " + (isNil(m.dsr) ? "—" : Number(m.dsr).toFixed(3)), "DSR учитывает число испытаний N_trials из experiment_trials"));
    }
    card.appendChild(kv);
    card.appendChild(maturityBadge(item.sample_maturity));

    if (!item.is_base && item.trials_hint_ru) {
      card.appendChild(el("p", "qt-kpi-sub", item.trials_hint_ru));
    }

    const targets = item.allowed_next_stages || [];
    if (targets.length) {
      const cid = String(item.candidate_id || item.strategy_id);
      if (!qt.stageDraft[cid]) qt.stageDraft[cid] = targets[0];
      if (targets.indexOf(qt.stageDraft[cid]) < 0) qt.stageDraft[cid] = targets[0];
      const selWrap = el("label", "qt-field", "Выбрать целевую стадию для проверки");
      const sel = el("select");
      targets.forEach(function (t) {
        const o = el("option", null, STAGE_LABELS_RU[t] || t);
        o.value = t;
        if (qt.stageDraft[cid] === t) o.selected = true;
        sel.appendChild(o);
      });
      sel.addEventListener("change", function () {
        qt.stageDraft[cid] = sel.value;
        renderScreen();
      });
      selWrap.appendChild(sel);
      card.appendChild(selWrap);

      const tgt = qt.stageDraft[cid];
      const gate = (item.target_gates || {})[tgt];
      if (gate) card.appendChild(buildGateChecklist(gate, true));

      if (tgt === "CANARY" || item.stage === "SHADOW") {
        const gi = qt.gateInputs[cid] || { shadow_days: "", shadow_trades: "", consistent: false };
        qt.gateInputs[cid] = gi;
        const extraBox = el("div", "qt-sub-panel");
        extraBox.appendChild(el("p", "qt-kpi-sub", "Поля для стадии Shadow→Canary — вводятся из реального отчёта Shadow (не заполняются выдумкой; сервер проверит повторно):"));
        const row = el("div", "qt-form-grid");
        const dWrap = el("label", "qt-field", "Дней Shadow (факт)");
        const dInp = el("input");
        dInp.type = "number";
        dInp.min = "0";
        dInp.value = gi.shadow_days;
        dInp.addEventListener("input", function () { gi.shadow_days = dInp.value; });
        dWrap.appendChild(dInp);
        row.appendChild(dWrap);
        const tWrap = el("label", "qt-field", "Сделок Shadow (факт)");
        const tInp = el("input");
        tInp.type = "number";
        tInp.min = "0";
        tInp.value = gi.shadow_trades;
        tInp.addEventListener("input", function () { gi.shadow_trades = tInp.value; });
        tWrap.appendChild(tInp);
        row.appendChild(tWrap);
        extraBox.appendChild(row);
        const cbLbl = el("label");
        const cb = el("input");
        cb.type = "checkbox";
        cb.checked = !!gi.consistent;
        cb.addEventListener("change", function () { gi.consistent = cb.checked; });
        cbLbl.appendChild(cb);
        cbLbl.appendChild(document.createTextNode(" Согласованность Shadow с бэктестом проверена на тех же датах (подтверждаю как оператор)"));
        extraBox.appendChild(cbLbl);
        card.appendChild(extraBox);
      }

      const rWrap = el("label", "qt-field", "Гипотеза / обоснование перехода");
      const rInp = el("textarea");
      const defaultReason = item.hypothesis_short_ru || item.progress_note_ru || ("Заявка перехода " + item.stage + " → " + tgt);
      const draftKey = cid + ":reason:" + tgt;
      rInp.value = qt.stageDraft[draftKey] !== undefined ? qt.stageDraft[draftKey] : defaultReason;
      rInp.addEventListener("input", function () { qt.stageDraft[draftKey] = rInp.value; });
      rWrap.appendChild(rInp);
      card.appendChild(rWrap);

      const b = el("button", "btn", "Создать заявку на переход →");
      b.type = "button";
      b.addEventListener("click", function () {
        const sm = Object.assign({}, item.stage_metrics || {});
        if (tgt === "CANARY" || item.stage === "SHADOW") {
          const gi = qt.gateInputs[cid] || {};
          sm.shadow_days = gi.shadow_days === "" ? null : Number(gi.shadow_days);
          sm.shadow_trades = gi.shadow_trades === "" ? null : Number(gi.shadow_trades);
          sm.shadow_vs_backtest_consistent = !!gi.consistent;
          sm.planned_size_mult = 0.25;
          sm.version_tagged = true;
        }
        const ctx = { stage_metrics: sm, stage_metrics_note_ru: "Метрики критериев переданы на момент заявки; сервер вычислил context.stage_gate сам." };
        if (item.card_kind === "candidate") ctx.candidate_id = item.candidate_id;
        if (item.strategy_id) ctx.strategy_label_ru = item.name_ru;
        submitProposalBody({
          kind: "stage_change",
          target_strategy_id: item.target_strategy_id || item.strategy_id,
          title: "Переход стадии: " + (item.name_ru || item.strategy_id).slice(0, 80) + " → " + (STAGE_LABELS_RU[tgt] || tgt),
          diff: { to_stage: tgt },
          rationale: rInp.value || defaultReason,
          risk_note: "Переход стадии без выполнения критериев заблокирован сервером при одобрении. Перевод в активную торговлю этим журналом не выполняется автоматически.",
          ttl_hours: 18,
          base_version_id: item.base_version_id || item.version_id || "sandbox-trio-v1",
          context: ctx
        }, b);
      });
      card.appendChild(b);
    } else {
      card.appendChild(el("p", "qt-kpi-sub", "Стадия конечная (RETIREMENT) — переходы назад без новой механической идеи запрещены."));
    }
    return card;
  }

  function buildGateChecklist(gate, compact) {
    const box = el("div", "qt-sub-panel");
    const head = el("div", "qt-card-head");
    head.appendChild(el("span", "qt-kpi-sub", "Критерии к стадии «" + (gate.target_stage_label_ru || gate.target_stage) + "» (" + (gate.combination_ru || "") + ")"));
    head.appendChild(pill(gate.all_passed ? "Критерии выполнены" : "Есть красные критерии", gate.all_passed ? "ok" : "danger"));
    box.appendChild(head);
    const t = makeTable([{ label: "Критерий" }, { label: "Факт" }, { label: "Требуется" }, { label: "Итог" }], compact ? {} : {});
    (gate.checks || []).forEach(function (c) {
      const tr = el("tr");
      tr.appendChild(tdText(c.label_ru, null, c.code));
      tr.appendChild(tdText(c.actual === null || c.actual === undefined ? "—" : String(c.actual), "qt-num"));
      tr.appendChild(tdText(c.required_ru));
      tr.appendChild(tdText(c.passed ? "Да ✓" : "Нет ✕", c.passed ? "qt-gate-pass" : "qt-gate-fail"));
      t.tbody.appendChild(tr);
    });
    box.appendChild(t.wrap);
    return box;
  }

  function buildCandidateForm() {
    const d = qt.candidateFormDraft || (qt.candidateFormDraft = {});
    const card = el("div", "qt-card");
    card.appendChild(el("div", "qt-card-title", "Регистрация новой механической идеи (стадия Идея, без единого ордера)"));
    card.appendChild(el("p", "qt-kpi-sub", "Требования §3 промпта v3: точный механический инструментарий, правила с числовыми параметрами, причина альфы. Умозрительные фразы («по ситуации», «на глаз») отклоняются сервером. Проверяется «Кладбище гипотез» и лимит ≤3 активных новых идей."));
    const grid = el("div", "qt-form-grid");
    [["candidate_id", "candidate_id (ASCII, уникальный)", "cand_sfp_5m_v1"], ["name_ru", "Название идеи (рус.)", "Ложный пробой / сбор ликвидности (SFP)"], ["strategy_id", "strategy_id (ASCII, уникальный для триалов)", "cand_sfp_5m_v1"]].forEach(function (row) {
      const w = el("label", "qt-field", row[1]);
      const inp = el("input");
      inp.value = d[row[0]] || "";
      inp.placeholder = row[2];
      inp.addEventListener("input", function () { d[row[0]] = inp.value; });
      w.appendChild(inp);
      grid.appendChild(w);
    });
    SPEC_FIELDS_UI.forEach(function (f) {
      const w = el("label", "qt-field", f[1]);
      const inp = el("textarea");
      inp.value = d[f[0]] || "";
      inp.placeholder = f[2];
      inp.addEventListener("input", function () { d[f[0]] = inp.value; });
      w.appendChild(inp);
      grid.appendChild(w);
    });
    const evW = el("label", "qt-field", "Новые аргументы для перепроверки (только если совпадает с Кладбищем — ≥20 символов)");
    const evInp = el("textarea");
    evInp.value = d.new_evidence || "";
    evInp.addEventListener("input", function () { d.new_evidence = evInp.value; });
    evW.appendChild(evInp);
    grid.appendChild(evW);
    card.appendChild(grid);

    const msg = el("div");
    msg.id = "qt-cand-form-msg";
    card.appendChild(msg);
    const btn = el("button", "btn btn-primary", "Зарегистрировать идею в конвейере");
    btn.type = "button";
    btn.addEventListener("click", async function () {
      clearNode(msg);
      const spec = {};
      SPEC_FIELDS_UI.forEach(function (f) { spec[f[0]] = (d[f[0]] || "").trim(); });
      const payload = {
        candidate_id: (d.candidate_id || "").trim(),
        name_ru: (d.name_ru || "").trim(),
        strategy_id: (d.strategy_id || "").trim(),
        spec: spec,
        new_evidence: (d.new_evidence || "").trim()
      };
      btn.disabled = true;
      msg.appendChild(infoBanner("Отправка на сервер — проверка механичности спецификации, кладбища и лимита идей…", "info"));
      try {
        const res = await requestJson("POST", "/internal/v1/quant-governance/candidates", {}, payload);
        if (!res || res.ok !== true || res.server_confirmed !== true) throw { message: "Сервер не подтвердил запись кандидата" };
        clearNode(msg);
        msg.appendChild(infoBanner("Идея зарегистрирована на сервере (стадия Идея, ID " + (res.candidate && res.candidate.candidate_id) + "). Добавлена в канбан.", "ok"));
        qt.candidateFormDraft = {};
        qt.candidateFormOpen = false;
        qt.pipelineData = null;
        await loadPipeline(true);
        qt.activeSub = "pipeline";
        renderSubTabBar();
        renderScreen();
        showGlobalAlert("Кандидат зарегистрирован и добавлен на канбан в колонку «Идея».", "ok");
      } catch (err) {
        clearNode(msg);
        msg.appendChild(infoBanner("Сервер отклонил идею: " + (err && err.message ? err.message : String(err)) + (err && err.code ? " [" + err.code + "]" : ""), "danger"));
      } finally {
        btn.disabled = false;
      }
    });
    card.appendChild(btn);
    return card;
  }

  function renderCemeteryTab(host, p) {
    const card = el("div", "qt-card");
    card.appendChild(el("div", "qt-card-title", "Кладбище гипотез и стадия Retirement"));
    card.appendChild(el("p", "qt-kpi-sub", p.cemetery_rules_ru || ""));
    const sw = el("label", "qt-field", "Поиск по названию, причине, тегу или fingerprint");
    const sinp = el("input");
    sinp.type = "search";
    sinp.value = qt.cemeteryQuery;
    sinp.placeholder = "например: OOS, комиссии, корреляция…";
    sw.appendChild(sinp);
    card.appendChild(sw);
    const listHost = el("div");
    listHost.id = "qt-cemetery-list";
    card.appendChild(listHost);

    function drawList() {
      clearNode(listHost);
      const q = qt.cemeteryQuery.trim().toLowerCase();
      const all = (p.cemetery || []).filter(function (c) {
        if (!q) return true;
        return (String(c.name_ru) + " " + String(c.reason_ru) + " " + (c.tags || []).join(" ") + " " + (c.spec_fingerprint || "")).toLowerCase().indexOf(q) >= 0;
      });
      if (!all.length) {
        listHost.appendChild(el("p", "empty-state", (p.cemetery || []).length ? "По запросу ничего не найдено в кладбище." : "Кладбище гипотез пока пусто: в журнал ещё не выводилась ни одна стратегия через Retirement. Это честное пустое состояние — карточки сюда попадают только через одобренный оператором переход в RETIREMENT."));
        return;
      }
      all.forEach(function (c) {
        const item = el("div", "qt-sub-panel");
        item.appendChild(el("div", "qt-card-title", c.name_ru + " (выведена " + String(c.retired_at || "").slice(0, 10) + ")"));
        item.appendChild(el("p", "qt-kpi-sub", "Причина: " + (c.reason_ru || "—")));
        (c.tags || []).forEach(function (tg) { item.appendChild(el("span", "qt-chip", String(tg))); });
        (c.failed_gate_labels || []).forEach(function (tg) { item.appendChild(el("span", "qt-chip", "критерий: " + String(tg))); });
        item.appendChild(el("p", "qt-mono", "fingerprint: " + (c.spec_fingerprint || "—")));
        const spec = c.spec || {};
        if (spec.entry_rule) item.appendChild(el("p", "qt-kpi-sub", "Вход: " + spec.entry_rule + " · Стоп: " + (spec.stop_rule || "—")));
        listHost.appendChild(item);
      });
    }
    sinp.addEventListener("input", function () { qt.cemeteryQuery = sinp.value; drawList(); });
    drawList();
    host.appendChild(card);
  }

  function renderLabTrials(host, p) {
    const lt = p.lab_trials || {};
    host.appendChild(infoBanner(lt.history_depth_note_ru || "", "warn"));
    host.appendChild(el("p", "qt-kpi-sub", lt.n_trials_dsr_note_ru || ""));

    const ntCard = el("div", "qt-card");
    ntCard.appendChild(el("div", "qt-card-head"));
    ntCard.lastChild.appendChild(el("span", "qt-card-title", "Журнал испытаний experiment_trials (реестр N_trials для DSR)"));
    ntCard.lastChild.appendChild(pill("N_trials всего = " + String(lt.n_trials_total || 0), "info", lt.source_note_ru));
    ntCard.appendChild(el("p", "qt-kpi-sub", lt.source_note_ru || ""));
    const fs = lt.family_summary || [];
    const ft = makeTable([{ label: "Семейство испытаний experiment_family" }, { label: "N_trials (все запуски)" }, { label: "COMPLETED" }]);
    if (!fs.length) emptyRow(ft.tbody, 3, "В experiment_trials пока 0 строк — ни один бэктест ещё не зарегистрирован. N_trials = 0 честно, DSR без перебора не выдумывает поправку.");
    fs.forEach(function (f) {
      const tr = el("tr");
      tr.appendChild(tdText(f.experiment_family, "qt-mono"));
      tr.appendChild(tdText(f.n_trials, "qt-num"));
      tr.appendChild(tdText(f.n_completed, "qt-num"));
      ft.tbody.appendChild(tr);
    });
    ntCard.appendChild(ft.wrap);

    ntCard.appendChild(el("div", "subsection-title", "Команды реальных прогонов бэктестов (запускаются в контейнере, пишут в experiment_trials)"));
    (lt.run_command_examples || []).forEach(function (cmd) {
      ntCard.appendChild(el("div", "qt-code-block", cmd));
    });
    host.appendChild(ntCard);

    // Backtest summaries from runner audit events
    const bsCard = el("div", "qt-card");
    bsCard.appendChild(el("div", "qt-card-title", "Сводки прогонов Champion vs S0 из журнала бэктест-раннера (quant_backtest_summary)"));
    const bsList = lt.backtest_summaries || [];
    if (!bsList.length) {
      bsCard.appendChild(el("p", "empty-state", "Записей quant_backtest_summary пока нет. Запустите команду выше (например с --source db для текущих баров или --source iss-1m --iss-months 6 для полноценной 6-месячной истории) — результат появится здесь и в счётчике N_trials."));
    }
    bsList.forEach(function (b) {
      const sub = el("div", "qt-sub-panel");
      const s = b.summary || {};
      sub.appendChild(el("div", "qt-card-title", (s.strategy_id || "—") + " · " + String(b.occurred_at || "").slice(0, 16) + " · история " + (s.dataset ? s.dataset.history_months : "—") + " мес."));
      sub.appendChild(renderCcSummaryTables(s));
      bsCard.appendChild(sub);
    });
    host.appendChild(bsCard);

    // Trials rows table
    const rtCard = el("div", "qt-card");
    rtCard.appendChild(el("div", "qt-card-title", "Все последние строки experiment_trials (до 200)"));
    const rt = makeTable([
      { label: "Начало / конец" }, { label: "Семейство / стратегия" }, { label: "Split" }, { label: "Хеш параметров" },
      { label: "Статус" }, { label: "N циклов" }, { label: "PF" }, { label: "Exp R" }, { label: "Sharpe" }, { label: "MaxDD %" }, { label: "В N_trials" }
    ], { scrollY: true });
    const rows = lt.recent_trials || [];
    if (!rows.length) emptyRow(rt.tbody, 11, "Строк пока нет — таблица заполнится реальными испытаниями после первых зарегистрированных запусков.");
    rows.forEach(function (r) {
      const ms = r.metrics_summary || {};
      const tr = el("tr");
      tr.appendChild(tdText(String(r.started_at || "").slice(0, 16) + " → " + (r.finished_at ? String(r.finished_at).slice(0, 16) : "…"), "qt-mono"));
      tr.appendChild(tdText((r.experiment_family || "") + " / " + (r.strategy_id || "")));
      tr.appendChild(tdText(r.split, "qt-mono"));
      tr.appendChild(tdText(String(r.params_sha256 || "").slice(0, 10), "qt-mono", JSON.stringify(r.params || {}).slice(0, 400)));
      tr.appendChild(tdText(r.status, r.status === "COMPLETED" ? "qt-pos-text" : r.status === "FAILED" ? "qt-neg-text" : null, r.failure_reason || ""));
      tr.appendChild(tdText(isNil(ms.closed_cycles) ? "—" : ms.closed_cycles, "qt-num"));
      tr.appendChild(tdText(isNil(ms.pf_net) ? "—" : ms.pf_net, "qt-num"));
      tr.appendChild(tdText(isNil(ms.expectancy_r) ? "—" : ms.expectancy_r, "qt-num"));
      tr.appendChild(tdText(isNil(ms.sharpe_periodic) ? "—" : Number(ms.sharpe_periodic).toFixed(2), "qt-num"));
      tr.appendChild(tdText(isNil(ms.max_drawdown_pct) ? "—" : String(ms.max_drawdown_pct).slice(0, 6), "qt-num"));
      tr.appendChild(tdText(r.counts_in_n_trials ? "Да (все)" : "—"));
      rt.tbody.appendChild(tr);
    });
    rtCard.appendChild(rt.wrap);
    host.appendChild(rtCard);
  }

  function renderCcSummaryTables(cc) {
    const box = el("div");
    const fam = cc.family || "";
    box.appendChild(el("p", "qt-kpi-sub", "Семейство " + fam + " · dataset " + String(cc.dataset_hash || "").slice(0, 12) + "… · N_trials семейства на момент прогона: " + (cc.n_trials_family !== undefined ? cc.n_trials_family : "—") + " · эмбарго " + (cc.dataset ? cc.dataset.embargo_seconds : "—") + " с"));
    const t = makeTable([
      { label: "Модель / окно" }, { label: "N циклов" }, { label: "PF" }, { label: "Exp R" }, { label: "Exp ₽" }, { label: "MaxDD %" }, { label: "Sharpe дн." }, { label: "PSR" }, { label: "DSR" }
    ]);
    function addRow(label, m) {
      const tr = el("tr");
      m = m || {};
      tr.appendChild(tdText(label));
      tr.appendChild(tdText(isNil(m.closed_cycles) ? "—" : m.closed_cycles, "qt-num"));
      tr.appendChild(tdText(m.pf_infinite ? "∞ (0 убытков)" : (isNil(m.pf_net) ? "—" : String(m.pf_net).slice(0, 6)), "qt-num"));
      tr.appendChild(tdText(isNil(m.expectancy_r) ? "—" : fmtR(m.expectancy_r), "qt-num"));
      tr.appendChild(tdText(isNil(m.expectancy_rub) ? "—" : fmtRub(m.expectancy_rub, true), "qt-num"));
      tr.appendChild(tdText(isNil(m.max_drawdown_pct) ? "—" : String(m.max_drawdown_pct).slice(0, 6) + "%", "qt-num"));
      tr.appendChild(tdText(isNil(m.sharpe_periodic) ? "—" : Number(m.sharpe_periodic).toFixed(3), "qt-num"));
      tr.appendChild(tdText(isNil(m.psr) ? "—" : Number(m.psr).toFixed(3), "qt-num"));
      tr.appendChild(tdText(isNil(m.dsr) ? "—" : Number(m.dsr).toFixed(3), "qt-num"));
      t.tbody.appendChild(tr);
    }
    if (cc.champion_s0) {
      addRow("Champion S0 · IS", cc.champion_s0.is);
      addRow("Champion S0 · OOS", cc.champion_s0.oos);
    }
    if (cc.challenger) {
      addRow("Challenger · IS", cc.challenger.is);
      addRow("Challenger · OOS", cc.challenger.oos);
    }
    box.appendChild(t.wrap);

    const qgC = cc.challenger && cc.challenger.quant_gate;
    if (qgC) {
      box.appendChild(el("div"));
      box.appendChild(pill("Quant Gate Challenger: " + (qgC.verdict === "ADMITTED" ? "ADMITTED (допущен)" : "REJECTED") + (qgC.rule_codes && qgC.rule_codes.length ? " — " + qgC.rule_codes.join(", ") : ""), qgC.verdict === "ADMITTED" ? "warn" : "neutral", "Пороги Quant Gate: " + JSON.stringify(qgC.thresholds || {})));
    }
    if (cc.plateau) {
      const ok = cc.plateau.param_plateau_ok;
      box.appendChild(el("div"));
      box.appendChild(pill("Плато параметров: " + (ok === true ? "подтверждено" : ok === false ? "НЕ подтверждено" : "не проверено"), ok === true ? "ok" : ok === false ? "danger" : "neutral", cc.plateau.plateau_rule_ru || ""));
    }
    // Overfit flags (explicit)
    const flags = [];
    const oosN = cc.challenger && cc.challenger.oos ? Number(cc.challenger.oos.closed_cycles || 0) : 0;
    if (oosN < 50) flags.push("мало сделок OOS (<50 — шум)");
    if (cc.dataset && Number(cc.dataset.history_months || 0) < 6) flags.push("история < 6 мес. — критерий полной истории не выполнен");
    const dsrV = cc.challenger && cc.challenger.oos ? cc.challenger.oos.dsr : null;
    if (dsrV !== null && dsrV !== undefined && Number(dsrV) < 0.95) flags.push("DSR < 0.95 (поправка на множественные проверки не пройдена)");
    if (flags.length) box.appendChild(el("p", "qt-kpi-sub qt-neg-text", "Флаги переобучения / риска выборки: " + flags.join("; ")));
    return box;
  }

  function renderMultiplierCalculator(host) {
    const card = el("div", "qt-card");
    card.appendChild(el("div", "qt-card-title", "Модельный калькулятор множителей v3 (среднее геометрическое + жёсткие вето отдельно)"));
    card.appendChild(el("p", "qt-kpi-sub", "Исправленная архитектура из промпта v3 §1: старое произведение шести множителей 0.9 давало 0.53, а шести 1.1 — 1.77 (неконтролируемый разброс). Среднее геометрическое Score = (M₁·M₂·…·M_N)^(1/N) сохраняет масштаб в [0.5..1.5]. Калькулятор чисто модельный — торговлю не меняет."));

    const presets = [
      ["6 × 0.9", { M_regime: "0.9", M_htf: "0.9", M_vol: "0.9", M_volume: "0.9", M_session: "0.9", M_extra: "0.9" }],
      ["6 × 1.1", { M_regime: "1.1", M_htf: "1.1", M_vol: "1.1", M_volume: "1.1", M_session: "1.1", M_extra: "1.1" }],
      ["Все 1.0", { M_regime: "1.0", M_htf: "1.0", M_vol: "1.0", M_volume: "1.0", M_session: "1.0", M_extra: "1.0" }],
      ["Смешанный 0.5/1.5", { M_regime: "0.5", M_htf: "1.5", M_vol: "1.0", M_volume: "1.0", M_session: "1.0", M_extra: "1.0" }]
    ];
    const pb = el("div", "qt-subtabs");
    presets.forEach(function (pr) {
      const b = el("button", "btn", pr[0]);
      b.type = "button";
      b.addEventListener("click", function () { qt.calcMults = Object.assign({}, pr[1]); renderScreen(); });
      pb.appendChild(b);
    });
    card.appendChild(pb);

    const grid = el("div", "qt-form-grid");
    Object.keys(qt.calcMults).forEach(function (key) {
      const w = el("label", "qt-field", key + " (в диапазоне 0.5 … 1.5)");
      const inp = el("input");
      inp.type = "number";
      inp.min = "0.5";
      inp.max = "1.5";
      inp.step = "0.01";
      inp.value = qt.calcMults[key];
      inp.addEventListener("change", function () {
        qt.calcMults[key] = inp.value;
        renderScreen();
      });
      w.appendChild(inp);
      grid.appendChild(w);
    });
    card.appendChild(grid);

    const cbV = el("label", "checkbox-label");
    const c1 = el("input");
    c1.type = "checkbox";
    c1.checked = qt.calcVeto;
    c1.addEventListener("change", function () { qt.calcVeto = c1.checked; renderScreen(); });
    cbV.appendChild(c1);
    cbV.appendChild(document.createTextNode(" Жёсткое вето (M_regime=0 / ADX вне лимита S3 / новостное окно / лимит риска / спред / конфликт направлений)"));
    card.appendChild(cbV);
    card.appendChild(el("div"));
    const cbS = el("label", "checkbox-label");
    const c2 = el("input");
    c2.type = "checkbox";
    c2.checked = qt.calcShadow;
    c2.addEventListener("change", function () { qt.calcShadow = c2.checked; renderScreen(); });
    cbS.appendChild(c2);
    cbS.appendChild(document.createTextNode(" Тестовый режим Shadow (при Score < 1.00 разрешён SizeMult = 0.25 для сбора статистики)"));
    card.appendChild(cbS);

    // Pure math calculation
    const vals = [];
    let outOfRange = false;
    Object.keys(qt.calcMults).forEach(function (k) {
      const v = Number(qt.calcMults[k]);
      if (!Number.isFinite(v) || v < 0.5 || v > 1.5) outOfRange = true;
      else vals.push(v);
    });
    const resBox = el("div", "qt-sub-panel");
    if (outOfRange) {
      resBox.appendChild(infoBanner("Мягкие множители должны лежать строго в [0.5 … 1.5] — значения вне диапазона отклоняются контрактом v3.", "danger"));
    } else {
      const prod = vals.reduce(function (a, b) { return a * b; }, 1);
      const score = vals.length ? Math.pow(prod, 1 / vals.length) : 1.0;
      let sizeMult = 0;
      let interp = "";
      if (qt.calcVeto) {
        interp = "Жёсткое вето активно → Score = 0, сделка запрещена (SizeMult = 0) независимо от мягких множителей.";
        sizeMult = 0;
      } else if (score >= 1.10 - 1e-12) {
        sizeMult = 1.0;
        interp = "Score ≥ 1.10 → SizeMult = 1.0 (полный расчётный риск ядра, в ядре сейчас 0.75% риск-бюджет на сделку).";
      } else if (score >= 1.00 - 1e-12) {
        sizeMult = 0.5;
        interp = "1.00 ≤ Score < 1.10 → SizeMult = 0.5 (половинный риск).";
      } else if (qt.calcShadow) {
        sizeMult = 0.25;
        interp = "Score < 1.00 в Shadow-режиме → SizeMult = 0.25 (тестовый сбор статистики).";
      } else {
        sizeMult = 0;
        interp = "Score < 1.00 → вход пропускается (SizeMult = 0).";
      }
      resBox.appendChild(kvGrid([
        ["Активных мягких множителей N", vals.length],
        ["Score (среднее геометрическое)", qt.calcVeto ? "0.0000 (вето)" : score.toFixed(4)],
        ["SizeMult", sizeMult.toFixed(2)],
        ["Старое произведение Π M_i", prod.toFixed(4) + " (для 6×0.9 = 0.531; 6×1.1 = 1.772 — почему от него отказались)"]
      ]));
      resBox.appendChild(infoBanner(interp, qt.calcVeto || sizeMult === 0 ? "warn" : "info"));
    }
    card.appendChild(resBox);
    host.appendChild(card);
  }

  // -------------------------------------------------------------------------
  // Screen 6: Approvals and change journal (Human-in-the-loop)
  // -------------------------------------------------------------------------

  const KIND_RU = {
    param_change: "Изменение параметров",
    multiplier_change: "Изменение множителей",
    weight_change: "Смена весов W_i",
    stage_change: "Перевод стадии",
    risk_limit_change: "ИЗМЕНЕНИЕ РИСК-ЛИМИТА"
  };

  function renderApprovalsScreen(host) {
    const p = qt.pipelineData;
    if (!p || !p.approvals) {
      host.appendChild(el("p", "empty-state", currentToken() ? "Загрузка журнала заявок и аудита…" : "Ожидание токена X-API-Key."));
      return;
    }
    const ap = p.approvals;
    host.appendChild(infoBanner(ap.ttl_guardrail_ru || "", "warn"));
    const det = el("details", "sub-panel");
    det.appendChild(el("summary", null, "Все защитные правила Human-in-the-Loop (почему кнопки ведут себя строго)"));
    (ap.guardrails_list_ru || []).forEach(function (g) { det.appendChild(el("p", "qt-kpi-sub", "• " + g)); });
    host.appendChild(det);

    const manualBtn = el("button", "btn", "Создать заявку вручную (форма оператора)");
    manualBtn.type = "button";
    manualBtn.addEventListener("click", function () {
      qt.manualPropOpen = !qt.manualPropOpen;
      renderScreen();
    });
    host.appendChild(manualBtn);
    if (qt.manualPropOpen) host.appendChild(buildManualProposalForm());

    const groups = [
      { title: "Inbox: ожидают решения (с живым TTL)", list: ap.pending || [], cls: "warn" },
      { title: "Просроченные заявки — только пересчёт (одобрение невозможно)", list: ap.expired || [], cls: "danger" },
      { title: "Журнал решений и применённых изменений (история)", list: ap.history || [], cls: "neutral" }
    ];
    groups.forEach(function (g) {
      const sec = el("section", "qt-card");
      sec.appendChild(el("div", "qt-card-head"));
      sec.lastChild.appendChild(el("span", "qt-card-title", g.title));
      sec.lastChild.appendChild(pill(String(g.list.length), g.list.length ? g.cls : "neutral"));
      if (!g.list.length) {
        sec.appendChild(el("p", "qt-kpi-sub", g.cls === "neutral" ? "Решённых заявок пока нет." : "В этой группе сейчас пусто."));
      }
      const wrap = el("div");
      if (g.cls === "neutral" && g.list.length > 4) wrap.className = "qt-scroll-y";
      g.list.forEach(function (pr) { wrap.appendChild(renderProposalCard(pr)); });
      sec.appendChild(wrap);
      host.appendChild(sec);
    });

    // Chronological decisions audit feed
    const aud = el("div", "qt-card");
    aud.appendChild(el("div", "qt-card-title", "Хронологический аудит решений (кто / когда / что / хеш конфига / комментарий)"));
    const allPr = (ap.pending || []).concat(ap.expired || [], ap.history || []);
    const feed = [];
    allPr.forEach(function (pr) {
      (pr.decisions || []).forEach(function (d) {
        feed.push({ pr: pr, d: d });
      });
    });
    feed.sort(function (a, b) { return String(b.d.decided_at || "").localeCompare(String(a.d.decided_at || "")); });
    const ft = makeTable([{ label: "Когда (МСК)" }, { label: "Кто решил" }, { label: "Заявка" }, { label: "Решение" }, { label: "Комментарий (передан агенту)" }, { label: "Хеш конфига" }], { scrollY: true });
    if (!feed.length) emptyRow(ft.tbody, 6, "Решений по заявкам в журнале пока нет — лента заполнится после первого решения человека через кнопки ниже (с записью в append-only audit_log).");
    feed.slice(0, 100).forEach(function (row) {
      const tr = el("tr");
      tr.appendChild(tdText(fmtTimeMsk(row.d.decided_at), "qt-mono"));
      tr.appendChild(tdText(row.d.decided_by || "—", "qt-mono"));
      tr.appendChild(tdText(row.pr.title || row.pr.proposal_id.slice(0, 8)));
      tr.appendChild(tdText(row.d.label_ru || row.d.decision));
      tr.appendChild(tdText(row.d.comment || "—"));
      tr.appendChild(tdText(String(row.pr.config_sha256 || "").slice(0, 14) + "…", "qt-mono", row.pr.config_sha256));
      ft.tbody.appendChild(tr);
    });
    aud.appendChild(ft.wrap);
    host.appendChild(aud);

    // Change effectiveness
    const ce = p.change_effectiveness || {};
    const cec = el("div", "qt-card");
    cec.appendChild(el("div", "qt-card-title", "Реестр «Правки, которые реально сработали» (20 / 50 / 100 сделок после внедрения)"));
    cec.appendChild(infoBanner(ce.summary_ru || "", "info"));
    cec.appendChild(el("p", "qt-kpi-sub", ce.milestone_rule_ru || ""));
    const ceItems = ce.items || [];
    ceItems.forEach(function (it) {
      const sub = el("div", "qt-sub-panel");
      sub.appendChild(el("div", "qt-card-title", it.title + " · Version ID " + it.deployed_version_id));
      sub.appendChild(el("p", "qt-kpi-sub", "Внедрено (" + (it.deployment_mode || "") + "): " + fmtTimeMsk(it.deployed_at) + " · config SHA-256 " + String(it.config_sha256 || "").slice(0, 14) + "…"));
      sub.appendChild(maturityBadge(it.sample_maturity));
      sub.appendChild(kvGrid([
        ["Факт после внедрения: N циклов / Exp R / PF", (it.post_metrics || {}).closed_cycles + " / " + fmtR((it.post_metrics || {}).expectancy_r) + " / " + pfPlainText(it.post_metrics || {})],
        ["Контроль до внедрения (до deployed_at)", (it.pre_control_metrics_summary || {}).closed_cycles + " циклов, Exp R " + fmtR((it.pre_control_metrics_summary || {}).expectancy_r)],
        ["Δ Expectancy R (после − до)", isNil(it.delta_expectancy_r_vs_pre) ? "—" : fmtR(it.delta_expectancy_r_vs_pre)]
      ]));
      (it.milestones || []).forEach(function (m) {
        sub.appendChild(el("p", "qt-kpi-sub", "Порог " + m.milestone_cycles + ": " + m.progress_label + " — " + m.verdict_ru));
      });
      cec.appendChild(sub);
    });
    host.appendChild(cec);
    updateTtlCountdownsLocal();
  }

  function renderProposalCard(p) {
    const card = el("div", "qt-proposal-card qt-proposal-risk-" + (p.kind || ""));
    card.setAttribute("data-proposal-id", p.proposal_id);
    card.setAttribute("data-status", p.status);
    const head = el("div", "qt-card-head");
    head.appendChild(el("span", "qt-card-title", p.title || p.kind));
    head.appendChild(badge(KIND_RU[p.kind] || p.kind, p.kind === "risk_limit_change" ? "badge-danger" : p.kind === "weight_change" ? "badge-warn" : "badge-neutral"));
    card.appendChild(head);

    const stLine = el("div");
    const stTone = p.status === "PENDING" ? "warn" : p.status === "EXPIRED" ? "danger" : p.is_deployed ? "ok" : p.status === "APPROVED_SANDBOX" ? "info" : p.status === "SENT_TO_SHADOW" ? "info" : "neutral";
    stLine.appendChild(pill(p.status_label_ru || p.status, stTone));
    if (p.is_deployed) stLine.appendChild(el("span", "qt-chip", "Внедрение подтверждено в журнале (отдельное событие)"));
    card.appendChild(stLine);

    card.appendChild(kvGrid([
      ["Предлагаемый Version ID", p.proposed_version_id || "—"],
      ["Базовый Version ID", p.base_version_id || "—"],
      ["Стратегия / цель", p.target_strategy_id || "—"],
      ["Источник заявки", p.source || "—"],
      ["Создана (МСК)", fmtTimeMsk(p.created_at)],
      ["Срок действия до (МСК)", fmtTimeMsk(p.expires_at)],
      ["TTL заявки", String(p.ttl_hours || "—") + " ч (допустимо 12–24 ч)"],
      ["Хеш конфига (config_sha256)", String(p.config_sha256 || "").slice(0, 18) + "…"]
    ]));

    const ttlRow = el("div", "qt-bar-row");
    if (p.status === "PENDING") {
      const ttlNode = el("span", "qt-mono", "TTL: —");
      ttlNode.setAttribute("data-ttl-expires", p.expires_at || "");
      ttlNode.setAttribute("data-ttl-pid", p.proposal_id);
      ttlRow.appendChild(ttlNode);
      const expMsg = el("span", "qt-kpi-sub");
      expMsg.setAttribute("data-ttl-exp-message", "1");
      ttlRow.appendChild(expMsg);
    } else {
      ttlRow.appendChild(el("span", "qt-kpi-sub", "Заявка закрыта решением («" + (p.status_label_ru || p.status) + "») — таймер срока не применяется."));
    }
    card.appendChild(ttlRow);

    if (p.metrics_stale) {
      card.appendChild(infoBanner("Эта заявка создана через «Попросить пересчёт» и помечена metrics_stale=true: сервер заблокирует одобрение, пока агент/скрипт не пришлёт свежие метрики бэктеста на актуальных данных. Запросите пересчёт у агента или запустите бэктест-раннер.", "warn"));
    }

    // Diff table
    card.appendChild(el("div", "subsection-title", "Diff изменения: параметр | было | станет | Δ"));
    card.appendChild(buildProposalDiffTable(p));

    card.appendChild(kvGrid([
      ["Гипотеза / почему предлагает", p.rationale || "—"],
      ["Чем рискуем (риск ошибки гипотезы)", p.risk_note || "— (описание риска не заполнено агентом — повод перепроверить)"]
    ]));

    const ctx = p.context || {};
    if (ctx.champion_challenger) {
      card.appendChild(el("div", "subsection-title", "Сводка проверки: Champion vs Challenger (IS / OOS на одних данных и издержках)"));
      card.appendChild(renderCcSummaryTables(ctx.champion_challenger));
    }
    if (ctx.stage_gate) {
      card.appendChild(buildGateChecklist(ctx.stage_gate, false));
      if (p.context.stage_metrics) {
        card.appendChild(el("p", "qt-kpi-sub", "Снимок входных метрик гейта на момент создания заявки сохранён в журнале (context.stage_metrics)."));
      }
    }
    if (p.kind === "risk_limit_change") {
      card.appendChild(infoBanner("Особо строгий тип заявки: изменение риск-лимита. Даже непросроченную заявку НЕЛЬЗЯ одобрить кнопкой дашборда (сервер ответит RISK_LIMIT_REQUIRES_ADR_PROCEDURE). Изменение лимитов выполняется вручную в config/risk_limits.yaml через assert_config_change_permitted с HumanAdrApproval (ADR-XXXX) и увеличением version. Здесь доступны только отклонение или запрос пересчёта.", "danger"));
    }

    const stageGateRed = !!(ctx.stage_gate && ctx.stage_gate.all_passed !== true);

    // Action buttons / status explanation
    const actBox = el("div", "qt-sub-panel");
    const msgNode = el("div");
    msgNode.setAttribute("data-card-msg", "1");
    actBox.appendChild(msgNode);

    const decList = p.decisions || [];
    if (decList.length) {
      actBox.appendChild(el("div", "subsection-title", "Принятые решения по этой заявке (подтверждены сервером)"));
      decList.forEach(function (d) {
        actBox.appendChild(el("p", "qt-kpi-sub", "• " + fmtTimeMsk(d.decided_at) + " · " + (d.decided_by || "—") + " · " + (d.label_ru || d.decision) + (d.comment ? " — «" + d.comment + "»" : "")));
      });
    }

    if (p.status === "PENDING" || p.status === "EXPIRED") {
      const cWrap = el("label", "qt-field", "Комментарий решения (ОБЯЗАТЕЛЕН для «Отклонить»; уходит агенту и в audit_log)");
      const cInp = el("textarea");
      cInp.id = "qt-dec-comment-" + p.proposal_id;
      cInp.value = qt.decisionComment[p.proposal_id] || "";
      cInp.placeholder = "Причина решения, условия пересмотра, причина отказа…";
      cInp.addEventListener("input", function () { qt.decisionComment[p.proposal_id] = cInp.value; });
      cWrap.appendChild(cInp);
      actBox.appendChild(cWrap);

      const btns = el("div", "qt-subtabs");
      function mkDecBtn(label, action, canDo, isApproveGuard, cls) {
        const b = el("button", "btn " + (cls || ""), label);
        b.type = "button";
        b.setAttribute("data-dec-btn", action);
        if (isApproveGuard) b.setAttribute("data-ttl-guard", "approve");
        b.disabled = !canDo;
        if (!canDo) {
          b.title = p.status === "EXPIRED" || p.is_expired
            ? "Заявка просрочена (TTL истёк): одним кликом применить нельзя — доступен только «Попросить пересчёт»."
            : p.metrics_stale ? "Метрики устарели после запроса пересчёта — одобрение заблокировано до свежего пересчёта."
            : p.kind === "risk_limit_change" ? "Риск-лимиты не применяются кнопкой дашборда (требуется ADR процедура в YAML)."
            : stageGateRed ? "Критерии перехода стадии красные — сервер не пропустит одобрение."
            : "Недоступно для текущего статуса заявки.";
        }
        if (canDo && stageGateRed && action !== "reject" && action !== "request_recalc") {
          // Extra guard for stage transitions with red gates: block in UI AND server
          b.disabled = true;
          b.title = "Критерии перехода красные — сервер отклонит одобрение (STAGE_GATE_CRITERIA_NOT_MET). Сначала закройте красные критерии и подайте новую заявку.";
        }
        b.addEventListener("click", function () {
          onDecisionButtonClick(p.proposal_id, action, b, p);
        });
        return b;
      }
      btns.appendChild(mkDecBtn("Одобрить в песочницу (два шага)", "approve_sandbox", !!p.can_approve_now, true, "qt-btn-ok"));
      btns.appendChild(mkDecBtn("Отправить в Shadow", "send_to_shadow", !!p.can_send_to_shadow_now, true, ""));
      btns.appendChild(mkDecBtn("Отклонить (с комментарием)", "reject", !!p.can_reject_now, false, "qt-btn-danger"));
      btns.appendChild(mkDecBtn("Попросить пересчёт", "request_recalc", !!p.can_request_recalc_now, false, "qt-btn-warn"));
      actBox.appendChild(btns);

      if (p.status === "EXPIRED") {
        expMsg.textContent = "Заявка просрочена: кнопки одобрения и Shadow задизейблены. Можно только запросить пересчёт (создаст новую заявку с TTL и флагом metrics_stale) или отклонить с комментарием.";
      } else if (stageGateRed && p.kind === "stage_change") {
        expMsg.textContent = "В заявке есть красные критерии стадии — кнопка одобрения задизейблена и на сервере.";
      }
    } else if (p.status === "APPROVED_SANDBOX" && !p.is_deployed) {
      // Deployment confirmation form (separate from approval — records FACT of deployment)
      const depInfo = infoBanner("Заявка одобрена оператором В ЖУРНАЛЕ, но одобрение само не меняет торговлю. Процедура внедрения на VPS: сначала dry-run проверка (без изменений) — sudo -n python3 scripts/ops/deploy_trio_proposal.py --proposal-id " + p.proposal_id + " — затем применение — та же команда с --apply (для работающего окна также --allow-running-restart). После фактического старта контейнера с новым Version ID скрипт сам запишет mark-deployed с точным хешем конфига и правка попадёт в реестр эффекта 20/50/100 циклов. Если конфиг уже внедрён вручную и проверен — подтвердите факт ниже:", "info");
      actBox.appendChild(depInfo);
      const dd = qt.deployDraft[p.proposal_id] || { ver: p.proposed_version_id || "", hash: p.config_sha256 || "", mode: "SANDBOX" };
      qt.deployDraft[p.proposal_id] = dd;
      const fgrid = el("div", "qt-form-grid");
      const vW = el("label", "qt-field", "Фактический deployed_version_id (>=7 симв.)");
      const vI = el("input");
      vI.value = dd.ver;
      vI.addEventListener("input", function () { dd.ver = vI.value; });
      vW.appendChild(vI);
      fgrid.appendChild(vW);
      const hW = el("label", "qt-field", "Фактический config_sha256 (64 hex)");
      const hI = el("input");
      hI.value = dd.hash;
      hI.addEventListener("input", function () { dd.hash = hI.value; });
      hW.appendChild(hI);
      fgrid.appendChild(hW);
      const mW = el("label", "qt-field", "Контур внедрения");
      const mS = el("select");
      [["SANDBOX", "Песочница (SANDBOX)"], ["SHADOW", "Shadow"]].forEach(function (o) {
        const op = el("option", null, o[1]);
        op.value = o[0];
        if (dd.mode === o[0]) op.selected = true;
        mS.appendChild(op);
      });
      mS.addEventListener("change", function () { dd.mode = mS.value; });
      mW.appendChild(mS);
      fgrid.appendChild(mW);
      actBox.appendChild(fgrid);
      const depBtn = el("button", "btn", "Подтвердить факт внедрения (запись в журнал)");
      depBtn.type = "button";
      depBtn.addEventListener("click", async function () {
        clearNode(msgNode);
        depBtn.disabled = true;
        msgNode.appendChild(infoBanner("Отправка подтверждения внедрения на сервер…", "info"));
        try {
          const res = await requestJson("POST", "/internal/v1/quant-governance/proposals/mark-deployed", {}, {
            proposal_id: p.proposal_id,
            deployed_version_id: (dd.ver || "").trim(),
            config_sha256: (dd.hash || "").trim(),
            deployment_mode: dd.mode
          });
          if (!res || res.ok !== true || res.server_confirmed !== true) throw { message: "Сервер не подтвердил запись внедрения" };
          qt.pipelineData = null;
          await loadPipeline(true);
          showGlobalAlert("Сервер подтвердил запись факта внедрения (Version ID " + (res.proposal && res.proposal.deployment ? res.proposal.deployment.deployed_version_id : "—") + "). Правка включена в реестр эффективности.", "ok");
        } catch (err) {
          depBtn.disabled = false;
          clearNode(msgNode);
          msgNode.appendChild(infoBanner("Сервер отклонил запись внедрения: " + (err && err.message ? err.message : String(err)) + (err && err.code ? " [" + err.code + "]" : ""), "danger"));
        }
      });
      actBox.appendChild(depBtn);
    } else if (p.deployment) {
      actBox.appendChild(infoBanner("Подтверждено внедрение: Version ID " + (p.deployment.deployed_version_id || "—") + " · режим " + (p.deployment.deployment_mode || "") + " · время " + fmtTimeMsk(p.deployment.deployed_at) + " · хеш " + String(p.deployment.config_sha256 || "").slice(0, 18) + "…", "ok"));
    }

    card.appendChild(actBox);
    return card;
  }

  function buildProposalDiffTable(p) {
    const diff = p.diff || {};
    const ctx = p.context || {};
    const keys = Object.keys(diff);
    if (!keys.length) return el("p", "qt-kpi-sub", "Diff пуст (заявка без табличных изменений параметров).");
    if (p.kind === "weight_change" && Array.isArray(diff.weights)) {
      const t = makeTable([{ label: "Вес (W_i)" }, { label: "Было" }, { label: "Станет" }, { label: "Δ, п.п." }]);
      const curW = ctx.current_weights || [];
      const deltas = ctx.weight_projection && ctx.weight_projection.deltas_pp;
      diff.weights.forEach(function (w, i) {
        const tr = el("tr");
        tr.appendChild(tdText("Стратегия #" + (i + 1) + " (" + (p.target_strategy_id === "portfolio-trio" ? "трио портфель" : p.target_strategy_id) + ")"));
        tr.appendChild(tdText(curW[i] !== undefined ? fmtPctRatio(Number(curW[i]), 2) : "—", "qt-num"));
        tr.appendChild(tdText(fmtPctRatio(Number(w), 2), "qt-num"));
        tr.appendChild(tdText(deltas && deltas[i] !== undefined ? fmtSignedNum(deltas[i], 2) + " п.п." : "—", "qt-num"));
        t.tbody.appendChild(tr);
      });
      if (diff.risk_budget_scale !== undefined) {
        const tr = el("tr");
        tr.appendChild(tdText("Масштаб общего риск-бюджета"));
        tr.appendChild(tdText("1.00 (норма)", "qt-num"));
        tr.appendChild(tdText(String(diff.risk_budget_scale), "qt-num"));
        tr.appendChild(tdText("—", "qt-num"));
        t.tbody.appendChild(tr);
      }
      return t.wrap;
    }
    if (p.kind === "stage_change") {
      const t = makeTable([{ label: "Поле" }, { label: "Было" }, { label: "Станет" }]);
      const r = el("tr");
      r.appendChild(tdText("Стадия конвейера"));
      r.appendChild(tdText(STAGE_LABELS_RU[diff.from_stage] || diff.from_stage || "текущая в реестре"));
      r.appendChild(tdText(STAGE_LABELS_RU[diff.to_stage] || diff.to_stage, "qt-pos-text"));
      t.tbody.appendChild(r);
      return t.wrap;
    }
    const t = makeTable([{ label: "Параметр" }, { label: "Было" }, { label: "Станет" }, { label: "Δ" }]);
    const oldMap = ctx.old_values || {};
    keys.slice(0, 40).forEach(function (k) {
      const v = diff[k];
      let oldV, newV, deltaTxt = "—";
      if (v && typeof v === "object" && !Array.isArray(v) && ("old" in v || "new" in v)) {
        oldV = v.old !== undefined ? String(v.old) : "—";
        newV = v.new !== undefined ? String(v.new) : "—";
        const on = toFin(oldV), nn = toFin(newV);
        if (on !== null && nn !== null) deltaTxt = fmtSignedNum(nn - on, 4);
      } else {
        oldV = oldMap[k] !== undefined ? String(oldMap[k]) : "— (не приложено в заявке)";
        newV = typeof v === "object" ? JSON.stringify(v) : String(v);
        const on = toFin(oldMap[k]), nn = toFin(v);
        if (on !== null && nn !== null) deltaTxt = fmtSignedNum(nn - on, 4);
      }
      const tr = el("tr");
      tr.appendChild(tdText(k, "qt-mono"));
      tr.appendChild(tdText(oldV));
      tr.appendChild(tdText(newV, "qt-mono"));
      tr.appendChild(tdText(deltaTxt, "qt-num"));
      t.tbody.appendChild(tr);
    });
    return t.wrap;
  }

  async function onDecisionButtonClick(pid, action, btnEl, p) {
    const comment = qt.decisionComment[pid] || "";
    const card = document.querySelector('[data-proposal-id="' + pid + '"]');

    if (action === "reject" && comment.trim().length < 3) {
      if (card) {
        const msg = card.querySelector("[data-card-msg]");
        if (msg) { clearNode(msg); msg.appendChild(infoBanner("Укажите комментарий отклонения (минимум 3 символа) — он сохраняется в журнале для агента.", "warn")); }
      }
      return;
    }

    // Two-step confirmation for approve_sandbox (anti misclick; no native modal needed)
    if (action === "approve_sandbox") {
      const key = pid + ":approve";
      const nowMs = Date.now();
      const prev = qt.confirmArm[key] || 0;
      if (nowMs - prev > 6000) {
        qt.confirmArm[key] = nowMs;
        const orig = btnEl.textContent;
        btnEl.textContent = "ПОДТВЕРДИТЕ: нажмите ещё раз в течение 6 с";
        btnEl.classList.add("qt-btn-armed");
        window.setTimeout(function () {
          if (btnEl.isConnected && Date.now() - prev >= 5900) {
            qt.confirmArm[key] = 0;
            btnEl.textContent = orig;
            btnEl.classList.remove("qt-btn-armed");
          }
        }, 6100);
        return;
      }
      qt.confirmArm[key] = 0;
      btnEl.classList.remove("qt-btn-armed");
    }

    // Never optimistic: disable buttons while awaiting server, apply ONLY server-confirmed result.
    if (card) {
      const allBtns = card.querySelectorAll("[data-dec-btn]");
      for (let i = 0; i < allBtns.length; i++) allBtns[i].disabled = true;
      const msg = card.querySelector("[data-card-msg]");
      if (msg) { clearNode(msg); msg.appendChild(infoBanner("Запрос решения отправлен — ожидаем подтверждённой записи сервера в audit_log (не оптимистичный UI)…", "info")); }
    }

    try {
      const res = await requestJson("POST", "/internal/v1/quant-governance/proposals/decision", {}, {
        proposal_id: pid,
        action: action,
        comment: comment
      });
      if (!res || res.ok !== true || res.server_confirmed !== true) {
        throw { message: "Сервер вернул ответ без server_confirmed — решение НЕ считается применённым.", code: "no_server_confirmation" };
      }
      qt.decisionComment[pid] = "";
      qt.pipelineData = null;
      showGlobalAlert("Сервер подтвердил решение и записал его в hash-chain audit_log: " + (res.proposal ? res.proposal.status_label_ru : "записано") +
        (action === "request_recalc" ? " — создана новая заявка на пересчёт с пометкой «нужны свежие метрики»." : " Автоматического исполнения ордеров это решение не вызывало."), "ok");
      await loadPipeline(true);
    } catch (err) {
      // Server refused -> restore from unchanged server state (no local status mutation) and show error.
      renderScreen();
      const msgText = (err && err.message ? err.message : String(err)) + (err && err.code ? " [" + err.code + "]" : "");
      const cardAfter = document.querySelector('[data-proposal-id="' + pid + '"]');
      if (cardAfter) {
        const m = cardAfter.querySelector("[data-card-msg]");
        if (m) { clearNode(m); m.appendChild(infoBanner("Сервер ОТКАЗАЛ в операции (состояние заявки не изменилось): " + msgText, "danger")); }
      }
      showGlobalAlert("Сервер отклонил операцию: " + msgText, "danger");
      void p;
    }
  }

  function buildManualProposalForm() {
    const d = qt.manualDraft || (qt.manualDraft = { kind: "param_change", target: "trio_donchian_rvol_5m_v1", title: "", diffText: '{"rvol_min": "1.25"}', rationale: "", risk_note: "", ttl: "18" });
    const card = el("div", "qt-card");
    card.appendChild(el("div", "qt-card-title", "Ручная заявка оператора (запись только в журнал audit_log, без применения к торговле)"));
    const g = el("div", "qt-form-grid");
    function field(labelText, key, isArea) {
      const w = el("label", "qt-field", labelText);
      const inp = isArea ? el("textarea") : el("input");
      inp.value = d[key] || "";
      inp.addEventListener("input", function () { d[key] = inp.value; });
      w.appendChild(inp);
      return w;
    }
    const kw = el("label", "qt-field", "Тип заявки");
    const ks = el("select");
    [["param_change", "param_change (параметр стратегии)"], ["multiplier_change", "multiplier_change (множитель)"], ["stage_change", "stage_change (через форму канбана удобнее)"], ["risk_limit_change", "risk_limit_change (только аудит; кнопкой НЕ применяется!)"], ["weight_change", "weight_change (веса W_i — удобнее из Риска)"]].forEach(function (o) {
      const op = el("option", null, o[1]);
      op.value = o[0];
      if (d.kind === o[0]) op.selected = true;
      ks.appendChild(op);
    });
    ks.addEventListener("change", function () { d.kind = ks.value; });
    kw.appendChild(ks);
    g.appendChild(kw);

    const tw = el("label", "qt-field", "Целевая стратегия / portfolio-trio");
    const ts = el("select");
    const sList = (qt.overviewData && qt.overviewData.strategies) ? qt.overviewData.strategies.map(function (s) { return [s.strategy_id, s.label_ru]; }) : [["trio_trend_pullback_5m_v1", "S1"], ["trio_donchian_rvol_5m_v1", "S2"], ["trio_bb_rsi_reversion_5m_v1", "S3"]];
    sList.concat([["portfolio-trio", "Портфель трио целиком"]]).forEach(function (o) {
      const op = el("option", null, o[1]);
      op.value = o[0];
      if (d.target === o[0]) op.selected = true;
      ts.appendChild(op);
    });
    ts.addEventListener("change", function () { d.target = ts.value; });
    tw.appendChild(ts);
    g.appendChild(tw);

    g.appendChild(field("Заголовок заявки", "title"));
    g.appendChild(field("Diff JSON (например {\"rsi_long_max\": {\"old\": 45, \"new\": 42}} или {\"atr_stop_mult\": \"1.8\"})", "diffText", true));
    g.appendChild(field("Гипотеза (почему предлагаем, на каких данных)", "rationale", true));
    g.appendChild(field("Чем рискуем (риск ошибки гипотезы)", "risk_note", true));
    const tlw = el("label", "qt-field", "TTL заявки (часов, 12–24)");
    const tls = el("select");
    ["12", "18", "24"].forEach(function (h) {
      const op = el("option", null, h + " ч");
      op.value = h;
      if (String(d.ttl) === h) op.selected = true;
      tls.appendChild(op);
    });
    tls.addEventListener("change", function () { d.ttl = tls.value; });
    tlw.appendChild(tls);
    g.appendChild(tlw);
    card.appendChild(g);

    const msg = el("div");
    card.appendChild(msg);
    const btn = el("button", "btn btn-primary", "Создать заявку в журнале (после ответа сервера)");
    btn.type = "button";
    btn.addEventListener("click", async function () {
      clearNode(msg);
      let diffParsed;
      try { diffParsed = JSON.parse(d.diffText || "{}"); } catch (e) {
        msg.appendChild(infoBanner("Diff не является валидным JSON — исправьте текст JSON перед отправкой.", "danger"));
        return;
      }
      if (!diffParsed || typeof diffParsed !== "object" || Array.isArray(diffParsed)) {
        msg.appendChild(infoBanner("Diff должен быть JSON-объектом {параметр: значение}.", "danger"));
        return;
      }
      const oldValues = {};
      const cleanDiff = {};
      Object.keys(diffParsed).forEach(function (k) {
        const v = diffParsed[k];
        if (v && typeof v === "object" && ("old" in v || "new" in v)) {
          oldValues[k] = v.old;
          cleanDiff[k] = v.new;
        } else cleanDiff[k] = v;
      });
      const ctx = Object.keys(oldValues).length ? { old_values: oldValues } : {};
      btn.disabled = true;
      msg.appendChild(infoBanner("Отправка на сервер…", "info"));
      try {
        const res = await requestJson("POST", "/internal/v1/quant-governance/proposals", {}, {
          kind: d.kind,
          target_strategy_id: d.target,
          title: (d.title || "Ручная заявка оператора").trim(),
          diff: cleanDiff,
          rationale: (d.rationale || "Предложение оператора (ручная форма)").trim(),
          risk_note: (d.risk_note || "").trim(),
          ttl_hours: Number(d.ttl || 18),
          context: ctx
        });
        if (!res || res.ok !== true || res.server_confirmed !== true) throw { message: "Сервер не подтвердил создание заявки" };
        qt.manualPropOpen = false;
        qt.manualDraft = null;
        qt.pipelineData = null;
        showGlobalAlert("Заявка создана и подтверждена сервером (ID " + String(res.proposal.proposal_id).slice(0, 8) + "…). Находится в Inbox ниже.", "ok");
        await loadPipeline(true);
      } catch (err) {
        btn.disabled = false;
        clearNode(msg);
        msg.appendChild(infoBanner("Сервер не принял заявку: " + (err && err.message ? err.message : String(err)) + (err && err.code ? " [" + err.code + "]" : ""), "danger"));
      }
    });
    card.appendChild(btn);
    return card;
  }

  // -------------------------------------------------------------------------
  // Wiring & init
  // -------------------------------------------------------------------------

  function onDomReady() {
    const root = $("quant-root");
    if (!root) return;
    mountShell();

    const savedIn = $("qt-api-token");
    if (savedIn) {
      try { savedIn.value = sessionStorage.getItem(STORAGE_KEY) || (($("api-token") && $("api-token").value) || ""); } catch (e) { savedIn.value = ""; }
    }

    document.addEventListener("moex:quant-activate", function () {
      mountShell();
      if (qt.deferRenderDueToTyping) safeRenderScreen();
      loadForActiveSub(false);
    });
    document.addEventListener("moex:quant-refresh", function () {
      // Respect unsaved form typing: refresh sticky data quietly and skip screen rebuild while typing.
      loadForActiveSub(true);
    });

    document.addEventListener("focusout", function () {
      window.setTimeout(function () {
        if (qt.deferRenderDueToTyping && !isUserTypingInQuant()) safeRenderScreen();
      }, 50);
    });

    // Also expose small non-secret diagnostic surface for automated health checks
    window.__moexQuantDash = {
      activeSub: function () { return qt.activeSub; },
      hasOverview: function () { return !!qt.overviewData; },
      lastFetchOkAt: function () { return qt.lastFetchOkAt; },
      subKeys: SUBTABS.map(function (s) { return s.key; })
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", onDomReady);
  } else {
    onDomReady();
  }
})();
