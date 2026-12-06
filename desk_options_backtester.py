import warnings
warnings.filterwarnings("ignore")
import importlib

import numpy as np
import pandas as pd
import yfinance as yf
from scipy.stats import norm
try:
    RandomForestRegressor = importlib.import_module("sklearn.ensemble").RandomForestRegressor
except ImportError:
    RandomForestRegressor = None

from desk_config import (
    DEFAULT_LOT_SIZE,
    DEFAULT_STRIKE_STEP,
    STRATEGY_CONFIG,
    expiry_weekday_for_date,
)


class OptionsPricer:
    @staticmethod
    def price_and_greeks(S, K, T, r, sigma, opt_type="CE"):
        T = max(T, 1e-5)
        sigma = max(sigma, 0.08)
        d1 = (np.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * np.sqrt(T))
        d2 = d1 - sigma * np.sqrt(T)

        if opt_type == "CE":
            price = S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
            delta = norm.cdf(d1)
        else:
            price = K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
            delta = norm.cdf(d1) - 1.0

        gamma = norm.pdf(d1) / (S * sigma * np.sqrt(T))
        vega = (S * norm.pdf(d1) * np.sqrt(T)) / 100.0
        theta = (-(S * norm.pdf(d1) * sigma) / (2.0 * np.sqrt(T))) / 365.0
        return max(price, 0.5), delta, gamma, theta, vega


class RegimeFeatureEngine:
    @staticmethod
    def _wilder_smooth(series, period=14):
        return series.ewm(alpha=1.0 / period, adjust=False).mean()

    @staticmethod
    def compute(df):
        df = df.copy()
        close, high, low = df["Close"], df["High"], df["Low"]

        df["EMA_20"] = close.ewm(span=20, adjust=False).mean()
        df["EMA_50"] = close.ewm(span=50, adjust=False).mean()
        df["SMA_200"] = close.rolling(200).mean()

        sma20 = close.rolling(20).mean()
        std20 = close.rolling(20).std()
        df["BB_Upper"] = sma20 + 2 * std20
        df["BB_Lower"] = sma20 - 2 * std20
        df["BB_Width"] = (df["BB_Upper"] - df["BB_Lower"]) / sma20
        df["BB_Squeeze"] = df["BB_Width"] < df["BB_Width"].rolling(60).quantile(STRATEGY_CONFIG["squeeze_quantile"])

        delta = close.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = RegimeFeatureEngine._wilder_smooth(gain, 14)
        avg_loss = RegimeFeatureEngine._wilder_smooth(loss, 14)
        df["RSI"] = 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss.replace(0, np.nan))))

        h_diff = high.diff()
        l_diff = -low.diff()
        plus_dm = pd.Series(
            np.where((h_diff > l_diff) & (h_diff > 0), h_diff, 0.0),
            index=df.index
        )
        minus_dm = pd.Series(
            np.where((l_diff > h_diff) & (l_diff > 0), l_diff, 0.0),
            index=df.index
        )
        tr = pd.concat([
            high - low,
            (high - close.shift()).abs(),
            (low - close.shift()).abs()
        ], axis=1).max(axis=1)

        atr = RegimeFeatureEngine._wilder_smooth(tr, 14)
        df["ATR"] = atr

        smooth_plus_dm = RegimeFeatureEngine._wilder_smooth(plus_dm, 14)
        smooth_minus_dm = RegimeFeatureEngine._wilder_smooth(minus_dm, 14)
        plus_di = 100.0 * (smooth_plus_dm / atr.replace(0, np.nan))
        minus_di = 100.0 * (smooth_minus_dm / atr.replace(0, np.nan))
        di_sum = (plus_di + minus_di).replace(0, np.nan)
        dx = ((plus_di - minus_di).abs() / di_sum) * 100.0
        df["ADX"] = RegimeFeatureEngine._wilder_smooth(dx, 14)

        df["MACD"] = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
        df["MOM_10"] = close.diff(10)
        df["ROC_5"] = close.pct_change(5) * 100.0
        df["Dist_EMA20_ATR"] = (close - df["EMA_20"]) / atr.replace(0, np.nan)

        df["IV"] = (close.pct_change().rolling(20).std() * np.sqrt(252)).clip(lower=0.10)
        df["IVP"] = df["IV"].rolling(252).apply(lambda x: (x < x[-1]).mean() * 100.0, raw=True)

        return df.replace([np.inf, -np.inf], np.nan).dropna()


