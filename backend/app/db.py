"""SQLite 数据层：新库存量 + 未切换进程的存量副本 + 迁移办理台账。

两张存量表：
- `legacy_records`：未切换进程（旧工作台）的进程内存量，快照和切换都从这里取；
- `records`：切换后的 SQLite 存量，新进程读写这里，主键仍是原数字编号。

两侧都保留原编号。`legacy_event` 记录旧进程的每次写入（seq 水位用于区分
“快照前存量”和“快照后补报”），`snapshot_row` 固化快照，`batch` / `carryover`
是迁移办理清单与幂等账本。
"""
from __future__ import annotations

import contextvars
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    module       TEXT NOT NULL,
    id           INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT '',
    pending      INTEGER NOT NULL DEFAULT 0,
    abnormal     INTEGER NOT NULL DEFAULT 0,
    payload      TEXT NOT NULL,
    origin       TEXT NOT NULL DEFAULT 'active',
    source_batch TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (module, id)
);

CREATE TABLE IF NOT EXISTS legacy_records (
    module     TEXT NOT NULL,
    id         INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT '',
    pending    INTEGER NOT NULL DEFAULT 0,
    abnormal   INTEGER NOT NULL DEFAULT 0,
    payload    TEXT NOT NULL,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (module, id)
);

