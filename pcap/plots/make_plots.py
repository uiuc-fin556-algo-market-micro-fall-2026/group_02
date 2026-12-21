"""Figures for demoing the ZB -> TLT study.  python pcap/plots/make_plots.py [name ...]

Writes PNGs to pcap/plots/. Each figure computes its own data from the decoded pcaps or the
backtest engine; see the docstring of each fig_* function.
"""
import json
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates                                    # noqa: E402
import matplotlib.pyplot as plt                            # noqa: E402
import numpy as np                                         # noqa: E402
import pandas as pd                                        # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
sys.path.insert(0, PCAP)
sys.path.insert(0, os.path.join(PCAP, "research"))
import pcapbt as P                                         # noqa: E402
import run_pcap as RP                                      # noqa: E402
import run_queue as RQ                                     # noqa: E402
import leaders as LD                                       # noqa: E402

MS, US = 1_000_000, 1_000

# Reference palette (dataviz skill, light mode): categorical slots 1-3, then neutrals
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
INK, INK2, GRID, REF = "#191919", "#666666", "#e6e6e6", "#9c9c9c"
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 10.5, "text.color": INK, "axes.labelcolor": INK2,
    "axes.edgecolor": GRID, "axes.linewidth": 1, "xtick.color": INK2, "ytick.color": INK2,
    "xtick.major.size": 0, "ytick.major.size": 0, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
    "axes.spines.top": False, "axes.spines.right": False, "axes.titlesize": 13, "axes.titleweight": "bold",
    "axes.titlelocation": "left", "axes.titlepad": 26, "figure.dpi": 150, "savefig.bbox": "tight",
    "legend.frameon": False, "lines.linewidth": 2, "text.parse_math": False})


def subtitle(ax, text):
    ax.text(0, 1.02, text, transform=ax.transAxes, color=INK2, fontsize=10, va="bottom")


def save(fig, name):
    path = os.path.join(HERE, f"{name}.png")
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    print("wrote", path)


def test_days():
    return [d for d in P.days() if d >= RP.TRAIN_END]


# ---------------------------------------------------------------------------------------------
def fig_race():
    """When does TLT react to a ZB price change? Event study over all 58 days: every time the
    ZB front-month mid moves by a full tick (09:31-15:55), the average signed TLT mid change
    from the moment the change was captured in Aurora, out to 10 s. ZB on capture time, TLT on
    Nasdaq time (both exchange-synchronised clocks)."""
    lags = np.concatenate([[0], np.logspace(1, 7, 61)]) * US        # 0, 10 us .. 10 s
    tot, n = np.zeros(len(lags)), 0
    for d in P.days():
        z, t = P.load_tob(d, "zb", clock="capture"), P.load_tob(d, "tlt")
        zt = np.maximum.accumulate(z.t)
        dm = np.diff(z.mid)
        k = np.nonzero(np.abs(dm) > 1e-9)[0] + 1
        ev = zt[k]
        ok = (ev >= P.at(d, "09:31")) & (ev < P.at(d, "15:55"))
        ev, sgn = ev[ok], np.sign(dm[k - 1][ok])
        base = LD.asof(t.t, t.mid, ev)
        for j, L in enumerate(lags):
            tot[j] += np.sum(sgn * (LD.asof(t.t, t.mid, ev + L) - base) * 100)
        n += len(ev)
    resp = tot / n
    x = np.maximum(lags, 3 * US) / MS                                # put lag 0 at the left edge
    frac4 = np.interp(4.0, x, resp) / resp[-1]
    frac10 = np.interp(10.0, x, resp) / resp[-1]
    fig, ax = plt.subplots(figsize=(8.6, 4.6))
    ax.axvspan(x[0], 4.0, color=ORANGE, alpha=0.08, lw=0)
    ax.plot(x, resp, color=BLUE)
    ax.axvline(4.0, color=ORANGE, lw=1.5)
    ax.text(4.0 * 1.1, resp[-1] * 0.18, "we see the ZB change here\n(Aurora → Carteret, 4 ms)",
            color=INK, fontsize=9.5, va="center")
    ax.text(x[0] * 1.2, resp[-1] * 0.93, f"{frac4:.0%} of TLT's 10 s move has happened\nbefore we can react, {frac10:.0%} by 10 ms",
            color=INK, fontsize=9.5, va="top")
    ax.annotate(f"{resp[-1]:.2f}¢ after 10 s", (x[-1], resp[-1]), xytext=(-6, -16), textcoords="offset points",
                ha="right", color=INK, fontsize=9.5)
    ax.set_xscale("log")
    ax.set_xlim(x[0], x[-1])
    ax.set_ylim(bottom=min(0, resp.min()) - 0.01)
    ax.set_xticks([0.01, 0.1, 1, 4, 100, 1000, 10_000])
    ax.set_xticklabels(["10 µs", "100 µs", "1 ms", "4 ms", "100 ms", "1 s", "10 s"])
    ax.minorticks_off()
    ax.set_xlabel("time after the ZB change was captured in Aurora (log scale)")
    ax.set_ylabel("average TLT mid move in ZB's direction (¢)")
    ax.set_title("TLT reacts the instant ZB news can reach New Jersey")
    subtitle(ax, f"Every ZB front-month mid change, 09:31–15:55 ET, Feb–Apr 2025 ({n:,} events on 58 days)")
    save(fig, "1_race")


