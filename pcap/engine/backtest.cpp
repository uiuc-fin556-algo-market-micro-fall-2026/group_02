// Event-driven backtester on decoded pcaps (pcap/decode.py): CME ZB market-by-price book
// and the full Nasdaq TLT order book, with queue-position fills for passive orders.
//
//   backtest tob <day_dir> <front_security_id>
//       Dumps top of book (for validation against the old top-of-book CSVs):
//         tob_tlt.bin        TLT, after every ITCH message that changes the top
//         tob_zb.bin         ZB front month, outright + implied combined
//         tob_zb_out.bin     ZB front month, outright levels only
//       Format: int64 n, then t_exchange[n] i64, t_capture[n] i64, bid[n] f64, ask[n] f64,
//       bsz[n] i64, asz[n] i64.
//   backtest run <data_dir> <configs.csv> <out_dir> <day> [<day> ...]
//       <data_dir>/<day>/{cme.bin, itch.bin, engine_meta.txt}; writes <out_dir>/daily.csv,
//       <out_dir>/fills.csv. Configs: header-named columns (see Config / read_configs).
//
// Clocks. CME packets are captured in Aurora (~12 us after CME sends them); ITCH carries
// Nasdaq's own timestamps. The strategy sits in Carteret next to Nasdaq:
//   - a CME packet reaches it at capture time + cme_latency (microwave, ~4 ms)
//   - an ITCH message changes Nasdaq's book at its ITCH time, and reaches the strategy
//     nasdaq_feed_latency later
//   - orders and cancels reach Nasdaq order_latency after sending; reports come back
//     order_latency after the exchange event.
//
// Fills.
//   - Aggressive (IOC, or the marketable part of a limit): walk the exchange book in force on
//     arrival, level by level up to the limit, filling the displayed size. The replayed book is
//     not changed by our fills (no market impact).
//   - Passive: on arrival the order joins the back of the queue at its price. `ahead` = shares
//     displayed at that price then; it falls when an order that was ahead is executed,
//     cancelled, deleted or replaced. The order fills in full when (a) an order queued behind
//     it at the same price executes (the aggressor got past us), (b) an order at a worse price
//     on our side executes (the price was traded through), or (c) a hidden order at our price
//     or worse on our side executes (displayed orders have priority).

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <map>
#include <memory>
#include <queue>
#include <sstream>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

using i64 = int64_t; using u64 = uint64_t; using u32 = uint32_t; using u8 = uint8_t;
constexpr i64 NS = 1'000'000'000, MS = 1'000'000, US = 1'000;
constexpr i64 PX_NULL = INT64_MAX;

#pragma pack(push, 1)
struct CmeRec {
    i64 cap_ts, sending_ts, transact_ts, price;
    int32_t size, security_id; u32 rpt_seq, msg_seq; int32_t num_orders;
    u8 kind, action, level, entry_type, aggressor, end_of_event, pad[6];
};
struct ItchRec {
    i64 ts, cap_ts; u64 ref, new_ref; u32 shares, price;
    u8 type, side, aux, pad[5];
};
#pragma pack(pop)

template <class T> static std::vector<T> read_records(const std::string& path) {
    std::ifstream f(path, std::ios::binary | std::ios::ate);
    if (!f) { std::cerr << "cannot open " << path << "\n"; std::exit(1); }
    size_t n = size_t(f.tellg()) / sizeof(T);
    std::vector<T> v(n);
    f.seekg(0);
    // read in chunks: a single read over 2 GB fails on Windows
    char* p = reinterpret_cast<char*>(v.data());
    size_t left = n * sizeof(T);
    while (left) {
        size_t k = std::min<size_t>(left, size_t(1) << 28);
        f.read(p, std::streamsize(k));
        if (size_t(f.gcount()) != k) { std::cerr << "short read on " << path << "\n"; std::exit(1); }
        p += k; left -= k;
    }
    return v;
}

// =============================================================== CME market-by-price book
struct Level { i64 px = PX_NULL; int32_t qty = 0, orders = 0; };

struct MbpSide {
    int depth;
    Level lv[10];
    explicit MbpSide(int d = 10) : depth(d) {}
    void clear() { for (auto& l : lv) l = Level{}; }
    void apply(u8 action, int level, const Level& x) {
        int i = level - 1;
        if (i < 0 || i >= depth) { if (action == 3) clear(); return; }
        switch (action) {
            case 0:  // new: insert, shift down
                for (int k = depth - 1; k > i; --k) lv[k] = lv[k - 1];
                lv[i] = x; break;
            case 1: case 5: lv[i] = x; break;            // change, overlay
            case 2:  // delete: shift up
                for (int k = i; k < depth - 1; ++k) lv[k] = lv[k + 1];
                lv[depth - 1] = Level{}; break;
            case 3: clear(); break;                     // delete thru: whole side
            case 4: {                                   // delete from: top `level` levels
                int n = std::min(level, depth);
                for (int k = 0; k < depth; ++k) lv[k] = (k + n < depth) ? lv[k + n] : Level{};
                break;
            }
        }
    }
};

struct MbpBook {
    MbpSide bid{10}, ask{10}, ibid{2}, iask{2};
    void clear() { bid.clear(); ask.clear(); ibid.clear(); iask.clear(); }
    void apply(const CmeRec& r) {
        Level x{r.price, r.size == INT32_MAX ? 0 : r.size, r.num_orders == INT32_MAX ? 0 : r.num_orders};
        switch (r.entry_type) {
            case '0': bid.apply(r.action, r.level, x); break;
            case '1': ask.apply(r.action, r.level, x); break;
            case 'E': ibid.apply(r.action, r.level, x); break;
            case 'F': iask.apply(r.action, r.level, x); break;
        }
    }
    // Best price and size, outright and implied combined (implied=false: outright only)
    Level best(bool is_bid, bool implied = true) const {
        const Level& o = is_bid ? bid.lv[0] : ask.lv[0];
        if (!implied) return o;
        const Level& m = is_bid ? ibid.lv[0] : iask.lv[0];
        if (m.px == PX_NULL || m.qty <= 0) return o;
        if (o.px == PX_NULL || o.qty <= 0) return m;
        if (o.px == m.px) return Level{o.px, o.qty + m.qty, o.orders + m.orders};
        bool m_better = is_bid ? m.px > o.px : m.px < o.px;
        return m_better ? m : o;
    }
};

// =============================================================== ITCH order book
struct IOrder { u32 px; u32 shares; char side; u64 seq; };

// What an ITCH message did to the book, for queue tracking
struct BookChange {
    // PRICED_EXEC: an 'Order Executed With Price' (C) at a price other than the order's
    // displayed price (px is the execution price). Almost all C messages are like this (orders
    // with discretion or price improvement); they say nothing about the queue at the displayed
    // price, so they only fill a resting order of ours if the trade went through its price.
    enum Kind { NONE, ADD, EXEC, REMOVE, HIDDEN_EXEC, PRICED_EXEC } kind = NONE;
    char side = 0; u32 px = 0; u32 shares = 0; u64 seq = 0;
    u32 disp_px = 0;                  // PRICED_EXEC: the order's displayed price
    // a replace is a REMOVE of the old order followed by an ADD of the new one
    bool has_second = false; BookChange* second = nullptr;
};

