import contextlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Database:
    """Thread-safe SQLite wrapper for jobs, history, presets, and pronunciation dictionary."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    original_text TEXT NOT NULL,
                    processed_text TEXT NOT NULL,
                    voice_code TEXT NOT NULL,
                    speed REAL NOT NULL DEFAULT 1.0,
                    audio_type TEXT NOT NULL DEFAULT 'mp3',
                    bitrate INTEGER NOT NULL DEFAULT 128,
                    char_count INTEGER NOT NULL DEFAULT 0,
                    chunk_count INTEGER NOT NULL DEFAULT 1,
                    completed_chunks INTEGER NOT NULL DEFAULT 0,
                    progress INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    status_detail TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    auto_merge INTEGER NOT NULL DEFAULT 1,
                    output_files_json TEXT DEFAULT '[]',
                    final_file TEXT DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL DEFAULT 0,
                    batch_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS presets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    voice_code TEXT NOT NULL,
                    speed REAL NOT NULL DEFAULT 1.0,
                    audio_type TEXT NOT NULL DEFAULT 'mp3',
                    bitrate INTEGER NOT NULL DEFAULT 128,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dictionary (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_term TEXT NOT NULL UNIQUE,
                    replacement TEXT NOT NULL,
                    is_regex INTEGER NOT NULL DEFAULT 0,
                    case_sensitive INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
                CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);
                """
            )

    def seed_default_presets(self, presets: List[Dict[str, Any]]) -> None:
        with self._lock, self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM presets").fetchone()[0]
            if count > 0:
                return
            now = _now_iso()
            for p in presets:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO presets (name, voice_code, speed, audio_type, bitrate, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        p["name"],
                        p["voice_code"],
                        float(p.get("speed", 1.0)),
                        p.get("audio_type", "mp3"),
                        int(p.get("bitrate", 128)),
                        now,
                    ),
                )

    def recover_interrupted_jobs(self) -> int:
        """Mark jobs left in active states from an unexpected shutdown as 'interrupted'."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'interrupted',
                    status_detail = 'Bị gián đoạn do tắt ứng dụng đột ngột',
                    updated_at = ?
                WHERE status IN ('sending', 'rendering', 'running', 'paused')
                """,
                (_now_iso(),),
            )
            return cur.rowcount

    def _row_to_job(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["output_files"] = json.loads(d.get("output_files_json") or "[]")
        except Exception:
            d["output_files"] = []
        d["auto_merge"] = bool(d.get("auto_merge", 1))
        return d

    def create_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, title, original_text, processed_text, voice_code, speed,
                    audio_type, bitrate, char_count, chunk_count, completed_chunks,
                    progress, status, status_detail, error_message, retry_count,
                    auto_merge, output_files_json, final_file, file_size,
                    duration_seconds, batch_id, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["id"],
                    job["title"],
                    job["original_text"],
                    job["processed_text"],
                    job["voice_code"],
                    float(job.get("speed", 1.0)),
                    job.get("audio_type", "mp3"),
                    int(job.get("bitrate", 128)),
                    int(job.get("char_count", len(job["processed_text"]))),
                    int(job.get("chunk_count", 1)),
                    int(job.get("completed_chunks", 0)),
                    int(job.get("progress", 0)),
                    job.get("status", "pending"),
                    job.get("status_detail", "Đang chờ trong hàng đợi"),
                    job.get("error_message", ""),
                    int(job.get("retry_count", 0)),
                    1 if job.get("auto_merge", True) else 0,
                    json.dumps(job.get("output_files", []), ensure_ascii=False),
                    job.get("final_file", ""),
                    int(job.get("file_size", 0)),
                    float(job.get("duration_seconds", 0.0)),
                    job.get("batch_id", ""),
                    now,
                    now,
                    "",
                ),
            )
        return self.get_job(job["id"])  # type: ignore

    def update_job(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            return self.get_job(job_id)
        if "output_files" in fields:
            fields["output_files_json"] = json.dumps(fields.pop("output_files"), ensure_ascii=False)
        if "auto_merge" in fields:
            fields["auto_merge"] = 1 if fields["auto_merge"] else 0
        fields["updated_at"] = _now_iso()

        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        vals = list(fields.values()) + [job_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", vals)
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None

    def list_jobs(
        self,
        statuses: Optional[List[str]] = None,
        search: str = "",
        voice_code: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if search:
            clauses.append("(title LIKE ? OR original_text LIKE ? OR id LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like, like])
        if voice_code:
            clauses.append("voice_code = ?")
            params.append(voice_code)
        if date_from:
            clauses.append("created_at >= ?")
            params.append(f"{date_from} 00:00:00")
        if date_to:
            clauses.append("created_at <= ?")
            params.append(f"{date_to} 23:59:59")

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_job(r) for r in rows]

    def delete_job(self, job_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            return cur.rowcount > 0

    def delete_jobs_bulk(self, job_ids: List[str]) -> int:
        if not job_ids:
            return 0
        placeholders = ",".join("?" for _ in job_ids)
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", job_ids)
            return cur.rowcount

    def get_stats(self) -> Dict[str, Any]:
        now = datetime.now()
        today_start = now.strftime("%Y-%m-%d 00:00:00")
        week_start = (now - timedelta(days=7)).strftime("%Y-%m-%d 00:00:00")
        month_start = (now - timedelta(days=30)).strftime("%Y-%m-%d 00:00:00")

        with self._lock, self._connect() as conn:
            def _sum_chars(since: Optional[str] = None) -> int:
                if since:
                    r = conn.execute(
                        "SELECT COALESCE(SUM(char_count), 0) FROM jobs WHERE status = 'completed' AND created_at >= ?",
                        (since,),
                    ).fetchone()
                else:
                    r = conn.execute(
                        "SELECT COALESCE(SUM(char_count), 0) FROM jobs WHERE status = 'completed'"
                    ).fetchone()
                return int(r[0] or 0)

            counts = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM jobs GROUP BY status"
            ).fetchall()
            by_status = {row["status"]: row["cnt"] for row in counts}

            return {
                "chars_today": _sum_chars(today_start),
                "chars_week": _sum_chars(week_start),
                "chars_month": _sum_chars(month_start),
                "chars_total": _sum_chars(None),
                "completed_count": by_status.get("completed", 0),
                "failed_count": by_status.get("failed", 0),
                "pending_count": by_status.get("pending", 0),
                "active_count": by_status.get("sending", 0) + by_status.get("rendering", 0),
                "interrupted_count": by_status.get("interrupted", 0),
                "cancelled_count": by_status.get("cancelled", 0),
                "total_jobs": sum(by_status.values()),
            }

    # --- Presets ---
    def list_presets(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM presets ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def create_preset(self, name: str, voice_code: str, speed: float, audio_type: str, bitrate: int) -> Dict[str, Any]:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO presets (name, voice_code, speed, audio_type, bitrate, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name.strip(), voice_code, float(speed), audio_type, int(bitrate), now),
            )
            row = conn.execute("SELECT * FROM presets WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def delete_preset(self, preset_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM presets WHERE id = ?", (preset_id,))
            return cur.rowcount > 0

    # --- Pronunciation Dictionary ---
    def list_dictionary(self) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM dictionary ORDER BY id DESC").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["is_regex"] = bool(d["is_regex"])
                d["case_sensitive"] = bool(d["case_sensitive"])
                d["enabled"] = bool(d["enabled"])
                out.append(d)
            return out

    def upsert_dictionary_entry(
        self,
        source_term: str,
        replacement: str,
        is_regex: bool = False,
        case_sensitive: bool = False,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dictionary (source_term, replacement, is_regex, case_sensitive, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_term) DO UPDATE SET
                    replacement = excluded.replacement,
                    is_regex = excluded.is_regex,
                    case_sensitive = excluded.case_sensitive,
                    enabled = excluded.enabled
                """,
                (
                    source_term.strip(),
                    replacement,
                    1 if is_regex else 0,
                    1 if case_sensitive else 0,
                    1 if enabled else 0,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM dictionary WHERE source_term = ?", (source_term.strip(),)).fetchone()
            d = dict(row)
            d["is_regex"] = bool(d["is_regex"])
            d["case_sensitive"] = bool(d["case_sensitive"])
            d["enabled"] = bool(d["enabled"])
            return d

    def delete_dictionary_entry(self, entry_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM dictionary WHERE id = ?", (entry_id,))
            return cur.rowcount > 0
