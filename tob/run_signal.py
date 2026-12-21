"""Upgraded strategy: short-horizon linear signal from TLT's own book + ZB, taker only.

    python run_signal.py

1. Fit the model's coefficients on the train days (1 s horizon, research/signal_regression.py).
2. Grid-search entry/exit thresholds and max holding time on the train days only.
3. Evaluate the best train configuration once on the test days, with latency and fee
   sensitivity, next to the original LinearLeadLagTaker.
Writes results/signal_*.csv and results/signal_backtest.png.
"""
import itertools
import os
import sys
import time

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import run_zb_tlt as R
from backtester import cpp
from backtester.data import MS
from backtester.metrics import daily_frame, markouts, summary

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "research"))
import signal_regression as SR  # noqa: E402

HORIZON_MS = 1000
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
BASE = dict(strategy=1, all_updates=1, clip=100, max_pos=100, tlt_latency_ns=20_000,
            zb_latency_ns=4 * MS, order_latency_ns=20_000)
GRID = dict(entry_edge=[0.2, 0.3, 0.5, 0.7, 1.0],
            exit_edge=[-1.0, -0.5, 0.0, 0.5],
            max_hold_ms=[1000, 10_000, 0])
MIN_TRAIN_SHARES = 20_000   # don't pick a config on a handful of trades


def coef_cols(b):
    return {f"c{i}": float(v) for i, v in enumerate(b)}


def check_signal(data, results, b, n=2000):
    """The C++ strategy's signal at each order vs the Python research features at the same time."""
    worst = 0.0
    count = 0
    for r in results:
        fs = [f for f in r.fills if f.tag in ("buy", "sell")][:n]
        if not fs:
            continue
        s = np.array([f.sent_t for f in fs])
        X = SR.features_at(data[r.day], s)
        pred = SR.predict(X, b)
        worst = max(worst, np.max(np.abs(pred - np.array([f.signal for f in fs]))))
        count += len(fs)
    return count, worst


