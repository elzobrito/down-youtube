"""Safe preparation command for v2 data directory (contract section 2).

Usage:
  python -m utils.data_upgrade             # dry-run (shows plan, writes nothing)
  python -m utils.data_upgrade --executar  # performs backup, copy, migration, rename, and read-only lock
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from config import DATA_DIR_ENV_VAR
from database import (
    MigrationBlockedError,
    SCHEMA_VERSION,
    _apply_schema_and_migrations,
    _read_user_version,
)

STAGING_DIR_NAME = ".v2-upgrade-staging"
STAGING_MARKER_NAME = ".qt_data_upgrade_staging"
UPGRADE_META_NAME = ".qt_data_upgrade_meta.json"
LEGACY_DB_NAME = "youtube_transcriber.db"
LEGACY_RAG_DB_NAME = "youtube_rag.sqlite"
RAG_PERSISTENT_FILES = (
    "rag_manifest.jsonl",
    "rag_index_queue.jsonl",
    "rag_backfill_report.json",
)
SKIP_COPY_NAMES = frozenset({"rag_writer.lock"})
SKIP_COPY_SUFFIXES = ("-wal", "-shm", "-journal")


class DataUpgradeError(RuntimeError):
    """Raised when data upgrade cannot proceed safely."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_identity(path: Path) -> Dict[str, int]:
    st = path.stat()
    return {
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "inode": int(getattr(st, "st_ino", 0)),
    }


def _db_fingerprint(db_path: Path) -> Optional[Dict[str, object]]:
    """Capture identity and SHA-256 of a SQLite DB plus its WAL file (if present).

    Including the -wal file ensures any write committed in WAL mode after the copy
    is detected even if the main .db/.sqlite file has not been checkpointed yet.
    """
    if not db_path.exists():
        return None
    wal_path = Path(str(db_path) + "-wal")
    wal_info = None
    if wal_path.exists() and wal_path.stat().st_size > 0:
        wal_info = {
            "sha256": _sha256_file(wal_path),
            "identity": _file_identity(wal_path),
        }
    return {
        "sha256": _sha256_file(db_path),
        "identity": _file_identity(db_path),
        "wal": wal_info,
    }


def _is_read_only(path: Path) -> bool:
    if not path.exists():
        return True
    mode = stat.S_IMODE(path.stat().st_mode)
    return (mode & 0o222) == 0


def _mark_read_only(path: Path) -> None:
    if not path.exists():
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    os.chmod(path, mode & ~0o222)


