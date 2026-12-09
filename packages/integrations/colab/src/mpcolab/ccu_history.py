"""Colab compute-unit (CCU) history store and one-time legacy history import.

Canonical owner of ``CcuStore`` (per-account balance history backed by ``mpcore.sqlite.SqliteStore``
with schema migrations, indexes, ``math.isfinite`` validation, change/heartbeat deduplication, and
90-day retention).

Migration sources, in this order:
* the legacy workspace cache database table ``colab_ccu(account, t, bal, rate, cnt)``; rows with an
  empty account belong to the registry's ``legacy_account`` (and are skipped when none is named),
  matching the legacy binding rule (``colab_ccu_meta.legacy_account`` wins once bound);
* each registry account's own ``~/.config/colab-cli/colab.log`` (``Response Body`` balance lines),
  only for accounts that still have no imported rows.

The legacy database is opened read-only. Rows are written through the target store's ``record``
method in time order, so its de-duplication and heartbeat rules apply exactly as for live samples.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from contextlib import closing
import importlib
import math
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

from mpcore.sqlite import Migration, SqliteStore

from .slots import AccountError, Registry, load_registry

_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ - .* - Response Body:")
_LOG_BAL_RE = re.compile(r'"currentBalance"\s*:\s*([0-9.]+)')
_LOG_RATE_RE = re.compile(r'"consumptionRateHourly"\s*:\s*([0-9.]+)')
_LOG_CNT_RE = re.compile(r'"assignmentsCount"\s*:\s*(\d+)')
_LOG_BUFFER_LIMIT = 1000

CCU_RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
_CCU_RETENTION_S = 90 * 86400
_CCU_MIN_GAP_S = 30
_CCU_HEARTBEAT_S = 900
_CCU_DDL = (
    "CREATE TABLE IF NOT EXISTS colab_ccu (id INTEGER PRIMARY KEY, account TEXT NOT NULL, t INTEGER NOT NULL, "
    "bal REAL NOT NULL, rate REAL NOT NULL, cnt INTEGER NOT NULL);"
    "CREATE INDEX IF NOT EXISTS colab_ccu_account_t ON colab_ccu(account, t);"
    "CREATE INDEX IF NOT EXISTS colab_ccu_t ON colab_ccu(t);"
)

Row = tuple[str, int, float, float, int]


def _ccu_spent(rows: Sequence[Sequence[Any]]) -> float:
    if len(rows) < 2:
        return 0.0
    spent, prev = 0.0, rows[0][1]
    for row in rows[1:]:
        if prev - row[1] > 0:
            spent += prev - row[1]
        prev = row[1]
    return round(spent, 2)


def _downsample(rows: Sequence[Sequence[Any]], max_pts: int = 120) -> list[list[Any]]:
    def point(row: Sequence[Any]) -> list[Any]:
        return [int(row[0]), round(float(row[1]), 2), round(float(row[2]), 2)]

    if len(rows) <= max_pts:
        return [point(r) for r in rows]
    inner = rows[1:-1]
    keep = max_pts - 2
    step = len(inner) / float(keep)
    return [point(rows[0]), *(point(inner[min(len(inner) - 1, int(i * step))]) for i in range(keep)), point(rows[-1])]


class CcuStore:
    """Per-account Colab compute-unit balance history with change/heartbeat de-duplication and 90-day retention."""

    def __init__(self, path: Path) -> None:
        self._db = SqliteStore(path, [Migration(1, "colab_ccu", _CCU_DDL)])

    def close(self) -> None:
        """Close the database connection."""
        self._db.close()

    def record(self, account: str, t_s: float, bal: Any, rate: Any, cnt: Any) -> bool:
        """Insert a sample unless it is unchanged within the heartbeat window; missing numbers are never zeros."""
        if not account or any(v is None for v in (bal, rate, cnt)):
            return False
        if not all(math.isfinite(float(v)) for v in (bal, rate, cnt)):
            return False
        ts, b, r, n = int(t_s), round(float(bal), 4), round(float(rate), 4), int(cnt)

        def tx(conn: sqlite3.Connection) -> bool:
            nonlocal ts
            last = conn.execute(
                "SELECT t, bal, rate, cnt FROM colab_ccu WHERE account=? ORDER BY t DESC, id DESC LIMIT 1",
                (account,),
            ).fetchone()
            if last is not None:
                lt, lb, lr, ln = int(last[0]), float(last[1]), float(last[2]), int(last[3])
                dt = ts - lt
                changed = abs(b - lb) >= 0.01 or abs(r - lr) >= 0.01 or n != ln
                if dt <= 0:
                    if not changed:
                        return False
                    ts = lt + 1
                elif not changed and dt < _CCU_HEARTBEAT_S:
                    return False
                elif changed and abs(b - lb) < 0.01 and r == lr and n == ln and dt < _CCU_MIN_GAP_S:
                    return False
            conn.execute(
                "INSERT INTO colab_ccu(account, t, bal, rate, cnt) VALUES (?, ?, ?, ?, ?)",
                (account, ts, b, r, n),
            )
            return True

        return self._db.transaction(tx)

    def trend(self, account: str, range_key: str = "24h", now_s: float | None = None) -> dict[str, Any]:
        """Return the downsampled curve for the range and the spend over 1h/24h/7d/30d (None without data)."""
        rk = range_key if range_key in CCU_RANGES else "24h"
        now = int(time.time() if now_s is None else now_s)
        cut_30d = now - CCU_RANGES["30d"]

        def read(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
            anchor = conn.execute(
                "SELECT t, bal, rate, cnt FROM colab_ccu WHERE account=? AND t < ? ORDER BY t DESC, id DESC LIMIT 1",
                (account, cut_30d),
            ).fetchall()
            rows = conn.execute(
                "SELECT t, bal, rate, cnt FROM colab_ccu WHERE account=? AND t >= ? ORDER BY t ASC, id ASC",
                (account, cut_30d),
            ).fetchall()
            return [tuple(r) for r in anchor] + [tuple(r) for r in rows]

        rows_30d = self._db.read(read)

        def window(seconds: int) -> list[tuple[Any, ...]]:
            cut = now - seconds
            before, inside = None, []
            for row in rows_30d:
                if row[0] < cut:
                    before = row
                else:
                    inside.append(row)
            return [before, *inside] if before and inside else inside

        spent = {
            k: (_ccu_spent(rows) if (rows := window(CCU_RANGES[k])) else None)
            for k in ("1h", "24h", "7d", "30d")
        }
        cut_sel = now - CCU_RANGES[rk]
        selected = [(max(int(r[0]), cut_sel), r[1], r[2], r[3]) for r in window(CCU_RANGES[rk])]
        return {"account": account, "range": rk, "spent": spent, "points": _downsample(selected)}

    def sweep(self, now_s: float | None = None) -> int:
        """Delete samples older than the 90-day retention window; return the number removed."""
        cutoff = int(time.time() if now_s is None else now_s) - _CCU_RETENTION_S
        return self._db.transaction(lambda c: c.execute("DELETE FROM colab_ccu WHERE t < ?", (cutoff,)).rowcount or 0)


def parse_colab_log(text: str) -> list[tuple[int, float, float, int]]:
    """Extract (epoch seconds, balance, hourly rate, assignment count) from colab.log text."""
    points: list[tuple[int, float, float, int]] = []
    current: int | None = None
    buffer = ""
    for line in (text or "").splitlines():
        match = _LOG_TS_RE.match(line)
        if match:
            try:
                current = int(time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")))
            except ValueError:
                current = None
            buffer = line
            continue
        if current is None or len(buffer) >= _LOG_BUFFER_LIMIT:
            continue
        buffer += line
        balance = _LOG_BAL_RE.search(buffer)
        if balance:
            rate = _LOG_RATE_RE.search(buffer)
            count = _LOG_CNT_RE.search(buffer)
            try:
                points.append((
                    current,
                    round(float(balance.group(1)), 4),
                    round(float(rate.group(1)), 4) if rate else 0.0,
                    int(count.group(1)) if count else 0,
                ))
            except ValueError:
                pass
            current, buffer = None, ""
    return points


def legacy_rows(db_path: Path, registry: Registry) -> Iterator[Row]:
    """Rows of the legacy ``colab_ccu`` table with unscoped rows bound to the legacy account."""
    uri = f"file:{db_path}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "colab_ccu" not in tables:
            return
        bound = None
        if "colab_ccu_meta" in tables:
            found = conn.execute("SELECT v FROM colab_ccu_meta WHERE k='legacy_account'").fetchone()
            bound = found[0] if found else None
        legacy = bound or (registry.resolve(registry.legacy_account).account_id if registry.legacy_account else None)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(colab_ccu)")}
        select = "account, t, bal, rate, cnt" if "account" in columns else "'' , t, bal, rate, cnt"
        for account, t, bal, rate, cnt in conn.execute(f"SELECT {select} FROM colab_ccu ORDER BY t"):
            owner = account or legacy
            if owner:
                yield owner, int(t), float(bal), float(rate), int(cnt)


def log_rows(registry: Registry, skip: set[str]) -> Iterator[Row]:
    """colab.log rows for accounts not in ``skip``, each account's points de-duplicated by second."""
    for account in registry.accounts:
        if account.account_id in skip:
            continue
        path = account.home / ".config" / "colab-cli" / "colab.log"
        if not path.is_file():
            continue
        points = {
            t: (t, bal, rate, cnt)
            for t, bal, rate, cnt in parse_colab_log(path.read_text(encoding="utf-8", errors="ignore"))
        }
        for t, bal, rate, cnt in sorted(points.values()):
            yield account.account_id, t, bal, rate, cnt