# ---------------------------------------------------------------------------------------------
def fig_hurdle():
    """Predicted edge vs what a taker entry actually earned, 1 s horizon. Model: TLT book +
    ZB (leaders.py '+zb'), fitted on February, scored on March-April. Two versions: ZB seen
    4 ms late (real), and ZB seen instantly (physically impossible upper bound). The dashed
    line is the ~1.1c a round trip costs on top of the entry."""
    days = P.days()
    tr_d = [d for d in days if d < RP.TRAIN_END]
    out = {}
    cache = os.path.join(os.environ.get("TEMP", HERE), "fin556_hurdle_{}.parquet")
    for lat in (4.0, 0.0):
        if os.path.exists(cache.format(lat)):
            g = pd.read_parquet(cache.format(lat))
        else:
            fr = [LD.frame(d, LD.load(d), lat, np.random.default_rng(int(d))) for d in days]
            df = pd.concat(fr, ignore_index=True).dropna()
            tr, te = df[df.day.isin(tr_d)], df[~df.day.isin(tr_d)]
            _, _, edge, pnl = LD.evaluate(tr, te, LD.MODELS["+zb"], 1000)
            g = pd.DataFrame({"edge": edge, "pnl": pnl, "day": te.day.to_numpy()})
            g.to_parquet(cache.format(lat))
        g = g[g.edge > -0.5]
        bins = [-0.5, -0.4, -0.3, -0.2, -0.1, 0, 0.1, 0.2, 0.3, 0.45, 0.6, 0.8, np.inf]
        g["bin"] = pd.cut(g.edge, bins)
        a = g.groupby("bin", observed=True).agg(x=("edge", "mean"), y=("pnl", "mean"), n=("pnl", "size"))
        dd = g.groupby(["bin", "day"], observed=True).pnl.mean().groupby("bin", observed=True)
        a["se"] = dd.std() / np.sqrt(dd.size())
        out[lat] = a[a.n >= 100]
        out[f"n{lat}"] = int((g.edge > 0.3).sum())
        print(f"  hurdle, {lat} ms:\n{a.round(3)}")
    fig, ax = plt.subplots(figsize=(8.6, 4.8))
    ax.axhline(LD.ROUND_TRIP_COST_C, color=INK2, lw=1.2, ls=(0, (4, 3)))
    ax.text(-0.48, LD.ROUND_TRIP_COST_C - 0.04, "needed to pay for the exit and fees (≈1.1¢)", color=INK, fontsize=9.5,
            va="top")
    ax.axhline(0, color=REF, lw=1)
    ax.plot([-0.5, 1.1], [-0.5, 1.1], color=REF, lw=1, ls=(0, (1, 2)))
    ax.text(1.02, 0.86, "if the predictions\nwere exact", color=INK2, fontsize=9, ha="left", va="top")
    for lat, col, lab in ((0.0, AQUA, "ZB seen instantly (impossible)"), (4.0, BLUE, "ZB seen 4 ms late (real)")):
        a = out[lat]
        ax.fill_between(a.x, a.y - 1.96 * a.se, a.y + 1.96 * a.se, color=col, alpha=0.15, lw=0)
        ax.plot(a.x, a.y, color=col, marker="o", ms=4.5, mec="white", mew=1)
        ax.annotate(lab, (a.x.iloc[-1], a.y.iloc[-1]), xytext=(6, 0), textcoords="offset points", va="center",
                    color=INK, fontsize=9.5)
    ratio = out["n0.0"] / out["n4.0"]
    for k in ("n0.0", "n4.0"):
        out.pop(k)
    ax.text(1.62, -0.55, f"Seeing ZB 4 ms late leaves {ratio:.0f}× fewer moments\nwith a predicted edge above 0.3¢",
            color=INK, fontsize=9.5, ha="right", va="bottom")
    ax.set_xlim(-0.52, max(a.x.max() for a in out.values()) + 0.5)
    ax.set_xlabel("predicted edge at entry, after paying half the spread (¢)")
    ax.set_ylabel("realized entry P&L after 1 s (¢/share)")
    ax.set_title("The prediction works, but never by enough to pay for a round trip")
    subtitle(ax, "March–April test set, model fitted on February; bands are 95% intervals across days; "
                 "bins with 100+ samples")
    save(fig, "2_hurdle")


