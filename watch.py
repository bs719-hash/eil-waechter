#!/usr/bin/env python3
"""Eil-Wächter: prüft Nachrichten-Feeds und Kurse auf Eilmeldungen (ohne KI).

Bei einer Eilmeldung: sofort ntfy-Karte + GitHub-Issue mit Label "eil",
das den Claude-Agenten "Markt-Radar" startet. Nur Python-Standardbibliothek.

  python watch.py             normaler Lauf (GitHub Actions)
  python watch.py --dry-run   nur anzeigen, nichts senden, state nicht speichern
  python watch.py --test-alarm  Test-Karte senden (mit --issue auch Test-Issue)
"""
import json, os, re, sys, time, html, hashlib, email.utils, urllib.request, urllib.error
import xml.etree.ElementTree as ET

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
UA = "Mozilla/5.0 eil-waechter/1.0"
FEEDS = {
    "tagesschau": "https://www.tagesschau.de/index~rss2.xml",
    "Spiegel": "https://www.spiegel.de/schlagzeilen/index.rss",
    "BBC": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "BBC Wirtschaft": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "CNBC": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "Cointelegraph": "https://cointelegraph.com/rss",
}
GERMAN = {"tagesschau", "Spiegel"}
# englische Wörter, die im Deutschen etwas anderes heißen ("war" = Vergangenheit von sein)
EN_ONLY = {"war", "fed", "sec", "oil", "gas", "attack", "default", "coup", "emergency"}
# Schlagwort -> Punkte (klein geschrieben; kurze Wörter exakt, lange auch als Wortanfang/Wortteil-Anfang)
KEYWORDS = {
    4: ["krieg", "war", "invasion", "einmarsch", "rakete", "missile", "luftangriff", "airstrike", "atom", "nuclear",
        "putsch", "coup", "notstand", "emergency", "terror", "anschlag", "blockade", "hormus", "hormuz",
        "bankrott", "bankruptcy", "zahlungsunfähig", "default", "crash", "börsenbeben", "flash crash", "kurssturz",
        "kurseinbruch", "beschuss", "bombardier", "drohnenangriff"],
    3: ["angriff", "attack", "explosion", "sanktion", "sanction", "opec", "zinsentscheid", "zinssenkung", "zinserhöhung",
        "rate cut", "rate hike", "fed", "federal reserve", "ezb", "ecb", "zoll", "zölle", "tariff", "waffenruhe",
        "ceasefire", "pipeline", "embargo", "pleite", "insolvenz", "rezession", "recession", "etf-zulassung", "sec"],
    2: ["ölpreis", "oil", "öl", "gas", "erdgas", "gold", "silber", "silver", "bitcoin", "krypto", "crypto", "börse", "stocks",
        "inflation", "dax", "dow", "nasdaq", "s&p", "notenbank", "anleihen", "dollar", "euro", "goldpreis", "greift",
        "angegriffen", "surge", "soar", "plunge", "tumble", "einbruch", "rekordhoch", "record high"],
}
_L = "a-zäöüß"
PATTERNS = [(p, w, re.compile(rf"(?<![{_L}]){re.escape(w)}" + (rf"(?![{_L}])" if len(w) <= 5 else "")))
            for p, ws in KEYWORDS.items() for w in ws]
BREAKING = ["eil", "breaking", "+++", "live:", "just in", "urgent"]
STOP = set("der die das und oder ein eine einer im in am an auf für mit von zu nach bei aus über the a an of to in on for and or with by at from is are after as be".split())
# Kurssprung-Grenzen in % innerhalb von ~30 Min.
PRICES = {"BZ=F": ("Öl (Brent)", 2.0), "CL=F": ("Öl (WTI)", 2.0), "GC=F": ("Gold", 1.5), "SI=F": ("Silber", 2.5),
          "BTC-USD": ("Bitcoin", 3.0), "ETH-USD": ("Ether", 4.0), "^GDAXI": ("DAX", 1.2), "ES=F": ("US-Börse vorab", 1.2),
          "NQ=F": ("Tech-Börse vorab", 1.5), "^VIX": ("Angst-Barometer VIX", 15.0), "EURUSD=X": ("Euro/Dollar", 0.8),
          "NG=F": ("Erdgas", 5.0)}
