import atexit
import csv
from importlib import import_module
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

import pandas as pd
import yfinance as yf

try:
    load_dotenv = import_module("dotenv").load_dotenv
    load_dotenv()
except ImportError:
    pass

from dhanhq import DhanContext, dhanhq

try:
    RandomForestRegressor = import_module("sklearn.ensemble").RandomForestRegressor
except ImportError:
    RandomForestRegressor = None

from desk_config import (
    DEFAULT_LOT_SIZE,
    DEFAULT_STRIKE_STEP,
    STRATEGY_CONFIG,
)
from desk_options_backtester import RegimeFeatureEngine


def _get_ist_tz():
    try:
        return ZoneInfo("Asia/Kolkata")
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


BASE_DIR = Path(__file__).resolve().parent
IST = _get_ist_tz()
CLIENT_ID = os.getenv("DHAN_CLIENT_ID")
ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN")
LIVE_MODE = os.getenv("LIVE_TRADING", "False").lower() == "true"
PAPER_SLIPPAGE_PTS = float(os.getenv("PAPER_SLIPPAGE_PTS", "0.5"))
AUTO_START_MONITOR = os.getenv("AUTO_START_MONITOR", "True").lower() == "true"
LOG_RAW_DHAN_ORDERS = os.getenv("LOG_RAW_DHAN_ORDERS", "True").lower() == "true"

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

HOLIDAYS_FILE = BASE_DIR / "nse_holidays.txt"
PAPER_STATE_FILE = BASE_DIR / "active_paper_trade.json"
LIVE_STATE_FILE = BASE_DIR / "active_live_trade.json"
NO_TRADE_LOG_CSV = BASE_DIR / "no_trade_log.csv"
EXECUTOR_LOCK_FILE = BASE_DIR / "executor.lock"
MONITOR_LOCK_FILE = BASE_DIR / "position_monitor.lock"
POSITION_MANAGER_SCRIPT = BASE_DIR / "dhan_position_manager.py"

dhan = dhanhq(DhanContext(CLIENT_ID, ACCESS_TOKEN))


def _safe_int(val, default=0):
    if val is None:
        return default
    try:
        return int(float(val))
    except Exception:
        return default


def _safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        out = float(val)
        return default if pd.isna(out) else out
    except Exception:
        return default


def now_ist():
    return datetime.now(IST)


def _save_json_atomic(path, payload):
    target = Path(path)
    doc = dict(payload)
    doc["updated_at"] = now_ist().isoformat()
    tmp_path = target.with_suffix(f"{target.suffix}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    os.replace(tmp_path, target)


def _touch_entering_state(state_file, base_state, recorded_legs):
    if LIVE_MODE and state_file and base_state is not None:
        _save_json_atomic(state_file, dict(base_state, status="ENTERING", legs=list(recorded_legs)))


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


def acquire_executor_lock(lock_path=EXECUTOR_LOCK_FILE):
    lp = Path(lock_path)
    for _ in range(2):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("utf-8"))
            os.close(fd)
            return True
        except FileExistsError:
            try:
                with open(lp, "r", encoding="utf-8") as f:
                    owner_pid = _safe_int(f.read().strip(), -1)
            except Exception:
                owner_pid = -1
            if owner_pid > 0 and _pid_is_running(owner_pid):
                print(f"[EXECUTOR LOCK] Another executor instance (PID={owner_pid}) is already running. Exiting.")
                return False
            try:
                os.remove(lp)
            except OSError:
                return False
        except Exception as exc:
            print(f"[EXECUTOR LOCK WARN] Could not acquire {lp}: {exc}")
            return False
    return False


def release_executor_lock(lock_path=EXECUTOR_LOCK_FILE):
    lp = Path(lock_path)
    try:
        if lp.exists():
            with open(lp, "r", encoding="utf-8") as f:
                owner_pid = _safe_int(f.read().strip(), -1)
            if owner_pid in {-1, os.getpid()}:
                os.remove(lp)
    except Exception:
        pass


def _is_monitor_already_alive():
    if not MONITOR_LOCK_FILE.exists():
        return False
    try:
        with open(MONITOR_LOCK_FILE, "r", encoding="utf-8") as f:
            pid = _safe_int(f.read().strip(), -1)
        return pid > 0 and _pid_is_running(pid)
    except Exception:
        return False


