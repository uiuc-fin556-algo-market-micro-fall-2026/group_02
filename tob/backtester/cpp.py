"""Driver for the C++ engine (cpp/backtest.cpp).

Python still loads the data and computes metrics; the C++ executable runs the event
loop. Each day is exported once to flat binary files, then any number of parameter
sets run in one process (data read once). Results come back as engine.DayResult
objects, so metrics.py works unchanged.
"""
import glob
import os
import shutil
import subprocess
import tempfile

import numpy as np
import pandas as pd

from .data import NS, PROJECT, ROOT, at
from .engine import Config, DayResult, Fill

CPP_DIR = os.path.join(ROOT, "cpp")
SRC = os.path.join(CPP_DIR, "backtest.cpp")
EXE = os.path.join(CPP_DIR, "backtest.exe" if os.name == "nt" else "backtest")
BIN_DIR = os.path.join(PROJECT, "data", "cache", "tob_bin")

COLUMNS = ["id", "beta", "edge", "clip", "max_pos", "halflife_s", "tlt_latency_ns", "zb_latency_ns",
           "order_latency_ns", "leader_only", "all_updates"]   # LinearLeadLagTaker; any Config column works


def _find_gxx():
    gxx = shutil.which("g++")
    if gxx:
        return gxx
    hits = glob.glob(r"C:\winlibs*\mingw64\bin\g++.exe") + glob.glob(r"C:\msys64\*\bin\g++.exe")
    if not hits:
        raise RuntimeError("g++ not found")
    return hits[0]


def build(force=False):
    """Compile the engine if the executable is missing or older than the source."""
    if not force and os.path.exists(EXE) and os.path.getmtime(EXE) >= os.path.getmtime(SRC):
        return EXE
    gxx = _find_gxx()
    env = dict(os.environ, PATH=os.path.dirname(gxx) + os.pathsep + os.environ.get("PATH", ""))
    subprocess.run([gxx, "-O2", "-std=c++17", "-Wall", "-static", "-o", EXE, SRC], check=True, env=env)
    return EXE


def export(data, cfg=None):
    """Write each day's TLT/ZB quotes and session times for the C++ engine (skips existing days)."""
    cfg = cfg or Config()
    os.makedirs(BIN_DIR, exist_ok=True)
    for day, d in data.items():
        meta = os.path.join(BIN_DIR, f"{day}.meta")
        if os.path.exists(meta):
            continue
        for name in ("TLT", "ZB"):
            q = d[name]
            with open(os.path.join(BIN_DIR, f"{day}_{name}.bin"), "wb") as f:
                np.array([len(q.t)], np.int64).tofile(f)
                for a, dt in ((q.t, np.int64), (q.bid, np.float64), (q.ask, np.float64),
                              (q.bsz, np.int64), (q.asz, np.int64)):
                    np.ascontiguousarray(a, dt).tofile(f)
        times = [at(day, cfg.session[0]), at(day, cfg.session[1]), at(day, cfg.trade_start),
                 at(day, cfg.stop_entry), at(day, cfg.flatten_at), cfg.warmup_s * NS]
        with open(meta, "w") as f:   # written last, so a half-finished export is redone
            f.write(" ".join(str(x) for x in times))


def run_many(data, days, configs):
    """configs: list of dicts keyed by Config column names (see cpp/backtest.cpp read_configs;
    missing keys keep the C++ defaults, id defaults to the list index). Returns {id: [DayResult]}."""
    build()
    export({d: data[d] for d in days})
    rows = [{**c, "id": str(c.get("id", i))} for i, c in enumerate(configs)]
    df = pd.DataFrame(rows)
    df = df[["id"] + [c for c in df.columns if c != "id"]]
    for col in df.columns:
        if df[col].dtype == bool:
            df[col] = df[col].astype(int)
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = os.path.join(tmp, "configs.csv")
        df.to_csv(cfg_path, index=False, float_format="%.17g")
        subprocess.run([EXE, BIN_DIR, cfg_path, tmp, *days], check=True)
        daily = pd.read_csv(os.path.join(tmp, "daily.csv"), dtype={"id": str, "day": str})
        fills = pd.read_csv(os.path.join(tmp, "fills.csv"), dtype={"id": str, "day": str})

    by_key = {k: g for k, g in fills.groupby(["id", "day"], sort=False)}
    out = {}
    for r in daily.itertuples(index=False):
        g = by_key.get((r.id, r.day))
        fl = [] if g is None else [Fill(int(t), int(s), int(q), float(p), float(fe), int(st), tag, float(sg))
                                   for t, s, q, p, fe, st, tag, sg in zip(g.t, g.side, g.qty, g.price, g.fee,
                                                                          g.sent_t, g.tag, g.signal)]
        out.setdefault(r.id, []).append(DayResult(r.day, fl, int(r.orders), int(r.fills), float(r.pnl_gross),
                                                  float(r.fees), float(r.pnl_net), int(r.end_position),
                                                  data[r.day]["TLT"]))
    return out
