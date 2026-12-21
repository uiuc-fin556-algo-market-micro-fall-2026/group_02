"""Extract the Nasdaq closing auction and post-close window for 100 symbols from the raw
TotalView-ITCH 5.0 pcaps on the VM: one small .pcap.zst per trading day, plus a tickers CSV.

Usage (on the VM):
    python3 filter_postclose.py --dry-run                 list what would be read, write nothing
    python3 filter_postclose.py 20250303                  one day (check its output size first)
    python3 filter_postclose.py                           every day, Feb 3 - Apr 30 2025
    python3 filter_postclose.py 20250203 20250214         a range
    python3 filter_postclose.py --window 15:50:00 16:00:30 --out closing_cross_sample --max-out-gb 12
                                                          the pre-close sample instead (~130 MB a day)

Output, in OUT_DIR (a 'postclose' folder next to this script, or the --out name):
    <day>.pcap.zst      ITCH messages for the 100 symbols between WINDOW[0] and WINDOW[1] ET,
                        plus System Event messages
    <day>_tickers.csv   locate,symbol for that day (ITCH locate codes change every day)
    picks.csv           symbol,group for the 100 symbols (the analysis scripts read it)

Based on the legacy filter_pcaps.py (same raw layout and day matching). Differences:
  - Many symbols, not one; their locate codes come from each day's Stock Directory ('R') messages.
  - Only raw files that overlap the time window are read, and reading stops after the window.
  - Message-level filtering: each kept packet is rewritten to hold only the wanted messages
    (MoldUDP64 count, IPv4 length and checksum, UDP length fixed; UDP checksum zeroed). MoldUDP64
    sequence numbers are left as they were, so they will have gaps.

Storage safety (the VM drive is shared):
  - Nothing is written outside OUT_DIR, and no temporary part files: each day is compressed straight
    into <day>.pcap.zst.partial, renamed only when finished.
  - Before and during every day, free space must stay above MIN_FREE_GB, and everything in OUT_DIR
    must stay below MAX_OUT_GB. Either limit stops the run and deletes all unfinished .partial files.
  - Finished days are skipped on a rerun, so an interrupted run can simply be started again.
  - One run at a time (a lock file in OUT_DIR). A day that hits an unexpected error is dropped and
    reported at the end; the other days carry on.
  - Days with no raw files are market holidays (Feb 17 Presidents' Day, Apr 18 Good Friday).
"""
import argparse
import csv
import glob
import os
import shutil
import struct
import sys
import time
from datetime import datetime, timedelta, timezone
from multiprocessing import Pool
from zoneinfo import ZoneInfo

import zstandard

BASE_DIR = os.path.dirname(os.path.abspath(__file__))  # output goes next to this script
RAW_DIR = "/db_pcaps/xnas_pcaps"
OUT_DIR = os.path.join(BASE_DIR, "postclose")
DEFAULT_RANGE = ("20250203", "20250430")
WINDOW = ("16:00:00", "16:15:00")  # ET. 15:50-16:00:30 is already in closing_cross_sample; the 30 s
                                   # overlap checks the two line up, and the book continues from it.

WORKERS = 16          # days processed in parallel
MIN_FREE_GB = 50      # stop if the drive's free space falls below this
MAX_OUT_GB = 5        # stop if everything in OUT_DIR grows past this (expected: ~1-2 GB)
LEVEL = 19            # zstd level of the output

# In order: 40 heavily traded stocks, 40 mid-size stocks, the 10 largest ETFs, 10 random ETFs
SYMBOLS = """
NVDA AAPL MSFT TSLA AMZN AVGO META GOOGL GOOG NFLX MSTR COST PLTR AMD TXN CSCO QCOM LIN DASH PEP
ADBE TMUS AMAT BKNG LRCX MU AMGN CRWD INTU HON ADI GILD INTC CMCSA ISRG KLAC MRVL COIN PANW SBUX
ULTA STX FSLR ZM ILMN COO FCNCA DUOL ROKU RPRX NWSA EXEL PPC CFLT ONB ASTS PTGX KRYS SKYW CSWI
GLNG VIRT QFIN TWST WSBC CVCO VRRM ALHC HEES TBBK HTZ GSHD WDFC HRMY BILI RUSHA TARS NVMI ARCB VSAT
QQQ TLT SHY IEF IBIT SOXX SMH EMB ACWI TQQQ
QTEC VCLT MBB VXUS USIG PDBC JEPQ IJT IUSB JGLO
""".split()