struct ItchBook {
    std::unordered_map<u64, IOrder> orders;
    std::map<u32, i64, std::greater<u32>> bids;
    std::map<u32, i64> asks;
    u64 seq = 0;
    u64 missing = 0;           // messages referring to an order we never saw added
    char trading_state = 'T';
    ItchBook() { orders.reserve(1 << 20); }

    void level_add(char side, u32 px, i64 sh) {
        if (side == 'B') { auto& v = bids[px]; v += sh; if (v <= 0) bids.erase(px); }
        else             { auto& v = asks[px]; v += sh; if (v <= 0) asks.erase(px); }
    }
    u32 best_bid() const { return bids.empty() ? 0 : bids.begin()->first; }
    u32 best_ask() const { return asks.empty() ? 0 : asks.begin()->first; }
    i64 bid_size() const { return bids.empty() ? 0 : bids.begin()->second; }
    i64 ask_size() const { return asks.empty() ? 0 : asks.begin()->second; }
    i64 size_at(char side, u32 px) const {
        if (side == 'B') { auto it = bids.find(px); return it == bids.end() ? 0 : it->second; }
        auto it = asks.find(px); return it == asks.end() ? 0 : it->second;
    }

    // Applies one message; fills `c` (and `c2` for the add half of a replace).
    void apply(const ItchRec& r, BookChange& c, BookChange& c2) {
        c = BookChange{}; c2 = BookChange{};
        switch (r.type) {
            case 'A': case 'F': {
                IOrder o{r.price, r.shares, char(r.side), ++seq};
                orders[r.ref] = o; level_add(o.side, o.px, o.shares);
                c = {BookChange::ADD, o.side, o.px, o.shares, o.seq}; break;
            }
            case 'E': case 'C': case 'X': case 'D': {
                auto it = orders.find(r.ref);
                if (it == orders.end()) { ++missing; break; }
                IOrder& o = it->second;
                u32 n = (r.type == 'D') ? o.shares : std::min(o.shares, r.shares);
                if (r.type == 'C' && r.price != o.px) { c = {BookChange::PRICED_EXEC, o.side, r.price, n, o.seq}; c.disp_px = o.px; }
                else c = {(r.type == 'E' || r.type == 'C') ? BookChange::EXEC : BookChange::REMOVE, o.side, o.px, n, o.seq};
                level_add(o.side, o.px, -i64(n));
                o.shares -= n;
                if (o.shares == 0) orders.erase(it);
                break;
            }
            case 'U': {
                auto it = orders.find(r.ref);
                if (it == orders.end()) { ++missing; break; }
                IOrder o = it->second;
                c = {BookChange::REMOVE, o.side, o.px, o.shares, o.seq};
                level_add(o.side, o.px, -i64(o.shares));
                orders.erase(it);
                IOrder n{r.price, r.shares, o.side, ++seq};
                orders[r.new_ref] = n; level_add(n.side, n.px, n.shares);
                c2 = {BookChange::ADD, n.side, n.px, n.shares, n.seq};
                break;
            }
            case 'P': c = {BookChange::HIDDEN_EXEC, char(r.side), r.price, r.shares, 0}; break;
            case 'H': trading_state = char(r.aux); break;
            default: break;
        }
    }
};

// =============================================================== config
struct Config {
    std::string id;
    int strategy = 1;                 // 1 SignalTaker, 2 QueueProbe, 3 QueueMaker
    i64 cme_latency = 4 * MS, nasdaq_feed_latency = 20 * US, order_latency = 20 * US;
    int cme_clock = 0;                // 0: CME capture time (when the packet really went out)
                                      // 1: TransactTime, made monotonic (what the old CSVs used)
    double taker_fee = 0.0030, maker_rebate = 0.0020, sec_fee_rate = 27.80e-6;
    // SignalTaker
    static constexpr int N_COEF = 10;
    double coef[N_COEF] = {0};
    double entry_edge = 0.3, exit_edge = 0.5;   // TLT ticks
    i64 max_hold = 0;
    bool use_implied = true;
    bool passive_exit = false;        // SignalTaker: exit with a resting order at the far touch
    // shared
    i64 clip = 100, max_pos = 100;
    // QueueProbe
    i64 probe_every = 60 * NS, probe_timeout = 30 * NS;
    i64 probe_phase = 0;
    // QueueMaker: fill-value model (cents/share, 10 s markout + rebate) on
    //   1, sig, imb, zb10, zb1000, tlt1s, log(1+level), seconds in queue, spread
    // with every directional feature signed so + is good for the order's side
    static constexpr int N_W = 9;
    double w[N_W] = {0};
    double join_thr = 0.1, cancel_thr = 0.0, exit_thr = -0.5;
    i64 exit_cross_after = 120 * NS;  // cross out if a position is older than this
    // engine stress tests
    double queue_phantom = 0;         // hidden size ahead of us, as a multiple of the displayed size ahead
    bool legacy_priced_exec = false;  // reproduce the old bug: a priced C counts as an execution at the displayed price
    bool strict_queue = true;         // a fill at our own price needs no shares left ahead of us by our count
                                      // (else an execution behind us, or a hidden one at our price, fills us)
    i64 cancel_extra = 0;             // extra latency for cancels              // first probe this long after trading opens (runs with different
                                      // phases sample different moments of the same day)
};

// =============================================================== engine / strategy API
struct Fill {
    i64 t; int order_id; int side; i64 qty; double price, fee; bool maker;
    i64 sent_t; i64 ahead_at_entry; std::string tag; double signal;
};

struct OrderView {          // what the strategy knows about one of its orders
    int id; int side; i64 qty, filled; u32 px; bool ioc; bool done; bool cancel_sent; std::string tag;
};

class Engine;

struct Context {
    Engine* e = nullptr;
    i64 now = 0;
    i64 position = 0;                     // as reported back to the strategy
    bool can_trade = false, closing_only = false, burst_end = true;
    const MbpBook* zb = nullptr;          // ZB front month, as seen locally
    const ItchBook* tlt = nullptr;        // TLT, as seen locally
    struct { i64 px = PX_NULL; i64 qty = 0; int aggressor = 0; i64 t = 0; } zb_trade;
    std::map<int, OrderView> orders;      // live orders (done ones are removed)
    int send_ioc(int side, i64 qty, u32 limit, const char* tag, double signal = NAN);
    int send_limit(int side, i64 qty, u32 px, bool post_only, const char* tag, double signal = NAN);
    bool cancel(int id);
    i64 open_qty(int side) const { i64 s = 0; for (auto& [_, o] : orders) if (o.side == side) s += o.qty - o.filled; return s; }
};

struct Strategy {
    virtual ~Strategy() = default;
    virtual void on_day_start(Context&) {}
    virtual void on_cme(Context&, const CmeRec&) {}
    virtual void on_tlt(Context&, const ItchRec&) {}
    virtual void on_fill(Context&, const Fill&) {}
    virtual void on_order_done(Context&, const OrderView&) {}
};