# ---------------------------------------------------------------------------------------------
def fig_days():
    """SignalTaker (entry_edge 0.3, exit_edge 0.5, 4 ms) on all 58 days: cumulative net P&L,
    and the same with the three best days removed."""
    b, _ = RQ.models()
    cfg = RP.SIGNAL | {f"c{i}": float(v) for i, v in enumerate(b)} | {"entry_edge": 0.3, "cme_latency_ms": 4.0}
    days = P.days()
    r = P.run_many(days, [cfg], keep_quotes=False)["0"]
    s = pd.Series({x.day: x.pnl_net for x in r}).reindex(days).fillna(0)
    best = s.nlargest(3).index
    dt = pd.to_datetime(s.index)
    fig, ax = plt.subplots(figsize=(8.6, 4.6))
    ax.axhline(0, color=REF, lw=1)
    ax.plot(dt, s.cumsum(), color=BLUE)
    ax.plot(dt, s.where(~s.index.isin(best), 0).cumsum(), color=ORANGE)
    for d in best:
        i = s.index.get_loc(d)
        ax.annotate(pd.to_datetime(d).strftime("%b %d").replace(" 0", " "),
                    (dt[i], s.cumsum().iloc[i]), xytext=(-4, 8), textcoords="offset points", ha="right",
                    color=INK, fontsize=9)
        ax.plot(dt[i], s.cumsum().iloc[i], "o", color=BLUE, ms=6, mec="white", mew=1.5)
    ax.annotate("all 58 days", (dt[-1], s.cumsum().iloc[-1]), xytext=(6, 0), textcoords="offset points",
                va="center", color=INK, fontsize=9.5)
    ax.annotate("without the 3 best days", (dt[-1], s.where(~s.index.isin(best), 0).cumsum().iloc[-1]),
                xytext=(6, 0), textcoords="offset points", va="center", color=INK, fontsize=9.5)
    ax.set_xlim(right=dt[-1] + pd.Timedelta(days=17))
    ax.set_ylabel("cumulative net P&L ($, 100-share clips)")
    ax.set_title("The taker's profit comes from three violent days")
    money = lambda v: f"{'−' if v < 0 else ''}${abs(v):,.0f}"
    subtitle(ax, f"SignalTaker, entry edge 0.3¢, ZB 4 ms late (model fitted on February); total {money(s.sum())}, "
                 f"{money(s.drop(best).sum())} without the 3 best days")
    import matplotlib.dates as mdates
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    save(fig, "3_days")


