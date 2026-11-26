"""Top-of-book extractor for the filtered daily pcaps made by filter_pcaps.py.

Usage:  python3 top_of_book.py                      (Feb 1 - Apr 30 2025)
        python3 top_of_book.py 20250203 20250301    (a range)

Writes top_of_book/<day>.csv.zst, one per filtered pcap, with a row each time
TLT's best bid or ask (price or size) changes. The columns, units and day
files match the CME top_of_book.py output, so the two can be lined up:
  transact_time_ns  matching engine time, nanoseconds since the Unix epoch (UTC)
  symbol            TLT
  bid_px, ask_px    dollars
  bid_sz, ask_sz    shares displayed at the best price

Differences from CME worth knowing:
  - This is the Nasdaq book only (TotalView-ITCH), not the national best bid
    and offer across all exchanges, and only displayed orders.
  - ITCH sends one message per order event, so a single trade can arrive as
    several messages with the same timestamp. They are applied together and
    give at most one row, like CME's end-of-event rows.

Books: ITCH resends every resting order at the start of each trading day, so
the book is cleared whenever a new trading day (US Eastern date) starts. A
day's after-hours session spills into the next day's file, so files are
replayed in order with the book carried across. Weeks (Monday to Saturday
files) start with an empty book and run in parallel. Weeks whose days are
all done already are skipped.
"""
import glob
import heapq
import os
import struct
import sys
import time
from datetime import datetime, timedelta
from multiprocessing import Pool
from zoneinfo import ZoneInfo

import zstandard

BASE_DIR = "/student_work/gengler2/Nasdaq Parsing"  # <- set this once
PCAP_DIR = os.path.join(BASE_DIR, "pcaps")
OUT_DIR = os.path.join(BASE_DIR, "top_of_book")
DEFAULT_RANGE = ("20250201", "20250430")
MAX_PARALLEL_WEEKS = 16

SYMBOL = b"TLT".ljust(8)  # ITCH pads symbols with spaces to 8 bytes
SYMBOL_NAME = SYMBOL.decode().strip()
EASTERN = ZoneInfo("America/New_York")
PRICE_SCALE = 10_000  # ITCH prices have 4 implied decimals

PCAP_HEADER_LEN = 24
RECORD_HEADER_LEN = 16
MOLD_HEADER_LEN = 20  # session (10) + sequence number (8) + message count (2)
BOOK_MESSAGES = set(b"AFECXDU")


class Book:
    """Displayed orders for one stock, with the shares at each price."""

    def __init__(self):
        self.orders = {}  # order reference -> [side, price, shares]
        self.levels = ({}, {})  # [side] price -> total shares; side 0 = bid, 1 = ask
        self.heaps = ([], [])  # bids stored as -price; stale prices are skipped lazily
        self.last = None

    def clear(self):
        self.orders.clear()
        self.levels = ({}, {})
        self.heaps = ([], [])

    def add(self, ref, side, price, shares):
        self.orders[ref] = [side, price, shares]
        level = self.levels[side]
        if price not in level:
            heapq.heappush(self.heaps[side], -price if side == 0 else price)
        level[price] = level.get(price, 0) + shares

    def reduce(self, ref, shares):
        """Take `shares` off an order (all of it if shares is None)."""
        order = self.orders.get(ref)
        if order is None:
            return
        side, price, left = order
        shares = left if shares is None else min(shares, left)
        order[2] = left - shares
        level = self.levels[side]
        level[price] -= shares
        if level[price] <= 0:
            del level[price]
        if order[2] <= 0:
            del self.orders[ref]

    def best(self, side):
        heap, level = self.heaps[side], self.levels[side]
        while heap:
            price = -heap[0] if side == 0 else heap[0]
            if price in level:
                return price, level[price]
            heapq.heappop(heap)
        return None, 0

    def top(self):
        return self.best(0) + self.best(1)


def read_exact(stream, n):
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def packets(path):
    """Yield (capture time in UTC epoch seconds, frame) for each packet."""
    with open(path, "rb") as fh:
        stream = zstandard.ZstdDecompressor().stream_reader(fh)
        header = read_exact(stream, PCAP_HEADER_LEN)
        endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
        record_format = endian + "IIII"
        while True:
            record = read_exact(stream, RECORD_HEADER_LEN)
            if len(record) < RECORD_HEADER_LEN:
                return
            seconds, _, captured_len, _ = struct.unpack(record_format, record)
            yield seconds, read_exact(stream, captured_len)