struct Day {
    std::string name;
    i64 lo, hi, trade_start, stop_entry, flatten_at, warmup;
    int32_t front;
    std::vector<CmeRec> cme;
    std::vector<ItchRec> itch;
};

struct OrderLog {           // one per order, written when it is done
    int id; int side; i64 qty, filled; u32 px; std::string tag;
    i64 sent_t, arrive_t, done_t, ahead_at_entry, ahead_at_fill;
    std::string end;        // ioc | rejected | filled | cancelled | eod
    std::string fill_kind;  // passive fills: behind (queue ahead gone, a later order traded),
                            // through (traded at a worse price), hidden; aggressive: take
};

struct DayResult {
    std::string day;
    std::vector<OrderLog> order_log;
    i64 orders = 0, filled_orders = 0, shares = 0, maker_shares = 0, end_position = 0;
    double pnl_gross = 0, fees = 0, pnl_net = 0;
    u64 itch_missing = 0;
    std::vector<Fill> fills;
};

// ---------------------------------------------------------------- strategies
static constexpr double TLT_TICK = 0.01, ZB_TICK = 1.0 / 32;
static inline double tlt_px(u32 p) { return p * 1e-4; }
static inline double zb_px(i64 p) { return p * 1e-9; }

// Same model and rules as the top-of-book LinearSignalTaker, on pcap books:
//   pred = c0 + c1*tlt_imb + c2*tlt_imb*(spread-1) + c3*tlt_ret_1s + c4*tlt_ret_10s
//        + c5*zb_imb + c6..c9*zb microprice return over 10ms/100ms/1s/10s
// IOC in at the touch when pred - half spread > entry_edge; IOC out when the model points
// the other way by more than exit_edge, or after max_hold.
struct SignalTaker : Strategy {
    const Config& c;
    std::vector<i64> zt, qt; std::vector<double> zmp, qmid;
    size_t lb[6] = {0};
    i64 pos_since = -1;
    explicit SignalTaker(const Config& cfg) : c(cfg) {}

    static double asof(const std::vector<i64>& t, const std::vector<double>& v, i64 when, size_t& i) {
        while (i + 1 < t.size() && t[i + 1] <= when) ++i;
        return v[i];
    }
    void on_day_start(Context&) override {
        zt.clear(); qt.clear(); zmp.clear(); qmid.clear(); pos_since = -1;
        std::fill(std::begin(lb), std::end(lb), 0);
    }
    void on_fill(Context& ctx, const Fill& f) override {
        i64 before = ctx.position - f.side * f.qty;
        if (ctx.position == 0) pos_since = -1;
        else if (before == 0 || (before > 0) != (ctx.position > 0)) pos_since = ctx.now;
    }
    void on_cme(Context& ctx, const CmeRec& r) override {
        if (r.kind != 1 && r.kind != 3) return;
        Level b = ctx.zb->best(true, c.use_implied), a = ctx.zb->best(false, c.use_implied);
        if (b.px == PX_NULL || a.px == PX_NULL || b.qty <= 0 || a.qty <= 0 || a.px <= b.px) return;
        zt.push_back(ctx.now);
        zmp.push_back((zb_px(b.px) * a.qty + zb_px(a.px) * b.qty) / double(a.qty + b.qty));
        decide(ctx);
    }
    void on_tlt(Context& ctx, const ItchRec&) override {
        u32 b = ctx.tlt->best_bid(), a = ctx.tlt->best_ask();
        if (!b || !a || a <= b) return;
        qt.push_back(ctx.now); qmid.push_back((tlt_px(b) + tlt_px(a)) / 2);
        decide(ctx);
    }
    struct Feat { double pred, timb, spread, zb10, zb1000, tlt1s; u32 bid, ask; };
    // The 1 s model's prediction and its inputs, as the strategy sees them now
    bool features(Context& ctx, Feat& f) {
        if (!ctx.burst_end || zt.empty() || qt.empty()) return false;
        const ItchBook& q = *ctx.tlt;
        u32 bid = q.best_bid(), ask = q.best_ask();
        if (!bid || !ask || ask <= bid) return false;
        Level zb = ctx.zb->best(true, c.use_implied), za = ctx.zb->best(false, c.use_implied);
        i64 now = ctx.now;
        double spread = std::round((tlt_px(ask) - tlt_px(bid)) / TLT_TICK);
        double timb = double(q.bid_size() - q.ask_size()) / double(q.bid_size() + q.ask_size());
        double zimb = double(zb.qty - za.qty) / double(zb.qty + za.qty);
        double m = qmid.back(), zp = zmp.back();
        double t1 = (m - asof(qt, qmid, now - 1 * NS, lb[0])) / TLT_TICK;
        double t10 = (m - asof(qt, qmid, now - 10 * NS, lb[1])) / TLT_TICK;
        double z10 = (zp - asof(zt, zmp, now - 10 * MS, lb[2])) / ZB_TICK;
        double z100 = (zp - asof(zt, zmp, now - 100 * MS, lb[3])) / ZB_TICK;
        double z1 = (zp - asof(zt, zmp, now - 1 * NS, lb[4])) / ZB_TICK;
        double z10s = (zp - asof(zt, zmp, now - 10 * NS, lb[5])) / ZB_TICK;
        const double* k = c.coef;
        f.pred = k[0] + k[1] * timb + k[2] * timb * (spread - 1) + k[3] * t1 + k[4] * t10 + k[5] * zimb
               + k[6] * z10 + k[7] * z100 + k[8] * z1 + k[9] * z10s;
        f.timb = timb; f.spread = spread; f.zb10 = z10; f.zb1000 = z1; f.tlt1s = t1; f.bid = bid; f.ask = ask;
        return true;
    }
    virtual void decide(Context& ctx) {
        Feat f;
        if (!features(ctx, f)) return;
        double pred = f.pred, spread = f.spread;
        u32 bid = f.bid, ask = f.ask;
        i64 now = ctx.now;
        double half = spread / 2, long_edge = pred - half, short_edge = -pred - half;
        bool stale = c.max_hold > 0 && pos_since >= 0 && now - pos_since > c.max_hold;
        if (c.passive_exit && ctx.position != 0) {
            // taker in, passive out: rest a post-only exit at the far touch; if the model turns
            // against the position (exit_edge) or it gets older than max_hold, cancel and cross
            bool stop = ctx.position > 0 ? (short_edge > c.exit_edge || stale) : (long_edge > c.exit_edge || stale);
            if (!ctx.orders.empty()) {
                if (stop) for (auto& [id, o] : ctx.orders) if (!o.ioc && !o.cancel_sent) ctx.cancel(id);
                return;
            }
            int side = ctx.position > 0 ? -1 : +1;
            i64 q = std::llabs(ctx.position);
            if (stop) ctx.send_ioc(side, q, side < 0 ? bid : ask, stale ? "exit_time" : "exit", pred);
            else ctx.send_limit(side, q, side < 0 ? ask : bid, true, "exit_passive", pred);
            return;
        }
        if (!ctx.orders.empty()) return;
        if (ctx.position > 0 && (short_edge > c.exit_edge || stale))
            ctx.send_ioc(-1, ctx.position, bid, stale ? "exit_time" : "exit", pred);
        else if (ctx.position < 0 && (long_edge > c.exit_edge || stale))
            ctx.send_ioc(+1, -ctx.position, ask, stale ? "exit_time" : "exit", pred);
        else if (ctx.can_trade && long_edge > c.entry_edge && ctx.position < c.max_pos)
            ctx.send_ioc(+1, std::min(c.clip, c.max_pos - ctx.position), ask, "buy", pred);
        else if (ctx.can_trade && short_edge > c.entry_edge && ctx.position > -c.max_pos)
            ctx.send_ioc(-1, std::min(c.clip, c.max_pos + ctx.position), bid, "sell", pred);
    }
};

