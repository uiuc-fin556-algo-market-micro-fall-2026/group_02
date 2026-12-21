"""The closing-cross trade with a realistic exit (books past 4PM from cross_post_scan.py).

    python pcap/research/cross_post.py        (writes pcap/results/cross_post.csv)

Entry as in cross_sample.py: at 15:59:50, when the near indicative price is more than 5 bp past the far
touch + fee, cross the spread in the imbalance's direction (0.30c taker fee).
Exit:
  - imbalance-only (IO) order in the closing cross, re-priced to the Nasdaq far touch: it fills only if
    the close is at or past our entry price. Then we get the close.
  - otherwise the position is still open after 4PM and is closed by crossing the post-close spread at
    16:00:XX (sell at the bid / buy at the ask, 0.30c fee).
Compared with: everyone exiting at the close (the old, optimistic assumption) and everyone exiting
after 4PM. Fees in the cross itself are ignored, as before.
"""
import glob
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
ROOT = os.path.dirname(PCAP)
sys.path.insert(0, HERE)
import cross_sample as CS                                   # noqa: E402

POST = os.path.join(ROOT, "data", "cache", "cross_post")
EXITS = {"16:00:30": 630, "16:01": 660, "16:02": 720, "16:05": 900, "16:10": 1200, "16:15": 1500}
FEE = CS.FEE_C
THRESH = 5


def trades():
    d = CS.load([CS.ENTRIES["15:59:50"]])
    t = d[(d.sgn != 0) & (d.edge_bp > THRESH)].copy()
    t["entry_px"] = np.where(t.sgn > 0, t.ask, t.bid)
    t["io_fills"] = t.take_c + FEE >= 0                     # close at or past our entry price
    post = pd.concat([pd.read_parquet(f) for f in sorted(glob.glob(os.path.join(POST, "2025????.parquet")))])
    ent = post[post.t == CS.ENTRIES["15:59:50"]][["day", "sym", "bid", "ask", "bsz", "asz"]]
    t = t.merge(ent.rename(columns={"bid": "bid2", "ask": "ask2", "bsz": "bsz590", "asz": "asz590"}), on=["day", "sym"])
    t["entry_depth_sh"] = np.where(t.sgn > 0, t.asz590, t.bsz590)
    t["entry_depth_usd"] = t.entry_depth_sh * t.entry_px
    for name, sec in EXITS.items():
        p = post[post.t == sec][["day", "sym", "bid", "ask"]].rename(columns={"bid": f"b_{sec}", "ask": f"a_{sec}"})
        t = t.merge(p, on=["day", "sym"], how="left")
        out_px = np.where(t.sgn > 0, t[f"b_{sec}"], t[f"a_{sec}"])
        ok = (t[f"b_{sec}"] > 0) & (t[f"a_{sec}"] > t[f"b_{sec}"])
        gross = np.where(t.sgn > 0, out_px - t.entry_px, t.entry_px - out_px) * 100 - 2 * FEE
        t[f"post_{sec}"] = np.where(ok, gross / (t.mid * 100) * 1e4, np.nan)          # bp, both fees
        t[f"spread_{sec}"] = np.where(ok, (t[f"a_{sec}"] - t[f"b_{sec}"]) / t.mid * 1e4, np.nan)
        mid2 = (t[f"b_{sec}"] + t[f"a_{sec}"]) / 2
        t[f"rev_{sec}"] = np.where(ok, t.sgn * (mid2 - t.cross_px) / t.mid * 1e4, np.nan)  # + = keeps going
    return t