def _fsync_file(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _fsync_tree(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        for fn in filenames:
            _fsync_file(dp / fn)
        _fsync_file(dp)


def _resolve_roots(*, portable: Optional[bool] = None, cwd: Optional[Path] = None) -> Tuple[Path, Path, bool]:
    """Resolve (legacy_root, v2_dir, is_portable) without instantiating Config()."""
    if os.environ.get(DATA_DIR_ENV_VAR, "").strip():
        raise DataUpgradeError(
            f"O comando de preparação não pode ser executado com {DATA_DIR_ENV_VAR} definida. "
            "Desative a variável para preparar ~/.youtube_transcriber ou o modo portátil."
        )

    base_cwd = Path(cwd) if cwd is not None else Path.cwd()
    if portable is None:
        is_portable = (base_cwd / "portable.flag").exists()
    else:
        is_portable = bool(portable)

    if is_portable:
        legacy_root = (base_cwd / "data").resolve()
    else:
        legacy_root = (Path.home() / ".youtube_transcriber").resolve()

    v2_dir = legacy_root / "v2"
    return legacy_root, v2_dir, is_portable


def _is_app_root_dir(path: Optional[Path]) -> bool:
    """True if `path` looks like a YouTube Transcriber installation or repository root."""
    if path is None:
        return False
    try:
        if not path.is_dir():
            return False
        name_low = path.name.lower()
        if name_low in ("down-youtube-app", "down-youtube"):
            return True
        if (path / "main.py").is_file() and (path / "database.py").is_file() and (path / "app" / "jobs.py").is_file():
            return True
    except OSError:
        return False
    return False


def _is_python_or_uvicorn_executable(exe_name: str, argv0: str) -> Tuple[bool, bool]:
    """Return (is_python_exe, is_uvicorn_exe) based on executable basename / argv[0]."""
    names = []
    for raw in (exe_name, argv0):
        if raw:
            names.append(os.path.basename(raw).lower())
    is_py = any(
        n == "python" or n.startswith("python3") or n.startswith("python2")
        for n in names
    )
    is_uv = any(n == "uvicorn" or n.startswith("uvicorn") for n in names)
    return is_py, is_uv


def _proc_uid(entry: Path) -> Optional[int]:
    try:
        for line in (entry / "status").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_environ_vars(entry: Path) -> Optional[Dict[str, str]]:
    """Read selected env vars from /proc/<pid>/environ, or None if unreadable."""
    try:
        raw = (entry / "environ").read_bytes()
    except OSError:
        return None
    out: Dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if b"=" not in item:
            continue
        k, v = item.split(b"=", 1)
        ks = k.decode("utf-8", errors="replace")
        if ks in (DATA_DIR_ENV_VAR, "HOME"):
            out[ks] = v.decode("utf-8", errors="replace").strip()
    return out


def _classify_linux_process(
    parts: List[str],
    *,
    exe_path: Optional[str],
    cwd_path: Optional[Path],
) -> bool:
    """Return True ONLY if this process is a real YouTube Transcriber instance
    (GUI main.py, main.py serve, python -m cli.main, python -m api.main, uvicorn api.main:app,
    installed or from repo). Ignores editors, grep, shells, pytest, and data_upgrade itself."""
    if not parts:
        return False
    cmdline = " ".join(parts)
    if "utils.data_upgrade" in cmdline or "pytest" in cmdline:
        return False

    argv0 = parts[0]
    exe_base = os.path.basename(exe_path or argv0).lower()
    is_py, is_uv = _is_python_or_uvicorn_executable(exe_base, argv0)
    is_launcher = exe_base in ("youtube-transcriber", "down-youtube-app")

    if not (is_py or is_uv or is_launcher):
        # Not a Python/uvicorn/app-launcher executable (e.g. bash, sh, grep, rg, vim, code)
        return False

    if is_launcher:
        return True

    args = parts[1:]
    # Strip leading python interpreter flags (-u, -B, -O, -W ..., etc.)
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        flag = args[idx]
        if flag == "-m":
            break
        if flag in ("-c",):
            return False
        if flag in ("-W", "-X"):
            idx += 2
        else:
            idx += 1

    # Case 1: uvicorn api.main:app (direct `uvicorn`, `python -m uvicorn`, or shebang `python /path/to/uvicorn`)
    is_uvicorn_script = idx < len(args) and os.path.basename(args[idx]).lower() == "uvicorn"
    if (
        is_uv
        or is_uvicorn_script
        or (idx + 1 < len(args) and args[idx] == "-m" and args[idx + 1] == "uvicorn")
    ):
        if idx < len(args) and args[idx] == "-m":
            uv_args = args[idx + 2 :]
        elif is_uvicorn_script:
            uv_args = args[idx + 1 :]
        else:
            uv_args = args[idx:]
        for a in uv_args:
            if a in ("api.main:app", "api.main:create_app"):
                return True
        return False

    # Case 2: python -m <module>
    if idx + 1 < len(args) and args[idx] == "-m":
        mod = args[idx + 1]
        if mod in ("cli.main", "api.main", "gui.app"):
            return True
        return False

    # Case 3: python <script.py> [args...]
    if idx < len(args):
        script_arg = args[idx]
        script_path = Path(script_arg)
        if not script_path.is_absolute() and cwd_path is not None:
            resolved_script = (cwd_path / script_path).resolve()
        else:
            try:
                resolved_script = script_path.resolve()
            except OSError:
                resolved_script = script_path

        script_name = resolved_script.name.lower()
        # Direct script inside repo or installed app: main.py, gui/app.py, cli/main.py, api/main.py
        if script_name == "main.py":
            parent = resolved_script.parent
            if _is_app_root_dir(parent) or _is_app_root_dir(cwd_path):
                return True
            if parent.name.lower() in ("cli", "api") and _is_app_root_dir(parent.parent):
                return True
        if script_name == "app.py" and resolved_script.parent.name.lower() == "gui":
            if _is_app_root_dir(resolved_script.parent.parent) or _is_app_root_dir(cwd_path):
                return True
        if "down-youtube-app" in str(resolved_script).lower():
            return True

    return False


def _detect_running_app_processes() -> Tuple[bool, List[Tuple[int, str]], List[int]]:
    """Inspect /proc on Linux to find any running YouTube Transcriber processes.

    Returns (confirmed_supported, running_matches, unreadable_user_python_pids).
    - Uses /proc/<pid>/cmdline, /proc/<pid>/exe, /proc/<pid>/cwd, and /proc/<pid>/environ.
    - Ignores processes running with YT_TRANSCRIBER_DATA_DIR set (isolated dev/test processes
      that cannot touch ~/.youtube_transcriber).
    - Records unreadable Python processes owned by the current user so the caller can fail closed.
    """
    if platform.system().lower() != "linux" or not Path("/proc").is_dir():
        return False, [], []

    my_pid = os.getpid()
    my_uid = os.getuid()
    found: List[Tuple[int, str]] = []
    unreadable_py: List[int] = []
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue

            uid = _proc_uid(entry)
            is_mine = uid == my_uid

            exe_path = None
            exe_unreadable = False
            try:
                exe_path = os.readlink(entry / "exe")
            except PermissionError:
                exe_unreadable = True
            except OSError:
                exe_path = None

            try:
                raw = (entry / "cmdline").read_bytes()
            except PermissionError:
                if is_mine:
                    unreadable_py.append(pid)
                continue
            except OSError:
                continue

            if not raw:
                continue
            parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
            if not parts:
                continue

            is_py, is_uv = _is_python_or_uvicorn_executable(
                os.path.basename(exe_path or ""), parts[0]
            )
            cwd_path = None
            cwd_unreadable = False
            try:
                cwd_path = Path(os.readlink(entry / "cwd"))
            except PermissionError:
                cwd_unreadable = True
            except OSError:
                cwd_path = None

            if is_mine and (is_py or is_uv) and (exe_unreadable or cwd_unreadable):
                unreadable_py.append(pid)
                continue

            if _classify_linux_process(parts, exe_path=exe_path, cwd_path=cwd_path):
                # Check /proc/<pid>/environ: if unreadable, fail closed (treat as active!).
                # If readable: skip processes explicitly isolated to YT_TRANSCRIBER_DATA_DIR,
                # or running under a different HOME directory (cannot touch this HOME's ~/.youtube_transcriber).
                evars = _proc_environ_vars(entry)
                if evars is not None:
                    if evars.get(DATA_DIR_ENV_VAR):
                        continue
                    proc_home = evars.get("HOME")
                    cur_home = str(Path.home().resolve())
                    if proc_home:
                        try:
                            if str(Path(proc_home).resolve()) != cur_home:
                                continue
                        except OSError:
                            pass
                found.append((pid, " ".join(parts)))
    except OSError:
        return False, [], []
    return True, found, unreadable_py


def _check_processes_closed(confirm_closed: bool) -> None:
    supported, running, unreadable_py = _detect_running_app_processes()
    if supported:
        if running:
            details = "; ".join(f"PID {pid}: {cmd[:80]}" for pid, cmd in running[:5])
            raise DataUpgradeError(
                "Foram encontrados processos do aplicativo em execução. "
                f"Feche interface, CLI e API antes de preparar os dados: {details}"
            )
        if unreadable_py and not confirm_closed:
            pids_str = ", ".join(str(p) for p in unreadable_py[:5])
            raise DataUpgradeError(
                f"Não foi possível inspecionar processo(s) Python do usuário (PIDs: {pids_str}). "
                "Feche todas as instâncias do aplicativo e execute novamente com "
                "--confirmar-processos-fechados."
            )
    else:
        if not confirm_closed:
            raise DataUpgradeError(
                "Não foi possível verificar automaticamente se há processos do aplicativo abertos "
                "neste sistema. Feche todas as instâncias e execute novamente com "
                "--confirmar-processos-fechados."
            )


def _estimate_legacy_bytes(legacy_root: Path) -> int:
    total = 0
    for name in (LEGACY_DB_NAME, LEGACY_RAG_DB_NAME, *RAG_PERSISTENT_FILES):
        p = legacy_root / name
        if p.is_file():
            total += p.stat().st_size
        wal = Path(str(p) + "-wal")
        if wal.is_file():
            total += wal.stat().st_size
    corpus = legacy_root / "rag_corpus"
    if corpus.is_dir():
        for f in corpus.rglob("*"):
            if f.is_file():
                total += f.stat().st_size
    return total


def _check_space_and_permissions(legacy_root: Path) -> None:
    if not os.access(legacy_root, os.R_OK | os.W_OK | os.X_OK):
        raise DataUpgradeError(
            f"Sem permissão de leitura/escrita na pasta de dados: {legacy_root}"
        )
    needed = max(1024 * 1024, _estimate_legacy_bytes(legacy_root) * 3)
    usage = shutil.disk_usage(legacy_root)
    if usage.free < needed:
        raise DataUpgradeError(
            f"Espaço livre insuficiente em {legacy_root}: "
            f"disponível={usage.free} bytes, necessário estimado={needed} bytes."
        )


def _sqlite_backup_verified(src_path: Path, dst_path: Path) -> None:
    """Copy a SQLite DB via the backup API using a separate read-only connection
    (avoids deadlock when another connection holds BEGIN IMMEDIATE on src_path)."""
    uri = f"file:{quote(str(src_path))}?mode=ro"
    src = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            dst.commit()
            row = dst.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0]) != "ok":
                raise DataUpgradeError(f"Verificação de integridade (quick_check) falhou em {dst_path}: {row}")
        finally:
            dst.close()
    finally:
        src.close()


