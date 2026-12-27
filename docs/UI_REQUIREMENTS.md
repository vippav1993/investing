# Требования к будущему интерфейсу: визуальные сигналы и аналитика сделок

Статус: обязательное требование человека, поставлено 2026-12-25. **Страница реализована по адресу `/dashboard` внутри
FastAPI** вместе с серверным контуром данных (11 защищённых GET-маршрутов `/internal/v1/analytics/...`, FIFO-реестр
логических сделок, серверные сводки до пагинации, серия `RAW`/`TOTAL_RETURN` с индикаторами baseline, контекст
здоровья/свежести с персистентной телеметрией и портфельно-paper сводка с дневным unitized NAV, MCFTR, RUSFAR и TCA).
Базовые контракты — в ADR-0011, расчёт исходов и paper-сессии — в ADR-0012, налоги/дивиденды/unitized NAV/RUSFAR/MCFTR/TCA —
в ADR-0013, персистентная телеметрия и непрерывный рантайм — в ADR-0014, инструкция открытия и скрипты — в `README.md`.
Итоговый неизменённый штатный DoD на живом PostgreSQL 16.15 (`0001_phase0_schema`, свежий кластер через новый `initdb`, прогон 2026-12-27 на итоговом дереве с топ-100 `EQIN` по официальному ADV20, факторным рангом MOEX, фундаментальным/брокерским/инфошумным слоем и живыми мерами MOEX): **1029 passed, 0 skipped, 0 failed** за **348.82 s**
(`exit code 0`, весь скрипт DoD `354.66 s`, гейт `Signal` и OMS FSM 100% строк и веток, общее покрытие `percent_covered` **90.10%** (`90.0975%`), по строкам **93.20%**, по
веткам **80.03%**, unit-прогон без БД после полной остановки PG `863 passed, 1 skipped, 165 deselected` за `37.97 s` (`863 + 1 + 165 = 1029`). На этом Windows-хосте с включённым Hyper-V/VBS
для снятия потерь Winsock `select` в C-функции ожидания psycopg использовалась штатная переменная самого psycopg `PSYCOPG_WAIT_FUNC=wait_select` и разовое закрепление CPU affinity
(Python — ядра 0–1, PostgreSQL — ядра 2–3); `synchronous_commit=on`, `fsync=on`, все тесты, пороги и сам `verify_phase0_dod.py` (SHA-256 `5c667cbb…64c3af9`, `2168` байт) не менялись. Исторические примечания о планировщике — в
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

Дополнительно реализованы и проверены ещё 3 маршрута, а 2026-12-26 добавлены `/daily-report` и `/scenarios` (итого **9**
маршрутов данных, все `GET` под `X-API-Key`; реестры и контекст на одном снапшоте `REPEATABLE READ READ ONLY`):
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

### Дополнительные маршруты 2026-12-26 и новые панели страницы

- `GET /internal/v1/analytics/daily-report?account_id=...&date=YYYY-MM-DD&timezone=Europe/Moscow` — дневной отчёт
  (`build_daily_paper_report` + `render_daily_report_markdown` из `analytics/daily_report.py`) в формате
  `{report, markdown, markdown_filename, json_filename}`. Параметр `date` необязателен (по умолчанию текущая дата в указанной
  таймзоне), неверная дата или несуществующая зона (`ZoneInfo`) возвращают `422` до обращения к БД, пустой `account_id` — `422`.
- `GET /internal/v1/analytics/scenarios?limit=50` — `analytics/scenarios.py::build_scenarios_analytics`: журнал решений
  Decision Track из `audit_log` (`agent_scenario_decision`) + пересчитанные по PIT дневным барам исходы, общий `scorecard`,
  сравнение `by_author` (`KIMI_ANALYST` vs `DETERMINISTIC_RUBRIC`), разбивка `by_tag` (сценарии/теги), срезы `by_regime` и
  `by_setup`, `limit_execution_economics`, `discipline_clean_scorecard`, список `rules_ru` и поле **`weekly_report_markdown`**
  (готовый недельный Markdown-отчёт «Что работает сейчас» — новых маршрутов сверх прежних 9 аналитических не добавлено). Правила
  оценки версионируются в записи (`schema_version`): старые записи без версии/`1` навсегда идут по v1, новые по v2 (TTL лимитки,
  буфер пробоя, отмена до входа).
- В блоке 1: колонка «Операция / тикер / основание» показывает русскую операцию (`ПОКУПКА`, `ПРОДАЖА (выход)` вместо сырого
  `FLAT` — код направления сохранён в строке «код:» и в подсказке), тег основания, панель «Сводный анализ: на основании чего
  заходим» (`entry_basis_summary`) и карточку «Основание сигнала» в деталях.
- В строке сделки показаны действия `ПОКУПКА (вход)` → `ПРОДАЖА (выход)` и основание первой покупки цикла, а карточка
  основания отображается в деталях сделки.
- **Обновление до терминала на 4 вкладках (вариант B, 2026-12-26):** требование двух визуальных блоков «Визуальные сигналы» и
  «Реестр с аналитикой сделок» сохранено — оба блока присутствуют целиком и занимают по отдельной полноразмерной вкладке, а сверху
  над вкладками постоянно видна полоса «Сегодня за 30 секунд» и тумблер автообновления 30 с. Четыре вкладки (`role="tablist"`,
  скрытие неактивных только классом `.hidden` — все DOM ID и обработчики сохраняются):
  1. **«Мои сценарии»** — KPI решений и R-множителя (`r_multiple`, `mean_r_multiple` сервером из `scenarios.py`: результат нетто на 1 акцию /
     |вход − стоп|), фильтры по подходу (`KIMI_ANALYST`/`DETERMINISTIC_RUBRIC`), группе статусов (включая «Лимит не взят / снят по TTL /
     отменён до входа / мало баров») и тикеру, чипы тегов, переключатель «Табличный вид ↔ Карточный вид», слева компактные карточки решений,
     справа рабочее пространство: ценовые плашки, цветная легенда, SVG-свечи RAW 1d с фиолетовой вертикалью момента записи и зелёной зоной
     цели / красной зоной риска справа от решения, 4 карточки исхода, блок версии правил и плана лимитки (`rules_version_ru`: `v1` навсегда
     без TTL/буфера против новых `v2` с `limit_ttl_bars`, `queue_buffer_bps` и `cancel_before_entry_price`, плановый R:R, стоп в ATR,
     `setup_kind` и режим на русском), бейдж `process_violation` с расшифровкой нарушений, справочный размер позиции в лотах от стопа
     (или честная причина, почему лоты не назначаются: нет PIT `lot_size` или `WATCH`), предупреждения остаточной корреляции с другими
     BUY-идеями (`risk_flags_ru`), таблица 5 экспертных слоёв с баллом, `data_quality`, эффективным весом (сумма ровно 100 %), фактами и
     `disabled_reason` отключённых слоёв, пометкой `p_up` не калибруется и `ensemble_score` — согласие правил, а не вероятность, три колонки
     «За / Против / Шум», полный тезис и `<details>` «Технические детали» с точными строками Decimal/UTC/ID.
  2. **«Отчёт дня и основания»** — сравнение подходов Kimi/рубрики с R и сырым/стянутым win-rate, таблица тегов с колонкой качества WATCH
     («падала в X из Y» для завершённых наблюдений, `—` для тегов без WATCH), стянутым win-rate и пометкой малой выборки `n<30`, SVG-график
     среднего R по тегам (без подстановки нулевых столбиков), кнопки «→ к решениям» (drill-down на вкладку «Мои сценарии»), панель
     «Экономика лимитного входа и стресс-тесты результата» (`#limit-economics-box`: шринкаж `m₀=20` к общему среднему, Wilson 95% ДИ,
     стресс издержек ×2, точка безубыточности, доля исполнения лимиток на терминальных идеях, упущенные прибыльные и сбережённые от убытка
     ходы, разница «лимит − немедленный вход» с честным `—` при нуле терминальных пар, дисциплина плана с `discipline_clean_scorecard` и
     грубые срезы `by_regime`/`by_setup`), панель «Недельный разбор „Что работает сейчас“» с кнопкой `#btn-weekly-md-download` (скачивание
     `scenario_weekly_report.md`) и текстом в `#weekly-report-md` из поля API `weekly_report_markdown`, сводки оснований сигналов и сделок
     и панель «Ежедневный отчёт по торговому дню» с `.md`/`.json` и копированием в буфер. Новые панели очищаются и при ошибке загрузки
     журнала, и при «Очистить». Регламент моих решений для аналитика — `docs/trading_analyst_playbook_ru.md`.
  - **Сканер широкого ликвидного рынка и расширенный ТА (27.12.2026):** рыночный мониторинг расширен с 6 тикеров до топ-40 акций компаний MOEX
    (`MONITOR_TICKERS` в `daily_report_and_scenarios.sh`, отобранных по дневному обороту `VALTODAY` блока `marketdata` ISS с исключением фондов
    `INSTRID='IFTF'`, чтобы фонды денежного рынка не замусоривали ТА; индекс MCFTR и ставка RUSFAR синхронизируются дополнительно скриптом).
    Внутри существующего `/context` добавлен блок `market_scanner` (`_query_market_scanner` / `_build_scanner_row` в `analytics/service.py`, новых
    маршрутов нет): по каждой акции с >=25 дневными PIT-барами считаются цена, ход за 1/5/20 баров в %, SMA20/SMA50, RSI(14) Wilder, объём к норме 20 дней,
    ATR(14) в %, Kaufman ER(10), относительная сила к MCFTR за 5 баров в п.п., словесные ярлыки тренда/объёма/RSI/ER и `ta_score` согласия правил
    (не вероятность, `calibrated=false`) с сортировкой лидеров сверху. На вкладке «Мои сценарии» над списком решений выведена таблица сканера
    (`#market-scanner-panel`, фильтры `#scanner-filter-mode`: все / сильнее рынка / восходящий тренд / перепроданы / всплеск объёма). В карточке
    решения добавлен блок `ta_overview` (в `evaluate_decision` на лету из зафиксированных метрик записи — работает и для старых v1 записей без их
    перезаписи): справочные плановый R:R и стоп в ATR по уровням плюс 6–9 готовых русскоязычных выводов по тренду, RSI, объёму, ATR-шуму, силе к рынку,
    геометрии цели/стопа и v2-индикаторам. График сценария дополнен линиями SMA20 (оранжевая) и SMA50 (бирюзовая) по PIT-закрытиям и пунктирными
    уровнями поддержки/сопротивления по 20 завершённым барам до момента решения.
  - **Сканер топ-100 по обороту EQIN, библиотека 20 индикаторов, баллы L/S и план (27.12.2026 — проверено локально и перенесено на VPS, проверено в браузере на боевом сервере):**
    заменяет прежний сканер топ-40 внутри той же панели вкладки «Мои сценарии»; к защищённым GET-маршрутам позже добавлен только
    `/internal/v1/analytics/market/scanner-item` (точечная карточка бумаги без тяжёлых полей всех 100 строк) и параметр
    `/context?include_scanner_details=false` для лёгкого автообновления — всего 10 защищённых GET-маршрутов `/internal/v1/analytics/...`.
    - **Охват и корректировка данных:** топ-100 акций компаний MOEX строго `INSTRID = 'EQIN'`, `STATUS = 'A'` (исключены `IFTF`, `IFAY`, `IFA1` и иные паи/БПИФы)
      по среднему денежному обороту `VALUE` основной сессии за последние 20 сессий (`--top-eqin 100`, объединение с явным `MONITOR_TICKERS` из ~100 тикеров,
      история `--days-back 420` в `scripts/ops/daily_report_and_scenarios.sh`) + `MCFTR` (эталон полной доходности) и `RUSFAR`. Цены индикаторов — скорректированный
      ряд `TOTAL_RETURN` по PIT-факторам из `price_adjustments` (дивиденды и сплиты из `scripts/sync_corporate_actions.py`), последняя цена равна фактическому
      закрытию ОС; в строке есть `price_basis_ru` (честно различает применённый `TOTAL_RETURN` и фактический `RAW ISS`, если факторов в БД нет) и
      `turnover_basis_ru` (доля баров с точным `value_rub` против оценки по лотам). Повторные запросы `/context` используют PIT-безопасный кеш сканера внутри
      того же снимка `REPEATABLE READ READ ONLY` с ключом по append-only счётчикам/`max` идентификаторов входных таблиц и дате МСК.
    - **Ширина рынка и карта RS×ATR:** над фильтрами выведены 8 карточек `#scanner-breadth-cards` (шесть ширины рынка + карточка планки денежного рынка
      RUSFAR с доходом кэша за 7 календарных дней из `ms.cash_hurdle` и карточка концентрации сектора в топ-20 факторного ранга из
      `ms.sector_concentration_top20`; `pct_above_ma200` только по бумагам с `above_ma200 != null` —
      исключение непрогретых из знаменателя, `pct_above_ma50`/`pct_above_ma20`, MACD/Supertrend/RSI>50, растущие/падающие A/D и новые 20д экстремумы,
      счётчик ликвидности ≥100 млн ₽, число сетапов Long класса A и A/B). Ниже — SVG-карта `#scanner-rs-atr-map` (`viewBox 0 0 920 360`): ось X — избыточная
      доходность к MCFTR за 20 баров в п.п., ось Y — `ATR14 %`, линия `RS = 0`, пунктир медианы `ATR%`, зелёные/красные точки по знаку RS, бейджи лучших/худших
      лидеров с защитой подписей от наложения, `<title>` подсказка на каждой точке и открытие карточки по клику на точку. Все стили только классами `dashboard.css`
      (CSP `style-src 'self'`), без запрещённых API JS (проверяется `test_dashboard_js_static.py`).
    - **Фильтры, сортировка, таблица и выбор бумаги:** `#scanner-filter-mode` — 11 срезов (`""` без вето лонга сверху по силе сетапа, `liquid`, `setup_a`, `setup_ab`, `rs_up`,
      `uptrend`, `oversold`, `vol_spike`, `squeeze`, `vetoed`, `div_verified` — только бумаги с записями дивидендов в БД); `#scanner-sort-mode` — сортировка среза
      (`""` серверный порядок TA/вето, `factor_moex` по факторному рангу MOEX, `sector` по сектору с внутрисекторным факторным порядком); `#scanner-ticker-select` —
      список всех бумаг с баллами L/S. Таблица `#market-scanner-panel` показывает тикер/дату/сектор/отметку «выбрана», цену ОС (точная, до 4 знаков для дешёвых бумаг),
      ход 5д/20д на скорректированном ряде, тренд/ADX, RSI, RVOL/CMF, RS к MCFTR за 20 дней, `long_score`/`short_score` с оборотом, колонку `Фактор MOEX`
      (место и балл `factor_moex`), метку Long с бейджем `див. фид пуст` при `dividend_events_known_total == 0` и кнопку «ТА и план». Все 10 содержательных заголовков
      этой таблицы сортируются кликом мыши / клавиатуры (28.12.2026): внутри `<th>` рендерится `<button type="button" class="th-sort-btn">` (`buildScannerSortTh`,
      `toggleScannerSort`) со стрелкой активного порядка `↑`/`↓` (неактивные — `↕`) и атрибутом `aria-sort` (`ascending`/`descending`/`none`). Первый клик задаёт естественный
      порядок колонки (для «Фактор MOEX», «Тикер» и «Метка Long» — по возрастанию, где лучший ранг/класс A сверху; для остальных числовых — по убыванию), повторный клик
      переключает направление; `null` всегда остаются внизу независимо от направления (`compareScannerSortItems`, `scannerSortKey`). Сортировка по колонке имеет приоритет над
      `#scanner-sort-mode`, сбрасывает значение этого списка на `""` и выводит над таблицей поясняющую строку режима; выбор любого пункта в `#scanner-sort-mode` сбрасывает
      `state.scannerSortCol` и возвращает сортировку выбранного режима (или серверный порядок).
    - **Карточка `#scanner-detail-box`:** заголовок с ценой, ходами и шириной оборота; две независимые карточки Long и SHORT (баллы, метки, разбивка 5 блоков
      30/20/20/15/15, штрафы с суммами и причинами, вето на сторону — у SHORT явная плашка «шорт в контуре запрещён»), контекст сетапа S1–S6 с пометкой, что
      контекст D1 совпал, а триггер H1 не проверялся; блок дивидендов с тремя датами (`record_date`, `last_buy_cal`, `ex_cal`) и статусом `already_ex`;
      раскрываемые `<details>` примечания методологии (`confluence.notes_ru`); структурные уровни S1–S3 и R1–R3; план LONG и информационный эталон SHORT в
      виде сетки план-карточек (`.scanner-plan-card`) — варианты от последнего закрытия и на лимитном откате/отскоке с полями входа-ориентира, стопа в ₽ и ATR,
      TP1 с R:R, TP2, размера в лотах/акциях (0 при вето `NO_TRADE`), номинала, эффективного риска в ₽ и %, `target_source_ru` и полного обоснования. В конце —
      библиотека всех 20 индикаторов, сгруппированная по 6 группам: зелёная полоса «В сборке» для 8 индикаторов компактной сборки пользователя (`1, 2, 4, 7, 12, 16, 19, 20`)
      и серая «Справочно» для 12 остальных с явным `role_reason_ru` (какая группа сборки уже представлена — антидублирование голосов).
  - **Факторный ранг MOEX, сектора отраслевых индексов, планка RUSFAR и официальный ADV20 (27.12.2026 — по урокам исследования `MOEX_top100_predictive`):**
    перенесены лучшие практики внешнего исследования MOEX 2023–2026 без тяжёлых зависимостей (без `pandas`/`sklearn`/`lightgbm`/`joblib` в продукте,
    чужой `.joblib` не загружается) и без подключения ML-модели к решениям или заявкам. Внешний отчёт показал: ансамбль Ridge+LightGBM даёт
    OOS RankIC ~0.098, но премия портфеля над ставкой денежного рынка RUSFAR мала (Sharpe сверх RUSFAR ~0.19, DSR ~0.66 < 0.95), 5-дневный разворот
    не работает (RankIC ~−0.003), а с 22.06.2026 паи фондов денежного рынка торгуются на TQBR и не отсекаются одним бордом.
    - **Отбор вселенной и PIT-время баров:** `INSTRID='EQIN'`, `SECTYPE in ('1','2')`, активный статус, дедуп по `ISIN`; ADV20 по официальному дневному
      обороту `session=3` за фиксированные последние 20 завершённых официальных торговых дат из истории IMOEX (доступность `>= 19:15 МСК`), минимум 15
      активных дней, `VALUE=0` в день паузы идёт в знаменатель 20 — никакого ранжирования по `VALTODAY` сессии выходного дня. Снимок топ-100 пишется
      в append-only `index_constituents_history` под `index_code='MOEX_EQIN_TOP100'` (`weight = NULL`), сканер читает последний снимок по `available_ts <= now`
      (резерв при отсутствии снимка — прежний перечень `instruments`). `available_ts` дневного бара поднят с 18:45 до 19:15 МСК, cron перенесён на 19:25 МСК.
    - **Сектора:** `data/moex_sectors.py` + `scripts/sync_moex_sectors.py` тянут составы 10 отраслевых индексов MOEX (`MOEXOG`, `MOEXFN`, `MOEXMM`, `MOEXIT`,
      `MOEXCH`, `MOEXCN`, `MOEXTN`, `MOEXEU`, `MOEXRE`, и последним `MOEXTL`, чей состав редко обновляется и потому в чтении перезаписывает ярлык телекома последним, как в исследовании) через курсорную пагинацию `analytics` и пишут
      однодневные снимки (`effective_from` — день снимка МСК, `effective_to` — +1 день, `available_ts` единый на пакет) в `index_constituents_history`
      (разрешено роли `moex_app` только SELECT/INSERT, без UPDATE и без пересечений интервалов). В строке сканера — `sector_ru`, `sector_index_code`, `sector_snapshot_date`.
    - **Факторы (`analytics/cross_sectional_factors.py`):** считаются на том же PIT-скорректированном ряде ОС (`bars_for_row`): `mom_21/126/252`, `high_252_dist`,
      `vol_20_ann` (стандартное отклонение дневных доходностей × √252), `min_ret_20`, справочный `rev_5` (вес 0 в композите) и `amihud_bps_per_mln` по точному
      `value_rub` (нужно ≥15 точных баров из последних 20, иначе `None` и честный счётчик точных дней). Перцентильные ранги 0–100 считаются внутри сечения даты с
      усреднением рангов при ничьих (не зависят от порядка строк). Три группы равных весов — моментум (`mom_126`, `mom_252` по доступным), низкая волатильность,
      хвостовой запас; бумага допускается к композиту при ≥2 группах и наличии `mom_126` и `vol_20_ann` (иначе `factor_score`/`factor_rank` = `None`).
      Кэш сканера инвалидируется также по счётчикам/`max(id)` `index_constituents_history` и `macro_observations` RUSFAR.
      Длинная методологическая сноска вынесена в одно общее поле `market_scanner.factor_methodology_ru`, а объекты `factor_moex`, статус дивидендов
      и пояснения RUSFAR к планам — в отдельный словарь `market_scanner.factor_details_by_ticker` **после** массива `items` (с JS-объединением
      `applyScannerExtras` при загрузке `/context`). Поток JSON `items` почти не сдвигается относительно исходного, поэтому повторяющиеся тексты
      `indicators` продолжают совпадать внутри 32-КБ окна deflate, и полный `/context` по проводу остаётся ~250 КБ вместо 3,27 МБ (`scanner-item`
      сливает `factor_details_by_ticker` в карточку на сервере без мутации кэшированного `context`).
  - **Фундамент МСФО, настроение брокеров, инфошум и живые меры MOEX в сканере и карточке (27.12.2026 — по пакету `MOEX_Fundamental_Sentiment_InfoNoise`):**
    добавлен 11-й защищённый GET-маршрут `/internal/v1/analytics/market/fund-card?ticker=...` (**всего 11** маршрутов `/internal/v1/analytics/...`,
    все с `X-API-Key`, `GET`-only, `Decimal` строками через `api_dict`). Детальная сводка по 100 бумагам приходит внутри существующего `/context`
    в топ-уровневых полях `market_scanner.fund_summary_by_ticker`, `market_scanner.fund_overview` и `market_scanner.fund_peer_pool_summary`
    (сохраняются и в лёгком `/context?include_scanner_details=false` — тяжёлые `indicators`/`plan_*` не растут, а клиентский `applyScannerExtras`
    раскладывает `it.fund_sent` без мутации серверного кэша; `build_scanner_item_payload` также добавляет `fund_sent` в копию `item`).
    - **Источники и честность дат:** курируемый снимок `config/fund_sentiment_snapshot_YYYY_MM_DD.json` (строится из проверенного `.md` пакета
      скриптом `scripts/build_fund_snapshot_from_md.py`; выбирается последний файл по маске либо `MOEX_FUND_SNAPSHOT_PATH`) несёт явные
      `as_of_date`, `price_ref_date` и `snapshot_age_days`. Мультипликаторы P/E, P/B, EV/EBITDA и потенциалы целей пересчитываются к последнему
      закрытию ОС из нашей БД (`raw_close`), но выставляются как пригодные **только** при `*_usable_ref` И динамических условиях (`0<P/E<=150`,
      `0<P/B<=30`, `0<EV/EBITDA<=50`, `not stale_now` — LTM старше 210 дней или `stale_flag` скрывает скор F, мультипликаторы и ROE). `null`
      нигде не превращается в `0`, `mood = null` подписано «мнений нет (не нейтрально)». Настроение брокеров — breadth-adjusted
      `50 + (50 + 25*balance + pot_soft - 50)*sqrt(n_eff/(n_eff+2))`, перцентиль — точная формула пакета `avg_idx/(N-1)*100` (сверено на 76 карточках:
      ошибка `0.0` при эталонной цене). Модель УК «ДОХОДЪ» вынесена в отдельное поле с явной пометкой «не консенсус».
    - **Живые меры биржи MOEX:** таблица существующих `documents` (миграций схемы нет; у роли приложения только `SELECT, INSERT`, `trust_level='EXTERNAL_UNTRUSTED'`)
      пополняется официальными уведомлениями ISS `/sitenews` скриптом `scripts/sync_moex_exchange_measures.py` (строгий NUC TLS из
      `data/iss_tls.py`; исключено рутинное РЕПО; тела HTML очищаются до текста; тикеры — по границам слова и точному ISIN; детерминированный
      UUID + sha256 хеш дают идемпотентность `ON CONFLICT DO NOTHING`). Расписание: шаг `1d` (`--list-days-back 35`) в `daily_report_and_scenarios.sh`
      в 19:25 МСК + отдельный cron `infra/cron/moex-exchange-measures` (`/etc/cron.d/moex-exchange-measures`) каждые 30 минут (`--list-days-back 3`).
      Метрики `compute_live_exchange_metrics` строго PIT (`available_ts <= now`, `published_ts <= now`, окно 30 календарных дат, дисконт веса
      `0.15` при ширине >15 тикеров). Категория дестабилизации отдельно помечает штатную корректировку расчётной цены на дивидендный гэп как
      **«не штраф»** и не считает её в `non_div_destab_30d_n`. Если живых документов в окне нет (`live_docs_present=false`), UI явно пишет, что
      нули **не доказывают** отсутствие мер биржи. Кэш сканера инвалидируется по `count(*)` и `max(available_ts)` этих строк `documents`.
    - **Фильтры, сортировки и отображение:** в `#scanner-filter-mode` добавлены `fund_confluence` (режим `FUND_MOOD_CONFLUENCE` — F≥медианы,
      перцентиль настроения ≥65, охват `high`/`medium`, без ловушки и стресса биржи — очередь на разбор, не автосигнал), `no_exchange_stress`
      (0 дискретных аукционов и остановок в live 30д при наличии live-данных) и `no_fund_trap` (без `trap_flags`); в `#scanner-sort-mode` —
      `fund_score`, `mood_ba` (обе по убыванию, `null` в конец) и `noise_low` (по возрастанию инфошума). В `#scanner-breadth-cards` добавляется
      карточка «Фундамент + брокеры (confluence)», под таблицей — раскрываемые медианы секторных пулов `renderSectorFundMedians` (P/E, P/B,
      EV/EBITDA, ROE с указанием `n` пригодных значений). В колонке «Метка Long» строки таблицы выводятся компактная строка `F · M · шум` и бейдж
      режима (`fundBadgeClass`). Выбор бумаги в `#scanner-ticker-select` переведён на общий `selectScannerTicker` — теперь список тоже точечно
      догружает 20 индикаторов и `fund_sent`, а не оставляет только сводку. Блок `renderFundCardBlock` в начале `#scanner-detail-box` (с кэшем
      `state.fundCardCache` и защитой от параллельной загрузки `state.fundCardLoading`, догрузка через `ensureFundCard` → `/market/fund-card`)
      показывает: бейдж и причину режима `fund_regime`; карточку «Фундамент МСФО (LTM)» (F, мультипликаторы с причинами исключения, ROE, ЧД/EBITDA,
      историч. дивдоходность LTM с оговоркой, флаги ловушек и медианы пула с `n`); карточку «Настроение брокеров (не ДОХОДЪ)» (балл, перцентиль,
      охват, баланс мнений, медианная цель и пересчитанный потенциал к цене ОС, дата мнений, флаги «поляризованы»/аффилированность, до 4 мнений
      брокеров с потенциалом к текущей цене, идеи MOEX с датой последней и отдельно баллы модели ДОХОДЪ); карточку «Инфошум снимка и live меры MOEX»
      (балл и режим шума, новости 7д/30д, доля прямых заголовков и фундаментальных тем, доля микро-комментариев, live-счётчики дискретных аукционов/
      остановок/уведомлений и топ-уведомления с пояснением «не штраф», плюс явная дата снимка шума — не live-новости); блок «Дивиденды: проверенный
      статус ВОСА» (`APPROVED` — утверждено акционерами, `BOARD_ONLY` — только рекомендация СД, `PENDING_RESULTS` — ВОСА прошла, итоги в срезе
      не подтверждены, сумма полного пакета при нескольких решениях СД, даты ВОСА, расчётного `last_buy` T+1 и реестра); раскрываемые факты с URL,
      риски, ближайшие события и правила интерпретации `guardrails_ru`. Кнопка «Повторить загрузку карточки» повторяет запрос при сбое.
  - **Список счетов с русскими подписями и отключение механического эталона (27.12.2026):** в полосе счёта добавлен
    `<select id="account-select">` с понятными названиями («Paper-окно Sandbox (основное, сделок: 0)», «Тестовый прогон ISS LKOH-1
    (сделок: 10)», счета прогонов с последним днём сделок МСК). Данные приходят живьём из БД внутри **существующего**
    `GET /internal/v1/analytics/context` в поле `available_accounts` (`_build_available_accounts` в `analytics/service.py`;
    новых маршрутов нет — прежние 9 аналитических маршрутов). Перерисовка списка защищена сигнатурой `data-accs-sig`, чтобы
    автообновление 30 с не закрывало открытый `<select>`. По решению пользователя тестовые счета скрыты из списка: в `<select>` выводятся только счета с `kind === "WINDOW"` (основное paper-окно Sandbox; при отсутствии `WINDOW` в ответе сервера — запасной показ всех). Тестовые записи в БД физически не удаляются (append-only аудит), а лишь не показываются в выборе. Выбор пункта заполняет `#account-id` и `#daily-account-id` и вызывает
    тот же путь, что «Применить счёт». Слово «сервер» в подписях автора решений убрано из интерфейса: подход `DETERMINISTIC_RUBRIC`
    везде подписан «Эталонное правило SMA/RSI/объём (без ИИ)» (механический скрипт, его автоматическая запись на сервере выключена
    `RUN_DETERMINISTIC_RUBRIC=0` по решению пользователя — новые решения в Decision Track только от Kimi), а `KIMI_ANALYST` —
    «Мои решения Kimi». Также в unit-тесте passthrough исправлена проверка дефолтной даты для `timezone=UTC` на
    `datetime.now(UTC).date()` вместо локальной `date.today()` (устранён ночной флак `00:00–03:00 МСК` без ослабления проверки).
  3. **«Визуальные сигналы»** — прежний блок 1 со свечами, индикаторами и карточкой основания сигнала; из него кнопка перехода открывает
     вкладку «Реестр сделок» с серверным фильтром связанных сделок по `signal_id` (и chip сброса фильтра).
  4. **«Реестр сделок»** — прежний блок 2 (FIFO-циклы, PnL, комиссии, портфель и критерий paper, сверка проводок); из карточки сделки
     кнопки связанных сигналов открывают нужный сигнал на вкладке «Визуальные сигналы» без потери фильтра реестра.
- Вход в один клик через `scripts/ops/open_dashboard.ps1` / ярлык на рабочем столе использует одноразовый `#key=…` во фрагменте URL
  (не отправляется в HTTP-запросах и логах); синхронный `boot.js` (подключается до `defer`-скрипта `dashboard.js`, CSP `script-src 'self'`
  не меняется) сразу удаляет хеш через `history.replaceState` и пишет токен только в `sessionStorage`, а `consumeFragmentKey` в
  `dashboard.js` сохранён как резервный путь. Ответы API сжимаются `GZipMiddleware` (`minimum_size=1024`); автообновление раз в 30 с
  работает только при непустом токене и видимой вкладке, защищено от наложения запросов, запрашивает `/context?include_scanner_details=false`
  (без тяжёлых `indicators`/`plan_*`/`confluence`, с сохранением уже загруженных полей карточки и точечной догрузкой по
  `/internal/v1/analytics/market/scanner-item`) и перерисовывает деталь сценария только при изменении сигнатуры исхода. `fetch` в `apiGet`
  ограничен таймаутом 45 с (`AbortController`), обрыв JSON не приводит к молчаливому `null`, а показывает понятную ошибку сети.
- Все панели и новые контейнеры очищаются при «Очистить», при ошибках источника показывают явное состояние недоступности вместо прежних
  чисел; JS не использует `innerHTML`, `localStorage`, `eval`, `.style`. Статический тест `tests/api/test_dashboard_js_static.py`
  дополнительно проверяет отсутствие неопределённых JS-вызовов и неизвестных DOM ID на каждом прогоне pytest.

### Страница `/dashboard`: реализация первой версии

Статические файлы находятся в `src/moex_agent/api/static/` (`dashboard.html`, `dashboard.css`, `boot.js`, `dashboard.js`),
включены в wheel настройкой `force-include` в `pyproject.toml`. Маршруты `/dashboard` (и `/dashboard/`), `/dashboard/boot.js`,
`/dashboard/dashboard.js`, `/dashboard/dashboard.css` (и `/favicon.ico` → 204) — только `GET`, без параметров пути (нет path traversal). Статика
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
