#!/usr/bin/env python3
"""🎬 Кліпи YouTube — найкращі музичні кліпи: тренди, «вистрілило», обговорюють, класика всіх часів, вічнозелені.

Джерела (поєднуємо, щоб нічого не пропустити й не тягнути сміття):
  1) Вікідані (CC0) — «канон»: пісні/кліпи з YouTube-ID і лічильником переглядів ≥ 50 млн, плюс українські й російськомовні
     (мова твору, країна, громадянство виконавця) — раз на 30 днів;
  2) YouTube Data API: популярна музика (категорія 10) по 8 країнах — щодня;
  3) YouTube Data API: нові відео з каналів, що вже дали кліпи в рейтинг (VEVO, лейбли, офіційні канали артистів) — щодня по колу;
  4) щоденний знімок переглядів/лайків/коментарів усіх відстежуваних кліпів → власний приріст за добу й тиждень.
Фільтри: лише категорія «Музика», 1:30–11:00, без Lyric/Audio/Live/каверів/Shorts/«- Topic»/дитячого; одна пісня — один кліп
(найпопулярніше завантаження); підозра на накрутку (мало лайків і коментарів на перегляд) — нижче або геть.
Квота YouTube: ≤ 2500 од./добу (з 10 000 спільних з check.py). Запуск — .github/workflows/clips.yml.
"""
import gzip
import html
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

YT_KEY = (os.environ.get("YT_KEY") or "").strip()
SYNC_URL = (os.environ.get("SYNC_URL") or "").strip().rstrip("/")
SYNC_KEY = (os.environ.get("SYNC_KEY") or "").strip()
FORCE_WD = os.environ.get("FORCE_WD") == "1"
DB_FILE = Path("clips_db.json.gz")
KYIV = ZoneInfo("Europe/Kyiv")
D0 = date(2020, 1, 1)
UNITS = {"n": 0}
UNIT_CAP = 2500
LOG: list = []
REGIONS = ["UA", "US", "GB", "PL", "DE", "KZ", "CA", "AU"]        # KZ — російськомовні хіти без «російського» сегмента YouTube
MIN_VIEWS = {"all": 1_000_000, "en": 1_000_000, "ua": 50_000, "ru": 200_000}
TOP_N = 30


def log(s: str) -> None:
    print(s, flush=True)
    LOG.append(s[:300])


def http_json(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = 60):
    body = json.dumps(data).encode() if data is not None else None
    for a in range(3):
        req = urllib.request.Request(url, data=body, headers={"User-Agent": "svitlo-bot/1.0 (https://github.com/bylover/svitlo-bot)",
                                                               "Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and a < 2:
                time.sleep(3 * (a + 1)); continue
            raise RuntimeError(f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'ignore')}")
        except Exception:
            if a < 2:
                time.sleep(2); continue
            raise


def yt(path: str, **q) -> dict:
    if UNITS["n"] >= UNIT_CAP:
        raise RuntimeError("ліміт квоти кліпів на добу")
    UNITS["n"] += 1
    q["key"] = YT_KEY
    return http_json(f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode(q))


def dix(d: date) -> int:
    return (d - D0).days


# ---------- 1) Вікідані: канон ----------
WD_TYPES = "wd:Q7366 wd:Q134556 wd:Q193977 wd:Q105543609 wd:Q2188189"    # пісня, сингл, музичне відео, музичний твір
WD_Q = {
    "top": """SELECT ?y (MAX(?v) AS ?vv) (MIN(YEAR(?d)) AS ?yr) WHERE {
  ?i p:P1651 ?s ; wdt:P31 ?t . VALUES ?t { %s } ?s ps:P1651 ?y ; pq:P5436 ?v . FILTER(?v >= 50000000)
  OPTIONAL { ?i wdt:P577 ?d } } GROUP BY ?y LIMIT 15000""" % WD_TYPES,
    "ua": """SELECT ?y (SAMPLE(?lg) AS ?l) (MIN(YEAR(?d)) AS ?yr) WHERE {
  ?i wdt:P1651 ?y ; wdt:P31 ?t . VALUES ?t { %s }
  { ?i wdt:P407 wd:Q8798 BIND("ua" AS ?lg) } UNION { ?i wdt:P495 wd:Q212 BIND("uaa" AS ?lg) }
  UNION { ?i wdt:P175/wdt:P27 wd:Q212 BIND("uaa" AS ?lg) } UNION { ?i wdt:P175/wdt:P495 wd:Q212 BIND("uaa" AS ?lg) }
  OPTIONAL { ?i wdt:P577 ?d } } GROUP BY ?y LIMIT 10000""" % WD_TYPES,
    "ru": """SELECT ?y (SAMPLE(?lg) AS ?l) (MIN(YEAR(?d)) AS ?yr) WHERE {
  ?i wdt:P1651 ?y ; wdt:P31 ?t . VALUES ?t { %s }
  { ?i wdt:P407 wd:Q7737 BIND("ru" AS ?lg) } UNION { ?i wdt:P495 wd:Q159 BIND("rua" AS ?lg) }
  OPTIONAL { ?i wdt:P577 ?d } } GROUP BY ?y LIMIT 10000""" % WD_TYPES,
}


WD_ART = {"ua": """SELECT DISTINCT ?ch WHERE { ?p wdt:P2397 ?ch .
  { ?p wdt:P27 wd:Q212 ; wdt:P106 ?o . VALUES ?o { wd:Q177220 wd:Q639669 wd:Q488205 wd:Q2252262 wd:Q36834 wd:Q753110 wd:Q855091 } }
  UNION { ?p wdt:P31 ?b ; wdt:P495 wd:Q212 . VALUES ?b { wd:Q215380 wd:Q2088357 wd:Q5741069 } } } LIMIT 4000"""}


def wikidata_artists(db: dict) -> None:
    """Офіційні YouTube-канали українських артистів і гуртів (Вікідані P2397) → черга на повний обхід завантажень."""
    try:
        r = http_json("https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": WD_ART["ua"], "format": "json"}),
                      headers={"Accept": "application/sparql-results+json"}, timeout=90)
        chs = [b["ch"]["value"] for b in r.get("results", {}).get("bindings", []) if re.fullmatch(r"UC[\w-]{22}", b.get("ch", {}).get("value", ""))]
    except Exception as e:
        log(f"Вікідані (артисти UA): {str(e)[:120]}"); return
    q = db.setdefault("art_q", [])
    for c in chs:
        x = db["ch"].setdefault(c, {})
        x["ua"] = 1
        if c not in q and not x.get("art_done"):
            q.append(c)
    log(f"Вікідані (артисти UA): {len(chs)} каналів, у черзі {len(q)}")


