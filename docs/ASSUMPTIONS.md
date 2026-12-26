# ASSUMPTIONS — Дефолты, тарифы, бюджеты и пакет уточнений Фазы 0

Дата фиксации: **2026-12-24** (Europe/Moscow). Все внешние факты с пометкой `verified: 2026-12-24`
реально проверены в этот день запросами/чтением первоисточника. Всё, что не подтверждено живым вызовом
или документом, помечено `TODO(VERIFY_...)` и не выдаётся за проверенный факт (правило §11 ТЗ v2).

Протокол §0 выполнен без блокировки: пакет ≤ 7 вопросов приведён ниже и продублирован в отчёте Фазы 0.
Поздний ответ человека на любой вопрос меняет этот файл и, при необходимости, порождает ADR
(ослабление лимитов/порогов — только человеком через ADR, `HumanAdrApproval` в `risk/limits.py`).

## 1. Прямое указание человека про капитал (переопределяет дефолт §0 ТЗ)

- ТЗ задаёт `CAPITAL = 1_000_000 ₽` по умолчанию, но **человек явно указал: «не привязывай определенный
  капитал, это продумаем позже»** — явное указание имеет приоритет («Дефолты действуют сразу, если человек
  явно не задал другое», §0).
- Реализовано: `Settings.capital_rub: Decimal | None = None`, `RiskLimits.capital_rub: null`
  (`config/risk_limits.yaml`). В коде нет литерала `1_000_000` как базы капитала.
- Все лимиты риска (`max_ticker=10%`, `max_sector=25%`, `min_free_cash=20%`, `max_order_notional=5%`,
  `risk_per_trade_max=0.75%`, `max_daily_loss=2%`, просадки 7%/10%, риск LLM ≤25%) — **доли от NAV/капитала**.
  Абсолютные рублёвые бюджеты и целые лоты вычисляются в рантайме от сверённого капитала счёта (equity/NAV из
  реконсиляции брокера) или из `capital_rub`, когда человек задаст его позже (не спрашиваем сумму капитала
  сейчас, чтобы не переспрашивать решённое).
- Лотность учитывается явно: цена 1 лота должна быть совместима с `max_ticker` от фактического капитала
  (§4, §10 Фаза 3). Тесты и property-тесты проверяются на разных капиталах, без привязки к 1 млн ₽.

## 2. Принятые дефолты (работают сразу)

