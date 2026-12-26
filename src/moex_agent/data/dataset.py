"""PIT research dataset export to Parquet with physical dev/lockbox split and hash manifest.

Guarantees:
- Single ``REPEATABLE READ READ ONLY`` snapshot on PostgreSQL; every PIT table row satisfies
  ``available_ts <= as_of`` and interval/date filters for its own partition window.
- Physical separation: ``dev/`` Parquet files never contain rows from ``[lockbox_start, ...)``
  date windows for date-bounded series; lockbox rows live only under ``lockbox/``.
- ``manifest.json`` records per-file SHA-256 of exact bytes, logical ``rows_sha256`` of canonical
  rows, row counts and overall ``dataset_hash``. ``verify_dataset_manifest`` re-checks all of them
  AND re-reads Parquet to enforce PIT ``available_ts`` and window membership.
- DuckDB helper registers bare table names (and ``dev__<table>``) ONLY from ``dev/`` files unless
  ``allow_lockbox=True`` is explicitly passed (which registers ``lockbox__<table>`` names only).
- Decimal values are stored as exact strings (``decimal_encoding="string"``), never lossy floats.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Self

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.engine import Engine

from moex_agent.core.audit import canonical_sha256
from moex_agent.core.time import UtcDatetime

PartitionName = Literal["dev", "lockbox"]
TableKind = Literal["point_date", "interval_ts", "interval_date", "reference"]


class DatasetError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


@dataclass(frozen=True)
class _TableSpec:
    kind: TableKind
    sql: str
    business_date_column: str | None
    requires_available_ts: bool


_BARS_SQL = """
SELECT b.instrument_uid, b.timeframe, b.start_ts, b.end_ts,
       COALESCE(b.trade_session_date, (b.start_ts AT TIME ZONE 'UTC')::date) AS business_date,
       b.open, b.high, b.low, b.close, b.volume_lots, b.value_rub, b.is_stale,
       b.source, b.trade_session_date, b.available_ts,
       i.ticker, i.class_code, i.asset_type,
       p.lot_size AS lot_size_at_bar, p.min_price_increment AS tick_at_bar
FROM bars b
JOIN instruments i ON i.instrument_uid = b.instrument_uid
LEFT JOIN LATERAL (
    SELECT h.lot_size, h.min_price_increment
    FROM instrument_params_history h
    WHERE h.instrument_uid = b.instrument_uid
      AND h.valid_from <= b.start_ts
      AND (h.valid_to IS NULL OR b.start_ts < h.valid_to)
      AND h.available_ts <= :as_of
      AND h.available_ts <= b.end_ts
    ORDER BY h.valid_from DESC, h.id DESC
    LIMIT 1
) p ON TRUE
WHERE COALESCE(b.trade_session_date, (b.start_ts AT TIME ZONE 'UTC')::date) >= :sd
  AND COALESCE(b.trade_session_date, (b.start_ts AT TIME ZONE 'UTC')::date) < :ed
  AND b.available_ts <= :as_of
  AND (:include_mcftr = TRUE OR i.ticker <> 'MCFTR')
ORDER BY b.instrument_uid, b.timeframe, b.start_ts, b.source
"""

_TABLE_SPECS: dict[str, _TableSpec] = {
    "bars": _TableSpec("point_date", _BARS_SQL, "business_date", True),
    "price_adjustments": _TableSpec(
        "point_date",
        """
SELECT instrument_uid, ex_date AS business_date, ex_date, action_type, adjustment_factor,
       cash_amount, currency, source, available_ts
FROM price_adjustments
WHERE ex_date >= :sd AND ex_date < :ed AND available_ts <= :as_of
ORDER BY instrument_uid, ex_date, action_type, source, id
""",
        "business_date",
        True,
    ),
    "corporate_actions": _TableSpec(
        "point_date",
        """
