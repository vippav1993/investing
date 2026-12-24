# ADR-0005 — Автономия L1/L2/L3, kill-switch и персистентность аварийных режимов

- Статус: Принято (Фаза 0, 2026-12-24)
- Контекст: §0, §5, §7 и §8 ТЗ v2. Платформа рекомендует вход/выход и сопровождает сделки, но человек управляет
  уровнем самостоятельности и обладает абсолютным правом остановки. Рестарт контейнеров или сервера никогда
  не должен «лечить» kill-switch или давать право на «догоняние» пропущенных сигналов.

## 1. Уровни автономии (L1 / L2 / L3) и их техническое закрепление

| Уровень | Смысл | Где закреплён в коде/БД уже в Фазе 0 |
|---|---|---|
| **`L1`** | Только сигналы и аналитика для человека. Исполнение (создание заявок на рынке) запрещено — человек торгует руками на **своём отдельном** счёте, если хочет, либо просто наблюдает. | `RiskDecision` Pydantic валидатор (`approved=True` при `autonomy=L1` бросает `ValidationError`, протестировано); DB-триггер `enforce_order_intent_approved_risk` отклоняет `order_intents` со ссылкой на `risk_decisions.autonomy='L1'` (протестировано на PostgreSQL); в `LlmProposal` контексте `L1` штатно пропускает только сам `Signal`. |
| **`L2`** | Квант-стратегия/агент предлагает ордер, но он выставляется только после явного подтверждения человека в Telegram (whitelist `user_id`+`chat_id`), с одноразовой кнопкой nonce, TTL **60 секунд** и привязкой к хешу конкретного ордера. **Дефолт автономии для реального контура по §0** (`Settings.autonomy = L2`, внутри самих проверок `L1` всегда доступен как режим только сигналов). | `risk/approvals.py` (`compute_order_approval_hash`, `validate_approval_grant`, атомарный `consume_approval_once`), таблица `autonomy_approvals` с DB CHECK `expires_at - created_at <= interval '60 seconds'`, `nonce` UUID PK, `used_at`, `order_hash` (`64 hex`). |
| **`L3`** | Полный автопилот без кнопки подтверждения на каждую сделку — **только Фаза 3+**, только для `source != LLM_AGENT`, только при `kill_switch=NORMAL`, выполненных предусловиях canary (§10: ADMITTED lockbox + живой paper ≥ 4 недель и ≥ 30 сделок, потом canary `L2` ≥ 4 недель и ≥ 30 реальных закрытых сделок) и письменной команде человека. | `validate_llm_proposal` возвращает `LLM_L3_FORBIDDEN` при `autonomy == L3` для любого LLM (протестировано); `check_startup_barriers` не допускает старт в `LIVE` сразу в `L3` (только `L1` или `L2` — код `B4_AUTONOMY_L3_NOT_AT_LIVE_START`, протестировано). |

Переходы автономии `L1 → L2 → L3` — только по явной команде человека и через `audit_log` (кто, когда, с какого
`user_id`/`chat_id` в whitelist). Никакой агент не может поменять `Settings.autonomy` или лимиты через текст.

### Точная привязка одобрения L2 к ордеру

Хеш подтверждения (`risk/approvals.py`, протестирован):
`SHA-256` над каноническим JSON со всеми шестью полями из §7.1:
`instrument_uid`, `direction`, `qty_lots`, `limit_price` (нормализованная строка `Decimal` без потери смысла:
`Decimal("300.00")` и `Decimal("300")` дают один и тот же `format(value.normalize(), "f")`, но `"300.01"`
даёт другой хеш — тест), `account_id`, `signal_id`. Сравнение хешей — через `hmac.compare_digest`.

Правила одобрения (`validate_approval_grant`, каждый случай имеет `rule_code` и тест):
1. `grant.user_id == expected_user_id` — иначе `TG_USER_NOT_WHITELISTED` (защита от чужого Telegram аккаунта,
   нажавшего пересланную кнопку).
2. `grant.chat_id == expected_chat_id` — иначе `TG_CHAT_NOT_WHITELISTED` (защита от нажатия в чужой группе).
3. `grant.used_at IS NULL` — иначе `APPROVAL_ALREADY_USED` (одноразовость).
4. `0 < expires_at - created_at <= 60 s` — иначе `APPROVAL_TTL_INVALID` (нельзя подсунуть запись в БД с TTL
   на час — дополнительно дублируется DB CHECK на таблице `autonomy_approvals`).
