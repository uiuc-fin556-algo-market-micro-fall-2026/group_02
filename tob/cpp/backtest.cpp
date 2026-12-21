// Event-driven taker backtester: C++ port of backtester/engine.py + strategies.py.
//
// Same timing and fill model as the Python engine (see engine.py's docstring):
//   strategy sees an exchange event at t + feed_latency[instrument]
//   orders reach the traded venue order_latency after sending, fill IOC against the
//   true book in force then (touch price, up to displayed size), ack after another
//   order_latency.
//
// Usage:
//   backtest <bin_dir> <configs.csv> <out_dir> <day> [<day> ...]
//
// <bin_dir>/<day>.meta : "lo hi trade_start stop_entry flatten_at warmup_ns" (ns, one line)
// <bin_dir>/<day>_<NAME>.bin : int64 n, then t[n] int64, bid[n] f64, ask[n] f64, bsz[n] int64, asz[n] int64
// configs.csv: header line naming the columns (any order, missing ones keep their defaults,
//   see Config), then one run per row. strategy=0 LinearLeadLagTaker, 1 LinearSignalTaker.
// Writes <out_dir>/daily.csv and <out_dir>/fills.csv (all configs, keyed by id).

#include <algorithm>
#include <atomic>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <memory>
#include <queue>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

using i64 = int64_t;
constexpr i64 NS = 1'000'000'000;

// ---------------------------------------------------------------- data
struct Quotes {
    std::vector<i64> t, bsz, asz;
    std::vector<double> bid, ask;
    size_t size() const { return t.size(); }
    // row of the quote in force at `when` (side="right" - 1); -1 if none
    i64 index_at(i64 when) const {
        return i64(std::upper_bound(t.begin(), t.end(), when) - t.begin()) - 1;
    }
};

static Quotes read_bin(const std::string& path) {
    std::ifstream f(path, std::ios::binary);
    if (!f) { std::cerr << "cannot open " << path << "\n"; std::exit(1); }
    i64 n; f.read(reinterpret_cast<char*>(&n), 8);
    Quotes q;
    q.t.resize(n); q.bid.resize(n); q.ask.resize(n); q.bsz.resize(n); q.asz.resize(n);
    f.read(reinterpret_cast<char*>(q.t.data()), n * 8);
    f.read(reinterpret_cast<char*>(q.bid.data()), n * 8);
    f.read(reinterpret_cast<char*>(q.ask.data()), n * 8);
    f.read(reinterpret_cast<char*>(q.bsz.data()), n * 8);
    f.read(reinterpret_cast<char*>(q.asz.data()), n * 8);
    return q;
}

struct Day {
    std::string name;
    i64 lo, hi, trade_start, stop_entry, flatten_at, warmup;
    Quotes tlt, zb;
};

// Rows of q in [from, to) starting with the one in force at `from`; optionally only price changes.
static std::vector<i64> feed_rows(const Quotes& q, i64 from, i64 to, bool all_updates) {
    i64 i0 = std::max<i64>(q.index_at(from), 0);
    i64 i1 = i64(std::lower_bound(q.t.begin(), q.t.end(), to) - q.t.begin());
    std::vector<i64> rows;
    for (i64 i = i0; i < i1; ++i)
        if (all_updates || i == i0 || q.bid[i] != q.bid[i - 1] || q.ask[i] != q.ask[i - 1])
            rows.push_back(i);
    return rows;
}

// ---------------------------------------------------------------- engine types
enum Inst : int { TLT = 0, ZB = 1, N_INST = 2 };

struct Book { double bid = 0, ask = 0; i64 bsz = 0, asz = 0; bool seen = false; };

struct Fill { i64 t; int side; i64 qty; double price, fee; i64 sent_t; std::string tag; double signal; };

struct Config {
    std::string id;
    double beta = 0.83, edge = 0.01, halflife_s = 10.0;
    i64 clip = 100, max_pos = 500;
    i64 latency[N_INST] = {20'000, 4'000'000};
    i64 order_latency = 20'000;
    bool leader_only = true, all_updates = false;
    double taker_fee = 0.0030, sec_fee_rate = 27.80e-6;
    // LinearSignalTaker
    int strategy = 0;
    static constexpr int N_COEF = 10;
    double coef[N_COEF] = {0};
    double entry_edge = 0.5, exit_edge = 0.0;   // TLT ticks
    i64 max_hold = 0;                           // ns, 0 = no limit
};

class Engine;

struct Context {
    Engine* e = nullptr;
    i64 now = 0, position = 0;
    int pending = 0;
    bool can_trade = false;
    bool burst_end = true;  // false while more updates with the same arrival time are still to come
    Book book[N_INST];
    bool send(int side, i64 qty, double limit, const char* tag, double signal = NAN);
};

struct Strategy {
    virtual ~Strategy() = default;
    virtual void on_day_start(Context&) {}
    virtual void on_quote(Context&, int inst) = 0;
    virtual void on_fill(Context&, const Fill&) {}
};

// ---------------------------------------------------------------- strategy
// fair = beta * ZB_mid + offset, offset = time-decayed EWMA of (TLT_mid - beta * ZB_mid).
// Buy clip at the ask if fair - ask > edge, sell at the bid if bid - fair > edge.
struct LinearLeadLagTaker : Strategy {
    double beta, edge, tau;
    i64 clip, max_pos;
    bool leader_only;
    bool have_offset = false;
    double offset = 0;
    i64 last_t = 0;