SELECT id, instrument_uid, action_type, dividend_type, status, announced_at, record_date,
       last_buy_date, ex_date, payment_date, amount_per_share, amount_net_per_share,
       currency, tax_rate, ratio_new, ratio_old, source, available_ts,
       COALESCE(ex_date, record_date, payment_date) AS business_date
FROM corporate_actions
WHERE COALESCE(ex_date, record_date, payment_date) >= :sd
  AND COALESCE(ex_date, record_date, payment_date) < :ed
  AND available_ts <= :as_of
ORDER BY id
""",
        "business_date",
        True,
    ),
    "macro_observations": _TableSpec(
        "point_date",
        """
SELECT id, series_code, observation_date AS business_date, observation_date,
       effective_from, available_ts, value, unit, source
FROM macro_observations
WHERE observation_date >= :sd AND observation_date < :ed
  AND available_ts <= :as_of
  AND (:filter_macro = FALSE OR series_code = ANY(:macro_codes))
ORDER BY series_code, observation_date, available_ts, id
""",
        "business_date",
        True,
    ),
    "instrument_params_history": _TableSpec(
        "interval_ts",
        """
SELECT instrument_uid, valid_from, valid_to, lot_size, min_price_increment, nominal_value,
       currency, risk_rate_long, risk_rate_short, short_allowed, short_borrow_rate_bps,
       short_list_valid_until, params_expires_at, requires_qualification, price_type,
       source, available_ts
FROM instrument_params_history
WHERE valid_from < :we_ts AND (valid_to IS NULL OR valid_to > :ws_ts)
  AND available_ts <= :as_of
ORDER BY instrument_uid, valid_from, id
""",
        None,
        True,
    ),
    "index_constituents_history": _TableSpec(
        "interval_date",
        """
SELECT index_code, instrument_uid, ticker, effective_from, effective_to, weight,
       source, available_ts
FROM index_constituents_history
WHERE effective_from < :ed AND (effective_to IS NULL OR effective_to > :sd)
  AND available_ts <= :as_of
ORDER BY index_code, instrument_uid, effective_from, id
""",
        None,
        True,
    ),
    "instruments": _TableSpec(
        "reference",
        """
SELECT instrument_uid, figi, ticker, class_code, exchange, isin, name, currency,
       asset_type, sector, issuer_inn
