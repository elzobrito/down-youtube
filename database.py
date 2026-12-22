import json
import hashlib
import os
import platform
import sqlite3
import subprocess
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from config import Config, DEFAULT_SETTINGS, assert_write_allowed

SCHEMA_VERSION = 6
LOG_TAIL_MAX_CHARS = 12000
MAINTENANCE_META_KEY = "maintenance_lock"
MIN_WRITER_SCHEMA_KEY = "min_writer_schema"
QUEUE_MIGRATED_META_KEY = "queue_migrated_v4"
VALID_SOURCE_KINDS = ("whisper", "caption_author", "caption_auto")
VALID_HISTORY_OPERATIONS = ("transcribe", "convert")
_schema_migration_lock = threading.Lock()


class SchemaReadOnlyError(PermissionError):
    """Raised when app_meta.min_writer_schema is newer than SCHEMA_VERSION."""


class MigrationBlockedError(RuntimeError):
    """Raised when schema migration cannot proceed because a live job is running."""


class JobNotEditableError(RuntimeError):
    """Raised when attempting to reorder or edit options of a job no longer in draft/queued."""


class JobOwnershipLostError(RuntimeError):
    """Raised when an executor attempts to persist transcription/history/state after losing job ownership."""


class ActiveVersionDeletionError(ValueError):
    """Raised when attempting to delete an active transcription version that has alternatives without specifying which version to activate."""


def _read_linux_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except Exception:
        return "unknown"


def _parse_linux_proc_stat(stat_text: str):
    """Parse /proc/<pid>/stat safely even when comm contains spaces or parentheses.

    Returns (state_char, starttime_str) or (None, None).
    """
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None, None
    rest = stat_text[rparen + 1 :].strip().split()
    if len(rest) < 20:
        return None, None
    # After '(comm)': rest[0] is field 3 (state), rest[19] is field 22 (starttime).
    return rest[0], rest[19]


def get_process_identity():
    """Return (pid, started_at_token) uniquely identifying the current process."""
    pid = os.getpid()
    sys_name = platform.system().lower()
    if sys_name == "linux":
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            _state, starttime = _parse_linux_proc_stat(stat_text)
            if starttime:
                return pid, f"linux:{_read_linux_boot_id()}:{starttime}"
        except Exception:
            pass
    elif sys_name == "darwin":
        try:
            out = subprocess.check_output(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            if out:
                return pid, f"darwin:{out}"
        except Exception:
            pass
    elif sys_name == "windows":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                try:
                    c_time = wintypes.FILETIME()
                    e_time = wintypes.FILETIME()
                    k_time = wintypes.FILETIME()
                    u_time = wintypes.FILETIME()
                    if kernel32.GetProcessTimes(
                        handle,
                        ctypes.byref(c_time),
                        ctypes.byref(e_time),
                        ctypes.byref(k_time),
                        ctypes.byref(u_time),
                    ):
                        val = (c_time.dwHighDateTime << 32) | c_time.dwLowDateTime
                        return pid, f"windows:{val}"
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass
    return pid, f"fallback:{pid}:{datetime.now().isoformat()}"


def is_executor_alive(pid, started_at) -> bool:
    """Confirm whether the process identified by (pid, started_at) is still alive.

    - Zombie/dead processes count as terminated (False).
    - PID reuse with a different start token counts as terminated (False).
    - If termination cannot be confirmed (e.g. permission error / unknown OS), returns True.
    """
    if pid is None or not started_at:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    token = str(started_at)
    sys_name = platform.system().lower()
    if sys_name == "linux" and token.startswith("linux:"):
        parts = token.split(":", 2)
        if len(parts) == 3:
            _prefix, expected_boot, expected_start = parts
            cur_boot = _read_linux_boot_id()
            if expected_boot != "unknown" and cur_boot != "unknown" and cur_boot != expected_boot:
                return False
            try:
                stat_text = Path(f"/proc/{pid_int}/stat").read_text(
                    encoding="utf-8", errors="replace"
                )
            except (FileNotFoundError, ProcessLookupError):
                return False
            except PermissionError:
                return True
            except OSError:
                return True
            state, cur_start = _parse_linux_proc_stat(stat_text)
            if state is None or cur_start is None:
                return True
            if state in ("Z", "X", "x"):
                return False
            if cur_start != expected_start:
                return False
            return True

    if sys_name == "darwin" and token.startswith("darwin:"):
        expected_lstart = token[len("darwin:") :]
        try:
            proc = subprocess.run(
                ["ps", "-o", "state=,lstart=", "-p", str(pid_int)],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return False
            parts = proc.stdout.strip().split(None, 1)
            if parts and parts[0].startswith("Z"):
                return False
            if len(parts) == 2 and parts[1].strip() != expected_lstart:
                return False
            return True
        except Exception:
            return True

    if sys_name == "windows" and token.startswith("windows:"):
        expected_val = token[len("windows:") :]
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
            if not handle:
                err = ctypes.get_last_error()
                return err == 5  # ERROR_ACCESS_DENIED -> conservative alive
            try:
                exit_code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    if exit_code.value != STILL_ACTIVE:
                        return False
                c_time = wintypes.FILETIME()
                e_time = wintypes.FILETIME()
                k_time = wintypes.FILETIME()
                u_time = wintypes.FILETIME()
                if kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(c_time),
                    ctypes.byref(e_time),
                    ctypes.byref(k_time),
                    ctypes.byref(u_time),
                ):
                    val = str((c_time.dwHighDateTime << 32) | c_time.dwLowDateTime)
                    if val != expected_val:
                        return False
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True

    # Conservative fallback when platform/token cannot be confirmed dead
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def adapt_datetime(value):
    return value.isoformat()


def convert_datetime(value):
    return datetime.fromisoformat(value.decode())


sqlite3.register_adapter(datetime, adapt_datetime)
sqlite3.register_converter("TIMESTAMP", convert_datetime)




def _base_storage_dir():
    config = Config()
    if config.portable_mode:
        d = Path(config.data_dir)
        return d.parent.parent if d.name == "v2" else d.parent
    return None


def to_storage_path(path):
    if not path:
        return None
    base_dir = _base_storage_dir()
    if base_dir:
        try:
            return str(Path(path).resolve().relative_to(base_dir))
        except Exception:
            return str(Path(path))
    return str(Path(path))


def from_storage_path(path):
    if not path:
        return None
    base_dir = _base_storage_dir()
    if base_dir:
        return str((base_dir / path).resolve())
    return str(Path(path))


def _column_exists(cursor, table, column):
    cursor.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cursor.fetchall())


def _ensure_column(cursor, table, column, definition):
    if not _column_exists(cursor, table, column):
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _is_readonly_sqlite_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "readonly" in str(exc).lower()


class _ReadOnlyGuardCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self.connection._ro_message) from exc
            raise

    def executemany(self, sql, seq_of_parameters):
        try:
            return super().executemany(sql, seq_of_parameters)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self.connection._ro_message) from exc
            raise

    def executescript(self, sql_script):
        try:
            return super().executescript(sql_script)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self.connection._ro_message) from exc
            raise


class _ReadOnlyGuardConnection(sqlite3.Connection):
    _ro_message = (
        f"Este banco de dados exige uma versão mais nova do aplicativo para gravação "
        f"(esquema suportado: {SCHEMA_VERSION}). Atualize o aplicativo."
    )

    def cursor(self, factory=_ReadOnlyGuardCursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        if isinstance(sql, str) and sql.lstrip().upper().startswith(("BEGIN IMMEDIATE", "BEGIN EXCLUSIVE")):
            raise SchemaReadOnlyError(self._ro_message)
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self._ro_message) from exc
            raise

    def executemany(self, sql, seq_of_parameters):
        try:
            return super().executemany(sql, seq_of_parameters)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self._ro_message) from exc
            raise

    def executescript(self, sql_script):
        try:
            return super().executescript(sql_script)
        except sqlite3.OperationalError as exc:
            if _is_readonly_sqlite_error(exc):
                raise SchemaReadOnlyError(self._ro_message) from exc
            raise


def _read_min_writer_schema(conn) -> int:
    try:
        row = conn.execute(
            "SELECT value FROM app_meta WHERE key = ?",
            (MIN_WRITER_SCHEMA_KEY,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise
    if not row or row[0] is None:
        return 0
    try:
        val = int(str(row[0]).strip())
    except (TypeError, ValueError) as exc:
        raise SchemaReadOnlyError(
            f"Valor inválido em app_meta.{MIN_WRITER_SCHEMA_KEY}: {row[0]!r}. "
            "O banco não pode ser aberto para escrita com segurança."
        ) from exc
    if val < 0:
        raise SchemaReadOnlyError(
            f"Valor inválido em app_meta.{MIN_WRITER_SCHEMA_KEY}: {val}. "
            "O banco não pode ser aberto para escrita com segurança."
        )
    return val


def _open_readonly_guarded(db_path: Path, min_writer: int, *, timeout: Optional[float] = None):
    uri = f"file:{quote(str(db_path))}?mode=ro"
    kw = {
        "uri": True,
        "detect_types": sqlite3.PARSE_DECLTYPES,
        "factory": _ReadOnlyGuardConnection,
    }
    if timeout is not None:
        kw["timeout"] = max(0.05, float(timeout))
    ro_conn = sqlite3.connect(uri, **kw)
    ro_conn._ro_message = (
        f"Banco de dados exige versão mínima de escrita {min_writer}, "
        f"mas este aplicativo suporta até a versão {SCHEMA_VERSION}. "
        "O banco foi aberto somente para leitura; atualize o aplicativo para gravar."
    )
    return ro_conn


def _connect_with_timeout(timeout: Optional[float] = None):
    if timeout is None:
        return _connect()
    db_path = Path(Config().db_path)
    assert_write_allowed(db_path, operation="db_open")
    conn = sqlite3.connect(
        str(db_path),
        timeout=max(0.05, float(timeout)),
        detect_types=sqlite3.PARSE_DECLTYPES,
    )
    try:
        if db_path.exists():
            min_writer = _read_min_writer_schema(conn)
            if min_writer > SCHEMA_VERSION:
                conn.close()
                return _open_readonly_guarded(db_path, min_writer, timeout=timeout)
        return conn
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise


def _connect():
    db_path = Path(Config().db_path)
    assert_write_allowed(db_path, operation="db_open")
    conn = sqlite3.connect(
        str(db_path),
        detect_types=sqlite3.PARSE_DECLTYPES,
    )
    try:
        if db_path.exists():
            min_writer = _read_min_writer_schema(conn)
            if min_writer > SCHEMA_VERSION:
                conn.close()
                return _open_readonly_guarded(db_path, min_writer)
        return conn
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise


def _read_user_version(conn) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0] or 0) if row else 0


def _parse_timestamp(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    for candidate in (s, s.replace("Z", "+00:00")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            return dt
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def _reconcile_running_jobs_for_migration(cursor) -> None:
    """Explicitly check all running jobs during schema migration (including v3 -> v4).

    - Alive executor OR valid (non-expired) heartbeat -> raise MigrationBlockedError
      so the caller rolls back the transaction without touching the DB.
    - Dead/absent executor AND expired/missing heartbeat -> recover as failed or cancelled.
    """
    now_mig = datetime.now()
    cutoff = now_mig - timedelta(seconds=120)
    rows = cursor.execute(
        """
        SELECT id, heartbeat_at, executor_pid, executor_started_at, cancel_requested_at
        FROM jobs
        WHERE status = 'running'
        """
    ).fetchall()
    for job_id, hb_raw, exec_pid, exec_started, cancel_req in rows:
        if exec_pid is not None and exec_started and is_executor_alive(exec_pid, exec_started):
            raise MigrationBlockedError(
                "Não é possível migrar o banco de dados enquanto há um executor ativo em execução."
            )
        hb_dt = _parse_timestamp(hb_raw)
        if hb_dt is not None and hb_dt >= cutoff:
            raise MigrationBlockedError(
                "Não é possível migrar o banco de dados enquanto há um trabalho em execução com heartbeat válido."
            )
        target_status = "cancelled" if cancel_req is not None else "failed"
        target_msg = (
            "Cancelled: executor process terminated after cancel request"
            if target_status == "cancelled"
            else "Job interrupted: stale running lease during schema migration"
        )
        cursor.execute(
            """
            UPDATE jobs
            SET status = ?,
                finished_at = COALESCE(finished_at, ?),
                error_message = COALESCE(error_message, ?),
                worker_id = NULL,
                heartbeat_at = NULL,
                executor_pid = NULL,
                executor_started_at = NULL
            WHERE id = ? AND status = 'running'
            """,
            (target_status, now_mig, target_msg, job_id),
        )


def _infer_input_type_for_migration(raw_value: str, explicit_type=None) -> str:
    if explicit_type in ("url", "local"):
        return str(explicit_type)
    val = str(raw_value or "").strip()
    low = val.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return "url"
    return "local"


def _parse_legacy_batch_item(item):
    """Parse an item from a legacy batch job payload into (queue_id_or_None, raw_value, explicit_type)."""
    if isinstance(item, str):
        return None, item.strip(), None
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        raw_qid = item[0]
        qid = None
        if raw_qid is not None and not isinstance(raw_qid, bool):
            try:
                qid = int(raw_qid)
            except (TypeError, ValueError):
                qid = None
        val = str(item[1] or "").strip()
        explicit = str(item[2]).strip() if len(item) >= 3 and item[2] is not None else None
        return qid, val, explicit
    return None, "", None


def _migrate_legacy_queue_and_batches(cursor) -> None:
    """One-time transactional migration from legacy `queue` + queued `batch` jobs to schema v4.

    Follows contract section 3 table:
      - Queued legacy `batch` jobs come first (creating `batches` + per-item `queued` jobs,
        marking the old batch `cancelled` with `outcome='migrated'`; unreadable/empty batches
        become `failed` with reason).
      - `failed`/`cancelled` legacy `batch` jobs are left alone.
      - Remaining `queue` rows in `pending`/`failed` become `draft`.
      - `queue` rows in `processing` become `draft` with interruption notice and `on_duplicate='ask'`.
      - `queue` rows in `done`/`skipped` are never migrated, even if cited in a legacy batch.
      - Existing `url`/`local` `queued` jobs with `position IS NULL` receive sequential positions.
      - Records `queue_migrated_v4 = '1'` in `app_meta` in the same transaction so removed items
        are never recreated on subsequent openings.
    """
    already = cursor.execute(
        "SELECT value FROM app_meta WHERE key = ?",
        (QUEUE_MIGRATED_META_KEY,),
    ).fetchone()
    if already and str(already[0]) == "1":
        return

    from app.job_options import has_complete_v2_options

    now_mig = datetime.now()

    max_pos_row = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
    next_pos = int(max_pos_row[0] or 0) + 1

    # Existing legacy_queue_ids already present in jobs (defensive idempotency)
    migrated_qids = {
        int(r[0])
        for r in cursor.execute(
            "SELECT legacy_queue_id FROM jobs WHERE legacy_queue_id IS NOT NULL"
        ).fetchall()
    }

    has_queue_table = (
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'queue'"
        ).fetchone()
        is not None
    )

    queue_lookup = {}
    if has_queue_table:
        for qid, qurl, qprio, qstatus, qretry, qadded in cursor.execute(
            "SELECT id, url, priority, status, retry_count, added_at FROM queue"
        ).fetchall():
            queue_lookup[int(qid)] = {
                "id": int(qid),
                "url": qurl,
                "priority": int(qprio or 0),
                "status": str(qstatus or "pending"),
                "retry_count": int(qretry or 0),
                "added_at": qadded,
            }

    # 1. Migrate legacy queued batch jobs first
    legacy_batches = cursor.execute(
        """
        SELECT id, input_value, options_json, created_at
        FROM jobs
        WHERE input_type = 'batch' AND status = 'queued'
        ORDER BY created_at ASC, rowid ASC
        """
    ).fetchall()

    for b_job_id, b_input_value, b_options_json, b_created_at in legacy_batches:
        try:
            raw_items = json.loads(b_input_value) if b_input_value else None
        except Exception as exc:
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    finished_at = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (now_mig, f"Lote antigo ilegível na migração (JSON inválido): {exc}", b_job_id),
            )
            continue

        if not isinstance(raw_items, list) or len(raw_items) == 0:
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    finished_at = ?,
                    error_message = 'Lote antigo vazio ou inválido na migração'
                WHERE id = ?
                """,
                (now_mig, b_job_id),
            )
            continue

        parsed_opts = None
        if b_options_json:
            try:
                tmp_opts = json.loads(b_options_json)
                if isinstance(tmp_opts, dict):
                    parsed_opts = tmp_opts
            except Exception:
                parsed_opts = None
        item_cv = 2 if has_complete_v2_options(parsed_opts) else 1
        item_opts_json = b_options_json if parsed_opts is not None else json.dumps({"asr_audio_preprocess": "off"})

        new_batch_id = str(uuid.uuid4())
        cursor.execute(
            "INSERT INTO batches (id, title, state, created_at) VALUES (?, ?, 'active', ?)",
            (new_batch_id, f"Lote migrado ({str(b_job_id)[:8]})", b_created_at or now_mig),
        )

        created_any = False
        for raw_item in raw_items:
            qid, raw_val, explicit_type = _parse_legacy_batch_item(raw_item)
            if not raw_val:
                continue

            legacy_qid = None
            attempt = 1
            if qid is not None:
                qrow = queue_lookup.get(qid)
                if qrow is not None:
                    if qrow["status"] in ("done", "skipped"):
                        # Done/skipped queue rows never migrate, even when cited in a legacy batch.
                        continue
                    if qid in migrated_qids:
                        continue
                    legacy_qid = qid
                    migrated_qids.add(qid)
                    attempt = max(1, int(qrow["retry_count"] or 0))
                else:
                    # queue_id missing from queue table: still migrate URL/path without legacy_queue_id
                    legacy_qid = None

            in_type = _infer_input_type_for_migration(raw_val, explicit_type)
            new_jid = str(uuid.uuid4())
            cursor.execute(
                """
                INSERT INTO jobs (
                    id, status, input_type, input_value, expanded_count,
                    created_at, options_json, kind, contract_version,
                    batch_id, position, attempt, legacy_queue_id
                ) VALUES (?, 'queued', ?, ?, 1, ?, ?, 'transcribe', ?, ?, ?, ?, ?)
                """,
                (
                    new_jid,
                    in_type,
                    raw_val,
                    b_created_at or now_mig,
                    item_opts_json,
                    item_cv,
                    new_batch_id,
                    next_pos,
                    attempt,
                    legacy_qid,
                ),
            )
            next_pos += 1
            created_any = True

        if not created_any:
            cursor.execute("DELETE FROM batches WHERE id = ?", (new_batch_id,))

        cursor.execute(
            """
            UPDATE jobs
            SET status = 'cancelled',
                outcome = 'migrated',
                finished_at = ?
            WHERE id = ?
            """,
            (now_mig, b_job_id),
        )

    # 2. Migrate remaining legacy queue rows (pending, failed, processing) not already migrated
    if has_queue_table:
        remaining_rows = cursor.execute(
            """
            SELECT id, url, priority, status, retry_count, added_at
            FROM queue
            WHERE status IN ('pending', 'failed', 'processing')
            ORDER BY priority DESC, added_at ASC, id ASC
            """
        ).fetchall()
        for qid, qurl, _qprio, qstatus, qretry, qadded in remaining_rows:
            qid_int = int(qid)
            if qid_int in migrated_qids:
                continue
            val = str(qurl or "").strip()
            if not val:
                continue
            in_type = _infer_input_type_for_migration(val)
            attempt = max(1, int(qretry or 0))
            if qstatus == "processing":
                opts_json = json.dumps({"on_duplicate": "ask", "asr_audio_preprocess": "off"})
                err_msg = "Interrompido antes da migração; confirme se já foi transcrito."
            else:
                opts_json = json.dumps({"asr_audio_preprocess": "off"})
                err_msg = None

            new_jid = str(uuid.uuid4())
            cursor.execute(
                """
                INSERT INTO jobs (
                    id, status, input_type, input_value, expanded_count,
                    error_message, created_at, options_json, kind, contract_version,
                    position, attempt, legacy_queue_id
                ) VALUES (?, 'draft', ?, ?, 0, ?, ?, ?, 'transcribe', 1, ?, ?, ?)
                """,
                (
                    new_jid,
                    in_type,
                    val,
                    err_msg,
                    qadded or now_mig,
                    opts_json,
                    next_pos,
                    attempt,
                    qid_int,
                ),
            )
            migrated_qids.add(qid_int)
            next_pos += 1

    # 3. Assign sequential position to legacy queued url/local jobs that still have position IS NULL
    null_pos_queued = cursor.execute(
        """
        SELECT id FROM jobs
        WHERE status = 'queued'
          AND input_type IN ('url', 'local')
          AND position IS NULL
        ORDER BY created_at ASC, rowid ASC
        """
    ).fetchall()
    for (jid,) in null_pos_queued:
        cursor.execute("UPDATE jobs SET position = ? WHERE id = ?", (next_pos, jid))
        next_pos += 1

    cursor.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, '1')",
        (QUEUE_MIGRATED_META_KEY,),
    )


def _create_pre_migration_backup(db_path: Path, from_version: int, to_version: int) -> Optional[Path]:
    """Create a verified backup of an existing DB OUTSIDE the migration write transaction."""
    if not db_path.exists():
        return None
    try:
        if db_path.stat().st_size == 0:
            return None
    except OSError:
        return None

    backup_dir = db_path.parent / "backups"
    assert_write_allowed(backup_dir, operation="pre_migration_backup")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    target = backup_dir / f"pre-migration-v{from_version}-to-v{to_version}-{stamp}.db"
    assert_write_allowed(target, operation="pre_migration_backup")

    src = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.commit()
            row = dst.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0]) != "ok":
                raise RuntimeError(f"pre-migration backup quick_check failed: {row}")
        finally:
            dst.close()
    except Exception:
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
        raise
    finally:
        src.close()
    return target


def _apply_schema_and_migrations(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            video_id TEXT,
            title TEXT,
            channel TEXT,
            duration INTEGER,
            thumbnail_url TEXT,
            audio_path TEXT,
            video_path TEXT,
            source_site TEXT DEFAULT 'youtube',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS transcriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER NOT NULL,
            language TEXT DEFAULT 'pt',
            full_text TEXT,
            segments_json TEXT,
            word_count INTEGER,
            duration_seconds REAL,
            model_used TEXT,
            audio_hash TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP,
            FOREIGN KEY (video_id) REFERENCES videos(id) ON DELETE CASCADE
        )
        """
    )

    _ensure_column(cursor, "transcriptions", "audio_hash", "TEXT")
    _ensure_column(cursor, "transcriptions", "is_used", "INTEGER DEFAULT 0")
    _ensure_column(cursor, "transcriptions", "source_audio_hash", "TEXT")
    _ensure_column(cursor, "transcriptions", "asr_preprocess_requested", "TEXT")
    _ensure_column(cursor, "transcriptions", "asr_preprocess_applied", "TEXT")
    _ensure_column(cursor, "transcriptions", "asr_preprocess_filter", "TEXT")
    _ensure_column(cursor, "transcriptions", "asr_preprocess_fallback_reason", "TEXT")
    _ensure_column(cursor, "transcriptions", "source_kind", "TEXT DEFAULT 'whisper'")
    _ensure_column(cursor, "transcriptions", "source_language", "TEXT")
    _ensure_column(cursor, "transcriptions", "comparison_group", "TEXT")
    _ensure_column(cursor, "transcriptions", "is_effective", "INTEGER NOT NULL DEFAULT 1")
    cursor.execute(
        "UPDATE transcriptions SET source_kind = 'whisper' WHERE source_kind IS NULL"
    )
    cursor.execute(
        "UPDATE transcriptions SET is_effective = 1 WHERE is_effective IS NULL"
    )
    cursor.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_transcriptions_effective_group
        ON transcriptions(comparison_group)
        WHERE comparison_group IS NOT NULL AND is_effective = 1
        """
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_transcriptions_comparison_group "
        "ON transcriptions(comparison_group)"
    )
    _ensure_column(cursor, "transcriptions", "created_at", "TIMESTAMP")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_transcriptions_effective_created "
        "ON transcriptions(is_effective, created_at DESC, id DESC)"
    )
    cursor.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_transcriptions_prevent_delete_active_with_alt
        BEFORE DELETE ON transcriptions
        WHEN OLD.comparison_group IS NOT NULL
         AND OLD.is_effective = 1
         AND EXISTS (
             SELECT 1 FROM transcriptions
             WHERE comparison_group = OLD.comparison_group
               AND id != OLD.id
         )
        BEGIN
            SELECT RAISE(ABORT, 'Cannot delete active transcription version while alternatives exist in comparison_group');
        END
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS transcription_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transcription_id INTEGER NOT NULL,
            revision_number INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK(status IN ('draft', 'approved', 'rejected')),
            is_active INTEGER NOT NULL DEFAULT 0 CHECK(is_active IN (0, 1)),
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            glossary_version TEXT NOT NULL,
            source_text_sha256 TEXT NOT NULL,
            source_segments_sha256 TEXT,
            improved_text TEXT NOT NULL,
            improved_segments_json TEXT,
            study_markdown TEXT,
            proposals_json TEXT,
            decisions_json TEXT,
            outtakes_json TEXT,
            word_count INTEGER NOT NULL DEFAULT 0,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            usage_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP,
            approved_at TIMESTAMP,
            UNIQUE(transcription_id, revision_number),
            FOREIGN KEY (transcription_id)
                REFERENCES transcriptions(id) ON DELETE CASCADE
        )
        """
    )
    cursor.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_transcription_revision_active
        ON transcription_revisions(transcription_id)
        WHERE is_active = 1
        """
    )
    cursor.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_transcription_revision_status
        ON transcription_revisions(transcription_id, status, revision_number DESC)
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS translations (

            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transcription_id INTEGER NOT NULL,
            target_language TEXT NOT NULL,
            translated_text TEXT,
            segments_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transcription_id) REFERENCES transcriptions(id) ON DELETE CASCADE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            video_id INTEGER,
            status TEXT,
            error_message TEXT,
            output_file TEXT,
            audio_path TEXT,
            video_path TEXT,
            processing_time_seconds REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (video_id) REFERENCES videos(id)
        )
        """
    )
    _ensure_column(cursor, "history", "created_at", "TIMESTAMP")
    _ensure_column(cursor, "history", "operation", "TEXT DEFAULT 'transcribe'")
    _ensure_column(cursor, "history", "job_id", "TEXT")
    _ensure_column(cursor, "history", "input_path", "TEXT")
    _ensure_column(cursor, "history", "details_json", "TEXT")
    cursor.execute(
        "UPDATE history SET operation = 'transcribe' WHERE operation IS NULL"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_created_id "
        "ON history(created_at DESC, id DESC)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_op_status "
        "ON history(operation, status)"
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transcription_id INTEGER NOT NULL,
            title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (transcription_id) REFERENCES transcriptions(id) ON DELETE CASCADE
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
        )
        """
    )

    _ensure_column(cursor, "videos", "audio_path", "TEXT")
    _ensure_column(cursor, "videos", "video_path", "TEXT")
    _ensure_column(cursor, "history", "audio_path", "TEXT")
    _ensure_column(cursor, "history", "video_path", "TEXT")

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            priority INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            retry_count INTEGER DEFAULT 0,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'queued',
            input_type TEXT NOT NULL,
            input_value TEXT NOT NULL,
            expanded_count INTEGER DEFAULT 0,
            progress_json TEXT,
            log_tail TEXT,
            error_message TEXT,
            result_transcription_id INTEGER,
            result_video_id INTEGER,
            result_json TEXT,
            worker_id TEXT,
            heartbeat_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP
        )
        """
    )
    _ensure_column(cursor, "jobs", "result_json", "TEXT")
    _ensure_column(cursor, "jobs", "worker_id", "TEXT")
    _ensure_column(cursor, "jobs", "heartbeat_at", "TIMESTAMP")
    _ensure_column(cursor, "jobs", "options_json", "TEXT")
    _ensure_column(cursor, "jobs", "log_position", "INTEGER")
    _ensure_column(cursor, "jobs", "kind", "TEXT NOT NULL DEFAULT 'transcribe'")
    _ensure_column(cursor, "jobs", "contract_version", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(cursor, "jobs", "executor_pid", "INTEGER")
    _ensure_column(cursor, "jobs", "executor_started_at", "TEXT")
    _ensure_column(cursor, "jobs", "cancel_requested_at", "TIMESTAMP")
    _ensure_column(cursor, "jobs", "batch_id", "TEXT")
    _ensure_column(cursor, "jobs", "position", "INTEGER")
    _ensure_column(cursor, "jobs", "attempt", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(cursor, "jobs", "outcome", "TEXT")
    _ensure_column(cursor, "jobs", "paused_at", "TIMESTAMP")
    _ensure_column(cursor, "jobs", "legacy_queue_id", "INTEGER")
    _ensure_column(cursor, "jobs", "child_pid", "INTEGER")
    _ensure_column(cursor, "jobs", "child_started_at", "TEXT")

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS batches (
            id TEXT PRIMARY KEY,
            title TEXT,
            state TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    # Raise min_writer_schema to SCHEMA_VERSION on new and upgraded DBs; never lower a higher value.
    cur_mws_row = cursor.execute(
        "SELECT value FROM app_meta WHERE key = ?",
        (MIN_WRITER_SCHEMA_KEY,),
    ).fetchone()
    cur_mws = 0
    if cur_mws_row and cur_mws_row[0] is not None:
        try:
            cur_mws = int(cur_mws_row[0])
        except (TypeError, ValueError):
            cur_mws = 0
    if cur_mws < SCHEMA_VERSION:
        cursor.execute(
            "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
            (MIN_WRITER_SCHEMA_KEY, str(SCHEMA_VERSION)),
        )

    # Explicitly check running jobs during migration (including v3 -> v4 where idx_jobs_single_running already exists).
    cur_uv_row = cursor.execute("PRAGMA user_version").fetchone()
    cur_uv = int(cur_uv_row[0] or 0) if cur_uv_row else 0
    has_single_running_idx = cursor.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_jobs_single_running'"
    ).fetchone() is not None
    if cur_uv < SCHEMA_VERSION or not has_single_running_idx:
        _reconcile_running_jobs_for_migration(cursor)

    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_single_running "
        "ON jobs(status) WHERE status = 'running'"
    )
    cursor.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_legacy_queue_id "
        "ON jobs(legacy_queue_id) WHERE legacy_queue_id IS NOT NULL"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_batch_id ON jobs(batch_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_order ON jobs(status, position, created_at)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at)"
    )

    # Migrate legacy queue and queued batch jobs once inside the same transaction.
    _migrate_legacy_queue_and_batches(cursor)

    # Transactional RAG index queue (replaces rewrite-all JSONL processing)
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS rag_index_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transcription_id INTEGER NOT NULL,
            op TEXT NOT NULL DEFAULT 'index',
            status TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            last_result TEXT,
            claimed_at TIMESTAMP,
            next_attempt_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    _ensure_column(cursor, "rag_index_jobs", "next_attempt_at", "TIMESTAMP")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_rag_jobs_status ON rag_index_jobs(status)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_rag_jobs_tid ON rag_index_jobs(transcription_id)"
    )

    _ensure_column(cursor, "videos", "source_site", "TEXT DEFAULT 'youtube'")
    # Canonicalize every legacy value before the compound identity is used.
    cursor.execute("SELECT id, url, source_site FROM videos")
    for row_id, row_url, current_site in cursor.fetchall():
        canonical_site = normalize_source_site(
            source_site=current_site,
            url=row_url,
        )
        if canonical_site != (current_site or ""):
            cursor.execute(
                "UPDATE videos SET source_site = ? WHERE id = ?",
                (canonical_site, row_id),
            )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_site_vid "
        "ON videos(source_site, video_id)"
    )

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_videos_title ON videos(title)")
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_transcriptions_video ON transcriptions(video_id)"
    )
    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_transcriptions_fulltext ON transcriptions(full_text)"
    )
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_status ON history(status)")

    for key, value in DEFAULT_SETTINGS.items():
        cursor.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )


