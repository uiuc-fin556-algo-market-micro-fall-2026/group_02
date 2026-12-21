"""Market data loading: top-of-book quotes per instrument per day.

Reads the per-day .npz cache built by explore_tlt_vs_futures.ipynb if it exists,
otherwise reads the raw zstd CSVs straight out of the zip files (slow).
Rows with an empty, locked or crossed book are dropped.
"""
import os
import zipfile
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

ET = ZoneInfo("America/New_York")
NS, MS, US = 1_000_000_000, 1_000_000, 1_000

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # tob/
PROJECT = os.path.dirname(ROOT)                                         # FIN556/
CACHE_DIR = os.path.join(PROJECT, "data", "cache", "tob_npz")   # built by notebooks/explore_tlt_vs_futures.ipynb
ZIPS = {"cme": os.path.join(PROJECT, "data", "raw", "top_of_book_cme.zip"),
        "nasdaq": os.path.join(PROJECT, "data", "raw", "top_of_book_nasdaq.zip")}
VENUE = {"TLT": "nasdaq"}  # anything else is a CME futures root (front month picked per day)


@dataclass
class Quotes:
    """Top of book for one instrument: every update, sorted by exchange time."""
    name: str
    t: np.ndarray      # int64 ns, matching-engine time
    bid: np.ndarray
    ask: np.ndarray
    bsz: np.ndarray
    asz: np.ndarray
    contract: str = ""

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    def index_at(self, when, strict=False):
        """Row index of the quote in force at `when` (strict: just before it); -1 if none."""
        return np.searchsorted(self.t, when, side="left" if strict else "right") - 1

    def slice(self, lo, hi):
        """Quotes in [lo, hi), starting with the one in force at lo."""
        i0 = max(self.index_at(lo), 0)
        i1 = np.searchsorted(self.t, hi, side="left")
        return Quotes(self.name, self.t[i0:i1], self.bid[i0:i1], self.ask[i0:i1],
                      self.bsz[i0:i1], self.asz[i0:i1], self.contract)

    def price_changes(self):
        """Only the rows where the best bid or ask price changed (drops size-only updates)."""
        keep = np.r_[True, (np.diff(self.bid) != 0) | (np.diff(self.ask) != 0)]
        return Quotes(self.name, self.t[keep], self.bid[keep], self.ask[keep],
                      self.bsz[keep], self.asz[keep], self.contract)


def at(day, clock):
    """Unix ns of a US Eastern wall-clock time ("HH:MM[:SS]") on day "YYYYMMDD"."""
    d = datetime.strptime(day, "%Y%m%d")
    h, m, s = ([int(p) for p in clock.split(":")] + [0])[:3]
    return int(datetime(d.year, d.month, d.day, h, m, s, tzinfo=ET).timestamp()) * NS


def _clean(t, bid, ask, bsz, asz):
    ok = np.isfinite(bid) & np.isfinite(ask) & (ask > bid) & (bsz > 0) & (asz > 0)
    return t[ok], bid[ok], ask[ok], bsz[ok], asz[ok]


def _monotonic(t):
    """CME rows are in the right sequence, but ~0.2% carry an older transact time (up to
    ~150 ms back) than the row before them. A row cannot have been published before the
    rows ahead of it, so use the running max: keeps file order and makes searches valid."""
    return np.maximum.accumulate(t)


def _day_files(zip_path):
    with zipfile.ZipFile(zip_path) as z:
        return {os.path.basename(n)[:8]: n for n in z.namelist()
                if n.endswith(".csv.zst") and not n.startswith("__MACOSX")}


def _read_zip(venue, day, names):
    import pandas as pd
    import zstandard
    zip_path = ZIPS[venue]
    member = _day_files(zip_path)[day]
    with zipfile.ZipFile(zip_path) as z, z.open(member) as fh:
        with zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True) as s:
            df = pd.read_csv(s, dtype={"symbol": "category"})
    out = {}
    for name in names:
        if venue == "nasdaq":
            mine = df[df.symbol == name]
        else:
            mine = df[df.symbol.str[:-2] == name]
            if mine.empty:
                continue
            front = mine.symbol.value_counts().idxmax()
            mine = mine[mine.symbol == front]
        arrays = _clean(mine.transact_time_ns.to_numpy(np.int64), mine.bid_px.to_numpy(float),
                        mine.ask_px.to_numpy(float), mine.bid_sz.to_numpy(np.int64),
                        mine.ask_sz.to_numpy(np.int64))
        t, *rest = arrays
        out[name] = Quotes(name, _monotonic(t), *rest, contract=name if venue == "nasdaq" else str(front))
    return out


def load_day(day, names=("TLT", "ZB")):
    """{name: Quotes} for one day."""
    path = os.path.join(CACHE_DIR, f"{day}.npz")
    if os.path.exists(path):
        out = {}
        with np.load(path) as z:
            for n in names:
                if f"{n}__t" in z.files:
                    contract = str(z[f"{n}__contract"]) if f"{n}__contract" in z.files else n
                    out[n] = Quotes(n, _monotonic(z[f"{n}__t"]),
                                    *(z[f"{n}__{c}"] for c in ("bid", "ask", "bsz", "asz")),
                                    contract=contract)
        return out
    out = {}
    for venue in ("nasdaq", "cme"):
        wanted = [n for n in names if VENUE.get(n, "cme") == venue]
        if wanted:
            out.update(_read_zip(venue, day, wanted))
    return out


def available_days():
    """Days present in both zip files (or in the cache)."""
    if os.path.isdir(CACHE_DIR):
        days = sorted(f[:8] for f in os.listdir(CACHE_DIR) if f.endswith(".npz"))
        if days:
            return days
    return sorted(set(_day_files(ZIPS["cme"])) & set(_day_files(ZIPS["nasdaq"])))
