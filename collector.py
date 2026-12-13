#!/usr/bin/env python3
"""
Habbo marketplace collector + deal analyser (Python 3.9+, standard library only).

One command does a whole cycle:   python collector.py run

  1. polls Habbo's public marketplace stats endpoint (busy items every run, everything about once a day)
  2. stores the daily average prices in a SQLite file for up to 6 months
  3. finds items whose cheapest listing is far under their *robust* average, ignoring manipulated days
  4. writes site/data.json (+ copies web/index.html) for the website
  5. sends a push notification (ntfy and/or Discord) for strong deals it hasn't told you about yet
"""
import argparse, gzip, json, os, re, shutil, sqlite3, sys, time, urllib.request, urllib.error
from datetime import date, datetime, timedelta, timezone
from itertools import groupby

UA = "habbo-deal-tracker/2.0 (personal use, low rate)"
BATCH = 25  # API limit: 25 floor + 25 wall items per request

DEFAULTS = dict(
    hotel="com", rate_per_min=12, max_minutes=110, busy_min_sold30=3, full_every_hours=22,
    catalogue_every_hours=24, keep_days=200,
    fee_pct=5.0,                 # Habbo's fee is progressive and not published: this is a cautious guess
    min_price=30, min_profit=15, min_roi_pct=15, min_sold_day=1.0, max_supply_days=20,
    alert_discount=25,           # % under the robust average needed for a push notification
    low_history_extra=10,        # extra % required while fewer than 60 days of history are stored
    show_min_discount=5, max_rows=1500, max_charts=500,
    exclude_ltd=True,
    ltd_regex=r"(^|[_\W])ltd([_\W\d]|$)|limited edition",
    wearable_regex=r"cloth|wearable|apparel",
)


# ------------------------------------------------------------------ small helpers
def now(): return int(time.time())
def today(): return datetime.now(timezone.utc).date()
def num(x, d=0.0):
    try: return float(x)
    except (TypeError, ValueError): return d
def truthy(v): return str(v).strip().lower() in ("1", "true", "yes", "y")

def parse_day(v):
    try:
        f = float(v)
        if f > 1e11: f /= 1000
        return datetime.fromtimestamp(f, timezone.utc).date()
    except (TypeError, ValueError): pass
    try: return date.fromisoformat(str(v)[:10])
    except ValueError: return today()