// Exercises passive orders: every probe_every, join the best bid (alternating with the best
// ask) with `clip` shares, post-only; cancel after probe_timeout. When filled, rest a post-only
// exit at the opposite touch, cancelled and re-posted at the then-current touch every
// probe_timeout until it fills (the engine flattens anything left at the end of the day).
// Measures queue fills and adverse selection; not meant to make money.
struct QueueProbe : Strategy {
    const Config& c;
    i64 next_probe = 0; int next_side = +1; int entry_id = -1, exit_id = -1;
    i64 entry_sent = 0, exit_sent = 0;
    explicit QueueProbe(const Config& cfg) : c(cfg) {}
    void on_day_start(Context&) override { next_probe = 0; next_side = +1; entry_id = exit_id = -1; }
    void on_tlt(Context& ctx, const ItchRec&) override { step(ctx); }
    void on_cme(Context& ctx, const CmeRec&) override { step(ctx); }
    void on_order_done(Context&, const OrderView& o) override {
        if (o.id == entry_id) entry_id = -1;
        if (o.id == exit_id) exit_id = -1;
    }
    void step(Context& ctx) {
        if (!ctx.burst_end) return;
        const ItchBook& q = *ctx.tlt;
        u32 bid = q.best_bid(), ask = q.best_ask();
        if (!bid || !ask || ask <= bid) return;
        if (entry_id >= 0 && ctx.now - entry_sent > c.probe_timeout) ctx.cancel(entry_id);
        if (ctx.position != 0 && exit_id < 0 && entry_id < 0) {
            int side = ctx.position > 0 ? -1 : +1;
            exit_id = ctx.send_limit(side, std::llabs(ctx.position), side < 0 ? ask : bid, true, "exit_passive");
            exit_sent = ctx.now;
        }
        if (exit_id >= 0 && ctx.now - exit_sent > c.probe_timeout) {
            auto it = ctx.orders.find(exit_id);
            if (it != ctx.orders.end() && !it->second.cancel_sent) ctx.cancel(exit_id);
        }
        if (ctx.can_trade && next_probe == 0) next_probe = ctx.now + c.probe_phase;
        if (ctx.can_trade && ctx.position == 0 && ctx.orders.empty() && ctx.now >= next_probe) {
            entry_id = ctx.send_limit(next_side, c.clip, next_side > 0 ? bid : ask, true, next_side > 0 ? "buy" : "sell");
            entry_sent = ctx.now; next_probe = ctx.now + c.probe_every; next_side = -next_side;
        }
    }
};

// Queue-aware passive strategy. On every update it scores the fill-value model for a resting
// order on each side: what a fill right now would be worth (10 s markout + rebate, cents).
//   flat:      join the touch on a side when its value > join_thr; cancel when <= cancel_thr
//              (both sides can rest at once)
//   in a position: rest an exit at the opposite touch when its value > exit_thr, cancel when
//              it drops to exit_thr or below; after exit_cross_after, cancel and cross out
// "level" is the size at the order's price if that price is still the touch (else 0); it is
// what the fill study measured. Uses the SignalTaker features and coefficients (c0..c9).
struct QueueMaker : SignalTaker {
    int slot[2] = {-1, -1};                   // live order per side: 0 = bid, 1 = ask
    i64 slot_sent[2] = {0, 0};
    explicit QueueMaker(const Config& cfg) : SignalTaker(cfg) {}
    void on_day_start(Context& ctx) override { SignalTaker::on_day_start(ctx); slot[0] = slot[1] = -1; }
    void on_order_done(Context&, const OrderView& o) override {
        for (int k = 0; k < 2; ++k) if (slot[k] == o.id) slot[k] = -1;
    }
    double value(const Context& ctx, const Feat& f, int side, u32 px, double in_queue_s) const {
        u32 touch = side > 0 ? f.bid : f.ask;
        double level = px == touch ? double(ctx.tlt->size_at(side > 0 ? 'B' : 'S', px)) : 0.0;
        const double* w = c.w;
        return w[0] + w[1] * side * f.pred + w[2] * side * f.timb + w[3] * side * f.zb10 + w[4] * side * f.zb1000
             + w[5] * side * f.tlt1s + w[6] * std::log1p(level) + w[7] * in_queue_s + w[8] * f.spread;
    }
    void decide(Context& ctx) override {
        Feat f;
        if (!features(ctx, f)) return;
        i64 pos = ctx.position, now = ctx.now;
        bool stale = pos != 0 && pos_since >= 0 && now - pos_since > c.exit_cross_after;
        for (int k = 0; k < 2; ++k) {
            int side = k == 0 ? +1 : -1;
            bool reduces = (pos > 0 && side < 0) || (pos < 0 && side > 0);
            bool may_open = ctx.can_trade && pos == 0 && c.clip <= c.max_pos;
            u32 touch = side > 0 ? f.bid : f.ask;
            if (slot[k] >= 0) {
                auto it = ctx.orders.find(slot[k]);
                if (it == ctx.orders.end()) { slot[k] = -1; continue; }
                const OrderView& o = it->second;
                if (o.cancel_sent || o.ioc) continue;
                // an order on a side that no longer reduces nor may open (e.g. the other side filled)
                bool ok_role = reduces ? true : (pos == 0);
                double v = value(ctx, f, side, o.px, double(now - slot_sent[k]) / 1e9);
                double thr = reduces ? c.exit_thr : c.cancel_thr;
                if (!ok_role || v <= thr || (reduces && stale)) ctx.cancel(o.id);
                continue;
            }
            if (reduces) {
                if (stale) {
                    slot[k] = ctx.send_ioc(side, std::llabs(pos), side > 0 ? f.ask + 500 : f.bid - 500, "exit_cross");
                    slot_sent[k] = now;
                } else {
                    double v = value(ctx, f, side, touch, 0.0);
                    if (v > c.exit_thr) { slot[k] = ctx.send_limit(side, std::llabs(pos), touch, true, "exit_passive", v); slot_sent[k] = now; }
                }
            } else if (may_open) {
                double v = value(ctx, f, side, touch, 0.0);
                if (v > c.join_thr) { slot[k] = ctx.send_limit(side, c.clip, touch, true, side > 0 ? "buy" : "sell", v); slot_sent[k] = now; }
            }
        }
    }
};

