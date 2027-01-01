// Joins the roads written by scripts/build_routes.py into a network that app/routes.py can search in a moment, and
// writes it as one file. Runs only on the builder's computer, never on the drive.
//
//   routes OUT.bin '{"name": ...}' < list-of-pieces
//
// 1. Read the roads and cut them at the crossings.            4. Work out shortcuts ("contraction hierarchy",
// 2. Join pieces that only follow each other.                     Geisberger et al. 2008): the search then climbs from
// 3. A state is "driving on road e in this direction"; a          both ends to ever more important roads and meets there.
//    move goes from one state to the next, so turns can       5. Write everything as plain arrays (docs/MAPS.md).
//    cost time or be forbidden, and nobody turns round
//    except at a dead end.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <queue>
#include <string>
#include <tuple>
#include <unordered_map>
#include <vector>
using namespace std;
typedef uint64_t u64; typedef uint32_t u32; typedef uint16_t u16; typedef uint8_t u8;
const u32 NONE = 0xffffffff;
const double METER = 111195;              // one degree of latitude
struct P { double x, y; };

[[noreturn]] void stop(const string &why) { cerr << why << "\n"; exit(1); }

// ---- the roads as read, cut at the crossings ----
struct Piece {
  u32 a, b;                               // crossings at its ends
  u32 name, road;                         // texts
  u8 cls, link, ways;                     // ways: 1 = a to b, 2 = b to a
  u64 segA, segB;                         // the road (Overture segment) at each end, and whether it runs along the piece there
  u8 alongA, alongB;
  u32 signAB, signBA;                     // exit sign seen when driving into the piece
  double meters, seconds;
  vector<P> line;
  bool gone = false;
};
struct Turn { u64 from, to; u8 heading, back; };
struct Sign { u64 to; u8 back; u32 text; };

vector<string> texts{""};
unordered_map<string, u32> text_ids{{"", 0}};
u32 text_id(const string &s) {
  auto [it, fresh] = text_ids.try_emplace(s, texts.size());
  if (fresh) texts.push_back(s);
  return it->second;
}

double far(P p, P q) {
  double dy = (q.y - p.y) * METER, dx = (q.x - p.x) * METER * cos((p.y + q.y) * M_PI / 360);
  return sqrt(dx * dx + dy * dy);
}
double course(P p, P q) { return atan2((q.x - p.x) * cos((p.y + q.y) * M_PI / 360), q.y - p.y) * 180 / M_PI; }
double bend(double a, double b) { double d = fabs(fmod(b - a + 540, 360) - 180); return d; }

// Direction at the start (or the end, looking forward) of a line, taken over its first 20 m.
double heading(const vector<P> &l, bool atEnd, bool reversed) {
  double left = 20; P from, to;
  bool fromBack = atEnd != reversed;       // which end of the stored line
  int n = l.size(), i = fromBack ? n - 1 : 0, step = fromBack ? -1 : 1;
  P end = l[i], other = end;
  while (i + step >= 0 && i + step < n && left > 0) { left -= far(l[i], l[i + step]); i += step; other = l[i]; }
  if (atEnd) { from = other; to = end; } else { from = end; to = other; }
  return course(from, to);
}

// Ordinary speeds in km/h. The limit, where known, is rarely reached outside motorways; winding roads are slower.
double speed(u8 cls, u8 link, u8 limit, const vector<P> &line, double meters) {
  static const double usual[] = {100, 80, 62, 52, 42}, share[] = {.95, .9, .82, .8, .78};
  double v = limit ? max(15., limit * share[cls]) : usual[cls];
  if (link) v = min(v, cls == 0 ? 60. : 40.);
  double turning = 0;
  for (size_t i = 2; i < line.size(); i++)
    if (far(line[i - 2], line[i - 1]) > 2 && far(line[i - 1], line[i]) > 2) turning += bend(course(line[i - 2], line[i - 1]), course(line[i - 1], line[i]));
  double perKm = turning / max(.2, meters / 1000);
  if (!link && perKm > 150) v = min(v, max(24., 75 - perKm / 18));       // a mountain road
  return v;
}

