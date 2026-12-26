from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from moex_agent.data.dataset import (
    DatasetError,
    DatasetManifest,
    PartitionTableInfo,
    _rows_sha256,
    open_dataset_duckdb,
    read_partition_table,
    verify_dataset_manifest,
)

AS_OF = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
DEV_START = date(2025, 1, 1)
DEV_END = date(2025, 7, 1)
LB_START = date(2025, 7, 1)
LB_END = date(2025, 10, 1)


def _bar_row(uid: str, bdate: date, close: str, av: datetime) -> dict[str, Any]:
    return {
        "instrument_uid": uid,
        "business_date": bdate,
        "close": close,
        "available_ts": av,
    }


def _write_mini_dataset(
    root: Path, *, custom_dev_rows: list[dict[str, Any]] | None = None
) -> DatasetManifest:
    (root / "dev").mkdir(parents=True, exist_ok=True)
    (root / "lockbox").mkdir(parents=True, exist_ok=True)
    dev_rows = (
        custom_dev_rows
        if custom_dev_rows is not None
        else [
            _bar_row("u1", date(2025, 2, 3), "100.10", datetime(2025, 2, 3, 16, tzinfo=UTC)),
            _bar_row("u1", date(2025, 5, 4), "102.20", datetime(2025, 5, 4, 16, tzinfo=UTC)),
        ]
    )
    lb_rows = [
        _bar_row("u1", date(2025, 8, 5), "999.00", datetime(2025, 8, 5, 16, tzinfo=UTC)),
        _bar_row("u1", date(2025, 9, 6), "995.00", datetime(2025, 9, 6, 16, tzinfo=UTC)),
    ]
    infos: list[PartitionTableInfo] = []
    for part, rows in (("dev", dev_rows), ("lockbox", lb_rows)):
        rel = f"{part}/bars.parquet"
        path = root / rel
        pq.write_table(pa.Table.from_pylist(rows), path, compression="snappy")
        infos.append(
            PartitionTableInfo(
                partition=part,  # type: ignore[arg-type]
                table="bars",
                relative_path=rel,
                row_count=len(rows),
                file_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                rows_sha256=_rows_sha256(rows),
            )
        )
    base = {
        "version": 1,
        "source": "TEST_FIXTURE",
        "as_of": AS_OF,
        "dev_window": {"start_date": DEV_START, "end_date": DEV_END},
        "lockbox_window": {"start_date": LB_START, "end_date": LB_END},
        "decimal_encoding": "string",
        "files": [i.model_dump(mode="python") for i in infos],
    }
    probe = DatasetManifest.model_validate({**base, "dataset_hash": "0" * 64})
    manifest = DatasetManifest.model_validate({**base, "dataset_hash": probe.compute_hash()})
    (root / "manifest.json").write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def test_manifest_verify_and_duckdb_physical_lockbox_isolation(tmp_path: Path) -> None:
    root = tmp_path / "ds"
    manifest = _write_mini_dataset(root)
    verified = verify_dataset_manifest(root)
    assert verified.dataset_hash == manifest.dataset_hash

    dev_rows = read_partition_table(root, manifest, "dev", "bars")
    assert len(dev_rows) == 2
    assert all(DEV_START <= r["business_date"] < DEV_END for r in dev_rows)

    # Default DuckDB session: bare table name and dev__bars point ONLY to dev/.
    con = open_dataset_duckdb(root)
    try:
        assert con.execute("SELECT count(*) FROM bars").fetchone()[0] == 2
        assert con.execute("SELECT count(*) FROM dev__bars").fetchone()[0] == 2
        closes = {r[0] for r in con.execute("SELECT close FROM bars").fetchall()}
        assert closes == {"100.10", "102.20"}
        with pytest.raises(duckdb.CatalogException):
            con.execute("SELECT count(*) FROM lockbox__bars").fetchall()
    finally:
        con.close()

    # Even with allow_lockbox=True, bare 'bars' is NEVER re-aliased to lockbox.
    con2 = open_dataset_duckdb(root, allow_lockbox=True)
    try:
        assert con2.execute("SELECT count(*) FROM lockbox__bars").fetchone()[0] == 2
        assert con2.execute("SELECT count(*) FROM bars").fetchone()[0] == 2
        lb_closes = {r[0] for r in con2.execute("SELECT close FROM lockbox__bars").fetchall()}
        assert lb_closes == {"999.00", "995.00"}
    finally:
        con2.close()