def artists_crawl(db: dict, today: date, n_ch: int = 250) -> list:
    """Повний обхід (до 150 останніх відео) каналів українських артистів — порціями по n_ch на добу."""
    q, C = db.get("art_q") or [], db["ch"]
    pick, db["art_q"] = q[:n_ch], q[n_ch:]
    miss = [c for c in pick if not C[c].get("up")]
    for i in range(0, len(miss), 50):
        try:
            r = yt("channels", part="contentDetails,snippet", id=",".join(miss[i:i + 50]), maxResults=50)
            for it in r.get("items", []):
                C[it["id"]]["up"] = ((it.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
                C[it["id"]]["co"] = (it.get("snippet") or {}).get("country", "")
                C[it["id"]]["t"] = (it.get("snippet") or {}).get("title", "")
        except Exception as e:
            log(f"Канали артистів: {str(e)[:80]}")

    def one(c):
        up, out, tok = C.get(c, {}).get("up"), [], ""
        if not up:
            return []
        for _ in range(3):
            try:
                r = yt("playlistItems", part="contentDetails", playlistId=up, maxResults=50, **({"pageToken": tok} if tok else {}))
            except Exception:
                break
            out += [it["contentDetails"]["videoId"] for it in r.get("items", [])]
            tok = r.get("nextPageToken")
            if not tok:
                break
        return out
    ids = []
    with ThreadPoolExecutor(6) as ex:
        for c, lst in zip(pick, ex.map(one, pick)):
            C[c]["art_done"] = dix(today)
            for v in lst:
                if v not in db["v"]:
                    db["v"][v] = {"wl": "uaa", "src": ""}
                    ids.append(v)
    log(f"Артисти UA: обійдено {len(pick)} каналів, нових відео {len(ids)}, у черзі {len(db['art_q'])}")
    return ids


def wikidata(db: dict) -> dict:
    """{video_id: {"src": "w", "wl": мова-підказка, "wy": рік}}"""
    out = {}
    for k, q in WD_Q.items():
        try:
            r = http_json("https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": q, "format": "json"}),
                          headers={"Accept": "application/sparql-results+json"}, timeout=90)
            rows = r.get("results", {}).get("bindings", [])
        except Exception as e:
            log(f"Вікідані ({k}): {str(e)[:120]}")
            continue
        n = 0
        for b in rows:
            y = (b.get("y") or {}).get("value", "").strip()
            if not re.fullmatch(r"[\w-]{11}", y):
                continue
            x = out.setdefault(y, {})
            yr = (b.get("yr") or {}).get("value")
            if yr and yr.lstrip("-").isdigit() and 1900 < int(yr) <= datetime.now().year:
                x["wy"] = min(int(yr), x.get("wy") or 9999)
            lg = (b.get("l") or {}).get("value")
            if lg and lg in ("ua", "ru") or (lg and not x.get("wl")):
                x["wl"] = lg
            n += 1
        log(f"Вікідані ({k}): {n} кліпів")
        time.sleep(2)
    return out


