# FIN556: CME treasury futures → Nasdaq TLT, and the Nasdaq closing cross

> **Code and write-ups only.** The market data (CME and Nasdaq packet captures, the
> top-of-book files) and every table derived from it are deliberately not in this repository;
> only summary figures and aggregate results in the notes are. Paths below refer to the data
> layout the code expects (`data/raw`, `data/cache`), which you would need to supply yourself.


Summary: [SUMMARY.md](SUMMARY.md). Findings and lessons in detail: [NOTES.md](NOTES.md).
Slides: `deck/FIN556_results.pptx`, built by `deck/make_deck.py` from the figures in `pcap/plots/`.

Two studies, February 3 – April 30, 2025:

1. **Futures → TLT.** Can CME treasury futures (ZB, plus UB, ZN, TN), seen in New Jersey 4 ms
   after they print in Aurora, be used to trade the TLT bond ETF on Nasdaq? Answer: no.
2. **The closing cross.** Does Nasdaq's closing-auction imbalance predict the closing price
   well enough to trade, across 100 Nasdaq-listed securities? Answer: it predicts the close,
   but once the exit is priced realistically only a small edge in a few liquid ETFs is left.

## Requirements

- Python 3.9 or later with numpy, pandas, pyarrow (for parquet), matplotlib and zstandard.
  The slides also need python-pptx and Pillow. Tested with Python 3.13, numpy 2.1, pandas 2.2,
  matplotlib 3.10 and zstandard 0.23.
- g++ with C++17. It is looked up on `PATH`, then in `C:\winlibs*` and `C:\msys64` on Windows.
  The C++ engines recompile by themselves when their source changes.
- Disk: about 135 GB for the raw zips (112 GB of it the CME captures) and about 67 GB for the
  decoded caches. Every script reads the zips in place, without unpacking them.
- All commands below run from the project root.

## Data

The market data is not in this repository. The code expects it under `data/raw/`:

| File | Contents | Used by |
|---|---|---|
| `pcaps_cme_full.zip` | `pcaps/<day>.pcap.zst`: CME MDP 3.0 packet captures from Aurora, one per day including Sundays (the Sunday files carry the instrument definitions) | `decode.py`, `decode_leaders.py` |
| `pcaps_nasdaq_full.zip` | `pcaps/<day>.pcap.zst`: Nasdaq TotalView-ITCH 5.0 captures from Carteret, every packet with a TLT message, whole day | `decode.py` |
| `pcaps_nasdaq_more.zip` | `pcaps_etfs/<day>.pcap.zst`: the same for TLT, TMF, TBT, IEF, VGLT, TLH, ZROZ, SPTL and EDV | `decode_etfs.py` |
| `closing_cross_sample.zip` | `closing_cross_sample/<day>.pcap.zst`: ITCH 15:50:00–16:00:30 ET; `<day>_tickers.csv` (locate,symbol); `picks.csv` (symbol,group for the 100 picks) | `research/cross_sample_scan.py` |
| `postclose.zip` | `postclose/<day>.pcap.zst` and `<day>_tickers.csv`: ITCH 16:00:00–16:15:00 ET for the 100 picks | `research/cross_post_scan.py` |
| `top_of_book_cme.zip`, `top_of_book_nasdaq.zip` | Older top-of-book CSVs, February only | the notebook and `tob/` only |

The CME and whole-day Nasdaq captures came from the course's packet-capture archive.

`filter_postclose.py` builds the last two zips on the course VM from the raw Nasdaq pcaps in
`/db_pcaps/xnas_pcaps`:

- It keeps only the 100 symbols' messages and writes one small `.pcap.zst` per day.
- It checks the drive's free space while it runs and stops before filling it.
- A finished day takes about 3 minutes, 16 days at a time.

```bash
python3 filter_postclose.py --dry-run          # what it would read; writes nothing
python3 filter_postclose.py                    # 16:00-16:15 -> postclose/  (16-23 MB a day)
python3 filter_postclose.py --window 15:50:00 16:00:30 --out closing_cross_sample --max-out-gb 12
                                               # the pre-close sample        (~130 MB a day)
zip -r postclose.zip postclose                 # then copy both zips to data/raw/
```

The second command also writes `picks.csv`. The original closing-cross sample was cut by
someone else, from the full feed rather than the 100 symbols, but the scan reads only the
100 symbols, so the output is equivalent. `pcap/tests/check_filter_postclose.py` checks the
filter: every rewritten packet must be valid and carry exactly the wanted messages.

## Rerunning the experiments

Each step reads only what the steps before it wrote. Times are on a 2025 desktop.

**Part 1: futures → TLT**

```powershell
python pcap\decode.py                 # ~25 min: decodes every day into data/cache/pcap/<day>/
python pcap\decode_leaders.py         # top of book for UB, ZN, TN
python pcap\decode_etfs.py            # the other bond ETFs
python pcap\validate_tob.py           # rebuilt top of book vs the old CSVs: TLT 100%, ZB 99.1%
python pcap\tests\check_queue.py      # replays ITCH in Python, checks every passive fill
python pcap\tests\check_accounting.py # P&L, taker fill prices, look-ahead
python pcap\run_pcap.py               # clock check, latency, taker and queue probe
python pcap\run_queue.py              # QueueMaker: tuned on February, tested on March-April
```