// ---------------------------------------------------------------- engine
struct MyOrder {
    int id; int side; i64 qty, filled = 0; u32 px; bool ioc, post_only;
    i64 sent_t; std::string tag; double signal;
    bool resting = false; i64 ahead = 0; u64 entry_seq = 0; i64 ahead_at_entry = -1;
    i64 arrive_t = -1, ahead_at_fill = -1; std::string fill_kind;
    i64 phantom = 0;                          // hidden size still ahead of us (stress test)
};

struct Internal {
    i64 t; u64 seq;
    enum Kind { ARRIVE, CANCEL_ARRIVE, REPORT_FILL, REPORT_DONE, FLATTEN } kind;
    int order_id; int fill_idx;
    bool operator>(const Internal& o) const { return t != o.t ? t > o.t : seq > o.seq; }
};

class Engine {
public:
    explicit Engine(const Config& c) : cfg(c) {}
    Context ctx;

    int send(int side, i64 qty, u32 px, bool ioc, bool post_only, const char* tag, double signal) {
        if (qty <= 0 || px == 0) return -1;
        bool reduces = (side > 0 && ctx.position < 0 && qty <= -ctx.position) || (side < 0 && ctx.position > 0 && qty <= ctx.position);
        if (!ctx.can_trade && !(ctx.closing_only && reduces)) return -1;
        int id = next_id++;
        my[id] = MyOrder{id, side, qty, 0, px, ioc, post_only, ctx.now, tag, signal};
        ctx.orders[id] = OrderView{id, side, qty, 0, px, ioc, false, false, tag};
        push(ctx.now + cfg.order_latency, Internal::ARRIVE, id);
        res.orders++;
        return id;
    }
    bool cancel(int id) {
        auto it = ctx.orders.find(id);
        if (it == ctx.orders.end() || it->second.cancel_sent || it->second.ioc) return false;
        it->second.cancel_sent = true;
        push(ctx.now + cfg.order_latency + cfg.cancel_extra, Internal::CANCEL_ARRIVE, id);
        return true;
    }

    DayResult run_day(const Day& d, Strategy& strat) {
        res = DayResult{}; res.day = d.name;
        ctx = Context{}; ctx.e = this;
        exch = ItchBook{}; view = ItchBook{}; zb = MbpBook{};
        ctx.zb = &zb; ctx.tlt = &view;
        my.clear(); heap = decltype(heap)(); hseq = 0; next_id = 1;
        position = 0; cash = 0; fees = 0;
        push(d.flatten_at, Internal::FLATTEN, -1);
        strat.on_day_start(ctx);

        // Three time-ordered streams + internal events:
        //   X: ITCH at exchange time (Nasdaq's book, our order matching)
        //   V: ITCH at exchange time + feed latency (the strategy's TLT view)
        //   C: CME at capture time + cme_latency (the strategy's ZB view)
        size_t ix = 0, iv = 0, ic = 0;
        const auto& I = d.itch; const auto& C = d.cme;
        const i64 end = d.hi;
        // CME times: capture time, or TransactTime made monotonic (it can run up to ~150 ms behind)
        std::vector<i64> cme_t(C.size());
        for (size_t k = 0; k < C.size(); ++k)
            cme_t[k] = cfg.cme_clock == 1 ? std::max(k ? cme_t[k - 1] : INT64_MIN, C[k].transact_ts ? C[k].transact_ts : C[k].cap_ts)
                                          : C[k].cap_ts;
        auto c_time = [&](size_t k) { return cme_t[k] + cfg.cme_latency; };
        auto v_time = [&](size_t k) { return I[k].ts + cfg.nasdaq_feed_latency; };
        const i64 start = d.lo - d.warmup;
        while (true) {
            i64 tx = ix < I.size() ? I[ix].ts : INT64_MAX;
            i64 tv = iv < I.size() ? v_time(iv) : INT64_MAX;
            i64 tc = ic < C.size() ? c_time(ic) : INT64_MAX;
            i64 th = heap.empty() ? INT64_MAX : heap.top().t;
            i64 t = std::min({tx, tv, tc, th});
            if (t == INT64_MAX || t > end + NS) break;
            if (tx == t) {                      // exchange book first at equal times
                BookChange a, b;
                exch.apply(I[ix], a, b);
                match_resting(I[ix].ts, a);
                if (b.kind != BookChange::NONE) match_resting(I[ix].ts, b);
                ++ix; continue;
            }
            if (th == t) { handle_internal(strat, d); continue; }
            if (tv == t) {
                BookChange a, b;
                view.apply(I[iv], a, b);
                const ItchRec& r = I[iv]; ++iv;
                if (t < start) continue;
                set_clock(d, t);
                ctx.burst_end = iv >= I.size() || v_time(iv) != t;
                strat.on_tlt(ctx, r);
                continue;
            }
            // CME
            const CmeRec& r = C[ic]; ++ic;
            if (r.kind == 3 && (r.security_id == 0 || r.security_id == d.front)) zb.clear();
            if (r.security_id != d.front) continue;
            if (r.kind == 1) zb.apply(r);
            else if (r.kind == 2) { ctx.zb_trade.px = r.price; ctx.zb_trade.qty = r.size; ctx.zb_trade.aggressor = r.aggressor; ctx.zb_trade.t = t; }
            if (t < start) continue;
            set_clock(d, t);
            ctx.burst_end = r.end_of_event != 0;
            strat.on_cme(ctx, r);
        }
        res.itch_missing = exch.missing;
        u32 b = exch.best_bid(), a = exch.best_ask();
        double mark = (b && a) ? (tlt_px(b) + tlt_px(a)) / 2 : 0;
        res.pnl_gross = cash + double(position) * mark;
        res.fees = fees; res.pnl_net = res.pnl_gross - fees; res.end_position = position;
        for (auto& f : res.fills) if (f.tag != "flatten") { res.shares += f.qty; if (f.maker) res.maker_shares += f.qty; }
        return res;
    }

private:
    const Config& cfg;
    ItchBook exch, view;
    MbpBook zb;
    std::unordered_map<int, MyOrder> my;
    std::priority_queue<Internal, std::vector<Internal>, std::greater<Internal>> heap;
    u64 hseq = 0; int next_id = 1;
    i64 position = 0; double cash = 0, fees = 0;
    DayResult res;

    void push(i64 t, Internal::Kind k, int id, int fill_idx = -1) { heap.push(Internal{t, ++hseq, k, id, fill_idx}); }
    void set_clock(const Day& d, i64 t) {
        ctx.now = t;
        ctx.can_trade = d.trade_start <= t && t < d.stop_entry;
        ctx.closing_only = d.stop_entry <= t && t < d.flatten_at;
    }

    void record_fill(MyOrder& o, i64 t, i64 qty, u32 px, bool maker) {
        if (qty <= 0) return;
        double p = tlt_px(px);
        double fee = maker ? -double(qty) * cfg.maker_rebate : double(qty) * cfg.taker_fee;
        if (o.side < 0) fee += double(qty) * p * cfg.sec_fee_rate;
        o.filled += qty;
        position += o.side * qty; cash -= double(o.side * qty) * p; fees += fee;
        res.fills.push_back(Fill{t, o.id, o.side, qty, p, fee, maker, o.sent_t, o.ahead_at_entry, o.tag, o.signal});
        push(t + cfg.order_latency, Internal::REPORT_FILL, o.id, int(res.fills.size()) - 1);
    }
    void finish(MyOrder& o, i64 t, const char* end) {
        o.resting = false;
        if (o.id > 0)
            res.order_log.push_back(OrderLog{o.id, o.side, o.qty, o.filled, o.px, o.tag, o.sent_t, o.arrive_t, t,
                                             o.ahead_at_entry, o.ahead_at_fill, end, o.fill_kind});
        push(t + cfg.order_latency, Internal::REPORT_DONE, o.id);
    }

