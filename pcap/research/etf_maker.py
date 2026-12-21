"""Preliminary: is there room for a TLT-aware passive quoter in the bond ETFs?

    python pcap/research/etf_maker.py

For every displayed execution (ITCH E and C) in each ETF, 09:31-15:55 ET, all days:
  passive P&L = resting side x (ETF mid H later - execution price), cents/share, before the
  rebate: what the liquidity provider earned. H = 1 s, 10 s, 60 s.
Split by whether TLT had just moved in the aggressor's direction (TLT mid change over the
50 ms before the trade, as seen 20 us late, of at least half a tick): those are the fills a
quoter that watches TLT and cancels on its moves could largely avoid. Also counts how many
shares trade per day, which caps what any quoter could earn.
"""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
import pcapbt as P                                         # noqa: E402

sys.path.insert(0, os.path.join(PCAP, "tests"))
from check_queue import ITCH                               # noqa: E402

MS, US = 1_000_000, 1_000
H_MS = [1000, 10_000, 60_000]
LOOK_MS = 50


def asof(t, v, when):
    return v[np.maximum(np.searchsorted(t, when, side="right") - 1, 0)]


def trades(day, sym):
    r = np.fromfile(os.path.join(P.DATA, day, "etf", f"{sym}.itch.bin"), dtype=ITCH)
    ty = r["type"].view("S1").ravel()
    side = {}
    for i in np.nonzero(np.isin(ty, [b"A", b"F"]))[0]:
        side[int(r["ref"][i])] = int(r["side"][i])
    for i in np.nonzero(ty == b"U")[0]:                   # replace keeps the side
        side[int(r["new_ref"][i])] = side.get(int(r["ref"][i]), 0)
    ex = np.nonzero(np.isin(ty, [b"E", b"C"]))[0]
    rs = np.array([side.get(int(x), 0) for x in r["ref"][ex]])
    t = r["ts"][ex].astype(np.int64)
    sh = r["shares"][ex].astype(np.int64)
    px = np.where(ty[ex] == b"C", r["price"][ex], 0).astype(np.float64) * 1e-4
    return t, np.where(rs == ord("B"), 1, np.where(rs == ord("S"), -1, 0)), sh, px


def main():
    pd.set_option("display.width", 220)
    rows = []
    for d in P.days():
        lo, hi = P.at(d, "09:31"), P.at(d, "15:55")
        tlt = P.load_tob(d, "tlt")
        for s in P.ETFS:
            q = P.load_tob(d, s)
            t, rs, sh, px = trades(d, s)
            k = (t >= lo) & (t < hi) & (rs != 0)
            t, rs, sh, px = t[k], rs[k], sh[k], px[k]
            # E messages carry no price: the resting order's price is the touch just before
            touch = np.where(rs > 0, asof(q.t, q.bid, t - 1), asof(q.t, q.ask, t - 1))
            px = np.where(px > 0, px, touch)
            sp = asof(q.t, q.ask - q.bid, t - 1) * 100
            seen = t + 20 * US
            tm = (asof(tlt.t, tlt.mid, seen - 20 * US) - asof(tlt.t, tlt.mid, seen - 20 * US - LOOK_MS * MS)) * 100
            informed = (-rs * tm) >= 0.5                        # TLT moved the aggressor's way
            df = pd.DataFrame({"sym": s, "day": d, "shares": sh, "informed": informed, "spread": sp})
            for H in H_MS:
                df[f"mk_{H}"] = rs * (asof(q.t, q.mid, t + H * MS) - px) * 100
            rows.append(df)
    a = pd.concat(rows, ignore_index=True)
    nd = a.day.nunique()

    def wavg(g, c):
        return np.average(g[c], weights=g.shares)

    out = []
    for s, g in a.groupby("sym", sort=False):
        r = dict(sym=s, shares_per_day=g.shares.sum() / nd, trades_per_day=len(g) / nd,
                 spread_at_trade_c=wavg(g, "spread"), informed_share=np.average(g.informed, weights=g.shares))
        for H in H_MS:
            r[f"passive_{H // 1000}s_c"] = wavg(g, f"mk_{H}")
        for lab, gg in (("uninformed", g[~g.informed]), ("informed", g[g.informed])):
            r[f"{lab}_10s_c"] = wavg(gg, "mk_10000") if len(gg) else np.nan
        # daily gross earned by liquidity providers on uninformed fills, before rebate
        r["uninformed_$_per_day"] = (g[~g.informed].shares * g[~g.informed].mk_10000).sum() / 100 / nd
        # day-to-day stability of the uninformed markout
        dd = g[~g.informed].groupby("day").apply(lambda x: wavg(x, "mk_10000"), include_groups=False)
        r["uninformed_10s_positive_days"] = float((dd > 0.2).mean())
        out.append(r)
    t = pd.DataFrame(out).set_index("sym")
    print(f"Passive side of displayed executions, {nd} days, 09:31-15:55 ET; markouts in c/share before the 0.20c "
          f"rebate (share-weighted). 'informed' = TLT moved >= half a tick the aggressor's way in the {LOOK_MS} ms before.")
    print(t.round(3).to_string())
    t.to_csv(os.path.join(PCAP, "results", "etf_maker.csv"))


if __name__ == "__main__":
    np.seterr(all="ignore")
    main()
