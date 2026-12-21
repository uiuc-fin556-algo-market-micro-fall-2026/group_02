"""Lead: taker in, passive out. Does exiting with a resting order rescue the ZB->TLT taker?

    python pcap/research/hybrid.py            (writes pcap/results/hybrid_*)

SignalTaker enters with an IOC when the 1 s model's edge beats entry_edge (ZB on capture
time + 4 ms). Two exit families, both tuned on February only:
  ioc:      cross out when the model points the other way by exit_edge, or after max_hold
  passive:  rest a post-only exit at the far touch right away; cancel it and cross out on the
            same stop conditions
The best setting of each family (by February net P&L per day) runs once on March-April.
"""
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
sys.path.insert(0, HERE)
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402
import run_queue as RQ                                     # noqa: E402
from backtester.metrics import daily_frame, markouts      # noqa: E402

OUT = os.path.join(PCAP, "results")
BASE = dict(strategy=1, clip=100, max_pos=100, cme_latency_ms=4.0, nasdaq_feed_latency_ms=0.02, order_latency_ms=0.02)
GRID = {"ioc": dict(passive_exit=[0], entry_edge=[0.1, 0.2, 0.3], exit_edge=[0.0, 0.3, 0.5], max_hold_ms=[0, 10_000, 60_000]),
        "passive": dict(passive_exit=[1], entry_edge=[0.1, 0.2, 0.3], exit_edge=[0.0, 0.3, 0.6, 99.0],
                        max_hold_ms=[10_000, 60_000])}


def combos(g):
    return [dict(zip(g, v)) for v in pd.MultiIndex.from_product(g.values())]


def main():
    pd.set_option("display.width", 220, "display.max_columns", 30)
    np.seterr(all="ignore")
    days = P.days()
    train, test = [d for d in days if d < RP.TRAIN_END], [d for d in days if d >= RP.TRAIN_END]
    b, _ = RQ.models()
    coefs = {f"c{i}": float(v) for i, v in enumerate(b)}
    chosen = {}
    for fam, g in GRID.items():
        cs = combos(g)
        t0 = time.time()
        res = P.run_many(train, [BASE | coefs | c for c in cs], keep_quotes=False)
        t = pd.DataFrame([c | {k: v for k, v in RQ.stats(res[str(i)]).items()
                               if k in ("round trips/day", "maker %", "net c/sh", "net $/day", "days > 0")}
                          for i, c in enumerate(cs)]).sort_values("net $/day", ascending=False)
        print(f"\nFebruary tuning, {fam} exits ({len(cs)} settings, {time.time() - t0:.0f}s); top 5:")
        print(t.head(5).round(3).to_string(index=False))
        chosen[fam] = {k: t.iloc[0][k] for k in g}
        t.to_csv(os.path.join(OUT, f"hybrid_tuning_{fam}.csv"), index=False)
    cfgs = {f"{fam} exits (chosen on Feb)": BASE | coefs | c for fam, c in chosen.items()}
    # same entries as the chosen passive setting, but IOC exits: isolates the exit's effect
    p = chosen["passive"]
    cfgs["same entries, ioc exits"] = BASE | coefs | p | {"passive_exit": 0}
    res = P.run_many(test, list(cfgs.values()))
    print("\nchosen:", {k: {kk: float(vv) for kk, vv in v.items()} for k, v in chosen.items()})
    tbl = pd.DataFrame({n: RQ.stats(res[str(i)]) for i, n in enumerate(cfgs)}).T
    print(f"\nTest, March-April ({len(test)} days):")
    print(tbl[["round trips/day", "maker %", "gross c/sh", "net c/sh", "net $", "days > 0", "net $ w/o best 3 days",
               "net $ w/o worst 3 days"]].round(3).to_string())
    for i, n in enumerate(cfgs):
        d = daily_frame(res[str(i)])
        m = d.groupby(d.index.str[:6]).agg(net=("pnl_net", "sum"), shares=("shares", "sum"))
        m["net c/sh"] = 100 * m.net / m.shares
        f = pd.DataFrame([{"tag": x.tag} for r in res[str(i)] for x in r.fills])
        print(f"  {n}: by month {m.round(3).to_dict('index')}; exits {f.tag.value_counts().to_dict()}")
        print(f"    entry markouts (c/sh): {markouts(res[str(i)]).round(3).to_dict()}")
    tbl.to_csv(os.path.join(OUT, "hybrid_test.csv"))


if __name__ == "__main__":
    main()
