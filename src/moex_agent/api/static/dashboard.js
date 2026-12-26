"use strict";

(function () {
  const STORAGE_KEY = "moex_agent_dash_api_key";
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
    try {
      response = await fetch(url, {
        method: "GET",
        headers: headers,
        cache: "no-store",
        credentials: "omit",
      });
    } catch (networkErr) {
      throw {
        status: 0,
        code: "network_error",
        reasonCode: null,
        message: "Не удалось подключиться к локальному серверу API (проверьте, что сервис запущен).",
      };
    }

    let body = null;
    try {
      body = await response.json();
    } catch (parseErr) {
      body = null;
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

  async function loadContext() {
    try {
      const data = await apiGet("/internal/v1/analytics/context");
      renderContext(data);
      return true;
    } catch (err) {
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
      $("telemetry-note").textContent =
        data.health.note + " Недоступные потоковые поля: " + data.health.unavailable_telemetry.join(", ") + ".";
    }
  }

  async function loadSignals() {
    if (!state.token) return false;
    try {
      const data = await apiGet("/internal/v1/analytics/signals", currentFiltersForSignals());
      state.signalsItems = data.items || [];
      state.signalsTotal = data.total || 0;
      state.signalsHasMore = Boolean(data.has_more);
      setAlert($("signals-error"), null);
      renderSignalsTable(data.as_of);
      return true;
    } catch (err) {
      setAlert($("signals-error"), describeApiError(err), errorKind(err));
      singleRowMessage(
        $("signals-tbody"),
        6,
        "Список сигналов не обновлён из-за ошибки источника (см. предупреждение выше). Это НЕ «сигналов нет»."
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
      tdDir.appendChild(makeBadge(item.direction, dirClass));
      tdDir.appendChild(el("div", null, item.ticker + " · " + item.class_code));
      tdDir.appendChild(el("div", "muted", "источник: " + (item.source || "—")));
      tr.appendChild(tdDir);

      const tdTime = el("td");
      const genDiv = el("div", null, fmtIsoMsk(item.generated_at));
      genDiv.title = "UTC: " + item.generated_at;
      tdTime.appendChild(genDiv);
      const expDiv = el("div", "muted", "TTL до " + fmtIsoMsk(item.valid_until));
      expDiv.title = "UTC valid_until: " + item.valid_until;
      tdTime.appendChild(expDiv);
      tdTime.appendChild(
        makeBadge(item.is_active ? "активен по TTL" : "TTL истёк", item.is_active ? "badge-accent" : "badge-neutral")
      );
      tr.appendChild(tdTime);

      const tdPrice = el("td");
      tdPrice.appendChild(el("div", null, "ref: " + fmtDec(item.ref_price)));
      if (item.max_entry_price !== null && item.max_entry_price !== undefined) {
        tdPrice.appendChild(el("div", null, "cap: " + fmtDec(item.max_entry_price)));
      }
      if (item.min_entry_price !== null && item.min_entry_price !== undefined) {
        tdPrice.appendChild(el("div", null, "min: " + fmtDec(item.min_entry_price)));
      }
      if (item.invalidation_price !== null && item.invalidation_price !== undefined) {
        tdPrice.appendChild(el("div", "muted", "инв.: " + fmtDec(item.invalidation_price)));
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
      setAlert(
        $("global-banner"),
        "Открыта карточка связанного сигнала " + signalId + " в блоке 1. Фильтр блока 2 не изменялся; связанные маркеры подсвечены на графике.",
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
    const btnShowTrades = el("button", "btn btn-small", "Показать связанные сделки в блоке 2 →");
    btnShowTrades.type = "button";
    btnShowTrades.addEventListener("click", function () {
      state.linkedSignalFilter = s.signal_id;
      state.tradesOffset = 0;
      renderLinkedChip();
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
      const oDiv = el("div", null, "откр: " + fmtIsoMsk(t.opened_at));
      oDiv.title = "opened_at UTC: " + t.opened_at;
      tdTime.appendChild(oDiv);
      const cDiv = el("div", "muted", isClosed && t.closed_at ? "закр: " + fmtIsoMsk(t.closed_at) : "закр: —");
      cDiv.title = t.closed_at ? "closed_at UTC: " + t.closed_at : "позиция открыта";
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
    state.token = "";
    $("api-token").value = "";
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
      renderLinkedChip();
      clearNode($("trade-detail"));
      $("trade-detail").appendChild(
        el("p", "empty-state", "Счёт изменён — выберите логическую сделку заново после загрузки реестра.")
      );
      loadTrades();
      loadPortfolio();
    }
    $("btn-apply-account").addEventListener("click", onAccountChange);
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
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindEvents();
    const saved = sessionStorage.getItem(STORAGE_KEY);
    if (saved) {
      state.token = saved;
      $("api-token").value = saved;
      updateAuthStatus("Восстановлен токен из sessionStorage этой вкладки — выполняется проверка API.", false);
      refreshAll();
    } else {
      renderChart();
    }
  });
})();