# ---------------------------------------------------------------------------------------------
def fig_microscope():
    """One trade under the microscope: the largest ZB move behind any SignalTaker entry on a
    test day, with both books on one time axis (Aurora capture time of the ZB change = 0)."""
    b, _ = RQ.models()
    cfg = RP.SIGNAL | {f"c{i}": float(v) for i, v in enumerate(b)} | {"entry_edge": 0.0, "cme_latency_ms": 4.0}
    day = "20250310"
    r = P.run_many([day], [cfg], keep_quotes=False)["0"][0]
    z, t = P.load_tob(day, "zb", clock="capture"), P.load_tob(day, "tlt")
    zt = np.maximum.accumulate(z.t)
    best = None
    for f in r.fills:
        if f.tag not in ("buy", "sell"):
            continue
        see = f.sent_t - 4 * MS                     # ZB changes we could have seen by the send
        i1 = np.searchsorted(zt, see, side="right") - 1
        i0 = np.searchsorted(zt, see - 5 * MS, side="right") - 1
        mv = f.side * (z.mid[i1] - z.mid[i0]) * 32
        if best is None or mv > best[0]:
            best = (mv, f)
    mv, f = best
    i1 = np.searchsorted(zt, f.sent_t - 4 * MS, side="right") - 1
    j = i1
    while j > 0 and z.mid[j - 1] == z.mid[i1]:
        j -= 1
    t0 = zt[j]                                      # when the last ZB change was captured
    lo, hi = t0 - 3 * MS, t0 + 16 * MS
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(8.6, 6.2), sharex=True, gridspec_kw={"height_ratios": [1, 1.25],
                                                                                         "hspace": 0.35})

    def steps(ax, tt, bid, ask, scale, unit):
        m = (tt <= hi) & (np.arange(len(tt)) >= np.searchsorted(tt, lo, side="right") - 1)
        x = (np.r_[max(tt[m][0], lo), tt[m][1:], hi] - t0) / MS
        for v, col, lab in ((bid[m], BLUE, "bid"), (ask[m], ORANGE, "ask")):
            y = np.r_[v, v[-1]] * scale
            ax.step(x, y, where="post", color=col)
            ax.annotate(lab, (x[-1], y[-1]), xytext=(4, 0), textcoords="offset points", va="center",
                        color=INK, fontsize=9.5)
        ax.set_ylabel(unit)

    steps(a1, zt, z.bid, z.ask, 1.0, f"ZB ({z.contract}) price")
    a1.yaxis.set_major_locator(matplotlib.ticker.MultipleLocator(1 / 32))
    a1.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(
        lambda v, _: f"{int(np.floor(v + 1e-9))}-{round((v - np.floor(v + 1e-9)) * 32):02d}"))
    a1.set_title("One entry, millisecond by millisecond")
    subtitle(a1, f"{pd.to_datetime(day):%b %d}, the largest ZB move behind any entry that day; "
                 "0 = ZB change captured in Aurora")
    steps(a2, t.t, t.bid, t.ask, 1.0, "TLT price ($)")
    for ax in (a1, a2):
        ax.axvline(0, color=REF, lw=1)
        ax.axvline((f.sent_t - t0) / MS, color=INK2, lw=1, ls=(0, (4, 3)))
    a1.text((f.sent_t - t0) / MS + 0.25, a1.get_ylim()[1], "we hear of it (4 ms) and send", color=INK, fontsize=9.5,
            va="top")
    a2.plot((f.t - t0) / MS, f.price, "o", color=INK, ms=7, mec="white", mew=1.5, zorder=5)
    q1 = t.slice(f.t, f.t + 1000 * MS)
    a2.annotate(f"our {'buy' if f.side > 0 else 'sell'} fills at {f.price:.2f}\n(TLT mid 1 s later: {q1.mid[-1]:.3f})",
                ((f.t - t0) / MS, f.price),
                xytext=(10, -26 if f.side > 0 else 8), textcoords="offset points", color=INK, fontsize=9.5)
    a2.set_xlabel("milliseconds after the ZB change")
    a2.yaxis.set_major_locator(matplotlib.ticker.MultipleLocator(0.01))
    a2.yaxis.set_major_formatter(matplotlib.ticker.FormatStrFormatter("%.2f"))
    pre = t.t[(t.t > t0) & (t.t < t0 + 4 * MS)]
    if len(pre):
        k = np.searchsorted(t.t, pre[0])
        a2.annotate("TLT starts moving before news\nfrom Chicago could reach New Jersey",
                    ((pre[0] - t0) / MS, t.bid[k]), xytext=(0.47, 0.97), textcoords="axes fraction",
                    ha="left", va="top", color=INK, fontsize=9.5,
                    arrowprops=dict(arrowstyle="-", color=INK2, lw=1, shrinkB=4))
    a2.set_xlim((lo - t0) / MS, (hi - t0) / MS + 1.5)
    q = t.slice(f.t, f.t + 1000 * MS)
    print(f"  microscope: {mv:.1f} ZB ticks, fill {f.price}, TLT mid 1 s later {q.mid[-1]:.3f}")
    save(fig, "4_microscope")


# ---------------------------------------------------------------------------------------------
def fig_adverse():
    """What a passive fill is worth over time, by how it filled (QueueProbe fills from the fill
    study, all 58 days): markout = side x (TLT mid later - fill price), before the rebate."""
    d = pd.read_parquet(os.path.join(PCAP, "results", "fill_study_rows.parquet"))
    f = d[d.filled & d.fill_kind.isin(["behind", "through"])]
    H = [0, 10, 1000, 10_000, 60_000]
    lab = {"behind": "queue ahead of us cleared, then filled", "through": "price traded through ours"}
    fig, ax = plt.subplots(figsize=(8.6, 4.6))
    x = np.array([0.1, 10, 1000, 10_000, 60_000])
    ax.axhline(0, color=REF, lw=1)
    ax.axhline(-0.20, color=INK2, lw=1.2, ls=(0, (4, 3)))
    ax.text(14, -0.20 + 0.03, "maker rebate (0.20¢): below this line the fill loses money", color=INK,
            fontsize=9.5)
    for k, col in (("behind", BLUE), ("through", ORANGE)):
        g = f[f.fill_kind == k]
        y = np.array([g[f"mk_{h}"].mean() for h in H])
        ax.plot(x, y, color=col, marker="o", ms=5, mec="white", mew=1)
        ax.annotate(f"{lab[k]} ({len(g) / len(f):.0%} of fills)", (x[-1], y[-1]), xytext=(-4, -14 if k == "behind" else 10),
                    textcoords="offset points", ha="right", color=INK, fontsize=9.5)
    ax.set_xscale("log")
    ax.set_xticks(x)
    ax.set_xticklabels(["at fill", "10 ms", "1 s", "10 s", "60 s"])
    ax.minorticks_off()
    ax.set_xlabel("time after the fill (log scale)")
    ax.set_ylabel("markout (¢/share, before rebate)")
    ax.set_title("Passive fills are underwater within 10 ms, and stay there")
    subtitle(ax, f"{len(f):,} resting orders in TLT that filled, Feb–Apr 2025")
    save(fig, "5_adverse_selection")


