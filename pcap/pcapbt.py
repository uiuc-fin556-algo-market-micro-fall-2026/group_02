"""Python side of the pcap backtester: day setup, running the C++ engine, loading results.

Results come back as tob/backtester DayResult objects (traded_quotes = TLT top of book
rebuilt from ITCH), so tob/backtester/metrics.py works unchanged.
"""
import json
import os
import subprocess
import sys
import tempfile

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJECT, "tob"))
sys.path.insert(0, HERE)

from backtester.data import NS, Quotes, at          # noqa: E402
from backtester.engine import DayResult, Fill       # noqa: E402
import decode as D                                  # noqa: E402

DATA = D.OUT
SRC = os.path.join(HERE, "engine", "backtest.cpp")
EXE = os.path.join(HERE, "engine", "backtest.exe" if os.name == "nt" else "backtest")

SESSION = dict(session=("09:30", "16:00"), trade_start="09:31", stop_entry="15:55", flatten_at="15:58",
               warmup_s=60)
CME_DTYPE = np.dtype([("cap_ts", "<i8"), ("sending_ts", "<i8"), ("transact_ts", "<i8"), ("price", "<i8"),
                      ("size", "<i4"), ("security_id", "<i4"), ("rpt_seq", "<u4"), ("msg_seq", "<u4"),
                      ("num_orders", "<i4"), ("kind", "u1"), ("action", "u1"), ("level", "u1"),
                      ("entry_type", "u1"), ("aggressor", "u1"), ("end_of_event", "u1"), ("pad", "u1", 6)])


def build():
    return D.build(SRC, EXE)


MAX_SESSION_GAP_S = 300   # a quiet spell longer than this in the regular session means a broken capture
_ITCH_TS = np.dtype([("ts", "<i8"), ("rest", "V40")])


def coverage(day):
    """Whether both captures cover the regular session (cached in coverage.json).

    Some pcaps are cut short (the CME file for 2025-04-04 ends at 06:10 ET)."""
    path = os.path.join(DATA, day, "coverage.json")
    if os.path.exists(path):
        return json.load(open(path))
    lo, hi = at(day, SESSION["session"][0]), at(day, SESSION["session"][1])

    def worst_gap(t):
        s = t[(t >= lo) & (t < hi)]
        return float(np.diff(np.concatenate([[lo], s, [hi]])).max() / 1e9)
    c = np.memmap(os.path.join(DATA, day, "cme.bin"), dtype=CME_DTYPE, mode="r")["cap_ts"]
    i = np.memmap(os.path.join(DATA, day, "itch.bin"), dtype=_ITCH_TS, mode="r")["ts"]
    cov = {"cme_worst_gap_s": worst_gap(c), "itch_worst_gap_s": worst_gap(i)}
    cov["ok"] = max(cov["cme_worst_gap_s"], cov["itch_worst_gap_s"]) <= MAX_SESSION_GAP_S
    with open(path, "w") as f:
        json.dump(cov, f)
    return cov


def days(include_broken=False):
    """Decoded days whose CME and Nasdaq captures both cover the regular session."""
    ds = sorted(d for d in os.listdir(DATA) if d.isdigit() and os.path.exists(os.path.join(DATA, d, "meta.json")))
    return ds if include_broken else [d for d in ds if coverage(d)["ok"]]


def broken_days():
    return [d for d in days(include_broken=True) if not coverage(d)["ok"]]


def front_month(day):
    """The contract with the most book updates in the regular session."""
    rec = np.memmap(os.path.join(DATA, day, "cme.bin"), dtype=CME_DTYPE, mode="r")
    lo, hi = at(day, SESSION["session"][0]), at(day, SESSION["session"][1])
    t = rec["cap_ts"]
    sel = rec[(t >= lo) & (t < hi) & (rec["kind"] == 1)]
    ids, counts = np.unique(sel["security_id"], return_counts=True)
    meta = json.load(open(os.path.join(DATA, day, "meta.json")))
    symbols = {c["security_id"]: c["symbol"] for c in meta["contracts"]}
    sid = int(ids[np.argmax(counts)])
    return sid, symbols.get(sid, str(sid))


def prepare(day):
    """engine_meta.txt and top-of-book dumps for one day (cached)."""
    d = os.path.join(DATA, day)
    meta_path = os.path.join(d, "engine_meta.txt")
    if not os.path.exists(meta_path):
        sid, sym = front_month(day)
        s = SESSION
        vals = [sid, at(day, s["session"][0]), at(day, s["session"][1]), at(day, s["trade_start"]),
                at(day, s["stop_entry"]), at(day, s["flatten_at"]), s["warmup_s"] * NS]
        with open(meta_path, "w") as f:
            f.write(" ".join(str(v) for v in vals) + "\n")
        with open(os.path.join(d, "front.txt"), "w") as f:
            f.write(sym)
    if not os.path.exists(os.path.join(d, "tob_tlt.bin")):
        sid = int(open(meta_path).read().split()[0])
        subprocess.run([build(), "tob", d, str(sid)], check=True, stderr=subprocess.DEVNULL)


