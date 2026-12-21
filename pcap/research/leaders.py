"""Do other long-dated CME treasury futures improve the TLT taker's predictions?

    python pcap/research/leaders.py            (writes pcap/results/leaders_*)

Leaders: ZB plus UB, ZN, TN (front month, outright + implied top of book, CME capture time +
the CME->Carteret latency). Fed funds are deliberately left out.

Decision times: a uniform subsample of every quote update of any instrument as the
strategy sees it (TLT after 20 us, CME after LAT_CME). Features use only what has arrived
by then. Target: TLT mid change over H from the moment the order would reach Nasdaq.

Models, all linear, fitted on February and scored on March-April:
  tlt        TLT's own book (imbalance, imbalance x spread, 1 s and 10 s returns)
  +zb        + ZB imbalance and microprice returns over 10 ms, 100 ms, 1 s, 10 s (today's model)
  +ub/zn/tn  + the same for UB, ZN, TN
  +agree     + agreement: sum over the 4 leaders of sign(return) at 10 ms and 100 ms, and
               the same times the mean absolute return in TLT-equivalent units

Taker economics: an order sent at the decision time buys at the ask (sells at the bid) when
it reaches Nasdaq. Entry P&L = side * (TLT mid H later - fill price), in cents/share, so it
already pays the entry half-spread. A taker round trip also pays a 0.30c fee to enter, and
about 0.80c to exit (half-spread + fee), so entries need to earn more than ~1.1c before the
round trip makes money.
"""
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402
from backtester.data import MS, US                         # noqa: E402

OUT = os.path.join(PCAP, "results")
LEADERS = ["zb", "ub", "zn", "tn"]
WINDOWS_MS = [10, 100, 1000, 10_000]
LAT_T, LAT_O = 20 * US, 20 * US
LATENCIES_MS = [4.0, 0.0]          # real microwave latency; 0 = physically impossible upper bound
HORIZONS_MS = [1000, 10_000]
ROWS_PER_DAY = 150_000
ROUND_TRIP_COST_C = 1.1
TLT_TICK = 0.01


def asof(t, v, when):
    i = np.searchsorted(t, when, side="right") - 1
    return v[np.maximum(i, 0)]


def load(day):
    q = {"tlt": P.load_tob(day, "tlt")}
    for L in LEADERS:
        z = P.load_tob(day, L, clock="capture")
        z.t = np.maximum.accumulate(z.t)
        q[L] = z
    return q


