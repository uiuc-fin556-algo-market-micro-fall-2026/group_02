# Futures Signals and Closing Auctions on NASDAQ

**FIN 556 Algorithmic Market Microstructures, Group Project**
Elliot Gengler (MSFE), Arnav Aggarwal (MSFE), and Alberto Munoz (MSFE)
University of Illinois Urbana-Champaign, December 2026

## Abstract

Can signals from futures be used to trade on NASDAQ for a basis trade? We extracted data from CME and NASDAQ for 58
trading days from February-April 2025 and tested whether we could use CME treasury futures to profitably trade TLT
on NASDAQ. We found that once the 4 ms speed of light limit from Aurora, IL to New Jersey is taken into account, we can't.
We found that most of the information from futures had already been taken into account by the time that information reached
New Jersey. What remained was too small to overcome fees and spread. Passive quoting to account for the spread also failed
due to adverse selection.

Can the NASDAQ closing auction's published imbalance predict the closing price well enough to trade? Using the same 58 trading
days, we were able to predict the close across 100 NASDAQ-listed securities, but once accounting for the cost of exiting
the position, only a small edge was retained for very liquid ETFs.

---

| Name | About | Contact |
|---|---|---|
| **Elliot Gengler** | Elliot Gengler is pursuing a Master of Science in Financial Engineering at the University of Illinois at Urbana-Champaign. Expert at agentic coding and financial engineer, he excels at researching and modeling financial series data, and applying these models to trading decisions. | [LinkedIn](https://www.linkedin.com/in/elliot-gengler-8020a4289/)|
| **Arnav Aggarwal** | Arnav Aggarwal is pursuing a Master of Science in Financial Engineering at the University of Illinois at Urbana-Champaign. Having extensive experience in predictive modeling of credit spreads, he is interested in modeling and projections of spreads and losses when applied to market strategies. | [LinkedIn](https://www.linkedin.com/in/arnav-aggarwal-8a7ba923a/) |
| **Alberto Munoz** | Alberto Munoz is pursuing a Master of Science in Financial Engineering at the University of Illinois at Urbana-Champaign. Having experience as a software engineer and in computational cosmology, he is interested in the applications of software to financial problems. | [LinkedIn](https://www.linkedin.com/in/amunoz-sde)|

---

## Contents
1. [Questions](#1-Questions)
2. [From PCAPS to Order Books](#2-From-PCAPS-to-Order-Books)
3. [Can CME Treasury futures be used to trade TLT?](#3-Can-CME-Treasury-futures-be-used-to-trade-TLT)
4. [Does closing auction imbalance predict the closing price?](#4-Does-closing-auction-imbalance-predict-the-closing-price)
5. [How much edge do we get?](#5-how-much-edge-do-we-get)
6. [Conclusion](#6-conclusion)

---

## 1. Questions

Because futures markets are (were) open more frequently than cash markets, they often move before cash markets do, and react
to news and data faster. The discrepancy between cash and futures exchanges inspires the so-called 'Treasury basis trade',
where typically traders take a long position in Treasuries while shorting the futures on Treasuries (or vice versa), benefitting from the
pricing imbalance between the two. These strategies are theoretically market-neutral and are often used by large hedge funds.
Observing this, we wanted to test whether we could benefit from these small prices discrepancies between cash and futures
markets by exploiting timing. The idea was to observe futures price movements and orders, and use this order data to trade
cash markets, which typically moved later. If we knew the futures dropped, we expect the cash markets to follow, and if we
place orders before the market reflects data, we can benefit from the information edge. Thus, the question:

**Can CME Treasury futures, seen in New Jersey about 4 ms after they print in Aurora, be used to trade TLT (or other bond ETFs) on Nasdaq profitably?**

In answering this question, we found during our exploration that auctions on NASDAQ moved differently than other time periods.
More precisely, we saw that NASDAQ auction prices responded to the published imbalance before the auction, and so decided
to test whether this information was useful. Thus, the second question:

**Does the Nasdaq closing auction's published imbalance predict the closing price well enough to trade?**

We will first discuss our data extraction process for both strategies, and then discuss how we tested them.

---

## 2. From PCAPS to Order Books

We received UDP packet capture (PCAP) data from DataBento corresponding to NASDAQ's TotalView-ITCH 5.0 feed, and CME's MDP 3.0 feed from February 3 to April 30 2025. We used this order data to reconstruct the order book for a subset of assets, using the timestamps on the order changes  On NASDAQ, we focused on `TLT` data, while on CME, we focused on a basket of 22 Treasury and Fed funds-based futures. We initially reconstructed the top-of-book (ToB) only, meaning we only got the best bid and ask, with their respective sizes from the orders, due to data storage constraints. We split the filtered data by trading day, and we excluded the data for April 4, 8 and 9 due to incomplete or unavailable data on CME.

---

## 3. Can CME Treasury futures be used to trade TLT?

### 3.1 The plan
To illustrate the intended strategy, let's look at some trading data from March 10, 2025.

![Timing Example](/pcap/plots/4_microscope.png)

Here, the above plot illustrates the best bid and ask prices of ZBM5, a futures contract on Treasuries. The plot below illustrates the best bid and ask prices of TLT, which is on NASDAQ.
As alluded to earlier we often see futures moving faster than the cash markets, and so we line up the plots so that 0.0 represents the time of the adjustment on ZBM5.
We can see that NASDAQ adjusts about 2.5 ms after that, too short for our 4 ms light-speed window. However, the adjustment isn't completed in one step,
so NASDAQ adjusts again shortly thereafter. What we intend to do is have our orders filled during this adjustment period by using the futures data to predict the movement on TLT, and capture some of the spread on the round-trip.

### 3.1 How fast does NASDAQ move?

Once we decoded the PCAP data, we decided to review how fast NASDAQ reacted after adjustments in CME. We found that NASDAQ reacted faster than our 4 ms window between Aurora, IL and New Jersey.

![TLT vs ZB](/pcap/plots/1_race.png)

As we can see in the figure above 24% of the adjustment has already happened by the time we can react to the data reaching New Jersey in NASDAQ.
This is likely due to the fact that we are only considering one source of data, namely CME futures, but if shockingly there is more to the world
than merely Aurora, IL and New Jersey. Since there are multiple sources of information that we don't account for that are within that 4 ms
radius of New Jersey, NASDAQ reacts before the CME data has a chance to reach it. If we account for internal delays, the results become even worse; by 10 ms, 51% of the change from information is already gone.
The plot above represents a 0.17¢ change in TLT over 10 seconds, of which we'd theoretically be able to capture up to 0.13¢ per share. The net fees + spread on a round trip would be 1.1¢. This means we might be able to make money on large orders.

### 3.2 Predicting TLT moves on CME Futures

We decided to predict TLT movements based on the top-of-book data from both exchanges, and evaluate how well we would be able to predict the next move. Our results are displayed below.

![predictions_bad](/pcap/plots/2_hurdle.png)

As can be observed, the predictions work well enough, but the 4 ms delay in our reaction, as well as the spread and fees make it so that overall we expect that our strategy will be unable to turn a profit in most cases.
We're unable to benefit from our prediction of the TLT price movement.

### Aside: Passive quoting

To try to limit the exposure to the spread, and so reduce the cost of a round trip, we briefly considered passive quoting. Passive quoting is where we allow an order to rest in the order book before it is filled, in the hopes that we
lock in the price we enter and exit a position at. However, this suffered from adverse selection. In practice, resting orders often get filled at the worst possible times. If you are resting an order to buy,
it will only trigger if the asking price reaches at or below your bid price. If you are resting a sale, it triggers when the price reaches at or above your asking price. The only way you benefit from this arrangement
is if the price movement essentially "bounces off" your buy or sell, where your order gets filled and immediately the price action reverses. This is extremely rare. What is more often is that a resting buy enters a position as it is falling
and a resting sale exits a position when the price is rising. The trader loses on each leg of the trip. Even accounting for a maker rebate, more money is lost than made this way, as seen when we tested this for this strategy.

![passive_quoting](/pcap/plots/5_adverse_selection.png)

Thus, we abandoned this idea and just tested the P&L of the strategy with no passive quoting. We found that over the 58 trading days reviewed, this strategy had a cumulative P&L of \$308 out of a \$100,000 initial investment. Additionally,
the entirety of this profit came from three high-volatility days within the trading data. If these days are not included, the strategy has a cumulative P&L of -$141.
This can be seen in the figure below.

![three best days](/pcap/plots/3_days.png)

Given the high reliance of this strategy on volatility to make returns, it is a very risky strategy that overall is expected to make a loss. We decided then that we should look at other strategies that provided
a more reliable source of returns.

In examining the market data, we found that lots of price movement occurred around the auctions in NASDAQ, which indicated that there might be something interesting worth looking into.
This led us to our next strategy.

---

## 4. Does closing auction imbalance predict the closing price?

When we observed some abnormally large price movements close to the closing auction prices, we decided to look a bit closer.
We decided to regress the closing price on the auction imbalance published by NASDAQ 10 seconds before the auction, which was well within our reaction window.
We found that there is a correlation between the imbalance and the closing price, with the price increasing 0.15¢ per 1% imbalance. A 1% imbalance means there are 1% more buyers than sellers in the auction.
The regression can be seen below.

![closing_cross](/pcap/plots/7_closing_cross.png)

### 4.1 Predictiveness of Imbalance

This gave us an idea. If we can participate in the auction using our predicted closing price, we can enter positions before the auction and make a profit if they get filled at our predicted closing price.
After seeing the data in TLT, we decided to check this finding for other assets, so we expanded our scope to 100 other NASDAQ listed securities.
Across assets, we found that imbalance and the direction of the closing price increase in correlation up to 10 seconds before the closing auction.
Below, you can see how the imbalance becomes a better predictor over time, eventually generating enough information to cover the cost of the spread in the last few seconds before the auction.
![cross_timing](/pcap/plots/8_cross_timing.png)

### 4.2 P&L on Trading the Closing Cross

To further test this, we wanted to know what threshold prediction is enough to enter into this trade with. If we trade on every predicted imbalance,
we actually don't turn a consistent profit over the window of time tested, but rather make a small loss. Once we restricted trades to when we predicted having
an edge over 5 bps, we saw a steady profit over time. If we assumed that our exits filled at the close, we were able to generate \$3,105 profit over 1,324 trades of \$10,000 each, a tidy 3.1% return.
The behavior of returns and consistency can be seen in the figure below.

![cross_days](/pcap/plots/9_cross_days.png)

### 4.3 A Catch on Exiting

**What's the catch?** This is the question that jumps to mind considering the consistency of the results found. We examined these results closer, and found a wrinkle in or assumptions.
The initial evaluation assumes that are exits from the position are filled by close, meaning that we assume that after the closing auction is over, we don't have any pending trades or exposure.
This turns out to be a rather unreasonable assumption, as by the very nature of the auction sometimes we will not have our orders filled in time.
This introduces risk, as orders that are unfilled after the auction must trade after-hours, where there is significantly more limited liquidity. Due to the limited liquidity,
this widens the spreads to around 34 bps for large stocks, and even more for smaller ones. This completely wipes out any edge we might hope to have. We can see the difference in returns
when filled at auction vs after close in the plot below.

![cross_exit](/pcap/plots/10_cross_exit.png)

We can see that for stuck trades, there was an average loss of -4.7 bps, while for exits that were filled during the auction have an average profit of 5.2 bps.
This suggests we should mitigate the risk of being unable to exit the position by close. Since the auction cannot be directly controlled, the way to do this is to restrict this strategy
to stocks or assets that maintain very tight spreads after close. This in ensures that the strategy is not as punished by the spread, and reduces the overall risk of large losses.
We selected 6 ETFs that had a post-close spread of ≤ 3 bps for the month of February. These were IBIT, IEF, QQQ, SHY, TLT, and TQQQ. Restricting the strategy to these tickers ensured that it stayed profitable,
especially when compared to other mixes of ETFs. The comparison between these can be found below.

![cross_real_exit](/pcap/plots/11_cross_real_exit.png)

---

## 5. How much edge do we get?

With our finalized strategy, we made +3.2 bps on average per trade, with trades up to \$100,000. This works out to about $40 per trading day. This is not practical or efficient in any sense,
but perhaps in refining the strategy and using the imbalance data more efficiently we might be able to get a more significant edge. As it is, it is not worth building on due to the low return.
We need a larger sample of tests to confirm this edge or to disprove it, as we only had 76 test trades available made, not enough to validate our hypothesis or invalidate.
A possible way out might be to rest orders in the order book after close to avoid crossing the spread and incurring that cost, potentially also salvaging some of the higher profitability of the strategy, but this is untested.

---

## 6. Conclusion

Overall, we tested two strategies, and found mostly mixed results.

The first strategy was a timing-based strategy attempting to trade on knowledge from different exchanges to make market-neutral strategy. We found that overall this strategy was unsuccessful, only turning a tiny profit that was highly reliant on a handful of very good days, indicative of unpredictable, risky returns. Given the constraints of the problem, it is simply not sufficient to trade on futures data by itself.

The second strategy was a closing auction-based strategy attempting to trade on imbalances for the closing auction on NASDAQ. We found this strategy to be somewhat successful, but once we accounted for difficulties in exiting positions should we lose the auction, the gains vanish and adjustments need to be made that reduce the quality of the strategy. Regardless, it shows some promise so further testing is required to confirm or kill this strategy.

### Note
Most of the code in this project was written with the help of Claude, Anthropic's AI assistant, used through Claude Code. This report was written and verified by hand.