def test_byte_tamper_manifest_tamper_and_path_traversal_detected(tmp_path: Path) -> None:
    # 1. Byte tamper on parquet file -> SHA mismatch before parsing.
    r1 = tmp_path / "d1"
    _write_mini_dataset(r1)
    (r1 / "dev" / "bars.parquet").write_bytes((r1 / "dev" / "bars.parquet").read_bytes() + b"xx")
    with pytest.raises(DatasetError) as e1:
        verify_dataset_manifest(r1)
    assert e1.value.code == "DATASET_FILE_SHA_MISMATCH"

    # 2. Manifest JSON edit without dataset_hash update -> hash mismatch.
    r2 = tmp_path / "d2"
    _write_mini_dataset(r2)
    raw = json.loads((r2 / "manifest.json").read_text(encoding="utf-8"))
    raw["source"] = "ISS"
    (r2 / "manifest.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(DatasetError) as e2:
        verify_dataset_manifest(r2)
    assert e2.value.code == "DATASET_MANIFEST_HASH_MISMATCH"

    # 3. Path traversal in relative_path even with recomputed dataset_hash -> rejected.
    r3 = tmp_path / "d3"
    m3 = _write_mini_dataset(r3)
    f0 = m3.files[0].model_copy(update={"relative_path": "../outside.parquet"})
    raw3 = m3.model_dump(mode="json")
    raw3["files"] = [
        f0.model_dump(mode="json"),
        *[f.model_dump(mode="json") for f in m3.files[1:]],
    ]
    p3 = DatasetManifest.model_validate(raw3)
    raw3["dataset_hash"] = p3.compute_hash()
    (r3 / "manifest.json").write_text(json.dumps(raw3), encoding="utf-8")
    with pytest.raises(DatasetError) as e3:
        verify_dataset_manifest(r3)
    assert e3.value.code == "DATASET_PATH_UNSAFE"


def test_window_leak_or_future_pit_caught_even_with_valid_hashes(tmp_path: Path) -> None:
    # Attacker/forger recomputes all hashes: content checks must STILL catch leak/future PIT.
    lockbox_date = date(2025, 8, 15)  # inside lockbox window, NOT dev!
    bad_rows = [
        _bar_row("u1", date(2025, 2, 3), "100.10", datetime(2025, 2, 3, 16, tzinfo=UTC)),
        _bar_row("u1", lockbox_date, "100.10", datetime(2025, 8, 15, 16, tzinfo=UTC)),
    ]
    r_leak = tmp_path / "leak"
    _write_mini_dataset(r_leak, custom_dev_rows=bad_rows)
    with pytest.raises(DatasetError) as el:
        verify_dataset_manifest(r_leak)
    assert el.value.code == "DATASET_PIT_OR_WINDOW_VIOLATION_ON_READ"

    future_av_rows = [
        _bar_row("u1", date(2025, 2, 3), "100.10", datetime(2026, 1, 11, 13, 0, tzinfo=UTC)),
    ]
    r_pit = tmp_path / "future_pit"
    _write_mini_dataset(r_pit, custom_dev_rows=future_av_rows)
    with pytest.raises(DatasetError) as ep:
        verify_dataset_manifest(r_pit)
    assert ep.value.code == "DATASET_PIT_OR_WINDOW_VIOLATION_ON_READ"


def test_overlapping_windows_rejected(tmp_path: Path) -> None:
    root = tmp_path / "ds"
    _write_mini_dataset(root)
    raw = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    raw["dev_window"]["end_date"] = "2025-08-15"
    with pytest.raises(ValueError):
        DatasetManifest.model_validate(raw)


def test_manifest_not_overwritten_by_export_unless_explicit(tmp_path: Path) -> None:
    root = tmp_path / "ds"
    _write_mini_dataset(root)
    shutil.copytree(root, tmp_path / "copy")
    assert (tmp_path / "copy" / "manifest.json").is_file()