def load_nse_holidays(ref_year=None, path=HOLIDAYS_FILE):
    holiday_path = Path(path)
    if not holiday_path.exists():
        with open(holiday_path, "w", encoding="utf-8") as f:
            f.write("# NSE Trading Holidays (YYYY-MM-DD per line)\n")
            for d_str in DEFAULT_2026_NSE_HOLIDAYS:
                f.write(f"{d_str}\n")

    holiday_dates = set()
    years_present = set()
    try:
        with open(holiday_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.split("#", 1)[0].strip()
                if not line:
                    continue
                parsed = date.fromisoformat(line[:10])
                holiday_dates.add(parsed)
                years_present.add(parsed.year)
    except Exception as exc:
        print(f"!!! [HOLIDAY CALENDAR ERROR] Failed reading {holiday_path}: {exc} !!!")

    missing_year = ref_year is not None and ref_year not in years_present
    if missing_year:
        print(
            f"!!! [HOLIDAY CALENDAR WARNING] No holiday entries found for year {ref_year} in {holiday_path}! "
            f"Update {holiday_path} for {ref_year} so holiday/trading-day checks stay accurate !!!"
        )
    return holiday_dates, missing_year


def is_nse_trading_day(d, holidays):
    return d.weekday() < 5 and d not in holidays


def expected_previous_trading_day(today_date, holidays):
    cursor = today_date - timedelta(days=1)
    while not is_nse_trading_day(cursor, holidays):
        cursor -= timedelta(days=1)
    return cursor


def log_no_trade_skip(date_str, time_str, mode, reason, spot=None, details=""):
    file_exists = NO_TRADE_LOG_CSV.exists()
    with open(NO_TRADE_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["Date", "Time", "Mode", "Reason", "Spot", "Details"])
        writer.writerow([
            date_str,
            time_str,
            mode,
            reason,
            "" if spot is None else round(float(spot), 2),
            details,
        ])


def is_entry_window_open(now, holidays):
    d = now.date()
    if now.weekday() >= 5:
        return False, "WEEKEND", "Weekend (Saturday/Sunday) — Market Closed"
    if d in holidays:
        return False, "NSE_HOLIDAY", f"NSE Market Holiday ({d.isoformat()})"
    hhmm = now.strftime("%H:%M")
    start_hhmm = STRATEGY_CONFIG["entry_start_hhmm"]
    cutoff_hhmm = STRATEGY_CONFIG["entry_cutoff_hhmm"]
    if hhmm < start_hhmm or hhmm > cutoff_hhmm:
        return False, "OUTSIDE_WINDOW", f"Outside safe entry window {start_hhmm}-{cutoff_hhmm} IST (current: {hhmm})"
    return True, "OK", "OK"


def get_india_vix_prev_close(today_date):
    try:
        vix_df = yf.download("^INDIAVIX", period="10d", interval="1d", progress=False)
        if isinstance(vix_df.columns, pd.MultiIndex):
            vix_df.columns = vix_df.columns.get_level_values(0)
        vix_comp = vix_df[vix_df.index.date < today_date]
        if not vix_comp.empty:
            return round(_safe_float(vix_comp["Close"].iloc[-1]), 2)
    except Exception:
        pass
    return "NA"


def load_dhan_nifty_instruments(ref_date):
    url = "https://images.dhan.co/api-data/api-scrip-master.csv"
    df = pd.read_csv(url, low_memory=False)
    nifty_opts = df[
        (df["SEM_EXM_EXCH_ID"] == "NSE") &
        (df["SEM_INSTRUMENT_NAME"] == "OPTIDX") &
        (df["SEM_TRADING_SYMBOL"].str.startswith("NIFTY-"))
    ].copy()
    nifty_opts["SEM_EXPIRY_DATE"] = pd.to_datetime(nifty_opts["SEM_EXPIRY_DATE"]).dt.normalize()
    ref_ts = pd.Timestamp(ref_date).normalize()
    valid_expiries = nifty_opts[nifty_opts["SEM_EXPIRY_DATE"] >= ref_ts]["SEM_EXPIRY_DATE"]
    if valid_expiries.empty:
        return pd.DataFrame(), None
    nearest_expiry = valid_expiries.min()
    return nifty_opts[nifty_opts["SEM_EXPIRY_DATE"] == nearest_expiry], nearest_expiry


def get_security_id(chain_df, strike, opt_type):
    if chain_df.empty:
        return None, DEFAULT_LOT_SIZE
    row = chain_df[
        (chain_df["SEM_STRIKE_PRICE"].astype(float) == float(strike)) &
        (chain_df["SEM_OPTION_TYPE"] == opt_type)
    ]
    if row.empty:
        return None, DEFAULT_LOT_SIZE
    first = row.iloc[0]
    lot_col = next((c for c in ["SEM_LOT_UNITS", "SEM_LOT_SIZE", "LOT_SIZE"] if c in chain_df.columns), None)
    lot_size = _safe_int(first[lot_col], DEFAULT_LOT_SIZE) if lot_col and pd.notna(first[lot_col]) else DEFAULT_LOT_SIZE
    return str(first["SEM_SMST_SECURITY_ID"]), lot_size


def get_live_nifty_spot():
    try:
        time.sleep(1.1)
        resp = dhan.quote_data(securities={"IDX_I": [13]})
        if resp.get("status") == "success":
            spot = _safe_float(
                resp.get("data", {}).get("data", {}).get("IDX_I", {}).get("13", {}).get("last_price"),
                0.0,
            )
            if spot > 0:
                return spot
    except Exception as exc:
        print(f"[SPOT ERROR] Dhan spot fetch failed: {exc}")
    return None


def get_option_ltp(sec_id):
    for _ in range(3):
        try:
            time.sleep(1.1)
            resp = dhan.quote_data(securities={"NSE_FNO": [int(sec_id)]})
            if resp.get("status") == "success":
                ltp = _safe_float(
                    resp.get("data", {}).get("data", {}).get("NSE_FNO", {}).get(str(sec_id), {}).get("last_price"),
                    0.0,
                )
                if ltp > 0:
                    return ltp
        except Exception:
            pass
    return None


def apply_paper_slippage(raw_price, side, is_entry):
    if is_entry:
        adj = PAPER_SLIPPAGE_PTS if side == "BUY" else -PAPER_SLIPPAGE_PTS
    else:
        adj = -PAPER_SLIPPAGE_PTS if side == "BUY" else PAPER_SLIPPAGE_PTS
    return round(max(0.05, float(raw_price) + adj), 2)


def compute_strategy_risk_and_targets(strategy_name, unit_legs, risk_budget, step=DEFAULT_STRIKE_STEP):
    if not unit_legs:
        return None
    lot_size = _safe_int(unit_legs[0].get("lot_size"), DEFAULT_LOT_SIZE)
    ltp_by_sec = {}
    for leg in unit_legs:
        ltp = get_option_ltp(leg["sec_id"])
        if ltp is None or ltp <= 0:
            return None
        ltp_by_sec[leg["sec_id"]] = ltp

    buy_pts = sum(ltp_by_sec[l["sec_id"]] for l in unit_legs if l["side"] == "BUY")
    sell_pts = sum(ltp_by_sec[l["sec_id"]] for l in unit_legs if l["side"] == "SELL")
    net_debit_pts = max(0.0, buy_pts - sell_pts)
    net_credit_pts = max(0.0, sell_pts - buy_pts)

    is_credit = strategy_name.startswith("SELL:")
    if is_credit:
        wing_width_pts = float(2 * step)
        effective_credit_pts = max(net_credit_pts, 4.0)
        max_loss_pts = max(wing_width_pts - net_credit_pts, 15.0)
        max_loss_per_lot = max_loss_pts * lot_size
        lots = int(risk_budget // max_loss_per_lot)
        if lots < 1:
            return {
                "lots": 0,
                "max_loss_per_lot": round(max_loss_per_lot, 2),
                "ltp_by_sec": ltp_by_sec,
            }
        credit_based_sl = -round(effective_credit_pts * 0.75 * lot_size * lots, 2)
        sl_inr = max(credit_based_sl, -min(1500.0, float(risk_budget)), -float(risk_budget))
        target_inr = max(800.0, round(effective_credit_pts * 0.65 * lot_size * lots, 2))
    else:
        effective_debit_pts = max(net_debit_pts, 10.0)
        max_loss_per_lot = effective_debit_pts * lot_size
        lots = int(risk_budget // max_loss_per_lot)
        if lots < 1:
            return {
                "lots": 0,
                "max_loss_per_lot": round(max_loss_per_lot, 2),
                "ltp_by_sec": ltp_by_sec,
            }
        if "Straddle" in strategy_name:
            sl_frac, tgt_frac = 0.25, 0.60
        elif "Deep ITM Put" in strategy_name:
            sl_frac, tgt_frac = 0.30, 0.65
        else:
            sl_frac, tgt_frac = 0.45, 0.75
        raw_sl = -round(effective_debit_pts * sl_frac * lot_size * lots, 2)
        sl_inr = max(min(raw_sl, -1200.0), -round(risk_budget, 2))
        target_inr = max(1000.0, round(effective_debit_pts * tgt_frac * lot_size * lots, 2))

    risk_ratio = round((lots * max_loss_per_lot) / max(risk_budget, 1.0), 2)
    return {
        "lots": lots,
        "lot_size": lot_size,
        "max_loss_per_lot": round(max_loss_per_lot, 2),
        "risk_ratio": risk_ratio,
        "sl_inr": round(sl_inr, 2),
        "target_inr": round(target_inr, 2),
        "ltp_by_sec": ltp_by_sec,
    }


def _fetch_order_record(order_id):
    try:
        orders_resp = dhan.get_order_list()
        if orders_resp.get("status") == "success" and isinstance(orders_resp.get("data"), list):
            for o in orders_resp["data"]:
                oid = str(o.get("orderId") or o.get("order_id") or "")
                if oid == str(order_id):
                    if LOG_RAW_DHAN_ORDERS:
                        print(f"[RAW ORDER] {o}")
                    return o
    except Exception:
        pass
    return None


def _extract_filled_qty(order_record):
    if not order_record:
        return 0
    for key in ("filledQty", "filled_qty", "tradedQty", "traded_qty"):
        qty = _safe_int(order_record.get(key), 0)
        if qty > 0:
            return qty
    return 0


def wait_for_order_traded(order_id, timeout_sec=10, cancel_on_timeout=True):
    if not order_id:
        return False, 0
    deadline = time.time() + timeout_sec
    last_record = None
    while time.time() < deadline:
        time.sleep(0.8)
        rec = _fetch_order_record(order_id)
        if rec is not None:
            last_record = rec
            status = str(rec.get("orderStatus") or "").upper()
            f_qty = _extract_filled_qty(rec)
            if status == "TRADED":
                return True, max(f_qty, 1)
            if status in {"REJECTED", "CANCELLED", "EXPIRED"}:
                print(f"[ORDER TERMINAL] Order {order_id} ended with status: {status} (filled={f_qty})")
                return False, f_qty

    if cancel_on_timeout:
        print(f"[ORDER TIMEOUT] Cancelling unconfirmed order {order_id}...")
        try:
            dhan.cancel_order(order_id=str(order_id))
            time.sleep(1.5)
        except Exception as exc:
            print(f"[CANCEL WARN] Cancel call error for {order_id}: {exc}")
        final_rec = _fetch_order_record(order_id) or last_record
        status = str((final_rec or {}).get("orderStatus") or "").upper()
        f_qty = _extract_filled_qty(final_rec)
        if status == "TRADED":
            print(f"[LATE FILL] Order {order_id} filled before cancel.")
            return True, max(f_qty, 1)
        if f_qty > 0:
            print(f"[PARTIAL ORPHAN] Order {order_id} has {f_qty} filled qty after cancel; queuing for unwind.")
        return False, f_qty

    return False, _extract_filled_qty(last_record)


def _verify_positions_flat(sec_ids, checks=3, interval_sec=1.5):
    if not sec_ids:
        return True
    for attempt in range(1, checks + 1):
        try:
            pos_resp = dhan.get_positions()
            if pos_resp.get("status") != "success" or not isinstance(pos_resp.get("data"), list):
                print(f"[VERIFY FLAT #{attempt}/{checks}] Positions API non-success: {pos_resp}")
                if attempt < checks:
                    time.sleep(interval_sec)
                continue
            non_flat = []
            for p in pos_resp["data"]:
                if (
                    p.get("exchangeSegment") == "NSE_FNO"
                    and p.get("productType") == "INTRADAY"
                    and str(p.get("securityId")) in sec_ids
                    and _safe_int(p.get("netQty"), 0) != 0
                ):
                    non_flat.append(p)
            if non_flat:
                print(f"[VERIFY FLAT #{attempt}/{checks}] Non-zero positions found: {non_flat}")
                if attempt < checks:
                    time.sleep(interval_sec)
                continue
        except Exception as exc:
            print(f"[VERIFY FLAT #{attempt}/{checks}] Exception: {exc}")
            if attempt < checks:
                time.sleep(interval_sec)
            continue
        return True
    return False


def unwind_traded_legs(filled_legs, extra_sec_ids=None, state_file=None, base_state=None, tag="APEX_UNWIND"):
    check_sec_ids = {str(x) for x in (extra_sec_ids or set()) if x}
    for leg in filled_legs or []:
        if leg.get("sec_id"):
            check_sec_ids.add(str(leg["sec_id"]))

    if filled_legs:
        print(f"[CLEANUP] Unwinding {len(filled_legs)} already-filled leg(s) (short legs first)...")
        ordered_unwind = sorted(filled_legs, key=lambda x: 0 if x["side"] == "SELL" else 1)

        for leg in ordered_unwind:
            _touch_entering_state(state_file, base_state, filled_legs)
            reverse_txn = dhan.SELL if leg["side"] == "BUY" else dhan.BUY
            try:
                resp = dhan.place_order(
                    security_id=leg["sec_id"],
                    exchange_segment=dhan.NSE_FNO,
                    transaction_type=reverse_txn,
                    quantity=leg["qty"],
                    order_type=dhan.MARKET,
                    product_type=dhan.INTRA,
                    price=0,
                    tag=tag
                )
                if LOG_RAW_DHAN_ORDERS:
                    print(f"[RAW UNWIND ORDER] {resp}")
                order_id = (resp.get("data") or {}).get("orderId") or resp.get("orderId")
                ok, _ = wait_for_order_traded(order_id, timeout_sec=10, cancel_on_timeout=True)
                _touch_entering_state(state_file, base_state, filled_legs)
                if resp.get("status") != "success" or not ok:
                    print(f"[UNWIND FAILED] Could not confirm unwind fill for {leg['symbol']}!")
                    if leg["side"] == "SELL":
                        print("[HALT UNWIND] Short leg still open — keeping protective long hedges untouched!")
                    _verify_positions_flat(check_sec_ids)
                    return False
            except Exception as exc:
                print(f"[UNWIND ERROR] Exception unwinding {leg['symbol']}: {exc}")
                if leg["side"] == "SELL":
                    print("[HALT UNWIND] Short leg exception — keeping protective long hedges untouched!")
                _verify_positions_flat(check_sec_ids)
                return False

    if not _verify_positions_flat(check_sec_ids):
        print(f"!!! [UNWIND VERIFY FAILED] Non-zero netQty detected on {sorted(check_sec_ids)} after entry failure !!!")
        return False
    return True


def resolve_legs(chain_df, leg_specs, lots):
    resolved = []
    for spec in leg_specs:
        sec_id, lot_size = get_security_id(chain_df, spec["strike"], spec["opt_type"])
        if not sec_id:
            print(f"[ABORT] Missing Security ID for NIFTY {spec['strike']} {spec['opt_type']}. No orders placed.")
            return None, lot_size
        resolved.append({
            "sec_id": sec_id,
            "lot_size": lot_size,
            "strike": spec["strike"],
            "opt_type": spec["opt_type"],
            "symbol": f"NIFTY {spec['strike']} {spec['opt_type']}",
            "side": spec["side"],
            "qty": lots * lot_size
        })
    return resolved, resolved[0]["lot_size"]


def execute_spread_legs(resolved_legs, recorded_legs, prefetched_ltps=None, state_file=None, base_state=None, tag="APEX_DESK"):
    ordered = sorted(resolved_legs, key=lambda x: 0 if x["side"] == "BUY" else 1)
    ltp_cache = prefetched_ltps or {}

    if not LIVE_MODE:
        for leg in ordered:
            ltp = ltp_cache.get(leg["sec_id"]) or get_option_ltp(leg["sec_id"])
            if ltp is None:
                print(f"[ABORT] Could not fetch valid live LTP for {leg['symbol']}. Paper trade aborted.")
                recorded_legs.clear()
                return "ABORTED"
            fill_price = apply_paper_slippage(ltp, leg["side"], is_entry=True)
            print(
                f"[PAPER ENTRY] {leg['side']} {leg['qty']} Qty | {leg['symbol']} "
                f"LTP ₹{ltp:.2f} -> Fill ₹{fill_price:.2f} (SecID: {leg['sec_id']})"
            )
            recorded_legs.append({
                "sec_id": leg["sec_id"],
                "lot_size": leg["lot_size"],
                "symbol": leg["symbol"],
                "side": leg["side"],
                "qty": leg["qty"],
                "raw_entry_ltp": ltp,
                "entry_price": fill_price
            })
        return "OK"

    attempted_sec_ids = set()
    for leg in ordered:
        attempted_sec_ids.add(str(leg["sec_id"]))
        _touch_entering_state(state_file, base_state, recorded_legs)
        txn_type = dhan.BUY if leg["side"] == "BUY" else dhan.SELL
        try:
            resp = dhan.place_order(
                security_id=leg["sec_id"],
                exchange_segment=dhan.NSE_FNO,
                transaction_type=txn_type,
                quantity=leg["qty"],
                order_type=dhan.MARKET,
                product_type=dhan.INTRA,
                price=0,
                tag=tag
            )
            print(f"[LIVE ORDER] {leg['side']} {leg['symbol']} ({leg['qty']}) -> {resp}")
            if resp.get("status") != "success":
                clean = unwind_traded_legs(
                    recorded_legs, extra_sec_ids=attempted_sec_ids, state_file=state_file, base_state=base_state
                )
                return "ABORTED" if clean else "UNWIND_FAILED"

            order_id = (resp.get("data") or {}).get("orderId") or resp.get("orderId")
            traded, filled_qty = wait_for_order_traded(order_id, timeout_sec=10, cancel_on_timeout=True)
            if filled_qty > 0:
                recorded_legs.append({
                    "sec_id": leg["sec_id"],
                    "lot_size": leg["lot_size"],
                    "symbol": leg["symbol"],
                    "side": leg["side"],
                    "qty": filled_qty if not traded else leg["qty"],
                    "order_id": order_id
                })
                _touch_entering_state(state_file, base_state, recorded_legs)
            if not traded:
                clean = unwind_traded_legs(
                    recorded_legs, extra_sec_ids=attempted_sec_ids, state_file=state_file, base_state=base_state
                )
                return "ABORTED" if clean else "UNWIND_FAILED"
        except Exception as exc:
            print(f"[HALT] Exception placing {leg['symbol']}: {exc}")
            clean = unwind_traded_legs(
                recorded_legs, extra_sec_ids=attempted_sec_ids, state_file=state_file, base_state=base_state
            )
            return "ABORTED" if clean else "UNWIND_FAILED"
    return "OK"


def launch_position_monitor_if_needed(date_str):
    if not AUTO_START_MONITOR:
        return
    if _is_monitor_already_alive():
        print("[MONITOR AUTO-START SKIP] Monitor lock PID is already running.")
        return
    if not POSITION_MANAGER_SCRIPT.exists():
        print(f"!!! [MONITOR AUTO-START WARN] {POSITION_MANAGER_SCRIPT} not found in workspace !!!")
        return
    log_path = BASE_DIR / f"monitor_{date_str.replace('-', '')}.log"
    try:
        log_fp = open(log_path, "a", encoding="utf-8", buffering=1)
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, str(POSITION_MANAGER_SCRIPT)],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=log_fp,
            start_new_session=(os.name != "nt"),
            creationflags=creation_flags,
        )
        log_fp.close()
        print(f"[MONITOR AUTO-STARTED] Launched {POSITION_MANAGER_SCRIPT.name} (PID={proc.pid}) -> {log_path}")
    except Exception as exc:
        print(f"!!! [MONITOR AUTO-START FAILED] Could not launch {POSITION_MANAGER_SCRIPT}: {exc} !!!")


def run_dhan_daily_desk(capital=500000, risk_pct=0.01, step=DEFAULT_STRIKE_STEP):
    if not acquire_executor_lock():
        return 0
    try:
        return _run_dhan_daily_desk_locked(capital=capital, risk_pct=risk_pct, step=step)
    finally:
        release_executor_lock()


def _run_dhan_daily_desk_locked(capital=500000, risk_pct=0.01, step=DEFAULT_STRIKE_STEP):
    now = now_ist()
    today_date = now.date()
    today_str = today_date.strftime("%Y-%m-%d")
    time_str = now.strftime("%H:%M:%S")
    mode_label = "LIVE" if LIVE_MODE else "PAPER"
    cfg = STRATEGY_CONFIG

    print("\n" + "=" * 64)
    print(f"   APEX OPTIONS DESK — DHAN EXECUTION ENGINE")
    print(f"   Mode: {'LIVE REAL MONEY' if LIVE_MODE else 'FULL PAPER TRADING'} | {now.strftime('%Y-%m-%d %H:%M IST')}")
    print("=" * 64)

    holidays, _ = load_nse_holidays(ref_year=today_date.year)

    market_ok, skip_code, reason = is_entry_window_open(now, holidays)
    if not market_ok:
        print(f"[SKIP] {reason}. Exiting cleanly.")
        log_no_trade_skip(today_str, time_str, mode_label, skip_code, details=reason)
        return 0

    state_file = LIVE_STATE_FILE if LIVE_MODE else PAPER_STATE_FILE
    if state_file.exists():
        with open(state_file, "r", encoding="utf-8") as f:
            existing = json.load(f)
        if existing.get("date") == today_str:
            existing_status = existing.get("status", "UNKNOWN")
            msg = f"Today's {mode_label} state already exists (status={existing_status}). Blocking duplicate run."
            print(f"[GUARDRAIL] {msg} Exiting.")
            log_no_trade_skip(today_str, time_str, mode_label, "ALREADY_TRADED", details=msg)
            return 0

    live_spot = get_live_nifty_spot()
    if live_spot is None:
        print("[ABORT] Live NIFTY spot unavailable. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "SPOT_UNAVAILABLE", details="Dhan spot fetch failed")
        return 1

    df_raw = yf.download("^NSEI", period="3y", interval="1d", progress=False)
    if isinstance(df_raw.columns, pd.MultiIndex):
        df_raw.columns = df_raw.columns.get_level_values(0)

    df_completed = df_raw[df_raw.index.date < today_date]
    if df_completed.empty:
        print("[ABORT] No completed prior NSE session in yfinance data. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "STALE_SPOT_DATA", spot=live_spot, details="Empty df_completed")
        return 1

    expected_prev_td = expected_previous_trading_day(today_date, holidays)
    last_bar_date = df_completed.index[-1].date()
    if last_bar_date != expected_prev_td:
        msg = (
            f"yfinance last bar {last_bar_date.isoformat()} != expected previous NSE trading day "
            f"{expected_prev_td.isoformat()}"
        )
        print(f"[ABORT] {msg}. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "STALE_SPOT_DATA", spot=live_spot, details=msg)
        return 1

    df = RegimeFeatureEngine.compute(df_completed)
    if df.empty:
        print("[ABORT] Feature engine returned empty dataframe. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "FEATURE_EMPTY", spot=live_spot)
        return 1

    feature_cols = ["ADX", "RSI", "MACD", "MOM_10", "ROC_5", "IVP", "BB_Width", "Dist_EMA20_ATR"]

    train_df = df.iloc[:-1].copy()
    target = (train_df["Close"].shift(-1) - train_df["Open"].shift(-1)).abs() / train_df["ATR"]
    valid = target.notna()
    if RandomForestRegressor is None:
        raise RuntimeError(
            "scikit-learn is required for the execution model. Install it in the active "
            "Python environment with: python -m pip install scikit-learn"
        )
    ml_model = RandomForestRegressor(n_estimators=150, max_depth=5, random_state=42)
    ml_model.fit(train_df.loc[valid, feature_cols], target[valid])

    prev_day = df.iloc[-1]
    atm = round(live_spot / step) * step
    ivp = _safe_float(prev_day["IVP"])
    adx = _safe_float(prev_day["ADX"])
    rsi = _safe_float(prev_day["RSI"])
    bb_width = round(_safe_float(prev_day["BB_Width"]), 4)
    ml_score = _safe_float(ml_model.predict(prev_day[feature_cols].values.reshape(1, -1))[0])
    india_vix = get_india_vix_prev_close(today_date)

    chain_df, expiry_dt = load_dhan_nifty_instruments(today_date)
    if expiry_dt is None or chain_df.empty:
        print("[ABORT] No valid NIFTY option expiry chain found. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "NO_EXPIRY_CHAIN", spot=live_spot)
        return 1

    dte = int((expiry_dt.normalize() - pd.Timestamp(today_date).normalize()).days)
    if dte <= 0:
        msg = f"Expiry DTE={dte} (expiry={expiry_dt.strftime('%Y-%m-%d')}) — skipping expiry day across all strategies."
        print(f"[SKIP] {msg}")
        log_no_trade_skip(today_str, time_str, mode_label, "EXPIRY_DAY_SKIP", spot=live_spot, details=msg)
        return 0

    _, lot_size = get_security_id(chain_df, atm, "CE")
    print(f"Live NIFTY Spot : {live_spot:,.2f} | ATM: {atm} | Expiry: {expiry_dt.strftime('%Y-%m-%d')} (DTE: {dte})")
    print(f"ADX: {adx:.1f} | RSI: {rsi:.1f} | IVP: {ivp:.1f}% | BB_Width: {bb_width:.4f} | ML: {ml_score:.2f} | Lot: {lot_size}")
    print("-" * 64)

    risk_budget = capital * risk_pct
    leg_specs = None
    strategy_name = None

    if prev_day["BB_Squeeze"] and ivp < cfg["straddle_ivp_max"] and ml_score > cfg["straddle_ml_min"]:
        strategy_name = "BUY: ATM Long Straddle (Squeeze)"
        leg_specs = [
            {"strike": atm, "opt_type": "CE", "side": "BUY"},
            {"strike": atm, "opt_type": "PE", "side": "BUY"},
        ]
    elif prev_day["EMA_20"] > prev_day["EMA_50"] > prev_day["SMA_200"] and adx > 22 and rsi > 52:
        if (
            ivp <= cfg["bull_call_ivp_max"]
            and cfg["bull_call_dist_min"] <= prev_day["Dist_EMA20_ATR"] <= cfg["bull_call_dist_max"]
            and ml_score > cfg["bull_call_ml_min"]
        ):
            strategy_name = "BUY: Bull Call Debit Spread"
            leg_specs = [
                {"strike": atm, "opt_type": "CE", "side": "BUY"},
                {"strike": atm + (2 * step), "opt_type": "CE", "side": "SELL"},
            ]
        else:
            strategy_name = "SELL: Bull Put Credit Spread"
            leg_specs = [
                {"strike": atm - (3 * step), "opt_type": "PE", "side": "BUY"},
                {"strike": atm - step, "opt_type": "PE", "side": "SELL"},
            ]
    elif prev_day["EMA_20"] < prev_day["EMA_50"] < prev_day["SMA_200"] and adx > 22 and rsi < 45:
        if ivp <= cfg["deep_itm_put_ivp_max"] and ml_score > cfg["deep_itm_put_ml_min"]:
            strategy_name = "BUY: Deep ITM Put (>0.70 Delta)"
            leg_specs = [
                {"strike": atm + (2 * step), "opt_type": "PE", "side": "BUY"},
            ]
        else:
            strategy_name = "SELL: Bear Call Credit Spread"
            leg_specs = [
                {"strike": atm + (3 * step), "opt_type": "CE", "side": "BUY"},
                {"strike": atm + step, "opt_type": "CE", "side": "SELL"},
            ]
    elif adx <= cfg["ic_adx_max"] and ivp >= cfg["ic_ivp_min"]:
        strategy_name = "SELL: Defined-Risk Iron Condor"
        leg_specs = [
            {"strike": atm + (4 * step), "opt_type": "CE", "side": "BUY"},
            {"strike": atm - (4 * step), "opt_type": "PE", "side": "BUY"},
            {"strike": atm + (2 * step), "opt_type": "CE", "side": "SELL"},
            {"strike": atm - (2 * step), "opt_type": "PE", "side": "SELL"},
        ]

    if not strategy_name or not leg_specs:
        msg = f"ADX={adx:.1f}, RSI={rsi:.1f}, IVP={ivp:.1f}%, DTE={dte}, BB_Squeeze={bool(prev_day['BB_Squeeze'])}, ML={ml_score:.2f}"
        print("SIGNAL: NO TRADE TODAY (Choppy / Low Edge — Capital Preserved)")
        log_no_trade_skip(today_str, time_str, mode_label, "NO_REGIME_MATCH", spot=live_spot, details=msg)
        print("=" * 64)
        return 0

    unit_legs, _ = resolve_legs(chain_df, leg_specs, lots=1)
    if not unit_legs:
        log_no_trade_skip(today_str, time_str, mode_label, "MISSING_SECURITY_ID", spot=live_spot, details=strategy_name)
        return 1

    sizing = compute_strategy_risk_and_targets(strategy_name, unit_legs, risk_budget, step=step)
    if sizing is None:
        print(f"[ABORT] Could not fetch live option quotes to size {strategy_name}. Exiting with code 1 for retry.")
        log_no_trade_skip(today_str, time_str, mode_label, "OPTION_QUOTE_UNAVAILABLE", spot=live_spot, details=strategy_name)
        return 1

    lots = sizing["lots"]
    if lots < 1:
        msg = (
            f"{strategy_name}: 1-lot max loss ₹{sizing['max_loss_per_lot']:,.2f} exceeds "
            f"risk budget ₹{risk_budget:,.2f} — skipping trade."
        )
        print(f"[SKIP — BUDGET GUARD] {msg}")
        log_no_trade_skip(today_str, time_str, mode_label, "RISK_BUDGET_EXCEEDED", spot=live_spot, details=msg)
        print("=" * 64)
        return 0

    resolved_legs, _ = resolve_legs(chain_df, leg_specs, lots=lots)
    if not resolved_legs:
        log_no_trade_skip(today_str, time_str, mode_label, "MISSING_SECURITY_ID", spot=live_spot, details=strategy_name)
        return 1

    sl_inr = sizing["sl_inr"]
    target_inr = sizing["target_inr"]
    risk_ratio = sizing["risk_ratio"]
    print(
        f"SIGNAL: {strategy_name} | Lots: {lots} ({lots * lot_size} Qty) | "
        f"MaxLoss/Lot: ₹{sizing['max_loss_per_lot']:,.0f} | SL: ₹{sl_inr:,.0f} | Target: +₹{target_inr:,.0f}"
    )

    base_state = {
        "date": today_str,
        "day_of_week": now.strftime("%A"),
        "entry_time": now.strftime("%H:%M:%S"),
        "strategy": strategy_name,
        "spot_entry": live_spot,
        "dte": dte,
        "india_vix": india_vix,
        "bb_width": bb_width,
        "risk_ratio": risk_ratio,
        "max_loss_per_lot_inr": sizing["max_loss_per_lot"],
        "sl_inr": sl_inr,
        "target_inr": target_inr,
        "max_profit_inr": 0.0,
        "max_drawdown_inr": 0.0,
        "legs": [],
    }

    if LIVE_MODE:
        _save_json_atomic(state_file, dict(base_state, status="ENTERING"))
        print(f"[STATE] Pre-entry lock saved -> {state_file} (ENTERING)")

    recorded_legs = []
    exec_status = execute_spread_legs(
        resolved_legs,
        recorded_legs,
        prefetched_ltps=sizing["ltp_by_sec"],
        state_file=state_file,
        base_state=base_state,
    )

    if exec_status in {"OK", "UNWIND_FAILED"}:
        final_status = "OPEN" if exec_status == "OK" else "UNWIND_FAILED"
        _save_json_atomic(state_file, dict(base_state, status=final_status, legs=recorded_legs))
        print(f"[SAVED] State ({final_status}) saved -> {state_file}")
        if final_status in {"OPEN", "UNWIND_FAILED"}:
            launch_position_monitor_if_needed(today_str)
        print("=" * 64)
        return 0 if final_status == "OPEN" else 1

    if LIVE_MODE:
        _save_json_atomic(state_file, dict(base_state, status="ABORTED", legs=recorded_legs))
        print(f"[SAVED] State (ABORTED) saved -> {LIVE_STATE_FILE}")

    print("=" * 64)
    return 1


if __name__ == "__main__":
    atexit.register(release_executor_lock)
    sys.exit(run_dhan_daily_desk(capital=500000, risk_pct=0.01, step=DEFAULT_STRIKE_STEP))