# ---------- фільтри й мова ----------
NEG = re.compile(r"lyric|lyrics|\baudio\b|visuali[sz]er|karaoke|instrumental|\b8d\b|slowed|sped ?up|nightcore|reaction|\bcover\b|"
                 r"live at|live from|\(live|\[live|\blive session|acoustic session|концерт|кавер|текст пісні|текст песни|караоке|"
                 r"#shorts|\bshorts\b|teaser|тизер|trailer|трейлер|behind the scenes|making of|backstage|bts\)|full album|повний альбом|"
                 r"полный альбом|\bmix\b.*\d{2,}|megamix|mash-?up|tutorial|урок|туторіал|\bcompilation|збірка|сборник|1 hour|10 hours|"
                 r"ремікс|remix|remake|parody|пародія|пародия|fan ?made|fanmade|ai cover|nightcore|voice of|голос країни|голос\.|"
                 r"x[- ]?factor|х[- ]?фактор|one take|vocal performance|playthrough|drum cam|guitar cam|mood video|"
                 r"rehearsal|репетиц|semi[- ]final|grand final|national selection|нацвідбір|нацотбор", re.I)
POS = re.compile(r"official\s*(music\s*)?video|music\s*video|official\s*clip|\bm/?v\b|кліп|клип|official\s*4k|офіційн|официальн|vevo", re.I)
GENRES = {"pop": r"/Pop_music", "rap": r"/Hip_hop_music", "rock": r"/Rock_music|/Heavy_metal", "edm": r"/Electronic_music",
          "rnb": r"/Rhythm_and_blues|/Soul_music", "latin": r"/Music_of_Latin_America|/Reggaeton", "asia": r"/Music_of_Asia|/K-pop", "indie": r"/Independent_music"}
def genres_of(tops: str) -> list:
    g = [k for k, rx in GENRES.items() if re.search(rx, tops)]
    return [k for k in g if k != "pop"] or g


UA_L = re.compile(r"[іїєґІЇЄҐ]")
RU_L = re.compile(r"[ыэъёЫЭЪЁ]|[чшжщЧШЖЩ][ьЬ]|сч|Сч|СЧ|\w{2,}(?:ая|яя|ое|ые|ие|АЯ|ОЕ|ЫЕ|ИЕ)(?![\w])")
CYR = re.compile(r"[а-яА-Я]")


