# Требования к будущему интерфейсу: визуальные сигналы и аналитика сделок

Статус: обязательное требование человека, поставлено 2026-12-25. **Страница реализована по адресу `/dashboard` внутри
FastAPI** вместе с серверным контуром данных (7 защищённых GET-маршрутов `/internal/v1/analytics/...`, FIFO-реестр
логических сделок, серверные сводки до пагинации, серия `RAW`/`TOTAL_RETURN` с индикаторами baseline, контекст
здоровья/свежести с персистентной телеметрией и портфельно-paper сводка с дневным unitized NAV, MCFTR, RUSFAR и TCA).
Базовые контракты — в ADR-0011, расчёт исходов и paper-сессии — в ADR-0012, налоги/дивиденды/unitized NAV/RUSFAR/MCFTR/TCA —
в ADR-0013, персистентная телеметрия и непрерывный рантайм — в ADR-0014, инструкция открытия и скрипты — в `README.md`.
Итоговый неизменённый штатный DoD на живом PostgreSQL 16.15 (`0001_phase0_schema`, свежий кластер через новый `initdb`, после
пакетов ADR-0013…0022, фиксов `init_env`/replay на общей БД/`measure_rto` compose, тарифа `0.0005` в `paper_acceptance.yaml` и живых проверок на VPS): **925 passed, 0 skipped, 0 failed** за **449.36 s**
(`exit code 0`, гейт `Signal` и OMS FSM 100% строк и веток, общее покрытие `percent_covered` **89.90%**, по строкам **93.02%**, по
веткам **79.14%** — подробности, unit-прогон без БД `770 passed, 1 skipped, 154 deselected` и примечание о планировщике/timing-тесте
демона и играх `cs2`/`dota2` в
`KNOWN_LIMITATIONS.md`). Страница
проверена прежними **16 браузерными сценариями в headless Chrome (CDP)** и **повторной браузерной приёмкой 2026-12-25
через встроенный браузер** на данных, созданных только CLI `scripts/run_paper_replay.py` (плюс рыночные PIT-ряды
MCFTR/RUSFAR, настоящая чистая сверка `PeriodicReconcileRunner` и настоящая публикация `publish_health_snapshot`):
подтверждены переходы индикатора здоровья нейтральный → зелёный OK → устаревший жёлтый, новые строки портфеля/TCA/MCFTR/RUSFAR,
MCFTR в карточке исхода, серверная связь с фильтром и её сброс, карточка цикла, `TOTAL_RETURN`, пустое L2-состояние,
1440px две колонки и 390px вертикально (подробный перечень в `KNOWN_LIMITATIONS.md` и разделе статуса ниже). Страница
является частью внутреннего контура MOEX-Agent, а не внешним публичным сервисом.

## Назначение

Одна страница должна отвечать на два связанных вопроса человека:

1. **Что система предлагает сейчас и почему** — блок «Визуальные сигналы».
2. **Что было реально исполнено и какой получился результат после издержек** — блок «Реестр с аналитикой сделок».

Страница только для чтения. На ней не должно быть кнопок выставления, отмены или подтверждения заявок.
L2-подтверждение остаётся в отдельном контролируемом контуре с whitelist `user_id` и `chat_id`, nonce и TTL.
Доступ к HTTP API — с проверкой `X-API-Key`; внешний доступ с хоста возможен только через VPN/защищённый канал.
Все ответы берутся из серверных SQL/API-представлений, а не пересчитываются в браузере из неполной выборки.

## Компоновка

На desktop — два визуально разделённых блока на одной странице: верхний/левый блок сигналов и нижний/правый
реестр сделок в зависимости от выбранного адаптивного layout. При клике на сигнал или строку логической сделки
второй блок подсвечивает связанные записи и показывает сквозную цепочку:

`signal_id → risk_decision → order_intent → order → fills → position_ledger/cash_ledger → signal_outcome`.

Пустые состояния, частичные данные, задержка котировок и недоступность источника показываются явно. Значение
«нет сигналов» не подменяется демонстрационными сделками. Demo/fixture-режим допускается только с постоянной
маркировкой `DEMO DATA` и отдельным запуском вне рабочего контура.

## Блок 1. Визуальные сигналы

### Состав

- Свечной график выбранного инструмента с переключателем «Сырые цены» / `TOTAL_RETURN`. Метки сделок и цены
  исполнения показываются на сыром ряде; индикаторы baseline — на `TOTAL_RETURN`, с видимой подписью ряда.
