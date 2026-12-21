# ZB → TLT: lessons learned

The one-page summary is in [SUMMARY.md](SUMMARY.md).

## Update, Dec 19: the closing-cross exit, priced with post-close data (`research/cross_post*.py`)

Data: `postclose.zip`, 16:00:00–16:15:00 for the same 100 symbols and 61 days, extracted on the VM by
`filter_postclose.py`. `cross_post_scan.py` replays the 15:50 sample and then the post-close capture through
one book per symbol (27 s/day; the 30 s overlap matched message for message on all 61 days). Against the
full-day TLT and IEF books: 100% of seconds before 4PM, 99.7–99.8% after (worst day 92%). 83% of post-close
trades print inside the rebuilt spread of their second (TLT, fully validated: 85%), so the misses are
timing within the second.

Exit model: the IO order fills (at the close) only if the close is at or past our entry price; otherwise
the position is closed by crossing the post-close spread (0.30c fee).

- **The stuck 29% are expensive.** Post-close books are thin: median spread for stuck trades 34bp in the
  heavy stocks, 642bp in mid-size stocks and ~1,900bp in the random ETFs (often one-sided), but 1.2bp in
  the 10 largest ETFs. Waiting until 16:01–16:15 doesn't help.
- **Realistic result, all 100 symbols:** −42bp per trade (median +1.9, so a few huge losses), against +2.35
  with every exit at the close. By group: heavy −9.7, mid −132, random ETFs −42, top ETFs +1.9 (t 2.0).
- **Only tight post-close books survive.** Choose symbols on February's median 16:00:30 spread ≤ 3bp: IBIT,
  IEF, QQQ, SHY, TLT, TQQQ. Mar–Apr test: +3.2bp per trade (t 2.8, positive on 75% of days; Mar +2.1, Apr
  +4.1), 76 trades (~2 a day). February itself was weaker (+1.0, t 1.0). Looser cuts do worse in test
  (≤ 10bp: +1.2, ≤ 20bp: +0.5).
- **Size:** median displayed depth at the entry price is $80k–$1.5M in those ETFs. At up to $100k per trade
  (and no more than displayed) that is ~$40 a day in the test months; $10k per trade, ~$6 a day.
- **Verdict:** the imbalance predicts the close, but once the exit is realistic the edge survives only in a
  handful of very liquid ETFs, and it is small. Not worth building on without a longer history.

## Update, Dec 18: closing cross across 100 Nasdaq-listed securities (`research/cross_sample*.py`)

Data: `closing_cross_sample.zip`, the full ITCH feed 15:50:00–16:00:30 for 61 days (Feb 3 – Apr 30). 100 picks in
4 groups: 40 heavily traded stocks, 40 mid-size stocks, the 10 largest ETFs (including TLT, QQQ, IEF) and 10 random
ETFs. `cross_sample_scan.py` rebuilds each book from 15:50 (orders resting from before are unknown; stale crossed
levels are dropped). Against the full TLT book this matches 99.5% of seconds across 58 days (worst day 92%). The
Python scan took 43 min; a C++ version would take a few.

Trade: at the entry second, if there is an imbalance, cross the spread in its direction and exit at the close price.
Net of the half spread and the 0.30c fee, in bp, t over daily means.

- **The signal is real everywhere.** The imbalance sign predicts close vs mid 60–64% of the time at 15:58 and
  75–95% at 15:59:50, in every group.
- **Trading every imbalance at 15:58 doesn't hold up.** Heavy stocks: +0.7bp, but +1.5, +0.6, +0.2 by month. Mid-size
  stocks lose in every month (5bp spreads). ETFs are positive (+1.6 to +2.5bp), but there are only a few trades a day.
  Entering at 15:52–15:55 loses.
- **The persistent part is the last seconds, filtered.** At 15:59:50, trade only when the near indicative price is
  more than 5bp beyond the far touch + fee: +2.4bp per trade, t ≈ 6, positive on 81–86% of days in *each* month
  (Feb +2.3, Mar +2.0, Apr +2.6). It survives removing the best 3 days (+1.6) and month-end / quad-witching days.
  Every group is positive (heavy +2.5, top ETFs +3.6, mid +1.5). About 22 trades a day across 97 symbols. With the
  threshold at 10bp: +4.1bp in Mar–Apr.
