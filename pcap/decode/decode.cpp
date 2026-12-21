// Decode raw exchange pcaps (read from stdin) into compact fixed-size records.
//
//   decode cme  <out_prefix> <security_ids,comma,separated>
//       CME MDP 3.0 (SBE schema 1, v13). Writes
//         <out_prefix>.cme.bin      CmeRec for book (46) and trade (48) entries of the given
//                                   security IDs, book resets, and packet-loss markers
//         <out_prefix>.secdefs.csv  every MDInstrumentDefinitionFuture54 seen (sent on Sundays)
//   decode itch <out_prefix> <SYMBOL> <prev_midnight_ns> <midnight_ns>
//       Nasdaq TotalView-ITCH 5.0 over MoldUDP64. Writes <out_prefix>.itch.bin: ItchRec for
//       the symbol's messages (locate from that day's 'R' directory message) and system events.
//       ITCH times are ns after an ET midnight; the file starts in the previous evening, so
//       each message gets whichever midnight puts it closest to its capture time.
//
// Stats go to stderr as key=value lines.

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <vector>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

using i64 = int64_t; using u64 = uint64_t; using u32 = uint32_t; using u16 = uint16_t; using u8 = uint8_t;

#pragma pack(push, 1)
struct CmeRec {               // 64 bytes
    i64 cap_ts;               // pcap capture time (ns, unix)
    i64 sending_ts;           // MDP packet SendingTime
    i64 transact_ts;          // message TransactTime
    i64 price;                // PRICE9 mantissa (price * 1e9); INT64_MAX = null
    int32_t size;             // INT32_MAX = null
    int32_t security_id;
    u32 rpt_seq;
    u32 msg_seq;              // MDP packet sequence number
    int32_t num_orders;
    u8 kind;                  // 1 book entry, 2 trade, 3 book reset (security_id 0 = whole channel), 4 packet gap
    u8 action;                // MDUpdateAction: 0 new 1 change 2 delete 3 delete-thru 4 delete-from 5 overlay
    u8 level;                 // MDPriceLevel (1-based)
    u8 entry_type;            // '0' bid '1' offer 'E' implied bid 'F' implied offer (book); '2' trade
    u8 aggressor;             // trades: 0 none 1 buy 2 sell
    u8 end_of_event;          // 1 if this is our last record before an EndOfEvent message boundary
    u8 pad[6];
};
struct ItchRec {              // 48 bytes
    i64 ts;                   // exchange time, unix ns
    i64 cap_ts;               // capture time, unix ns
    u64 ref;                  // order reference number (A F E C X D U P)
    u64 new_ref;              // U: new reference number; E/C/P/Q: match number
    u32 shares;
    u32 price;                // price * 1e4
    u8 type;                  // ITCH message type
    u8 side;                  // 'B' / 'S' (A F P)
    u8 aux;                   // C: printable, Q: cross type, H: trading state, S: event code
    u8 pad[5];
};
#pragma pack(pop)
static_assert(sizeof(CmeRec) == 64, "CmeRec size");
static_assert(sizeof(ItchRec) == 48, "ItchRec size");

