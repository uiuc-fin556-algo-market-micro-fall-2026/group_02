"""Fit a short-horizon linear model for TLT's mid move, using TLT's own book and ZB only.

Decision times: every quote update of either instrument as the strategy sees it
(TLT after 20us, ZB after 4ms). Features use only what has arrived by then.
Target: TLT mid change (cents) from the decision time to H later.
Reports out-of-sample fit on held-out train days and the take-edge distribution.
"""
import os
import sys
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import run_zb_tlt as R
from backtester.data import MS, US, at

LAT_Z, LAT_T, LAT_O = 4 * MS, 20 * US, 20 * US
ZB_TICK, TLT_TICK = 1 / 32, 0.01
WINDOWS_MS = [10, 100, 1000, 10_000]
FEATURES = (["tlt_imb", "tlt_imb_x_sp", "tlt_ret_1s", "tlt_ret_10s", "zb_imb"]
            + [f"zb_ret_{w}" for w in WINDOWS_MS])


def asof(t, v, when):
    i = np.searchsorted(t, when, side="right") - 1
    return v[np.maximum(i, 0)]


def features_at(d, s):
    """Features (as the strategy sees them) at local times s, plus the TLT spread in ticks."""
    z, q = d["ZB"], d["TLT"]
    zt, qt = z.t + LAT_Z, q.t + LAT_T            # local arrival times
    zmp = (z.bid * z.asz + z.ask * z.bsz) / (z.bsz + z.asz)   # ZB microprice
    zimb = (z.bsz - z.asz) / (z.bsz + z.asz)
    qmid = q.mid
    qimb = (q.bsz - q.asz) / (q.bsz + q.asz)
    qsp = np.round((q.ask - q.bid) / TLT_TICK)
    out = {"tlt_imb": asof(qt, qimb, s)}
    sp = asof(qt, qsp, s)
    out["tlt_imb_x_sp"] = out["tlt_imb"] * (sp - 1)
    m_now = asof(qt, qmid, s)
    out["tlt_ret_1s"] = (m_now - asof(qt, qmid, s - 1000 * MS)) / TLT_TICK
    out["tlt_ret_10s"] = (m_now - asof(qt, qmid, s - 10_000 * MS)) / TLT_TICK
    out["zb_imb"] = asof(zt, zimb, s)
    z_now = asof(zt, zmp, s)
    for w in WINDOWS_MS:
        out[f"zb_ret_{w}"] = (z_now - asof(zt, zmp, s - w * MS)) / ZB_TICK
    df = pd.DataFrame(out)
    df["spread"] = sp
    df["mid"] = m_now
    return df


def frame(day, d, horizon_ms, step=2):
    lo, hi = at(day, "09:31"), at(day, "15:55")
    z, q = d["ZB"], d["TLT"]
    s = np.sort(np.r_[z.t + LAT_Z, q.t + LAT_T])
    s = s[(s >= lo) & (s < hi)][::step]
    df = features_at(d, s)
    qmid = q.mid
    m_now, sp = df.pop("mid").to_numpy(), df.pop("spread").to_numpy()
    # target and execution prices (order reaches Nasdaq at s + LAT_O)
    fut = asof(q.t, qmid, s + LAT_O + horizon_ms * MS)
    df["y"] = (fut - m_now) / TLT_TICK
    df["half_sp"] = sp / 2
    df["buy_pnl"] = (fut - asof(q.t, q.ask, s + LAT_O)) / TLT_TICK
    df["sell_pnl"] = (asof(q.t, q.bid, s + LAT_O) - fut) / TLT_TICK
    df["day"] = day
    return df


def fit(df):
    X = np.column_stack([np.ones(len(df))] + [df[c].to_numpy() for c in FEATURES])
    return np.linalg.lstsq(X, df.y.to_numpy(), rcond=None)[0]


def predict(df, b):
    return np.column_stack([np.ones(len(df))] + [df[c].to_numpy() for c in FEATURES]) @ b


if __name__ == "__main__":
    pd.set_option("display.width", 200)
    data = R.preload()
    days = sorted(data)[:R.TRAIN_DAYS]                 # train days only
    fit_days, val_days = days[:4], days[4:]
    for H in (100, 1000, 10_000):
        df = pd.concat([frame(d, data[d], H) for d in days], ignore_index=True)
        tr, va = df[df.day.isin(fit_days)], df[df.day.isin(val_days)]
        b = fit(tr)
        p = predict(va, b)
        r2 = 1 - np.sum((va.y - p) ** 2) / np.sum((va.y - va.y.mean()) ** 2)
        print(f"\n=== horizon {H} ms: fit {len(tr):,} rows, validate {len(va):,}; validation R^2 {r2:.3f}")
        print(pd.Series(b, ["const"] + FEATURES).round(4).to_string())
        # Edge after paying the half spread, in ticks; what a taker would earn (before 0.3c fee)
        edge = np.abs(p) - va.half_sp.to_numpy()
        pnl = np.where(p > 0, va.buy_pnl, va.sell_pnl)
        print("validation: realised pnl (cents, before fee) of taking in the predicted direction, by predicted edge")
        bins = [-9, -0.3, -0.1, 0, 0.1, 0.2, 0.3, 0.5, 9]
        t = pd.DataFrame({"edge": edge, "pnl": pnl}).groupby(pd.cut(edge, bins), observed=True).pnl.agg(["size", "mean"])
        print(t.round(3).to_string())
