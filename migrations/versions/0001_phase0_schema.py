"""Phase 0 schema (spec §3, §5, §6, §7, §8, §9). Self-contained SQL DDL via exec_driver_sql."""

from __future__ import annotations

import os
import re

from alembic import op

revision = "0001_phase0_schema"
down_revision = None
branch_labels = None
depends_on = None

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _exec(sql: str) -> None:
    op.get_bind().exec_driver_sql(sql)


def _app_role() -> str:
    name = os.environ.get("APP_DB_USER", "moex_app")
    if not _IDENTIFIER_RE.fullmatch(name):
        raise ValueError(f"Invalid APP_DB_USER identifier: {name!r}")
    return f'"{name}"'


def upgrade() -> None:
    _exec(_SCHEMA_SQL)
    _exec(_TRADING_AND_AUDIT_SQL)
    _exec(_FUNCTIONS_AND_TRIGGERS_SQL)
    _exec(_VIEWS_SQL)

    for tbl in _APPEND_ONLY_TABLES:
        _exec(
            f"CREATE TRIGGER trg_append_only_stmt_{tbl} BEFORE UPDATE OR DELETE ON public.{tbl} "
            "FOR EACH STATEMENT EXECUTE FUNCTION prevent_append_only_mutation()"
        )
        _exec(
            f"CREATE TRIGGER trg_append_only_truncate_{tbl} BEFORE TRUNCATE ON public.{tbl} "
            "FOR EACH STATEMENT EXECUTE FUNCTION prevent_append_only_mutation()"
        )

    role = _app_role()
    raw_name = os.environ.get("APP_DB_USER", "moex_app")
    _exec(
        f"DO $fn$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{raw_name}') "
        f"THEN CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT; END IF; END $fn$"
    )
    _exec(f"GRANT USAGE ON SCHEMA public TO {role}")

    # §8: role has ONLY INSERT/SELECT on audit_log, order_events, cash_ledger (+ all append-only tables).
    for tbl in _APPEND_ONLY_TABLES:
        _exec(f'GRANT SELECT, INSERT ON TABLE public."{tbl}" TO {role}')

    for tbl in _APP_MUTABLE_TABLES:
        _exec(f'GRANT SELECT, INSERT, UPDATE ON TABLE public."{tbl}" TO {role}')

    for tbl in _APP_READ_INSERT_REFERENCE_TABLES:
        _exec(f'GRANT SELECT, INSERT ON TABLE public."{tbl}" TO {role}')

    for view in _VIEW_NAMES:
        _exec(f'GRANT SELECT ON TABLE public."{view}" TO {role}')

    _exec(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}")
    _exec(f"GRANT SELECT ON TABLE public.alembic_version TO {role}")
    _exec("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")

    # Default privileges on future tables created by migration owner: SELECT only (never UPDATE/DELETE).
    owner_rows = op.get_bind().exec_driver_sql("SELECT current_user").fetchall()
    owner_name = str(owner_rows[0][0])
    if not _IDENTIFIER_RE.fullmatch(owner_name):
        raise ValueError(f"Unexpected current_user identifier: {owner_name!r}")
    _exec(
        f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_name}" IN SCHEMA public '
        f"GRANT SELECT ON TABLES TO {role}"
    )


def downgrade() -> None:
    role = _app_role()
    owner_rows = op.get_bind().exec_driver_sql("SELECT current_user").fetchall()
    owner_name = str(owner_rows[0][0])
    if _IDENTIFIER_RE.fullmatch(owner_name):
        _exec(
            f'ALTER DEFAULT PRIVILEGES FOR ROLE "{owner_name}" IN SCHEMA public '
            f"REVOKE SELECT ON TABLES FROM {role}"
        )
    for view in _VIEW_NAMES:
        _exec(f"DROP VIEW IF EXISTS public.{view} CASCADE")
    for tbl in _DOWNGRADE_TABLES:
        _exec(f"DROP TABLE IF EXISTS public.{tbl} CASCADE")
    for fn in (
        "prevent_append_only_mutation",
        "enforce_order_intent_approved_risk",
        "protect_experiment_trials_identity",
        "protect_lockbox_window_immutability",
        "enforce_lockbox_opening_for_trials",
        "sync_order_filled_from_fills",
        "mark_lockbox_opened",
    ):
        _exec(f"DROP FUNCTION IF EXISTS public.{fn}() CASCADE")
    _exec("DROP EXTENSION IF EXISTS btree_gist")


_DOWNGRADE_TABLES = (
    "llm_usage_ledger",
    "outbox_events",
    "experiment_trials",
    "audit_log",
    "signal_outcomes",
    "cash_reservations",
    "cash_ledger",
    "position_ledger",
    "fills",
    "order_events",
    "order_id_history",
    "orders",
    "order_intents",
    "autonomy_approvals",
    "risk_decisions",
    "signals",
    "lockbox_openings",
    "lockbox_windows",
    "reconcile_incidents",
    "kill_switch_events",
    "kill_switch_state",
    "risk_limits_versions",
    "response_cassettes",
    "documents",
    "macro_observations",
    "corporate_actions",
    "price_adjustments",
    "bars",
    "index_constituents_history",
    "session_intervals",
    "session_calendar",
    "instrument_params_history",
    "instruments",
)


_APPEND_ONLY_TABLES = (
    "audit_log",
    "order_events",
    "cash_ledger",
    "signals",
    "risk_decisions",
    "fills",
    "position_ledger",
    "order_id_history",
    "kill_switch_events",
    "bars",
    "lockbox_openings",
    "signal_outcomes",
    "llm_usage_ledger",
)

