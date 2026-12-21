"""Backtest: read CME ZB (front month) quotes, take liquidity in Nasdaq TLT.

    python run_zb_tlt.py              # C++ engine (cpp/backtest.cpp, compiled on first use)
    python run_zb_tlt.py --engine py  # pure-Python engine, same results, slower

1. Fit the linear relation  dTLT = beta * dZB  on the first TRAIN_DAYS days (60 s grid).
2. Run the taker on the remaining (out-of-sample) days with a base configuration.
3. Sweep the entry edge and the CME->Nasdaq latency, and the offset half-life.
Writes tables and charts to results/.
"""
import argparse
import os
import time

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from backtester import cpp
from backtester.data import MS, NS, US, at, available_days, load_day
from backtester.engine import Backtester, Config
from backtester.metrics import daily_frame, fills_frame, markouts, summary
from backtester.strategies import LinearLeadLagTaker

TRAIN_DAYS = 6
BETA_GRID_S = 60
BASE = dict(edge=0.01, clip=100, max_pos=500, halflife_s=10.0)
BASE_ZB_LATENCY_MS = 4.0          # Aurora -> Carteret by microwave, roughly
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
ENGINE = "cpp"


def preload():
    """Each day's TLT and ZB, trimmed to around the regular session to save memory."""
    data = {}
    for day in available_days():
        d = load_day(day, ("TLT", "ZB"))
        lo, hi = at(day, "09:25"), at(day, "16:01")
        if "TLT" not in d or "ZB" not in d:
            continue
        d = {k: q.slice(lo, hi) for k, q in d.items()}
        if len(d["TLT"].t) < 1000:      # Nasdaq holiday
            continue
        data[day] = d
        print(f"  {day}: TLT {len(d['TLT'].t):,} quotes, {d['ZB'].contract} {len(d['ZB'].t):,} quotes")
    return data


def fit_beta(data, days):
    """OLS (no intercept) of TLT mid changes on ZB mid changes, on a grid, regular session."""
    sxy = sxx = syy = 0.0
    for day in days:
        grid = np.arange(at(day, "09:30"), at(day, "16:00"), BETA_GRID_S * NS)
        mids = {}
        for n in ("TLT", "ZB"):
            q = data[day][n]
            mids[n] = q.mid[np.maximum(q.index_at(grid), 0)]
        dy, dx = np.diff(mids["TLT"]), np.diff(mids["ZB"])
        sxy, sxx, syy = sxy + dx @ dy, sxx + dx @ dx, syy + dy @ dy
    return sxy / sxx, sxy**2 / (sxx * syy)


def run_batch(data, days, beta, variants):
    """One result list per variant; a variant is a dict of overrides of BASE, plus
    zb_latency_ms and all_updates. The C++ engine runs them all in one process."""
    specs = []
    for v in variants:
        v = dict(v)
        lat = v.pop("zb_latency_ms", BASE_ZB_LATENCY_MS)
        all_updates = v.pop("all_updates", False)
        specs.append((BASE | {"leader_only": True} | v, lat, all_updates))
    if ENGINE == "py":
        out = []
        for p, lat, au in specs:
            cfg = Config(feed_latency_ns={"TLT": 20 * US, "ZB": int(lat * MS)}, all_updates=au)
            out.append(Backtester(LinearLeadLagTaker(beta, **p), cfg).run(days, lambda d: data[d]))
        return out
    base_cfg = Config()
    rows = [dict(id=str(i), beta=beta, edge=p["edge"], clip=p["clip"], max_pos=p["max_pos"],
                 halflife_s=p["halflife_s"], tlt_latency_ns=base_cfg.feed_latency_ns["TLT"],
                 zb_latency_ns=int(lat * MS), order_latency_ns=base_cfg.order_latency_ns,
                 leader_only=p["leader_only"], all_updates=au) for i, (p, lat, au) in enumerate(specs)]
    res = cpp.run_many(data, days, rows)
    return [res[str(i)] for i in range(len(rows))]


def run(data, days, beta, **variant):
    return run_batch(data, days, beta, [variant])[0]