def udp_payload(frame):
    eth_type_at = 12
    (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    while eth_type in (0x8100, 0x88A8):
        eth_type_at += 4
        (eth_type,) = struct.unpack_from(">H", frame, eth_type_at)
    ip = eth_type_at + 2
    udp = ip + (frame[ip] & 0x0F) * 4
    return frame[udp + 8:]


def itch_messages(payload):
    """Yield the offset of each ITCH message in a MoldUDP64 packet."""
    if len(payload) < MOLD_HEADER_LEN:
        return
    (count,) = struct.unpack_from(">H", payload, 18)
    if count == 0xFFFF:  # end of session
        return
    offset = MOLD_HEADER_LEN
    for _ in range(count):
        if offset + 2 > len(payload):
            return
        (length,) = struct.unpack_from(">H", payload, offset)
        offset += 2
        if length == 0 or offset + length > len(payload):
            return
        yield offset
        offset += length


def midnight_ns(trading_day):
    """Unix epoch nanoseconds of midnight US Eastern on a trading day."""
    midnight = datetime(trading_day.year, trading_day.month, trading_day.day, tzinfo=EASTERN)
    return int(midnight.timestamp()) * 1_000_000_000


def format_price(price):
    return "" if price is None else repr(price / PRICE_SCALE)


class Replay:
    """Book state carried from one file to the next within a week."""

    def __init__(self):
        self.book = Book()
        self.trading_day = None
        self.day_start_ns = 0
        self.locate = None
        self.pending = None  # ITCH timestamp of book changes not yet written


def process_day(day, state):
    in_path = os.path.join(PCAP_DIR, f"{day}.pcap.zst")
    out_path = os.path.join(OUT_DIR, f"{day}.csv.zst")
    partial_path = out_path + ".partial"
    book = state.book
    rows = 0
    start = time.time()

    with open(partial_path, "wb") as fh:
        with zstandard.ZstdCompressor(level=9, threads=4).stream_writer(fh, closefd=False) as raw:
            def write(line):
                raw.write(line.encode())

            write("transact_time_ns,symbol,bid_px,bid_sz,ask_px,ask_sz\n")

            def flush():
                nonlocal rows
                if state.pending is None:
                    return
                top = book.top()
                if top != book.last:
                    book.last = top
                    bid_px, bid_sz, ask_px, ask_sz = top
                    write(f"{state.day_start_ns + state.pending},{SYMBOL_NAME},"
                          f"{format_price(bid_px)},{bid_sz},{format_price(ask_px)},{ask_sz}\n")
                    rows += 1
                state.pending = None

            for n, (seconds, frame) in enumerate(packets(in_path), 1):
                trading_day = datetime.fromtimestamp(seconds, EASTERN).date()
                if trading_day != state.trading_day:
                    # New trading day: ITCH resends resting orders and reassigns
                    # locate codes, so start from an empty book.
                    flush()
                    state.trading_day = trading_day
                    state.day_start_ns = midnight_ns(trading_day)
                    state.locate = None
                    book.clear()

                payload = udp_payload(frame)
                for o in itch_messages(payload):
                    kind = payload[o]
                    if kind == ord("R"):  # Stock Directory
                        if payload[o + 11:o + 19] == SYMBOL:
                            (state.locate,) = struct.unpack_from(">H", payload, o + 1)
                            # Book was just cleared: write the empty book at this time.
                            flush()
                            state.pending = int.from_bytes(payload[o + 5:o + 11], "big")
                        continue
                    if kind not in BOOK_MESSAGES:
                        continue
                    (locate,) = struct.unpack_from(">H", payload, o + 1)
                    if locate != state.locate:
                        continue  # another stock sharing the packet
                    timestamp = int.from_bytes(payload[o + 5:o + 11], "big")
                    if state.pending is not None and timestamp != state.pending:
                        flush()

                    (ref,) = struct.unpack_from(">Q", payload, o + 11)
                    if kind in b"AF":  # Add Order (F also names the market maker)
                        side = 0 if payload[o + 19] == ord("B") else 1
                        shares, price = struct.unpack_from(">I8xI", payload, o + 20)
                        book.add(ref, side, price, shares)
                    elif kind in b"EC":  # Order Executed (C: at a different price)
                        (shares,) = struct.unpack_from(">I", payload, o + 19)
                        book.reduce(ref, shares)
                    elif kind == ord("X"):  # Order Cancel (partial)
                        (shares,) = struct.unpack_from(">I", payload, o + 19)
                        book.reduce(ref, shares)
                    elif kind == ord("D"):  # Order Delete
                        book.reduce(ref, None)
                    elif kind == ord("U"):  # Order Replace: same side, new ref/price/size
                        new_ref, shares, price = struct.unpack_from(">QII", payload, o + 19)
                        order = book.orders.get(ref)
                        if order is not None:
                            side = order[0]
                            book.reduce(ref, None)
                            book.add(new_ref, side, price, shares)
                    state.pending = timestamp

                if n % 5_000_000 == 0:
                    print(f"  {day}: {n:,} packets, {rows:,} rows ({time.time() - start:,.0f}s)",
                          flush=True)
            flush()

    os.rename(partial_path, out_path)  # only finished days get the final name
    print(f"{day}: {rows:,} rows -> {out_path} "
          f"({os.path.getsize(out_path) / 1e9:.3f} GB, {time.time() - start:,.0f}s)", flush=True)


def process_week(days):
    state = Replay()
    for day in days:
        process_day(day, state)


def weeks_to_run(first, last):
    """Group available days into weeks starting on Monday."""
    weeks = {}
    d = datetime.strptime(first, "%Y%m%d").date()
    end = datetime.strptime(last, "%Y%m%d").date()
    while d <= end:
        day = d.strftime("%Y%m%d")
        if os.path.exists(os.path.join(PCAP_DIR, f"{day}.pcap.zst")):
            monday = d - timedelta(days=d.weekday())
            weeks.setdefault(monday, []).append(day)
        d += timedelta(days=1)

    result = []
    for monday, days in sorted(weeks.items()):
        if all(os.path.exists(os.path.join(OUT_DIR, f"{day}.csv.zst")) for day in days):
            print(f"Week of {monday}: already done, skipping")
            continue
        if days[0] != monday.strftime("%Y%m%d"):
            print(f"Week of {monday}: WARNING, starts mid-week; the previous day's "
                  f"after-hours book at the start of {days[0]} will be incomplete")
        result.append(days)
    return result


def run():
    args = sys.argv[1:]
    first, last = (args[0], args[-1]) if args else DEFAULT_RANGE
    os.makedirs(OUT_DIR, exist_ok=True)
    weeks = weeks_to_run(first, last)
    if not weeks:
        sys.exit("Nothing to do.")
    with Pool(min(len(weeks), MAX_PARALLEL_WEEKS)) as pool:
        pool.map(process_week, weeks, chunksize=1)
    print("All weeks finished.")


if __name__ == "__main__":
    run()
