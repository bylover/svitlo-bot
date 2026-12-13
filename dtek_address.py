"""
Перевірка відключень за адресою на сайті ДТЕК Київські електромережі (як у формі «Відсутня електроенергія?»).
Сайт захищений від програм, тому сторінку відкриваємо справжнім браузером (Playwright + Chromium) і робимо
той самий запит getHomeNum, що й сайт. Запускається окремим workflow кожні ~10 хв.

Змінні середовища (секрети GitHub): BOT_TOKEN, CHAT_ID, WIFE_ID, SYNC_URL, SYNC_KEY,
ADDR_STREET і ADDR_HOUSE — лише із секретів GitHub (адреса не зберігається в коді).
Стан — у файлі addr_state.json (його читає й основний бот).
"""
import json
import os
import re
import time as _time_
import sys
from datetime import datetime, timedelta
from pathlib import Path

import check  # спільні функції основного бота (надсилання, підписники тощо)
from check import TZ, CHAT_IDS, WIFE_ID, esc, send, err_text

ADDR_LOG: list = []                                   # 🧪 рядки логу цього запуску — для кнопки «Адреси: перевірка й логи» в боті
_print_ = print


def print(*a, **k):                                   # noqa: A001 — дублюємо лог у бота
    _print_(*a, **k)
    try:
        ADDR_LOG.append(" ".join(str(x) for x in a)[:400])
    except Exception:
        pass

STREET = (os.environ.get("ADDR_STREET") or "").strip()      # з секрету ADDR_STREET
HOUSE = (os.environ.get("ADDR_HOUSE") or "").strip()        # з секрету ADDR_HOUSE
STATE = Path("addr_state.json")
URL = "https://www.dtek-kem.com.ua/ua/shutdowns"
GETHOME_JS = """async (street) => {
                const token = document.querySelector('meta[name="csrf-token"]').content;
                const ajax = (document.querySelector('meta[name="ajaxUrl"]') || {}).content || '/ua/ajax';
                const fact = (window.DisconSchedule && window.DisconSchedule.fact && window.DisconSchedule.fact.update) || '';
                const body = new URLSearchParams();
                body.append('method', 'getHomeNum');
                body.append('data[0][name]', 'street');
                body.append('data[0][value]', street);
                body.append('data[1][name]', 'updateFact');
                body.append('data[1][value]', fact);
                const r = await fetch(ajax, { method: 'POST', body,
                    headers: { 'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest',
                               'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' } });
                return { status: r.status, text: await r.text() };
            }"""


def street_index(v) -> int:
    base = list(dict.fromkeys([STREET, STREET.replace("'", "’"), STREET.replace("'", "ʼ"), STREET.replace("’", "'"), STREET.replace("ʼ", "'")]))
    return base.index(v) if v in base else -1


def street_variants(s: str) -> list[str]:
    base = list(dict.fromkeys([s, s.replace("'", "’"), s.replace("'", "ʼ"), s.replace("’", "'"), s.replace("ʼ", "'")]))
    try:                                             # спершу — варіант, який спрацював минулого разу (у файлі лише його номер: репо публічне)
        i = int(json.loads(STATE.read_text("utf-8")).get("street_vi", -1))
    except Exception:
        i = -1
    return ([base[i]] if 0 <= i < len(base) else []) + [x for j, x in enumerate(base) if j != i]