- `decode.py` uses the Sunday instrument definitions to map CME security IDs, keeps the ZB
  outright contracts and TLT's ITCH messages, and skips days Nasdaq was closed.
  `pcapbt.days()` also drops days whose capture doesn't cover the regular session (58 usable
  days).
- Further studies, each runnable on its own:
  - `research/leaders.py`: do UB, ZN, TN improve the prediction?
  - `research/trades.py`: trade-flow features.
  - `research/hybrid.py`: taker in, passive out.
  - `research/fill_study.py`: which passive fills get picked off.
  - `research/etfs.py`, `research/etf_maker.py`: the other bond ETFs as TLT followers.
  - `research/closing_cross.py`, `research/closing_cross_etfs.py`: the first look at closing
    auctions, in TLT and the bond ETFs.
- `tests/check_queue_maker.py` checks QueueMaker's model values against Python.

**Part 2: the closing cross**

```powershell
python pcap\research\cross_sample_scan.py   # ~45 min: rebuilds 100 books from 15:50 -> data/cache/cross_sample/
python pcap\research\cross_sample.py        # imbalance vs close, entry times, filtered strategy
python pcap\research\cross_post_scan.py     # ~5 min: carries the books past 4PM -> data/cache/cross_post/
python pcap\research\cross_post.py          # prices the exit: auction fill or post-close spread
```

- The books are rebuilt from mid-capture, so orders placed before 15:50 are unknown. The
  scans check themselves against the full TLT book: 99.5% of seconds match before 4PM. After
  4PM the TLT and IEF books match in 99.7–99.8% of seconds.
- `cross_sample.py` and `cross_post.py` train on February and test on March–April.

**Figures and slides**

```powershell
python pcap\plots\make_plots.py             # all figures -> pcap/plots/*.png (or name some: race, cross_real, ...)
python deck\make_deck.py                    # -> deck/FIN556_results.pptx
```

| Figure | Shows | Slide |
|---|---|---|
| 1 `race` | How soon TLT reacts to a ZB tick | 4 |
| 2 `hurdle` | Predicted vs realized edge, against the cost of a round trip | 5 |
| 3 `days` | Taker P&L by day, with and without the best three | 6 |
| 4 `microscope` | One trade, millisecond by millisecond | 7 |
| 5 `adverse` | Passive fills and adverse selection | — |
| 6 `bug` | The priced-execution bug (replayed with `legacy_priced_exec=1`) | — |
| 7 `close` | The first closing-cross hint, in TLT | — |
| 8 `cross_timing` | Imbalance accuracy by time before the close | 9 |
| 9 `cross_days` | Filtered closing-cross P&L by day | 10 |
| 10 `cross_exit` | Which trades the auction exit fills | — |
| 11 `cross_real` | Old vs realistic exit, by group | 11 |

## Layout

| Path | What |
|---|---|
| `pcap/decode/` | `decode.cpp`: CME MDP 3.0 and ITCH decoder |
| `pcap/engine/` | `backtest.cpp`: the event-driven backtester, driven by `pcap/pcapbt.py` |
| `pcap/research/` | The studies above |
| `pcap/tests/` | Independent checks of the decoder, engine and filter |
| `pcap/plots/` | `make_plots.py` and the figures |
| `deck/` | The slides and the script that builds them |
| `filter_postclose.py` | The VM extractor for the closing-cross data |
| `tob/` | The older top-of-book backtester (Python + C++) |
| `notebooks/` | `explore_tlt_vs_futures.ipynb`: first look at the top-of-book data |
| `data/cache/` | Everything the scripts derive: `pcap/`, `cross_sample/`, `cross_post/`, `tob_npz/`, `tob_bin/` |

## The pcap backtester

`pcap/engine/backtest.cpp` does the following:

- Keeps a price-level book for ZB (with implied prices) and the full order-by-order book for TLT.
- Times CME data by its Aurora capture time plus the 4 ms Aurora→Carteret latency, and Nasdaq
  data by ITCH time plus 20 µs of feed latency. Orders take 20 µs to reach Nasdaq.
- Lets IOC orders walk the visible depth, and tracks the exact queue position of passive
  orders from ITCH order IDs.
- Applies taker fees (0.30¢/share) and maker rebates (0.20¢/share).
- Runs three strategies: `SignalTaker` (`strategy=1`), `QueueProbe` (`strategy=2`) and
  `QueueMaker` (`strategy=3`). New ones go in `backtest.cpp` next to them.
- Writes `daily.csv`, `fills.csv` and `orders.csv` per run (one row per order, with how it
  ended and how it filled).

## The top-of-book backtester

```powershell
python tob\run_zb_tlt.py
python tob\run_signal.py
```

It needs `data/cache/tob_npz/`, built by the notebook from the top-of-book CSVs. Its ZB
timestamps are CME TransactTime, which runs ahead of publication and leaks future
information (see NOTES.md). Prefer the pcap backtester.