struct Reader {
  string data; size_t at = 0;
  template <class T> T get() { T v; if (at + sizeof v > data.size()) stop("A piece ends too early"); memcpy(&v, &data[at], sizeof v); at += sizeof v; return v; }
  string str(size_t n) { string s = data.substr(at, n); at += n; return s; }
};

vector<Piece> pieces;
unordered_map<u64, u32> crossing;
unordered_map<u64, vector<Sign>> signs;    // by crossing key
unordered_map<u64, vector<Turn>> turns;
vector<u64> crossing_key;

u32 crossing_id(u64 k) {
  auto [it, fresh] = crossing.try_emplace(k, crossing_key.size());
  if (fresh) crossing_key.push_back(k);
  return it->second;
}

void read_roads(const string &path) {
  ifstream in(path, ios::binary);
  if (!in) stop("Cannot read " + path);
  Reader r; r.data.assign(istreambuf_iterator<char>(in), {});
  while (r.at < r.data.size()) {
    u64 seg = r.get<u64>(); u8 cls = r.get<u8>(), link = r.get<u8>();
    u16 nameLen = r.get<u16>(), roadLen = r.get<u16>(), count = r.get<u16>();
    u32 name = text_id(r.str(nameLen)), road = text_id(r.str(roadLen));
    vector<pair<u64, double>> at(count);
    for (auto &c : at) { c.first = r.get<u64>(); c.second = r.get<double>(); }
    vector<pair<u8, u8>> span(count - 1);
    for (auto &s : span) { s.first = r.get<u8>(); s.second = r.get<u8>(); }
    u16 signCount = r.get<u16>(), turnCount = r.get<u16>();
    for (int i = 0; i < signCount; i++) {
      u64 where = r.get<u64>(), to = r.get<u64>(); u8 back = r.get<u8>(); u16 n = r.get<u16>();
      signs[where].push_back({to, back, text_id(r.str(n))});
    }
    for (int i = 0; i < turnCount; i++) {
      u64 where = r.get<u64>(), to = r.get<u64>(); u8 head = r.get<u8>(), back = r.get<u8>();
      turns[where].push_back({seg, to, head, back});
    }
    u32 n = r.get<u32>();
    vector<P> line(n);
    for (auto &p : line) { p.x = r.get<double>(); p.y = r.get<double>(); }
    vector<double> along(n, 0);
    for (u32 i = 1; i < n; i++) along[i] = along[i - 1] + far(line[i - 1], line[i]);
    u32 next = 1;
    auto spot = [&](double d, u32 &i) {    // the point d meters along; i: the first corner after it
      while (i < n - 1 && along[i] <= d + .5) i++;
      double span = along[i] - along[i - 1], f = span > 0 ? min(1., max(0., (d - along[i - 1]) / span)) : 0;
      return P{line[i - 1].x + f * (line[i].x - line[i - 1].x), line[i - 1].y + f * (line[i].y - line[i - 1].y)};
    };
    P here = spot(at[0].second * along[n - 1], next);
    for (int i = 0; i + 1 < count; i++) {
      Piece p; p.line.push_back(here);
      double end = at[i + 1].second * along[n - 1];
      u32 k = next; P there = i + 2 == count && at[i + 1].second >= 1 ? line[n - 1] : spot(end, k);
      for (u32 j = next; j < n && along[j] < end - .5; j++) p.line.push_back(line[j]);
      p.line.push_back(there); here = there; next = k;
      if (!span[i].first || at[i].first == at[i + 1].first) continue;
      p.a = crossing_id(at[i].first); p.b = crossing_id(at[i + 1].first);
      p.name = name; p.road = road; p.cls = cls; p.link = link; p.ways = span[i].first;
      p.segA = p.segB = seg; p.alongA = p.alongB = 1; p.signAB = p.signBA = 0;
      p.meters = 0;
      for (size_t j = 1; j < p.line.size(); j++) p.meters += far(p.line[j - 1], p.line[j]);
      p.seconds = p.meters / speed(cls, link, span[i].second, p.line, p.meters) * 3.6;
      pieces.push_back(move(p));
    }
  }
}