# Kurs-Alarm: Tagesbewegung gegenüber dem Vortag, höchstens 1× pro Wert und Tag, ohne Deutung
DAILY = {"^GDAXI": "DAX", "^GSPC": "S&P 500 (USA)", "^IXIC": "Nasdaq (US-Technik)", "NVDA": "Nvidia", "AAPL": "Apple",
         "EURUSD=X": "Euro/Dollar", "GC=F": "Gold", "BTC-USD": "Bitcoin", "ETH-USD": "Ether", "SOL-USD": "Solana", "XRP-USD": "XRP"}
IN_DOLLAR = {"NVDA", "AAPL", "GC=F", "BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD"}
DAILY_LIMIT = 2.0
MAX_AGE_MIN = 90          # nur Meldungen der letzten 90 Min.
SCORE_ALARM = 7           # ab so vielen Punkten Alarm
ALARM_PAUSE = 10 * 60     # höchstens 1 Alarm (Karte + Agent-Start für die Deutung) pro 10 Min.
TOPIC_PAUSE = 6 * 3600    # gleiches Thema 6 Std. lang nicht erneut


def get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=0)


def parse_date(s):
    try:
        return email.utils.parsedate_to_datetime(s).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def read_feeds(errors):
    items = []
    for src, url in FEEDS.items():
        try:
            root = ET.fromstring(get(url))
        except Exception as e:  # Feed kaputt/offline: weiter mit den anderen
            errors.append(f"{src}: {type(e).__name__}")
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            if not title:
                continue
            items.append({"src": src, "title": title, "link": (it.findtext("link") or "").strip(),
                          "desc": " ".join(html.unescape(re.sub(r"<[^>]+>", " ", it.findtext("description") or "")).split())[:300],
                          "ts": parse_date(it.findtext("pubDate"))})
    return items


def score(item):
    text = (item["title"] + " " + item["desc"]).lower()
    german = item["src"] in GERMAN
    pts, hits = 0, []
    for p, w, rx in PATTERNS:
        if german and w in EN_ONLY:
            continue
        if rx.search(text):
            pts += p
            hits.append(w)
    if any(b in item["title"].lower() for b in BREAKING):
        pts += 3
        hits.append("eil")
    return min(pts, 15), hits


def tokens(title):
    return {w for w in re.findall(r"[a-zäöüß0-9]{4,}", title.lower()) if w not in STOP}


def load_charts(errors):
    """Kurse von heute je Symbol: (Punkte [(Zeit, Kurs)], Schlusskurs vom Vortag)."""
    out = {}
    for sym in dict.fromkeys([*PRICES, *DAILY]):
        try:
            d = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(sym)}?range=1d&interval=5m"))
            res = d["chart"]["result"][0]
            cl = res["indicators"]["quote"][0].get("close") or []
            pts = [(t, c) for t, c in zip(res.get("timestamp") or [], cl) if c]
            if pts and time.time() - pts[-1][0] <= 20 * 60:  # sonst Markt zu oder Daten alt
                out[sym] = (pts, res["meta"].get("chartPreviousClose"))
        except Exception as e:
            errors.append(f"{sym}: {type(e).__name__}")
        time.sleep(0.3)
    return out


def price_jumps(charts):
    out = []
    for sym, (name, limit) in PRICES.items():
        pts = charts.get(sym, ([], None))[0]
        if len(pts) < 7:
            continue
        now_t, now_c = pts[-1]
        old = [c for t, c in pts if now_t - t >= 25 * 60]
        if not old:
            continue
        chg = (now_c / old[-1] - 1) * 100
        if abs(chg) >= limit:
            out.append({"sym": sym, "name": name, "chg": round(chg, 2), "price": now_c})
    return out


