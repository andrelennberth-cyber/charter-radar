#!/usr/bin/env python3
"""Mejl från Charter Radar.

  python3 mejl.py            skickar fyndlarm och, på söndagar, veckomejlet
  python3 mejl.py test       skickar ett veckomejl enbart till avsändaren
  python3 mejl.py test-ovriga  skickar samma testmejl till alla i MAIL_TO utom avsändaren
  python3 mejl.py visa FIL   sparar ett exempel på veckomejlet utan att skicka

Adresser och applösenord läses från MAIL_FROM, MAIL_TO och MAIL_APP_PASSWORD.
"""
import datetime as dt, json, os, smtplib, sqlite3, statistics, sys, urllib.parse
from email.message import EmailMessage
from html import escape
from zoneinfo import ZoneInfo

import radar

CFG = radar.CFG["mail"]
TZ = ZoneInfo("Europe/Stockholm")
SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts(trip_id INTEGER, sent TEXT, price INTEGER);
CREATE TABLE IF NOT EXISTS weekly(sent TEXT);
"""
MONTHS = "januari februari mars april maj juni juli augusti september oktober november december".split()


def kr(n):
    return f"{n:,.0f}".replace(",", " ") + " kr"


def day(s):
    d = dt.date.fromisoformat(s[:10])
    return f"{d.day} {MONTHS[d.month - 1]}"


def site():
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    return f"https://{owner}.github.io/{repo}/" if repo else "http://localhost:8765/"


def past_prices(db, trip, run_id):
    """Resans pris vid varje tidigare lyckad hämtning sedan den först syntes."""
    changes = dict(db.execute("SELECT run_id,price FROM prices WHERE trip_id=?", (trip["id"],)).fetchall())
    out, price = [], None
    for (r,) in db.execute("SELECT id FROM runs WHERE status IN ('ok','delvis') AND id>=? AND id<? ORDER BY id", (trip["first_run"], run_id)).fetchall():
        price = changes.get(r, price)
        if price is not None:
            out.append(price)
    return out


def tracked_days(db, trip, run):
    first = db.execute("SELECT started FROM runs WHERE id=?", (trip["first_run"],)).fetchone()[0]
    return (dt.datetime.fromisoformat(run["started"]) - dt.datetime.fromisoformat(first)).total_seconds() / 86400


def cheapest_per_hotel(trips):
    seen, out = set(), []
    for t in trips:
        if t["hotel_id"] not in seen:
            seen.add(t["hotel_id"])
            out.append(t)
    return out


def find_alerts(db, run, trips):
    """Priset ska vara det lägsta hittills, tydligt under resans vanliga pris och under liknande resor."""
    hits = []
    for t in trips:
        if t["discount"] < CFG["min_discount"] or tracked_days(db, t, run) < CFG["min_days"]:
            continue
        past = past_prices(db, t, run["id"])
        if not past:
            continue
        usual = statistics.median(past)
        if t["price"] > min(past) or t["price"] > usual * (1 - CFG["min_drop"]):
            continue
        last = db.execute("SELECT min(price) FROM alerts WHERE trip_id=?", (t["id"],)).fetchone()[0]
        if last is not None and t["price"] > last * 0.95:      # redan larmat om ungefär samma pris
            continue
        hits.append({**t, "drop": 1 - t["price"] / usual, "usual": round(usual * t["sek"] / t["price"])})
    return cheapest_per_hotel(sorted(hits, key=lambda t: -(t["drop"] + t["discount"])))


def still_available(t):
    """Frågar källan en gång till, så att vi inte larmar om en resa som redan är slut eller har blivit dyrare."""
    q = dict(adults=radar.CFG["adults"], hotel_name=t["hotel"], origin_airport_code=t["origin"], number_of_nights=t["nights"],
             depart_date_min=t["departure"] + "T00:00:00Z", depart_date_max=t["departure"] + "T23:59:00Z", limit=25)
    url = f"https://{radar.CFG['markets'][t['market']]}/services/charter/api_search?" + urllib.parse.urlencode(q)
    try:
        rows = json.loads(radar.get(url)).get("results", [])
        return any(x.get("url") and x.get("total_price") and radar.hotel_id(x) == t["hotel_id"]
                   and x["total_price"] <= t["price"] * 1.01 for x in rows)
    except Exception as e:
        print("Kunde inte kontrollera ett pris:", type(e).__name__)
        return False


def movers(db, run, trips):
    """Resor som blivit minst 5 % billigare den senaste veckan."""
    since = (dt.datetime.fromisoformat(run["started"]) - dt.timedelta(days=7)).isoformat()
    ref = db.execute("SELECT min(id) FROM runs WHERE status IN ('ok','delvis') AND julianday(started)>=julianday(?)", (since,)).fetchone()[0]
    began = db.execute("SELECT started FROM runs WHERE id=?", (ref,)).fetchone()[0]
    if dt.datetime.fromisoformat(run["started"]) - dt.datetime.fromisoformat(began) < dt.timedelta(days=6):
        return []                                               # för kort historik för att tala om en vecka
    out = []
    for t in trips:
        old = db.execute("SELECT price FROM prices WHERE trip_id=? AND run_id<=? ORDER BY run_id DESC LIMIT 1", (t["id"], ref)).fetchone()
        if old and t["price"] <= old[0] * 0.95:
            out.append({**t, "drop": 1 - t["price"] / old[0]})
    return cheapest_per_hotel(sorted(out, key=lambda t: -t["drop"]))


def facts(t):
    food = {"ingen mat": "utan mat", "okänt": "måltider ej angivna"}.get(t["board"], t["board"])
    place = f"{t['destination']}, {radar.COUNTRY.get(t['country_code'], t['country'])}"
    a = f"{day(t['departure'])}, {t['nights']} nätter från {radar.CFG['origins'][t['origin']]['name']}"
    b = f"{t['stars']:g} stjärnor, betyg {t['guest_rating']}, cirka {t['air_temp']}°, {food}{', barnfritt' if t['adults_only'] else ''}"
    p = round(t["discount"] * 100)
    why = ([f"{round(t['drop'] * 100)} % under resans vanliga pris ({kr(t['usual'])})"] if "usual" in t
           else [f"{round(t['drop'] * 100)} % billigare än för en vecka sedan"] if "drop" in t else [])
    why += [f"{p} % under liknande resor"] if p >= 3 else []
    return place, a, b, " och ".join(why)


def block(t):
    place, a, b, why = facts(t)
    e, url = escape, t["url"] if t["url"].startswith("https://") else site()
    img = (f'<img src="{e(t["image"], True)}" alt="" width="536" style="display:block;width:100%;max-height:260px;object-fit:cover">'
           if (t["image"] or "").startswith("https://") else "")
    return f"""<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid #d5e0e4;margin:0 0 20px"><tr><td>{img}</td></tr>