- Маркеры `LONG`, `FLAT` и, только после отдельного ADR, `SHORT`. Для каждого маркера: время сигнала, тикер и
  `class_code`, направление, `ref_price`, `max_entry_price`/`min_entry_price`, `invalidation_price`, TTL,
  источник и стратегия.
- На графике: линии ценового ограничения входа и машинной инвалидации на срок действия сигнала, отметки фактических
  fills, окно горизонта и индикаторы выбранной гипотезы, рассчитанные только по доступным на момент сигнала данным.
- Карточка выбранного сигнала: `invalidation_note`, `evidence_refs` с проверяемыми ссылками/идентификаторами,
  время получения данных `data_asof`, `generated_at`, `valid_until`, стадия в воронке, `risk_decision.rule_codes`,
  итоговый статус и причина неисполнения (`EXPIRED`, veto, отсутствие ликвидности, неисполнение лимита).
- Для закрытого горизонта: реализованный результат (если исполнен), MFE/MAE, доходность MCFTR за то же окно,
  доходность денежного рынка и отдельно `hypothetical_return_bps` для неисполненного сигнала. Контрфактический
  результат визуально не смешивается с реальным PnL.

### Фильтры и признаки состояния

- Период и масштаб графика, тикер, `class_code`, стратегия, источник (`QUANT_RULE`, `ML_MODEL`, `LLM_AGENT`),
  направление, статус воронки, флаг `was_executed`, рисковые `rule_codes`.
- Переключатель «только активные сигналы» считается сервером по `now < valid_until`, а не по приблизительному
  времени вкладки браузера.
- Индикаторы свежести: время последнего рыночного события, возраст котировки по монотонным часам на backend,
  `orderbook_consistent`, статус торгов, session profile, `venue_kind`, kill-switch и `READY/SAFE_WAIT`.
- При stale рынке, `orderbook_consistent=false` или неподтверждённой сверке активный сигнал сопровождается
  предупреждением о запрете/ограничении исполнения. Индикатор здоровья не должен выглядеть зелёным только из-за
  наличия строки в БД.

## Блок 2. Реестр с аналитикой сделок

### Единица учёта

Основная строка — **логическая закрытая позиция/сделка**, а не отдельный fill. Частичные fills открытия и закрытия
группируются по сквозному жизненному циклу позиции. Одновременно предусмотрен переключатель «Проводки fills» для
аудита отдельных исполнений. Открытые позиции показываются отдельным фильтром/статусом и не входят в счётчик закрытых
сделок paper-критерия.

### Поля таблицы

- Идентификатор сделки/жизненного цикла, `signal_id` (nullable для подтверждённого внешнего события, которое всё
  равно имеет инцидент), тикер, `class_code`, стратегия, источник, режим `paper`/`sandbox`/`live`.
- Время открытия и закрытия с отображением Europe/Moscow и исходными UTC в tooltip/детали, длительность удержания,
  количество лотов и штук, `lot_size` на дату.
- Вход `VWAP`, выход `VWAP`, цена сигнала/первого расчётного события, средневзвешенная комиссия и число fills
  (цены исполнения fills и их `price` доступны в `/trades/{cycle_id}`; ссылка на цену сигнала — через карточку сигнала).
- Валовой результат до торговых издержек, комиссии, spread/slippage и impact, модельные/фактические налоги,
  дивиденды и купоны, **чистый реализованный PnL ₽**, чистая доходность `%`. Пока налоговый/дивидендный движок и TCA
  не подключены к циклам, API возвращает `net_pnl_scope = AFTER_FILL_COMMISSIONS_BEFORE_TAX_AND_DIVIDENDS`
  (`taxes_rub = 0`, `dividends_rub = 0`): UI обязан подписать колонку **«PnL после комиссий (до налогов/дивидендов)»**
  и не выдавать её за посленалоговый результат. Модельные spread/slippage/impact и отклонение от модели выводятся
  отдельными серверными полями после реализации TCA-агрегата, а не вычитаются дважды из цены fill.
- MFE, MAE, возврат относительно MCFTR и денежного рынка за то же окно, причина выхода, статус сверки и ссылка на
  инциденты, если они были.