def _copy_file_verified(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_hash = _sha256_file(src)
    shutil.copy2(src, dst)
    dst_hash = _sha256_file(dst)
    if src_hash != dst_hash:
        raise DataUpgradeError(f"Falha na conferência de hash ao copiar {src.name}.")


def _rewrite_json_paths(obj, old_prefix: str, new_prefix: str):
    if isinstance(obj, str):
        if obj.startswith(old_prefix):
            return new_prefix + obj[len(old_prefix):]
        return obj
    if isinstance(obj, list):
        return [_rewrite_json_paths(v, old_prefix, new_prefix) for v in obj]
    if isinstance(obj, dict):
        return {k: _rewrite_json_paths(v, old_prefix, new_prefix) for k, v in obj.items()}
    return obj


def _rewrite_rag_paths(staging_dir: Path, old_root: Path, final_v2_dir: Path) -> None:
    """Rewrite absolute legacy_root paths -> final v2_dir in rag_manifest.jsonl,
    rag_index_queue.jsonl, rag_backfill_report.json, and documents.source_path
    (plus config/index_root if present) in youtube_rag.sqlite WITHOUT loading vec0
    or altering embeddings."""
    old_prefix = str(old_root.resolve())
    new_prefix = str(final_v2_dir.resolve())

    for jsonl_name in ("rag_manifest.jsonl", "rag_index_queue.jsonl"):
        jp = staging_dir / jsonl_name
        if jp.is_file():
            out_lines = []
            for line in jp.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    out_lines.append(
                        json.dumps(_rewrite_json_paths(obj, old_prefix, new_prefix), ensure_ascii=False)
                    )
                except Exception:
                    out_lines.append(line.replace(old_prefix, new_prefix))
            jp.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")

    report_path = staging_dir / "rag_backfill_report.json"
    if report_path.is_file():
        raw_text = report_path.read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw_text)
            rewritten = _rewrite_json_paths(parsed, old_prefix, new_prefix)
            report_path.write_text(json.dumps(rewritten, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except Exception:
            report_path.write_text(raw_text.replace(old_prefix, new_prefix), encoding="utf-8")

    rag_db = staging_dir / LEGACY_RAG_DB_NAME
    if rag_db.is_file():
        conn = sqlite3.connect(str(rag_db))
        try:
            has_docs = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
            ).fetchone()
            if has_docs:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
                if "source_path" in cols:
                    rows = conn.execute(
                        "SELECT id, source_path FROM documents WHERE source_path IS NOT NULL"
                    ).fetchall()
                    for doc_id, sp in rows:
                        if isinstance(sp, str) and sp.startswith(old_prefix):
                            new_sp = new_prefix + sp[len(old_prefix):]
                            conn.execute(
                                "UPDATE documents SET source_path = ? WHERE id = ?",
                                (new_sp, doc_id),
                            )
            # Also update index_root in config table if present
            has_cfg = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='config'"
            ).fetchone()
            if has_cfg:
                cfg_cols = {r[1] for r in conn.execute("PRAGMA table_info(config)").fetchall()}
                if {"key", "value"}.issubset(cfg_cols):
                    for k, v in conn.execute("SELECT key, value FROM config WHERE value IS NOT NULL").fetchall():
                        if isinstance(v, str) and v.startswith(old_prefix):
                            conn.execute(
                                "UPDATE config SET value = ? WHERE key = ?",
                                (new_prefix + v[len(old_prefix):], k),
                            )
            conn.commit()
        finally:
            conn.close()