5. `now < expires_at` (строго `now <` — на ровно 60-й секунде уже просрочено) — иначе `APPROVAL_EXPIRED`.
   Замеры сравнения `now` берутся из монотонной проверки elapsed времени с момента создания nonce на одном
   хосте в Фазе 1 (`ClockPort` wall UTC хранится в БД для аудита, а решение «60 с истекли» проверяется по
   монотонному `mono_ns` процесса-владельца TTL или по серверному времени БД внутри одной транзакции
   `clock_timestamp()` — при выборе одной точки отсчёта, задокументировано в сервисе Фазы 1; защита от скачка
   wall clock назад на хосте: `now` сравнивается и с `created_at + 60s` по серверному UTC часам БД, поэтому
   перевод часов локального Python-процесса назад не продлит срок кнопки).
6. `order_hash == expected_order_hash` (вычисленному риск-ядром для фактического ордера с конкретными
   `qty_lots`, `limit_price`, `account_id`) — иначе `APPROVAL_HASH_MISMATCH`. Если человек подтвердил 5 лотов
   по 300.00, а рынок ушёл и риск-ядро хочет поменять цену или лоты — нужно **новое** подтверждение человека
   (старое к старому хешу не подходит; EMS `limit-chase` внутри потолка `max_entry_price` в `REDUCE_ONLY` —
   отдельный безопасный путь только снижения риска, см. ниже).

**Атомарность и защита от атаки на сжигание чужого nonce:**
Функция `consume_approval_once` выполняет в одной SQL-операции:
`UPDATE autonomy_approvals SET used_at = :now WHERE nonce=:nonce AND user_id=:user_id AND chat_id=:chat_id AND order_hash=:order_hash AND used_at IS NULL AND expires_at > :now AND (expires_at - created_at) <= interval '60 seconds' RETURNING nonce`.
- Обычный `SELECT` + последующий `UPDATE` допускали бы гонку двух кликов; наш `UPDATE ... WHERE` захватывает
  блокировку строки атомарно — проверено интеграционным тестом с **6 параллельными потоками** на отдельных
  соединениях PostgreSQL: ровно **1 `True` и 5 `False`** (`test_wal_and_atomic_consume_approval_with_concurrency_race`).
- Чужой `user_id` или неверный `order_hash` не подходят под `WHERE` — строка **не** обновляется и `used_at`
  остаётся `NULL` (злоумышленник не может «сжечь» чужую кнопку заранее зная только `nonce`, и не сможет вызвать
  лишний запрос без валидных параметров): проверено `test_approval_attacker_wrong_hash_cannot_burn_nonce`.
- На стороне Telegram подтверждение считается принятым только после успешного COMMIT этого UPDATE (и только
  при повторной проверке `kill_switch=NORMAL` перед постановкой ордера в OMS).

## 2. Kill-switch: 4 режима, триггеры, переходы и запрет деградации защиты

Режимы (`KillSwitchMode`): `NORMAL`, `HALT_NEW`, `CANCEL_ONLY`, `REDUCE_ONLY`.
Чистые правила переходов реализованы в `risk/kill_switch.py` (`KillSwitchSnapshot`, `apply_kill_switch_trigger`,
`escalate_cancel_only_to_reduce_only`, `reset_kill_switch`, `allows_new_order_in_mode`, `allows_cancel_in_mode`,
`compute_max_closing_lots`) и покрыты тестами `tests/risk/test_kill_switch.py`.

### Действия режимов по сделкам (`allows_new_order_in_mode`)

- `NORMAL`: новые входы (`OPEN`) и выходы (`CLOSE`) разрешены (при прохождении всех остальных проверок риска).
- `HALT_NEW`: новые входы запрещены, разрешены только **снижающие риск** выходы (`CLOSE`); на уровне политики
  исходящих заявок MVP ограничиваем их лимитными заявками (`LIMIT`).
