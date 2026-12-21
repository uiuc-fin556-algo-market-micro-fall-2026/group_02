"""Carry the closing-cross books past 4PM: replay closing_cross_sample (15:50:00-16:00:30) and then
postclose.zip (16:00:00-16:15:00, from filter_postclose.py) through one book per symbol.

    python pcap/research/cross_post_scan.py [day ...]    (writes data/cache/cross_post/<day>.parquet, _trades.parquet)

The two captures overlap from 16:00:00 to 16:00:30; post-close messages at or before the last sample
timestamp are skipped, after checking they match the sample's messages one for one (`overlap_ok`).

Book: as in cross_sample_scan.py (built from 15:50, unknown older orders ignored, sides of replaced
unknown orders inferred), except that stale crossed levels are cleared at snapshot time: while the best
bid >= best ask, the level updated longer ago is dropped. Checking at every add was 5x slower.
At 16:00 Nasdaq cancels day orders; orders resting from before 15:50 that stay for the post-close
session are invisible until they trade or change. validate() compares with the full-day TLT/IEF books.

Snapshots every second from 15:59:40 to 16:15:00 (state just before the second): bid, ask, sizes at the
best prices, last trade. Trades after the cross (E, C, P): time, price, shares.
"""
import concurrent.futures as cf
import io
import os
import struct
import sys
import zipfile

import numpy as np
import pandas as pd
import zstandard

HERE = os.path.dirname(os.path.abspath(__file__))
PCAP = os.path.dirname(HERE)
ROOT = os.path.dirname(PCAP)
ZIP_PRE = os.path.join(ROOT, "data", "raw", "closing_cross_sample.zip")
ZIP_POST = os.path.join(ROOT, "data", "raw", "postclose.zip")
OUT = os.path.join(ROOT, "data", "cache", "cross_post")
T0 = (15 * 3600 + 50 * 60) * 10**9
SNAP0, SNAP1 = 580, 1500            # seconds after 15:50:00: 15:59:40 .. 16:15:00


def picks():
    with zipfile.ZipFile(ZIP_PRE) as z:
        return pd.read_csv(io.BytesIO(z.read("closing_cross_sample/picks.csv")))


def days():
    with zipfile.ZipFile(ZIP_POST) as z:
        return sorted(n.split("/")[-1][:8] for n in z.namelist() if n.endswith(".pcap.zst"))


