"""Event study: at each ZB mid change, what does taking TLT in the same direction earn?

For each ZB mid change at exchange time t, the order reaches Nasdaq at
ta = t + ZB feed latency + order latency. We 'take' TLT at the touch in force at ta
in the direction of the ZB move, and mark against TLT's mid h later.
Results in cents/share, before the 0.30c taker fee. Splits by event features.
"""
import os
import sys
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import run_zb_tlt as R
from backtester.data import MS, at

LAT = 4 * MS + 20_000
H_MS = [10, 100, 1000, 10_000]


def events(day, d, beta):
    z, q = d["ZB"], d["TLT"]
    lo, hi = at(day, "09:31"), at(day, "15:55")
    zm = z.mid
    ch = np.flatnonzero(np.diff(zm) != 0) + 1
    ch = ch[(z.t[ch] >= lo) & (z.t[ch] < hi)]
    t = z.t[ch]
    dz = (zm[ch] - zm[ch - 1]) / (1 / 32)          # ZB ticks
    side = np.sign(dz)
    both = (np.sign(z.bid[ch] - z.bid[ch - 1]) == side) & (np.sign(z.ask[ch] - z.ask[ch - 1]) == side)
    # ZB move over the last 1s / 10ms (momentum context)
    i0 = z.index_at(t - 1000 * MS); dz1s = (zm[ch] - zm[np.maximum(i0, 0)]) * 32
    # TLT at the moment of the ZB event and at our arrival
    j0, ja = q.index_at(t), q.index_at(t + LAT)
    tlt_moved = (q.bid[ja] != q.bid[j0]) | (q.ask[ja] != q.ask[j0])
    px = np.where(side > 0, q.ask[ja], q.bid[ja])
    spread = np.round((q.ask[ja] - q.bid[ja]) / 0.01).astype(int)
    take_sz = np.where(side > 0, q.asz[ja], q.bsz[ja])
    opp_sz = np.where(side > 0, q.bsz[ja], q.asz[ja])
    imb = (opp_sz - take_sz) / (opp_sz + take_sz)     # + = book leans our way
    # how long since TLT's mid last changed (staleness) at t
    tm = q.mid
    last_change = np.r_[0, np.flatnonzero(np.diff(tm) != 0) + 1]
    k = np.searchsorted(last_change, j0, side="right") - 1
    stale_ms = (t - q.t[last_change[np.maximum(k, 0)]]) / MS
    out = pd.DataFrame({"day": day, "dz": dz, "abs_dz": np.abs(dz), "both": both, "dz1s": dz1s * side,
                        "tlt_moved": tlt_moved, "spread": spread, "take_sz": take_sz, "imb": imb,
                        "stale_ms": stale_ms})
    for h in H_MS:
        jh = q.index_at(t + LAT + h * MS)
        out[f"m{h}"] = 100 * side * ((q.bid[jh] + q.ask[jh]) / 2 - px)
    # TLT's own move from just before the ZB event to +1s, in the ZB direction (follow-through)
    j1 = q.index_at(t + 1000 * MS)
    out["tlt_follow_1s_c"] = 100 * side * (tm[j1] - tm[j0])
    return out


def table(df, by):
    g = df.groupby(by, observed=True)
    t = g[[f"m{h}" for h in H_MS] + ["tlt_follow_1s_c"]].mean()
    t.insert(0, "n", g.size())
    return t.round(3)


if __name__ == "__main__":
    pd.set_option("display.width", 200)
    data = R.preload()
    days = sorted(data)
    which = sys.argv[1] if len(sys.argv) > 1 else "train"
    use = days[:R.TRAIN_DAYS] if which == "train" else days[R.TRAIN_DAYS:]
    beta, _ = R.fit_beta(data, days[:R.TRAIN_DAYS])
    df = pd.concat([events(d, data[d], beta) for d in use], ignore_index=True)
    print(f"{which}: {len(df):,} ZB mid changes in 09:31-15:55; markouts in cents before 0.30c fee\n")
    print("All:\n", table(df.assign(all=1), "all"))
    print("\nBy ZB move type (both sides moved = full tick):\n", table(df, ["both", "abs_dz"]))
    full = df[df.both]
    print("\nFull ticks, by whether TLT already repriced before we arrive:\n", table(full, "tlt_moved"))
    f2 = full[~full.tlt_moved]
    print("\nFull ticks, TLT not yet moved, by TLT spread (cents):\n", table(f2, "spread"))
    f3 = f2[f2.spread == 1]
    print("\n... and 1c spread, by size on the side we take (shares):\n",
          table(f3, pd.cut(f3.take_sz, [0, 500, 1000, 2000, 5000, 10000, 1e9])))
    print("\n... and 1c spread, by TLT imbalance in our direction:\n",
          table(f3, pd.cut(f3.imb, [-1, -0.5, 0, 0.5, 0.8, 1])))
    print("\n... and 1c spread, by ZB 1s momentum in our direction (ticks):\n",
          table(f3, pd.cut(f3.dz1s, [-10, 0.5, 1.5, 2.5, 10])))
    print("\n... and 1c spread, by how long TLT mid had been unchanged (ms):\n",
          table(f3, pd.cut(f3.stale_ms, [0, 10, 100, 1000, 10000, 1e9])))