- `CANCEL_ONLY` = `HALT_NEW` + троттлированная отмена всех открытых заявок (по §7 «`HALT_NEW` + троттлированная
  отмена открытых заявок»): сохраняет запрет новых входов и разрешение риск-снижающих лимитных выходов, а сверх
  этого активно отменяет стоящие заявки в списке журнала/стрима с ограничением частоты отмен через token-bucket
  (механизм отмен на стороне OMS/EMS — Фаза 1, список отменяемых заявок берётся из нашего журнала `orders`/`order_events`
  и сверяется со стримом `OrderStateStream`/`GetOrders`). *Толкование формулировки §7 «CANCEL_ONLY = HALT_NEW +
  отмена открытых заявок» задокументировано здесь явно:* снижающие риск выходы позиции не блокируются, но
  спам новых ордеров отсутствует — отмена и снижение идут под общим лимитом квот `BrokerApiQuotas`.
- `REDUCE_ONLY`: только снижающие риск заявки (`CLOSE`) **лимитными с ценовым колларом** (limit-chase с
  потолком отступа от текущего bid/ask — `max_price_deviation_bps` и потолок/пол `max_entry_price`/`min_entry_price`),
  **никогда слепым market** (`OrderTypeKind.LIMIT` обязателен в `allows_new_order_in_mode`, тест).
  Перед выставлением закрывающей заявки вызывается `compute_max_closing_lots(position_qty_lots,
  pending_close_qty_lots)` = `max(0, abs(position_qty_lots) - max(0, pending_close_qty_lots))`:
  учитываются **уже стоящие закрывающие заявки** (включая pending/активные и `REPLACING`), поэтому невозможно
  «перезакрыть» позицию в обратную сторону и случайно открыть новый шорт/лонг от закрытия (`Hypothesis`
  проверяет `0 <= q <= abs(position)` на тысячах комбинаций).

### Триггеры и отображение (`apply_kill_switch_trigger`)