def dur_s(iso: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


RU_W = re.compile(r"(?<![\w])(и|что|это|меня|тебя|любовь|любви|когда|где|как|нет|если|он|мы|вы|ещё|еще|только|сердце|мамочка|навсегда|мужчина|женщина|девочка|ночи|глаза|жизнь|город|города|"
                  r"мой|твой|свой|такой|другой|без тебя|для тебя|премьера|клипа|клип|песня|официальн\w*)(?![\w])", re.I)
UA_W = re.compile(r"(?<![\w])(і|й|та|що|це|мене|тебе|кохання|коли|де|як|ні|якщо|він|ми|ви|лише|серце|назавжди|мій|твій|свій|"
                  r"без тебе|для тебе|прем[ʼ'’]?єра|кліпу|кліп|пісня|офіційн\w*)(?![\w])", re.I)
OTHER_CYR = re.compile(r"[әғқңөұүһўӘҒҚҢӨҰҮҺЎ]")         # казахська, киргизька, білоруська тощо


def lang_of(title: str, dal: str, hint: str, ch_country: str, pub: str = "") -> str:
    """ua / ru / en / x; «ua?»/«ru?» — непевно, уточнюється мовою інших кліпів цього каналу (resolve_langs)."""
    dal = (dal or "").lower()
    if re.search(r"[\u0590-\u07ff\u0900-\u0dff\u0e00-\u0eff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", title) or OTHER_CYR.search(title):
        return "x"                                    # корейська, японська, гінді, арабська, казахська тощо
    if dal[:2] in ("kk", "ky", "uz", "tg", "tt", "ba", "be", "az", "mn", "sr", "bg", "mk"):
        return "x"                                    # тег YouTube: казахська, киргизька, білоруська, сербська тощо
    uah = hint in ("ua", "uaa") or ch_country == "UA"
    if CYR.search(title):                             # спершу — літери й слова назви, потім тег YouTube, потім канал/Вікідані
        song = re.split(r"\s[-–—]\s|\s/\s", title, maxsplit=1)
        t2 = song[1] if len(song) > 1 and CYR.search(song[1]) else title   # дивимось на назву пісні, не на ім'я артиста
        ru = bool(RU_L.search(t2)) or bool(RU_W.search(t2))
        ua = bool(UA_L.search(t2)) or bool(UA_W.search(t2))
        if ua != ru:
            return "ua" if ua else "ru"
        if hint in ("ua", "ru"):                      # Вікідані: «мова твору» — надійніше за тег YouTube (у KAZKA — en-US)
            return hint
        if dal.startswith("uk"):
            return "ua"
        if dal.startswith("ru"):
            return "ru?" if uah else "ru"
        return "ua?" if uah else "ru?"
    if hint == "uaa" and ch_country not in ("", "UA") and not dal.startswith("uk"):
        return "x"                                    # латиниця від «укр.» артиста з каналу іншої країни (нім. реп Capital Bra тощо)
    if dal.startswith("uk"):                          # латиниця з тегом uk (Go_A, TVORCHI) — укр. артист
        return "ua" if uah else "x"
    if dal.startswith("ru"):                          # латиниця з тегом ru (MORGENSHTERN, IC3PEAK) — так, але узбецьке/казахське — ні
        return "ru" if hint in ("ru", "rua") else ("ru?" if uah or ch_country in ("RU", "BY") else "x")
    if re.search(r"punjabi|bollywood|haryanvi|bhojpuri|telugu|tamil|hindi|t-series|\bdesi\b|bhangra", title + " " + ch_country, re.I):
        return "x"
    if dal.startswith("en"):
        return "en"
    if dal:
        return "x"
    if hint == "ua":
        return "ua"
    if hint == "ru":
        return "ru"
    letters = re.sub(r"[^A-Za-zÀ-ÿ]", "", title)
    return "en" if letters and not re.search(r"[À-ÿ]", letters) and len(letters) >= 4 else "x"


def resolve_langs(db: dict) -> None:
    """Непевні «ua?»/«ru?» — за мовою, якою канал співає в кліпах з явними ознаками; інакше — за датою (до 2022 укр. артисти частіше рос.)."""
    cnt = {}
    for x in db["v"].values():
        if x.get("ok") and x.get("l") in ("ua", "ru") and x.get("ch"):
            c = cnt.setdefault(x["ch"], [0, 0]); c[0 if x["l"] == "ua" else 1] += 1
    for x in db["v"].values():
        l = x.get("l") or ""
        if not l.endswith("?"):
            continue
        ua_n, ru_n = cnt.get(x.get("ch"), [0, 0])
        if ua_n + ru_n >= 2 and max(ua_n, ru_n) >= 2 * min(ua_n, ru_n):
            x["l"] = "ua" if ua_n > ru_n else "ru"
        elif l == "ua?":
            x["l"] = "ua" if (x.get("p") or "9999") >= "2022-03" else "ru"
        else:
            x["l"] = "ru"


def clean_title(t: str, ch: str) -> str:
    t = html.unescape(t or "")
    t = re.sub(r"\s*[\(\[\|｜]\s*(?:official|офіційн|официальн|music video|video ?clip|m/?v|mv|кліп|клип|прем[ʼ'’]?єра|премьера|4k|hd|hq|remaster)[^\)\]\|]*[\)\]]?",
               "", t, flags=re.I)
    t = re.sub(r"\s*\b(official (music )?video|music video|official video clip)\b", "", t, flags=re.I)
    t = re.sub(r"\s*\bM/?V\b\s*$", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -|｜–—")
    if not re.search(r"\s[-–—]\s", t):
        a = re.sub(r"\s*(VEVO|Official|Music|TV|- Topic)\s*$", "", ch or "", flags=re.I).strip()
        if a and a.lower() not in t.lower():
            t = f"{a} — {t}"
    t = re.sub(r"\s[-–]\s", " — ", t, count=1)
    return t[:95]


def song_key(title: str) -> str:
    t = re.sub(r"\(.*?\)|\[.*?\]|feat\..*|ft\..*|prod\..*", "", title.lower())
    return re.sub(r"[^a-zа-яіїєґ0-9]+", "", t)[:60]


def apply_details(db: dict, items: list, src: str, today: date) -> int:
    """Повні дані відео → рішення «кліп чи ні», мова, знімок."""
    n = 0
    V, C = db["v"], db["ch"]
    for it in items:
        vid = it.get("id")
        sn, cd, st_, stt = it.get("snippet") or {}, it.get("contentDetails") or {}, it.get("statistics") or {}, it.get("status") or {}
        tops = " ".join((it.get("topicDetails") or {}).get("topicCategories") or [])
        if not vid or not sn:
            continue
        x = V.setdefault(vid, {})
        x.setdefault("src", "")
        if src not in x["src"]:
            x["src"] += src
        title, ch = sn.get("title", ""), sn.get("channelTitle", "")
        d = dur_s(cd.get("duration", ""))
        bad = (sn.get("categoryId") != "10" and "w" not in x["src"]) or not (90 <= d <= 660) or NEG.search(title) or \
            ch.endswith(" - Topic") or stt.get("madeForKids") or sn.get("liveBroadcastContent") in ("live", "upcoming")
        good = POS.search(title) or "vevo" in ch.lower() or "w" in x["src"]
        if not good and C.get(sn.get("channelId", ""), {}).get("ua") and sn.get("categoryId") == "10" and re.search(r"\s[-–—|]\s|[«\"“]", title):
            good = True                               # офіційний канал українського артиста (Вікідані)
        if "p" in x["src"] and not good:              # популярне без ознак офіційного кліпу — лише якщо канал уже давав кліпи
            good = C.get(sn.get("channelId", ""), {}).get("ok", 0) >= 2
        x["tp"] = tops; x["dl"] = sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or ""; x["rt"] = title
        x.update({"t": clean_title(title, ch), "c": ch, "ch": sn.get("channelId", ""), "p": (sn.get("publishedAt") or "")[:10], "d": d,
                  "l": lang_of(title, sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "", x.get("wl", ""),
                               C.get(sn.get("channelId", ""), {}).get("co", ""), (sn.get("publishedAt") or "")[:10]),
                  "ok": 0 if bad else (1 if good else 0), "g": genres_of(tops)})
        snap(x, st_, today)
        if x["ok"]:
            c = C.setdefault(x["ch"], {"t": ch})
            c["ok"] = c.get("ok", 0) + (0 if c.get("seen_v", {}).get(vid) else 1)
            c.setdefault("seen_v", {})[vid] = 1
            n += 1
    return n


def snap(x: dict, st_: dict, today: date) -> None:
    vw = int(st_.get("viewCount") or 0)
    if not vw:
        return
    x["vw"], x["lk"], x["cm"] = vw, int(st_.get("likeCount") or 0), int(st_.get("commentCount") or 0)
    h = [p for p in (x.get("h") or []) if p[0] != dix(today)] + [[dix(today), vw]]
    cut = dix(today) - 45
    x["h"] = [p for p in h if p[0] >= cut]
    x["seen"] = dix(today)


def details(db: dict, ids: list, src: str, today: date) -> int:
    ids = [i for i in dict.fromkeys(ids) if i]
    chunks = [ids[i:i + 50] for i in range(0, len(ids), 50)]

    def one(ch_):
        try:
            return yt("videos", part="snippet,contentDetails,statistics,status,topicDetails", id=",".join(ch_), maxResults=50).get("items", [])
        except Exception as e:
            log(f"YouTube videos: {str(e)[:100]}")
            return []
    n = 0
    with ThreadPoolExecutor(6) as ex:
        for items in ex.map(one, chunks):
            n += apply_details(db, items, src, today)
    return n


def stats_all(db: dict, today: date) -> None:
    """Щоденний знімок усіх відстежуваних кліпів (1 од. на 50)."""
    ids = [v for v, x in db["v"].items() if x.get("ok") and x.get("seen") != dix(today)]
    chunks = [ids[i:i + 50] for i in range(0, len(ids), 50)]
    got = set()

    def one(ch_):
        try:
            return yt("videos", part="statistics", id=",".join(ch_), maxResults=50).get("items", [])
        except Exception as e:
            log(f"YouTube статистика: {str(e)[:100]}")
            return None
    with ThreadPoolExecutor(6) as ex:
        for ch_, items in zip(chunks, ex.map(one, chunks)):
            if items is None:
                continue
            for it in items:
                x = db["v"].get(it["id"])
                if x:
                    snap(x, it.get("statistics") or {}, today); got.add(it["id"])
            for vid in ch_:                           # не повернувся — видалений/приватний; після 3 разів прибираємо
                if vid not in got:
                    x = db["v"][vid]; x["miss"] = x.get("miss", 0) + 1
                    if x["miss"] >= 3:
                        x["ok"] = 0
    log(f"Знімок: {len(got)} з {len(ids)} кліпів")


def popular(db: dict, today: date) -> list:
    ids = []
    for rg in REGIONS:
        tok = ""
        for _ in range(4):
            try:
                r = yt("videos", part="id", chart="mostPopular", videoCategoryId="10", regionCode=rg, maxResults=50, **({"pageToken": tok} if tok else {}))
            except Exception as e:
                log(f"Популярне {rg}: {str(e)[:80]}"); break
            ids += [it["id"] for it in r.get("items", [])]
            tok = r.get("nextPageToken")
            if not tok:
                break
    log(f"Популярна музика по {len(REGIONS)} країнах: {len(set(ids))} відео")
    return ids


def channels_new(db: dict, today: date) -> list:
    """Нові завантаження з каналів, що дали ≥ 2 кліпи: топ-120 за приростом + 60 по колу."""
    C = db["ch"]
    good = [c for c, x in C.items() if x.get("ok", 0) >= 2]
    w = {}
    for x in db["v"].values():
        if x.get("ok") and x.get("ch"):
            w[x["ch"]] = w.get(x["ch"], 0) + (delta(x, 7, today)[0] or 0)
    top = sorted(good, key=lambda c: -w.get(c, 0))[:120]
    rest = sorted(c for c in good if c not in top)
    ptr = db.get("ch_ptr", 0) % max(1, len(rest) or 1)
    pick = top + (rest[ptr:ptr + 60] if rest else [])
    db["ch_ptr"] = ptr + 60
    miss_up = [c for c in pick if not C[c].get("up")]
    for i in range(0, len(miss_up), 50):
        try:
            r = yt("channels", part="contentDetails,snippet", id=",".join(miss_up[i:i + 50]), maxResults=50)
            for it in r.get("items", []):
                C[it["id"]]["up"] = ((it.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
                C[it["id"]]["co"] = (it.get("snippet") or {}).get("country", "")
        except Exception as e:
            log(f"Канали: {str(e)[:80]}")
    cut = (today - timedelta(days=120)).isoformat()
    new = []

    def one(c):
        up = C.get(c, {}).get("up")
        if not up:
            return []
        try:
            r = yt("playlistItems", part="contentDetails", playlistId=up, maxResults=50)
        except Exception:
            return []
        return [it["contentDetails"]["videoId"] for it in r.get("items", [])
                if (it.get("contentDetails") or {}).get("videoPublishedAt", "")[:10] >= cut]
    with ThreadPoolExecutor(6) as ex:
        for lst in ex.map(one, pick):
            new += [v for v in lst if v not in db["v"]]
    log(f"Канали: перевірено {len(pick)}, нових відео за 120 дн.: {len(new)}")
    return new


# ---------- рейтинги ----------
def delta(x: dict, days: int, today: date):
    """(приріст за days, оцінка?) — якщо історії менше, масштабуємо; для нових відео — усі перегляди з дня публікації."""
    h = x.get("h") or []
    if not h:
        return None, False
    last_d, last_v = h[-1]
    base = [p for p in h if p[0] <= last_d - days]
    if base:
        return last_v - base[-1][1], False
    age = age_days(x, today)
    if age is not None and age <= days:
        return last_v, False
    if len(h) >= 2 and h[-1][0] > h[0][0]:
        span = h[-1][0] - h[0][0]
        return int((last_v - h[0][1]) * days / span), True
    if age and age <= 365:
        return int(last_v / max(age, 1) * days), True   # перший день — середній темп з публікації
    return None, False


def age_days(x: dict, today: date):
    try:
        return max(0, (today - date.fromisoformat(x["p"])).days)
    except Exception:
        return None


def year_of(x: dict) -> int:
    try:
        py = int(x["p"][:4])
    except Exception:
        py = 0
    return min(x["wy"], py) if x.get("wy") and py else (x.get("wy") or py)


def in_lang(x: dict, L: str) -> bool:
    l = x.get("l")
    if L == "all":
        return True
    if L == "ua":
        return l == "ua" or (x.get("wl") == "uaa" and l == "en")
    return l == L


def suspicious(x: dict) -> bool:
    """Ймовірна накрутка/реклама: мільйони переглядів, але майже ніхто не лайкає й не коментує."""
    vw, lk, cm = x.get("vw", 0), x.get("lk", 0), x.get("cm", 0)
    return vw >= 2_000_000 and (lk / vw) < 0.0006 and (cm / vw) < 0.00002


def rank(db: dict, today: date) -> dict:
    V = {v: x for v, x in db["v"].items() if x.get("ok") and x.get("vw")}
    best = {}                                         # одна пісня — один кліп (найпопулярніше завантаження)
    for v, x in V.items():
        k = song_key(x["t"])
        if k and (k not in best or x["vw"] > V[best[k]]["vw"]):
            best[k] = v
    V = {v: V[v] for v in best.values()}
    for x in V.values():
        x["_d1"], x["_e1"] = delta(x, 1, today)
        x["_d7"], x["_e7"] = delta(x, 7, today)
        x["_age"] = age_days(x, today)
        x["_sus"] = suspicious(x)
    out = {}
    yr_now = today.year
    for L in ("all", "ua", "en", "ru"):
        pool = [(v, x) for v, x in V.items() if in_lang(x, L)]
        mv = MIN_VIEWS[L]
        f = lambda key, cond=lambda x: True: [v for v, x in sorted([p for p in pool if cond(p[1]) and not p[1]["_sus"]], key=key)][:TOP_N]
        out[f"{L}:td"] = f(lambda p: -(p[1]["_d1"] or 0), lambda x: (x["_d1"] or 0) > 0)
        out[f"{L}:tw"] = f(lambda p: -(p[1]["_d7"] or 0), lambda x: (x["_d7"] or 0) > 0)

        def fire(x):
            rate = x["vw"] / max(x["_age"] or 1, 1)
            acc = 1.0
            if x["_d7"] and x["_d1"] and not x["_e7"]:
                acc = max(0.5, min(2.0, x["_d1"] / max(1, x["_d7"] / 7)))
            return rate * acc
        out[f"{L}:fi"] = f(lambda p: -fire(p[1]), lambda x: x["_age"] is not None and x["_age"] <= 60 and x["vw"] >= mv)
        out[f"{L}:tk"] = f(lambda p: -((p[1]["cm"] * 5 + p[1]["lk"]) / p[1]["vw"] * math.log10(p[1]["vw"])),
                           lambda x: x["_age"] is not None and x["_age"] <= 365 and x["vw"] >= mv * 2 and x["lk"])
        out[f"{L}:cl"] = f(lambda p: -p[1]["vw"])
        for dec, lo, hi in (("c80", 0, 1990), ("c90", 1990, 2000), ("c00", 2000, 2010), ("c10", 2010, 2020), ("c20", 2020, 2100)):
            out[f"{L}:{dec}"] = f(lambda p: -p[1]["vw"], lambda x, lo=lo, hi=hi: lo <= (year_of(x) or 0) < hi)
        for g in GENRES:                              # жанри (теми YouTube): тренд тижня й класика
            out[f"{L}:tw:{g}"] = f(lambda p: -(p[1]["_d7"] or 0), lambda x, g=g: g in (x.get("g") or []) and (x["_d7"] or 0) > 0)
            out[f"{L}:cl:{g}"] = f(lambda p: -p[1]["vw"], lambda x, g=g: g in (x.get("g") or []))
        out[f"{L}:ev"] = f(lambda p: -(p[1]["_d7"] or 0), lambda x: year_of(x) and year_of(x) <= yr_now - 5 and (x["_d7"] or 0) > 0)
    return out, V


def marks(lists: dict, prev: dict) -> dict:
    res = {}
    for k, lst in lists.items():
        pv = prev.get(k) or []
        res[k] = [[v, "🆕" if pv and v not in pv else (f"⬆️{pv.index(v) - i}" if v in pv and pv.index(v) - i >= 3 else "")] for i, v in enumerate(lst)]
    return res


def main() -> None:
    t0 = time.time()
    now = datetime.now(KYIV)
    today = now.date()
    if not YT_KEY:
        log("Немає YT_KEY — пропуск"); return
    try:
        db = json.loads(gzip.decompress(DB_FILE.read_bytes()).decode("utf-8"))
    except Exception:
        db = {"v": {}, "ch": {}}
    db.setdefault("v", {}); db.setdefault("ch", {})
    ok = True
    try:
        if FORCE_WD or not db.get("wd") or dix(today) - db["wd"] >= 30:      # канон — раз на 30 днів
            wd = wikidata(db)
            for v, w in wd.items():
                x = db["v"].setdefault(v, {})
                x.update({k: w[k] for k in ("wy", "wl") if w.get(k)})
                x.setdefault("src", "")
                if "w" not in x["src"]:
                    x["src"] += "w"
            todo = [v for v in wd if not db["v"][v].get("t")]
            if wd:
                db["wd"] = dix(today)
            log(f"Канон: нових для перевірки {len(todo)} → кліпів {details(db, todo, 'w', today)}")
            wikidata_artists(db)
        if not db.get("art_init"):                    # перший раз — без очікування 30 днів
            wikidata_artists(db); db["art_init"] = 1
        if db.get("art_q"):
            log(f"Артисти UA → кліпів {details(db, artists_crawl(db, today), 'a', today)}")
        pop = popular(db, today)
        log(f"Популярне → кліпів {details(db, [v for v in pop if v not in db['v'] or not db['v'][v].get('t')], 'p', today)}")
        for v in pop:
            if v in db["v"] and "p" not in db["v"][v].get("src", ""):
                db["v"][v]["src"] += "p"
        new = channels_new(db, today)
        log(f"Нове з каналів → кліпів {details(db, new, 'u', today)}")
        stats_all(db, today)
        if db.get("lang_v") != 7:                     # нові правила мови/фільтра — перераховуємо збережене без витрати квоти
            for x in db["v"].values():
                if x.get("rt"):
                    x["l"] = lang_of(x["rt"], x.get("dl", ""), x.get("wl", ""), db["ch"].get(x.get("ch", ""), {}).get("co", ""), x.get("p", ""))
                    if x.get("ok") and (NEG.search(x["rt"]) or ("a" in x.get("src", "") and "w" not in x.get("src", "") and not POS.search(x["rt"])
                                                                   and not re.search(r"\s[-–—|]\s|[«\"“]", x["rt"]))):
                        x["ok"] = 0
            db["lang_v"] = 7
        old = [v for v, x in db["v"].items() if x.get("ok") and "tp" not in x][:6000]   # перерахунок мови/жанру за новими правилами (~120 од., один раз)
        if old:
            details(db, old, "", today)
        for v, x in list(db["v"].items()):           # прибираємо «не кліпи» й дрібне нове, що не вистрілило (щоб база не росла)
            a = age_days(x, today)
            if not x.get("ok") and x.get("t") and "w" not in x.get("src", ""):
                del db["v"][v]
            elif x.get("ok") and "w" not in x.get("src", "") and a and a > 180 and x.get("vw", 0) < 3_000_000 and (delta(x, 7, today)[0] or 0) < 20_000:
                del db["v"][v]
        resolve_langs(db)
        lists, V = rank(db, today)
        prev = db.get("prev") if db.get("prev_day") != dix(today) else db.get("prev0", {})
        if db.get("prev_day") != dix(today):
            db["prev0"], db["prev_day"] = db.get("prev", {}), dix(today)
        db["prev"] = lists
        mk = marks(lists, prev or {})
        used = {v for lst in lists.values() for v in lst}
        meta = {v: {"t": V[v]["t"], "c": V[v].get("c", ""), "p": V[v].get("p", ""), "y": year_of(V[v]), "vw": V[v]["vw"], "lk": V[v]["lk"], "cm": V[v]["cm"],
                    "d1": V[v]["_d1"], "d7": V[v]["_d7"], "e": 1 if V[v]["_e7"] else 0, "l": V[v].get("l", ""), "g": V[v].get("g", [])} for v in used}
        span = max((len(x.get("h") or []) for x in V.values()), default=0)
        for x in db["v"].values():                    # службові поля рейтингу не зберігаємо
            for k_ in [k_ for k_ in x if k_.startswith("_")]:
                del x[k_]
        cnt = {L: sum(1 for x in V.values() if in_lang(x, L)) for L in ("all", "ua", "en", "ru")}
        log(f"Рейтинги: кліпів {cnt['all']} (🇺🇦 {cnt['ua']} · 🇬🇧 {cnt['en']} · RU {cnt['ru']}), історії {span} дн., квота {UNITS['n']} од., {time.time() - t0:.0f} с")
    except Exception as e:
        ok = False
        log(f"Помилка: {str(e)[:200]}")
        mk, meta, cnt, span = None, None, None, 0
    DB_FILE.write_bytes(gzip.compress(json.dumps(db, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6))
    bj = {"🎬 Кліпи YouTube": {"t": now.strftime("%d.%m %H:%M"), "ts": int(time.time()), "ok": ok, "l": LOG[-12:], **({} if ok else {"e": LOG[-1][:120]})}}
    if SYNC_URL and SYNC_KEY:
        try:
            if mk is not None:
                payload = {"name": "clips.json", "json": {"upd": now.strftime("%d.%m %H:%M"), "lists": mk, "m": meta, "cnt": cnt, "span": span, "bj": bj}}
            else:                                     # збій — лишаємо старі рейтинги, оновлюємо лише журнал
                payload = {"name": "clips_bj.json", "json": bj}
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", payload)
            if mk is not None:
                http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "clips_bj.json", "json": bj})
            print("→ Cloudflare: ок")
        except Exception as e:
            print(f"→ Cloudflare: {str(e)[:150]}")


if __name__ == "__main__":
    main()