- **The catch is the exit.** After 15:58 the only closing order allowed is IO, which only offsets the imbalance.
  Our exit does offset it (we bought with a buy imbalance and sell into it), but a sell IO is re-priced to the
  Nasdaq offer. It fills only when the close is at or above the offer, i.e. at or above what we paid (71% of
  trades, +5.2bp mean net of the fee). On the other 29% (−4.7bp mean at the close) the IO doesn't fill and we
  hold into the post-close market.
  The backtest assumes every exit fills at the close, so it is optimistic. What the stuck positions cost needs
  post-16:00 data.
- Size is untested: top-of-book depth at 15:59:50 limits how much can be bought.

## Update, Dec 17: closing auctions in the bond ETFs (`research/closing_cross_etfs.py`)

- **Only TLT, IEF and VGLT have a Nasdaq closing auction.** TMF, TBT, TLH, ZROZ, SPTL and EDV
  print a zero-share cross on Nasdaq and publish no closing imbalance there. They are listed
  elsewhere, so their closing auctions happen on another exchange and aren't in our data.
- **Auction sizes:** TLT's cross is about $357M a day and IEF's $29M. VGLT's is $1.3M, with an
  imbalance on only 7 days.
- **Trade tested:** at 15:58 (or 15:59), cross the spread in the direction of the imbalance,
  then get out at the closing price. One trade a day, net of the 0.30¢ taker fee.

  | | trades | mean ¢/share | t | days > 0 | without best 3 |
  |---|---|---|---|---|---|
  | TLT 15:58 | 41 | +2.29 | 1.9 | 56% | +0.73 |
  | TLT 15:59 | 40 | +1.43 | 1.9 | 65% | +0.54 |
  | IEF 15:58 | 25 | +0.58 | 1.3 | 64% | +0.11 |
  | VGLT 15:58 | 7 | −0.01 | — | 43% | — |

- **TLT is positive in each month at 15:58** (+1.9, +2.2, +2.9¢).
- **Most of the profit comes from the largest imbalances** (over 18% of paired shares: +5.9¢,
  against about +0.4¢ for the rest).
- **Month-ends matter a lot.** Feb 28 (+40¢) and Mar 31 (+17¢) are month-ends, when index
  rebalancing flows into the close; Apr 30 showed no imbalance at 15:58. Without those two days,
  TLT averages +0.96¢ at 15:58.
- **Order-entry rules** (Nasdaq Opening and Closing Cross FAQ, 2025; the rulebook is authoritative):
  - Market-on-close orders must arrive before 15:55.
  - Limit-on-close orders must arrive before 15:58. If one arrives after 15:55 with a limit more
    aggressive than the 15:50 or 15:55 reference price, Nasdaq re-prices it to the more aggressive
    of the two.
  - Imbalance-only orders can only offset the imbalance, are re-priced to the best bid or offer
    before the cross, and cannot be cancelled or modified.
  - No closing order can be cancelled or modified after 15:50.
  - So the 15:58 trade needs its exit sent just before 15:58 as a limit-on-close, whose fill
    depends on where it is re-priced. The 15:59 trade can exit only with an imbalance-only order.
    That order sells at the best offer or better, so it fills only when the close prints at or
    above the offer, which may leave unprofitable positions unfilled. The backtest assumes a
    guaranteed fill at the closing price, so it overstates both.
- **Verdict:** the most positive result in the project, but it rests on about 40 trades and two
  month-ends, and three months of data can't confirm it.

## Update, Dec 17: bond ETFs led by TLT (preliminary)

Data: `pcaps_nasdaq_more.zip` holds TMF, TBT, IEF, VGLT, TLH, ZROZ, SPTL, EDV and TLT on all
58 days. TLT in it is byte-identical to the main capture. Decoded by `pcap/decode_etfs.py`
(`<day>/etf/`); analysis in `research/etfs.py` and `research/etf_maker.py`.

- **Profile:** IEF, VGLT, SPTL and TMF have one-cent spreads almost all the time. TLH's
  averages 2¢, EDV's 13¢, ZROZ's 33¢, TBT's 9¢. Nasdaq volume is small next to TLT's $640M a
  day: IEF $128M, TMF $26M, VGLT $21M, and only $1–10M for the rest. One TLT tick is worth
  0.25 (SPTL) to 1.4 (TMF) ticks of the ETF.
- **Lag:** the ETFs follow TLT slowly. 40 µs after a TLT move, when we could act, under 4% of
  the 10 s response has happened (TMF 9%), so the lag is real and we'd be early. But the
  follow-through is only 0.1–0.35¢ per TLT tick.