- Для открытых позиций — текущий raw price (`mark_price` из последнего PIT-бара `bars.close`), дата (`mark_ts`),
  источник (`mark_source = "bars"`), флаг устаревания (`mark_is_stale`) и нереализованный PnL (`unrealized_pnl_rub`,
  оценка после входных комиссий и до издержек выхода) с обязательной подписью «оценка» (`unrealized_estimated = true`);
  он не добавляется в `realized_pnl_rub`/`net_pnl_rub`. При отсутствии бара `unrealized_pnl_rub = null`
  (`unrealized_note = MARK_PRICE_UNAVAILABLE`), при просроченной котировке показывается предупреждение по
  `mark_is_stale` — подмена ценой входа запрещена.

### Сводная аналитика

Сводные карточки рассчитываются сервером за выбранный фильтрованный период:

- число закрытых логических сделок, доля прибыльных, суммарный чистый PnL, средний и медианный PnL, expectancy;
- profit factor только при корректном знаменателе (при отсутствии убыточных сделок — `null` + пояснение, не `∞`);
- сумма комиссий и остальных явно разделённых издержек, средний TCA и среднее отклонение от модели издержек;
- `NAV`, unitized NAV, дневной PnL и `maxDD` по unitized NAV, Sharpe с заданной безрисковой ставкой (с указанием
  периодичности и формулы), доходность против MCFTR и денежного рынка;
- отдельно «доходность кэша» и «доходность торговых позиций»;
- контрольные показатели `unauthorized_orders_total == 0`, `duplicate_orders_total == 0`, количество и возраст
  нерешённых `reconcile_incidents`, длительность `risk_halt`, p50/p95/p99 `order_path_latency_ms`;
- для критерия живого paper: реальные прошедшие недели, торговые дни `MAIN`, закрытые логические сделки,
  unresolved reconcile, отклонение издержек и явный статус `CODE_READY_WAITING_LIVE_TIME` до выполнения всех
  условий одновременно. Исторические replay/backtest в этот счётчик не входят.

### Источники и инварианты согласованности

- Базовые источники: `signals`, `risk_decisions`, `order_intents`, `orders`, `fills`, `position_ledger`,
  `cash_ledger`, `cash_reservations`, `signal_outcomes`, `reconcile_incidents`, `session_calendar`,
  `v_signal_execution_funnel`, `v_signal_pnl_report` и детерминированный сервис логических сделок.
- Сумма чистого реализованного результата в реестре обязана сходиться с проводками учёта за исключением явно
  перечисленных и выведенных на экран классов проводок (внешний ввод/вывод, месячная плата, налоговые/портфельные
  строки по принятому правилу отчёта). Правило сверки публикуется в UI вместе с периодом отчёта.
- Пополнение/вывод не увеличивают торговый PnL и не сбрасывают maxDD unitized NAV. `dividend_net` не облагается
  повторно. Налоговые льготы ИИС-3 выводятся отдельной строкой и не входят в Sharpe, Calmar, alpha, PSR или DSR.
- Неисполненный сигнал имеет `realized_pnl_rub = 0`. Повторная выгрузка страницы, смена сортировки, фильтрации и
  пагинации не создают записей и не изменяют метрики за один и тот же `as_of`.

## API и проверки при реализации UI

Базовый контракт зафиксирован в **ADR-0011** (`docs/adr/0011-readonly-analytics-registry-and-server-aggregation.md`),
дополнения исходов/наполнения в **ADR-0012**, портфельных метрик (unitized NAV, MCFTR, RUSFAR, TCA) и налогов в **ADR-0013**,
персистентной телеметрии `/context` в **ADR-0014**, скриптов эксплуатации и валидации в **ADR-0015**, живого брокерского
sandbox-контура со стримами/сверкой и L2-дрилла в **ADR-0018**.

### Уже реализовано и проверено на живом PostgreSQL под ограниченной ролью (2026-12-25)

Первые 4 маршрута реестра ниже — только `GET`, все требуют заголовок `X-API-Key`, отдают `Decimal` строками, время — UTC ISO-8601
(`+00:00`) и читают единый снапшот `REPEATABLE READ READ ONLY` с серверным `as_of` из `clock_timestamp()`:

- `GET /internal/v1/analytics/signals` — страница по одному элементу на `signal_id` (`total`, `limit`, `offset`,
  `has_more`, `as_of`), фильтры `ticker`, `class_code`, `strategy_id`, `source`, `direction`, `risk_approved`,
  `was_executed`, `signal_id`, `active_only` (`valid_until > as_of` по часам БД). Поля строки включают `funnel_stage`,
  `latest_order_status`, `rule_codes`, `ref_price`, `max_entry_price`/`min_entry_price`, `invalidation_price`,
  `invalidation_note`, `evidence_refs`, `data_asof`, `generated_at`, `valid_until`, `fills_count`, `filled_lots_sum`,
  `vwap_fill_price`, `total_commission_rub`, `is_active`, `outcome_available` и поля `signal_outcomes`
  (`was_executed`, `outcome_realized_pnl_rub`, `outcome_costs_rub`, `hypothetical_return_bps`,
  `benchmark_mcftr_return_bps`, `mfe_bps`, `mae_bps` — раздельно от контрфактического `hypothetical_return_bps`).
- `GET /internal/v1/analytics/signals/{signal_id}` — `signal`, `is_active`, `risk_decisions`, `order_intents`,
  `orders`, `order_events` (по `ingest_seq`), `fills`, `position_postings`, `cash_postings`, `outcome` (или `null`).
  Несуществующий ID → 404 `signal_not_found`.
- `GET /internal/v1/analytics/trades?account_id=...` — `items`, `total`, `limit`, `offset`, `has_more`, `as_of` и
  серверная `summary` за **весь** отфильтрованный набор до пагинации. Строится по полным fills счёта и фильтруется
  после построения циклов (`ticker`, `class_code`, `status`, `signal_id`, `sort=opened_at|closed_at`). Показывает
  открытые и закрытые логические циклы со стабильным UUIDv5 `cycle_id`, связывающие несколько `signal_ids`.
  Сводка включает `closed_count`, `open_count`, `win_rate` (`null` при пустой закрытой выборке), `net_pnl_rub` закрытых,
  `open_partial_realized_pnl_rub` открытых отдельно, `avg_net_pnl_rub`, `median_net_pnl_rub`, `avg_win_rub`,
  `avg_loss_rub`, `expectancy_rub`, `closed_gross_pnl_rub`, `closed_commissions_rub`, `profit_factor` (`null` +
  `profit_factor_note` `NO_CLOSED_TRADES`/`NO_LOSING_TRADES`, без `∞`) и консервативную сводку `unrealized_pnl_rub`
  с флагом `unrealized_complete` и счётчиками пропущенных/устаревших марок.
- `GET /internal/v1/analytics/trades/{cycle_id}?account_id=...` — `trade`, отдельные `fills` (переключатель
  «Проводки fills»), `position_postings`, `cash_postings` и `reconciliation` (проверка тождества проводок кассы и
  остатка лотов по леджеру). Несуществующий или чужой по счёту ID → 404 `trade_not_found`.
- Fail-closed данные: отсутствие `lot_size` на дату в PIT-истории, расхождение с `position_ledger`, не-`TRADE`
  корректировки позиции (`SPLIT`/`CORPORATE_ACTION`/`INCIDENT_RESOLUTION`), oversell/шорт или расхождение с
  `cash_ledger` дают HTTP 503 `analytics_data_incomplete` с фиксированным `reason_code` — UI должен показать явное
  состояние «данные неполны/не сверены» с этим кодом, а не пустую таблицу или нули. Недоступность БД — HTTP 503
  `analytics_unavailable` без деталей DSN.

Дополнительно реализованы и проверены ещё 3 маршрута (итого 7 маршрутов данных, все `GET` под `X-API-Key` и на одном
снапшоте `REPEATABLE READ READ ONLY`):
- `GET /internal/v1/analytics/market/bars?instrument_uid=...&timeframe=1m&limit=300` — PIT-бары (`end_ts <= as_of` и
  `available_ts <= as_of`, детерминированный `DISTINCT ON ... ORDER BY source ASC` или фильтр `source`) с полями
  `raw_open/high/low/close`, `tr_factor`, `tr_open/high/low/close` (через `strategies.features.total_return_price_factors`
  по PIT `price_adjustments` с `available_ts <= as_of`), `is_stale`, `volume_lots`, `sma_trend_50`, `sma_exit_20`, `atr_14`.
  Индикаторы рассчитываются сервером на ряде `TOTAL_RETURN` окнами точно по дефолтам `BaselineParams` (50/20/14) через
  `strategies.features`, с подгрузкой до 60 **прошлых** баров разгрева перед окном выдачи (`warmup_bars_used`), без
  заглядывания в будущее. Ответ содержит `indicator_series_kind = "TOTAL_RETURN"`, `indicator_params`,
  `has_price_adjustments_in_window`, `stale_bars_count` и `available_timeframes` (таймфреймы инструмента, по которым
  в БД есть PIT-доступные бары на `as_of`). Страница при пустом ответе выбранного таймфрейма один раз автоматически
  переключает селектор на доступный (приоритет `1d`, иначе первый из `available_timeframes`, с добавлением option
  «`<tf>` (доступный в БД)», если его не было в списке) и повторно запрашивает бары — выбранное значение видно в
  селекторе, без скрытой подмены. При смене `account_id` («Применить счёт») сбрасываются прежние связанные фильтры
  блока 2 по сигналу и chip, чтобы чужие фильтры не смешивали два разных счёта.
