"""Preliminary look at the bond ETFs: can TLT (same data centre, microseconds away) lead them?

    python pcap/research/etfs.py [profile] [lag] [taker]     (default: all three)

A. profile: price, spread, displayed size, Nasdaq volume, and how many ETF ticks one TLT tick
   is worth (1-minute regression of ETF mid changes on TLT's). 09:31-15:55 ET, all days.
B. lag: event study. At every TLT mid change (Nasdaq time), the ETF's average mid move in
   TLT's direction at lags 0..10 s; how much of it is left once we could act (20 us feed + 20 us
   order).
C. taker: per ETF, a linear model of the ETF mid change over the next 1 s / 10 s from TLT's
   and the ETF's own recent moves and the ETF's book imbalance. Fit on February, scored on
   March-April. A taker that crosses in at the ask/bid (after order latency) and crosses out
   at the far touch after the horizon, paying 0.30c a side; by predicted edge, with a
   day-concentration check. Only entries where the touch shows >= 100 shares.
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

sys.path.insert(0, os.path.join(PCAP, "tests"))
from check_queue import ITCH                               # noqa: E402

MS, US = 1_000_000, 1_000
LAT_F, LAT_O = 20 * US, 20 * US
FEE = 0.30                                                  # c/share per side, taker
OUT = os.path.join(PCAP, "results")
ROWS_PER_DAY = 60_000
WINDOWS_MS = [1, 10, 100, 1000, 10_000]
HORIZONS_MS = [1000, 10_000]


def asof(t, v, when):
    return v[np.maximum(np.searchsorted(t, when, side="right") - 1, 0)]


def session(day):
    return P.at(day, "09:31"), P.at(day, "15:55")


def twmean(t, v, lo, hi):
    """Time-weighted mean of a step series over [lo, hi)."""
    i0 = max(np.searchsorted(t, lo, side="right") - 1, 0)
    i1 = np.searchsorted(t, hi)
    tt = np.r_[lo, t[i0 + 1:i1], hi].astype(np.float64)
    return float(np.sum(v[i0:i1] * np.diff(tt)) / (hi - lo))


# ---------------------------------------------------------------------------------------------
def profile():
    rows = []
    for d in P.days():
        lo, hi = session(d)
        tlt = P.load_tob(d, "tlt")
        grid = np.arange(lo, hi, 60_000 * MS)
        dt = np.diff(asof(tlt.t, tlt.mid, grid))
        for s in ["TLT"] + P.ETFS:
            q = tlt if s == "TLT" else P.load_tob(d, s)
            sp = np.round((q.ask - q.bid) * 100)
            m = (q.t >= lo) & (q.t < hi)
            rec = np.fromfile(os.path.join(P.DATA, d, "itch.bin") if s == "TLT"
                              else os.path.join(P.DATA, d, "etf", f"{s}.itch.bin"), dtype=ITCH)
            ty = rec["type"].view("S1")
            inside = (rec["ts"] >= P.at(d, "09:30")) & (rec["ts"] < P.at(d, "16:00"))
            vol = int(rec["shares"][inside & np.isin(ty, [b"E", b"C", b"P"])].sum())
            de = np.diff(asof(q.t, q.mid, grid))
            rows.append(dict(sym=s, day=d, price=twmean(q.t, q.mid, lo, hi),
                             one_tick=twmean(q.t, (sp == 1).astype(float), lo, hi),
                             spread_c=twmean(q.t, sp, lo, hi),
                             bid_size=twmean(q.t, q.bsz.astype(float), lo, hi),
                             ask_size=twmean(q.t, q.asz.astype(float), lo, hi),
                             updates=int(m.sum()), volume=vol,
                             cov=float(np.sum(de * dt)), var_t=float(np.sum(dt * dt)), var_e=float(np.sum(de * de)),
                             n_min=len(de)))
    df = pd.DataFrame(rows)
    g = df.groupby("sym", sort=False)
    t = g[["price", "one_tick", "spread_c", "bid_size", "ask_size", "updates", "volume"]].mean()
    s = g[["cov", "var_t", "var_e", "n_min"]].sum()
    t["ticks_per_TLT_tick"] = s["cov"] / s["var_t"]
    t["r2_1min"] = s["cov"] ** 2 / (s["var_t"] * s["var_e"])
    t["vol_ticks_per_min"] = 100 * np.sqrt(s["var_e"] / s["n_min"])
    t["dollar_volume_M"] = t.volume * t.price / 1e6
    t["top_size_$k"] = (t.bid_size + t.ask_size) / 2 * t.price / 1e3
    print(f"\nA. Profile, {df.day.nunique()} days, 09:31-15:55 ET (time-weighted; volume is Nasdaq only, 09:30-16:00)")
    cols = ["price", "spread_c", "one_tick", "bid_size", "top_size_$k", "updates", "volume", "dollar_volume_M",
            "ticks_per_TLT_tick", "r2_1min", "vol_ticks_per_min"]
    print(t[cols].round({"price": 2, "spread_c": 2, "one_tick": 3, "bid_size": 0, "top_size_$k": 0, "updates": 0,
                         "volume": 0, "dollar_volume_M": 1, "ticks_per_TLT_tick": 3, "r2_1min": 3,
                         "vol_ticks_per_min": 2}).to_string())
    t.to_csv(os.path.join(OUT, "etf_profile.csv"))
    return t


# ---------------------------------------------------------------------------------------------
LAGS_US = np.r_[0, 5, 10, 20, 40, 70, 100, 200, 500, 1000, 2000, 5000, 10_000, 20_000, 50_000, 100_000,
                200_000, 500_000, 1_000_000, 2_000_000, 5_000_000, 10_000_000]


def lag():
    acc = {s: np.zeros(len(LAGS_US)) for s in P.ETFS}
    n = 0
    for d in P.days():
        lo, hi = session(d)
        tlt = P.load_tob(d, "tlt")
        dm = np.diff(tlt.mid)
        k = np.nonzero(np.abs(dm) > 1e-9)[0] + 1
        ev, sg = tlt.t[k], np.sign(dm[k - 1])
        ok = (ev >= lo) & (ev < hi)
        ev, sg = ev[ok], sg[ok]
        n += len(ev)
        for s in P.ETFS:
            q = P.load_tob(d, s)
            base = asof(q.t, q.mid, ev - 1)                 # ETF mid just before the TLT change
            for j, L in enumerate(LAGS_US):
                acc[s][j] += np.sum(sg * (asof(q.t, q.mid, ev + L * US) - base) * 100)
    r = pd.DataFrame({s: acc[s] / n for s in P.ETFS}, index=LAGS_US)
    print(f"\nB. ETF mid move in TLT's direction after a TLT mid change ({n:,} events), cents")
    sel = [0, 20, 40, 100, 1000, 10_000, 100_000, 1_000_000, 10_000_000]
    show = r.loc[sel].T
    show.columns = [f"{c}us" if c < 1000 else f"{c // 1000}ms" for c in sel]
    print(show.round(4).to_string())
    frac = pd.DataFrame({"at 40us (we can act)": r.loc[40] / r.loc[10_000_000],
                         "at 1ms": r.loc[1000] / r.loc[10_000_000],
                         "at 10ms": r.loc[10_000] / r.loc[10_000_000],
                         "left after 40us (c)": r.loc[10_000_000] - r.loc[40]})
    print("\n   share of the 10 s move already done:")
    print(frac.round(3).to_string())
    r.to_csv(os.path.join(OUT, "etf_lag.csv"))
    return r


# ---------------------------------------------------------------------------------------------
def frame(day, sym, rng):
    lo, hi = session(day)
    tlt, q = P.load_tob(day, "tlt"), P.load_tob(day, sym)
    s = np.concatenate([tlt.t + LAT_F, q.t + LAT_F])
    s = s[(s >= lo) & (s < hi)]
    s = np.sort(rng.choice(s, min(ROWS_PER_DAY, len(s)), replace=False))
    tt, qt = tlt.t + LAT_F, q.t + LAT_F                      # what we have seen by time s
    out = {}
    tm, em = asof(tt, tlt.mid, s), asof(qt, q.mid, s)
    for w in WINDOWS_MS:
        out[f"tlt_{w}"] = (tm - asof(tt, tlt.mid, s - w * MS)) * 100
        out[f"own_{w}"] = (em - asof(qt, q.mid, s - w * MS)) * 100
    with np.errstate(all="ignore"):
        imb = (q.bsz - q.asz) / (q.bsz + q.asz)
    sp = np.round((q.ask - q.bid) * 100)
    out["imb"] = asof(qt, imb, s)
    out["imb_x_sp"] = out["imb"] * (asof(qt, sp, s) - 1)
    out["tlt_imb"] = asof(tt, (tlt.bsz - tlt.asz) / (tlt.bsz + tlt.asz), s)
    df = pd.DataFrame(out).astype("float32")
    a = s + LAT_O                                             # order arrives
    ask, bid = asof(q.t, q.ask, a), asof(q.t, q.bid, a)
    df["half_sp"] = (asof(qt, sp, s) / 2).astype("float32")
    df["askok"] = asof(q.t, q.asz, a) >= 100
    df["bidok"] = asof(q.t, q.bsz, a) >= 100
    for H in HORIZONS_MS:
        e = a + H * MS
        fb, fa, fm = asof(q.t, q.bid, e), asof(q.t, q.ask, e), asof(q.t, q.mid, e)
        df[f"y_{H}"] = ((fm - em) * 100).astype("float32")
        df[f"rt_buy_{H}"] = ((fb - ask) * 100 - 2 * FEE).astype("float32")     # cross in, cross out
        df[f"rt_sell_{H}"] = ((bid - fa) * 100 - 2 * FEE).astype("float32")
        df[f"mk_buy_{H}"] = ((fm - ask) * 100).astype("float32")               # entry markout vs mid
        df[f"mk_sell_{H}"] = ((bid - fm) * 100).astype("float32")
    df["sec"] = (s // 1_000_000_000).astype("int64")
    df["day"] = day
    return df


FEATS = ([f"tlt_{w}" for w in WINDOWS_MS] + [f"own_{w}" for w in WINDOWS_MS] + ["imb", "imb_x_sp", "tlt_imb"])
BINS = [-np.inf, 0, 0.25, 0.5, 1, 1.5, 2, 3, np.inf]


def taker():
    days = P.days()
    summary = []
    for sym in P.ETFS:
        df = pd.concat([frame(d, sym, np.random.default_rng(int(d))) for d in days], ignore_index=True)
        df = df.replace([np.inf, -np.inf], np.nan).dropna()
        tr, te = df[df.day < RP.TRAIN_END], df[df.day >= RP.TRAIN_END]
        X = lambda f: np.column_stack([np.ones(len(f))] + [f[c].to_numpy("float64") for c in FEATS])
        print(f"\n-- {sym}: {len(tr):,} train rows, {len(te):,} test rows")
        for H in HORIZONS_MS:
            b = np.linalg.lstsq(X(tr), tr[f"y_{H}"].to_numpy("float64"), rcond=None)[0]
            p = X(te) @ b
            y = te[f"y_{H}"].to_numpy("float64")
            r2 = 1 - np.sum((y - p) ** 2) / np.sum((y - y.mean()) ** 2)
            buy = p > 0
            ok = np.where(buy, te.askok, te.bidok)
            g = pd.DataFrame({"edge": np.abs(p) - te.half_sp.to_numpy(), "ok": ok, "day": te.day.to_numpy(),
                              "sec": te.sec.to_numpy(),
                              "rt": np.where(buy, te[f"rt_buy_{H}"], te[f"rt_sell_{H}"]),
                              "mk": np.where(buy, te[f"mk_buy_{H}"], te[f"mk_sell_{H}"])})
            g = g[g.ok]
            g["bin"] = pd.cut(g.edge, BINS)
            t = g.groupby("bin", observed=True).agg(rows=("rt", "size"), entry_mk_c=("mk", "mean"),
                                                    round_trip_net_c=("rt", "mean"))
            t["secs_per_day"] = g.groupby("bin", observed=True).apply(
                lambda x: x[["day", "sec"]].drop_duplicates().shape[0] / te.day.nunique(), include_groups=False)
            print(f"   horizon {H // 1000}s: test R^2 {r2:.3f}; coefficients on TLT moves "
                  f"{dict(zip(WINDOWS_MS, np.round(b[1:6], 3)))}")
            print("   " + t.round(3).to_string().replace("\n", "\n   "))
            for thr in (0.5, 1.0):
                top = g[g.edge > thr]
                if len(top) < 20:
                    continue
                # one decision per (day, second): don't count the same opportunity many times
                one = top.groupby(["day", "sec"]).rt.first()
                by_day = one.groupby(level=0).agg(["sum", "size"])
                tstat = by_day["sum"] / by_day["size"]
                tstat = tstat.mean() / (tstat.std() / np.sqrt(len(tstat))) if len(tstat) > 2 else np.nan
                wo = by_day.sort_values("sum").iloc[:-3]
                summary.append(dict(sym=sym, horizon_s=H // 1000, edge_gt=thr, seconds_per_day=len(one) / te.day.nunique(),
                                    days_traded=len(by_day), net_c=one.mean(), t_by_day=tstat,
                                    net_c_wo_best3=wo["sum"].sum() / max(wo["size"].sum(), 1),
                                    positive_days=float((by_day["sum"] > 0).mean())))
    s = pd.DataFrame(summary)
    print("\nC. Summary: one taker round trip per (day, second) with predicted edge above the threshold, "
          "March-April, net of fees (c/share)")
    print(s.round(3).to_string(index=False))
    s.to_csv(os.path.join(OUT, "etf_taker.csv"), index=False)


if __name__ == "__main__":
    np.seterr(all="ignore")
    pd.set_option("display.width", 250, "display.max_columns", 40)
    parts = sys.argv[1:] or ["profile", "lag", "taker"]
    for part in parts:
        {"profile": profile, "lag": lag, "taker": taker}[part]()