def compute_schema_and_defaults_fingerprint() -> str:
    """Deterministic SHA-256 of the schema DDL and DEFAULT_SETTINGS."""
    conn = sqlite3.connect(":memory:")
    try:
        cursor = conn.cursor()
        _apply_schema_and_migrations(cursor)
        schema_rows = cursor.execute(
            """
            SELECT type, name, sql
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite_%'
            ORDER BY type, name
            """
        ).fetchall()
    finally:
        conn.close()

    home_str = str(Path.home())
    payload = {
        "schema": [
            [str(row[0] or ""), str(row[1] or ""), str(row[2] or "")]
            for row in schema_rows
        ],
        "default_settings": sorted(
            (str(k), str(v).replace(home_str, "~") if home_str else str(v))
            for k, v in DEFAULT_SETTINGS.items()
        ),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _check_migration_blocked_readonly(conn) -> None:
    """Fast read-only check before creating a pre-migration backup.

    Prevents repeated blocked openings from accumulating duplicate backup files
    across schema versions 1, 2, and 3 (inspecting actual columns present on `jobs`).
    Never treats query errors as 'not blocked'.
    The authoritative check still runs inside BEGIN IMMEDIATE during migration.
    """
    has_jobs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    if not has_jobs:
        return

    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    hb_expr = "heartbeat_at" if "heartbeat_at" in cols else "NULL"
    pid_expr = "executor_pid" if "executor_pid" in cols else "NULL"
    started_expr = "executor_started_at" if "executor_started_at" in cols else "NULL"

    rows = conn.execute(
        f"""
        SELECT id, {hb_expr}, {pid_expr}, {started_expr}
        FROM jobs
        WHERE status = 'running'
        """
    ).fetchall()
    if not rows:
        return
    cutoff = datetime.now() - timedelta(seconds=120)
    for _jid, hb_raw, exec_pid, exec_started in rows:
        if exec_pid is not None and exec_started and is_executor_alive(exec_pid, exec_started):
            raise MigrationBlockedError(
                "Não é possível migrar o banco de dados enquanto há um executor ativo em execução."
            )
        hb_dt = _parse_timestamp(hb_raw)
        if hb_dt is not None and hb_dt >= cutoff:
            raise MigrationBlockedError(
                "Não é possível migrar o banco de dados enquanto há um trabalho em execução com heartbeat válido."
            )


def _migrate_database(*, force_if_equal: bool = False) -> int:
    with _schema_migration_lock:
        db_path = Path(Config().db_path)
        conn = _connect()
        try:
            current = _read_user_version(conn)
            if current > SCHEMA_VERSION or (not force_if_equal and current >= SCHEMA_VERSION):
                return current
            needs_upgrade = current < SCHEMA_VERSION
            if needs_upgrade and current > 0:
                _check_migration_blocked_readonly(conn)
        finally:
            conn.close()

        # Verified backup OUTSIDE the write transaction, only when upgrading an existing DB (never repeated).
        if needs_upgrade and current > 0:
            _create_pre_migration_backup(db_path, current, SCHEMA_VERSION)

        conn = _connect()
        try:
            conn.isolation_level = None
            cursor = conn.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                current = _read_user_version(conn)
                if current > SCHEMA_VERSION or (not force_if_equal and current >= SCHEMA_VERSION):
                    cursor.execute("ROLLBACK")
                    return current

                _apply_schema_and_migrations(cursor)
                cursor.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
                cursor.execute("COMMIT")
                return SCHEMA_VERSION
            except Exception:
                if conn.in_transaction:
                    cursor.execute("ROLLBACK")
                raise
        finally:
            conn.close()


def ensure_database_ready(*, timeout_seconds: Optional[float] = None) -> int:
    """Ensure the active SQLite file matches SCHEMA_VERSION via PRAGMA user_version.

    - Read-only fast path when user_version >= SCHEMA_VERSION (no DDL, INSERT, or write tx).
    - If user_version > SCHEMA_VERSION, never migrate or downgrade.
    - If user_version < SCHEMA_VERSION, migrate atomically inside BEGIN IMMEDIATE and
      persist PRAGMA user_version = SCHEMA_VERSION in the same transaction.
    - No path or inode cache: PRAGMA user_version is always read from the DB header.
    """
    conn = _connect_with_timeout(timeout_seconds)
    try:
        current = _read_user_version(conn)
        if current >= SCHEMA_VERSION:
            return current
    finally:
        conn.close()

    return _migrate_database(force_if_equal=False)


def init_database() -> int:
    """Explicit bootstrap/migration entry point (never downgrades future versions)."""
    return _migrate_database(force_if_equal=True)


def normalize_source_site(source_site=None, url=None, info=None):
    """Deterministic platform identity key.

    YouTube extractor variants and hosts collapse to 'youtube'.
    """
    raw = None
    if info and isinstance(info, dict):
        raw = info.get("extractor_key") or info.get("extractor")
    if not raw and source_site:
        raw = source_site
    if raw:
        key = str(raw).strip().lower()
        # yt-dlp keys: Youtube, youtube:tab, YoutubeYtBe, etc.
        if key.startswith("youtube") or key in {"youtu.be", "youtube.com", "www.youtube.com"}:
            return "youtube"
        if key in {"vimeo", "vimeo.com", "www.vimeo.com", "player.vimeo.com"}:
            return "vimeo"
        if key in {"soundcloud", "soundcloud.com", "www.soundcloud.com"}:
            return "soundcloud"
        if key and key not in {"unknown", "none", "null"}:
            # drop nested extractor suffixes like "vimeo:user"
            return key.split(":")[0]
    if url:
        try:
            from urllib.parse import urlparse
            from core.url_resolver import is_youtube_url

            if is_youtube_url(url):
                return "youtube"
            host = (urlparse(url).netloc or "").lower()
            if host.startswith("www."):
                host = host[4:]
            host = host.split(":")[0]
            if host in {"youtu.be", "youtube.com", "m.youtube.com", "music.youtube.com"}:
                return "youtube"
            if host == "vimeo.com" or host.endswith(".vimeo.com"):
                return "vimeo"
            if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
                return "soundcloud"
            if host:
                return host
        except Exception:
            pass
    return "unknown"


def get_setting(key):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    result = cursor.fetchone()
    conn.close()
    return result[0] if result else None


def set_setting(key, value):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
        (key, value),
    )
    conn.commit()
    conn.close()


def set_settings_bulk(settings_map):
    """Persist multiple settings atomically in a single SQLite transaction.

    Rolls back completely if any statement fails so previous preferences stay intact.
    """
    if not settings_map:
        return
    items = list(settings_map.items())
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            for key, value in items:
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


class ActiveWorkError(RuntimeError):
    """Raised when a destructive DB operation (e.g. restore) is blocked by active/queued jobs."""


class CorruptDatabaseError(RuntimeError):
    """Raised when the live DB is corrupted and cannot be inspected for active jobs."""


_REQUIRED_BACKUP_TABLES = frozenset({"settings", "videos", "transcriptions"})


def _is_busy_or_locked_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_corrupt_db_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    if _is_busy_or_locked_error(exc):
        return False
    msg = str(exc).lower()
    if isinstance(exc, sqlite3.OperationalError):
        return any(
            tok in msg
            for tok in ("malformed", "not a database", "corrupt", "file is encrypted")
        )
    return True


def _count_active_jobs_on_conn(conn) -> int:
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise


def _validate_backup_source(source: Path) -> int:
    """Validate that source is a healthy YouTube Transcriber backup compatible with SCHEMA_VERSION."""
    if not source.exists():
        raise FileNotFoundError(f"backup not found: {source}")
    if source.stat().st_size == 0:
        raise ValueError(
            "Arquivo de backup inválido: o arquivo está vazio e não contém as tabelas "
            "esperadas do YouTube Transcriber (settings, videos, transcriptions)."
        )

    conn = sqlite3.connect(str(source))
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        check = str(row[0]) if row else "unknown"
        if check != "ok":
            raise RuntimeError(f"backup quick_check failed before restore: {check}")

        src_ver = _read_user_version(conn)
        if src_ver > SCHEMA_VERSION:
            raise ValueError(
                f"Backup incompatível: versão do esquema ({src_ver}) é mais nova "
                f"que a suportada ({SCHEMA_VERSION})."
            )

        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = sorted(_REQUIRED_BACKUP_TABLES - tables)
        if missing:
            raise ValueError(
                "Arquivo de backup inválido: faltam tabelas obrigatórias do "
                f"YouTube Transcriber ({', '.join(missing)})."
            )
        return src_ver
    finally:
        conn.close()


