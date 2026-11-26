"""SQLite batch ledger and atomic concurrency locking for scheduled & manual runs."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import socket
import sqlite3
from typing import Iterator
import uuid


class ConcurrentFileLockError(RuntimeError):
    """Raised when another active run is already processing the same HR file."""


@dataclass(frozen=True)
class PriorLedgerRecord:
    employee_id: str
    course_code: str
    moodle_user_id: int | None
    moodle_username: str
    account_created_by_app: bool
    welcome_triggered: bool
    enrolment_completed: bool
    last_status: str
    last_batch_id: str


def compute_file_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_batch_id(file_sha256: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    short_rand = uuid.uuid4().hex[:4]
    return f"L4ALL-{stamp}-{file_sha256[:8]}-{short_rand}"


class StateStore:
    """Persistent SQLite ledger tracking batches, file locks, and learner-course state."""

    def __init__(self, db_path: Path, lock_ttl_seconds: int = 1800) -> None:
        self.db_path = db_path
        self.lock_ttl_seconds = lock_ttl_seconds
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS active_locks (
                    lock_key TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    owner_pid INTEGER NOT NULL,
                    owner_host TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS batches (
                    batch_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    file_sha256 TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    report_path TEXT
                );

                CREATE TABLE IF NOT EXISTS learner_accounts (
                    employee_id_norm TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    moodle_user_id INTEGER NOT NULL,
                    moodle_username TEXT NOT NULL,
                    created_in_batch_id TEXT,
                    welcome_triggered INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS learner_course_ledger (
                    employee_id_norm TEXT NOT NULL,
                    course_code_norm TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    course_code TEXT NOT NULL,
                    moodle_user_id INTEGER,
                    moodle_username TEXT NOT NULL DEFAULT '',
                    account_created_by_app INTEGER NOT NULL DEFAULT 0,
                    welcome_triggered INTEGER NOT NULL DEFAULT 0,
                    enrolment_completed INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL,
                    last_batch_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (employee_id_norm, course_code_norm)
                );

                CREATE TABLE IF NOT EXISTS batch_row_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id TEXT NOT NULL,
                    source_row_number INTEGER NOT NULL,
                    employee_id TEXT NOT NULL,
                    course_code TEXT NOT NULL,
                    overall_outcome TEXT NOT NULL,
                    account_outcome TEXT NOT NULL,
                    enrolment_outcome TEXT NOT NULL,
                    email_delivery_status TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )

    @contextmanager
    def claim_file_lock(self, file_sha256: str, batch_id: str) -> Iterator[None]:
        """Acquire an atomic SQLite lock so two scheduled jobs never run the same file concurrently."""
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self.lock_ttl_seconds)
        now_iso = now.isoformat()
        exp_iso = expires.isoformat()
        pid = os.getpid()
        host = socket.gethostname()

        conn = self._connect()
        acquired = False
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT batch_id, owner_pid, owner_host, expires_at FROM active_locks WHERE lock_key = ?",
                (file_sha256,),
            ).fetchone()
            if row is not None and str(row["expires_at"]) > now_iso:
                conn.execute("ROLLBACK;")
                raise ConcurrentFileLockError(
                    f"File (sha256={file_sha256[:12]}...) is already being processed by active batch "
                    f"'{row['batch_id']}' (pid={row['owner_pid']} on {row['owner_host']})."
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO active_locks
                    (lock_key, batch_id, owner_pid, owner_host, acquired_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (file_sha256, batch_id, pid, host, now_iso, exp_iso),
            )
            conn.execute("COMMIT;")
            acquired = True
            yield
        finally:
            if acquired:
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    conn.execute(
                        "DELETE FROM active_locks WHERE lock_key = ? AND batch_id = ?",
                        (file_sha256, batch_id),
                    )
                    conn.execute("COMMIT;")
                except sqlite3.Error:
                    pass
            conn.close()

    def start_batch(self, batch_id: str, mode: str, source_file: str, file_sha256: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO batches (batch_id, mode, source_file, file_sha256, started_at, status)
                VALUES (?, ?, ?, ?, ?, 'running')
                """,
                (batch_id, mode, source_file, file_sha256, now_iso),
            )
            conn.execute("COMMIT;")

    def finish_batch(self, batch_id: str, status: str, report_path: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                UPDATE batches
                SET finished_at = ?, status = ?, report_path = ?
                WHERE batch_id = ?
                """,
                (now_iso, status, report_path, batch_id),
            )
            conn.execute("COMMIT;")

    def get_prior_ledger(self, employee_id: str, course_code: str) -> PriorLedgerRecord | None:
        if not employee_id or not course_code:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM learner_course_ledger
                WHERE employee_id_norm = ? AND course_code_norm = ?
                """,
                (employee_id.strip().lower(), course_code.strip().lower()),
            ).fetchone()
            if row is None:
                return None
            return PriorLedgerRecord(
                employee_id=str(row["employee_id"]),
                course_code=str(row["course_code"]),
                moodle_user_id=int(row["moodle_user_id"]) if row["moodle_user_id"] is not None else None,
                moodle_username=str(row["moodle_username"]),
                account_created_by_app=bool(row["account_created_by_app"]),
                welcome_triggered=bool(row["welcome_triggered"]),
                enrolment_completed=bool(row["enrolment_completed"]),
                last_status=str(row["last_status"]),
                last_batch_id=str(row["last_batch_id"]),
            )

    def was_account_created_without_completed_enrolment(self, employee_id: str, course_code: str) -> bool:
        prior = self.get_prior_ledger(employee_id, course_code)
        if prior is not None and prior.account_created_by_app and not prior.enrolment_completed:
            return True
        return False

    def record_account_ready(
        self,
        batch_id: str,
        employee_id: str,
        course_code: str,
        moodle_user_id: int,
        moodle_username: str,
        created_now: bool,
        welcome_triggered_now: bool,
    ) -> None:
        """Persist account creation immediately BEFORE enrolment so crash recovery is exact."""
        now_iso = datetime.now(timezone.utc).isoformat()
        emp_norm = employee_id.strip().lower()
        course_norm = course_code.strip().lower()
        prior = self.get_prior_ledger(employee_id, course_code)

        created_by_app = 1 if (created_now or (prior and prior.account_created_by_app)) else 0
        welcome = 1 if (welcome_triggered_now or (prior and prior.welcome_triggered)) else 0
        enrolled = 1 if (prior and prior.enrolment_completed) else 0

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO learner_accounts
                    (employee_id_norm, employee_id, moodle_user_id, moodle_username, created_in_batch_id, welcome_triggered, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(employee_id_norm) DO UPDATE SET
                    moodle_user_id = excluded.moodle_user_id,
                    moodle_username = excluded.moodle_username,
                    welcome_triggered = MAX(learner_accounts.welcome_triggered, excluded.welcome_triggered),
                    updated_at = excluded.updated_at
                """,
                (
                    emp_norm,
                    employee_id,
                    moodle_user_id,
                    moodle_username,
                    batch_id if created_now else None,
                    welcome,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO learner_course_ledger
                    (employee_id_norm, course_code_norm, employee_id, course_code, moodle_user_id, moodle_username,
                     account_created_by_app, welcome_triggered, enrolment_completed, last_status, last_batch_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'account_ready_pending_enrolment', ?, ?)
                ON CONFLICT(employee_id_norm, course_code_norm) DO UPDATE SET
                    moodle_user_id = excluded.moodle_user_id,
                    moodle_username = excluded.moodle_username,
                    account_created_by_app = MAX(learner_course_ledger.account_created_by_app, excluded.account_created_by_app),
                    welcome_triggered = MAX(learner_course_ledger.welcome_triggered, excluded.welcome_triggered),
                    last_status = CASE
                        WHEN learner_course_ledger.enrolment_completed = 1 THEN learner_course_ledger.last_status
                        ELSE 'account_ready_pending_enrolment'
                    END,
                    last_batch_id = excluded.last_batch_id,
                    updated_at = excluded.updated_at
                """,
                (
                    emp_norm,
                    course_norm,
                    employee_id,
                    course_code,
                    moodle_user_id,
                    moodle_username,
                    created_by_app,
                    welcome,
                    enrolled,
                    batch_id,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")

    def record_enrolment_outcome(
        self,
        batch_id: str,
        employee_id: str,
        course_code: str,
        moodle_user_id: int | None,
        moodle_username: str,
        enrolment_completed: bool,
        status: str,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        emp_norm = employee_id.strip().lower()
        course_norm = course_code.strip().lower()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO learner_course_ledger
                    (employee_id_norm, course_code_norm, employee_id, course_code, moodle_user_id, moodle_username,
                     account_created_by_app, welcome_triggered, enrolment_completed, last_status, last_batch_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
                ON CONFLICT(employee_id_norm, course_code_norm) DO UPDATE SET
                    moodle_user_id = COALESCE(excluded.moodle_user_id, learner_course_ledger.moodle_user_id),
                    moodle_username = CASE
                        WHEN excluded.moodle_username != '' THEN excluded.moodle_username
                        ELSE learner_course_ledger.moodle_username
                    END,
                    enrolment_completed = MAX(learner_course_ledger.enrolment_completed, excluded.enrolment_completed),
                    last_status = excluded.last_status,
                    last_batch_id = excluded.last_batch_id,
                    updated_at = excluded.updated_at
                """,
                (
                    emp_norm,
                    course_norm,
                    employee_id,
                    course_code,
                    moodle_user_id,
                    moodle_username,
                    1 if enrolment_completed else 0,
                    status,
                    batch_id,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")

    def record_row_event(
        self,
        batch_id: str,
        source_row_number: int,
        employee_id: str,
        course_code: str,
        overall_outcome: str,
        account_outcome: str,
        enrolment_outcome: str,
        email_delivery_status: str,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO batch_row_events
                    (batch_id, source_row_number, employee_id, course_code, overall_outcome,
                     account_outcome, enrolment_outcome, email_delivery_status, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    source_row_number,
                    employee_id,
                    course_code,
                    overall_outcome,
                    account_outcome,
                    enrolment_outcome,
                    email_delivery_status,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