- `GET /internal/v1/analytics/context` — `as_of`, `trading_env`, `live_trading_enabled: false`, объект `kill_switch`
  из БД, агрегаты `reconcile` (`open_status_count`, `unresolved_count` по `status <> 'RESOLVED'`, `unresolved_critical_count`,
  возраст самого старого нерешённого инцидента, `last_reconcile_clean_at` и `reconcile_confirmed_clean = (unresolved==0
  AND last_reconcile_clean_at IS NOT NULL)`), `market_data` (`last_bar_end_ts` по доступным на `as_of` барам, его
  возраст, активное окно `session_intervals` — выводятся `exchange`, `session_profile`, `interval_type`, поскольку
  колонки `venue_kind` в таблице нет) и блок `health` (обновлено по ADR-0014):
  - если в `audit_log` есть строки `event_type='runtime_health_snapshot'`, выбирается последняя строка с
    `occurred_at <= as_of` и `recorded_at <= as_of` по `audit_seq DESC`: её живые поля (`orderbook_consistent`,
    `monotonic_quote_age_ms`, `recovery_coordinator_state`, latency p50/p95/p99, `duplicate_orders_total`,
    `unauthorized_orders_total`, `risk_halt_ms_total`) возвращаются **только при свежести** (`-1 <= age_seconds <=
    telemetry_stale_after_seconds`, дефолт 30 с); иначе `status = "DATA_PRESENT_TELEMETRY_STALE"`,
    `healthy_confirmed = false` и живые поля `null` (`unavailable_telemetry = ["TELEMETRY_SNAPSHOT_STALE"]`);
  - на свежем снапшоте `status = "OK"` и `healthy_confirmed = true` ставятся только при `kill_switch == NORMAL`,
    `unresolved_count == 0`, `reconcile_confirmed_clean == true`, наличии бара `last_bar_ts IS NOT NULL`,
    `orderbook_consistent == true`, `recovery_coordinator_state == 'READY'` и `monotonic_quote_age_ms <=
    telemetry_max_quote_age_ms` (дефолт 1000 мс); иначе `RISK_HALT` / `RECONCILE_INCIDENTS` / `NO_MARKET_DATA` /
    `TELEMETRY_PRESENT_NOT_HEALTHY` с `healthy_confirmed = false`;
  - при полном отсутствии строк `runtime_health_snapshot` в БД блок `health` сохраняет прежний честный нейтральный
    контракт (`orderbook_consistent/monotonic_quote_age_ms/recovery_coordinator_state = null`,
    `healthy_confirmed = false`, нейтральный `status` без `OK`) — обратная совместимость API проверена тестами.