def _clear_stale_maintenance_on_cursor(cursor) -> bool:
    """Return True if a live process holds the maintenance marker; clear stale markers and return False."""
    try:
        row = cursor.execute(
            "SELECT value FROM app_meta WHERE key = ?",
            (MAINTENANCE_META_KEY,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    if not row or not row[0]:
        return False
    try:
        meta = json.loads(row[0])
        pid = meta.get("pid")
        started_at = meta.get("started_at")
    except Exception:
        cursor.execute("DELETE FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,))
        return False
    if is_executor_alive(pid, started_at):
        return True
    cursor.execute("DELETE FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,))
    return False


def _set_maintenance_marker_on_cursor(cursor, reason: str = "restore") -> tuple:
    pid, started_at = get_process_identity()
    payload = json.dumps(
        {
            "pid": pid,
            "started_at": started_at,
            "reason": reason,
            "acquired_at": datetime.now().isoformat(),
        },
        ensure_ascii=False,
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    cursor.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
        (MAINTENANCE_META_KEY, payload),
    )
    return pid, started_at


def _release_maintenance_marker_on_path(db_path: Path, expected_pid=None, expected_started_at=None) -> None:
    if not db_path.exists():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=2.0)
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            row = cur.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (MAINTENANCE_META_KEY,),
            ).fetchone()
            if row and row[0]:
                if expected_pid is None:
                    cur.execute("DELETE FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,))
                else:
                    try:
                        meta = json.loads(row[0])
                    except Exception:
                        meta = {}
                    if meta.get("pid") == expected_pid and meta.get("started_at") == expected_started_at:
                        cur.execute("DELETE FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,))
            conn.execute("COMMIT")
        except Exception:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
        finally:
            conn.close()
    except Exception:
        pass


def _migrate_and_validate_staged_copy(tmp_path: Path) -> None:
    """Migrate the staged temp copy (if user_version < SCHEMA_VERSION), resolve any running
    jobs to failed, clear any maintenance marker from the backup, and quick_check it."""
    conn = sqlite3.connect(str(tmp_path), detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        current = _read_user_version(conn)
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            # In any restored backup, every running row is from an interrupted run;
            # clear them and any maintenance marker BEFORE schema migration so the partial unique index succeeds.
            now_mig = datetime.now()
            try:
                has_exec_cols = _column_exists(cursor, "jobs", "executor_pid")
                if has_exec_cols:
                    cursor.execute(
                        """
                        UPDATE jobs
                        SET status = 'failed',
                            finished_at = COALESCE(finished_at, ?),
                            error_message = COALESCE(error_message, 'Job interrupted: restored from backup while running'),
                            worker_id = NULL,
                            heartbeat_at = NULL,
                            executor_pid = NULL,
                            executor_started_at = NULL
                        WHERE status = 'running'
                        """,
                        (now_mig,),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE jobs
                        SET status = 'failed',
                            finished_at = COALESCE(finished_at, ?),
                            error_message = COALESCE(error_message, 'Job interrupted: restored from backup while running'),
                            worker_id = NULL,
                            heartbeat_at = NULL
                        WHERE status = 'running'
                        """,
                        (now_mig,),
                    )
            except sqlite3.OperationalError:
                pass
            try:
                cursor.execute("DELETE FROM app_meta WHERE key = ?", (MAINTENANCE_META_KEY,))
            except sqlite3.OperationalError:
                pass

            if current < SCHEMA_VERSION:
                _apply_schema_and_migrations(cursor)
                cursor.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
        row = conn.execute("PRAGMA quick_check").fetchone()
        check_tmp = str(row[0]) if row else "unknown"
        if check_tmp != "ok":
            raise RuntimeError(f"restored temp quick_check failed: {check_tmp}")
    finally:
        conn.close()


def _backup_sqlite_database(src_conn: sqlite3.Connection, dst_conn: sqlite3.Connection) -> None:
    """Copy src_conn into dst_conn using SQLite Online Backup API."""
    src_conn.backup(dst_conn)


def restore_database_guarded(
    backup_path,
    *,
    destination_path=None,
    before_replace_hook=None,
    allow_corrupt_destination: bool = False,
    lock_timeout_seconds: float = 5.0,
):
    """Restore a SQLite backup only when no job is queued or running.

    1. Validates backup integrity, required tables (settings, videos, transcriptions),
       and schema version (rejects user_version > SCHEMA_VERSION).
    2. Stages a copy via SQLite Online Backup API, migrates it to SCHEMA_VERSION,
       and validates quick_check BEFORE touching the live database.
    3. Acquires PRAGMA locking_mode=EXCLUSIVE + BEGIN EXCLUSIVE on the live DB to
       re-verify active/queued jobs atomically across processes, commits while
       retaining the exclusive lock, and copies the staged DB in-place via the
       SQLite Online Backup API (so already-open connections see restored data
       immediately without enabling WAL). Busy/locked DB raises ActiveWorkError
       within lock_timeout_seconds.
    4. If the live DB is corrupted (not merely locked/busy), raises
       CorruptDatabaseError unless allow_corrupt_destination=True, in which case
       the damaged file is preserved under a .corrupt-<stamp> name before replacing.
    """
    from datetime import timezone
    import os

    source = Path(backup_path)
    destination = Path(destination_path) if destination_path else Path(Config().db_path)
    assert_write_allowed(destination, operation="restore_database")

    # 1. Validate source backup first (rejects empty/foreign/newer/corrupt backups)
    _validate_backup_source(source)

    # 2. Fast pre-check + acquire maintenance marker on live DB before staging
    maint_owner = None
    if destination.exists():
        pre_conn = sqlite3.connect(str(destination), timeout=lock_timeout_seconds)
        pre_conn.isolation_level = None
        try:
            min_writer = _read_min_writer_schema(pre_conn)
            if min_writer > SCHEMA_VERSION:
                raise SchemaReadOnlyError(
                    f"Banco de dados exige versão mínima de escrita {min_writer}, "
                    f"mas este aplicativo suporta até a versão {SCHEMA_VERSION}. "
                    "Atualize o aplicativo para restaurar."
                )
            pre_conn.execute("BEGIN IMMEDIATE")
            cur = pre_conn.cursor()
            if _clear_stale_maintenance_on_cursor(cur):
                pre_conn.execute("ROLLBACK")
                raise ActiveWorkError(
                    "Há uma operação de manutenção em andamento em outro processo."
                )
            if _count_active_jobs_on_conn(pre_conn) > 0:
                pre_conn.execute("ROLLBACK")
                raise ActiveWorkError(
                    "Não é possível restaurar o backup enquanto houver trabalho ativo ou na fila."
                )
            maint_owner = _set_maintenance_marker_on_cursor(cur, reason="restore")
            pre_conn.execute("COMMIT")
        except Exception as exc:
            try:
                if pre_conn.in_transaction:
                    pre_conn.execute("ROLLBACK")
            except Exception:
                pass
            if isinstance(exc, (ActiveWorkError, SchemaReadOnlyError)):
                raise
            if _is_busy_or_locked_error(exc):
                raise ActiveWorkError(
                    "O banco de dados está ocupado no momento. Tente novamente quando não houver operações em andamento."
                ) from exc
            if _is_corrupt_db_error(exc):
                if not allow_corrupt_destination:
                    raise CorruptDatabaseError(
                        "O banco de dados atual está danificado e não é possível verificar trabalhos ativos."
                    ) from exc
            else:
                raise
        finally:
            pre_conn.close()

    # 3. Stage verified copy into a temporary file alongside destination, migrate & validate BEFORE replace
    destination.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    tmp = destination.with_suffix(destination.suffix + f".restore-tmp-{stamp}")
    assert_write_allowed(tmp, operation="restore_database_tmp")

    try:
        src = sqlite3.connect(str(source))
        try:
            dst = sqlite3.connect(str(tmp))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()

        # Migrate & quick_check staged copy BEFORE touching destination
        _migrate_and_validate_staged_copy(tmp)

        # Optional hook (for tests simulating another process creating work or failing mid-restore)
        if before_replace_hook is not None:
            before_replace_hook(tmp, destination)

        # 4. Acquire exclusive lock on live DB and re-check active/queued jobs atomically
        with _schema_migration_lock:
            lock_conn = None
            dest_corrupt = False
            if destination.exists():
                lock_conn = sqlite3.connect(str(destination), timeout=lock_timeout_seconds)
                lock_conn.isolation_level = None
                try:
                    lock_conn.execute("PRAGMA locking_mode = EXCLUSIVE")
                    lock_conn.execute("BEGIN EXCLUSIVE")
                    if _count_active_jobs_on_conn(lock_conn) > 0:
                        raise ActiveWorkError(
                            "Não é possível restaurar o backup enquanto houver trabalho ativo ou na fila."
                        )
                    # COMMIT ends the transaction while PRAGMA locking_mode=EXCLUSIVE
                    # retains the OS-level exclusive lock until lock_conn.close().
                    lock_conn.execute("COMMIT")
                except Exception as exc:
                    try:
                        if lock_conn.in_transaction:
                            lock_conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    lock_conn.close()
                    lock_conn = None
                    if isinstance(exc, ActiveWorkError):
                        raise
                    if _is_busy_or_locked_error(exc):
                        raise ActiveWorkError(
                            "O banco de dados está ocupado no momento. Tente novamente quando não houver operações em andamento."
                        ) from exc
                    if _is_corrupt_db_error(exc):
                        if not allow_corrupt_destination:
                            raise CorruptDatabaseError(
                                "O banco de dados atual está danificado e não é possível verificar trabalhos ativos."
                            ) from exc
                        dest_corrupt = True
                    else:
                        raise

            try:
                if dest_corrupt and destination.exists():
                    corrupt_backup = destination.with_suffix(
                        destination.suffix + f".corrupt-{stamp}"
                    )
                    assert_write_allowed(corrupt_backup, operation="restore_corrupt_backup")
                    os.replace(str(destination), str(corrupt_backup))
                    try:
                        os.replace(str(tmp), str(destination))
                    except Exception:
                        try:
                            if corrupt_backup.exists() and not destination.exists():
                                os.replace(str(corrupt_backup), str(destination))
                        except OSError:
                            pass
                        raise
                elif lock_conn is not None:
                    # Contract §10.5: copy validated staged DB into the live DB via SQLite Backup API
                    # (same inode) while lock_conn retains its EXCLUSIVE lock so already-open
                    # connections immediately see restored data and no writer/reader can race.
                    staged_conn = sqlite3.connect(str(tmp))
                    try:
                        _backup_sqlite_database(staged_conn, lock_conn)
                    except Exception as exc:
                        if _is_busy_or_locked_error(exc):
                            raise ActiveWorkError(
                                "O banco de dados está ocupado no momento. Tente novamente quando não houver operações em andamento."
                            ) from exc
                        raise
                    finally:
                        staged_conn.close()
                else:
                    os.replace(str(tmp), str(destination))
            finally:
                if lock_conn is not None:
                    try:
                        if lock_conn.in_transaction:
                            lock_conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    lock_conn.close()

        return destination
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        if maint_owner is not None:
            _release_maintenance_marker_on_path(destination, maint_owner[0], maint_owner[1])


def add_video(
    url,
    video_id=None,
    title=None,
    channel=None,
    duration=None,
    thumbnail_url=None,
    audio_path=None,
    video_path=None,
    source_site=None,
):
    conn = _connect()
    cursor = conn.cursor()

    site = normalize_source_site(source_site=source_site, url=url)

    # Identity: (source_site, video_id) when video_id present; else exact URL.
    # Never merge cross-site records that share only video_id.
    row = None
    if video_id:
        cursor.execute(
            """
            SELECT id FROM videos
            WHERE source_site = ? AND video_id = ?
            LIMIT 1
            """,
            (site, video_id),
        )
        row = cursor.fetchone()
    if not row and url:
        cursor.execute(
            """
            SELECT id FROM videos
            WHERE url = ? AND COALESCE(source_site, 'youtube') = ?
            LIMIT 1
            """,
            (url, site),
        )
        row = cursor.fetchone()
    if not row and url and not video_id:
        cursor.execute("SELECT id FROM videos WHERE url = ? LIMIT 1", (url,))
        row = cursor.fetchone()

    if row:
        video_db_id = row[0]
        site_update = None if site == "unknown" else site
        cursor.execute(
            """
            UPDATE videos
            SET title = COALESCE(?, title),
                channel = COALESCE(?, channel),
                duration = COALESCE(?, duration),
                thumbnail_url = COALESCE(?, thumbnail_url),
                audio_path = COALESCE(?, audio_path),
                video_path = COALESCE(?, video_path),
                source_site = COALESCE(?, source_site),
                video_id = COALESCE(?, video_id)
            WHERE id = ?
            """,
            (
                title,
                channel,
                duration,
                thumbnail_url,
                to_storage_path(audio_path),
                to_storage_path(video_path),
                site_update,
                video_id,
                video_db_id,
            ),
        )
    else:
        cursor.execute(
            """
            INSERT INTO videos
            (url, video_id, title, channel, duration, thumbnail_url, audio_path, video_path, source_site)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                url,
                video_id,
                title,
                channel,
                duration,
                thumbnail_url,
                to_storage_path(audio_path),
                to_storage_path(video_path),
                site,
            ),
        )
        video_db_id = cursor.lastrowid

    conn.commit()
    conn.close()
    return video_db_id


def update_video_media(video_id, audio_path=None, video_path=None):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE videos
        SET audio_path = ?, video_path = ?
        WHERE id = ?
        """,
        (to_storage_path(audio_path), to_storage_path(video_path), video_id),
    )
    conn.commit()
    conn.close()


def _assert_job_ownership_on_cursor(cursor, job_id, executor_pid, executor_started_at) -> None:
    """Verify inside an open transaction that `job_id` is still running and owned by (executor_pid, executor_started_at)."""
    if not job_id or executor_pid is None or not executor_started_at:
        return
    row = cursor.execute(
        """
        SELECT 1 FROM jobs
        WHERE id = ?
          AND status = 'running'
          AND executor_pid = ?
          AND executor_started_at = ?
        """,
        (str(job_id), int(executor_pid), str(executor_started_at)),
    ).fetchone()
    if row is None:
        raise JobOwnershipLostError(
            f"Executor ({executor_pid}) perdeu a propriedade do trabalho {job_id}."
        )


def _enqueue_rag_job_on_cursor(cursor, transcription_id, op="index"):
    """Insert a queued RAG job on an existing transaction cursor.

    - op='forget' is ALWAYS persisted regardless of rag_enabled / rag_index_on_save.
    - op='index' is persisted unless rag_enabled == '0' (for revisions/switches) or
      rag_index_on_save == '0' (when caller checks auto-index).
    """
    now = datetime.now()
    cursor.execute(
        """
        INSERT INTO rag_index_jobs
            (transcription_id, op, status, attempts, created_at, updated_at)
        VALUES (?, ?, 'queued', 0, ?, ?)
        """,
        (int(transcription_id), op or "index", now, now),
    )
    return cursor.lastrowid


def _get_setting_on_cursor(cursor, key, default=None):
    row = cursor.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None or row[0] is None:
        return default
    return row[0]


def _schedule_rag_background_best_effort():
    try:
        from core.rag_bridge import is_rag_enabled, process_queue, schedule_background

        if is_rag_enabled():
            schedule_background(process_queue)
    except Exception:
        pass


def save_transcription(
    video_id,
    text,
    segments=None,
    language="pt",
    model="small",
    audio_hash=None,
    source_audio_hash=None,
    asr_preprocess_requested=None,
    asr_preprocess_applied=None,
    asr_preprocess_filter=None,
    asr_preprocess_fallback_reason=None,
    *,
    source_kind="whisper",
    source_language=None,
    comparison_group=None,
    is_effective=1,
    owner_job_id=None,
    owner_executor_pid=None,
    owner_executor_started_at=None,
):
    eff_source_kind = str(source_kind or "whisper").strip().lower()
    if eff_source_kind not in VALID_SOURCE_KINDS:
        raise ValueError(
            f"Invalid source_kind {source_kind!r}; expected one of {VALID_SOURCE_KINDS}"
        )
    eff_is_effective = 1 if int(is_effective) else 0

    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            _assert_job_ownership_on_cursor(
                cursor, owner_job_id, owner_executor_pid, owner_executor_started_at
            )
            word_count = len(text.split()) if text else 0
            duration = 0
            if segments:
                duration = max(seg.get("end", 0) for seg in segments)
            segments_json = json.dumps(segments, ensure_ascii=False) if segments else None

            cursor.execute(
                """
                INSERT INTO transcriptions
                (video_id, language, full_text, segments_json, word_count, duration_seconds,
                 model_used, audio_hash, source_audio_hash,
                 asr_preprocess_requested, asr_preprocess_applied,
                 asr_preprocess_filter, asr_preprocess_fallback_reason,
                 source_kind, source_language, comparison_group, is_effective)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    language,
                    text,
                    segments_json,
                    word_count,
                    duration,
                    model,
                    audio_hash,
                    source_audio_hash,
                    asr_preprocess_requested,
                    asr_preprocess_applied,
                    asr_preprocess_filter,
                    asr_preprocess_fallback_reason,
                    eff_source_kind,
                    source_language,
                    comparison_group,
                    eff_is_effective,
                ),
            )
            transcription_id = cursor.lastrowid
            if (
                eff_is_effective == 1
                and (_get_setting_on_cursor(cursor, "rag_enabled", "1") == "1")
                and (_get_setting_on_cursor(cursor, "rag_index_on_save", "1") == "1")
            ):
                _enqueue_rag_job_on_cursor(cursor, transcription_id, op="index")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    if eff_is_effective == 1:
        try:
            from core.rag_bridge import on_transcription_saved

            on_transcription_saved(transcription_id)
        except Exception:
            pass

    return transcription_id


def add_alternative_transcription(base_id, text, segments, *, source_kind, language, source_language=None):
    """Store another version of an existing transcription, without changing which one is in use.

    A single transcription becomes a comparison group in the same transaction. Returns
    (id, comparison_group, created); a version of that kind already in the group is kept as it is.
    """
    if source_kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"Invalid source_kind {source_kind!r}; expected one of {VALID_SOURCE_KINDS}")
    base_id = int(base_id)
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            base = cursor.execute(
                "SELECT video_id, comparison_group, COALESCE(is_effective, 1) FROM transcriptions WHERE id = ?",
                (base_id,),
            ).fetchone()
            if base is None or (base[1] is None and not base[2]):
                raise ValueError("A transcrição não está mais disponível.")
            video_id, group, _ = base
            if group is None:
                group = f"cmp-{uuid.uuid4().hex[:12]}"
                cursor.execute("UPDATE transcriptions SET comparison_group = ? WHERE id = ?", (group, base_id))
            known = cursor.execute(
                "SELECT id FROM transcriptions WHERE comparison_group = ? "
                "AND COALESCE(source_kind, 'whisper') = ? ORDER BY id DESC LIMIT 1",
                (group, source_kind),
            ).fetchone()
            if known:
                cursor.execute("ROLLBACK")
                return int(known[0]), group, False
            cursor.execute(
                """
                INSERT INTO transcriptions
                (video_id, language, full_text, segments_json, word_count, duration_seconds,
                 model_used, source_kind, source_language, comparison_group, is_effective)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    video_id, language, text,
                    json.dumps(segments, ensure_ascii=False) if segments else None,
                    len((text or "").split()),
                    max((seg.get("end", 0) for seg in segments or ()), default=0),
                    source_kind, source_kind, source_language or language, group,
                ),
            )
            new_id = int(cursor.lastrowid)
            cursor.execute("COMMIT")
            return new_id, group, True
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _revision_text_sha256(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _revision_segments_sha256(segments):
    if segments is None:
        return None
    payload = json.dumps(
        segments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _json_or_none(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _decode_json_or(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def _revision_row_to_dict(row):
    if row is None:
        return None
    keys = set(row.keys())

    def field(name, default=None):
        return row[name] if name in keys else default

    return {
        "id": field("id"),
        "transcription_id": field("transcription_id"),
        "revision_number": field("revision_number"),
        "status": field("status"),
        "is_active": int(field("is_active") or 0),
        "model": field("model"),
        "prompt_version": field("prompt_version"),
        "glossary_version": field("glossary_version"),
        "source_text_sha256": field("source_text_sha256"),
        "source_segments_sha256": field("source_segments_sha256"),
        "improved_text": field("improved_text") or "",
        "improved_segments": _decode_json_or(field("improved_segments_json"), None),
        "study_markdown": field("study_markdown") or "",
        "proposals": _decode_json_or(field("proposals_json"), {}),
        "decisions": _decode_json_or(field("decisions_json"), {}),
        "outtakes": _decode_json_or(field("outtakes_json"), []),
        "word_count": int(field("word_count") or 0),
        "chunk_count": int(field("chunk_count") or 0),
        "usage": _decode_json_or(field("usage_json"), {}),
        "created_at": field("created_at"),
        "updated_at": field("updated_at"),
        "approved_at": field("approved_at"),
    }


def create_transcription_revision(
    transcription_id,
    *,
    model,
    prompt_version,
    glossary_version,
    improved_text,
    improved_segments=None,
    study_markdown="",
    proposals=None,
    decisions=None,
    outtakes=None,
    chunk_count=0,
    usage=None,
):
    """Persist a complete draft without modifying the source transcription."""

    conn = _connect()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        source = cursor.execute(
            "SELECT full_text, segments_json FROM transcriptions WHERE id = ?",
            (transcription_id,),
        ).fetchone()
        if source is None:
            raise ValueError(f"Transcrição inexistente: {transcription_id}")

        source_segments = _decode_json_or(source["segments_json"], None)
        revision_number = cursor.execute(
            """
            SELECT COALESCE(MAX(revision_number), 0) + 1
            FROM transcription_revisions
            WHERE transcription_id = ?
            """,
            (transcription_id,),
        ).fetchone()[0]
        cursor.execute(
            """
            INSERT INTO transcription_revisions (
                transcription_id, revision_number, status, is_active,
                model, prompt_version, glossary_version,
                source_text_sha256, source_segments_sha256,
                improved_text, improved_segments_json, study_markdown,
                proposals_json, decisions_json, outtakes_json,
                word_count, chunk_count, usage_json
            )
            VALUES (?, ?, 'draft', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transcription_id,
                revision_number,
                model,
                prompt_version,
                glossary_version,
                _revision_text_sha256(source["full_text"]),
                _revision_segments_sha256(source_segments),
                improved_text or "",
                _json_or_none(improved_segments),
                study_markdown or "",
                _json_or_none(proposals or {}),
                _json_or_none(decisions or {}),
                _json_or_none(outtakes or []),
                len((improved_text or "").split()),
                int(chunk_count or 0),
                _json_or_none(usage or {}),
            ),
        )
        revision_id = cursor.lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return get_transcription_revision(revision_id)


def get_transcription_revision(revision_id):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM transcription_revisions WHERE id = ?",
            (revision_id,),
        ).fetchone()
        return _revision_row_to_dict(row)
    finally:
        conn.close()


def get_active_transcription_revision(transcription_id):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT * FROM transcription_revisions
            WHERE transcription_id = ? AND is_active = 1 AND status = 'approved'
            ORDER BY revision_number DESC
            LIMIT 1
            """,
            (transcription_id,),
        ).fetchone()
        return _revision_row_to_dict(row)
    finally:
        conn.close()


def list_transcription_revisions(transcription_id, include_rejected=True):
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        if include_rejected:
            rows = conn.execute(
                """
                SELECT * FROM transcription_revisions
                WHERE transcription_id = ?
                ORDER BY revision_number DESC
                """,
                (transcription_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM transcription_revisions
                WHERE transcription_id = ? AND status != 'rejected'
                ORDER BY revision_number DESC
                """,
                (transcription_id,),
            ).fetchall()
        return [_revision_row_to_dict(row) for row in rows]
    finally:
        conn.close()