def dtek_live_push(page, city: str = "") -> None:
    """⚡ Графіки всіх черг напряму зі сторінки ДТЕК (DisconSchedule.fact) → Worker (швидше за дзеркало). city="dn" — Дніпро."""
    if not check.WORKER_MODE:
        return
    try:
        fact = page.evaluate("() => (window.DisconSchedule && window.DisconSchedule.fact) || null")
    except Exception:
        fact = None
    if not fact or not isinstance(fact, dict) or not fact.get("data"):
        print("ДТЕК напряму: графіків на сторінці не знайдено"); return
    schedules, days = {}, {}
    for ts, groups in (fact.get("data") or {}).items():
        try:
            d0 = datetime.fromtimestamp(int(ts), TZ).date()
        except Exception:
            continue
        days[str(ts)] = {}
        for gk, hours in (groups or {}).items():
            g = re.sub(r"^GPV", "", str(gk))
            ivs = schedules.setdefault(g, {"intervals": []})["intervals"]
            for h in range(1, 25):
                v = str((hours or {}).get(str(h), "yes")).lower()
                s0 = (h - 1) * 60
                span = {"no": (0, 60), "first": (0, 30), "second": (30, 60), "maybe": (0, 60), "mfirst": (0, 30), "msecond": (30, 60)}.get(v)
                if not span:
                    continue
                a, b = s0 + span[0], s0 + span[1]
                iso = lambda m: (datetime.combine(d0, datetime.min.time(), TZ) + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:00")
                ivs.append({"start": iso(a), "end": iso(b), "origin": "fact", "kind": "off" if v in ("no", "first", "second") else "maybe"})
    upd = str(fact.get("update") or "")
    text = json.dumps({"schedules": schedules, "raw": {"fact": {"data": days, "update": upd}}}, ensure_ascii=False)
    try:
        check.http_json(f"{check.SYNC_URL}/dtekpush?key={check.urllib.parse.quote(check.SYNC_KEY)}" + (f"&city={city}" if city else ""), {"update": upd, "text": text})
        print(f"ДТЕК{' Дніпро' if city else ''} напряму: графіки {len(schedules)} черг, днів {len(days)}, оновлено ДТЕК: {upd or '?'}")
    except Exception as e:
        print(f"ДТЕК напряму → Worker: {err_text(e)[:60]}")


def launch_browser(pw):
    """Спершу системний Chrome сервера GitHub (без завантаження), інакше — Chromium Playwright."""
    try:
        return pw.chromium.launch(headless=True, channel="chrome")
    except Exception:
        return pw.chromium.launch(headless=True)


def fetch_address() -> dict | None:
    """Відкриває сторінку ДТЕК і повертає відповідь getHomeNum для нашої вулиці."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = launch_browser(p)
        page = browser.new_page(locale="uk-UA", user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"))
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_function("() => !!document.querySelector('meta[name=\"csrf-token\"]')", timeout=30000)
        except Exception:
            print("ДТЕК: сторінка не відкрилась повністю (можливо, захист від ботів)")
            print("Заголовок сторінки:", page.title()[:100])
            browser.close()
            return None
        city = page.evaluate("""() => {
            const t = (document.body && document.body.innerText) || '';
            const out = [];
            for (const line of t.split('\\n')) {
                const l = line.trim();
                if (l && /екстрен|аварійн|не діють|не застосов/i.test(l) && l.length < 400
                    && !/якщо|імовірно|просимо перевірити|оформіть заявку/i.test(l)) out.push(l);
            }
            return out.slice(0, 8);
        }""")
        print("ДТЕК, текст сторінки про екстрені:", city if city else "немає")
        try:
            dtek_live_push(page)                       # ⚡ графіки всіх черг напряму — першими
        except Exception as e:
            print(f"ДТЕК напряму: {err_text(e)[:80]}")
        try:
            lookup_requests(page)                      # черга за адресою для підписників — завжди, незалежно від нашої адреси
        except Exception as e:
            print(f"Адреси підписників: {err_text(e)}")
        try:
            subs_address_check(page)                   # 🏠 аварії за адресами підписників (до 8 за запуск)
        except Exception as e:
            print(f"Аварії за адресами підписників: {err_text(e)[:80]}")
        try:
            a2_run(browser, page)                      # 📍 другі адреси (Київ / Дніпро): пошук черги, аварії, зміна черги
        except Exception as e:
            print(f"📍 Другі адреси: {err_text(e)[:80]}")
        try:
            vp = browser.new_page()                    # 🏙 Вінниця: сайт ВОЕ за адресами підписників
            voe_requests(vp)
            vp.close()
        except Exception as e:
            print(f"ВОЕ: {err_text(e)[:80]}")
        if not STREET or not HOUSE:
            print("ДТЕК: секрети ADDR_STREET / ADDR_HOUSE не задано — власну адресу не перевіряю")
            browser.close()
            return None
        res = None
        for st in street_variants(STREET):
            res = page.evaluate(GETHOME_JS, st)
            print(f"ДТЕК getHomeNum (власна адреса, варіант): HTTP {res.get('status')}, {len(res.get('text') or '')} символів")
            try:
                data = json.loads(res.get("text") or "")
            except Exception:
                data = None
            if isinstance(data, dict) and (data.get("data") or {}):
                browser.close()
                data["_street"] = st
                data["_city"] = city
                extra = {k: v for k, v in data.items() if k not in ("data", "_street", "_city")}
                print("ДТЕК, загальні поля відповіді:", json.dumps(extra, ensure_ascii=False)[:600])
                return data
        if res:
            print("ДТЕК: відповідь без даних:", (res.get("text") or "")[:500])
        browser.close()
        return None


def house_info(data: dict) -> dict | None:
    """Дані саме нашого будинку з відповіді getHomeNum; None — якщо будинку у відповіді немає."""
    houses = data.get("data") or {}
    h = houses.get(HOUSE)
    if h is None:                                    # ключі з літерами/дробами: 42/Б = 42Б = 42 б
        h = next((v for k, v in houses.items() if hkey(k).replace("/", "") == hkey(HOUSE).replace("/", "")), None)
    if h is None:
        print(f"ДТЕК: власного будинку у відповіді немає (будинків на вулиці: {len(houses)})")
        return None
    print(f"ДТЕК: власний будинок знайдено: {json.dumps(h, ensure_ascii=False)[:300]}")
    h = h or {}
    return {"reason": (h.get("sub_type") or "").strip(), "start": (h.get("start_date") or "").strip(),
            "end": (h.get("end_date") or "").strip(), "type": str(h.get("type") or ""),
            "groups": h.get("sub_type_reason") or [], "updated": str(data.get("updateTimestamp") or "")}


def fam_overrides() -> None:
    """🏠 Адреса основних, змінена в боті (⚙️ → Адреса й черга), має пріоритет над секретами ADDR_STREET/ADDR_HOUSE."""
    global STREET, HOUSE, FAM_VVOD
    if not check.WORKER_MODE or not CHAT_IDS:
        return
    try:
        ex = check.http_json(f"{check.SYNC_URL}/export?key={check.urllib.parse.quote(check.SYNC_KEY)}") or {}
        FAM_VVOD = str(((ex.get("prof") or {}).get(str(CHAT_IDS[0])) or {}).get("dvvod") or "")
        da = ((ex.get("prof") or {}).get(str(CHAT_IDS[0])) or {}).get("daddr")
        if da and len(da) >= 2 and da[0] and da[1]:
            STREET, HOUSE = str(da[0]), str(da[1])
    except Exception as e:
        print(f"Адреса основних (бот): {err_text(e)[:60]}")


def main() -> None:
    now = datetime.now(TZ)
    fam_overrides()
    try:
        prev = json.loads(STATE.read_text("utf-8"))
    except Exception:
        prev = {}
    try:
        data = fetch_address()
    except Exception as e:
        print(f"ДТЕК: помилка браузера: {err_text(e)}")
        data = None
    if not data:
        sys.exit(0)                                  # нічого не змінюємо — спробуємо наступного разу
    info = house_info(data)
    if info is None:
        sys.exit(0)                                  # не знайшли будинок — стан не змінюємо
    active = bool(info["reason"] or info["start"])
    print(f"Власна адреса: {'НЕМАЄ світла' if active else 'ДТЕК не показує відключення'} · {info}")
    grps_ = sorted({str(g)[3:] for g in (info.get("groups") or []) if str(g).startswith("GPV")})
    try:
        yg_ = yasno_groups(STREET, HOUSE)             # 🟦 YASNO — головне джерело черги
        if yg_:
            grps_ = yg_
            if FAM_VVOD and YASNO_MAP.get(FAM_VVOD):   # обраний ввід — стежимо саме за його чергою
                grps_ = YASNO_MAP[FAM_VVOD][:1]
    except Exception as e:
        print(f"YASNO (власна адреса): {err_text(e)[:60]}")
    grp_ = grps_[0] if grps_ else None
    if grp_ and check.WORKER_MODE:                    # 🔄 черга за адресою на сайті ДТЕК — бот сам перемкне графік, якщо змінилась
        try:
            check.http_json(f"{check.SYNC_URL}/famgroup?key={check.urllib.parse.quote(check.SYNC_KEY)}", {"group": grp_, "groups": grps_, "addr": f"{STREET}, {HOUSE}" + (f" ({FAM_VVOD})" if FAM_VVOD else ""), "lines": dict(YASNO_MAP), "vvod": FAM_VVOD if FAM_VVOD and YASNO_MAP.get(FAM_VVOD) else ""})
        except Exception as e:
            print(f"Черга основних → бот: {err_text(e)[:60]}")

    banner = " ".join(data.get("_city") or [])
    extra_txt = json.dumps({k: v for k, v in data.items() if k not in ("data", "_street", "_city")}, ensure_ascii=False)
    explicit = re.compile(r"(застосову\w*|діють|запроваджен\w*|оголошен\w*)\s+(\w+\s+){0,2}екстрен|"
                          r"екстрен\w*\s+відключення\s+(застосову|діють|запроваджен)|"
                          r"графік\w*\s+(стабілізаційн\w*\s+)?(погодинних\s+)?відключень\s+не\s+діють", re.I)
    city_em = bool(explicit.search(banner) or explicit.search(extra_txt))   # лише явні оголошення, не загальні підказки
    print(f"Екстрені по місту (сторінка ДТЕК): {'ТАК' if city_em else 'ні'}")
    cur = {"active": active, **info, "emergency": bool(re.search(r"екстрен", info["reason"], re.I)),   # аварія на лінії ≠ екстрені
           "city_emergency": city_em, "city_text": banner[:300],
           "checked": now.isoformat(), "street_vi": street_index(data.get("_street"))}      # 🔒 без адреси: репо публічне
    msgs = []
    addr = f"🏠 {esc(STREET)}, {esc(HOUSE)}"
    planned = bool(re.search(r"стабілізаційн|планов", info["reason"], re.I))  # за графіком — про це вже є нагадування
    if active and (not prev.get("active") or prev.get("start") != info["start"]) and not planned:
        head = "🚨 <b>ЗА АДРЕСОЮ НЕМАЄ СВІТЛА</b> 🚨" if cur["emergency"] else "⚡ <b>ЗА АДРЕСОЮ НЕМАЄ СВІТЛА</b>"
        msgs.append(f"{head}\n{addr}\n<blockquote>Причина: <b>{esc(info['reason'])}</b>\n"
                    f"🕐 Початок: {esc(info['start'])}\n💡 Орієнтовне відновлення: <b>{esc(info['end'] or 'невідомо')}</b>"
                    f"</blockquote>\n" + ("⚠️ Графіки стабілізаційних відключень зараз не діють\n" if cur["emergency"] else "")
                    + f"<i>Дані ДТЕК, оновлено {esc(info['updated'])}</i>")
    elif active and prev.get("active") and prev.get("end") != info["end"] and info["end"] and not planned:
        msgs.append(f"🕐 <b>ОНОВЛЕНО ЧАС ВІДНОВЛЕННЯ</b>\n{addr}\n💡 Тепер орієнтовно: <b>{esc(info['end'])}</b>"
                    f" (було {esc(prev.get('end') or '—')})\n<i>Дані ДТЕК, оновлено {esc(info['updated'])}</i>")
    elif not active and prev.get("active") and not prev.get("planned"):
        # ДТЕК прибрав запис. Це не гарантує, що світло вже є: часто запис зникає, коли минув орієнтовний час
        msgs.append(f"ℹ️ <b>ДТЕК БІЛЬШЕ НЕ ПОКАЗУЄ ВІДКЛЮЧЕННЯ ЗА АДРЕСОЮ</b>\n{addr}\n"
                    f"Відключення було з {esc(prev.get('start') or '—')}, орієнтовно до {esc(prev.get('end') or '—')}.\n"
                    "Якщо світла досі немає — можлива нова аварія: ДТЕК радить перевірити ще раз через 15 хв "
                    "або оформити заявку на сайті.\n<i>Дані ДТЕК, оновлено " + esc(info["updated"]) + "</i>")
    cur["planned"] = planned
    STATE.write_text(json.dumps(cur, ensure_ascii=False, indent=1), "utf-8")

    if not msgs:
        return
    # кому: лише вам і дружині — це ВАША адреса (підписники мають свої адреси й черги, їм ці повідомлення не стосуються)
    to = list(dict.fromkeys(CHAT_IDS + ([WIFE_ID] if WIFE_ID else [])))
    for m in msgs:
        for cid in to:
            try:
                send(cid, m)
            except Exception as e:
                print(f"Не вдалося надіслати {cid}: {err_text(e)}")


STREETS_JS = """() => {                                       // список вулиць зі сторінки ДТЕК (для автопідказки)
  const seen = new Set(), out = [];
  const add = (s) => { if (typeof s === 'string' && s.length > 2 && !seen.has(s)) { seen.add(s); out.push(s); } };
  const scan = (o, depth) => { if (!o || depth > 4) return;
    for (const k of Object.keys(o)) { let v; try { v = o[k]; } catch (e) { continue; }
      if (Array.isArray(v) && v.length > 50) { for (const s of v) add(typeof s === 'string' ? s : (s && (s.name || s.street || s.title))); }
      else if (v && typeof v === 'object' && !Array.isArray(v)) { const ks = Object.keys(v);
        if (ks.length > 50 && ks.filter((x) => /вул|просп|бульв|пров|пл[.]|шосе|узвіз|набер/i.test(x)).length > 20) ks.forEach(add);   // вулиці як ключі обʼєкта
        else if (depth < 3) scan(v, depth + 1); } } };
  scan(window.DisconSchedule || {}, 0);
  document.querySelectorAll('datalist option, #street option, [name=street] option').forEach(o => { const s = o.value || o.textContent; if (s && !seen.has(s)) { seen.add(s); out.push(s); } });
  return out;
}"""
TYPE_WORDS = (r"(?<![а-яіїєґa-z])(вулиця|вул|улица|ул|проспект|просп|пр-т|пр|бульвар|бульв|б-р|провулок|пров|переулок|пер|площа|площадь|пл|"
              r"шосе|шоссе|набережна|набережная|наб|узвіз|спуск|тупик|алея|аллея|майдан|станція|ст)(?![а-яіїєґa-z])\.?")
CITY_WORDS = re.compile(r"(?<![а-яіїєґa-z])(в|у|м\.?|г\.?)?\s*(києві|київ|киеве|киев|kyiv|kiev|вінниці|вінниця|виннице|винница|дніпрі|дніпро|днепре|днепр|днипро|dnipro|dnepr)(?![а-яіїєґa-z])", re.I)


def skel(s: str) -> str:
    """Кістяк назви без голосних — однаковий для укр. і рос. написання («Героїв Дніпра» = «Героев Днепра» → «грв днпр»)."""
    s = norm_street(s).replace("ґ", "г").replace("щ", "шч").replace("'", "")
    return " ".join(re.sub(r"[аеєиіїйоуюяыэёьъ]", "", w) for w in s.split())


def hkey(h: str) -> str:
    """Номер будинку в одному форматі: 42б = 42 Б = 42-б = 42b; 3/1 = 3 / 1."""
    h = str(h).lower().replace(" ", "").replace("-", "")
    return h.translate(str.maketrans({"a": "а", "b": "б", "v": "в", "g": "г", "d": "д", "e": "е", "k": "к", "c": "с", "o": "о"}))


def norm_street(s: str) -> str:
    s = CITY_WORDS.sub(" ", s.lower())
    s = s.replace("’", "'").replace("ʼ", "'").replace("`", "'").replace("ё", "е")
    s = re.sub(TYPE_WORDS, " ", s)
    s = re.sub(r"[^a-zа-яіїєґ0-9' -]", " ", s)
    return " ".join(s.split())


def match_streets(user: str, streets: list[str]) -> list[str]:
    """Нечіткий пошук: частина назви, помилки, без «вул.», інший порядок слів."""
    import difflib
    q = norm_street(user)
    if not q:
        return []
    scored = []
    for st_ in streets:
        n = norm_street(st_)
        if not n:
            continue
        if q == n:
            score = 1.0
        elif skel(user) and skel(user) == skel(st_):
            score = 0.97                               # те саме, інше написання (рос./укр., помилка в голосних)
        elif all(any(w == x or (len(w) >= 4 and difflib.SequenceMatcher(None, w, x).ratio() >= 0.85) for x in n.split()) for w in q.split()):
            score = 0.98 - 0.001 * abs(len(n.split()) - len(q.split()))   # усі слова є (будь-який порядок: «Кульженків Сім'ї» = «Сім'ї Кульженків»)
        elif q in n:
            score = 0.9 - 0.001 * len(n)               # частина назви — коротші вище
        else:
            hit = sum(1 for w in q.split() if any(difflib.SequenceMatcher(None, w, x).ratio() >= 0.85 for x in n.split()))
            score = max(difflib.SequenceMatcher(None, q, n).ratio(),
                        (max((difflib.SequenceMatcher(None, w, x).ratio() for w in q.split() for x in n.split()), default=0) - 0.05) * (0.92 if 0 < hit < len(q.split()) else 1))   # частково збіглись слова — нижче за повний збіг
        if score >= 0.72:
            scored.append((score, st_))
    scored.sort(key=lambda x: -x[0])
    return [s_ for _, s_ in scored[:8]]


TYPES = [("проспект", "просп."), ("просп", "просп."), ("вулиця", "вул."), ("вул", "вул."), ("бульвар", "бульв."), ("бульв", "бульв."),
         ("провулок", "пров."), ("пров", "пров."), ("площа", "пл."), ("пл", "пл."), ("шосе", "шосе"), ("набережна", "наб."), ("узвіз", "узвіз")]


def addr_variants(street: str) -> list[str]:
    """«Оболонський проспект» / «просп Оболонський» / «Оболонський» → варіанти назви, як на сайті ДТЕК."""
    words = [w for w in re.split(r"[\s,]+", street.strip()) if w]
    kind, rest = None, []
    for w in words:
        k = next((full for t, full in TYPES if w.lower().rstrip(".") == t), None)
        if k and not kind:
            kind = k
        else:
            rest.append(w[:1].upper() + w[1:])
    name = " ".join(rest)
    kinds = [kind] if kind else ["вул.", "просп.", "бульв.", "пров.", "пл.", "шосе"]
    if 2 <= len(rest) <= 3:                           # інший порядок слів: на сайті ДТЕК буває «Кульженків Сімʼї» замість «Сімʼї Кульженків»
        import itertools
        names = [" ".join(p_) for p_ in itertools.permutations(rest)]
        out_ = [f"{k} {n}" for n in names for k in kinds[:2]]
        aps = ("'", "’", "ʼ", "`", "")
        first = list(dict.fromkeys(re.sub(r"['’ʼ`]", a_, x) for a_ in aps for x in out_))   # спершу всі порядки слів зі звичайним апострофом
    else:
        first = []
    full = {"вул.": "вулиця", "просп.": "проспект", "бульв.": "бульвар", "пров.": "провулок", "пл.": "площа"}
    out = [f"{k} {name}" for k in kinds] + [f"{full[k]} {name}" for k in kinds if k in full] + [name] + [f"{name} {k}" for k in kinds[:2]]
    aps = ("'", "’", "ʼ", "`", "")                    # усі варіанти апострофа (на сайті ДТЕК буває українське «ʼ») і без нього
    return list(dict.fromkeys(first + [re.sub(r"['’ʼ`]", a, x) for x in out for a in aps]))


# ---------- 🏙 Вінниця: новий сайт «Вінницяобленерго» disconnection.voe.com.ua — черга й погодинний графік за адресою ----------
VOE_URL = "https://disconnection.voe.com.ua/"
VOE_PARSE_JS = r"""() => {
  const leaf = (re) => [...document.querySelectorAll('body *')].filter(e => e.childElementCount === 0 && re.test((e.textContent || '').trim()));
  const bg = (el) => { const q = [el]; while (q.length) { const e = q.shift(); const c = getComputedStyle(e).backgroundColor;
      if (c && c !== 'rgba(0, 0, 0, 0)' && c !== 'transparent') return c; q.push(...e.children); } return ''; };
  const legend = {};
  for (const [k, lab] of [[0, 'Світло є'], [1, 'Заплановано'], [2, 'Застосовано'], [3, 'Завершено']]) {
    const el = leaf(new RegExp('^' + lab + '$'))[0]; if (!el) continue;
    let p = el.parentElement, c = '';
    for (let i = 0; i < 3 && p && !c; i++, p = p.parentElement) c = [...p.querySelectorAll('*')].filter(x => x !== el && !x.contains(el)).map(bg).find(Boolean) || '';
    legend[k] = c;
  }
  const rows = [];
  for (const lab of leaf(/^(Пн|Вт|Ср|Чт|Пт|Сб|Нд)\s+\d{2}\.\d{2}$/)) {
    let row = lab; while (row && row.children.length < 24) row = row.parentElement;
    if (!row) continue;
    const cells = [...row.children].filter(c => !c.contains(lab)).slice(-24);
    rows.push({ d: lab.textContent.trim(), c: cells.map(bg) });
  }
  const txt = document.body.innerText || '';
  const q = (txt.match(/Черга\s+(\d+(?:\.\d+)?)/) || [])[1] || '';
  const msg = ((txt.split(/Черга\s+\d+(?:\.\d+)?/)[1] || '').split(/Часові\s+проміжки/)[0] || '').replace(/\s+/g, ' ').trim().slice(0, 300);
  return { legend, rows, q, msg };
}"""


def _rgb(c: str) -> tuple:
    m = re.findall(r"[\d.]+", c or "")
    return tuple(float(x) for x in m[:3]) if len(m) >= 3 else (255.0, 255.0, 255.0)


def voe_classify(color: str, legend: dict) -> int:
    """0 — світло є, 1 — заплановано, 2 — застосовано, 3 — завершено: найближчий колір легенди сайту."""
    c = _rgb(color)
    if not color or min(c) >= 235:                    # прозоро/білий — світло є
        return 0
    best, bd = 0, 1e9
    for k, lc in (legend or {}).items():
        if not lc:
            continue
        d = sum((a - b) ** 2 for a, b in zip(c, _rgb(lc)))
        if d < bd:
            best, bd = int(k), d
    if bd == 1e9:                                     # легенди немає — за відтінком: світло-жовте — план, насичене — застосовано
        return 1 if c[1] > 150 else 2
    return best


def voe_text(res: dict) -> str:
    """Текст для бота: черга, повідомлення сайту і години без світла по днях."""
    names = {1: "заплановано", 2: "застосовано", 3: "завершено"}
    out = [f"🏙 Черга <b>{res.get('q') or '—'}</b> (Вінницяобленерго)"]
    if res.get("msg"):
        out.append(("🟢 " if re.search(r"не знайдено|відсутн\w* відключ", res["msg"], re.I) else "🔴 ") + esc(res["msg"][:200]))
    for r in res.get("rows") or []:
        st = [voe_classify(c, res.get("legend")) for c in r.get("c") or []]
        ivs, i = [], 0
        while i < len(st):
            if st[i]:
                j = i
                while j + 1 < len(st) and st[j + 1]:
                    j += 1
                kinds = {st[k] for k in range(i, j + 1)}
                ivs.append(f"{i:02d}–{j + 1:02d}" + ("" if kinds == {1} else " (" + ", ".join(names[k] for k in sorted(kinds)) + ")"))
                i = j + 1
            else:
                i += 1
        out.append(f"📅 {esc(r.get('d'))}: " + (", ".join(ivs) + " — без світла" if ivs else "без відключень"))
    return "\n".join(out)


def voe_lookup(page, street: str, house: str) -> dict | None:
    """Відкриваємо сайт ВОЕ, вводимо місто, вулицю й будинок (обираючи з підказок сайту) → черга й графік."""
    import difflib
    page.goto(VOE_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)
    inputs = [i for i in page.query_selector_all("input[type=text], input[type=search], input:not([type])") if i.is_visible()]
    print(f"ВОЕ: полів {len(inputs)} · «{page.title()[:50]}»")
    if len(inputs) < 3:
        print("ВОЕ: фрагмент сторінки: " + re.sub(r"\s+", " ", page.inner_text("body"))[:300])
        return None

    def pick(inp, typed: str, want: str, label: str) -> bool:
        inp.click(); inp.fill(""); inp.type(typed, delay=70)
        page.wait_for_timeout(1800)
        sug = [x for x in page.query_selector_all("[role=option], ul li, .autocomplete-suggestion, .suggestion, .dropdown-item, .option") if x.is_visible() and (x.inner_text() or "").strip()]
        if not sug:
            print(f"ВОЕ: немає підказок для «{label}»"); return False
        best = max(sug, key=lambda x: (1 if skel(x.inner_text()) == skel(want) else 0, difflib.SequenceMatcher(None, skel(want), skel(x.inner_text())).ratio()))
        print(f"ВОЕ: {label} → «{best.inner_text().strip()[:60]}»")
        best.click(); page.wait_for_timeout(1500)
        return True
    if not pick(inputs[0], "Вінниця", "м.Вінниця Вінницька Область", "місто"):
        return None
    w_ = max(re.findall(r"[а-яіїєґa-z']+", norm_street(street)) or [street], key=len)
    if not pick(inputs[1], w_[:5], street, "вулиця"):
        return None
    inputs = [i for i in page.query_selector_all("input[type=text], input[type=search], input:not([type])") if i.is_visible()]
    hin = inputs[2]
    hin.click(); hin.fill(""); hin.type(house, delay=70); page.wait_for_timeout(1800)
    hs = [x for x in page.query_selector_all("[role=option], ul li, .autocomplete-suggestion, .suggestion, .dropdown-item, .option") if x.is_visible() and (x.inner_text() or "").strip()]
    hb = [x for x in hs if hkey(x.inner_text().strip()) == hkey(house)] or hs[:1]
    if hb:
        hb[0].click(); page.wait_for_timeout(1200)
    for b in page.query_selector_all("button, input[type=submit]"):
        if b.is_visible() and re.search(r"перевір|показ|пошук|знайти", (b.inner_text() or b.get_attribute("value") or ""), re.I):
            b.click(); break
    try:
        page.wait_for_selector("text=/Черга\\s+\\d/", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    res = page.evaluate(VOE_PARSE_JS)
    print(f"ВОЕ: черга {res.get('q') or '—'} · рядків графіка {len(res.get('rows') or [])} · легенда {len([v for v in (res.get('legend') or {}).values() if v])}/4")
    if not res.get("q") and not res.get("rows"):
        print("ВОЕ: результат не знайдено · " + re.sub(r"\s+", " ", page.inner_text("body"))[:300])
        return None
    return res


def voe_requests(page) -> None:
    """Адреси підписників із Вінниці → черга й графік із сайту ВОЕ → бот (до 8 адрес за запуск, по колу)."""
    return                                            # ⛔ сайт ВОЕ блокує GitHub (403 Cloudflare) — вимкнено, щоб не витрачати хвилини

    try:
        ex = check.http_json(f"{check.SYNC_URL}/export?key={check.urllib.parse.quote(check.SYNC_KEY)}") or {}
    except Exception as e:
        print(f"ВОЕ: експорт — {err_text(e)[:60]}"); return
    addrs = list((ex.get("voe") or {}).items())
    if not addrs:
        return
    stp = Path("voe_state.json")
    try:
        vs = json.loads(stp.read_text("utf-8"))
    except Exception:
        vs = {}
    addrs.sort(key=lambda kv: vs.get(kv[0], 0))       # спершу ті, кого давно не перевіряли (нові — першими)
    for cid, a in addrs[:8]:
        try:
            res = voe_lookup(page, a.get("street", ""), a.get("house", ""))
        except Exception as e:
            print(f"ВОЕ ({a.get('street', '')}, ••): {err_text(e)[:80]}"); continue
        vs[cid] = int(_time_.time())
        if not res:
            continue
        try:
            check.http_json(f"{check.SYNC_URL}/voepush?key={check.urllib.parse.quote(check.SYNC_KEY)}",
                            {"cid": cid, "text": voe_text(res), "q": res.get("q") or ""})
        except Exception as e:
            print(f"ВОЕ → Worker: {err_text(e)[:60]}")
    stp.write_text(json.dumps(vs), "utf-8")


SUBS_STATE = Path("addr_subs.json")


def subs_address_check(page) -> None:
    """🏠 Аварії за адресами підписників: до 8 адрес за запуск (по колу), повідомлення лише власнику адреси."""
    if not check.WORKER_MODE:
        return
    try:
        ex = check.http_json(f"{check.SYNC_URL}/export?key={check.urllib.parse.quote(check.SYNC_KEY)}") or {}
    except Exception as e:
        print(f"Адреси підписників (аварії): {err_text(e)[:60]}")
        return
    fam = set(str(x) for x in CHAT_IDS + ([WIFE_ID] if WIFE_ID else []))
    subs, prof = ex.get("subs") or {}, ex.get("prof") or {}
    cands = sorted(c for c, p in prof.items() if str(c) not in fam and (p or {}).get("daddr") and not (p or {}).get("dtek_off")
                   and "svitlo" in (subs.get(c) or []) and (p or {}).get("city", "kyiv") == "kyiv")
    if not cands:
        return
    try:
        stt = json.loads(SUBS_STATE.read_text("utf-8"))
    except Exception:
        stt = {}
    i0 = int(stt.get("_i") or 0) % len(cands)
    batch = [cands[(i0 + k) % len(cands)] for k in range(min(8, len(cands)))]
    stt["_i"] = (i0 + len(batch)) % len(cands)
    for cid in batch:
        street, house = (prof[cid].get("daddr") or ["", ""])[:2]
        try:
            res = page.evaluate(GETHOME_JS, street)
            houses = (json.loads(res.get("text") or "{}").get("data") or {})
        except Exception as e:
            print(f"Адреса підписника {cid}: {err_text(e)[:50]}")
            continue
        h = houses.get(house) or next((v for k, v in houses.items() if hkey(k).replace("/", "") == hkey(house).replace("/", "")), None)
        if h is None:
            continue
        grps_ = sorted({str(g)[3:] for g in (h.get("sub_type_reason") or []) if str(g).startswith("GPV")})
        try:
            yg_ = yasno_groups(street, house)          # 🟦 YASNO — головне джерело черги
            if yg_:
                grps_ = yg_
                vv_ = str(prof[cid].get("dvvod") or "")
                if vv_ and YASNO_MAP.get(vv_):        # обраний ввід — стежимо саме за його чергою
                    grps_ = YASNO_MAP[vv_][:1]
        except Exception as e:
            print(f"YASNO (адреса підписника): {err_text(e)[:60]}")
        grp_ = grps_[0] if len(grps_) == 1 else None
        cur_ = str(prof[cid].get("group") or "")
        if len(grps_) > 1 and cur_ not in grps_ and set(grps_) != set(prof[cid].get("dgroups") or []):   # кілька ліній, вашої серед них немає — питаємо
            try:
                check.http_json(f"{check.SYNC_URL}/setgroup?key={check.urllib.parse.quote(check.SYNC_KEY)}", {"cid": cid, "street": street, "house": house, "groups": grps_, "auto": True, "lines": dict(YASNO_MAP)})
            except Exception as e:
                print(f"Черга підписника {cid}: {err_text(e)[:50]}")
        if grp_ and grp_ != cur_:                     # 🔄 черга підписника за адресою змінилась (одна лінія)
            try:
                check.http_json(f"{check.SYNC_URL}/setgroup?key={check.urllib.parse.quote(check.SYNC_KEY)}",
                                {"cid": cid, "group": grp_, "street": street, "house": house, "auto": True, "was": prof[cid].get("group") or ""})
            except Exception as e:
                print(f"Черга підписника {cid}: {err_text(e)[:50]}")
        reason, start, end = (h.get("sub_type") or "").strip(), (h.get("start_date") or "").strip(), (h.get("end_date") or "").strip()
        active, planned = bool(reason or start), bool(re.search(r"стабілізаційн|планов", reason, re.I))
        prev = stt.get(cid) or {}
        addr = f"🏠 {esc(street)}, {esc(house)}"
        msg = ""
        if active and not planned and (not prev.get("active") or prev.get("start") != start):
            em = bool(re.search(r"екстрен", reason, re.I))
            msg = (f"{'🚨' if em else '⚡'} <b>ЗА ВАШОЮ АДРЕСОЮ НЕМАЄ СВІТЛА</b>\n{addr}\n<blockquote>Причина: <b>{esc(reason)}</b>\n🕐 Початок: {esc(start)}\n"
                   f"💡 Орієнтовне відновлення: <b>{esc(end or 'невідомо')}</b></blockquote>\n<i>Дані ДТЕК</i>")
        elif active and not planned and prev.get("active") and end and prev.get("end") != end:
            msg = f"🕐 <b>ОНОВЛЕНО ЧАС ВІДНОВЛЕННЯ</b>\n{addr}\n💡 Тепер орієнтовно: <b>{esc(end)}</b> (було {esc(prev.get('end') or '—')})\n<i>Дані ДТЕК</i>"
        elif not active and prev.get("active") and not prev.get("planned"):
            msg = (f"ℹ️ <b>ДТЕК БІЛЬШЕ НЕ ПОКАЗУЄ ВІДКЛЮЧЕННЯ ЗА ВАШОЮ АДРЕСОЮ</b>\n{addr}\nЯкщо світла досі немає — можлива нова аварія: "
                   "перевірте ще раз через 15 хв або оформіть заявку на сайті ДТЕК.\n<i>Дані ДТЕК</i>")
        stt[cid] = {"active": active, "start": start, "end": end, "planned": planned}
        if msg:
            try:
                send(cid, msg)
            except Exception as e:
                print(f"Не вдалося надіслати {cid}: {err_text(e)}")
    SUBS_STATE.write_text(json.dumps(stt, ensure_ascii=False), "utf-8")
    print(f"Аварії за адресами підписників: перевірено {len(batch)} з {len(cands)}")


YASNO = "https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2"
YASNO_LAST: list = []                                 # «ввод → черга» з останнього пошуку (для 🧪 перевірки адреси)
YASNO_MAP: dict = {}                                  # ввод (як у YASNO) → черги — з останнього пошуку
FAM_VVOD = ""                                         # ввод основних, обраний у боті


def _yget(url: str):
    req = check.urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 svitlo-bot", "Accept": "application/json"})
    return json.loads(check.urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))


YASNO_IDS = {"kyiv": (25, 902), "dnipro": (3, 301)}
YASNO_CITY = {"dnipro": "Дніпро"}                          # у регіоні Дніпра YASNO шукає вулицю в межах міста (cityId) — без нього однойменні вулиці з усієї області
_YCITY: dict = {}       # regionId, dsoId: Київ — ДТЕК КЕМ, Дніпро — ДТЕК ДнЕМ (YASNO обслуговує обидва)


YASNO_REG = "https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2/regions"   # як у ha-svitlo-yeah
YASNO_DBG: list = []                                  # 🧪 лог YASNO останнього пошуку — показуємо в адмінській перевірці адреси


def ylog(msg: str) -> None:
    print(msg)
    YASNO_DBG.append(str(msg)[:300])


_YIDS: dict = {}


def yasno_ids(city: str) -> tuple:
    """regionId і dsoId YASNO для міста: з публічного списку регіонів (кеш на запуск); не вийшло — відомі значення."""
    if city in _YIDS:
        return _YIDS[city]
    ids = YASNO_IDS.get(city, YASNO_IDS["kyiv"])
    if city != "kyiv":
        try:
            js = _yget(YASNO_REG)
            regs = js if isinstance(js, list) else (js.get("data") or js.get("regions") or js.get("items") or [])
            for r in regs:
                rn = json.dumps(r, ensure_ascii=False)
                if re.search(r"дніпр|днепр|dnipro|dnepr", rn, re.I):
                    dsos = r.get("dsos") or r.get("dso") or []
                    d_ = next((d for d in dsos if re.search(r"дніпр|днепр|dnipro|dnem|днем", json.dumps(d, ensure_ascii=False), re.I)), dsos[0] if dsos else None)
                    if r.get("id") and d_ and d_.get("id"):
                        ids = (int(r["id"]), int(d_["id"])); break
            ylog(f"YASNO: регіони {len(regs)} · {city} → regionId={ids[0]}, dsoId={ids[1]}")
        except Exception as e:
            ylog(f"YASNO: список регіонів — {err_text(e)[:60]}; беру {ids}")
    _YIDS[city] = ids
    return ids


def yasno_city_id(city: str, rid: int, did: int):
    """cityId YASNO для міста (Дніпро — регіон з багатьма містами); Київ — без міста."""
    if city not in YASNO_CITY:
        return None
    if city in _YCITY:
        return _YCITY[city]
    cid_ = None
    try:
        js = _yget(f"{YASNO}/cities?regionId={rid}&dsoId={did}&query={check.urllib.parse.quote(YASNO_CITY[city])}")
        its = js if isinstance(js, list) else []
        want = YASNO_CITY[city].casefold()
        ex = [x for x in its if isinstance(x, dict) and re.sub(r"^(м\.|смт\.?|с\.)\s*", "", str(x.get("value") or ""), flags=re.I).strip().casefold() == want]
        cid_ = ex[0] if ex else (its[0] if len(its) == 1 else None)
        cid_ = cid_.get("id") if isinstance(cid_, dict) else None
        ylog(f"YASNO: місто «{YASNO_CITY[city]}» → {[(x.get('id'), x.get('value')) for x in its[:6] if isinstance(x, dict)]} · cityId={cid_}")
    except Exception as e:
        ylog(f"YASNO: пошук міста — {err_text(e)[:80]}")
    _YCITY[city] = cid_
    return cid_


def yasno_groups(street: str, house: str, city: str = "kyiv") -> list:
    """Черга(и) будинку за YASNO (як у «Київ Цифровий»): вулиця → будинок → черга. Нова нумерація Києва (1.1…60.1)."""
    def items(js):
        if isinstance(js, dict):
            for k in ("data", "items", "results", "streets", "houses"):
                if isinstance(js.get(k), list):
                    return js[k]
            return [js]
        return js if isinstance(js, list) else []
    def nm(x):
        return str(x.get("name") or x.get("value") or x.get("title") or x.get("street") or x.get("house") or "") if isinstance(x, dict) else str(x)
    tried = []
    YASNO_MAP.clear()
    YASNO_DBG.clear()
    rid, did = yasno_ids(city)
    cty = yasno_city_id(city, rid, did)
    cq_ = f"&cityId={cty}" if cty else ""
    ylog(f"YASNO: {city} → regionId={rid}, dsoId={did}{', cityId=' + str(cty) if cty else ''}")
    for q in dict.fromkeys([re.sub(r"^(вул\.?|вулиця|просп\.?|проспект|бульв\.?|пров\.?|пл\.?)\s+", "", street, flags=re.I)] + addr_variants(street)[:4]):
        try:
            sts = items(_yget(f"{YASNO}/streets?regionId={rid}&dsoId={did}{cq_}&query={check.urllib.parse.quote(q)}"))
        except Exception as e:
            tried.append(f"{q}: {err_text(e)[:30]}"); continue
        ylog(f"YASNO: вулиця «{q}» (regionId={rid}, dsoId={did}) → {len(sts)}: {[nm(x) for x in sts[:5]]}")
        best = match_streets(street, [nm(s) for s in sts]) if sts else []
        cand = [x for x in sts if best and nm(x) == best[0]] or ([sts[0]] if len(sts) == 1 else [])
        if not cand:
            tried.append(f"{q}: {len(sts)} вулиць"); continue
        if len(cand) > 1:                              # однакові назви — різні вулиці (райони, сусідні населені пункти): перебираємо всі
            ylog(f"YASNO: вулиць «{best[0]}» — {len(cand)}; приклад: {json.dumps(cand[0], ensure_ascii=False)[:160]}")
        base_ = lambda x: re.sub(r"[()\[\],;:/\s\-]", "", re.sub(r"(ввод|ввід|вв\.?|лінія|линия|лін\.?|л\.)\s*№?\s*\d+", "", hkey(x), flags=re.I))   # «42/Б ввод 1», «42Б (ввід 2)» → «42б»
        hk = base_(house)
        num_ = (re.match(r"\d+", house) or [""])[0]
        st_, sid, hh = None, None, []
        for c_ in cand[:8]:
            sid_ = c_.get("id") if isinstance(c_, dict) else None
            for hq in dict.fromkeys([num_, house]):   # YASNO шукає будинки за номером: «42» знайде «42/Б ввод 1», а «42б» — ні
                try:
                    hs = items(_yget(f"{YASNO}/houses?regionId={rid}&streetId={sid_}&dsoId={did}{cq_}&query={check.urllib.parse.quote(hq)}"))
                except Exception as e:
                    tried.append(f"будинки «{hq}»: {err_text(e)[:30]}"); continue
                ylog(f"YASNO: вулиця id={sid_}, будинки «{hq}» → {len(hs)}: {[nm(x) for x in hs[:6]]}")
                hh = [h for h in hs if base_(nm(h)) == hk]     # усі «вводи» будинку: «42/Б ввод 1», «42/Б ввод 2» — окремі записи в YASNO
                if hh:
                    break
            if hh:
                st_, sid = c_, sid_; break
        if not hh:
            tried.append(f"будинок {house}: не знайдено в {len(cand)} вулицях «{best[0] if best else q}»"); break
        grps, labels = [], []
        for h_ in hh[:6]:
            try:
                g = _yget(f"{YASNO}/group?regionId={rid}&streetId={sid}&houseId={h_.get('id')}&dsoId={did}{cq_}")
            except Exception as e:
                tried.append(f"черга {nm(h_)}: {err_text(e)[:30]}")
                ylog(f"YASNO: черга для «{nm(h_)}» (houseId={h_.get('id') if isinstance(h_, dict) else '?'}) — помилка {err_text(e)[:160]}"); continue
            raw = json.dumps(g, ensure_ascii=False)
            gg = sorted(set(re.findall(r"(?<![\d.])(\d{1,2}\.\d)(?![\d.])", raw)))
            if not gg:                                 # формат {"group": 45, "subgroup": 1}
                for x in (items(g) if not isinstance(g, dict) else [g]):
                    if isinstance(x, dict) and x.get("group") is not None:
                        gg.append(f"{x.get('group')}.{x.get('subgroup') or 1}")
            grps += gg; labels.append(f"{nm(h_)} → {gg or '?'}"); YASNO_LAST.append(f"{nm(st_)}, {nm(h_)} → черга {', '.join(gg) or '?'}")
            YASNO_MAP[nm(h_)] = gg
            ylog(f"YASNO: {nm(st_)}, {nm(h_)} → черга {gg or '?'} · відповідь {raw[:140]}")
        if len(labels) > 1:
            ylog(f"YASNO: у будинку кілька вводів — {labels}")
        if not grps:
            ylog(f"YASNO: будинок знайдено ({[nm(x) for x in hh[:6]]}), але черги не отримано · {tried[-3:]}")
        return sorted(set(grps))
    ylog(f"YASNO: не знайдено «{street}, {house}» · {tried[:4]}")
    return []


OSM_TYPES = [("вулиця", "вул."), ("проспект", "просп."), ("бульвар", "бульв."), ("провулок", "пров."), ("площа", "пл."), ("набережна", "наб."), ("шосе", "шосе"), ("узвіз", "узвіз"),
             ("тупик", "туп."), ("алея", "алея"), ("майдан", "майдан"), ("дорога", "дорога"), ("проїзд", "проїзд"), ("спуск", "спуск"), ("лінія", "лінія")]


def osm_streets(area: str = '["name"="Київ"]["admin_level"="4"]', old: dict | None = None) -> list:
    """Запасний список вулиць міста з OpenStreetMap (Overpass), у вигляді як на сайті ДТЕК: «вул. …», «просп. …».
    old — якщо передано словник, туди складаємо старі назви (old_name) → нова назва (Дніпро багато перейменовував)."""
    q = (f'[out:json][timeout:90];area{area}->.a;'
         'way(area.a)["highway"~"^(trunk|primary|secondary|tertiary|residential|unclassified|living_street|service|pedestrian)$"]["name"];out tags;')
    try:
        req = check.urllib.request.Request("https://overpass-api.de/api/interpreter", data=check.urllib.parse.urlencode({"data": q}).encode(), headers={"User-Agent": "svitlo-bot"})
        js = json.loads(check.urllib.request.urlopen(req, timeout=120).read().decode("utf-8"))
    except Exception as e:
        print(f"Вулиці OSM: {err_text(e)[:60]}"); return []
    out = set()
    for el in js.get("elements") or []:
        n = str((el.get("tags") or {}).get("name") or "").strip()
        if not n or re.search(r"[a-zA-Z]", n):
            continue
        low, typed = n.lower(), False
        for full, short in OSM_TYPES:
            if low.startswith(full + " "):
                n = f"{short} {n[len(full) + 1:]}"; typed = True; break
            if low.endswith(" " + full):
                n = f"{short} {n[: -len(full) - 1]}"; typed = True; break
        if typed and not re.search(r"[«»\"]", n):      # лише справжні вулиці (з типом), без назв обʼєктів у лапках
            out.add(n)
            if old is not None:
                for on_ in re.split(r"\s*;\s*", str((el.get("tags") or {}).get("old_name") or "")):
                    if on_ and not re.search(r"[a-zA-Z]", on_):
                        old[on_] = n
    return sorted(out)


def address_tests(page, streets: list) -> None:
    """🧪 Адмін: перевірка будь-якої адреси без збереження — черга (YASNO й ДТЕК), вводи, статус на сайті ДТЕК, графік YASNO."""
    try:
        tests = (check.http_json(f"{check.SYNC_URL}/export?key={check.urllib.parse.quote(check.SYNC_KEY)}") or {}).get("addr_test") or {}
    except Exception:
        return
    for cid, r in [x for x in tests.items() if (x[1] or {}).get("city") != "dnipro"][:3]:   # Дніпро — у a2_run (сторінка dtek-dnem)
        street, house = str(r.get("street") or ""), str(r.get("house") or "").lower().replace(" ", "")
        cands = match_streets(street, streets) if streets else []
        L, h, st_found = [f"🧪 <b>Перевірка адреси</b>: {esc(street)}, {esc(house)}"], None, None
        for st in list(dict.fromkeys(cands[:3] + addr_variants(street)))[:30]:
            try:
                data = json.loads((page.evaluate(GETHOME_JS, st) or {}).get("text") or "")
            except Exception:
                continue
            houses = data.get("data") or {}
            h = next((v for k, v in houses.items() if hkey(k).replace("/", "") == hkey(house).replace("/", "")), None)
            if h is not None:
                st_found = st; break
        if h is not None:
            dg = sorted({str(g)[3:] for g in (h.get("sub_type_reason") or []) if str(g).startswith("GPV")})
            L.append(f"\n🏢 <b>ДТЕК</b> ({esc(st_found)}): черга {', '.join(dg) or '—'}")
            if h.get("sub_type") or h.get("start_date"):
                L.append(f"⚡ Зараз: <b>{esc(h.get('sub_type') or 'відключення')}</b> · з {esc(h.get('start_date') or '?')} до {esc(h.get('end_date') or '?')}")
            else:
                L.append("💡 Зараз ДТЕК не показує відключення за адресою")
        else:
            L.append("\n🏢 ДТЕК: адресу не знайдено")
        YASNO_LAST.clear()
        try:
            yg = yasno_groups(st_found or (cands[0] if cands else street), house)
        except Exception as e:
            yg = []; L.append(f"🟦 YASNO: помилка {esc(err_text(e)[:60])}")
        if YASNO_LAST:
            L.append("🟦 <b>YASNO</b> (як «Київ Цифровий»): " + "; ".join(esc(x) for x in YASNO_LAST))
        elif not yg:
            L.append("🟦 YASNO: адресу не знайдено")
        try:                                           # графік YASNO на сьогодні й завтра для знайдених черг
            po = _yget("https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/25/dsos/902/planned-outages")
            for g in yg[:3]:
                gd = po.get(g) or {}
                fmt = lambda day: ", ".join(f"{int(s['start']) // 60:02d}:{int(s['start']) % 60:02d}–{int(s['end']) // 60:02d}:{int(s['end']) % 60:02d}" for s in (day or {}).get("slots") or [] if re.search("definite", str(s.get("type")), re.I)) or ("без відключень" if re.search("NoOutages|ScheduleApplies", str((day or {}).get("status"))) else "ще немає")
                L.append(f"📅 Черга {g}: сьогодні {fmt(gd.get('today'))} · завтра {fmt(gd.get('tomorrow'))}")
        except Exception as e:
            L.append(f"📅 Графік YASNO: {esc(err_text(e)[:50])}")
        L.append("\n<i>Нічого не збережено — ваші налаштування без змін.</i>")
        try:
            send(str(cid), "\n".join(L))
            check.http_json(f"{check.SYNC_URL}/atestdone?key={check.urllib.parse.quote(check.SYNC_KEY)}", {"cid": cid})
        except Exception as e:
            print(f"Перевірка адреси → {cid}: {err_text(e)[:60]}")
        print(f"🧪 Перевірка адреси: {street}, {house} → ДТЕК {'знайдено' if h is not None else 'ні'} · YASNO {yg}")


def lookup_requests(page) -> None:
    """Підписники ввели адресу — шукаємо їхню чергу на сайті ДТЕК і повідомляємо Worker."""
    if not check.WORKER_MODE:
        return
    try:
        reqs = (check.http_json(f"{check.SYNC_URL}/export?key={check.urllib.parse.quote(check.SYNC_KEY)}") or {}).get("addr_req") or {}
    except Exception as e:
        print(f"Адреси підписників: {err_text(e)}")
        return
    try:
        streets = page.evaluate(STREETS_JS) or []
    except Exception:
        streets = []
    print(f"Адреси: список вулиць ДТЕК — {len(streets)}")
    try:                                              # список вулиць — у Cloudflare заздалегідь (вибір вулиці за першою літерою); без розбору на боці бота
        if streets and check.WORKER_MODE:
            check.http_json(f"{check.SYNC_URL}/filepush?key={check.urllib.parse.quote(check.SYNC_KEY)}&name=streets_kyiv.json", sorted(set(streets)))
        elif not streets:                             # 🧪 що є на сторінці, якщо список не знайшовся
            keys_ = page.evaluate("() => { const o = window.DisconSchedule || {}; return Object.keys(o).map(k => k + ':' + (Array.isArray(o[k]) ? 'arr' + o[k].length : typeof o[k])).slice(0, 30); }")
            print(f"Адреси: список вулиць не знайдено на сторінці ДТЕК · DisconSchedule: {keys_}")
            have = check.http_json(f"{check.SYNC_URL}/fileget?key={check.urllib.parse.quote(check.SYNC_KEY)}&name=streets_kyiv.json") if check.WORKER_MODE else []
            junk_ = isinstance(have, list) and sum(1 for x in have[:300] if not re.match(r"(вул|просп|бульв|пров|пл|наб|шосе|узвіз|туп|алея|майдан|дорога|проїзд|спуск|лінія)\b", str(x))) > 60
            if not isinstance(have, list) or len(have) < 500 or junk_:   # немає списку або в ньому «не вулиці» — беремо з OpenStreetMap заново
                osm = osm_streets()
                if osm and check.WORKER_MODE:
                    check.http_json(f"{check.SYNC_URL}/filepush?key={check.urllib.parse.quote(check.SYNC_KEY)}&name=streets_kyiv.json", osm)
                print(f"Адреси: список вулиць з OpenStreetMap — {len(osm)}")
            if isinstance(have, list) and len(have) >= 500:
                streets = have                        # для зіставлення назв використовуємо вже наявний список
    except Exception as e:
        print(f"Список вулиць → Cloudflare: {err_text(e)[:60]}")
    try:
        address_tests(page, streets)                  # 🧪 адмін: перевірка будь-якої адреси без збереження
    except Exception as e:
        print(f"🧪 Перевірка адреси: {err_text(e)[:80]}")
    for cid, r in list(reqs.items())[:5]:
        street, house = str(r.get("street") or ""), str(r.get("house") or "").lower().replace(" ", "")
        found = None
        tried: list = []                                  # діагностика: які варіанти пробували й скільки будинків повернув ДТЕК
        exact = bool(r.get("exact"))                     # користувач уже обрав вулицю зі списку
        cands = [street] if exact else (match_streets(street, streets) if streets else [])
        if len(cands) > 1 and skel(cands[0]) == skel(street):
            cands = cands[:1]                         # точний збіг (інше написання) — не питаємо
        if not exact and len(cands) > 1 and norm_street(cands[0]) != norm_street(street):
            print(f"Адреса підписника: {street} → кілька варіантів {cands[:5]}")
            try:                                          # просимо уточнити вулицю кнопками
                check.http_json(f"{check.SYNC_URL}/setgroup?key={check.urllib.parse.quote(check.SYNC_KEY)}",
                                {"cid": cid, "choices": cands[:8], "house": house})
            except Exception as e:
                print(f"setgroup: {err_text(e)}")
            continue
        for st in list(dict.fromkeys((cands or []) + (addr_variants(street) if not cands or exact else [])))[:30]:   # вулиця зі списку (OSM) теж перевіряється варіантами написання
            res = page.evaluate(GETHOME_JS, st)
            try:
                data = json.loads(res.get("text") or "")
            except Exception:
                continue
            houses = data.get("data") or {}
            tried.append(f"{st}→{len(houses)}")
            h = next((v for k, v in houses.items() if hkey(k) == hkey(house) or hkey(k).replace("/", "") == hkey(house).replace("/", "")), None)
            if h is None and houses:
                num = re.match(r"\d+", hkey(house))
                same = [k for k in houses if num and re.match(r"\d+", hkey(k)) and re.match(r"\d+", hkey(k)).group(0) == num.group(0)]
                if len(same) == 1:                     # «42б» ↔ «42 корп. Б» тощо — єдиний будинок з цим номером
                    h = houses[same[0]]
            if h is None and houses and len(cands) == 1:   # вулицю знайдено, а такого будинку немає — запропонуємо список
                found = {"street": st, "houses": sorted(houses, key=lambda k: (re.sub(r"\D.*", "", str(k)).zfill(5), str(k)))[:60], "house": house}
                break
            if h is not None:
                grps = sorted({str(g)[3:] for g in (h.get("sub_type_reason") or []) if str(g).startswith("GPV")})
                try:
                    yg = yasno_groups(st, house)          # 🟦 YASNO (як «Київ Цифровий») — головне джерело черги
                    if yg:
                        if set(yg) != set(grps):
                            print(f"Черга: ДТЕК {grps} ≠ YASNO {yg} — беремо YASNO")
                        grps = yg
                except Exception as e:
                    print(f"YASNO (пошук черги): {err_text(e)[:60]}")
                found = {"street": st, "house": house, "group": grps[0] if len(grps) == 1 else None, "groups": grps, "lines": dict(YASNO_MAP)} if grps else {"street": st, "house": house, "group": None}
                if len(grps) > 1:
                    found.pop("group")                # кілька ліній (черг) у будинку — хай людина обере свою
                break
        print(f"Адреса підписника: {street}, {re.sub(r'\d', '•', house)} → {(found or {}).get('group') or ('список будинків' if (found or {}).get('houses') else 'не знайдено')}"
              f" · кандидати зі списку ДТЕК: {cands[:3]} · спроби: {tried[:8]}")
        try:
            check.http_json(f"{check.SYNC_URL}/setgroup?key={check.urllib.parse.quote(check.SYNC_KEY)}",
                            {"cid": cid, **(found or {"error": "not_found"})})
        except Exception as e:
            print(f"setgroup: {err_text(e)}")


# ---------- 📍 Друга адреса підписника (Київ / Дніпро): пошук черги, аварії за адресою, зміна черги ----------
DNEM_URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"            # ДТЕК Дніпровські електромережі — той самий рушій, що й dtek-kem
DNEM_OSM_AREA = '["name"="Дніпро"]["boundary"="administrative"]'
A2_CITY = {"kyiv": "Київ", "dnipro": "Дніпро"}
A2_SRC = {"kyiv": "Дані ДТЕК / YASNO", "dnipro": "Дані ДТЕК Дніпровські електромережі"}


def _sync(path: str, payload=None):
    return check.http_json(f"{check.SYNC_URL}/{path}{'&' if '?' in path else '?'}key={check.urllib.parse.quote(check.SYNC_KEY)}", payload)


def open_dtek_page(browser, url: str):
    """Ще одна сторінка ДТЕК у тому ж браузері (той самий підхід, що й для Києва). None — якщо сайт не відкрився (захист від ботів)."""
    pg = browser.new_page(locale="uk-UA", user_agent=(
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"))
    try:
        pg.goto(url, wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_function("() => !!document.querySelector('meta[name=\"csrf-token\"]')", timeout=30000)
        return pg
    except Exception as e:
        try:
            t_ = (pg.title() or "")[:80]
        except Exception:
            t_ = "?"
        print(f"📍 {url.split('/')[2]}: сторінка не відкрилась ({err_text(e)[:60]}) · заголовок: {t_}")
        try:
            pg.close()
        except Exception:
            pass
        return None


def a2_streets(city: str, page) -> tuple[list, dict]:
    """Список вулиць міста (сайт ДТЕК → кеш у Cloudflare → OpenStreetMap) і старі назви → нові (лише Дніпро)."""
    if city == "kyiv":
        try:
            have = _sync("fileget?name=streets_kyiv.json")
            return (have if isinstance(have, list) else []), {}
        except Exception:
            return [], {}
    site = list(DN_CTX.get("streets") or [])          # вулиці саме м. Дніпро з форми сайту
    if not site:
        try:
            site = page.evaluate(STREETS_JS) or []
        except Exception:
            site = []
    try:
        cache = _sync("fileget?name=streets_dnipro.json") or {}
    except Exception:
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    osm, old = cache.get("osm") or [], cache.get("old") or {}
    if (not osm or not old) and not cache.get("tried"):  # OpenStreetMap — раз (кеш у Cloudflare), щоб знати і старі назви вулиць
        old = {}
        osm = osm_streets(DNEM_OSM_AREA, old)
        print(f"📍 Дніпро: OSM — вулиць {len(osm)}, старих назв {len(old)}")
    streets = sorted(set(site) | set(osm)) if site else osm
    if streets and (site != cache.get("site") or not cache.get("tried")):
        try:
            _sync("filepush?name=streets_dnipro.json", {"site": site, "osm": osm, "old": old, "tried": 1 if osm else 0, "list": streets})
        except Exception as e:
            print(f"📍 Дніпро: список вулиць → Cloudflare: {err_text(e)[:60]}")
    print(f"📍 Дніпро: вулиць на сайті ДТЕК {len(site)}, разом {len(streets)}, старих назв {len(old)}")
    return streets, old


LAT2CYR = [("shch", "щ"), ("sch", "щ"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"), ("yu", "ю"), ("ya", "я"), ("yo", "йо"), ("ye", "є"), ("yi", "ї"),
           ("ia", "я"), ("iu", "ю"), ("a", "а"), ("b", "б"), ("v", "в"), ("g", "г"), ("h", "г"), ("d", "д"), ("e", "е"), ("z", "з"), ("i", "і"), ("y", "и"), ("j", "й"),
           ("k", "к"), ("l", "л"), ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"), ("s", "с"), ("t", "т"), ("u", "у"), ("f", "ф"), ("c", "к"), ("w", "в"), ("x", "кс"), ("q", "к")]


def lat2cyr(s: str) -> str:
    """Латиниця → кирилиця (javornytskoho → яворнитского): щоб знаходити вулицю, набрану англійською розкладкою/транслітом."""
    t = str(s or "").lower()
    for a_, b_ in LAT2CYR:
        t = t.replace(a_, b_)
    return t


def a2_cands(street: str, streets: list, old: dict) -> list:
    """Кандидати вулиці: нова назва, стара назва (→ нова), помилки, RU/UK/EN."""
    if re.search(r"[a-zA-Z]{3}", street or ""):
        street = lat2cyr(street)
    direct = match_streets(street, streets) if streets else []
    via = []
    if old:
        for o in match_streets(street, list(old)):
            if old.get(o) and old[o] not in via:
                via.append(old[o])
    if direct and norm_street(direct[0]) == norm_street(street):
        return direct
    if via and any(norm_street(o) == norm_street(street) for o in old if old[o] == via[0]):
        return list(dict.fromkeys(via + direct))
    return list(dict.fromkeys(direct + via))


def a2_find_house(houses: dict, house: str):
    h = next((v for k, v in houses.items() if hkey(k) == hkey(house) or hkey(k).replace("/", "") == hkey(house).replace("/", "")), None)
    if h is None and houses:
        num = re.match(r"\d+", hkey(house))
        same = [k for k in houses if num and re.match(r"\d+", hkey(k)) and re.match(r"\d+", hkey(k)).group(0) == num.group(0)]
        if len(same) == 1:                             # «42б» ↔ «42 корп. Б» — єдиний будинок з цим номером
            h = houses[same[0]]
    return h


DN_CTX: dict = {"city": "", "streets": [], "probe": 0}   # Дніпро: назва нас. пункту, як у формі ДТЕК, і вулиці цього міста
DN_META_JS = r"""() => {                              // форма dtek-dnem: поле «нас. пункт» + вулиці по населених пунктах
  const o = window.DisconSchedule || {}, keys = Object.keys(o);
  let cities = [], city = '', list = null;
  for (const k of keys) { const v = o[k];
    if (v && typeof v === 'object' && !Array.isArray(v)) { const ks = Object.keys(v);
      if (ks.length > 5 && ks.some((c) => /дніпро/i.test(c)) && ks.filter((c) => Array.isArray(v[c]) || (v[c] && typeof v[c] === 'object')).length > ks.length / 2) {
        cities = ks; city = ks.find((c) => /^(м\.?\s*)?дніпро$/i.test(c.trim())) || ks.find((c) => /(^|\s|\.)дніпро(\s|$)/i.test(c) && !/район|обл|дніпров/i.test(c)) || '';
        if (city) { const l = v[city]; list = Array.isArray(l) ? l : Object.keys(l || {}); } break; } } }
  const form = [...document.querySelectorAll('input, select')].map((e) => (e.name || e.id || '') + (e.placeholder ? '~' + e.placeholder : '')).filter(Boolean).slice(0, 15);
  return { keys, ncities: cities.length, cities: cities.slice(0, 6), city, streets: (list || []).map((x) => typeof x === 'string' ? x : (x && (x.name || x.street || x.title)) || '').filter(Boolean), form };
}"""
GETHOME2_JS = """async ([street, city]) => {                // getHomeNum з населеним пунктом (обласні сайти ДТЕК)
    const token = document.querySelector('meta[name="csrf-token"]').content;
    const ajax = (document.querySelector('meta[name="ajaxUrl"]') || {}).content || '/ua/ajax';
    const fact = (window.DisconSchedule && window.DisconSchedule.fact && window.DisconSchedule.fact.update) || '';
    const body = new URLSearchParams(); let i = 0;
    body.append('method', 'getHomeNum');
    if (city) { body.append(`data[${i}][name]`, 'city'); body.append(`data[${i}][value]`, city); i++; }
    body.append(`data[${i}][name]`, 'street'); body.append(`data[${i}][value]`, street); i++;
    body.append(`data[${i}][name]`, 'updateFact'); body.append(`data[${i}][value]`, fact);
    const r = await fetch(ajax, { method: 'POST', body, headers: { 'X-CSRF-Token': token, 'X-Requested-With': 'XMLHttpRequest',
        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8' } });
    return { status: r.status, text: await r.text() };
}"""


def dn_probe(page) -> dict:
    """🧪 Що є на сторінці dtek-dnem: ключі DisconSchedule, населені пункти, поля форми — і яке місто підставляти в запит."""
    try:
        m = page.evaluate(DN_META_JS) or {}
    except Exception as e:
        m = {"err": err_text(e)[:80]}
    DN_CTX["city"] = m.get("city") or ""
    DN_CTX["streets"] = m.get("streets") or []
    print(f"📍 dtek-dnem: DisconSchedule {m.get('keys')} · нас. пунктів {m.get('ncities')} (напр. {m.get('cities')}) · місто «{DN_CTX['city'] or '—'}» · вулиць {len(DN_CTX['streets'])} · поля форми {m.get('form')}{' · ' + m['err'] if m.get('err') else ''}")
    return m


def a2_gethome(page, street: str, city: str = "") -> dict:
    """getHomeNum: Київ — лише вулиця; Дніпро — з населеним пунктом (як у формі сайту), запасні варіанти назви міста."""
    tries = [None] if city != "dnipro" else ([DN_CTX["city"]] if DN_CTX.get("city") else ["м. Дніпро", "Дніпро", ""])
    for c in tries:
        try:
            res = page.evaluate(GETHOME_JS, street) if c is None else page.evaluate(GETHOME2_JS, [street, c])
            js = json.loads((res or {}).get("text") or "{}") or {}
        except Exception as e:
            js, res = {}, {"status": "err " + err_text(e)[:40]}
        data = js.get("data") or {} if isinstance(js, dict) else {}
        if city == "dnipro" and DN_CTX["probe"] < 3:   # 🧪 перші відповіді — у лог (видно, чого хоче сайт)
            DN_CTX["probe"] += 1
            print(f"📍 dtek-dnem getHomeNum «{street}» місто «{c}»: HTTP {(res or {}).get('status')} · будинків {len(data)} · {str((res or {}).get('text') or '')[:160]}")
        if data:
            if city == "dnipro" and c is not None and c != DN_CTX.get("city"):
                DN_CTX["city"] = c                     # запамʼятовуємо робочий варіант назви міста
            return data
    return {}


def a2_site_group(h: dict) -> str:
    """🌐 Яку чергу сайт ДТЕК показує для будинку зараз (перша в його списку sub_type_reason, без сортування)."""
    for g in (h.get("sub_type_reason") or []):
        if str(g).startswith("GPV"):
            return str(g)[3:]
    return ""


A2_VF: dict = {}                                     # 🔎 звірка черги з кількох джерел — з останнього a2_groups


def a2_groups(h: dict, city: str, street: str, house: str) -> list:
    """Черга(и) будинку: сайт ДТЕК (усі лінії + «Лінія 1») і YASNO (по вводах). Київ — YASNO головне; Дніпро — лінії ДТЕК, YASNO — для звірки."""
    dg = sorted({str(g)[3:] for g in (h.get("sub_type_reason") or []) if str(g).startswith("GPV")})
    yg, vv = [], {}
    try:
        yg = yasno_groups(street, house, city)
        vv = {k: v for k, v in YASNO_MAP.items()}
    except Exception as e:
        print(f"YASNO (друга адреса, {city}): {err_text(e)[:60]}")
    A2_VF.clear()
    A2_VF.update({"dtek": dg, "site": a2_site_group(h), "yasno": yg, "vvod": vv, "at": datetime.now(TZ).strftime("%d.%m %H:%M")})
    grps = yg if (city == "kyiv" and yg) else dg
    if city == "dnipro" and not dg and yg:
        grps = yg
    if yg and dg and not set(yg) & set(dg):
        print(f"📍 {city}: ДТЕК {dg} і YASNO {yg} не збігаються — «{street}, {house}»")
    return grps


def a2_resolve(page, city: str, street: str, house: str, exact: bool, streets: list, old: dict) -> dict:
    """Те саме, що пошук черги для основної адреси, але для будь-якого міста. Повертає payload для /setgroup."""
    house = house.lower().replace(" ", "")
    cands = [street] if exact else a2_cands(street, streets, old)
    if len(cands) > 1 and skel(cands[0]) == skel(street):
        cands = cands[:1]
    if not exact and len(cands) > 1 and norm_street(cands[0]) != norm_street(street):
        return {"choices": cands[:8], "house": house}
    tried = []
    for st in list(dict.fromkeys(cands + (addr_variants(street) if not cands or exact else [])))[:30]:
        houses = a2_gethome(page, st, city)
        tried.append(f"{st}→{len(houses)}")
        h = a2_find_house(houses, house)
        if h is None and houses and len(cands) == 1:
            return {"street": st, "houses": sorted(houses, key=lambda k: (re.sub(r"\D.*", "", str(k)).zfill(5), str(k)))[:60], "house": house}
        if h is not None:
            grps = a2_groups(h, city, st, house)
            print(f"📍 {A2_CITY[city]}: знайдено {st}, {re.sub(r'\d', '•', house)} → {grps}")
            vf = dict(A2_VF)
            if len(grps) > 1:
                site = a2_site_group(h)
                return {"street": st, "house": house, "groups": grps, "vf": vf, **({"site": site} if site in grps else {})}
            return {"street": st, "house": house, "group": grps[0] if grps else None, "vf": vf, **({} if grps else {"error": "no_group"})}
    print(f"📍 {A2_CITY[city]}: не знайдено {street} · кандидати {cands[:3]} · спроби {tried[:8]}")
    return {"error": "not_found"}


def a2_run(browser, kem_page) -> None:
    """📍 Другі адреси: запити на пошук черги, 🧪 перевірка адреси Дніпра (адмін), аварії й зміна черги (до 8 адрес за запуск)."""
    if not check.WORKER_MODE:
        return
    try:
        ex = _sync("export") or {}
    except Exception as e:
        print(f"📍 export: {err_text(e)[:60]}"); return
    reqs = ex.get("addr_req2") or {}
    tests = {c: r for c, r in (ex.get("addr_test") or {}).items() if (r or {}).get("city") == "dnipro"}
    a2s = {c: p["a2"] for c, p in (ex.get("prof") or {}).items()
           if isinstance(p, dict) and isinstance(p.get("a2"), dict) and p["a2"].get("street") and p["a2"].get("house")}
    if not (reqs or tests or a2s):
        return
    pages = {"kyiv": kem_page}
    if any((r or {}).get("city") == "dnipro" for r in reqs.values()) or tests or any(a.get("city") == "dnipro" for a in a2s.values()):
        dp = open_dtek_page(browser, DNEM_URL)
        if dp:
            pages["dnipro"] = dp
            dn_probe(dp)
            try:
                dtek_live_push(dp, "dn")               # ⚡ графіки Дніпра напряму зі сторінки — швидше за дзеркало
            except Exception as e:
                print(f"ДТЕК Дніпро напряму: {err_text(e)[:60]}")
    sts = {}
    for cid, r in list(reqs.items())[:5]:               # 🔎 пошук черги
        city = "dnipro" if (r or {}).get("city") == "dnipro" else "kyiv"
        pg = pages.get(city)
        if not pg:
            res = {"error": "site_down"}
        else:
            if city not in sts:
                sts[city] = a2_streets(city, pg)
            res = a2_resolve(pg, city, str(r.get("street") or ""), str(r.get("house") or ""), bool(r.get("exact")), *sts[city])
        try:
            _sync("setgroup", {"cid": cid, "slot": 2, "city": city, **res})
        except Exception as e:
            print(f"📍 setgroup: {err_text(e)[:60]}")
    for cid, r in list(tests.items())[:3]:              # 🧪 адмін: перевірка адреси Дніпра без збереження
        pg = pages.get("dnipro")
        street, house = str(r.get("street") or ""), str(r.get("house") or "").lower().replace(" ", "")
        L = [f"🧪 <b>Перевірка адреси · Дніпро</b>: {esc(street)}, {esc(house)}",
             f"🔧 Сайт: нас. пункт «{esc(DN_CTX.get('city') or '—')}», вулиць міста {len(DN_CTX.get('streets') or [])}"]
        if not pg:
            L.append("🏢 Сайт dtek-dnem.com.ua не відкрився (захист від ботів?) — див. лог запуску")
        else:
            if "dnipro" not in sts:
                sts["dnipro"] = a2_streets("dnipro", pg)
            cands = a2_cands(street, *sts["dnipro"])
            L.append(f"🔤 Кандидати вулиці: {esc(', '.join(cands[:4]) or '—')}")
            h, st_ = None, None
            for st in list(dict.fromkeys(cands[:3] + addr_variants(street)))[:30]:
                h = a2_find_house(a2_gethome(pg, st, "dnipro"), house)
                if h is not None:
                    st_ = st; break
            if h is None:
                L.append("🏢 ДТЕК: адресу не знайдено")
            else:
                dg = a2_groups(h, "dnipro", st_, house)
                vf_ = dict(A2_VF)
                sg_ = a2_site_group(h)
                L.append(f"🏢 <b>ДТЕК</b> ({esc(st_)}): черга {', '.join(vf_.get('dtek') or dg) or '—'}" + (f" · перша у списку — {esc(sg_)} <i>(порядок вкладок «Лінія» на сайті може бути інший)</i>" if len(vf_.get('dtek') or dg) > 1 and sg_ else ""))
                L.append(f"🟦 <b>YASNO</b>: " + ("; ".join(f"{esc(k)} → {', '.join(v) or '?'}" for k, v in (vf_.get('vvod') or {}).items()) or (", ".join(vf_.get('yasno') or []) or "не знайдено")))
                if YASNO_DBG:
                    L.append("🧾 <b>Лог YASNO</b>:\n<code>" + esc("\n".join(YASNO_DBG[-16:]))[:2600] + "</code>")
                L.append(f"⚡ Зараз: <b>{esc(h.get('sub_type') or 'відключення')}</b> · з {esc(h.get('start_date') or '?')} до {esc(h.get('end_date') or '?')}"
                         if (h.get("sub_type") or h.get("start_date")) else "💡 Зараз ДТЕК не показує відключення за адресою")
        L.append("\n<i>Нічого не збережено — ваші налаштування без змін.</i>")
        try:
            send(str(cid), "\n".join(L))
            _sync("atestdone", {"cid": cid})
        except Exception as e:
            print(f"🧪 Дніпро → {cid}: {err_text(e)[:60]}")
    # 🚨 аварії за другими адресами й зміна черги — по колу, до 8 за запуск
    try:
        stt = json.loads(SUBS_STATE.read_text("utf-8"))
    except Exception:
        stt = {}
    keys = sorted(a2s)
    if keys:
        i0 = int(stt.get("_a2i") or 0) % len(keys)
        batch = [keys[(i0 + k) % len(keys)] for k in range(min(8, len(keys)))]
        stt["_a2i"] = (i0 + len(batch)) % len(keys)
        for cid in batch:
            a = a2s[cid]
            city = "dnipro" if a.get("city") == "dnipro" else "kyiv"
            pg = pages.get(city)
            if not pg:
                continue
            street, house = str(a["street"]), str(a["house"])
            h = a2_find_house(a2_gethome(pg, street, city), house)
            if h is None:
                continue
            grps = a2_groups(h, city, street, house)
            cur_g = str(a.get("group") or "")
            vf = dict(A2_VF)
            sig = json.dumps({k: vf.get(k) for k in ("dtek", "site", "yasno", "vvod")}, ensure_ascii=False, sort_keys=True)
            if stt.get(f"a2v:{cid}") != sig or not a.get("vf"):                 # 🔎 звірка змінилась — оновити в боті
                try:
                    _sync("setgroup", {"cid": cid, "slot": 2, "city": city, "street": street, "house": house, "groups": grps,
                                       "site": vf.get("site") or "", "vf": vf, "siteinfo": True})
                    stt[f"a2v:{cid}"] = sig
                except Exception as e:
                    print(f"📍 звірка черги → бот: {err_text(e)[:50]}")
            if len(grps) == 1 and grps[0] != cur_g and not a.get("ok") and not (cur_g and cur_g in (a.get("groups") or []) and len(a.get("groups") or []) > 1):
                try:
                    _sync("setgroup", {"cid": cid, "slot": 2, "city": city, "street": street, "house": house, "group": grps[0], "auto": True})
                except Exception as e:
                    print(f"📍 черга → бот: {err_text(e)[:50]}")
            reason, start, end = (h.get("sub_type") or "").strip(), (h.get("start_date") or "").strip(), (h.get("end_date") or "").strip()
            active, planned = bool(reason or start), bool(re.search(r"стабілізаційн|планов|графік", reason, re.I))
            k_ = f"a2:{cid}"
            prev = stt.get(k_) or {}
            lab = f"📍 <b>{esc(a.get('nm') or 'Адреса 2')}</b> · {A2_CITY[city]}\n🏠 {esc(street)}, {esc(house)}"
            msg = ""
            if active and not planned and (not prev.get("active") or prev.get("start") != start):
                em = bool(re.search(r"екстрен", reason, re.I))
                msg = (f"{lab}\n{'🚨' if em else '⚡'} <b>ЗА АДРЕСОЮ НЕМАЄ СВІТЛА</b>\n<blockquote>Причина: <b>{esc(reason)}</b>\n🕐 Початок: {esc(start)}\n"
                       f"💡 Орієнтовне відновлення: <b>{esc(end or 'невідомо')}</b></blockquote>\n<i>{A2_SRC[city]}</i>")
            elif active and not planned and prev.get("active") and end and prev.get("end") != end:
                msg = f"{lab}\n🕐 <b>ОНОВЛЕНО ЧАС ВІДНОВЛЕННЯ</b>\n💡 Тепер орієнтовно: <b>{esc(end)}</b> (було {esc(prev.get('end') or '—')})\n<i>{A2_SRC[city]}</i>"
            elif not active and prev.get("active") and not prev.get("planned"):
                msg = (f"{lab}\nℹ️ <b>ДТЕК БІЛЬШЕ НЕ ПОКАЗУЄ ВІДКЛЮЧЕННЯ ЗА АДРЕСОЮ</b>\nЯкщо світла досі немає — можлива нова аварія: "
                       f"перевірте ще раз через 15 хв або оформіть заявку на сайті ДТЕК.\n<i>{A2_SRC[city]}</i>")
            now_ = {"active": active, "start": start, "end": end, "planned": planned}
            em_now, em_was = active and not planned, bool(prev.get("active") and not prev.get("planned"))
            if em_now != em_was or (em_now and (prev.get("end") != end or prev.get("start") != start)):
                try:                                        # статус — у бот (для екрана «📍 Друга адреса»)
                    _sync("setgroup", {"cid": cid, "slot": 2, "em": {"active": active and not planned, "reason": reason[:80], "start": start[:30], "end": end[:30]}})
                except Exception as e:
                    print(f"📍 статус → бот: {err_text(e)[:50]}")
            stt[k_] = now_
            if msg and a.get("on") is not False:
                try:
                    send(cid, msg)
                except Exception as e:
                    print(f"📍 не вдалося надіслати {cid}: {err_text(e)[:50]}")
        print(f"📍 Другі адреси: перевірено {len(batch)} з {len(keys)} ({', '.join(sorted(set(A2_CITY['dnipro' if a2s[c].get('city') == 'dnipro' else 'kyiv'] for c in batch)))})")
    SUBS_STATE.write_text(json.dumps(stt, ensure_ascii=False), "utf-8")
    if pages.get("dnipro"):
        try:
            pages["dnipro"].close()
        except Exception:
            pass


def voe_probe() -> None:
    """Раз на день: проба сайту «Вінницяобленерго» — які форми й запити є на сторінці адресного графіка (лише в лог)."""
    p = Path("voe_probe.json")
    today = datetime.now(TZ).date().isoformat()
    try:
        if json.loads(p.read_text("utf-8")).get("day") == today:
            return
    except Exception:
        pass
    from playwright.sync_api import sync_playwright
    found = {"day": today, "pages": []}
    with sync_playwright() as pw:
        browser = launch_browser(pw)
        page = browser.new_page(locale="uk-UA")
        xhr = []
        page.on("request", lambda r: xhr.append(f"{r.method} {r.url}") if r.resource_type in ("xhr", "fetch") else None)
        for url in ("https://www.voe.com.ua/disconnection/detailed", "https://www.voe.com.ua/hrafik-pohodynnykh-vidklyuchen"):
            try:
                page.goto(url, wait_until="networkidle", timeout=60000)
                info = page.evaluate("""() => ({ title: document.title,
                    forms: [...document.forms].map(f => ({ action: f.action, method: f.method,
                        fields: [...f.elements].map(e => e.name || e.id).filter(Boolean).slice(0, 30) })),
                    text: (document.body.innerText || '').slice(0, 600) })""")
                found["pages"].append({"url": url, **info, "xhr": xhr[-20:]})
                print(f"ВОЕ проба {url}: «{info['title'][:80]}» · форм {len(info['forms'])} · XHR {len(xhr)}")
                for f in info["forms"][:3]:
                    print(f"   форма {f['method']} {f['action'][:100]} · поля: {', '.join(f['fields'][:15])}")
                for x in xhr[-10:]:
                    print(f"   запит: {x[:140]}")
            except Exception as e:
                print(f"ВОЕ проба {url}: {err_text(e)[:120]}")
        browser.close()
    p.write_text(json.dumps(found, ensure_ascii=False, indent=1), "utf-8")


def push_log(t0: datetime) -> None:
    if not check.WORKER_MODE:
        return
    try:
        check.http_json(f"{check.SYNC_URL}/filepush?key={check.urllib.parse.quote(check.SYNC_KEY)}&name=addr_log.json",
                        {"at": t0.strftime("%d.%m %H:%M"), "dur": int((datetime.now(TZ) - t0).total_seconds()), "lines": ADDR_LOG[-40:]})
    except Exception as e:
        _print_(f"Лог адрес → бот: {err_text(e)[:60]}")


if __name__ == "__main__":
    t0_ = datetime.now(TZ)
    try:
        main()
    except Exception as e_:
        print(f"❌ Помилка запуску: {type(e_).__name__}: {err_text(e_)[:200]}")
        raise
    finally:
        push_log(t0_)                                            # проба «Вінницяобленерго» вимкнена: сайт закритий захистом Cloudflare