_APP_MUTABLE_TABLES = (
    "orders",
    "outbox_events",
    "autonomy_approvals",
    "kill_switch_state",
    "reconcile_incidents",
    "experiment_trials",
    "lockbox_windows",
    "cash_reservations",
)

_APP_READ_INSERT_REFERENCE_TABLES = (
    "instruments",
    "instrument_params_history",
    "session_calendar",
    "session_intervals",
    "index_constituents_history",
    "price_adjustments",
    "corporate_actions",
    "macro_observations",
    "documents",
    "response_cassettes",
    "risk_limits_versions",
    "order_intents",
)

_VIEW_NAMES = (
    "v_cash_ledger_totals",
    "v_cash_reservations_active",
    "v_positions_by_settlement",
    "v_signal_execution_funnel",
    "v_signal_pnl_report",
)


_SCHEMA_SQL = r"""
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE instruments (
    instrument_uid TEXT PRIMARY KEY,
    figi TEXT UNIQUE,
    ticker TEXT NOT NULL,
    class_code TEXT NOT NULL,
    exchange TEXT NOT NULL DEFAULT 'MOEX',
    isin TEXT,
    name TEXT,
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    asset_type TEXT NOT NULL CHECK (asset_type IN ('EQUITY','ETF','BOND','FUTURE','CURRENCY')),
    sector TEXT,
    issuer_inn TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (ticker, class_code)
);

CREATE TABLE instrument_params_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    lot_size INTEGER NOT NULL CHECK (lot_size > 0),
    min_price_increment NUMERIC NOT NULL CHECK (min_price_increment > 0),
    nominal_value NUMERIC,
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    risk_rate_long NUMERIC CHECK (risk_rate_long IS NULL OR risk_rate_long >= 0),
    risk_rate_short NUMERIC CHECK (risk_rate_short IS NULL OR risk_rate_short >= 0),
    short_allowed BOOLEAN NOT NULL DEFAULT FALSE,
    short_borrow_rate_bps NUMERIC CHECK (short_borrow_rate_bps IS NULL OR short_borrow_rate_bps >= 0),
    short_list_valid_until TIMESTAMPTZ,
    params_expires_at TIMESTAMPTZ,
    requires_qualification BOOLEAN NOT NULL DEFAULT FALSE,
    price_type TEXT NOT NULL DEFAULT 'CURRENCY' CHECK (price_type IN ('CURRENCY','POINT')),
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CONSTRAINT uq_instrument_params_no_overlap EXCLUDE USING gist (
        instrument_uid WITH =,
        tstzrange(valid_from, (COALESCE(valid_to, 'infinity'::timestamptz)), '[)') WITH &&
    )
);
CREATE INDEX ix_instrument_params_lookup
    ON instrument_params_history (instrument_uid, valid_from DESC);

CREATE TABLE session_calendar (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exchange TEXT NOT NULL,
    calendar_date DATE NOT NULL,
    trade_session_date DATE NOT NULL,
    session_profile TEXT NOT NULL CHECK (session_profile IN ('morning','main','evening','weekend')),
    venue_kind TEXT NOT NULL DEFAULT 'EXCHANGE' CHECK (venue_kind IN ('EXCHANGE','DEALER')),
    is_trading_day BOOLEAN NOT NULL,
    fact_traded BOOLEAN,
    is_holiday BOOLEAN NOT NULL DEFAULT FALSE,
    is_weekend_session BOOLEAN NOT NULL DEFAULT FALSE,
    cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (exchange, calendar_date, session_profile, venue_kind, source)
);
CREATE INDEX ix_session_calendar_trade_session ON session_calendar (trade_session_date, session_profile);

CREATE TABLE session_intervals (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exchange TEXT NOT NULL,
    boardid TEXT,
    calendar_date DATE NOT NULL,
    trade_session_date DATE NOT NULL,
    interval_type TEXT NOT NULL,
    session_profile TEXT CHECK (session_profile IS NULL OR session_profile IN ('morning','main','evening','weekend')),
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ NOT NULL,
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (start_ts < end_ts),
    CONSTRAINT uq_session_interval UNIQUE NULLS NOT DISTINCT
        (exchange, boardid, interval_type, start_ts, end_ts)
);
CREATE INDEX ix_session_intervals_range ON session_intervals (start_ts, end_ts);

CREATE TABLE index_constituents_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    index_code TEXT NOT NULL,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    ticker TEXT NOT NULL,
    effective_from DATE NOT NULL,
    effective_to DATE,
    weight NUMERIC CHECK (weight IS NULL OR weight >= 0),
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (effective_to IS NULL OR effective_to > effective_from),
    UNIQUE (index_code, instrument_uid, effective_from),
    CONSTRAINT uq_index_member_no_overlap EXCLUDE USING gist (
        index_code WITH =,
        instrument_uid WITH =,
        daterange(effective_from, (COALESCE(effective_to, 'infinity'::date)), '[)') WITH &&
    )
);
CREATE INDEX ix_index_constituents_lookup
    ON index_constituents_history (index_code, effective_from, effective_to);

CREATE TABLE bars (
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    timeframe TEXT NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ NOT NULL,
    open NUMERIC NOT NULL CHECK (open > 0),
    high NUMERIC NOT NULL CHECK (high > 0),
    low NUMERIC NOT NULL CHECK (low > 0),
    close NUMERIC NOT NULL CHECK (close > 0),
    volume_lots BIGINT NOT NULL CHECK (volume_lots >= 0),
    value_rub NUMERIC CHECK (value_rub IS NULL OR value_rub >= 0),
    is_stale BOOLEAN NOT NULL DEFAULT FALSE,
    source TEXT NOT NULL,
    trade_session_date DATE,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (start_ts < end_ts),
    CHECK (available_ts >= end_ts),
    CHECK (volume_lots > 0 OR is_stale = TRUE),
    CHECK (high >= low),
    UNIQUE (instrument_uid, timeframe, start_ts, source)
);
CREATE INDEX ix_bars_lookup ON bars (instrument_uid, timeframe, start_ts DESC);

CREATE TABLE price_adjustments (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    ex_date DATE NOT NULL,
    action_type TEXT NOT NULL,
    adjustment_factor NUMERIC NOT NULL CHECK (adjustment_factor > 0),
    cash_amount NUMERIC,
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (instrument_uid, ex_date, action_type, source)
);

CREATE TABLE corporate_actions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    action_type TEXT NOT NULL,
    dividend_type TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','CANCELLED','ESTIMATED')),
    announced_at TIMESTAMPTZ,
    record_date DATE,
    last_buy_date DATE,
    ex_date DATE,
    payment_date DATE,
    amount_per_share NUMERIC,
    amount_net_per_share NUMERIC,
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    tax_rate NUMERIC CHECK (tax_rate IS NULL OR (tax_rate >= 0 AND tax_rate <= 1)),
    ratio_new NUMERIC,
    ratio_old NUMERIC,
    source TEXT NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_corporate_actions_dedup UNIQUE NULLS NOT DISTINCT
        (instrument_uid, action_type, record_date, ex_date, payment_date, source)
);
CREATE INDEX ix_corporate_actions_available ON corporate_actions (available_ts);
CREATE INDEX ix_corporate_actions_ex_date ON corporate_actions (ex_date);

CREATE TABLE macro_observations (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    series_code TEXT NOT NULL,
    observation_date DATE NOT NULL,
    effective_from TIMESTAMPTZ,
    available_ts TIMESTAMPTZ NOT NULL,
    value NUMERIC NOT NULL,
    unit TEXT NOT NULL DEFAULT 'RUB',
    source TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (series_code, observation_date, source, available_ts)
);
CREATE INDEX ix_macro_pit ON macro_observations (series_code, available_ts);

CREATE TABLE documents (
    document_id UUID PRIMARY KEY,
    source TEXT NOT NULL,
    source_url TEXT NOT NULL,
    publisher TEXT,
    title TEXT,
    content_text TEXT NOT NULL,
    content_hash CHAR(64) NOT NULL UNIQUE CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    published_ts TIMESTAMPTZ,
    ingested_ts TIMESTAMPTZ NOT NULL,
    available_ts TIMESTAMPTZ NOT NULL,
    tickers TEXT[] NOT NULL DEFAULT '{}',
    related_instrument_uids TEXT[] NOT NULL DEFAULT '{}',
    language TEXT NOT NULL DEFAULT 'ru',
    trust_level TEXT NOT NULL DEFAULT 'EXTERNAL_UNTRUSTED'
        CHECK (trust_level = 'EXTERNAL_UNTRUSTED'),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX ix_documents_ingested_ts ON documents (ingested_ts);
CREATE INDEX ix_documents_available_ts ON documents (available_ts);
CREATE INDEX ix_documents_tickers_gin ON documents USING gin (tickers);

CREATE TABLE response_cassettes (
    cassette_id UUID PRIMARY KEY,
    cassette_set TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('HTTP_ISS','HTTP_NEWS','LLM_COMPLETION','BROKER_READ_RPC')),
    request_key_hash CHAR(64) NOT NULL CHECK (request_key_hash ~ '^[0-9a-f]{64}$'),
    request_meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    response_status INTEGER NOT NULL,
    response_content_type TEXT,
    response_body BYTEA NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL,
    ingested_ts TIMESTAMPTZ NOT NULL,
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    CHECK (NOT (request_meta ? 'Authorization' OR request_meta ? 'authorization'
                OR request_meta ? 'token' OR request_meta ? 'password')),
    UNIQUE (cassette_set, kind, request_key_hash)
);

CREATE TABLE risk_limits_versions (
    id UUID PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'RISK_LIMITS' CHECK (kind IN ('RISK_LIMITS','QUANT_GATE')),
    version INTEGER NOT NULL CHECK (version >= 1),
    sha256 CHAR(64) NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    limits_json JSONB NOT NULL,
    yaml_text TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    approval_adr TEXT CHECK (approval_adr IS NULL OR approval_adr ~ '^ADR-[0-9]{4}$'),
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, version)
);
CREATE UNIQUE INDEX uq_one_active_limits_per_kind
    ON risk_limits_versions (kind) WHERE is_active;
"""