// ------------------------------------------------------------------ pcap reading
struct Pcap {
    FILE* f;
    bool nanos = true;
    std::vector<u8> buf;
    explicit Pcap(FILE* fp) : f(fp), buf(1 << 18) {
        u8 gh[24];
        if (fread(gh, 1, 24, f) != 24) { fprintf(stderr, "error=no pcap header\n"); exit(1); }
        u32 magic; memcpy(&magic, gh, 4);
        if (magic == 0xa1b2c3d4) nanos = false;
        else if (magic != 0xa1b23c4d) { fprintf(stderr, "error=unsupported pcap magic %08x\n", magic); exit(1); }
    }
    // Returns UDP payload pointer/len and capture time; false at EOF.
    bool next(const u8*& payload, size_t& len, u16& dport, i64& cap_ts) {
        for (;;) {
            u8 rh[16];
            if (fread(rh, 1, 16, f) != 16) return false;
            u32 sec, frac, incl, orig; memcpy(&sec, rh, 4); memcpy(&frac, rh + 4, 4); memcpy(&incl, rh + 8, 4); memcpy(&orig, rh + 12, 4);
            if (incl > buf.size()) buf.resize(incl);
            if (fread(buf.data(), 1, incl, f) != incl) return false;
            cap_ts = i64(sec) * 1'000'000'000 + (nanos ? i64(frac) : i64(frac) * 1000);
            const u8* d = buf.data();
            size_t o = 12;
            if (incl < 14) continue;
            u16 et = u16(d[o] << 8 | d[o + 1]);
            while ((et == 0x8100 || et == 0x88A8) && o + 6 <= incl) { o += 4; et = u16(d[o] << 8 | d[o + 1]); }
            if (et != 0x0800) continue;
            size_t ip = o + 2;
            if (ip + 20 > incl || d[ip + 9] != 17) continue;        // UDP only
            size_t u = ip + (d[ip] & 0x0F) * 4;
            if (u + 8 > incl) continue;
            dport = u16(d[u + 2] << 8 | d[u + 3]);
            size_t ulen = size_t(d[u + 4] << 8 | d[u + 5]);
            if (ulen < 8 || u + ulen > incl) ulen = incl - u;     // trust the capture if the header disagrees
            payload = d + u + 8; len = ulen - 8;
            return true;
        }
    }
};

template <class T> static T rd(const u8* p) { T v; memcpy(&v, p, sizeof(T)); return v; }
static u64 be(const u8* p, int n) { u64 v = 0; for (int i = 0; i < n; ++i) v = v << 8 | p[i]; return v; }