def frame(day, q, lat_cme_ms, rng):
    lat_z = int(lat_cme_ms * MS)
    tlt = q["tlt"]
    lo, hi = P.at(day, "09:31"), P.at(day, "15:55")
    s = np.concatenate([tlt.t + LAT_T] + [q[L].t + lat_z for L in LEADERS])
    s = s[(s >= lo) & (s < hi)]
    s = np.sort(rng.choice(s, min(ROWS_PER_DAY, len(s)), replace=False))
    out = {}
    qt = tlt.t + LAT_T
    qimb = (tlt.bsz - tlt.asz) / (tlt.bsz + tlt.asz)
    qsp = np.round((tlt.ask - tlt.bid) / TLT_TICK)
    m_now = asof(qt, tlt.mid, s)
    sp = asof(qt, qsp, s)
    out["tlt_imb"] = asof(qt, qimb, s)
    out["tlt_imb_x_sp"] = out["tlt_imb"] * (sp - 1)
    out["tlt_ret_1s"] = (m_now - asof(qt, tlt.mid, s - 1000 * MS)) / TLT_TICK
    out["tlt_ret_10s"] = (m_now - asof(qt, tlt.mid, s - 10_000 * MS)) / TLT_TICK
    signs = {w: np.zeros(len(s)) for w in (10, 100)}
    mags = {w: np.zeros(len(s)) for w in (10, 100)}
    for L in LEADERS:
        z = q[L]
        zt = z.t + lat_z
        tick = 1 / 32 if L in ("zb", "ub") else 1 / 64
        with np.errstate(all="ignore"):
            mp = (z.bid * z.asz + z.ask * z.bsz) / (z.bsz + z.asz)
            imb = (z.bsz - z.asz) / (z.bsz + z.asz)
        now = asof(zt, mp, s)
        out[f"{L}_imb"] = asof(zt, imb, s)
        for w in WINDOWS_MS:
            r = (now - asof(zt, mp, s - w * MS)) / tick
            out[f"{L}_ret_{w}"] = r
            if w in signs:
                signs[w] += np.sign(np.nan_to_num(r))
                # TLT-equivalent scale: a leader tick is worth roughly this many TLT cents
                mags[w] += np.abs(np.nan_to_num(r)) * TLT_CENTS_PER_TICK[L]
    for w in (10, 100):
        out[f"agree_{w}"] = signs[w]
        out[f"agree_{w}_x_mag"] = signs[w] * mags[w] / len(LEADERS)
    df = pd.DataFrame(out).astype("float32")
    for H in HORIZONS_MS:
        fut = asof(tlt.t, tlt.mid, s + LAT_O + H * MS)
        df[f"y_{H}"] = ((fut - m_now) / TLT_TICK).astype("float32")
        df[f"buy_{H}"] = ((fut - asof(tlt.t, tlt.ask, s + LAT_O)) / TLT_TICK).astype("float32")
        df[f"sell_{H}"] = ((asof(tlt.t, tlt.bid, s + LAT_O) - fut) / TLT_TICK).astype("float32")
    df["half_sp"] = (sp / 2).astype("float32")
    df["sec"] = (s // 1_000_000_000).astype("int64")
    df["day"] = day
    return df


# Rough TLT cents per leader tick, only used to put the agreement magnitude on one scale:
# tick as a fraction of price / contract duration = yield move, times TLT's duration (~16.5)
# and price (~$88). ZB: 1/32 of ~115, duration ~15; UB: 1/32 of ~120, ~19; TN: 1/64 of
# ~115, ~8.5; ZN: 1/64 of ~110, ~6.5.
TLT_CENTS_PER_TICK = {"zb": 2.6, "ub": 2.0, "tn": 2.3, "zn": 3.2}

TLT_F = ["tlt_imb", "tlt_imb_x_sp", "tlt_ret_1s", "tlt_ret_10s"]
LEAD_F = {L: [f"{L}_imb"] + [f"{L}_ret_{w}" for w in WINDOWS_MS] for L in LEADERS}
MODELS = {
    "tlt": TLT_F,
    "+zb": TLT_F + LEAD_F["zb"],
    "+ub/zn/tn": TLT_F + sum((LEAD_F[L] for L in LEADERS), []),
    "+agree": TLT_F + sum((LEAD_F[L] for L in LEADERS), []) + ["agree_10", "agree_10_x_mag", "agree_100", "agree_100_x_mag"],
}


def fit(df, cols, y):
    X = np.column_stack([np.ones(len(df))] + [df[c].to_numpy("float64") for c in cols])
    return np.linalg.lstsq(X, df[y].to_numpy("float64"), rcond=None)[0]


def predict(df, cols, b):
    return np.column_stack([np.ones(len(df))] + [df[c].to_numpy("float64") for c in cols]) @ b


def evaluate(tr, te, cols, H):
    b = fit(tr, cols, f"y_{H}")
    p = predict(te, cols, b)
    y = te[f"y_{H}"].to_numpy("float64")
    r2 = 1 - np.sum((y - p) ** 2) / np.sum((y - y.mean()) ** 2)
    edge = np.abs(p) - te.half_sp.to_numpy()
    pnl = np.where(p > 0, te[f"buy_{H}"], te[f"sell_{H}"])
    return b, r2, edge, pnl


EDGE_BINS = [-np.inf, 0, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, np.inf]


def edge_table(te, edge, pnl):
    g = pd.DataFrame({"edge": edge, "pnl": pnl, "day": te.day.to_numpy(), "sec": te.sec.to_numpy()})
    g["bin"] = pd.cut(g.edge, EDGE_BINS)
    t = g.groupby("bin", observed=True).agg(rows=("pnl", "size"), entry_pnl_c=("pnl", "mean"))
    # distinct (day, second) pairs as a rough count of separate trading opportunities, per day
    t["secs_per_day"] = g.groupby("bin", observed=True).apply(lambda x: x[["day", "sec"]].drop_duplicates().shape[0]
                                                              / te.day.nunique(), include_groups=False)
    t["after_round_trip_c"] = t.entry_pnl_c - ROUND_TRIP_COST_C
    return t


def main():
    pd.set_option("display.width", 220, "display.max_columns", 30)
    np.seterr(all="ignore")
    days = P.days()
    days = [d for d in days if os.path.exists(os.path.join(P.DATA, d, "leaders.json"))]
    train = [d for d in days if d < RP.TRAIN_END]
    print(f"{len(days)} days with leader data; train {len(train)} (Feb), test {len(days) - len(train)} (Mar-Apr)")
    frames = {lat: [] for lat in LATENCIES_MS}
    for d in days:
        q = load(d)
        for lat in LATENCIES_MS:
            frames[lat].append(frame(d, q, lat, np.random.default_rng(int(d))))
        print(f"  {d}", flush=True)
    log = []
    for lat in LATENCIES_MS:
        df = pd.concat(frames[lat], ignore_index=True).dropna()
        tr, te = df[df.day < RP.TRAIN_END], df[df.day >= RP.TRAIN_END]
        for H in HORIZONS_MS:
            print(f"\n=== CME latency {lat:g} ms, horizon {H} ms: test R^2 and taker entry P&L by predicted edge "
                  f"(cents/share; a round trip needs > {ROUND_TRIP_COST_C}c)")
            for name, cols in MODELS.items():
                b, r2, edge, pnl = evaluate(tr, te, cols, H)
                t = edge_table(te, edge, pnl)
                log.append({"latency_ms": lat, "horizon_ms": H, "model": name, "r2": r2})
                print(f"\n  -- {name}: test R^2 {r2:.4f}")
                print("  " + t.round(3).to_string().replace("\n", "\n  "))
                if name == "+agree" and lat == LATENCIES_MS[0]:
                    print("  coefficients:", dict(zip(["const"] + cols, np.round(b, 3))))
                    # robustness of the best buckets: by month
                    g = pd.DataFrame({"edge": edge, "pnl": pnl, "month": te.day.str[:6].to_numpy()})
                    for thr in (0.3, 0.5):
                        m = g[g.edge > thr].groupby("month").pnl.agg(["size", "mean"])
                        print(f"  edge > {thr}: by month", m.round(3).to_dict("index"))
    # concentration check for the confident trades (real latency): is it a few days?
    df = pd.concat(frames[LATENCIES_MS[0]], ignore_index=True).dropna()
    tr, te = df[df.day < RP.TRAIN_END], df[df.day >= RP.TRAIN_END]
    print(f"\nConcentration by day, CME latency {LATENCIES_MS[0]:g} ms (entry P&L in cents; rows weighted equally):")
    for H in HORIZONS_MS:
        for name in ("tlt", "+zb", "+agree"):
            _, _, edge, pnl = evaluate(tr, te, MODELS[name], H)
            for thr in (0.3, 0.5):
                g = pd.DataFrame({"day": te.day.to_numpy(), "pnl": pnl, "edge": edge})
                g = g[g.edge > thr]
                daily = g.groupby("day").pnl.agg(["sum", "size"])
                tot = daily["sum"].sum() / max(daily["size"].sum(), 1)
                srt = daily.sort_values("sum")
                wo = srt.iloc[:-3]
                print(f"  H {H} ms, {name:7s} edge > {thr}: {len(g):6d} rows on {len(daily):2d}/{te.day.nunique()} days; "
                      f"mean {tot:+.3f}c; days with mean > 1.1c: {(daily['sum'] / daily['size'] > ROUND_TRIP_COST_C).sum():2d}; "
                      f"without the 3 best days {wo['sum'].sum() / max(wo['size'].sum(), 1):+.3f}c; "
                      f"top 3 days {list(srt.index[-3:])} hold {srt['size'].iloc[-3:].sum() / max(srt['size'].sum(), 1):.0%} of rows")
    pd.DataFrame(log).to_csv(os.path.join(OUT, "leaders_r2.csv"), index=False)
    print("\nR^2 summary:")
    print(pd.DataFrame(log).pivot_table(index="model", columns=["latency_ms", "horizon_ms"], values="r2")
          .reindex(list(MODELS)).round(4).to_string())


if __name__ == "__main__":
    main()