    // Aggressive part: walk the exchange book up to the limit (no impact on the replay)
    i64 take(MyOrder& o, i64 t, i64 want) {
        i64 got = 0;
        if (o.side > 0) {
            for (auto& [px, sh] : exch.asks) { if (px > o.px || got >= want) break; i64 n = std::min(want - got, sh); record_fill(o, t, n, px, false); got += n; }
        } else {
            for (auto& [px, sh] : exch.bids) { if (px < o.px || got >= want) break; i64 n = std::min(want - got, sh); record_fill(o, t, n, px, false); got += n; }
        }
        return got;
    }

    void on_arrive(MyOrder& o, i64 t) {
        bool marketable = o.side > 0 ? (exch.best_ask() && exch.best_ask() <= o.px) : (exch.best_bid() && exch.best_bid() >= o.px);
        o.arrive_t = t;
        if (o.ioc) { if (marketable) { take(o, t, o.qty); o.fill_kind = "take"; } finish(o, t, "ioc"); return; }
        if (marketable) {
            if (o.post_only) { finish(o, t, "rejected"); return; }          // would remove liquidity
            take(o, t, o.qty); o.fill_kind = "take";
            if (o.filled >= o.qty) { finish(o, t, "filled"); return; }
        }
        o.resting = true;
        o.ahead = exch.size_at(o.side > 0 ? 'B' : 'S', o.px);
        o.ahead_at_entry = o.ahead;
        o.phantom = i64(std::llround(cfg.queue_phantom * double(o.ahead)));
        o.entry_seq = exch.seq;               // every order added after this is behind us
    }

    void match_resting(i64 t, const BookChange& c) {
        if (c.kind == BookChange::NONE || c.kind == BookChange::ADD) return;
        for (auto& [id, o] : my) {
            if (!o.resting) continue;
            char side = o.side > 0 ? 'B' : 'S';
            if (c.side != side) continue;
            BookChange cc = c;
            if (cfg.legacy_priced_exec && cc.kind == BookChange::PRICED_EXEC) { cc.kind = BookChange::EXEC; cc.px = cc.disp_px; }
            const BookChange& c = cc;
            bool worse = o.side > 0 ? c.px < o.px : c.px > o.px;      // price beyond ours for the aggressor
            bool fill = false; const char* kind = "";
            if (c.kind == BookChange::EXEC) {
                if (worse) { fill = true; kind = "through"; }
                else if (c.px == o.px) {
                    if (c.seq > o.entry_seq) {                                  // aggressor reached an order behind us
                        if (o.phantom > 0) { o.phantom -= c.shares; if (o.phantom < 0) { fill = true; kind = "behind"; } }
                        else { fill = true; kind = "behind"; }
                    }
                    else o.ahead = std::max<i64>(0, o.ahead - c.shares);
                }
            } else if (c.kind == BookChange::PRICED_EXEC) {
                if (worse) { fill = true; kind = "through"; }
            } else if (c.kind == BookChange::HIDDEN_EXEC) {
                if (worse) { fill = true; kind = "hidden"; }
                else if (c.px == o.px) {
                    if (o.phantom > 0) { o.phantom -= c.shares; if (o.phantom < 0) { fill = true; kind = "hidden"; } }
                    else { fill = true; kind = "hidden"; }
                }
            } else if (c.kind == BookChange::REMOVE) {
                if (c.px == o.px && c.seq <= o.entry_seq) o.ahead = std::max<i64>(0, o.ahead - c.shares);
            }
            if (fill && cfg.strict_queue && !worse && o.ahead > 0) fill = false;   // still queued behind others
            if (fill) {
                o.ahead_at_fill = o.ahead; o.fill_kind = kind;
                record_fill(o, t, o.qty - o.filled, o.px, true); finish(o, t, "filled");
            }
        }
    }

    void handle_internal(Strategy& strat, const Day& d) {
        Internal e = heap.top(); heap.pop();
        switch (e.kind) {
            case Internal::ARRIVE: { auto it = my.find(e.order_id); if (it != my.end()) on_arrive(it->second, e.t); break; }
            case Internal::CANCEL_ARRIVE: {
                auto it = my.find(e.order_id);
                if (it != my.end() && it->second.resting) finish(it->second, e.t, "cancelled");
                break;
            }
            case Internal::REPORT_FILL: {
                const Fill& f = res.fills[e.fill_idx];
                set_clock(d, e.t);
                ctx.position += f.side * f.qty;
                auto it = ctx.orders.find(f.order_id);
                if (it != ctx.orders.end()) it->second.filled += f.qty;
                if (f.tag != "flatten") strat.on_fill(ctx, f);
                break;
            }
            case Internal::REPORT_DONE: {
                set_clock(d, e.t);
                auto it = ctx.orders.find(e.order_id);
                if (it != ctx.orders.end()) {
                    it->second.done = true;
                    OrderView v = it->second;
                    ctx.orders.erase(it);
                    strat.on_order_done(ctx, v);
                }
                my.erase(e.order_id);
                break;
            }
            case Internal::FLATTEN: {
                ctx.can_trade = ctx.closing_only = false;
                for (auto& [id, o] : my) if (o.resting) finish(o, e.t, "eod");
                if (position != 0) {
                    MyOrder o{-1, position > 0 ? -1 : 1, std::llabs(position), 0, position > 0 ? 1u : 0xFFFFFFFFu, true, false, e.t, "flatten", NAN};
                    i64 got = take(o, e.t, o.qty);
                    if (got < o.qty) {   // not enough displayed: fill the rest at the touch
                        u32 px = o.side > 0 ? exch.best_ask() : exch.best_bid();
                        record_fill(o, e.t, o.qty - got, px, false);
                    }
                }
                break;
            }
        }
    }
};

int Context::send_ioc(int side, i64 qty, u32 limit, const char* tag, double signal) { return e->send(side, qty, limit, true, false, tag, signal); }
int Context::send_limit(int side, i64 qty, u32 px, bool post_only, const char* tag, double signal) { return e->send(side, qty, px, false, post_only, tag, signal); }
bool Context::cancel(int id) { return e->cancel(id); }

// =============================================================== I/O
static Day load_day(const std::string& dir, const std::string& name) {
    Day d; d.name = name;
    std::ifstream m(dir + "/" + name + "/engine_meta.txt");
    if (!m) { std::cerr << "missing engine_meta.txt for " << name << "\n"; std::exit(1); }
    m >> d.front >> d.lo >> d.hi >> d.trade_start >> d.stop_entry >> d.flatten_at >> d.warmup;
    d.cme = read_records<CmeRec>(dir + "/" + name + "/cme.bin");
    d.itch = read_records<ItchRec>(dir + "/" + name + "/itch.bin");
    return d;
}

