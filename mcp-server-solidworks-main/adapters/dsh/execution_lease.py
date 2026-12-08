"""Cross-process SolidWorks single-instance build lease.

SolidWorks exposes a single desktop ActiveDoc per workstation. When two or more
DSH sessions run concurrently, Session B's ``open_new_part`` steals ActiveDoc
mid-build from Session A (``ACTIVE_DOCUMENT_CHANGED``).

This module provides a portable, stdlib-only atomic lock file at
``<STATE_ROOT>/solidworks_build.lease.json`` with:
- Atomic creation via ``os.open(..., os.O_CREAT | os.O_EXCL | os.O_WRONLY)``
- Contention waiting with bounded timeout raising ``ExecutionLeaseBusy``
- Race-safe stale-lock reclamation (dead PID or expired ``expires_at``)
- Re-entrant acquisition for nested helpers in the same job + PID + thread
- Safe release that never removes a lease owned by a different ``lease_id``
"""

import copy
import ctypes
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

import settings

DEFAULT_LEASE_FILENAME = "solidworks_build.lease.json"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_STALE_AFTER_SECONDS = 300.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.1

_RECLAIM_LOCK_STALE_SECONDS = 10.0
_UNLINK_RETRY_ATTEMPTS = 15
_UNLINK_RETRY_SLEEP_SECONDS = 0.01

_ACTIVE_LEASES_LOCK = threading.Lock()
# Key: (resolved_lease_path_str, job_id, pid, thread_ident)
# Value: {"lease_id": str, "depth": int, "payload": dict}
_ACTIVE_LEASES = {}


class ExecutionLeaseBusy(RuntimeError):
    """Raised when another active session holds the SolidWorks build lease."""

    def __init__(self, message, holder=None):
        super().__init__(message)
        self.code = "SOLIDWORKS_BUSY"
        self.holder = copy.deepcopy(holder) if isinstance(holder, dict) else None


def default_lease_path():
    """Return the default build lease file path under STATE_ROOT."""
    return Path(settings.STATE_ROOT) / DEFAULT_LEASE_FILENAME


def _pid_is_alive(pid):
    """Return True when OS process ``pid`` is currently alive (Windows & POSIX)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.GetLastError() == 5  # ERROR_ACCESS_DENIED => alive
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


pid_is_alive = _pid_is_alive


def _iso_from_epoch(epoch_seconds):
    return datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc).isoformat()


def _parse_timestamp(value):
    """Parse an ISO-8601 string or numeric Unix epoch into epoch float, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if val == val and abs(val) != float("inf") else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _open_flags_exclusive():
    return os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)


def _atomic_create_json_file(path, payload):
    """Atomically create ``path`` via O_CREAT|O_EXCL and write JSON payload."""
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(str(path), _open_flags_exclusive(), 0o644)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        try:
            os.fsync(fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        _unlink_quiet(path)
        raise
    else:
        os.close(fd)


def _unlink_quiet(path):
    """Unlink ``path`` tolerating missing files and transient Windows sharing locks."""
    target = Path(path)
    for attempt in range(_UNLINK_RETRY_ATTEMPTS):
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == _UNLINK_RETRY_ATTEMPTS - 1:
                return False
            time.sleep(_UNLINK_RETRY_SLEEP_SECONDS)
        except OSError:
            return False
    return False


def _replace_with_retry(temp, target):
    for attempt in range(_UNLINK_RETRY_ATTEMPTS):
        try:
            os.replace(str(temp), str(target))
            return
        except PermissionError:
            if attempt == _UNLINK_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_UNLINK_RETRY_SLEEP_SECONDS)


def _read_lease_file(path):
    """Read lease JSON and mtime.

    Returns a 3-tuple ``(status, payload, mtime)`` where ``status`` is one of:
    - ``"missing"``: file does not exist
    - ``"busy_read"``: transient sharing/permission read error (retry on next tick)
    - ``"corrupt"``: file exists but is empty or invalid JSON
    - ``"ok"``: file parsed into a JSON dict
    """
    target = Path(path)
    try:
        stat = target.stat()
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing", None, None
    except PermissionError:
        return "busy_read", None, None
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return "missing", None, None
        return "busy_read", None, None

    if not raw.strip():
        return "corrupt", None, stat.st_mtime
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return "corrupt", None, stat.st_mtime
    if not isinstance(parsed, dict):
        return "corrupt", None, stat.st_mtime
    return "ok", parsed, stat.st_mtime