# ---------------------------------------------------------------------------------------------
def fig_bug():
    """QueueMaker on March-April with the old priced-execution rule (legacy_priced_exec=1,
    strict_queue=0) and the corrected rules: cumulative net P&L, and shares still ahead of
    us when we were filled."""
    b, w = RQ.models()
    best = dict(join_thr=0.4, cancel_thr=0.0, exit_thr=-0.4, exit_cross_after_s=120)
    cfgs = [RQ.base_config(b, w, **best, legacy_priced_exec=1, strict_queue=0), RQ.base_config(b, w, **best)]
    days = test_days()
    res = P.run_many(days, cfgs, keep_quotes=False)
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 4.4), gridspec_kw={"width_ratios": [1.35, 1], "wspace": 0.3})
    lab = {"0": "old fill rule", "1": "corrected"}
    col = {"0": ORANGE, "1": BLUE}
    a1.axhline(0, color=REF, lw=1)
    for k in ("0", "1"):
        s = pd.Series({x.day: x.pnl_net for x in res[k]}).reindex(days).fillna(0).cumsum()
        dt = pd.to_datetime(s.index)
        a1.plot(dt, s, color=col[k])
        a1.annotate(f"{lab[k]}: {'+' if s.iloc[-1] > 0 else '−'}${abs(s.iloc[-1]):,.0f}", (dt[-1], s.iloc[-1]), xytext=(-4, 8 if k == "0" else -14),
                    textcoords="offset points", ha="right", color=INK, fontsize=9.5)
    import matplotlib.dates as mdates
    a1.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    a1.xaxis.set_major_locator(mdates.DayLocator(bymonthday=[1, 15]))
    a1.set_ylabel("cumulative net P&L ($)")
    a1.set_title("Too good to be true: a queue-model bug")
    subtitle(a1, "QueueMaker, March–April, same settings, two fill rules")
    xs = np.unique(np.round(np.logspace(0, 4, 41)))
    for k in ("0", "1"):
        o = pd.concat([r.orders for r in res[k]])
        a = o[(o.end == "filled") & (o.fill_kind != "take")].ahead_at_fill.clip(lower=0).to_numpy()
        y = np.array([np.mean(a >= x) for x in xs])
        a2.plot(xs, y, color=col[k])
        a2.annotate(lab[k], (xs[len(xs) // 3], y[len(xs) // 3]), xytext=(4, 6), textcoords="offset points",
                    color=INK, fontsize=9.5)
        print(f"  bug: {lab[k]} {len(a)} passive fills, {np.mean(a > 0):.0%} with shares still ahead, "
              f"{np.mean(a >= 1000):.0%} with 1,000+")
    a2.set_xscale("log")
    a2.set_xticks([1, 10, 100, 1000, 10_000])
    a2.set_xticklabels(["1", "10", "100", "1k", "10k"])
    a2.minorticks_off()
    a2.set_xlabel("shares still ahead of us when filled, at least (log scale)")
    a2.set_ylabel("share of passive fills")
    a2.set_ylim(bottom=0)
    a2.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1, decimals=0))
    a2.set_title("The old rule filled us mid-queue")
    subtitle(a2, "price-time priority allows none, except trades through our price")
    save(fig, "6_bug")