static std::vector<Config> read_configs(const std::string& path) {
    std::ifstream f(path);
    if (!f) { std::cerr << "cannot open " << path << "\n"; std::exit(1); }
    auto split = [](const std::string& line) {
        std::vector<std::string> c; std::stringstream ss(line); std::string cell;
        while (std::getline(ss, cell, ',')) { if (!cell.empty() && cell.back() == '\r') cell.pop_back(); c.push_back(cell); }
        return c;
    };
    std::string line; std::getline(f, line);
    auto header = split(line);
    std::vector<Config> out;
    while (std::getline(f, line)) {
        if (line.empty() || line == "\r") continue;
        auto c = split(line);
        Config k;
        for (size_t j = 0; j < header.size() && j < c.size(); ++j) {
            const std::string& h = header[j]; const std::string& v = c[j];
            if (v.empty()) continue;
            auto ns = [&](double ms) { return i64(std::llround(ms * 1e6)); };
            if (h == "id") k.id = v;
            else if (h == "strategy") k.strategy = std::stoi(v);
            else if (h == "cme_latency_ms") k.cme_latency = ns(std::stod(v));
            else if (h == "cme_clock") k.cme_clock = std::stoi(v);
            else if (h == "nasdaq_feed_latency_ms") k.nasdaq_feed_latency = ns(std::stod(v));
            else if (h == "order_latency_ms") k.order_latency = ns(std::stod(v));
            else if (h == "taker_fee") k.taker_fee = std::stod(v);
            else if (h == "maker_rebate") k.maker_rebate = std::stod(v);
            else if (h == "entry_edge") k.entry_edge = std::stod(v);
            else if (h == "exit_edge") k.exit_edge = std::stod(v);
            else if (h == "max_hold_ms") k.max_hold = ns(std::stod(v));
            else if (h == "use_implied") k.use_implied = std::stoi(v) != 0;
            else if (h == "passive_exit") k.passive_exit = std::stoi(v) != 0;
            else if (h == "clip") k.clip = std::stoll(v);
            else if (h == "max_pos") k.max_pos = std::stoll(v);
            else if (h == "probe_every_s") k.probe_every = ns(std::stod(v) * 1000);
            else if (h == "probe_timeout_s") k.probe_timeout = ns(std::stod(v) * 1000);
            else if (h == "probe_phase_s") k.probe_phase = ns(std::stod(v) * 1000);
            else if (h == "join_thr") k.join_thr = std::stod(v);
            else if (h == "cancel_thr") k.cancel_thr = std::stod(v);
            else if (h == "exit_thr") k.exit_thr = std::stod(v);
            else if (h == "exit_cross_after_s") k.exit_cross_after = ns(std::stod(v) * 1000);
            else if (h == "queue_phantom") k.queue_phantom = std::stod(v);
            else if (h == "strict_queue") k.strict_queue = std::stoi(v) != 0;
            else if (h == "legacy_priced_exec") k.legacy_priced_exec = std::stoi(v) != 0;
            else if (h == "cancel_extra_latency_ms") k.cancel_extra = ns(std::stod(v));
            else if (h.size() >= 2 && h[0] == 'w' && std::isdigit((unsigned char)h[1])) {
                int idx = std::stoi(h.substr(1)); if (idx < Config::N_W) k.w[idx] = std::stod(v);
            }
            else if (h.size() >= 2 && h[0] == 'c' && std::isdigit((unsigned char)h[1])) {
                int idx = std::stoi(h.substr(1)); if (idx < Config::N_COEF) k.coef[idx] = std::stod(v);
            } else { std::cerr << "unknown config column " << h << "\n"; std::exit(1); }
        }
        out.push_back(k);
    }
    return out;
}

// One top-of-book row. Timestamps stay integers: a double only resolves ~256 ns at today's
// epoch nanoseconds (an earlier version stored them as doubles and rounded them).
struct TobRow { i64 te, tc; double bid, ask; i64 bsz, asz; };

static void write_tob(const std::string& path, const std::vector<TobRow>& rows) {
    FILE* f = fopen(path.c_str(), "wb");
    i64 n = i64(rows.size()); fwrite(&n, 8, 1, f);
    for (auto& r : rows) fwrite(&r.te, 8, 1, f);
    for (auto& r : rows) fwrite(&r.tc, 8, 1, f);
    for (auto& r : rows) fwrite(&r.bid, 8, 1, f);
    for (auto& r : rows) fwrite(&r.ask, 8, 1, f);
    for (auto& r : rows) fwrite(&r.bsz, 8, 1, f);
    for (auto& r : rows) fwrite(&r.asz, 8, 1, f);
    fclose(f);
}

static int dump_tob(const std::string& dir, int32_t front) {
    auto C = read_records<CmeRec>(dir + "/cme.bin");
    auto I = read_records<ItchRec>(dir + "/itch.bin");
    // TLT
    {
        ItchBook b; BookChange x, y;
        std::vector<TobRow> rows;
        std::array<i64, 4> last{-1, -1, -1, -1};
        for (auto& r : I) {
            b.apply(r, x, y);
            std::array<i64, 4> cur{b.best_bid(), b.best_ask(), b.bid_size(), b.ask_size()};
            if (cur != last) { rows.push_back(TobRow{r.ts, r.cap_ts, tlt_px(u32(cur[0])), tlt_px(u32(cur[1])), cur[2], cur[3]}); last = cur; }
        }
        write_tob(dir + "/tob_tlt.bin", rows);
        std::cerr << "tlt_rows=" << rows.size() << " missing_refs=" << b.missing << "\n";
    }
    for (bool implied : {true, false}) {
        MbpBook b;
        std::vector<TobRow> rows;
        std::array<i64, 4> last{-1, -1, -1, -1};
        for (auto& r : C) {
            if (r.kind == 3 && (r.security_id == 0 || r.security_id == front)) b.clear();
            if (r.security_id != front || r.kind != 1) continue;
            b.apply(r);
            Level bb = b.best(true, implied), aa = b.best(false, implied);
            std::array<i64, 4> cur{bb.px, aa.px, bb.qty, aa.qty};
            if (cur != last) {
                rows.push_back(TobRow{r.transact_ts, r.cap_ts, bb.px == PX_NULL ? NAN : zb_px(bb.px),
                                      aa.px == PX_NULL ? NAN : zb_px(aa.px), i64(bb.qty), i64(aa.qty)});
                last = cur;
            }
        }
        write_tob(dir + (implied ? "/tob_zb.bin" : "/tob_zb_out.bin"), rows);
        std::cerr << (implied ? "zb_rows=" : "zb_out_rows=") << rows.size() << "\n";
    }
    return 0;
}