<tr><td style="padding:16px"><p style="margin:0;font-size:20px;font-weight:bold">{e(t['hotel'])}</p>
<p style="margin:2px 0 8px;color:#4c6470">{e(place)}</p><p style="margin:0">{e(a)}</p><p style="margin:0 0 8px">{e(b)}</p>
<p style="margin:0;font-size:24px;font-weight:bold">{kr(t['sek'])} <span style="font-size:14px;font-weight:normal;color:#4c6470">för två</span></p>
{f'<p style="margin:4px 0 0;font-weight:bold;color:#a92f1a">{e(why)}</p>' if why else ''}
<p style="margin:14px 0 0"><a href="{e(url, True)}" style="display:inline-block;background:#0b4f6c;color:#ffffff;padding:11px 18px;text-decoration:none;font-weight:bold">Se resan hos {e(t['supplier'])}</a></p></td></tr></table>"""


def compose(subject, intro, sections):
    """sections: [(rubrik eller None, resor)]"""
    text, html = [intro, ""], []
    for title, trips in sections:
        if title:
            text += [title, ""]
            html.append(f'<h2 style="font-size:20px;margin:24px 0 12px">{escape(title)}</h2>')
        for t in trips:
            place, a, b, why = facts(t)
            text += [f"{t['hotel']}, {place}", a, b, f"{kr(t['sek'])} för två" + (f". {why}" if why else ""), t["url"], ""]
            html.append(block(t))
    note = "Bagage och transfer kan tillkomma. Kontrollera alltid slutpriset hos säljaren."
    m = EmailMessage()
    m["Subject"] = " ".join(subject.split())
    m.set_content("\n".join([*text, f"Alla resor: {site()}", note]))
    m.add_alternative(f"""<!DOCTYPE html><html lang="sv"><head><meta charset="utf-8"></head><body style="margin:0;background:#ffffff;color:#0a2533;font:16px/1.5 Helvetica,Arial,sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:570px;text-align:left"><tr><td style="background:#ffc53d;color:#2b1d00;padding:20px 16px;font-size:24px;font-weight:bold">Charter Radar</td></tr>
