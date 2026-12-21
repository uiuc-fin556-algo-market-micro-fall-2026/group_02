# CME treasury futures → Nasdaq TLT, and the Nasdaq closing cross: summary

**Question 1:** can CME treasury futures, seen in New Jersey about 4 ms after they print in
Aurora, be used to trade TLT (or other bond ETFs) on Nasdaq profitably?

**Answer: no.** The futures' information is mostly priced into TLT within those 4 ms. What
remains is too small for a taker to overcome the spread and fees, and passive quoting loses
to adverse selection once fills are modelled honestly. Other bond ETFs, levered ones
included, are no better.

**Question 2:** does the Nasdaq closing auction's published imbalance predict the closing
price well enough to trade?

**Answer: it predicts the close, but after a realistic exit only a small edge in a few
liquid ETFs is left.** Across 100 Nasdaq-listed securities, entering at 15:59:50 when the
indicative price is far enough past the spread earns +2.4bp per trade if every exit fills at
the close. But only the winning trades can exit in the auction itself; the rest must be sold
after 4PM, when most books are thin, and that costs more than the edge. Only 6 ETFs whose
post-close books stay tight survive: +3.2bp per trade out of sample, about 2 trades and $40 a
day.

## Data
- Feb–Apr 2025, full CME MDP 3.0 and Nasdaq ITCH captures.
  - ZB → TLT: 58 trading days. Dropped Apr 4 (CME capture cut off), Apr 8–9 (no CME file)
    and Good Friday.
  - CME: front-month ZB (ZBH5, then ZBM5 from Feb 27), plus UB, ZN, TN. Fed funds left out.
  - Nasdaq: TLT; then 8 more bond ETFs (TMF, TBT, IEF, VGLT, TLH, ZROZ, SPTL, EDV); then the
    whole feed from 15:50 to 16:00:30 on 61 days, for 100 picks; then 16:00–16:15 for the
    same picks, extracted on the course VM with `filter_postclose.py`.
- The 100 picks: 40 heavily traded stocks, 40 mid-size stocks, the 10 largest ETFs and 10
  random ETFs, all listed on Nasdaq (only the listing exchange runs a closing auction).
- Train on February, test on March–April. Fees: 0.30¢ taker, 0.20¢ maker rebate.

## What was built
- **Decoders** for both pcaps. CME security IDs come from the Sunday definition files.
- **A C++ event-driven backtester:**
  - Order-by-order Nasdaq book, ZB price-level book with implied prices.
  - Realistic delays: 4 ms CME→Nasdaq, 20 µs feed and order.
  - IOC orders walk the book; passive orders track their exact queue position.
- **Three strategies:** SignalTaker (taker), QueueProbe (passive baseline), QueueMaker
  (queue-aware passive).
- **A closing-cross scanner** that rebuilds 100 order books from mid-capture (orders from
  before 15:50 are unknown) and records the imbalance messages each second.
- **Checks:**
  - Rebuilt books match the original top-of-book CSVs (TLT 100%, ZB 99%). The closing-cross
    books match the full TLT book in 99.5% of seconds, and the post-close books match the
    full TLT and IEF books in 99.7–99.8% of seconds.
  - Independent Python replays agree with the engine on queue fills, model values and P&L.
  - No look-ahead.

## Results: futures → bond ETFs (March–April test, 4 ms CME delay)

| Strategy | Net ¢/share | Verdict |
|---|---|---|
| SignalTaker, crossing in and out | −0.2 to 0 at low thresholds; +0.9 to +1.8 at high ones | High-threshold profits come from 2–3 violent days; negative without them |
| + UB, ZN, TN as leaders | R² 0.095 → 0.104 (0.145 with no delay) | Their information is spent before it reaches us |
| + trade-flow features | R² unchanged | No gain |
| Taker in, passive out | −0.29 | Worse than crossing out |
| QueueProbe (blind passive) | −0.43 | Adverse selection |
| QueueMaker (passive, model-gated cancels) | −0.20 | Loses a third as much as naive quoting, still loses |
| Other bond ETFs, TLT-led taker | −4 to −16 (wide-spread ETFs) | Nothing clears the round trip |

- **TLT reacts before our data arrives:** 24% of its 10 s response to a ZB move is done by
  4 ms, and only ~0.13¢ is left after that, against a ~1.1¢ round trip.