// ---- joining pieces that only follow each other ----
void turn_round(Piece &p) {
  swap(p.a, p.b); swap(p.segA, p.segB); swap(p.alongA, p.alongB); swap(p.signAB, p.signBA);
  p.alongA ^= 1; p.alongB ^= 1;
  p.ways = (p.ways & 1) << 1 | p.ways >> 1;
  reverse(p.line.begin(), p.line.end());
}

void join_pieces() {
  vector<vector<u32>> at(crossing_key.size());
  for (u32 i = 0; i < pieces.size(); i++) { at[pieces[i].a].push_back(i); at[pieces[i].b].push_back(i); }
  for (u32 v = 0; v < at.size(); v++) {
    if (at[v].size() != 2 || at[v][0] == at[v][1] || turns.count(crossing_key[v])) continue;
    u32 i = at[v][0], j = at[v][1];
    Piece &p = pieces[i], &q = pieces[j];
    if (p.name != q.name || p.road != q.road || p.cls != q.cls || p.link != q.link) continue;
    if (p.b != v) turn_round(p);
    if (q.a != v) turn_round(q);
    if (p.ways != q.ways || p.a == q.b) continue;
    p.line.insert(p.line.end(), q.line.begin() + 1, q.line.end());
    p.b = q.b; p.segB = q.segB; p.alongB = q.alongB; p.meters += q.meters; p.seconds += q.seconds;
    if (!p.signAB) p.signAB = q.signAB;
    p.signBA = q.signBA ? q.signBA : p.signBA;
    for (u32 &e : at[q.b]) if (e == j) e = i;
    at[v].clear(); q.gone = true; vector<P>().swap(q.line);
  }
  pieces.erase(remove_if(pieces.begin(), pieces.end(), [](const Piece &p) { return p.gone; }), pieces.end());
}

// ---- states and moves ----  state 2e: road e from a to b; 2e+1: from b to a
struct Arc { u32 to, cost; };
vector<vector<Arc>> moves;
u32 tenths(double s) { return max(1u, (u32)lround(s * 10)); }

void make_moves() {
  vector<vector<u32>> leaving(crossing_key.size()), arriving(crossing_key.size());
  moves.assign(pieces.size() * 2, {});
  for (u32 e = 0; e < pieces.size(); e++) {
    if (pieces[e].ways & 1) { leaving[pieces[e].a].push_back(2 * e); arriving[pieces[e].b].push_back(2 * e); }
    if (pieces[e].ways & 2) { leaving[pieces[e].b].push_back(2 * e + 1); arriving[pieces[e].a].push_back(2 * e + 1); }
  }
  vector<vector<u32>> around(crossing_key.size());
  for (u32 e = 0; e < pieces.size(); e++) { around[pieces[e].a].push_back(e); around[pieces[e].b].push_back(e); }
  size_t forbidden = 0, count = 0;
  for (u32 v = 0; v < leaving.size(); v++) {
    auto bad = turns.find(crossing_key[v]);
    auto seen = signs.find(crossing_key[v]);
    if (seen != signs.end()) for (u32 f : leaving[v]) {
      Piece &p = pieces[f / 2];
      for (auto &s : seen->second)
        if (s.to == (f & 1 ? p.segB : p.segA) && s.back != ((f & 1 ? !p.alongB : p.alongA) ? 1 : 0)) (f & 1 ? p.signBA : p.signAB) = s.text;
    }
    bool real = around[v].size() > 2;
    for (u32 e : arriving[v]) {
      const Piece &p = pieces[e / 2];
      double in = heading(p.line, true, e & 1);
      for (u32 f : leaving[v]) {
        if (f == (e ^ 1)) continue;
        const Piece &q = pieces[f / 2];
        if (bad != turns.end()) {
          u64 from = e & 1 ? p.segA : p.segB, to = f & 1 ? q.segB : q.segA;
          bool fromAlong = e & 1 ? !p.alongA : p.alongB, toAlong = f & 1 ? !q.alongB : q.alongA, no = false;
          for (auto &t : bad->second) no |= t.from == from && t.to == to && (t.heading & (fromAlong ? 1 : 2)) && t.back == !toAlong;
          if (no) { forbidden++; continue; }
        }
        double a = bend(in, heading(q.line, false, f & 1)), extra = 0;
        bool free = (p.cls == 0 || p.link) && (q.cls == 0 || q.link);
        if (real && !free) extra = 1.5 + (a < 30 ? 0 : a < 60 ? 2 : a < 130 ? 6 : 15);
        if (a > 150) extra += 15;
        moves[e].push_back({f, tenths(p.seconds + extra)}); count++;
      }
      if (moves[e].empty() && p.ways == 3) { moves[e].push_back({e ^ 1, tenths(p.seconds + 30)}); count++; }     // a dead end
    }
  }
  cerr << count << " moves, " << forbidden << " forbidden turns\n";
}