FROM instruments
ORDER BY instrument_uid
""",
        None,
        False,
    ),
}


class DateWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start_date: date
    end_date: date

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.end_date <= self.start_date:
            raise ValueError("DateWindow requires end_date > start_date")
        return self


class PartitionTableInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    partition: PartitionName
    table: str
    relative_path: str
    row_count: int = Field(ge=0)
    file_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DatasetManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    source: str = Field(min_length=1)
    as_of: UtcDatetime
    dev_window: DateWindow
    lockbox_window: DateWindow
    decimal_encoding: Literal["string"] = "string"
    files: list[PartitionTableInfo]
    dataset_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def check_windows_disjoint(self) -> Self:
        if self.dev_window.end_date > self.lockbox_window.start_date:
            raise ValueError("dev_window must end at or before lockbox_window start (no overlap)")
        return self

    def compute_hash(self) -> str:
        return canonical_sha256(self.model_dump(mode="json", exclude={"dataset_hash"}))


def _to_parquet_cell(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise DatasetError("DATASET_NAIVE_DATETIME", "DB datetime must be timezone-aware")
        return value.astimezone(UTC)
    if isinstance(value, (date, int, float, str, bool)) or value is None:
        return value
    raise DatasetError("DATASET_UNSUPPORTED_CELL_TYPE", type(value).__name__)


def _hash_cell(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _rows_sha256(parquet_rows: Sequence[Mapping[str, Any]]) -> str:
    payload = [
        {str(k): _hash_cell(v) for k, v in sorted(r.items(), key=lambda kv: str(kv[0]))}
        for r in parquet_rows
    ]
    return canonical_sha256({"rows": payload})


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _row_passes_partition_checks(
    row: Mapping[str, Any],
    spec: _TableSpec,
    window: DateWindow,
    as_of_utc: datetime,
) -> bool:
    if spec.requires_available_ts:
        av = row.get("available_ts")
        if not isinstance(av, datetime) or av.astimezone(UTC) > as_of_utc:
            return False
    ws_date, we_date = window.start_date, window.end_date
    ws_ts = datetime.combine(ws_date, time.min, tzinfo=UTC)
    we_ts = datetime.combine(we_date, time.min, tzinfo=UTC)
    if spec.kind == "point_date":
        col = spec.business_date_column
        if col is None:
            return False
        bdate = row.get(col)
        if not isinstance(bdate, date) or not (ws_date <= bdate < we_date):
            return False
    elif spec.kind == "interval_ts":
        vf = row.get("valid_from")
        vt = row.get("valid_to")
        if not isinstance(vf, datetime):
            return False
        vf_utc = vf.astimezone(UTC)
        vt_utc = vt.astimezone(UTC) if isinstance(vt, datetime) else None
        if not (vf_utc < we_ts and (vt_utc is None or vt_utc > ws_ts)):
            return False
    elif spec.kind == "interval_date":
        ef = row.get("effective_from")
        et = row.get("effective_to")
        if not isinstance(ef, date):
            return False
        if not (ef < we_date and (et is None or (isinstance(et, date) and et > ws_date))):
            return False
    return True


def export_pit_dataset(
    engine: Engine,
    out_dir: Path,
    *,
    source: str,
    as_of: datetime,
    dev_start: date,
    dev_end: date,
    lockbox_start: date,
    lockbox_end: date,
    macro_series_codes: Sequence[str] | None = None,
    include_mcftr_bars: bool = True,
    overwrite: bool = False,
) -> DatasetManifest:
    if not source.strip():
        raise DatasetError("DATASET_SOURCE_EMPTY", "source must be non-empty")
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise DatasetError("DATASET_AS_OF_NAIVE", "as_of must be timezone-aware")
    as_of_utc = as_of.astimezone(UTC)
    dev_window = DateWindow(start_date=dev_start, end_date=dev_end)
    lockbox_window = DateWindow(start_date=lockbox_start, end_date=lockbox_end)
    if dev_end > lockbox_start:
        raise DatasetError("LOCKBOX_OVERLAP_WITH_DEV", "dev_end must be <= lockbox_start")

    manifest_path = out_dir / "manifest.json"
    if manifest_path.exists() and not overwrite:
        raise DatasetError(
            "DATASET_MANIFEST_EXISTS",
            "manifest.json already exists; pass overwrite=True only for disposable datasets",
        )
    for sub in ("dev", "lockbox"):
        subdir = out_dir / sub
        subdir.mkdir(parents=True, exist_ok=True)
        for stale in subdir.glob("*.parquet"):
            stale.unlink()

    infos: list[PartitionTableInfo] = []
    macro_codes = [str(c) for c in (macro_series_codes or [])]
    filter_macro = macro_series_codes is not None

    with engine.connect() as raw_conn:
        conn = raw_conn.execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
        with conn.begin():
            partitions: tuple[tuple[PartitionName, DateWindow], ...] = (
                ("dev", dev_window),
                ("lockbox", lockbox_window),
            )
            for part_name, window in partitions:
                ws_ts = datetime.combine(window.start_date, time.min, tzinfo=UTC)
                we_ts = datetime.combine(window.end_date, time.min, tzinfo=UTC)
                for table_name, spec in _TABLE_SPECS.items():
                    params = {
                        "sd": window.start_date,
                        "ed": window.end_date,
                        "ws_ts": ws_ts,
                        "we_ts": we_ts,
                        "as_of": as_of_utc,
                        "include_mcftr": include_mcftr_bars,
                        "filter_macro": filter_macro,
                        "macro_codes": macro_codes,
                    }
                    raw_rows = conn.execute(text(spec.sql), params).mappings().all()
                    p_rows: list[dict[str, Any]] = []
                    for r in raw_rows:
                        pr = {str(k): _to_parquet_cell(v) for k, v in r.items()}
                        if not _row_passes_partition_checks(pr, spec, window, as_of_utc):
                            raise DatasetError(
                                "DATASET_PIT_OR_WINDOW_VIOLATION",
                                f"{part_name}/{table_name} row escaped window or PIT filter",
                            )
                        p_rows.append(pr)

                    rel_path = f"{part_name}/{table_name}.parquet"
                    abs_path = out_dir / rel_path
                    if p_rows:
                        table = pa.Table.from_pylist(p_rows)
                        tmp_path = abs_path.with_suffix(".parquet.tmp")
                        pq.write_table(table, tmp_path, compression="snappy")
                        tmp_path.replace(abs_path)
                        f_sha = _sha256_file(abs_path)
                    else:
                        f_sha = None
                    infos.append(
                        PartitionTableInfo(
                            partition=part_name,
                            table=table_name,
                            relative_path=rel_path,
                            row_count=len(p_rows),
                            file_sha256=f_sha,
                            rows_sha256=_rows_sha256(p_rows),
                        )
                    )

    infos_sorted = sorted(infos, key=lambda i: (i.partition, i.table))
    base_payload: dict[str, Any] = {
        "version": 1,
        "source": source,
        "as_of": as_of_utc,
        "dev_window": dev_window.model_dump(mode="python"),
        "lockbox_window": lockbox_window.model_dump(mode="python"),
        "decimal_encoding": "string",
        "files": [i.model_dump(mode="python") for i in infos_sorted],
    }
    probe = DatasetManifest.model_validate({**base_payload, "dataset_hash": "0" * 64})
    real_hash = probe.compute_hash()
    manifest = DatasetManifest.model_validate({**base_payload, "dataset_hash": real_hash})
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    return manifest


def load_dataset_manifest(root: Path) -> DatasetManifest:
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise DatasetError("DATASET_MANIFEST_MISSING", str(manifest_path))
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError("DATASET_MANIFEST_INVALID_JSON", str(exc)) from exc
    try:
        return DatasetManifest.model_validate(raw)
    except ValueError as exc:
        raise DatasetError("DATASET_MANIFEST_SCHEMA_INVALID", str(exc)[:500]) from exc


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _arrow_rows_to_pylist(table: Any) -> list[dict[str, Any]]:
    """Convert Arrow table to row dicts without pyarrow's per-cell tz-probe (pytz import fallback).

    Timestamp columns are cast to int64 epoch units in Arrow and converted with exact integer
    microsecond arithmetic, avoiding pyarrow ``to_pylist`` per-datetime C-level import overhead.
    """
    names: list[str] = [str(n) for n in table.column_names]
    cols: dict[str, list[Any]] = {}
    for name in names:
        col = table.column(name)
        if pa.types.is_timestamp(col.type):
            unit = str(col.type.unit)
            ints = col.cast(pa.int64()).to_pylist()
            vals: list[Any] = []
            for v in ints:
                if v is None:
                    vals.append(None)
                    continue
                iv = int(v)
                us = (
                    iv
                    if unit == "us"
                    else (
                        iv * 1000
                        if unit == "ms"
                        else (iv * 1_000_000 if unit == "s" else iv // 1000)
                    )
                )
                vals.append(_EPOCH_UTC + timedelta(microseconds=us))
            cols[name] = vals
        else:
            raw_col: Any = col.to_pylist()
            cols[name] = list(raw_col)
    n_rows = int(table.num_rows)
    return [{name: cols[name][i] for name in names} for i in range(n_rows)]


def _safe_part_file(root: Path, info: PartitionTableInfo) -> Path:
    rel = Path(info.relative_path)
    if rel.is_absolute() or ".." in rel.parts or rel.parts[0] != info.partition:
        raise DatasetError("DATASET_PATH_UNSAFE", f"unsafe relative_path {info.relative_path!r}")
    root_resolved = root.resolve()
    full = (root / rel).resolve()
    if not full.is_relative_to(root_resolved):
        raise DatasetError("DATASET_PATH_OUTSIDE_ROOT", info.relative_path)
    return full


def verify_dataset_manifest(root: Path) -> DatasetManifest:
    manifest = load_dataset_manifest(root)
    if manifest.dataset_hash != manifest.compute_hash():
        raise DatasetError(
            "DATASET_MANIFEST_HASH_MISMATCH", "dataset_hash does not match manifest content"
        )
    if manifest.dev_window.end_date > manifest.lockbox_window.start_date:
        raise DatasetError("LOCKBOX_OVERLAP_WITH_DEV", "dev and lockbox windows overlap")

    for info in manifest.files:
        spec = _TABLE_SPECS.get(info.table)
        if spec is None:
            raise DatasetError("DATASET_UNKNOWN_TABLE", info.table)
        window = manifest.dev_window if info.partition == "dev" else manifest.lockbox_window
        full = _safe_part_file(root, info)
        if info.row_count == 0:
            if info.file_sha256 is not None or full.exists():
                raise DatasetError(
                    "DATASET_EMPTY_FILE_CONTRADICTION",
                    f"row_count=0 but file/hash present for {info.relative_path}",
                )
            continue
        if info.file_sha256 is None or not full.is_file():
            raise DatasetError("DATASET_FILE_MISSING", str(full))
        actual_sha = _sha256_file(full)
        if actual_sha != info.file_sha256:
            raise DatasetError("DATASET_FILE_SHA_MISMATCH", info.relative_path)
        table = pq.read_table(full)
        rows: list[dict[str, Any]] = _arrow_rows_to_pylist(table)
        if len(rows) != info.row_count:
            raise DatasetError("DATASET_ROW_COUNT_MISMATCH", info.relative_path)
        for row in rows:
            if not _row_passes_partition_checks(row, spec, window, manifest.as_of):
                raise DatasetError(
                    "DATASET_PIT_OR_WINDOW_VIOLATION_ON_READ",
                    f"{info.relative_path}: row outside partition window or available_ts > as_of",
                )
        if _rows_sha256(rows) != info.rows_sha256:
            raise DatasetError("DATASET_ROWS_HASH_MISMATCH", info.relative_path)
    return manifest


def read_partition_table(
    root: Path, manifest: DatasetManifest, partition: PartitionName, table: str
) -> list[dict[str, Any]]:
    for info in manifest.files:
        if info.partition == partition and info.table == table:
            full = _safe_part_file(root, info)
            if info.row_count == 0:
                return []
            raw_table: Any = pq.read_table(full)
            return _arrow_rows_to_pylist(raw_table)
    raise DatasetError("DATASET_TABLE_NOT_IN_MANIFEST", f"{partition}/{table}")


def open_dataset_duckdb(
    root: Path,
    *,
    allow_lockbox: bool = False,
    database: str = ":memory:",
) -> duckdb.DuckDBPyConnection:
    """Open DuckDB with views over verified dataset files.

    Bare names (``bars``, ``macro_observations``, ...) and ``dev__<table>`` ALWAYS point to ``dev/``.
    ``lockbox__<table>`` views exist ONLY when ``allow_lockbox=True``. Lockbox is never aliased to a
    bare table name, so a caller using bare names cannot accidentally read lockbox.
    """
    manifest = verify_dataset_manifest(root)
    con = duckdb.connect(database)
    for info in manifest.files:
        if info.row_count == 0:
            continue
        full = _safe_part_file(root, info)
        rel = con.read_parquet(str(full))
        if info.partition == "dev":
            for view_name in (info.table, f"dev__{info.table}"):
                con.register(view_name, rel)
        elif allow_lockbox:
            con.register(f"lockbox__{info.table}", rel)
    return con
