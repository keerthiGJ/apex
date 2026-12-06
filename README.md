# Apex Options Desk

Automated NIFTY weekly options trading engine built on Python, **DhanHQ (`dhanhq`)**, `yfinance`, and `scikit-learn`. Designed with strict risk-budget sizing, atomic JSON state persistence, single-instance lock files, and full paper-trading parity before live deployment.

---

## Architecture & Project Structure

| File | Role |
| :--- | :--- |
| `desk_config.py` | Central strategy parameters, entry/exit IST windows, default NIFTY lot size (`65`), strike step (`50`), and expiry weekday helpers. |
| `desk_options_backtester.py` | `RegimeFeatureEngine` (Wilder ATR/ADX/RSI, Bollinger Bands, EMA/SMA, IVP) + `InstitutionalOptionsBotV3` historical backtester. |
| `dhan_live_executor.py` | Daily execution engine: validates market window/holidays/DTE, computes signals & per-lot max loss, executes paper/live legs, and auto-launches the position monitor. |
| `dhan_position_manager.py` | Intraday MTM monitor (`30s` polling): enforces strategy-wise SL, Target, `3:15 PM` EOD auto-exit, stale `ENTERING` cleanup, and CSV trade journaling. |
| `desk_supervisor.py` | Process supervisor: runs executor once per trading day (with bounded crash retries), monitors lock PIDs, and halts cleanly on exit codes `2` or `3`. |
| `dhan_field_probe.py` | Pre-live broker verification tool for non-fill `LIMIT` + cancel tests and verified 1-lot `MARKET` roundtrip field inspection. |
| `nse_holidays.txt` | Local NSE trading holiday calendar (`YYYY-MM-DD`). |

### Runtime Logs & State Files
* `active_paper_trade.json` / `active_live_trade.json` — Atomic state tracker (`ENTERING`, `OPEN`, `CLOSED`, `ABORTED`, `UNWIND_FAILED`).
* `paper_trading_journal.csv` / `live_trading_journal.csv` — 16-column trade log (`Gross_PnL_INR`, `Net_PnL_INR`, `DTE`, `India_VIX`, `BB_Width`, `Risk_Ratio`, `Max_Profit_INR`, `Max_Drawdown_INR`, `Spot_at_Exit`).
* `no_trade_log.csv` — Audit log of skipped days (`NO_REGIME_MATCH`, `EXPIRY_DAY_SKIP`, `RISK_BUDGET_EXCEEDED`, `NSE_HOLIDAY`, `OUTSIDE_WINDOW`).
* `executor.lock` / `position_monitor.lock` — PID-checked `O_EXCL` locks preventing duplicate runs.

---

## Strategy Priority & Selection Logic

Evaluates previous completed NSE session indicators (`EMA_20`, `EMA_50`, `SMA_200`, `ADX`, `RSI`, `IVP`, `BB_Squeeze`, `Dist_EMA20_ATR`, and `RandomForest` `ml_score`) in strict top-to-bottom order (max 1 trade/day):

1. **BUY: ATM Long Straddle (Squeeze)** — `BB_Squeeze == True`, low `IVP`, `ml_score` above threshold (`BUY ATM CE + BUY ATM PE`).
2. **BUY: Bull Call Debit Spread** — Strong uptrend (`EMA_20 > EMA_50 > SMA_200`, `ADX > 22`, `RSI > 52`) with low `IVP` and clean pullback (`BUY ATM CE + SELL ATM+100 CE`).
3. **SELL: Bull Put Credit Spread** — Uptrend fallback when debit spread filters do not pass (`SELL ATM-50 PE + BUY ATM-150 PE`).
4. **BUY: Deep ITM Put (`>0.70` Delta)** — Strong downtrend (`EMA_20 < EMA_50 < SMA_200`, `ADX > 22`, `RSI < 45`) with low `IVP` (`BUY ATM+100 PE`).
5. **SELL: Bear Call Credit Spread** — Downtrend fallback (`SELL ATM+50 CE + BUY ATM+150 CE`).
6. **SELL: Defined-Risk Iron Condor** — Sideways/range regime (`ADX <= ic_adx_max` and `IVP >= ic_ivp_min`).

---

## Risk Management, Sizing & Exit Rules

* **Capital & Risk Budget:** `1%` of `₹5,00,000` = **`₹5,000` max risk per trade**.
* **Dynamic Lot Sizing (`lots >= 1`):** Computes actual per-lot max loss from live option LTPs (`(100 pts - net_credit) × 65` for credit spreads/condors; `net_debit × 65` for debit/long setups). If 1-lot max loss exceeds `₹5,000`, the trade is skipped (`RISK_BUDGET_EXCEEDED`).
* **Expiry-Day Protection:** Skips all entries when `DTE <= 0` (`EXPIRY_DAY_SKIP`).
* **Strategy-Wise SL & Target:**
  * **Credit Spreads & Iron Condor:** SL = `75%` of net credit (capped at `-₹1,500`), Target = `65%` of net credit (min `+₹800`).
  * **Bull Call Debit Spread:** SL = `45%` of net debit (`-₹1,200` to `-₹5,000`), Target = `75%` of net debit (min `+₹1,000`).
  * **Deep ITM Put:** SL = `30%` of premium (`-₹1,200` to `-₹5,000`), Target = `65%` of premium (min `+₹1,000`).
  * **ATM Long Straddle:** SL = `25%` of total premium (`-₹1,200` to `-₹5,000`), Target = `60%` of total premium (min `+₹1,000`).
* **EOD Square-Off & Charges:** Auto-exits all open positions at **`15:15` IST** (`eod_exit_hhmm`). Journal deducts `₹47.50` per lot per leg for round-trip brokerage/taxes.

---

## Setup & Installation

1. **Install dependencies:**
   ```powershell
   pip install dhanhq yfinance pandas numpy scipy scikit-learn python-dotenv
Configure .env in the project root:

Code snippet
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_daily_access_token
LIVE_TRADING=False
#PAPER_SLIPPAGE_PTS=0.5
#AUTO_START_MONITOR=True
#LOG_RAW_DHAN_ORDERS=True
Note: Keep LIVE_TRADING=False without inline comments during paper trading. Refresh DHAN_ACCESS_TOKEN daily before 09:15 IST.

Usage
1. Run Backtest
PowerShell
python desk_options_backtester.py
2. Run Daily Desk (Paper Trading Mode)
PowerShell
python dhan_live_executor.py
Or run with the supervisor daemon (manages daily execution and monitor recovery):

PowerShell
python desk_supervisor.py both
3. Pre-Live Broker Probe (Market Hours Only)
Step 1 — Non-fill LIMIT order (50% of live LTP) + cancel check:

PowerShell
python dhan_field_probe.py --sec-id <OPTION_SEC_ID> --qty 65
Step 2 — Verified 1-lot MARKET BUY -> netQty check -> MARKET SELL roundtrip:

PowerShell
python dhan_field_probe.py --sec-id <OPTION_SEC_ID> --qty 65 --execute-market
Live Deployment Checklist
Collect 30+ validated paper trades (LIVE_TRADING=False) and review paper_trading_journal.csv and no_trade_log.csv.

Verify nse_holidays.txt against official NSE circulars (add next year's holidays before January 1).

Whitelist your static IP in Dhan API settings (required for live order placement).

Confirm raw Dhan order/position field names (orderStatus, filledQty, netQty, realizedProfit) via dhan_field_probe.py.

Switch LIVE_TRADING=True and validate with a 1-lot live test before scaling capital.


Save this as `README.md` in `C:\Users\DELL\apex-options-desk\README.md`.
