"""Fill study: do the signal and the queue state predict which passive fills get picked off?

    python pcap/research/fill_study.py            (writes pcap/results/fill_study_*)

Sample: QueueProbe (join the touch with 100 shares post-only, cancel after 30 s), run with
PHASES different start offsets so the probes land at different moments; the engine has no
market impact, so the runs are independent samples of the same days. Probe timing ignores
the market, so the sample of join decisions is unbiased.

Two decisions a passive strategy makes, and what it knows at each:
  join:   at the time the order is sent (features as the strategy sees them then)
  cancel: at the last moment a cancel could still beat the fill (fill time - order latency),
          also 1 ms and 10 ms before that
Outcome of a fill: markout = side * (TLT mid at fill + h - fill price), cents/share, plus
the 0.20c maker rebate ("value"). Per order (filled or not), value is 0 if unfilled.

The signal is the 1 s linear model (tob/research/signal_regression.py) fitted on February
with ZB on capture time. February is train (bucket edges and fits); March-April is test.
t-stats are clustered by day: the mean over days of the daily difference, divided by its
standard error across days. With several phases, fills at the same moment are counted more
than once, so plain t-stats would overstate significance.
"""
import json
import os
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402

sys.path.insert(0, os.path.join(P.PROJECT, "tob", "research"))
import signal_regression as SR                             # noqa: E402
from backtester.data import MS, US                         # noqa: E402

OUT = os.path.join(PCAP, "results")
PHASES = [0, 10, 20, 30, 40, 50]                           # seconds; probes every 60 s
PROBE = dict(strategy=2, clip=100, probe_every_s=60, probe_timeout_s=30, order_latency_ms=0.02,
             nasdaq_feed_latency_ms=0.02)
LAT_O = 20 * US
REBATE_C = 0.20
HORIZONS_MS = [0, 10, 1000, 10_000, 60_000]
MAIN_H = "mk_10000"                                        # main outcome: 10 s markout
LEADS_MS = {"last": 0, "1ms": 1, "10ms": 10}               # cancel-decision times before the last chance


def coefs(train):
    path = os.path.join(OUT, "fill_study_coefs.json")
    if os.path.exists(path):
        c = json.load(open(path))
        if c["train"] == train:
            return np.array(c["b"])
    b, _ = RP.fit(train, "capture")
    json.dump({"train": train, "b": list(map(float, b))}, open(path, "w"))
    return b


def features(d, s, side, b):
    """Features as the strategy sees them at local times s, signed so + means 'good for us'."""
    f = SR.features_at(d, s)
    pred = SR.predict(f, b)                                # predicted TLT mid move over 1 s, ticks
    return pd.DataFrame({
        "sig": side * pred,                                # + : model expects the price to move our way
        "imb": side * f.tlt_imb.to_numpy(),                # + : our side of TLT's book is the heavier one
        "zb10": side * f.zb_ret_10.to_numpy(),             # + : ZB just moved our way (10 ms)
        "zb1000": side * f.zb_ret_1000.to_numpy(),
        "tlt1s": side * f.tlt_ret_1s.to_numpy(),
        "spread": f.spread.to_numpy(),
    })