// ------------------------------------------------------------------ CME MDP 3.0
static int run_cme(const std::string& prefix, const std::string& ids) {
    std::set<int32_t> want;
    { std::stringstream ss(ids); std::string t; while (std::getline(ss, t, ',')) if (!t.empty()) want.insert(std::stoi(t)); }
    FILE* fo = fopen((prefix + ".cme.bin").c_str(), "wb");
    FILE* fd = fopen((prefix + ".secdefs.csv").c_str(), "w");
    if (!fo || !fd) { fprintf(stderr, "error=cannot open outputs\n"); return 1; }
    fprintf(fd, "security_id,symbol,asset,security_group,appl_id,min_price_increment,display_factor,port\n");

    Pcap pc(stdin);
    const u8* p; size_t len; u16 dport; i64 cap;
    std::map<u16, u32> last_seq;
    std::set<int32_t> defs_seen;
    u64 packets = 0, gaps = 0, lost = 0, recs = 0, books = 0, trades = 0, resets = 0, defs = 0;
    bool have_pending = false; CmeRec pending{};
    auto emit = [&](const CmeRec& r) {
        if (have_pending) { fwrite(&pending, sizeof pending, 1, fo); ++recs; }
        pending = r; have_pending = true;
    };

    while (pc.next(p, len, dport, cap)) {
        if (len < 12) continue;
        ++packets;
        u32 seq = rd<u32>(p); i64 sending = i64(rd<u64>(p + 4));
        auto it = last_seq.find(dport);
        if (it != last_seq.end() && seq != it->second + 1 && seq > it->second) {
            ++gaps; lost += seq - it->second - 1;
            CmeRec g{}; g.cap_ts = cap; g.sending_ts = sending; g.kind = 4; g.msg_seq = seq; g.rpt_seq = seq - it->second - 1;
            emit(g);
        }
        if (it == last_seq.end() || seq > it->second) last_seq[dport] = seq;

        size_t i = 12;
        while (i + 10 <= len) {
            u16 msize = rd<u16>(p + i), block = rd<u16>(p + i + 2), tid = rd<u16>(p + i + 4), schema = rd<u16>(p + i + 6);
            if (msize < 10 || i + msize > len) break;
            const u8* b = p + i + 10; size_t blen = msize - 10;
            if (schema == 1 && (tid == 46 || tid == 48) && blen >= block + 3u) {
                i64 tt = i64(rd<u64>(b)); u8 mei = b[8];
                u16 eb = rd<u16>(b + block); u8 n = b[block + 2];
                const u8* e = b + block + 3;
                for (int k = 0; k < n && size_t(e - b) + eb <= blen; ++k, e += eb) {
                    int32_t sid = rd<int32_t>(e + 12);
                    if (tid == 46 && e[26] == 'J') {  // book reset for one instrument
                        if (!want.count(sid)) continue;
                        CmeRec r{}; r.cap_ts = cap; r.sending_ts = sending; r.transact_ts = tt; r.kind = 3;
                        r.security_id = sid; r.msg_seq = seq; emit(r); ++resets; continue;
                    }
                    if (!want.count(sid)) continue;
                    CmeRec r{};
                    r.cap_ts = cap; r.sending_ts = sending; r.transact_ts = tt;
                    r.price = rd<i64>(e); r.size = rd<int32_t>(e + 8); r.security_id = sid;
                    r.rpt_seq = rd<u32>(e + 16); r.num_orders = rd<int32_t>(e + 20); r.msg_seq = seq;
                    if (tid == 46) { r.kind = 1; r.level = e[24]; r.action = e[25]; r.entry_type = e[26]; ++books; }
                    else { r.kind = 2; r.aggressor = e[24]; r.action = e[25]; r.entry_type = '2'; ++trades; }
                    emit(r);
                }
                if ((mei & 0x80) && have_pending) pending.end_of_event = 1;
            } else if (schema == 1 && tid == 4) {     // ChannelReset4: every book on the channel
                CmeRec r{}; r.cap_ts = cap; r.sending_ts = sending; r.transact_ts = i64(rd<u64>(b)); r.kind = 3;
                r.msg_seq = seq; emit(r); ++resets;
            } else if (schema == 1 && tid == 54 && blen >= 107) {
                int32_t sid = rd<int32_t>(b + 55);
                if (defs_seen.insert(sid).second) {
                    auto str = [&](size_t off, size_t n) { std::string s(reinterpret_cast<const char*>(b + off), n); s.erase(s.find_last_not_of(std::string(" \0", 2)) + 1); return s; };
                    std::string sym = str(35, 20), asset = str(29, 6), grp = str(23, 6);
                    for (auto* s : {&sym, &asset, &grp}) { size_t z = s->find('\0'); if (z != std::string::npos) s->resize(z); }
                    fprintf(fd, "%d,%s,%s,%s,%d,%.9f,%.9f,%u\n", sid, sym.c_str(), asset.c_str(), grp.c_str(),
                            int(rd<int16_t>(b + 15)), rd<i64>(b + 91) * 1e-9, rd<i64>(b + 99) * 1e-9, unsigned(dport));
                    ++defs;
                }
            }
            if ((schema == 1) && tid != 46 && tid != 48 && have_pending && blen > 8) {
                // most incremental messages start with TransactTime + MatchEventIndicator
                if ((tid == 37 || tid == 47 || tid == 49 || tid == 50 || tid == 51) && (b[8] & 0x80)) pending.end_of_event = 1;
            }
            i += msize;
        }
    }
    if (have_pending) { fwrite(&pending, sizeof pending, 1, fo); ++recs; }
    fclose(fo); fclose(fd);
    fprintf(stderr, "packets=%llu\nrecords=%llu\nbook_entries=%llu\ntrades=%llu\nresets=%llu\nseq_gaps=%llu\nlost_packets=%llu\ndefinitions=%llu\n",
            (unsigned long long)packets, (unsigned long long)recs, (unsigned long long)books, (unsigned long long)trades,
            (unsigned long long)resets, (unsigned long long)gaps, (unsigned long long)lost, (unsigned long long)defs);
    return 0;
}