# ---------------------------------------------------------------------------------------------
def fig_close():
    """Nasdaq closing cross: TLT's imbalance at 15:58 vs the move from the 15:58 mid to the
    closing price (closing_cross.py, one dot per day)."""
    d = pd.read_csv(os.path.join(PCAP, "results", "closing_cross.csv"), dtype={"day": str})
    g = d[d.snap == "15:58"]
    x, y = 100 * g.imb_frac.to_numpy(), g.close_minus_mid_c.to_numpy()
    b1, b0 = np.polyfit(x, y, 1)
    fig, ax = plt.subplots(figsize=(7.6, 5))
    ax.axhline(0, color=REF, lw=1)
    ax.axvline(0, color=REF, lw=1)
    ax.plot(x, y, "o", color=BLUE, ms=8, mec="white", mew=1.5, alpha=0.9)
    xx = np.linspace(x.min(), x.max(), 2)
    ax.plot(xx, b0 + b1 * xx, color=ORANGE, lw=2)
    ax.annotate(f"fit: {b1:.2f}¢ per 1% imbalance", (xx[-1], b0 + b1 * xx[-1]), xytext=(-4, 8),
                textcoords="offset points", ha="right", color=INK, fontsize=9.5)
    for _, r in g.loc[(g.close_minus_mid_c.abs() > np.quantile(np.abs(y), 0.94))].iterrows():
        ax.annotate(pd.to_datetime(r.day).strftime("%b %d"), (100 * r.imb_frac, r.close_minus_mid_c), xytext=(6, 0),
                    textcoords="offset points", va="center", color=INK2, fontsize=8.5)
    ax.set_xlabel("closing imbalance at 15:58, % of paired shares (+ = more buyers)")
    ax.set_ylabel("closing price − 15:58 mid (¢)")
    ax.set_title("The closing auction: the first hint, in TLT")
    hit = np.mean((np.sign(x) == np.sign(y))[(x != 0) & (y != 0)])
    subtitle(ax, f"TLT, one dot per day ({len(g)} days); correlation {np.corrcoef(x, y)[0, 1]:+.2f}, "
                 f"but the sign is right on only {hit:.0%} of days with an imbalance")
    save(fig, "7_closing_cross")


# ---------------------------------------------------------------------------------------------
# Closing cross across 100 Nasdaq-listed securities (cross_sample_scan.py -> cross_sample.py)
_CS = {}


def cross_rows(times):
    import cross_sample as CS
    key = tuple(times)
    if key not in _CS:
        _CS[key] = CS.load(list(times))
    return _CS[key]


def fig_cross_timing():
    """Every 10 s from 15:50:10 to 15:59:50, pooled over 100 symbols and 61 days: how often the imbalance sign
    matches close - mid, and what crossing the spread in its direction earns (net bp, mean over days)."""
    ts = list(range(10, 600, 10))
    d = cross_rows(ts)
    tr = d[d.sgn != 0]
    nz = tr[tr.move_bp != 0]
    hit = nz.groupby("t").apply(lambda g: (np.sign(g.imb) == np.sign(g.move_bp)).mean(), include_groups=False)
    allm = tr.groupby(["t", "day"]).take_bp.mean().groupby("t").mean()
    flt = tr[tr.edge_bp > 5].groupby(["t", "day"]).take_bp.mean().groupby("t").agg(["mean", "size"])
    flt = flt[flt["size"] >= 30]["mean"]                          # at least 30 trading days at that second
    x = lambda idx: np.asarray(idx) / 60                          # minutes after 15:50
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(8.4, 7), sharex=True, gridspec_kw=dict(hspace=0.45))
    a1.plot(x(hit.index), hit.values, color=BLUE)
    a1.axhline(0.5, color=REF, lw=1)
    a1.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1, decimals=0))
    a1.set_ylabel("imbalance sign = close direction")
    a1.set_title("The imbalance gets more accurate as the close approaches")
    subtitle(a1, "share of symbol-days with an imbalance where its sign matches close − mid; 100 symbols, 61 days")
    a2.axhline(0, color=REF, lw=1)
    a2.plot(x(allm.index), allm.values, color=ORANGE)
    a2.plot(x(flt.index), flt.values, color=BLUE)
    a2.annotate("every imbalance", (x(allm.index)[-1], allm.values[-1]), xytext=(6, 0), textcoords="offset points",
                va="center", color=INK, fontsize=9.5)
    a2.annotate("predicted edge > 5bp", (x(flt.index)[-1], flt.values[-1]), xytext=(6, 0), textcoords="offset points",
                va="center", color=INK, fontsize=9.5)
    a2.set_ylabel("net bp per trade (mean of daily means)")
    a2.set_title("But only the last seconds pay for the spread")
    subtitle(a2, "cross the spread in the imbalance's direction, exit at the close; net of half spread and 0.30¢ fee")
    for a in (a1, a2):
        a.axvline(5, color=GRID, lw=1.5, zorder=0)
        a.axvline(8, color=GRID, lw=1.5, zorder=0)
    a2.text(5, 1.0, " MOC cutoff,\n prices published", transform=a2.get_xaxis_transform(), color=INK2,
            fontsize=8.5, va="top")
    a2.text(8, 0.04, " LOC cutoff", transform=a2.get_xaxis_transform(), color=INK2, fontsize=8.5, va="bottom")
    a2.set_xticks(range(0, 11))
    a2.set_xticklabels([f"15:{50 + m}" if m < 10 else "16:00" for m in range(0, 11)])
    a2.set_xlim(0, 10.6)
    a2.set_xlabel("entry time (ET)")
    save(fig, "8_cross_timing")


