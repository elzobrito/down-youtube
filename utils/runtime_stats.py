"""Lightweight runtime metrics for the stats panel (no psutil required)."""

from __future__ import annotations

import contextvars
import os
import platform
import signal
import time
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
from typing import Callable, Dict, Iterable, List, Optional, Tuple


def _percent(seconds, elapsed):
    cpus = os.cpu_count()
    if not cpus or elapsed <= 0 or seconds < 0:
        return None
    return min(100.0, 100 * seconds / (elapsed * cpus))


def _system_ticks():
    try:
        with open("/proc/stat", "rb") as source:
            fields = source.readline().split()
        if fields[0] == b"cpu":
            # Guest time is already included in user/nice.
            ticks = [int(x) for x in fields[1:9]]
            return ticks[3] + ticks[4], sum(ticks)
    except (OSError, IndexError, ValueError):
        pass
    return None


class CpuMonitor:
    """One background sampler per active window. Tk only reads the latest pair."""

    def __init__(self):
        self.latest = (None, None)
        self._stop = threading.Event()
        self._previous = None

    def start(self):
        threading.Thread(target=self._run, name="cpu-stats", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(1)

    def sample(self):
        now, cpu, ticks = time.monotonic(), time.process_time(), _system_ticks()
        system = app = None
        if self._previous:
            start, previous_cpu, previous_ticks = self._previous
            app = _percent(cpu - previous_cpu, now - start)
            if ticks and previous_ticks:
                idle = ticks[0] - previous_ticks[0]
                total = ticks[1] - previous_ticks[1]
                if 0 <= idle <= total and total:
                    system = 100 * (total - idle) / total
        self._previous = now, cpu, ticks
        self.latest = system, app


class WhisperSampler:
    """Sample the live child in its owner's poll loop. Never export the PID."""

    def __init__(self, process):
        self._pid = getattr(process, "pid", None)
        self._identity = None
        self._previous = None
        self._next = 0
        self._latest = (None, None)

    def sample(self):
        now = time.monotonic()
        if not self._pid or now < self._next:
            return self._latest
        self._next = now + 1
        try:
            # comm can contain spaces and parentheses. The first token is field 3.
            fields = Path(f"/proc/{self._pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
            identity = fields[19]
            if self._identity is not None and identity != self._identity:
                self._pid = None
                self._latest = None, None
                return self._latest
            self._identity = identity
            threads = int(fields[17])
            cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
            percent = None
            if self._previous:
                start, previous_cpu = self._previous
                percent = _percent(cpu - previous_cpu, now - start)
            self._previous = now, cpu
            self._latest = percent, threads
        except (OSError, ValueError, IndexError, AttributeError, ZeroDivisionError):
            self._previous = None
            self._latest = None, None
        return self._latest


def _read_linux_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except Exception:
        return "unknown"


def _parse_linux_stat_full(stat_text: str) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Parse /proc/<pid>/stat -> (state_char, pgrp_int, starttime_str)."""
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None, None, None
    rest = stat_text[rparen + 1 :].strip().split()
    if len(rest) <= 19:
        return None, None, None
    try:
        pgrp = int(rest[2])
    except ValueError:
        pgrp = None
    return rest[0], pgrp, rest[19]


def _read_darwin_proc_state_and_lstart(pid: int) -> Tuple[Optional[str], Optional[str]]:
    """Read (state, lstart) via ps on macOS.

    Returns ("DEAD", None) when the process does not exist, (state, lstart) when readable,
    or (None, None) when unreadable/unverifiable.
    """
    try:
        proc = subprocess.run(
            ["ps", "-o", "state=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return None, None
    line = (proc.stdout or "").strip()
    if proc.returncode != 0 or not line:
        # ps exits 1 with empty stdout when PID does not exist
        stderr_low = (proc.stderr or "").lower()
        if "operation not permitted" in stderr_low or "permission" in stderr_low:
            return None, None
        return "DEAD", None
    parts = line.split(None, 1)
    if len(parts) < 2:
        return None, None
    return parts[0].strip(), parts[1].strip()


def _read_windows_proc_creation_time(pid: int) -> Tuple[Optional[bool], Optional[str]]:
    """Read Windows process creation time via ctypes (matching database.get_process_identity).

    Returns:
      (False, None) -> confirmed process does not exist / already exited
      (True, creation_str) -> alive with verified creation timestamp
      (None, None) -> cannot verify (permission error / API unavailable)
    """
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_INVALID_PARAMETER = 87
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return False, None
            return None, None
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != STILL_ACTIVE:
                    return False, None
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return None, None
            val = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return True, str(val)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None, None


def _list_darwin_group_member_pids(pgid: int) -> Optional[List[int]]:
    """List live non-zombie PIDs in process group `pgid` on macOS, or None if unverifiable."""
    try:
        proc = subprocess.run(
            ["ps", "-o", "pid=,pgid=,state=", "-ax"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    members: List[int] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            p_i = int(parts[0])
            g_i = int(parts[1])
        except ValueError:
            continue
        if g_i == pgid and not parts[2].startswith("Z"):
            members.append(p_i)
    return members


def get_process_start_token(pid: int) -> Optional[str]:
    """Return an OS-specific start identity token for `pid`, or None if dead/unreadable.

    Never returns a PID-only token (which cannot distinguish reused PIDs).
    """
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return None
    if pid_int <= 0:
        return None
    sys_name = platform.system().lower()
    if sys_name == "linux":
        try:
            stat_text = Path(f"/proc/{pid_int}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        state, _pgrp, start_tok = _parse_linux_stat_full(stat_text)
        if state is None or start_tok is None or state in ("Z", "X", "x"):
            return None
        return f"linux:{_read_linux_boot_id()}:{start_tok}"
    if sys_name == "darwin":
        state, lstart = _read_darwin_proc_state_and_lstart(pid_int)
        if state is None or state == "DEAD" or state.startswith("Z") or not lstart:
            return None
        return f"darwin:{lstart}"
    if sys_name == "windows":
        alive, creation = _read_windows_proc_creation_time(pid_int)
        if alive is True and creation:
            return f"windows:{creation}"
        return None
    return None


def new_process_group_kwargs() -> Dict[str, object]:
    """Return subprocess.Popen kwargs that place the child in its own process group.

    - Linux/macOS: start_new_session=True (creates new session & process group with pgid=child.pid).
    - Windows: CREATE_NEW_PROCESS_GROUP (untested on Linux CI).
    """
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def list_live_group_member_pids(pgid: int, *, min_starttime: Optional[int] = None) -> List[int]:
    """Return all live (non-zombie) PIDs whose process group equals `pgid` on Linux.

    Finds surviving descendants even after the group leader itself has exited.
    When `min_starttime` is given, ignores any process created strictly before the group leader
    (guards against PID/PGID reuse).
    """
    if pgid <= 0 or platform.system().lower() != "linux":
        return []
    try:
        my_pgrp = os.getpgrp()
    except OSError:
        my_pgrp = -1
    if pgid == my_pgrp:
        return []
    members: List[int] = []
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid_i = int(entry.name)
            try:
                st = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            state, pgrp, start_tok = _parse_linux_stat_full(st)
            if pgrp != pgid or state in (None, "Z", "X", "x"):
                continue
            if min_starttime is not None and start_tok is not None:
                try:
                    if int(start_tok) < int(min_starttime):
                        continue
                except ValueError:
                    pass
            members.append(pid_i)
    except OSError:
        pass
    return members


def _parse_linux_token(started_at: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    if not started_at:
        return None, None
    tok = str(started_at)
    if tok.startswith("linux:"):
        parts = tok.split(":", 2)
        if len(parts) == 3:
            try:
                return parts[1], int(parts[2])
            except ValueError:
                return parts[1], None
    return None, None


def _leader_matches_token(pid: int, started_at: str) -> Optional[bool]:
    """Check if process `pid` is alive and matches `started_at`.

    Returns:
      True  -> alive and identity matches
      False -> confirmed dead or PID reused by a different process
      None  -> cannot verify (fail closed: caller must NOT signal and must NOT release turn)
    """
    if pid <= 0 or not started_at:
        return False
    sys_name = platform.system().lower()
    tok = str(started_at)
    if sys_name == "linux" and tok.startswith("linux:"):
        exp_boot, exp_start = _parse_linux_token(tok)
        cur_boot = _read_linux_boot_id()
        if exp_boot and exp_boot != "unknown" and cur_boot != "unknown" and cur_boot != exp_boot:
            return False
        try:
            st = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return False
        except PermissionError:
            return None
        except OSError:
            return None
        state, _pgrp, cur_start = _parse_linux_stat_full(st)
        if state is None or cur_start is None:
            return None
        if state in ("Z", "X", "x"):
            return False
        return str(cur_start) == str(exp_start)

    if sys_name == "darwin" and tok.startswith("darwin:"):
        expected_lstart = tok[len("darwin:") :].strip()
        if not expected_lstart:
            return None
        state, lstart = _read_darwin_proc_state_and_lstart(pid)
        if state is None:
            return None
        if state == "DEAD" or state.startswith("Z"):
            return False
        return lstart == expected_lstart

    if sys_name == "windows" and tok.startswith("windows:"):
        expected_val = tok[len("windows:") :].strip()
        if not expected_val:
            return None
        alive, creation = _read_windows_proc_creation_time(pid)
        if alive is None:
            return None
        if alive is False:
            return False
        return str(creation) == expected_val

    return None


def is_process_group_alive(pid: int, started_at: Optional[str] = None) -> bool:
    """True if the verified leader OR any surviving member of its process group is still alive,
    OR if identity cannot be verified (fail closed)."""
    if pid is None or int(pid) <= 0:
        return False
    pid_i = int(pid)
    sys_name = platform.system().lower()
    try:
        if os.name != "nt" and sys_name != "windows" and pid_i == os.getpgrp():
            return False
    except OSError:
        pass
    if started_at:
        if sys_name == "linux":
            exp_boot, exp_start = _parse_linux_token(started_at)
            cur_boot = _read_linux_boot_id()
            if exp_boot and exp_boot != "unknown" and cur_boot != "unknown" and cur_boot != exp_boot:
                return False
        leader_ok = _leader_matches_token(pid_i, started_at)
        if leader_ok is True:
            return True
        if leader_ok is None:
            # Fail closed: cannot verify identity -> treat as potentially alive
            return True
        # leader_ok is False (leader confirmed dead or PID reused)
        if sys_name == "linux":
            exp_boot, exp_start = _parse_linux_token(started_at)
            try:
                st = Path(f"/proc/{pid_i}/stat").read_text(encoding="utf-8", errors="replace")
                state, _pgrp, cur_start = _parse_linux_stat_full(st)
                if state not in (None, "Z", "X", "x") and str(cur_start) != str(exp_start):
                    return False
            except OSError:
                pass
            return bool(list_live_group_member_pids(pid_i, min_starttime=exp_start))
        if sys_name == "darwin":
            members = _list_darwin_group_member_pids(pid_i)
            if members is None:
                return True  # Fail closed when ps cannot list group
            return bool(members)
        if sys_name == "windows":
            return False
        return True
    if sys_name == "linux":
        return bool(list_live_group_member_pids(pid_i))
    if sys_name == "darwin":
        members = _list_darwin_group_member_pids(pid_i)
        return True if members is None else bool(members)
    return True


def _signal_pid_safe(pid: int, sig: int) -> None:
    """Send signal to a SINGLE PID (never a process group), never touching our own PID."""
    if pid <= 0 or pid == os.getpid():
        return
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, OSError):
        pass


def terminate_process_pid_verified(
    pid: int,
    started_at: str,
    *,
    timeout: float = 10.0,
    deadline: Optional[float] = None,
) -> bool:
    """Safely terminate a SINGLE process identified by (pid, started_at) without signaling its group.

    - Never calls os.killpg (safe for executors that are not group leaders or share a group).
    - Never signals our own PID.
    - If identity cannot be verified (_leader_matches_token is None), sends NO signal and returns False.
    - If PID is dead or reused (_leader_matches_token is False), sends NO signal and returns True.
    - Escalates SIGTERM -> SIGKILL within deadline; returns True ONLY when confirmed dead.
    """
    if pid is None or not started_at:
        return False
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0 or pid_i == os.getpid():
        return False

    leader_ok = _leader_matches_token(pid_i, started_at)
    if leader_ok is None:
        return False
    if leader_ok is False:
        return True

    end = deadline if deadline is not None else (time.monotonic() + max(0.5, float(timeout)))
    _signal_pid_safe(pid_i, signal.SIGTERM)

    grace_end = min(end - 0.5, time.monotonic() + min(3.0, max(0.2, (end - time.monotonic()) * 0.4)))
    while time.monotonic() < grace_end:
        st = _leader_matches_token(pid_i, started_at)
        if st is False:
            return True
        if st is None:
            return False
        time.sleep(0.05)

    st = _leader_matches_token(pid_i, started_at)
    if st is False:
        return True
    if st is None:
        return False

    kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    _signal_pid_safe(pid_i, kill_sig)

    while time.monotonic() < end:
        st = _leader_matches_token(pid_i, started_at)
        if st is False:
            return True
        if st is None:
            return False
        time.sleep(0.05)

    return _leader_matches_token(pid_i, started_at) is False


def _signal_group_safe(pgid: int, sig: int, *, members_only: Optional[List[int]] = None) -> None:
    """Send signal to process group `pgid` (or explicit member PIDs), never touching our own group/PID."""
    if pgid <= 0:
        return
    my_pid = os.getpid()
    if os.name == "nt":
        try:
            os.kill(pgid, sig)
        except OSError:
            pass
        return
    try:
        my_pgrp = os.getpgrp()
    except OSError:
        my_pgrp = -1
    if pgid == my_pgrp or pgid == my_pid:
        return
    if members_only is not None:
        for mpid in members_only:
            if mpid > 0 and mpid != my_pid:
                try:
                    os.kill(mpid, sig)
                except OSError:
                    pass
        return
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        pass


def terminate_process_group_verified(
    pid: int,
    started_at: str,
    *,
    timeout: float = 10.0,
    deadline: Optional[float] = None,
) -> bool:
    """Safely terminate a process group identified by (pid, started_at) and confirm full exit.

    - Never signals the application's own process group.
    - Verifies boot_id and start token so fictitious or reused PIDs are NEVER signaled.
    - Handles both live leader AND dead leader with surviving group members.
    - Escalates SIGTERM -> SIGKILL within the deadline.
    - Returns True ONLY when confirmed that no member of the group remains alive.
    """
    if pid is None or not started_at:
        return True
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return True
    if pid_i <= 0:
        return True
    if os.name != "nt":
        try:
            if pid_i == os.getpgrp() or pid_i == os.getpid():
                return False
        except OSError:
            pass

    sys_name = platform.system().lower()
    exp_boot, exp_start = _parse_linux_token(started_at)
    if sys_name == "linux" and str(started_at).startswith("linux:"):
        cur_boot = _read_linux_boot_id()
        if exp_boot and exp_boot != "unknown" and cur_boot != "unknown" and cur_boot != exp_boot:
            return True

    end = deadline if deadline is not None else (time.monotonic() + max(0.5, float(timeout)))

    # Fail closed on ALL platforms when identity cannot be verified: never signal, never release!
    leader_ok = _leader_matches_token(pid_i, started_at)
    if leader_ok is None:
        return False

    if not is_process_group_alive(pid_i, started_at):
        return True

    def _find_members() -> Optional[List[int]]:
        if sys_name == "linux":
            return list_live_group_member_pids(pid_i, min_starttime=exp_start)
        if sys_name == "darwin":
            return _list_darwin_group_member_pids(pid_i)
        return []

    if leader_ok is True:
        if sys_name == "windows":
            _signal_pid_safe(pid_i, signal.SIGTERM)
        else:
            _signal_group_safe(pid_i, signal.SIGTERM)
    else:
        members = _find_members()
        if members is None:
            return False
        if not members:
            return True
        _signal_group_safe(pid_i, signal.SIGTERM, members_only=members)

    grace_end = min(end - 0.6, time.monotonic() + min(3.0, max(0.2, (end - time.monotonic()) * 0.4)))
    while time.monotonic() < grace_end:
        if not is_process_group_alive(pid_i, started_at):
            return True
        time.sleep(0.05)

    if is_process_group_alive(pid_i, started_at):
        leader_ok = _leader_matches_token(pid_i, started_at)
        if leader_ok is None:
            return False
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        if leader_ok is True:
            if sys_name == "windows":
                _signal_pid_safe(pid_i, kill_sig)
            else:
                _signal_group_safe(pid_i, kill_sig)
        else:
            members = _find_members()
            if members is None:
                return False
            if members:
                _signal_group_safe(pid_i, kill_sig, members_only=members)

    while time.monotonic() < end:
        if not is_process_group_alive(pid_i, started_at):
            return True
        time.sleep(0.05)

    return not is_process_group_alive(pid_i, started_at)


def _get_process_own_pgid(process) -> Optional[int]:
    """Return process's pgid ONLY if it is in its own group distinct from ours."""
    if os.name == "nt" or process is None:
        return None
    pid = getattr(process, "pid", None)
    if not pid or int(pid) <= 0:
        return None
    try:
        my_pgrp = os.getpgrp()
    except OSError:
        return None
    try:
        pgid = os.getpgid(int(pid))
        if pgid > 0 and pgid != my_pgrp:
            return pgid
    except ProcessLookupError:
        if int(pid) != my_pgrp and list_live_group_member_pids(int(pid)):
            return int(pid)
    except OSError:
        pass
    return None


def stop_child(process, *, timeout: float = 3.0, deadline: Optional[float] = None):
    """Terminate an owned child AND its entire process group, escalating SIGTERM -> SIGKILL."""
    if process is None:
        return
    end = deadline if deadline is not None else (time.monotonic() + max(0.5, float(timeout)))
    pgid = _get_process_own_pgid(process)

    if process.poll() is not None:
        if pgid is not None and list_live_group_member_pids(pgid):
            _signal_group_safe(pgid, signal.SIGTERM)
            g_end = min(end - 0.3, time.monotonic() + 0.5)
            while time.monotonic() < g_end and list_live_group_member_pids(pgid):
                time.sleep(0.03)
            if list_live_group_member_pids(pgid):
                _signal_group_safe(pgid, signal.SIGKILL)
                while time.monotonic() < end and list_live_group_member_pids(pgid):
                    time.sleep(0.03)
        return

    if pgid is not None:
        _signal_group_safe(pgid, signal.SIGTERM)
    else:
        try:
            process.terminate()
        except Exception:
            pass

    grace = max(0.1, min(1.0, (end - time.monotonic()) * 0.5))
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        if pgid is not None:
            _signal_group_safe(pgid, signal.SIGKILL)
        else:
            try:
                process.kill()
            except Exception:
                pass
        try:
            process.wait(timeout=max(0.2, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass

    # Reap any surviving non-leader group members (D5)
    if pgid is not None and list_live_group_member_pids(pgid):
        _signal_group_safe(pgid, signal.SIGKILL)
        while time.monotonic() < end and list_live_group_member_pids(pgid):
            time.sleep(0.03)


_children_lock = threading.Lock()
_active_children: Dict[int, Dict[str, object]] = {}
_children_shutting_down = False

_current_job_child_ctx: contextvars.ContextVar[Optional[Dict[str, object]]] = contextvars.ContextVar(
    "current_job_child_ctx", default=None
)


def set_current_job_child_context(
    job_id: Optional[str],
    *,
    on_register: Optional[Callable[[int, str], None]] = None,
    on_unregister: Optional[Callable[[int], None]] = None,
):
    if job_id is None:
        return _current_job_child_ctx.set(None)
    return _current_job_child_ctx.set(
        {"job_id": str(job_id), "on_register": on_register, "on_unregister": on_unregister}
    )


def reset_current_job_child_context(token) -> None:
    _current_job_child_ctx.reset(token)


def register_child(process, *, record_in_db: bool = True) -> bool:
    """Track a direct child subprocess (and its process group).

    If shutdown already started, terminates the process/group immediately and returns False.
    When called inside an active job context with `record_in_db=True`, persists `jobs.child_pid`
    and `jobs.child_started_at` via the job hook.
    """
    if process is None:
        return True
    ctx = _current_job_child_ctx.get()
    job_id = ctx.get("job_id") if isinstance(ctx, dict) else None
    pid = getattr(process, "pid", None)
    started_at = get_process_start_token(pid) if (pid and int(pid) > 0) else None
    with _children_lock:
        if _children_shutting_down:
            reject = True
        else:
            _active_children[id(process)] = {
                "process": process,
                "job_id": job_id,
                "pid": pid,
                "started_at": started_at,
                "record_in_db": bool(record_in_db),
                "on_unregister": ctx.get("on_unregister") if isinstance(ctx, dict) else None,
            }
            reject = False
    if reject:
        try:
            stop_child(process, timeout=1.0)
        except Exception:
            pass
        return False

    if record_in_db and pid and started_at and isinstance(ctx, dict):
        cb = ctx.get("on_register")
        if callable(cb):
            try:
                cb(int(pid), str(started_at))
            except Exception:
                pass
    return True


def unregister_child(process) -> None:
    if process is None:
        return
    with _children_lock:
        entry = _active_children.pop(id(process), None)
    if entry and entry.get("record_in_db") and entry.get("pid"):
        cb = entry.get("on_unregister")
        if callable(cb):
            try:
                cb(int(entry["pid"]))
            except Exception:
                pass


def stop_job_children(job_id: str, *, timeout: float = 10.0, deadline: Optional[float] = None) -> int:
    """Terminate all active child process groups registered under `job_id`."""
    end = deadline if deadline is not None else (time.monotonic() + max(0.5, float(timeout)))
    with _children_lock:
        entries = [
            e for e in _active_children.values() if e.get("job_id") == str(job_id)
        ]
    if not entries:
        return 0
    for e in entries:
        p = e.get("process")
        pgid = _get_process_own_pgid(p)
        try:
            if pgid is not None:
                _signal_group_safe(pgid, signal.SIGTERM)
            elif p is not None and p.poll() is None:
                p.terminate()
        except Exception:
            pass
    for e in entries:
        p = e.get("process")
        try:
            stop_child(p, deadline=end)
        except Exception:
            pass
    return len(entries)


def begin_child_shutdown() -> None:
    global _children_shutting_down
    with _children_lock:
        _children_shutting_down = True


def reset_child_shutdown() -> None:
    global _children_shutting_down
    with _children_lock:
        _children_shutting_down = False


def stop_active_children(timeout: float = 3.0, *, deadline: Optional[float] = None) -> int:
    """Terminate all tracked direct child processes AND their process groups within one shared deadline."""
    end = deadline if deadline is not None else (time.monotonic() + max(0.0, float(timeout)))
    with _children_lock:
        entries = list(_active_children.values())
        _active_children.clear()

    procs = [e.get("process") for e in entries if e.get("process") is not None]
    if not procs:
        return 0

    alive = []
    for p in procs:
        try:
            pgid = _get_process_own_pgid(p)
            if pgid is not None:
                _signal_group_safe(pgid, signal.SIGTERM)
                alive.append((p, pgid))
            elif p.poll() is None:
                p.terminate()
                alive.append((p, None))
        except Exception:
            pass

    grace_end = max(time.monotonic(), end - 0.6)
    while alive and time.monotonic() < grace_end:
        still_alive = []
        for p, pgid in alive:
            try:
                p_alive = p.poll() is None
                g_alive = bool(pgid and list_live_group_member_pids(pgid))
                if p_alive or g_alive:
                    still_alive.append((p, pgid))
            except Exception:
                pass
        alive = still_alive
        if alive:
            time.sleep(min(0.05, max(0.0, grace_end - time.monotonic())))

    if alive:
        for p, pgid in alive:
            try:
                if pgid is not None:
                    _signal_group_safe(pgid, signal.SIGKILL)
                elif p.poll() is None:
                    p.kill()
            except Exception:
                pass
        for p, _pgid in alive:
            rem = max(0.05, end - time.monotonic())
            try:
                p.wait(timeout=min(0.5, rem))
            except Exception:
                pass

    return len(procs)


class GpuMonitor:
    """One optional Linux pmon per transcription. The PID stays in the worker."""

    def __init__(self):
        self._process = self._reader = self._target = None
        self._latest = None
        self._lock = threading.Lock()
        self._attempted = False

    def attach(self, child):
        with self._lock:
            self._target = child
            self._latest = None
        if self._attempted or not getattr(child, "pid", None):
            return
        self._attempted = True
        # setpriv execs pmon in place. The kernel stops it even on SIGKILL
        # of the parent. Skip telemetry if this guarantee is unavailable.
        if not sys.platform.startswith("linux") or not shutil.which("setpriv") or not shutil.which("nvidia-smi"):
            return
        try:
            self._process = subprocess.Popen(
                ["setpriv", "--pdeathsig", "KILL", "--", "nvidia-smi", "pmon", "-s", "um", "-d", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
            )
            self._reader = threading.Thread(target=self._read, name="whisper-pmon", daemon=True)
            self._reader.start()
        except (OSError, RuntimeError):
            self.close()

    def _read(self):
        columns = {}
        try:
            for line in self._process.stdout:
                if line.lstrip().startswith("#"):
                    names = line.lstrip("# ").split()
                    if "pid" in names:
                        columns = {name: i for i, name in enumerate(names)}
                    continue
                self._consume(columns, line)
        except (OSError, ValueError):
            pass
        finally:
            with self._lock:
                self._latest = None

    def _consume(self, columns, line):
        fields = line.split()

        def number(name):
            idx = columns.get(name)
            if idx is not None and idx < len(fields) and fields[idx].isdigit():
                return int(fields[idx])
            return None

        pid = number("pid")
        with self._lock:
            if not pid or pid != getattr(self._target, "pid", None):
                return
            sm = number("sm")
            self._latest = {
                "gpu_index": number("gpu"),
                "gpu_percent": sm if sm is not None and sm <= 100 else None,
                "gpu_memory_mib": number("fb"),
                "gpu_sample_at": time.monotonic(),
            }

    def sample(self, child):
        with self._lock:
            if child is self._target and self._latest:
                if 0 <= time.monotonic() - self._latest["gpu_sample_at"] <= 3:
                    return dict(self._latest)
        return {}

    def close(self):
        if self._process is not None:
            try:
                # pmon defers SIGTERM until its next sample (up to ~1 s).
                # This read-only helper has no state to flush.
                self._process.kill()
                self._process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if self._reader and self._reader.is_alive():
                self._reader.join(timeout=1)
            if not self._reader or not self._reader.is_alive():
                self._process.stdout.close()
        self._process = self._target = self._latest = None


def _signature(path):
    try:
        info = path.stat()
        if stat.S_ISREG(info.st_mode):
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except OSError:
        pass
    return None


class GeneratedFiles:
    """Snapshot explicit producer destinations only, outside the GUI."""

    def __init__(self):
        self._before = {}
        self._outputs = {}
        self._pending = set()

    def watch(self, *paths):
        for raw in paths:
            path = Path(raw)
            if path not in self._before:
                self._before[path] = _signature(path)

    def retain(self, *paths, created=False):
        """Only accept watched destinations or a producer-guaranteed new file."""
        for raw in paths:
            if raw:
                path = Path(raw)
                if created or path in self._before:
                    self._pending.add(path)

    def total(self, *, final=False):
        # Stat just the current item after cleanup, then recheck once at batch end.
        # A repeated output or hardlink occupies space once.
        paths = self._pending | self._outputs.keys() if final else self._pending
        for path in paths:
            info = _signature(path)
            if info is None:
                self._outputs.pop(path, None)
            elif path in self._outputs or info != self._before.get(path):
                self._outputs[path] = info
        self._pending.clear()
        self._before.clear()
        sizes = {info[:2]: info[2] for info in self._outputs.values()}
        return sum(sizes.values())


def file_size_mb(path: Optional[str]) -> float:
    """Size of a single known file in MB (never traverses directories)."""
    if not path:
        return 0.0
    try:
        p = Path(str(path)).expanduser()
        if p.is_file():
            return p.stat().st_size / (1024 * 1024)
    except OSError:
        return 0.0
    return 0.0


def known_files_size_mb(paths: Iterable[Optional[str]]) -> float:
    """Total size in MB of known files using direct stat() only (no os.walk)."""
    total_bytes = 0
    seen = set()
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(str(raw)).expanduser()
            key = str(p.resolve()) if p.exists() else str(p)
            if key in seen:
                continue
            if p.is_file():
                seen.add(key)
                total_bytes += p.stat().st_size
        except OSError:
            continue
    return total_bytes / (1024 * 1024)


def path_size_mb(path: Optional[str]) -> float:
    """Size of a file or total size of files under a directory, in MB."""
    if not path:
        return 0.0
    p = Path(path).expanduser()
    try:
        if p.is_file():
            return p.stat().st_size / (1024 * 1024)
        if p.is_dir():
            total = 0
            for root, _dirs, files in os.walk(p):
                for name in files:
                    try:
                        total += (Path(root) / name).stat().st_size
                    except OSError:
                        continue
            return total / (1024 * 1024)
    except OSError:
        return 0.0
    return 0.0


def dir_delta_mb(path: Optional[str], baseline_mb: float) -> float:
    """MB written under path since baseline snapshot."""
    current = path_size_mb(path)
    return max(0.0, current - (baseline_mb or 0.0))
