"""QueueMaker: a queue-aware passive strategy, end to end.

    python pcap/run_queue.py            (writes pcap/results/queue_*)

1. Models, all fitted on February only:
   - the 1 s signal model (same as the fill study: ZB on capture time)
   - the fill-value model: what a passive fill would be worth (10 s markout + 0.20c rebate),
     from the state just before it, fitted on the fill study's February QueueProbe fills
2. Tune thresholds on February only (a small grid), pick the best by mean daily net P&L.
3. Run the chosen settings once on March-April: totals, by month, by day volatility, without
   the best days; next to a naive version that always joins and never cancels.
4. Stress tests on March-April: slower cancels, and hidden size ahead of us in the queue.
"""
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "research"))
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402
from backtester.metrics import daily_frame, markouts, summary   # noqa: E402

OUT = os.path.join(HERE, "results")
FEATS = ["clast_sig", "clast_imb", "clast_zb10", "clast_zb1000", "clast_tlt1s", "clast_log_level",
         "clast_in_queue_s", "clast_spread"]          # same order as Config::w[1..8] in backtest.cpp
GRID = dict(join_thr=[0.0, 0.2, 0.4], cancel_thr=[-0.2, 0.0], exit_thr=[-0.8, -0.4, 0.0],
            exit_cross_after_s=[30, 120])


def models():
    """(signal coefficients b, fill-value weights w), both from February."""
    import fill_study as FS
    days = P.days()
    b = FS.coefs([d for d in days if d < RP.TRAIN_END])
    rows = pd.read_parquet(os.path.join(OUT, "fill_study_rows.parquet"))
    tr = rows[(rows.day < RP.TRAIN_END) & rows.filled].dropna(subset=FEATS)
    X = np.column_stack([np.ones(len(tr))] + [tr[c].to_numpy() for c in FEATS])
    w = np.linalg.lstsq(X, tr.value.to_numpy(), rcond=None)[0]
    return np.asarray(b), w


def base_config(b, w, **kw):
    c = dict(strategy=3, clip=100, max_pos=100, cme_latency_ms=4.0, nasdaq_feed_latency_ms=0.02,
             order_latency_ms=0.02, join_thr=0.2, cancel_thr=0.0, exit_thr=-0.4, exit_cross_after_s=120)
    c |= {f"c{i}": float(v) for i, v in enumerate(b)}
    c |= {f"w{i}": float(v) for i, v in enumerate(w)}
    return c | kw


def naive_config(b, w, **kw):
    """Always join both sides when flat, never cancel, exit passively; cross after the timeout."""
    c = base_config(b, w, **kw)
    c |= {f"w{i}": 0.0 for i in range(len(w))}
    c["w0"] = 1.0
    return c


def stats(res):
    s = summary(res)
    d = daily_frame(res)
    o = pd.concat([r.orders for r in res if r.orders is not None and len(r.orders)])
    fills = pd.DataFrame([{"tag": f.tag, "qty": f.qty, "maker": f.maker} for r in res for f in r.fills])
    rt = (fills.tag.isin(["buy", "sell"])).sum()
    srt = d.pnl_net.sort_values()
    return {"days": len(d), "orders/day": len(o) / len(d), "round trips/day": rt / len(d),
            "shares": s.shares, "maker %": 100 * (fills.qty * fills.maker).sum() / fills.qty.sum(),
            "crossed exits %": 100 * (fills.tag == "exit_cross").sum() / max(rt, 1),
            "gross c/sh": s.gross_c_per_share, "net c/sh": s.net_c_per_share, "net $": s.pnl_net,
            "net $/day": s.pnl_net / len(d), "days > 0": (d.pnl_net > 0).mean(),
            "net $ w/o best 3 days": srt.iloc[:-3].sum(), "net $ w/o worst 3 days": srt.iloc[3:].sum()}


def day_vol(days):
    v = {}
    for d in days:
        q = P.load_tob(d, "tlt")
        g = np.arange(P.at(d, "09:35"), P.at(d, "15:55"), 60 * 1_000_000_000)
        i = q.index_at(g)
        v[d] = np.std(np.diff((q.bid[i] + q.ask[i]) / 2)) * 100
    return pd.Series(v)


