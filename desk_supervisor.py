import json
import os
import subprocess
import sys
import time
import warnings
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

warnings.filterwarnings("ignore")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

try:
    from importlib import import_module
    import_module("dotenv").load_dotenv()
except ImportError:
    pass

from desk_config import STRATEGY_CONFIG


def _get_ist_tz():
    try:
        return ZoneInfo("Asia/Kolkata")
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


BASE_DIR = Path(__file__).resolve().parent
IST = _get_ist_tz()
LIVE_STATE_FILE = BASE_DIR / "active_live_trade.json"
PAPER_STATE_FILE = BASE_DIR / "active_paper_trade.json"
EXECUTOR_RUN_TRACKER = BASE_DIR / "executor_daily_run.json"
HOLIDAYS_FILE = BASE_DIR / "nse_holidays.txt"
MONITOR_LOCK_FILE = BASE_DIR / "position_monitor.lock"
EXECUTOR_SCRIPT = BASE_DIR / "dhan_live_executor.py"
MONITOR_SCRIPT = BASE_DIR / "dhan_position_manager.py"

DEFAULT_2026_NSE_HOLIDAYS = [
    "2026-01-15",
    "2026-01-26",
    "2026-03-03",
    "2026-03-26",
    "2026-03-31",
    "2026-04-03",
    "2026-04-14",
    "2026-05-01",
    "2026-05-28",
    "2026-06-26",
    "2026-09-14",
    "2026-10-02",
    "2026-10-20",
    "2026-11-10",
    "2026-11-24",
    "2026-12-25",
]


def _safe_int(val, default=0):
    if val is None:
        return default
    try:
        return int(float(val))
    except Exception:
        return default


def now_ist():
    return datetime.now(IST)


def _pid_is_running(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == STILL_ACTIVE)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_monitor_lock_alive():
    if not MONITOR_LOCK_FILE.exists():
        return False
    try:
        with open(MONITOR_LOCK_FILE, "r", encoding="utf-8") as f:
            pid = _safe_int(f.read().strip(), -1)
        return pid > 0 and _pid_is_running(pid)
    except Exception:
        return False


