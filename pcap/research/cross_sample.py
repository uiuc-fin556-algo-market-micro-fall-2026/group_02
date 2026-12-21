"""Does the closing imbalance predict the Nasdaq close across 100 securities? (data from cross_sample_scan.py)

    python pcap/research/cross_sample.py        (writes pcap/results/cross_sample.csv)

One trade per symbol, day and entry time: at the entry second, if the closing NOII shows an imbalance, cross the
continuous spread in its direction (buy at the ask on a buy imbalance, sell at the bid on a sell imbalance) and get
out at the closing cross price. Costs: the half spread paid on entry is in the price; plus the 0.30c taker fee.
Exit in the cross is assumed free and guaranteed (optimistic, see NOTES).

Everything is in basis points of the mid so securities of different price pool. t-stats cluster by day: the mean
across a day's trades is one observation.
"""
import glob
import os

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
ROOT = os.path.dirname(PCAP)
SRC = os.path.join(ROOT, "data", "cache", "cross_sample")
ENTRIES = {"15:52": 120, "15:55": 300, "15:57": 420, "15:58": 480, "15:59": 540, "15:59:50": 590}
FEE_C = 0.30
SPECIAL = {"20250228": "month-end", "20250321": "quad witching / index rebalance", "20250331": "month/quarter-end"}


def load(times=None):
    """Rows at the entry seconds (ENTRIES, or the given seconds after 15:50:00), with signal and trade columns."""
    import sys
    sys.path.insert(0, HERE)
    from cross_sample_scan import picks
    d = pd.concat([pd.read_parquet(f) for f in sorted(glob.glob(os.path.join(SRC, "*.parquet")))])
    d = d[d.t.isin(list(ENTRIES.values()) if times is None else times)].copy()
    d = d.merge(picks()[["symbol", "group"]].rename(columns={"symbol": "sym"}), on="sym")
    d["entry"] = d.t.map({v: k for k, v in ENTRIES.items()})
    d["mid"] = (d.bid + d.ask) / 2
    ok = (d.bid > 0) & (d.ask > d.bid) & d.cross_px.notna() & (d.cross_px > 0)
    d = d[ok].copy()
    d["spread_bp"] = (d.ask - d.bid) / d.mid * 1e4
    d["imb_frac"] = d.imb / d.paired.clip(lower=1)
    d["near_bp"] = np.where(d.near > 0, (d.near - d.mid) / d.mid * 1e4, np.nan)
    d["move_bp"] = (d.cross_px - d.mid) / d.mid * 1e4
    sg = np.sign(d.imb)
    d["sgn"] = sg
    gross = np.where(sg > 0, d.cross_px - d.ask, d.bid - d.cross_px)
    d["take_bp"] = np.where(sg != 0, (gross * 100 - FEE_C) / (d.mid * 100) * 1e4, np.nan)
    d["take_c"] = np.where(sg != 0, gross * 100 - FEE_C, np.nan)
    d["imb_usd"] = d.imb.abs() * d.mid
    # predicted net edge: near indicative price beyond the far touch, net of the fee (bp)
    d["edge_bp"] = np.sign(d.imb) * d.near_bp - d.spread_bp / 2 - FEE_C / (d.mid * 100) * 1e4
    d["month"] = d.day.str[:6]
    return d


def tstat(g, col="take_bp"):
    """Mean per trade, and t over daily means."""
    x = g.dropna(subset=[col])
    if len(x) < 5:
        return pd.Series(dict(n=len(x)))
    dm = x.groupby("day")[col].mean()
    wo = x[~x.day.isin(SPECIAL)]
    best3 = dm.sort_values().index[-3:]
    return pd.Series(dict(
        n=len(x), mean=x[col].mean(), t_day=dm.mean() / dm.std() * np.sqrt(len(dm)) if len(dm) > 2 else np.nan,
        pos_days=(dm > 0).mean(), hit=(x[col] > 0).mean(),
        wo_special=wo[col].mean(), wo_best3days=x[~x.day.isin(best3)][col].mean(),
        spread=x.spread_bp.median()))


def main():
    pd.set_option("display.width", 230, "display.max_columns", 30)
    d = load()
    d.to_csv(os.path.join(PCAP, "results", "cross_sample.csv"), index=False)
    print(f"{d.day.nunique()} days, {d.sym.nunique()} symbols, {len(d):,} symbol-day-entry rows\n")

    tr = d[d.sgn != 0]
    print("== Signal: corr(imbalance / paired, close - mid) and sign hit rate, by entry time and group")
    def sig(g):
        nz = g.move_bp != 0
        return pd.Series(dict(n=len(g), share_with_imb=np.nan, corr_imb=np.corrcoef(g.imb_frac, g.move_bp)[0, 1],
                              hit=(np.sign(g.imb_frac[nz]) == np.sign(g.move_bp[nz])).mean(),
                              corr_near=g[["near_bp", "move_bp"]].dropna().corr().iloc[0, 1],
                              abs_move=g.move_bp.abs().median(), spread=g.spread_bp.median()))
    print(tr.groupby(["entry", "group"]).apply(sig, include_groups=False).drop(columns="share_with_imb").round(3).to_string())

    print("\n== Take every imbalance: bp per trade net of half spread + fee (t over daily means)")
    print(tr.groupby(["entry", "group"]).apply(tstat, include_groups=False).round(3).to_string())

    print("\n== Same, by month (entry 15:58)")
    print(tr[tr.entry == "15:58"].groupby(["group", "month"]).apply(tstat, include_groups=False).round(3).to_string())

    print("\n== Filter on the predicted move: near indicative price vs mid beyond the half spread + fee")
    tr2 = tr.dropna(subset=["near_bp"]).copy()
    fee_bp = FEE_C / (tr2.mid * 100) * 1e4
    tr2["edge_bp"] = np.sign(tr2.imb) * tr2.near_bp - tr2.spread_bp / 2 - fee_bp
    tr2["feb"] = tr2.month == "202502"
    for k in [-np.inf, 0, 5, 10, 20]:
        s = tr2[tr2.edge_bp > k]
        out = s.groupby(["entry", "feb"]).apply(tstat, include_groups=False)
        out = out[["n", "mean", "t_day", "pos_days", "wo_special", "wo_best3days"]] if "mean" in out else out
        print(f"\n-- near-price edge > {k} bp   (feb=True: train, False: test Mar-Apr)")
        print(out.round(3).to_string())

    print("\n== Effect by imbalance size (15:58, all groups, test months)")
    t = tr[(tr.entry == "15:58") & (tr.month != "202502")].copy()
    t["size"] = pd.cut(t.imb_frac.abs(), [0, .02, .05, .1, .2, .5, np.inf])
    print(t.groupby("size", observed=True).apply(tstat, include_groups=False).round(3).to_string())

    print("\n== Daily P&L if trading a fixed $10k per trade at 15:58, every imbalance (all groups)")
    t = tr[tr.entry == "15:58"]
    day_usd = t.groupby("day").take_bp.sum() * 10_000 / 1e4
    print(day_usd.describe().round(1).to_string())
    print("special days:", {k: round(day_usd.get(k, np.nan), 1) for k in SPECIAL})


if __name__ == "__main__":
    np.seterr(all="ignore")
    main()