def day_rows(day, orders, b):
    q = P.load_tob(day, "tlt")
    d = {"TLT": q, "ZB": P.load_tob(day, "zb", clock="capture")}
    o = orders[orders.tag.isin(["buy", "sell"]) & (orders.end != "rejected")].copy().reset_index(drop=True)
    side = o.side.to_numpy()
    out = o[["id", "day", "side", "px", "sent_t", "arrive_t", "done_t", "ahead_at_entry", "ahead_at_fill",
             "end", "fill_kind"]].copy()
    out["filled"] = (o.end == "filled").to_numpy()
    j = features(d, o.sent_t.to_numpy(), side, b).add_prefix("j_")
    out = pd.concat([out, j], axis=1)
    # own level size seen at join, and the queue ahead relative to it
    out["log_ahead"] = np.log1p(o.ahead_at_entry.clip(lower=0))
    # cancel-decision features, for filled orders
    for name, lead in LEADS_MS.items():
        s = o.done_t.to_numpy() - LAT_O - 1 - lead * MS
        f = features(d, s, side, b).add_prefix(f"c{name}_")
        i = q.index_at(s - SR.LAT_T)
        at_touch = np.where(side > 0, np.isclose(q.bid[i], o.px), np.isclose(q.ask[i], o.px))
        lvl = np.where(side > 0, q.bsz[i], q.asz[i])
        f[f"c{name}_level"] = np.where(at_touch, lvl, 0)               # size left at our price (0: no longer the touch)
        f[f"c{name}_log_level"] = np.log1p(f[f"c{name}_level"])
        f[f"c{name}_in_queue_s"] = (s - o.arrive_t.to_numpy()) / 1e9
        f.loc[~out.filled.to_numpy()] = np.nan                         # only meaningful for fills
        out = pd.concat([out, f], axis=1)
    # outcomes
    t = o.done_t.to_numpy()
    for h in HORIZONS_MS:
        i = q.index_at(t + h * MS)
        out[f"mk_{h}"] = np.where(out.filled, 100 * side * ((q.bid[i] + q.ask[i]) / 2 - o.px), np.nan)
    out["value"] = out[MAIN_H] + REBATE_C                        # filled orders
    out["order_value"] = np.where(out.filled, out.value, 0.0)    # every order
    return out


def build(days, b):
    res = P.run_many(days, [PROBE | {"probe_phase_s": p} for p in PHASES], keep_quotes=False)
    by_day = {}
    for k in res:
        for r in res[k]:
            by_day.setdefault(r.day, []).append(r.orders)
    rows = []
    for d in days:
        rows.append(day_rows(d, pd.concat(by_day[d], ignore_index=True), b))
        print(f"  {d}: {len(rows[-1]):,} entry orders, {int(rows[-1].filled.sum()):,} filled", flush=True)
    df = pd.concat(rows, ignore_index=True)
    df["month"] = df.day.str[:6]
    df["test"] = df.day >= RP.TRAIN_END
    return df


# ----------------------------------------------------------------------------- statistics
def clustered(df, col, mask):
    """Day-clustered difference in mean `col` between rows in mask and the rest."""
    g = df.assign(_in=mask).groupby(["day", "_in"])[col].mean().unstack()
    diff = (g[True] - g[False]).dropna()
    t = diff.mean() / (diff.std(ddof=1) / np.sqrt(len(diff))) if len(diff) > 2 else np.nan
    return diff.mean(), t, (diff > 0).mean(), len(diff)


def bucket_table(df, col, edges, value_cols, labels=None):
    b = pd.cut(df[col], edges, labels=labels, include_lowest=True)
    t = df.groupby(b, observed=True).agg(n=(value_cols[0], "size"), **{c: (c, "mean") for c in value_cols})
    return t


def quintile_edges(x):
    e = np.quantile(x.dropna(), [0, .2, .4, .6, .8, 1])
    e[0], e[-1] = -np.inf, np.inf
    return np.unique(e)


def fmt(t):
    return t.round(3).to_string()