def approve_transcription_revision(
    revision_id,
    *,
    improved_text=None,
    improved_segments=None,
    study_markdown=None,
    decisions=None,
    outtakes=None,
):
    """Atomically activate one draft, rejecting stale source snapshots."""

    conn = _connect()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        revision = cursor.execute(
            "SELECT * FROM transcription_revisions WHERE id = ?",
            (revision_id,),
        ).fetchone()
        if revision is None:
            raise ValueError(f"Revisão inexistente: {revision_id}")
        if revision["status"] != "draft":
            raise ValueError("Somente uma revisão draft pode ser aprovada")

        source = cursor.execute(
            "SELECT full_text, segments_json FROM transcriptions WHERE id = ?",
            (revision["transcription_id"],),
        ).fetchone()
        if source is None:
            raise ValueError("A transcrição de origem não existe mais")
        source_segments = _decode_json_or(source["segments_json"], None)
        if _revision_text_sha256(source["full_text"]) != revision["source_text_sha256"]:
            raise ValueError("A transcrição original mudou desde a geração do draft")
        if _revision_segments_sha256(source_segments) != revision["source_segments_sha256"]:
            raise ValueError("Os segmentos originais mudaram desde a geração do draft")

        final_text = (
            revision["improved_text"] if improved_text is None else improved_text
        ) or ""
        final_segments = (
            revision["improved_segments_json"]
            if improved_segments is None
            else _json_or_none(improved_segments)
        )
        final_markdown = (
            revision["study_markdown"] if study_markdown is None else study_markdown
        ) or ""
        final_decisions = (
            revision["decisions_json"]
            if decisions is None
            else _json_or_none(decisions)
        )
        final_outtakes = (
            revision["outtakes_json"]
            if outtakes is None
            else _json_or_none(outtakes)
        )

        cursor.execute(
            """
            UPDATE transcription_revisions
            SET is_active = 0, updated_at = CURRENT_TIMESTAMP
            WHERE transcription_id = ? AND is_active = 1
            """,
            (revision["transcription_id"],),
        )
        cursor.execute(
            """
            UPDATE transcription_revisions
            SET status = 'approved', is_active = 1,
                improved_text = ?, improved_segments_json = ?,
                study_markdown = ?, decisions_json = ?, outtakes_json = ?,
                word_count = ?, updated_at = CURRENT_TIMESTAMP,
                approved_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                final_text,
                final_segments,
                final_markdown,
                final_decisions,
                final_outtakes,
                len(final_text.split()),
                revision_id,
            ),
        )
        # Record RAG index job inside the SAME transaction (contract §8 Memória)
        eff_row = cursor.execute(
            "SELECT COALESCE(is_effective, 1) FROM transcriptions WHERE id = ?",
            (revision["transcription_id"],),
        ).fetchone()
        if eff_row and int(eff_row[0]) == 1:
            _enqueue_rag_job_on_cursor(cursor, revision["transcription_id"], op="index")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    approved = get_transcription_revision(revision_id)
    try:
        from core.rag_bridge import on_transcription_saved

        on_transcription_saved(approved["transcription_id"])
    except Exception:
        pass
    return approved


def reject_transcription_revision(revision_id):
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute("BEGIN IMMEDIATE")
        row = cursor.execute(
            "SELECT status, is_active FROM transcription_revisions WHERE id = ?",
            (revision_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Revisão inexistente: {revision_id}")
        if row[0] != "draft" or row[1]:
            raise ValueError("Somente um draft inativo pode ser rejeitado")
        cursor.execute(
            """
            UPDATE transcription_revisions
            SET status = 'rejected', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (revision_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    rejected = get_transcription_revision(revision_id)
    try:
        from core.rag_bridge import on_transcription_saved

        on_transcription_saved(rejected["transcription_id"])
    except Exception:
        pass
    return rejected


def deactivate_transcription_revision(transcription_id):
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                """
                UPDATE transcription_revisions
                SET is_active = 0, updated_at = CURRENT_TIMESTAMP
                WHERE transcription_id = ? AND is_active = 1
                """,
                (transcription_id,),
            )
            eff_row = cursor.execute(
                "SELECT COALESCE(is_effective, 1) FROM transcriptions WHERE id = ?",
                (transcription_id,),
            ).fetchone()
            if eff_row and int(eff_row[0]) == 1:
                _enqueue_rag_job_on_cursor(cursor, transcription_id, op="index")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    try:
        from core.rag_bridge import on_transcription_saved

        on_transcription_saved(transcription_id)
    except Exception:
        pass


def get_transcription(transcription_id):
    """Load one transcription with video metadata via named columns.

    Uses an explicit SELECT (not t.*) so column order never shifts when
    new transcriptions columns such as is_used are added.
    """
    conn = _connect()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT
            t.id AS id,
            t.video_id AS video_id,
            t.language AS language,
            t.full_text AS full_text,
            t.segments_json AS segments_json,
            t.word_count AS word_count,
            t.duration_seconds AS duration_seconds,
            t.model_used AS model_used,
            t.audio_hash AS audio_hash,
            t.source_audio_hash AS source_audio_hash,
            t.asr_preprocess_requested AS asr_preprocess_requested,
            t.asr_preprocess_applied AS asr_preprocess_applied,
            t.asr_preprocess_filter AS asr_preprocess_filter,
            t.asr_preprocess_fallback_reason AS asr_preprocess_fallback_reason,
            t.created_at AS created_at,
            t.updated_at AS updated_at,
            COALESCE(t.is_used, 0) AS is_used,
            COALESCE(t.source_kind, 'whisper') AS source_kind,
            t.source_language AS source_language,
            t.comparison_group AS comparison_group,
            COALESCE(t.is_effective, 1) AS is_effective,
            ar.id AS active_revision_id,
            ar.revision_number AS active_revision_number,
            ar.status AS active_revision_status,
            ar.model AS active_revision_model,
            ar.prompt_version AS active_revision_prompt_version,
            ar.glossary_version AS active_revision_glossary_version,
            ar.source_text_sha256 AS active_revision_source_text_sha256,
            ar.source_segments_sha256 AS active_revision_source_segments_sha256,
            ar.improved_text AS active_revision_text,
            ar.improved_segments_json AS active_revision_segments_json,
            ar.study_markdown AS active_revision_study_markdown,
            ar.proposals_json AS active_revision_proposals_json,
            ar.decisions_json AS active_revision_decisions_json,
            ar.outtakes_json AS active_revision_outtakes_json,
            ar.word_count AS active_revision_word_count,
            ar.chunk_count AS active_revision_chunk_count,
            ar.usage_json AS active_revision_usage_json,
            ar.created_at AS active_revision_created_at,
            ar.updated_at AS active_revision_updated_at,
            ar.approved_at AS active_revision_approved_at,
            v.title AS video_title,
            v.url AS video_url,
            v.channel AS channel,
            v.video_id AS youtube_video_id,
            v.audio_path AS audio_path,
            v.video_path AS video_path
        FROM transcriptions t
        JOIN videos v ON t.video_id = v.id
        LEFT JOIN transcription_revisions ar
          ON ar.transcription_id = t.id
         AND ar.is_active = 1
         AND ar.status = 'approved'
        WHERE t.id = ?
        """,
        (transcription_id,),
    )

    result = cursor.fetchone()
    conn.close()

    if result:
        segments_raw = result["segments_json"]
        original_segments = json.loads(segments_raw) if segments_raw else None
        active_revision = None
        if result["active_revision_id"] is not None:
            active_revision = {
                "id": result["active_revision_id"],
                "transcription_id": result["id"],
                "revision_number": result["active_revision_number"],
                "status": result["active_revision_status"],
                "is_active": 1,
                "model": result["active_revision_model"],
                "prompt_version": result["active_revision_prompt_version"],
                "glossary_version": result["active_revision_glossary_version"],
                "source_text_sha256": result["active_revision_source_text_sha256"],
                "source_segments_sha256": result[
                    "active_revision_source_segments_sha256"
                ],
                "improved_text": result["active_revision_text"] or "",
                "improved_segments": _decode_json_or(
                    result["active_revision_segments_json"], None
                ),
                "study_markdown": result["active_revision_study_markdown"] or "",
                "proposals": _decode_json_or(
                    result["active_revision_proposals_json"], {}
                ),
                "decisions": _decode_json_or(
                    result["active_revision_decisions_json"], {}
                ),
                "outtakes": _decode_json_or(
                    result["active_revision_outtakes_json"], []
                ),
                "word_count": int(result["active_revision_word_count"] or 0),
                "chunk_count": int(result["active_revision_chunk_count"] or 0),
                "usage": _decode_json_or(
                    result["active_revision_usage_json"], {}
                ),
                "created_at": result["active_revision_created_at"],
                "updated_at": result["active_revision_updated_at"],
                "approved_at": result["active_revision_approved_at"],
            }
        effective_text = (
            active_revision["improved_text"]
            if active_revision is not None
            else result["full_text"]
        )
        effective_segments = (
            active_revision["improved_segments"]
            if active_revision is not None
            else original_segments
        )
        return {
            "id": result["id"],
            "video_id": result["video_id"],
            "language": result["language"],
            "full_text": result["full_text"],
            "segments": original_segments,
            "active_revision": active_revision,
            "effective_text": effective_text,
            "effective_segments": effective_segments,
            "effective_word_count": len((effective_text or "").split()),
            "study_markdown": (
                active_revision["study_markdown"] if active_revision else ""
            ),
            "word_count": result["word_count"],
            "duration": result["duration_seconds"],
            "model": result["model_used"],
            "audio_hash": result["audio_hash"],
            "source_audio_hash": result["source_audio_hash"],
            "asr_preprocess_requested": result["asr_preprocess_requested"],
            "asr_preprocess_applied": result["asr_preprocess_applied"],
            "asr_preprocess_filter": result["asr_preprocess_filter"],
            "asr_preprocess_fallback_reason": result["asr_preprocess_fallback_reason"],
            "created_at": result["created_at"],
            "updated_at": result["updated_at"],
            "is_used": result["is_used"],
            "source_kind": result["source_kind"],
            "source_language": result["source_language"],
            "comparison_group": result["comparison_group"],
            "is_effective": int(result["is_effective"]),
            "video_title": result["video_title"],
            "video_url": result["video_url"],
            "channel": result["channel"],
            "youtube_video_id": result["youtube_video_id"],
            "audio_path": from_storage_path(result["audio_path"]) if result["audio_path"] else None,
            "video_path": from_storage_path(result["video_path"]) if result["video_path"] else None,
        }
    return None


def get_transcription_by_video(video_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT * FROM transcriptions
        WHERE video_id = ?
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (video_id,),
    )
    result = cursor.fetchone()
    conn.close()
    return result


def get_latest_transcription_for_source(video_id=None, url=None, source_site=None):
    conn = _connect()
    cursor = conn.cursor()

    site = normalize_source_site(source_site=source_site, url=url) if (source_site or url) else None

    if video_id and site:
        cursor.execute(
            """
            SELECT t.id, t.created_at
            FROM transcriptions t
            JOIN videos v ON t.video_id = v.id
            WHERE v.video_id = ? AND COALESCE(v.source_site, 'youtube') = ?
            ORDER BY t.created_at DESC
            LIMIT 1
            """,
            (video_id, site),
        )
    elif video_id:
        # Legacy callers without site: prefer youtube, then any
        cursor.execute(
            """
            SELECT t.id, t.created_at
            FROM transcriptions t
            JOIN videos v ON t.video_id = v.id
            WHERE v.video_id = ?
            ORDER BY
                CASE WHEN COALESCE(v.source_site, 'youtube') = 'youtube' THEN 0 ELSE 1 END,
                t.created_at DESC
            LIMIT 1
            """,
            (video_id,),
        )
    elif url:
        if site:
            cursor.execute(
                """
                SELECT t.id, t.created_at
                FROM transcriptions t
                JOIN videos v ON t.video_id = v.id
                WHERE v.url = ? AND COALESCE(v.source_site, 'youtube') = ?
                ORDER BY t.created_at DESC
                LIMIT 1
                """,
                (url, site),
            )
        else:
            cursor.execute(
                """
                SELECT t.id, t.created_at
                FROM transcriptions t
                JOIN videos v ON t.video_id = v.id
                WHERE v.url = ?
                ORDER BY t.created_at DESC
                LIMIT 1
                """,
                (url,),
            )
    else:
        conn.close()
        return None

    result = cursor.fetchone()
    conn.close()
    return result


def get_transcription_by_audio_hash(audio_hash):
    """Audio-hash duplicate detection applies ONLY to 'whisper' origin (contract §8.8)."""
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, created_at
        FROM transcriptions
        WHERE audio_hash = ?
          AND COALESCE(source_kind, 'whisper') = 'whisper'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (audio_hash,),
    )
    result = cursor.fetchone()
    conn.close()
    return result


def search_transcriptions(query, limit=50):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.id, t.video_id, v.title, v.channel,
               COALESCE(ar.word_count, t.word_count), t.language, t.created_at,
               substr(
                   COALESCE(ar.improved_text, t.full_text),
                   max(
                       1,
                       instr(
                           lower(COALESCE(ar.improved_text, t.full_text)),
                           lower(?)
                       ) - 50
                   ),
                   150
               )
               AS snippet
        FROM transcriptions t
        JOIN videos v ON t.video_id = v.id
        LEFT JOIN transcription_revisions ar
          ON ar.transcription_id = t.id
         AND ar.is_active = 1
         AND ar.status = 'approved'
        WHERE COALESCE(t.is_effective, 1) = 1
          AND COALESCE(ar.improved_text, t.full_text) LIKE ?
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ?
        """,
        (query, f"%{query}%", limit),
    )
    results = cursor.fetchall()
    conn.close()
    return results


def get_all_transcriptions(limit=100, offset=0):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.id, v.title, v.channel, t.language,
               COALESCE(ar.word_count, t.word_count),
               t.duration_seconds, t.created_at, COALESCE(t.is_used, 0)
        FROM transcriptions t
        JOIN videos v ON t.video_id = v.id
        LEFT JOIN transcription_revisions ar
          ON ar.transcription_id = t.id
         AND ar.is_active = 1
         AND ar.status = 'approved'
        WHERE COALESCE(t.is_effective, 1) = 1
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    )
    results = cursor.fetchall()
    conn.close()
    return results


def get_transcription_deletion_impact(transcription_id):
    """Return counts of dependent rows and alternative versions in the same comparison_group."""
    conn = _connect()
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        row = cur.execute(
            """
            SELECT id, video_id, COALESCE(source_kind, 'whisper') AS source_kind,
                   source_language, comparison_group, COALESCE(is_effective, 1) AS is_effective
            FROM transcriptions
            WHERE id = ?
            """,
            (int(transcription_id),),
        ).fetchone()
        if row is None:
            return None
        revisions = cur.execute(
            "SELECT COUNT(*) FROM transcription_revisions WHERE transcription_id = ?",
            (int(transcription_id),),
        ).fetchone()[0]
        chat_sessions = cur.execute(
            "SELECT COUNT(*) FROM chat_sessions WHERE transcription_id = ?",
            (int(transcription_id),),
        ).fetchone()[0]
        chat_messages = cur.execute(
            """
            SELECT COUNT(*) FROM chat_messages
            WHERE session_id IN (SELECT id FROM chat_sessions WHERE transcription_id = ?)
            """,
            (int(transcription_id),),
        ).fetchone()[0]
        translations = cur.execute(
            "SELECT COUNT(*) FROM translations WHERE transcription_id = ?",
            (int(transcription_id),),
        ).fetchone()[0]
        alternatives = []
        if row["comparison_group"] is not None:
            alt_rows = cur.execute(
                """
                SELECT id, COALESCE(source_kind, 'whisper') AS source_kind,
                       source_language, language, COALESCE(is_effective, 1) AS is_effective,
                       word_count, created_at
                FROM transcriptions
                WHERE comparison_group = ? AND id != ?
                ORDER BY created_at DESC, id DESC
                """,
                (row["comparison_group"], int(transcription_id)),
            ).fetchall()
            alternatives = [dict(r) for r in alt_rows]
        return {
            "transcription_id": int(transcription_id),
            "video_id": row["video_id"],
            "source_kind": row["source_kind"],
            "comparison_group": row["comparison_group"],
            "is_effective": int(row["is_effective"]),
            "revisions": int(revisions),
            "chat_sessions": int(chat_sessions),
            "chat_messages": int(chat_messages),
            "translations": int(translations),
            "alternatives": alternatives,
        }
    finally:
        conn.close()


def _delete_transcription_rows_on_cursor(cursor, transcription_id):
    """Explicitly delete dependent rows + transcription on cursor (V-09, no global foreign_keys)."""
    tid = int(transcription_id)
    cursor.execute(
        """
        DELETE FROM chat_messages
        WHERE session_id IN (SELECT id FROM chat_sessions WHERE transcription_id = ?)
        """,
        (tid,),
    )
    chat_messages = cursor.rowcount
    cursor.execute("DELETE FROM chat_sessions WHERE transcription_id = ?", (tid,))
    chat_sessions = cursor.rowcount
    cursor.execute("DELETE FROM translations WHERE transcription_id = ?", (tid,))
    translations = cursor.rowcount
    cursor.execute("DELETE FROM transcription_revisions WHERE transcription_id = ?", (tid,))
    revisions = cursor.rowcount
    cursor.execute("DELETE FROM transcriptions WHERE id = ?", (tid,))
    deleted = cursor.rowcount > 0
    return {
        "deleted": deleted,
        "revisions": int(revisions),
        "chat_sessions": int(chat_sessions),
        "chat_messages": int(chat_messages),
        "translations": int(translations),
    }


def delete_transcription(transcription_id, *, activate_alternative_id=None):
    """Delete one transcription and its dependent rows atomically (V-09, contract §8).

    - If deleting an active version that has alternatives in the same comparison_group,
      ``activate_alternative_id`` MUST be provided; otherwise raises ActiveVersionDeletionError.
    - Swaps active version, deletes revisions/chat_sessions/chat_messages/translations/transcription,
      and records rag_index_jobs ('forget' always, 'index' for newly activated) in ONE transaction.
    """
    tid = int(transcription_id)
    alt_id = int(activate_alternative_id) if activate_alternative_id is not None else None
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                """
                SELECT comparison_group, COALESCE(is_effective, 1)
                FROM transcriptions
                WHERE id = ?
                """,
                (tid,),
            ).fetchone()
            if row is None:
                cursor.execute("ROLLBACK")
                return {
                    "deleted": False,
                    "transcription_id": tid,
                    "activated_id": None,
                    "revisions": 0,
                    "chat_sessions": 0,
                    "chat_messages": 0,
                    "translations": 0,
                }
            comp_group, is_eff = row[0], int(row[1])
            activated = None
            if comp_group is not None and is_eff == 1:
                alts = [
                    int(r[0])
                    for r in cursor.execute(
                        "SELECT id FROM transcriptions WHERE comparison_group = ? AND id != ?",
                        (comp_group, tid),
                    ).fetchall()
                ]
                if alts:
                    if alt_id is None:
                        raise ActiveVersionDeletionError(
                            f"Não é possível excluir a versão ativa ({tid}) enquanto houver "
                            f"alternativas no grupo ({alts}) sem escolher qual versão ativar."
                        )
                    if alt_id not in alts:
                        raise ActiveVersionDeletionError(
                            f"A versão alternativa {alt_id} não pertence ao grupo de comparação da transcrição {tid}."
                        )
                    # Swap active version first so trigger allows deleting the deactivated row
                    cursor.execute(
                        "UPDATE transcriptions SET is_effective = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (tid,),
                    )
                    cursor.execute(
                        "UPDATE transcriptions SET is_effective = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (alt_id,),
                    )
                    _enqueue_rag_job_on_cursor(cursor, alt_id, op="index")
                    activated = alt_id

            counts = _delete_transcription_rows_on_cursor(cursor, tid)
            # ALWAYS record 'forget' in rag_index_jobs inside the same transaction (even if RAG disabled)
            _enqueue_rag_job_on_cursor(cursor, tid, op="forget")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    _schedule_rag_background_best_effort()
    return {
        "deleted": counts["deleted"],
        "transcription_id": tid,
        "activated_id": activated,
        "revisions": counts["revisions"],
        "chat_sessions": counts["chat_sessions"],
        "chat_messages": counts["chat_messages"],
        "translations": counts["translations"],
    }


def delete_comparison_group(comparison_group):
    """Delete ALL versions in a comparison_group atomically, recording 'forget' for each."""
    if not comparison_group:
        raise ValueError("comparison_group is required")
    conn = _connect()
    totals = {
        "deleted_ids": [],
        "revisions": 0,
        "chat_sessions": 0,
        "chat_messages": 0,
        "translations": 0,
    }
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            # Order non-effective FIRST so active version is deleted last when no alternatives remain
            rows = cursor.execute(
                """
                SELECT id FROM transcriptions
                WHERE comparison_group = ?
                ORDER BY COALESCE(is_effective, 1) ASC, id ASC
                """,
                (str(comparison_group),),
            ).fetchall()
            for (tid,) in rows:
                c = _delete_transcription_rows_on_cursor(cursor, tid)
                if c["deleted"]:
                    totals["deleted_ids"].append(int(tid))
                    totals["revisions"] += c["revisions"]
                    totals["chat_sessions"] += c["chat_sessions"]
                    totals["chat_messages"] += c["chat_messages"]
                    totals["translations"] += c["translations"]
                    _enqueue_rag_job_on_cursor(cursor, tid, op="forget")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    if totals["deleted_ids"]:
        _schedule_rag_background_best_effort()
    return totals