- **Taker (TLT-led model, fitted on February, tested on March–April):** no ETF clears the
  round trip.
  - The tight-spread ETFs rarely show an edge big enough: about 0.2–2 qualifying seconds a day,
    and the results are noise.
  - The wide-spread ETFs lose the exit spread: −4 to −16¢ per trade.
- **Passive side of existing trades:** liquidity providers in IEF, VGLT, SPTL, TMF and TLH
  lose about 0.25–0.37¢ per share at 10 s before the rebate, the same adverse selection as
  in TLT. Excluding trades that came right after a TLT move doesn't fix them.
  - The exceptions are EDV and ZROZ, the wide-spread ones. Fills not preceded by a TLT move earn
    +0.57¢ (EDV) and +2.0¢ (ZROZ) per share at 10 s. Fills that follow a TLT move lose.
  - The volume is tiny: about $100 and $60 a day to all liquidity providers combined, and
    positive on only half to two-thirds of days.

## Update, Dec 17: final audit and remaining leads

**Audit** (`pcap/tests/check_accounting.py`, plus the existing checks):
- P&L and fees recomputed from the fill logs match the engine to 1e-9 $.
- Every taker fill is at a price the exchange book offered when the order arrived.
- SignalTaker's predictions match the Python features at send time on 99.35% of entries
  (no look-ahead).
- **One more fill rule tightened** (`strict_queue`, now the default): a fill at our own
  price needs no shares left ahead of us by our count. Before this, a few fills happened
  with shares still ahead, mostly from hidden executions (about a third of QueueMaker's
  hidden fills).
  - QueueMaker goes from −0.181 to −0.195¢/share; QueueProbe from −0.417 to −0.429¢.
    No conclusion changes.
  - The Python queue check mirrors the rule and matches the engine (697/697).

**Leads tested (March–April, fitted or tuned on February):**

| Lead | Result |
|---|---|
| Taker in, passive out (`research/hybrid.py`) | Worse: −0.29¢/share against −0.09¢ with the same entries and IOC exits. The resting exit takes one-tick wins while losers run to the stop. Best February IOC setting: +$8 over 39 days, negative without the 3 best days and in April. |
| Trade flow: ZB aggressor volume, TLT executions (`research/trades.py`) | Nothing: test R² 0.0958 → 0.0960. The most confident entries still lose (−0.3 to −0.9¢ against the 1.1¢ needed). |
| Closing cross: Nasdaq NOII imbalance (`research/closing_cross.py`) | Data exists (NOII every 10 s from 15:50, every second from 15:55; cross about 4M shares). At 15:58, corr(imbalance / paired, close − mid) = +0.39, but the direction is right on only 63% of the 41 days with an imbalance (17 days show none at 15:58; an earlier count of 45% wrongly scored those as misses). With 58 observations it's unproven. The move is large (median 3.5¢), so it's worth a longer history. |

## Update, Dec 17: QueueMaker, and a passive-fill bug that inflated earlier results

Scripts: `pcap/run_queue.py`, `pcap/tests/check_queue_maker.py`; logs:
`pcap/results/queue_log.txt`, plus the corrected `fill_study_log.txt` and
`run_pcap_log.txt`.

**The strategy (`QueueMaker`, strategy=3 in `backtest.cpp`):**
- On every update it scores the fill-value model from the fill study for a resting order on
  each side: what a fill right now would be worth (10 s markout + rebate).
- When flat, it joins the touch on either side when the value is above `join_thr`, and
  cancels when it drops to `cancel_thr` or below.
- In a position, it rests a passive exit while the value is above `exit_thr`, and crosses
  out after `exit_cross_after_s`.
- Models and thresholds were all fitted or tuned on February only (36 settings), then run
  once on March–April.
- Its C++ model values match an independent Python computation on 99.9% of orders (to 1e-6).

**Bug found: priced executions.**
- Nasdaq's 'C' message (Order Executed With Price) is almost always (7,474 of 7,481 on three
  days) a trade at a price *other* than the order's displayed price: discretionary or
  price-improved orders.
- The engine treated it as a trade at the displayed price, so an order behind us trading
  that way looked like proof that our queue had cleared, and it filled us.
- These phantom fills were very profitable, because the real trade happened at a better
  price. They made a first QueueMaker run look like +$8,000 over the test months, positive
  every day.