    explicit LinearLeadLagTaker(const Config& c)
        : beta(c.beta), edge(c.edge), tau(c.halflife_s * double(NS) / std::log(2.0)),
          clip(c.clip), max_pos(c.max_pos), leader_only(c.leader_only) {}

    void on_day_start(Context&) override { have_offset = false; }

    void on_quote(Context& ctx, int inst) override {
        const Book& lead = ctx.book[ZB];
        const Book& foll = ctx.book[TLT];
        if (!lead.seen || !foll.seen) return;
        double lead_mid = (lead.bid + lead.ask) / 2;
        double resid = (foll.bid + foll.ask) / 2 - beta * lead_mid;
        if (!have_offset) { offset = resid; last_t = ctx.now; have_offset = true; return; }
        double fair = beta * lead_mid + offset;

        if (ctx.can_trade && !ctx.pending && (inst == ZB || !leader_only)) {
            if (fair - foll.ask > edge && ctx.position < max_pos)
                ctx.send(+1, std::min(clip, max_pos - ctx.position), foll.ask, "buy");
            else if (foll.bid - fair > edge && ctx.position > -max_pos)
                ctx.send(-1, std::min(clip, max_pos + ctx.position), foll.bid, "sell");
        }
        double a = 1.0 - std::exp(-double(ctx.now - last_t) / tau);
        offset += a * (resid - offset);
        last_t = ctx.now;
    }
};

// Short-horizon linear model of TLT's mid move (TLT ticks), coefficients fitted offline
// (research/signal_regression.py). Features, as seen locally at each quote update:
//   c0 + c1*tlt_imb + c2*tlt_imb*(tlt_spread_ticks-1) + c3*tlt_ret_1s + c4*tlt_ret_10s (TLT ticks)
//      + c5*zb_imb + c6..c9*zb_ret over 10ms/100ms/1s/10s (ZB microprice, ZB ticks)
// Entry: pred - half_spread > entry_edge -> buy clip at the ask (sell: -pred - half_spread), to max_pos.
// Exit: when the model points against the position by more than exit_edge after the half
// spread, or the position is older than max_hold, cross the spread to flatten.
// Needs the every-update feed (all_updates=1) for imbalance and microprice.
struct LinearSignalTaker : Strategy {
    static constexpr double TLT_TICK = 0.01, ZB_TICK = 1.0 / 32;
    const Config& c;
    std::vector<i64> zt, qt;
    std::vector<double> zmp, qmid;
    i64 pos_since = -1;
    size_t lb[6] = {0};   // forward-only lookback cursors: TLT 1s, 10s; ZB 10ms, 100ms, 1s, 10s

    explicit LinearSignalTaker(const Config& cfg) : c(cfg) {}

    // Value in force at `when` (last entry with t <= when, or the first entry). `when` never
    // decreases between calls for a given cursor, so the cursor only moves forward.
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