// Groups of states from which each can reach all others; 0 is the largest. Small loose ends are left out.
vector<u32> groups() {
  u32 n = moves.size(), clock = 0;
  vector<u32> low(n, 0), num(n, 0), group(n, NONE), at(n, 0), stack, path;
  vector<u32> size; vector<double> km;
  for (u32 s = 0; s < n; s++) {
    if (num[s] || moves[s].empty()) continue;
    path.push_back(s); num[s] = low[s] = ++clock; stack.push_back(s);
    while (!path.empty()) {
      u32 v = path.back();
      if (at[v] < moves[v].size()) {
        u32 w = moves[v][at[v]++].to;
        if (!num[w]) { num[w] = low[w] = ++clock; stack.push_back(w); path.push_back(w); }
        else if (group[w] == NONE) low[v] = min(low[v], num[w]);
      } else {
        path.pop_back();
        if (!path.empty()) low[path.back()] = min(low[path.back()], low[v]);
        if (low[v] == num[v]) {
          double sum = 0; u32 many = 0, w;
          do { w = stack.back(); stack.pop_back(); group[w] = size.size(); many++; sum += pieces[w / 2].meters / 2000; } while (w != v);
          size.push_back(many); km.push_back(sum);
        }
      }
    }
  }
  vector<u32> order(size.size()), rank(size.size(), NONE);
  for (u32 i = 0; i < order.size(); i++) order[i] = i;
  stable_sort(order.begin(), order.end(), [&](u32 a, u32 b) { return km[a] > km[b]; });
  u32 kept = 0;
  for (u32 g : order) if (km[g] >= 5 && kept < 65535) rank[g] = kept++;
  cerr << kept << " separate networks; the largest:";
  for (u32 i = 0; i < min<u32>(12, kept); i++) cerr << " " << lround(km[order[i]]);
  cerr << " km\n";
  for (auto &g : group) if (g != NONE) g = rank[g];
  return group;
}

// ---- shortcuts ----
struct Edge { u32 to, cost, mid; u16 hops; };
struct Shortcuts {
  u32 n; vector<vector<Edge>> out, in;           // between states that are still there; kept as they were when a state goes
  vector<u32> rank, level;
  vector<u32> dist, mark, goal; u32 stamp = 0;
  priority_queue<pair<u32, u32>, vector<pair<u32, u32>>, greater<>> heap;