def main():
    pd.set_option("display.width", 220, "display.max_columns", 30)
    np.seterr(all="ignore")
    os.makedirs(OUT, exist_ok=True)
    days = P.days()
    train, test = [d for d in days if d < RP.TRAIN_END], [d for d in days if d >= RP.TRAIN_END]
    b, w = models()
    names = ["const"] + [f[6:] for f in FEATS]
    print("Fill-value model (Feb QueueProbe fills; cents/share):", dict(zip(names, np.round(w, 3))))

    # 2. tune on February ---------------------------------------------------------------------
    keys = list(GRID)
    combos = [dict(zip(keys, v)) for v in pd.MultiIndex.from_product(GRID.values())]
    combos = [c for c in combos if c["cancel_thr"] <= c["join_thr"]]
    t0 = time.time()
    res = P.run_many(train, [base_config(b, w, **c) for c in combos], keep_quotes=False)
    tune = pd.DataFrame([c | {k: v for k, v in stats(res[str(i)]).items()
                              if k in ("orders/day", "round trips/day", "net c/sh", "net $/day", "days > 0")}
                         for i, c in enumerate(combos)]).sort_values("net $/day", ascending=False)
    print(f"\nTuning on February ({len(combos)} settings x {len(train)} days, {time.time() - t0:.0f}s); top 8:")
    print(tune.head(8).round(3).to_string(index=False))
    print("worst 3:")
    print(tune.tail(3).round(3).to_string(index=False))
    best = {k: tune.iloc[0][k] for k in keys}
    print("chosen:", best)

    # 3. test ---------------------------------------------------------------------------------
    cfgs = {"QueueMaker (chosen)": base_config(b, w, **best), "naive: always join, never cancel": naive_config(b, w, **best)}
    out = P.run_many(test, list(cfgs.values()))
    main_res = out["0"]
    tbl = pd.DataFrame({name: stats(out[str(i)]) for i, name in enumerate(cfgs)}).T
    print(f"\nTest, March-April ({len(test)} days):")
    print(tbl.round(3).to_string())
    print("\nEntry markouts, cents/share vs mid (QueueMaker):", markouts(main_res).round(3).to_dict())
    fl = pd.DataFrame([{"tag": f.tag, "fee": f.fee, "qty": f.qty} for r in main_res for f in r.fills])
    print("fills by tag:", fl.tag.value_counts().to_dict())

    vol = day_vol(test)
    terc = pd.qcut(vol, 3, labels=["calm", "mid", "volatile"])
    d = daily_frame(main_res)
    d["month"], d["regime"] = d.index.str[:6], terc.reindex(d.index).to_numpy()
    print("\nQueueMaker by month and by day volatility (net $ and c/share):")
    for col in ("month", "regime"):
        g = d.groupby(col, observed=True).agg(days=("pnl_net", "size"), net=("pnl_net", "sum"),
                                              shares=("shares", "sum"), days_pos=("pnl_net", lambda x: (x > 0).mean()))
        g["net c/sh"] = 100 * g.net / g.shares
        print(g.round(3).to_string())
    print("best 3 days:", d.pnl_net.sort_values().tail(3).round(1).to_dict(),
          "| worst 3:", d.pnl_net.sort_values().head(3).round(1).to_dict())

    # 4. stress ---------------------------------------------------------------------------------
    stress = {"as tested": {}, "cancels +1 ms": {"cancel_extra_latency_ms": 1.0},
              "cancels +4 ms": {"cancel_extra_latency_ms": 4.0},
              "hidden size ahead = 0.5x displayed": {"queue_phantom": 0.5},
              "hidden size ahead = 1x displayed": {"queue_phantom": 1.0},
              "cancels +1 ms and 0.5x hidden ahead": {"cancel_extra_latency_ms": 1.0, "queue_phantom": 0.5},
              "order latency 100 us": {"order_latency_ms": 0.1}}
    sres = P.run_many(test, [base_config(b, w, **best, **v) for v in stress.values()], keep_quotes=False)
    st = pd.DataFrame({name: stats(sres[str(i)]) for i, name in enumerate(stress)}).T
    print("\nStress tests on March-April (same settings):")
    print(st[["round trips/day", "maker %", "crossed exits %", "gross c/sh", "net c/sh", "net $", "days > 0",
              "net $ w/o best 3 days"]].round(3).to_string())

    tune.to_csv(os.path.join(OUT, "queue_tuning_feb.csv"), index=False)
    tbl.to_csv(os.path.join(OUT, "queue_test.csv"))
    st.to_csv(os.path.join(OUT, "queue_stress.csv"))
    d.to_csv(os.path.join(OUT, "queue_daily_test.csv"))


if __name__ == "__main__":
    main()