def main():
    pd.set_option("display.width", 180, "display.max_columns", 30)
    os.makedirs(OUT, exist_ok=True)
    data = R.preload()
    days = sorted(data)
    train, test = days[:R.TRAIN_DAYS], days[R.TRAIN_DAYS:]

    # ---- 1. fit -----------------------------------------------------------
    fit_df = pd.concat([SR.frame(d, data[d], HORIZON_MS) for d in train], ignore_index=True)
    b = SR.fit(fit_df)
    print(f"\nModel ({HORIZON_MS} ms TLT mid move, TLT ticks), fitted on {len(fit_df):,} train decision points:")
    print(pd.Series(b, ["const"] + SR.FEATURES).round(4).to_string())
    coefs = coef_cols(b)

    # ---- 2. tune on train ----------------------------------------------------
    combos = [dict(zip(GRID, v)) for v in itertools.product(*GRID.values())]
    t0 = time.time()
    res = cpp.run_many(data, train, [BASE | coefs | c for c in combos])
    print(f"\nTrain grid: {len(combos)} configs x {len(train)} days in {time.time() - t0:.1f}s")
    rows = []
    for i, c in enumerate(combos):
        s = summary(res[str(i)])
        rows.append({**c, **s[["shares", "pnl_gross", "pnl_net", "net_c_per_share", "win_days",
                               "sharpe_ann"]].to_dict()})
    grid = pd.DataFrame(rows).sort_values("pnl_net", ascending=False)
    grid.to_csv(os.path.join(OUT, "signal_train_grid.csv"), index=False)
    print("Top 10 on train (net $):")
    print(grid.head(10).round(3).to_string(index=False))
    ok = grid[grid.shares >= MIN_TRAIN_SHARES]
    best = ok.iloc[0][list(GRID)].to_dict()
    best["max_hold_ms"] = int(best["max_hold_ms"])
    print(f"\nChosen (best train net with >= {MIN_TRAIN_SHARES:,} shares): {best}")

    # ---- 3. evaluate on test -----------------------------------------------
    chosen = BASE | coefs | best
    lats = [0.0, 1.0, 4.0, 10.0, 50.0]
    variants = {"train": (train, chosen), "test": (test, chosen),
                "test_no_fee": (test, chosen | {"taker_fee": 0.0})}
    variants |= {f"test_lat_{l:g}ms": (test, chosen | {"zb_latency_ns": int(l * MS)}) for l in lats}
    variants["test_tlt_only"] = (test, chosen | {f"c{i}": 0.0 for i in (5, 6, 7, 8, 9)})
    out = {}
    for key, (ds, cfg) in variants.items():
        out[key] = cpp.run_many(data, ds, [cfg])["0"]
    n, worst = check_signal(data, out["test"], b)
    print(f"Signal check: C++ signal vs Python features on {n:,} orders, max abs diff {worst:.2e} ticks")

    base_test = R.run_batch(data, test, R.fit_beta(data, train)[0], [dict()])[0]
    tbl = pd.DataFrame({"LeadLag (old) test": summary(base_test),
                        "Signal train": summary(out["train"]), "Signal test": summary(out["test"]),
                        "Signal test, no fee": summary(out["test_no_fee"]),
                        "Signal test, TLT-only model": summary(out["test_tlt_only"])})
    print("\n" + tbl.round(4).to_string())
    mk = pd.DataFrame({"LeadLag test": markouts(base_test), "Signal train": markouts(out["train"]),
                       "Signal test": markouts(out["test"])})
    print("\nEntry markouts (cents/share vs TLT mid, before fees):")
    print(mk.round(3).T.to_string())
    lat_tbl = pd.DataFrame({f"{l:g}": summary(out[f"test_lat_{l:g}ms"])[["shares", "pnl_net", "net_c_per_share"]]
                            for l in lats}).T
    lat_tbl.index.name = "zb_latency_ms"
    print("\nTest, by ZB feed latency:")
    print(lat_tbl.round(3).to_string())
    daily = daily_frame(out["test"])
    print("\nTest days:")
    print(daily.round(2).to_string())
    tbl.to_csv(os.path.join(OUT, "signal_summary.csv"))
    daily.to_csv(os.path.join(OUT, "signal_daily_test.csv"))

    # ---- charts ----------------------------------------------------------------
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.5))
    ax = axes[0]
    d_all = daily_frame(out["train"] + out["test"])
    x = pd.to_datetime(d_all.index)
    ax.plot(x, d_all.pnl_gross.cumsum(), marker="o", label="gross")
    ax.plot(x, d_all.pnl_net.cumsum(), marker="o", label="net of fees")
    ax.axvline(pd.to_datetime(test[0]), color="k", ls="--", lw=0.8)
    ax.text(pd.to_datetime(test[0]), ax.get_ylim()[1], " test", va="top")
    ax.set_title("Signal taker cumulative P&L ($)"); ax.legend(); ax.grid(True)
    ax.tick_params(axis="x", rotation=45)

    ax = axes[1]
    h = np.array([int(c[:-2]) for c in mk.index])
    for col in mk:
        ax.plot(h[1:] / 1000, mk[col].iloc[1:], marker="o", label=col)
    ax.axhline(0.30, color="gray", ls="--", label="taker fee")
    ax.axhline(0, color="k", lw=0.8)
    ax.set_xscale("log"); ax.set_xlabel("seconds after fill"); ax.set_ylabel("cents/share")
    ax.set_title("Entry markouts"); ax.legend(fontsize=8); ax.grid(True)

    ax = axes[2]
    ax.bar([f"{l:g}" for l in lats], lat_tbl.net_c_per_share)
    ax.axhline(0, color="k", lw=0.8)
    ax.set_xlabel("ZB feed latency (ms)"); ax.set_ylabel("net cents/share")
    ax.set_title("Test: latency sensitivity"); ax.grid(True, axis="y")
    plt.tight_layout()
    fig.savefig(os.path.join(OUT, "signal_backtest.png"), dpi=120)
    print(f"\nWrote {OUT}/signal_backtest.png")


if __name__ == "__main__":
    main()