- **Leverage doesn't help.** TMF is 3× TLT in percent, but at ~$42 against ~$90 it moves only
  ~1.4× as much in cents, and fees and ticks are per share. Its market makers are faster: 41%
  of its move is done by 4 ms. TBT has a 9¢ spread on Nasdaq.

## Results: the closing cross (100 securities, 61 days)
Trade: if there's an imbalance, cross the spread in its direction and exit at the closing
price. Net of the half spread and the 0.30¢ fee, in bp.

- **The imbalance predicts the close's direction,** and better as 4PM nears: its sign is right
  53% of the time at 15:50–15:55, 61% at 15:58 and 78% at 15:59:50.
- **Trading every imbalance at 15:58 doesn't hold up.** Heavily traded stocks: +0.7bp, fading
  from +1.5 in February to +0.2 in April. Mid-size stocks lose (5bp spreads). Overall −$271
  over 61 days at $10k per trade. Earlier entries lose more.
- **The persistent part is the last seconds, filtered.** At 15:59:50, when the indicative
  closing price is more than 5bp past the far side of the spread plus the fee:
  - +2.4bp per trade, t ≈ 6, positive on 81–86% of days in each month (Feb +2.3, Mar +2.0,
    Apr +2.6), and in every group.
  - Survives dropping the 3 best days (+1.6bp) and month-ends / quad witching.
  - About 22 trades a day across 97 symbols; +$3,100 over 61 days at $10k per trade.
  - The 15:59:50 time and 5bp threshold were picked after seeing all months, but the result
    is stable around them (10bp: +4.1bp in March–April).
- **The catch is the exit.** After 15:58 the only closing order allowed is an imbalance-only
  (IO) order. Ours qualifies, but a sell IO is re-priced to the Nasdaq offer, so it fills only
  when the close is at or past what we paid: 71% of trades (+5.2bp). The other 29% have to be
  sold after 4PM.
- **Priced with post-close books, the exit erases the edge in stocks.** The stuck trades face
  median post-close spreads of 34bp in the heavily traded stocks and hundreds of bp in the
  mid-size stocks and small ETFs; waiting until 16:15 doesn't help. Per trade, realistic vs
  exit-at-the-close: heavy stocks −9.7 vs +2.5bp, mid-size −132 vs +1.5, random ETFs −42 vs
  +2.4, largest ETFs +1.9 vs +3.6.
- **What's left:** symbols whose post-close spread was ≤ 3bp in February (IBIT, IEF, QQQ, SHY,
  TLT, TQQQ). In March–April: +3.2bp per trade, t ≈ 2.8, positive on 75% of days, ~2 trades a
  day. Displayed depth caps it at roughly $40 a day trading up to $100k per trade. February
  itself was weaker (+1.0bp, t 1.0).

## Lessons
1. **Use exchange send times, not TransactTime.** The original CSVs stamped ZB with
   TransactTime, which runs ahead of publication. That made the futures signal look much
   stronger than it is: ZB's 10 ms coefficient is 0.67 on TransactTime against 0.40 on send
   time.
2. **Check fills against the exchange's priority rules.** Treating Nasdaq's "executed with
   price" messages as trades at the displayed price created phantom passive fills. They
   briefly made QueueMaker look like +$8,000 over the test months.
3. **Check results by day and by month.** Every positive taker result is carried by 2–3
   high-volatility days. The 15:58 closing-cross edge fades month by month; only the
   filtered last-seconds entry is steady.
4. **Read the exchange's order rules before trusting an exit.** The closing auction's
   cutoffs decide which trades can actually be closed at the price the backtest assumes; here
   that one rule turned +2.4bp into a loss everywhere but a few ETFs.
5. **Smaller bugs fixed:** silent failures on file reads over 2 GB, and timestamps rounded to
   256 ns by storing them as doubles.

## Where this leaves the closing cross
- A small, plausible edge in ~6 very liquid ETFs, too small to be worth building on as it is.
- A longer history would confirm or kill it: 76 test trades is a thin sample.
- Exiting stuck positions with resting orders after 4PM, instead of crossing the spread, is
  untested and could help.

Figures: `pcap/plots/` (1–6: futures → TLT; 7–11: the closing cross). Details:
[NOTES.md](NOTES.md) · code layout: [README.md](README.md).