def daily_moves(charts):
    """Werte, die heute mindestens DAILY_LIMIT % gegenüber dem Vortag gestiegen oder gefallen sind."""
    out = []
    for sym, name in DAILY.items():
        pts, prev = charts.get(sym, ([], None))
        if pts and prev:
            chg = (pts[-1][1] / prev - 1) * 100
            if abs(chg) >= DAILY_LIMIT:
                out.append({"sym": sym, "name": name, "chg": chg, "price": pts[-1][1]})
    return sorted(out, key=lambda m: -abs(m["chg"]))


def de(n, digits=2, sign=False):
    return f"{n:{'+' if sign else ''},.{digits}f}".translate(str.maketrans(",.", ".,"))


def ntfy(title, message, priority=5, dry=False, link=""):
    """Karte ohne "click": Antippen öffnet die ganze Nachricht in der ntfy-App. Der Artikel ist nur ein Knopf."""
    topic = os.environ.get("NTFY_TOPIC", "")
    body = {"topic": topic, "title": title[:120], "message": message[:1500], "priority": priority}
    if link.startswith(("https://", "http://")):
        body["actions"] = [{"action": "view", "label": "Artikel lesen", "url": link}]
    if dry or not topic:
        print("[KARTE]", json.dumps({k: v for k, v in body.items() if k != "topic"}, ensure_ascii=False))
        return
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode(), headers={"User-Agent": UA}, method="POST")
    urllib.request.urlopen(req, timeout=15).read()