- `GET /internal/v1/analytics/portfolio?account_id=...` — `cash` (разложение `cash_ledger` по `entry_type`, отдельно
  внешние `CASH_DEPOSIT`/`CASH_WITHDRAWAL` и `non_external_cash_rub` с разложением по принципалу/комиссиям/сборам/
  дивидендам-купонам/налогам/прочему и явным правилом сверки), `settled_cash_rub` на явно указанную `settlement_cutoff_date`,
  `active_reserved_rub`, `positions` (открытые циклы с марками из `/trades`-логики, FIFO-себестоимостью, `missing_mark_instruments`),
  `nav` (`nav_rub = cash_ledger_total_rub + positions_market_value_rub`, `null` при отсутствии хотя бы одной марки;
  `nav_complete` только без пропущенных и без stale марок; старое поле `unit_nav` точное при одном начальном внешнем
  пополнении; **обновлено по ADR-0013** новые поля: `series_unit_nav`, `unit_nav_series` с рядом дневного unitized NAV
  и точной юнитизацией внешних потоков, `valuation_dates_basis`, `maxdd_unit_nav`, `sharpe_unit_nav` — не `null` только
  на полном PIT-ряде достаточной длины с порогами из `config/paper_acceptance.yaml`, иначе `null` с `maxdd_reason`/
  `sharpe_reason`, `benchmark_mcftr_return_bps` и гипотетический `benchmark_mcftr_return_rub` на первый внешний взнос
  по PIT барам `MCFTR` с поясняющей подписью, справочный `cash_yield_rusfar_rub` и `cash_yield_rusfar_detail`
  (`included_in_cash_ledger=false`, при пропуске дня `yield_rub = null`) и объект `tca` из `analytics/tca.py`
  (`tca_complete`, `fills_evaluated`/`fills_total_in_window`, `mean_abs_deviation_bps`, `tca_max_mean_abs_deviation_bps`,
  `tca_within_threshold` и `note`)) и `paper_criterion` (чек-лист условий DoD №5, где условие отклонения издержек
  проверяет реальный `tca_within_threshold` из `config/paper_acceptance.yaml` — теперь `tca_threshold_configured=true`,
  а не прежнее `false` — и остаётся `CODE_READY_WAITING_LIVE_TIME` до выполнения всех условий живого paper; без
  `PAPER_WINDOW_STARTED_AT` даты окна и внутриоконные счётчики честно `null`).

### Страница `/dashboard`: реализация первой версии

Статические файлы находятся в `src/moex_agent/api/static/` (`dashboard.html`, `dashboard.css`, `dashboard.js`),
включены в wheel настройкой `force-include` в `pyproject.toml`. Маршруты `/dashboard` (и `/dashboard/`), `/dashboard/dashboard.js`,
`/dashboard/dashboard.css` (и `/favicon.ico` → 204) — только `GET`, без параметров пути (нет path traversal). Статика
не требует заголовка браузера, поскольку каркас не содержит данных или токена; все данные запрашиваются JS с заголовком
`X-API-Key` через `fetch` (`credentials: 'omit'`, `cache: 'no-store'`).

Реализованные требования компоновки и блоков:
- На ширине `>1320px` два визуально разделённых блока стоят рядом в две колонки; на более узком экране складываются
  вертикально (Блок 1 сверху, Блок 2 снизу). Кнопок выставления/отмены/подтверждения ордеров нет.
- Верхняя панель: `trading_env` сервиса (`PAPER` и т.д.), `kill-switch`, состояние `reconcile` (с пояснением, если время
  последней чистой сверки ещё не записано), нейтральный серый бейдж здоровья рынка (никогда зелёный «OK» по одним
  строкам БД) и явное `live_trading_enabled: false`; ввод токена в password-поле, «Подключиться», «Очистить»,
  «Обновить всё», поле `account_id`. Показаны серверное `as_of` (МСК + UTC в подсказке), trigger kill-switch, счётчики
  инцидентов, последний бар и календарное окно сессии.
- **Блок 1:** серверные фильтры (`ticker`, `strategy_id`, `direction`, `active_only` — по часам БД), таблица сигналов
  (одна строка на `signal_id`, `funnel_stage`, статус заявки `EXPIRED` и т.п., `ref_price`/cap/инвалидация, раздельные
  «реал.: 0 ₽» и «контрфакт.: ... б.п. (не PnL)»), пагинация. SVG-график с переключателем «Сырые цены (RAW)» /
  `TOTAL_RETURN` и выбором таймфрейма (`1m`…`1d`): полые (рост) и залитые (падение) свечи — цвет + форма, stale-бары
  пунктиром, линии SMA20/SMA50 (на `TOTAL_RETURN` с подписью), `ATR(14)` компактно в подписи с точным значением в
  логике сервера, полоса окна горизонта/TTL выбранного сигнала, маркеры `L`/`F`/`S` с буквами, уровни `ref_price`/
  входа/инвалидации и кружки fills строго на сыром ряде `RAW` (на `TOTAL_RETURN` эти ценовые маркеры не смешиваются
  со шкалой — под графиком явное пояснение). Карточка выбранного сигнала: все поля с `data_asof`/`valid_until`,
  `invalidation_note`, `evidence_refs` текстовыми чипами без внешних переходов, `risk_decisions` с `rule_codes`,
  `orders` со статусами и пояснением при отсутствии интентов, таблица fills и две раздельные карточки «Реальный
  результат» и «Контрфактическая оценка (НЕ реальный PnL)». Кнопка «Показать связанные сделки в блоке 2 →».