  static void put(vector<Edge> &list, Edge e) {
    for (auto &x : list) if (x.to == e.to) { if (e.cost < x.cost) x = e; return; }
    list.push_back(e);
  }
  static void drop(vector<Edge> &list, u32 to) {
    for (size_t i = 0; i < list.size(); i++) if (list[i].to == to) { list[i] = list.back(); list.pop_back(); return; }
  }
  // Shortest ways from s without v, as far as limit, until all states that v leads to are reached.
  void look(u32 s, u32 v, u32 limit, u32 most) {
    stamp++; u32 open = 0;
    for (auto &e : out[v]) if (e.to != s) { goal[e.to] = stamp; open++; } heap = {}; dist[s] = 0; mark[s] = stamp; heap.push({0, s});
    for (u32 done = 0; !heap.empty() && done < most; done++) {
      auto [d, u] = heap.top(); heap.pop();
      if (d > dist[u]) { done--; continue; }
      if (d > limit || (goal[u] == stamp && --open == 0)) break;
      for (auto &e : out[u]) if (e.to != v) {
        u32 x = d + e.cost;
        if (x <= limit && (mark[e.to] != stamp || x < dist[e.to])) { mark[e.to] = stamp; dist[e.to] = x; heap.push({x, e.to}); }
      }
    }
  }
  // Takes v out (or only counts): which neighbours then need a shortcut?
  float contract(u32 v, bool really) {
    u32 added = 0, hops = 0, had = out[v].size() + in[v].size(), hadHops = 0, top = 0;
    for (auto &e : out[v]) { top = max(top, e.cost); hadHops += e.hops; }
    for (auto &e : in[v]) hadHops += e.hops;
    vector<tuple<u32, Edge>> fresh;
    for (auto &a : in[v]) {
      if (out[v].empty() || (out[v].size() == 1 && out[v][0].to == a.to)) continue;
      look(a.to, v, a.cost + top, really ? 400 : 60);
      for (auto &b : out[v]) if (b.to != a.to) {
        u32 c = a.cost + b.cost;
        if (mark[b.to] == stamp && dist[b.to] <= c) continue;
        added++; u16 h = min(60000, a.hops + b.hops); hops += h;
        if (really) fresh.push_back({a.to, Edge{b.to, c, v, h}});
      }
    }
    if (really) {
      for (auto &a : in[v]) { drop(out[a.to], v); level[a.to] = max(level[a.to], level[v] + 1); }
      for (auto &b : out[v]) { drop(in[b.to], v); level[b.to] = max(level[b.to], level[v] + 1); }
      for (auto &[u, e] : fresh) { put(out[u], e); put(in[e.to], Edge{u, e.cost, e.mid, e.hops}); }
    }
    return had ? level[v] + 2.f * added / had + 1.f * hops / max(1u, hadHops) : level[v];
  }
  void run() {
    rank.assign(n, 0); level.assign(n, 0); dist.assign(n, 0); mark.assign(n, 0); goal.assign(n, 0);
    priority_queue<pair<float, u32>, vector<pair<float, u32>>, greater<>> queue;
    for (u32 v = 0; v < n; v++) queue.push({contract(v, false), v});
    cerr << "shortcuts: ";
    for (u32 done = 0; !queue.empty();) {
      u32 v = queue.top().second; queue.pop();
      float now = contract(v, false);
      if (!queue.empty() && now > queue.top().first) { queue.push({now, v}); continue; }
      contract(v, true); rank[v] = done++;
      if (done % max(1u, n / 20) == 0) cerr << done * 100ull / n << "% " << flush;
    }
    cerr << "\n";
  }
};

