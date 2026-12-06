from desk_config import DEFAULT_LOT_SIZE, DEFAULT_STRIKE_STEP
from dhan_live_executor import run_dhan_daily_desk

if __name__ == "__main__":
    run_dhan_daily_desk(capital=500000, risk_pct=0.01, step=DEFAULT_STRIKE_STEP)