_TRADING_AND_AUDIT_SQL = r"""
CREATE TABLE kill_switch_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode IN ('NORMAL','HALT_NEW','CANCEL_ONLY','REDUCE_ONLY')),
    trigger_class TEXT NOT NULL CHECK (trigger_class IN ('NONE','TECHNICAL','LOSS_OR_DD','HUMAN')),
    trigger_code TEXT NOT NULL,
    triggered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    cooldown_until TIMESTAMPTZ,
    last_reconcile_clean_at TIMESTAMPTZ,
    acknowledged_by TEXT,
    limits_sha256 CHAR(64),
    state_version BIGINT NOT NULL DEFAULT 1 CHECK (state_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((mode = 'NORMAL') = (trigger_class = 'NONE'))
);
INSERT INTO kill_switch_state (id, mode, trigger_class, trigger_code)
VALUES (1, 'NORMAL', 'NONE', 'MIGRATION_INITIAL_NORMAL');

CREATE TABLE kill_switch_events (
    kill_event_id UUID PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('NORMAL','HALT_NEW','CANCEL_ONLY','REDUCE_ONLY')),
    previous_mode TEXT NOT NULL CHECK (previous_mode IN ('NORMAL','HALT_NEW','CANCEL_ONLY','REDUCE_ONLY')),
    reason_code TEXT NOT NULL,
    trigger_class TEXT NOT NULL CHECK (trigger_class IN ('NONE','TECHNICAL','LOSS_OR_DD','HUMAN')),
    triggered_at TIMESTAMPTZ NOT NULL,
    cooldown_until TIMESTAMPTZ,
    acknowledged_by TEXT,
    limits_sha256 CHAR(64),
    trace_id TEXT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE reconcile_incidents (
    incident_id UUID PRIMARY KEY,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'POSITION_MISMATCH','CASH_MISMATCH','ORDER_MISMATCH','EXTERNAL_TRADE','MISSING_FILL','SETTLEMENT_MISMATCH'
    )),
    severity TEXT NOT NULL CHECK (severity IN ('WARN','CRITICAL')),
    expected JSONB NOT NULL,
    observed JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','ACKNOWLEDGED','RESOLVED')),
    detected_at TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ,
    resolved_by TEXT,
    resolution_note TEXT,
    trace_id TEXT NOT NULL,
    CHECK (
        (status = 'RESOLVED' AND resolved_at IS NOT NULL AND resolved_by IS NOT NULL
         AND resolution_note IS NOT NULL)
        OR status <> 'RESOLVED'
    )
);
CREATE INDEX ix_reconcile_incidents_status ON reconcile_incidents (account_id, status);

CREATE TABLE lockbox_windows (
    experiment_family TEXT PRIMARY KEY,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    frozen_by TEXT NOT NULL,
    frozen_at TIMESTAMPTZ NOT NULL,
    opened_at TIMESTAMPTZ,
    CHECK (end_date > start_date),
    CHECK (end_date >= (start_date + interval '6 months')::date),
    CHECK (end_date <= (start_date + interval '12 months')::date)
);

CREATE TABLE lockbox_openings (
    opening_id UUID PRIMARY KEY,
    experiment_family TEXT NOT NULL REFERENCES lockbox_windows(experiment_family),
    opened_at TIMESTAMPTZ NOT NULL,
    opened_by TEXT NOT NULL,
    dataset_hash CHAR(64) NOT NULL CHECK (dataset_hash ~ '^[0-9a-f]{64}$'),
    trace_id TEXT NOT NULL,
    UNIQUE (experiment_family)
);

CREATE TABLE signals (
    signal_id UUID PRIMARY KEY,
    strategy_id VARCHAR(64) NOT NULL,
    code_version TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('QUANT_RULE','ML_MODEL','LLM_AGENT')),
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    ticker TEXT NOT NULL,
    class_code TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG','SHORT','FLAT')),
    horizon_seconds INTEGER NOT NULL CHECK (horizon_seconds > 0),
    generated_at TIMESTAMPTZ NOT NULL,
    data_asof TIMESTAMPTZ NOT NULL,
    valid_until TIMESTAMPTZ NOT NULL,
    ref_price NUMERIC NOT NULL CHECK (ref_price > 0),
    max_entry_price NUMERIC CHECK (max_entry_price IS NULL OR max_entry_price > 0),
    min_entry_price NUMERIC CHECK (min_entry_price IS NULL OR min_entry_price > 0),
    risk_budget_rub NUMERIC NOT NULL CHECK (risk_budget_rub > 0),
    invalidation_price NUMERIC CHECK (invalidation_price IS NULL OR invalidation_price > 0),
    invalidation_note TEXT,
    confidence DOUBLE PRECISION CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    evidence_refs JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence_refs) = 'array'),
    schema_version INTEGER NOT NULL DEFAULT 1,
    signal_hash CHAR(64) NOT NULL UNIQUE CHECK (signal_hash ~ '^[0-9a-f]{64}$'),
    trace_id TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (data_asof <= generated_at AND generated_at < valid_until),
    CHECK (
        (source = 'LLM_AGENT' AND valid_until - generated_at <= interval '30 minutes')
        OR (source = 'ML_MODEL' AND valid_until - generated_at <= interval '4 hours')
        OR (source = 'QUANT_RULE' AND valid_until - generated_at <= interval '24 hours')
    ),
    CHECK ((direction <> 'LONG' OR max_entry_price IS NOT NULL) AND (direction <> 'SHORT' OR min_entry_price IS NOT NULL))
);
CREATE INDEX ix_signals_generated_at ON signals (generated_at);
CREATE INDEX ix_signals_instrument_ts ON signals (instrument_uid, generated_at DESC);

CREATE TABLE risk_decisions (
    decision_id UUID PRIMARY KEY,
    signal_id UUID NOT NULL REFERENCES signals(signal_id),
    approved BOOLEAN NOT NULL,
    rule_codes JSONB NOT NULL CHECK (jsonb_typeof(rule_codes) = 'array'),
    qty_lots INTEGER NOT NULL CHECK (qty_lots >= 0),
    limit_price NUMERIC CHECK (limit_price IS NULL OR limit_price > 0),
    position_effect TEXT NOT NULL DEFAULT 'OPEN' CHECK (position_effect IN ('OPEN','CLOSE')),
    limits_sha256 CHAR(64) NOT NULL REFERENCES risk_limits_versions(sha256),
    state_hash CHAR(64) NOT NULL CHECK (state_hash ~ '^[0-9a-f]{64}$'),
    kill_switch TEXT NOT NULL CHECK (kill_switch IN ('NORMAL','HALT_NEW','CANCEL_ONLY','REDUCE_ONLY')),
    autonomy TEXT NOT NULL CHECK (autonomy IN ('L1','L2','L3')),
    decided_at TIMESTAMPTZ NOT NULL,
    trace_id TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (approved = FALSE OR (qty_lots >= 1 AND limit_price IS NOT NULL)),
    CHECK (approved = TRUE OR (qty_lots = 0 AND jsonb_array_length(rule_codes) > 0))
);
CREATE INDEX ix_risk_decisions_signal ON risk_decisions (signal_id, decided_at DESC);

CREATE TABLE autonomy_approvals (
    nonce UUID PRIMARY KEY,
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    order_hash CHAR(64) NOT NULL CHECK (order_hash ~ '^[0-9a-f]{64}$'),
    signal_id UUID NOT NULL REFERENCES signals(signal_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    consumed_by_intent_id UUID,
    CHECK (expires_at > created_at AND expires_at - created_at <= interval '60 seconds'),
    CHECK (used_at IS NULL OR used_at >= created_at)
);
CREATE INDEX ix_autonomy_approvals_signal ON autonomy_approvals (signal_id);

CREATE TABLE order_intents (
    intent_id UUID PRIMARY KEY,
    root_intent_id UUID NOT NULL REFERENCES order_intents(intent_id),
    parent_intent_id UUID REFERENCES order_intents(intent_id),
    retry_seq INTEGER NOT NULL DEFAULT 0 CHECK (retry_seq >= 0),
    idempotency_key UUID NOT NULL UNIQUE,
    signal_id UUID NOT NULL REFERENCES signals(signal_id),
    risk_decision_id UUID NOT NULL REFERENCES risk_decisions(decision_id),
    limits_sha256 CHAR(64) NOT NULL REFERENCES risk_limits_versions(sha256),
    account_id TEXT NOT NULL,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    position_effect TEXT NOT NULL DEFAULT 'OPEN' CHECK (position_effect IN ('OPEN','CLOSE')),
    qty_lots INTEGER NOT NULL CHECK (qty_lots >= 1),
    limit_price NUMERIC NOT NULL CHECK (limit_price > 0),
    order_type TEXT NOT NULL DEFAULT 'LIMIT' CHECK (order_type IN ('LIMIT','MARKET','BESTPRICE')),
    time_in_force TEXT NOT NULL DEFAULT 'DAY' CHECK (time_in_force IN ('DAY','IOC','FOK')),
    price_kind TEXT NOT NULL DEFAULT 'CURRENCY' CHECK (price_kind IN ('CURRENCY','POINT')),
    confirm_margin_trade BOOLEAN NOT NULL DEFAULT FALSE,
    margin_trading_verified BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    wal_committed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    trace_id TEXT NOT NULL,
    UNIQUE (root_intent_id, retry_seq),
    CHECK (expires_at > created_at),
    CHECK (confirm_margin_trade = FALSE OR margin_trading_verified = TRUE),
    CHECK (
        (retry_seq = 0 AND parent_intent_id IS NULL AND root_intent_id = intent_id)
        OR (retry_seq > 0 AND parent_intent_id IS NOT NULL AND root_intent_id <> intent_id)
    )
);
CREATE INDEX ix_order_intents_signal ON order_intents (signal_id);

CREATE TABLE orders (
    order_uuid UUID PRIMARY KEY,
    intent_id UUID NOT NULL UNIQUE REFERENCES order_intents(intent_id),
    account_id TEXT NOT NULL,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    position_effect TEXT NOT NULL DEFAULT 'OPEN' CHECK (position_effect IN ('OPEN','CLOSE')),
    status TEXT NOT NULL CHECK (status IN (
        'CREATED','RISK_APPROVED','WAL_WRITTEN','SENT','ACKED','PARTIALLY_FILLED','FILLED',
        'CANCELED','REJECTED','EXPIRED','SUBMISSION_UNKNOWN','REPLACING'
    )),
    qty_lots INTEGER NOT NULL CHECK (qty_lots >= 1),
    filled_qty_lots INTEGER NOT NULL DEFAULT 0 CHECK (filled_qty_lots >= 0),
    limit_price NUMERIC NOT NULL CHECK (limit_price > 0),
    current_exchange_order_id TEXT,
    trade_order_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    trace_id TEXT NOT NULL,
    CHECK (filled_qty_lots <= qty_lots)
);
CREATE UNIQUE INDEX uq_orders_account_exchange_id
    ON orders (account_id, current_exchange_order_id) WHERE current_exchange_order_id IS NOT NULL;

CREATE TABLE order_id_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_uuid UUID NOT NULL REFERENCES orders(order_uuid),
    id_kind TEXT NOT NULL CHECK (id_kind IN ('EXCHANGE','PROVISIONAL_INTERNAL')),
    id_value TEXT NOT NULL,
    idempotency_key UUID NOT NULL REFERENCES order_intents(idempotency_key),
    trade_order_id TEXT,
    reason TEXT NOT NULL,
    source TEXT NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL,
    UNIQUE (order_uuid, id_kind, id_value)
);
CREATE INDEX ix_order_id_history_lookup ON order_id_history (id_value);
CREATE INDEX ix_order_id_history_trade_order ON order_id_history (trade_order_id);

CREATE TABLE order_events (
    order_event_id UUID PRIMARY KEY,
    ingest_seq BIGINT GENERATED ALWAYS AS IDENTITY NOT NULL UNIQUE,
    order_uuid UUID NOT NULL REFERENCES orders(order_uuid),
    intent_id UUID NOT NULL,
    idempotency_key UUID NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    account_id TEXT NOT NULL,
    exchange_order_id TEXT,
    order_request_id TEXT,
    trade_order_id TEXT,
    event_ts TIMESTAMPTZ,
    recv_ts TIMESTAMPTZ NOT NULL,
    mono_ns BIGINT NOT NULL CHECK (mono_ns >= 0),
    stream_id TEXT NOT NULL,
    source_seq BIGINT,
    reason_code TEXT,
    trace_id TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_order_events_timeline ON order_events (order_uuid, ingest_seq);

CREATE TABLE fills (
    fill_id UUID PRIMARY KEY,
    account_id TEXT NOT NULL,
    trade_id TEXT NOT NULL,
    order_uuid UUID NOT NULL REFERENCES orders(order_uuid),
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    qty_lots INTEGER NOT NULL CHECK (qty_lots > 0),
    price NUMERIC NOT NULL CHECK (price > 0),
    commission_rub NUMERIC NOT NULL DEFAULT 0 CHECK (commission_rub >= 0),
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    trade_ts TIMESTAMPTZ NOT NULL,
    settlement_date DATE NOT NULL,
    recv_ts TIMESTAMPTZ NOT NULL,
    ingest_seq BIGINT GENERATED ALWAYS AS IDENTITY NOT NULL UNIQUE,
    broker_operation_id TEXT,
    trace_id TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (account_id, trade_id)
);
CREATE INDEX ix_fills_instrument_ts ON fills (instrument_uid, trade_ts);

CREATE TABLE position_ledger (
    entry_id UUID PRIMARY KEY,
    account_id TEXT NOT NULL,
    instrument_uid TEXT NOT NULL REFERENCES instruments(instrument_uid),
    fill_id UUID REFERENCES fills(fill_id),
    qty_lots_delta INTEGER NOT NULL CHECK (qty_lots_delta <> 0),
    trade_ts TIMESTAMPTZ NOT NULL,
    settlement_date DATE NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN ('TRADE','CORPORATE_ACTION','SPLIT','INCIDENT_RESOLUTION')),
    incident_id UUID REFERENCES reconcile_incidents(incident_id),
    trace_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (entry_type <> 'INCIDENT_RESOLUTION' OR incident_id IS NOT NULL),
    CHECK (entry_type <> 'TRADE' OR fill_id IS NOT NULL)
);
CREATE UNIQUE INDEX uq_position_ledger_fill
    ON position_ledger (fill_id) WHERE fill_id IS NOT NULL;
CREATE INDEX ix_position_ledger_account_inst
    ON position_ledger (account_id, instrument_uid, settlement_date);

CREATE TABLE cash_ledger (
    entry_id UUID PRIMARY KEY,
    ingest_seq BIGINT GENERATED ALWAYS AS IDENTITY NOT NULL UNIQUE,
    account_id TEXT NOT NULL,
    entry_type TEXT NOT NULL CHECK (entry_type IN (
        'TRADE_PRINCIPAL','COMMISSION','EXCHANGE_FEE','TAX','DIVIDEND','COUPON','COUPON_AMORTIZATION',
        'BOND_REDEMPTION','VARIATION_MARGIN','SHORT_BORROW_FEE','MARGIN_INTEREST',
        'CASH_DEPOSIT','CASH_WITHDRAWAL','CORPORATE_ACTION','RECONCILE_ADJUSTMENT'
    )),
    amount_rub NUMERIC NOT NULL CHECK (amount_rub <> 0),
    currency CHAR(3) NOT NULL DEFAULT 'RUB',
    amount_ccy NUMERIC,
    fx_rate NUMERIC CHECK (fx_rate IS NULL OR fx_rate > 0),
    settlement_date DATE NOT NULL,
    effective_ts TIMESTAMPTZ NOT NULL,
    ref_fill_id UUID REFERENCES fills(fill_id),
    ref_cash_entry_id UUID REFERENCES cash_ledger(entry_id),
    corporate_action_id BIGINT REFERENCES corporate_actions(id),
    note TEXT,
    trace_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_cash_ledger_account_settlement
    ON cash_ledger (account_id, settlement_date);

CREATE TABLE cash_reservations (
    reservation_id UUID PRIMARY KEY,
    account_id TEXT NOT NULL,
    order_uuid UUID NOT NULL REFERENCES orders(order_uuid),
    amount_rub NUMERIC NOT NULL CHECK (amount_rub > 0),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','RELEASED','CONSUMED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX uq_active_reservation_per_order
    ON cash_reservations (order_uuid) WHERE status = 'ACTIVE';

CREATE TABLE signal_outcomes (
    outcome_id UUID PRIMARY KEY,
    signal_id UUID NOT NULL UNIQUE REFERENCES signals(signal_id),
    was_executed BOOLEAN NOT NULL,
    horizon_end_ts TIMESTAMPTZ NOT NULL,
    entry_vwap NUMERIC CHECK (entry_vwap IS NULL OR entry_vwap > 0),
    exit_vwap NUMERIC CHECK (exit_vwap IS NULL OR exit_vwap > 0),
    realized_pnl_rub NUMERIC NOT NULL DEFAULT 0,
    costs_rub NUMERIC NOT NULL DEFAULT 0 CHECK (costs_rub >= 0),
    hypothetical_return_bps NUMERIC,
    benchmark_mcftr_return_bps NUMERIC,
    mfe_bps NUMERIC,
    mae_bps NUMERIC,
    computed_at TIMESTAMPTZ NOT NULL,
    trace_id TEXT NOT NULL,
    CHECK (was_executed = TRUE OR realized_pnl_rub = 0)
);

CREATE TABLE experiment_trials (
    trial_id UUID PRIMARY KEY,
    experiment_family TEXT NOT NULL,
    strategy_id VARCHAR(64) NOT NULL,
    code_version TEXT NOT NULL,
    params JSONB NOT NULL,
    params_sha256 CHAR(64) NOT NULL CHECK (params_sha256 ~ '^[0-9a-f]{64}$'),
    dataset_hash CHAR(64) NOT NULL CHECK (dataset_hash ~ '^[0-9a-f]{64}$'),
    split TEXT NOT NULL CHECK (split IN ('IS','OOS','LOCKBOX','DEV')),
    is_lockbox BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL CHECK (status IN ('RUNNING','COMPLETED','FAILED','CANCELLED')),
    created_by TEXT NOT NULL CHECK (created_by IN ('HUMAN','QUANT_AGENT','LLM_AGENT','CI')),
    metrics JSONB,
    failure_reason TEXT,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    registered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((split = 'LOCKBOX') = is_lockbox)
);
CREATE INDEX ix_experiment_trials_family ON experiment_trials (experiment_family);
CREATE INDEX ix_experiment_trials_family_lockbox
    ON experiment_trials (experiment_family, is_lockbox);

CREATE TABLE outbox_events (
    outbox_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic TEXT NOT NULL,
    message_key TEXT,
    payload JSONB NOT NULL,
    headers JSONB NOT NULL DEFAULT '{}'::jsonb,
    dedup_key TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    CHECK (NOT (headers ? 'authorization' OR headers ? 'Authorization' OR headers ? 'token'))
);
CREATE INDEX ix_outbox_unpublished ON outbox_events (outbox_id) WHERE published_at IS NULL;

CREATE TABLE audit_log (
    audit_seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id UUID NOT NULL UNIQUE,
    occurred_at TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    prev_hash CHAR(64) NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
    entry_hash CHAR(64) NOT NULL UNIQUE CHECK (entry_hash ~ '^[0-9a-f]{64}$'),
    UNIQUE (prev_hash)
);
CREATE INDEX ix_audit_log_trace_id ON audit_log (trace_id);

CREATE TABLE llm_usage_ledger (
    usage_id UUID PRIMARY KEY,
    trace_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    knowledge_cutoff DATE,
    prompt_tokens BIGINT NOT NULL CHECK (prompt_tokens >= 0),
    completion_tokens BIGINT NOT NULL CHECK (completion_tokens >= 0),
    cost_rub NUMERIC NOT NULL CHECK (cost_rub >= 0),
    is_backtest BOOLEAN NOT NULL DEFAULT FALSE,
    called_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_llm_usage_called_at ON llm_usage_ledger (called_at);
CREATE INDEX ix_llm_usage_budget_pit ON llm_usage_ledger (is_backtest, called_at);
"""


