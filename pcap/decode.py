"""Decode the raw pcaps into per-day record files for the pcap backtester.

    python pcap/decode.py                 # every day, skipping days already decoded
    python pcap/decode.py 20250204 ...    # only these days
    python pcap/decode.py --force ...     # redo even if decoded

Python streams each zip member through zstd into pcap/decode/decode.exe (C++), which
writes fixed-size records (see decode.cpp):

    data/cache/pcap/secdefs/<sunday>.csv     CME instrument definitions (sent on Sundays)
    data/cache/pcap/<day>/cme.bin            book + trade entries for the wanted CME futures
    data/cache/pcap/<day>/itch.bin           TLT order-level messages
    data/cache/pcap/<day>/meta.json          contracts, decoder stats

CME security IDs only appear in the Sunday files, so each weekday uses the definitions
from the most recent Sunday on or before it.
"""
import argparse
import concurrent.futures as cf
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import zstandard

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
RAW = os.path.join(PROJECT, "data", "raw")
OUT = os.path.join(PROJECT, "data", "cache", "pcap")
ZIPS = {"cme": os.path.join(RAW, "pcaps_cme_full.zip"), "nasdaq": os.path.join(RAW, "pcaps_nasdaq_full.zip")}
SRC = os.path.join(HERE, "decode", "decode.cpp")
EXE = os.path.join(HERE, "decode", "decode.exe" if os.name == "nt" else "decode")

CME_ASSETS = ["ZB"]        # futures roots to keep (all listed outright contracts)
SYMBOL = "TLT"
ET = ZoneInfo("America/New_York")


def find_gxx():
    gxx = shutil.which("g++")
    if gxx:
        return gxx
    hits = glob.glob(r"C:\winlibs*\mingw64\bin\g++.exe") + glob.glob(r"C:\msys64\*\bin\g++.exe")
    if not hits:
        raise RuntimeError("g++ not found")
    return hits[0]


def build(src, exe, extra=()):
    if os.path.exists(exe) and os.path.getmtime(exe) >= os.path.getmtime(src):
        return exe
    gxx = find_gxx()
    env = dict(os.environ, PATH=os.path.dirname(gxx) + os.pathsep + os.environ.get("PATH", ""))
    subprocess.run([gxx, "-O2", "-std=c++17", "-Wall", "-static", *extra, "-o", exe, src], check=True, env=env)
    return exe


def members(zip_path):
    with zipfile.ZipFile(zip_path) as z:
        return {os.path.basename(n)[:8]: n for n in z.namelist() if n.endswith(".pcap.zst")}


def run_decoder(zip_path, member, args):
    """Stream one zip member through zstd into the decoder; returns its stats dict."""
    proc = subprocess.Popen([EXE, *args], stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with zipfile.ZipFile(zip_path) as z, z.open(member) as fh:
            reader = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
            while chunk := reader.read(1 << 22):
                proc.stdin.write(chunk)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    err = proc.stderr.read().decode()
    proc.wait()
    stats = dict(line.split("=", 1) for line in err.splitlines() if "=" in line)
    if proc.returncode != 0:
        raise RuntimeError(f"decoder failed on {member}: {err.strip()}")
    return stats


def et_midnight_ns(day):
    d = datetime.strptime(day, "%Y%m%d")
    return int(datetime(d.year, d.month, d.day, tzinfo=ET).timestamp()) * 1_000_000_000


def decode_secdefs(sunday):
    path = os.path.join(OUT, "secdefs", f"{sunday}.csv")
    if not os.path.exists(path):
        tmp = os.path.join(OUT, "secdefs", f"{sunday}_tmp")
        run_decoder(ZIPS["cme"], members(ZIPS["cme"])[sunday], ["cme", tmp, ""])
        os.replace(tmp + ".secdefs.csv", path)
        os.remove(tmp + ".cme.bin")
    return pd.read_csv(path)


def sunday_for(day, sundays):
    before = [s for s in sundays if s <= day]
    if not before:
        raise RuntimeError(f"no Sunday definitions on or before {day}")
    return before[-1]


def decode_day(day, defs, force=False):
    out_dir = os.path.join(OUT, day)
    meta_path = os.path.join(out_dir, "meta.json")
    if os.path.exists(meta_path) and not force:
        return day, "cached", 0.0
    os.makedirs(out_dir, exist_ok=True)
    t0 = time.time()
    # ITCH first: it is cheap, and it tells us if Nasdaq was closed (e.g. Good Friday, when
    # CME still trades but the Nasdaq file holds only heartbeats and no stock directory)
    prev = (datetime.strptime(day, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    try:
        itch_stats = run_decoder(ZIPS["nasdaq"], members(ZIPS["nasdaq"])[day],
                                 ["itch", os.path.join(out_dir, "x"), SYMBOL, str(et_midnight_ns(prev)),
                                  str(et_midnight_ns(day))])
    except RuntimeError as e:
        if "symbol not found in stock directory" not in str(e):
            raise
        shutil.rmtree(out_dir)
        return day, f"skipped: no {SYMBOL} in Nasdaq's stock directory (market closed)", time.time() - t0
    os.replace(os.path.join(out_dir, "x.itch.bin"), os.path.join(out_dir, "itch.bin"))
    wanted = defs[defs.asset.isin(CME_ASSETS)]
    ids = ",".join(str(i) for i in wanted.security_id)
    cme_stats = run_decoder(ZIPS["cme"], members(ZIPS["cme"])[day], ["cme", os.path.join(out_dir, "x"), ids])
    os.replace(os.path.join(out_dir, "x.cme.bin"), os.path.join(out_dir, "cme.bin"))
    os.remove(os.path.join(out_dir, "x.secdefs.csv"))
    meta = {"day": day, "contracts": wanted[["security_id", "symbol", "asset", "min_price_increment"]]
            .to_dict("records"), "cme": cme_stats, "itch": itch_stats}
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=1)
    return day, "decoded", time.time() - t0


def trading_days():
    """Weekdays present in both pcap zips (holidays drop out: no Nasdaq file)."""
    cme, nas = members(ZIPS["cme"]), members(ZIPS["nasdaq"])
    days = sorted(d for d in set(cme) & set(nas) if datetime.strptime(d, "%Y%m%d").weekday() < 5)
    sundays = sorted(d for d in cme if datetime.strptime(d, "%Y%m%d").weekday() == 6)
    return days, sundays


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="*")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    build(SRC, EXE)
    os.makedirs(os.path.join(OUT, "secdefs"), exist_ok=True)
    days, sundays = trading_days()
    missing = sorted(set(members(ZIPS["nasdaq"])) - set(members(ZIPS["cme"])))
    print(f"{len(days)} trading days with both feeds; Sundays with definitions: {sundays}")
    print(f"Nasdaq days with no CME pcap: {[d for d in missing if datetime.strptime(d, '%Y%m%d').weekday() < 5]}")
    if a.days:
        days = [d for d in days if d in a.days]
    defs = {s: decode_secdefs(s) for s in sorted({sunday_for(d, sundays) for d in days})}
    for s, d in defs.items():
        print(f"  {s}: {len(d)} future definitions; {', '.join(d[d.asset.isin(CME_ASSETS)].symbol)}")
    with cf.ThreadPoolExecutor(a.workers) as pool:
        futs = [pool.submit(decode_day, d, defs[sunday_for(d, sundays)], a.force) for d in days]
        for f in cf.as_completed(futs):
            day, status, secs = f.result()
            print(f"  {day}: {status} ({secs:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