GROUPS = ["heavy"] * 40 + ["mid"] * 40 + ["etf_top"] * 10 + ["etf_random"] * 10
assert len(SYMBOLS) == len(GROUPS) == len(set(SYMBOLS))

PCAP_HEADER_LEN = 24
RECORD_HEADER_LEN = 16
MOLD_HEADER_LEN = 20
EASTERN = ZoneInfo("America/New_York")
OPEN_NS = (9 * 3600 + 30 * 60) * 10**9
CHECK_EVERY = 200_000  # packets between disk-space checks


# --- reading pcaps ---------------------------------------------------------------------------
def read_exact(stream, n):
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def zstd_reader(src):
    try:
        return zstandard.ZstdDecompressor().stream_reader(src, read_across_frames=True)
    except TypeError:                       # older zstandard
        return zstandard.ZstdDecompressor().stream_reader(src)


def records(src):
    """Yield (pcap header, endian, record header, frame) for each packet of a .pcap.zst stream."""
    stream = zstd_reader(src)
    header = read_exact(stream, PCAP_HEADER_LEN)
    endian = "<" if header[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    fmt = endian + "IIII"
    while True:
        record = read_exact(stream, RECORD_HEADER_LEN)
        if len(record) < RECORD_HEADER_LEN:
            return
        _, _, captured_len, _ = struct.unpack(fmt, record)
        yield header, endian, record, read_exact(stream, captured_len)


def first_packet_time(path):
    """The first packet's capture time (UTC epoch seconds), else None."""
    with open(path, "rb") as src:
        for _, endian, record, _ in records(src):
            return struct.unpack_from(endian + "I", record)[0]
    return None


def udp_offsets(frame):
    """(ip offset, udp offset) of an IPv4/UDP Ethernet frame, else None."""
    at = 12
    (eth_type,) = struct.unpack_from(">H", frame, at)
    while eth_type in (0x8100, 0x88A8):
        at += 4
        (eth_type,) = struct.unpack_from(">H", frame, at)
    if eth_type != 0x0800:
        return None
    ip = at + 2
    if frame[ip + 9] != 17:
        return None
    return ip, ip + (frame[ip] & 0x0F) * 4


def itch_messages(payload):
    """Yield (offset of the 2-byte length prefix, message length) for each message."""
    if len(payload) < MOLD_HEADER_LEN:
        return
    (count,) = struct.unpack_from(">H", payload, 18)
    if count == 0xFFFF:
        return
    off = MOLD_HEADER_LEN
    for _ in range(count):
        if off + 2 > len(payload):
            return
        (length,) = struct.unpack_from(">H", payload, off)
        if length == 0 or off + 2 + length > len(payload):
            return
        yield off, length
        off += 2 + length


def ip_checksum(hdr):
    s = sum(struct.unpack(f">{len(hdr) // 2}H", hdr))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def rebuild(frame, ip, udp, kept, mold_header):
    """The frame with its UDP payload replaced by mold_header (count fixed) + kept messages."""
    body = b"".join(kept)
    payload = mold_header[:18] + struct.pack(">H", len(kept)) + body
    hdr = bytearray(frame[:udp + 8])
    hdr[ip + 2:ip + 4] = struct.pack(">H", (udp - ip) + 8 + len(payload))
    hdr[ip + 10:ip + 12] = b"\0\0"
    hdr[ip + 10:ip + 12] = struct.pack(">H", ip_checksum(bytes(hdr[ip:udp])))
    hdr[udp + 4:udp + 6] = struct.pack(">H", 8 + len(payload))
    hdr[udp + 6:udp + 8] = b"\0\0"                     # zero = no UDP checksum (allowed on IPv4)
    return bytes(hdr) + payload


# --- the filter --------------------------------------------------------------------------------
class OutOfSpace(Exception):
    pass


def filter_stream(src, out, locates, w0_ns, w1_ns, w0_utc, w1_utc, write_header, space_check=None):
    """Copy the wanted messages of one raw .pcap.zst stream into the writer `out`.
    Wanted: System Event ('S') messages, and messages whose locate is in `locates` with an ITCH
    time in [w0_ns, w1_ns] (ns after midnight ET). Packets captured more than 2 s outside
    [w0_utc, w1_utc] are skipped without parsing; reading stops 2 s after w1_utc.
    Returns (packets read, packets written, messages written, header written)."""
    n_in = n_out = n_msg = 0
    for header, endian, record, frame in records(src):
        n_in += 1
        if space_check and n_in % CHECK_EVERY == 0:
            space_check()
        sec = struct.unpack_from(endian + "I", record)[0]
        if sec < w0_utc - 2:
            continue
        if sec > w1_utc + 2:
            break
        try:
            o = udp_offsets(frame)
            if o is None:
                continue
            ip, udp = o
            payload = frame[udp + 8:]
            kept = []
            for off, length in itch_messages(payload):
                m = off + 2
                t = payload[m]
                if t == 83:                                                   # 'S'
                    kept.append(payload[off:m + length])
                    continue
                if length < 11:
                    continue
                if struct.unpack_from(">H", payload, m + 1)[0] not in locates:
                    continue
                ts = int.from_bytes(payload[m + 5:m + 11], "big")
                if w0_ns <= ts <= w1_ns:
                    kept.append(payload[off:m + length])
        except (struct.error, IndexError):
            continue
        if not kept:
            continue
        if not write_header:
            out.write(header)
            write_header = True
        new = rebuild(frame, ip, udp, kept, payload[:MOLD_HEADER_LEN])
        out.write(record[:8] + struct.pack(endian + "II", len(new), len(new)))
        out.write(new)
        n_out += 1
        n_msg += len(kept)
    return n_in, n_out, n_msg, write_header


def find_locates(paths, symbols):
    """{locate: symbol} from the day's Stock Directory messages (sent before the open)."""
    want = {s.encode().ljust(8): s for s in symbols}
    found = {}
    for path in paths:
        with open(path, "rb") as src:
            for _, _, _, frame in records(src):
                try:
                    o = udp_offsets(frame)
                    if o is None:
                        continue
                    payload = frame[o[1] + 8:]
                    for off, length in itch_messages(payload):
                        m = off + 2
                        if payload[m] == 82 and length >= 19:                 # 'R'
                            name = payload[m + 11:m + 19]
                            if name in want:
                                found[struct.unpack_from(">H", payload, m + 1)[0]] = want[name]
                                if len(found) == len(want):
                                    return found
                        elif length >= 11 and int.from_bytes(payload[m + 5:m + 11], "big") > OPEN_NS:
                            return found                                       # past the open: done
                except (struct.error, IndexError):
                    continue
    return found


# --- days and files ------------------------------------------------------------------------------
def folder_files(folder):
    """[(first packet time UTC, trading day ET, path)] for one raw folder."""
    out = []
    for path in glob.glob(os.path.join(RAW_DIR, folder, "*.pcap.zst")):
        try:
            t = first_packet_time(path)
        except (zstandard.ZstdError, struct.error, OSError) as e:
            print(f"WARNING: skipping unreadable raw file {path}: {e}", file=sys.stderr, flush=True)
            continue
        if t is not None:
            out.append((t, datetime.fromtimestamp(t, EASTERN).date(), path))
    return out


def window_bounds(day):
    d = datetime.strptime(day, "%Y%m%d").date()
    out = []
    for hms in WINDOW:
        h, m, s = map(int, hms.split(":"))
        local = datetime(d.year, d.month, d.day, h, m, s, tzinfo=EASTERN)
        out.append((int(local.astimezone(timezone.utc).timestamp()), (h * 3600 + m * 60 + s) * 10**9))
    (w0_utc, w0_ns), (w1_utc, w1_ns) = out
    return w0_utc, w1_utc, w0_ns, w1_ns


def plan_day(day):
    """The trading day's files in time order, and the subset overlapping the window. A session runs
    to about 8pm ET, so its tail can sit in the next calendar day's folder; files are matched to
    their trading day by their first packet's ET date, as in the legacy script."""
    d = datetime.strptime(day, "%Y%m%d").date()
    files = []
    for folder in (day, (d + timedelta(days=1)).strftime("%Y%m%d")):
        files += [f for f in folder_files(folder) if f[1] == d]
    files.sort()
    w0_utc, w1_utc, _, _ = window_bounds(day)
    starts = [t for t, _, _ in files]
    ends = starts[1:] + [float("inf")]
    window = [p for (t, _, p), e in zip(files, ends) if t <= w1_utc + 2 and e >= w0_utc - 2]
    return [p for _, _, p in files], window


def free_gb():
    return shutil.disk_usage(OUT_DIR).free / 1e9


def out_gb():
    total = 0
    for p in glob.glob(os.path.join(OUT_DIR, "*.pcap.zst*")):
        try:
            total += os.path.getsize(p)
        except FileNotFoundError:       # another worker renamed its .partial after the glob
            pass
    return total / 1e9


def check_space():
    if free_gb() < MIN_FREE_GB:
        raise OutOfSpace(f"free space below {MIN_FREE_GB} GB")
    if out_gb() > MAX_OUT_GB:
        raise OutOfSpace(f"output above {MAX_OUT_GB} GB")


def do_day(day):
    out_path = os.path.join(OUT_DIR, f"{day}.pcap.zst")
    partial = out_path + ".partial"
    t0 = time.time()
    try:
        check_space()
        all_files, window = plan_day(day)
        if not window:
            return day, "no raw files for this trading day (holiday?), skipped"
        locates = find_locates(all_files, SYMBOLS)
        missing = sorted(set(SYMBOLS) - set(locates.values()))
        with open(os.path.join(OUT_DIR, f"{day}_tickers.csv"), "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["locate", "symbol"])
            w.writerows(sorted(locates.items()))
        w0_utc, w1_utc, w0_ns, w1_ns = window_bounds(day)
        loc = set(locates)
        n_in = n_out = n_msg = 0
        hdr = False
        with open(partial, "wb") as fh:
            with zstandard.ZstdCompressor(level=LEVEL, threads=2).stream_writer(fh, closefd=False) as out:
                for path in window:
                    with open(path, "rb") as src:
                        a, b, c, hdr = filter_stream(src, out, loc, w0_ns, w1_ns, w0_utc, w1_utc, hdr, check_space)
                    n_in, n_out, n_msg = n_in + a, n_out + b, n_msg + c
        os.rename(partial, out_path)
        msg = (f"done in {time.time() - t0:,.0f}s: {len(window)} raw files, {n_in:,} packets read, "
               f"{n_msg:,} messages kept, {os.path.getsize(out_path) / 1e6:,.1f} MB")
        if missing:
            msg += f"; WARNING, no locate for {', '.join(missing)}"
        return day, msg
    except OutOfSpace as e:
        if os.path.exists(partial):
            os.remove(partial)
        return day, f"STOPPED: {e}"
    except Exception as e:                      # any other problem: drop this day, keep the run going
        if os.path.exists(partial):
            os.remove(partial)
        return day, f"FAILED: {type(e).__name__}: {e}"


LOCK = ".filter_postclose.lock"


def take_lock():
    """Only one run at a time: a second run's start-up cleanup would delete the first run's
    unfinished .partial files. A lock left by a run that died is taken over."""
    path = os.path.join(OUT_DIR, LOCK)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                pid = int(open(path).read().strip() or 0)
                os.kill(pid, 0)                 # raises if that process is gone
                sys.exit(f"Another run (pid {pid}) is already using {OUT_DIR}. Let it finish, or stop it first.")
            except (ValueError, ProcessLookupError):
                os.remove(path)                 # stale lock
            except PermissionError:
                sys.exit(f"Another user's run (pid {pid}) holds {path}.")
    sys.exit(f"Could not take {path}.")


def trading_days(first, last):
    d = datetime.strptime(first, "%Y%m%d").date()
    end = datetime.strptime(last, "%Y%m%d").date()
    while d <= end:
        if d.weekday() < 5:
            yield d.strftime("%Y%m%d")
        d += timedelta(days=1)


def set_options(window, out_dir, max_out_gb):
    """Also run in each worker, so the options reach it however the pool starts its processes."""
    global WINDOW, OUT_DIR, MAX_OUT_GB
    WINDOW, OUT_DIR, MAX_OUT_GB = tuple(window), out_dir, max_out_gb


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("days", nargs="*", help="first [last] day, YYYYMMDD")
    ap.add_argument("--dry-run", action="store_true", help="list the raw files each day would read")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--window", nargs=2, default=WINDOW, metavar=("START", "END"), help="ET, HH:MM:SS")
    ap.add_argument("--out", default=os.path.basename(OUT_DIR), help="output folder name, next to this script")
    ap.add_argument("--max-out-gb", type=float, default=MAX_OUT_GB)
    a = ap.parse_args()
    opts = (a.window, os.path.join(BASE_DIR, os.path.basename(a.out)), a.max_out_gb)
    set_options(*opts)
    first, last = (a.days[0], a.days[-1]) if a.days else DEFAULT_RANGE
    days = list(trading_days(first, last))
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "picks.csv"), "w", newline="") as fh:
        csv.writer(fh).writerows([("symbol", "group"), *zip(SYMBOLS, GROUPS)])

    if a.dry_run:
        total = 0
        for day in days:
            _, window = plan_day(day)
            size = sum(os.path.getsize(p) for p in window) / 1e9
            total += size
            print(f"{day}: {len(window)} raw files to read, {size:,.2f} GB compressed: "
                  + ", ".join(os.path.basename(p) for p in window), flush=True)
        print(f"total raw input {total:,.1f} GB (read only, nothing written); "
              f"{free_gb():,.0f} GB free in {OUT_DIR}")
        return

    lock = take_lock()
    try:
        for p in glob.glob(os.path.join(OUT_DIR, "*.partial")):   # left by an earlier interrupted run
            os.remove(p)
        todo = [d for d in days if not os.path.exists(os.path.join(OUT_DIR, f"{d}.pcap.zst"))]
        print(f"{len(days) - len(todo)} days already done, {len(todo)} to do; {free_gb():,.0f} GB free, "
              f"limits: keep {MIN_FREE_GB} GB free, output at most {MAX_OUT_GB} GB", flush=True)
        stopped, failed = False, []
        pool = Pool(min(a.workers, max(len(todo), 1)), initializer=set_options, initargs=opts)
        try:
            for day, msg in pool.imap_unordered(do_day, todo):
                print(f"{day}: {msg}", flush=True)
                if msg.startswith("FAILED"):
                    failed.append(day)
                if msg.startswith("STOPPED"):
                    stopped = True
                    break
        finally:                                 # also on Ctrl-C: no worker outlives the run
            pool.terminate()
            pool.join()
            for p in glob.glob(os.path.join(OUT_DIR, "*.partial")):
                os.remove(p)
    finally:
        os.remove(lock)
    if stopped:
        sys.exit("Stopped to protect disk space; unfinished days deleted. Finished days are kept.")
    if failed:
        sys.exit(f"{len(failed)} day(s) failed: {', '.join(sorted(failed))}. Run again to retry them; "
                 "finished days are skipped.")
    print(f"All days finished. Output: {out_gb():,.2f} GB in {OUT_DIR}")


if __name__ == "__main__":
    main()