def _assess_staleness(status, payload, mtime, *, now_ts, stale_after_s, pid_alive_fn):
    """Determine whether an existing lease file is stale.

    Returns ``(is_stale: bool, reason: str | None)``.
    """
    if status == "corrupt":
        grace = min(1.0, max(0.0, float(stale_after_s)))
        if mtime is not None and (now_ts - mtime) >= grace:
            return True, "corrupt"
        return False, None
    if status != "ok" or not isinstance(payload, dict):
        return False, None

    pid = payload.get("pid")
    if not pid_alive_fn(pid):
        return True, "dead_pid"

    expires_ts = _parse_timestamp(payload.get("expires_at"))
    if expires_ts is not None:
        if now_ts > expires_ts:
            return True, "expired"
        return False, None

    acquired_ts = _parse_timestamp(payload.get("acquired_at"))
    if acquired_ts is not None:
        if now_ts > acquired_ts + float(stale_after_s):
            return True, "expired"
        return False, None

    if mtime is not None and (now_ts - mtime) > float(stale_after_s):
        return True, "expired"
    return False, None


def inspect_lease(lease_path=None, *, pid_alive_fn=None, now_fn=None, stale_after_s=DEFAULT_STALE_AFTER_SECONDS):
    """Inspect the current build lease file without modifying it."""
    path = Path(lease_path) if lease_path is not None else default_lease_path()
    alive_fn = pid_alive_fn or _pid_is_alive
    now_ts = float((now_fn or time.time)())
    status, payload, mtime = _read_lease_file(path)
    if status == "missing":
        return None
    if status == "busy_read":
        return {"status": "busy_read", "path": str(path)}
    is_stale, reason = _assess_staleness(
        status, payload, mtime, now_ts=now_ts, stale_after_s=stale_after_s, pid_alive_fn=alive_fn
    )
    info = {
        "status": status,
        "path": str(path),
        "is_stale": is_stale,
        "stale_reason": reason,
        "holder": copy.deepcopy(payload) if isinstance(payload, dict) else None,
    }
    if isinstance(payload, dict):
        info["pid_alive"] = bool(alive_fn(payload.get("pid")))
        expires_ts = _parse_timestamp(payload.get("expires_at"))
        info["expired"] = bool(expires_ts is not None and now_ts > expires_ts)
    return info