ETFS = ["TMF", "TBT", "IEF", "VGLT", "TLH", "ZROZ", "SPTL", "EDV"]   # decode_etfs.py


def front_symbol(day):
    prepare(day)
    return open(os.path.join(DATA, day, "front.txt")).read().strip()


def load_tob(day, which="tlt", clock="exchange"):
    """Top of book rebuilt from the pcaps as a Quotes object.
    which: tlt | zb (outright + implied) | zb_out (outright only) | ub, zn, tn (front month,
    outright + implied, 09:00-16:00 ET only; from decode_leaders.py); clock: exchange | capture."""
    if which.upper() in ETFS:                                  # bond ETFs, from decode_etfs.py
        path = os.path.join(DATA, day, "etf", f"tob_{which.lower()}.bin")
        with open(path, "rb") as f:
            n = int(np.fromfile(f, "<i8", 1)[0])
            te, tc = np.fromfile(f, "<i8", n), np.fromfile(f, "<i8", n)
            bid, ask = np.fromfile(f, "<f8", n), np.fromfile(f, "<f8", n)
            bsz, asz = np.fromfile(f, "<i8", n), np.fromfile(f, "<i8", n)
        return Quotes(which.upper(), te if clock == "exchange" else tc, bid, ask, bsz, asz, which.upper())
    prepare(day)
    if which in ("ub", "zn", "tn"):
        meta = json.load(open(os.path.join(DATA, day, "leaders.json")))
        contract = meta["leaders"][which.upper()]["symbol"]
    else:
        contract = front_symbol(day) if which != "tlt" else "TLT"
    with open(os.path.join(DATA, day, f"tob_{which}.bin"), "rb") as f:
        n = int(np.fromfile(f, "<i8", 1)[0])
        te, tc = np.fromfile(f, "<i8", n), np.fromfile(f, "<i8", n)
        bid, ask = np.fromfile(f, "<f8", n), np.fromfile(f, "<f8", n)
        bsz, asz = np.fromfile(f, "<i8", n), np.fromfile(f, "<i8", n)
    t = te if clock == "exchange" else tc
    return Quotes(which.upper(), t, bid, ask, bsz, asz, contract)


def run_many(day_list, configs, keep_quotes=True):
    """configs: dicts of engine Config columns (see read_configs in backtest.cpp).
    Returns {id: [DayResult]}."""
    build()
    for d in day_list:
        prepare(d)
    rows = [{**c, "id": str(c.get("id", i))} for i, c in enumerate(configs)]
    df = pd.DataFrame(rows)
    df = df[["id"] + [c for c in df.columns if c != "id"]]
    for col in df.columns:
        if df[col].dtype == bool:
            df[col] = df[col].astype(int)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "configs.csv")
        df.to_csv(path, index=False, float_format="%.17g")
        subprocess.run([EXE, "run", DATA, path, tmp, *day_list], check=True)
        daily = pd.read_csv(os.path.join(tmp, "daily.csv"), dtype={"id": str, "day": str})
        fills = pd.read_csv(os.path.join(tmp, "fills.csv"), dtype={"id": str, "day": str})
        orders = pd.read_csv(os.path.join(tmp, "orders.csv"), dtype={"id": str, "day": str},
                             keep_default_na=False, na_values=[])
    quotes = {d: load_tob(d) for d in day_list} if keep_quotes else {}
    by_key = {k: g for k, g in fills.groupby(["id", "day"], sort=False)}
    orders_by_key = {k: g.reset_index(drop=True) for k, g in orders.groupby(["id", "day"], sort=False)}
    out = {}
    for r in daily.itertuples(index=False):
        g = by_key.get((r.id, r.day))
        fl = []
        if g is not None:
            for f in g.itertuples(index=False):
                x = Fill(int(f.t), int(f.side), int(f.qty), float(f.price), float(f.fee), int(f.sent_t), f.tag,
                         float(f.signal))
                x.maker, x.ahead_at_entry, x.order_id = bool(f.maker), int(f.ahead_at_entry), int(f.order_id)
                fl.append(x)
        res = DayResult(r.day, fl, int(r.orders), sum(1 for f in fl if f.tag in ("buy", "sell")),
                        float(r.pnl_gross), float(r.fees), float(r.pnl_net), int(r.end_position),
                        quotes.get(r.day))
        res.maker_shares, res.itch_missing = int(r.maker_shares), int(r.itch_missing)
        res.orders = orders_by_key.get((r.id, r.day))
        out.setdefault(r.id, []).append(res)
    return out