def fig_cross_days():
    """Cumulative P&L over the 61 days, $10k per trade: every imbalance at 15:58 vs the filtered entry at 15:59:50
    (near indicative price > 5 bp beyond the far touch + fee). Exits assumed filled at the close."""
    import cross_sample as CS
    d = cross_rows([CS.ENTRIES["15:58"], CS.ENTRIES["15:59:50"]])
    tr = d[d.sgn != 0]
    a = tr[tr.entry == "15:58"].groupby("day").take_bp.sum() * 10_000 / 1e4
    b = tr[(tr.entry == "15:59:50") & (tr.edge_bp > 5)].groupby("day").take_bp.sum() * 10_000 / 1e4
    days = sorted(tr.day.unique())
    a, b = a.reindex(days, fill_value=0).cumsum(), b.reindex(days, fill_value=0).cumsum()
    xs = pd.to_datetime(pd.Index(days))
    fig, ax = plt.subplots(figsize=(8.4, 4.8))
    ax.axhline(0, color=REF, lw=1)
    ax.axvspan(pd.Timestamp("2025-03-01"), xs[-1] + pd.Timedelta(days=1), color="#f4f4f4", zorder=0)
    ax.text(pd.Timestamp("2025-03-03"), 1.0, "  March–April: test months", transform=ax.get_xaxis_transform(),
            color=INK2, fontsize=9, va="top")
    ax.step(xs, a.values, where="post", color=ORANGE)
    ax.step(xs, b.values, where="post", color=BLUE)
    for s, lab in [(a, "every imbalance, 15:58"), (b, "predicted edge > 5bp, 15:59:50")]:
        v = s.iloc[-1]
        ax.annotate(f"{lab}: {'−' if v < 0 else ''}${abs(v):,.0f}", (xs[-1], v), xytext=(6, 0), textcoords="offset points",
                    va="center", color=INK, fontsize=9.5)
    sp = pd.Timestamp("2025-03-21")
    ax.annotate("Mar 21: quad witching", (sp, a.loc["20250321"]), xytext=(-10, 26), textcoords="offset points",
                ha="right", color=INK2, fontsize=8.5, arrowprops=dict(arrowstyle="-", color=REF))
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"−${-v:,.0f}" if v < 0 else f"${v:,.0f}"))
    ax.set_ylabel("cumulative net P&L, $10k per trade")
    ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%b %d"))
    ax.set_title("Waiting for the last seconds turns noise into a steady edge")
    nb = int(((tr.entry == "15:59:50") & (tr.edge_bp > 5)).sum())
    subtitle(ax, f"100 Nasdaq-listed symbols, 61 days; filtered: {nb:,} trades, ~{nb / len(days):.0f} a day; "
                 "assumes every exit fills at the close")
    save(fig, "9_cross_days")


def fig_cross_exit():
    """The filtered 15:59:50 trades by outcome. After 15:58 the only way out in the cross is an imbalance-only (IO)
    order, re-priced to the Nasdaq far touch: it fills only when the close is at or beyond what we paid. The
    split is on that (close vs entry price); net bp includes the fee, so a fill at our own price is -0.3c."""
    import cross_sample as CS
    d = cross_rows([CS.ENTRIES["15:59:50"]])
    t = d[(d.sgn != 0) & (d.edge_bp > 5)]
    s = t.take_bp
    fills = t.take_c + CS.FEE_C >= 0                             # close at or beyond the price we paid
    win, lose = s[fills], s[~fills]
    bins = np.arange(-30, 41, 2)
    fig, ax = plt.subplots(figsize=(8.4, 4.8))
    ax.hist([lose.clip(-30, 40), win.clip(-30, 40)], bins=bins, color=[ORANGE, BLUE], rwidth=0.88, stacked=True)
    ax.axvline(0, color=REF, lw=1)
    ax.text(0.98, 0.92, f"IO exit fills at the close\n{len(win) / len(s):.0%} of trades, mean {win.mean():+.1f}bp".replace("-", "\u2212"),
            transform=ax.transAxes, ha="right", va="top", color=INK, fontsize=10)
    ax.text(0.02, 0.92, f"IO exit doesn't fill: still holding after 4PM\n{len(lose) / len(s):.0%} of trades, "
            f"mean {lose.mean():+.1f}bp at the close".replace("-", "\u2212"), transform=ax.transAxes, ha="left", va="top", color=INK,
            fontsize=10)
    ax.set_ylim(top=ax.get_ylim()[1] * 1.25)
    ax.set_xlabel("net bp per trade if exited at the closing price (clipped to −30…+40)")
    ax.set_ylabel("trades")
    ax.set_title("The catch: only the winners can get out in the auction")
    subtitle(ax, f"filtered 15:59:50 entries ({len(s):,} trades); the losers' true cost needs post-close prices")
    save(fig, "10_cross_exit")