def _migrate_staged_db(db_copy: Path) -> None:
    """Migrate the staged copy of youtube_transcriber.db to SCHEMA_VERSION and quick_check it."""
    conn = sqlite3.connect(str(db_copy), detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        current = _read_user_version(conn)
        if current > SCHEMA_VERSION:
            raise DataUpgradeError(
                f"Banco de origem tem versão {current}, mais nova que a suportada ({SCHEMA_VERSION})."
            )
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            _apply_schema_and_migrations(cursor)
            cursor.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            cursor.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                cursor.execute("ROLLBACK")
            raise
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or str(row[0]) != "ok":
            raise DataUpgradeError(f"quick_check falhou após migração: {row}")
    finally:
        conn.close()


def _unlock_hint(legacy_db: Path, legacy_rag: Path) -> str:
    paths = [str(legacy_db)]
    if legacy_rag.exists():
        paths.append(str(legacy_rag))
    quoted = " ".join(f'"{p}"' for p in paths)
    return f"Para desfazer a proteção de somente leitura no banco antigo: chmod u+w {quoted}"


def _trigger_step_hook(step_name: str, step_hook: Optional[Callable[[str], None]]) -> None:
    if step_hook is not None:
        step_hook(step_name)
    env_stop = os.environ.get("YT_UPGRADE_STOP_AFTER_STEP", "").strip()
    if env_stop and env_stop == step_name:
        os.kill(os.getpid(), 9)


def _fingerprints_match(expected: Optional[Dict[str, object]], actual: Optional[Dict[str, object]]) -> bool:
    if expected is None and actual is None:
        return True
    if expected is None or actual is None:
        return False
    if expected.get("sha256") != actual.get("sha256"):
        return False
    exp_wal = expected.get("wal")
    act_wal = actual.get("wal")
    if exp_wal is None and act_wal is None:
        return True
    if exp_wal is None or act_wal is None:
        return False
    return exp_wal.get("sha256") == act_wal.get("sha256")


def run_data_upgrade(
    *,
    execute: bool = False,
    confirm_processes_closed: bool = False,
    portable: Optional[bool] = None,
    cwd: Optional[Path] = None,
    step_hook: Optional[Callable[[str], None]] = None,
) -> Dict[str, object]:
    """Inspect or execute v1 -> v2 data directory preparation.

    Returns a summary dictionary with `status`, `message`, `legacy_root`, `v2_dir`, `unlock_hint`.
    """
    legacy_root, v2_dir, is_portable = _resolve_roots(portable=portable, cwd=cwd)
    legacy_db = legacy_root / LEGACY_DB_NAME
    legacy_rag = legacy_root / LEGACY_RAG_DB_NAME
    staging_dir = legacy_root / STAGING_DIR_NAME
    hint = _unlock_hint(legacy_db, legacy_rag)

    # Check existing v2 directory first
    if v2_dir.exists():
        meta_path = v2_dir / UPGRADE_META_NAME
        if not meta_path.is_file():
            raise DataUpgradeError(
                f"A pasta {v2_dir} já existe e não foi criada por este comando de preparação. "
                "Nenhuma alteração foi feita."
            )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        old_db_ro = _is_read_only(legacy_db)
        old_rag_ro = _is_read_only(legacy_rag) if legacy_rag.exists() else True
        if old_db_ro and old_rag_ro:
            return {
                "status": "already_done",
                "message": (
                    f"Preparação já concluída em {v2_dir}; nada a fazer.\n{hint}"
                ),
                "legacy_root": str(legacy_root),
                "v2_dir": str(v2_dir),
                "unlock_hint": hint,
            }

        # Interrupted between rename and read-only protection: verify BOTH DBs (including WAL) have NOT changed!
        if not legacy_db.exists():
            raise DataUpgradeError(
                f"Pasta {v2_dir} preparada, mas banco antigo {legacy_db} não foi encontrado."
            )

        expected_main_fp = meta.get("source_db_fingerprint")
        if expected_main_fp is None and meta.get("source_db_sha256"):
            expected_main_fp = {"sha256": meta.get("source_db_sha256"), "wal": None}
        actual_main_fp = _db_fingerprint(legacy_db)
        if not _fingerprints_match(expected_main_fp, actual_main_fp):
            raise DataUpgradeError(
                "O banco principal antigo (ou seu WAL) foi alterado depois que a cópia em v2 foi criada. "
                "A proteção foi interrompida sem sobrescrever nenhum dos dois bancos. "
                "Verifique manualmente os dados novos antes de prosseguir."
            )

        expected_rag_fp = meta.get("source_rag_fingerprint")
        actual_rag_fp = _db_fingerprint(legacy_rag)
        if not _fingerprints_match(expected_rag_fp, actual_rag_fp):
            raise DataUpgradeError(
                "O banco de memória antigo (youtube_rag.sqlite ou seu WAL) foi alterado depois "
                "que a cópia em v2 foi criada. A proteção foi interrompida sem sobrescrever "
                "nenhum dos dois bancos. Verifique manualmente os dados novos antes de prosseguir."
            )

        if not execute:
            return {
                "status": "dry_run_finish_protection",
                "message": (
                    f"[Simulação] A pasta {v2_dir} já foi criada com os dados migrados. "
                    f"Com --executar, apenas marcaria os bancos antigos ({legacy_db}) como somente leitura.\n{hint}"
                ),
                "legacy_root": str(legacy_root),
                "v2_dir": str(v2_dir),
                "unlock_hint": hint,
            }

        _check_processes_closed(confirm_processes_closed)
        _mark_read_only(legacy_db)
        if legacy_rag.exists():
            _mark_read_only(legacy_rag)
        return {
            "status": "protection_completed",
            "message": (
                f"Proteção somente leitura concluída nos bancos antigos sem refazer a migração.\n{hint}"
            ),
            "legacy_root": str(legacy_root),
            "v2_dir": str(v2_dir),
            "unlock_hint": hint,
        }

    # No v2 yet: verify legacy data exists
    if not legacy_db.exists():
        return {
            "status": "no_legacy_data",
            "message": (
                f"Nenhum banco antigo encontrado em {legacy_root}. "
                "O aplicativo criará a pasta v2 automaticamente ao abrir."
            ),
            "legacy_root": str(legacy_root),
            "v2_dir": str(v2_dir),
            "unlock_hint": hint,
        }

    if not execute:
        return {
            "status": "dry_run",
            "message": (
                f"[Simulação] Prepararia {v2_dir} a partir de {legacy_root} "
                f"(modo {'portátil' if is_portable else 'padrão'}):\n"
                "  1. Verificar processos fechados, nenhum trabalho em execução, espaço e permissões\n"
                f"  2. Criar pasta provisória {staging_dir} com backup verificado\n"
                "  3. Copiar banco principal e memória (sem rag_writer.lock) com conferência de hash\n"
                f"  4. Reescrever caminhos da memória para v2 e migrar banco para esquema {SCHEMA_VERSION}\n"
                f"  5. Sincronizar em disco, renomear para {v2_dir} e marcar bancos antigos como somente leitura\n"
                "Nenhuma alteração foi gravada. Execute com --executar para aplicar.\n"
                f"{hint}"
            ),
            "legacy_root": str(legacy_root),
            "v2_dir": str(v2_dir),
            "unlock_hint": hint,
        }

    # Execute mode
    _check_processes_closed(confirm_processes_closed)
    _check_space_and_permissions(legacy_root)

    # Clean up previous staging dir ONLY if it carries our marker
    if staging_dir.exists():
        if not (staging_dir / STAGING_MARKER_NAME).is_file():
            raise DataUpgradeError(
                f"Pasta provisória alheia encontrada em {staging_dir} (sem marca do comando). "
                "Remova ou mova-a manualmente antes de continuar."
            )
        shutil.rmtree(staging_dir)

    # Hold BEGIN IMMEDIATE on both legacy DBs from copy until read-only protection
    # (never commits any write; rolls back cleanly after chmod).
    old_db_conn = sqlite3.connect(str(legacy_db), timeout=5.0)
    old_db_conn.isolation_level = None
    old_rag_conn = None
    try:
        try:
            old_db_conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise DataUpgradeError(
                f"Não foi possível travar o banco antigo para leitura exclusiva ({exc}). "
                "Verifique se há algum processo usando o banco."
            ) from exc

        # Ensure no running job exists in legacy DB
        try:
            running_cnt = old_db_conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'running'"
            ).fetchone()[0]
            if running_cnt and int(running_cnt) > 0:
                raise DataUpgradeError(
                    "Há trabalho(s) com status 'running' no banco antigo. "
                    "Conclua ou recupere antes de preparar v2."
                )
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise

        if legacy_rag.exists():
            old_rag_conn = sqlite3.connect(str(legacy_rag), timeout=5.0)
            old_rag_conn.isolation_level = None
            try:
                old_rag_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise DataUpgradeError(
                    f"Não foi possível travar o banco de memória antigo ({exc})."
                ) from exc

        source_db_fp = _db_fingerprint(legacy_db)
        source_rag_fp = _db_fingerprint(legacy_rag)

        # 1. Create staging directory with own marker
        staging_dir.mkdir(parents=True, exist_ok=False)
        (staging_dir / STAGING_MARKER_NAME).write_text("qt_data_upgrade_v2\n", encoding="utf-8")
        _trigger_step_hook("staging_created", step_hook)

        # 2. Verified backup inside staging dir
        bkp_dir = staging_dir / "backups"
        bkp_dir.mkdir(parents=True, exist_ok=True)
        _sqlite_backup_verified(legacy_db, bkp_dir / "pre-upgrade-v1.db")
        _trigger_step_hook("backup_done", step_hook)

        # 3. Copy main DB & RAG DB via SQLite backup API, and other memory files with hash verification
        staged_db = staging_dir / LEGACY_DB_NAME
        _sqlite_backup_verified(legacy_db, staged_db)

        if old_rag_conn is not None:
            _sqlite_backup_verified(legacy_rag, staging_dir / LEGACY_RAG_DB_NAME)

        # Copy other RAG/memory files (manifest, index queue, backfill report, corpus), skipping lock/WAL/SHM
        for name in RAG_PERSISTENT_FILES:
            src_f = legacy_root / name
            if src_f.is_file():
                _copy_file_verified(src_f, staging_dir / name)

        corpus_src = legacy_root / "rag_corpus"
        if corpus_src.is_dir():
            for f in sorted(corpus_src.rglob("*")):
                if not f.is_file():
                    continue
                if f.name in SKIP_COPY_NAMES or f.name.endswith(SKIP_COPY_SUFFIXES):
                    continue
                rel = f.relative_to(legacy_root)
                _copy_file_verified(f, staging_dir / rel)
        _trigger_step_hook("copy_done", step_hook)

        # 4. Rewrite RAG paths in staged copy & migrate staged DB to current SCHEMA_VERSION
        _rewrite_rag_paths(staging_dir, legacy_root, v2_dir)
        _migrate_staged_db(staged_db)

        # Write upgrade metadata for idempotency and interrupted-protection resume (both DBs + WAL)
        meta = {
            "created_by": "utils.data_upgrade",
            "schema_version": SCHEMA_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_root": str(legacy_root),
            "source_db_sha256": source_db_fp["sha256"] if source_db_fp else None,
            "source_db_identity": source_db_fp["identity"] if source_db_fp else None,
            "source_db_fingerprint": source_db_fp,
            "source_rag_fingerprint": source_rag_fp,
            "portable": is_portable,
        }
        (staging_dir / UPGRADE_META_NAME).write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        _trigger_step_hook("migrate_done", step_hook)

        # 5. fsync all staged files & directories
        _fsync_tree(staging_dir)
        _trigger_step_hook("fsync_done", step_hook)

        # 6. Atomic rename staging -> v2
        os.rename(str(staging_dir), str(v2_dir))
        _fsync_file(legacy_root)
        _trigger_step_hook("renamed", step_hook)

        # 7. Protect legacy DBs as read-only while still holding BEGIN IMMEDIATE
        _mark_read_only(legacy_db)
        if legacy_rag.exists():
            _mark_read_only(legacy_rag)

        return {
            "status": "upgraded",
            "message": (
                f"Preparação concluída com sucesso em {v2_dir}.\n"
                f"Banco antigo protegido como somente leitura: {legacy_db}.\n"
                f"{hint}"
            ),
            "legacy_root": str(legacy_root),
            "v2_dir": str(v2_dir),
            "unlock_hint": hint,
        }
    except Exception:
        # Clean up our staging dir if rename hasn't happened yet
        if staging_dir.exists() and (staging_dir / STAGING_MARKER_NAME).is_file():
            try:
                shutil.rmtree(staging_dir)
            except OSError:
                pass
        raise
    finally:
        for c in (old_rag_conn, old_db_conn):
            if c is not None:
                try:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                except Exception:
                    pass
                try:
                    c.close()
                except Exception:
                    pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m utils.data_upgrade",
        description="Prepara a pasta de dados v2 a partir dos dados antigos do YouTube Transcriber.",
    )
    parser.add_argument(
        "--executar",
        action="store_true",
        help="Executa a preparação (sem esta opção, apenas simula sem alterar nada).",
    )
    parser.add_argument(
        "--confirmar-processos-fechados",
        action="store_true",
        help="Confirmação explícita quando a verificação automática de processos não estiver disponível.",
    )
    parser.add_argument(
        "--portable",
        action="store_true",
        default=None,
        help="Força o modo portátil (pasta data/ na pasta atual).",
    )
    args = parser.parse_args(argv)
    try:
        res = run_data_upgrade(
            execute=args.executar,
            confirm_processes_closed=args.confirmar_processos_fechados,
            portable=args.portable,
        )
        print(res["message"])
        return 0
    except (DataUpgradeError, MigrationBlockedError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