| Параметр | Значение | Комментарий / проверка |
|---|---|---|
| `TRADING_ENV` | `paper` (по умолчанию в Settings и compose) | `live` стартует только через все 4 рубежа + `LIVE_TRADING_ACK` (`core/barriers.py`, тесты). |
| `BROKER` | `T_INVEST` (gRPC за `BrokerPort` / `ExecutionPort`) | `.proto` запинены на commit `3eaf23a25f598fe483c913184acdbd9132bc68d2` в `third_party/investapi/proto/` (verified 2026-12-24). |
| gRPC endpoints | Prod: `invest-public-api.tbank.ru:443` и legacy `invest-public-api.tinkoff.ru:443`; Sandbox: `sandbox-invest-public-api.tbank.ru:443` / `.tinkoff.ru:443` | В `grpc.md` на commit указан `.tinkoff.ru:443` (`verified: 2026-12-24`); оба `tbank.ru` и `tinkoff.ru` имени резолвятся в один IP `178.130.128.33` и доступны по TCP/443 (`verified: 2026-12-24`). Для `live` разрешены только prod-хосты из allowlist (`PROD_GRPC_ENDPOINTS`). |
| Токены | Типы: `Readonly`, `Full-access`, «на конкретный счёт» (readonly или full-access), `Sandbox` (`token.md`, verified 2026-12-24). Срок жизни 3 мес. с последнего использования; ошибка `40003`. Для `live` требуется full-access **на выделенный счёт** (`FULL_ACCESS_ACCOUNT_SCOPED`). | **IP-allowlist для токенов в `token.md` не описан** — не используем как меру защиты (`TODO(VERIFY_IP_ALLOWLIST)` в личном кабинете при выпуске токена в Фазе 3; защита строится на выделенном счёте и изоляции сети). |
| Счёт / квал | Обычный счёт ФЛ (`BROKERAGE`), `NON_QUAL`, `DEDICATED_ACCOUNT=True` | Ручные сделки на счёте робота запрещены, обнаруживаются сверкой (`reconcile_incidents.kind='EXTERNAL_TRADE'`, режим `HALT_NEW` в сервисе Фазы 1). `GetInfo` (`qual_status`, `qualified_for_work_with`, `tariff`) и `Account.access_level` (`users.proto` verified) используются для проверки профиля счёта на старте (рантайм Фаза 1). |
| `HORIZON` | `SWING_2_10D` | Базовая baseline — одна детерминированная гипотеза (реализация в Фазе 1; реестр гипотез в `strategies/registry.py` уже действует). |
| `UNIVERSE` | Топ-40 акций индекса Мосбиржи (`IMOEX`) по составу **на дату** (`effective_from/to`), `class_code` из спецификации (`TQBR` по умолчанию для основного режима акций — сверяется с `instrument_params_history`, не хардкодом без проверки справочника). | Бесплатный ISS **даёт** исторический состав и делистингованные бумаги (`verified: 2026-12-24`): `/iss/statistics/engines/stock/markets/index/analytics/IMOEX/tickers.json?date=2020-01-10` вернул 39 тикеров, включая позже делистингованные `FIVE` и `DSKY`; веса по дате — `.../analytics/IMOEX.json?date=...` (`TOTAL=44` строк на `tradingsession=1` на 2026-12-23, пагинация `start`/`PAGESIZE=20`). Сортировка топ-40 — по весу `weight` на дату состава (`TODO(VERIFY_DATA)` проверить в Фазе 1 исторический `available_ts` публикации индексных решений vs дату вступления в силу). |
| Сессии | Только `MAIN` (основная будней). `evening_session_enabled=False` (валидация запрещает `True`), `trade_weekends=False`. | Календарь ежедневно из ISS `/iss/engines/stock/calendars.json` (`timetable` + `dailytable`, где `dailytable` переопределяет конкретную дату — verified 2026-12-24) + брокер `TradingSchedules` (`TradingDay` поля аукционов, клирингов, `intervals` — `instruments.proto` verified) + `GetTradingStatus` (`SecurityTradingStatus` только `NORMAL_TRADING` для входов, не `DEALER_NORMAL_TRADING`). |
| `RISK` | `config/risk_limits.yaml` (`extra="forbid"`): `max_dd_kill=0.10`, `max_dd_warn=0.07`, `max_daily_loss=0.02`, `risk_per_trade_max=0.0075`, `gross_leverage_max=1.0`, `max_ticker=0.10`, `max_sector=0.25`, `min_free_cash=20%`, `max_go_usage=0.30`, `max_order_notional=0.05`, участие в объёме `≤5%` (по `session_profile`), `risk_rate_stress_mult=1.5`, `short_enabled=false`, LLM лимиты 3000 ₽/мес, 6 сигн./час, риск ≤25%. | Ослабление в YAML невозможно без `HumanAdrApproval` (`assert_config_change_permitted`, тесты). Жёсткие структурные рамки в Pydantic/Literal (`gross_leverage_max <= 1`, `llm_short_allowed: Literal[False]`, TTL ≤ 60 с и т.п.). |
| `AUTONOMY` | На реале дефолт `L2` (подтверждение человека TTL 60 с, одноразовое к хешу ордера). В коде/тестах по умолчанию проверяются и `L1` (только сигналы, вето на исполнение). `L3` для `LLM_AGENT` запрещён всегда. | Реализация L2 nonce: `risk/approvals.py` + таблица `autonomy_approvals` + атомарный `consume_approval_once` (протестировано на 6 параллельных потоках). |
| `INFRA` | MVP: Python 3.12 (`3.12.16` в контейнере, digest пин), `uv==0.14.0` (запинен в Dockerfile), PostgreSQL `16.16` (`postgres:16-bookworm@sha256:13549a9e...`), Parquet + DuckDB (аналитика истории в Фазе 1), Docker Compose (без K8s). | `pyproject.toml` + `uv.lock` зафиксированы. Grafana, `pgvector`, агенты LangGraph — Фаза 2 по §10. |
| `LLM_BUDGET` | `LLM_MONTHLY_BUDGET_RUB = 3000` (`llm.monthly_budget_rub = "3000"`). Исчерпание → стоп новых LLM-вызовов и LLM-сигналов; квант-стратегии и выходы открытых позиций продолжают работу. | Append-only таблица `llm_usage_ledger` создана в миграции Фазы 0 с индексом `(is_backtest, called_at)`; SQL-сумма месячного расхода с PIT фильтром `called_at <= t` протестирована (`test_llm_budget_ledger_monthly_sum_and_append_only`). |
| Quant gate | `config/quant_gate.yaml`: `IS Sharpe > 0`, `OOS Sharpe >= 1.0`, `OOS/IS >= 0.5`, `PSR >= 0.95`, `DSR >= 0.95`, lockbox 6–12 мес., embargo ≥ горизонт, `n_trials_source='experiment_trials'`. | Пороговое сравнение и правило «`IS <= 0` → REJECTED без деления» реализованы (`risk/quant_gate.py`); численный расчёт PSR/DSR по рядам доходностей и walk-forward раннер — Фаза 1 DoD №4 (формулы в `docs/validation.md`). |

