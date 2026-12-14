"""
SQLite Telemetry & Session Store (src/telemetry.py).

Logs every turn in SQLite `traces` table:
- Reader JSON, state diff, matcher + ERPNext results, dialog rule fired,
  raw vs checked Writer output, rejection reasons, latency breakdown,
  exact token counts, USD cost, and error states.
Also persists SessionState per session_id for FastAPI /chat and /session/{id}/reset.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import get_settings
from src.schemas import LLMUsage, SessionState


class TelemetryStore:
    """Thread-safe SQLite store for turn traces and SessionState."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        settings = get_settings()
        self.db_path = Path(db_path or settings.telemetry_db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    timestamp_utc TEXT NOT NULL,
                    user_message TEXT NOT NULL,
                    reader_json TEXT,
                    state_diff_json TEXT,
                    matcher_erp_json TEXT,
                    dialog_rule_fired TEXT,
                    fast_path INTEGER DEFAULT 0,
                    dialog_decision_json TEXT,
                    raw_writer_json TEXT,
                    checked_reply_json TEXT,
                    guard_status TEXT,
                    guard_rejections_json TEXT,
                    reader_latency_ms REAL DEFAULT 0.0,
                    erp_latency_ms REAL DEFAULT 0.0,
                    writer_latency_ms REAL DEFAULT 0.0,
                    total_latency_ms REAL DEFAULT 0.0,
                    prompt_tokens INTEGER DEFAULT 0,
                    cached_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    reasoning_tokens INTEGER DEFAULT 0,
                    total_tokens INTEGER DEFAULT 0,
                    cost_usd REAL DEFAULT 0.0,
                    error_state TEXT
                )
                """
            )
            # Safe schema migration for existing telemetry.sqlite3 databases
            cols = {row[1] for row in conn.execute("PRAGMA table_info(traces)").fetchall()}
            if "cached_tokens" not in cols:
                conn.execute("ALTER TABLE traces ADD COLUMN cached_tokens INTEGER DEFAULT 0")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_traces_session
                ON traces (session_id, id DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    updated_at_utc TEXT NOT NULL,
                    state_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def get_session(self, session_id: str) -> SessionState:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state_json FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if not row:
            return SessionState(session_id=session_id)
        try:
            return SessionState.model_validate_json(row["state_json"])
        except Exception:
            return SessionState(session_id=session_id)

    def save_session(self, state: SessionState) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (session_id, updated_at_utc, state_json)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    updated_at_utc = excluded.updated_at_utc,
                    state_json = excluded.state_json
                """,
                (state.session_id, now, state.model_dump_json()),
            )
            conn.commit()

    def reset_session(self, session_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            conn.commit()

    def log_trace(
        self,
        *,
        session_id: str,
        user_message: str,
        reader_data: Optional[Dict[str, Any]],
        state_diff: Dict[str, Any],
        matcher_erp: Optional[Dict[str, Any]],
        dialog_rule_fired: str,
        fast_path: bool,
        dialog_decision: Optional[Dict[str, Any]],
        raw_writer: Optional[Dict[str, Any]],
        checked_reply: Dict[str, Any],
        guard_status: str,
        guard_rejections: List[str],
        reader_latency_ms: float,
        erp_latency_ms: float,
        writer_latency_ms: float,
        total_latency_ms: float,
        usage: LLMUsage,
        error_state: Optional[str] = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO traces (
                    session_id, timestamp_utc, user_message,
                    reader_json, state_diff_json, matcher_erp_json,
                    dialog_rule_fired, fast_path, dialog_decision_json,
                    raw_writer_json, checked_reply_json,
                    guard_status, guard_rejections_json,
                    reader_latency_ms, erp_latency_ms, writer_latency_ms, total_latency_ms,
                    prompt_tokens, cached_tokens, completion_tokens, reasoning_tokens, total_tokens, cost_usd,
                    error_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    now,
                    user_message,
                    json.dumps(reader_data, ensure_ascii=False) if reader_data is not None else None,
                    json.dumps(state_diff, ensure_ascii=False),
                    json.dumps(matcher_erp, ensure_ascii=False) if matcher_erp is not None else None,
                    dialog_rule_fired,
                    1 if fast_path else 0,
                    json.dumps(dialog_decision, ensure_ascii=False) if dialog_decision is not None else None,
                    json.dumps(raw_writer, ensure_ascii=False) if raw_writer is not None else None,
                    json.dumps(checked_reply, ensure_ascii=False),
                    guard_status,
                    json.dumps(guard_rejections, ensure_ascii=False),
                    round(reader_latency_ms, 2),
                    round(erp_latency_ms, 2),
                    round(writer_latency_ms, 2),
                    round(total_latency_ms, 2),
                    usage.prompt_tokens,
                    usage.cached_tokens,
                    usage.completion_tokens,
                    usage.reasoning_tokens,
                    usage.total_tokens,
                    usage.cost_usd,
                    error_state,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_traces(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM traces WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        json_cols = {
            "reader_json",
            "state_diff_json",
            "matcher_erp_json",
            "dialog_decision_json",
            "raw_writer_json",
            "checked_reply_json",
            "guard_rejections_json",
        }
        for row in rows:
            rec = dict(row)
            rec["fast_path"] = bool(rec.get("fast_path"))
            for col in json_cols:
                raw = rec.get(col)
                if raw:
                    try:
                        rec[col] = json.loads(raw)
                    except Exception:
                        pass
            out.append(rec)
        return out