// ------------------------------------------------------------------ Nasdaq ITCH 5.0
static int run_itch(const std::string& prefix, std::string symbol, i64 mid_prev, i64 mid_day) {
    symbol.resize(8, ' ');
    FILE* fo = fopen((prefix + ".itch.bin").c_str(), "wb");
    if (!fo) { fprintf(stderr, "error=cannot open output\n"); return 1; }
    Pcap pc(stdin);
    const u8* p; size_t len; u16 dport; i64 cap;
    int locate = -1;
    u64 packets = 0, msgs = 0, recs = 0, eos = 0;
    std::map<char, u64> by_type;
    while (pc.next(p, len, dport, cap)) {
        if (len < 20) continue;
        ++packets;
        u16 cnt = u16(be(p + 18, 2));
        if (cnt == 0xFFFF) { ++eos; continue; }
        size_t i = 20;
        for (int k = 0; k < cnt && i + 2 <= len; ++k) {
            size_t ml = size_t(be(p + i, 2));
            const u8* m = p + i + 2;
            i += 2 + ml;
            if (i > len || ml < 11) break;
            ++msgs;
            char t = char(m[0]);
            int loc = int(be(m + 1, 2));
            if (t == 'R' && ml >= 19 && memcmp(m + 11, symbol.data(), 8) == 0) locate = loc;
            bool system = (t == 'S');
            if (!system && (locate < 0 || loc != locate)) continue;
            i64 its = i64(be(m + 5, 6));
            i64 a = mid_prev + its, b2 = mid_day + its;
            ItchRec r{};
            r.ts = (llabs(cap - a) < llabs(cap - b2)) ? a : b2;
            r.cap_ts = cap; r.type = u8(t);
            switch (t) {
                case 'A': case 'F':
                    r.ref = be(m + 11, 8); r.side = m[19]; r.shares = u32(be(m + 20, 4)); r.price = u32(be(m + 32, 4)); break;
                case 'E':
                    r.ref = be(m + 11, 8); r.shares = u32(be(m + 19, 4)); r.new_ref = be(m + 23, 8); break;
                case 'C':
                    r.ref = be(m + 11, 8); r.shares = u32(be(m + 19, 4)); r.new_ref = be(m + 23, 8); r.aux = m[31];
                    r.price = u32(be(m + 32, 4)); break;
                case 'X':
                    r.ref = be(m + 11, 8); r.shares = u32(be(m + 19, 4)); break;
                case 'D':
                    r.ref = be(m + 11, 8); break;
                case 'U':
                    r.ref = be(m + 11, 8); r.new_ref = be(m + 19, 8); r.shares = u32(be(m + 27, 4)); r.price = u32(be(m + 31, 4)); break;
                case 'P':
                    r.ref = be(m + 11, 8); r.side = m[19]; r.shares = u32(be(m + 20, 4)); r.price = u32(be(m + 32, 4));
                    r.new_ref = be(m + 36, 8); break;
                case 'Q': {
                    u64 sh = be(m + 11, 8); r.shares = sh > 0xFFFFFFFFull ? 0xFFFFFFFFu : u32(sh);
                    r.price = u32(be(m + 27, 4)); r.new_ref = be(m + 31, 8); r.aux = m[39]; break;
                }
                case 'H': r.aux = m[19]; break;
                case 'S': r.aux = m[11]; break;
                default: continue;   // I (imbalance), L, Y, R, ...: not needed by the engine
            }
            fwrite(&r, sizeof r, 1, fo); ++recs; ++by_type[t];
        }
    }
    fclose(fo);
    fprintf(stderr, "packets=%llu\nmessages=%llu\nrecords=%llu\nlocate=%d\nend_of_session=%llu\n",
            (unsigned long long)packets, (unsigned long long)msgs, (unsigned long long)recs, locate, (unsigned long long)eos);
    for (auto& [t, n] : by_type) fprintf(stderr, "type_%c=%llu\n", t, (unsigned long long)n);
    if (locate < 0) { fprintf(stderr, "error=symbol not found in stock directory\n"); return 2; }
    return 0;
}

int main(int argc, char** argv) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
#endif
    static char inbuf[1 << 22];
    setvbuf(stdin, inbuf, _IOFBF, sizeof inbuf);
    if (argc >= 4 && std::string(argv[1]) == "cme") return run_cme(argv[2], argv[3]);
    if (argc >= 6 && std::string(argv[1]) == "itch") return run_itch(argv[2], argv[3], std::stoll(argv[4]), std::stoll(argv[5]));
    fprintf(stderr, "usage: decode cme <out_prefix> <ids> | decode itch <out_prefix> <SYMBOL> <prev_midnight_ns> <midnight_ns>\n");
    return 1;
}