def load_cfg(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update({k: v for k, v in json.load(open(path, encoding="utf-8")).items() if not k.startswith("_")})
    return cfg


# ------------------------------------------------------------------ database
def db_open(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS items(classname TEXT PRIMARY KEY, name TEXT, kind TEXT, tag TEXT DEFAULT '',
        excluded INTEGER DEFAULT 0, checked_at INTEGER DEFAULT 0, sold30 REAL DEFAULT 0,
        cur_price REAL DEFAULT 0, cur_offers INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS daily(classname TEXT, day TEXT, avg REAL, sold INTEGER, PRIMARY KEY(classname, day));
    CREATE TABLE IF NOT EXISTS alerts(classname TEXT, price REAL, ts INTEGER);
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
    """)
    return c

def meta_get(c, k, d=None):
    r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else d
def meta_set(c, k, v):
    c.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v))); c.commit()


# ------------------------------------------------------------------ network
class ApiError(Exception): pass

class Api:
    def __init__(self, hotel, base=None, rate=12):
        self.base = (base or f"https://www.habbo.{hotel}").rstrip("/")
        self.gap = 60.0 / max(1, rate); self.last = 0.0

    def _wait(self):
        d = self.gap - (time.time() - self.last)
        if d > 0: time.sleep(d)
        self.last = time.time()

    def stats(self, room, wall):
        body = json.dumps({"roomItems": [{"item": i} for i in room],
                           "wallItems": [{"item": i} for i in wall]}).encode()
        err = None
        for attempt in range(4):
            self._wait()
            req = urllib.request.Request(self.base + "/api/public/marketplace/stats/batch", data=body,
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.loads(r.read().decode("utf-8"))
            except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, OSError) as e:
                err = e; wait = 20 * (attempt + 1)
                print(f"  request failed ({e}); waiting {wait}s", file=sys.stderr)
                if "403" in str(e) and attempt >= 1: break  # looks like a block, don't hammer
                time.sleep(wait)
        raise ApiError(str(err))

    def furnidata(self):
        req = urllib.request.Request(self.base + "/gamedata/furnidata_json/1", headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, OSError) as e:
            raise ApiError(f"furni catalogue: {e}")


# ------------------------------------------------------------------ catalogue
def furni_list(section):
    if isinstance(section, dict): section = section.get("furnitype", [])
    return section if isinstance(section, list) else []

def refresh_catalogue(conn, api, cfg):
    print("Downloading furni catalogue...")
    data = api.furnidata()
    ltd_re, wear_re = re.compile(cfg["ltd_regex"], re.I), re.compile(cfg["wearable_regex"], re.I)
    rows, any_flag = [], False
    for kind, key in (("room", "roomitemtypes"), ("wall", "wallitemtypes")):
        for f in furni_list(data.get(key, [])):
            cn = f.get("classname")
            if not cn: continue
            flags = [f[k] for k in ("tradeable", "tradable", "cantrade", "canTrade") if k in f]
            if flags: any_flag = True
            if flags and not truthy(flags[0]): continue
            ident = " ".join(str(f.get(k, "")) for k in ("classname", "furniline", "name"))
            ltd = bool(ltd_re.search(ident) or ltd_re.search(str(f.get("description", ""))))
            wear = bool(wear_re.search(" ".join(str(f.get(k, "")) for k in ("classname", "furniline", "category", "specialtype"))))
            tag = "ltd-wear" if (ltd and wear) else "ltd" if ltd else ""
            excluded = 1 if (cfg["exclude_ltd"] and tag == "ltd") else 0
            rows.append((cn, f.get("name") or cn, kind, tag, excluded))
    if not any_flag: print("Note: catalogue has no tradable flag, so every furni is queried.")
    conn.executemany("INSERT INTO items(classname,name,kind,tag,excluded) VALUES(?,?,?,?,?) "
                     "ON CONFLICT(classname) DO UPDATE SET name=excluded.name, kind=excluded.kind, "
                     "tag=excluded.tag, excluded=excluded.excluded", rows)
    conn.commit(); meta_set(conn, "catalogue_ts", now())
    print(f"Catalogue: {len(rows)} tradable furni, {sum(r[4] for r in rows)} LTDs excluded, "
          f"{sum(1 for r in rows if r[3]=='ltd-wear')} wearable LTDs kept")


# ------------------------------------------------------------------ collecting
def ingest(conn, it, ts):
    cn = it.get("item")
    if not cn: return
    sday = parse_day(it.get("statsDate")); sold30 = 0
    for h in it.get("history") or []:
        day = sday + timedelta(days=int(num(h.get("dayOffset"))))
        sold = int(num(h.get("totalSoldItems"))); sold30 += sold
        conn.execute("INSERT OR REPLACE INTO daily VALUES(?,?,?,?)", (cn, day.isoformat(), num(h.get("averagePrice")), sold))
    conn.execute("UPDATE items SET checked_at=?, sold30=?, cur_price=?, cur_offers=? WHERE classname=?",
                 (ts, sold30, num(it.get("currentPrice")), int(num(it.get("currentOpenOffers"))), cn))

def collect(conn, api, cfg, mode, deadline):
    q = "SELECT classname, kind FROM items WHERE excluded=0"
    args = []
    if mode == "busy": q += " AND sold30>=?"; args.append(cfg["busy_min_sold30"])
    todo = conn.execute(q + " ORDER BY checked_at ASC", args).fetchall()
    room = [c for c, k in todo if k == "room"]; wall = [c for c, k in todo if k == "wall"]
    print(f"{mode} pass: {len(todo)} items")
    done = 0
    while room or wall:
        if time.time() > deadline:
            print("Time budget used up, will continue next run."); return False
        rb, wb = room[:BATCH], wall[:BATCH]; room, wall = room[BATCH:], wall[BATCH:]
        data = api.stats(rb, wb); ts = now()
        for it in (data.get("roomItemData") or []) + (data.get("wallItemData") or []): ingest(conn, it, ts)
        conn.executemany("UPDATE items SET checked_at=? WHERE classname=?", [(ts, c) for c in rb + wb])
        conn.commit(); done += 1
        if done % 20 == 0: print(f"  {done} requests")
    return True


# ------------------------------------------------------------------ analysis
def wmedian(pairs):
    pairs = sorted(pairs); tot = sum(w for _, w in pairs); acc = 0
    for v, w in pairs:
        acc += w
        if acc >= tot / 2: return v
    return pairs[-1][0]

def median(v): v = sorted(v); n = len(v); return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2

def weights(win):
    cap = max(3, 3 * median([s for _, _, s in win]))  # one day can never dominate
    return [(a, min(max(s, 1), cap)) for _, a, s in win]

def tmean(pairs):
    if len(pairs) >= 10:
        vs = sorted(a for a, _ in pairs); lo, hi = vs[int(len(vs) * .1)], vs[int(len(vs) * .9) - 1]
        pairs = [(a, w) for a, w in pairs if lo <= a <= hi] or pairs
    return sum(a * w for a, w in pairs) / sum(w for _, w in pairs)

BLOCK = {"FALLING", "PUMPED", "VOLATILE", "CONCENTRATED", "THIN", "SLOW", "CHECK", "SUSPECT", "NO-RECENT"}

def evaluate(cn, it, pts, cfg):
    """pts: [(age_days, avg, sold)] oldest first. Returns a result dict or None."""
    name, cur, offers, tag = it
    span = max(a for a, _, _ in pts)
    long_n = 180 if span >= 150 else 90 if span >= 75 else 30
    flags = []

    def clean(n):
        w = [p for p in pts if p[0] <= n]
        if len(w) < 3: return w, 0
        m0 = median([a for _, a, _ in w])
        good = [p for p in w if not (p[2] <= 2 and (p[1] > 1.5 * m0 or p[1] < 0.5 * m0))]
        return good, len(w) - len(good)

    w30, sus30 = clean(30); wl, _ = clean(long_n); w90, _ = clean(90)
    if not w30: return None  # nothing sold in the last 30 days
    md_long = wmedian(weights(wl)); md30 = wmedian(weights(w30))
    base = min(md_long, md30, tmean(weights(wl)))
    sold_pd = sum(s for a, _, s in pts if a <= 30) / 30
    sale_days90 = len({a for a, _, s in pts if a <= 90 and s > 0})
    units90 = sum(s for a, _, s in pts if a <= 90)

    w7 = [p for p in pts if p[0] <= 7]; w14 = [p for p in pts if p[0] <= 14]
    pick = w7 if sum(s for _, _, s in w7) >= 2 else w14 if sum(s for _, _, s in w14) >= 2 else []
    recent = tmean(weights(pick)) if pick else None

    if recent is None: flags.append("NO-RECENT")
    elif recent < 0.85 * base: flags.append("FALLING")
    if md30 < 0.85 * md_long and "FALLING" not in flags: flags.append("FALLING")  # a recent step down is a trend, not a bargain
    if (recent and recent > 1.3 * md_long) or md30 > 1.3 * md_long: flags.append("PUMPED")
    if sus30 >= 2: flags.append("SUSPECT")
    mad = wmedian([(abs(a - md_long), w) for a, w in weights(wl)])
    if md_long and mad / md_long > 0.35: flags.append("VOLATILE")
    top3 = sum(sorted((s for a, _, s in pts if a <= 90), reverse=True)[:3])
    if units90 and top3 / units90 > 0.6 and sale_days90 < 12: flags.append("CONCENTRATED")
    need_days = 10 if span >= 75 else 6
    if sale_days90 < need_days: flags.append("THIN")
    supply = offers / sold_pd if sold_pd else float("inf")
    if supply > cfg["max_supply_days"]: flags.append("SLOW")
    disc = (base - cur) / base * 100
    if disc > 70: flags.append("CHECK")

    sell_at = min(base, recent) if recent else base
    profit = sell_at * (1 - cfg["fee_pct"] / 100) - cur
    roi = profit / cur * 100 if cur else 0
    conf = "low" if span < 60 else "med" if span < 120 else "high"
    need = cfg["alert_discount"] + (cfg["low_history_extra"] if span < 60 else 0)
    blocked = [f for f in flags if f in BLOCK]
    alert = (not blocked and disc >= need and profit >= cfg["min_profit"] and roi >= cfg["min_roi_pct"]
             and cur >= cfg["min_price"] and sold_pd >= cfg["min_sold_day"])
    score = max(disc, 0) * {"low": .6, "med": .85, "high": 1}[conf] * min(1, sold_pd / 2) * (0.3 if blocked else 1)
    return dict(id=cn, name=name, tag=tag, cur=cur, base=round(base, 1), md_long=round(md_long, 1),
                recent=round(recent, 1) if recent else None, disc=round(disc, 1), sell_at=round(sell_at, 1),
                profit=round(profit, 1), roi=round(roi, 1), sold=round(sold_pd, 2), offers=offers,
                supply=None if supply == float("inf") else round(supply, 1), conf=conf, span=span,
                win=long_n, flags=flags, alert=alert, need=need, score=round(score, 1),
                series=[[a, round(av, 1), s] for a, av, s in reversed(pts) if a <= 120])

def analyse(conn, cfg):
    t = today()
    items = {cn: (nm, cur, off, tag) for cn, nm, cur, off, tag in conn.execute(
        "SELECT classname,name,cur_price,cur_offers,tag FROM items WHERE excluded=0 AND cur_price>0")}
    cur = conn.execute("SELECT classname,day,avg,sold FROM daily WHERE day>=? ORDER BY classname,day DESC",
                       ((t - timedelta(days=185)).isoformat(),))
    out = []
    for cn, grp in groupby(cur, key=lambda r: r[0]):
        if cn not in items: continue
        pts = [((t - date.fromisoformat(d)).days, a, s) for _, d, a, s in grp if a > 0]
        pts.sort(reverse=True)
        if pts:
            r = evaluate(cn, items[cn], pts, cfg)
            if r: out.append(r)
    out.sort(key=lambda r: (r["alert"], r["score"]), reverse=True)
    return out


# ------------------------------------------------------------------ output + notifications
def write_site(conn, rows, cfg, status, out_dir, web_dir):
    os.makedirs(out_dir, exist_ok=True)
    keep = [r for r in rows if r["disc"] >= cfg["show_min_discount"]][:cfg["max_rows"]]
    for i, r in enumerate(keep):
        if i >= cfg["max_charts"] and not r["alert"]: r["series"] = []
    one = lambda q: conn.execute(q).fetchone()[0]
    span = one("SELECT COALESCE(julianday('now')-julianday(MIN(day)),0) FROM daily")
    cls = lambda w: [r[0] for r in conn.execute(w)]
    data = dict(generated=datetime.now(timezone.utc).isoformat(timespec="seconds"), hotel=cfg["hotel"], status=status,
        stats=dict(tracked=one("SELECT COUNT(*) FROM items WHERE excluded=0"), with_listing=len(rows),
                   history_days=int(span), full_scan=meta_get(conn, "last_full_iso", ""), fee_pct=cfg["fee_pct"],
                   alert_discount=cfg["alert_discount"]),
        classification=dict(excluded_ltd=one("SELECT COUNT(*) FROM items WHERE excluded=1"),
                            wearable_ltd=one("SELECT COUNT(*) FROM items WHERE tag='ltd-wear'"),
                            excluded_examples=cls("SELECT name FROM items WHERE excluded=1 ORDER BY RANDOM() LIMIT 25"),
                            wearable_examples=cls("SELECT name FROM items WHERE tag='ltd-wear' ORDER BY RANDOM() LIMIT 25")),
        items=keep)
    json.dump(data, open(os.path.join(out_dir, "data.json"), "w"), separators=(",", ":"))
    src = os.path.join(web_dir, "index.html")
    if os.path.exists(src): shutil.copy(src, os.path.join(out_dir, "index.html"))
    open(os.path.join(out_dir, ".nojekyll"), "w").close()

def post(url, data, headers):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **headers})
    try: urllib.request.urlopen(req, timeout=20).read(); return True
    except Exception as e: print(f"notification failed: {e}", file=sys.stderr); return False

def notify(title, body, link=""):
    topic = os.environ.get("NTFY_TOPIC", "").strip(); hook = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if topic:
        h = {"Title": title, "Priority": "high", "Tags": "moneybag"}
        if link: h["Click"] = link
        post(os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/") + "/" + topic, body.encode(), h)
    if hook:
        post(hook, json.dumps({"content": f"**{title}**\n{body}" + (f"\n{link}" if link else "")}).encode(),
             {"Content-Type": "application/json"})
    if not topic and not hook: print("(no NTFY_TOPIC or DISCORD_WEBHOOK set, notification skipped)\n" + title + "\n" + body)

def send_alerts(conn, rows, cfg):
    t = now(); fresh = []
    for r in rows:
        if not r["alert"]: continue
        last = conn.execute("SELECT price,ts FROM alerts WHERE classname=? ORDER BY ts DESC LIMIT 1", (r["id"],)).fetchone()
        if last and t - last[1] < 12 * 3600 and r["cur"] > last[0] * 0.9: continue
        fresh.append(r)
    if not fresh: return 0
    fresh = fresh[:6]
    lines = [f"{r['name']}: {r['cur']:,.0f}c now vs ~{r['base']:,.0f}c typical ({r['disc']:.0f}% under), "
             f"about +{r['profit']:,.0f}c after fee, sells ~{r['sold']:.1f}/day [{r['conf']} history]" for r in fresh]
    notify(f"{len(fresh)} Habbo deal{'s' if len(fresh) > 1 else ''}", "\n".join(lines), os.environ.get("SITE_URL", ""))
    conn.executemany("INSERT INTO alerts VALUES(?,?,?)", [(r["id"], r["cur"], t) for r in fresh]); conn.commit()
    return len(fresh)


# ------------------------------------------------------------------ main
def run(a):
    cfg = load_cfg(a.config)
    if a.hotel: cfg["hotel"] = a.hotel
    conn = db_open(a.db); api = Api(cfg["hotel"], a.base, a.rate or cfg["rate_per_min"])
    deadline = time.time() + cfg["max_minutes"] * 60
    status = dict(ok=True, message="")
    try:
        cat_age = (now() - int(meta_get(conn, "catalogue_ts", 0))) / 3600
        if cat_age > cfg["catalogue_every_hours"] or not conn.execute("SELECT 1 FROM items LIMIT 1").fetchone():
            refresh_catalogue(conn, api, cfg)
        last_full = int(meta_get(conn, "last_full", 0))
        full = (now() - last_full) / 3600 > cfg["full_every_hours"] or a.mode == "full"
        if a.mode == "busy" and last_full: full = False
        if not conn.execute("SELECT 1 FROM items WHERE sold30>0 LIMIT 1").fetchone(): full = True
        if collect(conn, api, cfg, "full" if full else "busy", deadline) and full:
            meta_set(conn, "last_full", now()); meta_set(conn, "last_full_iso", datetime.now(timezone.utc).isoformat(timespec="minutes"))
    except ApiError as e:
        status = dict(ok=False, message=f"Could not reach Habbo's marketplace: {e}")
        print(status["message"], file=sys.stderr)
        if now() - int(meta_get(conn, "err_notified", 0)) > 24 * 3600:
            notify("Habbo tracker can't reach Habbo", status["message"][:300]); meta_set(conn, "err_notified", now())
    conn.execute("DELETE FROM daily WHERE day<?", ((today() - timedelta(days=cfg["keep_days"])).isoformat(),))
    conn.execute("DELETE FROM alerts WHERE ts<?", (now() - 14 * 86400,)); conn.commit()
    rows = analyse(conn, cfg)
    n = send_alerts(conn, rows, cfg) if status["ok"] else 0
    write_site(conn, rows, cfg, status, a.out, a.web)
    conn.execute("VACUUM"); conn.close()
    print(f"Done: {len(rows)} items with listings, {sum(r['alert'] for r in rows)} alert-worthy, {n} notified.")

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["run"]); p.add_argument("--db", default="habbo.db")
    p.add_argument("--config", default="config.json"); p.add_argument("--out", default="site")
    p.add_argument("--web", default="web"); p.add_argument("--hotel"); p.add_argument("--base")
    p.add_argument("--rate", type=int); p.add_argument("--mode", choices=["auto", "busy", "full"], default="auto")
    run(p.parse_args())