- Spotted because about a third of the "good" fills happened while our accounting still had
  more than 1,000 shares ahead of us, which strict price-time priority doesn't allow.
- Fixed: a 'C' at another price now fills us only if it traded through our price. The Python
  queue check (`tests/check_queue.py`) had copied the same rule, which is why it didn't catch
  this. It is now fixed independently and matches the engine again (700/700 fills).
- **Taker results (SignalTaker) are unaffected.** IOCs walk the book, which was always right.

**Second, smaller fix:** the `tob_*.bin` files stored timestamps as doubles, which only
resolve ~256 ns at today's epoch nanoseconds. They now store integers, and the TLT/ZB files
were rebuilt. The leader files (`tob_ub/zn/tn.bin`) still have the old ±128 ns rounding; that
doesn't matter at a 4 ms delay, but rebuild them before any timing-exact use.

**Corrected results (March–April test):**

| | Round trips/day | Net ¢/share | Net $ | Days > 0 |
|---|---|---|---|---|
| QueueMaker (settings tuned on Feb) | 124 | −0.18 | −1,744 | 3 of 39 |
| Naive: always join, never cancel | 439 | −0.54 | −11,653 | 0 of 39 |

- Every one of the 36 February settings lost money, as well.
- **The fill-value model does help.** It cuts the loss per share by two-thirds against naive
  quoting, in both months and in every volatility tercile. But it doesn't get to break-even:
  even the fills it keeps are worth about −0.03¢.
- Slower cancels make it worse (−0.24¢ at +1 ms, −0.26¢ at +4 ms).
- **Corrected fill study:** the average passive fill is −0.31¢ after the rebate (not −0.12¢).
  The cancel-side model still separates fills out of sample: kept −0.03¢ against cancelled
  −0.35¢, day-clustered t ≈ 6, better on 85% of days. But no group of fills is clearly
  positive any more.
- **Corrected QueueProbe:** −0.41¢/share (not −0.23¢). Entry markouts are about −0.46¢ within
  10 ms.

**Takeaway:**
- With an honest queue model, passive TLT quoting from this seat loses to adverse selection.
  The signals we have can reduce the damage but not overcome it.
- Ordinary passive fills are close to a coin flip on the spread. The losses come from the
  fills where our level gets swept.
- Getting to positive would probably need more than better prediction: faster cancels, or
  a better fee tier. Every run assumes a 0.20¢ rebate; Nasdaq's higher-volume tiers pay
  more, so check the current schedule before relying on that.

## Correction to the Dec 17 fill-study section below

That section's numbers came from the engine with the priced-execution bug. Corrected
values are in the update above and in `pcap/results/fill_study_log.txt`. The positive
"kept fills +0.47¢" and the "+0.88¢ with >5,000 shares left" findings were artefacts of
the bug. The same applies to the QueueProbe figures in the Dec 17 full-data section and
the Dec 14 section (−0.23¢ and −0.18¢; corrected −0.41¢).

## Update, Dec 17: more CME leaders for the taker (UB, ZN, TN; no fed funds)

Scripts: `pcap/decode_leaders.py`, `pcap/research/leaders.py`; log:
`pcap/results/leaders_log.txt`.

**Data:**
- The leaders are the front month of each contract, using the outright and implied book's
  top of book like ZB. Only 09:00–16:00 ET is kept, about 0.36 GB/day and 20 GB in all.
- Decision times are a uniform sample of 150k quote updates a day. February is train and
  March–April is test.
- Taker entry P&L includes the entry half-spread. A round trip needs more than about 1.1¢
  (0.30¢ fee in, plus about 0.80¢ to cross out).

**Out-of-sample R²** of the linear model:

| Model | 1 s, real 4 ms | 1 s, 0 ms | 10 s, real 4 ms | 10 s, 0 ms |
|---|---|---|---|---|
| TLT's own book | 0.085 | 0.086 | 0.025 | 0.025 |
| + ZB (today's model) | 0.095 | 0.124 | 0.028 | 0.033 |
| + UB, ZN, TN | 0.099 | 0.139 | 0.028 | 0.035 |
| + agreement across the four | 0.104 | 0.145 | 0.029 | 0.037 |

**Findings:**
1. **The extra leaders do carry information, but most of it is gone within 4 ms.** With no
   delay they lift R² at 1 s from 0.124 to 0.145. At the real 4 ms they only add 0.095 →
   0.104. As with ZB alone, this is a race we lose from Carteret.
2. **At 1 s nothing passes the stop test.** Even the most confident entries earn well under
   1.1¢. The few rows that clear it are a handful of events, mostly on Apr 7.
3. **At 10 s, the most confident entries average about 2¢, but it's a few days.**
   - Entries with edge > 0.5 average +2.0¢ (ZB model and full model alike), and the
     TLT-only model does similarly. So this isn't coming from the new leaders.
   - Without the 3 best days every variant is negative (−0.3 to −0.4¢ at edge > 0.5).
   - Apr 7 (the Monday of the tariff crash) is in the top 3 every time, and Mar 7 and
     Mar 19 (payrolls and the Fed) often join it. Only 6–12 of 39 days clear 1.1¢.
   - It's the same "the signal pays in violent markets" pattern as before.
4. **Verdict: adding UB, ZN and TN doesn't rescue the taker at 4 ms.** The prediction
   problem isn't missing leaders. Whatever the futures know reaches faster traders first,
   and what's left over is mostly TLT's own book.
5. **Bug found and fixed along the way:** a single file read over 2 GB fails silently on
   Windows. The engine's reader now reads in chunks and fails loudly on a short read.
   Every existing `cme.bin` is under 2 GB (the largest, Apr 7, is 1.79 GB), so earlier
   results weren't affected.

## Update, Dec 17: fill study — can we tell which passive fills will be picked off? (numbers superseded; see correction above)

Script: `pcap/research/fill_study.py`; log: `pcap/results/fill_study_log.txt`.

**Setup:**
- QueueProbe joins the touch with 100 shares (post-only) and cancels after 30 s. It was run
  with 6 start offsets: 118k entry orders and 72k fills over 58 days.
- Probes are timed by the clock and ignore the market, so the sample of moments is unbiased.
- February is train (bucket edges, fits); March–April is test.
- Value of a fill = its 10 s markout + the 0.20¢ rebate, before exit costs.
- t-stats are clustered by day, because the offsets overlap.

**Findings:**
1. **The average fill is slightly negative.** Value is −0.12¢/share after the rebate, and
   61% of orders fill. The loss is concentrated in fills where the level was swept past us:
   - Through-fills: 15% of fills, −0.99¢.
   - Hidden executions: 7% of fills, −0.14¢.
   - Ordinary fills, where the queue ahead of us ran out: +0.04¢.
2. **When to join barely matters.** At join time, the signal, TLT imbalance and queue size
   ahead do move the value of a fill, from −0.25¢ to +0.02¢. But they mostly do it by
   lowering the fill rate.
   - Per order the best case is about 0¢. The join model's out-of-sample correlation is 0.05.
   - Joining behind a longer queue gives better fills but fewer of them.
3. **When to cancel matters a lot, and it holds out of sample.** The state of the book just
   before a fill separates good fills from bad. Measured at the last moment a cancel could
   still beat the fill (fill time − order latency):
   - **Model:** a linear model fitted on February, scored on March–April. Realised value by
     predicted decile runs from −0.96¢ (worst) to +1.05¢ (best).
   - **Rule:** with the threshold fixed at 0 in advance, "cancel if the predicted fill value
     is ≤ 0" would cancel 78% of fills. The kept fills average **+0.47¢** and the cancelled
     ones −0.29¢.
   - **Robustness:** this holds on all 39 test days, in both months (+0.79¢ difference in
     each), and in every volatility tercile (calm +0.80, mid +0.84, volatile +0.72). It also
     holds without the 3 best or 3 worst days, with a day-clustered t of about 20.
4. **It's TLT's own book, not ZB, so it isn't a race from Aurora.**
   - The TLT-book features alone do about as well: kept fills +0.40¢ against +0.47¢ for all
     features.
   - ZB alone is weaker. Still, half of all fills come right after ZB moved against us as
     seen through the 4 ms delay, and those average −0.30¢.
   - The strongest single feature is the size left at our price. Value is −0.69¢ when our
     price is no longer the touch, and +0.88¢ with more than 5,000 shares left.
   - Measured 10 ms before the last chance, the separation is still there: kept fills
     +0.25¢ against −0.29¢.
5. **What this doesn't show yet.** It looks only at fills, and leaves out three costs:
   - A cancel gives up our place in the queue, including for orders that wouldn't have
     filled at that moment.
   - A cancel can lose the race against the sweep.
   - Getting out costs money. Exits weren't modelled; value is just the 10 s markout plus
     the rebate.

   The queue model is also optimistic: when we join, we assume we're behind exactly the
   displayed size, and that hidden orders never jump ahead of us.

**Next:** a queue-aware passive strategy in the engine.
- Join the touch, and track our place in the queue and the size behind us.
- On every TLT update, score the fill-value model (fitted on February). Cancel when it's
  ≤ 0, and rejoin when it turns positive.
- Exit with the same logic, crossing only as a last resort.
- Judge it on round-trip P&L on March–April: per month, per volatility tercile, and
  without the best days.

## Update, Dec 17: full Feb–Apr 2025 pcaps (58 days)

Train is February (19 days); test is March–April (39 days). The numbers are in
`pcap/results/run_pcap_log.txt`; the Dec 14 section below used only 14 February days.

**Data:**
- The full zips contain the old February ones byte for byte (same size and CRC), so the
  old zips were deleted. 5 February days the old CME zip lacked are now in, and they also
  match the old CSVs: TLT 100%, ZB 98.8%.
- These days are excluded:
  - Apr 8–9: no CME pcap.
  - Apr 18, Good Friday: Nasdaq was closed.
  - Apr 4: the CME capture stops at 06:10 ET. `pcapbt.days()` now drops any day whose
    capture leaves a gap of more than 5 minutes in the regular session.
- The front month is ZBH5 to Feb 26 and ZBM5 from Feb 27. Daylight saving (Mar 9) is
  handled.

**Results:**
1. **The clock finding holds.** With ZB on capture time, out-of-sample R² is 0.138,
   against 0.164 on TransactTime. The 10 ms ZB coefficient is 0.40, against 0.67.
2. **The ZB signal is still mostly a latency race.** At entry_edge 0, the 1 s entry markout
   falls from +0.37¢ with no delay to +0.12¢ at 4 ms and +0.02¢ at 10 ms. Net is −0.20¢/share
   at 4 ms.
3. **Higher thresholds look positive out of sample, but it's fragile.** On the capture clock
   at 4 ms:

   | entry_edge | Shares | Net ¢/share | Net $ |
   |---|---|---|---|
   | 0.2 | 40k | +0.89 | +356 |
   | 0.3 | 19k | +1.76 | +329 |

   The profit is concentrated in a few days, mostly Apr 10–11 (just after the tariff
   pause, +195 and +127) and Mar 5. Without the 3 best days both are negative, and only
   20 of 39 (0.2) and 14 of 39 (0.3) days are positive. Read it as "the signal pays in
   violent markets," not as an edge yet. It is worth a closer look: a volatility filter, or
   per-regime sizing.
4. **The engines still agree on all 19 February days.** At entry_edge 0.1 on the
   TransactTime clock, the top-of-book engine gives −0.191¢/share and the pcap engine
   −0.197¢.
5. **Passive orders are still adversely selected, and more so in April.** QueueProbe over
   58 days:
   - 11,950 entry fills. Median queue ahead when joining was 3,300 shares; median time to
     fill was 7.4 s.
   - The 10 ms markout was −0.32¢.
   - Net was −0.23¢/share: Feb −0.20, Mar −0.23, Apr −0.26.
6. **The queue model still checks out.** The Python ITCH replay matches all 736 passive
   fills on Mar 10, Apr 7 and Apr 30.

## Update, Dec 14: pcap data, and a correction to everything below

The raw pcaps (CME MDP 3.0 and Nasdaq ITCH) are decoded and have their own backtester; see
README.md. 14 days have both feeds: the CME pcaps are missing Feb 18, 24, 25, 27 and 28.
Train is Feb 3–10 (6 days), test is Feb 11–26 (8 days). Numbers are from
`pcap/results/run_pcap_log.txt`.

1. **The books rebuilt from the pcaps match the old CSVs.** TLT matches 100% and ZB 99.1%
   (`pcap/validate_tob.py`). The old CSV timestamps carry about 100 ns of noise, so the check
   allows ±5 µs. The CSVs combined ZB's outright and implied books; outright-only matches
   only 3%.
2. **The old ZB timestamps leaked the future.** The CSVs stamp ZB with CME's TransactTime.
   One large aggressive order at CME produces a train of messages that all carry the
   same TransactTime but go out over several milliseconds (up to ~150 ms). Stamped
   that way, the whole ZB move looks instant, so the strategy appears to know about the
   later messages before they were published. With ZB stamped by when CME actually sent it
   (capture in Aurora, ~12 µs after sending):
   - The model's out-of-sample R² falls from 0.169 to 0.138. The 10 ms ZB coefficient
     falls from 0.78 to 0.46, and the 1 s one from 0.18 to 0.06.
   - SignalTaker's 1 s entry markouts drop from +0.08…+0.21¢ to −0.83…+0.03¢.
   - **Most of the "real out-of-sample edge" in lesson 7 and the results table below
     came from this.**
3. **On the real clock, the ZB signal is a race we'd lose.** With the 4 ms microwave
   delay, entries make +0.03¢ after 1 s. They'd make +0.25¢ with no delay, which isn't
   physically possible from New Jersey. TLT's own book still carries most of the
   prediction.
4. **The two engines agree.** On the same clock and coefficients, the top-of-book engine
   and the pcap engine give 2,913 vs 3,057 orders, −0.236 vs −0.228¢/share net, and
   identical markouts. The pcap engine adds depth for IOCs, exact timing and passive
   orders on top of that.
5. **Passive orders face heavy adverse selection** (QueueProbe: join the touch with 100
   shares, exit passively):
   - Median queue ahead when joining was 4,400 shares; median time to fill was 8 s.
   - Fills start +0.22¢ against the mid at the moment of the fill, but the mid has already
     moved; within 10 ms they're −0.28¢.
   - Round trips lose 0.26¢/share before the 0.20¢ rebate, and 0.18¢ after.
   - Making markets blindly doesn't work either. A passive strategy needs the signal to
     decide when to stand in the queue.
6. The queue model's fills are checked by an independent Python replay of ITCH
   (`pcap/tests/check_queue.py`), and every fill time matches.

---

# Top-of-book phase (Dec 9)

Data: Feb 2025, 19 days with both CME and Nasdaq. Front-month ZB (ZBH5, then ZBM5 from
Feb 27) and TLT top of book. Days 1–6 (Feb 3–10) are **train**, days 7–19 (Feb 11–28) are
**test**. All P&L assumes 100-share clips, a $0.0030/share taker fee plus the SEC fee on
sales, and a 4 ms CME→Nasdaq feed delay unless stated otherwise. **Everything in this
section used CME TransactTime for ZB and is optimistic (see the update above).**

## Results so far (test days)

| Strategy | Shares | Gross ¢/sh | Net ¢/sh | Net $ | 1 s entry markout |
|---|---|---|---|---|---|
| `LinearLeadLagTaker`: fair = β·ZB + EWMA offset, 1¢ edge | 1,180k | −0.13 | −0.55 | −6,520 | −0.24¢ |
| `LinearSignalTaker`: fitted 1 s model, entry 0.3 / exit 0.5 ticks | 39k | +0.08 | −0.35 | −139 | **+0.33¢** |
| same, without the ZB terms (TLT book only) | 4k | −1.90 | −2.42 | −96 | |

Neither makes money after fees. The upgraded strategy's entries do have edge out of
sample: they're up 0.33¢ against the mid after 1 s and 0.36¢ after 10 s. But that's about
equal to the fee, and paying the spread again to get out uses it up.

Reproduce with `python tob/run_zb_tlt.py` (original strategy) and `python tob/run_signal.py`
(upgraded strategy). Logs and charts are in `tob/results/`.

## Lessons: data

1. **CME timestamps aren't monotonic.** About 0.2% of ZB rows carry a transact time
   earlier than the row before them, by up to ~150 ms. The rows are in the right order
   (sizes count down steadily); some are just stamped with an older time, apparently that
   of an earlier order event. Sorting by timestamp reorders them and gives a wrong book.
   Fix (in `tob/backtester/data.py`): keep file order and use the running max of the
   timestamp. `notebooks/explore_tlt_vs_futures.ipynb` still uses the raw times. The pcap
   backtester avoids the problem by using packet capture times.
2. **Many updates share a timestamp** (one packet). A strategy should decide once per
   packet, not on a half-applied book. The C++ engine sets `ctx.burst_end` for this, and
   `LinearSignalTaker` only decides when it is true.
3. **83% of ZB mid changes are half-tick moves**: one side of the book empties and the
   spread widens to 2 ticks, then refills. They aren't real price moves. The
   size-weighted ZB price (microprice) is a better input than the mid.

## Lessons: strategy

4. **β describes the 60 s relationship, not the tick-by-tick one.** β = 0.83 TLT $ per ZB
   point (60 s grid, R² 0.78) says one ZB tick is worth 2.6¢ in TLT. In reality, TLT moves
   only ~0.1–0.17¢ in the ZB direction within 1 s of a ZB mid change. A fair value of
   β·ΔZB vastly overstates the short-term move.
5. **A 99.5% fill rate was the warning sign.** If TLT almost never moves away before our
   order arrives, we aren't picking off stale quotes. We're trading on noise in the
   TLT−β·ZB gap. With an edge below one ZB tick, the old strategy fired ~900 times a day
   on that noise.
6. **TLT's own book is the strongest single predictor**: imbalance at the best prices,
   plus an extra term when the spread is wider than 1¢. Taking when the side we'd take is
   thin (≤500 shares) or the book leans our way had positive markouts, while the plain ZB
   signal didn't.
7. **ZB still adds real information on top of TLT's book.** In the fitted model, the
   10 ms ZB microprice move has the largest coefficient (0.74 TLT ticks per ZB tick), and
   the model without the ZB terms does far worse on test (−2.4¢/sh). The value is in
   combining ZB with TLT's book, not in ZB alone.
8. **A good prediction is necessary but not enough as a pure taker.** Each round trip
   pays the full spread (~1¢) plus two fees (0.6¢). The model's strongest entries make
   ~0.3–0.5¢ out of sample, so a taker-in, taker-out strategy needs the exit itself to be
   a signal trade (that's why `exit_edge = 0.5`, effectively "only flip on a strong
   opposite signal", won on train). Even then, gross is only +0.08¢/sh on test.
9. **Fills are adversely selected.** The fill rate fell to 83% for the signal strategy.
   When the signal is right, TLT often moves before the order arrives, so the orders that
   miss are disproportionately the good ones.
10. **The edge lasts about a millisecond.** Test net is +0.16¢/sh with no feed delay,
    break-even at 1 ms, −0.35 at 4 ms, −0.69 at 10 ms. The ~4 ms Aurora→Carteret delay is
    close to the speed-of-light limit, so the 0–1 ms results aren't achievable from New
    Jersey. Anyone faster already takes this edge.
11. **Train → test drop is large** (+0.24 → −0.35¢/sh net). The train grid's best cells
    rest on 4–30k shares and a few hundred trades, so threshold choices are noisy. Tune
    only on train and evaluate on test once; don't re-tune on test.
12. **Holding longer doesn't help.** Markouts flatten after ~10 s (old strategy negative
    at every horizon; signal entries ~+0.35¢ from 1 s to 60 s). There's no slow drift to
    capture once the short-term move is done.

## Lessons: backtester

- The Python engine and the C++ engine (`tob/cpp/backtest.cpp`) give identical fills for
  `LinearLeadLagTaker`, in both feed modes. `LinearSignalTaker` exists only in C++; its
  signal is checked against the Python research features (`tob/research/signal_regression.py`)
  at every order and matches to 1e-9 ticks (`check_signal` in `run_signal.py`).
- The C++ engine runs configs on all cores. The 60-config every-update grid over 6 days
  takes ~11 s (it took 127 s single-threaded with binary-search lookbacks).
- The fill model is optimistic: no market impact, and we never lose a race to a taker at
  the same nanosecond. At 100-share clips against ~5k shares at TLT's best prices, this
  matters less than latency and fees, but it gets worse with size.

## Where to go next (still ZB + TLT only; written Dec 9, revised Dec 14)

- **Passive orders guided by the signal.** The pcap engine now has the queue-position fill
  model this needed. On the real clock the taker signal barely covers the spread, and blind
  passive quoting is adversely selected (update, point 5). The open question is whether the
  signal can pick *when* to stand in the queue, and when to cancel before getting picked
  off.
- **Trades as features.** The pcaps carry CME trades with the aggressor side and ITCH
  executions, which the top-of-book data lacked. The engine already exposes the last ZB
  trade to strategies.
- **Fee tier.** Taker fees below 0.30¢ help, but on the real clock they don't make the
  taker strategy positive.
- **Model refinements:** queue depletion (rate of change of TLT size at the best prices),
  separate models for 1¢ and wider TLT spreads, refitting the model daily.
- Then, later: UB/TN as leaders (in the exploration notebook UB had the highest
  correlation with TLT and the shortest lead). Adding them means adding them to
  `CME_ASSETS` in `pcap/decode.py` and re-decoding (~5 min).