- **Блок 2:** сводные карточки из серверной `summary` (закрытые/открытые, win rate с `—` при `null`, чистый PnL
  закрытых с подписью «после комиссий, до налогов/дивидендов», средний и медианный PnL, `profit_factor` с пояснением
  без `∞`, комиссии и валовый PnL, отдельный оценочный нереализованный PnL с предупреждением о неполноте/stale марках);
  панель портфеля с `NAV`/`unit_nav` (или честными `—` и причиной), кассой, внешними пополнениями/выводами отдельно,
  резервами и чек-листом `paper_criterion` (`[ДА]`/`[НЕТ]` + текст — цвет не единственный носитель); таблица
  логических циклов (объём в лотах и штуках, `lot_size`, VWAP, комиссии, реализованный PnL и доходность в `%`,
  нереализованный PnL как «оценка»/`нет марки`/`STALE марка` отдельной колонкой); карточка цикла с переключателем
  «Проводки fills», бейджем «Проводки сошлись с леджером», `position_postings`/`cash_postings` и кнопками перехода
  к связанным сигналам. Связь работает в обе стороны: клик на сигнал серверно фильтрует блок 2 (`signal_id`) с
  сбрасываемым chip; клик на сделку подсвечивает связанные строки сигналов и маркеры графика и даёт переход в блок 1
  **без потери фильтра блока 2**. При ошибке 503/401 старые сводные карточки, примечание `as_of` и прежняя карточка
  детали удаляются и заменяются явными текстами «Это НЕ «сделок нет»».

Исходы сигналов (`signal_outcomes`) теперь заполняются доменным Outcome Engine (`analytics/outcomes.py`,
`PostgresOutcomeStore`, ADR-0012), а не ручными вставками: расчёт выполняется только после `horizon_end` и только по
PIT-барам (`available_ts <= horizon_end` и `end_ts <= horizon_end`), в append-only таблицу (обновление и удаление
запрещены триггером БД). Неисполненный сигнал всегда имеет `realized_pnl_rub = 0`, `costs_rub = 0`,
`entry_vwap = exit_vwap = null` и отдельный контрфактический `hypothetical_return_bps` (доходность горизонта на
`TOTAL_RETURN` за вычетом `roundtrip_cost_bps`, по умолчанию 60 б.п.; `null` для `FLAT`); у исполненного сигнала
`hypothetical_return_bps` всегда `null`. Карточка реального результата на странице называется **«Результат горизонта
сигнала (signal_outcomes)»**: она показывает результат сигнала на его горизонте (если к концу горизонта осталась
не закрытая своими fills часть позиции, остаток оценивается по PIT-цене закрытия горизонта с отдельным пояснением, а
не выдаётся за закрытую сделку блока 2; закрытые позиции и их циклы по-прежнему считаются в блоке 2 по FIFO-циклам).

Для проверки на живой БД без ручных SQL-вставок используйте CLI `scripts/run_paper_replay.py` (подробные правила и
ограничения — в `README.md`, раздел «Как наполнить PostgreSQL настоящим путём сессии и исходов»):

```bash
uv run python scripts/run_paper_replay.py --account-id ACC-PAPER-REPLAY-1 --ticker SYNTH1 --source synthetic --allow-simulated-l2 --days 90
```

Флаг `--allow-simulated-l2` и синтетический поток явно помечаются в `audit_log` (`HISTORICAL_SIMULATED_L2_REPLAY`)
и **не идут в зачёт** 4-недельного живого paper; без этого флага ордера по L2-сигналам ждут внешнего человеческого
подтверждения (`APPROVED_NO_INTENT`), а неисполненные сигналы получают исходы с `realized_pnl_rub = 0` и контрфактическим
`hypothetical_return_bps`. Скрипт требует чистый `account_id` без прежних fills и запрещает `TRADING_ENV=live` (exit 2).

### Статус обязательных проверок приёмки (2026-12-25)

1. **Права доступа, отсутствие торговых маршрутов и секретов в JSON/логах/DOM — проверено:** unit/API-тесты (401 на всех
   7 маршрутах без ключа и с чужим ключом, рост `moex_agent_unauthorized_requests_total`, 503 без пароля/DSN в теле и
   логе, строго `GET`, CSP-заголовки без `unsafe-inline`/`unsafe-eval`, отсутствие токена и строк `innerHTML`/`localStorage`/
   `eval`/`.style.` в JS, отсутствие `POST`/`PUT`/`DELETE` торговых маршрутов). В браузере дополнительно проверено
   отсутствие токена в `outerHTML`, `localStorage.length == 0` и `moex_agent_unauthorized_orders_total == 0`.
