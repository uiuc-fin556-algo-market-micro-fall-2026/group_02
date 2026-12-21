"""Lead: trade flow. Do aggressive trades predict TLT better than quotes alone?

    python pcap/research/trades.py            (writes pcap/results/trades_log.txt via tee)

Adds signed aggressive volume to the 1 s taker model (TLT book + ZB quotes, see
tob/research/signal_regression.py):
  ZB:  front-month trade summaries with CME's aggressor side, contracts, over 10 ms, 100 ms,
       1 s (as seen: capture time + 4 ms)
  TLT: ITCH executions (E, C, P), aggressor = opposite of the resting order's side, in
       thousands of shares, over 100 ms, 1 s, 10 s (as seen: ITCH time + 20 us)
Fit on February, score on March-April: R^2, and taker entry P&L by predicted edge against
the ~1.1c a round trip needs; plus a by-day concentration check.
"""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
sys.path.insert(0, HERE)
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402

sys.path.insert(0, os.path.join(P.PROJECT, "tob", "research"))
import signal_regression as SR                             # noqa: E402
from backtester.data import MS, US                         # noqa: E402

sys.path.insert(0, os.path.join(PCAP, "tests"))
from check_queue import ITCH                               # noqa: E402

ROWS_PER_DAY = 150_000
LAT_Z, LAT_T, LAT_O = 4 * MS, 20 * US, 20 * US
H = 1000
ROUND_TRIP_C = 1.1
ZB_W, TLT_W = [10, 100, 1000], [100, 1000, 10_000]


def zb_trades(day):
    front = int(open(os.path.join(P.DATA, day, "engine_meta.txt")).read().split()[0])
    r = np.memmap(os.path.join(P.DATA, day, "cme.bin"), dtype=P.CME_DTYPE, mode="r")
    t = r[(r["kind"] == 2) & (r["security_id"] == front)]
    sign = np.where(t["aggressor"] == 1, 1.0, np.where(t["aggressor"] == 2, -1.0, 0.0))
    return t["cap_ts"].astype(np.int64) + LAT_Z, sign * t["size"]


def tlt_trades(day):
    m = np.fromfile(os.path.join(P.DATA, day, "itch.bin"), dtype=ITCH)
    typ = m["type"].view("S1").astype(str)
    side = {}
    for ref, nref, s, ty in zip(m["ref"][np.isin(typ, ["A", "F", "U"])], m["new_ref"][np.isin(typ, ["A", "F", "U"])],
                                m["side"][np.isin(typ, ["A", "F", "U"])], typ[np.isin(typ, ["A", "F", "U"])]):
        if ty == "U":
            side[int(nref)] = side.get(int(ref), 0)
        else:
            side[int(ref)] = int(s)
    ex = np.isin(typ, ["E", "C"])
    rs = np.array([side.get(int(x), 0) for x in m["ref"][ex]])
    # resting side B executed -> seller was the aggressor
    sgn = np.where(rs == ord("B"), -1.0, np.where(rs == ord("S"), 1.0, 0.0))
    hid = typ == "P"
    hs = np.where(m["side"][hid] == ord("B"), -1.0, 1.0)
    t = np.concatenate([m["ts"][ex], m["ts"][hid]]).astype(np.int64) + LAT_T
    v = np.concatenate([sgn * m["shares"][ex], hs * m["shares"][hid]]) / 1000
    o = np.argsort(t, kind="stable")
    return t[o], v[o]


def flow(t, v, s, windows):
    cs = np.concatenate([[0.0], np.cumsum(v)])
    at = lambda x: cs[np.searchsorted(t, x, side="right")]
    now = at(s)
    return {w: now - at(s - w * MS) for w in windows}