def simulate_intraday_leg(pricer, spot_open, spot_high, spot_low, spot_close,
                          strike, dte_in, dte_out, r, iv, opt_type, is_long):
    p_open, delta, _, _, _ = pricer.price_and_greeks(spot_open, strike, dte_in, r, iv, opt_type)
    p_high, _, _, _, _ = pricer.price_and_greeks(spot_high, strike, max((dte_in + dte_out) / 2, 1e-5), r, iv, opt_type)
    p_low, _, _, _, _ = pricer.price_and_greeks(spot_low, strike, max((dte_in + dte_out) / 2, 1e-5), r, iv, opt_type)
    p_close, _, _, _, _ = pricer.price_and_greeks(spot_close, strike, dte_out, r, iv, opt_type)

    if is_long:
        return p_open, max(p_high, p_low), min(p_high, p_low), p_close, delta
    else:
        return p_open, min(p_high, p_low), max(p_high, p_low), p_close, delta


class InstitutionalOptionsBotV3:
    def __init__(self, ticker="^NSEI", capital=500000, risk_pct=0.01,
                 lot_size=DEFAULT_LOT_SIZE, step=DEFAULT_STRIKE_STEP):
        self.ticker = ticker
        self.initial_capital = capital
        self.capital = capital
        self.risk_pct = risk_pct
        self.lot_size = lot_size
        self.step = step
        self.r = 0.065
        self.slippage = 0.005
        self.pricer = OptionsPricer()

    def load_data(self, start="2020-01-01", end="2026-12-31"):
        df = yf.download(self.ticker, start=start, end=end, interval="1d", progress=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return RegimeFeatureEngine.compute(df)

    @staticmethod
    def _days_to_expiry(dt_obj):
        exp_wd = expiry_weekday_for_date(dt_obj)
        wd = dt_obj.weekday()
        return (exp_wd - wd) if wd <= exp_wd else (7 - (wd - exp_wd))

    def run(self, start="2020-01-01", end="2026-12-31", use_ml_filter=True):
        df = self.load_data(start, end)
        feature_cols = ["ADX", "RSI", "MACD", "MOM_10", "ROC_5", "IVP", "BB_Width", "Dist_EMA20_ATR"]

        split_idx = int(len(df) * 0.35)
        if use_ml_filter:
            if RandomForestRegressor is None:
                raise ImportError(
                    "The ML filter requires scikit-learn. Install it with: pip install scikit-learn"
                )
            ml_model = RandomForestRegressor(n_estimators=120, max_depth=5, random_state=42)
            train_df = df.iloc[:split_idx].copy()
            train_target = (train_df["Close"].shift(-1) - train_df["Open"].shift(-1)).abs() / train_df["ATR"]
            valid_mask = train_target.notna()
            ml_model.fit(train_df.loc[valid_mask, feature_cols], train_target[valid_mask])

        trades = []
        consecutive_losses = 0
        cfg = STRATEGY_CONFIG

        start_i = (split_idx + 1) if use_ml_filter else 1
        for i in range(start_i, len(df)):
            prev = df.iloc[i - 1]
            curr = df.iloc[i]
            dt_curr = df.index[i]
            date_str = dt_curr.strftime("%Y-%m-%d")
            exp_wd = expiry_weekday_for_date(dt_curr)

            spot_in, spot_hi, spot_lo, spot_out = curr["Open"], curr["High"], curr["Low"], curr["Close"]
            iv, ivp = prev["IV"], prev["IVP"]
            atm = round(spot_in / self.step) * self.step

            days_to_exp = self._days_to_expiry(dt_curr)
            dte_in = max(days_to_exp / 365.0, 1e-5)
            dte_out = max((days_to_exp - 1) / 365.0, 1e-5)

            ml_score = 1.0
            if use_ml_filter:
                ml_score = float(ml_model.predict(prev[feature_cols].values.reshape(1, -1))[0])

            setup, side, pnl_pts, risk_pts, max_loss_pts, leg_count = None, None, 0.0, 0.0, 25.0, 2

            if prev["BB_Squeeze"] and ivp < cfg["straddle_ivp_max"] and ml_score > cfg["straddle_ml_min"]:
                setup = "BUY: ATM Straddle (Squeeze)"
                side = "BUY"
                leg_count = 2
                c_in, c_hi, c_lo, c_out, _ = simulate_intraday_leg(
                    self.pricer, spot_in, spot_hi, spot_lo, spot_out, atm, dte_in, dte_out, self.r, iv, "CE", True
                )
                p_in, p_hi, p_lo, p_out, _ = simulate_intraday_leg(
                    self.pricer, spot_in, spot_hi, spot_lo, spot_out, atm, dte_in, dte_out, self.r, iv, "PE", True
                )
                entry_debit = (c_in + p_in) * (1 + self.slippage)
                risk_pts = max(entry_debit * 0.20, 10.0)
                max_loss_pts = entry_debit
                target_pts = entry_debit * 0.65

                best_combined_pnl = ((c_hi + p_hi) * (1 - self.slippage)) - entry_debit
                worst_combined_pnl = ((c_lo + p_lo) * (1 - self.slippage)) - entry_debit
                end_pnl = ((c_out + p_out) * (1 - self.slippage)) - entry_debit

                if best_combined_pnl >= target_pts:
                    pnl_pts = target_pts
                elif worst_combined_pnl <= -risk_pts:
                    pnl_pts = -risk_pts
                else:
                    pnl_pts = np.clip(end_pnl, -risk_pts, target_pts)

            elif prev["EMA_20"] > prev["EMA_50"] > prev["SMA_200"] and prev["ADX"] > 22 and prev["RSI"] > 52:
                if (
                    ivp <= cfg["bull_call_ivp_max"]
                    and cfg["bull_call_dist_min"] <= prev["Dist_EMA20_ATR"] <= cfg["bull_call_dist_max"]
                    and ml_score > cfg["bull_call_ml_min"]
                ):
                    setup = "BUY: Bull Call Debit Spread"
                    side = "BUY"
                    leg_count = 2
                    long_ce, short_ce = atm, atm + (2 * self.step)
                    lc_in, lc_best, _, lc_out, _ = simulate_intraday_leg(
                        self.pricer, spot_in, spot_hi, spot_lo, spot_out, long_ce, dte_in, dte_out, self.r, iv, "CE", True
                    )
                    sc_in, sc_best, _, sc_out, _ = simulate_intraday_leg(
                        self.pricer, spot_in, spot_hi, spot_lo, spot_out, short_ce, dte_in, dte_out, self.r, iv, "CE", False
                    )
                    net_debit = (lc_in - sc_in) * (1 + self.slippage)
                    risk_pts = max(net_debit * 0.40, 8.0)
                    max_loss_pts = max(net_debit, 1.0)
                    target_pts = net_debit * 0.75

                    best_spread = (lc_best - sc_best) - net_debit
                    end_spread = ((lc_out - sc_out) * (1 - self.slippage)) - net_debit

                    if best_spread >= target_pts:
                        pnl_pts = target_pts
                    elif best_spread >= risk_pts:
                        pnl_pts = max(end_spread, 0.0)
                    else:
                        pnl_pts = max(end_spread, -risk_pts)
                else:
                    setup = "SELL: Bull Put Credit Spread"
                    side = "SELL"
                    leg_count = 2
                    sp_k, lp_k = atm - self.step, atm - (3 * self.step)
                    sp_in = self.pricer.price_and_greeks(spot_in, sp_k, dte_in, self.r, iv, "PE")[0]
                    lp_in = self.pricer.price_and_greeks(spot_in, lp_k, dte_in, self.r, iv, "PE")[0]
                    credit = (sp_in - lp_in) * (1 - self.slippage)

                    sp_out = self.pricer.price_and_greeks(spot_out, sp_k, dte_out, self.r, iv, "PE")[0]
                    lp_out = self.pricer.price_and_greeks(spot_out, lp_k, dte_out, self.r, iv, "PE")[0]
                    debit = (sp_out - lp_out) * (1 + self.slippage)

                    risk_pts = max(credit * 0.60, 8.0)
                    max_loss_pts = max((2 * self.step) - credit, risk_pts)
                    pnl_pts = np.clip(credit - debit, -risk_pts, credit * 0.70)

            elif prev["EMA_20"] < prev["EMA_50"] < prev["SMA_200"] and prev["ADX"] > 22 and prev["RSI"] < 45:
                if ivp <= cfg["deep_itm_put_ivp_max"] and ml_score > cfg["deep_itm_put_ml_min"]:
                    setup = "BUY: Deep ITM Put (>0.70 Delta)"
                    side = "BUY"
                    leg_count = 1
                    strike = atm + (2 * self.step)
                    p_in, p_best, p_worst, p_out, _ = simulate_intraday_leg(
                        self.pricer, spot_in, spot_hi, spot_lo, spot_out, strike, dte_in, dte_out, self.r, iv, "PE", True
                    )
                    entry = p_in * (1 + self.slippage)
                    risk_pts = max(entry * 0.25, 10.0)
                    max_loss_pts = max(entry, 1.0)
                    target_pts = entry * 0.70

                    if (p_best - entry) >= target_pts:
                        pnl_pts = target_pts
                    elif (p_worst - entry) <= -risk_pts:
                        pnl_pts = -risk_pts
                    elif (p_best - entry) >= risk_pts:
                        pnl_pts = max((p_out * (1 - self.slippage)) - entry, 0.0)
                    else:
                        pnl_pts = (p_out * (1 - self.slippage)) - entry
                else:
                    setup = "SELL: Bear Call Credit Spread"
                    side = "SELL"
                    leg_count = 2
                    sc_k, lc_k = atm + self.step, atm + (3 * self.step)
                    sc_in = self.pricer.price_and_greeks(spot_in, sc_k, dte_in, self.r, iv, "CE")[0]
                    lc_in = self.pricer.price_and_greeks(spot_in, lc_k, dte_in, self.r, iv, "CE")[0]
                    credit = (sc_in - lc_in) * (1 - self.slippage)

                    sc_out = self.pricer.price_and_greeks(spot_out, sc_k, dte_out, self.r, iv, "CE")[0]
                    lc_out = self.pricer.price_and_greeks(spot_out, lc_k, dte_out, self.r, iv, "CE")[0]
                    debit = (sc_out - lc_out) * (1 + self.slippage)

                    risk_pts = max(credit * 0.60, 8.0)
                    max_loss_pts = max((2 * self.step) - credit, risk_pts)
                    pnl_pts = np.clip(credit - debit, -risk_pts, credit * 0.70)

            elif prev["ADX"] <= cfg["ic_adx_max"] and ivp >= cfg["ic_ivp_min"] and dt_curr.weekday() != exp_wd:
                setup = "SELL: Iron Condor (Defined Risk)"
                side = "SELL"
                leg_count = 4
                sc, lc = atm + (2 * self.step), atm + (4 * self.step)
                sp, lp = atm - (2 * self.step), atm - (4 * self.step)

                c_in = self.pricer.price_and_greeks(spot_in, sc, dte_in, self.r, iv, "CE")[0] - \
                       self.pricer.price_and_greeks(spot_in, lc, dte_in, self.r, iv, "CE")[0]
                p_in = self.pricer.price_and_greeks(spot_in, sp, dte_in, self.r, iv, "PE")[0] - \
                       self.pricer.price_and_greeks(spot_in, lp, dte_in, self.r, iv, "PE")[0]
                credit = (c_in + p_in) * (1 - self.slippage)

                c_out = self.pricer.price_and_greeks(spot_out, sc, dte_out, self.r, iv, "CE")[0] - \
                        self.pricer.price_and_greeks(spot_out, lc, dte_out, self.r, iv, "CE")[0]
                p_out = self.pricer.price_and_greeks(spot_out, sp, dte_out, self.r, iv, "PE")[0] - \
                        self.pricer.price_and_greeks(spot_out, lp, dte_out, self.r, iv, "PE")[0]
                debit = (c_out + p_out) * (1 + self.slippage)

                risk_pts = max(credit * 0.50, 8.0)
                max_loss_pts = max((2 * self.step) - credit, risk_pts)
                pnl_pts = np.clip(credit - debit, -risk_pts, credit * 0.65)

            if setup and risk_pts > 0:
                effective_risk_pct = self.risk_pct * (0.5 if consecutive_losses >= 3 else 1.0)
                risk_budget = self.capital * effective_risk_pct
                sizing_denom_pts = max(risk_pts, min(max_loss_pts, cfg["default_spread_width_pts"]))
                lots = max(1, int(risk_budget / (sizing_denom_pts * self.lot_size)))

                gross_pnl = pnl_pts * self.lot_size * lots
                charges = 47.5 * leg_count * lots
                net_pnl = max(gross_pnl - charges, -0.015 * self.capital)

                self.capital += net_pnl
                consecutive_losses = 0 if net_pnl > 0 else (consecutive_losses + 1)

                trades.append({
                    "Date": date_str,
                    "Strategy": setup,
                    "Mode": side,
                    "Lots": lots,
                    "Lot_Size": self.lot_size,
                    "IVP": round(ivp, 1),
                    "ADX": round(prev["ADX"], 1),
                    "ML_Score": round(ml_score, 2),
                    "PnL_Pts": round(pnl_pts, 2),
                    "Charges_INR": round(charges, 2),
                    "Net_PnL_INR": round(net_pnl, 2),
                    "Equity": round(self.capital, 2)
                })

        return pd.DataFrame(trades)

    def generate_report(self, res):
        res.to_csv("institutional_options_backtest_v3.csv", index=False)
        wins = res[res["Net_PnL_INR"] > 0]["Net_PnL_INR"]
        losses = res[res["Net_PnL_INR"] <= 0]["Net_PnL_INR"]

        total_ret = ((self.capital / self.initial_capital) - 1.0) * 100.0
        win_rate = (len(wins) / len(res)) * 100.0 if len(res) > 0 else 0.0
        profit_factor = wins.sum() / abs(losses.sum()) if len(losses) > 0 else np.inf
        expectancy = res["Net_PnL_INR"].mean() if len(res) > 0 else 0.0
        equity_curve = res["Equity"]
        max_dd_pct = ((equity_curve - equity_curve.cummax()) / equity_curve.cummax()).min() * 100.0 if len(res) > 0 else 0.0

        if len(res) > 1:
            dates = pd.to_datetime(res["Date"])
            years_span = max((dates.max() - dates.min()).days / 365.25, 0.5)
            trades_per_year = len(res) / years_span
            std_pnl = res["Net_PnL_INR"].std()
            sharpe = (expectancy / std_pnl) * np.sqrt(trades_per_year) if std_pnl > 0 else 0.0
        else:
            trades_per_year = 0.0
            sharpe = 0.0

        calmar = total_ret / abs(max_dd_pct) if max_dd_pct != 0 else np.inf

        print("\n" + "=" * 58)
        print("   INSTITUTIONAL OPTIONS DESK v3 — FINAL REPORT")
        print("=" * 58)
        print(f"Initial Capital       : ₹{self.initial_capital:,.2f}")
        print(f"Final Equity          : ₹{self.capital:,.2f} ({total_ret:+.2f}%)")
        print(f"Total Trades          : {len(res)} (~{trades_per_year:.1f} trades/yr, Max 1/Day)")
        print(f"Win Rate              : {win_rate:.2f}%")
        print(f"Profit Factor         : {profit_factor:.2f}")
        print(f"Expectancy / Trade    : ₹{expectancy:,.2f}")
        print(f"Max Drawdown          : {max_dd_pct:.2f}%")
        print(f"Sharpe Ratio (Trade)  : {sharpe:.2f}")
        print(f"Calmar Ratio          : {calmar:.2f}")
        print("-" * 58)
        print("STRATEGY BREAKDOWN (BUYING vs SELLING):")
        summary = res.groupby("Strategy").agg(
            Trades=("Net_PnL_INR", "count"),
            Win_Rate=("Net_PnL_INR", lambda x: f"{(x > 0).mean()*100:.1f}%"),
            Net_PnL=("Net_PnL_INR", "sum"),
            Avg_PnL=("Net_PnL_INR", "mean")
        )
        print(summary.to_string())
        print("=" * 58)


if __name__ == "__main__":
    bot = InstitutionalOptionsBotV3(
        ticker="^NSEI", capital=500000, risk_pct=0.01,
        lot_size=DEFAULT_LOT_SIZE, step=DEFAULT_STRIKE_STEP
    )
    results = bot.run(start="2020-01-01", end="2026-12-31", use_ml_filter=True)
    bot.generate_report(results)