def migrate(registry: Registry, legacy_db: Path | None, store: Any) -> dict[str, int]:
    """Import legacy rows then log rows through ``store.record``; return counts per source."""
    counts = {"database": 0, "log": 0}
    seen: set[str] = set()
    if legacy_db is not None and legacy_db.is_file():
        for account, t, bal, rate, cnt in legacy_rows(legacy_db, registry):
            seen.add(account)
            counts["database"] += int(bool(store.record(account, t, bal, rate, cnt)))
    for account, t, bal, rate, cnt in log_rows(registry, seen):
        counts["log"] += int(bool(store.record(account, t, bal, rate, cnt)))
    return counts


def _load_store(spec: str | None, target: Path) -> Any:
    if not spec:
        return CcuStore(target)
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)(target)


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m mpcolab.ccu_history --target DB [--legacy-db tr.db] [--registry FILE]``."""
    parser = argparse.ArgumentParser(prog="colab-ccu-migrate", description=__doc__.splitlines()[0])
    parser.add_argument("--target", type=Path, required=True, help="Colab CCU history database")
    parser.add_argument("--legacy-db", type=Path, help="legacy workspace cache database (read-only)")
    parser.add_argument("--registry", type=Path, help="Colab account registry (default: COLAB_ACCOUNTS_FILE)")
    parser.add_argument("--store", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        registry = load_registry(args.registry)
    except AccountError as exc:
        print(f"colab ccu migrate: {exc}", file=sys.stderr)
        return 2
    store = _load_store(args.store, args.target)
    try:
        counts = migrate(registry, args.legacy_db, store)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    print(f"Imported {counts['database']} database samples and {counts['log']} colab.log samples into {args.target}.")
    return 0


__all__ = [
    "CCU_RANGES",
    "CcuStore",
    "Row",
    "legacy_rows",
    "log_rows",
    "main",
    "migrate",
    "parse_colab_log",
]


if __name__ == "__main__":
    raise SystemExit(main())