def _load_holidays():
    holidays = set()
    src = HOLIDAYS_FILE if HOLIDAYS_FILE.exists() else None
    if src:
        try:
            with open(src, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.split("#", 1)[0].strip()
                    if line:
                        holidays.add(date.fromisoformat(line[:10]))
            return holidays
        except Exception:
            pass
    for d_str in DEFAULT_2026_NSE_HOLIDAYS:
        holidays.add(date.fromisoformat(d_str))
    return holidays


def _read_today_state(path):
    if not path.exists():
        return {}
    today_str = now_ist().strftime("%Y-%m-%d")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        return data if data.get("date") == today_str else {}
    except Exception:
        return {}


def _read_exec_tracker():
    if not EXECUTOR_RUN_TRACKER.exists():
        return {}
    try:
        with open(EXECUTOR_RUN_TRACKER, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _write_exec_tracker(today_str, crash_retries, completed_cleanly):
    tmp = EXECUTOR_RUN_TRACKER.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(
            {
                "date": today_str,
                "crash_retries": crash_retries,
                "completed_cleanly": completed_cleanly,
                "updated_at": now_ist().isoformat(),
            },
            f,
            indent=2,
        )
    os.replace(tmp, EXECUTOR_RUN_TRACKER)


def _is_stale_entering(state, min_age_sec=180):
    if str(state.get("status") or "").upper() != "ENTERING":
        return False
    updated_raw = state.get("updated_at")
    if not updated_raw:
        return True
    try:
        dt = datetime.fromisoformat(str(updated_raw))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return (now_ist() - dt).total_seconds() >= min_age_sec
    except Exception:
        return True


def _run_child(script_path, log_name):
    log_file = BASE_DIR / log_name
    with open(log_file, "a", encoding="utf-8", buffering=1) as fp:
        proc = subprocess.Popen(
            [sys.executable, str(script_path)],
            cwd=str(BASE_DIR),
            stdout=fp,
            stderr=fp,
        )
        return proc.wait()


def supervise(target="both", poll_sec=30, max_restarts_per_hour=10, max_exec_crash_retries=2):
    monitor_restart_times = []
    halt_monitor_today = False
    hard_stop_hhmm = STRATEGY_CONFIG.get("monitor_hard_stop_hhmm", "15:30")
    entry_start_hhmm = STRATEGY_CONFIG.get("entry_start_hhmm", "09:15")
    entry_cutoff_hhmm = STRATEGY_CONFIG.get("entry_cutoff_hhmm", "15:05")
    holidays = _load_holidays()

    print(
        f"[SUPERVISOR STARTED] target={target} | cwd={BASE_DIR} | "
        f"entry={entry_start_hhmm}-{entry_cutoff_hhmm} | hard_stop={hard_stop_hhmm}"
    )

    while True:
        now = now_ist()
        today_str = now.strftime("%Y-%m-%d")
        hhmm = now.strftime("%H:%M")
        today_compact = now.strftime("%Y%m%d")

        if now.weekday() < 5 and now.date() not in holidays and entry_start_hhmm <= hhmm <= hard_stop_hhmm:
            live_mode = os.getenv("LIVE_TRADING", "False").lower() == "true"
            state = _read_today_state(LIVE_STATE_FILE if live_mode else PAPER_STATE_FILE)
            status = str(state.get("status") or "").upper()

            tracker = _read_exec_tracker()
            if tracker.get("date") != today_str:
                tracker = {"date": today_str, "crash_retries": 0, "completed_cleanly": False}
                halt_monitor_today = False
                monitor_restart_times.clear()

            in_entry_window = entry_start_hhmm <= hhmm <= entry_cutoff_hhmm
            can_run_executor = (
                target in {"executor", "both"}
                and in_entry_window
                and not state
                and not tracker.get("completed_cleanly")
                and _safe_int(tracker.get("crash_retries"), 0) <= max_exec_crash_retries
            )

            if can_run_executor:
                rc = _run_child(EXECUTOR_SCRIPT, f"supervisor_executor_{today_compact}.log")
                print(f"[{now.strftime('%H:%M:%S')} IST] Executor exited with code {rc}.")
                if rc == 0:
                    _write_exec_tracker(today_str, _safe_int(tracker.get("crash_retries"), 0), True)
                else:
                    retries = _safe_int(tracker.get("crash_retries"), 0) + 1
                    _write_exec_tracker(today_str, retries, False)
                    print(
                        f"[EXECUTOR CRASH/ABORT] Exit code {rc} (retry {retries}/{max_exec_crash_retries})."
                    )

            need_monitor = False
            if status in {"OPEN", "UNWIND_FAILED"}:
                need_monitor = True
            elif status == "ENTERING" and _is_stale_entering(state, min_age_sec=180):
                print(f"[{now.strftime('%H:%M:%S')} IST] ENTERING state stuck >=180s; launching monitor for recovery.")
                need_monitor = True

            if target in {"monitor", "both"} and need_monitor and not halt_monitor_today:
                if _is_monitor_lock_alive():
                    time.sleep(poll_sec)
                    continue
                cutoff = time.time() - 3600
                monitor_restart_times = [t for t in monitor_restart_times if t >= cutoff]
                if len(monitor_restart_times) >= max_restarts_per_hour:
                    print(
                        f"!!! [SUPERVISOR PAUSE] Hit {max_restarts_per_hour} monitor restarts/hr; "
                        f"backing off 120s — check logs/token/positions !!!"
                    )
                    time.sleep(120)
                    continue
                monitor_restart_times.append(time.time())
                rc = _run_child(MONITOR_SCRIPT, f"monitor_{today_compact}.log")
                print(f"[{now.strftime('%H:%M:%S')} IST] Monitor exited with code {rc}.")
                if rc in {2, 3}:
                    halt_monitor_today = True
                    reason_msg = (
                        "open legs at hard stop (code 2)"
                        if rc == 2
                        else "empty EOD / no tracked legs (code 3)"
                    )
                    print(
                        f"[SUPERVISOR HALT MONITOR] Monitor exited with code {rc} ({reason_msg}). "
                        f"No further restarts today."
                    )
                    time.sleep(poll_sec)
                    continue
                time.sleep(3)
                continue

        time.sleep(poll_sec)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"
    supervise(target=mode)