def switch_effective_transcription(target_transcription_id):
    """Atomically switch the active (is_effective=1) version within a comparison_group.

    - Changes both rows and enqueues RAG 'forget' (old) + 'index' (new) in ONE transaction.
    - A subsequent RAG processing failure NEVER rolls back the committed switch (contract §8.5).
    """
    target_id = int(target_transcription_id)
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                """
                SELECT comparison_group, COALESCE(is_effective, 1)
                FROM transcriptions
                WHERE id = ?
                """,
                (target_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Transcrição inexistente: {target_id}")
            comp_group, cur_eff = row[0], int(row[1])
            if comp_group is None:
                cursor.execute("ROLLBACK")
                return {
                    "changed": False,
                    "previous_id": target_id if cur_eff == 1 else None,
                    "active_id": target_id,
                    "comparison_group": None,
                    "previous_had_approved_revision": False,
                }
            if cur_eff == 1:
                cursor.execute("ROLLBACK")
                return {
                    "changed": False,
                    "previous_id": target_id,
                    "active_id": target_id,
                    "comparison_group": comp_group,
                    "previous_had_approved_revision": False,
                }
            prev_row = cursor.execute(
                """
                SELECT id FROM transcriptions
                WHERE comparison_group = ? AND COALESCE(is_effective, 1) = 1
                LIMIT 1
                """,
                (comp_group,),
            ).fetchone()
            prev_id = int(prev_row[0]) if prev_row else None
            prev_had_rev = False
            if prev_id is not None:
                prev_had_rev = (
                    cursor.execute(
                        """
                        SELECT 1 FROM transcription_revisions
                        WHERE transcription_id = ? AND status = 'approved' AND is_active = 1
                        LIMIT 1
                        """,
                        (prev_id,),
                    ).fetchone()
                    is not None
                )
                cursor.execute(
                    "UPDATE transcriptions SET is_effective = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (prev_id,),
                )
                _enqueue_rag_job_on_cursor(cursor, prev_id, op="forget")
            cursor.execute(
                "UPDATE transcriptions SET is_effective = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (target_id,),
            )
            _enqueue_rag_job_on_cursor(cursor, target_id, op="index")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    _schedule_rag_background_best_effort()
    return {
        "changed": True,
        "previous_id": prev_id,
        "active_id": target_id,
        "comparison_group": comp_group,
        "previous_had_approved_revision": prev_had_rev,
    }


def get_transcription_stats():
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(COALESCE(ar.word_count, t.word_count)) AS total_words,
            SUM(t.duration_seconds) AS total_duration,
            AVG(COALESCE(ar.word_count, t.word_count)) AS avg_words
        FROM transcriptions t
        LEFT JOIN transcription_revisions ar
          ON ar.transcription_id = t.id
         AND ar.is_active = 1
         AND ar.status = 'approved'
        WHERE COALESCE(t.is_effective, 1) = 1
        """
    )
    result = cursor.fetchone()
    conn.close()
    return {
        "total_transcriptions": result[0] or 0,
        "total_words": result[1] or 0,
        "total_duration_hours": (result[2] or 0) / 3600,
        "avg_words_per_video": result[3] or 0,
    }


def add_history(
    video_id,
    status,
    error_message=None,
    output_file=None,
    audio_path=None,
    video_path=None,
    processing_time_seconds=None,
    *,
    operation="transcribe",
    job_id=None,
    input_path=None,
    details_json=None,
    owner_job_id=None,
    owner_executor_pid=None,
    owner_executor_started_at=None,
):
    eff_op = str(operation or "transcribe").strip().lower()
    if eff_op not in VALID_HISTORY_OPERATIONS:
        raise ValueError(
            f"Invalid history operation {operation!r}; expected one of {VALID_HISTORY_OPERATIONS}"
        )
    if isinstance(details_json, (dict, list)):
        details_text = json.dumps(details_json, ensure_ascii=False)
    else:
        details_text = details_json

    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            _assert_job_ownership_on_cursor(
                cursor, owner_job_id, owner_executor_pid, owner_executor_started_at
            )
            cursor.execute(
                """
                INSERT INTO history
                (video_id, status, error_message, output_file, audio_path, video_path,
                 processing_time_seconds, operation, job_id, input_path, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    status,
                    error_message,
                    output_file,
                    to_storage_path(audio_path),
                    to_storage_path(video_path),
                    processing_time_seconds,
                    eff_op,
                    job_id,
                    to_storage_path(input_path) if input_path else None,
                    details_text,
                ),
            )
            hist_id = cursor.lastrowid
            cursor.execute("COMMIT")
            return hist_id
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get_history(limit=50):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT h.id, v.url, v.title, h.status, h.output_file, h.audio_path, h.video_path,
               h.created_at, h.input_path
        FROM history h
        LEFT JOIN videos v ON h.video_id = v.id
        ORDER BY h.created_at DESC, h.id DESC
        LIMIT ?
        """,
        (limit,),
    )
    results = cursor.fetchall()
    conn.close()
    out = []
    for row in results:
        raw_input = from_storage_path(row[8]) if row[8] else None
        title = row[2]
        if not title and raw_input:
            title = Path(raw_input).name
        elif not title and row[4]:
            title = Path(str(row[4])).name
        out.append(
            (
                row[0],
                row[1],
                title,
                row[3],
                row[4],
                from_storage_path(row[5]) if row[5] else None,
                from_storage_path(row[6]) if row[6] else None,
                row[7],
            )
        )
    return out


def clear_history():
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM history")
    conn.commit()
    conn.close()


def add_queue_item(url, priority=0, status="pending"):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO queue (url, priority, status)
        VALUES (?, ?, ?)
        """,
        (url, priority, status),
    )
    queue_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return queue_id


def add_queue_items_bulk(urls, priority=0, status="pending"):
    """Insert multiple queue URLs in one transaction, returning [(queue_id, url), ...]."""
    cleaned = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not cleaned:
        return []
    conn = _connect()
    cursor = conn.cursor()
    inserted = []
    for url in cleaned:
        cursor.execute(
            """
            INSERT INTO queue (url, priority, status)
            VALUES (?, ?, ?)
            """,
            (url, priority, status),
        )
        inserted.append((cursor.lastrowid, url))
    conn.commit()
    conn.close()
    return inserted


def get_queue_items(statuses=None):
    conn = _connect()
    cursor = conn.cursor()
    sql = "SELECT id, url, priority, status, retry_count, added_at FROM queue"
    params = []
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        sql += f" WHERE status IN ({placeholders})"
        params.extend(statuses)
    sql += " ORDER BY added_at ASC, priority DESC"
    cursor.execute(sql, params)
    results = cursor.fetchall()
    conn.close()
    return results


def update_queue_status(queue_id, status):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE queue SET status = ? WHERE id = ?",
        (status, queue_id),
    )
    conn.commit()
    conn.close()


def increment_queue_retry(queue_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE queue SET retry_count = retry_count + 1 WHERE id = ?",
        (queue_id,),
    )
    conn.commit()
    conn.close()


def remove_queue_item(queue_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM queue WHERE id = ?", (queue_id,))
    conn.commit()
    conn.close()


def clear_queue():
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM queue")
    conn.commit()
    conn.close()


def search_history(query=None, status=None, date_from=None, date_to=None, limit=50):
    conn = _connect()
    cursor = conn.cursor()

    sql = (
        "SELECT h.id, v.url, v.title, h.status, h.output_file, h.audio_path, h.video_path, h.created_at, h.error_message "
        "FROM history h LEFT JOIN videos v ON h.video_id = v.id WHERE 1=1"
    )
    params = []

    if query:
        sql += " AND (v.title LIKE ? OR v.url LIKE ?)"
        params.extend([f"%{query}%", f"%{query}%"])

    if status:
        sql += " AND h.status = ?"
        params.append(status)

    if date_from:
        sql += " AND h.created_at >= ?"
        params.append(date_from)

    if date_to:
        sql += " AND h.created_at <= ?"
        params.append(date_to)

    sql += " ORDER BY h.created_at DESC LIMIT ?"
    params.append(limit)

    cursor.execute(sql, params)
    results = cursor.fetchall()
    conn.close()
    return [
        (
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            from_storage_path(row[5]) if row[5] else None,
            from_storage_path(row[6]) if row[6] else None,
            row[7],
            row[8],
        )
        for row in results
    ]


def create_chat_session(transcription_id, title):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO chat_sessions (transcription_id, title) VALUES (?, ?)",
        (transcription_id, title),
    )
    session_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return session_id


def get_chat_sessions(transcription_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, title, created_at FROM chat_sessions WHERE transcription_id = ? ORDER BY created_at DESC",
        (transcription_id,),
    )
    results = cursor.fetchall()
    conn.close()
    return results


def delete_chat_session(session_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
    conn.commit()
    conn.close()


def add_chat_message(session_id, role, content):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO chat_messages (session_id, role, content) VALUES (?, ?, ?)",
        (session_id, role, content),
    )
    conn.commit()
    conn.close()


def get_chat_history(session_id):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT role, content, created_at FROM chat_messages WHERE session_id = ? ORDER BY created_at ASC",
        (session_id,),
    )
    results = cursor.fetchall()
    conn.close()
    return results


# =============================================================================
# TRANSCRIPTION USED FLAG
# =============================================================================

def toggle_transcription_used(transcription_id, is_used=None):
    """
    Toggle or set the is_used flag for a transcription.
    
    Args:
        transcription_id: ID of the transcription
        is_used: If None, toggle. If True/False, set explicitly.
    
    Returns:
        New is_used value (0 or 1)
    """
    conn = _connect()
    cursor = conn.cursor()
    
    if is_used is None:
        # Toggle: get current value and flip
        cursor.execute(
            "SELECT is_used FROM transcriptions WHERE id = ?",
            (transcription_id,)
        )
        row = cursor.fetchone()
        current = row[0] if row and row[0] else 0
        new_value = 0 if current else 1
    else:
        new_value = 1 if is_used else 0
    
    cursor.execute(
        "UPDATE transcriptions SET is_used = ? WHERE id = ?",
        (new_value, transcription_id)
    )
    conn.commit()
    conn.close()
    return new_value


def get_transcription_used_status(transcription_id):
    """Get the is_used status of a transcription."""
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT is_used FROM transcriptions WHERE id = ?",
        (transcription_id,)
    )
    row = cursor.fetchone()
    conn.close()
    return bool(row[0]) if row and row[0] else False


def get_used_transcriptions_count():
    """Get count of effective transcriptions marked as used."""
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM transcriptions WHERE is_used = 1 AND COALESCE(is_effective, 1) = 1"
    )
    count = cursor.fetchone()[0]
    conn.close()
    return count


def mark_all_transcriptions_unused():
    """Reset all transcriptions to unused."""
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute("UPDATE transcriptions SET is_used = 0")
    affected = cursor.rowcount
    conn.commit()
    conn.close()
    return affected


# --- Application jobs (app layer / API / CLI) ---

def extend_job_log(tail, position, text):
    """Count Unicode characters including newlines. Retain only complete lines."""
    tail = tail or ""
    end = (position if position is not None else len(tail)) + len(text)
    combined = tail + text
    overflow = len(combined) - LOG_TAIL_MAX_CHARS
    if overflow > 0:
        # A line larger than the window is lost, never delivered as a fragment.
        boundary = combined.find("\n", overflow - 1)
        combined = combined[boundary + 1:] if boundary >= 0 else ""
    return combined, end