_FUNCTIONS_AND_TRIGGERS_SQL = r"""
CREATE FUNCTION prevent_append_only_mutation() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION USING ERRCODE = '55000',
        MESSAGE = concat('append-only table ', TG_TABLE_SCHEMA, '.', TG_TABLE_NAME, ' forbids ', TG_OP);
END;
$fn$;

CREATE FUNCTION enforce_order_intent_approved_risk() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
    v_approved BOOLEAN;
    v_signal_id UUID;
    v_limits_sha256 CHAR(64);
    v_autonomy TEXT;
    v_kill_switch TEXT;
BEGIN
    SELECT rd.approved, rd.signal_id, rd.limits_sha256, rd.autonomy, rd.kill_switch
      INTO v_approved, v_signal_id, v_limits_sha256, v_autonomy, v_kill_switch
      FROM risk_decisions rd
     WHERE rd.decision_id = NEW.risk_decision_id;

    IF NOT FOUND OR v_approved IS NOT TRUE THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = concat('order_intents requires APPROVED risk_decision (', NEW.risk_decision_id, ')');
    END IF;
    IF v_signal_id IS DISTINCT FROM NEW.signal_id THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'order_intents signal_id does not match risk_decision signal_id';
    END IF;
    IF v_limits_sha256 IS DISTINCT FROM NEW.limits_sha256 THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'order_intents limits_sha256 does not match risk_decision limits_sha256';
    END IF;
    IF v_autonomy = 'L1' THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'L1 autonomy is signals-only: order_intents forbidden';
    END IF;
    IF NEW.position_effect = 'OPEN' AND v_kill_switch <> 'NORMAL' THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'OPEN order_intents forbidden while risk decision kill_switch != NORMAL';
    END IF;
    IF EXISTS (
        SELECT 1 FROM signals s WHERE s.signal_id = NEW.signal_id AND NEW.created_at >= s.valid_until
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '23514',
            MESSAGE = 'order_intents created_at is not before signal valid_until (stale signal)';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_enforce_order_intent_risk
    BEFORE INSERT ON order_intents
    FOR EACH ROW EXECUTE FUNCTION enforce_order_intent_approved_risk();

CREATE FUNCTION protect_experiment_trials_identity() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF OLD.experiment_family IS DISTINCT FROM NEW.experiment_family
        OR OLD.strategy_id IS DISTINCT FROM NEW.strategy_id
        OR OLD.code_version IS DISTINCT FROM NEW.code_version
        OR OLD.params IS DISTINCT FROM NEW.params
        OR OLD.params_sha256 IS DISTINCT FROM NEW.params_sha256
        OR OLD.dataset_hash IS DISTINCT FROM NEW.dataset_hash
        OR OLD.split IS DISTINCT FROM NEW.split
        OR OLD.is_lockbox IS DISTINCT FROM NEW.is_lockbox
        OR OLD.created_by IS DISTINCT FROM NEW.created_by
        OR OLD.started_at IS DISTINCT FROM NEW.started_at
    THEN
        RAISE EXCEPTION 'experiment_trials identity/params are immutable after registration'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_protect_experiment_trials
    BEFORE UPDATE ON experiment_trials
    FOR EACH ROW EXECUTE FUNCTION protect_experiment_trials_identity();

CREATE FUNCTION protect_lockbox_window_immutability() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF OLD.experiment_family IS DISTINCT FROM NEW.experiment_family
        OR OLD.start_date IS DISTINCT FROM NEW.start_date
        OR OLD.end_date IS DISTINCT FROM NEW.end_date
        OR OLD.frozen_at IS DISTINCT FROM NEW.frozen_at
    THEN
        RAISE EXCEPTION 'lockbox window dates are frozen before experiments start'
            USING ERRCODE = '55000';
    END IF;
    IF OLD.opened_at IS NOT NULL AND NEW.opened_at IS DISTINCT FROM OLD.opened_at THEN
        RAISE EXCEPTION 'lockbox window opened_at cannot be changed or reset once opened (dirty)'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_protect_lockbox_window
    BEFORE UPDATE ON lockbox_windows
    FOR EACH ROW EXECUTE FUNCTION protect_lockbox_window_immutability();

CREATE FUNCTION enforce_lockbox_opening_for_trials() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.is_lockbox AND NOT EXISTS (
        SELECT 1 FROM lockbox_openings lo WHERE lo.experiment_family = NEW.experiment_family
    ) THEN
        RAISE EXCEPTION 'lockbox trial cannot be registered before single lockbox opening'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_enforce_lockbox_trial
    BEFORE INSERT ON experiment_trials
    FOR EACH ROW EXECUTE FUNCTION enforce_lockbox_opening_for_trials();

CREATE FUNCTION mark_lockbox_opened() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    UPDATE lockbox_windows
       SET opened_at = NEW.opened_at
     WHERE experiment_family = NEW.experiment_family;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_mark_lockbox_opened
    AFTER INSERT ON lockbox_openings
    FOR EACH ROW EXECUTE FUNCTION mark_lockbox_opened();

CREATE FUNCTION sync_order_filled_from_fills() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    UPDATE orders
       SET filled_qty_lots = (
           SELECT COALESCE(SUM(f.qty_lots), 0)::integer FROM fills f WHERE f.order_uuid = NEW.order_uuid
       ),
           updated_at = now()
     WHERE order_uuid = NEW.order_uuid;
    RETURN NEW;
END;
$fn$;

CREATE TRIGGER trg_sync_order_filled
    AFTER INSERT ON fills
    FOR EACH ROW EXECUTE FUNCTION sync_order_filled_from_fills();
"""