## 3. Верифицированные тарифы Т-Банк Инвестиций (`verified_at: 2026-12-24`)

Источник: <https://www.tbank.ru/invest/tariffs/> (HTTP 200, прочитана карточная таблица «Подберите тариф для себя»
и FAQ страницы 2026-12-24). На странице указано «биржевая комиссия уже включена в брокерскую».

| Тариф | Комиссия за сделку с ценными бумагами (включая биржевую) | Абонентская плата в месяц | Примечания со страницы |
|---|---|---|---|
| `Инвестор` | `0,3%` | `0 ₽` («даже при пустом портфеле без сделок») | Назначается автоматически при открытии счёта; снять комиссию вне сделок нет. |
| `Трейдер` | `0,05%` («от 0,05%» в FAQ) | `390 ₽` («или 0 ₽, если на счетах от 1,5 млн ₽»; в FAQ также сказано: плата не списывается в месяцы без операций) | Выгоднее «Инвестора» при обороте > `150 000 ₽/мес` (порог указан в карточке). |
| `Premium` | `0,04%` («от 0,04%» в FAQ; для фьючерсов на странице указано «от 0,025%») | `2 990 ₽` («или 0 ₽, если на счетах больше 3 млн ₽») | Сервисное обслуживание / условия Premium. |

- Реальный тариф конкретного человека сейчас **неизвестен** (`GetInfo.tariff` будет читать живое значение при
  подключении, рантайм Фазы 1). Поэтому **дефолт модели издержек — консервативный `INVESTOR` (`0,3%`, `0 ₽/мес`)**
  как наихудший (наибольший) процент по акциям среди трёх карточек, чтобы бэктест не завышал Sharpe за счёт
  оптимистичного тарифа. Переход на `TRADER` (`0,05%` + абонплата активного месяца `390 ₽` с учётом льготного
  условия в конфиге) — только после подтверждения реального тарифа человеком и `verified_at` в профиле тарифа.