def main():
    pd.set_option("display.width", 220, "display.max_columns", 30)
    t = trades()
    t.to_csv(os.path.join(PCAP, "results", "cross_post.csv"), index=False)
    n = len(t)
    print(f"{n:,} filtered trades on {t.day.nunique()} days; IO exit fills on {t.io_fills.mean():.0%}\n")

    print("== Stuck trades (IO doesn't fill): P&L if closed after 4PM, bp incl. both fees")
    s = t[~t.io_fills]
    rows = []
    for name, sec in EXITS.items():
        x = s[f"post_{sec}"]
        rows.append(dict(exit=name, have_book=x.notna().mean(), mean=x.mean(), median=x.median(),
                         spread_med=s[f"spread_{sec}"].median(), vs_close=(x - s.take_bp).mean(),
                         reversal=s[f"rev_{sec}"].mean()))
    print(pd.DataFrame(rows).round(2).to_string(index=False))
    print(f"(at the close these same trades were {s.take_bp.mean():+.2f} bp)")

    t["real"] = np.where(t.io_fills, t.take_bp, t["post_630"])     # IO at the close, stuck ones out at 16:00:30

    print("\n== Whole strategy: old assumption vs realistic exit, bp per trade")
    rows = [dict(rule="old: everything exits at the close", **stats(t, "take_bp"))]
    for name, sec in EXITS.items():
        t[f"real_{sec}"] = np.where(t.io_fills, t.take_bp, t[f"post_{sec}"])
        rows.append(dict(rule=f"IO at the close, stuck ones out at {name}", **stats(t, f"real_{sec}")))
    print(pd.DataFrame(rows).to_string(index=False))

    print("\n== By group (stuck ones out at 16:00:30)")
    print(pd.DataFrame([dict(group=g, stuck=round(1 - x.io_fills.mean(), 2),
                             post_spread_stuck=round(x[~x.io_fills].spread_630.median(), 1),
                             old=round(x.take_bp.mean(), 2), **stats(x, "real")) for g, x in t.groupby("group")]).to_string(index=False))

    print("\n== Trade only symbols whose post-close book was tight in February (median 16:00:30 spread)")
    feb = feb_spreads()
    for cut in [3, 5, 10, 20]:
        u = set(feb[feb <= cut].index)
        tr, te = t[(t.day < TEST) & t.sym.isin(u)], t[(t.day >= TEST) & t.sym.isin(u)]
        print(f"<= {cut:>2} bp ({len(u):>2} symbols)  train {stats(tr, 'real')}  TEST {stats(te, 'real')}")
    u = sorted(feb[feb <= 3].index)
    x = t[t.sym.isin(u)].dropna(subset=["real"])
    print(f"tight-book symbols (<= 3 bp): {u}")
    print("test months:", {m: stats(g, "real") for m, g in x[x.day >= TEST].groupby(x.day.str[:6])})
    print("displayed depth at entry, median $:", x.groupby("sym").entry_depth_usd.median().round(-3).to_dict())
    for size in [10_000, 100_000]:
        usd = (np.minimum(x.entry_depth_usd, size) * x.real / 1e4).groupby(x.day).sum()
        usd = usd.reindex(sorted(t.day.unique()), fill_value=0)
        print(f"up to ${size:,} per trade: ${usd.sum():,.0f} over {len(usd)} days, "
              f"${usd[usd.index >= TEST].mean():,.1f}/day in the test months")


TEST = "20250301"


def stats(x, col):
    x = x.dropna(subset=[col])
    if len(x) < 3:
        return dict(n=len(x))
    dm = x.groupby("day")[col].mean()
    return dict(n=len(x), mean=round(x[col].mean(), 2), median=round(x[col].median(), 2),
                t=round(dm.mean() / dm.std() * np.sqrt(len(dm)), 2), pos_days=round((dm > 0).mean(), 2))


def feb_spreads():
    post = pd.concat([pd.read_parquet(f) for f in sorted(glob.glob(os.path.join(POST, "2025????.parquet")))])
    p = post[(post.t == EXITS["16:00:30"]) & (post.day < TEST)].copy()
    p["spr"] = np.where((p.bid > 0) & (p.ask > p.bid), (p.ask - p.bid) / ((p.ask + p.bid) / 2) * 1e4, np.inf)
    return p.groupby("sym").spr.median()


if __name__ == "__main__":
    np.seterr(all="ignore")
    main()
