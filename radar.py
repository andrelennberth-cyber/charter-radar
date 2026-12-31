#!/usr/bin/env python3
"""Charter Radar: sparar priser på majresor och rankar dem mot jämförbara resor.

  python3 radar.py collect   hämta och spara dagens priser
  python3 radar.py build     skriv sidans data till site/data.json
"""
import collections, datetime as dt, json, re, sqlite3, statistics, sys, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text())
DB = HERE / "priser.db"
UA = {"User-Agent": "charter-radar/0.1"}
PAUSE = 0.5          # sekunder mellan anrop, per arbetare
WORKERS = 2          # arbetare per sajt
PAGE = 25
RETRY_WAIT = 60      # sekunder innan misslyckade frågor ställs om
FIELDS = ("supplier_name hotel_name country_name country_code destination_name departure_date "
          "number_of_nights origin_airport_code total_price currency rating guest_rating features "
          "room_type temp_air_day distance_beach hotel_image url").split()

# En "trip" är billigaste resan för ett hotell från en flygplats, en vecka och ett längdintervall.
# Priser sparas bara när de ändras. last_run visar när resan senast syntes.
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started TEXT, finished TEXT, status TEXT,
  requests INTEGER, errors INTEGER, sek_per_dkk REAL);
CREATE TABLE IF NOT EXISTS trips(id INTEGER PRIMARY KEY, key TEXT UNIQUE, market TEXT, hotel_id TEXT, supplier TEXT, hotel TEXT,
  country TEXT, country_code TEXT, destination TEXT, origin TEXT, week TEXT, span INTEGER, departure TEXT, nights INTEGER,
  room TEXT, stars REAL, guest_rating REAL, adults_only INTEGER, air_temp INTEGER, beach_m INTEGER, image TEXT, url TEXT,
  price INTEGER, currency TEXT, first_run INTEGER, last_run INTEGER);
