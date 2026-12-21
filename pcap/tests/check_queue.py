"""Independent check of the C++ engine's passive (queue-position) fills.

    python pcap/tests/check_queue.py [day ...]

Runs QueueProbe in the C++ engine, then replays the day's ITCH messages in plain Python with
its own book and queue bookkeeping, and recomputes when each passive entry the engine filled
should have filled. Reports how many fill times agree exactly.

Only filled orders are checked (the engine does not log unfilled ones). The Python replay
ignores cancels, so it can only say whether a fill happened no later than the engine's.
"""
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import pcapbt as P                     # noqa: E402

ITCH = np.dtype([("ts", "<i8"), ("cap_ts", "<i8"), ("ref", "<u8"), ("new_ref", "<u8"), ("shares", "<u4"),
                 ("price", "<u4"), ("type", "u1"), ("side", "u1"), ("aux", "u1"), ("pad", "u1", 5)])
LAT = 20_000   # order latency used below (ns)
STRICT = True  # mirror the engine's default strict_queue rule


def replay(day, probes):
    """probes: list of (arrival_ns, side +1/-1, price_1e4). Returns {index: fill_ns}."""
    rec = np.fromfile(os.path.join(P.DATA, day, "itch.bin"), dtype=ITCH)
    orders = {}                 # ref -> [side, px, shares, seq]
    level = {}                  # (side, px) -> shares
    seq = 0
    pending = sorted(range(len(probes)), key=lambda k: probes[k][0])
    nxt = 0
    live = {}                   # k -> dict(side, px, ahead, entry_seq)
    filled = {}
    for r in rec:
        t, typ = int(r["ts"]), chr(r["type"])
        # arrivals strictly before this message's time see the book as it is now
        # (the engine applies exchange messages before an arrival at the same nanosecond)
        while nxt < len(pending) and probes[pending[nxt]][0] < t:
            k = pending[nxt]; nxt += 1
            _, side, px = probes[k]
            s = "B" if side > 0 else "S"
            live[k] = dict(side=s, px=px, ahead=level.get((s, px), 0), entry_seq=seq)
        changes = []
        if typ in "AF":
            seq += 1
            s = chr(r["side"]); px = int(r["price"]); sh = int(r["shares"])
            orders[int(r["ref"])] = [s, px, sh, seq]; level[(s, px)] = level.get((s, px), 0) + sh
        elif typ in "ECXD":
            o = orders.get(int(r["ref"]))
            if o is None:
                continue
            n = o[2] if typ == "D" else min(o[2], int(r["shares"]))
            if typ == "C" and int(r["price"]) != o[1]:
                # executed at a price other than its displayed one: only a trade through our price fills us
                changes.append(("PRICED", o[0], int(r["price"]), n, o[3]))
            else:
                changes.append(("EXEC" if typ in "EC" else "REMOVE", o[0], o[1], n, o[3]))
            level[(o[0], o[1])] -= n; o[2] -= n
            if o[2] == 0:
                del orders[int(r["ref"])]
        elif typ == "U":
            o = orders.pop(int(r["ref"]), None)
            if o is None:
                continue
            changes.append(("REMOVE", o[0], o[1], o[2], o[3]))
            level[(o[0], o[1])] -= o[2]
            seq += 1
            orders[int(r["new_ref"])] = [o[0], int(r["price"]), int(r["shares"]), seq]
            level[(o[0], int(r["price"]))] = level.get((o[0], int(r["price"])), 0) + int(r["shares"])
        elif typ == "P":
            changes.append(("HIDDEN", chr(r["side"]), int(r["price"]), int(r["shares"]), 0))
        for kind, s, px, n, oseq in changes:
            for k in list(live):
                q = live[k]
                if q["side"] != s:
                    continue
                worse = px < q["px"] if s == "B" else px > q["px"]
                hit = False
                if kind == "EXEC":
                    if worse or (px == q["px"] and oseq > q["entry_seq"]):
                        hit = True
                    elif px == q["px"]:
                        q["ahead"] = max(0, q["ahead"] - n)
                elif kind == "PRICED":
                    hit = worse
                elif kind == "HIDDEN":
                    hit = worse or px == q["px"]
                elif kind == "REMOVE" and px == q["px"] and oseq <= q["entry_seq"]:
                    q["ahead"] = max(0, q["ahead"] - n)
                if hit and STRICT and not worse and q["ahead"] > 0:
                    hit = False                    # still queued behind others (engine's strict_queue)
                if hit:
                    filled[k] = t
                    del live[k]
        if nxt >= len(pending) and not live:
            break
    return filled


if __name__ == "__main__":
    days = sys.argv[1:] or P.days()[:2]
    cfg = dict(strategy=2, clip=100, probe_every_s=60, probe_timeout_s=30, order_latency_ms=LAT / 1e6,
               nasdaq_feed_latency_ms=0.02)
    res = P.run_many(days, [cfg], keep_quotes=False)["0"]
    total = agree = earlier = later = 0
    for r in res:
        entries = [f for f in r.fills if f.tag in ("buy", "sell") and f.maker]
        probes = [(f.sent_t + LAT, f.side, int(round(f.price * 1e4))) for f in entries]
        got = replay(r.day, probes)
        for k, f in enumerate(entries):
            total += 1
            g = got.get(k)
            if g == f.t:
                agree += 1
            elif g is not None and g < f.t:
                earlier += 1
            else:
                later += 1
        print(f"{r.day}: {len(entries)} passive entry fills checked")
    print(f"\n{total} fills: same fill time {agree} ({agree / max(total, 1):.1%}), "
          f"Python earlier {earlier}, Python later or never {later}")
    sys.exit(0 if agree == total else 1)