- Минимальная комиссия в ₽ за сделку на карточках не указана → `min_commission_rub=0` в проекте профиля с
  `TODO(VERIFY_TARIFF_DETAILS)` (проверить официальный тарифный PDF по ссылке «Детали тарифа» и
  <https://www.tbank.ru/invest/help/brokerage/account/get-bs/tariff/> — HTTP 200 verified 2026-12-24).
- Подтверждено из `faq_orders.md` (verified 2026-12-24): «комиссии берутся **за сделки, а не за поручение**».
  Дробление ордера для обхода лимита стоимости > 30 млн ₽ (`token.md`/`head-orders.md` verified) **запрещено**:
  у нас reject + алерт человеку (при `max_order_notional=5%` лимит стоимости недостижим на обычных капиталах).
- Налоги: конкретные ставки НДФЛ/льгот/ИИС-3 не хардкодятся в коде. Ссылка на НК РФ ч. 2 проверена:
  <https://www.consultant.ru/document/cons_doc_LAW_28165/> (HTTP 200, заголовок «Налоговый кодекс Российской
  Федерации часть 2», verified 2026-12-24) и сайт ФНС <https://www.nalog.gov.ru/> (HTTP 200, verified 2026-12-24).
  Обновление 2026-12-25 (закрытие `TODO(VERIFY_TAX)` — ADR-0013): ставки, пороги, правила FIFO/переноса убытков, ЛДВ и
  ИИС/ИИС-3 вынесены в версионированный `config/tax_rules.yaml` (`version: 1`, `verified_at: 2026-12-25`, `law_ref` и
  URL источников по статьям НК РФ внутри YAML). Верифицированы по тексту закона: шкала п. 1.1 ст. 224 (2025–2026: 13%
  до 2,4 млн ₽, далее 15%) и шкала с `2027-01-01` по принятому ФЗ от 30.11.2026 № 363-ФЗ (13/15/18/20/22% с порогами
  2,4/5/20/50 млн ₽); нерезиденты 30% ЦБ и 15% дивиденды российских организаций; ЛДВ строго `> 3` лет с лимитом
  `Кцб * 3 000 000 ₽` и запретом после ИИС; сроки ИИС-3 по годам открытия (5…10 лет) и лимиты 400 000 ₽ взноса / 30 млн ₽
  совокупного дохода. Годы до 2025 без верифицированной шкалы отклоняются fail-closed (`TAX_SCHEDULE_NOT_VERIFIED_FOR_YEAR`).

## 4. Календарь, сессии и режимные факты Мосбиржи (проверены 2026-12-24 на moex.com)

- Торги акциями в выходные запущены **с 1 марта 2025**: <https://www.moex.com/n96012>.
- Срочный рынок в выходные — **с 16 августа 2025**: <https://www.moex.com/n103429> (там же: средняя доля объёма
  выходных за год ~3,8% от объёма основной сессии по срочке — ликвидность кратно ниже).
- Облигации в выходные — **с 28 марта 2026** (09:50–19:00 мск, дополнительная сессия выходного дня, ДСВД):
  <https://www.moex.com/n97513>, итоги первых торгов 28–29.03.2026: <https://www.moex.com/n98850>; с 13.04.2026
  полная синхронизация списков облигаций между основной/утренней/вечерней/выходной сессиями: <https://www.moex.com/n99249>.
- Расписание торгов 2026 и ДСВД: <https://www.moex.com/n96571> — ДСВД идёт с **09:50 до 19:00 мск**, является
  **частью следующего за выходным торгового дня** (поэтому в схеме БД разведены `calendar_date` и
  `trade_session_date`, как и колонка `TRADE_SESSION_DATE` в ISS `history`); явно перечислены выходные 2026,
  в которые торги НЕ проводятся (3–4 и 10–11 января, 14–15 февраля, 7–8 и 21–22 марта, 9–10 мая, 20–21 июня,
  1–2 и 15–16 августа, 12–13 сентября, 24–25 октября, 5–6 декабря). Это прямое доказательство запрета правила
  «сб/вс = торгуем».
- Изменение лимита отклонения цены в ДСВД с 26.04.2025 (к последней текущей цене предыдущего дня, VWAP 10 мин):
  <https://www.moex.com/n89728>.
- С **13 июня 2024** после санкций США против Группы «Мосбиржа» на MOEX не проводятся торги валютными парами с
  USD и EUR, а на фондовом/денежном/СПФИ рынках исключены инструменты с расчётами в USD/EUR:
  <https://www.moex.com/n70156>. Поэтому валютный фактор рубля — `CNY/RUB` (расписание валютного рынка MOEX),
  а курс ЦБ USD/RUB и EUR/RUB берётся по `available_ts` публикации ЦБ и `effective_from` вступления в силу.