    void on_quote(Context& ctx, int inst) override {
        const Book& b = ctx.book[inst];
        if (inst == ZB) { zt.push_back(ctx.now); zmp.push_back((b.bid * b.asz + b.ask * b.bsz) / double(b.bsz + b.asz)); }
        else            { qt.push_back(ctx.now); qmid.push_back((b.bid + b.ask) / 2); }
        if (zt.empty() || qt.empty() || !ctx.burst_end) return;  // decide on whole packets only

        const Book& q = ctx.book[TLT];
        const Book& z = ctx.book[ZB];
        i64 now = ctx.now;
        double spread = std::round((q.ask - q.bid) / TLT_TICK);
        double timb = double(q.bsz - q.asz) / double(q.bsz + q.asz);
        double m = qmid.back(), zp = zmp.back();
        const double* k = c.coef;
        double pred = k[0] + k[1] * timb + k[2] * timb * (spread - 1)
                    + k[3] * (m - asof(qt, qmid, now - 1000'000'000, lb[0])) / TLT_TICK
                    + k[4] * (m - asof(qt, qmid, now - 10'000'000'000, lb[1])) / TLT_TICK
                    + k[5] * double(z.bsz - z.asz) / double(z.bsz + z.asz)
                    + k[6] * (zp - asof(zt, zmp, now - 10'000'000, lb[2])) / ZB_TICK
                    + k[7] * (zp - asof(zt, zmp, now - 100'000'000, lb[3])) / ZB_TICK
                    + k[8] * (zp - asof(zt, zmp, now - 1000'000'000, lb[4])) / ZB_TICK
                    + k[9] * (zp - asof(zt, zmp, now - 10'000'000'000, lb[5])) / ZB_TICK;

        if (!ctx.can_trade || ctx.pending) return;
        double half = spread / 2, long_edge = pred - half, short_edge = -pred - half;
        bool stale = c.max_hold > 0 && pos_since >= 0 && now - pos_since > c.max_hold;
        if (ctx.position > 0 && (short_edge > c.exit_edge || stale)) {
            ctx.send(-1, ctx.position, q.bid, stale ? "exit_time" : "exit", pred);
        } else if (ctx.position < 0 && (long_edge > c.exit_edge || stale)) {
            ctx.send(+1, -ctx.position, q.ask, stale ? "exit_time" : "exit", pred);
        } else if (long_edge > c.entry_edge && ctx.position < c.max_pos) {
            ctx.send(+1, std::min(c.clip, c.max_pos - ctx.position), q.ask, "buy", pred);
        } else if (short_edge > c.entry_edge && ctx.position > -c.max_pos) {
            ctx.send(-1, std::min(c.clip, c.max_pos + ctx.position), q.bid, "sell", pred);
        }
    }
};

// ---------------------------------------------------------------- engine
struct Event {
    i64 t, seq;
    int kind;        // 0 arrive, 1 ack, 2 flatten
    int side; i64 qty; double limit; i64 sent_t; const char* tag;
    int fill_idx;
    double signal;    // ack: index into fills, or -1 for no fill
    bool operator>(const Event& o) const { return t != o.t ? t > o.t : seq > o.seq; }
};

struct DayResult {
    std::string day;
    i64 orders_sent = 0, orders_filled = 0, shares = 0, end_position = 0;
    double pnl_gross = 0, fees = 0, pnl_net = 0;
    std::vector<Fill> fills;
};

class Engine {
public:
    explicit Engine(const Config& c) : cfg(c) {}

    bool send(int side, i64 qty, double limit, const char* tag, double signal) {
        if (qty <= 0 || !ctx.can_trade || ctx.pending) return false;
        ctx.pending += 1;
        res.orders_sent += 1;
        push({ctx.now + cfg.order_latency, 0, 0, side, qty, limit, ctx.now, tag, -1, signal});
        return true;
    }

    DayResult run_day(const Day& d, Strategy& strat) {
        res = DayResult{}; res.day = d.name;
        ctx = Context{}; ctx.e = this;
        heap = decltype(heap)(); seq = 0;
        position = 0; cash = 0; fees = 0;
        tq = &d.tlt;

        // Merge the two feeds by local arrival time (stable: TLT before ZB on ties, as in Python)
        const Quotes* src[N_INST] = {&d.tlt, &d.zb};
        struct Ev { i64 arr; int k; i64 row; };
        std::vector<Ev> feed[N_INST];
        for (int k = 0; k < N_INST; ++k) {
            std::vector<i64> rows = feed_rows(*src[k], d.lo - d.warmup, d.hi, cfg.all_updates);
            feed[k].reserve(rows.size());
            for (i64 r : rows) feed[k].push_back({src[k]->t[r] + cfg.latency[k], k, r});
        }
        // Each feed is already time-sorted; std::merge is stable (TLT first on ties) and linear
        std::vector<Ev> evs(feed[TLT].size() + feed[ZB].size());
        std::merge(feed[TLT].begin(), feed[TLT].end(), feed[ZB].begin(), feed[ZB].end(), evs.begin(),
                   [](const Ev& a, const Ev& b) { return a.arr < b.arr; });

        push({d.flatten_at, 0, 2, 0, 0, 0, 0, "flatten", -1, NAN});
        strat.on_day_start(ctx);

        for (size_t n = 0; n < evs.size(); ++n) {
            const Ev& ev = evs[n];
            drain(ev.arr, strat);
            ctx.now = ev.arr;
            ctx.burst_end = n + 1 == evs.size() || evs[n + 1].arr != ev.arr;
            ctx.can_trade = d.trade_start <= ev.arr && ev.arr < d.stop_entry;
            const Quotes& q = *src[ev.k];
            ctx.book[ev.k] = {q.bid[ev.row], q.ask[ev.row], q.bsz[ev.row], q.asz[ev.row], true};
            strat.on_quote(ctx, ev.k);
        }
        drain(d.hi + NS, strat);

        i64 i = tq->index_at(d.hi);
        double mark = (tq->bid[i] + tq->ask[i]) / 2;
        res.pnl_gross = cash + double(position) * mark;
        res.fees = fees;
        res.pnl_net = res.pnl_gross - fees;
        res.end_position = position;
        for (const Fill& f : res.fills)
            if (f.tag != "flatten") { res.orders_filled += 1; res.shares += f.qty; }
        return res;
    }

    Context ctx;

private:
    const Config& cfg;
    const Quotes* tq = nullptr;
    std::priority_queue<Event, std::vector<Event>, std::greater<Event>> heap;
    i64 seq = 0, position = 0;
    double cash = 0, fees = 0;
    DayResult res;

    void push(Event e) { e.seq = ++seq; heap.push(e); }

    int execute(i64 t, int side, i64 qty, double limit, i64 sent_t, const char* tag, bool force,
                double signal = NAN) {
        i64 i = tq->index_at(t);
        if (i < 0) return -1;
        double px; i64 avail; bool ok;
        if (side > 0) { px = tq->ask[i]; avail = tq->asz[i]; ok = force || px <= limit + 1e-9; }
        else          { px = tq->bid[i]; avail = tq->bsz[i]; ok = force || px >= limit - 1e-9; }
        if (!ok) return -1;
        i64 filled = force ? qty : std::min(qty, avail);
        double fee = double(filled) * cfg.taker_fee + (side < 0 ? double(filled) * px * cfg.sec_fee_rate : 0.0);
        position += side * filled;
        cash -= double(side * filled) * px;
        fees += fee;
        res.fills.push_back({t, side, filled, px, fee, sent_t, tag, signal});
        return int(res.fills.size()) - 1;
    }

    void drain(i64 until, Strategy& strat) {
        while (!heap.empty() && heap.top().t <= until) {
            Event e = heap.top(); heap.pop();
            if (e.kind == 0) {          // order reaches the exchange
                int fi = execute(e.t, e.side, e.qty, e.limit, e.sent_t, e.tag, false, e.signal);
                push({e.t + cfg.order_latency, 0, 1, 0, 0, 0, 0, nullptr, fi, NAN});
            } else if (e.kind == 1) {   // strategy hears back
                ctx.now = e.t;
                ctx.pending -= 1;
                if (e.fill_idx >= 0) {
                    const Fill& f = res.fills[e.fill_idx];
                    ctx.position += f.side * f.qty;
                    strat.on_fill(ctx, f);
                }
            } else {                    // end-of-day flatten
                ctx.can_trade = false;
                if (position) {
                    int side = position > 0 ? -1 : 1;
                    int fi = execute(e.t, side, std::llabs(position), 0.0, e.t, "flatten", true);
                    ctx.position += res.fills[fi].side * res.fills[fi].qty;
                }
            }
        }
    }
};

bool Context::send(int side, i64 qty, double limit, const char* tag, double signal) {
    return e->send(side, qty, limit, tag, signal);
}

// ---------------------------------------------------------------- main
static std::vector<Config> read_configs(const std::string& path) {
    std::ifstream f(path);
    if (!f) { std::cerr << "cannot open " << path << "\n"; std::exit(1); }
    auto split = [](const std::string& line) {
        std::vector<std::string> c;
        std::stringstream ss(line);
        std::string cell;
        while (std::getline(ss, cell, ',')) {
            if (!cell.empty() && cell.back() == '\r') cell.pop_back();
            c.push_back(cell);
        }
        return c;
    };
    std::string line;
    std::getline(f, line);
    std::vector<std::string> header = split(line);
    std::vector<Config> out;
    while (std::getline(f, line)) {
        if (line.empty() || line == "\r") continue;
        std::vector<std::string> c = split(line);
        Config k;
        for (size_t j = 0; j < header.size() && j < c.size(); ++j) {
            const std::string& h = header[j];
            const std::string& v = c[j];
            if (v.empty()) continue;
            if (h == "id") k.id = v;
            else if (h == "strategy") k.strategy = std::stoi(v);
            else if (h == "beta") k.beta = std::stod(v);
            else if (h == "edge") k.edge = std::stod(v);
            else if (h == "clip") k.clip = std::stoll(v);
            else if (h == "max_pos") k.max_pos = std::stoll(v);
            else if (h == "halflife_s") k.halflife_s = std::stod(v);
            else if (h == "tlt_latency_ns") k.latency[TLT] = std::stoll(v);
            else if (h == "zb_latency_ns") k.latency[ZB] = std::stoll(v);
            else if (h == "order_latency_ns") k.order_latency = std::stoll(v);
            else if (h == "leader_only") k.leader_only = std::stoi(v) != 0;
            else if (h == "all_updates") k.all_updates = std::stoi(v) != 0;
            else if (h == "taker_fee") k.taker_fee = std::stod(v);
            else if (h == "entry_edge") k.entry_edge = std::stod(v);
            else if (h == "exit_edge") k.exit_edge = std::stod(v);
            else if (h == "max_hold_ms") k.max_hold = i64(std::stod(v) * 1e6);
            else if (h.size() >= 2 && h[0] == 'c' && std::isdigit((unsigned char)h[1])) {
                int idx = std::stoi(h.substr(1));
                if (idx < Config::N_COEF) k.coef[idx] = std::stod(v);
            } else { std::cerr << "unknown config column " << h << "\n"; std::exit(1); }
        }
        out.push_back(k);
    }
    return out;
}

int main(int argc, char** argv) {
    if (argc < 5) {
        std::cerr << "usage: backtest <bin_dir> <configs.csv> <out_dir> <day> [<day> ...]\n";
        return 1;
    }
    std::string bin_dir = argv[1], out_dir = argv[3];
    std::vector<Config> configs = read_configs(argv[2]);

    std::vector<Day> days;
    for (int a = 4; a < argc; ++a) {
        Day d; d.name = argv[a];
        std::ifstream m(bin_dir + "/" + d.name + ".meta");
        if (!m) { std::cerr << "missing meta for " << d.name << "\n"; return 1; }
        m >> d.lo >> d.hi >> d.trade_start >> d.stop_entry >> d.flatten_at >> d.warmup;
        d.tlt = read_bin(bin_dir + "/" + d.name + "_TLT.bin");
        d.zb = read_bin(bin_dir + "/" + d.name + "_ZB.bin");
        days.push_back(std::move(d));
    }

    FILE* fd = std::fopen((out_dir + "/daily.csv").c_str(), "w");
    FILE* ff = std::fopen((out_dir + "/fills.csv").c_str(), "w");
    if (!fd || !ff) { std::cerr << "cannot write to " << out_dir << "\n"; return 1; }
    std::fprintf(fd, "id,day,orders,fills,shares,pnl_gross,fees,pnl_net,end_position\n");
    std::fprintf(ff, "id,day,t,side,qty,price,fee,sent_t,tag,signal\n");

    // Configs are independent: run them on all cores, then write results in config order
    std::vector<std::vector<DayResult>> results(configs.size());
    unsigned n_threads = std::max(1u, std::thread::hardware_concurrency());
    std::vector<std::thread> pool;
    std::atomic<size_t> next{0};
    for (unsigned w = 0; w < std::min<size_t>(n_threads, configs.size()); ++w)
        pool.emplace_back([&] {
            for (size_t j; (j = next++) < configs.size();) {
                const Config& c = configs[j];
                Engine eng(c);
                for (const Day& d : days) {
                    std::unique_ptr<Strategy> strat;
                    if (c.strategy == 1) strat = std::make_unique<LinearSignalTaker>(c);
                    else strat = std::make_unique<LinearLeadLagTaker>(c);
                    results[j].push_back(eng.run_day(d, *strat));
                }
            }
        });
    for (auto& t : pool) t.join();

    for (size_t j = 0; j < configs.size(); ++j) {
        const Config& c = configs[j];
        for (const DayResult& r : results[j]) {
            std::fprintf(fd, "%s,%s,%lld,%lld,%lld,%.10g,%.10g,%.10g,%lld\n", c.id.c_str(), r.day.c_str(),
                         (long long)r.orders_sent, (long long)r.orders_filled, (long long)r.shares,
                         r.pnl_gross, r.fees, r.pnl_net, (long long)r.end_position);
            for (const Fill& f : r.fills)
                std::fprintf(ff, "%s,%s,%lld,%d,%lld,%.10g,%.10g,%lld,%s,%.10g\n", c.id.c_str(), r.day.c_str(),
                             (long long)f.t, f.side, (long long)f.qty, f.price, f.fee, (long long)f.sent_t,
                             f.tag.c_str(), f.signal);
        }
    }
    std::fclose(fd); std::fclose(ff);
    return 0;
}