def main():
    global ENGINE
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["cpp", "py"], default="cpp")
    ENGINE = ap.parse_args().engine
    os.makedirs(OUT, exist_ok=True)
    pd.set_option("display.width", 160, "display.max_columns", 20)
    print("Loading data")
    data = preload()
    days = sorted(data)
    train, test = days[:TRAIN_DAYS], days[TRAIN_DAYS:]
    print(f"{len(days)} days; train {train[0]}..{train[-1]}, test {test[0]}..{test[-1]}")

    beta, r2 = fit_beta(data, train)
    print(f"\nbeta (TLT $ per ZB point, {BETA_GRID_S}s grid, train days) = {beta:.4f}, R^2 = {r2:.3f}")
    print(f"one ZB tick (1/32) implies {100 * beta / 32:.2f} cents in TLT")

    # ---- base run ------------------------------------------------------
    t0 = time.time()
    res_train = run(data, train, beta)
    res_test = run(data, test, beta)
    print(f"\nBase config {BASE}, ZB feed latency {BASE_ZB_LATENCY_MS} ms, {ENGINE} engine "
          f"({time.time() - t0:.1f}s for {len(days)} days)")
    base_tbl = pd.DataFrame({"train (in-sample beta)": summary(res_train), "test": summary(res_test)})
    print(base_tbl.round(4).to_string())
    print("\nTest days:")
    daily = daily_frame(res_test)
    print(daily.round(2).to_string())
    mk = pd.DataFrame({"train": markouts(res_train), "test": markouts(res_test)})
    print("\nMarkouts (cents/share, + = good; 0ms = minus half-spread paid):")
    print(mk.round(3).T.to_string())
    fills_frame(res_test).to_csv(os.path.join(OUT, "fills_test.csv"), index=False)
    daily.to_csv(os.path.join(OUT, "daily_test.csv"))

    # ---- sweeps (test days) -------------------------------------------
    edges = [0.005, 0.01, 0.015, 0.02, 0.03, 0.05]
    lats = [0.0, 1.0, 4.0, 10.0, 50.0]
    print("\nSweep: entry edge x ZB feed latency (test days)")
    t0 = time.time()
    grid = [(lat, e) for lat in lats for e in edges]
    batch = run_batch(data, test, beta, [dict(zb_latency_ms=lat, edge=e) for lat, e in grid])
    print(f"  ({len(grid)} runs in {time.time() - t0:.1f}s)")
    rows = []
    for (lat, e), res in zip(grid, batch):
            s = summary(res)
            m = markouts(res, [1000])
            rows.append({"latency_ms": lat, "edge_c": 100 * e, **s[["shares", "fill_rate", "pnl_gross",
                         "pnl_net", "gross_c_per_share", "net_c_per_share", "sharpe_ann"]].to_dict(),
                         "markout_1s_c": m.iloc[0]})
            print(f"  lat {lat:>4} ms  edge {100 * e:>4.1f}c  shares {s.shares:>9,.0f}  "
                  f"gross {s.gross_c_per_share:6.3f}c/sh  net {s.net_c_per_share:6.3f}c/sh  "
                  f"net ${s.pnl_net:>9,.0f}")
    sweep = pd.DataFrame(rows)
    sweep.to_csv(os.path.join(OUT, "sweep_edge_latency.csv"), index=False)

    print("\nSweep: offset half-life (test days, base edge and latency)")
    hl_rows = []
    hls = [1.0, 5.0, 10.0, 30.0, 120.0]
    for hl, res in zip(hls, run_batch(data, test, beta, [dict(halflife_s=hl) for hl in hls])):
        s = summary(res)
        hl_rows.append({"halflife_s": hl, **s[["shares", "pnl_net", "gross_c_per_share",
                                               "net_c_per_share", "sharpe_ann"]].to_dict()})
    hl_tbl = pd.DataFrame(hl_rows).set_index("halflife_s")
    print(hl_tbl.round(3).to_string())

    print("\nFor comparison: also acting on TLT's own quote updates (leader_only=False), test days")
    cmp_rows = {}
    for lo_, r in zip((True, False), run_batch(data, test, beta, [dict(leader_only=True),
                                                               dict(leader_only=False)])):
        cmp_rows[f"leader_only={lo_}"] = pd.concat([summary(r), markouts(r, [0, 1000, 60_000])])
    print(pd.DataFrame(cmp_rows).round(3).to_string())

    # ---- charts --------------------------------------------------------
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.5))
    allres = res_train + res_test
    d_all = daily_frame(allres)
    ax = axes[0]
    ax.plot(pd.to_datetime(d_all.index), d_all.pnl_gross.cumsum(), marker="o", label="gross")
    ax.plot(pd.to_datetime(d_all.index), d_all.pnl_net.cumsum(), marker="o", label="net of fees")
    ax.axvline(pd.to_datetime(test[0]), color="k", ls="--", lw=0.8)
    ax.text(pd.to_datetime(test[0]), ax.get_ylim()[1], " test", va="top")
    ax.set_title(f"Base config cumulative P&L ($), clip {BASE['clip']}")
    ax.legend(); ax.grid(True); ax.tick_params(axis="x", rotation=45)

    ax = axes[1]
    h = [int(c[:-2]) for c in mk.index]
    ax.plot(np.array(h[1:]) / 1000, mk.test.iloc[1:], marker="o")
    ax.axhline(mk.test.iloc[0], color="r", ls=":", label=f"at fill ({mk.test.iloc[0]:.2f}c)")
    ax.axhline(0.30, color="gray", ls="--", label="taker fee (0.30c)")
    ax.set_xscale("log"); ax.set_xlabel("seconds after fill"); ax.set_ylabel("cents/share")
    ax.set_title("Markout vs TLT mid (test)"); ax.legend(); ax.grid(True)

    ax = axes[2]
    piv = sweep.pivot(index="latency_ms", columns="edge_c", values="net_c_per_share")
    im = ax.imshow(piv.values, cmap="RdYlGn", aspect="auto",
                   vmin=-np.nanmax(abs(piv.values)), vmax=np.nanmax(abs(piv.values)))
    ax.set_xticks(range(len(piv.columns)), [f"{c:g}" for c in piv.columns])
    ax.set_yticks(range(len(piv.index)), [f"{i:g}" for i in piv.index])
    for i in range(piv.shape[0]):
        for j in range(piv.shape[1]):
            ax.text(j, i, f"{piv.values[i, j]:.2f}", ha="center", va="center", fontsize=8)
    ax.set_xlabel("entry edge (cents)"); ax.set_ylabel("ZB feed latency (ms)")
    ax.set_title("Net cents/share (test)"); fig.colorbar(im, ax=ax)
    plt.tight_layout()
    fig.savefig(os.path.join(OUT, "zb_tlt_backtest.png"), dpi=120)
    print(f"\nWrote {OUT}/zb_tlt_backtest.png and CSVs")


if __name__ == "__main__":
    main()