class ExecutionLease:
    """Cross-process exclusive build lease backed by an atomic JSON lock file."""

    def __init__(
        self,
        lease_path=None,
        job_id="unknown",
        owner="dsh-orchestrator",
        timeout_s=DEFAULT_TIMEOUT_SECONDS,
        stale_after_s=DEFAULT_STALE_AFTER_SECONDS,
        poll_interval_s=DEFAULT_POLL_INTERVAL_SECONDS,
        pid_alive_fn=None,
        reentrant=True,
        now_fn=None,
    ):
        self.lease_path = Path(lease_path) if lease_path is not None else default_lease_path()
        self.job_id = str(job_id) if job_id is not None else "unknown"
        self.owner = str(owner) if owner is not None else "dsh-orchestrator"
        self.timeout_s = max(0.0, float(timeout_s))
        self.stale_after_s = max(0.0, float(stale_after_s))
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self._pid_alive_fn = pid_alive_fn or _pid_is_alive
        self.reentrant = bool(reentrant)
        self._now_fn = now_fn or time.time

        self.pid = os.getpid()
        self.lease_id = None
        self.payload = None
        self.reentered = False
        self.reclaimed_stale_count = 0

        self._acquired = False
        self._reentrant_child = False
        self._local_depth = 0
        self._active_key = None

    @property
    def acquired(self):
        return self._acquired

    @property
    def _reclaim_lock_path(self):
        return self.lease_path.with_name(self.lease_path.name + ".reclaim.lock")

    def _resolved_key(self):
        try:
            resolved = str(self.lease_path.resolve())
        except OSError:
            resolved = str(self.lease_path)
        return (resolved, self.job_id, self.pid, threading.get_ident())

    def _acquire_reclaim_guard(self, max_wait_s=0.5):
        """Acquire a short-lived sidecar lock serializing stale reclamation and safe release."""
        guard_path = self._reclaim_lock_path
        guard_path.parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        deadline = time.monotonic() + max(0.0, float(max_wait_s))

        while True:
            payload = {"token": token, "pid": self.pid, "at": float(time.time())}
            try:
                _atomic_create_json_file(guard_path, payload)
                return token
            except FileExistsError:
                status, existing, mtime = _read_lease_file(guard_path)
                stale_guard = False
                now_wall = float(time.time())
                if status == "ok" and isinstance(existing, dict):
                    gpid = existing.get("pid")
                    gat = _parse_timestamp(existing.get("at"))
                    if not self._pid_alive_fn(gpid):
                        stale_guard = True
                    elif gat is not None and (now_wall - gat) > _RECLAIM_LOCK_STALE_SECONDS:
                        stale_guard = True
                elif status == "corrupt" and mtime is not None and (now_wall - mtime) > 1.0:
                    stale_guard = True
                if stale_guard:
                    _unlink_quiet(guard_path)
                    continue
                if time.monotonic() >= deadline:
                    return None
                time.sleep(min(0.01, self.poll_interval_s))
            except OSError:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(min(0.01, self.poll_interval_s))

    def _release_reclaim_guard(self, token):
        if not token:
            return
        guard_path = self._reclaim_lock_path
        status, existing, _ = _read_lease_file(guard_path)
        if status == "ok" and isinstance(existing, dict) and existing.get("token") == token:
            _unlink_quiet(guard_path)

    def _try_reclaim_stale(self, expected_status, expected_lease_id, expected_mtime):
        """Safely remove a stale lease file without ever deleting a freshly acquired one."""
        token = self._acquire_reclaim_guard(max_wait_s=min(0.5, max(0.05, self.timeout_s or 0.2)))
        if not token:
            return False
        try:
            status, current, mtime = _read_lease_file(self.lease_path)
            if status == "missing":
                return True
            if status == "busy_read":
                return False

            now_ts = float(self._now_fn())
            is_stale, _ = _assess_staleness(
                status,
                current,
                mtime,
                now_ts=now_ts,
                stale_after_s=self.stale_after_s,
                pid_alive_fn=self._pid_alive_fn,
            )
            if not is_stale:
                return False

            # Ensure we are still looking at the exact stale file we observed.
            if expected_status == "ok" and expected_lease_id is not None:
                if status != "ok" or current.get("lease_id") != expected_lease_id:
                    return False
            elif expected_status == "corrupt":
                if status != "corrupt":
                    return False
                if expected_mtime is not None and mtime is not None and abs(mtime - expected_mtime) > 1e-3:
                    return False

            removed = _unlink_quiet(self.lease_path)
            if removed:
                self.reclaimed_stale_count += 1
            return removed or not self.lease_path.exists()
        finally:
            self._release_reclaim_guard(token)

    def _try_reenter(self):
        """Reuse an already-held lease for the same (path, job_id, pid, thread)."""
        if not self.reentrant:
            return False
        key = self._resolved_key()
        with _ACTIVE_LEASES_LOCK:
            entry = _ACTIVE_LEASES.get(key)
            if not entry:
                return False
            status, current, _ = _read_lease_file(self.lease_path)
            if status != "ok" or current.get("lease_id") != entry["lease_id"]:
                return False
            entry["depth"] += 1
            if self._local_depth == 0:
                self._reentrant_child = True
                self.reentered = True
            self._local_depth += 1
            self._active_key = key
            self.lease_id = entry["lease_id"]
            self.payload = copy.deepcopy(entry["payload"])
            self._acquired = True
            return True

    def _busy_error(self, holder):
        if isinstance(holder, dict):
            job_id = holder.get("job_id") or "unknown"
            pid = holder.get("pid")
            owner = holder.get("owner") or "unknown"
            expires_at = holder.get("expires_at") or "unknown"
            msg = (
                "SOLIDWORKS_BUSY: SolidWorks build lease is currently held by "
                "job_id=%s (pid=%s, owner=%s, expires_at=%s). "
                "Wait for the active build to finish and retry shortly."
                % (job_id, pid, owner, expires_at)
            )
        else:
            msg = (
                "SOLIDWORKS_BUSY: SolidWorks build lease at %s is currently held by "
                "another active session. Wait briefly and retry shortly."
                % self.lease_path
            )
        return ExecutionLeaseBusy(msg, holder=holder)

    def acquire(self):
        """Acquire the build lease, waiting up to ``timeout_s`` or raising ``ExecutionLeaseBusy``."""
        if self._try_reenter():
            return self

        self.lease_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_s
        last_holder = None
        just_reclaimed = False

        while True:
            now_ts = float(self._now_fn())
            lease_id = uuid.uuid4().hex
            payload = {
                "lease_id": lease_id,
                "job_id": self.job_id,
                "pid": self.pid,
                "owner": self.owner,
                "acquired_at": _iso_from_epoch(now_ts),
                "expires_at": _iso_from_epoch(now_ts + self.stale_after_s),
            }
            try:
                _atomic_create_json_file(self.lease_path, payload)
                key = self._resolved_key()
                with _ACTIVE_LEASES_LOCK:
                    _ACTIVE_LEASES[key] = {
                        "lease_id": lease_id,
                        "depth": 1,
                        "payload": copy.deepcopy(payload),
                    }
                self.lease_id = lease_id
                self.payload = payload
                self._active_key = key
                self._acquired = True
                self._reentrant_child = False
                self.reentered = False
                self._local_depth = 1
                return self
            except FileExistsError:
                pass

            status, current, mtime = _read_lease_file(self.lease_path)
            if status == "missing":
                just_reclaimed = False
                continue

            if status == "ok":
                last_holder = current

            check_now_ts = float(self._now_fn())
            is_stale, _ = _assess_staleness(
                status,
                current,
                mtime,
                now_ts=check_now_ts,
                stale_after_s=self.stale_after_s,
                pid_alive_fn=self._pid_alive_fn,
            )
            if is_stale:
                reclaimed = self._try_reclaim_stale(
                    expected_status=status,
                    expected_lease_id=(current.get("lease_id") if isinstance(current, dict) else None),
                    expected_mtime=mtime,
                )
                if reclaimed:
                    just_reclaimed = True
                    continue

            now_mono = time.monotonic()
            if now_mono >= deadline and not just_reclaimed:
                raise self._busy_error(last_holder)
            just_reclaimed = False
            remaining = deadline - now_mono
            if remaining <= 0:
                raise self._busy_error(last_holder)
            time.sleep(min(self.poll_interval_s, remaining))

    def renew(self, extra_seconds=None):
        """Extend ``expires_at`` if this instance still owns the on-disk lease."""
        if not self._acquired or not self.lease_id:
            raise RuntimeError("Cannot renew an unacquired ExecutionLease")
        extend = self.stale_after_s if extra_seconds is None else max(0.0, float(extra_seconds))
        token = self._acquire_reclaim_guard(max_wait_s=1.0)
        if not token:
            raise RuntimeError("Could not acquire lease guard for renewal")
        try:
            status, current, _ = _read_lease_file(self.lease_path)
            if status != "ok" or current.get("lease_id") != self.lease_id:
                raise RuntimeError("Lease ownership lost before renewal")
            now_ts = float(self._now_fn())
            updated = dict(current)
            updated["expires_at"] = _iso_from_epoch(now_ts + extend)
            temp = self.lease_path.with_name(
                "%s.%s.%s.tmp" % (self.lease_path.name, self.pid, uuid.uuid4().hex)
            )
            try:
                temp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
                _replace_with_retry(temp, self.lease_path)
            finally:
                _unlink_quiet(temp)
            self.payload = updated
            if self._active_key is not None:
                with _ACTIVE_LEASES_LOCK:
                    entry = _ACTIVE_LEASES.get(self._active_key)
                    if entry and entry.get("lease_id") == self.lease_id:
                        entry["payload"] = copy.deepcopy(updated)
            return copy.deepcopy(updated)
        finally:
            self._release_reclaim_guard(token)

    def release(self):
        """Release the lease safely; never removes a lock belonging to another lease_id."""
        if not self._acquired or self._local_depth <= 0:
            return False

        self._local_depth -= 1
        should_unlink = False
        lease_id_to_release = self.lease_id

        with _ACTIVE_LEASES_LOCK:
            entry = _ACTIVE_LEASES.get(self._active_key) if self._active_key is not None else None
            if entry and entry.get("lease_id") == lease_id_to_release:
                entry["depth"] -= 1
                if entry["depth"] <= 0:
                    _ACTIVE_LEASES.pop(self._active_key, None)
                    should_unlink = True
            elif self._local_depth == 0 and not self._reentrant_child:
                should_unlink = True

        if self._local_depth == 0:
            self._acquired = False
            self._reentrant_child = False

        if not should_unlink:
            return True

        token = self._acquire_reclaim_guard(max_wait_s=1.0)
        try:
            for _ in range(_UNLINK_RETRY_ATTEMPTS):
                status, current, _ = _read_lease_file(self.lease_path)
                if status == "busy_read":
                    time.sleep(_UNLINK_RETRY_SLEEP_SECONDS)
                    continue
                if status == "ok" and isinstance(current, dict) and current.get("lease_id") == lease_id_to_release:
                    return _unlink_quiet(self.lease_path)
                return False
            return False
        finally:
            self._release_reclaim_guard(token)

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


__all__ = [
    "DEFAULT_LEASE_FILENAME",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_STALE_AFTER_SECONDS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ExecutionLease",
    "ExecutionLeaseBusy",
    "_pid_is_alive",
    "default_lease_path",
    "inspect_lease",
    "pid_is_alive",
]