<tr><td style="padding:20px 16px"><p style="margin:0 0 20px">{escape(intro)}</p>{''.join(html)}
<p><a href="{escape(site(), True)}" style="color:#0b4f6c;font-weight:bold">Se alla resor</a></p><p style="font-size:14px;color:#4c6470">{note}</p></td></tr></table></td></tr></table></body></html>""", subtype="html")
    return m


def weekly(db, run, trips):
    top = cheapest_per_hotel(trips)[:5]
    if not top:
        return None
    ids = {t["hotel_id"] for t in top}
    down = [t for t in movers(db, run, trips) if t["hotel_id"] not in ids][:3]
    lead = f"Bäst just nu är {top[0]['hotel']} för {kr(top[0]['sek'])}."
    tail = " Längre ner ser ni resor som har sjunkit mest i pris den senaste veckan." if down else ""
    return compose(f"Veckans bästa charterresor: från {kr(min(t['sek'] for t in top))} för två", lead + tail,
                   [("Fem bästa just nu" if len(top) == 5 else "Bäst just nu", top)] + ([("Sjunkit mest i veckan", down)] if down else []))


def alert_mail(hits):
    t = hits[0]
    more = f" och {len(hits) - 1} till" if len(hits) > 1 else ""
    return compose(f"Prisfall: {t['hotel']} {kr(t['sek'])} för två{more}",
                   "Priset har sjunkit tydligt och är det lägsta vi har sett. Priset kontrollerades precis innan mejlet skickades.", [(None, hits)])


def send(m, to):
    me = os.environ["MAIL_FROM"].strip()
    m["From"], m["To"] = f"Charter Radar <{me}>", ", ".join(to)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(me, os.environ["MAIL_APP_PASSWORD"].replace(" ", "").replace("\xa0", "").strip())
            refused = s.send_message(m)
    except smtplib.SMTPAuthenticationError:
        sys.exit("Gmail godtog inte inloggningen. Kontrollera MAIL_FROM och MAIL_APP_PASSWORD.")
    except (smtplib.SMTPException, OSError) as e:      # loggen är öppen, så adresser i felet skrivs aldrig ut
        sys.exit(f"Mejlet gick inte att skicka: {type(e).__name__}")
    if refused:
        print(f"{len(refused)} av {len(to)} mottagare nekades")


def main(cmd=None, path=None):
    db = sqlite3.connect(radar.DB)
    db.executescript(SCHEMA)
    run, trips = radar.rank(db)
    if not run:
        sys.exit("Ingen hämtning att mejla om.")
    if cmd == "visa":
        m = weekly(db, run, trips)
        open(path, "w").write(m.get_body(("html",)).get_content())
        return print(m["Subject"])
    if not all(os.environ.get(k, "").strip() for k in ("MAIL_FROM", "MAIL_TO", "MAIL_APP_PASSWORD")):
        return print("Mejluppgifterna är inte inlagda, så inget skickas.")
    to = [a.strip() for a in os.environ["MAIL_TO"].replace(";", ",").replace("\n", ",").split(",") if a.strip()]
    if cmd == "test":
        send(weekly(db, run, trips), [os.environ["MAIL_FROM"].strip()])
        return print("Testmejl skickat till avsändaren")
    if cmd == "test-ovriga":
        others = [a for a in to if a.lower() != os.environ["MAIL_FROM"].strip().lower()]
        if not others:
            sys.exit("MAIL_TO innehåller ingen annan adress än avsändarens.")
        send(weekly(db, run, trips), others)
        return print(f"Testmejl skickat till {len(others)} övriga mottagare")
    now = dt.datetime.now(TZ)
    hits = []
    for t in find_alerts(db, run, trips)[:15]:
        if len(hits) < CFG["max_alerts"] and still_available(t):
            hits.append(t)
    if hits:
        send(alert_mail(hits), to)
        db.executemany("INSERT INTO alerts VALUES(?,?,?)", [(t["id"], now.isoformat(), t["price"]) for t in hits])
        db.commit()
    print(f"Fyndlarm: {len(hits)} resor")
    last = db.execute("SELECT max(sent) FROM weekly").fetchone()[0]
    if now.weekday() == 6 and (not last or now - dt.datetime.fromisoformat(last) > dt.timedelta(days=2)):
        m = weekly(db, run, trips)
        if m:
            send(m, to)
            db.execute("INSERT INTO weekly VALUES(?)", (now.isoformat(),))
            db.commit()
            print("Veckomejl skickat")


if __name__ == "__main__":
    main(*sys.argv[1:])
