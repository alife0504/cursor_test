"""tw-hawk 主檔被鎖時改讀 ro/ 副本。"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from app.services.twhawk_service import open_twofc

pytestmark = pytest.mark.unit


def _make(path: Path, value: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path))
    con.execute(f"CREATE TABLE t AS SELECT {value} AS v")
    con.close()


def _value(path: Path) -> int:
    con = open_twofc(str(path))
    try:
        return int(con.execute("SELECT v FROM t").fetchone()[0])
    finally:
        con.close()


def test_live_first_then_readonly_copy(tmp_path: Path) -> None:
    live = tmp_path / "twofc.duckdb"
    _make(live, 1)
    _make(tmp_path / "ro" / "twofc.duckdb", 2)
    assert _value(live) == 1
    live.unlink()
    assert _value(live) == 2
