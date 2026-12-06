import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

def run_desk_analytics(csv_path="institutional_options_backtest_v3.csv", initial_capital=500000):
    df = pd.read_csv(csv_path)
    df["Date"] = pd.to_datetime(df["Date"])
    df["Peak"] = df["Equity"].cummax()
    df["Drawdown_Pct"] = ((df["Equity"] - df["Peak"]) / df["Peak"]) * 100

    # 1. MONTE CARLO SIMULATION (1,000 SHUFFLED TRADE SEQUENCES)
    np.random.seed(42)
    pnls = df["Net_PnL_INR"].values
    mc_final_equities = []
    mc_max_dds = []

    for _ in range(1000):
        shuffled = np.random.choice(pnls, size=len(pnls), replace=True)
        eq = initial_capital + np.cumsum(shuffled)
        peak = np.maximum.accumulate(eq)
        dd = ((eq - peak) / peak).min() * 100
        mc_final_equities.append(eq[-1])
        mc_max_dds.append(dd)

    print("\n" + "=" * 55)
    print("   MONTE CARLO STRESS TEST (1,000 SIMULATIONS)")
    print("=" * 55)
    print(f"Median Final Equity (50th %ile) : ₹{np.percentile(mc_final_equities, 50):,.2f}")
    print(f"Conservative Equity (5th %ile)  : ₹{np.percentile(mc_final_equities, 5):,.2f}")
    print(f"Median Max Drawdown             : {np.percentile(mc_max_dds, 50):.2f}%")
    print(f"Worst-Case 95% Tail Drawdown    : {np.percentile(mc_max_dds, 5):.2f}%")
    print("=" * 55)

    # 2. PLOT EQUITY CURVE, DRAWDOWN & STRATEGY PNL
    fig, axes = plt.subplots(3, 1, figsize=(12, 11))
    fig.suptitle("Apex Options Desk — Institutional Backtest & Risk Analytics", fontsize=14, fontweight="bold")

    # Equity Curve
    axes[0].plot(df["Date"], df["Equity"], color="#1f77b4", linewidth=2, label="Equity Curve (INR)")
    axes[0].fill_between(df["Date"], initial_capital, df["Equity"], color="#1f77b4", alpha=0.15)
    axes[0].set_title("Out-of-Sample Equity Growth")
    axes[0].set_ylabel("Capital (₹)")
    axes[0].grid(True, alpha=0.3)
    axes[0].legend()

    # Underwater Drawdown
    axes[1].fill_between(df["Date"], df["Drawdown_Pct"], 0, color="#d62728", alpha=0.4)
    axes[1].plot(df["Date"], df["Drawdown_Pct"], color="#d62728", linewidth=1)
    axes[1].set_title("Drawdown Profile (%)")
    axes[1].set_ylabel("Drawdown %")
    axes[1].grid(True, alpha=0.3)

    # Strategy PnL Bar Chart
    strat_pnl = df.groupby("Strategy")["Net_PnL_INR"].sum().sort_values()
    colors = ["#2ca02c" if v > 0 else "#d62728" for v in strat_pnl.values]
    axes[2].barh(strat_pnl.index, strat_pnl.values, color=colors)
    axes[2].set_title("Net Profit Contribution by Strategy (Buying vs Selling)")
    axes[2].set_xlabel("Net PnL (₹)")
    axes[2].grid(True, alpha=0.3)

    plt.tight_layout()
    plt.savefig("desk_performance_dashboard.png", dpi=150)
    print("Dashboard chart saved -> desk_performance_dashboard.png")

if __name__ == "__main__":
    run_desk_analytics()