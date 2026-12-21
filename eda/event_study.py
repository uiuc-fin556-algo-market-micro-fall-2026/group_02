#!/usr/bin/env python3
"""
Event study on the Nasdaq TLT top-of-book files (YYYYMMDD.csv.zst).

For each event (default: FOMC decision 2025-03-19 14:00 ET and CPI 2025-03-12 08:30 ET) it looks at the minutes
around the release and compares them with the same clock window on ordinary days ("baseline days").

Measures (all from the six columns transact_time_ns,symbol,bid_px,bid_sz,ask_px,ask_sz):
  mid     = (best bid + best ask) / 2                      -> plotted as the change since just before the release, in cents
  spread  = best ask - best bid                            -> cents; widens when the market is nervous
  depth   = bid_sz + ask_sz                                -> shares sitting at the best prices
  updates = number of rows (changes of the best bid/ask) per minute

Usage
  python3 event_study.py FOLDER_WITH_CSV_ZST_FILES
  python3 event_study.py FOLDER --event 20250410 08:30 --before 30 --after 30
Needs:  python3 -m pip install pandas numpy matplotlib zstandard
Outputs (in --outdir, default event_study_out): one PNG per event and summary.csv
summary.csv also has "relative_ratio": how much each measure changed from the event day's own pre-release window,
compared with how much it changes between the same two windows on ordinary days.
"""
import argparse, glob, os, sys, warnings
import numpy as np
import pandas as pd

try:
    import zstandard
except ImportError:
    sys.exit("Missing package. Run:  python3 -m pip install zstandard pandas numpy matplotlib")
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

warnings.filterwarnings("ignore", category=RuntimeWarning)      # "mean of empty slice" when a minute has no valid quote
TZ = "America/New_York"
DEFAULT_EVENTS = [("20250319", "14:00"), ("20250312", "08:30")]
# Days that are NOT ordinary (other scheduled releases and the early-April bond turmoil). They are left out of the
# baseline. Edit this list if you disagree with it.
NOT_ORDINARY = {
    "20250207", "20250307", "20250404",              # jobs reports (8:30 ET)
    "20250212", "20250312", "20250410",              # CPI (8:30 ET)
    "20250219", "20250409",                          # FOMC minutes (14:00 ET)
    "20250319",                                      # FOMC decision
    "20250402", "20250403", "20250404", "20250407", "20250408", "20250409", "20250410", "20250411",  # tariff turmoil
}


def load_day(folder, date):
    path = os.path.join(folder, f"{date}.csv.zst")
    with open(path, "rb") as f:
        df = pd.read_csv(zstandard.ZstdDecompressor().stream_reader(f),
                         dtype={"transact_time_ns": "int64", "bid_px": "float64", "bid_sz": "float64",
                                "ask_px": "float64", "ask_sz": "float64"},
                         usecols=["transact_time_ns", "bid_px", "bid_sz", "ask_px", "ask_sz"])
    return df


