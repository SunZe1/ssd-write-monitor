"""SQLite 本地历史主存引擎（WAL 模式、零额外依赖、幂等写入）。"""
from collections import defaultdict
from datetime import date, datetime, timedelta
import logging
from pathlib import Path
import sqlite3
import threading

from config_manager import DATA_DIR

LOG = logging.getLogger(__name__)
GIB = 1024 ** 3
TIB = 1024 ** 4
EXPORT_DIR = Path(DATA_DIR) / "v2"
DB_NAME = "monitor.db"
PROCESS_SCOPE = "整机进程 I/O 参考，未归属到具体硬盘"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    record_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    disk_id TEXT NOT NULL,
    name TEXT,
    model TEXT,
    serial TEXT,
    device TEXT,
    total_bytes TEXT,
    delta_bytes TEXT,
    today_bytes INTEGER,
    unallocated_bytes INTEGER,
    temperature INTEGER,
    interval_start TEXT,
    note TEXT,
    health_percent INTEGER,
    percentage_used INTEGER,
    health_warning TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_disk_time ON samples(disk_id, timestamp);

CREATE TABLE IF NOT EXISTS daily_summary (
    date TEXT NOT NULL,
    disk_id TEXT NOT NULL,
    name TEXT,
    written_bytes INTEGER NOT NULL,
    unallocated_bytes INTEGER NOT NULL,
    start_bytes INTEGER NOT NULL,
    end_bytes INTEGER NOT NULL,
    readings INTEGER NOT NULL,
    sampled_at TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY(date, disk_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_summary(date);

CREATE TABLE IF NOT EXISTS process_activity (
    record_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    name TEXT,
    pid INTEGER,
    delta_bytes INTEGER,
    scope TEXT
);
CREATE INDEX IF NOT EXISTS idx_process_time ON process_activity(timestamp);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class HistoryStore:
    """线程安全的 SQLite 历史存储；每次操作短连接并显式关闭，避免 Windows 文件句柄占用。"""

    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else EXPORT_DIR
        self.db_path = self.directory / DB_NAME
        self._lock = threading.RLock()
        self._initialized = False

    def _connect(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if not self._initialized:
            conn.executescript(_SCHEMA)
            self._initialized = True
        return conn

    def ingest_batches(self, batches):
        if not batches:
            return
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    for batch in batches:
                        for item in batch.get("samples", []):
                            conn.execute(
                                """INSERT OR IGNORE INTO samples (
                                    record_id, timestamp, disk_id, name, model, serial, device,
                                    total_bytes, delta_bytes, today_bytes, unallocated_bytes,
                                    temperature, interval_start, note, health_percent,
                                    percentage_used, health_warning
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    item["record_id"], item["timestamp"], item["disk_id"],
                                    item.get("name"), item.get("model"), item.get("serial"),
                                    item.get("device"), str(item["total_bytes"]), str(item["delta_bytes"]),
                                    int(item.get("today_bytes", 0)), int(item.get("unallocated_bytes", 0)),
                                    item.get("temperature"), item.get("interval_start"),
                                    item.get("note", ""), item.get("health_percent"),
                                    item.get("percentage_used"), item.get("health_warning", ""),
                                ),
                            )
                        for item in batch.get("days", []):
                            conn.execute(
                                """INSERT INTO daily_summary (
                                    date, disk_id, name, written_bytes, unallocated_bytes,
                                    start_bytes, end_bytes, readings, sampled_at, note
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(date, disk_id) DO UPDATE SET
                                    name=excluded.name,
                                    written_bytes=excluded.written_bytes,
                                    unallocated_bytes=excluded.unallocated_bytes,
                                    start_bytes=excluded.start_bytes,
                                    end_bytes=excluded.end_bytes,
                                    readings=excluded.readings,
                                    sampled_at=excluded.sampled_at,
                                    note=excluded.note
                                WHERE excluded.sampled_at >= daily_summary.sampled_at""",
                                (
                                    item["date"], item["disk_id"], item.get("name"),
                                    int(item.get("written_bytes", 0)),
                                    int(item.get("unallocated_bytes", 0)),
                                    int(item.get("start_bytes", 0)),
                                    int(item.get("end_bytes", 0)),
                                    int(item.get("readings", 0)),
                                    item.get("sampled_at", ""),
                                    item.get("note", ""),
                                ),
                            )
                        for item in batch.get("processes", []):
                            conn.execute(
                                """INSERT OR IGNORE INTO process_activity (
                                    record_id, timestamp, name, pid, delta_bytes, scope
                                ) VALUES (?, ?, ?, ?, ?, ?)""",
                                (
                                    item["record_id"], item["timestamp"], item.get("name"),
                                    item.get("pid"), int(item.get("delta_bytes", 0)),
                                    PROCESS_SCOPE,
                                ),
                            )
            finally:
                conn.close()

    def seed_from_excel(self, directory=None):
        """首次启用 SQLite 时只读回填已有 daily_summary.xlsx（幂等，不修改原文件）。"""
        root = Path(directory) if directory is not None else self.directory
        xlsx_path = root / "daily_summary.xlsx"
        with self._lock:
            conn = self._connect()
            try:
                marker = conn.execute(
                    "SELECT value FROM meta WHERE key = ?", ("seeded_v2_xlsx",)
                ).fetchone()
                if marker:
                    return False
                if xlsx_path.exists():
                    from openpyxl import load_workbook
                    from csv_logger import DAILY_COLUMNS, _records

                    book = load_workbook(xlsx_path, read_only=True, data_only=True)
                    try:
                        sheet = book.active
                        expected = [label for _, label in DAILY_COLUMNS]
                        if [cell.value for cell in sheet[1]] != expected:
                            raise ValueError("日汇总表头不匹配")
                        rows = _records(sheet, DAILY_COLUMNS)
                    finally:
                        book.close()
                    with conn:
                        for row in rows:
                            if not row.get("date") or not row.get("disk_id"):
                                continue
                            conn.execute(
                                """INSERT OR IGNORE INTO daily_summary (
                                    date, disk_id, name, written_bytes, unallocated_bytes,
                                    start_bytes, end_bytes, readings, sampled_at, note
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (
                                    str(row["date"]), str(row["disk_id"]), row.get("name") or "",
                                    round(float(row.get("written_gib") or 0) * GIB),
                                    round(float(row.get("unallocated_gib") or 0) * GIB),
                                    round(float(row.get("start_tib") or 0) * TIB),
                                    round(float(row.get("end_tib") or 0) * TIB),
                                    int(row.get("readings") or 0),
                                    str(row.get("sampled_at") or ""),
                                    str(row.get("note") or ""),
                                ),
                            )
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            ("seeded_v2_xlsx", datetime.now().isoformat(timespec="seconds")),
                        )
                    return True
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        ("seeded_v2_xlsx", datetime.now().isoformat(timespec="seconds")),
                    )
                return False
            finally:
                conn.close()

    def get_recent_daily(self, today):
        cutoff = (today - timedelta(days=6)).isoformat()
        end = today.isoformat()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """SELECT date, disk_id, name, written_bytes, unallocated_bytes,
                              start_bytes, end_bytes, readings, sampled_at, note
                       FROM daily_summary
                       WHERE date BETWEEN ? AND ?
                       ORDER BY date, disk_id""",
                    (cutoff, end),
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "date": row["date"],
                "disk_id": row["disk_id"],
                "name": row["name"] or "",
                "written_gib": (row["written_bytes"] or 0) / GIB,
                "unallocated_gib": (row["unallocated_bytes"] or 0) / GIB,
                "start_tib": (row["start_bytes"] or 0) / TIB,
                "end_tib": (row["end_bytes"] or 0) / TIB,
                "readings": row["readings"] or 0,
                "sampled_at": row["sampled_at"] or "",
                "note": row["note"] or "",
            }
            for row in rows
        ]

    def get_recent_trend(self, disk_id=None, days=90, today=None):
        today = today or date.today()
        fetch_cutoff = (today - timedelta(days=days + 5)).isoformat()
        report_cutoff = (today - timedelta(days=days - 1)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                if disk_id is None:
                    rows = conn.execute(
                        """SELECT date, disk_id, name, written_bytes, unallocated_bytes,
                                  end_bytes, sampled_at, note
                           FROM daily_summary
                           WHERE date >= ?
                           ORDER BY date, disk_id""",
                        (fetch_cutoff,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT date, disk_id, name, written_bytes, unallocated_bytes,
                                  end_bytes, sampled_at, note
                           FROM daily_summary
                           WHERE date >= ? AND disk_id = ?
                           ORDER BY date""",
                        (fetch_cutoff, disk_id),
                    ).fetchall()
            finally:
                conn.close()
        by_disk = defaultdict(dict)
        for row in rows:
            by_disk[row["disk_id"]][date.fromisoformat(row["date"])] = (row["written_bytes"] or 0) / GIB
        result = []
        for row in rows:
            if row["date"] < report_cutoff:
                continue
            day = date.fromisoformat(row["date"])
            window = by_disk[row["disk_id"]]
            values = [
                window[candidate] for candidate in (day - timedelta(days=n) for n in range(7))
                if candidate in window
            ]
            result.append({
                "date": row["date"],
                "disk_id": row["disk_id"],
                "name": row["name"] or "",
                "written_gib": (row["written_bytes"] or 0) / GIB,
                "avg_7d_gib": sum(values) / len(values) if values else 0.0,
                "sample_days": len(values),
                "unallocated_gib": (row["unallocated_bytes"] or 0) / GIB,
                "end_tib": (row["end_bytes"] or 0) / TIB,
                "sampled_at": row["sampled_at"] or "",
                "note": row["note"] or "",
            })
        return result