- **Технические триггеры (`TECH_*`) → `HALT_NEW` с `trigger_class='TECHNICAL'`** (множество `TECH_HALT_TRIGGERS`):
  `TECH_STREAM_STALE` (разрыв/устаревание стрима рынка или заявок в сессию — для точного кода причины можно
  использовать специализированные `TECH_MARKET_DATA_STALE` и `TECH_ORDERS_STREAM_STALE`, все три входят в
  множество), `TECH_RECONCILE_MISMATCH` (расхождение сверки сверх допуска — в YAML
  `reconcile_position_tolerance_lots = 0` и `reconcile_cash_tolerance_rub = 0.01` только на копеечное
  округление комиссий), `TECH_REJECT_STREAK` (серия reject'ов API выше YAML `max_reject_streak = 5`),
  `TECH_LATENCY_BUDGET` (латентность пути ордера выше бюджета `order_path_latency_budget_ms = 1000`),
  `TECH_AUDIT_DISK_FAILURE` (сбой записи аудита/диска — §7 требует стоп новых заявок), `TECH_CLOCK_NTP_JUMP`
  (сдвиг NTP-часов сверх `ntp_max_offset_ms = 100`).
  - Повторные технические триггеры, пока уже стоит `HALT_NEW`, **не сдвигают `triggered_at` и `cooldown_until`
    дальше вперёд** — иначе постоянно приходящие stale-тики никогда бы не дали системе выйти из cooldown.
    Проверено тестом `test_escalation_and_non_deescalation_rules`.
  - Записывается `cooldown_until = triggered_at + tech_cooldown_minutes` (`>= 15` минут — проверяется и
    аргументом, и полем Pydantic `ge=15` в `RiskLimits`, и YAML).
- **Просадки по unitized NAV (`LOSS_OR_DD`):**
  - `max_dd_warn` (7%) — триггер `RISK_DD_WARN` → **`HALT_NEW`** + алерт человеку (`trigger_class='LOSS_OR_DD'`,
    без автоматического cooldown — сброс только человеком!).
  - `max_daily_loss` (2%) — `RISK_DAILY_LOSS` и `max_dd_kill` (10%) — `RISK_DD_KILL` → сначала **`CANCEL_ONLY`**
    (`trigger_class='LOSS_OR_DD'`), затем штатный переход `escalate_cancel_only_to_reduce_only` (после запуска
    троттлированных отмен и подтверждения снятия открытых заявок — сигнал от сервиса отмен в Фазе 1) →
    **`REDUCE_ONLY`** + алерт. Просадки и дневной убыток считаются на **unitized NAV** (поправка на ввод/вывод
    денежных средств — ADR-0006), а не на сыром остатке кассы, чтобы вывод денег не «срабатывал как убыток 2%»,
    а пополнение не сбрасывало просадку.
- **Ручные триггеры человека (`HUMAN_*`)** (`trigger_class='HUMAN'`): `HUMAN_HALT_NEW`, `HUMAN_CANCEL_ONLY`,
  `HUMAN_REDUCE_ONLY`.
- **Порядок силы и анти-ослабление (`_escalate` монотонность по защите):**
  - Из `REDUCE_ONLY` любой рыночный/автоматический триггер оставляет режим `REDUCE_ONLY` (`return current` — тест).
  - Из `CANCEL_ONLY` технический триггер или `HUMAN_HALT_NEW` режим **не ослабляет** (остаётся `CANCEL_ONLY`);
    убыток/риск-триггер внутри `CANCEL_ONLY` тоже не понижает режим; переход из `CANCEL_ONLY` в `REDUCE_ONLY`
    происходит только через явную функцию эскалации (после отмен) или явную человеческую команду
    `HUMAN_REDUCE_ONLY`.
  - Из `HALT_NEW` новый триггер убытка (`RISK_DAILY_LOSS`/`RISK_DD_KILL`) повышает защиту до `CANCEL_ONLY`
    (`trigger_class` становится `LOSS_OR_DD`, что впоследствии потребует именно человека для сброса).
  - Неизвестный код триггера отвергается ошибкой `KS_UNKNOWN_TRIGGER` (никакого молчаливого игнорирования
    непонятного сигнала тревоги).

### Планка, аукцион, остановка торгов и `EXIT_BLOCKED_BY_MARKET`

При срабатывании `REDUCE_ONLY`/`CANCEL_ONLY` рынок может находиться на **планке**, в дискретном аукционе или в
приостановке торгов. Правило §7 (вшивается в EMS Фазы 1, контракт состояния здесь):
- Не ставить заявку по цене, заведомо вне планки (`check_order_execution_constraints` режет такие цены
  `PRICE_ABOVE_LIMIT_UP`/`PRICE_BELOW_LIMIT_DOWN`/`PRICE_BAND_INVERTED` и ошибку брокера `30099`), не штурмовать
  API заявками каждую секунду и не пытаться «снять лимитку рыночной» там, где рыночные запрещены (выходные
  дилерские сессии, запрет `30099`/режим торгов).
- Если выход технически невозможен из-за рынка (нет встречного объёма, планка, аукцион, `BREAK_IN_TRADING`,
  `DISCRETE_AUCTION`), система выставляет позиции машинный флаг причины `EXIT_BLOCKED_BY_MARKET` (в `order_events.reason_code`
  / алерте и карточке эскалации; в Phase 1 поле события/алерта — отдельного изменения схемы не требуется, т.к.
  `reason_code` в `order_events` и `trigger_code` в `kill_switch_events` уже `TEXT` и индексируется по времени)
  и эскалирует человеку: `instrument_uid`, `ticker`, размер позиции, текущий bid/ask/стакан (и его
  `orderbook_consistent`), планки `limit_up`/`limit_down`, код состояния биржи `SecurityTradingStatus`,
  текущий `kill_switch` и рекомендацию действия. Повторные попытки выхода выполняются троттлированным
  расписанием EMS (не циклом вплотную) и пересмотром ценового коллара в рамках разрешённого режима, с алертом
  при изменении стакана/снятии планки. Все неисполненные заявки на планке не тратят лимит ордеров на шторм.

## 3. Персистентность kill-switch и правила сброса (никакого «рестарт сбросил стоп»)

- Состояние хранится в таблице `kill_switch_state` — одна синглтон-строка с `id INTEGER PRIMARY KEY CHECK (id = 1)`,
  полями `mode` (CHECK 4 значений), `trigger_class` (CHECK), `trigger_code`, `triggered_at`, `cooldown_until`,
  `last_reconcile_clean_at`, `acknowledged_by`, `limits_sha256`, `state_version BIGINT` (монотонный счётчик
  версии для optimistic concurrency при параллельных попытках сброса). Миграция засевает строку `id=1`
  в `NORMAL`. Переходы пишутся также в append-only `kill_switch_events` и `audit_log` (проверка хеш-цепочки
  `prev_hash`/`entry_hash`).
- В `docker-compose.yml` у сервиса `app` стоит `restart: unless-stopped`: при перезапуске контейнера процесс
  читает `kill_switch_state` из PostgreSQL, а **не** инициализирует `NORMAL` в памяти. Перед тем как
  разрешить новые заявки после старта/реконнекта, требуется полный reconcile (§8 RTO: до полного reconcile и
  `READY` заявки запрещены; при недоступном API брокера — состояние `SAFE_WAIT` учёта без торговли). Сервис
  стартового reconcile и `kill_switch_state` optimistic lock (`UPDATE ... WHERE state_version = :expected`)
  — Фаза 1; схема и правила сброса уже готовы.
- Проверено тестом `test_kill_switch_persisted_across_restart_and_audit_chain_hash_fork_protection`: запись
  `CANCEL_ONLY` + COMMIT в соединении 1 → закрытие соединения → **новое подключение к БД** читает
  `mode='CANCEL_ONLY'` (состояние пережило «рестарт» клиента). Попытка выставить несогласованную пару
  `mode='NORMAL'` с `trigger_class='LOSS_OR_DD'` блокируется DB CHECK `((mode = 'NORMAL') = (trigger_class = 'NONE'))`.

### Сброс (`reset_kill_switch` — протестирован)

- Из `NORMAL` сброс идемпотентно возвращает текущее состояние.
- Для **любого** сброса требуется `reconcile_clean=True` и `reconcile_completed_at IS NOT NULL`
  (`KS_RESET_REQUIRES_RECONCILE`) — нельзя снять стоп на несверенных позициях/кассе, и требуется явный непустой
  `actor` (`KS_RESET_REQUIRES_ACTOR`).
- **`trigger_class = 'LOSS_OR_DD'` или `'HUMAN'`** (любые срабатывания по убыткам, просадке или ручной стоп):
  сброс **только человеком** — `actor` обязателен (это идентификатор человека из whitelist, сохраняется в поле
  `acknowledged_by` и `trigger_code = 'HUMAN_RESET_BY:<actor>'`); кулдаун не заменяет человека (хоть через
  сутки без `actor` система не выйдет из `LOSS_OR_DD` сама). Дополнительно требуется `LIVE_TRADING_ACK`/human
  контекст в live-контейнере при снятии стопа реального счёта (правило эксплуатации runbook'а Фазы 3).
- **`trigger_class = 'TECHNICAL'`** (`HALT_NEW` от технического триггера): сброс разрешён после
  `reconcile_clean=True` **и** истечения `cooldown_until` (`now >= cooldown_until`; на границе `==` разрешён,
  за секунду до — отклоняется `KS_RESET_COOLDOWN_ACTIVE`; если `cooldown_until` почему-то `NULL`, fail-closed
  отклоняется — всё проверено тестами). После сброса заявки всё равно идут только в рамках автономии (`L2`
  потребует новых подтверждений человека на новые ордера, а старые просроченные сигналы уже `EXPIRED` без
  «догоняния»).

## 4. ИИС-3 после kill-switch

Если счёт имеет тип `IIS3` (`AccountKind.IIS3`), частичный вывод денежного кэша (кроме законных исключений по
39-ФЗ и НК РФ — например выплаты дивидендов на банковский счёт по правилам НК, не вывод взносов/реализации)
не выполняется: после kill-switch (`REDUCE_ONLY`/закрытие позиций) освободившийся кэш **остаётся на ИИС**
(§1 ТЗ v2). Это закреплено функцией `partial_cash_withdrawal_allowed_after_kill_switch(account_kind)`
(`core/barriers.py`), возвращающей `False` для `IIS3` и `True` для `BROKERAGE` (тест
`test_iis3_partial_withdrawal_blocked_after_kill_switch`). Для `DEDICATED_ACCOUNT` с автоматизированным EMS
применяются только заявки внутри брокера; команда вывода кэша на внешний банковский счёт нашим EMS вообще
не вызывается ни в каком режиме.