// ---- writing ----
struct Writer {
  ofstream out; string index; u64 at = 0;
  template <class T> void add(const char *name, const vector<T> &v, const char *kind) {
    char line[160]; snprintf(line, sizeof line, "%s\"%s\": [%llu, %zu, \"%s\"]", index.empty() ? "" : ", ", name, (unsigned long long)at, v.size(), kind);
    index += line;
    u64 bytes = v.size() * sizeof(T);
    out.write((const char *)v.data(), bytes); at += bytes;
    while (at % 8) { out.put(0); at++; }
  }
};
void varint(vector<u8> &out, int64_t v) {
  u64 z = (u64)(v << 1) ^ (u64)(v >> 63);
  while (z > 127) { out.push_back((z & 127) | 128); z >>= 7; }
  out.push_back(z);
}
// Fewer corners: none that lies within `most` meters of the line without it.
void simplify(const vector<P> &l, size_t a, size_t b, double most, vector<u8> &keep) {
  vector<pair<size_t, size_t>> todo{{a, b}};
  while (!todo.empty()) {
    auto [i, j] = todo.back(); todo.pop_back();
    double worst = 0; size_t at = 0, n = j - i;
    if (n < 2) continue;
    double c = cos(l[i].y * M_PI / 180), x = (l[j].x - l[i].x) * c, y = l[j].y - l[i].y, len = x * x + y * y;
    for (size_t k = i + 1; k < j; k++) {
      double px = (l[k].x - l[i].x) * c, py = l[k].y - l[i].y, f = len > 0 ? min(1., max(0., (px * x + py * y) / len)) : 0;
      double d = hypot(px - f * x, py - f * y) * METER;
      if (d > worst) { worst = d; at = k; }
    }
    if (worst > most) { keep[at] = 1; todo.push_back({i, at}); todo.push_back({at, j}); }
  }
}
u64 curve(P p) {                          // Morton order: roads near each other come near each other in the file
  u32 x = (p.x + 180) / 360 * 4294967295., y = (p.y + 90) / 180 * 4294967295.; u64 k = 0;
  for (int i = 31; i >= 0; i--) k = k << 2 | (x >> i & 1) << 1 | (y >> i & 1);
  return k;
}