def window_metrics(df, date, hhmm, before, after):
    """Second-by-second state in [event - before, event + after) minutes, then per-minute summaries."""
    ev = pd.Timestamp(f"{date[:4]}-{date[4:6]}-{date[6:]} {hhmm}", tz=TZ).value      # event time, ns since 1970 UTC
    n_sec = (before + after) * 60
    start = ev - before * 60 * 10**9
    grid = start + np.arange(n_sec, dtype=np.int64) * 10**9
    t = df["transact_time_ns"].to_numpy()
    idx = np.searchsorted(t, grid, side="right") - 1          # last update at or before each second
    ok = idx >= 0
    idx = np.where(ok, idx, 0)
    bid, ask = df["bid_px"].to_numpy()[idx], df["ask_px"].to_numpy()[idx]
    bsz, asz = df["bid_sz"].to_numpy()[idx], df["ask_sz"].to_numpy()[idx]
    good = ok & ~np.isnan(bid) & ~np.isnan(ask) & (ask > bid)                      # two-sided, not crossed/locked
    mid = np.where(good, (bid + ask) / 2, np.nan)
    spread = np.where(good, (ask - bid) * 100, np.nan)                             # cents
    depth = np.where(good, bsz + asz, np.nan)
    lo, hi = np.searchsorted(t, start), np.searchsorted(t, start + n_sec * 10**9)
    ups = np.bincount(((t[lo:hi] - start) // 10**9).astype(np.int64), minlength=n_sec)[:n_sec]
    ref_slice = mid[: before * 60]
    ref = ref_slice[~np.isnan(ref_slice)][-1] if (~np.isnan(ref_slice)).any() else np.nan   # last good mid before the event
    return {
        "mid_chg": (mid - ref) * 100,                                              # cents, per second
        "spread": np.nanmean(spread.reshape(-1, 60), axis=1) if good.any() else np.full(before + after, np.nan),
        "depth": np.nanmean(depth.reshape(-1, 60), axis=1) if good.any() else np.full(before + after, np.nan),
        "updates": ups.reshape(-1, 60).sum(axis=1),
    }


def stats(m, before, after):
    """Per-day numbers used in the summary: pre = [-30,-5) min, hit = [0,+5) min, post = [+5,+30) min."""
    out = {}
    pre, hit, post = slice(0, before - 5), slice(before, before + 5), slice(before + 5, before + after)
    for k in ("spread", "depth", "updates"):
        for nm, sl in (("pre", pre), ("hit", hit), ("post", post)):
            with np.errstate(all="ignore"):
                out[f"{k}_{nm}"] = np.nanmean(m[k][sl])
    seg = m["mid_chg"][before * 60: (before + 5) * 60]
    out["max_move_cents_0_5m"] = np.nanmax(np.abs(seg)) if (~np.isnan(seg)).any() else np.nan
    return out


def main():
    ap = argparse.ArgumentParser(description="Event study on Nasdaq TLT top-of-book files")
    ap.add_argument("folder", help="folder with the YYYYMMDD.csv.zst files downloaded from Box")
    ap.add_argument("--event", nargs=2, action="append", metavar=("YYYYMMDD", "HH:MM"),
                    help="event date and time in New York time; repeat for several (default: FOMC 20250319 14:00 and CPI 20250312 08:30)")
    ap.add_argument("--before", type=int, default=30, help="minutes before the event to show (default 30)")
    ap.add_argument("--after", type=int, default=30, help="minutes after the event to show (default 30)")
    ap.add_argument("--min-rows", type=int, default=100_000,
                    help="files with fewer rows are not used as baseline days (weekend/holiday files; default 100000)")
    ap.add_argument("--outdir", default="event_study_out")
    args = ap.parse_args()
    events = [tuple(e) for e in args.event] if args.event else DEFAULT_EVENTS
    B, A = args.before, args.after
    if B < 6 or A < 6:
        sys.exit("--before and --after must be at least 6 minutes")
    os.makedirs(args.outdir, exist_ok=True)

    dates = sorted(os.path.basename(p)[:8] for p in glob.glob(os.path.join(args.folder, "*.csv.zst")))
    if not dates:
        sys.exit(f"No *.csv.zst files found in {args.folder}")
    event_dates = {d for d, _ in events}
    print(f"{len(dates)} files found. Events: " + ", ".join(f"{d} {h} ET" for d, h in events))

    res = {ev: {"event": None, "base": {}} for ev in events}
    skipped = []
    for d in dates:
        need_event = [ev for ev in events if ev[0] == d]
        is_baseline = d not in NOT_ORDINARY and d not in event_dates
        if not need_event and not is_baseline:
            continue
        df = load_day(args.folder, d)
        if len(df) < args.min_rows and not need_event:
            skipped.append(f"{d} ({len(df):,} rows)")
            continue
        for ev in events:
            if ev in need_event:
                res[ev]["event"] = window_metrics(df, d, ev[1], B, A)
            elif is_baseline:
                res[ev]["base"][d] = window_metrics(df, d, ev[1], B, A)
    if skipped:
        print(f"Left out of the baseline (too few rows, probably weekend/holiday): {', '.join(skipped)}")

    rows = []
    x_min = np.arange(-B, A)
    for ev in events:
        date, hhmm = ev
        r = res[ev]
        if r["event"] is None:
            print(f"WARNING: no file for event day {date}; skipped")
            continue
        base = list(r["base"].values())
        if not base:
            print(f"WARNING: no baseline days for {date} {hhmm}; charts will show the event day only")
        label = f"{date[:4]}-{date[4:6]}-{date[6:]} {hhmm} ET"

        fig, axes = plt.subplots(4, 1, figsize=(10, 12), sharex=False)
        xs = np.arange(-B * 60, A * 60) / 60.0
        ax = axes[0]
        for b in base:
            ax.plot(xs, b["mid_chg"], color="0.8", lw=0.6)
        ax.plot(xs, r["event"]["mid_chg"], color="C3", lw=1.3, label="event day")
        ax.set_ylabel("mid-price change (cents)")
        ax.set_title(f"TLT around {label}  (grey = {len(base)} ordinary days, same clock time)")
        for k, ax, yl in (("spread", axes[1], "spread (cents)"), ("depth", axes[2], "depth: bid+ask size (shares)"),
                          ("updates", axes[3], "best-price changes per minute")):
            if base:
                M = np.vstack([b[k] for b in base])
                with np.errstate(all="ignore"):
                    med, q1, q3 = np.nanmedian(M, axis=0), np.nanpercentile(M, 25, axis=0), np.nanpercentile(M, 75, axis=0)
                ax.fill_between(x_min + 0.5, q1, q3, color="0.85", label="ordinary days, middle half")
                ax.plot(x_min + 0.5, med, color="0.4", lw=1, label="ordinary days, median")
            ax.plot(x_min + 0.5, r["event"][k], color="C3", lw=1.6, marker="o", ms=3, label="event day")
            ax.set_ylabel(yl)
        axes[1].legend(loc="upper left", fontsize=8)
        for ax in axes:
            ax.axvline(0, color="k", ls="--", lw=1)
            ax.set_xlim(-B, A)
        axes[3].set_xlabel("minutes from the release (0 = release time)")
        fig.tight_layout()
        png = os.path.join(args.outdir, f"event_{date}_{hhmm.replace(':', '')}.png")
        fig.savefig(png, dpi=130)
        plt.close(fig)
        print(f"saved {png}")

        s_ev = stats(r["event"], B, A)
        s_bs = pd.DataFrame([stats(b, B, A) for b in base]) if base else None
        for k in ("spread", "depth", "updates"):
            for nm in ("pre", "hit", "post"):
                key = f"{k}_{nm}"
                bm = float(np.nanmedian(s_bs[key])) if s_bs is not None else np.nan
                # change from each day's OWN pre-release window (removes the fact that some days start higher or lower)
                if nm == "pre":
                    ev_rel = bs_rel = rel = np.nan
                else:
                    pre_key = f"{k}_pre"
                    ev_rel = s_ev[key] / s_ev[pre_key] if s_ev[pre_key] else np.nan
                    with np.errstate(all="ignore"):
                        bs_rel = float(np.nanmedian(s_bs[key] / s_bs[pre_key])) if s_bs is not None else np.nan
                    rel = ev_rel / bs_rel if bs_rel else np.nan
                rows.append({"event": label, "measure": k, "window": {"pre": f"-{B} to -5 min", "hit": "0 to +5 min", "post": f"+5 to +{A} min"}[nm],
                             "event_day": s_ev[key], "ordinary_median": bm, "ratio": s_ev[key] / bm if bm else np.nan,
                             "event_vs_own_pre": ev_rel, "ordinary_vs_own_pre": bs_rel, "relative_ratio": rel})
        bm = float(np.nanmedian(s_bs["max_move_cents_0_5m"])) if s_bs is not None else np.nan
        rows.append({"event": label, "measure": "largest mid move (cents)", "window": "0 to +5 min",
                     "event_day": s_ev["max_move_cents_0_5m"], "ordinary_median": bm,
                     "ratio": s_ev["max_move_cents_0_5m"] / bm if bm else np.nan})

    if rows:
        out = pd.DataFrame(rows)
        out.to_csv(os.path.join(args.outdir, "summary.csv"), index=False)
        pd.set_option("display.width", 200, "display.max_columns", 20)
        print("\nSUMMARY")
        print("  ratio               = event day / median of ordinary days (above 1: higher than usual)")
        print("  event_vs_own_pre    = event-day level in this window / event-day level in its own pre-release window")
        print("  ordinary_vs_own_pre = the same thing on ordinary days (median over days)")
        print("  relative_ratio      = event_vs_own_pre / ordinary_vs_own_pre  (the fairest comparison: above 1 means the event")
        print("                        changed it by more than an ordinary day does; below 1, by less)")
        print(out.round(3).to_string(index=False))


if __name__ == "__main__":
    main()