def messages(fh):
    """Yield raw ITCH messages (memoryview-free bytes) from a pcap.zst stream."""
    r = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
    gh = r.read(24)
    lenfmt = "<I" if gh[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">I"
    unp = struct.unpack_from
    while True:
        h = r.read(16)
        if len(h) < 16:
            return
        pkt = r.read(unp(lenfmt, h, 8)[0])
        off = 12
        et = unp(">H", pkt, off)[0]
        if et == 0x8100:
            off += 4
            et = unp(">H", pkt, off)[0]
        if et != 0x0800:
            continue
        off += 2
        off += (pkt[off] & 15) * 4 + 8
        cnt = unp(">H", pkt, off + 18)[0]
        off += 20
        if cnt == 0xFFFF:
            continue
        for _ in range(cnt):
            ml = unp(">H", pkt, off)[0]
            yield pkt[off + 2:off + 2 + ml]
            off += 2 + ml


def scan(day):
    path = os.path.join(OUT, f"{day}.parquet")
    if os.path.exists(path):
        return day
    syms = set(picks().symbol)
    with zipfile.ZipFile(ZIP_PRE) as z:
        tk = pd.read_csv(io.BytesIO(z.read(f"closing_cross_sample/{day}_tickers.csv")), keep_default_na=False)
    with zipfile.ZipFile(ZIP_POST) as z:
        tk2 = pd.read_csv(io.BytesIO(z.read(f"postclose/{day}_tickers.csv")), keep_default_na=False)
    tk = tk[tk.symbol.isin(syms)]
    loc2sym = dict(zip(tk.locate, tk.symbol))
    if dict(zip(tk2.locate, tk2.symbol)) != loc2sym:
        raise ValueError(f"{day}: locates differ between the two captures")
    want = bytearray(65536)
    for loc in loc2sym:
        want[loc] = 1
    orders = {}
    book = {loc: ({}, {}) for loc in loc2sym}       # px -> [shares, last update ts]
    last = {loc: np.nan for loc in loc2sym}
    noii_ref = {loc: 0.0 for loc in loc2sym}
    cross_ts = {}
    rows, trades = [], []
    nxt = [T0 + SNAP0 * 10**9]
    unp = struct.unpack_from

    def add(loc, side, px, sh, ts):
        lv = book[loc][0 if side > 0 else 1]
        e = lv.get(px)
        if e:
            e[0] += sh
            e[1] = ts
        else:
            lv[px] = [sh, ts]

    def rem(o, sh, ts):
        lv = book[o[0]][0 if o[1] > 0 else 1]
        e = lv.get(o[2])
        if e:
            e[0] -= sh
            e[1] = ts
            if e[0] <= 0:
                del lv[o[2]]
        o[3] -= sh

    def snap(t):
        for loc, s in loc2sym.items():
            b, a = book[loc]
            while b and a:
                bb, ba = max(b), min(a)
                if bb < ba:
                    break
                if b[bb][1] <= a[ba][1]:
                    del b[bb]
                else:
                    del a[ba]
            bb = max(b) if b else None
            ba = min(a) if a else None
            rows.append((s, t, bb / 1e4 if bb else np.nan, ba / 1e4 if ba else np.nan,
                         b[bb][0] if bb else 0, a[ba][0] if ba else 0, last[loc]))

    def handle(m, ts, loc):
        t = m[0]
        if t == 65 or t == 70:                                    # A, F
            ref, side, sh = unp(">QcI", m, 11)
            px = unp(">I", m, 32)[0]
            sd = 1 if side == b"B" else -1
            orders[ref] = [loc, sd, px, sh]
            add(loc, sd, px, sh, ts)
        elif t == 68:                                             # D
            o = orders.pop(unp(">Q", m, 11)[0], None)
            if o:
                rem(o, o[3], ts)
        elif t == 88:                                             # X
            ref, sh = unp(">QI", m, 11)
            o = orders.get(ref)
            if o:
                rem(o, min(sh, o[3]), ts)
        elif t == 69 or t == 67:                                  # E, C
            ref, sh = unp(">QI", m, 11)
            o = orders.get(ref)
            px = None
            if t == 67:
                if m[31] == 89:
                    px = unp(">I", m, 32)[0]
            elif o:
                px = o[2]
            if px is not None:
                last[loc] = px / 1e4
                if loc in cross_ts:
                    trades.append((loc2sym[loc], ts, px / 1e4, sh))
            if o:
                rem(o, min(sh, o[3]), ts)
                if o[3] <= 0:
                    orders.pop(ref, None)
        elif t == 85:                                             # U
            oref, nref, sh, px = unp(">QQII", m, 11)
            o = orders.pop(oref, None)
            if o:
                rem(o, o[3], ts)
                sd = o[1]
            else:
                b, a = book[loc]
                mid = noii_ref[loc] * 1e4 if noii_ref[loc] > 0 else ((max(b) + min(a)) / 2 if b and a else 0)
                if mid <= 0 or px == mid:
                    return
                sd = 1 if px < mid else -1
            orders[nref] = [loc, sd, px, sh]
            add(loc, sd, px, sh, ts)
        elif t == 80:                                             # P
            px, sh = unp(">I", m, 32)[0], unp(">I", m, 20)[0]
            last[loc] = px / 1e4
            if loc in cross_ts:
                trades.append((loc2sym[loc], ts, px / 1e4, sh))
        elif t == 73:                                             # I
            if m[48] == 67:
                noii_ref[loc] = unp(">I", m, 44)[0] / 1e4
        elif t == 81:                                             # Q
            if m[39] == 67:
                cross_ts[loc] = ts

    def feed(fh, after=-1, overlap=None):
        last_ts = -1
        for m in messages(fh):
            if len(m) < 11:
                continue
            loc = unp(">H", m, 1)[0]
            if not want[loc]:
                continue
            ts = int.from_bytes(m[5:11], "big")
            if ts <= after:
                if overlap is not None:
                    overlap.append(m)
                continue
            while ts >= nxt[0] and nxt[0] <= T0 + SNAP1 * 10**9:
                snap(nxt[0])
                nxt[0] += 10**9
            handle(m, ts, loc)
            last_ts = max(last_ts, ts)
        return last_ts

    pre_overlap = []
    with zipfile.ZipFile(ZIP_PRE) as z, z.open(f"closing_cross_sample/{day}.pcap.zst") as fh:
        # keep the sample's own 16:00:00+ messages to compare with the post-close capture
        cut = T0 + 600 * 10**9
        end_pre = -1
        for m in messages(fh):
            if len(m) < 11:
                continue
            loc = unp(">H", m, 1)[0]
            if not want[loc]:
                continue
            ts = int.from_bytes(m[5:11], "big")
            while ts >= nxt[0] and nxt[0] <= T0 + SNAP1 * 10**9:
                snap(nxt[0])
                nxt[0] += 10**9
            handle(m, ts, loc)
            if ts >= cut:
                pre_overlap.append(m)
            end_pre = max(end_pre, ts)
    post_overlap = []
    with zipfile.ZipFile(ZIP_POST) as z, z.open(f"postclose/{day}.pcap.zst") as fh:
        feed(fh, after=end_pre, overlap=post_overlap)
    while nxt[0] <= T0 + SNAP1 * 10**9:
        snap(nxt[0])
        nxt[0] += 10**9
    ok = sorted(m for m in pre_overlap) == sorted(m for m in post_overlap if int.from_bytes(m[5:11], "big") >= cut)

    d = pd.DataFrame(rows, columns=["sym", "t", "bid", "ask", "bsz", "asz", "last"])
    d["t"] = ((d.t - T0) // 10**9).astype("int16")
    d.insert(0, "day", day)
    d["overlap_ok"] = ok
    d["n_overlap"] = len(pre_overlap)
    tr = pd.DataFrame(trades, columns=["sym", "ts", "px", "sh"])
    tr["t"] = (tr.ts - T0) / 1e9
    tr.insert(0, "day", day)
    os.makedirs(OUT, exist_ok=True)
    tr.to_parquet(os.path.join(OUT, f"{day}_trades.parquet"), index=False)
    d.to_parquet(path + ".tmp", index=False)
    os.replace(path + ".tmp", path)
    return day


def validate(day, sym):
    """Share of snapshot seconds where the rebuilt bid/ask equals the full-day book (TLT or IEF)."""
    sys.path.insert(0, PCAP)
    import decode as D
    import pcapbt as P
    d = pd.read_parquet(os.path.join(OUT, f"{day}.parquet")).query("sym == @sym")
    q = P.load_tob(day, "tlt" if sym == "TLT" else sym)
    m = D.et_midnight_ns(day)
    i = np.array([q.index_at(m + T0 + int(s) * 10**9 - 1) for s in d.t])
    pre, post = d.t.to_numpy() < 600, d.t.to_numpy() >= 601
    ok = np.isclose(d.bid.to_numpy(), q.bid[i]) & np.isclose(d.ask.to_numpy(), q.ask[i])
    return ok[pre].mean(), ok[post].mean()


if __name__ == "__main__":
    ds = sys.argv[1:] or days()
    with cf.ProcessPoolExecutor(min(8, os.cpu_count() or 4)) as ex:
        for k, day in enumerate(ex.map(scan, ds), 1):
            print(f"{k}/{len(ds)} {day}", flush=True)