CREATE TABLE IF NOT EXISTS legacy_event (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    module      TEXT NOT NULL,
    event       TEXT NOT NULL,
    entity_id   INTEGER NOT NULL,
    payload     TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshot_row (
    batch_no   TEXT NOT NULL,
    module     TEXT NOT NULL,
    entity_id  INTEGER NOT NULL,
    payload    TEXT NOT NULL,
    PRIMARY KEY (batch_no, module, entity_id)
);

CREATE TABLE IF NOT EXISTS batch (
    batch_no       TEXT PRIMARY KEY,
    status         TEXT NOT NULL,
    note           TEXT,
    snapshot_seq   INTEGER NOT NULL DEFAULT 0,
    snapshot_at    TEXT,
    switched_at    TEXT,
    rolled_back_at TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS carryover (
    batch_no    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    entity_id   INTEGER NOT NULL,
    voyage_id   INTEGER,
    lane        TEXT NOT NULL,
    reason      TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (batch_no, kind, entity_id)
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

MIGRATED_MODULES = ("voyage", "cargo")

_LANE = contextvars.ContextVar("migration_lane", default=None)
LOCK = threading.RLock()
_CONN: sqlite3.Connection | None = None
_INIT_PATH: str | None = None
_SEEDED = False


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _database_path() -> str:
    return os.environ.get("VOYAGE_DB_PATH", "").strip() or settings.db_path


def _connect() -> sqlite3.Connection:
    global _CONN, _INIT_PATH, _SEEDED
    path = _database_path()
    if _CONN is not None and _INIT_PATH == path:
        return _CONN
    if _CONN is not None:
        _CONN.close()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _CONN, _INIT_PATH, _SEEDED = conn, path, False
    _seed_legacy_records()
    return conn


def reset_connection() -> None:
    """测试或换库文件时丢弃旧连接。"""
    global _CONN, _INIT_PATH, _SEEDED
    with LOCK:
        if _CONN is not None:
            _CONN.close()
        _CONN, _INIT_PATH, _SEEDED = None, None, False


def _seed_legacy_records() -> None:
    """首次建库：航次/货物示例数据进入未切换进程的存量副本，保留原编号。"""
    global _SEEDED
    if _SEEDED or _CONN is None:
        return
    from app.seed import SEED_ROWS

    conn = _CONN
    for module in MIGRATED_MODULES:
        count = conn.execute(
            "SELECT COUNT(*) AS total FROM legacy_records WHERE module=?", (module,)
        ).fetchone()
        if int(count["total"]) > 0:
            continue
        for row in SEED_ROWS.get(module, []):
            _write_legacy_row(conn, module, dict(row), updated_seq=0)
    _SEEDED = True


def get_state(key: str, default: str) -> str:
    with LOCK:
        row = _connect().execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_state(key: str, value: str) -> None:
    with LOCK:
        conn = _connect()
        conn.execute(
            "INSERT INTO state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def default_lane() -> str:
    return get_state("active_lane", "legacy")


def current_lane() -> str:
    override = _LANE.get()
    if override in ("legacy", "active"):
        return override
    return default_lane()


def set_request_lane(lane: str | None):
    return _LANE.set(lane)


def reset_request_lane(token) -> None:
    _LANE.reset(token)


def active_batch() -> str | None:
    return get_state("active_batch", "") or None


# ----------------------------------------------------------------------------
# 行编解码：两张存量表共用
# ----------------------------------------------------------------------------

def decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    entry = json.loads(row["payload"])
    entry["id"] = int(row["id"])
    entry["status"] = row["status"]
    entry["pending"] = bool(row["pending"])
    entry["abnormal"] = bool(row["abnormal"])
    return entry


def _encode(entry: dict[str, Any]) -> str:
    return json.dumps(
        {key: value for key, value in entry.items()
         if key not in ("id", "status", "pending", "abnormal")},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _write_legacy_row(
    conn: sqlite3.Connection, module: str, entry: dict[str, Any], *, updated_seq: int
) -> None:
    conn.execute(
        """
        INSERT INTO legacy_records(module, id, status, pending, abnormal, payload,
                                   updated_seq, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(module, id) DO UPDATE SET
            status=excluded.status, pending=excluded.pending,
            abnormal=excluded.abnormal, payload=excluded.payload,
            updated_seq=excluded.updated_seq, updated_at=excluded.updated_at
        """,
        (
            module,
            int(entry["id"]),
            str(entry.get("status", "")),
            1 if entry.get("pending") else 0,
            1 if entry.get("abnormal") else 0,
            _encode(entry),
            int(updated_seq),
            utc_now(),
        ),
    )


def _write_records_row(
    conn: sqlite3.Connection,
    module: str,
    entry: dict[str, Any],
    *,
    origin: str,
    source_batch: str | None,
) -> None:
    existing = conn.execute(
        "SELECT created_at FROM records WHERE module=? AND id=?",
        (module, int(entry["id"])),
    ).fetchone()
    created_at = existing["created_at"] if existing else utc_now()
    conn.execute(
        """
        INSERT INTO records(module, id, status, pending, abnormal, payload,
                            origin, source_batch, created_at, updated_at)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(module, id) DO UPDATE SET
            status=excluded.status, pending=excluded.pending,
            abnormal=excluded.abnormal, payload=excluded.payload,
            origin=excluded.origin,
            source_batch=COALESCE(excluded.source_batch, records.source_batch),
            updated_at=excluded.updated_at
        """,
        (
            module,
            int(entry["id"]),
            str(entry.get("status", "")),
            1 if entry.get("pending") else 0,
            1 if entry.get("abnormal") else 0,
            _encode(entry),
            origin,
            source_batch,
            created_at,
            utc_now(),
        ),
    )


# ----------------------------------------------------------------------------
# 未切换进程存量
# ----------------------------------------------------------------------------

def legacy_rows(module: str) -> list[dict[str, Any]]:
    with LOCK:
        rows = _connect().execute(
            "SELECT * FROM legacy_records WHERE module=? ORDER BY id", (module,)
        ).fetchall()
    return [decode_row(row) for row in rows]  # type: ignore[misc]


def legacy_row(module: str, entry_id: int) -> dict[str, Any] | None:
    with LOCK:
        row = _connect().execute(
            "SELECT * FROM legacy_records WHERE module=? AND id=?", (module, entry_id)
        ).fetchone()
    return decode_row(row)


def write_legacy(module: str, entry: dict[str, Any], event: str) -> dict[str, Any]:
    """未切换进程写入自己的存量，并追加迁移日志。"""
    with LOCK:
        conn = _connect()
        cursor = conn.execute(
            "INSERT INTO legacy_event(module, event, entity_id, payload, recorded_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (module, event, int(entry["id"]),
             json.dumps(entry, ensure_ascii=False), utc_now()),
        )
        seq = int(cursor.lastrowid)
        _write_legacy_row(conn, module, entry, updated_seq=seq)
    return legacy_row(module, int(entry["id"])) or entry


def legacy_events(after_seq: int = 0) -> list[dict[str, Any]]:
    with LOCK:
        rows = _connect().execute(
            "SELECT * FROM legacy_event WHERE seq > ? ORDER BY seq", (after_seq,)
        ).fetchall()
    return [
        {
            "seq": int(row["seq"]),
            "module": row["module"],
            "event": row["event"],
            "entity_id": int(row["entity_id"]),
            "payload": json.loads(row["payload"]),
            "recorded_at": row["recorded_at"],
        }
        for row in rows
    ]


def max_legacy_seq() -> int:
    with LOCK:
        row = _connect().execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM legacy_event"
        ).fetchone()
    return int(row["seq"])


# ----------------------------------------------------------------------------
# 新库存量
# ----------------------------------------------------------------------------

def rows(module: str) -> list[dict[str, Any]]:
    with LOCK:
        result = _connect().execute(
            "SELECT * FROM records WHERE module=? ORDER BY id", (module,)
        ).fetchall()
    return [decode_row(row) for row in result]  # type: ignore[misc]


def row(module: str, entry_id: int) -> dict[str, Any] | None:
    with LOCK:
        result = _connect().execute(
            "SELECT * FROM records WHERE module=? AND id=?", (module, entry_id)
        ).fetchone()
    return decode_row(result)


def row_meta(module: str, entry_id: int) -> dict[str, Any] | None:
    with LOCK:
        result = _connect().execute(
            "SELECT origin, source_batch FROM records WHERE module=? AND id=?",
            (module, entry_id),
        ).fetchone()
    return dict(result) if result else None


def next_id(module: str) -> int:
    """下一个编号：新库、未切换存量、日志待补报都不能重号。"""
    with LOCK:
        conn = _connect()
        a = conn.execute(
            "SELECT COALESCE(MAX(id),0) AS m FROM records WHERE module=?", (module,)
        ).fetchone()["m"]
        b = conn.execute(
            "SELECT COALESCE(MAX(id),0) AS m FROM legacy_records WHERE module=?", (module,)
        ).fetchone()["m"]
        c = conn.execute(
            "SELECT COALESCE(MAX(entity_id),0) AS m FROM legacy_event WHERE module=?",
            (module,),
        ).fetchone()["m"]
    return max(int(a), int(b), int(c)) + 1


def write_record(
    module: str, entry: dict[str, Any], *, origin: str = "active",
    source_batch: str | None = None,
) -> dict[str, Any]:
    with LOCK:
        conn = _connect()
        _write_records_row(conn, module, entry, origin=origin, source_batch=source_batch)
    return row(module, int(entry["id"])) or entry


def replace_snapshot_rows(batch_no: str, module: str, entries: list[dict[str, Any]]) -> int:
    """用给定存量替换本办理号的快照副本；同一办理号重复快照不新增行。"""
    with LOCK:
        conn = _connect()
        conn.execute(
            "DELETE FROM snapshot_row WHERE batch_no=? AND module=?", (batch_no, module)
        )
        for entry in entries:
            conn.execute(
                "INSERT INTO snapshot_row(batch_no, module, entity_id, payload) "
                "VALUES(?, ?, ?, ?)",
                (batch_no, module, int(entry["id"]),
                 json.dumps(entry, ensure_ascii=False)),
            )
    return len(entries)


def snapshot_rows(batch_no: str, module: str) -> list[dict[str, Any]]:
    with LOCK:
        result = _connect().execute(
            "SELECT payload FROM snapshot_row WHERE batch_no=? AND module=? "
            "ORDER BY entity_id",
            (batch_no, module),
        ).fetchall()
    return [json.loads(item["payload"]) for item in result]


def snapshot_count(batch_no: str) -> int:
    with LOCK:
        result = _connect().execute(
            "SELECT COUNT(*) AS total FROM snapshot_row WHERE batch_no=?", (batch_no,)
        ).fetchone()
    return int(result["total"])


def _batch_dict(item: sqlite3.Row) -> dict[str, Any]:
    return {
        "batch_no": item["batch_no"],
        "status": item["status"],
        "note": item["note"] or "",
        "snapshot_seq": int(item["snapshot_seq"]),
        "snapshot_at": item["snapshot_at"],
        "switched_at": item["switched_at"],
        "rolled_back_at": item["rolled_back_at"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


def ensure_batch(batch_no: str, note: str | None = None) -> dict[str, Any]:
    with LOCK:
        conn = _connect()
        existing = conn.execute(
            "SELECT * FROM batch WHERE batch_no=?", (batch_no,)
        ).fetchone()
        if existing is None:
            now = utc_now()
            conn.execute(
                "INSERT INTO batch(batch_no, status, note, created_at, updated_at) "
                "VALUES(?, 'planned', ?, ?, ?)",
                (batch_no, note, now, now),
            )
            existing = conn.execute(
                "SELECT * FROM batch WHERE batch_no=?", (batch_no,)
            ).fetchone()
    return _batch_dict(existing)  # type: ignore[arg-type]


def get_batch(batch_no: str) -> dict[str, Any] | None:
    with LOCK:
        item = _connect().execute(
            "SELECT * FROM batch WHERE batch_no=?", (batch_no,)
        ).fetchone()
    return _batch_dict(item) if item else None


def list_batches() -> list[dict[str, Any]]:
    with LOCK:
        result = _connect().execute(
            "SELECT * FROM batch ORDER BY created_at, batch_no"
        ).fetchall()
    return [_batch_dict(item) for item in result]


def update_batch(batch_no: str, **fields: Any) -> dict[str, Any]:
    allowed = {
        "status", "note", "snapshot_seq", "snapshot_at",
        "switched_at", "rolled_back_at",
    }
    values = {key: value for key, value in fields.items() if key in allowed}
    values["updated_at"] = utc_now()
    assignments = ", ".join(f"{key}=?" for key in values)
    with LOCK:
        _connect().execute(
            f"UPDATE batch SET {assignments} WHERE batch_no=?",
            (*values.values(), batch_no),
        )
    return get_batch(batch_no)  # type: ignore[return-value]


def upsert_carryover(
    batch_no: str, kind: str, entity_id: int, *,
    voyage_id: int | None, lane: str, reason: str,
) -> None:
    with LOCK:
        _connect().execute(
            """
            INSERT INTO carryover(batch_no, kind, entity_id, voyage_id, lane, reason, recorded_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_no, kind, entity_id) DO UPDATE SET
                voyage_id=COALESCE(carryover.voyage_id, excluded.voyage_id),
                lane=excluded.lane,
                reason=CASE
                    WHEN excluded.reason = '切换时承接补报' THEN excluded.reason
                    ELSE carryover.reason
                END,
                recorded_at=excluded.recorded_at
            """,
            (batch_no, kind, entity_id, voyage_id, lane, reason, utc_now()),
        )


def carryover_rows(batch_no: str, kind: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM carryover WHERE batch_no=?"
    params: list[Any] = [batch_no]
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    sql += " ORDER BY kind, entity_id"
    with LOCK:
        result = _connect().execute(sql, tuple(params)).fetchall()
    return [
        {
            "batch_no": item["batch_no"],
            "kind": item["kind"],
            "entity_id": int(item["entity_id"]),
            "voyage_id": int(item["voyage_id"]) if item["voyage_id"] is not None else None,
            "lane": item["lane"],
            "reason": item["reason"],
            "recorded_at": item["recorded_at"],
        }
        for item in result
    ]