_VIEWS_SQL = r"""
CREATE VIEW v_cash_ledger_totals AS
SELECT account_id, SUM(amount_rub) AS total_cash_rub
FROM cash_ledger
GROUP BY account_id;

CREATE VIEW v_cash_reservations_active AS
SELECT account_id, SUM(amount_rub) AS active_reserved_rub
FROM cash_reservations
WHERE status = 'ACTIVE'
GROUP BY account_id;

CREATE VIEW v_positions_by_settlement AS
SELECT account_id, instrument_uid, settlement_date, SUM(qty_lots_delta)::bigint AS net_qty_lots
FROM position_ledger
GROUP BY account_id, instrument_uid, settlement_date;

CREATE VIEW v_signal_execution_funnel AS
SELECT
    s.signal_id,
    s.strategy_id,
    s.source,
    s.ticker,
    s.class_code,
    s.direction,
    s.generated_at,
    s.data_asof,
    s.valid_until,
    s.ref_price,
    s.signal_hash,
    s.evidence_refs,
    rd.decision_id AS risk_decision_id,
    rd.approved AS risk_approved,
    rd.rule_codes,
    rd.limits_sha256,
    oi.intent_id,
    oi.idempotency_key,
    oi.created_at AS intent_created_at,
    o.order_uuid,
    o.status AS order_status,
    o.filled_qty_lots AS order_filled_qty_lots,
    COALESCE(f.fills_count, 0) AS fills_count,
    COALESCE(f.filled_lots_sum, 0) AS fills_lots_sum,
    f.vwap_fill_price,
    COALESCE(f.commission_sum, 0) AS total_commission_rub
FROM signals s
LEFT JOIN LATERAL (
    SELECT r.decision_id, r.approved, r.rule_codes, r.limits_sha256
    FROM risk_decisions r
    WHERE r.signal_id = s.signal_id
    ORDER BY r.decided_at DESC
    LIMIT 1
) rd ON TRUE
LEFT JOIN order_intents oi ON oi.signal_id = s.signal_id
LEFT JOIN orders o ON o.intent_id = oi.intent_id
LEFT JOIN LATERAL (
    SELECT count(*)::bigint AS fills_count,
           COALESCE(SUM(f.qty_lots), 0)::bigint AS filled_lots_sum,
           CASE WHEN SUM(f.qty_lots) > 0
                THEN SUM(f.qty_lots * f.price) / SUM(f.qty_lots)
           END AS vwap_fill_price,
           COALESCE(SUM(f.commission_rub), 0) AS commission_sum
    FROM fills f
    WHERE f.order_uuid = o.order_uuid
) f ON TRUE;

CREATE VIEW v_signal_pnl_report AS
SELECT
    s.signal_id,
    s.strategy_id,
    s.source,
    s.ticker,
    s.class_code,
    s.direction,
    s.generated_at,
    s.horizon_seconds,
    so.was_executed,
    so.horizon_end_ts,
    so.entry_vwap,
    so.exit_vwap,
    so.realized_pnl_rub,
    so.costs_rub,
    so.hypothetical_return_bps,
    so.benchmark_mcftr_return_bps,
    so.mfe_bps,
    so.mae_bps
FROM signals s
LEFT JOIN signal_outcomes so ON so.signal_id = s.signal_id;
"""
