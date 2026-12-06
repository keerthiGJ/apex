from datetime import date

DEFAULT_LOT_SIZE = 65
DEFAULT_STRIKE_STEP = 50
TUESDAY_EXPIRY_SWITCH_DATE = date(2025, 1, 1)  # Historical Thursday prior, Tuesday from 2025+

STRATEGY_CONFIG = {
    "squeeze_quantile": 0.25,
    "straddle_ivp_max": 42.0,
    "straddle_ml_min": 0.58,
    "bull_call_ivp_max": 48.0,
    "bull_call_dist_min": -0.3,
    "bull_call_dist_max": 1.6,
    "bull_call_ml_min": 0.58,
    "deep_itm_put_ivp_max": 60.0,
    "deep_itm_put_ml_min": 0.55,
    "ic_adx_max": 22.0,
    "ic_ivp_min": 38.0,
    "default_spread_width_pts": 100.0,
    "live_sl_inr": -5000.0,
    "live_target_inr": 1000.0,
    "entry_start_hhmm": "09:15",
    "entry_cutoff_hhmm": "15:05",
    "eod_exit_hhmm": "15:15",
    "monitor_hard_stop_hhmm": "15:30",
}


def expiry_weekday_for_date(dt_obj):
    d = dt_obj.date() if hasattr(dt_obj, "date") else dt_obj
    # Thursday = 3 before Tuesday weekly shift, Tuesday = 1 afterward
    return 1 if d >= TUESDAY_EXPIRY_SWITCH_DATE else 3