def _append_stored_log(cursor, job_id, text):
    """Called inside a write transaction, including during orphan recovery."""
    row = cursor.execute(
        "SELECT log_tail, log_position FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row:
        tail, end = extend_job_log(*row, text)
        cursor.execute(
            "UPDATE jobs SET log_tail = ?, log_position = ? WHERE id = ?",
            (tail, end, job_id),
        )


def append_stored_job_log(job_id, text):
    conn = _connect()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _append_stored_log(conn.cursor(), job_id, text)
    finally:
        conn.close()


_JOB_SELECT_COLS = """
    id, status, input_type, input_value, expanded_count,
    progress_json, log_tail, error_message,
    result_transcription_id, result_video_id,
    created_at, started_at, finished_at, result_json,
    worker_id, heartbeat_at, options_json, log_position,
    kind, contract_version, executor_pid, executor_started_at, cancel_requested_at,
    batch_id, position, attempt, outcome, paused_at, legacy_queue_id,
    child_pid, child_started_at
"""


def insert_job(
    job_id,
    input_type,
    input_value,
    status="queued",
    expanded_count=0,
    progress_json=None,
    log_tail=None,
    options_json=None,
    kind="transcribe",
    contract_version=2,
    batch_id=None,
    position=None,
    attempt=1,
    outcome=None,
    paused_at=None,
    legacy_queue_id=None,
):
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            pos = position
            if pos is None:
                row = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
                pos = int(row[0] or 0) + 1
            cursor.execute(
                """
                INSERT INTO jobs (
                    id, status, input_type, input_value, expanded_count,
                    progress_json, log_tail, created_at, options_json,
                    kind, contract_version, batch_id, position, attempt,
                    outcome, paused_at, legacy_queue_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    status,
                    input_type,
                    input_value,
                    expanded_count,
                    progress_json,
                    log_tail,
                    datetime.now(),
                    options_json,
                    str(kind or "transcribe"),
                    int(contract_version),
                    batch_id,
                    int(pos),
                    max(1, int(attempt or 1)),
                    outcome,
                    paused_at,
                    legacy_queue_id,
                ),
            )
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return job_id


def get_job_row(job_id):
    conn = _connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT {_JOB_SELECT_COLS} FROM jobs WHERE id = ?",
            (job_id,),
        )
        return cursor.fetchone()
    finally:
        conn.close()


def list_job_rows(status=None, limit=50):
    conn = _connect()
    try:
        cursor = conn.cursor()
        if status:
            cursor.execute(
                f"SELECT {_JOB_SELECT_COLS} FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, limit),
            )
        else:
            cursor.execute(
                f"SELECT {_JOB_SELECT_COLS} FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return cursor.fetchall()
    finally:
        conn.close()


def update_job_fields(job_id, **fields):
    if not fields:
        return
    allowed = {
        "status",
        "expanded_count",
        "progress_json",
        "log_tail",
        "log_position",
        "error_message",
        "result_transcription_id",
        "result_video_id",
        "result_json",
        "worker_id",
        "heartbeat_at",
        "started_at",
        "finished_at",
        "options_json",
        "kind",
        "contract_version",
        "executor_pid",
        "executor_started_at",
        "cancel_requested_at",
        "batch_id",
        "position",
        "attempt",
        "outcome",
        "paused_at",
        "legacy_queue_id",
        "child_pid",
        "child_started_at",
    }
    cols = []
    vals = []
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"Invalid job field: {key}")
        cols.append(f"{key} = ?")
        vals.append(value)
    vals.append(job_id)
    conn = _connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"UPDATE jobs SET {', '.join(cols)} WHERE id = ?",
            vals,
        )
        conn.commit()
    finally:
        conn.close()


def cancel_job_atomic(
    job_id,
    *,
    finished_at=None,
    queued_error_message="Cancelled while queued",
    busy_timeout_ms=None,
):
    """Atomically cancel a queued job or record cancel_requested_at on a running job.

    - queued -> immediately transitions to 'cancelled' with finished_at and cancel_requested_at.
    - running -> keeps status='running' and heartbeat untouched, sets cancel_requested_at
      only if not already set (COALESCE preserves the first request timestamp).
    Returns 'queued' or 'running' if accepted, or None if not found / already terminal.
    """
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        now = finished_at or datetime.now()
        cursor.execute(
            """
            UPDATE jobs
            SET status = 'cancelled',
                finished_at = ?,
                error_message = ?,
                paused_at = NULL,
                cancel_requested_at = COALESCE(cancel_requested_at, ?)
            WHERE id = ? AND status IN ('draft', 'queued')
            """,
            (now, queued_error_message, now, job_id),
        )
        if cursor.rowcount == 1:
            conn.commit()
            return "queued"

        cursor.execute(
            """
            UPDATE jobs
            SET cancel_requested_at = COALESCE(cancel_requested_at, ?)
            WHERE id = ? AND status = 'running'
            """,
            (now, job_id),
        )
        if cursor.rowcount == 1:
            conn.commit()
            return "running"

        conn.commit()
        return None
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def update_job_result_json_owned(
    job_id,
    result_payload,
    *,
    executor_pid,
    executor_started_at,
) -> bool:
    """Persist JSON metadata in jobs.result_json ONLY if this process still owns the running job.

    Raises JobOwnershipLostError when ownership was lost or job is no longer running.
    """
    payload_str = (
        result_payload
        if isinstance(result_payload, str)
        else json.dumps(result_payload, ensure_ascii=False, default=str)
    )
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE jobs
            SET result_json = ?
            WHERE id = ?
              AND status = 'running'
              AND executor_pid = ?
              AND executor_started_at = ?
            """,
            (payload_str, job_id, int(executor_pid), str(executor_started_at)),
        )
        updated = cursor.rowcount
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if updated != 1:
        raise JobOwnershipLostError(
            f"Posse do trabalho {job_id} perdida ao gravar estado intermediário."
        )
    return True


def finalize_job(
    job_id,
    *,
    target_status,
    finished_at=None,
    error_message=None,
    cancel_error_message="Cancelled",
    expanded_count=None,
    progress_json=None,
    log_tail=None,
    log_position=None,
    result_json=None,
    result_transcription_id=None,
    result_video_id=None,
    outcome=None,
    final_log_line=None,
    cancel_log_line="Job cancelled",
    busy_timeout_ms=None,
    executor_pid=None,
    executor_started_at=None,
):
    """Atomically decide and persist the terminal state of a job in one transaction.

    - Enforces ownership when `(executor_pid, executor_started_at)` is provided (or when
      `executor_pid` is recorded on the row and does not match the caller's identity):
      if another executor owns the row, modifies nothing and returns None (D4).
    - If status is already 'cancelled' OR cancel_requested_at is set, persists 'cancelled'
      (never overwrites with 'done' or 'failed') and appends cancel_log_line.
    - Clears child_pid and child_started_at alongside executor fields.
    - If the row is not in ('running', 'cancelled'), modifies nothing and returns None.
    """
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT status, error_message, log_tail, log_position, cancel_requested_at,
                   executor_pid, executor_started_at
            FROM jobs WHERE id = ?
            """,
            (job_id,),
        )
        row = cursor.fetchone()
        if not row or row[0] not in ("running", "cancelled"):
            conn.commit()
            return None

        cur_status, cur_err, cur_tail, cur_pos, cur_cancel_req, row_exec_pid, row_exec_started = (
            row[0],
            row[1],
            row[2] or "",
            row[3],
            row[4],
            row[5],
            row[6],
        )

        # D4 ownership check: if caller supplies identity, or if row has a different live/recorded executor
        check_owner = (executor_pid is not None and executor_started_at is not None)
        if not check_owner and row_exec_pid is not None and row_exec_started:
            my_pid, my_started = get_process_identity()
            if int(row_exec_pid) != int(my_pid) or str(row_exec_started) != str(my_started):
                conn.commit()
                return None
        if check_owner:
            if (
                row_exec_pid is None
                or int(row_exec_pid) != int(executor_pid)
                or str(row_exec_started or "") != str(executor_started_at)
            ):
                conn.commit()
                return None

        was_cancelled = (cur_status == "cancelled") or (cur_cancel_req is not None)
        effective_status = "cancelled" if was_cancelled else target_status
        base_tail = cur_tail if log_tail is None else log_tail
        base_pos = (
            cur_pos if (log_position is None and cur_pos is not None) else (
                len(base_tail) if log_position is None else log_position
            )
        )

        chosen_line = cancel_log_line if effective_status == "cancelled" else final_log_line
        if chosen_line:
            line_text = str(chosen_line).rstrip() + "\n"
            if not base_tail.endswith(line_text):
                base_tail, base_pos = extend_job_log(base_tail, base_pos, line_text)

        now = finished_at or datetime.now()
        cols = [
            "status = CASE WHEN status = 'cancelled' OR cancel_requested_at IS NOT NULL THEN 'cancelled' ELSE ? END",
            "error_message = CASE WHEN status = 'cancelled' OR cancel_requested_at IS NOT NULL THEN COALESCE(error_message, ?) ELSE ? END",
            "finished_at = ?",
            "worker_id = NULL",
            "heartbeat_at = NULL",
            "executor_pid = NULL",
            "executor_started_at = NULL",
            "child_pid = NULL",
            "child_started_at = NULL",
            "log_tail = ?",
            "log_position = ?",
        ]
        vals = [
            target_status,
            cancel_error_message,
            error_message if error_message is not None else cur_err,
            now,
            base_tail,
            base_pos,
        ]
        if expanded_count is not None:
            cols.append("expanded_count = ?")
            vals.append(expanded_count)
        if progress_json is not None:
            cols.append("progress_json = ?")
            vals.append(progress_json)
        if result_json is not None:
            cols.append("result_json = ?")
            vals.append(result_json)
        if result_transcription_id is not None:
            cols.append("result_transcription_id = ?")
            vals.append(result_transcription_id)
        if result_video_id is not None:
            cols.append("result_video_id = ?")
            vals.append(result_video_id)
        if outcome is not None and effective_status != "cancelled":
            cols.append("outcome = ?")
            vals.append(str(outcome))

        where_extra = ""
        vals.append(job_id)
        if check_owner:
            where_extra = " AND executor_pid = ? AND executor_started_at = ?"
            vals.extend([int(executor_pid), str(executor_started_at)])

        cursor.execute(
            f"UPDATE jobs SET {', '.join(cols)} WHERE id = ? AND status IN ('running', 'cancelled'){where_extra}",
            vals,
        )
        if cursor.rowcount != 1:
            conn.commit()
            return None
        conn.commit()
        return effective_status
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def get_next_queued_job_id():
    """Peek next runnable queued id (non-claiming). Respects position, pause, and batch state."""
    conn = _connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT j.id
            FROM jobs j
            LEFT JOIN batches b ON b.id = j.batch_id
            WHERE j.status = 'queued'
              AND j.cancel_requested_at IS NULL
              AND j.paused_at IS NULL
              AND (j.batch_id IS NULL OR b.state = 'active')
            ORDER BY CASE WHEN j.position IS NULL THEN 1 ELSE 0 END ASC,
                     j.position ASC,
                     j.created_at ASC,
                     j.rowid ASC
            LIMIT 1
            """
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _normalize_supported_executors(supported_executors):
    if supported_executors is None:
        return [("transcribe", 1), ("transcribe", 2)]
    pairs = []
    for item in supported_executors:
        kind, ver = item
        pairs.append((str(kind), int(ver)))
    return pairs


def claim_next_queued_job(
    worker_id=None,
    *,
    supported_executors=None,
    executor_pid=None,
    executor_started_at=None,
):
    """Atomically claim the oldest compatible queued job in a single BEGIN IMMEDIATE transaction.

    Enforces:
      - No active maintenance marker (stale markers from dead processes are cleared).
      - At most one running job across the entire database.
      - Only (kind, contract_version) pairs present in supported_executors.
      - Skips jobs with cancel_requested_at IS NOT NULL.
      - Records executor_pid and executor_started_at alongside worker_id and heartbeat_at.
    """
    pairs = _normalize_supported_executors(supported_executors)
    if not pairs:
        return None
    if executor_pid is None or not executor_started_at:
        executor_pid, executor_started_at = get_process_identity()

    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()

        if _clear_stale_maintenance_on_cursor(cursor):
            conn.commit()
            return None

        if cursor.execute("SELECT 1 FROM jobs WHERE status = 'running' LIMIT 1").fetchone():
            conn.commit()
            return None

        conds = " OR ".join("(j.kind = ? AND j.contract_version = ?)" for _ in pairs)
        params = []
        for k, v in pairs:
            params.extend([k, v])

        cursor.execute(
            f"""
            SELECT j.id
            FROM jobs j
            LEFT JOIN batches b ON b.id = j.batch_id
            WHERE j.status = 'queued'
              AND j.cancel_requested_at IS NULL
              AND j.paused_at IS NULL
              AND (j.batch_id IS NULL OR b.state = 'active')
              AND ({conds})
            ORDER BY CASE WHEN j.position IS NULL THEN 1 ELSE 0 END ASC,
                     j.position ASC,
                     j.created_at ASC,
                     j.rowid ASC
            LIMIT 1
            """,
            params,
        )
        row = cursor.fetchone()
        if not row:
            conn.commit()
            return None
        job_id = row[0]
        owner = str(worker_id or "legacy-worker")
        now = datetime.now()
        cursor.execute(
            """
            UPDATE jobs
            SET status = 'running',
                started_at = ?,
                worker_id = ?,
                heartbeat_at = ?,
                executor_pid = ?,
                executor_started_at = ?
            WHERE id = ?
              AND status = 'queued'
              AND cancel_requested_at IS NULL
              AND paused_at IS NULL
            """,
            (now, owner, now, int(executor_pid), str(executor_started_at), job_id),
        )
        if cursor.rowcount != 1:
            conn.commit()
            return None
        conn.commit()
        return job_id
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def claim_specific_queued_job(
    job_id,
    *,
    worker_id=None,
    supported_executors=None,
    executor_pid=None,
    executor_started_at=None,
) -> bool:
    """Atomically claim one specific queued job respecting single-running and maintenance rules."""
    if executor_pid is None or not executor_started_at:
        executor_pid, executor_started_at = get_process_identity()
    pairs = _normalize_supported_executors(supported_executors) if supported_executors is not None else None

    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()

        if _clear_stale_maintenance_on_cursor(cursor):
            conn.commit()
            return False

        if cursor.execute("SELECT 1 FROM jobs WHERE status = 'running' LIMIT 1").fetchone():
            conn.commit()
            return False

        row = cursor.execute(
            """
            SELECT j.status, j.kind, j.contract_version, j.cancel_requested_at,
                   j.paused_at, b.state
            FROM jobs j
            LEFT JOIN batches b ON b.id = j.batch_id
            WHERE j.id = ?
            """,
            (job_id,),
        ).fetchone()
        if (
            not row
            or row[0] != "queued"
            or row[3] is not None
            or row[4] is not None
            or (row[5] is not None and row[5] != "active")
        ):
            conn.commit()
            return False
        if pairs is not None and (str(row[1]), int(row[2])) not in pairs:
            conn.commit()
            return False

        owner = str(worker_id or "legacy-worker")
        now = datetime.now()
        cursor.execute(
            """
            UPDATE jobs
            SET status = 'running',
                started_at = ?,
                worker_id = ?,
                heartbeat_at = ?,
                executor_pid = ?,
                executor_started_at = ?
            WHERE id = ?
              AND status = 'queued'
              AND cancel_requested_at IS NULL
              AND paused_at IS NULL
            """,
            (now, owner, now, int(executor_pid), str(executor_started_at), job_id),
        )
        ok = cursor.rowcount == 1
        conn.commit()
        return ok
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


_UNSET = object()


def touch_job_heartbeat(
    job_id,
    worker_id,
    *,
    progress_json=_UNSET,
    log_tail=_UNSET,
    log_position=None,
    executor_pid=None,
    executor_started_at=None,
):
    """Renew one running job lease only when owned by this worker/executor.

    Optionally persists a snapshot of progress_json and/or log_tail in the same
    UPDATE (no extra commit). The WHERE guard ensures a late heartbeat or lost
    executor never overwrites another owner or a terminal row.
    """
    cols = ["heartbeat_at = ?"]
    vals = [datetime.now()]
    if progress_json is not _UNSET:
        cols.append("progress_json = ?")
        vals.append(progress_json)
    if log_tail is not _UNSET:
        cols.extend(["log_tail = ?", "log_position = ?"])
        vals.extend([log_tail, log_position])
    where_extra = ""
    vals.extend([job_id, str(worker_id)])
    if executor_pid is not None and executor_started_at is not None:
        where_extra = " AND executor_pid = ? AND executor_started_at = ?"
        vals.extend([int(executor_pid), str(executor_started_at)])

    conn = _connect()
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE jobs
            SET {', '.join(cols)}
            WHERE id = ? AND status = 'running' AND worker_id = ?{where_extra}
            """,
            vals,
        )
        updated = cursor.rowcount == 1
        conn.commit()
        return updated
    finally:
        conn.close()


def set_job_child_process(
    job_id,
    child_pid,
    child_started_at,
    *,
    executor_pid=None,
    executor_started_at=None,
) -> bool:
    """Persist active child process group identity for a running job (conditional on executor)."""
    conn = _connect()
    try:
        where_extra = ""
        vals = [int(child_pid), str(child_started_at), str(job_id)]
        if executor_pid is not None and executor_started_at is not None:
            where_extra = " AND executor_pid = ? AND executor_started_at = ?"
            vals.extend([int(executor_pid), str(executor_started_at)])
        cur = conn.execute(
            f"""
            UPDATE jobs
            SET child_pid = ?, child_started_at = ?
            WHERE id = ? AND status = 'running'{where_extra}
            """,
            vals,
        )
        ok = cur.rowcount == 1
        conn.commit()
        return ok
    finally:
        conn.close()


def clear_job_child_process(
    job_id,
    *,
    child_pid=None,
    executor_pid=None,
    executor_started_at=None,
) -> bool:
    """Clear child_pid/child_started_at when the child group finishes."""
    conn = _connect()
    try:
        where_parts = ["id = ?"]
        vals = [str(job_id)]
        if child_pid is not None:
            where_parts.append("child_pid = ?")
            vals.append(int(child_pid))
        if executor_pid is not None and executor_started_at is not None:
            where_parts.append("executor_pid = ?")
            where_parts.append("executor_started_at = ?")
            vals.extend([int(executor_pid), str(executor_started_at)])
        cur = conn.execute(
            f"""
            UPDATE jobs
            SET child_pid = NULL, child_started_at = NULL
            WHERE {' AND '.join(where_parts)}
            """,
            vals,
        )
        ok = cur.rowcount == 1
        conn.commit()
        return ok
    finally:
        conn.close()


def get_job_cancel_requested(job_id, *, timeout_seconds: float = 1.0) -> bool:
    """Lightweight read used by the executor's cancel watcher thread."""
    conn = _connect_with_timeout(timeout_seconds)
    try:
        row = conn.execute(
            "SELECT status, cancel_requested_at FROM jobs WHERE id = ?",
            (str(job_id),),
        ).fetchone()
        if not row:
            return False
        return (row[0] == "cancelled") or (row[1] is not None)
    finally:
        conn.close()


def is_job_still_owned(job_id, executor_pid, executor_started_at, *, timeout_seconds: float = 1.0) -> bool:
    """True iff `job_id` is still running and owned by (executor_pid, executor_started_at)."""
    conn = _connect_with_timeout(timeout_seconds)
    try:
        row = conn.execute(
            """
            SELECT 1 FROM jobs
            WHERE id = ?
              AND status = 'running'
              AND executor_pid = ?
              AND executor_started_at = ?
            """,
            (str(job_id), int(executor_pid), str(executor_started_at)),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def list_stalled_running_jobs(stale_after_seconds=120):
    """Return running jobs whose executor is still ALIVE but heartbeat is expired.

    Each item is a dict: {id, executor_pid, executor_started_at, child_pid, child_started_at,
    stalled_minutes, message}.
    """
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT id, heartbeat_at, executor_pid, executor_started_at, child_pid, child_started_at
            FROM jobs
            WHERE status = 'running'
            """
        ).fetchall()
    finally:
        conn.close()

    now = datetime.now()
    cutoff = now - timedelta(seconds=max(0, int(stale_after_seconds)))
    stalled = []
    for jid, hb_raw, exec_pid, exec_started, child_pid, child_started in rows:
        hb_dt = _parse_timestamp(hb_raw)
        if hb_dt is None or hb_dt >= cutoff:
            continue
        if exec_pid is not None and exec_started and is_executor_alive(exec_pid, exec_started):
            mins = max(1, int((now - hb_dt).total_seconds() // 60))
            stalled.append(
                {
                    "id": jid,
                    "executor_pid": exec_pid,
                    "executor_started_at": exec_started,
                    "child_pid": child_pid,
                    "child_started_at": child_started,
                    "stalled_minutes": mins,
                    "message": f"sem resposta há {mins} min",
                }
            )
    return stalled


def force_terminate_stalled_job(job_id, *, timeout: float = 10.0) -> bool:
    """Explicit user action to terminate a stalled running job's child group & executor
    (only if verified by PID + start token) and mark it failed/cancelled.

    - Child subprocesses are terminated by process group (child_pid + child_started_at).
    - The stalled executor is terminated ONLY by its own PID (never killpg on executor_pid),
      preserving any unrelated processes sharing the executor's process group.
    - If termination cannot be confirmed within `timeout`, no final state is written.
    """
    import time
    from utils.runtime_stats import (
        terminate_process_group_verified,
        terminate_process_pid_verified,
    )

    deadline = time.monotonic() + max(0.5, float(timeout))

    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT status, heartbeat_at, executor_pid, executor_started_at,
                   child_pid, child_started_at, cancel_requested_at
            FROM jobs WHERE id = ?
            """,
            (str(job_id),),
        ).fetchone()
    finally:
        conn.close()

    if not row or row[0] != "running":
        return False
    _st, hb_at, exec_pid, exec_started, child_pid, child_started, cancel_req = row

    # 1. Terminate child group first (outside transaction)
    if child_pid is not None and child_started:
        if not terminate_process_group_verified(
            int(child_pid), str(child_started), deadline=deadline
        ):
            return False

    # 2. Terminate stalled executor by its SINGLE PID ONLY (never killpg on executor_pid!)
    my_pid, my_started = get_process_identity()
    if exec_pid is not None and exec_started and (
        int(exec_pid) != int(my_pid) or str(exec_started) != str(my_started)
    ):
        if not terminate_process_pid_verified(
            int(exec_pid), str(exec_started), deadline=deadline
        ):
            return False

    target_status = "cancelled" if cancel_req is not None else "failed"
    msg = "Encerrado manualmente após falta de resposta"
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE jobs
            SET status = ?,
                finished_at = ?,
                error_message = ?,
                worker_id = NULL,
                heartbeat_at = NULL,
                executor_pid = NULL,
                executor_started_at = NULL,
                child_pid = NULL,
                child_started_at = NULL
            WHERE id = ?
              AND status = 'running'
              AND ((executor_pid IS NULL AND ? IS NULL) OR executor_pid = ?)
              AND ((executor_started_at IS NULL AND ? IS NULL) OR executor_started_at = ?)
            """,
            (target_status, datetime.now(), msg, str(job_id), exec_pid, exec_pid, exec_started, exec_started),
        )
        ok = cur.rowcount == 1
        if ok:
            _append_stored_log(cur, str(job_id), f"\n[recovery] {msg}\n")
        conn.commit()
        return ok
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def fail_orphan_running_jobs(
    error_message=None,
    stale_after_seconds=120,
    *,
    active_local_job_ids=None,
    current_worker_id=None,
    child_terminate_timeout: float = 10.0,
):
    """Recover running jobs whose executor is confirmed dead (with expired heartbeat)
    OR whose execution was lost inside THIS process (executor is this process, thread gone).

    Contract section 3 ("Recuperação") & D3:
      - NEVER holds BEGIN IMMEDIATE while waiting for child process groups to exit.
      - With dead executor and active child_pid/child_started_at: terminates the child
        group FIRST outside any transaction; if termination cannot be confirmed, does
        NOT release the turn.
      - With alive executor in another process: NEVER releases (even past lease expiry).
      - Updates conditionally in a short BEGIN IMMEDIATE transaction checking observed
        executor & heartbeat.
    """
    from utils.runtime_stats import terminate_process_group_verified

    msg = error_message or (
        "Job interrupted: worker process restarted while status was running"
    )
    local_lost_msg = "Job interrupted: worker thread stopped unexpectedly in this process"
    cancel_msg = "Cancelled: executor process terminated after cancel request"

    # Phase 1: Observe running rows outside any write transaction
    conn = _connect()
    try:
        if isinstance(conn, _ReadOnlyGuardConnection):
            raise SchemaReadOnlyError(
                f"Banco de dados exige versão mínima de escrita {getattr(conn, '_min_writer_schema', SCHEMA_VERSION + 1)}, "
                f"mas este aplicativo suporta até a versão {SCHEMA_VERSION}. "
                "Modo somente leitura ativo."
            )
        rows = conn.execute(
            """
            SELECT id, CAST(heartbeat_at AS TEXT), executor_pid, executor_started_at,
                   cancel_requested_at, child_pid, child_started_at, worker_id,
                   COALESCE(kind, 'transcribe'), input_value, result_json, options_json
            FROM jobs
            WHERE status = 'running'
            """
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        return []

    cutoff = datetime.now() - timedelta(seconds=max(0, int(stale_after_seconds)))
    my_pid, my_started = get_process_identity()
    local_active_set = set(active_local_job_ids) if active_local_job_ids is not None else None

    to_recover = []
    for (
        job_id,
        hb_at,
        exec_pid,
        exec_started,
        cancel_req,
        child_pid,
        child_started,
        row_worker_id,
        row_kind,
        row_input_value,
        row_result_json,
        row_options_json,
    ) in rows:
        hb_dt = _parse_timestamp(hb_at)
        is_local_lost = (
            local_active_set is not None
            and exec_pid is not None
            and exec_started
            and int(exec_pid) == int(my_pid)
            and str(exec_started) == str(my_started)
            and (current_worker_id is None or str(row_worker_id or "") == str(current_worker_id))
            and str(job_id) not in local_active_set
        )
        if not is_local_lost:
            # Must have expired/missing heartbeat
            if hb_dt is not None and hb_dt >= cutoff:
                continue
            # If executor identity is present and still alive -> NEVER release turn
            if exec_pid is not None and exec_started:
                if is_executor_alive(exec_pid, exec_started):
                    continue

        # Phase 2: Terminate remaining child process group OUTSIDE any DB transaction (D3)
        if child_pid is not None and child_started:
            group_gone = terminate_process_group_verified(
                int(child_pid),
                str(child_started),
                timeout=child_terminate_timeout,
            )
            if not group_gone:
                # Could not verify or confirm end of child group -> do NOT release the turn!
                # Record reason in the job log (deduplicated against tail).
                unverified_msg = (
                    f"[recovery] Recuperação adiada: não foi possível confirmar o encerramento "
                    f"do subprocesso (pid={child_pid}); a vez não foi liberada."
                )
                try:
                    log_conn = _connect()
                    try:
                        log_conn.execute("BEGIN IMMEDIATE")
                        lcur = log_conn.cursor()
                        row_tail = lcur.execute(
                            "SELECT log_tail FROM jobs WHERE id = ? AND status = 'running'",
                            (job_id,),
                        ).fetchone()
                        if row_tail is not None and unverified_msg not in (row_tail[0] or ""):
                            _append_stored_log(lcur, job_id, f"\n{unverified_msg}\n")
                        log_conn.commit()
                    except Exception:
                        try:
                            log_conn.rollback()
                        except Exception:
                            pass
                    finally:
                        log_conn.close()
                except Exception:
                    pass
                continue

        # Phase 2b: For convert jobs, apply Section 9 cleanup & recovery OUTSIDE DB transaction
        convert_recovery = None
        if row_kind == "convert" and row_result_json:
            try:
                parsed_res = json.loads(row_result_json)
                if isinstance(parsed_res, list) and parsed_res and isinstance(parsed_res[0], dict):
                    parsed_res = parsed_res[0]
                if isinstance(parsed_res, dict) and isinstance(parsed_res.get("conversion_state"), dict):
                    from core.media_converter import recover_conversion_artifacts

                    convert_recovery = recover_conversion_artifacts(parsed_res["conversion_state"])
            except Exception:
                convert_recovery = None

        to_recover.append(
            (
                job_id,
                hb_at,
                exec_pid,
                exec_started,
                cancel_req,
                is_local_lost,
                row_kind,
                row_input_value,
                row_result_json,
                row_options_json,
                convert_recovery,
            )
        )

    if not to_recover:
        return []

    # Phase 3: Persist recovery in a short BEGIN IMMEDIATE transaction conditionally on observed state
    recovered = []
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        now = datetime.now()
        for (
            job_id,
            hb_at,
            exec_pid,
            exec_started,
            cancel_req,
            is_local_lost,
            row_kind,
            row_input_value,
            row_result_json,
            row_options_json,
            convert_recovery,
        ) in to_recover:
            outcome_val = None
            new_result_json = row_result_json
            if convert_recovery and convert_recovery.get("published_verified"):
                target_status = "done"
                target_msg = None
                outcome_val = "converted"
                try:
                    base_res = json.loads(row_result_json) if row_result_json else {}
                    if isinstance(base_res, list) and base_res and isinstance(base_res[0], dict):
                        base_res = dict(base_res[0])
                    elif not isinstance(base_res, dict):
                        base_res = {}
                except Exception:
                    base_res = {}
                base_res["output_file"] = convert_recovery.get("published_path")
                base_res["recovered_after_crash"] = True
                if convert_recovery.get("warnings"):
                    base_res["recovery_warnings"] = list(convert_recovery["warnings"])
                new_result_json = json.dumps([base_res], ensure_ascii=False, default=str)
            else:
                target_status = "cancelled" if cancel_req is not None else "failed"
                if target_status == "cancelled":
                    target_msg = cancel_msg
                elif is_local_lost:
                    target_msg = local_lost_msg
                else:
                    target_msg = msg
                if convert_recovery and convert_recovery.get("warnings"):
                    try:
                        base_res = json.loads(row_result_json) if row_result_json else {}
                        if not isinstance(base_res, dict):
                            base_res = {}
                    except Exception:
                        base_res = {}
                    base_res["recovery_warnings"] = list(convert_recovery["warnings"])
                    new_result_json = json.dumps(base_res, ensure_ascii=False, default=str)

            cursor.execute(
                """
                UPDATE jobs
                SET status = ?,
                    finished_at = ?,
                    error_message = ?,
                    outcome = COALESCE(?, outcome),
                    result_json = ?,
                    worker_id = NULL,
                    heartbeat_at = NULL,
                    executor_pid = NULL,
                    executor_started_at = NULL,
                    child_pid = NULL,
                    child_started_at = NULL
                WHERE id = ?
                  AND status = 'running'
                  AND ((executor_pid IS NULL AND ? IS NULL) OR executor_pid = ?)
                  AND ((executor_started_at IS NULL AND ? IS NULL) OR executor_started_at = ?)
                  AND ((heartbeat_at IS NULL AND ? IS NULL) OR CAST(heartbeat_at AS TEXT) = ?)
                """,
                (
                    target_status,
                    now,
                    target_msg,
                    outcome_val,
                    new_result_json,
                    job_id,
                    exec_pid,
                    exec_pid,
                    exec_started,
                    exec_started,
                    hb_at,
                    hb_at,
                ),
            )
            if cursor.rowcount == 1:
                if convert_recovery and convert_recovery.get("warnings"):
                    for w in convert_recovery["warnings"]:
                        _append_stored_log(cursor, job_id, f"\n[recovery] {w}")
                if row_kind == "convert":
                    # Ensure a conversion history row exists for the recovered job (idempotent by job_id)
                    existing_h = cursor.execute(
                        "SELECT 1 FROM history WHERE job_id = ? AND operation = 'convert' LIMIT 1",
                        (job_id,),
                    ).fetchone()
                    if existing_h is None:
                        try:
                            opts_d = json.loads(row_options_json) if row_options_json else {}
                        except Exception:
                            opts_d = {}
                        h_status = "sucesso" if target_status == "done" else ("cancelado" if target_status == "cancelled" else "erro_conversao")
                        h_out = convert_recovery.get("published_path") if (convert_recovery and convert_recovery.get("published_verified")) else None
                        h_details = {
                            "profile": opts_d.get("profile") if isinstance(opts_d, dict) else None,
                            "target_container": opts_d.get("target_container") if isinstance(opts_d, dict) else None,
                            "recovered_after_crash": True,
                        }
                        if convert_recovery and convert_recovery.get("warnings"):
                            h_details["recovery_warnings"] = list(convert_recovery["warnings"])
                        cursor.execute(
                            """
                            INSERT INTO history (
                                video_id, status, error_message, output_file,
                                operation, job_id, input_path, details_json
                            )
                            VALUES (NULL, ?, ?, ?, 'convert', ?, ?, ?)
                            """,
                            (
                                h_status,
                                target_msg,
                                h_out,
                                job_id,
                                to_storage_path(row_input_value) if row_input_value else None,
                                json.dumps(h_details, ensure_ascii=False, default=str),
                            ),
                        )
                if target_status == "done" and convert_recovery and convert_recovery.get("published_verified"):
                    rec_log_msg = (
                        f"Conversão recuperada como concluída: arquivo publicado verificado "
                        f"({convert_recovery.get('published_path')})"
                    )
                else:
                    rec_log_msg = target_msg or f"Trabalho recuperado ({target_status})"
                _append_stored_log(cursor, job_id, f"\n[recovery] {rec_log_msg}\n")
                recovered.append(job_id)
        conn.commit()
        return recovered
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def count_jobs_by_status(status):
    conn = _connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM jobs WHERE status = ?", (status,))
        return cursor.fetchone()[0]
    finally:
        conn.close()


def count_compatible_active_jobs(supported_executors=None) -> int:
    """Count running jobs + compatible runnable queued jobs (used by has_active_work).

    Excludes draft, paused items (paused_at IS NOT NULL), and items in paused/cancelled batches.
    """
    pairs = _normalize_supported_executors(supported_executors)
    conn = _connect()
    try:
        cursor = conn.cursor()
        running_n = cursor.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'running'"
        ).fetchone()[0]
        if running_n > 0 or not pairs:
            return int(running_n)
        conds = " OR ".join("(j.kind = ? AND j.contract_version = ?)" for _ in pairs)
        params = []
        for k, v in pairs:
            params.extend([k, v])
        queued_n = cursor.execute(
            f"""
            SELECT COUNT(*)
            FROM jobs j
            LEFT JOIN batches b ON b.id = j.batch_id
            WHERE j.status = 'queued'
              AND j.paused_at IS NULL
              AND (j.batch_id IS NULL OR b.state = 'active')
              AND ({conds})
            """,
            params,
        ).fetchone()[0]
        return int(running_n) + int(queued_n)
    finally:
        conn.close()


# --- Queue & Batch atomic operations (schema v4, used by app/queue.py) ---


def create_batch_row(batch_id: str, *, title: str = "", state: str = "active") -> str:
    """Insert a new batch row in the batches table."""
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO batches (id, title, state) VALUES (?, ?, ?)",
            (str(batch_id), str(title or ""), str(state or "active")),
        )
        conn.commit()
    finally:
        conn.close()
    return str(batch_id)


def get_batch_row(batch_id: str):
    conn = _connect()
    try:
        return conn.execute(
            "SELECT id, title, state, created_at FROM batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
    finally:
        conn.close()


def list_batch_rows(state=None, limit=50):
    conn = _connect()
    try:
        if state:
            return conn.execute(
                "SELECT id, title, state, created_at FROM batches WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                (state, int(limit)),
            ).fetchall()
        return conn.execute(
            "SELECT id, title, state, created_at FROM batches ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    finally:
        conn.close()


def list_queue_job_rows(
    *,
    statuses=None,
    batch_id=None,
    limit=100,
    offset=0,
    include_standalone_queued=False,
):
    """List jobs ordered by position ASC, created_at ASC with pagination."""
    conn = _connect()
    try:
        where = []
        params = []
        if statuses:
            ph = ", ".join("?" for _ in statuses)
            where.append(f"status IN ({ph})")
            params.extend(list(statuses))
        if batch_id is not None:
            where.append("batch_id = ?")
            params.append(batch_id)
        elif not include_standalone_queued:
            # Exclude legacy migrated batch containers from queue view
            where.append("input_type != 'batch'")
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = f"""
            SELECT {_JOB_SELECT_COLS}
            FROM jobs
            {where_sql}
            ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                     position ASC,
                     created_at ASC,
                     rowid ASC
            LIMIT ? OFFSET ?
        """
        params.extend([int(limit), max(0, int(offset))])
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def insert_queue_jobs_bulk(items, *, status="draft", batch_id=None, batch_title=None):
    """Insert multiple jobs in a single BEGIN IMMEDIATE transaction with sequential positions.

    Each item in `items` is a dict with keys:
      id (optional), input_type, input_value, options_json, kind (default 'transcribe'),
      contract_version (default 2).
    Returns list of inserted job_ids in order.
    """
    if not items:
        return []
    now = datetime.now()
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            if batch_id is not None:
                cursor.execute(
                    "INSERT OR IGNORE INTO batches (id, title, state, created_at) VALUES (?, ?, 'active', ?)",
                    (batch_id, batch_title, now),
                )
            row = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
            next_pos = int(row[0] or 0) + 1
            created_ids = []
            for item in items:
                jid = item.get("id") or str(uuid.uuid4())
                cursor.execute(
                    """
                    INSERT INTO jobs (
                        id, status, input_type, input_value, expanded_count,
                        created_at, options_json, kind, contract_version,
                        batch_id, position, attempt
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        jid,
                        status,
                        item["input_type"],
                        item["input_value"],
                        now,
                        item.get("options_json"),
                        str(item.get("kind") or "transcribe"),
                        int(item.get("contract_version", 2)),
                        batch_id,
                        next_pos,
                        ),
                )
                created_ids.append(jid)
                next_pos += 1
            cursor.execute("COMMIT")
            return created_ids
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def list_gui_queue_job_rows(*, limit=100000, offset=0):
    """List items shown in the GUI Queue tab and processed by 'Processar Fila' (F-08):
    - All draft, queued, running non-batch jobs (excluding standalone CLI/API queued? No, show active queue items)
    - Failed jobs that belong to the GUI queue (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL),
      excluding standalone CLI/API failures and unrelated historical failures."""
    conn = _connect()
    try:
        sql = f"""
            SELECT {_JOB_SELECT_COLS}
            FROM jobs
            WHERE input_type != 'batch'
              AND (
                  status = 'draft'
                  OR (status IN ('queued', 'running') AND (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL))
                  OR (status = 'failed' AND (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL))
              )
            ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                     position ASC,
                     created_at ASC,
                     rowid ASC
            LIMIT ? OFFSET ?
        """
        return conn.execute(sql, (int(limit), max(0, int(offset)))).fetchall()
    finally:
        conn.close()