def frame(day, rng):
    q = {"TLT": P.load_tob(day, "tlt"), "ZB": P.load_tob(day, "zb", clock="capture")}
    lo, hi = P.at(day, "09:31"), P.at(day, "15:55")
    s = np.concatenate([q["TLT"].t + LAT_T, q["ZB"].t + LAT_Z])
    s = s[(s >= lo) & (s < hi)]
    s = np.sort(rng.choice(s, min(ROWS_PER_DAY, len(s)), replace=False))
    df = SR.features_at(q, s)
    zt, zv = zb_trades(day)
    tt, tv = tlt_trades(day)
    for w, x in flow(zt, zv, s, ZB_W).items():
        df[f"zb_flow_{w}"] = x
    for w, x in flow(tt, tv, s, TLT_W).items():
        df[f"tlt_flow_{w}"] = x
    tlt = q["TLT"]
    m_now = df.pop("mid").to_numpy()
    sp = df.pop("spread").to_numpy()
    fut = SR.asof(tlt.t, tlt.mid, s + LAT_O + H * MS)
    df["y"] = (fut - m_now) / 0.01
    df["buy"] = (fut - SR.asof(tlt.t, tlt.ask, s + LAT_O)) / 0.01
    df["sell"] = (SR.asof(tlt.t, tlt.bid, s + LAT_O) - fut) / 0.01
    df["half_sp"] = sp / 2
    df["day"] = day
    return df.astype({c: "float32" for c in df.columns if c != "day"})


MODELS = {"quotes (today's model)": SR.FEATURES,
          "+ ZB trade flow": SR.FEATURES + [f"zb_flow_{w}" for w in ZB_W],
          "+ TLT trade flow": SR.FEATURES + [f"tlt_flow_{w}" for w in TLT_W],
          "+ both": SR.FEATURES + [f"zb_flow_{w}" for w in ZB_W] + [f"tlt_flow_{w}" for w in TLT_W]}
BINS = [-np.inf, 0, 0.1, 0.2, 0.3, 0.5, 0.75, np.inf]


def main():
    pd.set_option("display.width", 220, "display.max_columns", 30)
    np.seterr(all="ignore")
    days = P.days()
    df = pd.concat([frame(d, np.random.default_rng(int(d))) for d in days], ignore_index=True).dropna()
    tr, te = df[df.day < RP.TRAIN_END], df[df.day >= RP.TRAIN_END]
    print(f"{len(days)} days, {len(tr):,} train rows (Feb), {len(te):,} test rows (Mar-Apr); horizon {H} ms, ZB +4 ms")
    for name, cols in MODELS.items():
        X = lambda f: np.column_stack([np.ones(len(f))] + [f[c].to_numpy("float64") for c in cols])
        b = np.linalg.lstsq(X(tr), tr.y.to_numpy("float64"), rcond=None)[0]
        p = X(te) @ b
        y = te.y.to_numpy("float64")
        r2 = 1 - np.sum((y - p) ** 2) / np.sum((y - y.mean()) ** 2)
        edge = np.abs(p) - te.half_sp.to_numpy()
        pnl = np.where(p > 0, te.buy, te.sell)
        g = pd.DataFrame({"edge": edge, "pnl": pnl, "day": te.day.to_numpy()})
        t = g.groupby(pd.cut(g.edge, BINS), observed=True).pnl.agg(rows="size", entry_pnl_c="mean")
        print(f"\n-- {name}: test R^2 {r2:.4f}")
        print("   " + t.round(3).to_string().replace("\n", "\n   "))
        top = g[g.edge > 0.3]
        if len(top):
            dd = top.groupby("day").pnl.agg(["sum", "size"]).sort_values("sum")
            wo = dd.iloc[:-3]
            print(f"   edge > 0.3: {len(top)} rows on {len(dd)} days, mean {top.pnl.mean():+.3f}c "
                  f"(needs > {ROUND_TRIP_C}c); without the 3 best days {wo['sum'].sum() / max(wo['size'].sum(), 1):+.3f}c")
        if name == "+ both":
            print("   coefficients:", dict(zip(["const"] + cols, np.round(b, 4))))


if __name__ == "__main__":
    main()