int main(int argc, char **argv) {
  if (argc != 3) stop("routes OUT.bin ABOUT < list of pieces");
  string path;
  while (getline(cin, path)) if (!path.empty()) read_roads(path);
  cerr << pieces.size() << " pieces of road, " << crossing_key.size() << " crossings\n";
  unordered_map<u64, u32>().swap(crossing);
  join_pieces(); join_pieces();
  cerr << pieces.size() << " roads between crossings\n";
  make_moves();
  vector<u32> group = groups();

  // Only roads in a network that is kept, in map order.
  vector<u32> order; vector<u64> place(pieces.size());
  for (u32 e = 0; e < pieces.size(); e++) { place[e] = curve(pieces[e].line[0]); if (group[2 * e] != NONE || group[2 * e + 1] != NONE) order.push_back(e); }
  sort(order.begin(), order.end(), [&](u32 a, u32 b) { return place[a] < place[b]; });
  vector<u32> state(moves.size(), NONE), old;
  for (u32 i = 0; i < order.size(); i++) for (u32 d = 0; d < 2; d++) if (group[2 * order[i] + d] != NONE) { state[2 * order[i] + d] = old.size(); old.push_back(2 * i + d); }

  Shortcuts s; s.n = old.size(); s.out.resize(s.n); s.in.resize(s.n);
  for (u32 v = 0; v < moves.size(); v++) if (state[v] != NONE)
    for (auto &a : moves[v]) if (state[a.to] != NONE && group[a.to] == group[v]) {
      Shortcuts::put(s.out[state[v]], {state[a.to], a.cost, NONE, 1});
      Shortcuts::put(s.in[state[a.to]], {state[v], a.cost, NONE, 1});
    }
  vector<vector<Arc>>().swap(moves);
  cerr << s.n << " states\n";
  s.run();

  // States are numbered anew, the most important first: a search reads mostly the beginning of the lists.
  vector<u32> now(s.n), was(s.n);
  for (u32 v = 0; v < s.n; v++) { now[v] = s.n - 1 - s.rank[v]; was[now[v]] = v; }
  Writer w; w.out.open(argv[1], ios::binary);
  if (!w.out) stop(string("Cannot write ") + argv[1]);
  u64 blank[2] = {0, 0}; w.out.write((char *)blank, 16);
  for (int side = 0; side < 2; side++) {
    auto &lists = side ? s.in : s.out;
    vector<u32> first{0}, head, cost, mid;
    for (u32 i = 0; i < s.n; i++) {
      for (auto &e : lists[was[i]]) { head.push_back(now[e.to]); cost.push_back(e.cost); mid.push_back(e.mid == NONE ? NONE : now[e.mid]); }
      first.push_back(head.size());
    }
    w.add(side ? "in_first" : "out_first", first, "I"); w.add(side ? "in_state" : "out_state", head, "I");
    w.add(side ? "in_cost" : "out_cost", cost, "I"); w.add(side ? "in_mid" : "out_mid", mid, "I");
  }
  vector<u32> stateRoad(s.n), roadState(order.size() * 2, NONE);
  for (u32 i = 0; i < s.n; i++) { stateRoad[i] = old[was[i]]; roadState[old[was[i]]] = i; }
  w.add("state_road", stateRoad, "I"); w.add("road_state", roadState, "I");

  vector<u32> name, road, meters, seconds, net, lineAt{0}, signRoad, signText; vector<u8> kind, lines; vector<pair<u32, u32>> cells;
  const double CELL = .05;
  for (u32 i = 0; i < order.size(); i++) {
    Piece &p = pieces[order[i]];
    name.push_back(p.name); road.push_back(p.road); meters.push_back(lround(p.meters)); seconds.push_back(tenths(p.seconds));
    kind.push_back(p.cls | p.link << 3); net.push_back(min(group[2 * order[i]], group[2 * order[i] + 1]));
    if (p.signAB) { signRoad.push_back(2 * i); signText.push_back(p.signAB); }
    if (p.signBA) { signRoad.push_back(2 * i + 1); signText.push_back(p.signBA); }
    vector<u8> keep(p.line.size(), 0); keep.front() = keep.back() = 1;
    simplify(p.line, 0, p.line.size() - 1, 6, keep);
    int64_t x = 0, y = 0; P last{}; bool begun = false;
    for (size_t k = 0; k < p.line.size(); k++) if (keep[k]) {
      int64_t a = llround(p.line[k].x * 1e5), b = llround(p.line[k].y * 1e5);
      varint(lines, a - x); varint(lines, b - y); x = a; y = b;
      P here{a / 1e5, b / 1e5}, from = begun ? last : here; last = here; begun = true;
      int steps = max(1., ceil(max(fabs(here.x - from.x), fabs(here.y - from.y)) / CELL * 4));
      for (int t = 0; t <= steps; t++) {
        u32 row = floor((from.y + (here.y - from.y) * t / steps + 90) / CELL), col = floor((from.x + (here.x - from.x) * t / steps + 180) / CELL);
        if (cells.empty() || cells.back() != make_pair(row * 7200 + col, i)) cells.push_back({row * 7200 + col, i});
      }
    }
    lineAt.push_back(lines.size());
  }
  sort(cells.begin(), cells.end()); cells.erase(unique(cells.begin(), cells.end()), cells.end());
  vector<u32> cell, cellFirst, cellRoad;
  for (auto &[c, i] : cells) { if (cell.empty() || cell.back() != c) { cell.push_back(c); cellFirst.push_back(cellRoad.size()); } cellRoad.push_back(i); }
  cellFirst.push_back(cellRoad.size());
  vector<u32> textAt{0}; vector<u8> letters;
  for (auto &t : texts) { letters.insert(letters.end(), t.begin(), t.end()); textAt.push_back(letters.size()); }
  w.add("name", name, "I"); w.add("road", road, "I"); w.add("meters", meters, "I"); w.add("seconds", seconds, "I"); w.add("net", net, "I");
  w.add("kind", kind, "B"); w.add("line_at", lineAt, "I"); w.add("lines", lines, "B"); w.add("sign_road", signRoad, "I"); w.add("sign_text", signText, "I");
  w.add("cell", cell, "I"); w.add("cell_first", cellFirst, "I"); w.add("cell_road", cellRoad, "I"); w.add("text_at", textAt, "I"); w.add("letters", letters, "B");
  string about = string("{\"about\": ") + argv[2] + ", \"cell\": 0.05, \"parts\": {" + w.index + "}}";
  w.out.write(about.data(), about.size());
  w.out.seekp(0); w.out.write("BKROADS1", 8); u64 tail = w.at + 16; w.out.write((char *)&tail, 8);
  w.out.close();
  if (!w.out) stop("The road file could not be written");
  cerr << order.size() << " roads kept, " << texts.size() << " texts\n";
}