// Top of book (outright + implied) for several contracts from one cme.bin, keeping only rows
// with capture time in [lo, hi). The book is built from every record, so it is right at lo.
//   backtest tobids <cme.bin> <lo> <hi> <secid> <out.bin> [<secid> <out.bin> ...]
static int dump_tob_ids(int argc, char** argv) {
    std::ifstream in(argv[2], std::ios::binary);
    if (!in) { std::cerr << "cannot open " << argv[2] << "\n"; return 1; }
    i64 lo = std::stoll(argv[3]), hi = std::stoll(argv[4]);
    struct Out { int32_t sid; std::string path; MbpBook b; std::vector<TobRow> rows; std::array<i64, 4> last{-1, -1, -1, -1}; };
    std::vector<Out> outs;
    for (int a = 5; a + 1 < argc; a += 2) outs.push_back(Out{std::stoi(argv[a]), argv[a + 1]});
    std::vector<CmeRec> C(1 << 20);       // stream the file in chunks (it can be several GB)
    size_t total = 0;
    while (in) {
      in.read(reinterpret_cast<char*>(C.data()), std::streamsize(C.size() * sizeof(CmeRec)));
      size_t got = size_t(in.gcount()) / sizeof(CmeRec);
      total += got;
      for (size_t k = 0; k < got; ++k) {
        const CmeRec& r = C[k];
        for (auto& o : outs) {
            if (r.kind == 3 && (r.security_id == 0 || r.security_id == o.sid)) o.b.clear();
            if (r.security_id != o.sid || r.kind != 1) continue;
            o.b.apply(r);
            if (r.cap_ts < lo || r.cap_ts >= hi) continue;
            Level bb = o.b.best(true, true), aa = o.b.best(false, true);
            std::array<i64, 4> cur{bb.px, aa.px, bb.qty, aa.qty};
            if (cur != o.last) {
                o.rows.push_back(TobRow{r.transact_ts, r.cap_ts, bb.px == PX_NULL ? NAN : zb_px(bb.px),
                                        aa.px == PX_NULL ? NAN : zb_px(aa.px), i64(bb.qty), i64(aa.qty)});
                o.last = cur;
            }
        }
      }
    }
    std::cerr << "records=" << total << "\n";
    for (auto& o : outs) {
        write_tob(o.path, o.rows);
        std::cerr << "rows_" << o.sid << "=" << o.rows.size() << "\n";
    }
    return 0;
}

// Top of book for any one ITCH symbol (same format as tob_tlt.bin):
//   backtest itchtob <itch.bin> <out.bin>
static int dump_itch_tob(const std::string& in, const std::string& out) {
    auto I = read_records<ItchRec>(in);
    ItchBook b; BookChange x, y;
    std::vector<TobRow> rows;
    std::array<i64, 4> last{-1, -1, -1, -1};
    for (auto& r : I) {
        b.apply(r, x, y);
        std::array<i64, 4> cur{b.best_bid(), b.best_ask(), b.bid_size(), b.ask_size()};
        if (cur != last) { rows.push_back(TobRow{r.ts, r.cap_ts, tlt_px(u32(cur[0])), tlt_px(u32(cur[1])), cur[2], cur[3]}); last = cur; }
    }
    write_tob(out, rows);
    std::cerr << "records=" << I.size() << " rows=" << rows.size() << " missing_refs=" << b.missing << "\n";
    return 0;
}

int main(int argc, char** argv) {
    if (argc >= 4 && std::string(argv[1]) == "itchtob") return dump_itch_tob(argv[2], argv[3]);
    if (argc >= 4 && std::string(argv[1]) == "tob") return dump_tob(argv[2], std::stoi(argv[3]));
    if (argc >= 7 && std::string(argv[1]) == "tobids") return dump_tob_ids(argc, argv);
    if (argc < 6 || std::string(argv[1]) != "run") {
        std::cerr << "usage: backtest tob <day_dir> <front_id> | backtest run <data_dir> <configs.csv> <out_dir> <day>...\n";
        return 1;
    }
    std::string dir = argv[2], out_dir = argv[4];
    auto configs = read_configs(argv[3]);
    std::vector<Day> days;
    for (int a = 5; a < argc; ++a) days.push_back(load_day(dir, argv[a]));

    std::vector<std::vector<DayResult>> results(configs.size());
    std::atomic<size_t> next{0};
    std::vector<std::thread> pool;
    unsigned n_threads = std::max(1u, std::thread::hardware_concurrency());
    for (unsigned w = 0; w < std::min<size_t>(n_threads, configs.size()); ++w)
        pool.emplace_back([&] {
            for (size_t j; (j = next++) < configs.size();) {
                const Config& c = configs[j];
                Engine eng(c);
                for (const Day& d : days) {
                    std::unique_ptr<Strategy> s;
                    if (c.strategy == 2) s = std::make_unique<QueueProbe>(c);
                    else if (c.strategy == 3) s = std::make_unique<QueueMaker>(c);
                    else s = std::make_unique<SignalTaker>(c);
                    results[j].push_back(eng.run_day(d, *s));
                }
            }
        });
    for (auto& t : pool) t.join();

    FILE* fd = fopen((out_dir + "/daily.csv").c_str(), "w");
    FILE* ff = fopen((out_dir + "/fills.csv").c_str(), "w");
    FILE* fo = fopen((out_dir + "/orders.csv").c_str(), "w");
    fprintf(fo, "id,day,order_id,side,qty,filled,px,tag,sent_t,arrive_t,done_t,ahead_at_entry,ahead_at_fill,end,fill_kind\n");
    fprintf(fd, "id,day,orders,shares,maker_shares,pnl_gross,fees,pnl_net,end_position,itch_missing\n");
    fprintf(ff, "id,day,t,order_id,side,qty,price,fee,maker,sent_t,ahead_at_entry,tag,signal\n");
    for (size_t j = 0; j < configs.size(); ++j)
        for (auto& r : results[j]) {
            fprintf(fd, "%s,%s,%lld,%lld,%lld,%.10g,%.10g,%.10g,%lld,%llu\n", configs[j].id.c_str(), r.day.c_str(),
                    (long long)r.orders, (long long)r.shares, (long long)r.maker_shares, r.pnl_gross, r.fees, r.pnl_net,
                    (long long)r.end_position, (unsigned long long)r.itch_missing);
            for (auto& o : r.order_log)
                fprintf(fo, "%s,%s,%d,%d,%lld,%lld,%.4f,%s,%lld,%lld,%lld,%lld,%lld,%s,%s\n", configs[j].id.c_str(), r.day.c_str(),
                        o.id, o.side, (long long)o.qty, (long long)o.filled, tlt_px(o.px), o.tag.c_str(), (long long)o.sent_t,
                        (long long)o.arrive_t, (long long)o.done_t, (long long)o.ahead_at_entry, (long long)o.ahead_at_fill,
                        o.end.c_str(), o.fill_kind.c_str());
            for (auto& f : r.fills)
                fprintf(ff, "%s,%s,%lld,%d,%d,%lld,%.4f,%.10g,%d,%lld,%lld,%s,%.10g\n", configs[j].id.c_str(), r.day.c_str(),
                        (long long)f.t, f.order_id, f.side, (long long)f.qty, f.price, f.fee, int(f.maker), (long long)f.sent_t,
                        (long long)f.ahead_at_entry, f.tag.c_str(), f.signal);
        }
    fclose(fd); fclose(ff); fclose(fo);
    return 0;
}