def fig_cross_real():
    """Filtered 15:59:50 trades, bp per trade: assuming every exit fills at the close vs the realistic exit
    (IO order in the cross if the close is at or past our price, else cross the post-close spread at
    16:00:30). By group, plus the 6 ETFs whose post-close book was tight in February, tested Mar-Apr."""
    import cross_post as X
    t = X.trades()
    t["real"] = np.where(t.io_fills, t.take_bp, t.post_630)
    feb = X.feb_spreads()
    tight = set(feb[feb <= 3].index)
    names = {"heavy": "40 heavily traded stocks", "mid": "40 mid-size stocks", "etf_top": "10 largest ETFs",
             "etf_random": "10 random ETFs"}
    rows = []
    for g in ["heavy", "mid", "etf_top", "etf_random"]:
        x = t[t.group == g].dropna(subset=["real"])
        rows.append((names[g], x.take_bp.mean(), x.real.mean(), x[~x.io_fills].spread_630.median(), len(x)))
    x = t[t.sym.isin(tight) & (t.day >= X.TEST)].dropna(subset=["real"])
    rows.append((f"{len(tight)} ETFs with tight post-close books\n(chosen on Feb, tested Mar–Apr)",
                 x.take_bp.mean(), x.real.mean(), x[~x.io_fills].spread_630.median(), len(x)))
    lo, hi = -16, 7
    fig, ax = plt.subplots(figsize=(9.6, 4.9))
    ax.axvline(0, color=REF, lw=1)
    ys = np.arange(len(rows))[::-1]
    for y, (lab, old, real, spr, n) in zip(ys, rows):
        rc = max(real, lo + 0.6)
        ax.plot([old, rc], [y, y], color=GRID, lw=3, zorder=1)
        ax.plot(old, y, "o", color=BLUE, ms=10, mec="white", mew=1.5, zorder=3)
        ax.plot(rc, y, "o" if real > lo else "<", color=ORANGE, ms=10, mec="white", mew=1.5, zorder=3)
        txt = f"{real:+.1f}".replace("-", "\u2212")
        close = abs(old - rc) < 1.2                       # labels would collide: put the realistic one below
        ax.annotate(txt, (rc, y), xytext=(0, -17 if close else 10), textcoords="offset points", ha="center",
                    color=INK, fontsize=9.5)
        ax.annotate(f"{old:+.1f}", (old, y), xytext=(0, 10), textcoords="offset points", ha="center", color=INK,
                    fontsize=9.5)
        ax.text(hi + 0.4, y, f"{spr:,.0f}bp", va="center", color=INK2, fontsize=9.5)
    ax.text(hi + 0.4, len(rows) - 0.45, "post-close\nspread", va="bottom", color=INK2, fontsize=9)
    ax.set_yticks(ys)
    ax.set_yticklabels([r[0] for r in rows])
    ax.set_xlim(lo, hi)
    ax.set_ylim(-0.6, len(rows) - 0.4)
    ax.grid(axis="y", visible=False)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:+.0f}".replace("-", "\u2212")
                                                                if v else "0"))
    ax.set_xlabel("net bp per trade (off-chart values shown as ◀)")
    ax.plot([], [], "o", color=BLUE, ms=9, label="assuming every exit fills at the close")
    ax.plot([], [], "o", color=ORANGE, ms=9, label="realistic exit: stuck trades sold after 4PM")
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, fontsize=9.5, handletextpad=0.3)
    ax.set_title("Getting out after 4PM costs more than the edge, except in a few ETFs", pad=58)
    subtitle(ax, "filtered 15:59:50 entries; stuck trades (no IO fill) cross the post-close spread at 16:00:30")
    ax.texts[-1].set_position((0, 1.115))
    save(fig, "11_cross_real_exit")


FIGS = {"race": fig_race, "hurdle": fig_hurdle, "days": fig_days, "microscope": fig_microscope,
        "adverse": fig_adverse, "bug": fig_bug, "close": fig_close, "cross_timing": fig_cross_timing,
        "cross_days": fig_cross_days, "cross_exit": fig_cross_exit,
        "cross_real": fig_cross_real}

if __name__ == "__main__":
    np.seterr(all="ignore")
    for name in sys.argv[1:] or FIGS:
        print(f"-- {name}")
        FIGS[name]()