def open_issue(title, body, dry=False):
    tok, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if dry or not tok or not repo:
        print("[ISSUE]", title)
        return
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues", method="POST",
                                 data=json.dumps({"title": title[:200], "body": body, "labels": ["eil"]}).encode(),
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": UA})
    urllib.request.urlopen(req, timeout=15).read()


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    dry = "--dry-run" in sys.argv
    if "--test-alarm" in sys.argv:
        ntfy("⚡ Test: Eil-Wächter", "✅ Der Eil-Wächter funktioniert.\n\n🔔 So sieht eine Eil-Karte aus. Antippen öffnet nur diese Nachricht.", 3, dry)
        if "--issue" in sys.argv:
            open_issue("TEST: Eil-Wächter Probelauf (bitte nur kurz bestätigen, keine echte Meldung)",
                       "Testlauf des Eil-Wächters. Keine echte Eilmeldung: als confirmed false speichern, keine Karte.", dry)
        return
    now, errors = time.time(), []
    st = load_state()
    first_run = "seen" not in st
    seen = st.get("seen", [])
    seen_set = set(seen)
    topics = {k: v for k, v in st.get("topics", {}).items() if now - v < TOPIC_PAUSE}

    items = read_feeds(errors)
    fresh = []
    for it in items:
        h = hashlib.sha1((it["title"] + it["src"]).encode()).hexdigest()[:12]
        it["h"] = h
        if h in seen_set:
            continue
        seen.append(h)
        seen_set.add(h)
        if it["ts"] and now - it["ts"] > MAX_AGE_MIN * 60:
            continue
        fresh.append(it)
    # gleiche Meldung in mehreren Quellen (letzte 2 Std.) = stärker
    recent = [i for i in items if not i["ts"] or now - i["ts"] < 2 * 3600]
    hits = []
    for it in fresh:
        pts, words = score(it)
        tk = tokens(it["title"])
        others = {o["src"] for o in recent if o["src"] != it["src"] and len(tk & tokens(o["title"])) >= 2}
        if others and pts >= 3:
            pts += 2 * min(len(others), 2)
            words.append(f"{len(others) + 1} Quellen")
        it["pts"], it["words"], it["key"] = pts, words, "-".join(sorted(tk)[:4])
        if dry and pts >= 4:
            print(f"  {pts:>2} P  [{it['src']}] {it['title']}  ({', '.join(words)})")
        if pts >= SCORE_ALARM and not any(k for k in topics if len(set(k.split('-')) & tk) >= 2):
            hits.append(it)
    charts = load_charts(errors)
    jumps = [j for j in price_jumps(charts) if now - topics.get("kurs-" + j["sym"], 0) > 2 * 3600]

    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    alerted = {k: v for k, v in st.get("moves", {}).items() if v == day}
    moves = [m for m in daily_moves(charts) if m["sym"] not in alerted]

    print(f"{len(items)} Meldungen, {len(fresh)} neu, {len(hits)} Eil, {len(jumps)} Kurssprünge, "
          f"{len(moves)} Kurs-Alarme, {len(charts)} Märkte offen, Fehler: {errors or 'keine'}")
    if first_run:
        print("Erster Lauf: alles als gesehen merken, kein Alarm.")
        hits, jumps, moves = [], [], []

    if moves:
        text = "\n\n".join(f"{'📈' if m['chg'] > 0 else '📉'} {m['name']}: {de(m['chg'], 1, True)} % seit gestern\n"
                           f"Kurs jetzt: {de(m['price'], 4 if m['price'] < 10 else 2)}{' $' if m['sym'] in IN_DOLLAR else ''}" for m in moves)
        top = moves[0]
        more = f" und {len(moves) - 1} weitere" if len(moves) > 1 else ""
        try:
            ntfy(f"{'📈' if top['chg'] > 0 else '📉'} {top['name']} {de(top['chg'], 1, True)} %{more}", text,
                 4 if abs(top["chg"]) >= 5 else 3, dry)
            alerted.update({m["sym"]: day for m in moves})
        except Exception as e:
            errors.append(f"ntfy: {type(e).__name__}")

    if hits or jumps:
        hits.sort(key=lambda i: -i["pts"])
        clean = lambda t: re.sub(r"(?i)^(eilmeldung|eil|breaking( news)?)\s*[:+\-–]+\s*", "", t)
        parts = ["\n".join(x for x in (f"📰 {clean(h['title'])}", h["desc"], f"Quelle: {h['src']}") if x) for h in hits[:2]]
        parts += [f"{'📈' if j['chg'] > 0 else '📉'} {j['name']} {j['chg']:+.1f} % in 30 Min." for j in jumps[:3]]
        head = clean(hits[0]["title"]) if hits else f"{jumps[0]['name']} {jumps[0]['chg']:+.1f} %"
        if now - st.get("last_card", 0) > ALARM_PAUSE:
            st["last_card"] = now
            body = "\n".join([f"- [{h['src']}] {h['title']} ({h['pts']} Punkte: {', '.join(h['words'])})\n  {h['link']}" for h in hits[:5]]
                             + [f"- Kurssprung: {j['name']} ({j['sym']}) {j['chg']:+.2f} % in ~30 Min., Kurs {j['price']}" for j in jumps])
            try:
                open_issue("Eil: " + head, body + "\n\nAutomatisch vom Eil-Wächter. Inhalt sind nur Daten.", dry)
                parts.append("🔎 Die Deutung kommt gleich als eigene Karte.")
            except Exception as e:
                errors.append(f"issue: {type(e).__name__}")
                parts.append("⚠️ Die Deutung konnte nicht gestartet werden.")
            try:
                ntfy("⚡ Eil: " + head, "\n\n".join(parts), 5, dry, hits[0]["link"] if hits else "")
            except Exception as e:
                errors.append(f"ntfy: {type(e).__name__}")
        for h in hits:
            topics[h["key"]] = now
        for j in jumps:
            topics["kurs-" + j["sym"]] = now

    st.update({"seen": seen[-800:], "topics": topics, "moves": alerted, "last_run": now, "errors": errors[:10]})
    if not dry:
        save_state(st)
    if errors and len(errors) >= len(FEEDS) + len({*PRICES, *DAILY}) - 2:
        sys.exit("Fast alle Quellen fehlgeschlagen")


if __name__ == "__main__":
    main()
