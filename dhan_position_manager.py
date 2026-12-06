import atexit
import csv
import json
import os
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone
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

from dhanhq import DhanContext, dhanhq
from desk_config import DEFAULT_LOT_SIZE, STRATEGY_CONFIG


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
LOG_RAW_DHAN_ORDERS = os.getenv("LOG_RAW_DHAN_ORDERS", "True").lower() == "true"
EXIT_ALERT_THRESHOLD = 3
STALE_ENTERING_SEC = 180

dhan = dhanhq(DhanContext(CLIENT_ID, ACCESS_TOKEN))
PAPER_STATE_FILE = BASE_DIR / "active_paper_trade.json"
LIVE_STATE_FILE = BASE_DIR / "active_live_trade.json"
PAPER_JOURNAL_CSV = BASE_DIR / "paper_trading_journal.csv"
LIVE_JOURNAL_CSV = BASE_DIR / "live_trading_journal.csv"
MONITOR_LOCK_FILE = BASE_DIR / "position_monitor.lock"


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
        return default if out != out else out
    except Exception:
        return default


def now_ist():
    return datetime.now(IST)


def _save_json_atomic(path, payload, touch_updated_at=True):
    target = Path(path)
    doc = dict(payload)
    now_iso = now_ist().isoformat()
    doc["heartbeat_at"] = now_iso
    if touch_updated_at or "updated_at" not in doc:
        doc["updated_at"] = now_iso
    tmp_path = target.with_suffix(f"{target.suffix}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    os.replace(tmp_path, target)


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


def acquire_monitor_lock(lock_path=MONITOR_LOCK_FILE):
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
                print(f"[MONITOR LOCK] Another monitor instance (PID={owner_pid}) is already active. Exiting duplicate.")
                return False
            try:
                os.remove(lp)
            except OSError:
                return False
        except Exception as exc:
            print(f"[MONITOR LOCK WARN] Could not acquire lock {lp}: {exc}")
            return False
    return False


def release_monitor_lock(lock_path=MONITOR_LOCK_FILE):
    lp = Path(lock_path)
    try:
        if lp.exists():
            with open(lp, "r", encoding="utf-8") as f:
                owner_pid = _safe_int(f.read().strip(), -1)
            if owner_pid in {-1, os.getpid()}:
                os.remove(lp)
    except Exception:
        pass


def estimate_charges(legs):
    total_charge = 0.0
    for leg in legs:
        lot_sz = max(1, _safe_int(leg.get("lot_size"), DEFAULT_LOT_SIZE))
        lots = max(1, _safe_int(leg.get("qty"), lot_sz) // lot_sz)
        total_charge += 47.5 * lots
    return round(total_charge, 2)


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
                return round(spot, 2)
    except Exception:
        pass
    return "NA"


def apply_paper_exit_slippage(raw_price, side):
    adj = -PAPER_SLIPPAGE_PTS if side == "BUY" else PAPER_SLIPPAGE_PTS
    return round(max(0.05, float(raw_price) + adj), 2)


def _resolve_sl_target(state, default_sl, default_target):
    sl_val = _safe_float(state.get("sl_inr"), default_sl)
    tgt_val = _safe_float(state.get("target_inr"), default_target)
    if not (sl_val < 0 < tgt_val):
        sl_val, tgt_val = default_sl, default_target
    assert sl_val < 0 < tgt_val, f"Invalid SL/Target signs: sl_inr={sl_val}, target_inr={tgt_val}"
    return sl_val, tgt_val


def _check_order_status(order_id):
    try:
        orders_resp = dhan.get_order_list()
        if orders_resp.get("status") == "success" and isinstance(orders_resp.get("data"), list):
            for o in orders_resp["data"]:
                oid = str(o.get("orderId") or o.get("order_id") or "")
                if oid == str(order_id):
                    if LOG_RAW_DHAN_ORDERS:
                        print(f"[RAW EXIT ORDER] {o}")
                    return str(o.get("orderStatus") or "").upper()
    except Exception:
        pass
    return ""


def _get_pending_exit_sec_ids():
    pending = set()
    try:
        orders_resp = dhan.get_order_list()
        if orders_resp.get("status") == "success" and isinstance(orders_resp.get("data"), list):
            for o in orders_resp["data"]:
                tag = str(o.get("correlationId") or o.get("tag") or "")
                status = str(o.get("orderStatus") or "").upper()
                sec_id = str(o.get("securityId") or "")
                if tag == "APEX_EXIT" and sec_id and status in {"PENDING", "TRANSIT", "OPEN", "PART_TRADED"}:
                    pending.add(sec_id)
    except Exception:
        pass
    return pending


def wait_for_order_traded(order_id, timeout_sec=10, cancel_on_timeout=True):
    if not order_id:
        return False
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        time.sleep(0.8)
        status = _check_order_status(order_id)
        if status == "TRADED":
            return True
        if status in {"REJECTED", "CANCELLED", "EXPIRED"}:
            print(f"[EXIT ORDER TERMINAL] Order {order_id} ended with status: {status}")
            return False

    if cancel_on_timeout:
        print(f"[EXIT ORDER TIMEOUT] Cancelling unconfirmed exit order {order_id}...")
        try:
            dhan.cancel_order(order_id=str(order_id))
            time.sleep(1.0)
        except Exception as exc:
            print(f"[EXIT CANCEL WARN] Cancel call error for {order_id}: {exc}")
        if _check_order_status(order_id) == "TRADED":
            print(f"[EXIT LATE FILL] Order {order_id} filled before cancel.")
            return True
    return False


def log_trade_to_csv(csv_path, state, exit_time, exit_reason, gross_pnl, net_pnl, extra_fields=None):
    target = Path(csv_path)
    file_exists = target.exists()
    extra = extra_fields or {}
    with open(target, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "Date", "Entry_Time", "Exit_Time", "Strategy",
                "Legs_Summary", "Exit_Reason", "Gross_PnL_INR", "Net_PnL_INR",
                "DTE", "India_VIX", "BB_Width", "Risk_Ratio", "Day_of_Week",
                "Max_Profit_INR", "Max_Drawdown_INR", "Spot_at_Exit"
            ])
        legs_str = " | ".join(
            f"{l['side']} {l['symbol']} ({_safe_float(l.get('entry_price')):.2f} -> {_safe_float(l.get('exit_price')):.2f})"
            for l in state.get("legs", [])
        )
        risk_ratio_val = state.get("risk_ratio", state.get("pos_ratio", "NA"))
        writer.writerow([
            state["date"],
            state["entry_time"],
            exit_time,
            state["strategy"],
            legs_str,
            exit_reason,
            round(_safe_float(gross_pnl), 2),
            round(_safe_float(net_pnl), 2),
            state.get("dte", "NA"),
            state.get("india_vix", "NA"),
            state.get("bb_width", "NA"),
            risk_ratio_val,
            state.get("day_of_week", now_ist().strftime("%A")),
            round(_safe_float(extra.get("max_profit_inr"), _safe_float(gross_pnl)), 2),
            round(_safe_float(extra.get("max_drawdown_inr"), min(_safe_float(gross_pnl), 0.0)), 2),
            extra.get("spot_at_exit", "NA"),
        ])


def monitor_paper_positions(sl_inr=STRATEGY_CONFIG["live_sl_inr"], target_inr=STRATEGY_CONFIG["live_target_inr"]):
    assert sl_inr < 0 < target_inr, f"Invalid SL/Target signs: sl_inr={sl_inr}, target_inr={target_inr}"

    if not PAPER_STATE_FILE.exists():
        print("[PAPER MONITOR] No active paper trade file found today. Exiting.")
        return

    with open(PAPER_STATE_FILE, "r", encoding="utf-8") as f:
        state = json.load(f)

    today_str = now_ist().strftime("%Y-%m-%d")
    if state.get("status") != "OPEN" or state.get("date") != today_str:
        print("[PAPER MONITOR] Today's paper trade is already closed or no trade taken. Exiting.")
        return

    active_sl, active_target = _resolve_sl_target(state, sl_inr, target_inr)
    print(f"\n[PAPER MONITOR STARTED] Strategy: {state['strategy']}")
    print(f"SL: ₹{active_sl:,.0f} | Target: +₹{active_target:,.0f} | EOD Exit: {STRATEGY_CONFIG['eod_exit_hhmm']} IST")

    max_profit_inr = _safe_float(state.get("max_profit_inr"), 0.0)
    max_drawdown_inr = _safe_float(state.get("max_drawdown_inr"), 0.0)

    while True:
        try:
            now = now_ist()
            current_time = now.strftime("%H:%M")
            total_mtm = 0.0

            for leg in state.get("legs", []):
                entry_px = _safe_float(leg.get("entry_price"), 0.0)
                qty = _safe_int(leg.get("qty"), 0)
                ltp = get_option_ltp(leg.get("sec_id"))
                if ltp is None:
                    ltp = _safe_float(leg.get("last_ltp"), entry_px)
                leg["last_ltp"] = ltp
                est_exit = apply_paper_exit_slippage(ltp, leg.get("side", "BUY"))

                if leg.get("side") == "BUY":
                    leg_pnl = (est_exit - entry_px) * qty
                else:
                    leg_pnl = (entry_px - est_exit) * qty
                total_mtm += leg_pnl

            max_profit_inr = max(max_profit_inr, total_mtm)
            max_drawdown_inr = min(max_drawdown_inr, total_mtm)
            state["max_profit_inr"] = round(max_profit_inr, 2)
            state["max_drawdown_inr"] = round(max_drawdown_inr, 2)
            _save_json_atomic(PAPER_STATE_FILE, state, touch_updated_at=False)

            print(f"[{now.strftime('%H:%M:%S')} IST] Live Paper MTM PnL (slip-adj): ₹{total_mtm:+,.2f}")

            exit_reason = None
            if total_mtm <= active_sl:
                exit_reason = f"STOP LOSS HIT (₹{active_sl:,.0f})"
            elif total_mtm >= active_target:
                exit_reason = f"TARGET HIT (+₹{active_target:,.0f})"
            elif current_time >= STRATEGY_CONFIG["eod_exit_hhmm"]:
                exit_reason = "3:15 PM EOD AUTO-EXIT"

            if exit_reason:
                realized_gross = 0.0
                for leg in state.get("legs", []):
                    entry_px = _safe_float(leg.get("entry_price"), 0.0)
                    qty = _safe_int(leg.get("qty"), 0)
                    raw_exit = _safe_float(leg.get("last_ltp"), entry_px)
                    exit_fill = apply_paper_exit_slippage(raw_exit, leg.get("side", "BUY"))
                    leg["exit_price"] = exit_fill
                    if leg.get("side") == "BUY":
                        realized_gross += (exit_fill - entry_px) * qty
                    else:
                        realized_gross += (entry_px - exit_fill) * qty

                charges = estimate_charges(state.get("legs", []))
                net_pnl = realized_gross - charges
                spot_at_exit = get_live_nifty_spot()
                exit_time_str = now.strftime("%H:%M:%S")

                extra_fields = {
                    "max_profit_inr": max_profit_inr,
                    "max_drawdown_inr": max_drawdown_inr,
                    "spot_at_exit": spot_at_exit,
                }

                try:
                    log_trade_to_csv(
                        PAPER_JOURNAL_CSV,
                        state,
                        exit_time_str,
                        exit_reason,
                        realized_gross,
                        net_pnl,
                        extra_fields=extra_fields,
                    )
                except Exception as exc:
                    print(f"[JOURNAL ERROR] Could not write {PAPER_JOURNAL_CSV} (close Excel if open!): {exc}")
                    time.sleep(5)
                    continue

                state["status"] = "CLOSED"
                state["exit_time"] = exit_time_str
                state["exit_reason"] = exit_reason
                state["gross_pnl"] = round(realized_gross, 2)
                state["charges_inr"] = charges
                state["net_pnl"] = round(net_pnl, 2)
                state["spot_at_exit"] = spot_at_exit

                _save_json_atomic(PAPER_STATE_FILE, state, touch_updated_at=True)
                print(
                    f"\n[PAPER EXIT] {exit_reason} | Gross: ₹{realized_gross:+,.2f} | "
                    f"Charges: -₹{charges:,.2f} | Net: ₹{net_pnl:+,.2f}"
                )
                print(f"Saved to -> {PAPER_JOURNAL_CSV}")
                break

            if current_time >= STRATEGY_CONFIG["monitor_hard_stop_hhmm"]:
                print(f"[{current_time} IST] Hard stop time reached. Exiting monitor.")
                break
            time.sleep(30)
        except Exception as exc:
            print(f"[PAPER MONITOR ERROR] Loop exception: {exc}. Sleeping 15s and retrying...")
            time.sleep(15)


def _read_live_state():
    if not LIVE_STATE_FILE.exists():
        return {}
    today_str = now_ist().strftime("%Y-%m-%d")
    try:
        with open(LIVE_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        if data.get("date") != today_str:
            return {}
        return data
    except Exception:
        return {}


def _is_stale_entering_state(live_state, now):
    if str(live_state.get("status") or "").upper() != "ENTERING":
        return False
    updated_raw = live_state.get("updated_at")
    if not updated_raw:
        return True
    try:
        updated_dt = datetime.fromisoformat(str(updated_raw))
        if updated_dt.tzinfo is None:
            updated_dt = updated_dt.replace(tzinfo=IST)
        age_sec = (now - updated_dt).total_seconds()
        return age_sec > STALE_ENTERING_SEC
    except Exception:
        return True


def _get_tracked_sec_ids(live_state=None):
    sec_ids = set()
    data = live_state if live_state is not None else _read_live_state()
    if data:
        for leg in data.get("legs", []):
            if leg.get("sec_id"):
                sec_ids.add(str(leg["sec_id"]))

    if not sec_ids:
        try:
            orders_resp = dhan.get_order_list()
            if orders_resp.get("status") == "success" and isinstance(orders_resp.get("data"), list):
                for o in orders_resp["data"]:
                    tag = str(o.get("correlationId") or o.get("tag") or "")
                    if tag == "APEX_DESK" and o.get("securityId"):
                        sec_ids.add(str(o["securityId"]))
        except Exception:
            pass
    return sec_ids


def _square_off_legs(open_legs, exit_attempts):
    unconfirmed = []
    pending_exits = _get_pending_exit_sec_ids()
    sorted_legs = sorted(open_legs, key=lambda x: _safe_int(x.get("netQty"), 0))

    for leg in sorted_legs:
        net_qty = _safe_int(leg.get("netQty"), 0)
        if net_qty == 0:
            continue
        is_short = net_qty < 0
        txn_type = dhan.BUY if is_short else dhan.SELL
        sec_id = str(leg.get("securityId"))

        if sec_id in pending_exits:
            print(f"[DUPLICATE GUARD] Exit order already pending for SecID {sec_id}. Skipping duplicate place.")
            unconfirmed.append(sec_id)
            if is_short:
                print("[HALT EXIT] Short leg exit still pending — keeping protective long hedges untouched!")
                break
            continue

        exit_attempts[sec_id] = _safe_int(exit_attempts.get(sec_id), 0) + 1
        attempt_num = exit_attempts[sec_id]

        try:
            resp = dhan.place_order(
                security_id=sec_id,
                exchange_segment=dhan.NSE_FNO,
                transaction_type=txn_type,
                quantity=abs(net_qty),
                order_type=dhan.MARKET,
                product_type=dhan.INTRA,
                price=0,
                tag="APEX_EXIT"
            )
            if LOG_RAW_DHAN_ORDERS:
                print(f"[RAW EXIT PLACE] SecID {sec_id} -> {resp}")
            order_id = (resp.get("data") or {}).get("orderId") or resp.get("orderId")
            if resp.get("status") != "success" or not wait_for_order_traded(order_id, timeout_sec=10, cancel_on_timeout=True):
                if attempt_num >= EXIT_ALERT_THRESHOLD:
                    print(
                        f"!!! [EXIT RETRY ALERT #{attempt_num}] SecID {sec_id} exit unconfirmed "
                        f"(status={resp.get('status')}) — will keep retrying with backoff; verify Dhan !!!"
                    )
                else:
                    print(f"[EXIT ATTEMPT #{attempt_num} FAILED] SecID {sec_id} status={resp.get('status')}")
                unconfirmed.append(sec_id)
                if is_short:
                    print(f"[HALT EXIT] Short leg SecID {sec_id} unconfirmed — keeping protective long hedges untouched!")
                    break
            time.sleep(0.5)
        except Exception as exc:
            if attempt_num >= EXIT_ALERT_THRESHOLD:
                print(
                    f"!!! [EXIT RETRY ALERT #{attempt_num}] SecID {sec_id} exit exception ({exc}) "
                    f"— will keep retrying with backoff; verify Dhan !!!"
                )
            else:
                print(f"[EXIT ERROR #{attempt_num}] Failed closing SecID {sec_id}: {exc}")
            unconfirmed.append(sec_id)
            if is_short:
                print(f"[HALT EXIT] Short leg SecID {sec_id} exception — keeping protective long hedges untouched!")
                break
    return unconfirmed


def _fetch_post_exit_realized_pnl(tracked_sec_ids, fallback_pnl):
    try:
        time.sleep(1.0)
        pos_resp = dhan.get_positions()
        if pos_resp.get("status") == "success" and isinstance(pos_resp.get("data"), list):
            matched = [
                p for p in pos_resp["data"]
                if p.get("exchangeSegment") == "NSE_FNO"
                and p.get("productType") == "INTRADAY"
                and str(p.get("securityId")) in tracked_sec_ids
            ]
            if matched:
                if LOG_RAW_DHAN_ORDERS:
                    print(f"[RAW POST-EXIT POSITIONS] {matched}")
                realized = sum(_safe_float(p.get("realizedProfit"), 0.0) for p in matched)
                unrealized = sum(_safe_float(p.get("unrealizedProfit"), 0.0) for p in matched)
                return round(realized + unrealized, 2)
    except Exception as exc:
        print(f"[POST-EXIT PNL WARN] Could not re-fetch positions: {exc}")
    return round(_safe_float(fallback_pnl), 2)


def _finalize_live_state_and_journal(gross_pnl, exit_reason, exit_time_str, max_profit_inr, max_drawdown_inr, spot_at_exit):
    if not LIVE_STATE_FILE.exists():
        return False
    try:
        with open(LIVE_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        if state.get("status") in {"ENTERING", "OPEN", "UNWIND_FAILED"}:
            charges = estimate_charges(state.get("legs", []))
            net_pnl = gross_pnl - charges
            extra_fields = {
                "max_profit_inr": max_profit_inr,
                "max_drawdown_inr": max_drawdown_inr,
                "spot_at_exit": spot_at_exit,
            }
            log_trade_to_csv(
                LIVE_JOURNAL_CSV,
                state,
                exit_time_str,
                exit_reason,
                gross_pnl,
                net_pnl,
                extra_fields=extra_fields,
            )

            state["status"] = "CLOSED"
            state["exit_time"] = exit_time_str
            state["exit_reason"] = exit_reason
            state["gross_pnl"] = round(gross_pnl, 2)
            state["charges_inr"] = charges
            state["net_pnl"] = round(net_pnl, 2)
            state["max_profit_inr"] = round(_safe_float(max_profit_inr), 2)
            state["max_drawdown_inr"] = round(_safe_float(max_drawdown_inr), 2)
            state["spot_at_exit"] = spot_at_exit
            _save_json_atomic(LIVE_STATE_FILE, state, touch_updated_at=True)
        return True
    except Exception as exc:
        print(f"[LIVE JOURNAL WARN] Could not finalize live state/journal: {exc}")
        return False


def _persist_live_extremes(max_profit_inr, max_drawdown_inr):
    live_state = _read_live_state()
    if not live_state or str(live_state.get("status") or "").upper() != "OPEN":
        return
    try:
        live_state["max_profit_inr"] = round(_safe_float(max_profit_inr), 2)
        live_state["max_drawdown_inr"] = round(_safe_float(max_drawdown_inr), 2)
        _save_json_atomic(LIVE_STATE_FILE, live_state, touch_updated_at=False)
    except Exception:
        pass


def monitor_live_positions(sl_inr=STRATEGY_CONFIG["live_sl_inr"], target_inr=STRATEGY_CONFIG["live_target_inr"]):
    assert sl_inr < 0 < target_inr, f"Invalid SL/Target signs: sl_inr={sl_inr}, target_inr={target_inr}"

    empty_checks = 0
    no_tracked_checks = 0
    exit_attempts = {}

    max_profit_inr = 0.0
    max_drawdown_inr = 0.0
    active_sl, active_target = sl_inr, target_inr
    init_state = _read_live_state()
    if init_state:
        if init_state.get("status") == "CLOSED":
            print("[LIVE MONITOR] Today's live trade is already CLOSED. Exiting.")
            return
        max_profit_inr = _safe_float(init_state.get("max_profit_inr"), 0.0)
        max_drawdown_inr = _safe_float(init_state.get("max_drawdown_inr"), 0.0)
        active_sl, active_target = _resolve_sl_target(init_state, sl_inr, target_inr)

    print(
        f"[LIVE MONITOR STARTED] SL: ₹{active_sl:,.0f} | Target: +₹{active_target:,.0f} | "
        f"EOD Exit: {STRATEGY_CONFIG['eod_exit_hhmm']} IST"
    )
    last_total_mtm = 0.0

    while True:
        try:
            now = now_ist()
            current_time = now.strftime("%H:%M")
            live_state = _read_live_state()
            state_status = str(live_state.get("status") or "").upper()
            if live_state:
                active_sl, active_target = _resolve_sl_target(live_state, sl_inr, target_inr)
            stale_entering = _is_stale_entering_state(live_state, now)
            tracked_sec_ids = _get_tracked_sec_ids(live_state)

            if current_time >= STRATEGY_CONFIG["monitor_hard_stop_hhmm"]:
                print(f"[{current_time} IST] Hard stop ({STRATEGY_CONFIG['monitor_hard_stop_hhmm']}) reached.")
                rem_short = []
                rem_any = []
                try:
                    pos_resp = dhan.get_positions()
                    if pos_resp.get("status") == "success" and isinstance(pos_resp.get("data"), list):
                        rem_short = [
                            p for p in pos_resp["data"]
                            if p.get("exchangeSegment") == "NSE_FNO"
                            and p.get("productType") == "INTRADAY"
                            and str(p.get("securityId")) in tracked_sec_ids
                            and _safe_int(p.get("netQty"), 0) < 0
                        ]
                        rem_any = [
                            p for p in pos_resp["data"]
                            if p.get("exchangeSegment") == "NSE_FNO"
                            and p.get("productType") == "INTRADAY"
                            and str(p.get("securityId")) in tracked_sec_ids
                            and _safe_int(p.get("netQty"), 0) != 0
                        ]
                except Exception as exc:
                    print(f"[HARD STOP CHECK WARN] Could not verify open legs at hard stop: {exc}")

                if rem_short or rem_any:
                    print(
                        f"!!! [HARD STOP ALERT] Open tracked legs still present at {current_time} IST "
                        f"(open_legs={len(rem_any)}, open_shorts={len(rem_short)})! Exiting with code 2 !!!"
                    )
                    sys.exit(2)
                break

            try:
                pos_resp = dhan.get_positions()
            except Exception as exc:
                print(f"[{current_time} IST] Position API exception: {exc}. Keeping monitor alive...")
                time.sleep(15)
                continue

            if pos_resp.get("status") != "success":
                print(f"[{current_time} IST] Position API status != success ({pos_resp.get('status')}). Retrying...")
                time.sleep(15)
                continue

            raw_positions = pos_resp.get("data") or []
            if not raw_positions:
                empty_checks += 1
                if empty_checks >= 5 and current_time >= STRATEGY_CONFIG["eod_exit_hhmm"]:
                    print(f"[{current_time} IST] Confirmed empty positions at/after EOD. Finalizing & exiting (code 3).")
                    _finalize_live_state_and_journal(
                        last_total_mtm,
                        "EMPTY_POSITIONS_EOD",
                        now.strftime("%H:%M:%S"),
                        max_profit_inr,
                        max_drawdown_inr,
                        get_live_nifty_spot(),
                    )
                    sys.exit(3)
                time.sleep(20)
                continue

            empty_checks = 0

            if not tracked_sec_ids:
                no_tracked_checks += 1
                print(f"[{current_time} IST] No APEX_DESK tracked leg IDs found ({no_tracked_checks}).")
                if no_tracked_checks >= 10 or current_time >= STRATEGY_CONFIG["eod_exit_hhmm"]:
                    print(f"[{current_time} IST] Exiting monitor safely without touching untracked positions (code 3).")
                    sys.exit(3)
                time.sleep(20)
                continue

            no_tracked_checks = 0
            fno_positions = [
                p for p in raw_positions
                if p.get("exchangeSegment") == "NSE_FNO"
                and p.get("productType") == "INTRADAY"
                and str(p.get("securityId")) in tracked_sec_ids
            ]

            total_mtm = sum(
                _safe_float(p.get("unrealizedProfit"), 0.0) + _safe_float(p.get("realizedProfit"), 0.0)
                for p in fno_positions
            )
            last_total_mtm = total_mtm
            max_profit_inr = max(max_profit_inr, total_mtm)
            max_drawdown_inr = min(max_drawdown_inr, total_mtm)
            _persist_live_extremes(max_profit_inr, max_drawdown_inr)

            open_legs = [p for p in fno_positions if _safe_int(p.get("netQty"), 0) != 0]

            if not open_legs:
                if fno_positions:
                    final_gross = _fetch_post_exit_realized_pnl(tracked_sec_ids, total_mtm)
                    finalized = _finalize_live_state_and_journal(
                        final_gross,
                        "ALREADY CLOSED",
                        now.strftime("%H:%M:%S"),
                        max_profit_inr,
                        max_drawdown_inr,
                        get_live_nifty_spot(),
                    )
                    if finalized:
                        print(f"[{current_time} IST] Tracked legs already closed; finalized and exiting monitor.")
                        break
                    print(f"[{current_time} IST] Finalize failed in ALREADY CLOSED branch; will retry...")
                    time.sleep(10)
                    continue
                if current_time >= STRATEGY_CONFIG["eod_exit_hhmm"]:
                    print(f"[{current_time} IST] All tracked APEX_DESK intraday legs closed at EOD. Exiting (code 3).")
                    _finalize_live_state_and_journal(
                        last_total_mtm,
                        "EOD_NO_OPEN_LEGS",
                        now.strftime("%H:%M:%S"),
                        max_profit_inr,
                        max_drawdown_inr,
                        get_live_nifty_spot(),
                    )
                    sys.exit(3)
                time.sleep(20)
                continue

            print(f"[{current_time} IST] Tracked Open Legs: {len(open_legs)} | Live MTM PnL: ₹{total_mtm:+,.2f}")

            exit_reason = None
            if state_status == "UNWIND_FAILED":
                exit_reason = "UNWIND_FAILED_CLEANUP"
            elif stale_entering:
                exit_reason = "ENTERING_STALE_CLEANUP"
            elif total_mtm <= active_sl:
                exit_reason = f"STOP LOSS HIT (₹{active_sl:,.0f})"
            elif total_mtm >= active_target:
                exit_reason = f"TARGET HIT (+₹{active_target:,.0f})"
            elif current_time >= STRATEGY_CONFIG["eod_exit_hhmm"]:
                exit_reason = "3:15 PM EOD AUTO SQUARE-OFF"

            if exit_reason:
                print(f"\n[EXIT TRIGGERED] {exit_reason} — Closing SHORT legs first, then LONG hedges!")
                unconfirmed = _square_off_legs(open_legs, exit_attempts)
                if not unconfirmed:
                    post_exit_gross = _fetch_post_exit_realized_pnl(tracked_sec_ids, last_total_mtm)
                    max_profit_inr = max(max_profit_inr, post_exit_gross)
                    max_drawdown_inr = min(max_drawdown_inr, post_exit_gross)
                    spot_exit = get_live_nifty_spot()
                    if _finalize_live_state_and_journal(
                        post_exit_gross,
                        exit_reason,
                        now.strftime("%H:%M:%S"),
                        max_profit_inr,
                        max_drawdown_inr,
                        spot_exit,
                    ):
                        print(f"[DONE] All tracked legs squared off and confirmed TRADED. Logged to {LIVE_JOURNAL_CSV}.")
                        break
                    print("[WARN] Finalize failed after exit; will retry...")
                else:
                    max_att = max((_safe_int(exit_attempts.get(s), 0) for s in unconfirmed), default=0)
                    sleep_sec = 10 if max_att >= EXIT_ALERT_THRESHOLD else 30
                    print(f"[ALERT] Unconfirmed exit legs: {unconfirmed}. Retrying in {sleep_sec}s...")
                    time.sleep(sleep_sec)
                    continue

            time.sleep(30)
        except SystemExit:
            raise
        except Exception as exc:
            print(f"[LIVE MONITOR ERROR] Loop exception: {exc}. Sleeping 15s and retrying...")
            time.sleep(15)


if __name__ == "__main__":
    atexit.register(release_monitor_lock)
    if not acquire_monitor_lock():
        sys.exit(0)
    try:
        if LIVE_MODE:
            monitor_live_positions()
        else:
            monitor_paper_positions()
    finally:
        release_monitor_lock()