CREATE TABLE IF NOT EXISTS prices(trip_id INTEGER, run_id INTEGER, price INTEGER, PRIMARY KEY(trip_id, run_id)) WITHOUT ROWID;
"""


def get(url, tries=3):
    for n in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or n == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if n == tries - 1:
                raise
        time.sleep(5 * (n + 1))


def windows(start, end, days=7):
    a, end = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    while a <= end:
        yield a, min(a + dt.timedelta(days - 1), end)
        a += dt.timedelta(days)


def country_windows(code):
    """Veckorna för ett land. Tidigare start läggs före, så att de vanliga veckorna aldrig flyttas."""
    start = CFG.get("country_rules", {}).get(code, {}).get("depart_from", CFG["depart_from"])
    before = dt.date.fromisoformat(CFG["depart_from"]) - dt.timedelta(1)
    return [*windows(start, before.isoformat()), *windows(CFG["depart_from"], CFG["depart_to"])]


def board(room):
    t = (room or "").lower()
    for label, pat in (("all inclusive", r"all.?incl|allt inkl|alt inkl"), ("helpension", r"helpension|helpension|fuldpension|full board"),
                       ("halvpension", r"halvpension|half board"),
                       ("ingen mat", r"inga måltider|utan måltider|ingen måltid|uden måltider|uden forplejning|ingen forplejning|room only"),
                       ("frukost", r"frukost|morgenmad|breakfast")):
        if re.search(pat, t):
            return label
    return "okänt"


def hotel_id(x):
    m = re.search(r"/hotel/(\d+)/", x["url"])
    return m.group(1) if m else x["hotel_name"].lower()


def cell(x):
    """(veckans första dag, längdintervall) för en resa."""
    d = dt.date.fromisoformat(x["departure_date"][:10])
    week = next(a for a, b in country_windows(x["country_code"]) if a <= d <= b)
    return week.isoformat(), next(i for i, (lo, hi) in enumerate(CFG["night_ranges"]) if lo <= x["number_of_nights"] <= hi)


def trip_key(market, x):
    return "|".join(map(str, (market, hotel_id(x), x["origin_airport_code"], *cell(x))))


def valid(x):
    d = x["departure_date"][:10]
    return (x["country_code"] not in CFG["excluded_countries"] and x["total_price"] > 0
            and country_windows(x["country_code"])[0][0].isoformat() <= d <= CFG["depart_to"] and 7 <= x["number_of_nights"] <= 14
            and x["origin_airport_code"] in CFG["origins"])


def search(host, origin, country, a, b, nights):
    """Alla sidor för en ruta i rutnätet. Returnerar (träffar, antal anrop, fel)."""
    q = dict(adults=CFG["adults"], rating=CFG["min_stars"], temp_air_day_min=CFG["air_temp_min"],
             origin_airport_code=origin, country_iso=country, days_min=nights[0], days_max=nights[1],
             depart_date_min=f"{a}T00:00:00Z", depart_date_max=f"{b}T23:59:00Z", limit=PAGE, sort="price_asc")
    # Köpenhamn har enormt utbud, så där hämtas bara hotell med bra gästbetyg.
    if origin == "CPH":
        q["guest_rating"] = CFG["report"]["min_guest_rating"]
    rows, n = [], 0
    for pg in range(CFG["origins"][origin]["pages"]):
        url = f"https://{host}/services/charter/api_search?" + urllib.parse.urlencode(
            [*q.items(), ("pg", pg), *(("fields", f) for f in FIELDS)])
        n += 1
        try:
            page = json.loads(get(url)).get("results", [])
        except Exception as e:
            return rows, n, f"{host} {origin} {country} {a}: {e}"
        finally:
            time.sleep(PAUSE)
        rows += page
        if len(page) < PAGE:
            break
    return rows, n, None


def sek_per_dkk(db):
    try:
        r = dict(re.findall(r"currency='(\w+)' rate='([\d.]+)'",
                 get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml").decode()))
        return float(r["SEK"]) / float(r["DKK"])
    except Exception:
        old = db.execute("SELECT sek_per_dkk FROM runs WHERE sek_per_dkk IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if old:
            return old[0]
        raise


def save(db, run, market, rows):
    """Sparar priserna och returnerar hur många resor som hoppades över för att viktiga uppgifter saknades."""
    best, skipped = {}, 0
    for x in rows:
        try:                                       # en trasig resa får aldrig stoppa resten
            if not valid(x):
                continue
            k = trip_key(market, x)
            if not x["hotel_name"] or x["currency"] not in ("SEK", "DKK"):
                raise ValueError
            x["rating"] + x["total_price"]
        except (KeyError, TypeError, ValueError, AttributeError):
            skipped += 1
            continue
        if k not in best or x["total_price"] < best[k]["total_price"]:
            best[k] = x
    for k, x in best.items():
        week, span = cell(x)
        old = db.execute("SELECT id,price FROM trips WHERE key=?", (k,)).fetchone()
        v = dict(key=k, market=market, hotel_id=hotel_id(x), supplier=x.get("supplier_name") or "Okänd säljare", hotel=x["hotel_name"],
                 country=x.get("country_name") or x["country_code"], country_code=x["country_code"], destination=x.get("destination_name") or "",
                 origin=x["origin_airport_code"], week=week, span=span, departure=x["departure_date"][:10],
                 nights=x["number_of_nights"], room=x.get("room_type") or "", stars=x["rating"], guest_rating=x.get("guest_rating"),
                 adults_only=int("adultsonly" in (x.get("features") or [])), air_temp=x.get("temp_air_day"),
                 beach_m=x.get("distance_beach"), image=x.get("hotel_image"), url=x["url"], price=x["total_price"],
                 currency=x["currency"], last_run=run)
        if old:
            db.execute(f"UPDATE trips SET {','.join(c + '=?' for c in v)} WHERE id=?", (*v.values(), old[0]))
            tid = old[0]
        else:
            v["first_run"] = run
            tid = db.execute(f"INSERT INTO trips({','.join(v)}) VALUES({','.join('?' * len(v))})", (*v.values(),)).lastrowid
        if not old or old[1] != x["total_price"]:
            db.execute("INSERT OR REPLACE INTO prices VALUES(?,?,?)", (tid, run, x["total_price"]))
    return skipped


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def collect():
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    if "trips" not in [c[1] for c in db.execute("PRAGMA table_info(runs)")]:
        db.execute("ALTER TABLE runs ADD COLUMN trips INTEGER DEFAULT 0")
    rate = sek_per_dkk(db)
    run = db.execute("INSERT INTO runs(started,status,sek_per_dkk) VALUES(?,'pågår',?)", (now(), rate)).lastrowid
    db.commit()
    pools, jobs, reqs, errors, skipped = {}, [], 0, [], 0
    for market, host in CFG["markets"].items():
        p = ThreadPoolExecutor(WORKERS)
        pools[market] = p
        for o in CFG["origins"]:
            for c in CFG["countries"]:
                for a, b in country_windows(c):
                    for n in CFG["night_ranges"]:
                        q = (host, o, c, a, b, n)
                        jobs.append((market, q, p.submit(search, *q)))
    found = collections.defaultdict(list)
    again = []
    for market, q, f in jobs:
        rows, n, err = f.result()
        reqs += n
        if err:
            again.append((market, q))
        else:
            found[market] += rows
    if again:
        print(f"{len(again)} frågor misslyckades och ställs om")
        time.sleep(RETRY_WAIT)
        for market, f in [(m, pools[m].submit(search, *q)) for m, q in again]:
            rows, n, err = f.result()
            reqs += n
            if err:
                errors.append(err)
            found[market] += rows
    for market, rows in found.items():
        skipped += save(db, run, market, rows)
    status = "ok" if not errors else "delvis" if len(errors) < len(jobs) * 0.1 else "misslyckad"
    # Halveras utbudet har källan troligen ändrats. Då ska det synas, i stället för att sidan töms i tysthet.
    got = db.execute("SELECT count(*) FROM trips WHERE last_run=?", (run,)).fetchone()[0]
    if got < 0.5 * (db.execute("SELECT trips FROM runs WHERE status IN ('ok','delvis') ORDER BY id DESC LIMIT 1").fetchone() or [0])[0]:
        status = "misslyckad"
        print("För få resor jämfört med förra hämtningen")
    db.execute("UPDATE runs SET finished=?,status=?,requests=?,errors=?,trips=? WHERE id=?", (now(), status, reqs, len(errors), got, run))
    db.commit()
    print(f"Hämtning {run}: {status}, {got} resor, {reqs} anrop, {len(errors)} fel, {skipped} ofullständiga resor överhoppade")
    for e in errors[:5]:
        print("  ", e)
    return status != "misslyckad"


def rank(db):
    """Rankar senaste hämtningen: pris per natt mot medianen för jämförbara resor, plus kvalitet och era önskemål."""
    db.row_factory = sqlite3.Row
    run = db.execute("SELECT * FROM runs WHERE status IN ('ok','delvis') ORDER BY id DESC LIMIT 1").fetchone()
    if not run:
        return None, []
    R, rate = CFG["report"], {"SEK": 1, "DKK": run["sek_per_dkk"]}
    rows = [dict(r) for r in db.execute("SELECT * FROM trips WHERE last_run=? AND beach_m<=?", (run["id"], R["max_beach_m"]))]
    rows = [r for r in rows if not re.search(r"dela[td] badrum|delt bad|fælles bad|shared bath", r["room"].lower())]
    peers = collections.defaultdict(dict)
    for r in rows:
        r["board"] = board(r["room"])
        r["sek"] = round(r["price"] * rate[r["currency"]])
        r["ppn"] = r["sek"] / r["nights"]
        r["group"] = (r["origin"], r["country_code"], int(r["stars"]), r["board"], r["span"], r["departure"][5:7], r["departure"][8:] > "15")
        h = peers[r["group"]]                      # ett pris per hotell, så att inget hotell väger tyngre
        h[r["hotel_id"]] = min(r["ppn"], h.get(r["hotel_id"], 1e9))
    out = []
    for r in rows:
        g = peers[r["group"]]
        L = {**R, **CFG.get("country_rules", {}).get(r["country_code"], {})}   # egna gränser för enstaka länder
        if (len(g) < L["min_peers"] or r["stars"] < R["min_stars"] or (r["guest_rating"] or 0) < R["min_guest_rating"]
                or not L["air_temp_min"] <= (r["air_temp"] or 0) <= L["air_temp_max"]):
            continue
        r["discount"] = 1 - r["ppn"] / statistics.median(g.values())
        r["score"] = (100 * min(r["discount"], 0.3) + 12 * (r["guest_rating"] - 8) + 5 * (r["stars"] - 4)
                      + 6 * r["adults_only"] + 15 * (r["origin"] == "MMX"))
        out.append(r)
    return run, sorted(out, key=lambda r: -r["score"])


def history(db, r, run, rates):
    """[(tidpunkt, pris i kronor)] vid varje ändring, avslutat med nuläget."""
    pts = [(p["started"][:16], round(p["price"] * (rates[p["run_id"]] if r["currency"] == "DKK" else 1)))
           for p in db.execute("SELECT p.*,started FROM prices p JOIN runs ON runs.id=run_id WHERE trip_id=? ORDER BY run_id", (r["id"],))]
    now_ = (run["started"][:16], r["sek"])
    return pts if pts[-1] == now_ else pts + [now_]


COUNTRY = {"ES": "Spanien", "GR": "Grekland", "CY": "Cypern", "IT": "Italien", "PT": "Portugal", "AL": "Albanien", "HR": "Kroatien",
           "MT": "Malta", "BG": "Bulgarien", "ME": "Montenegro", "TN": "Tunisien", "MA": "Marocko", "TH": "Thailand", "FR": "Frankrike",
           "MU": "Mauritius", "OM": "Oman", "AE": "Förenade Arabemiraten"}


def build():
    db = sqlite3.connect(DB)
    run, top = rank(db)
    if not run:
        sys.exit("Ingen hämtning att visa.")
    rates = dict(db.execute("SELECT id,sek_per_dkk FROM runs").fetchall())
    best = {}
    for r in top:                                  # billigaste marknaden vinner när samma resa finns i båda länderna
        k = (r["hotel_id"], r["origin"], r["week"], r["span"])
        if k not in best or r["sek"] < best[k]["sek"]:
            best[k] = r
    trips = [dict(id=r["hotel_id"], hotel=r["hotel"], place=r["destination"], country=COUNTRY.get(r["country_code"], r["country"]),
                  origin=r["origin"], dep=r["departure"], nights=r["nights"], board=r["board"], room=r["room"], stars=r["stars"],
                  rating=r["guest_rating"], adults=r["adults_only"], temp=r["air_temp"], beach=r["beach_m"], sek=r["sek"],
                  price=r["price"], cur=r["currency"], seller=r["supplier"], img=r["image"], url=r["url"],
                  disc=round(r["discount"], 3), score=round(r["score"], 1), hist=history(db, r, run, rates))
             for r in sorted(best.values(), key=lambda r: -r["score"])]
    first = db.execute("SELECT min(started) FROM runs WHERE status IN ('ok','delvis')").fetchone()[0]
    data = dict(updated=run["started"], since=first, runs=db.execute("SELECT count(*) FROM runs WHERE status IN ('ok','delvis')").fetchone()[0],
                partial=run["status"] != "ok", alert=CFG["report"]["alert_discount"], origins={k: v["name"] for k, v in CFG["origins"].items()}, trips=trips)
    (HERE / "site" / "data.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print(f"site/data.json: {len(trips)} resor, {len({t['id'] for t in trips})} hotell")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "collect":
        sys.exit(0 if collect() else 1)
    elif cmd == "build":
        build()
    else:
        sys.exit(__doc__)