- Ограничения `NON_QUAL` реально меняются во времени (пример: с 03.01.2025 ограничения по иностранным бумагам
  по Указанию ЦБ № 6885-У — <https://www.moex.com/n75851>): маркировка и списки проверяются на дату из
  спецификации брокера/биржи (`requires_qualification`, `STATUS` в ISS — на 2026-12-24 у SBER `STATUS='A'`,
  `LOTSIZE=1`, `MINSTEP=0.01`, `CURRENCYID='SUR'`, `SETTLEDATE='2026-12-25'` — verified fixture).
- У брокера T-Invest также есть **внутриброкерские** внебиржевые режимы выходного дня (`weekend.md` verified):
  площадки `MOEX_WEEKEND` и `MOEX_EVENING_WEEKEND` с `weekendFlag=true`, статус `DEALER_NORMAL_TRADING`,
  стакан дилера (`ORDERBOOK_TYPE_DEALER`), 10:00–19:00 мск, без рыночных и FOK заявок, без стоп-заявок, без ИИС.
  **Это НЕ биржевая сессия MOEX.** Наши поля `venue`/`venue_kind` (`EXCHANGE` vs `DEALER`) и
  `allow_dealer_venue=False` разделяют их строго.

## 5. Пакет вопросов (≤ 7) «Параметр | Дефолт | Что меняет» — без блокировки работы

Капитал, брокера, горизонт, `NON_QUAL` и автономию повторно не переспрашиваем сверх принятого дефолта ТЗ/директивы;
вопросы ниже — только об открытых деталях, которые полезно подтвердить до Фазы 1/2:

| Параметр | Дефолт | Что меняет |
|---|---|---|
| 1. `TARIFF_PROFILE` (тариф для модели издержек до чтения `GetInfo.tariff`) | Консервативный `INVESTOR` (`0,3%` сделки, `0 ₽/мес`, `min_rub` до сверки PDF) | Смена на реальный `TRADER` (`0,05%`, `390 ₽` в активный месяц) или `PREMIUM` меняет чистые доходности сигналов, Sharpe и квант-гейт при высоком обороте; учитываются также пороги бесплатной абонплаты. Не снижает риск-лимиты. |
| 2. `UNIVERSE_TOP_N_METHOD` (как выбирать 40 бумаг из состава IMOEX, если их 44) | Топ-40 по весу `weight` из ISS `analytics` на дату состава (сортировка устойчивая с тай-брейком по `ticker`), `class_code=TQBR` (проверка справочником) | Смена на ADTV-20d меняет ликвидность портфеля и концентрацию в крупных капитализациях; при смене требуется пересчёт валидации (новый `n_trials` семейства универсума). |
| 3. `CASH_YIELD_SOURCE` (доходность свободного кэша для NAV и бенчмарка «денежный рынок») | RUSFAR (денежный рынок MOEX, ISS RUSFAR — поле подтверждено 2026-12-25: исторический ряд `history.CLOSE` (`SECID=RUSFAR`, `BOARDID=MMIX`), текущее — `marketdata.CURRENTVALUE` на `MMIX`) в `%` годовых (`unit='PERCENT_ANNUAL'`, `macro_observations.series_code='RUSFAR'`) с haircut `0` б.п.; реализован расчёт `data/benchmarks.py::rusfar_cash_yield` (PIT-ставка на каждый календарный день окна, ACT/365; при пропуске хотя бы одного дня `available=False`, `yield_rub=None`). В портфеле `/portfolio` выводится `cash_yield_rusfar_rub` как **справочный бенчмарк** с `included_in_cash_ledger=False` (никогда не проводка кассы и не прибавляется к NAV — реальный доход кэша брокера приходит только реальными проводками `cash_ledger`); бенчмарки — **MCFTR И денежный рынок** | Изменение haircut/источника на ставку ЦБ меняет доходность кэшевой подушки (`min_free_cash=20%`) и пороговую планку бенчмарка денежного рынка; альфа стратегии оценивается поверх этого бенчмарка и с единой rf для Sharpe. |
| 4. `RISK_FREE_RATE_FOR_SHARPE` (единая ставка для Sharpe) | В портфеле для дневного unitized NAV задаётся `risk_free_rate_annual` в `config/paper_acceptance.yaml` (зафиксировано `"0"` годовых, файл `version: 1` с `verified_at`, правила и окна минимальной длины ряда там же); в валидационном раннере IS/OOS используется неаннуализированный `sharpe_ratio` с явным `risk_free_per_period = 0` (конвенция `backtest/runner.py`, подписана в отчёте) | Изменение ставки смещает численность Sharpe/PSR/DSR одинаково для сравниваемых вариантов; смена после старта окна запрещена без ADR и перезапуска с новым `n_trials` и новым окном paper. |
| 5. `STRESS_STOPLOSS_DISTANCE` (как задавать `invalidation_price`/`stop_distance` для baseline swing) | Множитель ATR (дефолт `2 * ATR(14)` на дневных total-return OHLC с пересчётом стопа в сырые цены — параметр `ATR_STOP_MULT=2.0`; гипотеза зафиксирована в `strategies/baseline.py`) | Размерность сайзинга: `qty_lots = floor(risk_budget_rub / (stop_distance_rub_per_share * lot_size))`, затем ограничение капами риска, notional/ticker/sector, свободного кэша, gross и участия в объёме. Любое изменение множителя — новый триал в `experiment_trials` с ростом `n_trials`. |
| 6. `FUNDS_SUFFICIENCY_THRESHOLD` (порог достаточности средств для маржинального запаса §7.5) | `broker_force_close_sufficiency_ratio = null` (fail-closed: маржинальные покупки запрещены, `gross_leverage<=1.0`, `confirm_margin_trade=false`) | После верификации шкалы `GetMarginAttributes.funds_sufficiency_level` и порогов брокера по <https://www.tbank.ru/invest/help/brokerage/account/margin/about/> человек фиксирует порог в ADR; до этого система сознательно не торгует с плечом даже при включённой у брокера марже. |
| 7. `BROKER_AUX_SIGNAL_FEEDS` (внешние сигналы/прогнозы брокера `SignalService`, `GetConsensusForecasts`, `GetInsiderDeals` в информационное поле) | Читать в режиме read-only аналитики и накопления истории (`available_ts=ingested_ts` или `disclosure_date` для инсайдерских сделок); **не** использовать для прямой генерации ордеров и **не** использовать в ретроспективном бэктесте до накопленной истории (нет исторических снимков без look-ahead) | Включение их как входных фич накопленного периода возможно только после накопления живой PIT-истории или получения лицензированной истории с датами публикации; включается отдельным ADR Фазы 2 с квант-гейтом победы над baseline. |

## 6. Прямое указание человека про будущий пользовательский интерфейс (2026-12-25)

Человек поручил продолжить реализацию ТЗ и дополнительно поставил требование: в дальнейшем необходимо создать
визуальную страницу с **двумя визуальными блоками** — «Визуальные сигналы» и «Реестр с аналитикой сделок».
Это обязательный продуктовый контур, не заменяющий Telegram L1/L2 и не добавляющий кнопки торговли на страницу.
Полная спецификация двух блоков, их источников, инвариантов PnL и приёмочных проверок зафиксирована в
[`UI_REQUIREMENTS.md`](UI_REQUIREMENTS.md). Интерфейс не реализуется на демонстрационных данных и не выдаётся за
часть завершённой Фазы 1.

Обновление 2026-12-25: реализованы **серверный read-only контур данных и первая версия самой страницы по адресу
`/dashboard`** с двумя блоками — «Визуальные сигналы» и «Реестр с аналитикой сделок». Работают 7 защищённых
`GET`-маршрутов `/internal/v1/analytics/...` (реестр сигналов и сквозная цепочка, логические FIFO-сделки и детализация
fills, серия raw/`TOTAL_RETURN` с индикаторами baseline, контекст kill-switch/reconcile/свежести, портфельная касса и
критерий `CODE_READY_WAITING_LIVE_TIME`), агрегация на сервере в снапшоте `REPEATABLE READ READ ONLY` с серверным
`as_of`. Страница только для чтения, без демо-подмены данных и без торговых кнопок, с вводом `X-API-Key` на странице
(`sessionStorage`) и строгим CSP. Правила зафиксированы в
[ADR-0011](adr/0011-readonly-analytics-registry-and-server-aggregation.md). Добавлены доменный Outcome Engine
(`analytics/outcomes.py`, расчёт append-only `signal_outcomes` только после `horizon_end` по PIT-барам), paper-сессия
на PostgreSQL через настоящие EMS/WAL/L2/леджер (`execution/paper_session.py`, `execution/paper_db.py`) и CLI
`scripts/run_paper_replay.py` для воспроизводимого наполнения выделенного счёта — правила в
[ADR-0012](adr/0012-outcome-engine-and-postgres-paper-session.md). Проверена неизменённым DoD на живом
PostgreSQL 16.15 и браузерными прогонами в headless Chrome (актуальные точные счётчики финального DoD и браузерной
проверки после пакетов ADR-0013…0015 — в `KNOWN_LIMITATIONS.md` и `README.md`; базис до этих пакетов был 380 passed и
16/16 браузерных сценариев).

Обновление 2026-12-25 (пакеты ADR-0013, ADR-0014 и ADR-0015): в `/portfolio` и на странице `/dashboard` теперь работают
дневной unitized NAV с точной юнитизацией внешних потоков, `maxdd_unit_nav`/`sharpe_unit_nav` по полному ряду с порогами
из `config/paper_acceptance.yaml` (`None` с причиной при неполном/коротком ряде), бенчмарк MCFTR (в портфеле и в исходах
`signal_outcomes.benchmark_mcftr_return_bps`), справочный доход кэша RUSFAR и расчёт TCA с заранее заданным порогом
`tca_max_mean_abs_deviation_bps` в `paper_acceptance.yaml` (`tca_complete=False` и `tca_within_threshold=null` при
неполном PIT-покрытии). В `/context` подключена персистентная телеметрия из `audit_log` (`event_type='runtime_health_snapshot'`):
пороги свежести в `PostgresAnalyticsService` — `telemetry_stale_after_seconds=30` и `telemetry_max_quote_age_ms=1000` мс;
`healthy_confirmed=True` и зелёный бейдж выставляются только на свежем снапшоте при `NORMAL` kill-switch, нуле нерешённых
инцидентов, подтверждённой чистой сверке, наличии бара, `orderbook_consistent=True`, статусе `READY` и свежей котировке;
устаревший снапшот даёт `DATA_PRESENT_TELEMETRY_STALE` и `null` в живых полях. Параметры воспроизводимости данных:
`risk_free_rate_annual="0"`, окна ADV/sigma 20 дневных `1d` баров, `model_impact_y="1.0"`, `model_liquidity_haircut="0.5"`,
тариф модели `INVESTOR` `0.003` (`verified_at: 2026-12-24`), `haircut_bps` RUSFAR = `0` (в коде `rusfar_cash_yield` параметр
по умолчанию `Decimal("0")`, в портфеле `rusfar_haircut_bps = Decimal("0")`). Налоги НК РФ считаются движком
`execution/taxes.py` по `config/tax_rules.yaml` отдельно от строк реестра (внутри строк циклов `/trades` налоги/дивиденды
по-прежнему не вычитаются — `net_pnl_scope` подписан явно; при не-`TRADE` проводках в `position_ledger` реестр остаётся
fail-closed `NON_TRADE_POSITION_POSTINGS_UNSUPPORTED`).

## 7. Особенности локального окружения сборки (подтверждены запусками)

- На хосте корпоративная TLS-инспекция: корневой сертификат `CN=RU KMZ Proxy Root, O=KMZ, OU=UB, S=Moscow, C=RU`
  (SHA-1 thumbprint `EFD954F9AF9B0F22AA12C50B01D67F24ACA57B0E`) присутствует в доверенном хранилище Windows
  `LocalMachine\Root` (проверено через .NET `X509Chain`). Публичный сертификат (не секрет, без закрытого ключа)
  сохранён в `infra/certs/corporate-root-EFD954F9AF9B0F22.crt` и встроен в Docker-образ через
  `update-ca-certificates` с `SSL_CERT_FILE`, `PIP_CERT` и `UV_SYSTEM_CERTS=1` / `UV_TLS_CA_STORE=system`.
  Уточнение по фактическим прогонам `uv 0.14.0` на этой Windows-машине (2026-12-25, установка `pyarrow`/`duckdb`):
  комбинация `UV_SYSTEM_CERTS=1` + `SSL_CERT_FILE` на один корневой `.crt` давала `invalid peer certificate: UnknownIssuer`
  в rustls (цепочка с промежуточными сертификатами корпоративного прокси не собиралась из одного корневого файла), тогда как
  `UV_NATIVE_TLS=1` (переключение `uv` на системный нативный TLS-стек Schannel Windows с хранилищем `LocalMachine\Root`)
  успешно выполнил и `uv lock`, и `uv pip install pyarrow duckdb` с **полной проверкой сертификатов**.
  **Проверка TLS остаётся включённой везде** (`CERT_REQUIRED`, без `--trusted-host` и без `verify=False`). Скрипт
  воспроизведения `scripts/export_corporate_ca.ps1` запущен и проверен на идемпотентность (идентичный SHA-256 файла).
- На Windows-хосте `curl` schannel требовал `--ssl-no-revoke` для ручных curl-проверок (корпоративные CRL/OCSP не
  доступны напрямую); Python `urllib` и контейнерный OpenSSL с корневым CA работают с полной проверкой. В коде Python нет
  `verify=False`.
- **Живой ISS MOEX (`iss.moex.com`) и T-Invest Sandbox на этом хосте используют цепочку НУЦ Минцифры (`Russian Trusted Root CA` → `Russian Trusted Sub CA`)**: у системного Schannel этого ПК нет корня НУЦ в хранилище Root (`SEC_E_UNTRUSTED_ROOT (0x80090325)` / `WINDOWS_CHAIN_BUILD_OK=False`), а встроенный `roots.pem` gRPC его тоже не содержит (`CERTIFICATE_VERIFY_FAILED: self signed certificate in certificate chain`). Проверка TLS **не отключалась** (`verify=False` / `-k` / `insecure_channel` не применялись). Вместо этого корень НУЦ РФ закреплён в коде по SHA-256 отпечатку (`RUSSIAN_TRUSTED_ROOT_SHA256 = D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31`, SHA-1 `8FF915CCAB7BC16F8C5C8099D53E0E115B3AEC2F`, сверен по независимым публичным источникам и с живой цепочкой) и добавляется к системным корням ОС только после проверки пина (`pinned_root_certificate_pem` / `default_grpc_root_certificates` в `brokers/tinvest/transport.py`; PEM в `infra/certs/russian-trusted-root-ca.crt`). Для `httpx`/ISS передаётся `ssl.SSLContext` (`create_default_context()` + `load_default_certs` + `load_verify_locations(cadata=<проверенный PEM>)` с `CERT_REQUIRED` и `check_hostname=True`). С этим набором корней живой `https://iss.moex.com/iss/engines/stock/calendars.json` вернул HTTP 200 с полной проверкой цепочки и имени хоста, а `GrpcAioTransport` к `sandbox-invest-public-api.tbank.ru:443` успешно выполнил реальные RPC (`GetSandboxAccounts`, `OpenSandboxAccount`, `SandboxPayIn`, `PostSandboxOrder`, `CancelSandboxOrder` — см. ADR-0016).