def _ensure_history_for_failed_cursor(cursor, in_type, in_val, err_msg, res_vid, started_at, finished_at):
    """Ensure a failed attempt is recorded in `history` without duplicating a row already written by the worker."""
    video_id = res_vid
    if video_id is None and in_val:
        vrow = cursor.execute(
            "SELECT id FROM videos WHERE url = ? ORDER BY id DESC LIMIT 1",
            (in_val,),
        ).fetchone()
        if vrow:
            video_id = vrow[0]
        else:
            site = normalize_source_site(url=in_val) if in_type == "url" else "local"
            cursor.execute(
                "INSERT INTO videos (url, title, source_site) VALUES (?, ?, ?)",
                (in_val, Path(in_val).name if in_type == "local" else in_val, site),
            )
            video_id = cursor.lastrowid
    if video_id is None:
        return

    already_recorded = False
    if started_at is not None:
        s_dt = _parse_timestamp(started_at)
        if s_dt is not None:
            from datetime import timezone
            utc_offset = datetime.now() - datetime.now(timezone.utc).replace(tzinfo=None)
            s_local_str = (s_dt - timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S")
            s_utc_str = (s_dt - utc_offset - timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S")
            existing = cursor.execute(
                """
                SELECT 1 FROM history
                WHERE video_id = ?
                  AND (created_at >= ? OR created_at >= ?)
                LIMIT 1
                """,
                (video_id, s_local_str, s_utc_str),
            ).fetchone()
        else:
            existing = cursor.execute(
                "SELECT 1 FROM history WHERE video_id = ? AND status = 'erro_transcricao' LIMIT 1",
                (video_id,),
            ).fetchone()
        already_recorded = existing is not None
    else:
        existing = cursor.execute(
            """
            SELECT 1 FROM history
            WHERE video_id = ?
              AND status = 'erro_transcricao'
              AND COALESCE(error_message, '') = COALESCE(?, '')
            LIMIT 1
            """,
            (video_id, err_msg),
        ).fetchone()
        already_recorded = existing is not None

    if not already_recorded:
        cursor.execute(
            """
            INSERT INTO history (video_id, status, error_message, created_at)
            VALUES (?, 'erro_transcricao', ?, ?)
            """,
            (video_id, err_msg, finished_at or datetime.now()),
        )


def promote_drafts_to_batch(job_ids=None, *, batch_id=None, title=None, include_failed_queue=False):
    """Transition draft jobs (and optionally failed GUI-queue jobs via in-place reprocess)
    to queued inside a new batch in one atomic transaction.

    Returns (batch_id, promoted_job_ids) in position order.
    """
    now = datetime.now()
    bid = batch_id or str(uuid.uuid4())
    status_cond = (
        "(status = 'draft' OR (status = 'failed' AND (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL)))"
        if include_failed_queue
        else "status = 'draft'"
    )
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            if job_ids is not None:
                if not job_ids:
                    cursor.execute("COMMIT")
                    return None, []
                ph = ", ".join("?" for _ in job_ids)
                rows = cursor.execute(
                    f"""
                    SELECT id, status, input_type, input_value, error_message,
                           result_video_id, started_at, finished_at, attempt
                    FROM jobs
                    WHERE id IN ({ph}) AND {status_cond}
                    ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                             position ASC, created_at ASC, rowid ASC
                    """,
                    list(job_ids),
                ).fetchall()
            else:
                rows = cursor.execute(
                    f"""
                    SELECT id, status, input_type, input_value, error_message,
                           result_video_id, started_at, finished_at, attempt
                    FROM jobs
                    WHERE {status_cond}
                    ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                             position ASC, created_at ASC, rowid ASC
                    """
                ).fetchall()
            if not rows:
                cursor.execute("COMMIT")
                return None, []

            promoted = [r[0] for r in rows]
            cursor.execute(
                "INSERT INTO batches (id, title, state, created_at) VALUES (?, ?, 'active', ?)",
                (bid, title or f"Lote ({len(promoted)} itens)", now),
            )
            for (
                jid,
                st,
                in_type,
                in_val,
                err_msg,
                res_vid,
                started_at,
                finished_at,
                cur_attempt,
            ) in rows:
                if st == "failed":
                    _ensure_history_for_failed_cursor(
                        cursor, in_type, in_val, err_msg, res_vid, started_at, finished_at
                    )
                    next_attempt = int(cur_attempt or 1) + 1
                    cursor.execute(
                        """
                        UPDATE jobs
                        SET status = 'queued',
                            batch_id = ?,
                            attempt = ?,
                            started_at = NULL,
                            finished_at = NULL,
                            error_message = NULL,
                            progress_json = NULL,
                            log_tail = NULL,
                            log_position = NULL,
                            result_json = NULL,
                            result_transcription_id = NULL,
                            result_video_id = NULL,
                            worker_id = NULL,
                            heartbeat_at = NULL,
                            executor_pid = NULL,
                            executor_started_at = NULL,
                            cancel_requested_at = NULL,
                            outcome = NULL,
                            paused_at = NULL
                        WHERE id = ? AND status = 'failed'
                        """,
                        (bid, next_attempt, jid),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE jobs
                        SET status = 'queued',
                            batch_id = ?,
                            paused_at = NULL,
                            cancel_requested_at = NULL,
                            error_message = NULL
                        WHERE id = ? AND status = 'draft'
                        """,
                        (bid, jid),
                    )
            cursor.execute("COMMIT")
            return bid, promoted
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def replace_job_with_expanded_items(job_id: str, expanded_values):
    """Replace one draft/queued playlist job with multiple expanded items in one transaction,
    preserving order (positions) and frozen options_json. Returns list of new job_ids."""
    if not expanded_values:
        return []
    now = datetime.now()
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                """
                SELECT status, options_json, kind, contract_version, batch_id, position
                FROM jobs WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
            if not row or row[0] not in ("draft", "queued"):
                raise JobNotEditableError(f"Trabalho {job_id} não pode ser expandido no estado atual.")
            status, opts_json, kind, cv, batch_id, base_pos = row
            if base_pos is None:
                m = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
                base_pos = int(m[0] or 0) + 1

            extra = len(expanded_values) - 1
            if extra > 0:
                cursor.execute(
                    "UPDATE jobs SET position = position + ? WHERE position > ?",
                    (extra, base_pos),
                )

            cursor.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

            new_ids = []
            for idx, val in enumerate(expanded_values):
                new_id = str(uuid.uuid4())
                in_type = _infer_input_type_for_migration(val)
                cursor.execute(
                    """
                    INSERT INTO jobs (
                        id, status, input_type, input_value, expanded_count,
                        created_at, options_json, kind, contract_version,
                        batch_id, position, attempt
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        new_id,
                        status,
                        in_type,
                        str(val),
                        now,
                        opts_json,
                        kind or "transcribe",
                        int(cv or 2),
                        batch_id,
                        base_pos + idx,
                    ),
                )
                new_ids.append(new_id)
            cursor.execute("COMMIT")
            return new_ids
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def reorder_job_atomic(job_id: str, new_position: int) -> None:
    """Move a draft/queued job to new_position inside BEGIN IMMEDIATE, checking status atomically."""
    target_pos = max(1, int(new_position))
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                "SELECT status, position FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"job not found: {job_id}")
            if row[0] not in ("draft", "queued"):
                raise JobNotEditableError(
                    f"Não é possível reordenar trabalho no estado '{row[0]}'."
                )
            cur_pos = row[1]
            if cur_pos is None:
                m = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
                cur_pos = int(m[0] or 0) + 1
            if cur_pos != target_pos:
                if target_pos < cur_pos:
                    cursor.execute(
                        "UPDATE jobs SET position = position + 1 WHERE position >= ? AND position < ?",
                        (target_pos, cur_pos),
                    )
                else:
                    cursor.execute(
                        "UPDATE jobs SET position = position - 1 WHERE position > ? AND position <= ?",
                        (cur_pos, target_pos),
                    )
                cursor.execute(
                    "UPDATE jobs SET position = ? WHERE id = ? AND status IN ('draft', 'queued')",
                    (target_pos, job_id),
                )
                if cursor.rowcount != 1:
                    raise JobNotEditableError(f"Trabalho {job_id} deixou de ser editável.")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def reorder_jobs_list_atomic(ordered_job_ids) -> None:
    """Reassign positions for a list of draft/queued jobs atomically in BEGIN IMMEDIATE."""
    ids = list(ordered_job_ids or [])
    if not ids:
        return
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            ph = ", ".join("?" for _ in ids)
            rows = cursor.execute(
                f"SELECT id, status, position FROM jobs WHERE id IN ({ph})",
                ids,
            ).fetchall()
            by_id = {r[0]: (r[1], r[2]) for r in rows}
            if len(by_id) != len(ids):
                missing = [i for i in ids if i not in by_id]
                raise KeyError(f"job(s) not found: {missing}")
            for jid in ids:
                st, _ = by_id[jid]
                if st not in ("draft", "queued"):
                    raise JobNotEditableError(
                        f"Não é possível reordenar trabalho {jid} no estado '{st}'."
                    )
            existing_positions = sorted(
                int(p) for _, (_, p) in by_id.items() if p is not None
            )
            if len(existing_positions) < len(ids):
                m = cursor.execute("SELECT COALESCE(MAX(position), 0) FROM jobs").fetchone()
                start = int(m[0] or 0) + 1
                while len(existing_positions) < len(ids):
                    existing_positions.append(start)
                    start += 1
            for jid, pos in zip(ids, existing_positions):
                cursor.execute(
                    "UPDATE jobs SET position = ? WHERE id = ? AND status IN ('draft', 'queued')",
                    (pos, jid),
                )
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def update_job_options_atomic(job_id: str, options_json: str, *, contract_version: int = 2) -> None:
    """Update options_json only while the job is still draft/queued, verified in BEGIN IMMEDIATE."""
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise KeyError(f"job not found: {job_id}")
            if row[0] not in ("draft", "queued"):
                raise JobNotEditableError(
                    f"Não é possível editar opções de trabalho no estado '{row[0]}'."
                )
            cursor.execute(
                """
                UPDATE jobs
                SET options_json = ?, contract_version = ?
                WHERE id = ? AND status IN ('draft', 'queued')
                """,
                (options_json, int(contract_version), job_id),
            )
            if cursor.rowcount != 1:
                raise JobNotEditableError(f"Trabalho {job_id} deixou de ser editável.")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def remove_queue_job_atomic(job_id: str) -> bool:
    """Remove a non-running queue job. Refuses to remove a running job."""
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "DELETE FROM jobs WHERE id = ? AND status != 'running'",
                (job_id,),
            )
            deleted = cursor.rowcount == 1
            cursor.execute("COMMIT")
            return deleted
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


_CLEARABLE_QUEUE_WHERE = """
(
    status = 'draft'
    OR (
        status = 'queued'
        AND (batch_id IS NOT NULL OR legacy_queue_id IS NOT NULL OR paused_at IS NOT NULL)
    )
)
"""


def count_clearable_queue_jobs() -> int:
    conn = _connect()
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE {_CLEARABLE_QUEUE_WHERE}"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    finally:
        conn.close()


def clear_queue_jobs_atomic() -> int:
    """Remove draft, queued-in-queue, and paused items without touching running,
    finished, or standalone CLI/API queued jobs."""
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(f"DELETE FROM jobs WHERE {_CLEARABLE_QUEUE_WHERE}")
            removed = int(cursor.rowcount or 0)
            cursor.execute("COMMIT")
            return removed
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def set_batch_state_atomic(batch_id: str, new_state: str) -> bool:
    if new_state not in ("active", "paused", "cancelled"):
        raise ValueError(f"Invalid batch state: {new_state}")
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "UPDATE batches SET state = ? WHERE id = ?",
                (new_state, batch_id),
            )
            ok = cursor.rowcount == 1
            cursor.execute("COMMIT")
            return ok
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def set_job_paused_atomic(job_id: str, paused: bool) -> bool:
    """Set or clear paused_at on a draft/queued job."""
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            val = datetime.now() if paused else None
            cursor.execute(
                "UPDATE jobs SET paused_at = ? WHERE id = ? AND status IN ('draft', 'queued')",
                (val, job_id),
            )
            ok = cursor.rowcount == 1
            cursor.execute("COMMIT")
            return ok
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def cancel_batch_atomic(batch_id: str, *, busy_timeout_ms=None):
    """Mark batch cancelled, cancel all draft/queued items immediately, and set
    cancel_requested_at on any running item in the batch.
    Returns (cancelled_ids, running_job_id_or_None)."""
    now = datetime.now()
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "UPDATE batches SET state = 'cancelled' WHERE id = ?",
                (batch_id,),
            )
            not_started = [
                r[0]
                for r in cursor.execute(
                    "SELECT id FROM jobs WHERE batch_id = ? AND status IN ('draft', 'queued')",
                    (batch_id,),
                ).fetchall()
            ]
            if not_started:
                cursor.execute(
                    """
                    UPDATE jobs
                    SET status = 'cancelled',
                        finished_at = ?,
                        error_message = 'Batch cancelled',
                        paused_at = NULL,
                        cancel_requested_at = COALESCE(cancel_requested_at, ?)
                    WHERE batch_id = ? AND status IN ('draft', 'queued')
                    """,
                    (now, now, batch_id),
                )
            running_row = cursor.execute(
                "SELECT id FROM jobs WHERE batch_id = ? AND status = 'running' LIMIT 1",
                (batch_id,),
            ).fetchone()
            running_id = running_row[0] if running_row else None
            if running_id:
                cursor.execute(
                    """
                    UPDATE jobs
                    SET cancel_requested_at = COALESCE(cancel_requested_at, ?)
                    WHERE id = ? AND status = 'running'
                    """,
                    (now, running_id),
                )
            cursor.execute("COMMIT")
            return not_started, running_id
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def reprocess_job_atomic(
    job_id: str,
    *,
    target_status="queued",
    options_json=None,
    contract_version=None,
):
    """Reprocess a terminal job in place inside one BEGIN IMMEDIATE transaction.

    - Ensures the finished attempt is recorded in `history` without duplicating a row
      already written by the worker (and without adding columns to `history`).
    - Increments `attempt` (only when previous state was not 'cancelled', or always on
      reprocess of a finished attempt: contract says cancel does not increment attempt,
      reprocess increments attempt).
    - Clears previous execution fields and preserves `legacy_queue_id`.
    """
    if target_status not in ("draft", "queued"):
        raise ValueError(f"Invalid target_status for reprocess: {target_status}")
    conn = _connect()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                """
                SELECT status, input_type, input_value, error_message,
                       result_video_id, started_at, finished_at, attempt,
                       batch_id
                FROM jobs WHERE id = ?
                """,
                (job_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"job not found: {job_id}")
            cur_status, in_type, in_val, err_msg, res_vid, started_at, finished_at, cur_attempt, batch_id = row
            if cur_status not in ("done", "failed", "cancelled"):
                raise JobNotEditableError(
                    f"Apenas trabalhos encerrados podem ser reprocessados (estado atual: '{cur_status}')."
                )

            # Ensure the ended attempt is represented in `history` without duplicating
            # a row already persisted by the worker during that execution window.
            if cur_status in ("done", "failed"):
                video_id = res_vid
                if video_id is None and in_val:
                    vrow = cursor.execute(
                        "SELECT id FROM videos WHERE url = ? ORDER BY id DESC LIMIT 1",
                        (in_val,),
                    ).fetchone()
                    if vrow:
                        video_id = vrow[0]
                    else:
                        site = normalize_source_site(url=in_val) if in_type == "url" else "local"
                        cursor.execute(
                            "INSERT INTO videos (url, title, source_site) VALUES (?, ?, ?)",
                            (in_val, Path(in_val).name if in_type == "local" else in_val, site),
                        )
                        video_id = cursor.lastrowid

                if video_id is not None:
                    hist_status = "sucesso" if cur_status == "done" else "erro_transcricao"
                    # Check if worker already wrote a history row for this video during/after started_at
                    # Note: history.created_at uses SQLite CURRENT_TIMESTAMP (UTC) while jobs.started_at uses local time.
                    already_recorded = False
                    if started_at is not None:
                        s_dt = _parse_timestamp(started_at)
                        # Compute both local and UTC floors so comparison works in any timezone
                        if s_dt is not None:
                            from datetime import timezone
                            utc_offset = datetime.now() - datetime.now(timezone.utc).replace(tzinfo=None)
                            s_local_str = (s_dt - timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S")
                            s_utc_str = (s_dt - utc_offset - timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S")
                            existing = cursor.execute(
                                """
                                SELECT 1 FROM history
                                WHERE video_id = ?
                                  AND (created_at >= ? OR created_at >= ?)
                                LIMIT 1
                                """,
                                (video_id, s_local_str, s_utc_str),
                            ).fetchone()
                        else:
                            existing = cursor.execute(
                                "SELECT 1 FROM history WHERE video_id = ? AND status = ? LIMIT 1",
                                (video_id, hist_status),
                            ).fetchone()
                        already_recorded = existing is not None
                    else:
                        # No started_at (e.g. failed before start): check matching status+error
                        existing = cursor.execute(
                            """
                            SELECT 1 FROM history
                            WHERE video_id = ?
                              AND status = ?
                              AND COALESCE(error_message, '') = COALESCE(?, '')
                            LIMIT 1
                            """,
                            (video_id, hist_status, err_msg),
                        ).fetchone()
                        already_recorded = existing is not None

                    if not already_recorded:
                        cursor.execute(
                            """
                            INSERT INTO history (video_id, status, error_message, created_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (video_id, hist_status, err_msg, finished_at or datetime.now()),
                        )

            next_attempt = int(cur_attempt or 1) + (0 if cur_status == "cancelled" else 1)
            set_cols = [
                "status = ?",
                "attempt = ?",
                "started_at = NULL",
                "finished_at = NULL",
                "error_message = NULL",
                "progress_json = NULL",
                "log_tail = NULL",
                "log_position = NULL",
                "result_json = NULL",
                "result_transcription_id = NULL",
                "result_video_id = NULL",
                "worker_id = NULL",
                "heartbeat_at = NULL",
                "executor_pid = NULL",
                "executor_started_at = NULL",
                "cancel_requested_at = NULL",
                "outcome = NULL",
                "paused_at = NULL",
            ]
            vals = [target_status, next_attempt]
            if options_json is not None:
                set_cols.append("options_json = ?")
                vals.append(options_json)
            if contract_version is not None:
                set_cols.append("contract_version = ?")
                vals.append(int(contract_version))
            vals.append(job_id)

            cursor.execute(
                f"UPDATE jobs SET {', '.join(set_cols)} WHERE id = ?",
                vals,
            )
            # If the job belonged to a cancelled batch, reactivate the batch so it can run again
            if batch_id and target_status == "queued":
                cursor.execute(
                    "UPDATE batches SET state = 'active' WHERE id = ? AND state = 'cancelled'",
                    (batch_id,),
                )
            cursor.execute("COMMIT")
            return next_attempt
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def cancel_gui_batch_atomic(batch_id: str, *, busy_timeout_ms=None):
    """GUI-specific cancel: return unstarted queued items of the batch to `draft`
    (preserving position & attempt so they remain visible and reprocessable without auto-restarting),
    mark batches.state='cancelled', and request cancellation on any running item.
    Returns (reverted_queued_ids, running_job_id_or_None)."""
    now = datetime.now()
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "UPDATE batches SET state = 'cancelled' WHERE id = ?",
                (batch_id,),
            )
            not_started = [
                r[0]
                for r in cursor.execute(
                    "SELECT id FROM jobs WHERE batch_id = ? AND status = 'queued'",
                    (batch_id,),
                ).fetchall()
            ]
            if not_started:
                cursor.execute(
                    """
                    UPDATE jobs
                    SET status = 'draft',
                        batch_id = NULL,
                        paused_at = NULL,
                        cancel_requested_at = NULL,
                        error_message = NULL
                    WHERE batch_id = ? AND status = 'queued'
                    """,
                    (batch_id,),
                )
            running_row = cursor.execute(
                "SELECT id FROM jobs WHERE batch_id = ? AND status = 'running' LIMIT 1",
                (batch_id,),
            ).fetchone()
            running_id = running_row[0] if running_row else None
            if running_id:
                cursor.execute(
                    """
                    UPDATE jobs
                    SET cancel_requested_at = COALESCE(cancel_requested_at, ?)
                    WHERE id = ? AND status = 'running'
                    """,
                    (now, running_id),
                )
            cursor.execute("COMMIT")
            return not_started, running_id
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def revert_cancelled_job_to_draft_atomic(job_id: str, *, busy_timeout_ms=500) -> bool:
    """Return a just-cancelled GUI queue item to `draft` preserving position & attempt."""
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'draft',
                    batch_id = NULL,
                    paused_at = NULL,
                    cancel_requested_at = NULL,
                    started_at = NULL,
                    finished_at = NULL,
                    worker_id = NULL,
                    heartbeat_at = NULL,
                    executor_pid = NULL,
                    executor_started_at = NULL,
                    error_message = NULL,
                    outcome = NULL
                WHERE id = ? AND status = 'cancelled'
                """,
                (job_id,),
            )
            ok = cursor.rowcount == 1
            cursor.execute("COMMIT")
            return ok
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def list_batch_in_flight_ids(batch_id: str, *, busy_timeout_ms=300):
    """Return IDs of jobs in `batch_id` currently in ('running', 'queued')."""
    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        rows = conn.execute(
            "SELECT id FROM jobs WHERE batch_id = ? AND status IN ('running', 'queued')",
            (batch_id,),
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def revert_batch_on_exit_atomic(
    batch_id: str,
    *,
    interrupted_job_id=None,
    interrupted_job_ids=None,
    busy_timeout_ms=500,
):
    """On graceful GUI exit, revert queued items and items interrupted BY THIS EXIT
    back to `draft` in the same position order without incrementing `attempt`.

    Safety invariants:
      - NEVER alters a `running` job whose executor is another live OS process
        (preserves its status, executor identity, and cancel_requested_at).
      - NEVER reverts items that were already `cancelled` before exit started.
      - NEVER touches standalone CLI/API jobs or already-done/failed jobs.
    """
    my_pid = os.getpid()
    interrupted_set = set()
    if interrupted_job_id:
        interrupted_set.add(str(interrupted_job_id))
    for jid in (interrupted_job_ids or []):
        if jid:
            interrupted_set.add(str(jid))

    conn = _connect_with_timeout(
        (busy_timeout_ms / 1000.0) if busy_timeout_ms is not None else None
    )
    try:
        if busy_timeout_ms is not None:
            conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            # 1. Revert all queued (unstarted) items of this batch to draft
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'draft',
                    batch_id = NULL,
                    paused_at = NULL,
                    cancel_requested_at = NULL,
                    started_at = NULL,
                    finished_at = NULL,
                    worker_id = NULL,
                    heartbeat_at = NULL,
                    executor_pid = NULL,
                    executor_started_at = NULL,
                    error_message = NULL
                WHERE batch_id = ?
                  AND status = 'queued'
                """,
                (batch_id,),
            )

            # 2. Check every running item of this batch: NEVER touch if owned by another live process
            running_rows = cursor.execute(
                """
                SELECT id, executor_pid, executor_started_at
                FROM jobs
                WHERE batch_id = ? AND status = 'running'
                """,
                (batch_id,),
            ).fetchall()
            for r_id, exec_pid, exec_started in running_rows:
                if (
                    exec_pid is not None
                    and int(exec_pid) != my_pid
                    and exec_started
                    and is_executor_alive(exec_pid, exec_started)
                ):
                    # Owned by another live process: leave status, executor, and cancel_requested_at intact!
                    continue
                cursor.execute(
                    """
                    UPDATE jobs
                    SET status = 'draft',
                        batch_id = NULL,
                        paused_at = NULL,
                        cancel_requested_at = NULL,
                        started_at = NULL,
                        finished_at = NULL,
                        worker_id = NULL,
                        heartbeat_at = NULL,
                        executor_pid = NULL,
                        executor_started_at = NULL,
                        error_message = NULL,
                        outcome = NULL
                    WHERE id = ? AND batch_id = ? AND status = 'running'
                    """,
                    (r_id, batch_id),
                )

            # 3. Revert items that were interrupted BY THIS EXIT (and already finalized as 'cancelled')
            for jid in interrupted_set:
                cursor.execute(
                    """
                    UPDATE jobs
                    SET status = 'draft',
                        batch_id = NULL,
                        paused_at = NULL,
                        cancel_requested_at = NULL,
                        started_at = NULL,
                        finished_at = NULL,
                        worker_id = NULL,
                        heartbeat_at = NULL,
                        executor_pid = NULL,
                        executor_started_at = NULL,
                        error_message = NULL,
                        outcome = NULL
                    WHERE id = ?
                      AND batch_id = ?
                      AND status = 'cancelled'
                    """,
                    (jid, batch_id),
                )

            cursor.execute(
                "UPDATE batches SET state = 'cancelled' WHERE id = ?",
                (batch_id,),
            )
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def list_batch_job_rows(batch_id: str):
    conn = _connect()
    try:
        return conn.execute(
            f"""
            SELECT {_JOB_SELECT_COLS}
            FROM jobs
            WHERE batch_id = ?
            ORDER BY CASE WHEN position IS NULL THEN 1 ELSE 0 END ASC,
                     position ASC,
                     created_at ASC,
                     rowid ASC
            """,
            (batch_id,),
        ).fetchall()
    finally:
        conn.close()


def find_active_batch_id():
    """Return the oldest active batch_id that still has running or queued jobs, or None."""
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT j.batch_id
            FROM jobs j
            JOIN batches b ON b.id = j.batch_id
            WHERE b.state = 'active'
              AND j.status IN ('running', 'queued')
              AND j.paused_at IS NULL
            ORDER BY CASE WHEN j.status = 'running' THEN 0 ELSE 1 END ASC,
                     CASE WHEN j.position IS NULL THEN 1 ELSE 0 END ASC,
                     j.position ASC,
                     j.created_at ASC
            LIMIT 1
            """
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# --- RAG index queue (transactional) ---

RAG_MAX_ATTEMPTS = 3


def enqueue_rag_job(transcription_id, op="index"):
    """Insert a queued RAG job. Concurrent enqueues never overwrite others."""
    conn = _connect()
    cursor = conn.cursor()
    job_id = _enqueue_rag_job_on_cursor(cursor, transcription_id, op=op)
    conn.commit()
    conn.close()
    return job_id


def has_queued_rag_job(transcription_id, op="index") -> bool:
    """True when transcription_id already has a 'queued' job of the given op."""
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT 1 FROM rag_index_jobs
            WHERE transcription_id = ? AND op = ? AND status = 'queued'
            LIMIT 1
            """,
            (int(transcription_id), str(op)),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def get_pending_rag_transcription_ids(max_attempts: int = RAG_MAX_ATTEMPTS):
    """Return set of transcription IDs with an active pending RAG job:
    queued, running, or error with remaining attempts (even while waiting for next_attempt_at)."""
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT transcription_id
            FROM rag_index_jobs
            WHERE status IN ('queued', 'running')
               OR (status = 'error' AND COALESCE(attempts, 0) < ?)
            """,
            (int(max_attempts),),
        ).fetchall()
        return {int(r[0]) for r in rows}
    finally:
        conn.close()


def has_pending_rag_job(transcription_id, max_attempts: int = RAG_MAX_ATTEMPTS) -> bool:
    """True when transcription_id has a queued, running, or retryable error job."""
    conn = _connect()
    try:
        row = conn.execute(
            """
            SELECT 1 FROM rag_index_jobs
            WHERE transcription_id = ?
              AND (
                    status IN ('queued', 'running')
                 OR (status = 'error' AND COALESCE(attempts, 0) < ?)
              )
            LIMIT 1
            """,
            (int(transcription_id), int(max_attempts)),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


_RAG_DONE_CLEARS_ERROR_SQL = """
    d.transcription_id = e.transcription_id
    AND d.status = 'done'
    AND d.id > e.id
    AND COALESCE(d.last_result, '') != 'superseded_active'
    AND (
        d.op = 'index'
        OR COALESCE(d.last_result, '') IN ('forgotten', 'reindexed_after_reactivation')
    )
"""


def get_exhausted_rag_error_transcription_ids(max_attempts: int = RAG_MAX_ATTEMPTS):
    """Return set of transcription IDs whose latest exhausted error has NO posterior
    effective 'done' job (index done, forget that removed, or forget that reindexed).

    A superseded forget (superseded_active) does NOT clear an exhausted index error.
    Posteriority is determined strictly by monotonic autoincrement `id` (done.id > err.id),
    never by low-resolution timestamps.
    """
    conn = _connect()
    try:
        rows = conn.execute(
            f"""
            SELECT DISTINCT e.transcription_id
            FROM rag_index_jobs e
            WHERE e.status = 'error'
              AND COALESCE(e.attempts, 0) >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM rag_index_jobs d
                  WHERE {_RAG_DONE_CLEARS_ERROR_SQL}
              )
            """,
            (int(max_attempts),),
        ).fetchall()
        return {int(r[0]) for r in rows}
    finally:
        conn.close()


def get_rag_sync_state(transcription_id, max_attempts: int = RAG_MAX_ATTEMPTS) -> str:
    """Return 'updating', 'failed', or 'ready' for transcription_id based on rag_index_jobs."""
    tid = int(transcription_id)
    limit = int(max_attempts)
    conn = _connect()
    try:
        pending = conn.execute(
            """
            SELECT 1 FROM rag_index_jobs
            WHERE transcription_id = ?
              AND (
                    status IN ('queued', 'running')
                 OR (status = 'error' AND COALESCE(attempts, 0) < ?)
              )
            LIMIT 1
            """,
            (tid, limit),
        ).fetchone()
        if pending is not None:
            return "updating"
        exhausted = conn.execute(
            f"""
            SELECT 1 FROM rag_index_jobs e
            WHERE e.transcription_id = ?
              AND e.status = 'error'
              AND COALESCE(e.attempts, 0) >= ?
              AND NOT EXISTS (
                  SELECT 1 FROM rag_index_jobs d
                  WHERE {_RAG_DONE_CLEARS_ERROR_SQL}
              )
            LIMIT 1
            """,
            (tid, limit),
        ).fetchone()
        if exhausted is not None:
            return "failed"
        return "ready"
    finally:
        conn.close()


def claim_next_rag_job(stale_running_seconds=900, max_attempts=RAG_MAX_ATTEMPTS):
    """Recover expired running jobs, then atomically claim one queued/error job.

    Returns dict row or None.
    """
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        now = datetime.now()
        # Recover stale running → queued (retry without loss)
        cursor.execute(
            """
            UPDATE rag_index_jobs
            SET status = 'queued',
                last_error = COALESCE(last_error, '') || ' [recovered stale running]',
                claimed_at = NULL,
                next_attempt_at = NULL,
                updated_at = ?
            WHERE status = 'running'
              AND claimed_at IS NOT NULL
              AND (
                    CAST(strftime('%s', ?) AS INTEGER)
                  - CAST(strftime('%s', claimed_at) AS INTEGER)
              ) > ?
            """,
            (now, now, int(stale_running_seconds)),
        )
        # Also recover running with null claimed_at
        cursor.execute(
            """
            UPDATE rag_index_jobs
            SET status = 'queued',
                last_error = COALESCE(last_error, '') || ' [recovered orphan running]',
                claimed_at = NULL,
                next_attempt_at = NULL,
                updated_at = ?
            WHERE status = 'running' AND claimed_at IS NULL
            """,
            (now,),
        )
        cursor.execute(
            """
            SELECT id, transcription_id, op, status, attempts, last_error, last_result,
                   claimed_at, created_at, updated_at, next_attempt_at
            FROM rag_index_jobs
            WHERE status = 'queued'
               OR (
                    status = 'error'
                    AND attempts < ?
                    AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
               )
            ORDER BY
                CASE WHEN status = 'queued' THEN 0 ELSE 1 END,
                COALESCE(next_attempt_at, created_at) ASC,
                created_at ASC
            LIMIT 1
            """
            ,
            (int(max_attempts), now),
        )
        row = cursor.fetchone()
        if not row:
            conn.commit()
            return None
        job_id = row[0]
        cursor.execute(
            """
            UPDATE rag_index_jobs
            SET status = 'running',
                attempts = attempts + 1,
                claimed_at = ?,
                updated_at = ?
            WHERE id = ? AND status IN ('queued', 'error')
            """,
            (now, now, job_id),
        )
        if cursor.rowcount != 1:
            conn.commit()
            return None
        cursor.execute(
            """
            SELECT id, transcription_id, op, status, attempts, last_error, last_result,
                   claimed_at, created_at, updated_at, next_attempt_at
            FROM rag_index_jobs WHERE id = ?
            """,
            (job_id,),
        )
        claimed = cursor.fetchone()
        conn.commit()
        if not claimed:
            return None
        return {
            "id": claimed[0],
            "transcription_id": claimed[1],
            "op": claimed[2],
            "status": claimed[3],
            "attempts": claimed[4],
            "last_error": claimed[5],
            "last_result": claimed[6],
            "claimed_at": claimed[7],
            "created_at": claimed[8],
            "updated_at": claimed[9],
            "next_attempt_at": claimed[10],
        }
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def finish_rag_job(
    job_id,
    *,
    status,
    last_error=None,
    last_result=None,
    retry_delay_seconds=0,
):
    conn = _connect()
    cursor = conn.cursor()
    now = datetime.now()
    next_attempt_at = None
    if status == "error" and retry_delay_seconds > 0:
        next_attempt_at = now + timedelta(seconds=int(retry_delay_seconds))
    cursor.execute(
        """
        UPDATE rag_index_jobs
        SET status = ?,
            last_error = ?,
            last_result = ?,
            updated_at = ?,
            claimed_at = CASE WHEN ? = 'running' THEN claimed_at ELSE NULL END,
            next_attempt_at = ?
        WHERE id = ?
        """,
        (
            status,
            last_error,
            last_result,
            now,
            status,
            next_attempt_at,
            int(job_id),
        ),
    )
    conn.commit()
    conn.close()


def count_rag_jobs_by_status(status):
    conn = _connect()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM rag_index_jobs WHERE status = ?",
        (status,),
    )
    n = cursor.fetchone()[0]
    conn.close()
    return n


def list_rag_job_rows(status=None, limit=100):
    conn = _connect()
    cursor = conn.cursor()
    if status:
        cursor.execute(
            """
            SELECT id, transcription_id, op, status, attempts, last_error, last_result,
                   claimed_at, created_at, updated_at, next_attempt_at
            FROM rag_index_jobs WHERE status = ?
            ORDER BY created_at ASC LIMIT ?
            """,
            (status, limit),
        )
    else:
        cursor.execute(
            """
            SELECT id, transcription_id, op, status, attempts, last_error, last_result,
                   claimed_at, created_at, updated_at, next_attempt_at
            FROM rag_index_jobs
            ORDER BY created_at ASC LIMIT ?
            """,
            (limit,),
        )
    rows = cursor.fetchall()
    conn.close()
    return rows


def import_legacy_rag_jsonl_once(queue_file, setting_key="rag_queue_jsonl_imported"):
    """Idempotently import pending/error jobs from legacy JSONL into SQLite.

    Preserves corpus/manifest/RAG DB (only reads JSONL queue). Returns import count.
    """
    flag = get_setting(setting_key)
    if flag == "1":
        return 0
    path = Path(queue_file) if queue_file else None
    imported = 0
    if path and path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                job = json.loads(line)
            except json.JSONDecodeError:
                continue
            status = str(job.get("status") or "pending").lower()
            if status not in {"pending", "error", "queued"}:
                continue
            tid = job.get("transcription_id")
            if tid is None:
                continue
            op = job.get("op") or "index"
            # Map pending → queued
            target_status = "error" if status == "error" else "queued"
            conn = _connect()
            cursor = conn.cursor()
            # Idempotent: skip if same tid+op already queued/error/running
            cursor.execute(
                """
                SELECT id FROM rag_index_jobs
                WHERE transcription_id = ? AND op = ?
                  AND status IN ('queued', 'error', 'running')
                LIMIT 1
                """,
                (int(tid), op),
            )
            if cursor.fetchone():
                conn.close()
                continue
            now = datetime.now()
            cursor.execute(
                """
                INSERT INTO rag_index_jobs
                    (transcription_id, op, status, attempts, last_error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(tid),
                    op,
                    target_status,
                    int(job.get("attempts") or 0),
                    job.get("last_error"),
                    now,
                    now,
                ),
            )
            conn.commit()
            conn.close()
            imported += 1
    set_setting(setting_key, "1")
    return imported