def main():
    np.seterr(all="ignore")
    pd.set_option("display.width", 220, "display.max_columns", 40)
    os.makedirs(OUT, exist_ok=True)
    days = P.days()
    train = [d for d in days if d < RP.TRAIN_END]
    b = coefs(train)
    cache = os.path.join(OUT, "fill_study_rows.parquet")
    if os.path.exists(cache) and pd.read_parquet(cache, columns=["day"]).day.nunique() == len(days):
        df = pd.read_parquet(cache)
    else:
        print(f"building dataset: {len(PHASES)} probe phases x {len(days)} days")
        df = build(days, b)
        df.to_parquet(cache)
    tr, te = df[~df.test], df[df.test]
    F = df[df.filled]
    Ftr, Fte = tr[tr.filled], te[te.filled]
    mk = [f"mk_{h}" for h in HORIZONS_MS]

    print(f"\n{len(df):,} entry orders on {df.day.nunique()} days; fill rate {df.filled.mean():.1%}; "
          f"train {len(tr):,} orders / {len(Ftr):,} fills, test {len(te):,} / {len(Fte):,}")
    print("\nA. Baseline: fill markouts (cents/share, before the 0.20c rebate), by month")
    print(fmt(F.groupby("month")[mk + ["value"]].mean().assign(fill_rate=df.groupby("month").filled.mean(),
                                                                     order_value=df.groupby("month").order_value.mean())))

    print("\nB. How the fill happened (all days): 'through' = the level was swept past us")
    print(fmt(F.groupby("fill_kind").agg(n=("value", "size"), **{c: (c, "mean") for c in mk}, value=("value", "mean"))))

    # C. join decision ------------------------------------------------------------------
    print("\nC. Join decision: buckets by what is known when the order is sent "
          "(edges from February quintiles; values from the TEST months)")
    for col, lab in (("j_sig", "signal for us at join (ticks, 1 s model)"),
                     ("j_imb", "TLT imbalance toward our side at join"),
                     ("log_ahead", "log(1 + shares ahead) at join")):
        e = quintile_edges(tr[col])
        t = te.groupby(pd.cut(te[col], e, include_lowest=True), observed=True).agg(
            orders=("filled", "size"), fill_rate=("filled", "mean"), fill_value=("value", "mean"),
            order_value=("order_value", "mean"), mk_10ms=("mk_10", "mean"))
        print(f"  -- {lab}")
        print("  " + fmt(t).replace("\n", "\n  "))

    # D. cancel decision ------------------------------------------------------------------
    print("\nD. Cancel decision: filled orders, by signal at the last moment a cancel could still beat the fill "
          "(edges from February; TEST months)")
    for name in LEADS_MS:
        col = f"c{name}_sig"
        e = quintile_edges(Ftr[col])
        t = Fte.groupby(pd.cut(Fte[col], e, include_lowest=True), observed=True).agg(
            n=("value", "size"), mk_10ms=("mk_10", "mean"), mk_1s=("mk_1000", "mean"), value=("value", "mean"))
        print(f"  -- signal {name if name != 'last' else 'at the last chance'}{' earlier' if name != 'last' else ''}")
        print("  " + fmt(t).replace("\n", "\n  "))
    print("  -- size left at our price at the last chance (0: price already moved off us)")
    e = [-0.5, 0.5, 500, 2000, 5000, np.inf]
    t = Fte.groupby(pd.cut(Fte["clast_level"], e), observed=True).agg(
        n=("value", "size"), mk_10ms=("mk_10", "mean"), value=("value", "mean"))
    print("  " + fmt(t).replace("\n", "\n  "))

    # E. out-of-sample models -----------------------------------------------------------------
    print("\nE. Linear models fitted on February, scored on March-April")
    feats_join = ["j_sig", "j_imb", "j_zb10", "j_zb1000", "j_tlt1s", "log_ahead", "j_spread"]
    feats_cancel = ["clast_sig", "clast_imb", "clast_zb10", "clast_zb1000", "clast_tlt1s", "clast_log_level",
                    "clast_in_queue_s", "clast_spread"]
    out_rows = []

    def fit_lin(X, y):
        A = np.column_stack([np.ones(len(X)), X])
        return np.linalg.lstsq(A, y, rcond=None)[0]

    def pred_lin(X, w):
        return np.column_stack([np.ones(len(X)), X]) @ w

    # join: predict per-order value (0 if unfilled) from join-time features
    trj, tej = tr.dropna(subset=feats_join), te.dropna(subset=feats_join).copy()
    w_j = fit_lin(trj[feats_join].to_numpy(), trj.order_value.to_numpy())
    tej["p"] = pred_lin(tej[feats_join].to_numpy(), w_j)
    thr_j = 0.0
    keep = tej.p > thr_j
    # cancel: predict fill value from last-chance features (filled orders)
    trc, tec = Ftr.dropna(subset=feats_cancel), Fte.dropna(subset=feats_cancel).copy()
    w_c = fit_lin(trc[feats_cancel].to_numpy(), trc.value.to_numpy())
    tec["p"] = pred_lin(tec[feats_cancel].to_numpy(), w_c)
    print("  join model (target: per-order value, cents/share):",
          dict(zip(["const"] + feats_join, np.round(w_j, 3))))
    print("  cancel model (target: fill value, cents/share):",
          dict(zip(["const"] + feats_cancel, np.round(w_c, 3))))
    for name, frame, target, cuts in (("join", tej, "order_value", None), ("cancel", tec, "value", None)):
        r = np.corrcoef(frame.p, frame[target])[0, 1]
        dec = pd.qcut(frame.p, 10, labels=False, duplicates="drop")
        t = frame.groupby(dec)[target].agg(["size", "mean"])
        print(f"\n  {name}: out-of-sample corr(pred, realised) {r:.3f}; realised {target} by predicted decile (test):")
        print("  " + fmt(t.T).replace("\n", "\n  "))

    # rules: skip joins predicted negative; cancel fills predicted negative (thresholds fixed at 0 a priori)
    print("\n  Rules with the threshold fixed at 0 (not tuned):")
    m_skip = tej.p <= 0
    d, tval, frac, n = clustered(tej, "order_value", ~m_skip)
    print(f"   join only if predicted value > 0: keeps {(~m_skip).mean():.1%} of orders; value per kept order "
          f"{tej.order_value[~m_skip].mean():.3f}c vs skipped {tej.order_value[m_skip].mean():.3f}c "
          f"(all {tej.order_value.mean():.3f}c); day-clustered diff {d:.3f}c, t {tval:.1f}, kept>skipped on {frac:.0%} of {n} days")
    m_can = tec.p <= 0
    d, tval, frac, n = clustered(tec, "value", ~m_can)
    print(f"   cancel if predicted fill value <= 0: would cancel {m_can.mean():.1%} of fills; kept fills "
          f"{tec.value[~m_can].mean():.3f}c vs cancelled {tec.value[m_can].mean():.3f}c "
          f"(all {tec.value.mean():.3f}c); day-clustered diff {d:.3f}c, t {tval:.1f}, kept>cancelled on {frac:.0%} of {n} days")
    print("   (the cancel rule's cost is not counted here: cancelling also gives up the queue spot of orders that"
          " would not have filled at that moment, and the cancel itself can lose the race)")

    # F. robustness ------------------------------------------------------------------
    print("\nF. Robustness (test months): value of kept vs dropped, by month, by day volatility, without best days")
    vol = {}
    for dd in te.day.unique():
        q = P.load_tob(dd, "tlt")
        g = np.arange(P.at(dd, "09:35"), P.at(dd, "15:55"), 60 * 1_000_000_000)
        i = q.index_at(g)
        m = (q.bid[i] + q.ask[i]) / 2
        vol[dd] = np.std(np.diff(m)) * 100
    vol = pd.Series(vol, name="vol_c_per_min")
    terc = pd.qcut(vol, 3, labels=["calm", "mid", "volatile"])
    for name, frame, target, mask in (("join", tej, "order_value", ~m_skip), ("cancel", tec, "value", ~m_can)):
        f = frame.assign(keep=mask.to_numpy(), month=frame.day.str[:6], regime=frame.day.map(terc))
        rows = []
        for key, g in list(f.groupby("month")) + list(f.groupby("regime", observed=True)):
            d, tval, frac, n = clustered(g, target, g.keep)
            rows.append({"group": key, "days": n, "kept": g[target][g.keep].mean(), "dropped": g[target][~g.keep].mean(),
                         "all": g[target].mean(), "diff": d, "t": tval, "days_better": frac})
        daily = f.groupby(["day", "keep"])[target].mean().unstack()
        dd_ = (daily[True] - daily[False]).dropna().sort_values()
        rows.append({"group": "without best 3 days", "days": len(dd_) - 3, "diff": dd_.iloc[:-3].mean(),
                     "days_better": (dd_.iloc[:-3] > 0).mean()})
        rows.append({"group": "without worst 3 days", "days": len(dd_) - 3, "diff": dd_.iloc[3:].mean(),
                     "days_better": (dd_.iloc[3:] > 0).mean()})
        print(f"  -- {name} rule ({target}, cents/share)")
        print("  " + fmt(pd.DataFrame(rows).set_index("group")).replace("\n", "\n  "))
    print("  day volatility terciles (TLT mid, cents per minute):",
          vol.groupby(terc, observed=True).agg(["min", "max"]).round(2).to_dict("index"))


if __name__ == "__main__":
    main()