2. **`Decimal` строками, UTC ISO, пагинация без дублей/пропусков и неизменность `summary` — проверено** unit- и
   интеграционными тестами на живом PostgreSQL (`summary` при `limit=1` побайтно совпадает с `summary` при `limit=10`).
3. **Связность цепочки и сверка с леджером на одном `as_of` — проверено** интеграционными тестами и в браузере
   (сквозная карточка сигнала до fills/проводок/outcome, бейдж «Проводки сошлись с леджером» в деталях сделки).
4. **Нулевой реальный PnL неисполненного сигнала и раздельность контрфактического результата — проверено** в БД и
   в DOM браузера (в повторном браузерном прогоне на `SYNUI2`: `не исполнен · реал.: 0 ₽ контрфакт.: ... б.п. (не PnL)`;
   у исполненного сигнала контрфактическая карточка `—`). Раздельность внешнего пополнения/вывода и торгового PnL в
   кассе — проверено на живой БД и в UI. **Обновлено (ADR-0013):** налоговый движок НК РФ и учёт дивидендов уже
   реализованы (`execution/taxes.py` по `config/tax_rules.yaml`, `execution/corporate_actions.py` — дивиденды с
   `withheld_tax_rub`/net и без двойного налогообложения, сторно append-only), но **внутри строк циклов `/trades`**
   PnL по-прежнему `net_pnl_scope = AFTER_FILL_COMMISSIONS_BEFORE_TAX_AND_DIVIDENDS` (`taxes_rub=0`, `dividends_rub=0`
   в строке цикла с явной подписью UI) — налоги и дивиденды приведены отдельно в проводках/портфеле и полном налоговом
   расчёте. TCA-агрегат и порог `paper_acceptance.yaml` в портфеле подключены и проверены в браузере (`tca_complete=true`,
   `7.72` против `25` б.п., пункт критерия `[ДА]`).
5. **Пустые состояния, отсутствие марки, частичные fills и неисполнение — проверено** unit/integration и в браузере
   (`total: 0` без баннера ошибки на `ACC-UI-L2WAIT` с честными «нет закрытых сделок (не 0%)» и «нет закрытых сделок
   (null, не ∞)», причём chip связанного фильтра при смене счёта сброшен — проверено в повторном браузерном прогоне).
   Повторный браузерный прогон через встроенный браузер также подтвердил живой цикл здоровья: нейтральный статус без
   телеметрии → зелёный «Здоровье: OK (свежая телеметрия)» на свежем снапшоте с подтверждённой сверкой → жёлтый
   «Здоровье: телеметрия устарела» после 30 с с исчезновением зелёного текста. **Остаются отдельные сценарии для
   дополнительной браузерной приёмки:** `SUBMISSION_UNKNOWN` именно в браузерном сеансе (поддержан в API и бейджах,
   в сетевых chaos-тестах БД проверен), отменённый дивиденд на странице (сторно проверено БД-тестами и `cash_ledger`,
   визуально карточка корпоративного действия отдельным блоком на странице не выделена) и unresolved `reconcile_incidents`
   в браузерной портфельной панели (на уровне API `/context` и `/portfolio` проверено интеграционным тестом: CRITICAL
   OPEN инцидент меняет `health.status` на `RECONCILE_INCIDENTS` и критерий `ZERO_UNRESOLVED_RECONCILE` на `[НЕТ]`).
6. **Визуальная проверка на desktop и узком экране — выполнена (16/16 браузерных сценариев + просмотр скриншотов):**
   на 1440px блоки стоят рядом (проверено по `getBoundingClientRect()`), на 390×844 складываются вертикально, горизонтальное
   переполнение документа `0 px`, все кнопки и поля навигации/фильтров внутри ширины экрана; внутренние таблицы при
   необходимости прокручиваются в своём контейнере; статусы дублируются текстом/буквами/формой (`L`/`F`/`S`, полые vs
   залитые свечи, `[ДА]`/`[НЕТ]`); длинные UUID/хеши выводятся моноширинно с `word-break` и полным значением в
   `title`/карточке. Поле режима на строке явно подписано как режим подключённого сервиса, поскольку отдельного поля
   режима прогона в `fills` пока нет (см. `KNOWN_LIMITATIONS.md` §5).
