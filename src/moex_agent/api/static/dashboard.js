"use strict";

(function () {
  const STORAGE_KEY = "moex_agent_dash_api_key";
  const ACCOUNT_STORAGE_KEY = "moex_agent_dash_account_id";
  const SIGNALS_LIMIT = 12;
  const TRADES_LIMIT = 10;
  const BARS_LIMIT = 160;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const mskFormatter = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    year: "2-digit",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  const mskShortFormatter = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  const mskTickFormatter = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });

  const state = {
    token: "",
    signalsOffset: 0,
    signalsHasMore: false,
    signalsTotal: 0,
    signalsItems: [],
    selectedSignalId: null,
    selectedSignalItem: null,
    selectedChain: null,
    linkedSignalIds: [],
    linkedSignalFilter: null,
    tradesOffset: 0,
    tradesHasMore: false,
    tradesTotal: 0,
    tradesItems: [],
    selectedTradeCycleId: null,
    barsData: null,
    seriesKind: "RAW",
    signalsBasis: null,
    tradesBasisSummary: null,
    scenariosData: null,
    selectedScenarioId: null,
    dailyReport: null,
    dailyMarkdown: "",
    weeklyMarkdown: "",
    contextData: null,
    contextInFlight: null,
    activeTab: "scenarios",
    scenarioFilterAuthor: "",
    scenarioFilterStatus: "",
    scenarioFilterTicker: "",
    scenarioTagFilter: "",
    scenarioViewMode: "cards",
    scenarioBarsCache: {},
    scenarioChartLoading: {},
    lastScenarioDetailSig: null,
    scannerSelectedTicker: null,
    scannerSortCol: null,
    scannerSortDir: "desc",
    fundCardCache: {},
    fundCardLoading: {},
    autoRefreshEnabled: true,
    autoRefreshInFlight: false,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs, text) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach((key) => {
        const value = attrs[key];
        if (value !== undefined && value !== null) node.setAttribute(key, String(value));
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function appendChildren(parent, children) {
    children.forEach((child) => {
      if (child) parent.appendChild(child);
    });
    return parent;
  }

  function fmtIsoMsk(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return mskFormatter.format(d) + " МСК";
  }

  function fmtDuration(secondsStr) {
    if (secondsStr === null || secondsStr === undefined) return "—";
    const whole = parseInt(String(secondsStr).split(".")[0], 10);
    if (!isFinite(whole) || whole < 0) return String(secondsStr) + " с";
    const days = Math.floor(whole / 86400);
    const hours = Math.floor((whole % 86400) / 3600);
    const mins = Math.floor((whole % 3600) / 60);
    const secs = whole % 60;
    const parts = [];
    if (days > 0) parts.push(days + " д");
    if (hours > 0 || days > 0) parts.push(hours + " ч");
    if (mins > 0 || parts.length > 0) parts.push(mins + " мин");
    if (parts.length === 0 || (days === 0 && hours === 0)) parts.push(secs + " с");
    return parts.join(" ");
  }

  function cleanDecString(value) {
    if (value === null || value === undefined) return null;
    const raw = String(value).trim();
    if (!/^-?\d+(\.\d+)?$/.test(raw)) return raw;
    let out = raw;
    if (out.indexOf(".") >= 0) {
      out = out.replace(/0+$/, "").replace(/\.$/, "");
    }
    if (out === "-0") out = "0";
    return out;
  }

  function decSign(value) {
    const s = cleanDecString(value);
    if (s === null || s === "0") return "0";
    return s.charAt(0) === "-" ? "-" : "+";
  }

  function groupThousands(intDigits) {
    return intDigits.replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  }

  function fmtDec(value) {
    const s = cleanDecString(value);
    if (s === null) return "—";
    if (!/^-?\d+(\.\d+)?$/.test(s)) return s;
    const neg = s.charAt(0) === "-";
    const body = neg ? s.slice(1) : s;
    const parts = body.split(".");
    const grouped = groupThousands(parts[0]) + (parts[1] ? "." + parts[1] : "");
    return (neg ? "-" : "") + grouped;
  }

  function fmtDecShort(value, maxFrac) {
    const s = cleanDecString(value);
    if (s === null) return "—";
    if (s.indexOf(".") < 0) return fmtDec(s);
    const parts = s.split(".");
    const frac = parts[1].slice(0, maxFrac || 4).replace(/0+$/, "");
    return fmtDec(frac ? parts[0] + "." + frac : parts[0]);
  }

  function fmtRub(value) {
    const s = cleanDecString(value);
    return s === null ? "—" : fmtDec(s) + " ₽";
  }

  function fmtSignedRub(value) {
    const s = cleanDecString(value);
    if (s === null) return "—";
    const sign = decSign(s);
    return (sign === "+" ? "+" : "") + fmtDec(s) + " ₽";
  }

  function pnlTextClass(value) {
    const sign = decSign(value);
    return sign === "+" ? "pos-text" : sign === "-" ? "neg-text" : "";
  }

  function shiftDecimalPoint(value, shift) {
    const s = String(value).trim();
    const neg = s.charAt(0) === "-";
    const body = neg ? s.slice(1) : s;
    if (!/^\d+(\.\d+)?$/.test(body)) return s;
    const parts = body.split(".");
    const digits = parts[0] + (parts[1] || "");
    const newPoint = parts[0].length + shift;
    let newIp;
    let newFp;
    if (newPoint <= 0) {
      newIp = "0";
      newFp = "0".repeat(-newPoint) + digits;
    } else if (newPoint >= digits.length) {
      newIp = digits + "0".repeat(newPoint - digits.length);
      newFp = "";
    } else {
      newIp = digits.slice(0, newPoint);
      newFp = digits.slice(newPoint);
    }
    newIp = newIp.replace(/^0+(?=\d)/, "");
    return (neg ? "-" : "") + newIp + (newFp ? "." + newFp : "");
  }

  function withTwoDecimals(shifted) {
    const clean = cleanDecString(shifted);
    if (clean === null || !/^-?\d+(\.\d+)?$/.test(clean)) return shifted;
    const neg = clean.charAt(0) === "-";
    const body = neg ? clean.slice(1) : clean;
    const parts = body.split(".");
    const frac3 = (parts[1] || "") + "000";
    const baseHundredths = (parts[0] + frac3.slice(0, 2)).replace(/^0+(?=\d)/, "");
    const roundUp = frac3.charAt(2) >= "5" ? 1 : 0;
    const hundredths = (BigInt(baseHundredths) + BigInt(roundUp)).toString().padStart(3, "0");
    const intPart = hundredths.slice(0, -2);
    const fracPart = hundredths.slice(-2);
    return (neg && hundredths !== "000" ? "-" : "") + intPart + "." + fracPart;
  }

  function ratioToPctString(value) {
    const s = cleanDecString(value);
    if (s === null) return "—";
    return fmtDec(withTwoDecimals(shiftDecimalPoint(s, 2)));
  }

  function bpsToPctString(value) {
    if (value === null || value === undefined) return "—";
    return fmtDec(withTwoDecimals(shiftDecimalPoint(String(value), -2)));
  }

  function makeBadge(text, styleClass) {
    return el("span", "badge " + (styleClass || "badge-neutral"), text);
  }

  function kvItem(key, value, titleText) {
    const wrap = el("div", "kv-item");
    wrap.appendChild(el("span", "kv-key", key + ":"));
    const val = el("span", null, value);
    if (titleText) val.title = String(titleText);
    wrap.appendChild(val);
    return wrap;
  }

  function mono(text) {
    return el("code", "code-mono", text);
  }

  function setAlert(node, message, kind) {
    if (!message) {
      node.classList.add("hidden");
      node.textContent = "";
      return;
    }
    node.textContent = message;
    node.classList.remove("hidden", "banner-danger", "banner-info");
    if (kind === "danger") node.classList.add("banner-danger");
    if (kind === "info") node.classList.add("banner-info");
  }

  function describeApiError(err) {
    if (!err) return "Неизвестная ошибка запроса.";
    if (err.status === 401) {
      return "Доступ запрещён (401 unauthorized): укажите действительный внутренний X-API-Key.";
    }
    if (err.status === 422) {
      return "Ошибка параметров запроса (422): проверьте account_id, limit или значения фильтров.";
    }
    if (err.code === "analytics_data_incomplete") {
      return (
        "Данные неполны или не сверены (503 analytics_data_incomplete · reason_code: " +
        (err.reasonCode || "—") +
        "). Это НЕ «записей нет» — сервер остановил выдачу до восполнения истории лотности/сверки леджера."
      );
    }
    if (err.code === "analytics_unavailable") {
      return "Источник данных недоступен (503 analytics_unavailable). Таблица не подменяется пустым результатом.";
    }
    if (err.status === 404) return "Запись не найдена (404).";
    if (err.status === 0) return err.message || "Сетевая ошибка запроса.";
    if (err.status === undefined && err.message) return "Сбой обработки данных в интерфейсе: " + String(err.message);
    return "Ошибка API (HTTP " + err.status + ", код " + (err.code || "—") + ").";
  }

  function errorKind(err) {
    if (err && (err.code === "analytics_unavailable" || err.status === 401)) return "danger";
    return "warn";
  }

  async function apiGet(path, params) {
    const qs = new URLSearchParams();
    if (params) {
      Object.keys(params).forEach((key) => {
        const value = params[key];
        if (value !== undefined && value !== null && value !== "") qs.set(key, String(value));
      });
    }
    const query = qs.toString();
    const url = query ? path + "?" + query : path;
    const sentToken = state.token;
    const headers = { Accept: "application/json" };
    if (sentToken) headers["X-API-Key"] = sentToken;

    let response;
    let body = null;
    const controller = new window.AbortController();
    const timer = setTimeout(function () {
      controller.abort();
    }, 45000);
    try {
      response = await fetch(url, {
        method: "GET",
        headers: headers,
        cache: "no-store",
        credentials: "omit",
        signal: controller.signal,
      });
      try {
        body = await response.json();
      } catch (parseErr) {
        body = null;
      }
    } catch (networkErr) {
      const isTimeout = Boolean(networkErr && networkErr.name === "AbortError");
      throw {
        status: 0,
        code: "network_error",
        reasonCode: null,
        message: isTimeout
          ? "Истекло время ожидания ответа API (45 с) — запрос отменён, канал до сервера слишком медленный. Нажмите «Обновить всё»."
          : "Не удалось подключиться к локальному серверу API (проверьте локальный туннель — ярлык «MOEX Дашборд»).",
      };
    } finally {
      clearTimeout(timer);
    }
    if (body === null && response.ok) {
      throw {
        status: 0,
        code: "network_error",
        reasonCode: null,
        message: "Ответ API оборвался до конца JSON (соединение через туннель прервалось). Нажмите «Обновить всё».",
      };
    }
    if (!response.ok) {
      const detail = body ? body.detail : null;
      let code = "http_" + response.status;
      let reasonCode = null;
      if (detail && typeof detail === "object") {
        if (detail.code) code = String(detail.code);
        if (detail.reason_code) reasonCode = String(detail.reason_code);
      }
      if (response.status === 401 && state.token === sentToken) {
        state.token = "";
        $("api-token").value = "";
        sessionStorage.removeItem(STORAGE_KEY);
        updateAuthStatus("Токен отклонён сервером (401) и удалён из sessionStorage. Введите верный ключ.", true);
      }
      throw { status: response.status, code: code, reasonCode: reasonCode };
    }
    return body;
  }

  function accountIdValue() {
    return $("account-id").value.trim();
  }

  function updateAuthStatus(text, isError) {
    const node = $("auth-status");
    node.textContent = text;
    node.classList.toggle("neg-text", Boolean(isError));
  }

  function singleRowMessage(tbody, colspan, text) {
    clearNode(tbody);
    const tr = el("tr");
    const td = el("td", "empty-cell", text);
    td.colSpan = colspan;
    tr.appendChild(td);
    tbody.appendChild(tr);
  }

  function currentFiltersForSignals() {
    return {
      limit: SIGNALS_LIMIT,
      offset: state.signalsOffset,
      ticker: $("sig-ticker").value.trim() || null,
      strategy_id: $("sig-strategy").value.trim() || null,
      direction: $("sig-direction").value || null,
      active_only: $("sig-active-only").checked ? true : null,
    };
  }

  function mergeScannerHeavyFields(prevMs, nextMs) {
    if (!prevMs || !nextMs || !Array.isArray(prevMs.items) || !Array.isArray(nextMs.items)) return;
    const byTicker = {};
    prevMs.items.forEach((it) => {
      if (it && it.ticker !== undefined && it.ticker !== null) byTicker[String(it.ticker)] = it;
    });
    nextMs.items.forEach((it) => {
      if (!it || Array.isArray(it.indicators)) return;
      const prev = byTicker[String(it.ticker)];
      if (!prev) return;
      if (Array.isArray(prev.indicators)) it.indicators = prev.indicators;
      if (prev.plan_long !== undefined) it.plan_long = prev.plan_long;
      if (prev.plan_short !== undefined) it.plan_short = prev.plan_short;
      if (prev.confluence !== undefined) it.confluence = prev.confluence;
    });
  }

  function applyScannerExtras(data) {
    if (!data || !data.market_scanner || !Array.isArray(data.market_scanner.items)) return;
    const byT = data.market_scanner.factor_details_by_ticker;
    const fSum = data.market_scanner.fund_summary_by_ticker;
    data.market_scanner.items.forEach((it) => {
      if (!it || it.ticker === undefined || it.ticker === null) return;
      if (byT) {
        const ex = byT[String(it.ticker)];
        if (ex) {
          if (ex.factor_moex) it.factor_moex = ex.factor_moex;
          if (ex.dividend_source_status_ru) it.dividend_source_status_ru = ex.dividend_source_status_ru;
          if (it.plan_long && typeof it.plan_long === "object") {
            if (it.plan_long.at_close && ex.plan_cash_note_at_close) it.plan_long.at_close.cash_hurdle_compare_ru = ex.plan_cash_note_at_close;
            if (it.plan_long.on_pullback && ex.plan_cash_note_pullback) it.plan_long.on_pullback.cash_hurdle_compare_ru = ex.plan_cash_note_pullback;
          }
        }
      }
      if (fSum && fSum[String(it.ticker)]) {
        it.fund_sent = fSum[String(it.ticker)];
      }
    });
  }

  async function ensureFundCard(ticker, forceReload) {
    const t = ticker ? String(ticker).trim().toUpperCase() : "";
    if (!t || !state.token) return;
    if (!forceReload && state.fundCardCache[t]) return;
    if (state.fundCardLoading[t]) return;
    state.fundCardLoading[t] = true;
    try {
      const data = await apiGet("/internal/v1/analytics/market/fund-card", { ticker: t });
      if (data && typeof data === "object") {
        state.fundCardCache[t] = data;
      }
    } catch (err) {
      state.fundCardCache[t] = {
        ticker: t,
        found: false,
        load_error_ru: "Сервер не отдал карточку фундамента/брокеров/шума для " + t + " — показаны TA, фактор MOEX и план. Попробуйте повторить загрузку.",
      };
    } finally {
      delete state.fundCardLoading[t];
    }
    renderMarketScanner();
  }

  async function doLoadContext(light) {
    try {
      const params = light ? { include_scanner_details: false } : {};
      const data = await apiGet("/internal/v1/analytics/context", params);
      if (!data || typeof data !== "object") {
        throw { status: 0, code: "network_error", reasonCode: null, message: "Пустой или некорректный ответ /context." };
      }
      applyScannerExtras(data);
      if (light && state.contextData) {
        mergeScannerHeavyFields(state.contextData.market_scanner, data.market_scanner);
      }
      state.contextData = data;
      renderContext(data);
      renderTodayHero();
      return true;
    } catch (err) {
      state.contextData = null;
      renderAccountOptions();
      renderMarketScanner();
      renderTodayHero();
      const ksBadge = $("ks-badge");
      ksBadge.className = "badge badge-warn";
      ksBadge.textContent = "Контекст: источник недоступен";
      const healthBadge = $("health-badge");
      healthBadge.className = "badge badge-warn";
      healthBadge.textContent = "Здоровье: нет данных от API";
      setAlert($("global-banner"), describeApiError(err), errorKind(err) === "danger" ? "danger" : "warn");
      return false;
    }
  }

  async function loadContext(opts) {
    if (state.contextInFlight) {
      return state.contextInFlight;
    }
    const light = Boolean(opts && opts.light);
    const task = doLoadContext(light);
    state.contextInFlight = task;
    try {
      return await task;
    } finally {
      state.contextInFlight = null;
    }
  }

  async function ensureScannerItemDetail(ticker) {
    if (!ticker || !state.token || !state.contextData || !state.contextData.market_scanner) return;
    const items = state.contextData.market_scanner.items || [];
    const cur = items.find((x) => x && String(x.ticker) === String(ticker));
    if (!cur || Array.isArray(cur.indicators)) return;
    try {
      const data = await apiGet("/internal/v1/analytics/market/scanner-item", { ticker: String(ticker) });
      if (data && data.item && state.contextData && state.contextData.market_scanner) {
        const list = state.contextData.market_scanner.items || [];
        const idx = list.findIndex((x) => x && String(x.ticker) === String(ticker));
        if (idx >= 0) list[idx] = data.item;
        renderMarketScanner();
      }
    } catch (err) {
      // Summary table remains usable even if a single detail card fails to load.
    }
  }

  function renderContext(data) {
    const envBadge = $("env-badge");
    envBadge.className = "badge badge-accent";
    envBadge.textContent = "Контур сервиса: " + String(data.trading_env).toUpperCase();
    envBadge.title = "trading_env из Settings сервиса; исторический тег режима прогона в fills не хранится";

    const ks = data.kill_switch || {};
    const ksBadge = $("ks-badge");
    if (ks.mode === "NORMAL") {
      ksBadge.className = "badge badge-ok";
      ksBadge.textContent = "Kill-switch: NORMAL";
    } else {
      ksBadge.className = "badge badge-danger";
      ksBadge.textContent = "Kill-switch: " + (ks.mode || "—");
    }

    const rec = data.reconcile || {};
    const recBadge = $("reconcile-badge");
    if (rec.unresolved_count === 0) {
      recBadge.className = rec.reconcile_confirmed_clean ? "badge badge-ok" : "badge badge-neutral";
      recBadge.textContent =
        rec.reconcile_confirmed_clean
          ? "Reconcile: 0 нерешённых, сверка подтверждена"
          : "Reconcile: 0 нерешённых (время сверки не записано)";
    } else {
      recBadge.className = "badge badge-danger";
      recBadge.textContent =
        "Reconcile: неразрешено " + rec.unresolved_count + " (CRIT " + rec.unresolved_critical_count + ")";
    }

    const healthBadge = $("health-badge");
    const healthStatus = data.health ? data.health.status : "NO_MARKET_DATA";
    const healthObj = data.health || {};
    if (healthStatus === "OK" && healthObj.healthy_confirmed === true) {
      healthBadge.className = "badge badge-ok";
      healthBadge.textContent = "Здоровье: OK (свежая телеметрия)";
    } else if (healthStatus === "RISK_HALT") {
      healthBadge.className = "badge badge-danger";
      healthBadge.textContent = "Здоровье: риск-стоп (" + (ks.mode || "") + ")";
    } else if (healthStatus === "RECONCILE_INCIDENTS") {
      healthBadge.className = "badge badge-warn";
      healthBadge.textContent = "Здоровье: расхождения reconcile";
    } else if (healthStatus === "NO_MARKET_DATA") {
      healthBadge.className = "badge badge-neutral";
      healthBadge.textContent = "Здоровье: баров в БД нет";
    } else if (healthStatus === "DATA_PRESENT_TELEMETRY_STALE") {
      healthBadge.className = "badge badge-warn";
      healthBadge.textContent = "Здоровье: телеметрия устарела";
    } else if (healthStatus === "TELEMETRY_PRESENT_NOT_HEALTHY") {
      healthBadge.className = "badge badge-warn";
      healthBadge.textContent = "Здоровье: поток не здоров (не OK)";
    } else {
      healthBadge.className = "badge badge-neutral";
      healthBadge.textContent = "Здоровье: потоковая телеметрия не подключена";
    }

    const liveBadge = $("live-badge");
    liveBadge.className = "badge badge-neutral";
    liveBadge.textContent = "live_trading_enabled: " + String(data.live_trading_enabled);

    const asofNode = $("ctx-asof");
    asofNode.textContent = fmtIsoMsk(data.as_of);
    asofNode.title = "UTC: " + data.as_of;
    $("ctx-ks-trigger").textContent = (ks.trigger_class || "—") + " · " + (ks.trigger_code || "—");
    $("ctx-rec-count").textContent =
      String(rec.unresolved_count) +
      " (OPEN: " +
      rec.open_status_count +
      ", CRIT: " +
      rec.unresolved_critical_count +
      ")";
    const lastBarNode = $("ctx-last-bar");
    if (data.market_data && data.market_data.last_bar_end_ts) {
      lastBarNode.textContent = data.market_data.last_bar_end_ts;
      lastBarNode.title =
        "UTC end_ts; возраст от as_of: " + String(data.market_data.last_bar_age_seconds) + " с";
    } else {
      lastBarNode.textContent = "баров в БД нет";
      lastBarNode.title = "";
    }
    const md = data.market_data || {};
    if (md.active_session) {
      $("ctx-session").textContent =
        (md.active_session.session_profile || md.active_session.interval_type || "—") +
        " · " +
        (md.active_session.interval_type || "") +
        " · " +
        (md.active_session.exchange || "MOEX");
    } else {
      $("ctx-session").textContent = md.active_session_ambiguous
        ? "несколько пересекающихся окон"
        : "нет активного окна в календаре";
    }
    if (data.health) {
      const unavail = Array.isArray(data.health.unavailable_telemetry) ? data.health.unavailable_telemetry.join(", ") : "—";
      $("telemetry-note").textContent =
        String(data.health.note || "") + " Недоступные потоковые поля: " + unavail + ".";
    }
    renderAccountOptions();
    renderMarketScanner();
  }

  function renderAccountOptions() {
    const sel = $("account-select");
    if (!sel) return;
    const allAccs = (state.contextData && Array.isArray(state.contextData.available_accounts))
      ? state.contextData.available_accounts
      : [];
    const windowAccs = allAccs.filter((a) => a.kind === "WINDOW");
    const accs = windowAccs.length > 0 ? windowAccs : allAccs;
    const sig = accs.length > 0
      ? accs.map((a) => String(a.account_id) + ":" + String(a.label_ru || "")).join("|")
      : (state.token ? "loading" : "disconnected");
    if (sel.getAttribute("data-accs-sig") !== sig) {
      clearNode(sel);
      const opt0 = el("option", null, accs.length > 0 ? (windowAccs.length > 0 ? "Основной paper-счёт Sandbox (тестовые скрыты)…" : "Выбрать счёт из списка…") : (state.token ? "Счета в базе пока не найдены" : "Подключите токен — появится список счетов"));
      opt0.setAttribute("value", "");
      sel.appendChild(opt0);
      accs.forEach((a) => {
        const o = el("option", null, String(a.label_ru || a.account_id));
        o.setAttribute("value", String(a.account_id));
        sel.appendChild(o);
      });
      sel.setAttribute("data-accs-sig", sig);
    }
    const cur = accountIdValue();
    if (cur && accs.some((a) => String(a.account_id) === cur)) {
      sel.value = cur;
    } else if (!cur) {
      sel.value = "";
    }
  }

  function numOrNull(v) {
    if (v === null || v === undefined || v === "") return null;
    const n = Number(v);
    return isFinite(n) ? n : null;
  }

  function scannerPct(v, digits) {
    return v !== null && v !== undefined ? fmtDecShort(v, digits === undefined ? 2 : digits) + " %" : "—";
  }

  function scannerSignedPct(v, digits) {
    return v !== null && v !== undefined ? fmtSignedDecShort(v, digits === undefined ? 2 : digits) + " %" : "—";
  }

  function scannerVetoCodeRu(code) {
    const map = {
      LOW_LIQUIDITY: "Оборот ОС < 100 млн ₽/день",
      DIV_WINDOW_LONG: "Дивидендное окно лонга (≤ 3 календ. дней до ex_cal)",
      DIV_WINDOW_SHORT: "Дивидендное окно шорта (≤ 7 календ. дней до ex_cal)"
    };
    return map[code] || String(code);
  }

  function scannerMedian(values) {
    const arr = values.filter((x) => isFinite(x)).slice().sort((a, b) => a - b);
    if (!arr.length) return null;
    const mid = Math.floor(arr.length / 2);
    return arr.length % 2 ? arr[mid] : (arr[mid - 1] + arr[mid]) / 2;
  }

  function renderScannerBreadthCards(breadthHost, ms) {
    clearNode(breadthHost);
    const b = ms.breadth;
    if (!b) {
      breadthHost.appendChild(el("p", "empty-state", "Данные ширины рынка пока недоступны в снимке."));
      return;
    }
    const p200 = numOrNull(b.pct_above_ma200);
    addMetricCard(
      breadthHost,
      "% акций выше SMA200",
      p200 !== null ? fmtDecShort(b.pct_above_ma200, 1) + " %" : "н/д",
      b.n_above_ma200 + " из " + b.n_with_ma200 + " с историей MA200 (всего " + b.n_total + ")",
      p200 !== null && p200 >= 60 ? "pos-text" : p200 !== null && p200 < 40 ? "neg-text" : null,
      p200 !== null && p200 >= 60 ? "card-pos" : p200 !== null && p200 < 40 ? "card-neg" : "",
      b.note_ru || ""
    );
    addMetricCard(
      breadthHost,
      "Выше MA50 / MA20",
      fmtDecShort(b.pct_above_ma50, 1) + "% / " + fmtDecShort(b.pct_above_ma20, 1) + "%",
      "Средний и короткий режим по выборке",
      null,
      "card-warn",
      null
    );
    addMetricCard(
      breadthHost,
      "MACD > 0 / Supertrend +",
      fmtDecShort(b.pct_macd_hist_pos, 0) + "% / " + fmtDecShort(b.pct_supertrend_bull, 0) + "%",
      "RSI > 50: " + fmtDecShort(b.pct_rsi_above_50, 0) + "% бумаг",
      null,
      null,
      null
    );
    addMetricCard(
      breadthHost,
      "Растущие / падающие за день",
      String(b.advancers_1d) + " / " + String(b.decliners_1d),
      "Макс. 20д: " + String(b.n_new_20d_high) + " · мин. 20д: " + String(b.n_new_20d_low),
      null,
      null,
      null
    );
    addMetricCard(
      breadthHost,
      "Ликвидность ≥ 100 млн ₽/день",
      String(b.n_liquid_ge_100m) + " из " + String(b.n_total),
      "Под вето низкой ликвидности: " + String(b.n_low_liquidity_veto),
      null,
      Number(b.n_low_liquidity_veto) > Number(b.n_liquid_ge_100m) ? "card-warn" : "card-pos",
      null
    );
    addMetricCard(
      breadthHost,
      "Идеи Long класса A / A–B",
      String(b.n_long_a) + " / " + String(b.n_long_a_b),
      "Short A (не торгуется): " + String(b.n_short_a_info_only) + " · балл ≠ вероятность",
      null,
      null,
      null
    );
    const ch = ms.cash_hurdle || {};
    const rPct = ch.rate_pct !== null && ch.rate_pct !== undefined ? numOrNull(ch.rate_pct) : null;
    const c7Pct = ch.cash_7d_pct !== null && ch.cash_7d_pct !== undefined ? numOrNull(ch.cash_7d_pct) : null;
    addMetricCard(
      breadthHost,
      "Планка денежного рынка RUSFAR",
      rPct !== null ? fmtDecShort(rPct, 2) + " % год." : "н/д",
      c7Pct !== null ? "кэш за 7 календ. дней: ~" + fmtDecShort(c7Pct, 3) + " %" : "планка кэша не задана",
      rPct !== null ? "pos-text" : null,
      rPct !== null ? "card-pos" : "card-warn",
      ch.note_ru || "Ставка RUSFAR не пришла с сервером."
    );
    const sc = ms.sector_concentration_top20 || {};
    const sShare = sc.top_sector_share_pct !== null && sc.top_sector_share_pct !== undefined ? numOrNull(sc.top_sector_share_pct) : null;
    addMetricCard(
      breadthHost,
      "Концентрация сектора в фактор-топе",
      sShare !== null ? fmtDecShort(sShare, 0) + " % · " + String(sc.top_sector_ru || "—") : "н/д",
      "В топ-20 по фактору: " + String(sc.top_sector_count || 0) + " из " + String(sc.n_in_top || 0) + " в одном секторе",
      sShare !== null && sShare >= 25 ? "neg-text" : null,
      sShare !== null && sShare >= 25 ? "card-warn" : null,
      sc.note_ru || "Концентрация секторов не пришла с сервером."
    );
    const fo = ms.fund_overview;
    if (fo && fo.available) {
      const le = fo.live_exchange_meta || {};
      addMetricCard(
        breadthHost,
        "Фундамент + брокеры (confluence)",
        String(fo.confluence_count || 0) + " бумаг",
        "Ловушек LTM: " + String(fo.trap_flag_count || 0) + " · F≥медианы: " + String(fo.f_valid_count || 0) +
          " · live мер: " + (le.live_docs_present ? String(le.docs_in_window_count || 0) : "не загружены"),
        "pos-text",
        fo.confluence_count > 0 ? "card-pos" : "",
        fo.note_ru || "Срез фундамента и брокеров."
      );
    }
  }

  function renderSectorFundMedians(parent, ms) {
    const pools = ms.fund_peer_pool_summary;
    if (!Array.isArray(pools) || !pools.length) return;
    const det = el("details", "scanner-notes-details");
    det.appendChild(el("summary", null, "Медианы секторных пулов: пригодные P/E, P/B, EV/EBITDA, ROE, настроение брокеров и шум (перцентили LTM считаются внутри этих пулов) — открыть"));
    const rows = pools.map((p) => {
      return [
        String(p.peer_pool || "—") + " (" + String(p.n_tickers || 0) + ")",
        p.pe_median !== null && p.pe_median !== undefined ? fmtDecShort(p.pe_median, 2) + "× (n=" + String(p.pe_n) + ")" : "н/д",
        p.pb_median !== null && p.pb_median !== undefined ? fmtDecShort(p.pb_median, 2) + "× (n=" + String(p.pb_n) + ")" : "н/д",
        p.ev_median !== null && p.ev_median !== undefined ? fmtDecShort(p.ev_median, 2) + "× (n=" + String(p.ev_n) + ")" : "н/д",
        p.roe_median_pct !== null && p.roe_median_pct !== undefined ? fmtDecShort(p.roe_median_pct, 1) + "% (n=" + String(p.roe_n) + ")" : "н/д",
        p.mood_median !== null && p.mood_median !== undefined ? fmtDecShort(p.mood_median, 1) + " (n=" + String(p.mood_n) + ")" : "null",
        p.noise_median !== null && p.noise_median !== undefined ? fmtDecShort(p.noise_median, 1) : "н/д"
      ];
    });
    det.appendChild(buildRichTable(["Пул для перцентилей", "P/E медиана", "P/B медиана", "EV/EBITDA медиана", "ROE медиана", "Настроение M медиана", "Инфошум медиана"], rows));
    parent.appendChild(det);
  }

  function renderScannerRsAtrMap(mapHost, items, selectedTicker) {
    clearNode(mapHost);
    const pts = [];
    items.forEach((it) => {
      const x = numOrNull(it.rs_vs_mcftr_20d_pct);
      const y = numOrNull(it.atr14_pct);
      if (x !== null && y !== null) pts.push({ ticker: String(it.ticker), x: x, y: y, item: it });
    });
    if (!pts.length) {
      mapHost.appendChild(el("p", "empty-state", "Недостаточно истории (20 баров и ATR14) для построения карты RS × ATR."));
      return;
    }
    const W = 920;
    const H = 360;
    const left = 58;
    const right = 26;
    const top = 26;
    const bottom = 46;
    const pw = W - left - right;
    const ph = H - top - bottom;
    let maxAbsX = 5;
    let maxY = 3;
    pts.forEach((p) => {
      maxAbsX = Math.max(maxAbsX, Math.abs(p.x) * 1.12);
      maxY = Math.max(maxY, p.y * 1.12);
    });
    const xMin = -maxAbsX;
    const xMax = maxAbsX;
    const yMin = 0;
    const yMax = maxY;
    const spanX = xMax - xMin || 1;
    const spanY = yMax - yMin || 1;

    const svg = svgEl("svg", {
      viewBox: "0 0 " + W + " " + H,
      class: "scanner-rs-atr-svg",
      role: "img",
      "aria-label": "Карта относительной силы к MCFTR за 20 дней против волатильности ATR14 процент"
    });

    for (let i = 0; i <= 5; i += 1) {
      const xv = xMin + (spanX * i) / 5;
      const px = left + (pw * i) / 5;
      svg.appendChild(svgEl("line", { x1: px, y1: top, x2: px, y2: top + ph, class: "sc-grid-line" }));
      svg.appendChild(svgEl("text", { x: px, y: top + ph + 16, "text-anchor": "middle", class: "sc-axis-text" }, (xv > 0 ? "+" : "") + xv.toFixed(1)));
    }
    for (let j = 0; j <= 4; j += 1) {
      const yv = yMin + (spanY * j) / 4;
      const py = top + ph - (ph * j) / 4;
      svg.appendChild(svgEl("line", { x1: left, y1: py, x2: left + pw, y2: py, class: "sc-grid-line" }));
      svg.appendChild(svgEl("text", { x: left - 8, y: py + 4, "text-anchor": "end", class: "sc-axis-text" }, yv.toFixed(1)));
    }
    svg.appendChild(svgEl("line", { x1: left, y1: top + ph, x2: left + pw, y2: top + ph, class: "sc-axis-line" }));
    svg.appendChild(svgEl("line", { x1: left, y1: top, x2: left, y2: top + ph, class: "sc-axis-line" }));

    const zeroPx = left + ((0 - xMin) / spanX) * pw;
    svg.appendChild(svgEl("line", { x1: zeroPx, y1: top, x2: zeroPx, y2: top + ph, class: "sc-zero-line" }));
    const medY = scannerMedian(pts.map((p) => p.y));
    if (medY !== null) {
      const medPy = top + ((yMax - medY) / spanY) * ph;
      svg.appendChild(svgEl("line", { x1: left, y1: medPy, x2: left + pw, y2: medPy, class: "sc-med-line" }));
      svg.appendChild(svgEl("text", { x: left + pw - 4, y: medPy - 5, "text-anchor": "end", class: "sc-axis-text" }, "медиана ATR% " + medY.toFixed(2)));
    }

    svg.appendChild(svgEl("text", { x: left + 8, y: top + 15, class: "sc-quad-text" }, "Отстают от рынка (левая половина) · выше рынка (правая)"));
    svg.appendChild(svgEl("text", { x: left + pw / 2, y: H - 6, "text-anchor": "middle", class: "sc-axis-title" }, "Избыточная доходность к MCFTR за 20 баров, п.п. (акция скорректирована / MCFTR)"));
    svg.appendChild(svgEl("text", { x: 14, y: top - 8, class: "sc-axis-title" }, "ATR%"));

    pts.forEach((p) => {
      const cx = left + ((p.x - xMin) / spanX) * pw;
      const cy = top + ((yMax - p.y) / spanY) * ph;
      const isSel = p.ticker === selectedTicker;
      const cls = (p.x >= 0 ? "rs-atr-dot-up" : "rs-atr-dot-down") + (isSel ? " rs-atr-dot-selected" : "");
      const circle = svgEl("circle", { cx: cx.toFixed(1), cy: cy.toFixed(1), r: isSel ? 7 : 5, class: cls });
      const title = svgEl(
        "title",
        null,
        p.ticker + ": RS20 " + (p.x > 0 ? "+" : "") + p.x.toFixed(2) + " п.п., ATR " + p.y.toFixed(2) +
          "% · L " + String(p.item.long_score) + " / S " + String(p.item.short_score) +
          " · " + String(p.item.label_long_ru || "") + " — клик для открытия карточки"
      );
      circle.appendChild(title);
      circle.addEventListener("click", function () {
        selectScannerTicker(p.ticker, true);
      });
      svg.appendChild(circle);
    });

    const byX = pts.slice().sort((a, b) => b.x - a.x);
    const labelSet = [];
    byX.slice(0, 4).forEach((p) => labelSet.push(p));
    byX.slice(-4).forEach((p) => {
      if (!labelSet.some((q) => q.ticker === p.ticker)) labelSet.push(p);
    });
    const placedLabels = [];
    labelSet.forEach((p, idx) => {
      const cx = left + ((p.x - xMin) / spanX) * pw;
      const cy = top + ((yMax - p.y) / spanY) * ph;
      const offsets = [idx % 2 === 0 ? -10 : 14, idx % 2 === 0 ? 14 : -10, -22, 22];
      for (let k = 0; k < offsets.length; k += 1) {
        const lx = cx + 7;
        const ly = cy + offsets[k];
        const clash = placedLabels.some((q) => Math.abs(q[0] - lx) < 48 && Math.abs(q[1] - ly) < 13);
        if (!clash) {
          placedLabels.push([lx, ly]);
          svg.appendChild(svgEl("text", { x: lx, y: ly, class: "rs-atr-label" }, p.ticker));
          break;
        }
      }
    });

    mapHost.appendChild(svg);
  }

  function selectScannerTicker(ticker, shouldScroll) {
    state.scannerSelectedTicker = ticker ? String(ticker) : null;
    renderMarketScanner();
    ensureScannerItemDetail(state.scannerSelectedTicker);
    ensureFundCard(state.scannerSelectedTicker, false);
    if (shouldScroll) {
      const box = $("scanner-detail-box");
      if (box && typeof box.scrollIntoView === "function") {
        box.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
  }

  function renderScoreBlockCard(parent, title, score, labelRu, blocks, penPoints, penalties, vetoFlags, extraNote, cls) {
    const card = el("div", "scanner-score-card " + cls);
    card.appendChild(el("div", "metric-label", title));
    const valLine = el("div", "scanner-score-value", String(score) + " / 100");
    card.appendChild(valLine);
    const badgeCls = vetoFlags.length ? "badge badge-danger" : String(labelRu).indexOf("A:") === 0 ? "badge badge-ok" : String(labelRu).indexOf("B:") === 0 ? "badge badge-accent" : "badge badge-neutral";
    card.appendChild(el("span", badgeCls, labelRu));
    if (vetoFlags.length) {
      const ulV = el("ul", "scanner-mini-list");
      vetoFlags.forEach((v) => ulV.appendChild(el("li", null, "Вето: " + scannerVetoCodeRu(v))));
      card.appendChild(ulV);
    }
    if (blocks) {
      const ul = el("ul", "scanner-mini-list");
      ul.appendChild(el("li", null, "1. Тренд: " + String(blocks.trend || 0) + " / 30"));
      ul.appendChild(el("li", null, "2. Моментум и тайминг: " + String(blocks.momentum || 0) + " / 20"));
      ul.appendChild(el("li", null, "3. Локация и структура: " + String(blocks.location || 0) + " / 20"));
      ul.appendChild(el("li", null, "4. Объём и денежный поток: " + String(blocks.volume || 0) + " / 15"));
      ul.appendChild(el("li", null, "5. Рынок, RS и H1: " + String(blocks.market_sector_h1 || 0) + " / 15"));
      card.appendChild(ul);
    }
    card.appendChild(el("div", "scanner-ind-meta", "Штрафы суммарно: −" + String(penPoints || 0) + " (после суммирования базовых блоков, итог зажат в 0–100, при вето ≤ 45)."));
    if (penalties && penalties.length) {
      const ulP = el("ul", "scanner-mini-list");
      penalties.forEach((p) => {
        ulP.appendChild(el("li", null, String(p.points) + " · " + String(p.reason_ru)));
      });
      card.appendChild(ulP);
    }
    if (extraNote) card.appendChild(el("div", "scanner-ind-meta", extraNote));
    parent.appendChild(card);
  }

  function fmtPriceRub(v) {
    const n = numOrNull(v);
    if (n === null) return "—";
    return fmtDecShort(v, Math.abs(n) < 10 ? 4 : 2);
  }

  function appendScannerPlanTable(parent, plans) {
    const grid = el("div", "scanner-plan-grid");
    plans.forEach((pl) => {
      if (!pl) return;
      const card = el("div", "scanner-plan-card");
      const topRow = el("div", "scanner-plan-head");
      topRow.appendChild(el("strong", null, String(pl.entry_mode_ru || "План")));
      const stBadgeCls = pl.decision === "NO_TRADE" ? "badge badge-danger" : pl.decision === "WATCH" ? "badge badge-warn" : "badge badge-ok";
      topRow.appendChild(el("span", stBadgeCls, String(pl.decision_label_ru || pl.decision)));
      card.appendChild(topRow);

      const kv = el("div", "scanner-plan-kv");
      const items = [
        ["Вход-ориентир", pl.entry_ref !== null && pl.entry_ref !== undefined ? fmtPriceRub(pl.entry_ref) + " ₽" : "—"],
        ["Стоп", pl.stop_loss !== null && pl.stop_loss !== undefined ? fmtPriceRub(pl.stop_loss) + " ₽ (" + fmtDecShort(pl.stop_distance_atr, 2) + " ATR)" : "—"],
        ["Цель TP1", pl.tp1 !== null && pl.tp1 !== undefined ? fmtPriceRub(pl.tp1) + " ₽ (R:R " + fmtDecShort(pl.rr_to_tp1, 2) + ")" : "—"],
        ["Цель TP2", pl.tp2 !== null && pl.tp2 !== undefined ? fmtPriceRub(pl.tp2) + " ₽" : "—"],
        ["Размер позиции", String(pl.position_lots) + " лот (" + String(pl.position_shares) + " акц. по " + String(pl.lot_size) + ")"],
        ["Номинал позиции", fmtDecShort(pl.notional_rub, 0) + " ₽"],
        ["Эффективный риск", fmtDecShort(pl.effective_risk_rub, 0) + " ₽ (" + fmtDecShort(pl.effective_risk_pct_equity, 2) + " %)"]
      ];
      items.forEach((pair) => {
        const box = el("div", "scanner-plan-kv-item");
        box.appendChild(el("div", "scanner-plan-kv-label", pair[0]));
        box.appendChild(el("div", "scanner-plan-kv-val", pair[1]));
        kv.appendChild(box);
      });
      card.appendChild(kv);
      card.appendChild(el("div", "scanner-plan-reason", String(pl.reason_ru || "")));
      if (pl.target_source_ru) {
        card.appendChild(el("div", "scanner-ind-meta", "Источник цели: " + String(pl.target_source_ru) + ". " + String(pl.contour_note_ru || "")));
      }
      if (pl.cash_hurdle_compare_ru) {
        card.appendChild(el("div", "scanner-ind-meta", String(pl.cash_hurdle_compare_ru)));
      }
      grid.appendChild(card);
    });
    parent.appendChild(grid);
  }

  function renderFactorMoexBlock(parent, it) {
    const fm = it.factor_moex;
    if (!fm) return;
    const scoreTxt = fm.factor_score !== null && fm.factor_score !== undefined ? fmtDecShort(fm.factor_score, 1) : "н/д";
    const rankTxt = fm.factor_rank !== null && fm.factor_rank !== undefined ? "#" + String(fm.factor_rank) : "н/д";
    parent.appendChild(
      el(
        "div",
        "subsection-title",
        "Факторный ранг MOEX (кросс-секция): балл " + scoreTxt + " / 100 · место " + rankTxt + " из " + String(fm.eligible_n || 0) +
          " (всего в сечении " + String(fm.universe_n || 0) + ")"
      )
    );
    const kv = el("div", "scanner-plan-kv");
    const rows = [
      ["Моментум 21д / 126д / 252д", scannerSignedPct(fm.mom_21_pct, 1) + " / " + scannerSignedPct(fm.mom_126_pct, 1) + " / " + scannerSignedPct(fm.mom_252_pct, 1)],
      ["Дистанция до макс. года", scannerSignedPct(fm.high_252_dist_pct, 1)],
      ["Волатильность 20д (год., меньше — лучше)", scannerPct(fm.vol_20_ann_pct, 1)],
      ["Худший день за 20д (меньше минус — лучше)", scannerSignedPct(fm.min_ret_20_pct, 2)],
      ["5-дневный разворот (справочно, вес 0)", scannerSignedPct(fm.rev_5d_pct, 2)],
      ["Amihud (б.п. на 1 млн ₽ оборота)", fm.amihud_bps_per_mln !== null && fm.amihud_bps_per_mln !== undefined
        ? fmtDecShort(fm.amihud_bps_per_mln, 4) + " (точных дней " + String(fm.amihud_exact_days || 0) + "/20)"
        : "н/д (точных дней " + String(fm.amihud_exact_days || 0) + "/20)"]
    ];
    rows.forEach((pair) => {
      const box = el("div", "scanner-plan-kv-item");
      box.appendChild(el("div", "scanner-plan-kv-label", pair[0]));
      box.appendChild(el("div", "scanner-plan-kv-val", pair[1]));
      kv.appendChild(box);
    });
    parent.appendChild(kv);
    parent.appendChild(
      el(
        "p",
        "scope-note",
        "Баллы групп рангов (0–100): моментум " + (fm.mom_rank_0_100 !== null && fm.mom_rank_0_100 !== undefined ? fmtDecShort(fm.mom_rank_0_100, 1) : "н/д") +
          " · низкая волатильность " + (fm.lowvol_rank_0_100 !== null && fm.lowvol_rank_0_100 !== undefined ? fmtDecShort(fm.lowvol_rank_0_100, 1) : "н/д") +
          " · хвостовой запас " + (fm.tail_rank_0_100 !== null && fm.tail_rank_0_100 !== undefined ? fmtDecShort(fm.tail_rank_0_100, 1) : "н/д") + "."
      )
    );
    const msNote = state.contextData && state.contextData.market_scanner ? state.contextData.market_scanner.factor_methodology_ru : "";
    parent.appendChild(el("p", "scope-note", String(msNote || fm.note_ru || "")));
  }

  function fundBadgeClass(code) {
    if (code === "FUND_MOOD_CONFLUENCE") return "badge badge-ok";
    if (code === "EXCHANGE_STRESS" || code === "VALUE_TRAP_FLAG") return "badge badge-danger";
    if (code === "NOISE_WITHOUT_FUND" || code === "WEAK_FUND_AND_MOOD" || code === "LTM_ABOVE_MOOD") return "badge badge-warn";
    return "badge badge-neutral";
  }

  function appendFundKvGrid(card, pairs) {
    const kv = el("div", "scanner-plan-kv");
    pairs.forEach((pair) => {
      const box = el("div", "scanner-plan-kv-item");
      box.appendChild(el("div", "scanner-plan-kv-label", pair[0]));
      box.appendChild(el("div", "scanner-plan-kv-val", pair[1]));
      kv.appendChild(box);
    });
    card.appendChild(kv);
  }

  function renderFundCardBlock(parent, it) {
    const t = String(it.ticker || "").trim().toUpperCase();
    if (!t) return;
    const wrap = el("div", "sub-panel");
    wrap.appendChild(el("div", "subsection-title", "Фундамент МСФО, настроение брокеров, инфошум, меры биржи MOEX и дивиденды"));
    const fc = state.fundCardCache[t];
    if (!fc) {
      wrap.appendChild(el("p", "empty-state", state.fundCardLoading[t] ? "Загружаю карточку с сервера для " + t + "…" : "Готовлю загрузку карточки фундамента, брокеров и шума для " + t + "…"));
      parent.appendChild(wrap);
      ensureFundCard(t, false);
      return;
    }
    if (!fc.found) {
      wrap.appendChild(el("p", "scope-note", String(fc.load_error_ru || "Карточки фундамента для этого тикера нет в проверенном снимке — решение по TA и плану ниже, без домыслов фундамента.")));
      const btnRetry = el("button", "btn btn-small", "Повторить загрузку карточки");
      btnRetry.addEventListener("click", function () {
        ensureFundCard(t, true);
      });
      wrap.appendChild(btnRetry);
      parent.appendChild(wrap);
      return;
    }

    const reg = fc.fund_regime || {};
    const regLine = el("div", "scanner-plan-head");
    regLine.appendChild(el("span", fundBadgeClass(reg.code), String(reg.badge_ru || "Режим не определён")));
    regLine.appendChild(el("span", "badge badge-neutral", "снимок от " + String(fc.snapshot_as_of_date || "—")));
    wrap.appendChild(regLine);
    wrap.appendChild(el("p", "scope-note", "Основание режима: " + String(reg.reason_ru || "")));
    wrap.appendChild(el("p", "scope-note", String(fc.basis_note_ru || "")));

    const f = fc.fundamental || {};
    const m = fc.sentiment || {};
    const n = fc.noise_snapshot || {};
    const nr = n.regime_info || {};
    const ex = fc.exchange_measures_live || {};
    const exMeta = ex.meta || {};

    const grid = el("div", "scanner-plan-grid");

    const cFund = el("div", "scanner-plan-card");
    cFund.appendChild(el("div", "scanner-plan-head", "Фундамент МСФО (LTM)"));
    appendFundKvGrid(cFund, [
      ["Фундаментальный балл LTM", f.score !== null && f.score !== undefined ? fmtDecShort(f.score, 1) + " / 100" + (f.stale_now ? " (LTM старый — скрыт)" : "") : "null — " + String(f.null_reason || "не считается")],
      ["P/E пригодный", f.pe_usable_now ? fmtDecShort(f.pe_now, 2) + "×" : "н/д (исключён)"],
      ["EV/EBITDA пригодный", f.ev_usable_now ? fmtDecShort(f.ev_ebitda_now, 2) + "×" : "н/д (исключён)"],
      ["P/B пригодный", f.pb_usable_now ? fmtDecShort(f.pb_now, 2) + "×" : "н/д (исключён)"],
      ["ROE LTM", f.roe_ltm_pct !== null && f.roe_ltm_pct !== undefined ? fmtDecShort(f.roe_ltm_pct, 1) + " %" : "н/д"],
      ["ЧД / EBITDA", f.nd_ebitda !== null && f.nd_ebitda !== undefined ? fmtDecShort(f.nd_ebitda, 2) + "×" : "н/д"],
      ["Дивдоходность LTM (историч.)", f.div_ltm_yield_now_pct !== null && f.div_ltm_yield_now_pct !== undefined ? fmtDecShort(f.div_ltm_yield_now_pct, 2) + " %" : "н/д"],
      ["Период LTM / свежесть", String(f.ltm_period_end || "—") + (f.stale_now ? " — СТАРЫЙ (>210 дн.)" : " — свежий")]
    ]);
    const exclNotes = [];
    if (!f.pe_usable_now && f.pe_excl_reason) exclNotes.push("P/E: " + String(f.pe_excl_reason));
    if (!f.ev_usable_now && f.ev_excl_reason) exclNotes.push("EV/EBITDA: " + String(f.ev_excl_reason));
    if (exclNotes.length) cFund.appendChild(el("div", "scanner-ind-meta", exclNotes.join(" · ")));
    if (Array.isArray(f.trap_flags) && f.trap_flags.length) {
      const ulT = el("ul", "scanner-mini-list");
      f.trap_flags.forEach((tf) => ulT.appendChild(el("li", "neg-text", "Ловушка: " + String(tf))));
      cFund.appendChild(ulT);
    }
    if (fc.peer_pool_median) {
      const pm = fc.peer_pool_median;
      cFund.appendChild(el("div", "scanner-ind-meta", "Медиана пула «" + String(pm.peer_pool || "—") + "»: P/E " +
        (pm.pe_median !== null ? fmtDecShort(pm.pe_median, 2) : "н/д") + " (n=" + String(pm.pe_n || 0) + "), EV/EBITDA " +
        (pm.ev_median !== null ? fmtDecShort(pm.ev_median, 2) : "н/д") + " (n=" + String(pm.ev_n || 0) + "), ROE " +
        (pm.roe_median_pct !== null ? fmtDecShort(pm.roe_median_pct, 1) + "%" : "н/д")));
    }
    cFund.appendChild(el("div", "scanner-ind-meta", "Пул сравнения: " + String(fc.peer_pool_label || "—") + ". Покрытие весов скора: " + String(f.coverage_w_pct !== null && f.coverage_w_pct !== undefined ? f.coverage_w_pct + "%" : "—") + ". Дивдоходность LTM — прошлые выплаты, не прогноз."));
    grid.appendChild(cFund);

    const cMood = el("div", "scanner-plan-card");
    cMood.appendChild(el("div", "scanner-plan-head", "Настроение брокеров (не ДОХОДЪ)"));
    appendFundKvGrid(cMood, [
      ["Mood breadth-adjusted", m.mood_ba_now !== null && m.mood_ba_now !== undefined ? fmtDecShort(m.mood_ba_now, 2) + " / 100" : "null — мнений нет (не «нейтрально»)"],
      ["Перцентиль в топ-100", m.mood_pct_now !== null && m.mood_pct_now !== undefined ? fmtDecShort(m.mood_pct_now, 1) + " %" : "—"],
      ["Уверенность охвата", String(m.coverage_confidence || "none") + " · мнений " + String(m.n_views || 0)],
      ["Баланс мнений", "бычьи " + String(m.n_bull || 0) + " / нейтр. " + String(m.n_neutral || 0) + " / медвежьи " + String(m.n_bear || 0)],
      ["Медианная цель брокеров", m.target_med_rub !== null && m.target_med_rub !== undefined ? fmtPriceRub(m.target_med_rub) + " ₽" : "нет цели в RUB — балл по рейтингам"],
      ["Потенциал к цене ОС", m.pot_now_pct !== null && m.pot_now_pct !== undefined ? scannerSignedPct(m.pot_now_pct) : "—"],
      ["Дата базы мнений", String(m.base_date || "—") + (m.polarized ? " · ПОЛЯРИЗОВАНЫ" : "")],
      ["Открытые идеи MOEX (инстит.)", m.open_ideas_inst ? "открыто " + String(m.open_ideas_inst.n_open || 0) + ", на рост " + String(m.open_ideas_inst.n_growth || 0) + ", посл. идея " + String(m.open_ideas_inst.last_idea_date || "—") : "нет идей"]
    ]);
    if (m.polarized || Number(m.affiliate_n || 0) > 0) {
      const tags = el("div", null, "");
      if (m.polarized) tags.appendChild(el("span", "badge badge-warn", "Поляризованные оценки (сильный разброс)"));
      if (Number(m.affiliate_n || 0) > 0) tags.appendChild(el("span", "badge badge-neutral", "Аффилированных с эмитентом брокеров: " + String(m.affiliate_n)));
      cMood.appendChild(tags);
    }
    if (Array.isArray(m.views) && m.views.length) {
      const ulV = el("ul", "scanner-mini-list");
      m.views.slice(0, 4).forEach((v) => {
        const potTxt = v.pot_now_pct !== null && v.pot_now_pct !== undefined ? " (" + scannerSignedPct(v.pot_now_pct) + ")" : "";
        ulV.appendChild(el("li", null, String(v.broker || "—") + " · " + String(v.date || "—") + " · " + String(v.rating || "—") + (v.target_rub ? " · цель " + fmtPriceRub(v.target_rub) + " ₽" + potTxt : "")));
      });
      cMood.appendChild(ulV);
    }
    const dm = fc.dohod_model_separate || {};
    cMood.appendChild(el("div", "scanner-ind-meta", "Модель УК «ДОХОДЪ» (" + String(dm.model_date || "—") + ", не консенсус): DSI " +
      (dm.dsi !== null && dm.dsi !== undefined ? String(dm.dsi) : "н/д") + ", баллы из 20 — DCF " + String(dm.dcf || "—") +
      " / Value " + String(dm.value || "—") + " / DV " + String(dm.dv || "—") + " / SE " + String(dm.se !== null && dm.se !== undefined ? dm.se : "н/д") +
      " / Div " + String(dm.div || "—") + ". Прогноз дивидендов УК на 12 мес: " +
      (dm.fwd_div_12m_rub !== null && dm.fwd_div_12m_rub !== undefined ? fmtDecShort(dm.fwd_div_12m_rub, 2) + " ₽ (" + fmtDecShort(dm.fwd_div_12m_yield_ref_pct, 2) + "% к эталону) — модель, не решение ВОСА." : "н/д")));
    grid.appendChild(cMood);

    const cNoise = el("div", "scanner-plan-card");
    cNoise.appendChild(el("div", "scanner-plan-head", "Инфошум снимка и live меры MOEX"));
    appendFundKvGrid(cNoise, [
      ["Инфошум (снимок)", n.score !== null && n.score !== undefined ? fmtDecShort(n.score, 1) + " / 100" : "н/д"],
      ["Режим шума", String(nr.label_ru || "—")],
      ["Новостей 7д / 30д", String(n.news_7d !== undefined ? n.news_7d : "—") + " / " + String(n.news_30d !== undefined ? n.news_30d : "—")],
      ["Доля прямых заголовков", n.direct_share_pct !== null && n.direct_share_pct !== undefined ? fmtDecShort(n.direct_share_pct, 1) + " %" : "н/д"],
      ["Фунд. темы / микро-коммент.", (n.fund_topic_share_pct !== null && n.fund_topic_share_pct !== undefined ? fmtDecShort(n.fund_topic_share_pct, 1) + "%" : "н/д") + " / " + (n.mc_share_pct !== null && n.mc_share_pct !== undefined ? fmtDecShort(n.mc_share_pct, 1) + "%" : "н/д")],
      ["Live: дискретные аукционы / паузы", exMeta.live_docs_present ? String(ex.discrete_auctions_30d_n || 0) + " / " + String(ex.halts_30d_n || 0) : "нет live-данных"],
      ["Live: не-репо уведомления 30д", exMeta.live_docs_present ? String(ex.non_repo_30d_n || 0) + " шт. · вес " + fmtDecShort(ex.weighted_exchange_30d, 2) : "не загружены"],
      ["Live: недив. меры дестабилизации", exMeta.live_docs_present ? String(ex.non_div_destab_30d_n || 0) : "нет live-данных"]
    ]);
    if (!exMeta.live_docs_present) {
      cNoise.appendChild(el("div", "neg-text", "Live-уведомления MOEX ещё не загружены в БД — отсутствие счётчиков НЕ доказывает отсутствие мер биржи."));
    }
    if (nr.mc_note_ru) cNoise.appendChild(el("div", "scanner-ind-meta", String(nr.mc_note_ru)));
    if (Array.isArray(ex.top_notices_live) && ex.top_notices_live.length) {
      const ulE = el("ul", "scanner-mini-list");
      ex.top_notices_live.forEach((ev2) => {
        ulE.appendChild(el("li", null, String(ev2.date || "") + " · " + String(ev2.category_ru || "") + ": " + String(ev2.title || "")));
      });
      cNoise.appendChild(ulE);
    } else if (exMeta.live_docs_present) {
      cNoise.appendChild(el("div", "scanner-ind-meta", "За 30 дней значимых нерепо-уведомлений по этой бумаге не найдено (live ISS)."));
    }
    if (Array.isArray(n.top_news) && n.top_news.length) {
      const ulN = el("ul", "scanner-mini-list");
      n.top_news.slice(0, 3).forEach((nw) => {
        ulN.appendChild(el("li", null, "Новость " + String(nw.date || "—") + ": " + String(nw.title || "")));
      });
      cNoise.appendChild(ulN);
    }
    cNoise.appendChild(el("div", "scanner-ind-meta", "Инфошум — срез на дату пакета (" + String(fc.snapshot_as_of_date || "—") + ", окна 7/30 дней от неё), не поток live-новостей. Меры MOEX — официальный ISS /sitenews из БД (cron каждые 30 мин)."));
    grid.appendChild(cNoise);

    wrap.appendChild(grid);

    wrap.appendChild(el("div", "scanner-group-title", "Дивиденды: проверенный статус ВОСА (на дату снимка — не путать рекомендацию СД с решением акционеров)"));
    const divs = Array.isArray(fc.dividends_verified) ? fc.dividends_verified : [];
    if (!divs.length) {
      wrap.appendChild(el("p", "scope-note", "Проверенных ближайших выплат с подтверждённым статусом ВОСА в пакете нет. Это не гарантия отсутствия отсечки — сверяйте также дивидендный календарь БД выше."));
    } else {
      const dGrid = el("div", "scanner-plan-grid");
      divs.forEach((d) => {
        const dc = el("div", "scanner-plan-card");
        const dBadge = d.approval_code === "APPROVED" ? "badge badge-ok" : d.approval_code === "OTHER" ? "badge badge-neutral" : "badge badge-warn";
        const dh = el("div", "scanner-plan-head");
        dh.appendChild(el("strong", null, d.amount_rub !== null && d.amount_rub !== undefined ? fmtDecShort(d.amount_rub, 2) + " ₽ на акцию" : "Размер в пакете/тексте"));
        dh.appendChild(el("span", dBadge, String(d.approval_label_ru || d.approval_code || "Статус проверить")));
        dc.appendChild(dh);
        appendFundKvGrid(dc, [
          ["Дата ВОСА", String(d.vosa_date || "—")],
          ["Последний день покупки (расч. T+1)", String(d.last_buy_date || "—")],
          ["Дата реестра", String(d.reg_date || "—")],
          ["Код статуса", String(d.approval_code || "—")]
        ]);
        dc.appendChild(el("div", "scanner-plan-reason", String(d.status_text || "")));
        dGrid.appendChild(dc);
      });
      wrap.appendChild(dGrid);
    }

    const detF = el("details", "scanner-notes-details");
    detF.appendChild(el("summary", null, "Проверенные факты, риски, ближайшие события и правила интерпретации — открыть"));
    if (Array.isArray(fc.verified_facts) && fc.verified_facts.length) {
      detF.appendChild(el("div", "scanner-ind-meta", "Проверенные факты (первичные источники):"));
      const ulF = el("ul", "scanner-mini-list");
      fc.verified_facts.forEach((fx) => ulF.appendChild(el("li", null, String(fx.date || "") + " — " + String(fx.text || "") + (fx.url ? " [" + String(fx.url) + "]" : ""))));
      detF.appendChild(ulF);
    }
    if (Array.isArray(fc.risks) && fc.risks.length) {
      detF.appendChild(el("div", "scanner-ind-meta", "Риски:"));
      const ulR = el("ul", "scanner-mini-list");
      fc.risks.forEach((rk) => ulR.appendChild(el("li", null, String(rk))));
      detF.appendChild(ulR);
    }
    if (Array.isArray(fc.upcoming_events) && fc.upcoming_events.length) {
      detF.appendChild(el("div", "scanner-ind-meta", "Ближайшие события из календаря снимка:"));
      const ulEv = el("ul", "scanner-mini-list");
      fc.upcoming_events.forEach((ev3) => ulEv.appendChild(el("li", null, String(ev3.date || "") + " — " + String(ev3.title || ""))));
      detF.appendChild(ulEv);
    }
    if (Array.isArray(fc.guardrails_ru) && fc.guardrails_ru.length) {
      detF.appendChild(el("div", "scanner-ind-meta", "Правила интерпретации:"));
      const ulG = el("ul", "scanner-mini-list");
      fc.guardrails_ru.forEach((g) => ulG.appendChild(el("li", null, String(g))));
      detF.appendChild(ulG);
    }
    wrap.appendChild(detF);
    parent.appendChild(wrap);
  }

  function renderScannerDetail(detailHost, it) {
    clearNode(detailHost);
    if (!it) {
      detailHost.appendChild(el("p", "empty-state", "Нет бумаги для отображения в выбранном срезе."));
      return;
    }
    const head = el("div", "scanner-detail-head");
    head.appendChild(el("div", "subsection-title", String(it.ticker) + " — детальный разбор на закрытии основной сессии " + String(it.last_session_date || "")));
    head.appendChild(
      el(
        "div",
        null,
        "Цена ОС: " + fmtDecShort(it.price, 2) + " ₽ · день " + scannerSignedPct(it.change_1d_pct) +
          " · 5 баров " + scannerSignedPct(it.change_5d_pct) + " · 20 баров " + scannerSignedPct(it.change_20d_pct) +
          " · ATR14 " + scannerPct(it.atr14_pct) + " · средний оборот 20д " + fmtDecShort(it.adv_turnover_20d_mln_rub, 1) + " млн ₽/день"
      )
    );
    detailHost.appendChild(head);
    detailHost.appendChild(el("p", "scope-note", String(it.price_basis_ru || "") + ". " + String(it.turnover_basis_ru || "") + "."));
    detailHost.appendChild(
      el(
        "p",
        "scope-note",
        "Сектор: " + String(it.sector_ru || "прочее") + " (индекс MOEX " + String(it.sector_index_code || "—") + ", снимок " +
          String(it.sector_snapshot_date || "—") + ") · Записей дивидендов по эмитенту в БД: " +
          String(it.dividend_events_known_total !== undefined && it.dividend_events_known_total !== null ? it.dividend_events_known_total : "—") +
          ". " + String(it.dividend_source_status_ru || "")
      )
    );
    renderFundCardBlock(detailHost, it);
    renderFactorMoexBlock(detailHost, it);

    const conf = it.confluence || {};
    const scoreGrid = el("div", "scanner-score-grid");
    renderScoreBlockCard(
      scoreGrid,
      "Long — независимый балл согласия признаков (НЕ вероятность %)",
      it.long_score,
      String(it.label_long_ru || ""),
      conf.blocks_long,
      conf.penalty_long_points,
      conf.penalties_long,
      conf.long_veto_flags || [],
      "Метка A/B превращается в сценарий только при R:R ≥ 1,5 и триггере входа (см. план ниже).",
      "sc-l"
    );
    renderScoreBlockCard(
      scoreGrid,
      "SHORT — только аналитический эталон снижения (шорт в контуре запрещён)",
      it.short_score,
      String(it.label_short_ru || ""),
      conf.blocks_short,
      conf.penalty_short_points,
      conf.penalties_short,
      conf.short_veto_flags || [],
      it.plan_short && it.plan_short.short_disabled_ru ? String(it.plan_short.short_disabled_ru) : "",
      "sc-s"
    );
    detailHost.appendChild(scoreGrid);

    detailHost.appendChild(el("p", "scope-note", "Контекст сетапа: " + String(it.setup_hint_ru || "")));
    detailHost.appendChild(el("p", "scope-note", "Дивиденды: " + String(it.dividend_info_ru || "—")));
    if (it.summary_ru) detailHost.appendChild(el("p", "scope-note", "Сводная лента правил: " + String(it.summary_ru)));

    const notes = conf.notes_ru || [];
    if (notes.length) {
      const det = el("details", "scanner-notes-details");
      det.appendChild(el("summary", null, "Оговорки методологии и доступности данных (" + String(notes.length) + ") — открыть"));
      const ul = el("ul", "scanner-mini-list");
      notes.forEach((n) => ul.appendChild(el("li", null, String(n))));
      det.appendChild(ul);
      detailHost.appendChild(det);
    }

    const lv = it.levels || {};
    const supTxt = (lv.supports || []).map((x, i) => "S" + (i + 1) + " " + fmtDecShort(x, 2)).join(" · ") || "нет ближе 0,25 ATR";
    const resTxt = (lv.resistances || []).map((x, i) => "R" + (i + 1) + " " + fmtDecShort(x, 2)).join(" · ") || "открытое пространство выше";
    detailHost.appendChild(el("p", "scope-note", "Структурные уровни (свинги k=3, 120 баров, кластер 0,45 ATR): поддержки — " + supTxt + " | сопротивления — " + resTxt));

    const plLong = it.plan_long || {};
    const pAtL = plLong.at_close || {};
    detailHost.appendChild(
      el(
        "div",
        "subsection-title",
        "План LONG (условный, не рыночный ордер): эталонный капитал " + fmtDecShort(pAtL.equity_ref_rub, 0) + " ₽, риск " +
          fmtDecShort(pAtL.risk_pct_ref, 2) + " % на сделку, потолок номинала " + fmtDecShort(pAtL.max_pos_notional_pct_ref, 0) +
          " % позиции, лот = " + String(pAtL.lot_size || 1) + " акций. " + String(pAtL.contour_note_ru || "")
      )
    );
    appendScannerPlanTable(detailHost, [plLong.at_close, plLong.on_pullback]);

    const plShort = it.plan_short || {};
    detailHost.appendChild(el("div", "subsection-title", "Эталон SHORT (информационно — шорт в контуре запрещён): те же правила стопа и R:R для оценки риска падения"));
    appendScannerPlanTable(detailHost, [plShort.at_close, plShort.on_pullback]);

    detailHost.appendChild(
      el(
        "div",
        "subsection-title",
        "Библиотека всех 20 индикаторов (зелёная полоса — «в компактной сборке из 8», серая — «справочно, группа уже представлена» — антидублирование групп)"
      )
    );
    const groupsOrder = [
      ["trend", "Тренд"],
      ["oscillator", "Осцилляторы"],
      ["volume", "Объём и денежный поток"],
      ["volatility", "Волатильность и диапазон"],
      ["relative_strength", "Относительная сила к индексу"],
      ["market_breadth", "Ширина рынка"]
    ];
    const inds = Array.isArray(it.indicators) ? it.indicators.slice().sort((a, b) => Number(a.index) - Number(b.index)) : [];
    groupsOrder.forEach((g) => {
      const cardsInGroup = inds.filter((c) => c.group === g[0]);
      if (!cardsInGroup.length) return;
      detailHost.appendChild(el("div", "scanner-group-title", g[1] + " (" + String(cardsInGroup.length) + ")"));
      const grid = el("div", "scanner-ind-grid");
      cardsInGroup.forEach((c) => {
        const isEns = c.role_in_ensemble === "ensemble";
        const card = el("div", "scanner-ind-card" + (isEns ? " scanner-ind-ens" : ""));
        const title = el("div", "scanner-ind-title", "№" + String(c.index) + ". " + String(c.name_ru));
        title.appendChild(el("span", "scanner-role-badge " + (isEns ? "scanner-role-ens" : "scanner-role-ref"), isEns ? "В сборке" : "Справочно"));
        card.appendChild(title);
        card.appendChild(el("div", "scanner-ind-val", String(c.value_text_ru || "")));
        const tone = c.signal_tone === "up" ? "pos-text" : c.signal_tone === "down" ? "neg-text" : "muted";
        card.appendChild(el("div", tone, String(c.signal_ru || "")));
        card.appendChild(el("div", null, String(c.interpretation_ru || "")));
        if (c.role_reason_ru) card.appendChild(el("div", "scanner-ind-meta", String(c.role_reason_ru)));
        grid.appendChild(card);
      });
      detailHost.appendChild(grid);
    });
  }

  function scannerSortColumnMeta(colKey) {
    const map = {
      ticker: { label: "Тикер / дата / сектор", defaultDir: "asc" },
      price: { label: "Цена ОС", defaultDir: "desc" },
      change20: { label: "Ход (скорр.)", defaultDir: "desc" },
      adx: { label: "Тренд / ADX", defaultDir: "desc" },
      rsi: { label: "RSI(14)", defaultDir: "desc" },
      rvol: { label: "RVOL / CMF", defaultDir: "desc" },
      rs: { label: "RS к MCFTR 20д", defaultDir: "desc" },
      score_ls: { label: "Score L / S", defaultDir: "desc" },
      factor: { label: "Фактор MOEX", defaultDir: "asc" },
      label: { label: "Метка Long", defaultDir: "asc" }
    };
    return Object.prototype.hasOwnProperty.call(map, colKey) ? map[colKey] : null;
  }

  function toggleScannerSort(colKey, defaultDir) {
    if (state.scannerSortCol === colKey) {
      state.scannerSortDir = state.scannerSortDir === "asc" ? "desc" : "asc";
    } else {
      state.scannerSortCol = colKey;
      state.scannerSortDir = defaultDir === "asc" ? "asc" : "desc";
    }
    const sm = $("scanner-sort-mode");
    if (sm) sm.value = "";
    renderMarketScanner();
  }

  function buildScannerSortTh(colKey, label, defaultDir, hint) {
    const th = el("th");
    const isActive = state.scannerSortCol === colKey;
    th.setAttribute("aria-sort", isActive ? (state.scannerSortDir === "asc" ? "ascending" : "descending") : "none");
    const btn = el("button", "th-sort-btn");
    btn.type = "button";
    btn.setAttribute("data-sort-col", colKey);
    let title = String(hint || "") + " — ";
    if (isActive) {
      title += "сейчас " + (state.scannerSortDir === "asc" ? "по возрастанию; нажмите — по убыванию" : "по убыванию; нажмите — по возрастанию");
    } else {
      title += "нажмите для сортировки (" + (defaultDir === "asc" ? "по возрастанию" : "по убыванию") + ")";
    }
    btn.title = title;
    btn.setAttribute("aria-label", String(label) + ". " + title);
    btn.appendChild(el("span", null, label));
    const arrowCls = isActive ? "th-sort-arrow th-sort-arrow-active" : "th-sort-arrow";
    const arrowTxt = isActive ? (state.scannerSortDir === "asc" ? "↑" : "↓") : "↕";
    btn.appendChild(el("span", arrowCls, arrowTxt));
    btn.addEventListener("click", function () {
      toggleScannerSort(colKey, defaultDir);
    });
    th.appendChild(btn);
    return th;
  }

  function scannerLabelRank(it) {
    const lbl = String(it.label_long_ru || "");
    if (lbl.indexOf("A:") === 0) return 1;
    if (lbl.indexOf("B:") === 0) return 2;
    if (lbl.indexOf("WATCH") === 0) return 3;
    if (lbl.indexOf("Нет преимущества") === 0) return 4;
    return 5;
  }

  function scannerSortKey(it, col) {
    if (col === "price") return numOrNull(it.price);
    if (col === "change20") return numOrNull(it.change_20d_pct);
    if (col === "adx") return numOrNull(it.adx14);
    if (col === "rsi") return numOrNull(it.rsi14);
    if (col === "rvol") return numOrNull(it.volume_ratio_20d);
    if (col === "rs") return numOrNull(it.rs_vs_mcftr_20d_pct);
    if (col === "score_ls") return numOrNull(it.long_score);
    if (col === "factor") return it.factor_moex ? numOrNull(it.factor_moex.factor_rank) : null;
    if (col === "label") return scannerLabelRank(it);
    return null;
  }

  function compareScannerSortItems(a, b, col, dir) {
    if (col === "ticker") {
      const ct = String(a.ticker || "").localeCompare(String(b.ticker || ""));
      return dir === "asc" ? ct : -ct;
    }
    const va = scannerSortKey(a, col);
    const vb = scannerSortKey(b, col);
    const na = typeof va === "number" && isFinite(va);
    const nb = typeof vb === "number" && isFinite(vb);
    if (na && nb && va !== vb) {
      return dir === "asc" ? (va - vb) : (vb - va);
    }
    if (na && !nb) return -1;
    if (!na && nb) return 1;
    if (col === "change20") {
      const c5a = numOrNull(a.change_5d_pct);
      const c5b = numOrNull(b.change_5d_pct);
      const n5a = c5a === null ? 0 : c5a;
      const n5b = c5b === null ? 0 : c5b;
      if (n5a !== n5b) return n5b - n5a;
    }
    if (col === "factor") {
      const fsa = a.factor_moex ? numOrNull(a.factor_moex.factor_score) : null;
      const fsb = b.factor_moex ? numOrNull(b.factor_moex.factor_score) : null;
      const fa = fsa === null ? -1 : fsa;
      const fb = fsb === null ? -1 : fsb;
      if (fa !== fb) return fb - fa;
    }
    const sa = numOrNull(a.long_score);
    const sb = numOrNull(b.long_score);
    const la = sa === null ? -1 : sa;
    const lb = sb === null ? -1 : sb;
    if (la !== lb) return lb - la;
    return String(a.ticker || "").localeCompare(String(b.ticker || ""));
  }

  function renderMarketScanner() {
    const host = $("market-scanner-panel");
    const noteNode = $("market-scanner-note");
    const breadthHost = $("scanner-breadth-cards");
    const mapHost = $("scanner-rs-atr-map");
    const detailHost = $("scanner-detail-box");
    const tickerSel = $("scanner-ticker-select");
    if (!host || !noteNode || !breadthHost || !mapHost || !detailHost || !tickerSel) return;
    clearNode(host);
    clearNode(breadthHost);
    clearNode(mapHost);
    clearNode(detailHost);
    const ms = state.token && state.contextData ? state.contextData.market_scanner : null;
    if (!ms || !Array.isArray(ms.items)) {
      noteNode.textContent = state.token
        ? "Сканер рынка по контексту сейчас недоступен — обновите страницу позже (прежние строки скрыты)."
        : "Подключите токен — появится сканер топ-100 акций MOEX с библиотекой из 20 индикаторов.";
      breadthHost.appendChild(el("div", "empty-state cards-empty", "Ширина рынка скрыта: нет подтверждённого снимка от сервера."));
      mapHost.appendChild(el("p", "empty-state", "Карта скрыта: нет подтверждённого снимка."));
      detailHost.appendChild(el("p", "empty-state", "Карточка акции скрыта: нет подтверждённого снимка."));
      host.appendChild(el("p", "empty-state", "Строки сканера скрыты: нет подтверждённого снимка рынка от сервера."));
      clearNode(tickerSel);
      const opt0 = el("option", null, "— Лучшая в текущем срезе —");
      opt0.value = "";
      tickerSel.appendChild(opt0);
      return;
    }

    const mcftrTxt = ms.mcftr_change_5d_pct !== null && ms.mcftr_change_5d_pct !== undefined
      ? "MCFTR за 5 баров: " + fmtSignedDecShort(ms.mcftr_change_5d_pct, 2) + " %, за 20 баров: " + fmtSignedDecShort(ms.mcftr_change_20d_pct, 2) + " %. "
      : "MCFTR сейчас недоступен. ";
    noteNode.textContent =
      "Оценивается " + String(ms.tracked_count || 0) + " акций EQIN (целевой охват топ-" + String(ms.target_universe_size || 100) +
      " по обороту ОС; кандидатов в БД: " + String(ms.candidates_in_db || 0) + ", пропущено по разогреву: " + String(ms.skipped_warmup_count || 0) + "). " +
      mcftrTxt + (ms.universe_note_ru || "") +
      (ms.fund_overview && ms.fund_overview.available
        ? " Фундамент/брокеры — снимок от " + String(ms.fund_overview.as_of_date || "—") + " (confluence: " + String(ms.fund_overview.confluence_count || 0) +
          ", флагов ловушки: " + String(ms.fund_overview.trap_flag_count || 0) + "); меры биржи MOEX — " +
          (ms.fund_overview.live_exchange_meta && ms.fund_overview.live_exchange_meta.live_docs_present
            ? "LIVE из официальных уведомлений ISS в БД (обновление каждые 30 мин)."
            : "live-уведомления ещё не загружены в БД (нули live НЕ означают отсутствие мер!).")
        : "");

    renderScannerBreadthCards(breadthHost, ms);

    const mode = $("scanner-filter-mode").value;
    const filtered = ms.items.filter((it) => {
      if (mode === "liquid") return !(it.veto_flags && it.veto_flags.indexOf("LOW_LIQUIDITY") >= 0);
      if (mode === "setup_a") return String(it.label_long_ru || "").indexOf("A:") === 0;
      if (mode === "setup_ab") return String(it.label_long_ru || "").indexOf("A:") === 0 || String(it.label_long_ru || "").indexOf("B:") === 0;
      if (mode === "rs_up") return numOrNull(it.rs_vs_mcftr_20d_pct) !== null && Number(it.rs_vs_mcftr_20d_pct) > 0;
      if (mode === "uptrend") return it.trend_label_ru === "Тренд вверх";
      if (mode === "oversold") return numOrNull(it.rsi14) !== null && Number(it.rsi14) < 35;
      if (mode === "vol_spike") return numOrNull(it.volume_ratio_20d) !== null && Number(it.volume_ratio_20d) >= 1.3;
      if (mode === "squeeze") {
        const pct = numOrNull(it.bb_width_percentile);
        return it.squeeze_on === true || (pct !== null && pct < 20);
      }
      if (mode === "vetoed") return Array.isArray(it.veto_flags) && it.veto_flags.length > 0;
      if (mode === "div_verified") return Number(it.dividend_events_known_total || 0) > 0;
      if (mode === "fund_confluence") return Boolean(it.fund_sent && it.fund_sent.fund_regime && it.fund_sent.fund_regime.code === "FUND_MOOD_CONFLUENCE");
      if (mode === "no_exchange_stress") {
        if (!it.fund_sent || it.fund_sent.live_disc_30d === null || it.fund_sent.live_disc_30d === undefined) return true;
        return Number(it.fund_sent.live_disc_30d || 0) + Number(it.fund_sent.live_halt_30d || 0) === 0;
      }
      if (mode === "no_fund_trap") {
        if (!it.fund_sent || !it.fund_sent.available) return true;
        return !it.fund_sent.has_trap_flag;
      }
      return true;
    });

    const sortMode = $("scanner-sort-mode").value;
    if (state.scannerSortCol) {
      filtered.sort((a, b) => compareScannerSortItems(a, b, state.scannerSortCol, state.scannerSortDir));
    } else if (sortMode === "fund_score") {
      filtered.sort((a, b) => {
        const fa = a.fund_sent && a.fund_sent.fund_score !== null && a.fund_sent.fund_score !== undefined ? Number(a.fund_sent.fund_score) : -1;
        const fb = b.fund_sent && b.fund_sent.fund_score !== null && b.fund_sent.fund_score !== undefined ? Number(b.fund_sent.fund_score) : -1;
        if (fa !== fb) return fb - fa;
        return String(a.ticker).localeCompare(String(b.ticker));
      });
    } else if (sortMode === "mood_ba") {
      filtered.sort((a, b) => {
        const ma = a.fund_sent && a.fund_sent.mood_ba_now !== null && a.fund_sent.mood_ba_now !== undefined ? Number(a.fund_sent.mood_ba_now) : -1;
        const mb = b.fund_sent && b.fund_sent.mood_ba_now !== null && b.fund_sent.mood_ba_now !== undefined ? Number(b.fund_sent.mood_ba_now) : -1;
        if (ma !== mb) return mb - ma;
        return String(a.ticker).localeCompare(String(b.ticker));
      });
    } else if (sortMode === "noise_low") {
      filtered.sort((a, b) => {
        const na = a.fund_sent && a.fund_sent.noise_score_snap !== null && a.fund_sent.noise_score_snap !== undefined ? Number(a.fund_sent.noise_score_snap) : 1000000;
        const nb = b.fund_sent && b.fund_sent.noise_score_snap !== null && b.fund_sent.noise_score_snap !== undefined ? Number(b.fund_sent.noise_score_snap) : 1000000;
        if (na !== nb) return na - nb;
        return String(a.ticker).localeCompare(String(b.ticker));
      });
    } else if (sortMode === "factor_moex") {
      filtered.sort((a, b) => {
        const fa = a.factor_moex && a.factor_moex.factor_rank !== null && a.factor_moex.factor_rank !== undefined ? Number(a.factor_moex.factor_rank) : 1000000;
        const fb = b.factor_moex && b.factor_moex.factor_rank !== null && b.factor_moex.factor_rank !== undefined ? Number(b.factor_moex.factor_rank) : 1000000;
        if (fa !== fb) return fa - fb;
        return String(a.ticker).localeCompare(String(b.ticker));
      });
    } else if (sortMode === "sector") {
      filtered.sort((a, b) => {
        const sa = String(a.sector_ru || "прочее");
        const sb = String(b.sector_ru || "прочее");
        if (sa !== sb) return sa.localeCompare(sb, "ru");
        const fa = a.factor_moex && a.factor_moex.factor_rank !== null && a.factor_moex.factor_rank !== undefined ? Number(a.factor_moex.factor_rank) : 1000000;
        const fb = b.factor_moex && b.factor_moex.factor_rank !== null && b.factor_moex.factor_rank !== undefined ? Number(b.factor_moex.factor_rank) : 1000000;
        return fa - fb;
      });
    }

    clearNode(tickerSel);
    const defaultOpt = el("option", null, "— Лучшая в текущем срезе (" + String(filtered.length) + ") —");
    defaultOpt.value = "";
    tickerSel.appendChild(defaultOpt);
    ms.items.forEach((it) => {
      const o = el("option", null, String(it.ticker) + " · L " + String(it.long_score) + " / S " + String(it.short_score));
      o.value = String(it.ticker);
      tickerSel.appendChild(o);
    });

    const wanted = state.scannerSelectedTicker && ms.items.some((x) => String(x.ticker) === state.scannerSelectedTicker)
      ? state.scannerSelectedTicker
      : null;
    if (!wanted && state.scannerSelectedTicker) state.scannerSelectedTicker = null;
    const selectedTicker = wanted || (filtered.length ? String(filtered[0].ticker) : (ms.items.length ? String(ms.items[0].ticker) : null));
    tickerSel.value = wanted || "";

    renderScannerRsAtrMap(mapHost, ms.items, selectedTicker);

    if (filtered.length === 0) {
      host.appendChild(el("p", "empty-state", "Под выбранный срез сейчас ни одна акция не попадает — это честный фильтр, а не сбой сканера. Карточка первой бумаги списка показана ниже."));
      const firstItem = ms.items.length ? ms.items[0] : null;
      renderScannerDetail(detailHost, firstItem);
      return;
    }

    const rows = filtered.map((it) => {
      const tCell = el("div");
      tCell.appendChild(el("strong", null, String(it.ticker)));
      if (String(it.ticker) === selectedTicker) tCell.appendChild(el("span", "badge badge-accent", " выбрана"));
      tCell.appendChild(el("div", "muted", String(it.last_session_date || "") + " · " + String(it.sector_ru || "прочее")));

      const chgCell = el("div");
      chgCell.appendChild(el("div", null, "5д: " + scannerSignedPct(it.change_5d_pct)));
      chgCell.appendChild(el("div", "muted", "20д: " + scannerSignedPct(it.change_20d_pct)));

      const trCell = el("div");
      trCell.appendChild(el("div", null, String(it.trend_label_ru || "—")));
      trCell.appendChild(el("div", "muted", "ADX " + (it.adx14 !== null && it.adx14 !== undefined ? fmtDecShort(it.adx14, 1) : "—")));

      const rsiCell = it.rsi14 !== null && it.rsi14 !== undefined ? fmtDecShort(it.rsi14, 1) : "—";
      const volCell = el("div");
      volCell.appendChild(el("div", null, it.volume_ratio_20d !== null && it.volume_ratio_20d !== undefined ? fmtDecShort(it.volume_ratio_20d, 2) + "×" : "—"));
      volCell.appendChild(el("div", "muted", it.cmf20 !== null && it.cmf20 !== undefined ? "CMF " + fmtSignedDecShort(it.cmf20, 3) : "CMF —"));

      const rsCell = it.rs_vs_mcftr_20d_pct !== null && it.rs_vs_mcftr_20d_pct !== undefined ? fmtSignedDecShort(it.rs_vs_mcftr_20d_pct, 2) + " п.п." : "—";

      const scoreCell = el("div");
      scoreCell.appendChild(el("strong", null, "L " + String(it.long_score) + " / S " + String(it.short_score)));
      const advN = numOrNull(it.adv_turnover_20d_mln_rub);
      scoreCell.appendChild(el("div", "muted", advN !== null ? "оборот " + String(Math.round(advN)) + " млн ₽" : "оборот н/д"));

      const labelCell = el("div");
      labelCell.appendChild(el("div", null, String(it.label_long_ru || "—")));
      if (it.veto_flags && it.veto_flags.length) labelCell.appendChild(el("span", "badge badge-danger", "вето: " + String(it.veto_flags.length)));
      else if (it.setup_hint_code) labelCell.appendChild(el("span", "badge badge-neutral", String(it.setup_hint_code) + " D1"));
      if (Number(it.dividend_events_known_total || 0) === 0) labelCell.appendChild(el("span", "badge badge-warn", "див. фид пуст"));
      if (it.fund_sent && it.fund_sent.available) {
        const fs = it.fund_sent;
        labelCell.appendChild(el("div", "muted", "F " + (fs.fund_score !== null && fs.fund_score !== undefined ? fmtDecShort(fs.fund_score, 1) : "н/д") +
          " · M " + (fs.mood_ba_now !== null && fs.mood_ba_now !== undefined ? fmtDecShort(fs.mood_ba_now, 1) : "null") +
          " · шум " + (fs.noise_score_snap !== null && fs.noise_score_snap !== undefined ? fmtDecShort(fs.noise_score_snap, 0) : "—")));
        if (fs.fund_regime) labelCell.appendChild(el("span", fundBadgeClass(fs.fund_regime.code), String(fs.fund_regime.badge_ru || "")));
      }

      const fCell = el("div");
      if (it.factor_moex && it.factor_moex.factor_rank !== null && it.factor_moex.factor_rank !== undefined) {
        fCell.appendChild(el("strong", null, "#" + String(it.factor_moex.factor_rank)));
        fCell.appendChild(el("div", "muted", "балл " + fmtDecShort(it.factor_moex.factor_score, 1)));
      } else {
        fCell.appendChild(el("span", "muted", "н/д"));
      }

      const btn = el("button", "btn btn-small", "ТА и план");
      const tickerForClick = String(it.ticker);
      btn.addEventListener("click", function () {
        selectScannerTicker(tickerForClick, true);
      });

      return [
        tCell,
        fmtPriceRub(it.price) + " ₽",
        chgCell,
        trCell,
        rsiCell,
        volCell,
        rsCell,
        scoreCell,
        fCell,
        labelCell,
        btn
      ];
    });
    if (state.scannerSortCol) {
      const activeMeta = scannerSortColumnMeta(state.scannerSortCol);
      const dirTxt = state.scannerSortDir === "asc" ? "по возрастанию" : "по убыванию";
      host.appendChild(
        el(
          "p",
          "scope-note",
          "Сортировка таблицы по колонке «" + (activeMeta ? activeMeta.label : String(state.scannerSortCol)) + "» (" + dirTxt +
            "). Клик по этому заголовку меняет направление, клик по другому заголовку сортирует по нему. Режимы из списка «Сортировка» выше сбрасывают сортировку по колонке."
        )
      );
    }
    const headerNodes = [
      buildScannerSortTh("ticker", "Тикер / дата / сектор", "asc", "Сортировка по тикеру (A→Я / Я→A)"),
      buildScannerSortTh("price", "Цена ОС", "desc", "Сортировка по цене закрытия основной сессии"),
      buildScannerSortTh("change20", "Ход (скорр.)", "desc", "Сортировка по ходу за 20 баров на скорректированном ряде (при равенстве — за 5 баров)"),
      buildScannerSortTh("adx", "Тренд / ADX", "desc", "Сортировка по силе тренда ADX(14)"),
      buildScannerSortTh("rsi", "RSI(14)", "desc", "Сортировка по RSI(14) — при переключении на возрастание перепроданные будут сверху"),
      buildScannerSortTh("rvol", "RVOL / CMF", "desc", "Сортировка по относительному объёму RVOL к норме 20 дней"),
      buildScannerSortTh("rs", "RS к MCFTR 20д", "desc", "Сортировка по относительной силе к MCFTR за 20 баров (п.п.)"),
      buildScannerSortTh("score_ls", "Score L / S", "desc", "Сортировка по баллу Long (при равенстве — по Short)"),
      buildScannerSortTh("factor", "Фактор MOEX", "asc", "Сортировка по факторному месту MOEX (по умолчанию №1 сверху)"),
      buildScannerSortTh("label", "Метка Long", "asc", "Сортировка по классу метки Long (A → B → WATCH → нет преимущества → вето)"),
      "Карточка"
    ];
    host.appendChild(buildRichTable(headerNodes, rows));

    renderSectorFundMedians(host, ms);

    const selItem = ms.items.find((x) => String(x.ticker) === selectedTicker) || filtered[0];
    renderScannerDetail(detailHost, selItem);
  }

  async function loadSignals() {
    if (!state.token) return false;
    try {
      const data = await apiGet("/internal/v1/analytics/signals", currentFiltersForSignals());
      state.signalsItems = data.items || [];
      state.signalsTotal = data.total || 0;
      state.signalsHasMore = Boolean(data.has_more);
      state.signalsBasis = data.entry_basis_summary || null;
      setAlert($("signals-error"), null);
      renderSignalsTable(data.as_of);
      renderSignalsBasisSummary();
      return true;
    } catch (err) {
      state.signalsBasis = null;
      setAlert($("signals-error"), describeApiError(err), errorKind(err));
      singleRowMessage(
        $("signals-tbody"),
        6,
        "Список сигналов не обновлён из-за ошибки источника (см. предупреждение выше). Это НЕ «сигналов нет»."
      );
      clearNode($("signals-basis-summary"));
      $("signals-basis-summary").appendChild(
        el("p", "empty-state", "Сводка по основаниям скрыта: сервер не подтвердил согласованный снимок сигналов (прежние числа не оставляются на экране).")
      );
      $("signals-total-badge").textContent = "источник недоступен";
      $("signals-page-info").textContent = "данные не получены";
      return false;
    }
  }

  function renderSignalsTable(asOf) {
    const tbody = $("signals-tbody");
    $("signals-total-badge").textContent = "total: " + String(state.signalsTotal);
    const from = state.signalsTotal > 0 ? state.signalsOffset + 1 : 0;
    const to = state.signalsOffset + state.signalsItems.length;
    $("signals-page-info").textContent =
      "Строки " + from + "–" + to + " из " + state.signalsTotal + " · offset " + state.signalsOffset;
    $("btn-sig-prev").disabled = state.signalsOffset <= 0;
    $("btn-sig-next").disabled = !state.signalsHasMore;

    if (state.signalsItems.length === 0) {
      singleRowMessage(
        tbody,
        6,
        "Нет сигналов по выбранным фильтрам (total = 0) на снимке as_of " + (asOf || "—") + "."
      );
      return;
    }

    clearNode(tbody);
    state.signalsItems.forEach((item) => {
      const tr = el("tr");
      if (item.signal_id === state.selectedSignalId) tr.classList.add("row-selected");
      if (state.linkedSignalIds.indexOf(item.signal_id) >= 0) tr.classList.add("row-linked");

      const tdOpen = el("td");
      const openBtn = el("button", "btn btn-small", "Открыть");
      openBtn.type = "button";
      openBtn.setAttribute("aria-label", "Открыть сигнал " + item.ticker + " " + item.signal_id);
      openBtn.addEventListener("click", function () {
        selectSignal(item, true);
      });
      tdOpen.appendChild(openBtn);
      const shortId = el("div", "code-mono", item.signal_id.slice(0, 8) + "…");
      shortId.title = item.signal_id;
      tdOpen.appendChild(shortId);
      tr.appendChild(tdOpen);

      const tdDir = el("td");
      const dirClass =
        item.direction === "LONG"
          ? "badge-accent"
          : item.direction === "SHORT"
          ? "badge-danger"
          : "badge-neutral";
      const rat = item.rationale || null;
      const opShort = rat && rat.action_short_ru ? rat.action_short_ru : item.direction;
      const opBadge = makeBadge(opShort, dirClass);
      opBadge.title = (rat && rat.direction_label_ru ? rat.direction_label_ru : item.direction) + " (код: " + item.direction + ")";
      tdDir.appendChild(opBadge);
      tdDir.appendChild(el("div", null, item.ticker + " · " + item.class_code));
      if (rat && rat.basis_label) {
        const bDiv = el("div", "rationale-cell", "Основание: " + rat.basis_label);
        bDiv.title = rat.text_ru || rat.basis_label;
        tdDir.appendChild(bDiv);
      }
      tdDir.appendChild(el("div", "muted", "код: " + item.direction + " · " + (item.source || "—")));
      tr.appendChild(tdDir);

      const tdTime = el("td");
      const genDiv = el("div", null, fmtTimeShortMsk(item.generated_at));
      genDiv.title = "МСК: " + fmtIsoMsk(item.generated_at) + " · UTC: " + item.generated_at;
      tdTime.appendChild(genDiv);
      const expDiv = el("div", "muted", "TTL до " + fmtTimeShortMsk(item.valid_until));
      expDiv.title = "UTC valid_until: " + item.valid_until;
      tdTime.appendChild(expDiv);
      tdTime.appendChild(
        makeBadge(item.is_active ? "активен по TTL" : "TTL истёк", item.is_active ? "badge-accent" : "badge-neutral")
      );
      tr.appendChild(tdTime);

      const tdPrice = el("td");
      const refDiv = el("div", null, "опора: " + fmtPriceClean(item.ref_price));
      refDiv.title = "Точный ref_price (Decimal): " + item.ref_price;
      tdPrice.appendChild(refDiv);
      if (item.max_entry_price !== null && item.max_entry_price !== undefined) {
        const capDiv = el("div", null, "cap: " + fmtPriceClean(item.max_entry_price));
        capDiv.title = "Точный max_entry_price: " + item.max_entry_price;
        tdPrice.appendChild(capDiv);
      }
      if (item.min_entry_price !== null && item.min_entry_price !== undefined) {
        const minDiv = el("div", null, "min: " + fmtPriceClean(item.min_entry_price));
        minDiv.title = "Точный min_entry_price: " + item.min_entry_price;
        tdPrice.appendChild(minDiv);
      }
      if (item.invalidation_price !== null && item.invalidation_price !== undefined) {
        const invDiv = el("div", "muted", "инв.: " + fmtPriceClean(item.invalidation_price));
        invDiv.title = "Точный invalidation_price (Decimal): " + item.invalidation_price;
        tdPrice.appendChild(invDiv);
      }
      tr.appendChild(tdPrice);

      const tdStage = el("td");
      tdStage.appendChild(makeBadge(item.funnel_stage || "—", item.funnel_stage === "FILLED" ? "badge-accent" : "badge-neutral"));
      tdStage.appendChild(el("div", "muted", "заявка: " + (item.latest_order_status || "нет")));
      tdStage.appendChild(
        el("div", "muted", "risk: " + (item.risk_approved === true ? "одобрен" : item.risk_approved === false ? "отклонён" : "—"))
      );
      if (state.linkedSignalIds.indexOf(item.signal_id) >= 0) {
        tdStage.appendChild(makeBadge("связан с выбранной сделкой", "badge-accent"));
      }
      tr.appendChild(tdStage);

      const tdOutcome = el("td");
      if (item.was_executed === true) {
        const pnlDiv = el("div", pnlTextClass(item.outcome_realized_pnl_rub), "реал.: " + fmtSignedRub(item.outcome_realized_pnl_rub));
        pnlDiv.title = "Реализованный PnL из signal_outcomes (строка Decimal)";
        tdOutcome.appendChild(pnlDiv);
      } else if (item.was_executed === false) {
        tdOutcome.appendChild(
          el("div", null, "не исполнен · реал.: " + (item.outcome_realized_pnl_rub !== null ? fmtRub(item.outcome_realized_pnl_rub) : "—"))
        );
      } else {
        tdOutcome.appendChild(el("div", null, "горизонт не оценён"));
      }
      if (item.hypothetical_return_bps !== null && item.hypothetical_return_bps !== undefined) {
        const hyp = el("div", "muted", "контрфакт.: " + fmtDec(item.hypothetical_return_bps) + " б.п. (не PnL)");
        hyp.title = "hypothetical_return_bps — контрфактический результат по окну, не реальный PnL";
        tdOutcome.appendChild(hyp);
      }
      tdOutcome.appendChild(el("div", "muted", "fills: " + String(item.fills_count)));
      tr.appendChild(tdOutcome);

      tbody.appendChild(tr);
    });
  }

  async function selectSignal(item, linkTrades) {
    state.selectedSignalId = item.signal_id;
    state.selectedSignalItem = item;
    renderSignalsTable(item.as_of || null);

    try {
      const chain = await apiGet("/internal/v1/analytics/signals/" + encodeURIComponent(item.signal_id));
      state.selectedChain = chain;
      setAlert($("signals-error"), null);
      renderSignalDetail();
      await loadBars(item.instrument_uid);
    } catch (err) {
      setAlert($("signals-error"), describeApiError(err), errorKind(err));
      const box = $("signal-detail");
      clearNode(box);
      box.appendChild(el("p", "empty-state", describeApiError(err)));
    }

    if (linkTrades) {
      state.linkedSignalFilter = item.signal_id;
      state.tradesOffset = 0;
      renderLinkedChip();
      if (accountIdValue()) {
        await loadTrades();
      } else {
        setAlert(
          $("trades-error"),
          "Связь с сигналом установлена. Введите account_id и нажмите «Применить счёт», чтобы сервер отобрал сделки этого сигнала.",
          "info"
        );
      }
    }
  }

  async function openSignalById(signalId) {
    try {
      const chain = await apiGet("/internal/v1/analytics/signals/" + encodeURIComponent(signalId));
      const orders = chain.orders || [];
      const decisions = chain.risk_decisions || [];
      const lastOrder = orders.length ? orders[orders.length - 1] : null;
      const lastDecision = decisions.length ? decisions[decisions.length - 1] : null;
      const s = chain.signal;
      const normalized = Object.assign({}, s, {
        risk_approved: lastDecision ? lastDecision.approved : null,
        rule_codes: lastDecision ? lastDecision.rule_codes : [],
        latest_order_status: lastOrder ? lastOrder.status : null,
        fills_count: (chain.fills || []).length,
        funnel_stage: (chain.fills || []).length > 0 ? "FILLED" : !lastDecision ? "NO_RISK_DECISION" : !lastDecision.approved ? "RISK_REJECTED" : orders.length ? "ORDER_WITHOUT_FILL" : "APPROVED_NO_INTENT",
        was_executed: chain.outcome ? chain.outcome.was_executed : null,
        outcome_realized_pnl_rub: chain.outcome ? chain.outcome.realized_pnl_rub : null,
        hypothetical_return_bps: chain.outcome ? chain.outcome.hypothetical_return_bps : null,
        is_active: chain.is_active,
      });
      await selectSignal(normalized, false);
      switchTab("signals");
      setAlert(
        $("global-banner"),
        "Открыта карточка связанного сигнала " + signalId + " на вкладке «Визуальные сигналы». Фильтр реестра сделок не изменялся.",
        "info"
      );
    } catch (err) {
      setAlert($("global-banner"), describeApiError(err), "danger");
    }
  }

  function renderSignalDetail() {
    const box = $("signal-detail");
    clearNode(box);
    const chain = state.selectedChain;
    if (!chain || !chain.signal) {
      box.appendChild(el("p", "empty-state", "Сигнал не выбран."));
      return;
    }
    const s = chain.signal;
    const head = el("div", "chart-meta-line");
    head.appendChild(el("strong", null, "Карточка сигнала: " + s.ticker + " · " + s.class_code + " · " + s.direction));
    head.appendChild(makeBadge(chain.is_active ? "Активен по TTL (серверное as_of)" : "TTL истёк", chain.is_active ? "badge-accent" : "badge-neutral"));
    box.appendChild(head);

    const idLine = el("div", "kv-item");
    idLine.appendChild(el("span", "kv-key", "signal_id:"));
    idLine.appendChild(mono(s.signal_id));
    box.appendChild(idLine);

    const kv = el("div", "kv-grid");
    [
      kvItem("Стратегия / источник", (s.strategy_id || "") + " / " + (s.source || "")),
      kvItem("generated_at (UTC)", s.generated_at),
      kvItem("generated_at (МСК)", fmtIsoMsk(s.generated_at)),
      kvItem("data_asof (UTC)", s.data_asof),
      kvItem("valid_until (UTC)", s.valid_until),
      kvItem("horizon_seconds", String(s.horizon_seconds)),
      kvItem("ref_price", fmtDec(s.ref_price), s.ref_price),
      kvItem("max_entry_price", s.max_entry_price !== null ? fmtDec(s.max_entry_price) : "—", s.max_entry_price || ""),
      kvItem("min_entry_price", s.min_entry_price !== null ? fmtDec(s.min_entry_price) : "—", s.min_entry_price || ""),
      kvItem("invalidation_price", s.invalidation_price !== null ? fmtDec(s.invalidation_price) : "—", s.invalidation_price || ""),
      kvItem("risk_budget_rub", fmtRub(s.risk_budget_rub), s.risk_budget_rub),
      kvItem("as_of цепочки (UTC)", chain.as_of),
    ].forEach((node) => kv.appendChild(node));
    box.appendChild(kv);

    const sr = chain.signal_rationale || (state.selectedSignalItem && state.selectedSignalItem.rationale) || null;
    const basisCard = el("div", "basis-card");
    basisCard.appendChild(el("div", "subsection-title", "Основание сигнала — на основании чего сформирована идея"));
    const opRow = el("div", "chart-meta-line");
    if (sr && sr.action_short_ru) {
      opRow.appendChild(makeBadge("Операция: " + sr.action_short_ru, s.direction === "LONG" ? "badge-accent" : "badge-neutral"));
    }
    if (sr && sr.basis_label) {
      opRow.appendChild(makeBadge(sr.basis_label, "badge-accent"));
    }
    basisCard.appendChild(opRow);
    basisCard.appendChild(
      el(
        "p",
        null,
        sr && sr.text_ru
          ? sr.text_ru
          : s.invalidation_note || "Текстовое пояснение основания в сигнале не записано (поле invalidation_note пустое)."
      )
    );
    basisCard.appendChild(
      el(
        "div",
        "muted",
        "Уровень инвалидации / риск-выход: " +
          (s.invalidation_price !== null && s.invalidation_price !== undefined ? fmtDec(s.invalidation_price) + " ₽" : "—") +
          " · горизонт сценария: " +
          fmtDuration(s.horizon_seconds)
      )
    );
    box.appendChild(basisCard);

    if (s.invalidation_note) {
      const invNote = el("p", "scope-note");
      invNote.appendChild(el("strong", null, "Пояснение инвалидации: "));
      invNote.appendChild(el("span", null, s.invalidation_note));
      box.appendChild(invNote);
    }

    if (Array.isArray(s.evidence_refs) && s.evidence_refs.length > 0) {
      const evWrap = el("div");
      evWrap.appendChild(el("span", "kv-key", "evidence_refs (ID доказательств):"));
      const list = el("div", "link-list");
      s.evidence_refs.forEach((ref) => {
        list.appendChild(el("code", "badge badge-neutral code-mono", String(ref)));
      });
      evWrap.appendChild(list);
      box.appendChild(evWrap);
    }

    box.appendChild(el("div", "subsection-title", "Решения Risk Kernel (" + (chain.risk_decisions || []).length + ")"));
    if (!chain.risk_decisions || chain.risk_decisions.length === 0) {
      box.appendChild(el("p", "empty-state", "Решений Risk Kernel по этому сигналу в БД нет."));
    } else {
      chain.risk_decisions.forEach((d) => {
        const line = el("div", "kv-item");
        line.appendChild(
          makeBadge(d.approved ? "APPROVED" : "VETO / REJECTED", d.approved ? "badge-accent" : "badge-danger")
        );
        line.appendChild(
          el(
            "span",
            null,
            " qty_lots=" +
              d.qty_lots +
              ", limit=" +
              (d.limit_price !== null ? d.limit_price : "—") +
              ", effect=" +
              (d.position_effect || "—") +
              ", autonomy=" +
              d.autonomy +
              ", kill_switch=" +
              d.kill_switch +
              " · "
          )
        );
        line.appendChild(el("span", "code-mono", "rule_codes: [" + (d.rule_codes || []).join(", ") + "]"));
        const dt = el("div", "muted", fmtIsoMsk(d.decided_at));
        dt.title = "UTC: " + d.decided_at;
        line.appendChild(dt);
        box.appendChild(line);
      });
    }

    box.appendChild(el("div", "subsection-title", "Заявки OMS (" + (chain.orders || []).length + ")"));
    if (!chain.order_intents || chain.order_intents.length === 0) {
      box.appendChild(
        el(
          "p",
          "empty-state",
          "order_intents отсутствуют — ордер не отправлялся в OMS (причина выше: veto риска, отсутствие подтверждения L2 или истечение TTL)."
        )
      );
    } else if (!chain.orders || chain.orders.length === 0) {
      box.appendChild(el("p", "empty-state", "Интент есть, но запись orders не найдена — проверьте целостность WAL."));
    } else {
      chain.orders.forEach((o) => {
        const line = el("div", "kv-item");
        const st = o.status;
        const cls =
          st === "FILLED"
            ? "badge-accent"
            : st === "EXPIRED" || st === "CANCELED" || st === "REJECTED" || st === "SUBMISSION_UNKNOWN"
            ? "badge-warn"
            : "badge-neutral";
        line.appendChild(makeBadge(st, cls));
        line.appendChild(
          el("span", null, " side=" + o.side + " · filled " + o.filled_qty_lots + " / " + o.qty_lots + " лот · limit " + o.limit_price)
        );
        const odt = el("div", "muted", "order_uuid: " + o.order_uuid + " · создан " + fmtIsoMsk(o.created_at));
        odt.title = "order_uuid (UTC created_at " + o.created_at + "): " + o.order_uuid;
        line.appendChild(odt);
        box.appendChild(line);
      });
    }

    box.appendChild(el("div", "subsection-title", "Фактические fills (" + (chain.fills || []).length + ")"));
    if (!chain.fills || chain.fills.length === 0) {
      box.appendChild(el("p", "empty-state", "Фактических fills нет — исполнение по цепочке не состоялось."));
    } else {
      box.appendChild(buildSimpleTable(
        ["Время trade_ts (МСК)", "Сторона", "Лоты", "Цена (точная)", "Комиссия ₽", "trade_id"],
        chain.fills.map((f) => [
          f.trade_ts,
          f.side,
          String(f.qty_lots),
          String(f.price),
          String(f.commission_rub),
          String(f.trade_id),
        ]),
        function (rowIdx, colIdx) {
          if (colIdx === 0) return chain.fills[rowIdx].trade_ts;
          return "";
        }
      ));
    }

    const outcomeWrap = el("div", "kv-grid");
    const realCard = el("div", "metric-card");
    realCard.appendChild(el("div", "metric-label", "Результат горизонта сигнала (signal_outcomes)"));
    if (!chain.outcome) {
      realCard.appendChild(el("div", "metric-value", "outcome ещё нет"));
      realCard.appendChild(el("div", "metric-sub", "Горизонт не закрыт или итог не рассчитан. Это не нулевой результат, а отсутствие оценки."));
    } else {
      const oc = chain.outcome;
      const realVal = el("div", "metric-value " + pnlTextClass(oc.realized_pnl_rub), fmtSignedRub(oc.realized_pnl_rub));
      realVal.title = String(oc.realized_pnl_rub);
      realCard.appendChild(realVal);
      realCard.appendChild(
        el(
          "div",
          "metric-sub",
          (oc.was_executed
            ? "результат по своим fills после комиссий (незакрытый на конец горизонта остаток — по PIT-цене) · "
            : "неисполнен: реальный результат строго 0 · ") +
            "was_executed = " +
            String(oc.was_executed) +
            " · costs = " +
            fmtDec(oc.costs_rub) +
            " ₽ · VWAP вход/выход: " +
            (oc.entry_vwap !== null ? fmtDec(oc.entry_vwap) : "—") +
            " / " +
            (oc.exit_vwap !== null ? fmtDec(oc.exit_vwap) : "—")
        )
      );
      realCard.appendChild(
        el(
          "div",
          "metric-sub",
          "MFE/MAE (б.п.): " +
            (oc.mfe_bps !== null ? fmtDec(oc.mfe_bps) : "—") +
            " / " +
            (oc.mae_bps !== null ? fmtDec(oc.mae_bps) : "—") +
            " · MCFTR (б.п.): " +
            (oc.benchmark_mcftr_return_bps !== null ? fmtDec(oc.benchmark_mcftr_return_bps) : "—")
        )
      );
    }
    outcomeWrap.appendChild(realCard);

    const hypCard = el("div", "metric-card card-warn");
    hypCard.appendChild(el("div", "metric-label", "Контрфактическая оценка (НЕ реальный PnL)"));
    const hypVal = chain.outcome && chain.outcome.hypothetical_return_bps !== null
      ? fmtDec(chain.outcome.hypothetical_return_bps) + " б.п."
      : "—";
    hypCard.appendChild(el("div", "metric-value", hypVal));
    hypCard.appendChild(
      el(
        "div",
        "metric-sub",
        "hypothetical_return_bps показан отдельно и никогда не смешивается с realized_pnl_rub" +
          (chain.outcome && chain.outcome.was_executed === false
            ? "; реальный PnL неисполненного сигнала = 0 (гарантия БД)"
            : "")
      )
    );
    outcomeWrap.appendChild(hypCard);
    box.appendChild(outcomeWrap);

    const linkBar = el("div", "link-list");
    const btnShowTrades = el("button", "btn btn-small", "Показать сделки этого сигнала на вкладке реестра →");
    btnShowTrades.type = "button";
    btnShowTrades.addEventListener("click", function () {
      state.linkedSignalFilter = s.signal_id;
      state.tradesOffset = 0;
      renderLinkedChip();
      switchTab("trades");
      if (accountIdValue()) {
        loadTrades();
      } else {
        setAlert($("trades-error"), "Введите account_id для фильтрации сделок по этому signal_id.", "info");
      }
    });
    linkBar.appendChild(btnShowTrades);
    box.appendChild(linkBar);
  }

  function buildSimpleTable(headers, rows, titleForCell) {
    const wrap = el("div", "table-wrap");
    const table = el("table", "data-table");
    const thead = el("thead");
    const htr = el("tr");
    headers.forEach((h) => htr.appendChild(el("th", null, h)));
    thead.appendChild(htr);
    table.appendChild(thead);
    const tbody = el("tbody");
    rows.forEach((r, rowIdx) => {
      const tr = el("tr");
      r.forEach((cellValue, colIdx) => {
        const td = el("td", null, cellValue);
        const t = titleForCell ? titleForCell(rowIdx, colIdx) : "";
        if (t) td.title = String(t);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  async function loadBars(instrumentUid, allowTimeframeFallback) {
    const allowFallback = allowTimeframeFallback !== false;
    const uid = instrumentUid || (state.barsData ? state.barsData.instrument_uid : null);
    if (!uid) {
      renderChart();
      return;
    }
    try {
      const requestedTf = $("bars-timeframe").value;
      const data = await apiGet("/internal/v1/analytics/market/bars", {
        instrument_uid: uid,
        timeframe: requestedTf,
        limit: BARS_LIMIT,
      });
      const tfs = data.available_timeframes || [];
      if (
        allowFallback &&
        data.count === 0 &&
        tfs.length > 0 &&
        tfs.indexOf(requestedTf) === -1
      ) {
        const targetTf = tfs.indexOf("1d") >= 0 ? "1d" : tfs[0];
        const sel = $("bars-timeframe");
        let hasOpt = false;
        for (let i = 0; i < sel.options.length; i += 1) {
          if (sel.options[i].value === targetTf) hasOpt = true;
        }
        if (!hasOpt) {
          const opt = document.createElement("option");
          opt.value = targetTf;
          opt.textContent = targetTf + " (доступный в БД)";
          sel.appendChild(opt);
        }
        sel.value = targetTf;
        return loadBars(uid, false);
      }
      state.barsData = data;
      renderChart();
    } catch (err) {
      state.barsData = null;
      renderChart(describeApiError(err));
    }
  }

  function setSeriesKind(kind) {
    state.seriesKind = kind === "TOTAL_RETURN" ? "TOTAL_RETURN" : "RAW";
    const isRaw = state.seriesKind === "RAW";
    const rawBtn = $("btn-series-raw");
    const trBtn = $("btn-series-tr");
    rawBtn.classList.toggle("btn-seg-active", isRaw);
    rawBtn.setAttribute("aria-pressed", isRaw ? "true" : "false");
    trBtn.classList.toggle("btn-seg-active", !isRaw);
    trBtn.setAttribute("aria-pressed", !isRaw ? "true" : "false");
    $("chart-series-label").textContent = isRaw
      ? "Ряд свечей: Сырые цены (RAW)"
      : "Ряд свечей: TOTAL_RETURN (скорректированный)";
    renderChart();
  }

  function renderChart(errorText) {
    const svg = $("signal-chart");
    clearNode(svg);
    const data = state.barsData;

    if (errorText) {
      svg.appendChild(svgEl("text", { x: 430, y: 175, class: "axis-label", "text-anchor": "middle" }, errorText));
      $("chart-note").textContent = "График не обновлён: источник баров вернул ошибку (см. текст на графике и/или карточку сигнала).";
      return;
    }
    if (!data) {
      svg.appendChild(svgEl("text", { x: 430, y: 175, class: "axis-label", "text-anchor": "middle" }, "Выберите сигнал в таблице ниже — здесь появится свечной график его инструмента."));
      $("chart-instrument-label").textContent = "Инструмент графика: не выбран";
      $("chart-note").textContent = "Метки исполнения и уровни цены строятся только по реальным строкам БД.";
      return;
    }

    const instText =
      (data.ticker ? data.ticker + " (" + data.instrument_uid + ")" : data.instrument_uid) +
      " · " +
      data.timeframe +
      " · баров: " +
      data.count;
    $("chart-instrument-label").textContent = "График: " + instText;

    const items = data.items || [];
    let lastAtr = null;
    for (let i = items.length - 1; i >= 0; i -= 1) {
      if (items[i].atr_14 !== null && items[i].atr_14 !== undefined) {
        lastAtr = items[i].atr_14;
        break;
      }
    }

    const isRaw = state.seriesKind === "RAW";
    const drawIndicators = !isRaw || !data.has_price_adjustments_in_window;
    let noteParts = [
      "as_of: " + fmtIsoMsk(data.as_of) + " (UTC " + data.as_of + ")",
      "PIT: available_ts ≤ as_of",
      "разгрев индикаторов: " + data.warmup_bars_used + " баров",
      "ATR(14) TR ≈ " + (lastAtr !== null ? fmtDecShort(lastAtr, 4) : "—"),
    ];
    if (!isRaw) {
      noteParts.push("индикаторы SMA20/SMA50 рассчитаны на этом же ряде TOTAL_RETURN");
      noteParts.push("точные цены fills и уровни сигнала — на сыром ряде (переключитесь на «Сырые цены»)");
    } else if (!drawIndicators) {
      noteParts.push("SMA20/SMA50 (ряд TOTAL_RETURN) скрыты на шкале RAW из-за ценовых корректировок — включите TOTAL_RETURN");
    } else {
      noteParts.push("SMA20/SMA50 (TOTAL_RETURN совпадает с RAW в окне без корректировок)");
    }
    if (data.stale_bars_count > 0) {
      noteParts.push("stale баров в окне: " + data.stale_bars_count + " (пунктирный контур)");
    }
    $("chart-note").textContent = noteParts.join(" · ");

    if (items.length === 0) {
      svg.appendChild(
        svgEl(
          "text",
          { x: 430, y: 175, class: "axis-label", "text-anchor": "middle" },
          "Нет баров для этого instrument_uid и timeframe на момент as_of (пустой SQL-результат, без демо-подмены)."
        )
      );
      return;
    }

    const W = 860;
    const H = 350;
    const padL = 64;
    const padR = 14;
    const padT = 40;
    const padB = 40;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const kO = isRaw ? "raw_open" : "tr_open";
    const kH = isRaw ? "raw_high" : "tr_high";
    const kL = isRaw ? "raw_low" : "tr_low";
    const kC = isRaw ? "raw_close" : "tr_close";

    let minP = Infinity;
    let maxP = -Infinity;
    items.forEach((p) => {
      const hi = Number(p[kH]);
      const lo = Number(p[kL]);
      if (isFinite(hi)) maxP = Math.max(maxP, hi);
      if (isFinite(lo)) minP = Math.min(minP, lo);
    });
    if (drawIndicators) {
      items.forEach((p) => {
        ["sma_trend_50", "sma_exit_20"].forEach((key) => {
          if (p[key] !== null && p[key] !== undefined) {
            const v = Number(p[key]);
            if (isFinite(v)) {
              minP = Math.min(minP, v);
              maxP = Math.max(maxP, v);
            }
          }
        });
      });
    }

    const sel = state.selectedChain && state.selectedChain.signal ? state.selectedChain.signal : null;
    const signalOnThisInstrument =
      sel && sel.instrument_uid === data.instrument_uid ? sel : null;
    if (isRaw && signalOnThisInstrument) {
      [signalOnThisInstrument.ref_price, signalOnThisInstrument.max_entry_price, signalOnThisInstrument.min_entry_price, signalOnThisInstrument.invalidation_price]
        .forEach((v) => {
          if (v !== null && v !== undefined) {
            const n = Number(v);
            if (isFinite(n)) {
              minP = Math.min(minP, n);
              maxP = Math.max(maxP, n);
            }
          }
        });
    }

    if (!isFinite(minP) || !isFinite(maxP)) {
      svg.appendChild(svgEl("text", { x: 430, y: 175, class: "axis-label", "text-anchor": "middle" }, "Некорректный диапазон цен баров."));
      return;
    }
    let span = maxP - minP;
    if (span <= 0) span = Math.max(Math.abs(maxP) * 0.01, 1);
    minP -= span * 0.07;
    maxP += span * 0.1;
    span = maxP - minP;

    function yForPrice(priceNum) {
      return padT + plotH - ((priceNum - minP) / span) * plotH;
    }

    const startTimes = items.map((p) => new Date(p.start_ts).getTime());
    const endTimes = items.map((p) => new Date(p.end_ts).getTime());
    function xForTime(isoOrMs) {
      const t = typeof isoOrMs === "number" ? isoOrMs : new Date(isoOrMs).getTime();
      if (isNaN(t)) return padL;
      if (t <= startTimes[0]) return padL + plotW * 0.0;
      const lastIdx = items.length - 1;
      if (t >= endTimes[lastIdx]) return padL + plotW;
      for (let i = 0; i < items.length; i += 1) {
        if (t >= startTimes[i] && t <= endTimes[i]) {
          return padL + plotW * ((i + 0.5) / items.length);
        }
      }
      for (let i = 1; i < items.length; i += 1) {
        if (t >= endTimes[i - 1] && t <= startTimes[i]) {
          const spanMs = Math.max(1, startTimes[i] - endTimes[i - 1]);
          const frac = (t - endTimes[i - 1]) / spanMs;
          const xA = padL + plotW * ((i - 1 + 0.5) / items.length);
          const xB = padL + plotW * ((i + 0.5) / items.length);
          return xA + (xB - xA) * frac;
        }
      }
      return padL + plotW * 0.5;
    }

    if (signalOnThisInstrument && signalOnThisInstrument.generated_at) {
      const t1 = new Date(signalOnThisInstrument.generated_at).getTime();
      const ttlEnd = new Date(signalOnThisInstrument.valid_until).getTime();
      const horizonEnd = t1 + Number(signalOnThisInstrument.horizon_seconds || 0) * 1000;
      const t2 = Math.min(ttlEnd, horizonEnd);
      if (t2 > startTimes[0] && t1 < endTimes[endTimes.length - 1]) {
        const rawX1 = xForTime(Math.max(t1, startTimes[0]));
        const rawX2 = xForTime(Math.min(t2, endTimes[endTimes.length - 1]));
        const bx = Math.max(padL, Math.min(rawX1, rawX2));
        const bw = Math.max(2, Math.abs(rawX2 - rawX1));
        svg.appendChild(svgEl("rect", { x: bx, y: padT, width: bw, height: plotH, class: "horizon-band" }));
      }
    }

    for (let g = 0; g <= 4; g += 1) {
      const value = minP + (span * g) / 4;
      const gy = yForPrice(value);
      svg.appendChild(svgEl("line", { x1: padL, y1: gy, x2: W - padR, y2: gy, class: "grid-line" }));
      svg.appendChild(
        svgEl("text", { x: padL - 6, y: gy + 3, class: "axis-label", "text-anchor": "end" }, value.toFixed(2))
      );
    }
    svg.appendChild(svgEl("line", { x1: padL, y1: H - padB, x2: W - padR, y2: H - padB, class: "axis-line" }));

    for (let t = 0; t <= 4; t += 1) {
      const idx = Math.min(items.length - 1, Math.round(((items.length - 1) * t) / 4));
      const tx = padL + plotW * ((idx + 0.5) / items.length);
      svg.appendChild(svgEl("line", { x1: tx, y1: H - padB, x2: tx, y2: H - padB + 4, class: "axis-line" }));
      const label = mskTickFormatter.format(new Date(items[idx].start_ts)).replace(",", "");
      const anchor = t === 0 ? "start" : t === 4 ? "end" : "middle";
      svg.appendChild(svgEl("text", { x: tx, y: H - padB + 16, class: "axis-label", "text-anchor": anchor }, label));
    }

    const slot = plotW / items.length;
    const bodyW = Math.max(2, Math.min(11, slot * 0.62));
    items.forEach((p, idx) => {
      const cx = padL + slot * (idx + 0.5);
      const openN = Number(p[kO]);
      const closeN = Number(p[kC]);
      const isUp = closeN >= openN;
      const cls = (isUp ? "c-up" : "c-down") + (p.is_stale ? " c-stale" : "");
      const wick = svgEl("line", {
        x1: cx,
        y1: yForPrice(Number(p[kH])),
        x2: cx,
        y2: yForPrice(Number(p[kL])),
        class: cls,
      });
      const g = svgEl("g");
      g.appendChild(wick);
      const top = yForPrice(Math.max(openN, closeN));
      const bottom = yForPrice(Math.min(openN, closeN));
      const rect = svgEl("rect", {
        x: cx - bodyW / 2,
        y: top,
        width: bodyW,
        height: Math.max(1.5, bottom - top),
        class: cls,
      });
      const titleText =
        "Бар " +
        p.start_ts +
        " · close " +
        (isRaw ? p.raw_close : p.tr_close) +
        (p.is_stale ? " · STALE BAR" : "") +
        " · source " +
        p.source;
      g.appendChild(svgEl("title", null, titleText));
      g.appendChild(rect);
      svg.appendChild(g);
    });

    if (drawIndicators) {
      svg.appendChild(svgEl("path", { d: buildLinePath(items, "sma_trend_50", padL, plotW, yForPrice), class: "line-sma50" }));
      svg.appendChild(svgEl("path", { d: buildLinePath(items, "sma_exit_20", padL, plotW, yForPrice), class: "line-sma20" }));
    }

    if (isRaw && signalOnThisInstrument) {
      const levels = [
        { value: signalOnThisInstrument.ref_price, cls: "level-ref", label: "ref_price " },
        { value: signalOnThisInstrument.max_entry_price, cls: "level-entry", label: "max_entry " },
        { value: signalOnThisInstrument.min_entry_price, cls: "level-entry", label: "min_entry " },
        { value: signalOnThisInstrument.invalidation_price, cls: "level-inv", label: "инвалидация " },
      ];
      levels.forEach((lvl, idx) => {
        if (lvl.value === null || lvl.value === undefined) return;
        const ly = yForPrice(Number(lvl.value));
        svg.appendChild(svgEl("line", { x1: padL, y1: ly, x2: W - padR, y2: ly, class: lvl.cls }));
        svg.appendChild(
          svgEl("text", { x: padL + 4 + (idx % 2) * 130, y: Math.max(padT + 9, ly - 3), class: "level-label" }, lvl.label + fmtDecShort(lvl.value, 2))
        );
      });
    }

    const markers = [];
    state.signalsItems.forEach((s) => {
      if (s.instrument_uid === data.instrument_uid) markers.push(s);
    });
    if (state.selectedSignalItem && state.selectedSignalItem.instrument_uid === data.instrument_uid) {
      const exists = markers.some((m) => m.signal_id === state.selectedSignalItem.signal_id);
      if (!exists) markers.push(state.selectedSignalItem);
    }

    markers.slice(-60).forEach((s) => {
      const tMs = new Date(s.generated_at).getTime();
      if (tMs < startTimes[0] - (endTimes[0] - startTimes[0]) || tMs > endTimes[endTimes.length - 1]) return;
      const mx = Math.max(padL + 6, Math.min(W - padR - 6, xForTime(tMs)));
      const my = padT - 12;
      const g = svgEl("g");
      const dir = s.direction;
      if (dir === "LONG") {
        g.appendChild(svgEl("polygon", { points: mx + "," + (my - 6) + " " + (mx - 6) + "," + (my + 5) + " " + (mx + 6) + "," + (my + 5), class: "sig-long" }));
      } else if (dir === "SHORT") {
        g.appendChild(svgEl("polygon", { points: (mx - 6) + "," + (my - 5) + " " + (mx + 6) + "," + (my - 5) + " " + mx + "," + (my + 6), class: "sig-short" }));
      } else {
        g.appendChild(svgEl("rect", { x: mx - 5, y: my - 5, width: 10, height: 10, class: "sig-flat" }));
      }
      const letter = dir === "LONG" ? "L" : dir === "SHORT" ? "S" : "F";
      g.appendChild(svgEl("text", { x: mx + 8, y: my + 3, class: "sig-letter" }, letter));
      svg.appendChild(g);

      if (s.signal_id === state.selectedSignalId) {
        svg.appendChild(svgEl("circle", { cx: mx, cy: my, r: 10, class: "sig-ring" }));
      } else if (state.linkedSignalIds.indexOf(s.signal_id) >= 0) {
        svg.appendChild(svgEl("circle", { cx: mx, cy: my, r: 10, class: "linked-ring" }));
      }
    });

    if (isRaw && signalOnThisInstrument && state.selectedChain && state.selectedChain.fills) {
      state.selectedChain.fills.forEach((f) => {
        const tMs = new Date(f.trade_ts).getTime();
        if (tMs < startTimes[0] - (endTimes[0] - startTimes[0]) || tMs > endTimes[endTimes.length - 1] + (endTimes[0] - startTimes[0])) return;
        const fx = Math.max(padL + 4, Math.min(W - padR - 4, xForTime(tMs)));
        const fy = Math.max(padT + 6, Math.min(H - padB - 6, yForPrice(Number(f.price))));
        const cls = f.side === "BUY" ? "fill-buy" : "fill-sell";
        const g = svgEl("g");
        g.appendChild(svgEl("circle", { cx: fx, cy: fy, r: 5, class: cls }));
        g.appendChild(
          svgEl(
            "title",
            null,
            "Fill " + f.side + " · " + f.qty_lots + " лот @ " + f.price + " · комиссия " + f.commission_rub + " ₽ · " + f.trade_ts
          )
        );
        svg.appendChild(g);
      });
    }

    svg.appendChild(
      svgEl(
        "text",
        { x: W - padR, y: 12, class: "axis-label", "text-anchor": "end" },
        "Верхняя полоса: маркеры сигналов (▲=L LONG, ■=F FLAT, ▼=S SHORT) · синяя рамка = выбранный сигнал"
      )
    );
  }

  function buildLinePath(items, key, padL, plotW, yForPrice) {
    let d = "";
    let penDown = false;
    items.forEach((p, idx) => {
      const v = p[key];
      if (v === null || v === undefined) {
        penDown = false;
        return;
      }
      const x = padL + plotW * ((idx + 0.5) / items.length);
      const y = yForPrice(Number(v));
      d += (penDown ? " L " : "M ") + x.toFixed(2) + " " + y.toFixed(2);
      penDown = true;
    });
    return d;
  }

  function renderLinkedChip() {
    const chip = $("linked-signal-chip");
    if (!state.linkedSignalFilter) {
      chip.classList.add("hidden");
      return;
    }
    chip.classList.remove("hidden");
    $("linked-signal-text").textContent =
      "Фильтр связи: показаны логические сделки, связанные с signal_id " +
      state.linkedSignalFilter +
      " (серверная фильтрация по полному циклу)";
  }

  async function loadTrades() {
    const accountId = accountIdValue();
    renderLinkedChip();
    if (!state.token) return false;
    if (!accountId) {
      setAlert($("trades-error"), null);
      singleRowMessage($("trades-tbody"), 8, "Укажите account_id выше и нажмите «Применить счёт» — сервер требует явный счёт для реестра сделок.");
      $("trades-total-badge").textContent = "account_id не задан";
      $("trades-page-info").textContent = "ожидание account_id";
      const cards = $("trades-summary-cards");
      clearNode(cards);
      cards.appendChild(el("div", "empty-state cards-empty", "Сводка сделок не считается без явного account_id."));
      state.tradesBasisSummary = null;
      renderTradesBasisSummary();
      return false;
    }
    try {
      const data = await apiGet("/internal/v1/analytics/trades", {
        account_id: accountId,
        limit: TRADES_LIMIT,
        offset: state.tradesOffset,
        ticker: $("trade-ticker").value.trim() || null,
        status: $("trade-status").value || null,
        sort: $("trade-sort").value || "opened_at",
        signal_id: state.linkedSignalFilter,
      });
      state.tradesItems = data.items || [];
      state.tradesTotal = data.total || 0;
      state.tradesHasMore = Boolean(data.has_more);
      setAlert($("trades-error"), null);
      renderTradesResponse(data);
      return true;
    } catch (err) {
      setAlert($("trades-error"), describeApiError(err), errorKind(err));
      singleRowMessage(
        $("trades-tbody"),
        8,
        "Реестр не обновлён из-за ошибки/несверки данных (см. предупреждение выше). Это НЕ «сделок нет»."
      );
      $("trades-total-badge").textContent = "данные неполны / ошибка";
      $("trades-page-info").textContent = "снимок недоступен";
      const cards = $("trades-summary-cards");
      clearNode(cards);
      cards.appendChild(
        el("div", "empty-state cards-empty", "Сводные карточки скрыты: сервер не подтвердил согласованность данных (устаревшие цифры не оставляются на экране).")
      );
      clearNode($("trade-detail"));
      $("trade-detail").appendChild(
        el("p", "empty-state", "Карточка детали скрыта: предыдущие данные относятся к прошлому запросу и не подтверждены на этом снимке.")
      );
      $("summary-scope-note").textContent =
        "Сводка недоступна из-за ошибки источника (см. предупреждение выше). Старые показатели и время предыдущего снимка скрыты.";
      state.tradesBasisSummary = null;
      renderTradesBasisSummary("Сводка по основаниям скрыта: источник не подтвердил снимок сделок.");
      return false;
    }
  }

  function addMetricCard(parent, label, value, sub, valueClass, cardClass, titleText) {
    const card = el("div", "metric-card" + (cardClass ? " " + cardClass : ""));
    card.appendChild(el("div", "metric-label", label));
    const valNode = el("div", "metric-value" + (valueClass ? " " + valueClass : ""), value);
    if (titleText) valNode.title = String(titleText);
    card.appendChild(valNode);
    if (sub) card.appendChild(el("div", "metric-sub", sub));
    parent.appendChild(card);
  }

  function renderTradesResponse(data) {
    renderSummaryCards(data.summary, data.as_of, data.trading_env);
    state.tradesBasisSummary = (data.summary && data.summary.entry_basis_summary) || null;
    renderTradesBasisSummary();
    renderTradesRows(data.trading_env);
  }

  function renderSummaryCards(s, asOf, tradingEnv) {
    const cards = $("trades-summary-cards");
    clearNode(cards);
    addMetricCard(
      cards,
      "Закрытые логические сделки",
      String(s.closed_count),
      "прибыльных: " + s.win_count + ", убыточных: " + s.loss_count + ", в ноль: " + s.breakeven_count,
      null,
      null
    );
    addMetricCard(
      cards,
      "Открытые позиции",
      String(s.open_count),
      "не входят в счётчик закрытых сделок",
      null,
      null
    );
    addMetricCard(
      cards,
      "Доля прибыльных (win rate)",
      s.win_rate !== null ? ratioToPctString(s.win_rate) + " %" : "—",
      s.win_rate !== null ? "точное значение: " + s.win_rate : "нет закрытых сделок (не 0%)",
      null,
      s.win_rate !== null ? null : "card-warn",
      s.win_rate
    );
    addMetricCard(
      cards,
      "Чистый PnL закрытых",
      fmtSignedRub(s.net_pnl_rub),
      "после комиссий, до налогов/дивидендов",
      pnlTextClass(s.net_pnl_rub),
      decSign(s.net_pnl_rub) === "-" ? "card-neg" : "card-pos",
      s.net_pnl_rub
    );
    addMetricCard(
      cards,
      "Средний PnL закрытых",
      s.avg_net_pnl_rub !== null ? fmtSignedRub(s.avg_net_pnl_rub) : "—",
      "expectancy (равно среднему): " + (s.expectancy_rub !== null ? fmtDecShort(s.expectancy_rub) : "—"),
      pnlTextClass(s.avg_net_pnl_rub),
      null,
      s.avg_net_pnl_rub
    );
    addMetricCard(
      cards,
      "Медианный PnL закрытых",
      s.median_net_pnl_rub !== null ? fmtSignedRub(s.median_net_pnl_rub) : "—",
      "точная строка Decimal без округления во float",
      pnlTextClass(s.median_net_pnl_rub),
      null,
      s.median_net_pnl_rub
    );
    let pfSub = "sum(+PnL) / |sum(−PnL)|";
    if (s.profit_factor_note === "NO_LOSING_TRADES") pfSub = "нет убыточных сделок (null, не ∞)";
    if (s.profit_factor_note === "NO_CLOSED_TRADES") pfSub = "нет закрытых сделок (null, не ∞)";
    addMetricCard(
      cards,
      "Profit factor",
      s.profit_factor !== null ? fmtDec(s.profit_factor) : "—",
      pfSub,
      null,
      s.profit_factor === null ? "card-warn" : null,
      s.profit_factor
    );
    addMetricCard(
      cards,
      "Комиссии закрытых (расход)",
      fmtRub(s.closed_commissions_rub),
      "валовой результат: " + fmtSignedRub(s.closed_gross_pnl_rub),
      null,
      null,
      s.closed_commissions_rub
    );
    const unrelNote = s.unrealized_complete
      ? "марки всех открытых позиций свежие · частичный реал. открытых: " + fmtRub(s.open_partial_realized_pnl_rub)
      : "неполная оценка! нет марки: " + s.unrealized_missing_mark_count + ", stale: " + s.unrealized_stale_count;
    addMetricCard(
      cards,
      "Нереализ. PnL (оценка)",
      s.unrealized_pnl_rub !== null ? fmtSignedRub(s.unrealized_pnl_rub) : "— (неполно)",
      unrelNote,
      pnlTextClass(s.unrealized_pnl_rub),
      s.unrealized_complete ? null : "card-warn",
      s.unrealized_pnl_rub
    );

    $("summary-scope-note").textContent =
      "Снимок as_of: " +
      fmtIsoMsk(asOf) +
      " (UTC " +
      asOf +
      ") · сервис работает в контуре trading_env=" +
      tradingEnv +
      " (поле режима прогона в fills не хранится — указан контур подключённого сервиса). Сводка считается сервером по всей фильтрованной выборке до пагинации; scope PnL = после комиссий fills, до налогов и дивидендов.";
  }

  function renderTradesRows(tradingEnv) {
    const tbody = $("trades-tbody");
    $("trades-total-badge").textContent = "total: " + String(state.tradesTotal);
    const from = state.tradesTotal > 0 ? state.tradesOffset + 1 : 0;
    const to = state.tradesOffset + state.tradesItems.length;
    $("trades-page-info").textContent =
      "Строки " + from + "–" + to + " из " + state.tradesTotal + " · limit " + TRADES_LIMIT + " · offset " + state.tradesOffset;
    $("btn-trades-prev").disabled = state.tradesOffset <= 0;
    $("btn-trades-next").disabled = !state.tradesHasMore;

    if (state.tradesItems.length === 0) {
      singleRowMessage(
        tbody,
        8,
        "Нет логических сделок по выбранным фильтрам (total = 0) — реальный пустой результат сервера, без подмены демо-сделками."
      );
      return;
    }

    clearNode(tbody);
    state.tradesItems.forEach((t) => {
      const tr = el("tr");
      if (t.cycle_id === state.selectedTradeCycleId) tr.classList.add("row-selected");
      if (state.linkedSignalFilter && t.signal_ids.indexOf(state.linkedSignalFilter) >= 0) {
        tr.classList.add("row-selected");
      }

      const tdDeal = el("td");
      const btn = el("button", "btn btn-small", t.cycle_id.slice(0, 8) + "…");
      btn.type = "button";
      btn.setAttribute("aria-label", "Открыть сделку " + t.ticker + " цикл " + t.cycle_id);
      btn.title = "cycle_id: " + t.cycle_id + " (нажмите для деталей и fills)";
      btn.addEventListener("click", function () {
        selectTrade(t);
      });
      tdDeal.appendChild(btn);
      const tickDiv = el("div");
      tickDiv.appendChild(el("strong", null, t.ticker + " "));
      tickDiv.appendChild(el("span", "muted", t.class_code));
      tdDeal.appendChild(tickDiv);
      const er = t.entry_rationale || null;
      tdDeal.appendChild(el("div", "muted", "ПОКУПКА (вход)" + (t.status === "CLOSED" ? " → ПРОДАЖА (выход)" : " · позиция открыта")));
      if (er && er.basis_label) {
        const eb = el("div", "rationale-cell", er.basis_label);
        eb.title = er.text_ru || er.basis_label;
        tdDeal.appendChild(eb);
      }
      tdDeal.appendChild(el("div", "muted", "режим сервиса: " + tradingEnv));
      tr.appendChild(tdDeal);

      const tdStatus = el("td");
      const isClosed = t.status === "CLOSED";
      tdStatus.appendChild(makeBadge(t.status, isClosed ? "badge-neutral" : "badge-accent"));
      tdStatus.appendChild(el("div", null, isClosed ? "закрыта" : "открытая позиция"));
      tdStatus.appendChild(
        el("div", "muted", isClosed ? "лотов: " + t.opened_lots + " (" + t.opened_shares + " шт)" : "остаток: " + t.open_lots + " лот (" + t.open_shares + " шт)")
      );
      tdStatus.appendChild(el("div", "muted", "lot_size: " + t.lot_size + (t.lot_sizes.length > 1 ? " (менялась)" : "")));
      tr.appendChild(tdStatus);

      const tdTime = el("td");
      const oDiv = el("div", null, "вх: " + fmtTimeShortMsk(t.opened_at));
      oDiv.title = "opened_at МСК: " + fmtIsoMsk(t.opened_at) + " · UTC: " + t.opened_at;
      tdTime.appendChild(oDiv);
      const cDiv = el("div", "muted", isClosed && t.closed_at ? "вых: " + fmtTimeShortMsk(t.closed_at) : "ещё открыта");
      cDiv.title = t.closed_at ? "closed_at МСК: " + fmtIsoMsk(t.closed_at) + " · UTC: " + t.closed_at : "позиция открыта";
      tdTime.appendChild(cDiv);
      tdTime.appendChild(el("div", "muted", "Δ " + fmtDuration(t.duration_seconds)));
      tr.appendChild(tdTime);

      const tdVwap = el("td");
      const inV = el("div", null, "вх: " + fmtDecShort(t.entry_vwap));
      inV.title = "Точный entry_vwap: " + String(t.entry_vwap);
      tdVwap.appendChild(inV);
      const outV = el("div", "muted", "вых: " + (t.exit_vwap !== null ? fmtDecShort(t.exit_vwap) : "—"));
      if (t.exit_vwap !== null) outV.title = String(t.exit_vwap);
      tdVwap.appendChild(outV);
      tdVwap.appendChild(el("div", "muted", "fills: " + t.fills_count));
      tr.appendChild(tdVwap);

      const tdComm = el("td");
      const commDiv = el("div", null, fmtRub(t.commission_rub));
      commDiv.title = "commission_rub = " + t.commission_rub + " · на закрытую часть realized_costs_rub = " + t.realized_costs_rub;
      tdComm.appendChild(commDiv);
      tdComm.appendChild(el("div", "muted", "на закр.: " + fmtDec(t.realized_costs_rub)));
      tr.appendChild(tdComm);

      const tdReal = el("td");
      const realDiv = el("div", pnlTextClass(t.realized_pnl_rub), fmtSignedRub(t.realized_pnl_rub));
      realDiv.title = "realized_pnl_rub (точная строка): " + t.realized_pnl_rub + " · scope: " + t.net_pnl_scope;
      tdReal.appendChild(realDiv);
      tdReal.appendChild(
        el("div", "muted", isClosed ? "доходность: " + bpsToPctString(t.return_bps) + " %" : "только закрытая часть (без unrealized)")
      );
      tr.appendChild(tdReal);

      const tdUnrel = el("td");
      if (!isClosed) {
        if (t.unrealized_pnl_rub !== null) {
          const uDiv = el("div", pnlTextClass(t.unrealized_pnl_rub), fmtSignedRub(t.unrealized_pnl_rub));
          uDiv.title = "unrealized_pnl_rub: " + t.unrealized_pnl_rub + " · " + (t.unrealized_note || "");
          tdUnrel.appendChild(uDiv);
        } else {
          tdUnrel.appendChild(el("div", null, "нет марки"));
        }
        tdUnrel.appendChild(makeBadge("оценка", "badge-neutral"));
        if (t.mark_is_stale === true) tdUnrel.appendChild(makeBadge("STALE марка", "badge-warn"));
      } else {
        tdUnrel.appendChild(el("div", "muted", "— (закрыта)"));
      }
      tr.appendChild(tdUnrel);

      const tdSig = el("td");
      tdSig.appendChild(el("div", null, t.signal_ids.length + " сигн."));
      tdSig.appendChild(el("div", "code-mono muted", t.signal_ids.length ? t.signal_ids[0].slice(0, 8) + (t.signal_ids.length > 1 ? "…" : "") : "—"));
      tdSig.lastChild.title = t.signal_ids.join(", ");
      if (state.linkedSignalFilter && t.signal_ids.indexOf(state.linkedSignalFilter) >= 0) {
        tdSig.appendChild(makeBadge("связана с сигналом", "badge-accent"));
      }
      tr.appendChild(tdSig);

      tbody.appendChild(tr);
    });
  }

  async function selectTrade(trade) {
    const accountId = accountIdValue();
    if (!accountId) return;
    state.selectedTradeCycleId = trade.cycle_id;
    state.linkedSignalIds = Array.isArray(trade.signal_ids) ? trade.signal_ids.slice() : [];
    clearNode($("trade-detail"));
    $("trade-detail").appendChild(
      el("p", "empty-state", "Загрузка деталей цикла " + trade.cycle_id + " на счёте " + accountId + "…")
    );
    try {
      const detail = await apiGet(
        "/internal/v1/analytics/trades/" + encodeURIComponent(trade.cycle_id),
        { account_id: accountId }
      );
      setAlert($("trades-error"), null);
      renderTradeDetail(detail);
      renderSignalsTable(state.barsData ? state.barsData.as_of : null);
      renderChart();
    } catch (err) {
      setAlert($("trades-error"), describeApiError(err), errorKind(err));
      const box = $("trade-detail");
      clearNode(box);
      box.appendChild(el("p", "empty-state", describeApiError(err)));
    }
  }

  function renderTradeDetail(detail) {
    const box = $("trade-detail");
    clearNode(box);
    const t = detail.trade;
    const rec = detail.reconciliation || {};

    const head = el("div", "chart-meta-line");
    head.appendChild(el("strong", null, "Жизненный цикл позиции: " + t.ticker + " · " + t.class_code + " · " + t.status));
    head.appendChild(
      makeBadge(rec.reconciles ? "Проводки сошлись с леджером" : "Сверка не пройдена", rec.reconciles ? "badge-ok" : "badge-danger")
    );
    box.appendChild(head);

    const cidLine = el("div", "kv-item");
    cidLine.appendChild(el("span", "kv-key", "cycle_id:"));
    cidLine.appendChild(mono(t.cycle_id));
    box.appendChild(cidLine);

    const trEr = detail.entry_rationale || (t.entry_rationale || null);
    if (trEr) {
      const tbc = el("div", "basis-card");
      tbc.appendChild(el("div", "subsection-title", "Основание входа в эту сделку"));
      const trBadges = el("div", "chart-meta-line");
      trBadges.appendChild(makeBadge(trEr.action_ru || "ПОКУПКА", "badge-accent"));
      trBadges.appendChild(makeBadge(trEr.basis_label || "Основание", "badge-neutral"));
      tbc.appendChild(trBadges);
      tbc.appendChild(el("p", null, trEr.text_ru || "—"));
      if (trEr.exit_action_ru) {
        tbc.appendChild(el("div", "muted", "Действие выхода: " + trEr.exit_action_ru));
      }
      box.appendChild(tbc);
    }

    const kv = el("div", "kv-grid");
    [
      kvItem("account_id", t.account_id),
      kvItem("Режим сервиса", detail.trading_env),
      kvItem("opened_at (UTC)", t.opened_at),
      kvItem("opened_at (МСК)", fmtIsoMsk(t.opened_at)),
      kvItem("closed_at (UTC)", t.closed_at || "—"),
      kvItem("closed_at (МСК)", t.closed_at ? fmtIsoMsk(t.closed_at) : "—"),
      kvItem("duration_seconds", String(t.duration_seconds)),
      kvItem("lot_size / lot_sizes", t.lot_size + " / [" + t.lot_sizes.join(", ") + "]"),
      kvItem("opened_lots / shares", t.opened_lots + " лот / " + t.opened_shares + " шт"),
      kvItem("open_lots / open_shares", t.open_lots + " лот / " + t.open_shares + " шт"),
      kvItem("entry_vwap (точный)", fmtDec(t.entry_vwap), t.entry_vwap),
      kvItem("exit_vwap (точный)", t.exit_vwap !== null ? fmtDec(t.exit_vwap) : "—", t.exit_vwap || ""),
      kvItem("entry_principal_rub", fmtRub(t.entry_principal_rub), t.entry_principal_rub),
      kvItem("exit_principal_rub", fmtRub(t.exit_principal_rub), t.exit_principal_rub),
      kvItem("gross_realized_pnl_rub", fmtRub(t.gross_realized_pnl_rub), t.gross_realized_pnl_rub),
      kvItem("realized_pnl_rub", fmtRub(t.realized_pnl_rub), t.realized_pnl_rub),
      kvItem("commission_rub", fmtRub(t.commission_rub), t.commission_rub),
      kvItem("realized_costs_rub", fmtRub(t.realized_costs_rub), t.realized_costs_rub),
      kvItem("open_cost_principal_rub", fmtRub(t.open_cost_principal_rub), t.open_cost_principal_rub),
      kvItem("open_entry_fees_rub", fmtRub(t.open_entry_fees_rub), t.open_entry_fees_rub),
      kvItem("taxes_rub / dividends_rub", fmtRub(t.taxes_rub) + " / " + fmtRub(t.dividends_rub)),
      kvItem("net_pnl_rub (точный)", fmtRub(t.net_pnl_rub), t.net_pnl_rub),
      kvItem("return_bps", t.return_bps !== null ? fmtDecShort(t.return_bps, 2) + " б.п. (" + bpsToPctString(t.return_bps) + " %)" : "—", t.return_bps || ""),
    ].forEach((node) => kv.appendChild(node));
    box.appendChild(kv);
    const scopeLine = el("div", "scope-note");
    scopeLine.title = t.net_pnl_scope;
    scopeLine.textContent =
      "Область расчёта PnL (net_pnl_scope): " +
      (t.net_pnl_scope === "AFTER_FILL_COMMISSIONS_BEFORE_TAX_AND_DIVIDENDS"
        ? "после комиссий fills, до налогов и дивидендов (" + t.net_pnl_scope + ")"
        : t.net_pnl_scope);
    box.appendChild(scopeLine);

    if (t.status === "OPEN") {
      const mkv = el("div", "kv-grid");
      [
        kvItem("mark_price", t.mark_price !== null ? fmtDec(t.mark_price) : "— (нет марки)", t.mark_price || ""),
        kvItem("mark_value_rub", t.mark_value_rub !== null ? fmtRub(t.mark_value_rub) : "—", t.mark_value_rub || ""),
        kvItem("unrealized_pnl_rub (оценка)", t.unrealized_pnl_rub !== null ? fmtRub(t.unrealized_pnl_rub) : "—", t.unrealized_pnl_rub || ""),
        kvItem("mark_ts (UTC)", t.mark_ts || "—"),
        kvItem("mark_source / stale", (t.mark_source || "—") + " / " + String(t.mark_is_stale)),
        kvItem("unrealized_note", t.unrealized_note || "—"),
      ].forEach((node) => mkv.appendChild(node));
      box.appendChild(mkv);
    }

    const sigWrap = el("div");
    sigWrap.appendChild(el("span", "kv-key", "Связанные сигналы (клик открывает карточку в блоке 1 без смены фильтра блока 2):"));
    const sigBtns = el("div", "link-list");
    (t.signal_ids || []).forEach((sid) => {
      const b = el("button", "btn btn-small", "Сигнал " + sid.slice(0, 8) + "…");
      b.type = "button";
      b.setAttribute("aria-label", "Показать сигнал " + sid + " в блоке визуальных сигналов");
      b.title = sid;
      b.addEventListener("click", function () {
        openSignalById(sid);
      });
      sigBtns.appendChild(b);
    });
    sigWrap.appendChild(sigBtns);
    box.appendChild(sigWrap);

    box.appendChild(
      el(
        "div",
        "scope-note",
        "Сверка: cash_net = " +
          fmtRub(rec.cash_net_postings_rub) +
          " против ожидаемого " +
          fmtRub(rec.expected_cash_net_rub) +
          "; position_ledger net lots = " +
          String(rec.position_ledger_net_lots) +
          " (ожидалось " +
          String(rec.expected_open_lots) +
          "). Снимок as_of (UTC): " +
          detail.as_of
      )
    );

    box.appendChild(el("div", "subsection-title", "Переключатель «Проводки fills»: отдельные исполнения (" + (detail.fills || []).length + ")"));
    box.appendChild(
      buildSimpleTable(
        ["Время trade_ts (МСК)", "Сторона", "Лоты", "Цена (точная строка)", "Комиссия ₽", "settlement_date", "trade_id"],
        (detail.fills || []).map((f) => [
          fmtIsoMsk(f.trade_ts),
          f.side,
          String(f.qty_lots),
          String(f.price),
          String(f.commission_rub),
          String(f.settlement_date),
          String(f.trade_id),
        ]),
        function (rowIdx) {
          return "UTC trade_ts: " + detail.fills[rowIdx].trade_ts + " · order_uuid: " + detail.fills[rowIdx].order_uuid;
        }
      )
    );

    const cashPostings = detail.cash_postings || [];
    const postingSummary = el("p", "scope-note");
    postingSummary.textContent =
      "Проводок position_ledger: " +
      (detail.position_postings || []).length +
      " · проводок cash_ledger по fills цикла: " +
      cashPostings.length +
      (cashPostings.length
        ? " (" + cashPostings.map((p) => p.entry_type + " " + p.amount_rub + " ₽").join("; ") + ")"
        : "");
    box.appendChild(postingSummary);
  }

  async function loadPortfolio() {
    const accountId = accountIdValue();
    const box = $("portfolio-box");
    if (!state.token || !accountId) return false;
    try {
      const data = await apiGet("/internal/v1/analytics/portfolio", { account_id: accountId });
      renderPortfolio(data);
      return true;
    } catch (err) {
      clearNode(box);
      box.appendChild(el("p", "empty-state", "Портфельная сводка не получена: " + describeApiError(err)));
      return false;
    }
  }

  function unitNavBasisText(basis) {
    const map = {
      SINGLE_INITIAL_EXTERNAL_FLOW_ONLY: "точный при одном начальном пополнении (стартовая цена единицы = 1)",
      NAV_INCOMPLETE_MARKS: "не вычисляется — не у всех открытых позиций есть марка",
      MULTIPLE_EXTERNAL_FLOWS_REQUIRE_FLOW_TIME_NAV_MARKS:
        "несколько внешних потоков: нужна точная историческая NAV на момент каждого потока (не подменяется приблизительной)",
      NO_EXTERNAL_FLOWS: "внешних пополнений в ledger нет — база unit NAV не задана",
    };
    return map[basis] || basis || "—";
  }

  function renderPortfolio(data) {
    const box = $("portfolio-box");
    clearNode(box);
    const cash = data.cash || {};
    const nav = data.nav || {};
    const positions = data.positions || {};

    const cards = el("div", "cards-grid");
    addMetricCard(
      cards,
      "NAV (касса + стоимость позиций)",
      nav.nav_rub !== null ? fmtRub(nav.nav_rub) : "—",
      nav.nav_complete
        ? "все позиции оценены свежими PIT-марками"
        : nav.nav_all_marked
        ? "есть устаревшая марка (stale) — оценка несвежая"
        : "нет марки по позициям: " + (nav && positions.missing_mark_instruments ? positions.missing_mark_instruments.join(", ") : ""),
      null,
      nav.nav_complete ? "card-pos" : "card-warn",
      nav.nav_rub
    );
    addMetricCard(
      cards,
      "Unitized NAV (текущий)",
      nav.unit_nav !== null ? fmtDec(nav.unit_nav) : "—",
      unitNavBasisText(nav.unit_nav_basis),
      null,
      nav.unit_nav !== null ? null : "card-warn",
      nav.unit_nav
    );
    addMetricCard(
      cards,
      "Касса по cash_ledger",
      fmtRub(cash.cash_ledger_total_rub),
      "расчётная касса на " + data.settlement_cutoff_date + ": " + fmtDec(cash.settled_cash_rub) + " ₽",
      null,
      null,
      cash.cash_ledger_total_rub
    );
    addMetricCard(
      cards,
      "Внешние пополнения / выводы",
      "+" + fmtDec(cash.external_deposits_rub) + " / −" + fmtDec(cash.external_withdrawals_abs_rub) + " ₽",
      "не входят в торговый PnL · нетто-поток: " + fmtSignedRub(cash.external_flows_net_rub),
      null,
      null
    );
    addMetricCard(
      cards,
      "Активный резерв под заявки",
      fmtRub(data.active_reserved_rub),
      "стоимость открытых позиций: " + (positions.positions_market_value_rub !== null ? fmtRub(positions.positions_market_value_rub) : "—"),
      null,
      null
    );
    addMetricCard(
      cards,
      "Оценка нереализ. PnL позиций",
      positions.positions_unrealized_pnl_est_rub !== null ? fmtSignedRub(positions.positions_unrealized_pnl_est_rub) : "—",
      "не добавляется к реализованному PnL; maxDD и Sharpe ниже считаются только по полному ряду дневных марок",
      pnlTextClass(positions.positions_unrealized_pnl_est_rub),
      positions.positions_unrealized_pnl_est_rub === null ? "card-warn" : null
    );
    box.appendChild(cards);

    const pc = data.paper_criterion || {};
    const critHead = el("div", "chart-meta-line");
    critHead.appendChild(el("strong", null, "Критерий живого paper:"));
    critHead.appendChild(
      makeBadge(
        pc.status || "CODE_READY_WAITING_LIVE_TIME",
        pc.status === "ELIGIBLE_FOR_HUMAN_REVIEW" ? "badge-accent" : "badge-warn"
      )
    );
    box.appendChild(critHead);
    box.appendChild(el("p", "scope-note", pc.note || ""));

    const ul = el("ul", "criteria-list");
    (pc.criteria || []).forEach((c) => {
      const li = el("li", "criteria-item");
      li.appendChild(el("span", "criteria-mark " + (c.met ? "crit-met" : "crit-not-met"), c.met ? "[ДА]" : "[НЕТ]"));
      let obs = c.observed;
      if (c.code === "REAL_TIME_4_WEEKS" && c.observed !== null) {
        const rawDays = String(c.observed);
        const dp = rawDays.split(".");
        obs = (dp[0] + "." + (dp[1] || "").slice(0, 3)).replace(/\.?0+$/, "") + " дн.";
      }
      if (obs === null || obs === undefined) obs = "не задано";
      let req = c.required;
      if (typeof req === "number" && c.unit) req = req + " " + c.unit;
      let lineText = c.label + " — наблюдается: " + obs + "; требуется: " + req;
      if (c.note === "TCA_THRESHOLD_NOT_CONFIGURED") lineText += " (порог TCA в config/paper_acceptance.yaml не задан)";
      if (c.note === "TCA_MODEL_EVALUATION_INCOMPLETE") lineText += " (модель TCA пока не покрыла все fills PIT-историей — критерий не выполнен)";
      if (c.code === "MAIN_TRADING_DAYS_20" && pc.main_days_fact_unverified) {
        lineText += " · дней с fact_traded=null: " + pc.main_days_fact_unverified;
      }
      li.appendChild(el("span", null, lineText));
      ul.appendChild(li);
    });
    box.appendChild(ul);

    const bd = cash.non_external_breakdown || {};
    box.appendChild(
      el(
        "p",
        "scope-note",
        "Правило сверки кассы (по проводкам cash_ledger): " +
          (cash.reconciliation_rule || "") +
          ". Сходится: " +
          String(cash.cash_identity_reconciles) +
          ". Нетто-разложение не-внешних проводок: принципал " +
          fmtRub(bd.trade_principal_net_rub) +
          ", комиссии " +
          fmtRub(bd.commission_rub) +
          ", биржевые сборы " +
          fmtRub(bd.exchange_fee_rub) +
          ", дивиденды/купоны " +
          fmtRub(bd.dividend_coupon_net_rub) +
          ", налоги " +
          fmtRub(bd.tax_net_rub) +
          ", прочее " +
          fmtRub(bd.other_non_external_net_rub) +
          "."
      )
    );

    const ser = nav.unit_nav_series || {};
    const serValue =
      ser.maxdd_unit_nav !== null && ser.maxdd_unit_nav !== undefined
        ? "maxDD " + fmtDec(ser.maxdd_unit_nav) + " · Sharpe " + (ser.sharpe_unit_nav !== null && ser.sharpe_unit_nav !== undefined ? fmtDec(ser.sharpe_unit_nav) : "—")
        : "пока — (ряд неполон или короток)";
    box.appendChild(
      el(
        "p",
        "scope-note",
        "Дневная серия unitized NAV (PIT-марки на конец оценочных дней, внешние потоки юнитизируются точно): точек " +
          (ser.valuation_dates_count !== undefined ? ser.valuation_dates_count : 0) +
          ", полных " +
          (ser.complete_points_count !== undefined ? ser.complete_points_count : 0) +
          ", полнота ряда: " +
          String(ser.series_complete) +
          " (" +
          (ser.basis || "—") +
          "), basis дат: " +
          (nav.valuation_dates_basis || "—") +
          ". " +
          serValue +
          " · причина maxDD=" +
          (ser.maxdd_reason || "нет") +
          ", причина Sharpe=" +
          (ser.sharpe_reason || "нет") +
          " · rf годовых: " +
          (ser.sharpe_risk_free_rate_annual !== undefined ? String(ser.sharpe_risk_free_rate_annual) : "—") +
          "."
      )
    );

    const mcftrTxt =
      nav.benchmark_mcftr_return_bps !== null && nav.benchmark_mcftr_return_bps !== undefined
        ? fmtDec(nav.benchmark_mcftr_return_bps) + " б.п. (на начальный внешний взнос: " + (nav.benchmark_mcftr_return_rub !== null ? fmtRub(nav.benchmark_mcftr_return_rub) : "—") + ")"
        : "— (PIT бары MCFTR за окно не найдены)";
    const rusfarTxt =
      nav.cash_yield_rusfar_rub !== null && nav.cash_yield_rusfar_rub !== undefined
        ? fmtRub(nav.cash_yield_rusfar_rub)
        : "— (PIT ставки RUSFAR покрывают не все дни окна или отсутствуют; справочная оценка, не проводка cash_ledger)";
    box.appendChild(
      el("p", "scope-note", "Бенчмарк MCFTR за окно: " + mcftrTxt + ". Остаток кэша к RUSFAR: " + rusfarTxt + ".")
    );

    const tca = nav.tca || {};
    box.appendChild(
      el(
        "p",
        "scope-note",
        "TCA (отклонение от модели, config/paper_acceptance.yaml): fills оценено " +
          (tca.fills_evaluated !== undefined ? tca.fills_evaluated : 0) +
          " из " +
          (tca.fills_total_in_window !== undefined ? tca.fills_total_in_window : 0) +
          ", полнота модели: " +
          String(tca.tca_complete) +
          ", среднее абс. отклонение: " +
          (tca.mean_abs_deviation_bps !== null && tca.mean_abs_deviation_bps !== undefined ? fmtDec(tca.mean_abs_deviation_bps) + " б.п." : "—") +
          " (порог: " +
          (tca.tca_max_mean_abs_deviation_bps !== null && tca.tca_max_mean_abs_deviation_bps !== undefined ? fmtDec(tca.tca_max_mean_abs_deviation_bps) + " б.п." : "не задан") +
          "). " +
          (tca.note || "")
      )
    );
  }

  function appendRichCell(td, value) {
    if (value && typeof value === "object" && value.nodeType === 1) {
      td.appendChild(value);
    } else {
      td.textContent = value === null || value === undefined ? "—" : String(value);
    }
  }

  function buildRichTable(headers, rowsCells) {
    const wrap = el("div", "table-wrap");
    const table = el("table", "data-table");
    const thead = el("thead");
    const htr = el("tr");
    headers.forEach((h) => {
      if (h && typeof h === "object" && h.nodeType === 1) htr.appendChild(h);
      else htr.appendChild(el("th", null, h));
    });
    thead.appendChild(htr);
    table.appendChild(thead);
    const tbody = el("tbody");
    rowsCells.forEach((cells) => {
      const tr = el("tr");
      cells.forEach((val) => {
        const td = el("td");
        appendRichCell(td, val);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function fmtBps(value) {
    return value !== null && value !== undefined ? fmtDecShort(value, 2) + " б.п." : "—";
  }

  function fmtSignedBps(value) {
    if (value === null || value === undefined) return "—";
    const s = cleanDecString(value);
    return (s !== null && s.charAt(0) !== "-" && s !== "0" ? "+" : "") + fmtDecShort(value, 2) + " б.п.";
  }

  function yesNoRu(v) {
    return v === true ? "да" : v === false ? "нет" : "н/д";
  }

  function renderSignalsBasisSummary() {
    const host = $("signals-basis-summary");
    clearNode(host);
    const b = state.signalsBasis;
    if (!b || !Array.isArray(b.by_basis)) {
      host.appendChild(el("p", "empty-state", "Сводка по основаниям входа не получена."));
      return;
    }
    $("signals-basis-note").textContent =
      (b.scope_ru || "") +
      " Входных сигналов в расчёте: " +
      String(b.signals_total_in_scope) +
      (b.summary_truncated ? " (ВНИМАНИЕ: суммаризация ограничена первыми 5000 входных сигналов — сузьте фильтры)." : ".");
    if (b.by_basis.length === 0) {
      host.appendChild(el("p", "empty-state", "Под текущие фильтры не попало входных сигналов (LONG/SHORT). Сигналы выхода (FLAT) отображаются в таблице и карточке сигнала."));
      return;
    }
    const rows = b.by_basis.map((r) => {
      const tagCell = el("div");
      tagCell.appendChild(el("strong", null, r.basis_label || r.basis_tag));
      tagCell.appendChild(el("div", "muted", "тег: " + r.basis_tag));
      return [
        tagCell,
        String(r.signals_count) + " (" + fmtDecShort(r.share_of_signals_pct, 2) + " %)",
        String(r.risk_approved_count),
        String(r.executed_count),
        r.sample_text_ru || "—",
      ];
    });
    host.appendChild(
      buildRichTable(
        ["Основание входа", "Сигналов (доля)", "Одобрено риском", "Исполнено", "Пример формулировки из сигнала"],
        rows
      )
    );
  }

  function renderTradesBasisSummary(customMessage) {
    const host = $("trades-basis-summary");
    clearNode(host);
    if (customMessage) {
      host.appendChild(el("p", "empty-state", customMessage));
      return;
    }
    const b = state.tradesBasisSummary;
    if (!b || !Array.isArray(b.by_entry_basis) || b.by_entry_basis.length === 0) {
      let msg = "Сводка по основаниям входа появится после загрузки реестра сделок по счёту.";
      if (!accountIdValue()) {
        msg = "Укажите account_id и нажмите «Применить счёт» — сводка по основаниям входа появится для выбранного счёта.";
      } else if (state.tradesTotal === 0) {
        msg = "По выбранному счёту и фильтрам логических сделок пока нет — основания появятся после первых исполненных входов.";
      }
      host.appendChild(el("p", "empty-state", msg));
      return;
    }
    const rows = b.by_entry_basis.map((r) => {
      const wr = r.win_rate_pct !== null && r.win_rate_pct !== undefined ? fmtDecShort(r.win_rate_pct, 2) + " %" : "— (нет закрытых)";
      const avg = r.avg_net_return_bps !== null && r.avg_net_return_bps !== undefined ? fmtSignedBps(r.avg_net_return_bps) : "—";
      return [
        r.basis_label || r.basis_tag,
        String(r.cycles_total),
        String(r.closed_count) + " / " + String(r.open_count),
        wr,
        fmtSignedRub(r.closed_net_pnl_rub),
        avg,
      ];
    });
    host.appendChild(
      buildRichTable(
        ["Основание входа (ПОКУПКА)", "Всего циклов", "Закрыто / открыто", "Win-rate закрытых", "Чистый PnL закрытых", "Средний результат закрытых"],
        rows
      )
    );
    host.appendChild(el("p", "scope-note", b.scope_ru || ""));
  }

  function shortScenarioStatusRu(status) {
    const map = {
      COMPLETED_TARGET: "Закрыто по цели",
      COMPLETED_STOP: "Закрыто по стопу",
      COMPLETED_HORIZON: "По горизонту",
      ENTRY_NOT_REACHED: "Лимит не взят",
      ENTRY_TTL_EXPIRED: "Лимит снят по TTL",
      CANCELLED_INVALIDATED: "Отменено до входа",
      PENDING_ENTRY: "Ждёт лимита входа",
      PENDING_HORIZON: "В позиции",
      INSUFFICIENT_BARS: "Мало баров",
      WATCH_COMPLETED: "Наблюдение завершено",
      WATCH_OBSERVING: "Наблюдение идёт"
    };
    return map[status] || String(status || "—");
  }

  function fmtSignedDecShort(value, maxFrac) {
    if (value === null || value === undefined) return "—";
    const s = cleanDecString(value);
    if (s === null) return "—";
    return (s.charAt(0) !== "-" && s !== "0" ? "+" : "") + fmtDecShort(s, maxFrac);
  }

  function setupKindRu(kind) {
    const map = {
      TREND_PULLBACK: "Отскок / откат по тренду",
      VOLUME_BREAKOUT: "Пробой / движение на всплеске объёма",
      RETEST_SMA: "Ретест средней (SMA)",
      MEAN_REVERSION: "Возврат к среднему (mean reversion)",
      OVERSOLD_BOUNCE: "Отскок от перепроданности",
      NEWS_CATALYST: "Новостной катализатор",
      ABSTAIN_NOISE: "Воздержание / шум (без сетапа входа)",
      DIRECTIONAL_VIEW: "Направленный взгляд (общий)",
      LEGACY_V1: "Не классифицировано при записи (v1)"
    };
    return map[kind] || String(kind || "—");
  }

  function violationCodeRu(code) {
    const map = {
      STOP_INSIDE_NOISE_0_8_ATR: "Стоп ближе 0,8×ATR — внутри рыночного шума",
      PLANNED_RR_BELOW_1_2: "Плановый R:R ниже 1,2 — цель не окупает риск"
    };
    return map[code] ? map[code] + " [" + code + "]" : String(code);
  }

  function dailyAccountIdValue() {
    return $("daily-account-id").value.trim();
  }

  function fmtTimeShortMsk(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return mskShortFormatter.format(d);
  }

  function fmtPriceClean(value) {
    return value === null || value === undefined ? "—" : fmtDecShort(value, 4);
  }

  function fmtAxisPrice(n) {
    if (!isFinite(n)) return "—";
    return String(Number(n.toFixed(2)));
  }

  function fmtR(value) {
    if (value === null || value === undefined) return "—";
    const s = cleanDecString(value);
    if (s === null) return "—";
    const clean = s.length > 6 && s.indexOf(".") >= 0 ? cleanDecString(s.slice(0, s.indexOf(".") + 3)) || s : s;
    const v = fmtDecShort(clean, 2);
    return (v.charAt(0) !== "-" && v !== "0" ? "+" : "") + v + " R";
  }

  function switchTab(tabName) {
    const tabs = {
      scenarios: ["tab-btn-scenarios", "tab-panel-scenarios"],
      outcomes: ["tab-btn-outcomes", "tab-panel-outcomes"],
      signals: ["tab-btn-signals", "tab-panel-signals"],
      trades: ["tab-btn-trades", "tab-panel-trades"],
      quant: ["tab-btn-quant", "tab-panel-quant"]
    };
    if (!tabs[tabName]) tabName = "scenarios";
    state.activeTab = tabName;
    Object.keys(tabs).forEach((key) => {
      const btn = $(tabs[key][0]);
      const panel = $(tabs[key][1]);
      if (!btn || !panel) return;
      const active = key === tabName;
      if (active) btn.classList.add("tab-btn-active");
      else btn.classList.remove("tab-btn-active");
      btn.setAttribute("aria-selected", active ? "true" : "false");
      if (active) panel.classList.remove("hidden");
      else panel.classList.add("hidden");
    });
    if (tabName === "signals") renderChart();
    if (tabName === "quant") {
      try { document.dispatchEvent(new window.CustomEvent("moex:quant-activate")); } catch (e) { /* CustomEvent unsupported */ }
    }
  }

  function ksModeRu(mode) {
    const m = {
      NORMAL: "Торговля в норме (NORMAL)",
      HALT_NEW: "СТОП новых входов (HALT_NEW)",
      CANCEL_ONLY: "Только отмена ордеров (CANCEL_ONLY)",
      REDUCE_ONLY: "Только сокращение позиций (REDUCE_ONLY)"
    };
    return m[mode] || String(mode || "—");
  }

  function renderTodayHero() {
    const host = $("today-hero-cards");
    if (!host) return;
    clearNode(host);
    if (!state.token) {
      host.appendChild(el("div", "empty-state cards-empty", "Токен не задан — подключитесь (или откройте через ярлык MOEX Дашборд), чтобы увидеть сводку дня."));
      return;
    }
    const ctx = state.contextData;
    const ks = ctx && ctx.kill_switch ? ctx.kill_switch : {};
    const rec = ctx && ctx.reconcile ? ctx.reconcile : {};
    const md = ctx && ctx.market_data ? ctx.market_data : {};
    const ksMode = ks.mode || null;
    addMetricCard(
      host,
      "Защита и режим",
      ctx ? ksModeRu(ksMode) : "Контекст не получен",
      "live_trading_enabled: " + (ctx ? String(ctx.live_trading_enabled) : "—") + " · режим: " + (ctx ? ctx.trading_env : "—"),
      ksMode === "NORMAL" ? "pos-text" : "neg-text",
      ksMode === "NORMAL" ? "card-pos" : "card-neg"
    );
    const unresolved = rec.unresolved_count !== undefined && rec.unresolved_count !== null ? Number(rec.unresolved_count) : null;
    addMetricCard(
      host,
      "Сверка с брокером",
      unresolved !== null ? String(unresolved) + " нерешённых" : "—",
      rec.reconcile_confirmed_clean ? "последняя сверка чистая и подтверждена" : "время подтверждённой чистой сверки н/д · CRIT: " + String(rec.unresolved_critical_count !== undefined ? rec.unresolved_critical_count : "н/д"),
      unresolved === 0 ? "pos-text" : unresolved !== null ? "neg-text" : "",
      unresolved === 0 ? "card-pos" : "card-warn"
    );
    addMetricCard(
      host,
      "Последний бар в БД (МСК)",
      md.last_bar_end_ts ? fmtTimeShortMsk(md.last_bar_end_ts) : "баров нет",
      md.last_bar_end_ts ? "возраст от среза as_of: " + fmtDuration(md.last_bar_age_seconds) + " · UTC " + md.last_bar_end_ts : "PIT-ряд в базе пока пуст",
      null,
      null,
      md.last_bar_end_ts || ""
    );

    const sd = state.scenariosData;
    if (!sd || !sd.scorecard) {
      addMetricCard(host, "Мои активные сценарии", "—", "журнал решений ещё не загружен или источник недоступен", null, "card-warn");
      addMetricCard(host, "Завершённые сценарии и R", "—", "нет подтверждённого снимка журнала", null, null);
      return;
    }
    const allItems = Array.isArray(sd.decisions) ? sd.decisions : [];
    const myItems = allItems.filter((d) => d.author_kind === "KIMI_ANALYST");
    const activeMy = myItems.filter((d) => {
      const st = String(d.status || "");
      return st.indexOf("PENDING_") === 0 || st === "WATCH_OBSERVING";
    });
    const myBuyWait = activeMy.filter((d) => d.action_code === "BUY" && d.status === "PENDING_ENTRY").length;
    const mySellWait = activeMy.filter((d) => d.action_code === "SELL" && d.status === "PENDING_ENTRY").length;
    const myWatchActive = activeMy.filter((d) => d.action_code === "WATCH").length;
    const myActivePos = activeMy.filter((d) => d.status === "PENDING_HORIZON").length;
    addMetricCard(
      host,
      "Мои сценарии в работе",
      String(activeMy.length),
      "из моих " + myItems.length + ": ждут входа BUY " + myBuyWait + (mySellWait ? " + прогноз SELL " + mySellWait : "") + " · в позиции " + myActivePos + " · WATCH " + myWatchActive,
      null,
      "card-pos"
    );
    const sc = sd.scorecard;
    addMetricCard(
      host,
      "Завершённые сценарии и R",
      String(sc.evaluated_trades_count || 0),
      "win-rate: " + (sc.win_rate_pct !== null && sc.win_rate_pct !== undefined ? fmtDecShort(sc.win_rate_pct, 2) + " %" : "— (не 0%)") + " · средний R: " + fmtR(sc.mean_r_multiple) + " · WATCH: " + (sc.watch_total_count || 0),
      null,
      null
    );
  }

  async function loadScenarios(opts) {
    const isAuto = Boolean(opts && opts.fromAuto);
    if (!state.token) return false;
    let data = null;
    try {
      data = await apiGet("/internal/v1/analytics/scenarios", { limit: 200 });
    } catch (err) {
      state.scenariosData = null;
      setAlert($("scenarios-error"), describeApiError(err), errorKind(err));
      try {
        renderScenarios({ preserveDetail: false });
      } catch (renderErr) {
        clearNode($("scenario-cards-list"));
        $("scenario-cards-list").appendChild(el("p", "empty-state", "Данные не отображены из-за ошибки."));
      }
      return false;
    }
    state.scenariosData = data;
    setAlert($("scenarios-error"), null);
    try {
      renderScenarios({ preserveDetail: isAuto, preserveScroll: isAuto });
      return true;
    } catch (renderErr) {
      setAlert(
        $("scenarios-error"),
        "Ошибка отрисовки панели сценариев на странице (не ошибка API): " + (renderErr && renderErr.message ? String(renderErr.message) : "JS exception"),
        "danger"
      );
      return false;
    }
  }

  function renderAuthorComparison(container, sc) {
    clearNode(container);
    const byA = (sc && sc.by_author) || {};
    const defs = [
      { key: "KIMI_ANALYST", title: "Мои решения Kimi (анализирую я)", note: "решения принимаю я (Kimi)" },
      { key: "DETERMINISTIC_RUBRIC", title: "Эталонное правило SMA/RSI/объём (без ИИ)", note: "механический скрипт, не ИИ · автозапись отключена" }
    ];
    const rows = defs.map((d) => {
      const a = byA[d.key] || {};
      const ba = a.by_action || {};
      const c1 = el("div");
      c1.appendChild(el("strong", null, d.title));
      c1.appendChild(el("div", "muted", d.note));
      const wrCell = el("div");
      wrCell.appendChild(
        el(
          "div",
          null,
          a.win_rate_pct !== null && a.win_rate_pct !== undefined
            ? fmtDecShort(a.win_rate_pct, 2) + " %" + (a.small_sample ? " (мало n)" : "")
            : "— (нет закрытых)"
        )
      );
      wrCell.appendChild(
        el(
          "div",
          "muted",
          "стянутый: " +
            (a.win_rate_shrunk_pct !== null && a.win_rate_shrunk_pct !== undefined ? fmtDecShort(a.win_rate_shrunk_pct, 2) + " %" : "—")
        )
      );
      return [
        c1,
        String(a.decisions_total !== undefined ? a.decisions_total : 0),
        String(ba.BUY || 0) + " / " + String(ba.SELL || 0) + " / " + String(ba.WATCH || 0),
        String(a.evaluated_trades_count || 0) + " (побед: " + String(a.wins_count || 0) + ")",
        wrCell,
        fmtSignedBps(a.mean_net_bps),
        fmtR(a.mean_r_multiple)
      ];
    });
    container.appendChild(
      buildRichTable(
        ["Подход", "Всего решений", "BUY / SELL / WATCH", "Заверш. сделок", "Win-rate (сырой / стянутый)", "Средний net, б.п.", "Средний R"],
        rows
      )
    );
  }

  function renderLimitEconomics(sc) {
    const host = $("limit-economics-box");
    clearNode(host);
    if (!sc) {
      host.appendChild(el("p", "empty-state", "Нет подтверждённых данных журнала решений."));
      return;
    }
    const le = sc.limit_execution_economics || {};
    const clean = sc.discipline_clean_scorecard || {};
    const k = sc.shrink_prior_m0 !== null && sc.shrink_prior_m0 !== undefined ? fmtDecShort(sc.shrink_prior_m0, 0) : "20";
    const minN = sc.small_sample_min_n !== null && sc.small_sample_min_n !== undefined ? sc.small_sample_min_n : 30;

    const cards = el("div", "cards-grid");
    addMetricCard(
      cards,
      "Win-rate со шринкажем к общему среднему",
      sc.win_rate_shrunk_pct !== null && sc.win_rate_shrunk_pct !== undefined ? fmtDecShort(sc.win_rate_shrunk_pct, 2) + " %" : "—",
      "сырой: " +
        (sc.win_rate_pct !== null && sc.win_rate_pct !== undefined ? fmtDecShort(sc.win_rate_pct, 2) + " %" : "—") +
        " · Wilson 95% ДИ: " +
        (sc.win_rate_wilson95_low_pct !== null && sc.win_rate_wilson95_low_pct !== undefined
          ? fmtDecShort(sc.win_rate_wilson95_low_pct, 2) + "–" + fmtDecShort(sc.win_rate_wilson95_high_pct, 2) + " %"
          : "н/д") +
        " · априор m₀=" + k,
      null,
      sc.win_rate_pct !== null && sc.win_rate_pct !== undefined ? null : "card-warn"
    );
    addMetricCard(
      cards,
      "Стресс издержек ×2",
      fmtSignedBps(sc.mean_net_bps_cost2x),
      "win-rate при двойных издержках: " +
        (sc.win_rate_cost2x_pct !== null && sc.win_rate_cost2x_pct !== undefined ? fmtDecShort(sc.win_rate_cost2x_pct, 2) + " %" : "—") +
        " · средний R: " + fmtR(sc.mean_r_cost2x) + " (базовый: " + fmtR(sc.mean_r_multiple) + ")",
      pnlTextClass(sc.mean_net_bps_cost2x),
      null
    );
    addMetricCard(
      cards,
      "Точка безубыточности win-rate",
      sc.breakeven_win_rate_pct !== null && sc.breakeven_win_rate_pct !== undefined ? fmtDecShort(sc.breakeven_win_rate_pct, 2) + " %" : "—",
      sc.breakeven_note_ru || "Минимальная доля побед при текущем соотношении среднего выигрыша и среднего убытка",
      null,
      null
    );
    addMetricCard(
      cards,
      "Исполнение лимиток (терминальные идеи)",
      le.limit_terminal_count ? fmtDecShort(le.limit_entry_fill_rate_pct, 2) + " %" : "—",
      "исполнено лимитом " + String(le.limit_filled_in_terminal_count || 0) + " из " + String(le.limit_terminal_count || 0) +
        " · ещё не в паре сравнения: " + String(le.pending_or_unresolved_directional_count || 0),
      null,
      le.limit_terminal_count ? null : "card-warn"
    );
    addMetricCard(
      cards,
      "Неисполненные лимитки: упущено / сбережено",
      String(le.missed_profitable_moves_count || 0) + " / " + String(le.avoided_losing_moves_count || 0),
      "слева — упущенные прибыльные ходы немедленного входа, справа — сбережённые от убытка среди " + String(le.unfilled_terminal_count || 0) + " снятых лимиток",
      null,
      null
    );
    addMetricCard(
      cards,
      "Итог «лимит − немедленный вход»",
      fmtSignedBps(le.limit_vs_immediate_total_delta_bps),
      "сумма net по терминальным парам (1 условная позиция на идею): лимит " +
        fmtSignedBps(le.limit_strategy_total_net_bps) + " против рынка " + fmtSignedBps(le.immediate_strategy_total_net_bps),
      pnlTextClass(le.limit_vs_immediate_total_delta_bps),
      null
    );
    host.appendChild(cards);
    host.appendChild(el("p", "scope-note", le.scope_ru || ""));
    host.appendChild(el("p", "scope-note", le.delta_note_ru || ""));

    const planWrap = el("div", "sub-panel");
    const pTitle = el("div", "subsection-title", "Дисциплина плана и отмены лимиток до входа");
    planWrap.appendChild(pTitle);
    const pvCount = Number(sc.process_violation_count || 0);
    planWrap.appendChild(
      makeBadge(
        pvCount > 0 ? "Нарушений дисциплины плана: " + String(pvCount) : "Нарушений дисциплины плана не зафиксировано",
        pvCount > 0 ? "badge-danger" : "badge-ok"
      )
    );
    const pvLines = [
      "Снято устаревших лимиток по TTL (ENTRY_TTL_EXPIRED): " + String(sc.entry_ttl_expired_count || 0) + " — после TTL более поздние касания цены не засчитываются как вход.",
      "Отменено до входа при сломе тезиса закрытием (CANCELLED_INVALIDATED): " + String(sc.cancelled_invalidated_count || 0) + ".",
      "Не дошло до лимита за всё окно без TTL-снятия: " + String(sc.entry_not_reached_count || 0) + " · недостаточно баров данных: " + String(sc.insufficient_bars_count || 0) + ".",
      "Статистика только без нарушений процесса: сделок " + String(clean.evaluated_trades_count || 0) + ", win-rate " +
        (clean.win_rate_pct !== null && clean.win_rate_pct !== undefined ? fmtDecShort(clean.win_rate_pct, 2) + " %" : "—") +
        ", средний R " + fmtR(clean.mean_r_multiple) + ". Прибыль, полученная нарушением плана, не поощряется и здесь исключена."
    ];
    const ul = el("ul", "reason-list");
    pvLines.forEach((t) => ul.appendChild(el("li", null, t)));
    planWrap.appendChild(ul);
    if (pvCount > 0 && Array.isArray(sc.process_violation_decisions)) {
      const vRows = sc.process_violation_decisions.map((v) => [
        String(v.ticker || "—") + " (" + String(v.action_code || "") + ")",
        (v.codes || []).map((c) => violationCodeRu(c)).join("; "),
        v.counts_in_win_rate ? "сделка состоялась — итог " + fmtR(v.r_multiple) + " (в чистую статистику не входит)" : "сделки в win-rate нет"
      ]);
      planWrap.appendChild(buildRichTable(["Решение", "Нарушение плана", "Исход"], vRows));
    }
    host.appendChild(planWrap);

    const sliceWrap = el("div", "sub-panel");
    sliceWrap.appendChild(el("div", "subsection-title", "Грубые срезы по режиму рынка и типу сетапа (с предохранителем n < " + String(minN) + ")"));
    const buildSliceTable = (rows, firstHead) => {
      if (!rows || rows.length === 0) return el("p", "muted", "Данных для срезов пока нет.");
      const rCells = rows.map((r) => {
        const wr = el("div");
        wr.appendChild(el("div", null, r.win_rate_pct !== null && r.win_rate_pct !== undefined ? fmtDecShort(r.win_rate_pct, 2) + " %" : "—"));
        wr.appendChild(el("div", "muted", "стянутый " + (r.win_rate_shrunk_pct !== null && r.win_rate_shrunk_pct !== undefined ? fmtDecShort(r.win_rate_shrunk_pct, 2) + " %" : "—")));
        const wi =
          r.win_rate_wilson95_low_pct !== null && r.win_rate_wilson95_low_pct !== undefined
            ? fmtDecShort(r.win_rate_wilson95_low_pct, 1) + "–" + fmtDecShort(r.win_rate_wilson95_high_pct, 1) + " %"
            : "н/д";
        const nTxt = String(r.evaluated_trades_count || 0) + (r.small_sample ? " (мало n — не вывод!)" : "");
        return [String(r.tag), String(r.decisions_count || 0), nTxt, wr, wi, fmtR(r.mean_r_multiple), fmtR(r.mean_r_shrunk)];
      });
      return buildRichTable([firstHead, "Решений", "Сделок n", "Win-rate", "Wilson 95% ДИ", "Средний R", "Стянутый R̄"], rCells);
    };
    sliceWrap.appendChild(el("div", "scope-note", "По режиму рынка на момент записи (REGIME_UNKNOWN_V1 — ранние записи v1, где режим не сохранялся):"));
    sliceWrap.appendChild(buildSliceTable(sc.by_regime || [], "Режим"));
    sliceWrap.appendChild(el("div", "scope-note", "По типу сетапа (setup_kind):"));
    sliceWrap.appendChild(buildSliceTable(sc.by_setup || [], "Тип сетапа"));
    host.appendChild(sliceWrap);
  }

  function renderTagOutcomesChart(sc) {
    const host = $("tag-outcomes-chart");
    clearNode(host);
    const tags = (sc && Array.isArray(sc.by_tag) ? sc.by_tag : []).filter(
      (t) => t.evaluated_trades_count > 0 && t.mean_r_multiple !== null && t.mean_r_multiple !== undefined
    );
    if (tags.length === 0) {
      host.appendChild(
        el(
          "p",
          "empty-state",
          "Завершённых направленных сделок сценария пока нет — график среднего R по сценариям появится автоматически после первых закрытых исходов. Нулевые столбики не подставляются. Текущие статусы ожидания и качество WATCH видны в таблице ниже."
        )
      );
      return;
    }
    const top = tags.slice(0, 12);
    const maxAbs = Math.max(0.2, ...top.map((t) => Math.abs(Number(t.mean_r_multiple) || 0)));
    const W = 860;
    const rowH = 30;
    const padT = 10;
    const H = padT + top.length * rowH + 12;
    const labelW = 290;
    const valueW = 70;
    const plotW = W - labelW - valueW - 24;
    const zeroX = labelW + (plotW * maxAbs) / (2 * maxAbs);
    const halfW = plotW / 2;
    const svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, class: "tag-chart-svg", role: "img", "aria-label": "Средний результат R по сценариям" }, null);
    svg.appendChild(svgEl("line", { x1: zeroX, y1: padT - 4, x2: zeroX, y2: H - padT, class: "axis-line" }));
    top.forEach((t, idx) => {
      const y = padT + idx * rowH + 5;
      const rVal = Number(t.mean_r_multiple) || 0;
      const barW = (Math.abs(rVal) / maxAbs) * halfW;
      const x = rVal >= 0 ? zeroX : zeroX - barW;
      const shortTag = t.tag.length > 38 ? t.tag.slice(0, 37) + "…" : t.tag;
      const lbl = svgEl("text", { x: 6, y: y + 13, class: "sc-zone-label" }, shortTag);
      svg.appendChild(lbl);
      const rect = svgEl("rect", { x: x, y: y, width: Math.max(1, barW), height: rowH - 12, class: rVal >= 0 ? "sc-bar-pos" : "sc-bar-neg" }, null);
      rect.appendChild(svgEl("title", null, t.tag + " · средний R: " + fmtR(t.mean_r_multiple) + " · сделок: " + t.evaluated_trades_count));
      svg.appendChild(rect);
      const tx = rVal >= 0 ? x + barW + 5 : x - 58;
      svg.appendChild(svgEl("text", { x: tx, y: y + 13, class: "sc-zone-label" }, fmtR(t.mean_r_multiple)));
    });
    host.appendChild(svg);
  }

  function filteredScenarioItems(items) {
    return items.filter((item) => {
      if (state.scenarioFilterAuthor && item.author_kind !== state.scenarioFilterAuthor) return false;
      if (state.scenarioFilterTicker && item.ticker !== state.scenarioFilterTicker) return false;
      if (state.scenarioTagFilter && (item.tags || []).indexOf(state.scenarioTagFilter) < 0) return false;
      const st = String(item.status || "");
      if (state.scenarioFilterStatus === "open" && !(st.indexOf("PENDING_") === 0 || st === "WATCH_OBSERVING")) return false;
      if (state.scenarioFilterStatus === "completed" && item.counts_in_win_rate !== true) return false;
      if (state.scenarioFilterStatus === "not_reached" && !(st === "ENTRY_NOT_REACHED" || st === "ENTRY_TTL_EXPIRED" || st === "CANCELLED_INVALIDATED" || st === "INSUFFICIENT_BARS")) return false;
      if (state.scenarioFilterStatus === "watch" && item.action_code !== "WATCH") return false;
      return true;
    });
  }

  function scenarioDetailSignature(item) {
    return [
      item.decision_id,
      item.status,
      item.net_bps,
      item.mark_to_market_net_bps,
      item.r_multiple,
      item.mark_to_market_r,
      item.bars_observed_in_window,
      item.entry_fill_price,
      item.exit_price
    ].join("|");
  }

  function selectScenarioDecision(decisionId) {
    state.selectedScenarioId = decisionId;
    renderScenarios({ preserveDetail: false, preserveScroll: true });
    const items = (state.scenariosData && state.scenariosData.decisions) || [];
    const sel = items.find((d) => d.decision_id === decisionId);
    if (sel) loadScenarioChartBars(sel, true);
  }

  function loadScenarioChartBars(item, forceReload) {
    const uid = item.instrument_uid;
    if (!uid || !state.token) return;
    if (!forceReload && state.scenarioBarsCache[uid]) {
      renderScenarioChartInto(item);
      return;
    }
    if (state.scenarioChartLoading[uid]) return;
    state.scenarioChartLoading[uid] = true;
    apiGet("/internal/v1/analytics/market/bars", { instrument_uid: uid, timeframe: "1d", limit: 120 })
      .then((data) => {
        state.scenarioBarsCache[uid] = data;
      })
      .catch(() => {
        state.scenarioBarsCache[uid] = { items: [], count: 0, error: true };
      })
      .finally(() => {
        state.scenarioChartLoading[uid] = false;
        if (state.selectedScenarioId === item.decision_id) renderScenarioChartInto(item);
      });
  }

  function renderScenarioChartInto(item) {
    const host = $("scenario-chart-host");
    const noteNode = $("scenario-chart-note");
    if (!host) return;
    clearNode(host);
    const svg = svgEl("svg", { viewBox: "0 0 860 360", width: "100%", role: "img", "aria-label": "График сценария с зонами стопа и цели" }, null);
    const data = state.scenarioBarsCache[item.instrument_uid];

    if (!data) {
      svg.appendChild(svgEl("text", { x: 430, y: 180, class: "axis-label", "text-anchor": "middle" }, "Загрузка дневных баров инструмента из API…"));
      host.appendChild(svg);
      if (noteNode) noteNode.textContent = "Запрашиваем дневной PIT-ряд по instrument_uid этого решения.";
      return;
    }

    const allBars = Array.isArray(data.items) ? data.items : [];
    const bars = allBars.slice(-80);
    if (bars.length === 0) {
      svg.appendChild(svgEl("text", { x: 430, y: 180, class: "axis-label", "text-anchor": "middle" }, "В БД нет PIT-доступных баров timeframe=1d для этого instrument_uid на текущий as_of."));
      host.appendChild(svg);
      if (noteNode) noteNode.textContent = "График не подменяется демо-данными: баров 1d нет в ответе API.";
      return;
    }

    const W = 860, H = 360, padL = 12, padR = 86, padT = 24, padB = 28;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const recTs = new Date(item.recorded_at_utc).getTime();
    const startTimes = bars.map((b) => new Date(b.start_ts).getTime());
    const endTimes = bars.map((b) => new Date(b.end_ts).getTime());
    const tMin = Math.min(startTimes[0], isFinite(recTs) ? recTs - 6 * 3600 * 1000 : startTimes[0]);
    const tMaxRaw = Math.max(endTimes[endTimes.length - 1], isFinite(recTs) ? recTs + 3 * 86400 * 1000 : endTimes[endTimes.length - 1]);
    const tSpan = Math.max(1, tMaxRaw - tMin);
    const xForTime = (t) => padL + plotW * (t - tMin) / tSpan;

    const limitP = item.entry_limit_price !== null ? Number(item.entry_limit_price) : null;
    const stopP = item.invalidation_price !== null && item.invalidation_price !== undefined ? Number(item.invalidation_price) : null;
    const targetP = item.target_price !== null && item.target_price !== undefined ? Number(item.target_price) : null;
    const refP = item.ref_price !== null && item.ref_price !== undefined ? Number(item.ref_price) : null;

    let minP = Infinity, maxP = -Infinity;
    bars.forEach((b) => {
      const hi = Number(b.raw_high), lo = Number(b.raw_low);
      if (isFinite(hi)) maxP = Math.max(maxP, hi);
      if (isFinite(lo)) minP = Math.min(minP, lo);
    });
    [limitP, stopP, targetP, refP].forEach((v) => {
      if (v !== null && isFinite(v)) {
        minP = Math.min(minP, v);
        maxP = Math.max(maxP, v);
      }
    });
    if (!isFinite(minP) || !isFinite(maxP)) {
      minP = 0; maxP = 1;
    }
    const pSpan = maxP - minP || Math.max(1, maxP * 0.01);
    minP -= pSpan * 0.06;
    maxP += pSpan * 0.06;
    const yForPrice = (p) => padT + plotH * (1 - (p - minP) / (maxP - minP));

    for (let g = 0; g <= 4; g += 1) {
      const price = minP + (maxP - minP) * (g / 4);
      const y = yForPrice(price);
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, class: "sc-grid-line" }));
      svg.appendChild(svgEl("text", { x: W - padR + 4, y: y + 3, class: "sc-axis-text" }, fmtAxisPrice(price)));
    }

    const bw = Math.max(2, Math.min(7, (plotW / Math.max(10, bars.length)) * 0.65));
    bars.forEach((b, idx) => {
      const o = Number(b.raw_open), h = Number(b.raw_high), l = Number(b.raw_low), c = Number(b.raw_close);
      const tMid = (startTimes[idx] + endTimes[idx]) / 2;
      const cx = Math.max(padL + 2, Math.min(W - padR - 2, xForTime(tMid)));
      svg.appendChild(svgEl("line", { x1: cx, y1: yForPrice(h), x2: cx, y2: yForPrice(l), class: "sc-wick" }));
      const yTop = yForPrice(Math.max(o, c));
      const bh = Math.max(1, Math.abs(yForPrice(o) - yForPrice(c)));
      const rect = svgEl("rect", { x: cx - bw / 2, y: yTop, width: bw, height: bh, class: c >= o ? "sc-c-up" : "sc-c-down" }, null);
      rect.appendChild(svgEl("title", null, "Бар " + String(b.start_ts).slice(0, 10) + " · O " + b.raw_open + " H " + b.raw_high + " L " + b.raw_low + " C " + b.raw_close));
      svg.appendChild(rect);
    });

    const isWatch = item.action_code === "WATCH";
    const decX = Math.max(padL + 2, Math.min(W - padR - 2, xForTime(isFinite(recTs) ? recTs : endTimes[endTimes.length - 1])));

    if (!isWatch && limitP !== null && isFinite(limitP)) {
      if (targetP !== null && isFinite(targetP)) {
        const yA = yForPrice(Math.max(limitP, targetP)), yB = yForPrice(Math.min(limitP, targetP));
        svg.appendChild(svgEl("rect", { x: decX, y: yA, width: Math.max(1, W - padR - decX), height: Math.max(1, yB - yA), class: "sc-target-zone" }));
        if (W - padR - decX > 58) {
          svg.appendChild(svgEl("text", { x: decX + 5, y: Math.max(yA + 12, (yA + yB) / 2 - 3), class: "sc-zone-label" }, "Цель"));
        }
      }
      if (stopP !== null && isFinite(stopP)) {
        const yA = yForPrice(Math.max(limitP, stopP)), yB = yForPrice(Math.min(limitP, stopP));
        svg.appendChild(svgEl("rect", { x: decX, y: yA, width: Math.max(1, W - padR - decX), height: Math.max(1, yB - yA), class: "sc-stop-zone" }));
        if (W - padR - decX > 58) {
          svg.appendChild(svgEl("text", { x: decX + 5, y: Math.min(yB - 4, (yA + yB) / 2 + 10), class: "sc-zone-label" }, "Стоп"));
        }
      }
    }

    const levelLine = (val, cls) => {
      if (val === null || !isFinite(val)) return;
      const y = yForPrice(val);
      svg.appendChild(svgEl("line", { x1: padL, y1: y, x2: W - padR, y2: y, class: cls }));
    };
    levelLine(refP, "sc-level-ref");
    if (!isWatch) {
      levelLine(limitP, "sc-level-limit");
      levelLine(stopP, "sc-level-stop");
      levelLine(targetP, "sc-level-target");
    }

    const allIdxByStart = {};
    allBars.forEach((ab, idxAll) => {
      allIdxByStart[String(ab.start_ts)] = idxAll;
    });
    const allCloses = allBars.map((ab) => Number(ab.raw_close));
    const smaLinePts = (win) => {
      const pts = [];
      bars.forEach((b, idx) => {
        const gi = allIdxByStart[String(b.start_ts)];
        if (typeof gi !== "number" || gi + 1 < win) return;
        const sliceC = allCloses.slice(gi + 1 - win, gi + 1);
        const avg = sliceC.reduce((acc, v) => acc + v, 0) / win;
        const cx = Math.max(padL + 2, Math.min(W - padR - 2, xForTime((startTimes[idx] + endTimes[idx]) / 2)));
        pts.push(fmtAxisPrice(cx) + "," + fmtAxisPrice(yForPrice(avg)));
      });
      return pts.join(" ");
    };
    const p20 = smaLinePts(20);
    const p50 = smaLinePts(50);
    if (p20) svg.appendChild(svgEl("polyline", { points: p20, class: "sc-sma20-line" }, null));
    if (p50) svg.appendChild(svgEl("polyline", { points: p50, class: "sc-sma50-line" }, null));

    if (isFinite(recTs)) {
      const priorBars = allBars.filter((ab) => new Date(ab.end_ts).getTime() <= recTs).slice(-20);
      if (priorBars.length >= 5) {
        let supP = Infinity, resP = -Infinity;
        priorBars.forEach((ab) => {
          supP = Math.min(supP, Number(ab.raw_low));
          resP = Math.max(resP, Number(ab.raw_high));
        });
        if (isFinite(supP) && supP >= minP && supP <= maxP) levelLine(supP, "sc-sr-line");
        if (isFinite(resP) && resP >= minP && resP <= maxP) levelLine(resP, "sc-sr-line");
      }
    }

    svg.appendChild(svgEl("line", { x1: decX, y1: padT - 4, x2: decX, y2: H - padB, class: "sc-decision-line" }));
    const lblX = decX + 4 < W - padR - 70 ? decX + 4 : Math.max(padL, decX - 70);
    svg.appendChild(svgEl("text", { x: lblX, y: 14, class: "sc-zone-label" }, "Решение →"));

    host.appendChild(svg);
    if (noteNode) {
      const noteBase =
        "Свечи RAW (1d) из /market/bars: последние " + bars.length + " PIT-баров (end_ts и available_ts ≤ as_of запроса " + fmtTimeShortMsk(data.as_of) + "). Фиолетовая линия — момент записи решения (" +
        fmtTimeShortMsk(item.recorded_at_utc) + "). ";
      noteNode.textContent = isWatch
        ? noteBase + "Для WATCH зон сделки нет: мы отслеживаем изменение цены от опоры после решения и сравниваем с тем, чего избежало воздержание."
        : noteBase + "Зелёная зона — путь к цели, красная — зона риска до стопа от лимита входа; полосы отрисованы справа от решения схематично для чтения уровней (окно считается в торговых барах, не по ширине зоны на экране).";
    }
  }

  function renderTagChips(sc) {
    const host = $("scenario-tag-chips");
    clearNode(host);
    if (!state.token || !sc) return;
    const tags = Array.isArray(sc.by_tag) ? sc.by_tag : [];
    const allBtn = el("button", "tag-chip" + (state.scenarioTagFilter ? "" : " tag-chip-active"), "Все теги");
    allBtn.type = "button";
    allBtn.addEventListener("click", function () {
      state.scenarioTagFilter = "";
      renderScenarios({ preserveDetail: false });
      ensureBarsForSelected();
    });
    host.appendChild(allBtn);
    tags.forEach((t) => {
      const active = state.scenarioTagFilter === t.tag;
      const b = el("button", "tag-chip" + (active ? " tag-chip-active" : ""), String(t.tag) + " (" + String(t.decisions_count) + ")");
      b.type = "button";
      b.title = "Показать решения только с тегом «" + t.tag + "» (клик повторно — сбросить фильтр тега)";
      b.addEventListener("click", function () {
        state.scenarioTagFilter = active ? "" : String(t.tag);
        renderScenarios({ preserveDetail: false });
        ensureBarsForSelected();
      });
      host.appendChild(b);
    });
  }

  function ensureBarsForSelected() {
    if (!state.scenariosData || !Array.isArray(state.scenariosData.decisions)) return;
    const sel = state.scenariosData.decisions.find((d) => d.decision_id === state.selectedScenarioId);
    if (sel) loadScenarioChartBars(sel, false);
  }

  function renderScenarioCards(container, items) {
    const scrollTop = container.scrollTop;
    clearNode(container);
    items.forEach((item) => {
      const card = el("div", "sc-card" + (item.decision_id === state.selectedScenarioId ? " sc-card-selected" : ""));
      card.setAttribute("role", "button");
      card.setAttribute("tabindex", "0");
      card.setAttribute("aria-label", "Открыть сценарий " + item.ticker + " " + (item.action_short_ru || item.action_code));

      const top = el("div", "sc-card-top");
      const tLeft = el("div");
      tLeft.appendChild(el("strong", null, item.ticker + " "));
      tLeft.appendChild(el("span", "muted", item.class_code || ""));
      top.appendChild(tLeft);
      const stBadge = makeBadge(shortScenarioStatusRu(item.status), item.counts_in_win_rate ? (item.is_win ? "badge-ok" : "badge-danger") : "badge-neutral");
      stBadge.title = item.status_label_ru || item.status;
      top.appendChild(stBadge);
      card.appendChild(top);

      const bRow = el("div", "sc-badges-row");
      const actCls = item.action_code === "BUY" ? "badge-accent" : item.action_code === "SELL" ? "badge-warn" : "badge-neutral";
      bRow.appendChild(makeBadge(item.action_short_ru || item.action_code, actCls));
      bRow.appendChild(makeBadge(item.author_kind === "KIMI_ANALYST" ? "Kimi" : "правило (без ИИ)", item.author_kind === "KIMI_ANALYST" ? "badge-accent" : "badge-neutral"));
      card.appendChild(bRow);

      const lv = el("div", "sc-levels", "лимит " + fmtPriceClean(item.entry_limit_price) + " · стоп " + fmtPriceClean(item.invalidation_price) + " · цель " + fmtPriceClean(item.target_price));
      lv.title = "Точные значения: limit=" + item.entry_limit_price + ", stop=" + item.invalidation_price + ", target=" + item.target_price + ", ref=" + item.ref_price;
      card.appendChild(lv);

      if (item.counts_in_win_rate) {
        const rRow = el("div", "sc-result-row " + pnlTextClass(item.r_multiple !== null && item.r_multiple !== undefined ? item.r_multiple : item.net_bps), "Итог: " + fmtR(item.r_multiple) + " (" + fmtSignedBps(item.net_bps) + ")");
        card.appendChild(rRow);
      } else if (item.action_code === "WATCH") {
        const wTxt = item.price_move_from_ref_bps !== null && item.price_move_from_ref_bps !== undefined
          ? "Цена от опоры: " + fmtSignedBps(item.price_move_from_ref_bps)
          : "Наблюдение: бары окна ещё не закрыты";
        card.appendChild(el("div", "muted", wTxt));
      } else if (item.mark_to_market_net_bps !== null && item.mark_to_market_net_bps !== undefined) {
        card.appendChild(el("div", "muted", "Переоценка (вне итога): " + fmtR(item.mark_to_market_r) + " · " + fmtSignedBps(item.mark_to_market_net_bps)));
      }

      const tWrap = el("div", "scenario-tags");
      (item.tags || []).slice(0, 3).forEach((tg) => {
        const chip = el("button", "tag-chip", String(tg));
        chip.type = "button";
        chip.title = "Фильтровать журнал по сценарию «" + tg + "»";
        chip.addEventListener("click", function (ev) {
          ev.stopPropagation();
          state.scenarioTagFilter = String(tg);
          renderScenarios({ preserveDetail: false });
          ensureBarsForSelected();
        });
        tWrap.appendChild(chip);
      });
      card.appendChild(tWrap);

      const meta = el("div", "sc-card-meta", fmtTimeShortMsk(item.recorded_at_utc) + " МСК · окно " + String(item.horizon_bars) + " бар(ов), набрано " + String(item.bars_observed_in_window));
      meta.title = "UTC записи: " + item.recorded_at_utc + " · клик по карточке открывает её справа, клик по тегу фильтрует список";
      card.appendChild(meta);

      card.addEventListener("click", function () {
        selectScenarioDecision(item.decision_id);
      });
      card.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          selectScenarioDecision(item.decision_id);
        }
      });
      container.appendChild(card);
    });
    container.scrollTop = scrollTop;
  }

  function renderScenarioTable(items) {
    const tbody = $("scenarios-tbody");
    clearNode(tbody);
    if (items.length === 0) {
      singleRowMessage(tbody, 6, "По текущим фильтрам нет решений — нажмите «Сбросить фильтры» (это фильтр, а не пустой журнал).");
      return;
    }
    items.forEach((item) => {
      const tr = el("tr");
      if (item.decision_id === state.selectedScenarioId) tr.classList.add("row-selected");

      const c0 = el("td");
      c0.appendChild(el("strong", null, item.ticker + " "));
      const actCls = item.action_code === "BUY" ? "badge-accent" : item.action_code === "SELL" ? "badge-warn" : "badge-neutral";
      c0.appendChild(makeBadge(item.action_short_ru || item.action_code, actCls));
      c0.appendChild(el("div", "muted", item.author_kind === "KIMI_ANALYST" ? "Kimi" : "правило (без ИИ)"));
      tr.appendChild(c0);

      const c1 = el("td");
      c1.appendChild(el("div", null, "лим: " + fmtPriceClean(item.entry_limit_price)));
      c1.appendChild(el("div", "muted", "стоп: " + fmtPriceClean(item.invalidation_price) + " · цель: " + fmtPriceClean(item.target_price)));
      tr.appendChild(c1);

      const c2 = el("td");
      const tt = String(item.thesis_ru || "");
      const tdText = tt.length > 140 ? tt.slice(0, 140) + "…" : tt;
      const tDiv = el("div", "rationale-cell", tdText);
      tDiv.title = tt + " · теги: " + (item.tags || []).join(", ");
      c2.appendChild(tDiv);
      tr.appendChild(c2);

      const c3 = el("td");
      c3.appendChild(el("div", pnlTextClass(item.net_bps || item.mark_to_market_net_bps), item.counts_in_win_rate ? fmtR(item.r_multiple) : shortScenarioStatusRu(item.status)));
      tr.appendChild(c3);

      const c4 = el("td");
      c4.appendChild(el("div", null, fmtTimeShortMsk(item.recorded_at_utc)));
      c4.appendChild(el("div", "muted", String(item.bars_observed_in_window) + "/" + String(item.horizon_bars) + " баров"));
      tr.appendChild(c4);

      const c5 = el("td");
      const btn = el("button", "btn btn-small", "Открыть");
      btn.type = "button";
      btn.addEventListener("click", function () {
        selectScenarioDecision(item.decision_id);
      });
      c5.appendChild(btn);
      tr.appendChild(c5);
      tbody.appendChild(tr);
    });
  }

  function renderScenarios(opts) {
    const isAuto = Boolean(opts && opts.fromAuto);
    const preserveDetail = Boolean(opts && opts.preserveDetail);
    const preserveScroll = Boolean(opts && opts.preserveScroll);
    const cardsHost = $("scenario-cards-list");
    const savedCardsScroll = preserveScroll ? cardsHost.scrollTop : 0;

    const data = state.scenariosData;
    if (!data || !data.scorecard) {
      const cards = $("scenarios-scorecards");
      clearNode(cards);
      cards.appendChild(el("div", "empty-state cards-empty", "Журнал решений недоступен — показатели скрыты (см. предупреждение выше)."));
      clearNode($("scenarios-author-cards"));
      $("scenarios-author-cards").appendChild(el("p", "empty-state", "Нет подтверждённых данных."));
      clearNode($("scenarios-basis-breakdown"));
      $("scenarios-basis-breakdown").appendChild(el("p", "empty-state", "Нет подтверждённых данных."));
      clearNode($("tag-outcomes-chart"));
      $("tag-outcomes-chart").appendChild(el("p", "empty-state", "Нет подтверждённых данных."));
      clearNode(cardsHost);
      cardsHost.appendChild(el("p", "empty-state", "Данные журнала недоступны — список не заполнен старыми значениями."));
      singleRowMessage($("scenarios-tbody"), 6, "Данные журнала недоступны — таблица не заполнена старыми значениями.");
      clearNode($("scenario-detail"));
      $("scenario-detail").appendChild(el("p", "empty-state", "Данные карточки скрыты до успешной загрузки журнала."));
      clearNode($("scenario-tag-chips"));
      clearNode($("scenarios-rules-list"));
      state.weeklyMarkdown = "";
      clearNode($("limit-economics-box"));
      $("limit-economics-box").appendChild(el("p", "empty-state", "Нет подтверждённых данных — показатели экономики лимитов скрыты."));
      $("weekly-report-md").textContent = "Текст недельного отчёта скрыт: журнал решений не загружен.";
      renderTodayHero();
      return;
    }

    $("scenario-filter-author").value = state.scenarioFilterAuthor;
    $("scenario-filter-status").value = state.scenarioFilterStatus;
    $("scenario-filter-ticker").value = state.scenarioFilterTicker;

    const allItems = Array.isArray(data.decisions) ? data.decisions : [];
    $("btn-scenarios-view-mode").textContent = state.scenarioViewMode === "table" ? "Карточный вид" : "Табличный вид";
    const tickerSet = [];
    allItems.forEach((d) => {
      if (d.ticker && tickerSet.indexOf(d.ticker) < 0) tickerSet.push(d.ticker);
    });
    tickerSet.sort();
    const tKey = tickerSet.join(",");
    const selTickerNode = $("scenario-filter-ticker");
    if (selTickerNode.getAttribute("data-tickers-key") !== tKey) {
      clearNode(selTickerNode);
      const optAll = el("option", null, "Все тикеры");
      optAll.setAttribute("value", "");
      selTickerNode.appendChild(optAll);
      tickerSet.forEach((t) => {
        const o = el("option", null, t);
        o.setAttribute("value", t);
        selTickerNode.appendChild(o);
      });
      selTickerNode.setAttribute("data-tickers-key", tKey);
    }
    selTickerNode.value = state.scenarioFilterTicker;
    if (selTickerNode.value !== state.scenarioFilterTicker) {
      state.scenarioFilterTicker = "";
      selTickerNode.value = "";
    }

    const sc = data.scorecard;
    const ba = sc.by_action || {};
    const byA = sc.by_author || {};
    const kA = byA.KIMI_ANALYST || {};
    const rA = byA.DETERMINISTIC_RUBRIC || {};
    const cards = $("scenarios-scorecards");
    clearNode(cards);
    addMetricCard(
      cards,
      "Мои решения Kimi (журнал)",
      String(kA.decisions_total !== undefined ? kA.decisions_total : 0),
      "BUY: " + ((kA.by_action && kA.by_action.BUY) || 0) + " · SELL (прогноз): " + ((kA.by_action && kA.by_action.SELL) || 0) + " · WATCH: " + ((kA.by_action && kA.by_action.WATCH) || 0) + " · в списке ниже решений всего: " + String(data.scorecard_decisions_count || sc.decisions_total || 0),
      null,
      "card-pos"
    );
    addMetricCard(
      cards,
      "Win-rate завершённых (все подходы)",
      sc.win_rate_pct !== null && sc.win_rate_pct !== undefined ? fmtDecShort(sc.win_rate_pct, 2) + " %" : "—",
      sc.evaluated_trades_count ? "побед: " + sc.wins_count + " из " + sc.evaluated_trades_count : "нет завершённых сделок (не 0%)",
      null,
      sc.win_rate_pct !== null && sc.win_rate_pct !== undefined ? "card-pos" : "card-warn"
    );
    addMetricCard(
      cards,
      "Средний результат R",
      fmtR(sc.mean_r_multiple),
      "медиана R: " + fmtR(sc.median_r_multiple) + " · средний net: " + fmtSignedBps(sc.mean_net_bps),
      pnlTextClass(sc.mean_r_multiple || sc.mean_net_bps),
      null
    );
    addMetricCard(
      cards,
      "В работе (ожидание / позиция)",
      String(sc.pending_count || 0),
      "лимит не достигнут: " + (sc.entry_not_reached_count || 0) + " · мало баров: " + (sc.insufficient_bars_count || 0),
      null,
      null
    );
    addMetricCard(
      cards,
      "Воздержания WATCH",
      String(sc.watch_total_count || 0),
      "периодов завершено: " + (sc.watch_completed_count || 0) + " · цена падала: " + (sc.watch_completed_with_price_down_count || 0),
      null,
      null
    );
    addMetricCard(
      cards,
      "Эталонное правило (без ИИ)",
      String(rA.evaluated_trades_count || 0) + " сделок",
      "старых контрольных решений: " + String(rA.decisions_total || 0) + " (автозапись отключена) · win-rate: " + (rA.win_rate_pct !== null && rA.win_rate_pct !== undefined ? fmtDecShort(rA.win_rate_pct, 2) + " %" : "—") + " · средний R: " + fmtR(rA.mean_r_multiple),
      null,
      null
    );

    renderAuthorComparison($("scenarios-author-cards"), sc);
    renderTagOutcomesChart(sc);
    renderLimitEconomics(sc);
    state.weeklyMarkdown = data.weekly_report_markdown ? String(data.weekly_report_markdown) : "";
    $("weekly-report-md").textContent = state.weeklyMarkdown || "Сервер не вернул текст недельного отчёта.";

    const bdHost = $("scenarios-basis-breakdown");
    clearNode(bdHost);
    const tags = Array.isArray(sc.by_tag) ? sc.by_tag : [];
    if (tags.length === 0) {
      bdHost.appendChild(el("p", "empty-state", "Решений с тегами пока нет."));
    } else {
      const rowsNodes = tags.map((t) => {
        const cTag = el("div");
        cTag.appendChild(el("strong", null, String(t.tag)));
        if (t.small_sample) cTag.appendChild(el("div", "muted", "малая выборка n<30: выводы не делаем"));
        const btn = el("button", "btn btn-small", "→ к решениям");
        btn.type = "button";
        btn.addEventListener("click", function () {
          state.scenarioTagFilter = String(t.tag);
          switchTab("scenarios");
          renderScenarios({ preserveDetail: false });
          ensureBarsForSelected();
        });
        const wrap = el("div");
        wrap.appendChild(cTag);
        wrap.appendChild(btn);
        const wrBox = el("div");
        wrBox.appendChild(
          el("div", null, t.win_rate_pct !== null && t.win_rate_pct !== undefined ? fmtDecShort(t.win_rate_pct, 2) + " %" : "—")
        );
        wrBox.appendChild(
          el(
            "div",
            "muted",
            "стянутый: " +
              (t.win_rate_shrunk_pct !== null && t.win_rate_shrunk_pct !== undefined ? fmtDecShort(t.win_rate_shrunk_pct, 2) + " %" : "—")
          )
        );
        const watchTxt = t.watch_count === 0
          ? "—"
          : t.watch_completed_count > 0
          ? "падала в " + String(t.watch_completed_down_count) + " из " + String(t.watch_completed_count)
          : "наблюдается (" + String(t.watch_count) + ")";
        return [
          wrap,
          String(t.decisions_count),
          String(t.watch_count),
          watchTxt,
          String(t.evaluated_trades_count) + " (" + String(t.wins_count) + ")",
          wrBox,
          fmtSignedBps(t.mean_net_bps),
          fmtR(t.mean_r_multiple)
        ];
      });
      bdHost.appendChild(
        buildRichTable(
          ["Сценарий / тег и переход", "Всего решений", "WATCH", "Качество WATCH (падение цены)", "Сделок (побед)", "Win-rate (сырой / стянутый)", "Средний net, б.п.", "Средний R"],
          rowsNodes
        )
      );
    }

    renderTagChips(sc);

    const rulesHost = $("scenarios-rules-list");
    clearNode(rulesHost);
    (data.rules_ru || []).forEach((r) => rulesHost.appendChild(el("li", null, r)));

    const filtered = filteredScenarioItems(allItems);
    if (filtered.length > 0 && !filtered.some((d) => d.decision_id === state.selectedScenarioId)) {
      state.selectedScenarioId = filtered[0].decision_id;
    } else if (filtered.length === 0) {
      state.selectedScenarioId = null;
    }

    if (state.scenarioViewMode === "table") {
      cardsHost.classList.add("hidden");
      $("scenario-table-wrap").classList.remove("hidden");
      renderScenarioTable(filtered);
    } else {
      $("scenario-table-wrap").classList.add("hidden");
      cardsHost.classList.remove("hidden");
      if (filtered.length === 0) {
        clearNode(cardsHost);
        cardsHost.appendChild(
          el("p", "empty-state", allItems.length === 0 ? "В журнале пока нет решений — записи появятся после первой фиксации сценариев на сервере." : "По текущим фильтрам нет решений — нажмите «Сбросить фильтры» (это фильтр, а не пустой журнал).")
        );
      } else {
        renderScenarioCards(cardsHost, filtered);
      }
    }
    $("scenario-table-wrap").scrollTop = preserveScroll ? $("scenario-table-wrap").scrollTop : 0;

    const detailBox = $("scenario-detail");
    if (state.selectedScenarioId) {
      const sel = allItems.find((d) => d.decision_id === state.selectedScenarioId);
      if (sel) {
        const sig = scenarioDetailSignature(sel);
        if (!preserveDetail || sig !== state.lastScenarioDetailSig || !detailBox.querySelector("#scenario-chart-host")) {
          renderScenarioDetail(sel);
        }
        loadScenarioChartBars(sel, false);
      }
    } else {
      clearNode(detailBox);
      detailBox.appendChild(el("p", "empty-state", filtered.length === 0 && allItems.length > 0 ? "Ни одно решение не проходит выбранные фильтры. Нажмите «Сбросить фильтры», чтобы вернуться к списку." : "Решение не выбрано."));
      state.lastScenarioDetailSig = null;
    }

    renderTodayHero();
  }

  function appendStringList(parent, title, items, emptyText) {
    parent.appendChild(el("div", "subsection-title", title));
    if (!items || items.length === 0) {
      parent.appendChild(el("p", "muted", emptyText || "—"));
      return;
    }
    const ul = el("ul", "reason-list");
    items.forEach((x) => ul.appendChild(el("li", null, x)));
    parent.appendChild(ul);
  }

  function renderScenarioDetail(item) {
    const box = $("scenario-detail");
    clearNode(box);
    state.lastScenarioDetailSig = scenarioDetailSignature(item);

    const head = el("div", "chart-meta-line");
    const headLeft = el("div");
    headLeft.appendChild(el("strong", null, item.ticker + " " + (item.class_code || "") + " · " + (item.action_short_ru || item.action_code)));
    headLeft.appendChild(el("div", "muted", "записано " + fmtIsoMsk(item.recorded_at_utc) + " · " + (item.author_kind === "KIMI_ANALYST" ? "моё решение (Kimi)" : "эталонное правило (без ИИ)")));
    head.appendChild(headLeft);
    const stCls = item.counts_in_win_rate ? (item.is_win ? "badge-ok" : "badge-danger") : "badge-neutral";
    head.appendChild(makeBadge(shortScenarioStatusRu(item.status), stCls));
    box.appendChild(head);

    const navRow = el("div", "link-list");
    const btnSig = el("button", "btn btn-small", "Сигналы по этому тикеру →");
    btnSig.type = "button";
    btnSig.addEventListener("click", function () {
      $("sig-ticker").value = item.ticker;
      state.signalsOffset = 0;
      switchTab("signals");
      loadSignals().then((ok) => {
        if (!ok) return;
        const found = state.signalsItems.find((s) => s.instrument_uid === item.instrument_uid) || state.signalsItems[0];
        if (found) selectSignal(found, false);
      });
    });
    navRow.appendChild(btnSig);
    const btnStat = el("button", "btn btn-small", "Статистика и отчёт дня →");
    btnStat.type = "button";
    btnStat.addEventListener("click", function () {
      switchTab("outcomes");
    });
    navRow.appendChild(btnStat);
    box.appendChild(navRow);

    const pills = el("div", "level-pills");
    const mkPill = (cls, label, val, exact) => {
      const p = el("span", "level-pill " + cls, label + ": " + (val !== null && val !== undefined ? fmtPriceClean(val) + " ₽" : "—"));
      if (exact !== null && exact !== undefined) p.title = "Точная строка Decimal: " + String(exact);
      pills.appendChild(p);
    };
    mkPill("lp-ref", "Опора", item.ref_price, item.ref_price);
    if (item.action_code !== "WATCH") {
      mkPill("lp-entry", "Лимит входа", item.entry_limit_price, item.entry_limit_price);
      mkPill("lp-stop", "Стоп (риск-выход)", item.invalidation_price, item.invalidation_price);
      mkPill("lp-target", "Цель", item.target_price, item.target_price);
    }
    box.appendChild(pills);

    const legend = el("div", "legend");
    if (item.action_code !== "WATCH") {
      legend.appendChild(el("span", "sc-leg-target", "Зона цели"));
      legend.appendChild(el("span", "sc-leg-stop", "Зона риска (стоп)"));
    }
    legend.appendChild(el("span", "sc-leg-dec", "Фиолетовая линия — момент записи решения"));
    legend.appendChild(el("span", "sc-sma20-txt", "Оранжевая — SMA20"));
    legend.appendChild(el("span", "sc-sma50-txt", "Бирюзовая — SMA50"));
    legend.appendChild(el("span", "sc-sr-txt", "Серый пунктир — поддержка/сопротивление (20 баров до решения)"));
    legend.appendChild(el("span", "sc-ref-txt", "серый пунктир — опора"));
    if (item.action_code !== "WATCH") {
      legend.appendChild(el("span", "sc-lim-txt", "синий — лимит"));
      legend.appendChild(el("span", "sc-stp-txt", "красный — стоп"));
      legend.appendChild(el("span", "sc-tgt-txt", "зелёный — цель"));
    }
    box.appendChild(legend);

    const chartHost = el("div", "chart-wrap");
    chartHost.id = "scenario-chart-host";
    box.appendChild(chartHost);
    const chartNote = el("div", "chart-note");
    chartNote.id = "scenario-chart-note";
    box.appendChild(chartNote);
    renderScenarioChartInto(item);
    loadScenarioChartBars(item, false);

    const rCards = el("div", "cards-grid");
    if (item.counts_in_win_rate) {
      addMetricCard(rCards, "Итог в R (после издержек)", fmtR(item.r_multiple), "1R = риск |вход − стоп| на 1 акцию · победа = net > 0", pnlTextClass(item.r_multiple || item.net_bps), item.is_win ? "card-pos" : "card-neg");
      addMetricCard(rCards, "Нетто в б.п.", fmtSignedBps(item.net_bps), "брутто: " + fmtSignedBps(item.gross_bps) + " · вычтено издержек: " + fmtBps(item.round_trip_cost_bps), pnlTextClass(item.net_bps), null);
    } else {
      addMetricCard(
        rCards,
        item.action_code === "WATCH" ? "Решение WATCH (без сделки)" : (item.entry_reached ? "Сделка сценария не закрыта" : "Вход по лимиту ещё не состоялся"),
        item.action_code === "WATCH" ? "—" : (item.entry_reached ? fmtR(item.mark_to_market_r) : "—"),
        item.action_code === "WATCH"
          ? "в win-rate торговых сделок не учитывается · ниже фактический ход цены от опоры"
          : (item.entry_reached
            ? "это промежуточная переоценка (" + fmtSignedBps(item.mark_to_market_net_bps) + "), в win-rate НЕ входит"
            : "позиции нет и переоценки нет — ждём касания лимита (или снятия); в win-rate НЕ учитывается"),
        null,
        "card-warn"
      );
      addMetricCard(
        rCards,
        item.action_code === "WATCH" ? "Цена от опоры" : "Статус входа",
        item.action_code === "WATCH" ? (item.price_move_from_ref_bps !== null && item.price_move_from_ref_bps !== undefined ? fmtSignedBps(item.price_move_from_ref_bps) : "—") : (item.entry_reached ? "лимит достигнут" : "лимит не коснулись"),
        "набрано " + String(item.bars_observed_in_window) + " из " + String(item.horizon_bars) + " торговых баров окна",
        item.action_code === "WATCH" ? pnlTextClass(item.price_move_from_ref_bps) : null,
        null
      );
    }
    const inP = item.entry_fill_price !== null && item.entry_fill_price !== undefined ? fmtPriceClean(item.entry_fill_price) : "—";
    const outP = item.exit_price !== null && item.exit_price !== undefined ? fmtPriceClean(item.exit_price) : (item.mark_price !== null && item.mark_price !== undefined ? fmtPriceClean(item.mark_price) + " (марка)" : "—");
    addMetricCard(rCards, "Цена входа → выход (модель)", inP + " → " + outP, "лимит исполнения: BUY min(лимит, open), SELL max(лимит, open)", null, null);
    addMetricCard(rCards, "MFE / MAE по барам", fmtBps(item.mfe_bps) + " / " + fmtBps(item.mae_bps), "по high/low баров после бара входа (не по тикам)", null, null);
    box.appendChild(rCards);

    if (item.ta_overview) {
      const ta = item.ta_overview;
      const taBox = el("div", "sub-panel");
      taBox.appendChild(el("div", "subsection-title", "Показатели и выводы теханализа на момент записи (что стоит за решением)"));
      const taCards = el("div", "cards-grid");
      const rrVal = item.planned_rr !== null && item.planned_rr !== undefined ? item.planned_rr : ta.planned_rr_calc;
      const saVal = item.stop_atr_mult !== null && item.stop_atr_mult !== undefined ? item.stop_atr_mult : ta.stop_atr_mult_calc;
      addMetricCard(taCards, item.action_code === "WATCH" ? "Плановый R:R" : "Плановый R:R (по уровням)", rrVal !== null && rrVal !== undefined ? fmtDecShort(rrVal, 2) : "—", item.planned_rr ? "сохранено в записи" : "рассчитано по зафиксированным уровням", null, null);
      addMetricCard(taCards, "Стоп в дневных ATR", saVal !== null && saVal !== undefined ? fmtDecShort(saVal, 2) + "× ATR" : "—", item.stop_atr_mult ? "сохранено в записи" : (saVal !== null && saVal !== undefined ? "расчёт из стопа и ATR14 записи" : "для WATCH стоп не ставится"), null, null);
      addMetricCard(taCards, "Отступ лимита от опоры", ta.entry_offset_pct_calc !== null && ta.entry_offset_pct_calc !== undefined ? fmtDecShort(ta.entry_offset_pct_calc, 2) + " %" : "—", item.action_code === "BUY" ? "насколько ниже цены последнего закрытия" : item.action_code === "SELL" ? "насколько выше цены закрытия ждём отскок" : "опорная цена решения", null, null);
      taBox.appendChild(taCards);
      appendStringList(taBox, "Готовые выводы по показателям теханализа", ta.bullets_ru || [], "Данных ТА нет.");
      if (ta.note_ru) taBox.appendChild(el("p", "muted", ta.note_ru));
      box.appendChild(taBox);
    }

    box.appendChild(el("p", "scope-note", item.outcome_note_ru || ""));

    const planSub = el("div", "sub-panel");
    planSub.appendChild(el("div", "subsection-title", "План лимитки, правила оценки, дисциплина и справочный размер"));
    if (item.rules_version_ru) planSub.appendChild(el("p", "scope-note", item.rules_version_ru));
    const pkv = el("div", "kv-grid");
    [
      kvItem("Версия правил оценки", "v" + String(item.rules_version || item.schema_version || 1) + " (зафиксирована при записи)"),
      kvItem("Тип сетапа (setup_kind)", setupKindRu(item.setup_kind)),
      kvItem("TTL лимитки", item.limit_ttl_bars !== null && item.limit_ttl_bars !== undefined ? String(item.limit_ttl_bars) + " торговых бара (затем снятие)" : "не задавался — правила v1 без TTL"),
      kvItem("Буфер пробоя (очередь)", item.queue_buffer_bps !== null && item.queue_buffer_bps !== undefined ? fmtBps(item.queue_buffer_bps) : "не задавался — правила v1 (касание Low ≤ Limit)"),
      kvItem("Отмена до входа (цена)", item.cancel_before_entry_price !== null && item.cancel_before_entry_price !== undefined ? fmtPriceClean(item.cancel_before_entry_price) + " ₽" : "—"),
      kvItem("Плановый R:R", item.planned_rr !== null && item.planned_rr !== undefined ? fmtDecShort(item.planned_rr, 2) : "—"),
      kvItem("Стоп в единицах ATR", item.stop_atr_mult !== null && item.stop_atr_mult !== undefined ? fmtDecShort(item.stop_atr_mult, 2) + " × ATR14" : "—"),
      kvItem("Режим рынка при записи", item.regime_bucket || "—")
    ].forEach((n) => pkv.appendChild(n));
    planSub.appendChild(pkv);
    if (item.invalidation_rule_ru) {
      planSub.appendChild(el("p", "scope-note", "Условие инвалидации / отмены: " + item.invalidation_rule_ru));
    }

    if (item.process_violation) {
      const pvHead = el("div");
      pvHead.appendChild(makeBadge("Нарушение дисциплины плана (process_violation)", "badge-danger"));
      planSub.appendChild(pvHead);
      const pvList = Array.isArray(item.process_violation_ru) && item.process_violation_ru.length > 0
        ? item.process_violation_ru
        : (item.process_violation_codes || []).map((c) => violationCodeRu(c));
      appendStringList(planSub, "Что нарушено в плане", pvList, "Код нарушения не расшифрован.");
    }

    const sizing = item.reference_position_sizing || {};
    if (sizing.reference_lots !== null && sizing.reference_lots !== undefined) {
      const szBox = el("p", "scope-note");
      szBox.textContent =
        "Справочный размер от стопа (не ордер): " + String(sizing.reference_lots) + " лот(ов) по " +
        fmtDecShort(sizing.lot_size, 0) + " шт. = " + fmtRub(sizing.position_notional_rub) + " (" +
        fmtDecShort(sizing.position_share_of_ref_cap_pct, 2) + "% эталонных 1 000 000 ₽) · риск на 1 лот с издержками " +
        fmtRub(sizing.risk_per_lot_incl_cost_rub) + " при риск-бюджете " + fmtRub(sizing.risk_budget_rub) + ".";
      planSub.appendChild(szBox);
    } else if (sizing.reason_ru) {
      planSub.appendChild(el("p", "muted", "Размер позиции: " + String(sizing.reason_ru)));
    }
    if (sizing.sizing_warning) planSub.appendChild(el("p", "scope-note", String(sizing.sizing_warning)));
    if (Array.isArray(item.risk_flags_ru) && item.risk_flags_ru.length > 0) {
      appendStringList(planSub, "Предупреждение: коррелированный риск с другими идеями", item.risk_flags_ru, "");
    }
    box.appendChild(planSub);

    if (item.context_layers && item.context_layers.layers) {
      const cl = item.context_layers;
      const layersObj = cl.layers;
      const wEff = cl.weights_effective || {};
      const lSub = el("div", "sub-panel");
      const lHead = el("div", "subsection-title", "Экспертные слои и их веса сейчас (без двойного счёта)");
      lSub.appendChild(lHead);
      const ensLine = el("p");
      ensLine.appendChild(el("strong", null, "Балл согласия правил: " + (cl.ensemble_score !== null && cl.ensemble_score !== undefined ? fmtSignedDecShort(cl.ensemble_score, 4) : "—") + " · "));
      ensLine.appendChild(el("span", null, cl.rule_posture_ru || ""));
      ensLine.appendChild(document.createTextNode(" "));
      ensLine.appendChild(makeBadge("p_up = не калибруется", "badge-neutral"));
      lSub.appendChild(ensLine);

      const layerKeys = ["trend_structure", "momentum_cluster", "volume_flow", "market_regime_and_rs", "news_noise_and_calendar"];
      const lRows = layerKeys
        .filter((lk) => layersObj[lk])
        .map((lk) => {
          const l = layersObj[lk];
          const basis = l.disabled_reason || (Array.isArray(l.raw_evidence) && l.raw_evidence.length > 0 ? String(l.raw_evidence[0]) : "—");
          return [
            l.name_ru || lk,
            l.score !== null && l.score !== undefined ? fmtSignedDecShort(l.score, 4) : "отключён",
            l.data_quality !== null && l.data_quality !== undefined ? ratioToPctString(l.data_quality) + " %" : "—",
            wEff[lk] !== null && wEff[lk] !== undefined ? ratioToPctString(wEff[lk]) + " %" : "—",
            basis
          ];
        });
      lSub.appendChild(buildRichTable(["Слой", "Балл слоя", "Качество данных", "Эффективный вес", "Причина / первый факт"], lRows));

      const factsDet = el("details");
      factsDet.appendChild(el("summary", null, "Все факты-основания каждого слоя (числа из БД на момент записи)"));
      layerKeys
        .filter((lk) => layersObj[lk])
        .forEach((lk) => {
          const l = layersObj[lk];
          appendStringList(factsDet, l.name_ru || lk, l.raw_evidence || [], "Фактов нет.");
        });
      lSub.appendChild(factsDet);
      if (cl.probability_note_ru) lSub.appendChild(el("p", "scope-note", cl.probability_note_ru));
      if (cl.double_count_note_ru) lSub.appendChild(el("p", "scope-note", cl.double_count_note_ru));
      box.appendChild(lSub);
    }

    const cols = el("div", "reasons-3col");
    const bFor = el("div", "reason-box reason-box-for");
    appendStringList(bFor, "За сценарий", item.for_reasons, "Аргументы «за» не записаны.");
    const bAg = el("div", "reason-box reason-box-against");
    appendStringList(bAg, "Против и риски", item.against_reasons, "Аргументы «против» не записаны.");
    const bNo = el("div", "reason-box reason-box-noise");
    appendStringList(bNo, "Шум и новости", item.noise_notes, "Отдельных заметок о шуме нет.");
    cols.appendChild(bFor);
    cols.appendChild(bAg);
    cols.appendChild(bNo);
    box.appendChild(cols);

    const bc = el("div", "basis-card");
    bc.appendChild(el("div", "subsection-title", "Полное обоснование, зафиксированное в момент записи"));
    bc.appendChild(el("p", null, item.thesis_ru || "—"));
    const tgWrap = el("div", "scenario-tags");
    (item.tags || []).forEach((tg) => {
      const chip = el("button", "tag-chip", String(tg));
      chip.type = "button";
      chip.title = "Перейти к списку решений с этим тегом";
      chip.addEventListener("click", function () {
        state.scenarioTagFilter = String(tg);
        renderScenarios({ preserveDetail: false });
        ensureBarsForSelected();
      });
      tgWrap.appendChild(chip);
    });
    bc.appendChild(tgWrap);
    box.appendChild(bc);

    const det = el("details", "sub-panel");
    det.appendChild(el("summary", null, "Технические детали решения и точные значения Decimal / UTC / ID"));
    const kv = el("div", "kv-grid");
    [
      kvItem("decision_id", item.decision_id),
      kvItem("instrument_uid", item.instrument_uid),
      kvItem("recorded_at_utc (UTC)", item.recorded_at_utc),
      kvItem("client_request_id", item.client_request_id || "—"),
      kvItem("ref_price (точно)", String(item.ref_price)),
      kvItem("entry_limit_price (точно)", String(item.entry_limit_price)),
      kvItem("invalidation_price (точно)", item.invalidation_price !== null ? String(item.invalidation_price) : "—"),
      kvItem("target_price (точно)", item.target_price !== null && item.target_price !== undefined ? String(item.target_price) : "—"),
      kvItem("entry_fill_price (точно)", item.entry_fill_price !== null && item.entry_fill_price !== undefined ? String(item.entry_fill_price) : "—"),
      kvItem("exit_price (точно)", item.exit_price !== null && item.exit_price !== undefined ? String(item.exit_price) : "—"),
      kvItem("net_bps / gross_bps (точно)", String(item.net_bps) + " / " + String(item.gross_bps)),
      kvItem("r_multiple / mark_to_market_r", String(item.r_multiple) + " / " + String(item.mark_to_market_r)),
      kvItem("Правило стопа", item.stop_rule_ru || "—"),
      kvItem("Правило цели", item.target_rule_ru || "—"),
      kvItem("Код статуса / exit_reason", String(item.status) + " / " + String(item.exit_reason || "—")),
      kvItem("Обе точки одним баром", item.both_touched_same_bar ? "да (засчитан стоп)" : "нет")
    ].forEach((n) => kv.appendChild(n));
    det.appendChild(kv);

    if (item.metrics) {
      det.appendChild(el("div", "subsection-title", "Метрики рынка и шума на момент записи (исходные строки из БД)"));
      const mkv = el("div", "kv-grid");
      Object.keys(item.metrics).sort().forEach((k) => {
        const v = item.metrics[k];
        mkv.appendChild(kvItem(k, v !== null && v !== undefined ? String(v) : "н/д"));
      });
      det.appendChild(mkv);
    }
    box.appendChild(det);
  }

  function resetScenarioFilters() {
    state.scenarioFilterAuthor = "";
    state.scenarioFilterStatus = "";
    state.scenarioFilterTicker = "";
    state.scenarioTagFilter = "";
    renderScenarios({ preserveDetail: false });
    ensureBarsForSelected();
  }

  async function loadStrategyTrio() {
    if (!state.token) return false;
    const host = $("trio-sandbox-content");
    try {
      const data = await apiGet("/internal/v1/analytics/strategy-trio", {});
      setAlert($("trio-sandbox-error"), null);
      renderStrategyTrio(data);
      return true;
    } catch (err) {
      setAlert($("trio-sandbox-error"), describeApiError(err), errorKind(err));
      if (host) {
        clearNode(host);
        host.appendChild(el("p", "empty-state", "Не удалось загрузить аналитику трёх стратегий (сервер вернул ошибку)."));
      }
      return false;
    }
  }

  function renderStrategyTrio(data) {
    const host = $("trio-sandbox-content");
    if (!host) return;
    clearNode(host);
    if (!data || !data.configured || !data.report) {
      host.appendChild(el("p", "empty-state", (data && data.note_ru) || "Маппинг счетов трёх стратегий ещё не создан."));
      return;
    }
    const rep = data.report;
    const comb = rep.combined || {};
    const uni = rep.universe || {};
    const topCards = el("div", "cards-grid");
    function mkMetric(label, value, sub, cls) {
      const mc = el("div", "metric-card" + (cls ? " " + cls : ""));
      mc.appendChild(el("div", "metric-label", label));
      mc.appendChild(el("div", "metric-value", value));
      if (sub) mc.appendChild(el("div", "metric-sub", sub));
      return mc;
    }
    const excl = Array.isArray(uni.excluded_tickers) && uni.excluded_tickers.length ? uni.excluded_tickers.join(", ") : "нет";
    topCards.appendChild(mkMetric("Эквити суммарно (3 счёта)", fmtRub(comb.equity_rub), "только песочница Т-Инвест", ""));
    topCards.appendChild(mkMetric("PnL за день (очищен от вводов)", fmtSignedRub(comb.day_pnl_rub), "на дату " + (rep.report_date || ""), pnlTextClass(comb.day_pnl_rub) === "pos-text" ? "card-pos" : pnlTextClass(comb.day_pnl_rub) === "neg-text" ? "card-neg" : ""));
    topCards.appendChild(mkMetric("Вселенная топ-100 у брокера", String(uni.tickers_included_count || 0) + " из " + (uni.tickers_requested || 100), "шорт доступен: " + (uni.short_allowed_count || 0) + " · исключены: " + excl, ""));
    host.appendChild(topCards);

    const wrap = el("div", "trio-cards");
    const strategies = Array.isArray(rep.strategies) ? rep.strategies : [];
    strategies.forEach(function (s) {
      const card = el("div", "sub-panel");
      card.appendChild(el("div", "subsection-title", s.label_ru || s.strategy_id));
      const cd = s.closed_day || {};
      const ct = s.closed_total || {};
      const sd = s.signals_day || {};
      const ld = s.l2_cards_day || {};
      const wr = ct.win_rate_pct !== null && ct.win_rate_pct !== undefined ? String(ct.win_rate_pct) + "%" : "н/д";
      const kv = el("div", "kv-grid");
      kv.appendChild(kvItem("Эквити / день", fmtRub(s.equity_rub) + " (" + fmtSignedRub(s.day_pnl_rub) + ")"));
      kv.appendChild(kvItem("PnL с начала учёта", fmtSignedRub(s.total_pnl_rub)));
      kv.appendChild(kvItem("Циклы день / всего", String(cd.closed_cycles || 0) + " / " + String(ct.closed_cycles || 0) + " (win-rate " + wr + ")"));
      kv.appendChild(kvItem("PnL закрытых: лонг / шорт", fmtSignedRub(ct.long_closed_net_pnl_rub) + " / " + fmtSignedRub(ct.short_closed_net_pnl_rub)));
      kv.appendChild(kvItem("Позиции открыты", String(s.open_positions_count || 0) + " (лонг " + String(s.open_long_count || 0) + ", шорт " + String(s.open_short_count || 0) + ") · ордеров в работе " + String(s.open_orders_count || 0)));
      kv.appendChild(kvItem("Сигналы L/S/выход", String(sd.LONG || 0) + "/" + String(sd.SHORT || 0) + "/" + String(sd.EXIT || 0) + " · риск +" + String(sd.risk_approved || 0) + " / −" + String(sd.risk_rejected || 0)));
      kv.appendChild(kvItem("Карточки L2 дня", "выдано " + String(ld.issued || 0) + " / нажато " + String(ld.used || 0) + " / истекло " + String(ld.expired || 0)));
      kv.appendChild(kvItem("Автостопы день / всего", String(s.auto_stops_day || 0) + " / " + String(s.auto_stops_total || 0)));
      card.appendChild(kv);
      const rules = Array.isArray(s.top_risk_reject_codes_day) ? s.top_risk_reject_codes_day : [];
      const rulesTxt = rules.slice(0, 3).map(function (r) { return String(r.code) + "×" + String(r.count); }).join(", ") || "нет";
      card.appendChild(el("p", "scope-note", "Топ отказов риска: " + rulesTxt + " · комиссии дня " + fmtRub(s.day_commissions_rub)));

      const tbl = el("table", "data-table");
      const thead = el("thead");
      const hr = el("tr");
      ["Тикер", "Сторона", "Лоты", "Марк", "Стоп", "План закрытия"].forEach(function (t) { hr.appendChild(el("th", null, t)); });
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tb = el("tbody");
      const op = Array.isArray(s.open_positions) ? s.open_positions : [];
      if (!op.length) {
        const tr0 = el("tr");
        const td0 = el("td", null, "Открытых позиций нет");
        td0.colSpan = 6;
        tr0.appendChild(td0);
        tb.appendChild(tr0);
      } else {
        op.forEach(function (p) {
          const tr = el("tr");
          tr.appendChild(el("td", null, p.ticker || ""));
          tr.appendChild(el("td", null, p.side_ru || ""));
          tr.appendChild(el("td", null, String(p.qty_lots)));
          tr.appendChild(el("td", null, p.mark_price ? fmtDecShort(p.mark_price, 4) : "н/д"));
          tr.appendChild(el("td", null, p.stop_price ? fmtDecShort(p.stop_price, 4) : "н/д"));
          const tdPlan = el("td");
          if (p.planned_exit_price) {
            tdPlan.title = p.planned_exit_rule_ru || "Ценовой триггер выхода стратегии";
            tdPlan.appendChild(el("div", null, fmtDecShort(p.planned_exit_price, 4)));
            if (p.planned_exit_basis_ru) tdPlan.appendChild(el("div", "muted", String(p.planned_exit_basis_ru)));
            const planMeta = [];
            if (p.planned_exit_distance_pct !== null && p.planned_exit_distance_pct !== undefined) planMeta.push(String(p.planned_exit_distance_pct) + "%");
            if (p.planned_pnl_at_level_rub) planMeta.push("к входу " + fmtSignedRub(p.planned_pnl_at_level_rub));
            if (planMeta.length) tdPlan.appendChild(el("div", "muted", planMeta.join(" · ")));
            if (p.close_signal_active) tdPlan.appendChild(el("div", "muted", "сигнал выхода активен"));
          } else {
            tdPlan.textContent = "н/д";
            tdPlan.title = p.planned_exit_rule_ru || "Уровень выхода временно недоступен";
          }
          tr.appendChild(tdPlan);
          tb.appendChild(tr);
        });
      }
      tbl.appendChild(tb);
      card.appendChild(tbl);
      const sidPlan = String(s.strategy_id || "");
      let planNote = "План закрытия — ценовой триггер выхода стратегии по закрытым 5m барам (обновляется каждые 5 мин). Закрытие по сигналу — после вашего клика на L2-карточке в Telegram (TTL 180 с). «Стоп» закрывает позицию автоматически и сразу, без кнопки.";
      if (sidPlan.indexOf("trend_pullback") >= 0) {
        planNote = "План закрытия — уровень SMA20: S1 закрывает LONG, если закрытие 5m бара ниже SMA20, и SHORT — если выше (уровень обновляется каждые 5 мин). Закрытие по сигналу — по кнопке L2 в Telegram (TTL 180 с). «Стоп» закрывает автоматически. Также выход по тайм-стопу 24 бара (~2 ч); фиксированного тейк-профита нет.";
      } else if (sidPlan.indexOf("donchian") >= 0) {
        planNote = "План закрытия — граница канала выхода 10 баров (min low 10 предыдущих баров для LONG / max high 10 для SHORT): закрытие 5m за этим уровнем даёт сигнал закрытия, уровень пересчитывается каждые 5 мин. Закрытие по сигналу — по кнопке L2 (TTL 180 с). «Стоп» закрывает автоматически. Также тайм-стоп 36 баров (~3 ч); фиксированного тейк-профита нет.";
      } else if (sidPlan.indexOf("reversion") >= 0) {
        planNote = "План закрытия — цель возврата к средней SMA20: S3 закрывает LONG при закрытии 5m >= SMA20 и SHORT при <= SMA20 (уровень обновляется каждые 5 мин). Закрытие по сигналу — по кнопке L2 (TTL 180 с). «Стоп» закрывает автоматически. Также выход при ADX>30 и тайм-стоп 16 баров (~80 мин); фиксированного тейк-профита нет.";
      }
      card.appendChild(el("p", "scope-note", planNote + " Под уровнем: процент от текущего марка до уровня и ожидаемый PnL к вашей средней цене открытых лотов (до комиссии и проскальзывания)."));
      card.appendChild(el("p", "scope-note", "Счёт песочницы: " + s.account_id));
      wrap.appendChild(card);
    });
    host.appendChild(wrap);
  }

  async function autoRefreshTick() {
    if (!state.autoRefreshEnabled || !state.token || state.autoRefreshInFlight) return;
    if (typeof document.visibilityState === "string" && document.visibilityState === "hidden") return;
    state.autoRefreshInFlight = true;
    try {
      await loadContext({ light: true });
      await loadSignals();
      if (accountIdValue()) {
        await loadTrades();
      }
      const curItems = (state.scenariosData && state.scenariosData.decisions) || [];
      const curSel = curItems.find((d) => d.decision_id === state.selectedScenarioId);
      if (curSel) {
        delete state.scenarioBarsCache[curSel.instrument_uid];
      }
      await loadScenarios({ fromAuto: true });
      await loadStrategyTrio();
      if (state.activeTab === "quant") {
        try { document.dispatchEvent(new window.CustomEvent("moex:quant-refresh")); } catch (e) { /* ignore */ }
      }
      $("last-auto-refresh").textContent = "Обновлено в " + fmtTimeShortMsk(new Date().toISOString()) + " МСК (авто 30 с)";
    } catch (e) {
      // Individual loaders render their own honest error states; timer keeps working.
    } finally {
      state.autoRefreshInFlight = false;
    }
  }

  function startAutoRefreshTimer() {
    window.setInterval(function () {
      autoRefreshTick();
    }, 30000);
  }

  async function loadDailyReport() {
    if (!state.token) return false;
    const accountId = dailyAccountIdValue();
    if (!accountId) {
      setAlert($("daily-report-error"), "Укажите account_id для дневного отчёта (или нажмите «Взять счёт выше»).", "info");
      return false;
    }
    const dateVal = $("daily-report-date").value || null;
    const tz = $("daily-report-tz").value || "Europe/Moscow";
    try {
      const data = await apiGet("/internal/v1/analytics/daily-report", {
        account_id: accountId,
        date: dateVal,
        timezone: tz,
      });
      state.dailyReport = data;
      state.dailyMarkdown = data.markdown || "";
      setAlert($("daily-report-error"), null);
      renderDailyReport(data);
      return true;
    } catch (err) {
      state.dailyReport = null;
      state.dailyMarkdown = "";
      setAlert($("daily-report-error"), describeApiError(err), errorKind(err));
      const cards = $("daily-report-kpis");
      clearNode(cards);
      cards.appendChild(el("div", "empty-state cards-empty", "Отчёт не сформирован: сервер вернул ошибку (устарые карточки предыдущего запроса скрыты)."));
      $("daily-report-md").textContent = "Markdown-отчёт недоступен — сервер не вернул подтверждённый отчёт.";
      return false;
    }
  }

  function renderDailyReport(data) {
    const rep = data.report || {};
    const navAndP = rep.nav_and_portfolio || {};
    const nav = navAndP.nav || {};
    const positions = navAndP.positions || {};
    const cash = rep.day_cash_flows_rub || {};
    const exe = rep.day_execution || {};
    const risk = rep.risk || {};
    const ksNow = rep.kill_switch_now || {};
    const tca = nav.tca || {};

    const cards = $("daily-report-kpis");
    clearNode(cards);
    addMetricCard(
      cards,
      "NAV на снимке отчёта",
      fmtRub(nav.nav_rub),
      "NAV полон: " + yesNoRu(nav.nav_complete) + " · unit NAV: " + (nav.series_unit_nav !== null && nav.series_unit_nav !== undefined ? fmtDecShort(nav.series_unit_nav, 6) : "н/д"),
      null,
      nav.nav_complete === false ? "card-warn" : null
    );
    addMetricCard(
      cards,
      "Позиции и закрытые циклы",
      String(positions.open_positions_count !== undefined ? positions.open_positions_count : "н/д") + " откр. / " + String(positions.closed_cycles_observed_count !== undefined ? positions.closed_cycles_observed_count : "н/д") + " закр.",
      "MCFTR за окно снимка (б.п.): " + (nav.benchmark_mcftr_return_bps !== null && nav.benchmark_mcftr_return_bps !== undefined ? fmtDecShort(nav.benchmark_mcftr_return_bps, 2) : "н/д"),
      null,
      null
    );
    addMetricCard(
      cards,
      "Изменение кассы за день",
      fmtSignedRub(cash.net_cash_change_all_entries_rub),
      "внешний ввод/вывод отдельно: " + fmtSignedRub(cash.external_net_flow_rub) + " · оборот: " + fmtRub(cash.turnover_principal_abs_rub),
      pnlTextClass(cash.net_cash_change_all_entries_rub),
      null
    );
    addMetricCard(
      cards,
      "Комиссии за день (cash_ledger)",
      fmtRub(cash.commission_paid_positive_rub),
      "биржевой сбор: " + fmtRub(cash.exchange_fee_paid_positive_rub) + " · fills за день: " + String(exe.fills_count || 0),
      null,
      null
    );
    addMetricCard(
      cards,
      "TCA отклонение от модели",
      tca.mean_abs_deviation_bps !== null && tca.mean_abs_deviation_bps !== undefined ? fmtDecShort(tca.mean_abs_deviation_bps, 2) + " б.п." : "— (нет исполнений / модели)",
      "в пределах порога: " + yesNoRu(tca.tca_within_threshold) + " · порог: " + fmtDecShort(tca.tca_max_mean_abs_deviation_bps, 2) + " б.п.",
      null,
      tca.tca_within_threshold === false ? "card-warn" : null
    );
    addMetricCard(
      cards,
      "Остановка торговли за сутки",
      String(risk.risk_halt_minutes !== null && risk.risk_halt_minutes !== undefined ? fmtDecShort(risk.risk_halt_minutes, 2) : "н/д") + " мин",
      "событий kill-switch в сутках: " + String(risk.kill_switch_events_in_day_count || 0) + " · нерешённых сверок сейчас: " + String(risk.reconcile_unresolved_now_for_account || 0),
      null,
      Number(risk.risk_halt_minutes || 0) > 0 ? "card-warn" : null
    );
    addMetricCard(
      cards,
      "Неавторизованные ордера",
      String(rep.unauthorized_orders_total !== undefined ? rep.unauthorized_orders_total : "н/д"),
      "должно быть 0 · kill-switch сейчас: " + (ksNow.mode || "н/д") + " · отчёт сформирован: " + fmtIsoMsk(rep.generated_at),
      null,
      rep.unauthorized_orders_total === 0 || rep.unauthorized_orders_total === "0" ? "card-pos" : "card-neg"
    );
    $("daily-report-md").textContent = state.dailyMarkdown || "Markdown пуст.";
  }

  function downloadTextFile(filename, text, mimeType) {
    const blob = new Blob([text], { type: mimeType });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "report.txt";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  async function copyDailyMarkdown() {
    const status = $("daily-copy-status");
    if (!state.dailyMarkdown) {
      status.textContent = "Нечего копировать — сначала сформируйте отчёт.";
      return;
    }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(state.dailyMarkdown);
        status.textContent = "Markdown скопирован в буфер обмена.";
        return;
      }
      status.textContent = "Буфер обмена браузером недоступен — выделите текст ниже и нажмите Ctrl+C.";
    } catch (e) {
      status.textContent = "Не удалось скопировать автоматически — выделите текст ниже и нажмите Ctrl+C.";
    }
  }

  function mskTodayIsoDate() {
    const ms = Date.now() + 3 * 3600 * 1000;
    return new Date(ms).toISOString().slice(0, 10);
  }

  async function refreshAll() {
    if (!state.token) {
      setAlert($("global-banner"), "Введите внутренний X-API-Key и нажмите «Подключиться» — без токена API вернёт 401 и никакие данные не запрашиваются.", "info");
      return;
    }
    setAlert($("global-banner"), null);
    await loadContext();
    await loadSignals();
    if (accountIdValue()) {
      await Promise.all([loadTrades(), loadPortfolio()]);
    } else {
      await loadTrades();
    }
    await loadScenarios();
    await loadStrategyTrio();
    if (!$("daily-account-id").value.trim() && accountIdValue()) {
      $("daily-account-id").value = accountIdValue();
    }
    if ($("daily-account-id").value.trim()) {
      await loadDailyReport();
    }
    if (state.selectedSignalId) {
      const current =
        state.signalsItems.find((s) => s.signal_id === state.selectedSignalId) ||
        state.selectedSignalItem;
      if (current) await selectSignal(current, false);
    } else if (state.signalsItems.length > 0) {
      await selectSignal(state.signalsItems[0], false);
    } else {
      renderChart();
    }
  }

  async function connect() {
    const raw = $("api-token").value.trim();
    if (!raw) {
      updateAuthStatus("Введите непустой токен X-API-Key.", true);
      setAlert($("global-banner"), "Поле токена пусто — подключение не выполнялось.", "info");
      return;
    }
    state.token = raw;
    state.signalsOffset = 0;
    state.tradesOffset = 0;
    sessionStorage.setItem(STORAGE_KEY, raw);
    updateAuthStatus("Токен задан (маскирован в поле ввода и сохранён только в sessionStorage текущей вкладки).", false);
    await refreshAll();
  }

  function disconnect() {
    sessionStorage.removeItem(STORAGE_KEY);
    sessionStorage.removeItem(ACCOUNT_STORAGE_KEY);
    state.token = "";
    $("api-token").value = "";
    $("account-id").value = "";
    state.tradesTotal = 0;
    state.tradesOffset = 0;
    state.tradesHasMore = false;
    $("trades-total-badge").textContent = "total: —";
    state.signalsItems = [];
    state.selectedSignalId = null;
    state.selectedSignalItem = null;
    state.selectedChain = null;
    state.barsData = null;
    state.linkedSignalIds = [];
    state.linkedSignalFilter = null;
    state.selectedTradeCycleId = null;
    updateAuthStatus("Токен очищен из поля ввода и sessionStorage. На странице нет кэшированных данных.", false);
    setAlert($("global-banner"), "Сессия просмотра очищена — для повторной загрузки введите X-API-Key.", "info");
    clearNode($("signals-tbody"));
    singleRowMessage($("signals-tbody"), 6, "Токен очищен — данные скрыты до следующего подключения.");
    clearNode($("trades-tbody"));
    singleRowMessage($("trades-tbody"), 8, "Токен очищен — данные скрыты до следующего подключения.");
    const cards = $("trades-summary-cards");
    clearNode(cards);
    cards.appendChild(el("div", "empty-state cards-empty", "Сводка скрыта после очистки токена."));
    clearNode($("signal-detail"));
    $("signal-detail").appendChild(el("p", "empty-state", "Токен очищен — карточка скрыта."));
    clearNode($("trade-detail"));
    $("trade-detail").appendChild(el("p", "empty-state", "Токен очищен — карточка скрыта."));
    clearNode($("portfolio-box"));
    $("portfolio-box").appendChild(el("p", "empty-state", "Токен очищен — сводка портфеля скрыта."));
    state.signalsBasis = null;
    state.tradesBasisSummary = null;
    state.scenariosData = null;
    state.selectedScenarioId = null;
    state.dailyReport = null;
    state.dailyMarkdown = "";
    state.weeklyMarkdown = "";
    state.contextData = null;
    state.scenarioFilterAuthor = "";
    state.scenarioFilterStatus = "";
    state.scenarioFilterTicker = "";
    state.scenarioTagFilter = "";
    state.scenarioViewMode = "cards";
    state.scenarioBarsCache = {};
    state.scenarioChartLoading = {};
    state.lastScenarioDetailSig = null;
    $("scenario-filter-author").value = "";
    $("scenario-filter-status").value = "";
    $("scenario-filter-ticker").value = "";
    switchTab("scenarios");
    clearNode($("scenario-cards-list"));
    $("scenario-cards-list").appendChild(el("p", "empty-state", "Токен очищен — список решений скрыт."));
    clearNode($("scenario-tag-chips"));
    clearNode($("tag-outcomes-chart"));
    $("tag-outcomes-chart").appendChild(el("p", "empty-state", "Токен очищен — график скрыт."));
    clearNode($("today-hero-cards"));
    $("today-hero-cards").appendChild(el("div", "empty-state cards-empty", "Токен очищен — сводка дня скрыта."));
    $("last-auto-refresh").textContent = "";
    $("btn-scenarios-view-mode").textContent = "Табличный вид";
    clearNode($("signals-basis-summary"));
    $("signals-basis-summary").appendChild(el("p", "empty-state", "Токен очищен — сводка оснований скрыта."));
    clearNode($("trades-basis-summary"));
    $("trades-basis-summary").appendChild(el("p", "empty-state", "Токен очищен — сводка оснований сделок скрыта."));
    clearNode($("scenarios-scorecards"));
    $("scenarios-scorecards").appendChild(el("div", "empty-state cards-empty", "Токен очищен — показатели журнала скрыты."));
    clearNode($("scenarios-author-cards"));
    $("scenarios-author-cards").appendChild(el("p", "empty-state", "Токен очищен — данные скрыты."));
    clearNode($("scenarios-basis-breakdown"));
    $("scenarios-basis-breakdown").appendChild(el("p", "empty-state", "Токен очищен — данные скрыты."));
    singleRowMessage($("scenarios-tbody"), 6, "Токен очищен — журнал решений скрыт до следующего подключения.");
    clearNode($("scenario-detail"));
    $("scenario-detail").appendChild(el("p", "empty-state", "Токен очищен — карточка решения скрыта."));
    clearNode($("scenarios-rules-list"));
    clearNode($("daily-report-kpis"));
    $("daily-report-kpis").appendChild(el("div", "empty-state cards-empty", "Токен очищен — показатели дневного отчёта скрыты."));
    $("daily-report-md").textContent = "Токен очищен — текст отчёта скрыт.";
    clearNode($("limit-economics-box"));
    $("limit-economics-box").appendChild(el("p", "empty-state", "Токен очищен — экономика лимитов скрыта."));
    $("weekly-report-md").textContent = "Токен очищен — текст недельного отчёта скрыт.";
    setAlert($("scenarios-error"), null);
    setAlert($("daily-report-error"), null);
    renderAccountOptions();
    renderMarketScanner();
    renderLinkedChip();
    renderChart();
  }

  function bindEvents() {
    $("btn-connect").addEventListener("click", connect);
    $("btn-disconnect").addEventListener("click", disconnect);
    $("btn-refresh-all").addEventListener("click", refreshAll);
    $("api-token").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        connect();
      }
    });
    $("account-id").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        onAccountChange();
      }
    });
    function onAccountChange() {
      state.tradesOffset = 0;
      state.selectedTradeCycleId = null;
      state.linkedSignalFilter = null;
      state.linkedSignalIds = [];
      if (accountIdValue()) sessionStorage.setItem(ACCOUNT_STORAGE_KEY, accountIdValue());
      else sessionStorage.removeItem(ACCOUNT_STORAGE_KEY);
      renderLinkedChip();
      clearNode($("trade-detail"));
      $("trade-detail").appendChild(
        el("p", "empty-state", "Счёт изменён — выберите логическую сделку заново после загрузки реестра.")
      );
      $("daily-account-id").value = accountIdValue();
      renderAccountOptions();
      state.tradesBasisSummary = null;
      renderTradesBasisSummary("Загрузка реестра для выбранного счёта…");
      loadTrades();
      loadPortfolio();
      if (state.token && accountIdValue()) loadDailyReport();
    }
    $("btn-apply-account").addEventListener("click", onAccountChange);
    $("account-select").addEventListener("change", function () {
      const val = $("account-select").value;
      if (!val) return;
      $("account-id").value = val;
      $("daily-account-id").value = val;
      onAccountChange();
    });
    $("scanner-filter-mode").addEventListener("change", function () {
      renderMarketScanner();
    });
    $("scanner-sort-mode").addEventListener("change", function () {
      state.scannerSortCol = null;
      renderMarketScanner();
    });
    $("scanner-ticker-select").addEventListener("change", function () {
      selectScannerTicker($("scanner-ticker-select").value || null, false);
    });
    $("btn-signals-refresh").addEventListener("click", function () {
      state.signalsOffset = 0;
      loadSignals();
    });
    $("btn-trades-refresh").addEventListener("click", function () {
      state.tradesOffset = 0;
      loadTrades();
    });
    $("btn-series-raw").addEventListener("click", function () {
      setSeriesKind("RAW");
    });
    $("btn-series-tr").addEventListener("click", function () {
      setSeriesKind("TOTAL_RETURN");
    });
    $("btn-bars-refresh").addEventListener("click", function () {
      loadBars();
    });
    $("bars-timeframe").addEventListener("change", function () {
      loadBars();
    });
    $("btn-sig-prev").addEventListener("click", function () {
      state.signalsOffset = Math.max(0, state.signalsOffset - SIGNALS_LIMIT);
      loadSignals();
    });
    $("btn-sig-next").addEventListener("click", function () {
      if (!state.signalsHasMore) return;
      state.signalsOffset += SIGNALS_LIMIT;
      loadSignals();
    });
    $("btn-trades-prev").addEventListener("click", function () {
      state.tradesOffset = Math.max(0, state.tradesOffset - TRADES_LIMIT);
      loadTrades();
    });
    $("btn-trades-next").addEventListener("click", function () {
      if (!state.tradesHasMore) return;
      state.tradesOffset += TRADES_LIMIT;
      loadTrades();
    });
    $("btn-clear-linked").addEventListener("click", function () {
      state.linkedSignalFilter = null;
      state.tradesOffset = 0;
      renderLinkedChip();
      loadTrades();
    });
    $("btn-trio-refresh").addEventListener("click", function () {
      loadStrategyTrio();
    });
    $("btn-scenarios-refresh").addEventListener("click", function () {
      if (!state.token) {
        setAlert($("scenarios-error"), "Введите X-API-Key и нажмите «Подключиться», чтобы запросить журнал решений.", "info");
        return;
      }
      state.scenarioBarsCache = {};
      loadScenarios().then(function () {
        ensureBarsForSelected();
      });
    });
    ["scenarios", "outcomes", "signals", "trades", "quant"].forEach(function (tabKey) {
      if ($("tab-btn-" + tabKey)) {
        $("tab-btn-" + tabKey).addEventListener("click", function () {
          switchTab(tabKey);
        });
      }
    });
    $("scenario-filter-author").addEventListener("change", function () {
      state.scenarioFilterAuthor = $("scenario-filter-author").value;
      renderScenarios({ preserveDetail: false });
      ensureBarsForSelected();
    });
    $("scenario-filter-status").addEventListener("change", function () {
      state.scenarioFilterStatus = $("scenario-filter-status").value;
      renderScenarios({ preserveDetail: false });
      ensureBarsForSelected();
    });
    $("scenario-filter-ticker").addEventListener("change", function () {
      state.scenarioFilterTicker = $("scenario-filter-ticker").value;
      renderScenarios({ preserveDetail: false });
      ensureBarsForSelected();
    });
    $("btn-scenario-clear-filters").addEventListener("click", resetScenarioFilters);
    $("btn-scenarios-view-mode").addEventListener("click", function () {
      state.scenarioViewMode = state.scenarioViewMode === "table" ? "cards" : "table";
      renderScenarios({ preserveDetail: false, preserveScroll: true });
    });
    $("chk-auto-refresh").addEventListener("change", function () {
      state.autoRefreshEnabled = $("chk-auto-refresh").checked;
    });
    $("btn-daily-use-account").addEventListener("click", function () {
      $("daily-account-id").value = accountIdValue();
      if (state.token && accountIdValue()) loadDailyReport();
    });
    $("btn-daily-report-load").addEventListener("click", function () {
      loadDailyReport();
    });
    $("daily-account-id").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        loadDailyReport();
      }
    });
    $("btn-daily-md-download").addEventListener("click", function () {
      if (!state.dailyReport) {
        setAlert($("daily-report-error"), "Сначала сформируйте отчёт — файл скачивания ещё не подготовлен.", "info");
        return;
      }
      downloadTextFile(
        state.dailyReport.markdown_filename || "daily_report.md",
        state.dailyMarkdown,
        "text/markdown;charset=utf-8"
      );
    });
    $("btn-daily-json-download").addEventListener("click", function () {
      if (!state.dailyReport) {
        setAlert($("daily-report-error"), "Сначала сформируйте отчёт — файл скачивания ещё не подготовлен.", "info");
        return;
      }
      downloadTextFile(
        state.dailyReport.json_filename || "daily_report.json",
        JSON.stringify(state.dailyReport.report, null, 2) + "\n",
        "application/json;charset=utf-8"
      );
    });
    $("btn-daily-copy-md").addEventListener("click", copyDailyMarkdown);
    $("btn-weekly-md-download").addEventListener("click", function () {
      if (!state.weeklyMarkdown) {
        setAlert($("scenarios-error"), "Текст недельного отчёта ещё не загружен — обновите журнал решений на вкладке «Мои сценарии».", "info");
        return;
      }
      downloadTextFile("scenario_weekly_report.md", state.weeklyMarkdown, "text/markdown;charset=utf-8");
    });
  }

  function consumeFragmentKey() {
    const rawHash = window.location.hash || "";
    if (rawHash.indexOf("#key=") !== 0) return null;
    let parsed = "";
    try {
      parsed = decodeURIComponent(rawHash.slice(5).split("&")[0]);
    } catch (e) {
      parsed = "";
    }
    try {
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
    } catch (e) {
      // History API unavailable: fragment is still never sent over HTTP.
    }
    return parsed || null;
  }

  document.addEventListener("DOMContentLoaded", function () {
    $("daily-report-date").value = mskTodayIsoDate();
    const savedAcc = sessionStorage.getItem(ACCOUNT_STORAGE_KEY);
    if (savedAcc) $("account-id").value = savedAcc;
    bindEvents();
    startAutoRefreshTimer();
    const fromFragment = consumeFragmentKey();
    if (fromFragment) {
      sessionStorage.setItem(STORAGE_KEY, fromFragment);
      state.token = fromFragment;
      $("api-token").value = fromFragment;
      updateAuthStatus("Токен принят из ссылки (#key=…) и сразу удалён из адресной строки; хранится только в sessionStorage этой вкладки.", false);
      refreshAll();
      return;
    }
    const saved = sessionStorage.getItem(STORAGE_KEY);
    if (saved) {
      const fromBootLink = sessionStorage.getItem("moex_agent_dash_key_from_link");
      if (fromBootLink) sessionStorage.removeItem("moex_agent_dash_key_from_link");
      state.token = saved;
      $("api-token").value = saved;
      updateAuthStatus(
        fromBootLink
          ? "Токен принят из ссылки (#key=…) и сразу удалён из адресной строки; хранится только в sessionStorage этой вкладки."
          : "Восстановлен токен из sessionStorage этой вкладки — выполняется проверка API.",
        false
      );
      refreshAll();
    } else {
      renderChart();
    }
  });
})();
