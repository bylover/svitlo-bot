"""
Графік відключень світла (Київ, ДТЕК/YASNO) -> сповіщення в Telegram.
Запускається GitHub Actions кожні ~10 хвилин. Лише стандартна бібліотека Python.

Секрети (Settings -> Secrets and variables -> Actions):
    BOT_TOKEN   токен бота від @BotFather
    CHAT_ID     ваш chat id (від @userinfobot); кілька — через кому: 111,222
    GROUP       ваша черга/група, наприклад 3.1
    WIFE_ID     (необов'язково) chat id дружини — отримує все те саме + компліменти зранку
    WIFE_NAME   (необов'язково) як звертатися зранку

Підписка: будь-хто натискає /start у боті — і отримує сповіщення; /stop — відписатися;
Меню команд вимкнено; /start і /stop працюють для підписки (відповідь до ~10–20 хв).
Список підписників у state.json зашифровано ключем, похідним від BOT_TOKEN.
"""
import base64
import hashlib
import html
import http.client
import json
import math
import os
import random
import re
import signal
import sys
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# Джерело графіка: "dtek" — дані сайту ДТЕК Київські електромережі (dtek-kem.com.ua) через
# публічне JSON-дзеркало, що оновлюється кожні ~5 хв; "yasno" — API YASNO (старий варіант).
SOURCE = (os.environ.get("SOURCE") or "dtek").strip().lower()
# Cloudflare Worker: меню/кнопки відповідають миттєво, зміни графіка шле щохвилини він.
# Якщо задані SYNC_URL і SYNC_KEY — GitHub бере підписників з Worker і не обробляє команди сам.
SYNC_URL = (os.environ.get("SYNC_URL") or "").strip().rstrip("/")
SYNC_KEY = (os.environ.get("SYNC_KEY") or "").strip()

# 🧪 Логи для адміна в боті (👑 Адмін → 🧪 Логи): рядки print() по темах — після запуску надсилаються в бот
import builtins as _bi_
DIAG_RX = {"pl": re.compile(r"^\W*(Плейлист|Deezer)"), "yt": re.compile(r"^\W*(YouTube|YT_)"),
           "jobs": re.compile(r"^\W*(Вакансі|DOU|Djinni)"), "map": re.compile(r"^\W*(Мапа|Статистика світла)"), "ideas": re.compile(r"^\W*(Ідеї|Розміри)"), "p18": re.compile(r"^\W*(Поради 18\+|🩺|🛏|Галерея|Servier|OpenStax|Секс-освіта|badgirlsbible|bestsexpositions|SexInfo)"), "smm": re.compile(r"^\W*(SMM|Gemini|Запасний переклад)"), "gtr": re.compile(r"^\W*(Тренди Google|Threads|Радар)"), "err": re.compile(r"Traceback|Error|❌|Помилка")}
DIAG: dict = {}
ALL_LOG: list = []                                    # усі рядки цього запуску — для 📋 Журналу збірок
_diag_print_ = _bi_.print
def _diag_tee_(*a, **k):
    _diag_print_(*a, **k)
    try:
        s = " ".join(str(x) for x in a)[:400]
        ALL_LOG.append(s)
        for t_, rx_ in DIAG_RX.items():
            if rx_.search(s):
                DIAG.setdefault(t_, []).append(s)
    except Exception:
        pass
_bi_.print = _diag_tee_
def diag_push() -> None:
    """Надсилає в бот лише теми, що мали рядки в цьому запуску (решта лишаються з попереднього)."""
    if not (SYNC_URL and SYNC_KEY):
        return
    at_ = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m %H:%M")
    for t_, ls_ in DIAG.items():
        if not isinstance(ls_, list):                 # службові ключі (ok, hang, hang_stack…) — не теми логів
            continue
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=diag_{t_}.json", {"at": at_, "lines": ls_[-40:]})
        except Exception as e:
            _diag_print_(f"Логи → бот ({t_}): {str(e)[:60]}")
WORKER_MODE = bool(SYNC_URL and SYNC_KEY)
REQ_KINO = (os.environ.get("REQ_KINO") or "").strip()     # Worker просить зібрати кіно для цього чату
REQ_YT = (os.environ.get("REQ_YT") or "").strip()
# Екстрені відключення: на сайті ДТЕК їх немає в доступних даних, тому стежимо за публічним каналом
# будинку (пости зі словом «екстрен…»). Порожнє значення CHANNEL вимикає.
CHANNEL = (os.environ.get("CHANNEL") or "").strip().lstrip("@")   # канал ЖК для екстрених вимкнено (ненадійний)
EMERG_ACTIVE = False
WEEK: dict | None = None                  # тижневий прогноз ДТЕК для групи: {1..7: [[хв_від, хв_до], ...]}
DTEK_URL = "https://raw.githubusercontent.com/mrkaktuz/outages-data/data/dtek-kem.json"
API_URL = ("https://app.yasno.ua/api/blackout-service/public/shutdowns/"
           "regions/25/dsos/902/planned-outages")
TZ = ZoneInfo("Europe/Kyiv")

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_IDS = [x.strip() for x in os.environ["CHAT_ID"].split(",") if x.strip()]
WIFE_ID = (os.environ.get("WIFE_ID") or "").strip()
WIFE_NAME = (os.environ.get("WIFE_NAME") or "").strip() or "кохана"
GROUP = (os.environ.get("GROUP") or "1.1").strip()
REMIND_MIN = int(os.environ.get("REMIND_MIN") or 45)    # вікно нагадування (із запасом на затримки GitHub)
MORNING_HOUR = int(os.environ.get("MORNING_HOUR") or 10)  # ранкове повідомлення щодня
WEATHER_HOUR = int(os.environ.get("WEATHER_HOUR") or 20)  # прогноз погоди на завтра щодня
LAT = float(os.environ.get("LAT") or 50.4501)              # координати основних — із секретів LAT/LON (за замовчуванням центр Києва)
LON = float(os.environ.get("LON") or 30.5234)
PLACE = os.environ.get("PLACE") or "Київ"
# етап 2a: райони погоди для підписників (код → назва, широта, довгота) — як у Worker
DISTRICTS = {
    "kyiv": {"hol": ("Голосіївський", 50.39, 30.50), "dar": ("Дарницький", 50.41, 30.64), "des": ("Деснянський", 50.51, 30.60),
             "dni": ("Дніпровський", 50.46, 30.61), "obo": ("Оболонський", 50.50, 30.50), "pec": ("Печерський", 50.43, 30.54),
             "pod": ("Подільський", 50.47, 30.50), "svi": ("Святошинський", 50.46, 30.37), "sol": ("Солом'янський", 50.43, 30.45),
             "she": ("Шевченківський", 50.45, 30.49)},
    "vin": {"cen": ("Центр", 49.233, 28.468), "vys": ("Вишенька", 49.218, 28.414), "zam": ("Замостя", 49.238, 28.497),
            "sta": ("Старе місто", 49.232, 28.453), "tia": ("Тяжилів", 49.252, 28.468), "kor": ("Корея", 49.217, 28.470),
            "slo": ("Слов'янка", 49.215, 28.437), "pyr": ("Пирогово", 49.196, 28.538), "agr": ("Агрономічне", 49.195, 28.384),
            "pod": ("Поділля", 49.226, 28.505)}}
PROF: dict = {}
SILPO_OWN: set = set()                                      # підписники зі своїм магазином Сільпо                                               # профілі підписників (місто, черга, район) — з Worker
DTEK_DOC: dict = {}
TMDB_KEY = (os.environ.get("TMDB_KEY") or "").strip()
OMDB_KEY = (os.environ.get("OMDB_KEY") or "").strip()
YT_KEY = (os.environ.get("YT_KEY") or "").strip()
KINO_WEEKDAY, YT_WEEKDAY, DIGEST_HOUR = 4, 0, 8           # пт і пн: збираємо з 8:00, надсилаємо у свій час кожного (за замовч. 11:00)
GEMINI_KEY = (os.environ.get("GEMINI_KEY") or "").strip()  # безкоштовний ключ aistudio.google.com
APIFY_TOKEN = (os.environ.get("APIFY_TOKEN") or "").strip()     # 🧵 Threads (Apify, безкоштовні $5/міс): про що говорять в UA
GEMINI_KEY_BG = (os.environ.get("GEMINI_KEY_BG") or "").strip()   # окремий проєкт для фонових збірок (свій денний ліміт); спершу він, потім основний
GEMINI_MODELS = [m.strip() for m in (os.environ.get("GEMINI_MODEL") or "").split(",") if m.strip()] or \
    ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-flash-latest", "gemini-flash-lite-latest", "gemma-4-31b-it", "gemma-4-26b-a4b-it"]   # Gemma — запас: окремі денні ліміти на тому ж ключі (~1,5 тис./добу кожна)
GIPHY_KEY = (os.environ.get("GIPHY_KEY") or "").strip()    # безкоштовний ключ developers.giphy.com
SMM_WEEKDAY, SMM_HOUR = 0, 8                                # SMM і таргет: пн, збираємо з 8:00 (за замовч. надсилаємо о 13:00)
SMM_SUBS = ["FacebookAds", "PPC", "socialmedia", "TikTokAds", "InstagramMarketing"]   # «Фішки від практиків»
SILPO_WEEKDAY, SILPO_HOUR = 3, 8                            # Сільпо: чт — розсилка (з 8:00 збираємо, надсилаємо у свій час, за замовч. 13:00)
SILPO_SNAP_WEEKDAY, SILPO_SNAP_HOUR = 2, 20                 # знімок цін усіх товарів: ср після 20:00
SILPO_LAT, SILPO_LON = LAT, LON                             # типовий магазин — найближчий до координат основних
SILPO_STORE = (os.environ.get("SILPO_STORE") or "").strip()  # частина адреси типового магазину (секрет; інакше — обраний в ⚙️)
SILPO_BRANCH = (os.environ.get("SILPO_BRANCH") or "").strip()   # ручний вибір магазину (id), якщо знайдемо
SILPO_TOP = 5
SPLIT = "\n§§\n"                                            # роздільник повідомлень у довгих підбірках
REDDIT_ID = (os.environ.get("REDDIT_ID") or "").strip()     # Reddit script app (для «Обговорення тижня 18+»)
REDDIT_SECRET = (os.environ.get("REDDIT_SECRET") or "").strip()
REDDIT_USER = (os.environ.get("REDDIT_USER") or "").strip()
REDDIT_PASS = (os.environ.get("REDDIT_PASS") or "").strip()
REDDIT_SUBS = [x.strip() for x in (os.environ.get("REDDIT_SUBS") or "sex,sexover30").split(",") if x.strip()]
PARA_DAYS, PARA_HOUR = (2, 4), 18                          # «Для пари»: ср і пт о 18:00
COMMANDS = [("grafik", "💡 Графік світла"), ("pogoda", "🌤 Погода"), ("porady", "💞 Поради 18+"),
            ("kino", "🍿 Кіно: підбірка"), ("youtube", "▶️ YouTube: топ за тиждень"),
            ("smm", "📈 SMM і таргет за тиждень"), ("silpo", "🛒 Акції Сільпо"), ("quiz", "🎯 Вікторина"), ("tests", "🧠 Тести"),
            ("lendo", "🚀 Свій сайт за хвилину"), ("settings", "🔔 Сповіщення й налаштування"), ("vidguk", "💬 Відгук і побажання"), ("help", "📖 Як це працює"), ("menu", "🔘 Кнопки меню"),
            ("stop", "🔕 Відписатися")]
# теми сповіщень, які підписник може вмикати/вимикати
TOPICS = [("svitlo", f"💡 Світло · група {GROUP}"), ("pogoda", "🌤 Погода"),
          ("kino", "🍿 Кіно"), ("yt", "▶️ YouTube"), ("smm", "📈 SMM і таргет"), ("para", "💞 Поради 18+"),
          ("silpo", "🛒 Акції Сільпо")]
ALL_TOPICS = [t for t, _ in TOPICS]
DEFAULT_TOPICS = [t for t in ALL_TOPICS if t not in ("para", "smm", "silpo")]   # ці теми підписник вмикає сам
SETTINGS_TEXT = ("⚙️ <b>Налаштування сповіщень</b>\n"
                 "Натисніть, щоб увімкнути ✅ або вимкнути ⬜.\n"
                 f"💡 Світло — графік, зміни, нагадування, ранкове зведення (група {GROUP})\n"
                 "🌤 Погода — щодня о 20:00 · 🍿 Кіно — пт 11:00 · ▶️ YouTube — пн 11:00\n"
                 "📈 SMM і таргет — дайджест тижня, пн о 13:00 · 💞 Поради 18+ — ср і пт о 18:00\n"
                 "🛒 Акції Сільпо — топ тижня, чт о 13:00\n"
                 "<i>(📈, 💞 і 🛒 за замовчуванням вимкнено)</i>\n"
                 "<i>Бот відповідає із затримкою до 5–20 хв.</i>")
HELP_TEXT = ("ℹ️ <b>ЯК КОРИСТУВАТИСЯ БОТОМ</b>\n\n"
             "<b>Що вміє бот</b>\n<blockquote>"
             f"💡 <b>Світло</b> (група {GROUP}) — графік ДТЕК на сьогодні й завтра; сповіщення про "
             "новий, змінений чи відкликаний графік, прогноз на тиждень, екстрені відключення; нагадування за "
             "~30 хв; стан за вашою адресою (причина й орієнтовний час відновлення); ранкове зведення о 10:00\n"
             "🌤 <b>Погода</b> — прогноз на завтра щодня о 20:00\n"
             "🍿 <b>Кіно</b> — 7 фільмів і 3 серіали на вихідні, щоп'ятниці об 11:00\n"
             "▶️ <b>YouTube</b> — топ-10 українського YouTube за тиждень, щопонеділка об 11:00\n"
             "📈 <b>SMM і таргет</b> — дайджест новинок і фішок за тиждень, щопонеділка о 13:00 (вмикається в /settings)\n"
             "🛒 <b>Акції Сільпо</b> — топ-5 у кожній категорії з реальною вигодою, щочетверга о 13:00 (вмикається в /settings)\n"
             "💞 <b>Поради 18+</b> — по одному: порада, стаття, техніка, огляд іграшок або досвід; ср і пт о 18:00 і за запитом з меню "
             "(вмикається в /settings)</blockquote>\n"
             "<b>Меню</b> (кнопка зліва від поля вводу)\n<blockquote>"
             "/grafik — графік світла зараз\n/pogoda — прогноз погоди\n/porady — нова порада, стаття, огляд або досвід 18+\n/kino — підбірка кіно (мікс, жанри, українське, у кінотеатрах)\n"
             "/youtube — топ YouTube за тиждень\n/smm — SMM і таргет за тиждень\n/silpo — акції Сільпо\n/quiz — вікторина\n/tests — психологічні тести\n/settings — увімкнути або вимкнути сповіщення\n/vidguk — відгук і побажання\n"
             "/help — ця інструкція і звідки дані\n/stop — відписатися від усього</blockquote>\n"
             "<b>Як почати і як оцінювати</b>\n<blockquote>"
             "• /start → кнопками оберіть місто (Київ / Вінниця) → чергу відключень → район для погоди → свій магазин Сільпо (літера вулиці → вулиця → магазин)\n"
             "• Не знаєте черги (Київ) — «🏠 Знайти чергу за адресою»: напишіть вулицю й будинок, бот знайде чергу на сайті ДТЕК за 1–3 хв\n"
             "• 📍 Швидше: на першому кроці натисніть «📍 Надіслати геолокацію» — бот сам визначить місто, район і найближчий Сільпо (чергу оберіть кнопкою)\n"
             "• 📌 Панель стану — закріплене зверху чату повідомлення: чи є світло зараз, наступне відключення, графік на сьогодні, погода; оновлюється кожні 10 хв (вимкнути — ⚙️)\n"
             "• 🎯 Вікторина — оберіть тему (кіно, музика, спорт, історія, географія, наука, ерудиція, Україна, секс 18+, мікс): "
             "15 питань-опитувань, одразу видно правильну відповідь; у кінці — «📋 Розбір відповідей» і «🏆 Рейтинг»; тема з ⏳ ще готується\n"
             "• 🧠 Тести — «Велика п'ятірка» (характер, 60 питань): відповідайте кнопками, результат з поясненнями бачите лише ви\n"
             "• 👍/👎 під кіно, YouTube, SMM і матеріалами 18+ — ваша оцінка: у кіно вона впливає на підбірки (у основних отримувачів), решту бачить лише адміністратор у статистиці\n"
             "• Змінити — 🔔 Сповіщення й налаштування → «🏙 Змінити місто, чергу чи район»\n"
             "• Пункти меню з позначкою «тест» — нові: графік вашої черги, погода вашого району й акції вашого Сільпо\n"
             "• Вінниця: розділу «💡 Світло» немає (графіки — лише по Києву)\n"
             "<b>Важливо</b>\n<blockquote>"
             "• Графік — за даними сайту ДТЕК. «За графіком» не означає, що світло фактично є чи немає\n"
             f"• Сповіщення про світло — лише для групи {GROUP}. Якщо у вас інша група, вимкніть «💡 Світло» в /settings\n"
             "• Свою групу можна перевірити на dtek-kem.com.ua → «Відсутня електроенергія?»\n"
             "• Бот відповідає на команди із затримкою до 5–20 хв</blockquote>")
SOURCES_TEXT = (
    "ℹ️ <b>ЗВІДКИ ДАНІ І ЯК ФОРМУЄТЬСЯ</b>\n"
    "\n"
    "💡 <b>Світло</b>\n"
    "<blockquote>• Графік вашої черги (основним — ваша група, підписникам — обрана) — із сайту ДТЕК (dtek-kem.com.ua) через відкрите дзеркало даних, яке оновлюється кожні ~5 хв; бот перевіряє зміни кожні 2 хв\n"
    "• Прогноз на тиждень — з того ж сайту ДТЕК (орієнтовний)\n"
    "• Ваша адреса — перевірка на сайті ДТЕК, як у формі «Відсутня електроенергія?», кожні ~10 хв: чи є зараз відключення, причина, початок і орієнтовне відновлення\n"
    "• Екстрені відключення — за оголошенням на сторінці ДТЕК, перевіркою адреси, статусом YASNO та каналом будинку; YASNO і канал перевіряються кожні 2 хв, сайт ДТЕК — кожні ~10 хв; враховуються тільки явні оголошення й скасування, оголошення з каналу діє до 12 год; загальне «🚨 / ✅» — коли перше джерело оголосило або всі скасували, а про зміну статусу кожного окремого джерела бот повідомляє основним отримувачам (📡)\n"
    "• Фактично є/немає світла (для основних отримувачів) — СвітлоБот будинку (перевірка кожні 2 хв): повідомлення при кожній зміні та стрічка за добу (також у «💡 Графік світла»); якщо світла немає, а жодне джерело не повідомляє ні про екстрені, ні про планові відключення — бот так і пише\n"
    "• 📌 Панель стану — графік вашої черги, екстрені, погода (Open-Meteo), основним — ще й факт світла; оновлення кожні 10 хв\n"
    "• Нагадування — за ~30 хв до відключення й до увімкнення за графіком (під час екстрених не надсилаються), саме видаляється після події\n"
    "• Черга за адресою (підписники, Київ) — пошук на сайті ДТЕК тим самим браузером\n"
    "• Вінниця — розділу «Світло» немає (графіки лише по Києву)\n"
    "• «За графіком» — це план ДТЕК, а не факт наявності світла\n"
    "• Масові сповіщення (екстрені, нагадування, зміни графіка) основним надходять одразу, підписникам — чергою по ~25 на хвилину (при 100–150 користувачах — до 5 хв)</blockquote>\n"
    "🌤 <b>Погода</b>\n"
    "<blockquote>• Open-Meteo — поєднує кілька метеомоделей; прогноз для координат обраного району \n"
    "• Ніч / ранок / день / вечір + поради: парасолька, мороз, вітер, різка зміна температури</blockquote>\n"
    "§§\n"
    "🍿 <b>Кіно</b>\n"
    "<blockquote>• Каталог і описи українською — TMDB; рейтинги — IMDb (глядачі), Rotten Tomatoes і Metacritic (критики, через OMDb)\n"
    "• Високі оцінки глядачів і критиків, але не надто «заїжджені»; завжди 10 позицій — якщо підходящих мало, бот поступово м'якшає пороги й розширює роки (з 2000-го, за потреби з 1990-го); без повторів, з урахуванням 👀 «бачили»\n"
    "• 🏆 1–2 фестивальні фільми — переможці й номінанти Канн, Венеції, Берлінале, Санденсу (Wikidata); 💎 прихована перлина — зі списків «Hidden Gems» Trakt\n"
    "• 📺 Де дивитися в Україні — дані JustWatch (через TMDB), лише Netflix, MEGOGO, Sweet.tv і Kyivstar TV (з позначкою: підписка, безкоштовно, оренда чи купівля); у вікні фільму — посилання на пошук у сервісі та всі варіанти перегляду\n"
    "• 💬 Що кажуть глядачі — ШІ коротко підсумовує відгуки TMDB: що хвалять і що критикують\n"
    "• 80% підбірки — фільми й серіали за останні 10 років; натисніть на назву — відкриється вікно з постером, кадрами, акторами й описом\n"
    "• 🔞 відвертість: помірна — є оголення або постільні сцени; 🔞🔞 висока — відверті сексуальні сцени, еротика або рейтинг NC-17 (орієнтовно за тегами TMDB і віковим рейтингом США); значок — лише якщо TMDB має такі теги, тож його відсутність не гарантує, що сцен немає\n"
    "• У вікні фільму: віковий рейтинг, посилання «Що саме є у фільмі» (IMDb Parents Guide), актори — посилання на їхню фільмографію\n"
    "• У меню — вибір: 🎲 мікс (миттєво), жанри, 📺 серіали, 🇺🇦 українське кіно (з 2010 р., м'якші пороги оцінок), 🎬 зараз у кінотеатрах\n"
    "• 👍/👎 під підбіркою — бот запам'ятовує улюблені й небажані жанри: у міксі з'являються «❤️ за вашим смаком», а небажані жанри — рідше</blockquote>\n"
    "▶️ <b>YouTube</b>\n"
    "<blockquote>• «В тренді» YouTube в Україні та пошук українською за останні 7 днів; лише україномовні відео (без російських та іноземних), без новин, дитячого контенту й Shorts\n"
    "• Порядок — перегляди + коментарі (1 коментар ≈ 100 переглядів), не більше 2 відео з каналу</blockquote>\n"
    "📈 <b>SMM і таргет</b>\n"
    "<blockquote>• Новини — Meta Newsroom, The Keyword (блог Google), Social Media Today, Marketing Dive і Google News — лише за останні 7 днів\n"
    "• Перегляди статей ці сайти не публікують, тож важливість визначаємо так: тема, про яку пишуть кілька джерел, — головна новина тижня; далі офіційні анонси Meta і Google та свіжість\n"
    "• Фішки практиків — блоги Jon Loomer, Social Media Examiner, AdEspresso, Hootsuite, Buffer і Medium (теги про рекламу)\n"
    "• Відбір 8–10 найважливіших, переклад і переказ — ШІ Gemini; у кожному пункті — посилання на джерело</blockquote>\n"
    "§§\n"
    "💞 <b>Поради 18+</b>\n"
    "<blockquote>• Джерела: журнали Cosmopolitan, Men's Health, Women's Health, Glamour, Self, Refinery29; блоги Gottman Institute, Sex With Emily, Kinkly, Autostraddle, Girl on the Net; огляди — Lovehoney, LELO, Good Vibrations, Dame, We-Vibe, Lovense, Smile Makers, Unbound, WhatToy, Dildo or Dildon't, Hey Epiphora, Bedbible, Mashable; також GQ, Allure, Healthline; Medium; подкасти (зокрема Sex Unwrapped)\n"
    "• Щоразу — один свіжий матеріал (стаття, огляд чи досвід), обраний випадково серед свіжих; частіше — новіші й ті, що мають більше коментарів; без повторів і дублікатів; приблизно кожен шостий — порада від ШІ (Gemini); найчастіше — техніка сексу, пози, вибір і огляди іграшок\n"
    "• Іноземні матеріали ШІ перекладає й коротко переказує українською; зверху — обкладинка, внизу — посилання на оригінал</blockquote>\n"
    "🛒 <b>Акції Сільпо</b>\n"
    "<blockquote>• 📍 За геолокацією бот обирає найближчий магазин (до 5 км) за координатами з сайту Сільпо\n"
    "• Дані — із сайту Сільпо для вашого магазину (обраний у ⚙️ «🛒 Магазин для цін Сільпо»); у кожній категорії кнопка «➕ ще 5»\n"
    "• Для магазинів підписників реальна вигода — орієнтовно, за історією цін мережі\n"
    "• Беремо всі загальні акції з прямим зниженням ціни, зокрема «Ціну тижня» 🔥; без «2+1», «другий за…» і персональних\n"
    "• Щосереди ввечері бот запам'ятовує ціни всіх товарів магазину. <b>Заявлена знижка</b> — від «старої» ціни на ціннику; <b>реальна вигода</b> — від найнижчої ціни товару за останні 1–3 тижні\n"
    "• Реальна вигода менше 3% — у топ не потрапляє. Місце в топі: реальна вигода % + бонус за рейтинг ⭐ (+5 за кожен бал понад 4) + до +5 за популярність\n"
    "• Топ-5 у кожній категорії, новий список щочетверга о 13:00</blockquote>\n"
    "<i>Переклад і переказ від ШІ можуть бути неточними — завжди є посилання на першоджерело.</i>\n"
    "§§\n"
    "🎯 <b>Вікторини</b>\n"
    "<blockquote>• Кіно, музика, спорт, історія, географія, наука, ерудиція — перевірені питання відкритої бази Open Trivia Database, переклад і пояснення — ШІ (Gemini); банк оновлюється щотижня\n"
    "• «Україна» і «Секс 18+» — питання складає ШІ (позначено в грі; можливі неточності)\n"
    "• 15 випадкових питань; рейтинг — найкращий результат кожного гравця в темі</blockquote>\n"
    "🧠 <b>Тести</b>\n"
    "<blockquote>• «Велика п'ятірка» — науковий опитувальник IPIP-NEO (J. A. Johnson), український переклад з відкритого пакета b5 (ліцензія MIT); 60 питань — по 2 на кожну з 30 граней характеру\n"
    "• Результат — самоопис, а не діагноз; середнє по боту — для порівняння</blockquote>"
)
WELCOME = "😏 <b>Я знаю, коли вимкнуть світло, що подивитися ввечері і як зробити цей вечір незабутнім.</b>\n💡 ДТЕК · 🌤 погода · 🍿 кіно · 🎵 музика · 🛒 Сільпо · 🛍 знижки · ❤️ тренування · 🎯 вікторини\n🔞 А для дорослих — секс по науці.\n\n👇 Почнемо?"
KINO_HINT = "<i>👍/👎 — подобається чи ні (бот запам'ятає ваш смак), 👀 — вже бачили, більше не запропоную</i>\n"
SEND_NOW = os.environ.get("SEND_NOW") == "1"             # ручний запуск — надіслати графік одразу
OFF_TYPES = {"Definite"} | ({"Possible"} if os.environ.get("INCLUDE_POSSIBLE") == "1" else set())
POSSIBLE_TYPES = {"Possible"} - OFF_TYPES                 # показуються окремо, нагадувань не дають
STATE_FILE = Path("state.json")


WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя"]
STATUS_TEXT = {
    "ScheduleApplies": "графік діє",
    "PlannedShutdowns": "планові відключення",
    "EmergencyShutdowns": "⚠️ екстрені відключення — графік може не діяти",
    "WaitingForSchedule": "очікується графік",
    "NoShutdowns": "відключень немає",
}
WD_SHORT = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "НД"]
SEP = "━━━━━━━━━━━━━━"

# Компліменти дружині щоранку: ніжні й з перчинкою чергуються (2:1), у середу й суботу — сміливіші
COMPL_TENDER = [
    "🌸 Ти найкрасивіша жінка, яку я бачив. І щоранку переконуюсь у цьому знову.",
    "☕ Твоя усмішка — найкращий початок мого дня.",
    "💖 Я досі закоханий у тебе, як у перший день. Навіть сильніше.",
    "✨ Поруч із тобою навіть звичайний ранок стає святом.",
    "🌷 Твої очі — моє улюблене місце у світі.",
    "🤍 Дякую, що ти є. Без тебе все було б сірим.",
    "🌞 Ти світишся зсередини — і зігріваєш мене навіть у найхолодніший день.",
    "💐 Ти неймовірна дружина й жінка. Я тобою пишаюсь.",
    "🫶 Обожнюю, як ти смієшся. Хочу чути це щодня.",
    "🌙 Засинати й прокидатися поруч із тобою — моє найбільше щастя.",
    "💕 Ти — мій дім, де б ми не були.",
    "🌺 Твоя ніжність робить мене кращим.",
    "🍀 Мені пощастило найбільше у світі — ти обрала мене.",
    "💫 Ти красива без жодних зусиль. Просто тому, що ти — це ти.",
    "🥰 Думаю про тебе — і посміхаюсь, як хлопчисько.",
]
COMPL_SPICY = [
    "💋 Ти навіть уві сні така спокуслива, що мені важко було відпустити тебе з обіймів.",
    "🔥 Твоє тіло — моя улюблена мапа. Сьогодні ввечері хочу знову пройтись нею поцілунками.",
    "🍑 Твої вигини зводять мене з розуму. Як добре, що вони мої.",
    "🌶 Ти така гаряча, що я чекаю вечора ще з ранку. Готуйся 😉",
    "😏 Коли ти проходиш повз у моїй футболці — я забуваю, що збирався робити.",
    "💄 Твої губи — найсолодше, що я куштував. Хочу ще.",
    "🖤 Обожнюю твою шкіру, твій запах і те, як ти тремтиш від моїх дотиків.",
    "😉 Сьогодні думатиму про тебе весь день. І не лише про твою усмішку.",
    "🔥 Ти заводиш мене одним поглядом. Небезпечна жінка.",
    "🛁 Як щодо ванни вдвох сьогодні ввечері? Я вже уявляю.",
    "💋 Цілую тебе подумки — скрізь, де тобі найприємніше.",
    "🌶 Твоя спина, твої стегна, твоя шия… Мені мало одного вечора.",
    "😈 Ти — моя найулюбленіша спокуса. Я й не збираюсь опиратися.",
    "🍷 Келих вина, свічки й ти без нічого — ідеальний план на вечір.",
    "💫 Від твого дотику в мене досі мурашки. І не тільки мурашки 😏",
]
COMPL_BOLD = [
    "😈 Прокинувся з думкою про твої стегна — і мій член одразу нагадав, як сильно я тебе хочу.",
    "🔥 Сьогодні ввечері роздягатиму тебе повільно, цілуючи кожен сантиметр. Нічого іншого не плануй.",
    "💦 Згадую, як ти стогнеш у мене в руках, — і вже не можу дочекатися ночі.",
    "😏 Одна думка про тебе — і мій член уже стоїть. Ти так на мене дієш щодня.",
    "🍑 Хочу притиснути тебе до стіни й не відпускати, доки ти не попросиш ще.",
    "🔥 Твоє тіло — найгарячіше, що я знаю. І сьогодні я хочу його всього.",
    "😈 Я досі пам'ятаю смак твоєї шкіри. Увечері хочу освіжити пам'ять — повільно і всюди.",
    "💋 Уяви мої губи на твоїй шиї, потім нижче… Продовження — сьогодні ввечері.",
    "🌶 Ти мене так збуджуєш, що я ледве дочекаюсь, коли ми залишимось удвох.",
    "🔥 Сьогодні твоя черга нічого не робити — я все зроблю сам. І тобі сподобається.",
    "😏 Ти в білизні — це моя слабкість. Ти без неї — моя погибель.",
    "💦 Хочу, щоб сьогодні вночі сусіди знову нам заздрили.",
]



def claim(keys: list, ttl: int = 86400) -> set:
    """🔒 Атомарно «забронювати» розсилки в базі бота: якщо паралельний запуск уже взяв ключ — його не буде в результаті. Бот недоступний — дозволяємо (як раніше)."""
    keys = [str(k) for k in keys if k]
    if not keys:
        return set()
    if not (SYNC_URL and SYNC_KEY):
        return set(keys)
    try:
        r = http_json(f"{SYNC_URL}/claim?key={urllib.parse.quote(SYNC_KEY)}", {"keys": keys, "ttl": ttl})
        return set((r or {}).get("got") or [])
    except Exception:
        return set(keys)

def wife_compliment(now: datetime) -> str:
    n = now.date().toordinal()
    if now.weekday() in (2, 5):                        # середа й субота — сміливіше
        return COMPL_BOLD[((n // 7) * 2 + (now.weekday() == 5)) % len(COMPL_BOLD)]
    pool = COMPL_SPICY if n % 3 == 2 else COMPL_TENDER  # 2 дні ніжні → 1 день з перчинкою
    return pool[(n * 7) % len(pool)]                    # крок 7 — сусідні дні не повторюються


COMPLIMENTS = [
    "Твоя усмішка — найкраще джерело енергії в нашому домі.",
    "З тобою навіть найтемніший вечір стає затишним.",
    "Ти неймовірно красива — і зранку, і ввечері, і при свічках.",
    "Поруч із тобою все виходить легше.",
    "Ти — найкраща подія кожного мого дня.",
    "Дякую, що ти є. Без тебе все було б значно тьмяніше.",
    "Ти вмієш перетворити звичайний день на свято.",
    "Твоя доброта світить яскравіше за будь-яку лампу.",
    "Я пишаюся тобою більше, ніж ти думаєш.",
    "Ти найрозумніша і найчарівніша жінка, яку я знаю.",
    "У тебе найтепліші обійми у світі.",
    "Ти — мій дім, де б ми не були.",
    "Кожен день із тобою — подарунок.",
    "Твій сміх — моя улюблена музика.",
    "Ти сильніша, ніж сама собі уявляєш.",
    "Ти робиш мене кращим просто тим, що ти поруч.",
    "Твої очі світяться так, що жодні відключення не страшні.",
    "Ти прекрасна в усьому — навіть у тому, як п'єш ранкову каву.",
    "Мені неймовірно пощастило з тобою.",
    "Ти — найкраще рішення в моєму житті.",
    "Ти вмієш підтримати так, як ніхто інший.",
    "З тобою хочеться будувати плани й мріяти.",
    "Ти — моє натхнення і моя радість.",
    "Навіть у найсіріший день ти — мій сонячний промінчик.",
    "Ти дбаєш про всіх навколо — і я дуже це ціную.",
    "Ти з кожним днем стаєш ще прекраснішою.",
    "Твоя ніжність робить наш дім особливим.",
    "Я закоханий у тебе так само, як у перший день, — і навіть більше.",
    "Ти — моя найважливіша людина.",
    "Ти робиш цей світ теплішим навіть тоді, коли в ньому немає світла.",
]
MOTIVATION = [
    "Нехай сьогодні все складається легко, а справи робляться ніби самі собою.",
    "Маленькі кроки теж ведуть до великої мети — зроби сьогодні хоча б один.",
    "Ти впораєшся з усім, що принесе цей день.",
    "Сьогодні чудовий день, щоб зробити щось приємне для себе.",
    "Усміхнися — день уже став кращим.",
    "Не поспішай: усе важливе встигнеться.",
    "Хай цей день подарує тобі багато щасливих хвилин.",
    "Будь до себе такою ж доброю, як до інших.",
    "Кожен ранок — новий шанс почати з чистого аркуша.",
    "Енергія всередині тебе не залежить від жодного графіка.",
    "Зроби сьогодні те, за що завтра скажеш собі «дякую».",
    "Навіть найдовша темрява закінчується світлом.",
    "Знайди сьогодні привід для радості — він точно є.",
    "Ти вже багато чого досягла, і попереду ще більше.",
    "Хай сьогодні буде більше тиші, тепла і добрих новин.",
    "Відпочинок — теж частина успіху. Не забувай про нього.",
    "Твоя наполегливість обов'язково дасть результат.",
    "Хай усе, що ти задумала, сьогодні вдається.",
    "Дихай глибше, усміхайся частіше.",
    "Сьогоднішній день — твій. Проживи його із задоволенням.",
    "Добрі думки притягують добрі події.",
    "Не бійся просити про допомогу — я завжди поруч.",
    "Сьогодні вийде навіть краще, ніж ти очікуєш.",
    "Хай кава буде гарячою, а настрій — сонячним.",
    "Кожна дрібниця, зроблена з любов'ю, має значення.",
]


# ---------- мережа ----------
TRANSIENT_RX = re.compile(r"Connection reset|Errno 104|Errno 110|Errno 111|timed out|Remote end closed|RemoteDisconnected|EOF occurred|Temporary failure|Network is unreachable|IncompleteRead", re.I)
NET_STATS = {"retry": 0, "ok": 0}


def _retry_ok(url: str, payload) -> bool:
    """Повтор безпечний: GET (читання), синхронізація з воркером (перезапис файла) і Telegram-методи без побічних дублів.
    Не повторюємо: sendMessage/sendPhoto… (є send_safe), Gemini (власна логіка й ліміти), Apify (платно)."""
    if "generativelanguage" in url or "apify.com" in url:
        return False
    if payload is None or "/filepush" in url:
        return True
    m = re.search(r"api\.telegram\.org/bot[^/]+/(\w+)", url)
    return bool(m and re.match(r"(edit|delete|pin|unpin|answer|get|set)", m.group(1)))


def _transient(e) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (502, 503, 504, 520, 522, 524)
    return bool(TRANSIENT_RX.search(str(e)))


def _fetch_deadline(req, timeout: int) -> bytes:
    """urlopen + read із ЗАГАЛЬНИМ лімітом часу (timeout + 15 с). Звичайний timeout — лише на паузу між байтами: сервер, що віддає
    відповідь «по краплі», тримав запит 5+ хв (13.12: Gemini у «Секс-освіті», Telegraph у «Кіно»). Тепер — максимум timeout×2+5 с."""
    import threading
    box: dict = {}

    def run():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                box["b"] = r.read()
        except BaseException as e_:
            box["e"] = e_
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout + 15)
    if t.is_alive():
        raise TimeoutError(f"timed out: загальний ліміт {timeout + 15} с")
    if "e" in box:
        raise box["e"]
    return box["b"]


YT_SQ: dict = {}                                      # 🧮 YouTube search: {"day", "n": {задача: запитів}, "dead": ts} — квота «Search Queries per day»


def _yt_search_guard(url: str) -> None:
    if "googleapis.com/youtube/v3/search" not in url:
        return
    day = datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")   # квота YouTube скидається опівночі за Тихоокеанським часом
    if YT_SQ.get("day") != day:
        YT_SQ.clear(); YT_SQ.update({"day": day, "n": {}, "dead": 0})
    if YT_SQ.get("dead"):
        raise RuntimeError("YouTube search: денну квоту пошуку вичерпано — пауза до її скидання (10:00 Київ)")
    job = (CUR_JOB[-1] if CUR_JOB else "") or "?"
    YT_SQ["n"][job] = YT_SQ["n"].get(job, 0) + 1


def http_json(url: str, payload: dict | None = None, headers: dict | None = None, timeout: int = 30):
    _yt_search_guard(url)
    data = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(2):                          # 🔁 один повтор через 2 с при обриві мережі / 502–504 (для безпечних запитів)
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": "Mozilla/5.0", "Content-Type": "application/json", **(headers or {})})
        try:
            body = _fetch_deadline(req, timeout)
            if attempt:
                NET_STATS["ok"] += 1
            break
        except Exception as e:
            if "youtube/v3/search" in url and "Search Queries" in err_text(e):
                YT_SQ["dead"] = 1                     # далі сьогодні пошук не смикаємо — інакше кожна задача ловить 429
            if attempt == 0 and _transient(e) and _retry_ok(url, payload):
                NET_STATS["retry"] += 1; _time.sleep(2); continue
            raise
    try:
        return json.loads(body)
    except ValueError:                               # відповідь не JSON (напр. «ok») — не помилка
        return {"_text": body.decode("utf-8", "replace")[:200]}


# запасні публічні дзеркала сайту ДТЕК (формат outage-data-ua) — коли основне застрягло (31.12: його сервер заблокував ДТЕК)
DTEK_BACKUPS = ["https://raw.githubusercontent.com/hasshowl/outage-schedules-ua/data/kyiv.json",
                "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv.json"]


def dtek_upd_key(u) -> int:
    """«31.12.2026 00:16» або «00:16 31.12.2026» → 202612310016 (для порівняння свіжості)."""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{1,2}):(\d{2})", str(u or "")) or None
    if m:
        return int(f"{m[3]}{m[2]}{m[1]}{int(m[4]):02d}{m[5]}")
    m = re.search(r"(\d{1,2}):(\d{2})\s+(\d{2})\.(\d{2})\.(\d{4})", str(u or ""))
    return int(f"{m[5]}{m[4]}{m[3]}{int(m[1]):02d}{m[2]}") if m else 0


def dtek_from_oda(d: dict, src: str) -> dict:
    """outage-data-ua (fact.data[день][GPVx.y][год 1..24] = yes/no/first/second/maybe…) → формат основного дзеркала."""
    fact = d.get("fact") or {}
    sch = {}
    for ts, grp in (fact.get("data") or {}).items():
        if not str(ts).isdigit():
            continue
        day0 = datetime.fromtimestamp(int(ts), TZ)
        for gk, hours in (grp or {}).items():
            g = re.sub(r"^GPV", "", gk)
            ivs = sch.setdefault(g, {"group": g.split(".")[0], "subgroup": (g.split(".") + [""])[1], "name": f"Черга {g}", "intervals": []})["intervals"]
            for h in range(1, 25):
                v = str((hours or {}).get(str(h)) or "")
                a, b = (h - 1) * 60, h * 60
                if v in ("first", "mfirst"):
                    b -= 30
                elif v in ("second", "msecond"):
                    a += 30
                elif v not in ("no", "maybe"):
                    continue
                kind = "possible" if v.startswith("m") else "off"
                st_, en_ = (day0 + timedelta(minutes=a)).isoformat(), (day0 + timedelta(minutes=b)).isoformat()
                if ivs and ivs[-1]["end"] == st_ and ivs[-1]["kind"] == kind:
                    ivs[-1]["end"] = en_                       # склеюємо сусідні години
                else:
                    ivs.append({"start": st_, "end": en_, "kind": kind, "type": "planned" if kind == "off" else "possible", "origin": "fact"})
    att = d.get("attention")
    return {"schemaVersion": "oda", "source": src, "updatedAt": d.get("lastUpdated"),
            "status": {"ok": True, "sourceUpdatedAt": fact.get("update") or ""},
            "notice": {"text": att if isinstance(att, str) else (att or {}).get("text", "")} if att else None,
            "groups": sorted(sch, key=lambda x: [int(p) for p in x.split(".") if p.isdigit()]), "schedules": sch,
            "raw": {"preset": d.get("preset") or {}, "fact": fact}}


def dtek_best(main: dict | None) -> dict | None:
    """Найсвіжіше з основного й запасних дзеркал (за часом оновлення на сайті ДТЕК)."""
    best, bk = main, dtek_upd_key((((main or {}).get("raw") or {}).get("fact") or {}).get("update")) if main else 0
    if main and (main.get("status") or {}).get("ok", True) is False:
        bk -= 1                                           # основне саме каже, що застрягло — запасне з тим самим часом краще
    for u in DTEK_BACKUPS:
        try:
            d = http_json(u)
            k = dtek_upd_key((d.get("fact") or {}).get("update"))
            if k > bk:
                best, bk = dtek_from_oda(d, u), k
        except Exception as e:
            print(f"ДТЕК запасне дзеркало: {err_text(e)[:80]}")
    if best is not main:
        print(f"ДТЕК: беремо запасне дзеркало {best['source'].split('/')[3]} (оновлено {best['status']['sourceUpdatedAt']})")
    return best


def fetch_dtek() -> dict:
    main_ = None
    for attempt in range(1, 4):
        try:
            main_ = http_json(DTEK_URL)
            break
        except Exception as e:
            print(f"ДТЕК спроба {attempt}: {e}")
            _time.sleep(5)
    best_ = dtek_best(main_)
    if best_:
        return best_
    # недоступність ДТЕК (503 тощо) — не збій бота: зелений запуск (state.json зберігається), повтор через 5 хв; після години — одне сповіщення в Telegram
    st_ = load_state()
    now_ = datetime.now(ZoneInfo("Europe/Kyiv"))
    since_ = st_.get("dtek_fail_since") or now_.isoformat()
    st_["dtek_fail_since"] = since_
    mins_ = int((now_ - datetime.fromisoformat(since_)).total_seconds() // 60)
    if mins_ >= 60 and not st_.get("dtek_alerted"):
        try:
            send(CHAT_IDS[0], f"⚠️ ДТЕК недоступний уже {mins_} хв — графіки не оновлюються, бот повторює кожні 5 хв.")
            st_["dtek_alerted"] = now_.isoformat()
        except Exception as e:
            print(f"Сповіщення ДТЕК: {e}")
    STATE_FILE.write_text(json.dumps(st_, ensure_ascii=False, indent=1), "utf-8")
    print(f"⏸ Дані ДТЕК недоступні ({mins_} хв) — повторимо наступного запуску")
    DIAG["ok"] = True                                 # пропуск, а не збій — монітор не рахує «не завершився»
    sys.exit(0)


def dtek_to_days(doc: dict, group: str, now: datetime) -> dict | None:
    """Перетворює дані ДТЕК у формат {today, tomorrow} як у YASNO (хвилини від початку доби)."""
    sch = (doc.get("schedules") or {}).get(group)
    if sch is None:
        return None
    fact_days = {datetime.fromtimestamp(int(k), TZ).date()
                 for k in ((doc.get("raw") or {}).get("fact") or {}).get("data", {}) if str(k).isdigit()}
    out = {}
    for key, day in (("today", now.date()), ("tomorrow", now.date() + timedelta(days=1))):
        base = datetime.combine(day, time(0), TZ)
        end_day = base + timedelta(days=1)
        slots = []
        for iv in sch.get("intervals", []):
            if iv.get("origin") != "fact":            # лише графік на добу, не тижневий прогноз
                continue
            a = max(datetime.fromisoformat(iv["start"]).astimezone(TZ), base)
            b = min(datetime.fromisoformat(iv["end"]).astimezone(TZ), end_day)
            if a < b:
                slots.append({"start": round((a - base).total_seconds() / 60),
                              "end": round((b - base).total_seconds() / 60),
                              "type": "Definite" if iv.get("kind") == "off" else "Possible"})
        ready = day in fact_days or bool(slots)
        out[key] = {"date": base.isoformat(), "slots": sorted(slots, key=lambda x: x["start"]),
                    "status": "ScheduleApplies" if ready else "WaitingForSchedule"}
    return out


def dtek_week(doc: dict, group: str) -> dict | None:
    """Тижневий прогноз ДТЕК (шаблон по днях тижня): можливі відключення у хвилинах доби."""
    dat = (((doc.get("raw") or {}).get("preset") or {}).get("data") or {}).get(f"GPV{group}")
    if not dat:
        return None
    out = {}
    for wd_s, hrs in dat.items():
        ivs = []
        for h_s, v in hrs.items():
            a = (int(h_s) - 1) * 60
            if v in ("no", "maybe"):
                ivs.append([a, a + 60])
            elif v in ("first", "mfirst"):
                ivs.append([a, a + 30])
            elif v in ("second", "msecond"):
                ivs.append([a + 30, a + 60])
        merged: list[list[int]] = []
        for a, b in sorted(ivs):
            if merged and merged[-1][1] >= a:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        out[int(wd_s)] = merged
    return out


def min_text(ivs: list) -> str:
    f = lambda m: f"{m // 60:02d}:{m % 60:02d}"
    return ", ".join(f"{f(a)}–{f(b)}" for a, b in ivs) or "без відключень"


def get_group(now: datetime) -> tuple[dict | None, str]:
    """Повертає (графік групи {today, tomorrow}, список доступних груп)."""
    if SOURCE == "yasno":
        data = fetch()
        return data.get(GROUP), ", ".join(sorted(k for k, v in data.items() if isinstance(v, dict)))
    doc = fetch_dtek()
    global DTEK_DOC
    DTEK_DOC = doc
    if not (doc.get("status") or {}).get("ok", True):
        print(f"ДТЕК статус: {doc.get('status')}")
    print(f"ДТЕК оновлено: {(doc.get('status') or {}).get('sourceUpdatedAt')} · дзеркало: {doc.get('updatedAt')}")
    groups = doc.get("groups") or sorted((doc.get("schedules") or {}).keys())
    global WEEK
    WEEK = dtek_week(doc, GROUP)
    return dtek_to_days(doc, GROUP, now), ", ".join(groups)


def fetch() -> dict:
    for attempt in range(1, 4):
        try:
            return http_json(API_URL)
        except Exception as e:
            print(f"API спроба {attempt}: {e}")
            _time.sleep(5)
    sys.exit("API YASNO недоступний")


class Rich(str):
    """Текст повідомлення з медіа: {"type": "preview"|"photo"|"animation", ...}."""
    media: dict | None = None


def rich(text: str, media: dict | None) -> str:
    if not media:
        return text
    r = Rich(text)
    r.media = media
    return r


def plain_len(t: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", t)))


def tg_multipart(method: str, fields: dict, file_field: str, filename: str, data: bytes, ctype: str) -> dict:
    boundary = "----svitlo" + hashlib.md5(os.urandom(8)).hexdigest()
    body = b""
    for k, v in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
             f"Content-Type: {ctype}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def send_media(chat_id: str, text: str, media: dict, markup: dict | None) -> None:
    if media["type"] == "preview":               # прев'ю статті з її обкладинкою над текстом
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                   "link_preview_options": {"url": media["url"], "prefer_large_media": True, "show_above_text": True}}
        if markup:
            payload["reply_markup"] = markup
        http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", payload)
        return
    photo = media["type"] == "photo"
    field, method = ("photo", "sendPhoto") if photo else ("animation", "sendAnimation")
    fits = plain_len(text) <= 1000                # підпис до фото — до 1024 символів
    caption = text if fits else text.split("\n", 1)[0]
    fields = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
    if media.get("file_id"):                     # уже завантажене — повторно не вантажимо
        r = http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", {**fields, field: media["file_id"]})
    elif photo:
        r = tg_multipart(method, fields, field, "para.jpg", media["bytes"], "image/jpeg")
    else:
        r = http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", {**fields, field: media["url"]})
    res = r.get("result") or {}
    fid = ((res.get("photo") or [{}])[-1].get("file_id") if photo
           else (res.get("animation") or res.get("document") or {}).get("file_id"))
    if fid:
        media["file_id"] = fid
    if not fits:
        send(chat_id, text.split("\n", 1)[1] if "\n" in text else text, markup)


QH_LOUD = re.compile(r"світл|ДТЕК|YASNO|Укренерго|відключ|графік|черг|тривог|⚡|🔴|🟢|буревій|🌪", re.I)


def quiet_now(chat_id) -> bool:
    """🌙 Тихі години з ⚙️ (профіль qh = [від, до], години Києва)."""
    q = (PROF.get(str(chat_id)) or {}).get("qh")
    if not (isinstance(q, list) and len(q) == 2):
        return False
    h = datetime.now(TZ).hour
    return (h >= q[0] or h < q[1]) if q[0] > q[1] else (q[0] <= h < q[1])


def send(chat_id: str, text: str, markup: dict | None = None) -> None:
    media = getattr(text, "media", None)
    if media:
        try:
            send_media(chat_id, str(text), media, markup)
            return
        except Exception as e:                    # медіа не вдалося — надсилаємо просто текст
            print(f"Медіа ({media.get('type')}): {err_text(e)}")
            text = str(text)
    payload = {"chat_id": chat_id, "text": str(text), "parse_mode": "HTML", "disable_web_page_preview": True}
    if quiet_now(chat_id) and not QH_LOUD.search(str(text)[:200]):
        payload["disable_notification"] = True        # 🌙 тихі години підписника — без звуку (світло й тривоги — як завжди)
    if markup:
        payload["reply_markup"] = markup
    r = http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", payload)
    return (r.get("result") or {}).get("message_id") if isinstance(r, dict) else None


CHAT_GONE = re.compile(r"chat not found|bot was blocked|user is deactivated|bot can't initiate|have no rights|Forbidden", re.I)
CONTENT_ERRS: list = []


NET_ERR = re.compile(r"Connection reset|Errno 104|Errno 110|Errno 111|timed out|Remote end closed|RemoteDisconnected|EOF occurred|Temporary failure|Network is unreachable|IncompleteRead|urlopen error", re.I)


def send_safe(chat_id: str, text, markup: dict | None = None):
    """Надсилання з повторами: 429 — чекаємо й повторюємо; збій мережі (reset/timeout) — ще 2 спроби через 3 і 8 с;
    помилка розмітки/кнопок — шлемо простим текстом без кнопок."""
    for attempt in range(3):
        try:
            return send(chat_id, text, markup)
        except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.HTTPException, OSError) as e:
            if not isinstance(e, urllib.error.HTTPError):
                if attempt < 2 and NET_ERR.search(err_text(e) or str(e)):
                    print(f"Мережа Telegram: {err_text(e)[:60]} — повтор через {3 if attempt == 0 else 8} с")
                    _time.sleep(3 if attempt == 0 else 8); continue
                raise
            msg = err_text(e)
            if e.code == 429 and attempt < 2:
                m = re.search(r"retry after (\d+)", msg)
                _time.sleep(min(int(m.group(1)) if m else 3, 30) + 1); continue
            if e.code == 400 and not CHAT_GONE.search(msg) and re.search(r"parse entities|BUTTON|reply markup|keyboard|too long", msg, re.I):
                plain = re.sub(r"<[^>]+>", "", str(text))
                if re.search(r"too long", msg, re.I):
                    plain = plain[:4000]
                try:
                    return send(chat_id, html.escape(plain, quote=False), None)   # простим текстом — аби дійшло
                except Exception:
                    pass
            raise


class Exp(str):
    """Повідомлення, яке бот сам видалить після expire (нагадування)."""
    expire: str = ""


def expiring(text: str, when_dt: datetime) -> str:
    e = Exp(text)
    e.expire = when_dt.isoformat()
    return e


def tg(method: str, payload: dict) -> None:
    try:
        http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", payload)
    except Exception as e:
        print(f"{method}: {e}")


def esc(x) -> str:
    return html.escape(str(x or ""), quote=False)


def num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + " млн"
    if n >= 10_000:
        return f"{round(n / 1000)} тис"
    return f"{n:,}".replace(",", " ")


# ---------- кіно (TMDB + OMDb) ----------
MOVIE_N, TV_N = 7, 3


def tmdb(path: str, **params) -> dict:
    headers = None
    if len(TMDB_KEY) > 60:                      # токен читання (v4) замість ключа v3
        headers = {"Authorization": f"Bearer {TMDB_KEY}"}
    else:
        params["api_key"] = TMDB_KEY
    return http_json(f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(params)}", headers=headers)


def omdb(imdb_id: str | None) -> tuple[float | None, int | None]:
    if not (OMDB_KEY and imdb_id):
        return None, None
    try:
        r = http_json(f"https://www.omdbapi.com/?i={imdb_id}&apikey={OMDB_KEY}")
    except Exception as e:
        print(f"OMDb: {e}")
        return None, None
    imdb = float(r["imdbRating"]) if re.fullmatch(r"\d+(\.\d+)?", r.get("imdbRating") or "") else None
    rt = next((int(x["Value"].rstrip("%")) for x in r.get("Ratings", [])
               if x.get("Source") == "Rotten Tomatoes" and x.get("Value", "").rstrip("%").isdigit()), None)
    return imdb, rt


def trailer(videos: dict) -> str | None:
    res = [v for v in (videos or {}).get("results", []) if v.get("site") == "YouTube"]
    res.sort(key=lambda v: (v.get("type") != "Trailer", v.get("iso_639_1") != "uk"))
    return f"https://youtu.be/{res[0]['key']}" if res else None


ADULT_TAGS = {"nudity": "оголення", "female nudity": "оголення", "male nudity": "оголення",
              "full frontal nudity": "оголення", "sex scene": "сексуальні сцени", "explicit sex": "відверті сексуальні сцени",
              "erotic movie": "еротика", "erotica": "еротика", "erotic thriller": "еротичний трилер",
              "softcore": "еротика", "sexuality": "сексуальність", "erotic drama": "еротична драма"}


HIGH_TAGS = {"explicit sex", "erotic movie", "erotica", "softcore", "erotic thriller", "erotic drama", "full frontal nudity"}


def adult_tags(d: dict) -> list[str]:
    kw = (d.get("keywords") or {})
    names = [k.get("name", "").lower() for k in (kw.get("keywords") or kw.get("results") or [])]
    return list(dict.fromkeys(ADULT_TAGS[n] for n in names if n in ADULT_TAGS))


def us_cert(d: dict) -> str:
    """Віковий рейтинг США: R / NC-17 (фільми) або TV-MA (серіали)."""
    for r in (d.get("release_dates") or {}).get("results", []):
        if r.get("iso_3166_1") == "US":
            c = [x.get("certification") for x in r.get("release_dates", []) if x.get("certification")]
            if c:
                return c[0]
    for r in (d.get("content_ratings") or {}).get("results", []):
        if r.get("iso_3166_1") == "US" and r.get("rating"):
            return r["rating"]
    return ""


def adult_level(d: dict) -> tuple[int, list[str], str]:
    """0 — немає; 1 — помірна (оголення, постільні сцени); 2 — висока (відверті сцени, еротика, NC-17)."""
    kw = (d.get("keywords") or {})
    names = {k.get("name", "").lower() for k in (kw.get("keywords") or kw.get("results") or [])}
    tags, cert = adult_tags(d), us_cert(d)
    if not tags:
        return 0, [], cert
    return (2 if names & HIGH_TAGS or cert in ("NC-17", "X") else 1), tags, cert


LEVEL_TEXT = {1: "🔞 відвертість: помірна", 2: "🔞🔞 відвертість: висока"}


TRAKT_ID = (os.environ.get("TRAKT_ID") or "").strip()      # необов'язково: списки «Hidden Gems» з Trakt
OMDB_CACHE: dict = {}
PROVIDER_SEARCH = {"Netflix": "https://www.netflix.com/search?q={q}",
                   "MEGOGO": "https://megogo.net/ua/search-extended?q={q}",
                   "Apple TV": "https://tv.apple.com/ua/search?term={q}", "Apple TV+": "https://tv.apple.com/ua/search?term={q}",
                   "Amazon Prime Video": "https://www.primevideo.com/search?phrase={q}",
                   "Google Play Movies": "https://play.google.com/store/search?q={q}&c=movies",
                   "Takflix": "https://takflix.com/uk/search?query={q}"}


def omdb_full(imdb_id: str | None) -> tuple[float | None, int | None, int | None]:
    """IMDb (глядачі), Rotten Tomatoes і Metacritic (критики)."""
    if not (OMDB_KEY and imdb_id):
        return None, None, None
    if imdb_id in OMDB_CACHE:
        return tuple(OMDB_CACHE[imdb_id][:3])
    try:
        r = http_json(f"https://www.omdbapi.com/?i={imdb_id}&apikey={OMDB_KEY}")
    except Exception as e:
        print(f"OMDb: {e}")
        return None, None, None
    imdb = float(r["imdbRating"]) if re.fullmatch(r"\d+(\.\d+)?", r.get("imdbRating") or "") else None
    rt = next((int(x["Value"].rstrip("%")) for x in r.get("Ratings", [])
               if x.get("Source") == "Rotten Tomatoes" and x.get("Value", "").rstrip("%").isdigit()), None)
    mc = next((int(x["Value"].split("/")[0]) for x in r.get("Ratings", [])
               if x.get("Source") == "Metacritic" and x.get("Value", "").split("/")[0].isdigit()), None)
    OMDB_CACHE[imdb_id] = [imdb, rt, mc, datetime.now(TZ).date().isoformat()]   # кеш 30 днів — економимо ліміт OMDb
    return imdb, rt, mc


def wd_festivals(st: dict, now: datetime) -> list[dict]:
    """«Фестивальні перлини» з Wikidata: переможці й номінанти Канн, Венеції, Берлінале, Санденсу за 10 років."""
    wk = f"{now:%G-%V}"
    if (st.get("fest_pool") or {}).get("week") == wk:
        return st["fest_pool"]["items"]
    if _time.time() - float(st.get("fest_fail") or 0) < 6 * 3600:   # Wikidata відповів 429 — не смикаємо 6 год, лишаємо минулий пул
        return (st.get("fest_pool") or {}).get("items", [])
    q = ("SELECT ?tmdb (SAMPLE(?al) AS ?award) (MAX(?won) AS ?win) WHERE { "
         "{ ?film wdt:P166 ?a . BIND(1 AS ?won) } UNION { ?film wdt:P1411 ?a . BIND(0 AS ?won) } "
         "?a rdfs:label ?al . FILTER(LANG(?al) = \"en\") "
         "FILTER(REGEX(?al, \"Palme d.Or|Golden Lion|Golden Bear|Silver Bear|Silver Lion|Grand Prix.*Cannes|Sundance|Camera d.Or|Venice|Berlin|Cannes\", \"i\")) "
         f"?film wdt:P4947 ?tmdb ; wdt:P577 ?d . FILTER(YEAR(?d) >= {now.year - 10}) "
         "} GROUP BY ?tmdb LIMIT 600")
    items = []
    try:
        req = urllib.request.Request("https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": q, "format": "json"}),
                                     headers={"User-Agent": "svitlo-bot/1.0 (personal Telegram bot)", "Accept": "application/sparql-results+json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            rows = json.load(r)["results"]["bindings"]
        for b in rows:
            lab, win = b["award"]["value"], b["win"]["value"] == "1"
            fest = ("Канни" if re.search(r"Palme|Cannes|Camera|Caméra", lab, re.I) else
                    "Венеція" if re.search(r"Lion|Venice", lab, re.I) else
                    "Берлінале" if re.search(r"Bear|Berlin", lab, re.I) else "Санденс")
            items.append({"tmdb": b["tmdb"]["value"], "badge": f"{'🏆' if win else '🎞'} {fest}{'' if win else ' (номінант)'}"})
        print(f"Wikidata: фестивальних фільмів {len(items)}")
    except Exception as e:
        st["fest_fail"] = _time.time()
        print(f"Wikidata: {('ліміт запитів (429) — повтор через 6 год, поки минулий пул' if '429' in str(e) else err_text(e)[:120])}")
        return (st.get("fest_pool") or {}).get("items", [])
    random.shuffle(items)
    st["fest_pool"] = {"week": wk, "items": items[:300]}
    return st["fest_pool"]["items"]


def trakt_gems(st: dict, now: datetime) -> list[dict]:
    """Списки «Hidden Gems / Underrated» з Trakt (якщо задано TRAKT_ID)."""
    if not TRAKT_ID:
        return []
    wk = f"{now:%G-%V}"
    if (st.get("gems_pool") or {}).get("week") == wk:
        return st["gems_pool"]["items"]
    hdr = {"trakt-api-version": "2", "trakt-api-key": TRAKT_ID, "Content-Type": "application/json"}
    items = []
    try:
        for query in ("hidden gems", "underrated movies"):
            lists = http_json("https://api.trakt.tv/search/list?" + urllib.parse.urlencode({"query": query, "limit": 4}), headers=hdr)
            for l in lists:
                lid = ((l.get("list") or {}).get("ids") or {}).get("trakt")
                if not lid:
                    continue
                for it in http_json(f"https://api.trakt.tv/lists/{lid}/items/movie", headers=hdr)[:150]:
                    tid = (((it.get("movie") or {}).get("ids")) or {}).get("tmdb")
                    if tid:
                        items.append({"tmdb": str(tid), "badge": "💎 Hidden gem"})
        print(f"Trakt: прихованих перлин {len(items)}")
    except Exception as e:
        print(f"Trakt: {err_text(e)[:120]}")
    items = list({x["tmdb"]: x for x in items}.values())
    random.shuffle(items)
    st["gems_pool"] = {"week": wk, "items": items[:300]}
    return st["gems_pool"]["items"]


def kino_details(kind: str, tid) -> dict:
    d = tmdb(f"/{kind}/{tid}", language="uk-UA", include_video_language="uk,en", include_image_language="uk,en,null",
             append_to_response="external_ids,videos,credits,images,keywords,reviews,watch/providers,"
             + ("release_dates" if kind == "movie" else "content_ratings"))
    if not d.get("overview"):
        d["overview"] = tmdb(f"/{kind}/{tid}", language="en-US").get("overview", "")
    if not (d.get("reviews") or {}).get("results"):     # відгуки українською рідко є — беремо англійські
        try:
            d["reviews"] = tmdb(f"/{kind}/{tid}/reviews", language="en-US")
        except Exception:
            pass
    return d


def pass_filters(kind: str, d: dict, imdb, rt, mc) -> bool:
    min_imdb, min_rt = (7.0, 75) if kind == "movie" else (7.5, 80)
    if (imdb is not None and imdb < min_imdb) or (rt is not None and rt < min_rt) or (mc is not None and mc < 60):
        return False
    return (d.get("vote_count") or 0) <= (8000 if kind == "movie" else 5000)   # не надто «заїжджені»


def pick_from_pool(pool: list, need: int, seen: set, since: str | None = None) -> list[dict]:
    """Фільми з фестивального пулу / Trakt — з тими ж фільтрами оцінок і «незаїжденості»."""
    out = []
    for p in pool:
        key = f"m{p['tmdb']}"
        if key in seen or len(out) >= need:
            continue
        try:
            d = kino_details("movie", p["tmdb"])
        except Exception:
            continue
        if since and (d.get("release_date") or "") < since:
            continue
        imdb, rt, mc = omdb_full((d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id"))
        if not pass_filters("movie", d, imdb, rt, mc) or (d.get("vote_average") or 0) < 6.8:
            continue
        seen.add(key)
        out.append({"key": key, "kind": "movie", "d": d, "imdb": imdb, "rt": rt, "mc": mc, "badge": p["badge"]})
    return out


def providers(d: dict) -> tuple[list[tuple[str, str]], str]:
    """Де дивитися в Україні (JustWatch через TMDB): [(назва, посилання)], посилання на всі варіанти."""
    ua = ((d.get("watch/providers") or {}).get("results") or {}).get("UA") or {}
    title = d.get("title") or d.get("name") or ""
    names = []
    allow = re.compile(r"netflix|megogo|sweet\.?tv|kyivstar|takflix|apple tv|prime video|google play|youtube|volia|1\+1|oll\.?tv|rakuten|mubi", re.I)   # легальні онлайн-сервіси, доступні в Україні (дані JustWatch через TMDB)
    for kind_ in ("flatrate", "free", "ads", "rent", "buy"):
        for p in ua.get(kind_, []):
            n = p.get("provider_name")
            if n and allow.search(n) and n not in [x[0].split(" ·")[0] for x in names]:
                tmpl = PROVIDER_SEARCH.get(n)
                label = n + {"free": " · безкоштовно", "ads": " · безкоштовно з рекламою", "rent": " · оренда", "buy": " · купівля"}.get(kind_, " · за підпискою")
                names.append((label, tmpl.format(q=urllib.parse.quote(title)) if tmpl else ua.get("link", "")))
    return names[:4], ua.get("link", "")


def review_summaries(items: list[dict]) -> None:
    """Gemini: 1 запит на всю підбірку — що хвалять і що критикують глядачі (за відгуками TMDB)."""
    src = []
    for n, it in enumerate(items):
        revs = [r.get("content", "")[:700] for r in ((it["d"].get("reviews") or {}).get("results") or [])[:3]]
        if revs:
            src.append({"n": n, "title": it["d"].get("title") or it["d"].get("name"), "reviews": revs})
    if not src:
        return
    raw = gemini("Ось відгуки глядачів до фільмів. Для кожного коротко українською: що хвалять і що критикують "
                 "(по 1 реченню, без спойлерів). Поверни лише JSON-масив: [{\"n\": номер, \"likes\": \"...\", "
                 "\"dislikes\": \"...\"}].\n\n" + json.dumps(src, ensure_ascii=False), json_mode=True, max_tokens=2500)
    try:
        for x in json.loads(raw or ""):
            if str(x.get("n", "")).isdigit() and int(x["n"]) < len(items):
                items[int(x["n"])]["say"] = {"likes": x.get("likes", ""), "dislikes": x.get("dislikes", "")}
    except Exception:
        print("Кіно: Gemini не підсумував відгуки")


KINO_LEVELS = {   # рівні суворості: якщо фільмів мало — «розширюємо радіус»
    "movie": [{"vote_average.gte": 7.0, "vote_count.gte": 200, "vote_count.lte": 9000, "imdb": 6.8, "rt": 65, "mc": 55, "cap": 9000},
              {"vote_average.gte": 6.6, "vote_count.gte": 100, "vote_count.lte": 20000, "imdb": 6.5, "rt": 55, "mc": 0, "cap": 20000},
              {"vote_average.gte": 6.3, "vote_count.gte": 40, "imdb": 0, "rt": 0, "mc": 0, "cap": 10 ** 9},
              {"vote_average.gte": 6.0, "vote_count.gte": 20, "imdb": 0, "rt": 0, "mc": 0, "cap": 10 ** 9}],   # розширений відбір
    "tv": [{"vote_average.gte": 7.3, "vote_count.gte": 100, "vote_count.lte": 6000, "imdb": 7.2, "rt": 70, "mc": 0, "cap": 6000},
           {"vote_average.gte": 7.0, "vote_count.gte": 50, "vote_count.lte": 15000, "imdb": 7.0, "rt": 0, "mc": 0, "cap": 15000},
           {"vote_average.gte": 6.6, "vote_count.gte": 20, "imdb": 0, "rt": 0, "mc": 0, "cap": 10 ** 9},
           {"vote_average.gte": 6.3, "vote_count.gte": 10, "imdb": 0, "rt": 0, "mc": 0, "cap": 10 ** 9}]}


def pick_titles(kind: str, need: int, seen: set, since: str | None = None, until: str | None = None,
                pages: int = 3, extra: dict | None = None, relaxed: bool = False) -> list[dict]:
    """Фільми/серіали з високими оцінками глядачів і критиків, не надто «заїжджені».
    Якщо підходящих мало — поступово м'якшає пороги (3 рівні) і бере більше сторінок. Деталі — паралельно."""
    from concurrent.futures import ThreadPoolExecutor
    dk = "primary_release_date" if kind == "movie" else "first_air_date"
    out, used = [], set()
    for lvl_i, lvl in enumerate(KINO_LEVELS[kind][1:] if relaxed else KINO_LEVELS[kind]):
        if len(out) >= need:
            break
        base = {k: v for k, v in lvl.items() if "." in k}
        base["without_genres"] = "16,10751,99" if kind == "movie" else "16,10762,10763,10764,10767,99"
        if kind == "movie":
            base["with_runtime.gte"] = 75
        base[f"{dk}.gte"] = since or "2000-01-01"
        if until:
            base[f"{dk}.lte"] = until
        base.update(extra or {})
        cands = []
        for page in random.sample(range(1, 9), min(8, pages + lvl_i * 2)):
            try:
                r = tmdb(f"/discover/{kind}", language="uk-UA", sort_by="popularity.desc", include_adult="false", page=page, **base)
                cands += r.get("results", [])
            except Exception as e:
                print(f"TMDB discover: {e}")
        random.shuffle(cands)
        cands = [c for c in cands if f"{kind[0]}{c['id']}" not in seen and f"{kind[0]}{c['id']}" not in used][: (need - len(out)) * 3 + 4]
        def load(c):
            try:
                d = kino_details(kind, c["id"])
                return c, d, omdb_full((d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id"))
            except Exception as e:
                print(f"TMDB details: {e}")
                return c, None, (None, None, None)
        with ThreadPoolExecutor(max_workers=8) as ex:          # паралельно — у рази швидше
            loaded = list(ex.map(load, cands))
        for c, d, (imdb, rt, mc) in loaded:
            key = f"{kind[0]}{c['id']}"
            if not d or key in used or len(out) >= need:
                continue
            if ((imdb is not None and imdb < lvl["imdb"]) or (rt is not None and rt < lvl["rt"])
                    or (mc is not None and mc < lvl["mc"]) or (d.get("vote_count") or 0) > lvl["cap"]):
                continue
            used.add(key)
            out.append({"key": key, "kind": kind, "d": d, "imdb": imdb, "rt": rt, "mc": mc, "lvl": lvl_i + (1 if relaxed else 0)})
    for it in out:
        seen.add(it["key"])
    return out


def fill(kind: str, need: int, seen: set, recent: str, extra: dict | None = None, old_share: int = 0,
         relaxed: bool = False) -> list[dict]:
    """need позицій: спершу за останні 10 років, частина — з 2000-го; якщо мало — розширюємо роки до 1990."""
    y = datetime.now(TZ).year
    items = pick_titles(kind, need - old_share, seen, since=recent, extra=extra, relaxed=relaxed)
    if len(items) < need:
        items += pick_titles(kind, need - len(items), seen, since="2000-01-01", until=f"{y - 11}-12-31", extra=extra, relaxed=relaxed)
    if len(items) < need:
        items += pick_titles(kind, need - len(items), seen, since="1990-01-01", extra=extra, relaxed=True)
    return items[:need]


TGPH_FAIL = {"n": 0}


def telegraph_page(st: dict, title: str, nodes: list) -> str | None:
    """Обгортка: рахує час на Telegraph за запуск (бюджет 60 с — див. _telegraph_core)."""
    t0 = _time.time()
    try:
        return _telegraph_core(st, title, nodes)
    finally:
        TGPH_FAIL["sec"] = TGPH_FAIL.get("sec", 0) + (_time.time() - t0)


def _telegraph_core(st: dict, title: str, nodes: list) -> str | None:
    """Сторінка Telegraph (відкривається в Telegram як Instant View)."""
    if TGPH_FAIL["n"] >= 2 or TGPH_FAIL.get("sec", 0) > 60:   # 2 збої або >60 с на Telegraph за запуск — без сторінок до наступного
        return None
    try:
        if not st.get("tgph"):
            st["tgph"] = http_json("https://api.telegra.ph/createAccount",
                                   {"short_name": "svitlobot", "author_name": "Kino"})["result"]["access_token"]
        for attempt in range(2):                      # Telegraph обмежує частоту — коротко чекаємо й повторюємо
            r = http_json("https://api.telegra.ph/createPage", {"access_token": st["tgph"], "title": title[:250],
                                                                 "content": nodes, "return_content": False})
            if r.get("ok") or (r.get("result") or {}).get("url"):
                return (r.get("result") or {}).get("url")
            m_ = re.search(r"FLOOD_WAIT_(\d+)", str(r.get("error") or ""))
            _time.sleep(min(int(m_.group(1)) + 1, 5) if m_ else 1)
        print(f"Telegraph: {str(r)[:120]}")
        return None
    except Exception as e:
        TGPH_FAIL["n"] += 1
        print(f"Telegraph: {err_text(e)[:120]}{' — далі в цьому запуску без сторінок' if TGPH_FAIL['n'] >= 2 else ''}")
        return None


def kino_page(st: dict, it: dict) -> str | None:
    d, tv = it["d"], it["kind"] == "tv"
    title = d.get("name") if tv else d.get("title")
    year = ((d.get("first_air_date") if tv else d.get("release_date")) or "")[:4]
    img = lambda p, w="w780": f"https://image.tmdb.org/t/p/{w}{p}"
    cast = [(c.get("name"), c.get("id")) for c in (d.get("credits") or {}).get("cast", [])[:6] if c.get("name")]
    crew = (d.get("credits") or {}).get("crew", [])
    director = next((c.get("name") for c in crew if c.get("job") == "Director"), None) or \
        ", ".join(c.get("name") for c in (d.get("created_by") or [])[:2])
    genres = ", ".join(g["name"].lower() for g in d.get("genres", [])[:4])
    rating = (f"IMDb {it['imdb']}" if it["imdb"] else f"TMDB {d.get('vote_average', 0):.1f}") + \
        (f" · Rotten Tomatoes {it['rt']}%" if it["rt"] is not None else "") + \
        (f" · Metacritic {it['mc']}" if it.get("mc") is not None else "") + (f" · {it['badge']}" if it.get("badge") else "")
    nodes = []
    if d.get("poster_path"):
        nodes.append({"tag": "img", "attrs": {"src": img(d["poster_path"])}})
    nodes.append({"tag": "p", "children": [{"tag": "b", "children": [f"{title} ({year})"]}]})
    nodes.append({"tag": "p", "children": [" · ".join(x for x in (genres, rating) if x)]})
    if cast:                                          # імена — посилання на фільмографію актора (TMDB)
        ch = [{"tag": "b", "children": ["У ролях: "]}]
        for k_, (nm, pid) in enumerate(cast):
            ch.append({"tag": "a", "attrs": {"href": f"https://www.themoviedb.org/person/{pid}?language=uk"}, "children": [nm]}
                      if pid else nm)
            if k_ < len(cast) - 1:
                ch.append(", ")
        nodes.append({"tag": "p", "children": ch})
        nodes.append({"tag": "p", "children": [{"tag": "i", "children": ["Натисніть на ім'я — інші фільми з цим актором"]}]})
    if director:
        nodes.append({"tag": "p", "children": [{"tag": "b", "children": ["Режисер: " if not tv else "Автори: "]}, director]})
    if d.get("overview"):
        nodes.append({"tag": "p", "children": [d["overview"]]})
    prov, plink = providers(d)
    if prov:                                          # де дивитися в Україні
        ch = [{"tag": "b", "children": ["📺 Де дивитися в Україні: "]}]
        for k_, (n_, u_) in enumerate(prov):
            ch.append({"tag": "a", "attrs": {"href": u_}, "children": [n_]} if u_ else n_)
            if k_ < len(prov) - 1:
                ch.append(", ")
        nodes.append({"tag": "p", "children": ch})
        if plink:
            nodes.append({"tag": "p", "children": [{"tag": "a", "attrs": {"href": plink}, "children": ["Усі варіанти перегляду"]}]})
    if it.get("say"):                                 # що кажуть глядачі (підсумок відгуків)
        nodes.append({"tag": "h4", "children": ["💬 Що кажуть глядачі"]})
        if it["say"].get("likes"):
            nodes.append({"tag": "p", "children": ["👍 Хвалять: " + it["say"]["likes"]]})
        if it["say"].get("dislikes"):
            nodes.append({"tag": "p", "children": ["👎 Критикують: " + it["say"]["dislikes"]]})
    level, tags, cert = adult_level(d)
    imdb_id = (d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id")
    cert = cert or us_cert(d)
    if cert:                                          # віковий рейтинг — у кожного фільму
        nodes.append({"tag": "p", "children": [{"tag": "b", "children": ["Віковий рейтинг (США): "]},
                                               f"{'🔞 ' if cert in ('R', 'NC-17', 'TV-MA', 'X') else ''}{cert}"]})
    if imdb_id:                                       # що саме є у фільмі — у кожного фільму
        nodes.append({"tag": "p", "children": [{"tag": "a", "attrs": {"href": f"https://www.imdb.com/title/{imdb_id}/parentalguide"},
                                                "children": ["Що саме є у фільмі (сцени, насильство, лексика) — IMDb Parents Guide"]}]})
    if level:
        nodes.append({"tag": "h4", "children": [LEVEL_TEXT[level].capitalize()]})
        nodes.append({"tag": "p", "children": [
            ("Помірна — є оголення або постільні сцени. " if level == 1 else
             "Висока — відверті сексуальні сцени, еротика або рейтинг NC-17. ")
            + f"Орієнтовно за тегами TMDB: {', '.join(tags)}. Деталі з таймінгом — за посиланням IMDb Parents Guide вище."]})
    stills = [b.get("file_path") for b in (d.get("images") or {}).get("backdrops", [])[:4] if b.get("file_path")]
    if stills:
        nodes.append({"tag": "h4", "children": ["Кадри"]})
        nodes += [{"tag": "img", "attrs": {"src": img(p_)}} for p_ in stills]
    tr = trailer(d.get("videos"))
    if tr:
        nodes.append({"tag": "p", "children": [{"tag": "a", "attrs": {"href": tr}, "children": ["▶️ Дивитися трейлер"]}]})
    return telegraph_page(st, f"{title} ({year})", nodes)


def kino_item(i: int, it: dict, ov_len: int = 160) -> str:
    d = it["d"]
    is_tv = it["kind"] == "tv"
    title = d.get("name") if is_tv else d.get("title")
    year = ((d.get("first_air_date") if is_tv else d.get("release_date")) or "")[:4]
    genres = ", ".join(g["name"].lower() for g in d.get("genres", [])[:3])
    if is_tv:
        length = f"📺 серіал · {d.get('number_of_seasons') or 0} сез."
    else:
        rt_min = d.get("runtime") or 0
        length = f"⏱ {rt_min // 60} год {rt_min % 60:02d} хв" if rt_min else ""
    lvl = adult_level(d)[0]
    adult = f" · {LEVEL_TEXT[lvl]}" if lvl else ""
    rating = [f"⭐ IMDb <b>{it['imdb']}</b>" if it["imdb"] else f"⭐ TMDB <b>{d.get('vote_average', 0):.1f}</b>"]
    if it["rt"] is not None:
        rating.append(f"🍅 <b>{it['rt']}%</b>")
    if it.get("mc") is not None:
        rating.append(f"Ⓜ <b>{it['mc']}</b>")
    cast = ", ".join(c.get("name") for c in (d.get("credits") or {}).get("cast", [])[:3] if c.get("name"))
    ov = (d.get("overview") or "").strip() if ov_len else ""
    if len(ov) > ov_len:
        ov = ov[:ov_len - 3].rsplit(" ", 1)[0] + "…"
    href = it.get("page") or f"https://www.themoviedb.org/{'tv' if is_tv else 'movie'}/{d.get('id')}?language=uk"   # завжди клікабельно
    name = f'<code>{esc(title)}</code>'                # назва копіюється одним дотиком; посилання — на 🔗
    badge = f" · {it['badge']}" if it.get("badge") else ""
    lines = [f"{'📺' if is_tv else '🎬'} <b>{i}.</b> {name} ({year}) <a href=\"{html.escape(href)}\">🔗</a>{badge}",
             " · ".join(x for x in (esc(genres), length) if x) + adult,
             " · ".join(rating)]
    if cast:
        lines.append(f"<i>🎭 {esc(cast)}</i>")
    prov, plink = providers(d)
    if prov:
        names_ = ", ".join(n for n, _ in prov[:4])
        lines.append(f'📺 <a href="{html.escape(plink)}">{esc(names_)}</a>' if plink else f"📺 {esc(names_)}")
    if ov:
        lines.append(f"📝 {esc(ov)}")
    tr = trailer(d.get("videos"))
    if tr:
        lines.append(f'▶️ <a href="{tr}">Трейлер</a>')
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


KINO_GENRES = {  # код: (назва, TMDB жанр фільмів або None)
    "mix": ("Мікс", None), "drama": ("Драма", 18), "thriller": ("Трилер", 53), "comedy": ("Комедія", 35),
    "horror": ("Жахи", 27), "scifi": ("Фантастика", 878), "romance": ("Мелодрама", 10749),
    "series": ("Серіали", None), "ua": ("Українське кіно", None), "now": ("Зараз у кінотеатрах", None),
    "gems": ("Недооцінені фільми", None),
    "ser_best": ("Серіали · найкращі", None), "ser_gems": ("Серіали · недооцінені", None), "ser_hot": ("Серіали · вистрілили", None),
    "ser_new": ("Серіали · нові", None), "ser_crime": ("Серіали · кримінал", None), "ser_comedy": ("Серіали · комедії", None),
    "ser_drama": ("Серіали · драми", None), "ser_scifi": ("Серіали · фантастика", None), "ser_mystery": ("Серіали · детективи", None)}


def taste_update(st: dict, likes: list, dislikes: list) -> None:
    """👍/👎 з меню: запам'ятовуємо жанри вподобаних і невподобаних фільмів."""
    t = st.setdefault("taste", {"like": {}, "dislike": {}, "keys": {}})
    for src, bucket in ((likes, "like"), (dislikes, "dislike")):
        for key in src:
            if t["keys"].get(key) == bucket:
                continue
            try:
                d = tmdb(f"/{'movie' if key[0] == 'm' else 'tv'}/{key[1:]}", language="uk-UA")
            except Exception:
                continue
            t["keys"][key] = bucket
            for g in d.get("genres", []):
                if g.get("id"):
                    t[bucket][str(g["id"])] = t[bucket].get(str(g["id"]), 0) + 1


def taste_genres(st: dict) -> tuple[int | None, list[int]]:
    """Улюблений жанр (для «❤️ за вашим смаком») і жанри, яких краще уникати."""
    t = st.get("taste") or {}
    like, dis = t.get("like", {}), t.get("dislike", {})
    fav = max(like, key=like.get) if like else None
    avoid = [int(g) for g, n in dis.items() if n >= 2 and like.get(g, 0) == 0]
    return (int(fav) if fav else None), avoid


def build_now_playing(st: dict) -> tuple[str, dict] | None:
    """🎬 Зараз у кінотеатрах України."""
    try:
        res = tmdb("/movie/now_playing", language="uk-UA", region="UA").get("results", [])
    except Exception as e:
        print(f"TMDB now_playing: {e}")
        return None
    items = []
    for c in sorted(res, key=lambda x: x.get("popularity", 0), reverse=True)[:10]:
        try:
            d = kino_details("movie", c["id"])
        except Exception:
            continue
        imdb, rt, mc = omdb_full((d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id"))
        items.append({"key": f"m{c['id']}", "kind": "movie", "d": d, "imdb": imdb, "rt": rt, "mc": mc})
    return finish_kino(st, items, "🎬 <b>ЗАРАЗ У КІНОТЕАТРАХ</b>", mark_seen=False) if items else None


def build_kino(st: dict, title: str = "🍿 <b>ПІДБІРКА КІНО</b>", genre: str = "mix") -> tuple[str, dict] | None:
    """10 позицій: ~80% — за останні 10 років. genre: mix | drama | thriller | … | series | ua | now."""
    if not TMDB_KEY:
        print("TMDB_KEY не задано — кіно пропущено")
        return None
    if genre == "now":
        return build_now_playing(st)
    seen = set(st.get("kino_seen", []))
    y = datetime.now(TZ).year
    recent, old_until = f"{y - 10}-01-01", f"{y - 11}-12-31"
    fav, avoid = taste_genres(st)
    no_g = {"without_genres": "16,10751,99" + "".join(f",{g}" for g in avoid)} if avoid else {}
    label, gid = KINO_GENRES.get(genre, ("Мікс", None))
    if genre != "mix":
        title = f"🍿 <b>ПІДБІРКА КІНО · {label.upper()}</b>"
    if genre == "series":
        items = fill("tv", 10, seen, recent, old_share=2)
    elif genre == "ua":
        ua = {"with_origin_country": "UA"}
        items = fill("movie", 6, seen, "2010-01-01", extra=ua, relaxed=True) + fill("tv", 4, seen, "2010-01-01", extra=ua, relaxed=True)
        if len(items) < 10:
            items += fill("movie", 10 - len(items), seen, "2000-01-01", extra=ua, relaxed=True)
    elif gid:
        items = fill("movie", 10, seen, recent, extra={"with_genres": str(gid)}, old_share=2)
    else:
        now_ = datetime.now(TZ)
        fest = pick_from_pool(wd_festivals(st, now_), 2, seen, since=recent)          # 🏆 1–2 фестивальні
        gems = pick_from_pool(trakt_gems(st, now_), 1, seen)                           # 💎 1 прихована перлина
        mine = []
        if fav:                                                                        # ❤️ 1–2 за вашим смаком
            mine = pick_titles("movie", 2, seen, since=recent, extra={"with_genres": str(fav), **no_g}, pages=1)
            for m in mine:
                m["badge"] = "❤️ за вашим смаком"
        n_recent = len(fest) + len(mine) + sum(1 for g_ in gems if (g_["d"].get("release_date") or "") >= recent)
        n_old = len(gems) - sum(1 for g_ in gems if (g_["d"].get("release_date") or "") >= recent)
        movies = fest + gems + mine
        movies += fill("movie", max(0, 7 - len(movies)), seen, recent, extra=no_g, old_share=max(0, 1 - n_old))
        tvs = fill("tv", 3, seen, recent, old_share=1)
        items = movies + tvs
        if len(items) < 10:                                                            # добираємо до 10
            items += fill("movie", 10 - len(items), seen, "2000-01-01", extra=no_g, relaxed=True)
    print(f"Кіно ({genre}): зібрано {len(items)} позицій")
    if len(items) < 3:
        return None
    return finish_kino(st, items[:10], title)


# ---------- 🍿 Кіно: спільні пули кандидатів → кожен отримує свої 10 (особистий смак у Cloudflare) ----------
KP_TITLES = {"gems": "💎 <b>КІНО · НЕДООЦІНЕНІ ПЕРЛИНИ</b>", "ser_best": "📺 <b>СЕРІАЛИ · НАЙКРАЩІ ЗА ГЛЯДАЧАМИ</b>", "ser_gems": "📺 <b>СЕРІАЛИ · НЕДООЦІНЕНІ ПЕРЛИНИ</b>",
             "ser_hot": "📺 <b>СЕРІАЛИ · ВИСТРІЛИЛИ ЗАРАЗ</b>", "ser_new": "📺 <b>СЕРІАЛИ · НОВІ (2 РОКИ)</b>",
             "mix": "🍿 <b>ПІДБІРКА КІНО</b>", "series": "🍿 <b>ПІДБІРКА · СЕРІАЛИ</b>", "ua": "🍿 <b>ПІДБІРКА · УКРАЇНСЬКЕ КІНО</b>",
             "now": "🎬 <b>ЗАРАЗ У КІНОТЕАТРАХ</b>"}


PACE_FAST = {"plot twist", "twist ending", "suspense", "mystery", "heist", "chase", "investigation", "whodunit", "conspiracy", "survival",
             "cat and mouse", "race against time", "serial killer", "psychological thriller", "dark comedy", "black comedy", "time loop",
             "escape", "revenge", "detective", "hostage", "kidnapping", "manhunt", "parody", "satire", "witty", "fast paced"}
PACE_SLOW = {"slow burn", "slow cinema", "art house", "arthouse", "contemplative", "meditative", "minimalism", "experimental film", "melancholy"}


def pace_score(it: dict) -> float:
    """«Не нудно»: динамічний сюжет (+), «повільне кіно» (−), довгі фільми з не надто високою оцінкою (−); ставка на глядачів."""
    d = it.get("d") or {}
    kw = {str(k.get("name", "")).lower() for k in ((d.get("keywords") or {}).get("keywords") or (d.get("keywords") or {}).get("results") or [])}
    sc = 4 * min(3, len(kw & PACE_FAST)) - 8 * len(kw & PACE_SLOW)
    rt_ = d.get("runtime") or 0
    if rt_ > 150 and (it.get("imdb") or 0) < 8:
        sc -= 10
    return sc


def series_candidates(genre: str) -> list[dict]:
    """📺 Серіали: найкращі, недооцінені, «вистрілили», нові, за жанрами — з розширенням, якщо суворий фільтр дав мало."""
    seen, y = set(), datetime.now(TZ).year
    G = {"ser_crime": 80, "ser_comedy": 35, "ser_drama": 18, "ser_scifi": 10765, "ser_mystery": 9648}
    if genre == "ser_hot":                            # «вистрілили»: у тренді цього тижня, будь-якого року, з високою оцінкою
        out = []
        try:
            res = [c for c in tmdb("/trending/tv/week", language="uk-UA").get("results", []) if (c.get("vote_average") or 0) >= 7.2 and (c.get("vote_count") or 0) >= 50]
        except Exception:
            res = []
        for c in res[:20]:
            try:
                d = kino_details("tv", c["id"])
            except Exception:
                continue
            imdb, rt, mc = omdb_full((d.get("external_ids") or {}).get("imdb_id"))
            out.append({"key": f"t{c['id']}", "kind": "tv", "d": d, "imdb": imdb, "rt": rt, "mc": mc, "lvl": 0})
        items = out
    elif genre == "ser_gems":                         # недооцінені: висока оцінка при невеликій кількості голосів
        items = fill("tv", 25, seen, "2000-01-01", extra={"vote_count.lte": 2500})
    elif genre == "ser_new":
        items = fill("tv", 25, seen, f"{y - 2}-01-01")
    elif genre in G:
        items = fill("tv", 25, seen, "2000-01-01", extra={"with_genres": str(G[genre])})
    else:                                             # ser_best — найкращі за глядачами з 2000-го
        items = fill("tv", 25, seen, "2000-01-01")
    if len(items) < 10:                               # мало — розширюємо фільтр (жанр зберігаємо), щоб підбірка набралась
        ext_ = {"with_genres": str(G[genre])} if genre in G else None
        since_ = f"{y - 4}-01-01" if genre == "ser_new" else "1995-01-01"
        more_ = fill("tv", 25 - len(items), seen, since_, extra=ext_, relaxed=True)
        for m_ in more_:
            m_["lvl"] = max(m_.get("lvl", 0), 3)
        items += more_
    return items


def kino_candidates(st: dict, genre: str) -> list[dict]:
    """~25 кандидатів розділу (ті самі фільтри якості, що й у підбірках)."""
    seen = set()                                      # «бачили» — у кожного свої (Cloudflare), тут не відсікаємо
    y = datetime.now(TZ).year
    recent = f"{y - 10}-01-01"
    if genre == "now":
        try:
            res = tmdb("/movie/now_playing", language="uk-UA", region="UA").get("results", [])
        except Exception:
            return []
        out = []
        for c in sorted(res, key=lambda x: x.get("popularity", 0), reverse=True)[:20]:
            try:
                d = kino_details("movie", c["id"])
            except Exception:
                continue
            imdb, rt, mc = omdb_full((d.get("external_ids") or {}).get("imdb_id") or d.get("imdb_id"))
            out.append({"key": f"m{c['id']}", "kind": "movie", "d": d, "imdb": imdb, "rt": rt, "mc": mc})
        return out
    if genre.startswith("ser_"):
        return series_candidates(genre)
    if genre == "gems":                               # 💎 недооцінені фільми: висока оцінка глядачів, мало голосів, з 2000-го
        items = fill("movie", 25, seen, "2000-01-01", extra={"vote_count.lte": 3000})
        if len(items) < 10:
            more_ = fill("movie", 25 - len(items), seen, "1990-01-01", extra={"vote_count.lte": 6000}, relaxed=True)
            for m_ in more_:
                m_["lvl"] = max(m_.get("lvl", 0), 3)
            items += more_
        return items
    label, gid = KINO_GENRES.get(genre, ("Мікс", None))
    if genre == "series":
        return fill("tv", 25, seen, recent, old_share=5)
    if genre == "ua":
        ua = {"with_origin_country": "UA"}
        return fill("movie", 15, seen, "2010-01-01", extra=ua, relaxed=True) + fill("tv", 10, seen, "2010-01-01", extra=ua, relaxed=True)
    if gid:
        items = fill("movie", 25, seen, recent, extra={"with_genres": str(gid)}, old_share=5)
        if len(items) < 10:                           # суворий фільтр дав мало — розширюємо
            more_ = fill("movie", 25 - len(items), seen, "1990-01-01", extra={"with_genres": str(gid)}, relaxed=True)
            for m_ in more_:
                m_["lvl"] = max(m_.get("lvl", 0), 3)
            items += more_
        return items
    now_ = datetime.now(TZ)
    return (pick_from_pool(wd_festivals(st, now_), 3, seen, since=recent) + pick_from_pool(trakt_gems(st, now_), 2, seen)
            + fill("movie", 14, seen, recent, old_share=3) + fill("tv", 6, seen, recent, old_share=1))


def kino_pool_refresh(st: dict, now: datetime) -> None:
    """По одному розділу за запуск, кожен — раз на 12 год; результат — у Cloudflare (меню збирає 10 під кожного)."""
    if not (TMDB_KEY and WORKER_MODE):
        return
    at = st.setdefault("kp_at", {})
    secs = sorted(KINO_GENRES, key=lambda k: at.get(k, ""))
    sec = next((k for k in secs if not at.get(k) or now - datetime.fromisoformat(at[k]) > timedelta(hours=12)), None)
    if not sec:
        return
    items = kino_candidates(st, sec)
    if len(items) < 5:
        at[sec] = now.isoformat()
        return
    review_summaries(items)
    out = []
    for it in items:
        it["page"] = kino_page(st, it)
        d = it["d"]
        score = (it.get("imdb") or (d.get("vote_average") or 0)) * 10 + (it.get("rt") or 0) * 0.1 + (it.get("mc") or 0) * 0.05 + pace_score(it)
        if sec in ("ser_gems", "gems"):
            score += max(0, 8 - (d.get("vote_count") or 0) / 400)    # недооцінені — менше голосів = вище
        txt_ = kino_item(0, it, 220).replace("<b>0. ", "<b>{N}. ", 1) + ("\n<i>· розширений відбір</i>" if it.get("lvl", 0) >= 2 else "")
        dr_ = next((c for c in (d.get("credits") or {}).get("crew", []) if c.get("job") == "Director"), None) or next(iter(d.get("created_by") or []), None)
        out.append({"k": it["key"], "g": [g.get("id") for g in d.get("genres", []) if g.get("id")], "sc": round(score, 1), "txt": txt_,
                    **({"dr": dr_["id"]} if dr_ and dr_.get("id") else {})})   # 🎬 режисер / творець — для кнопки «у мої»
        if d.get("poster_path"):                          # 🍿💞 для Кіномэтчу — вже відібрані «не нудні»
            st.setdefault("km_pick", {})[it["key"]] = {"title": d.get("title") or d.get("name"), "year": (d.get("release_date") or d.get("first_air_date") or "")[:4],
                "rating": round(it.get("imdb") or d.get("vote_average") or 0, 1), "genres": [g.get("name") for g in d.get("genres", [])][:3],
                "g": [g.get("id") for g in d.get("genres", []) if g.get("id")][:4], "ov": (d.get("overview") or "")[:220], "poster": f"https://image.tmdb.org/t/p/w500{d['poster_path']}"}
    title = KP_TITLES.get(sec) or f"🍿 <b>ПІДБІРКА КІНО · {KINO_GENRES[sec][0].upper()}</b>"
    try:
        http_json(f"{SYNC_URL}/kpush?key={urllib.parse.quote(SYNC_KEY)}", {"sec": sec, "title": title, "items": out})
        at[sec] = now.isoformat()
        print(f"Кіно: пул «{sec}» — {len(out)} кандидатів")
    except Exception as e:
        print(f"Кіно, пул {sec}: {err_text(e)[:120]}")


def finish_kino(st: dict, items: list, title: str, mark_seen: bool = True) -> tuple[str, dict]:
    review_summaries(items)                           # «Що кажуть глядачі» (Gemini, 1 запит)
    for it in items:                                  # окреме вікно з великим постером і кадрами
        it["page"] = kino_page(st, it)
    if mark_seen:
        st["kino_seen"] = (st.get("kino_seen", []) + [x["key"] for x in items])[-600:]
    head = f"{title}\n" + KINO_HINT + "<i>Натисніть на назву — відкриється постер, кадри й опис</i>"
    def _dir_id(it_):                                 # 🎬 режисер (або творець серіалу) — для кнопки «➕ Режисер»
        d_ = it_.get("d") or {}
        c_ = next((c for c in (d_.get("credits") or {}).get("crew", []) if c.get("job") == "Director"), None) or next(iter(d_.get("created_by") or []), None)
        return f"|{c_['id']}" if c_ and c_.get("id") else ""
    parts = [head] + [kino_item(i, it, 220) + f"\n§KN:{it['key']}{_dir_id(it)}" for i, it in enumerate(items, 1)]
    return SPLIT.join(parts), None                   # кожен фільм — окреме повідомлення з кнопками 👍 👎 👀


# ---------- «Для пари» (Gemini + Google News RSS) ----------
# (ключ, тема для Gemini, сцена для ІІ-картинки, запит для GIPHY)
PARA_THEMES = [
    ("поза", "одна нова поза: назва, як у неї увійти, чим вона приємна обом і як зробити її комфортною",
     "a loving couple in a tender embrace, silhouettes against warm window light", "romantic couple"),
    ("іграшки", "одна інтимна іграшка чи девайс: що це, як використовувати вдвох, на що звернути увагу при виборі",
     "a playful couple laughing on a bed with pillows, cozy evening", "couple laughing"),
    ("техніка", "техніка пестощів руками: ритм, тиск, темп — як довести партнера до задоволення",
     "two hands intertwined on silk sheets, soft warm light", "love"),
    ("поза", "ще одна нова поза для глибшої близькості: як увійти в неї і що врахувати",
     "a couple cuddling closely under a blanket, cozy evening, silhouettes", "cuddle"),
    ("прелюдія", "як зробити прелюдію довшою і яскравішою: конкретні прийоми",
     "a couple slowly dancing close together in a dim cozy room", "couple dancing"),
    ("техніка", "техніка поцілунків і пестощів губами, які заводять",
     "a couple about to kiss, close-up silhouettes, warm golden light", "romantic kiss"),
    ("іграшки", "вібратор чи інший девайс для пари: як урізноманітнити ним секс",
     "a silk blindfold and a single red rose on white sheets, artistic still life", "flirting"),
    ("масаж", "чуттєвий масаж, що переходить у пестощі: техніка, олія, послідовність",
     "a relaxing couples massage with candles and towels, spa mood", "couple massage"),
    ("поза", "поза для неспішного ранкового сексу: як зробити її найприємнішою",
     "a couple cuddling under a blanket, peaceful morning light", "cuddle"),
    ("гра", "легка рольова або тактильна гра з пов'язкою, кубиками чи льодом",
     "a silk blindfold and a single red rose on white sheets, artistic still life", "flirting"),
    ("техніка", "темп і ритм: як продовжити задоволення і досягти яскравішого оргазму",
     "two hands intertwined on silk sheets, soft warm light", "love"),
    ("атмосфера", "як створити атмосферу: світло, музика, білизна, мастило",
     "a cozy bedroom with candles and soft warm light, romantic mood", "romantic candles"),
]
PARA_FALLBACK = [
    ("Повільний вечір", "• Домовтеся, що сьогодні нікуди не поспішаєте\n• Почніть з 10 хвилин масажу плечей і спини\n"
     "• Говоріть одне одному, що подобається — це заводить більше, ніж здається"),
    ("Побачення без телефонів", "• Вимкніть сповіщення на весь вечір\n• Приготуйте разом щось просте й смачне\n"
     "• Завершіть вечір ванною чи душем удвох"),
    ("Гра «три бажання»", "• Кожен по черзі називає одне маленьке бажання на вечір\n• Без оцінок і без тиску — "
     "лише те, що комфортно обом\n• Наступного разу міняйтеся ролями"),
    ("Масаж зі свічками", "• Приглушене світло, тепла олія, спокійна музика\n• Повільні рухи від плечей до стоп\n"
     "• Питайте, де приємніше, — і слухайте відповідь"),
    ("Відверта розмова", "• Оберіть спокійний момент, не перед сном після важкого дня\n• Почніть з того, що вам "
     "найбільше подобається у вашій близькості\n• Запитайте, що партнер хотів би спробувати"),
    ("Нове місце", "• Змініть звичну кімнату чи обстановку — навіть перестановка додає новизни\n"
     "• Подбайте про затишок: плед, подушки, приглушене світло"),
    ("Ранкова ніжність", "• Прокиньтеся на 20 хвилин раніше\n• Без поспіху: обійми, поцілунки, кава в ліжко\n"
     "• Чудовий спосіб почати вихідний день"),
    ("Зав'язані очі", "• Легка пов'язка посилює інші відчуття\n• Чергуйте ніжні дотики, тепло дихання, шовк\n"
     "• Домовтеся про стоп-слово і вчасно знімайте пов'язку"),
]


GEMINI_BLOCK: dict = {}                               # {модель: до якого часу не використовувати}
# 🧮 Бюджет Gemini на добу для «ненажерливих» збірок: щоб іграшки й подібне не з'їдали денний ліміт до того,
#    як свої матеріали зберуть 18+ (статті, каталог поз), Секс-освіта, English тощо. Доба — від скидання ліміту (~10:00 Київ).
GEM_CAP = {"toys_build": 5, "toys_news": 3, "toy_catalog_build": 3, "toys_verify": 2, "aroma_monthly": 5, "sizes_build": 3, "ideas_build": 6, "quiz_refresh": 3, "kino_pool_refresh": 30}   # 12.12: безкоштовний ліміт малий — лишаємо запас освіті 18+ і перекладам   # 30.12: пули кіно — до 30 вдалих і 90 спроб за добу (29.12 було 103 спроби, 33 вдалі)
GEM_LITE = {"gemini-flash-lite-latest"}               # легкі моделі: більша квота, ніж 20 запитів/добу в основних
GEM_MID = {"ideas_build"}
GEM_LOW = {"kino_pool_refresh", "sizes_build", "quiz_refresh", "toys_build", "toys_news", "toy_catalog_build",
           "toys_verify", "aroma_monthly", "recipes_refresh", "review_summaries"}   # 15.12: основні моделі мають лише 20 запитів/добу
                                                      # на ключ (e429: RequestsPerDayPerProjectPerModel-FreeTier, quotaValue 20) —
                                                      # бережемо їх для Секс-освіти, перекладів, статей; другорядне — на flash-lite/Gemma
GEM_TIME: dict = {}                                   # задача → секунд очікування Gemini в цьому запуску
GEM_USED: dict = {}                                   # {"day": "YYYY-MM-DD", "n": {збірка: викликів}}
CUR_JOB: list = []                                    # стек поточних збірок (_bj_wrap)


def _gem_day() -> str:
    n = datetime.now(TZ)
    return (n - timedelta(hours=10, minutes=5)).strftime("%Y-%m-%d")   # доба ліміту Google: з ~10:05 до ~10:05


def gemini(*a, **k) -> str | None:
    """Обгортка: рахує, скільки задача чекала Gemini за запуск (ліміт ~150 с — див. _gemini_core)."""
    job = (CUR_JOB[-1] if CUR_JOB else "") or "?"
    t0 = _time.time()
    try:
        return _gemini_core(*a, **k)
    finally:
        GEM_TIME[job] = GEM_TIME.get(job, 0) + (_time.time() - t0)


def _gemini_core(prompt: str, json_mode: bool = False, relaxed: bool = False, max_tokens: int = 800, search: bool = False) -> str | None:
    keys = [k for k in dict.fromkeys([GEMINI_KEY_BG, GEMINI_KEY]) if k]
    if not keys:
        return None
    job = CUR_JOB[-1] if CUR_JOB else ""
    if GEM_USED.get("day") != _gem_day():
        GEM_USED.clear(); GEM_USED.update({"day": _gem_day(), "n": {}, "req": {}, "ok": {}})
    if job in GEM_CAP:                                   # 🧮 денний бюджет збірки — рахуємо лише вдалі відповіді (невдалі спроби на перевантажених моделях не з'їдають бюджет)
        used = sum(v for k_, v in (GEM_USED.get("ok") or {}).items() if k_.split("|")[0] == job)
        tries = GEM_USED.setdefault("t", {}); tries[job] = tries.get(job, 0) + 1
        if used >= GEM_CAP[job] or tries[job] > 3 * GEM_CAP[job]:          # 18.12: і не більше 3× спроб (невдачі теж мають межу)
            if not GEM_USED.setdefault("n", {}).get(job):
                print(f"🧮 Gemini: бюджет «{job}» на добу ({GEM_CAP[job]}) вичерпано — решта ліміту для 18+, освіти й інших")
                GEM_USED["n"][job] = 1
            return None
    cfg = {"temperature": 0.7 if json_mode else 1.0, "maxOutputTokens": max(max_tokens, 1500) + 2500,
           "thinkingConfig": {"thinkingLevel": "low"}}      # «думати» коротко, щоб текст не обрізався
    if json_mode:
        cfg["responseMimeType"] = "application/json"
    body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}
    if search and not GEM_USED.get("nosearch"):  # 🔎 пошук Google (свіжі тренди); з JSON-режимом не сумісний — JSON просимо в тексті
        body["tools"] = [{"google_search": {}}]
        cfg.pop("responseMimeType", None)
    if relaxed:                                  # відверті, але не порнографічні обговорення не блокувати
        body["safetySettings"] = [{"category": c, "threshold": "BLOCK_ONLY_HIGH"} for c in (
            "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_DANGEROUS_CONTENT")]
    blocked = GEMINI_BLOCK
    if GEM_TIME.get(job or "?", 0) > 140:       # ⏱ 14.12: ПП-страви робили кілька викликів по ~2 хв → разом 5+ хв і сторож.
        print(f"⏱ Gemini: задача «{job or '?'}» вже чекала ШІ {GEM_TIME[job or '?']:.0f} с за запуск — решту відкладено")
        return None                              #    Тепер на задачу — не більше ~150 с очікування ШІ за запуск.
    g_empty = 0
    g_t0 = _time.time()                          # ⏱ 13.12: один виклик (Gemma × 2 ключі × 3 спроби по 90 с) з'їв 384 с запуску
    g_dl = min(150, max(30, 560 - (g_t0 - RUN_T0) - 120), max(20, 170 - GEM_TIME.get(job or "?", 0)))   #    → загальний дедлайн на виклик, з запасом на збереження запуску
    models = GEMINI_MODELS
    if job in GEM_MID:                                   # 18.12: Ідеї — одна основна модель + lite/Gemma; 3.8-flash і hydrogen бережемо для 18+ освіти й перекладів
        models = [m_ for m_ in GEMINI_MODELS if m_ == "gemini-flash-latest" or m_ in GEM_LITE or m_.startswith("gemma")] or models
    if job in GEM_LOW and any(m_ in GEM_LITE or m_.startswith("gemma") for m_ in GEMINI_MODELS):
        models = [m_ for m_ in GEMINI_MODELS if m_ in GEM_LITE or m_.startswith("gemma")]   # 💡 другорядне — лише легкі моделі
    for gkey, model in [(k_, m_) for k_ in keys for m_ in models]:   # фоновий ключ → основний; у кожного — свої моделі й ліміти
        bk = f"{gkey[-6:]}:{model}"
        if blocked.get(bk, "") > datetime.now(TZ).isoformat():
            continue                                 # денний ліміт моделі на цьому ключі вичерпано
        if model.startswith("gemma"):
            cfg.pop("thinkingConfig", None)          # Gemma не підтримує «думання» — одразу без параметра (без зайвої 400)
        for attempt in range(3):                 # перевантаження (503/429) або модель без «думання» — ще спроба
            if _time.time() - g_t0 > g_dl:
                print(f"⏱ Gemini: дедлайн {g_dl:.0f} с на виклик вичерпано ({job or '?'}) — пропуск, спробуємо наступного запуску")
                return None
            try:
                rq_ = GEM_USED.setdefault("req", {}); rq_[job or "?"] = rq_.get(job or "?", 0) + 1   # 🧪 хто скільки запитів шле (для монітора)
                r = http_json(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                              f"?key={urllib.parse.quote(gkey)}", body,
                              timeout=int(max(10, min(90 if model.startswith("gemma") else 45, g_dl - (_time.time() - g_t0) - 15))))   # Gemma 31B відповідає повільно — 30 с замало (09.12: «read operation timed out»)
                cand = (r.get("candidates") or [{}])[0]
                parts = (cand.get("content") or {}).get("parts") or []
                text = "".join(p_.get("text", "") for p_ in parts if not p_.get("thought")).strip()
                if text and cand.get("finishReason") == "MAX_TOKENS" and not json_mode:
                    lines = text.splitlines()        # обрізано — до останнього завершеного рядка
                    if len(lines) > 2 and not re.search(r"[.!?…»)]$", lines[-1].strip()):
                        text = "\n".join(lines[:-1])
                if text:
                    GEM_STATE["gr"] = len(((cand.get("groundingMetadata") or {}).get("groundingChunks")) or [])   # скільки джерел знайшов пошук
                    if json_mode and not cfg.get("responseMimeType"):
                        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
                    ok_ = GEM_USED.setdefault("ok", {}); ok_[f"{job or '?'}|{model}"] = ok_.get(f"{job or '?'}|{model}", 0) + 1
                    GEM_STATE["src"] = ("Gemma" if model.startswith("gemma") else "Gemini") + (" (фоновий ключ)" if gkey == GEMINI_KEY_BG and GEMINI_KEY_BG != GEMINI_KEY else "")
                    return text
                print(f"Gemini {model}: порожня відповідь ({(r.get('candidates') or [{}])[0].get('finishReason')})")
                GEM_USED["err"] = ((GEM_USED.get("err") or []) + [f"{job}|{model}: empty {(r.get('candidates') or [{}])[0].get('finishReason')}"])[-6:]
                g_empty += 1
                if g_empty >= 2:                      # 14.12: «Вікторина» обрізалась на кожній моделі й за 2 год спалила денну квоту всіх 8
                    print("⏱ Gemini: 2 порожні/обрізані відповіді поспіль — не перебираю решту моделей")
                    return None
                break
            except urllib.error.HTTPError as e:
                msg = err_text(e, 3000)                   # повністю: тип ліміту (PerMinute / PerDay) — у кінці відповіді Google
                print(f"Gemini {model}: {msg[:200]}")
                if e.code != 429:
                    GEM_USED["err"] = ((GEM_USED.get("err") or []) + [f"{job}|{model}: {e.code} {re.sub(r'\s+', ' ', msg)[:110]}"])[-6:]
                if e.code == 429 and "tools" in body:  # 18.12: безкоштовний тариф не дає пошук Google для Gemini 3+ → 429 «quota»; це не ліміт моделі
                    body.pop("tools"); GEM_USED["nosearch"] = 1
                    _q = GEM_USED.setdefault("q429", {}); _q[bk] = max(0, _q.get(bk, 0) - 1)
                    continue
                if e.code == 400 and "tools" in body and re.search(r"tool|search|ground", msg, re.I):
                    body.pop("tools")                 # модель/ключ без пошуку Google — повторюємо без нього
                    continue
                if e.code == 400 and cfg.get("responseMimeType") and re.search(r"json|mime", msg, re.I):
                    cfg.pop("responseMimeType")       # модель без JSON-режиму (Gemma) — просимо JSON у тексті
                    body["contents"][0]["parts"][0]["text"] = prompt + "\n\nВідповідь — ЛИШЕ валідний JSON без пояснень і без ```."
                    continue
                if e.code == 400 and "think" in msg.lower() and "thinkingConfig" in cfg:
                    cfg.pop("thinkingConfig")         # модель без «думання» — повторюємо без параметра
                    continue
                if e.code == 429 and "quota" in msg.lower() and re.search(r"per_?minute|perminute", msg, re.I) and not re.search(r"per_?day|perday", msg, re.I):
                    if attempt == 0:                  # ліміт за ХВИЛИНУ (у Gemma ~15/хв) — це не денний: чекаємо й пробуємо ще раз
                        _time.sleep(20)
                        continue
                    blocked[bk] = (datetime.now(TZ) + timedelta(minutes=2)).isoformat()   # пауза 2 хв, а не до ранку
                    break
                if e.code == 429:                         # 🧪 текст 429 — для діагностики (останні 5)
                    _qid = re.findall(r'"quotaId":\s*"([^"]+)"', msg)
                    GEM_USED["e429"] = ((GEM_USED.get("e429") or []) + [f"{model}: {','.join(_qid) or re.sub(r'\s+', ' ', msg)[-300:]}"])[-5:]
                _q = GEM_USED.setdefault("q429", {}); _q[bk] = _q.get(bk, 0) + (e.code == 429)
                if e.code == 429 and not re.search(r"per_?day|perday|daily", msg, re.I) and _q[bk] < 2:   # 18.12: другий 429 за добу — вважаємо денним лімітом
                    blocked[bk] = (datetime.now(TZ) + timedelta(minutes=30)).isoformat()   # 15.12: 429 без «PerDay» (перевантаження/
                    break                                 #   загальне «resource exhausted») блокував модель до ранку → увесь Gemini падав до обіду
                if e.code == 429 and ("quota" in msg.lower() or _q[bk] >= 2):  # ліміт на добу — не чіпаємо до ~10:00 (Київ)
                    nxt = datetime.now(TZ).replace(hour=10, minute=5, second=0, microsecond=0)
                    if nxt <= datetime.now(TZ):
                        nxt += timedelta(days=1)
                    blocked[bk] = nxt.isoformat()
                    break
                if e.code in (429, 500, 503) and attempt == 0:
                    _time.sleep(3)
                    continue
                break
            except Exception as e:
                print(f"Gemini {model}: {err_text(e)[:200]}")
                GEM_USED["err"] = ((GEM_USED.get("err") or []) + [f"{job}|{model}: {err_text(e)[:120]}"])[-6:]   # 17.12: діагностика (Gemma не підхоплює)
                break
    GEM_STATE["err"] = "денний ліміт Gemini" if any(v > datetime.now(TZ).isoformat() for v in blocked.values()) else "Gemini не відповів"
    if WORKER_MODE:                                   # запасна модель (Cloudflare Workers AI через воркер)
        try:
            r = http_json(f"{SYNC_URL}/txt?key={urllib.parse.quote(SYNC_KEY)}",
                          {"prompt": prompt + ("\n\nВідповідь — ЛИШЕ валідний JSON без пояснень." if json_mode else ""), "json": json_mode, "max": min(max_tokens + 500, 3000)})
            t_ = str((r or {}).get("text") or "").strip()
            if t_:
                GEM_STATE["src"] = "запасна модель"
                return t_
        except Exception as e:
            print(f"Запасна модель: {err_text(e)[:120]}")
    return None


GEM_STATE: dict = {}


def json_loose(raw: str | None) -> dict:
    """JSON із відповіді ШІ, навіть якщо навколо є текст або ```-блоки."""
    if not raw:
        return {}
    t = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    for cand in (t, t[t.find("{"): t.rfind("}") + 1] if "{" in t else ""):
        try:
            v = json.loads(cand)
            return v if isinstance(v, dict) else {"items": v} if isinstance(v, list) else {}
        except Exception:
            continue
    return {}


def para_news(st: dict, now: datetime, limit: int = 3) -> list[tuple[str, str]]:
    """Свіжі статті за тиждень з Google News (українські сайти)."""
    import xml.etree.ElementTree as ET
    seen = set(st.get("para_links", []))
    items = []
    for q in ("поради для пари стосунки", "секс поради пара", "інтимні стосунки подружжя"):
        url = ("https://news.google.com/rss/search?" + urllib.parse.urlencode(
            {"q": f"{q} when:7d", "hl": "uk", "gl": "UA", "ceid": "UA:uk"}))
        try:
            root = ET.fromstring(http_text(url))
        except Exception as e:
            print(f"Google News: {e}")
            continue
        for it in root.iter("item"):
            link, title = it.findtext("link") or "", (it.findtext("title") or "").strip()
            if link and title and link not in seen:
                items.append((title, link))
                seen.add(link)
    random.shuffle(items)
    out = items[:limit]
    st["para_links"] = (st.get("para_links", []) + [lk for _, lk in out])[-300:]
    return out


def resolve_url(url: str) -> str | None:
    """Справжня адреса статті (Google News перенаправляє); None — якщо не вдалося."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            final = r.geturl()
        return None if "news.google." in final else final
    except Exception:
        return None


def para_visual(st: dict, theme: tuple, news: list) -> dict | None:
    """Картинка до поради: по черзі кожен варіант, у випадковому порядку."""
    avail = (["preview"] if news else []) + (["ai"] if WORKER_MODE else []) + (["gif"] if GIPHY_KEY else [])
    bag = [x for x in st.get("para_bag", []) if x in avail] or random.sample(avail, len(avail))
    while bag:
        kind = bag.pop(0)
        try:
            if kind == "preview":
                for _, link in news:
                    real = resolve_url(link)
                    if real:
                        st["para_bag"] = bag
                        return {"type": "preview", "url": real}
            elif kind == "ai":
                scene = theme[2]
                r = http_json(f"{SYNC_URL}/img?key={urllib.parse.quote(SYNC_KEY)}", {"prompt":
                    f"{scene}, romantic tasteful artistic illustration, soft warm colors, gentle light, "
                    "fully clothed, no nudity, elegant, cinematic"})
                if r.get("image"):
                    st["para_bag"] = bag
                    return {"type": "photo", "bytes": base64.b64decode(r["image"])}
                print(f"ІІ-картинка: {r.get('error')}")
            elif kind == "gif":
                r = http_json("https://api.giphy.com/v1/gifs/search?" + urllib.parse.urlencode(
                    {"api_key": GIPHY_KEY, "q": theme[3], "limit": 25, "rating": "pg-13"}))
                data = [g for g in r.get("data", []) if (g.get("images") or {}).get("original")]
                if data:
                    o = random.choice(data)["images"]["original"]
                    st["para_bag"] = bag
                    return {"type": "animation", "url": o.get("mp4") or o.get("url")}
        except Exception as e:
            print(f"Картинка ({kind}): {err_text(e)}")
    st["para_bag"] = []
    return None


def build_para(st: dict, now: datetime, with_news: bool = True, header: str = "💞 <b>ПОРАДА 18+</b>") -> str:
    i = st.get("para_i", 0)
    th = PARA_THEMES[i % len(PARA_THEMES)]
    theme = th[1]
    st["para_i"] = i + 1
    recent = st.get("para_titles", [])[-30:]
    prompt = (
        "Ти — сексолог і консультант зі стосунків для дорослої подружньої пари (чоловік і дружина). "
        f"Напиши одну практичну пораду на тему: {theme}. "
        "Формат: перший рядок — короткий заголовок до 6 слів без лапок; далі 3–5 пунктів, кожен з нового "
        "рядка й починається з «• ». Тон теплий, відвертий, але без вульгарності; можна про техніку, проте "
        "без анатомічних подробиць; наголос на згоді, комфорті та довірі обох. Мова — українська. "
        "Без Markdown, без зірочок і решіток. "
        + (f"Не повторюй ці теми: {'; '.join(recent)}." if recent else ""))
    text = gemini(prompt) or worker_text(prompt)       # Gemini, а якщо недоступний — модель Cloudflare
    if text:
        text = re.sub(r"[*#_`]+", "", text).strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        title, body = lines[0][:80], "\n".join(lines[1:])
    else:                                          # без ключа чи при відмові моделі — вбудована база
        j = st.get("para_fb", 0)
        title, body = PARA_FALLBACK[j % len(PARA_FALLBACK)]
        st["para_fb"] = j + 1
    st["para_titles"] = (recent + [title])[-30:]
    msg = (f"{header}\n"
           f"<blockquote><b>{esc(title)}</b>\n{esc(body)}</blockquote>")
    return rich(msg, para_visual(st, th, []))         # без «топів тижня» — лише порада і картинка


def worker_text(prompt: str) -> str | None:
    """Запасна текстова модель Cloudflare Workers AI (через ваш Worker)."""
    if not WORKER_MODE:
        return None
    try:
        r = http_json(f"{SYNC_URL}/txt?key={urllib.parse.quote(SYNC_KEY)}", {"prompt": prompt})
        t = (r.get("text") or "").strip()
        return re.sub(r"[*#_`]+", "", t) or None
    except Exception as e:
        print(f"Cloudflare AI: {err_text(e)}")
        return None


# ---------- «Стаття тижня 18+»: RSS журналів (розділи Sex & Relationships) ----------
ARTICLE_FEEDS = [
    ("Cosmopolitan", "https://www.cosmopolitan.com/rss/sex-love.xml/"),
    ("Cosmopolitan", "https://www.cosmopolitan.com/rss/all.xml/"),
    ("Men's Health", "https://www.menshealth.com/rss/sex-relationships.xml/"),
    ("Men's Health", "https://www.menshealth.com/rss/all.xml/"),
    ("Women's Health", "https://www.womenshealthmag.com/rss/sex-and-love.xml/"),
    ("Women's Health", "https://www.womenshealthmag.com/rss/all.xml/"),
    ("Gottman Institute", "https://www.gottman.com/blog/feed/"),
    ("Lovehoney", "https://www.lovehoney.co.uk/blog/feed/"),
    ("Lovehoney", "https://www.lovehoney.com/blog/feed/"),
    ("WhatToy", "https://www.whattoy.co.uk/feed/"),
    ("WhatToy", "https://whattoy.co.uk/feed/"),
]
ARTICLE_WORDS = re.compile(r"\bsex|orgasm|foreplay|position|intima|libido|bedroom|kiss|desire|arous|oral|"
                           r"pleasure|couple|relationship|marriage|partner|love life|kink|toy", re.I)


def strip_html(t: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", t or "")).split())


def collect_articles(st: dict, now: datetime) -> None:
    """Раз на день: свіжі статті журналів про секс і стосунки → пул у state (для розсилки й меню)."""
    import xml.etree.ElementTree as ET
    if st.get("art_day") == now.date().isoformat():
        return
    st["art_day"] = now.date().isoformat()
    seen = set(st.get("art_seen", []))
    pool, ok_feeds = [], []
    for src, url in ARTICLE_FEEDS:
        try:
            root = ET.fromstring(http_text(url))
        except Exception as e:
            print(f"Статті: {src} {url} → {str(e)[:60]}")
            continue
        ok_feeds.append(src)
        for it in list(root.iter("item"))[:40]:
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            body = it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or it.findtext("description") or ""
            text = strip_html(body)
            if not (title and link) or link in seen or not ARTICLE_WORDS.search(title + " " + text[:300]):
                continue
            pool.append({"src": src, "title": title, "link": link, "text": text[:2500]})
    uniq = {a["link"]: a for a in pool}
    st["para_articles"] = list(uniq.values())[:15]
    print(f"Статті: працюють {sorted(set(ok_feeds))}, у пулі {len(st['para_articles'])}")


def build_article(st: dict) -> str | None:
    """«Стаття тижня 18+»: найкорисніша свіжа стаття, переказ українською, прев'ю оригіналу."""
    pool = [a for a in st.get("para_articles", []) if a["link"] not in set(st.get("art_seen", []))]
    if not pool:
        return None
    listing = [{"n": i, "title": a["title"], "source": a["src"], "text": a["text"][:1200]} for i, a in enumerate(pool[:10])]
    raw = gemini("Ти — редактор рубрики для дорослої подружньої пари. Ось свіжі статті журналів про секс і стосунки. "
                 "Обери ОДНУ найкориснішу й найцікавішу для пари (техніки, пози, близькість, бажання, дослідження) і "
                 "перекажи українською природно, по-людськи. Поверни лише JSON: {\"n\": номер, \"title\": \"заголовок "
                 "українською\", \"points\": [\"4–6 пунктів суті, кожен 1–2 речення\"], \"tip\": \"одна практична "
                 "порада для пари\"}. Без вульгарності та анатомічних подробиць.\n\n" + json.dumps(listing, ensure_ascii=False),
                 json_mode=True, relaxed=True, max_tokens=2000)
    try:
        r = json.loads(raw or "")
        a = pool[int(r["n"])]
    except Exception:
        print("Стаття: Gemini не повернув переказ")
        return None
    st["art_seen"] = (st.get("art_seen", []) + [a["link"]])[-300:]
    pts = "\n".join(f"• {esc(x)}" for x in (r.get("points") or [])[:6])
    msg = (f"📖 <b>СТАТТЯ ТИЖНЯ 18+</b> · {esc(a['src'])}\n"
           f"<blockquote><b>{esc(r.get('title'))}</b>\n{pts}</blockquote>\n"
           f"💡 {esc(r.get('tip'))}\n🔗 <a href=\"{html.escape(a['link'])}\">читати оригінал</a>")
    return rich(msg, {"type": "preview", "url": a["link"]})   # зверху — обкладинка статті


# ---------- Reddit: «Обговорення тижня 18+» (пост + 5 найкращих коментарів, переклад Gemini) ----------
def reddit_api(url: str, token: str | None = None, form: dict | None = None) -> dict:
    headers = {"User-Agent": f"python:svitlo-bot:1.0 (by /u/{REDDIT_USER})"}
    data = urllib.parse.urlencode(form).encode() if form else None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    else:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{REDDIT_ID}:{REDDIT_SECRET}".encode()).decode()
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def build_reddit(st: dict) -> str | None:
    if not (REDDIT_ID and REDDIT_SECRET and REDDIT_USER and REDDIT_PASS and GEMINI_KEY):
        return None
    try:
        tok = reddit_api("https://www.reddit.com/api/v1/access_token",
                         form={"grant_type": "password", "username": REDDIT_USER, "password": REDDIT_PASS})["access_token"]
        seen = set(st.get("reddit_seen", []))
        posts = []
        for sub in REDDIT_SUBS:
            lst = reddit_api(f"https://oauth.reddit.com/r/{sub}/top?t=week&limit=30&raw_json=1", tok)
            for ch in (lst.get("data") or {}).get("children", []):
                d = ch.get("data") or {}
                if (d.get("is_self") and not d.get("stickied") and d.get("id") not in seen
                        and len(d.get("selftext") or "") >= 200 and (d.get("num_comments") or 0) >= 15):
                    posts.append(d)
        if not posts:
            print("Reddit: немає нових постів")
            return None
        posts.sort(key=lambda d: (d.get("score") or 0) + 3 * (d.get("num_comments") or 0), reverse=True)
        post = posts[0]
        tree = reddit_api(f"https://oauth.reddit.com/r/{post['subreddit']}/comments/{post['id']}"
                          f"?sort=top&limit=30&depth=1&raw_json=1", tok)
        coms = [c["data"] for c in (tree[1]["data"]["children"] if len(tree) > 1 else [])
                if c.get("kind") == "t1" and c["data"].get("author") not in ("AutoModerator", "[deleted]")
                and len(c["data"].get("body") or "") >= 40 and c["data"].get("body") not in ("[deleted]", "[removed]")]
        coms = sorted(coms, key=lambda c: c.get("score") or 0, reverse=True)[:5]
    except Exception as e:
        print(f"Reddit: {err_text(e)}")
        return None
    src = {"title": post["title"], "post": (post.get("selftext") or "")[:3500],
           "comments": [(c.get("body") or "")[:1200] for c in coms]}
    prompt = (
        "Переклади українською обговорення з Reddit для дорослих читачів. Перекладай природно й по-людськи, "
        "як написала б жива людина, зберігаючи зміст, інтонацію й гумор; англійський сленг передавай доречними "
        "українськими відповідниками. Пост скороти до суті, але не сильно (до ~900 символів); кожен коментар — "
        "до ~350 символів, зберігаючи головну думку. Без вульгарності, без анатомічних подробиць, без "
        "особистих даних. Поверни лише JSON: {\"title\": \"...\", \"post\": \"...\", \"comments\": [\"...\"]}.\n\n"
        + json.dumps(src, ensure_ascii=False))
    raw = gemini(prompt, json_mode=True, relaxed=True, max_tokens=2500)
    try:
        tr = json.loads(raw or "")
    except Exception:
        print("Reddit: Gemini не повернув переклад")
        return None
    st["reddit_seen"] = (st.get("reddit_seen", []) + [post["id"]])[-300:]
    url = f"https://www.reddit.com{post.get('permalink', '')}"
    parts = [f"🔥 <b>ОБГОВОРЕННЯ ТИЖНЯ 18+</b> · r/{esc(post['subreddit'])}",
             f"<blockquote><b>{esc(tr.get('title'))}</b>\n{esc(tr.get('post'))}</blockquote>"]
    cm = [c for c in (tr.get("comments") or []) if c][:5]
    if cm:
        parts.append("💬 <b>Найкращі коментарі</b>")
        parts += [f"<blockquote>{n}. {esc(c)}</blockquote>" for n, c in enumerate(cm, 1)]
    parts.append(f"👍 {num(post.get('score') or 0)} · 💬 {num(post.get('num_comments') or 0)} коментарів · "
                 f'<a href="{html.escape(url)}">оригінал</a>')
    text = "\n".join(parts)
    while len(text) > 4000 and len(parts) > 4:     # ліміт Telegram — прибираємо останні коментарі
        parts.pop(-2)
        text = "\n".join(parts)
    return text


# ---------- SMM і таргет: дайджест тижня (Google News + Gemini) ----------
SMM_QUERIES = [("Instagram нова функція", "uk"), ("TikTok нова функція", "uk"), ("таргетована реклама Meta", "uk"),
               ("Instagram new feature", "en"), ("Meta ads update", "en"), ("TikTok ads new feature", "en"),
               ("Threads new feature", "en"), ("YouTube creators new feature", "en"),
               ("Instagram algorithm reach", "en"), ("Facebook Reels update", "en")]
SMM_TAGS = {"new": "🆕", "ads": "🎯", "algo": "📊", "rumor": "👀"}
# офіційні та галузеві джерела новин (RSS); The Keyword і Meta — лише матеріали про рекламу, соцмережі, креаторів
SMM_NEWS_FEEDS = [("Meta Newsroom", "https://about.fb.com/feed/"),
                  ("Meta Newsroom", "https://about.fb.com/news/feed/"),
                  ("Social Media Today", "https://www.socialmediatoday.com/feeds/news/"),
                  ("The Keyword (Google)", "https://blog.google/products/ads-commerce/rss/"),
                  ("The Keyword (Google)", "https://blog.google/products/youtube/rss/"),
                  ("The Keyword (Google)", "https://blog.google/rss/"),
                  ("Marketing Dive", "https://www.marketingdive.com/feeds/news/")]
SMM_WORDS = re.compile(r"instagram|facebook|threads|whatsapp|reels|tiktok|youtube|shorts|creator|advertis|\bads?\b|"
                       r"campaign|target|audience|algorithm|reach|feed|social|influencer|marketing|brand|commerce|"
                       r"shopping|search|gemini|ai\b|linkedin|snapchat|pinterest|x\.com|twitter", re.I)


def gnews(q: str, lang: str) -> list[dict]:
    import xml.etree.ElementTree as ET
    loc = {"uk": ("uk", "UA", "UA:uk"), "en": ("en-US", "US", "US:en")}[lang]
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{q} when:7d", "hl": loc[0], "gl": loc[1], "ceid": loc[2]})
    try:
        root = ET.fromstring(http_text(url))
    except Exception as e:
        print(f"Google News ({q}): {e}")
        return []
    return [{"title": (it.findtext("title") or "").strip(), "link": it.findtext("link") or "",
             "source": (it.findtext("source") or "").strip()} for it in root.iter("item")]


# ---------- 📈 SMM-інструменти: тренди сітки, ШІ для SMM, бенчмарки реклами, зміни Meta — свіжі статі з перевірених джерел (з датою й посиланням) ----------
SMM_TRUST = re.compile(r"later|buffer|hootsuite|sprout|social media today|meta|facebook|instagram|hubspot|semrush|marketing dive|adweek|search engine journal|"
                       r"wordstream|adespresso|socialinsider|rival ?iq|dataportal|techcrunch|the verge|ain\.ua|dou|mezha|marketer\.ua|vctr", re.I)
SMM_SECT = {"grid": ["Instagram feed grid aesthetic trends", "Instagram profile grid design tips", "Instagram content trends"],
            "ai": ["best AI tools for social media marketing", "AI tools for Instagram content creators", "generative AI ads creative tools"],
            "bench": ["Meta ads benchmarks CPM CPC CTR", "Facebook ads cost benchmarks", "Instagram ads benchmarks"],
            "meta": ["Meta Ads Manager update new feature", "Instagram algorithm update", "Meta Advantage+ update"]}


def _gnews_days(q: str, lang: str, days: int) -> list:
    import xml.etree.ElementTree as ET
    loc = {"uk": ("uk", "UA", "UA:uk"), "en": ("en-US", "US", "US:en")}[lang]
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": f"{q} when:{days}d", "hl": loc[0], "gl": loc[1], "ceid": loc[2]})
    try:
        root = ET.fromstring(http_text(url))
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        out.append({"t": (it.findtext("title") or "").strip()[:140], "l": it.findtext("link") or "", "s": (it.findtext("source") or "").strip()[:40],
                    "d": (it.findtext("pubDate") or "")[5:16]})
    return out


SMM_TOOL_FEEDS = [("Hootsuite", "https://blog.hootsuite.com/feed/"), ("Buffer", "https://buffer.com/resources/rss/"), ("Sprout Social", "https://sproutsocial.com/insights/feed/"),
             ("Social Media Today", "https://www.socialmediatoday.com/feeds/news/"), ("HubSpot", "https://blog.hubspot.com/marketing/rss.xml"),
             ("Meta Newsroom", "https://about.fb.com/news/feed/"), ("Social Media Examiner", "https://www.socialmediaexaminer.com/feed/")]   # Later: RSS віддає 404 (10.12.2026) — прибрано
SMM_KEYS = {"grid": re.compile(r"grid|feed|aesthetic|profile|carousel|visual|branding|content (ideas|trends)|instagram (design|layout)", re.I),
            "ai": re.compile(r"\bAI\b|artificial intelligence|ChatGPT|generative|Gemini|Claude|Copilot|AI[- ]powered|AI tools?", re.I),
            "bench": re.compile(r"benchmark|\bCPM\b|\bCPC\b|\bCTR\b|cost per|ad costs?|engagement rates?|report \d{4}|statistics|stats", re.I),
            "meta": re.compile(r"\bMeta\b|Instagram|Facebook|Threads|Advantage\+|algorithm|Ads Manager|Reels", re.I)}


def smm_tools(st: dict, now: datetime) -> None:
    """Свіжі матеріали (до 60 днів) з RSS перевірених блогів; якщо мало — Google News. Раз на тиждень."""
    if not WORKER_MODE or (st.get("smmt_week") == f"{now:%G%V}" and not st.get("smmt_force")):
        return
    st["smmt_force"] = False
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    pool = []
    for src, url in SMM_TOOL_FEEDS:                    # (раніше тут випадково брався список «фішок практиків» з тією ж назвою)
        try:
            root = ET.fromstring(http_text(url))
        except Exception as e:
            print(f"SMM RSS {src}: {err_text(e)[:50]}"); continue
        for it in list(root.iter("item"))[:40]:
            t, l, d = (it.findtext("title") or "").strip(), (it.findtext("link") or "").strip(), it.findtext("pubDate") or ""
            try:
                dt = parsedate_to_datetime(d)
                if (datetime.now(timezone.utc) - dt).days > 60:
                    continue
                ds = dt.strftime("%d.%m.%Y")
            except Exception:
                ds = ""
            if t and l:
                pool.append({"t": t[:140], "l": l, "s": src, "d": ds, "x": t + " " + (it.findtext("description") or "")[:400]})
    out = {"at": now.strftime("%d.%m.%Y")}
    for k, rx in SMM_KEYS.items():
        seen, items = set(), []
        for x in pool:
            if rx.search(x["x"]) and x["t"].lower()[:60] not in seen:
                seen.add(x["t"].lower()[:60]); items.append({kk: x[kk] for kk in ("t", "l", "s", "d")})
        if len(items) < 5:                               # мало у блогах — доповнюємо з Google News (за темою)
            for q in SMM_SECT[k]:
                for x in _gnews_days(q, "en", 30):
                    if x["t"].lower()[:60] not in seen and len(items) < 10:
                        seen.add(x["t"].lower()[:60]); items.append(x)
        out[k] = items[:12]
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=smm_tools.json", out)
        st["smmt_week"] = f"{now:%G%V}"
        print("SMM-інструменти: блогів " + str(len(pool)) + " матеріалів · " + ", ".join(f"{k} {len(out[k])}" for k in SMM_KEYS))
    except Exception as e:
        print(f"SMM-інструменти → бот: {err_text(e)[:60]}")

def ai_pick_index(titles: list[str], x: dict) -> int | None:
    """Звіряємо, що опис ШІ належить саме цьому матеріалу: за оригінальним заголовком (src_title), а не лише за номером."""
    import difflib
    st_ = str(x.get("src_title") or "").lower().strip()
    n_ = int(x["n"]) if str(x.get("n", "")).isdigit() and int(x["n"]) < len(titles) else None
    if not st_:
        return n_
    scores = [difflib.SequenceMatcher(None, st_, t.lower()).ratio() for t in titles]
    best = max(range(len(titles)), key=lambda i: scores[i]) if titles else None
    if best is not None and scores[best] >= 0.6:
        return best                                   # знайшли за заголовком (навіть якщо номер переплутано)
    return n_ if n_ is not None and scores[n_] >= 0.35 else None   # інакше — не показуємо, щоб не було невідповідності


def smm_chunks(head: str, blocks: list, tail: str) -> str:
    """Ділимо на повідомлення ≤3900 символів (ліміт Telegram 4096), нічого не викидаючи."""
    parts, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 1 > 3900 and cur.strip():
            parts.append(cur.rstrip()); cur = ""
        cur += b + "\n"
    parts.append((cur + tail).rstrip())
    return SPLIT.join(p_ for p_ in parts if p_)


SMM_KW = re.compile(r"instagram|reels?\b|meta\b|facebook|\bads?\b|advertis|campaign|targeting|audience|pixel|conversion|attribution|"
                    r"tiktok|threads|whatsapp|linkedin|pinterest|snapchat|youtube shorts|\bshorts\b|creator|influencer|algorithm|reach|engagement|"
                    r"social media|marketing|marketer|brand|content|post(s|ing)?\b|feed|stories|hashtag|ugc|e-?commerce|shop", re.I)
SMM_OFF = re.compile(r"gemini api|developer|open model|medgemma|game creation|google photos|pixel phone|android \d|chrome\b|cloud\b|security update", re.I)


def smm_rank(items: list) -> list:
    """Відбір новин без ШІ: бал за SMM-ключові слова, мінус за розробницькі/побічні теми; не більше 3 з одного джерела."""
    sc = lambda it: len(SMM_KW.findall(it["title"])) * 2 - (5 if SMM_OFF.search(it["title"]) else 0)
    ranked = sorted(items, key=lambda it: -sc(it))
    out, per = [], {}
    for it in ranked:
        if sc(it) <= 0 or per.get(it["source"], 0) >= 3:
            continue
        per[it["source"]] = per.get(it["source"], 0) + 1
        out.append(it)
    return out + [it for it in ranked if it not in out and sc(it) > -3][:max(0, 10 - len(out))]


def tr_uk(texts: list) -> list:
    """🛟 Запасний переклад заголовків EN→UK без Gemini: MyMemory (безкоштовне API, без ключа й без email) → Google Translate (gtx).
    Повертає список того ж розміру; де не вдалося — None."""
    out = []
    for t in texts:
        t = str(t or "")[:450]; got = None
        if t:
            try:
                r = http_json("https://api.mymemory.translated.net/get?" + urllib.parse.urlencode({"q": t, "langpair": "en|uk"}))
                cand = ((r or {}).get("responseData") or {}).get("translatedText") or ""
                if cand and (r or {}).get("responseStatus") in (200, "200") and not re.search(r"MYMEMORY WARNING|QUERY LENGTH", cand, re.I) and re.search(r"[а-яіїєґ]", cand, re.I):
                    got = html.unescape(cand)
            except Exception:
                pass
            if not got:
                try:
                    r = http_json("https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode({"client": "gtx", "sl": "en", "tl": "uk", "dt": "t", "q": t}))
                    cand = "".join(seg[0] for seg in (r[0] or []) if seg and seg[0])
                    if re.search(r"[а-яіїєґ]", cand, re.I):
                        got = cand
                except Exception:
                    pass
        out.append(got)
    print(f"Запасний переклад: {sum(1 for x in out if x)}/{len(texts)}")
    return out


def first_sent(t: str, n: int = 230) -> str:
    """Перші 1–2 речення опису (без HTML, службових хвостів RSS і коментарів) — для короткого перекладу без ШІ."""
    t = re.sub(r"\s+", " ", strip_html(str(t or "")).split("\nКоментарі:")[0].split("Коментарі:")[0]).strip()
    t = re.sub(r"(The post .*? appeared first on .*|Continue reading.*|Read more.*|\[…\]|\[\.\.\.\])$", "", t, flags=re.I).strip()
    if len(t) < 40:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", t)
    out = parts[0]
    if len(out) < 110 and len(parts) > 1:
        out += " " + parts[1]
    return out if len(out) <= n else out[:n].rsplit(" ", 1)[0] + "…"


def gemini_safe(*a, **k) -> str:
    """gemini(), але без винятку: ліміт/недоступність → порожньо (далі спрацює запасний варіант)."""
    try:
        return gemini(*a, **k) or ""
    except Exception as e:
        print(f"Gemini недоступний: {err_text(e)[:80]}")
        return ""


def smm_fill(pool: list, have: list, need: int, kind: str) -> list:
    """Добирає до 10: якщо ШІ обрав менше — просимо ще (по кандидатах, яких ще немає), інакше — прості пункти з оригінальним заголовком."""
    rest = [i for i in range(len(pool)) if i not in have][: max(need * 2, need)]
    if need <= 0 or not rest:
        return []
    fields = "tag (new|ads|algo|rumor), title, what (1–2 речення), tip (1 речення)" if kind == "news" else "title, summary (2–3 речення), tip (1–2 речення)"
    raw = gemini_safe(f"Обери рівно {need} найкорисніших для SMM-спеціаліста й таргетолога з цього списку й опиши українською. Для кожного: n (номер зі списку), src_title (оригінальний заголовок), {fields}. "
                 "Відповідь — лише JSON-масив.\n\n" + "\n".join(f"{i}. {pool[i]['title']} — {(pool[i].get('text') or '')[:300]}" for i in rest), json_mode=True, max_tokens=2500)
    out = []
    try:
        titles_ = [p_["title"] for p_ in pool]
        for x in json.loads(raw or ""):
            ix = ai_pick_index(titles_, x)
            if ix is not None and ix not in have and ix not in [q["n"] for q in out]:
                x["n"] = ix; out.append(x)
    except Exception:
        pass
    for i in rest:                                     # ШІ не дав достатньо — прості пункти (оригінальний заголовок)
        if len(out) >= need:
            break
        if i not in [q["n"] for q in out]:
            out.append({"n": i, "title": pool[i]["title"], "tag": "new", "what": "", "summary": "", "tip": ""})
    return out[:need]


def build_smm(st: dict, now: datetime) -> str | None:
    seen = set() if st.pop("smm_rebuild", False) else set(st.get("smm_links", []))   # перезбирання — можна взяти й новини, що вже були цього тижня
    items, titles = [], set()
    ok = []
    for src, url in SMM_NEWS_FEEDS:                   # спершу офіційні й галузеві джерела за 7 днів
        try:
            got = feed_items(url, src, days=7)
            ok.append(src)
        except Exception as e:
            print(f"SMM: {src} {url} → {str(e)[:60]}")
            continue
        for it in got[:25]:
            key = it["title"].lower()[:60]
            if (it["link"] not in seen and key not in titles
                    and (src in ("Social Media Today", "Marketing Dive") or SMM_WORDS.search(it["title"] + " " + it["text"][:300]))):
                titles.add(key)
                items.append({"title": it["title"], "link": it["link"], "source": src, "date": it.get("date", ""), "text": strip_html(it.get("text") or "")[:600]})
    print(f"SMM: працюють {sorted(set(ok))}, новин {len(items)}")
    for q, lang in SMM_QUERIES:                       # далі — Google News як доповнення
        for it in gnews(q, lang)[:12]:
            key = it["title"].lower()[:60]
            if it["link"] and it["title"] and it["link"] not in seen and key not in titles:
                titles.add(key)
                items.append(it)
    if not items:
        return None
    items = items[:60]
    label = f"{(now - timedelta(days=7)):%d.%m}–{now:%d.%m}"
    head = f"📈 <b>SMM І ТАРГЕТ · ДАЙДЖЕСТ ЗА ТИЖДЕНЬ</b> · {label}\n"
    listing = "\n".join(f"{n}. [{it.get('date') or '—'}] {it['title']} — {it['source']}" for n, it in enumerate(items))
    raw = gemini("Ти — редактор щотижневого дайджесту для SMM-спеціалістів і таргетологів. Ось новини за тиждень "
                 "(номер. [дата] заголовок — джерело). Обери рівно 10 найважливіших і найсвіжіших для практиків: нові функції "
                 "соцмереж, зміни в рекламних кабінетах і таргетингу, алгоритми й охоплення, тести й чутки. Найвищий "
                 "пріоритет — темам, про які пишуть кілька джерел одразу (це головні новини тижня), і офіційним "
                 "анонсам Meta та Google. Для кожної теми обери одну найкращу новину; без повторів і без загальних "
                 "порад. Розташуй від найважливішої. Для кожної поверни об'єкт: n (номер новини), src_title (оригінальний заголовок цієї новини дослівно — для звірки), "
                 "tag (new|ads|algo|rumor), title (короткий заголовок українською), what (1–2 речення українською: "
                 "що сталося), tip (1 речення: як використати на практиці). Відповідь — лише JSON-масив.\n\n"
                 + listing, json_mode=True, max_tokens=3000)
    blocks = []
    try:
        titles_ = [it["title"] for it in items]
        picked = []
        for p_ in json.loads(raw or ""):
            ix = ai_pick_index(titles_, p_)
            if ix is not None and ix not in [q["n"] for q in picked]:
                p_["n"] = ix
                picked.append(p_)
        if not picked:
            raise ValueError("порожній вибір")
        if len(picked) < 10:                          # ШІ обрав менше 10 — добираємо до 10
            picked += smm_fill(items, [q["n"] for q in picked], 10 - len(picked), "news")
        for n_, p_ in enumerate(picked[:10], 1):
            it = items[int(p_["n"])]
            blocks.append("<blockquote>" + f"{SMM_TAGS.get(p_.get('tag'), '🆕')} <b>{n_}. {esc(p_.get('title'))}</b>\n"
                          + (f"{esc(p_.get('what'))}\n" if p_.get("what") else "") + (f"💡 {esc(p_.get('tip'))}\n" if p_.get("tip") else "") +
                          f'🔗 <a href="{html.escape(it["link"])}">{esc(it["source"] or "джерело")}</a></blockquote>')
            st.setdefault("smm_links", []).append(it["link"])
    except Exception:
        first_fail = float(st.get("smm_fail_since") or 0) or _time.time()
        st["smm_fail_since"] = first_fail
        if _time.time() - first_fail < 20 * 3600:     # ШІ тимчасово недоступний (ліміт) — не шлемо «сирий» дайджест, повторимо в наступних запусках
            print("SMM: Gemini недоступний — дайджест відкладено, повторю пізніше (до 20 год)")
            return None
        print("SMM: Gemini недоступний — заголовки з автоперекладом, відбір за ключовими словами SMM")
        items = smm_rank(items)                       # без ШІ — лише релевантне SMM/таргету, не більше 3 з одного джерела
        trs = tr_uk([it["title"] for it in items[:10]])  # 🛟 заголовки українською (без ШІ)
        sums = [first_sent(it.get("text", "")) for it in items[:10]]
        sum_tr = tr_uk(sums)                          # 🛟 і коротко суть — перші 1–2 речення опису, теж автоперекладом
        for n_, it in enumerate(items[:10], 1):
            tr_, sm_ = trs[n_ - 1], sum_tr[n_ - 1]
            blocks.append(f'<blockquote>🆕 <b>{n_}.</b> <a href="{html.escape(it["link"])}">{esc(tr_ or it["title"])}</a>' +
                          (f'\n{esc(sm_)}' if sm_ else "") + (f'\n<i>{esc(it["title"])}</i> · 🔤</blockquote>' if tr_ else ' · 🇬🇧</blockquote>'))
            st.setdefault("smm_links", []).append(it["link"])
    st.pop("smm_fail_since", None)
    st["smm_links"] = st.get("smm_links", [])[-500:]
    if not blocks:
        return None
    text = smm_chunks(head, blocks, "\n<i>🆕 нова функція · 🎯 реклама · 📊 алгоритми · 👀 тести й чутки</i>" +
                      ("\n<i>🔤 ШІ недоступний — заголовки й коротка суть перекладені автоматично (MyMemory / Google), без порад; 🇬🇧 — не вдалося перекласти</i>"
                       if any("· 🔤</blockquote>" in b or "· 🇬🇧</blockquote>" in b for b in blocks) else ""))   # усі 10 — за потреби кількома повідомленнями
    practice = build_smm_practice(st, now)            # друге повідомлення — фішки практиків (Reddit, блоги, Medium)
    wk = f"{now:%G%V}"                                # 👍/👎 під дайджестом — для статистики
    return text + f"\n§RT:smm:{wk}" + (SPLIT + practice + f"\n§RT:smm:{wk}p" if practice else "")


def reddit_token() -> str | None:
    if not (REDDIT_ID and REDDIT_SECRET and REDDIT_USER and REDDIT_PASS):
        return None
    try:
        return reddit_api("https://www.reddit.com/api/v1/access_token",
                          form={"grant_type": "password", "username": REDDIT_USER, "password": REDDIT_PASS})["access_token"]
    except Exception as e:
        print(f"Reddit токен: {err_text(e)}")
        return None


# ---------- Загальні RSS-пули (блоги, Medium, подкасти) ----------
def feed_items(url: str, src: str, days: int = 10) -> list[dict]:
    """Елементи RSS/Atom за останні days днів: title, link, text, src."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    root = ET.fromstring(http_text(url))
    out, now_ = [], datetime.now(TZ)
    for it in list(root.iter("item"))[:40]:
        title, link = (it.findtext("title") or "").strip(), (it.findtext("link") or "").strip()
        body = (it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or it.findtext("description")
                or it.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}summary") or "")
        date = ""
        try:
            d = parsedate_to_datetime(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date") or "")
        except Exception:
            d = None
        if not d:                                     # без зрозумілої дати — не беремо (щоб не потрапили старі статті)
            continue
        if (now_ - d.astimezone(TZ)).days > days:
            continue
        mu = re.search(r"/(20\d\d)/(\d\d)/", link)  # дата в адресі статті (/2024/05/…) — додаткова перевірка
        if mu and (now_.year - int(mu.group(1))) * 12 + (now_.month - int(mu.group(2))) > max(1, days // 30 + 1):
            continue
        date = d.astimezone(TZ).strftime("%d.%m")
        if title and link:
            out.append({"src": src, "title": title, "link": link, "text": strip_html(body)[:2500], "date": date})
    return out


def collect_pool(st: dict, key: str, feeds: list, words: re.Pattern | None, now: datetime, limit: int = 20) -> None:
    """Раз на день оновлюємо пул st[key] зі списку RSS (лише нові, за темою)."""
    if st.get(f"{key}_day") == now.date().isoformat():
        return
    st[f"{key}_day"] = now.date().isoformat()
    seen = set(st.get(f"{key}_seen", []))
    pool, ok = [], []
    for src, url in feeds:
        try:
            items = feed_items(url, src)
            ok.append(src)
        except Exception as e:
            print(f"{key}: {src} {url} → {str(e)[:60]}")
            continue
        pool += [a for a in items if a["link"] not in seen and (not words or words.search(a["title"] + " " + a["text"][:400]))]
    st[key] = list({a["link"]: a for a in pool}.values())[:limit]
    print(f"{key}: працюють {sorted(set(ok))}, у пулі {len(st[key])}")


def podcast_feeds(terms: list[str], per_term: int = 3) -> list[tuple[str, str]]:
    """Адреси RSS подкастів за темою — через безкоштовний пошук Apple Podcasts."""
    out = []
    for t in terms:
        try:
            r = http_json("https://itunes.apple.com/search?" + urllib.parse.urlencode(
                {"term": t, "media": "podcast", "limit": per_term}))
            out += [(f"🎙 {x.get('collectionName')}", x["feedUrl"]) for x in r.get("results", []) if x.get("feedUrl")]
        except Exception as e:
            print(f"Подкасти ({t}): {err_text(e)[:60]}")
    return list(dict(out).items()) if out else []


SMM_FEEDS = [("Jon Loomer", "https://www.jonloomer.com/feed/"),
             ("Social Media Examiner", "https://www.socialmediaexaminer.com/feed/"),
             ("AdEspresso", "https://adespresso.com/feed/"),
             ("Hootsuite", "https://blog.hootsuite.com/feed/"),
             ("Buffer", "https://buffer.com/resources/rss/"),
             ("Medium · facebook-ads", "https://medium.com/feed/tag/facebook-ads"),
             ("Medium · tiktok-ads", "https://medium.com/feed/tag/tiktok-ads"),
             ("Medium · instagram-marketing", "https://medium.com/feed/tag/instagram-marketing"),
             ("Medium · ppc", "https://medium.com/feed/tag/ppc")]
EXP_FEEDS = [("Medium · sex", "https://medium.com/feed/tag/sex"),
             ("Medium · intimacy", "https://medium.com/feed/tag/intimacy"),
             ("Medium · sexuality", "https://medium.com/feed/tag/sexuality"),
             ("Medium · relationships", "https://medium.com/feed/tag/relationships")]


def build_smm_practice(st: dict, now: datetime | None = None) -> str | None:
    """«Фішки від практиків»: блоги практиків і Medium, переклад Gemini."""
    if not GEMINI_KEY:
        return None
    now = now or datetime.now(TZ)
    cands = []
    tok = None                                        # Reddit для SMM вимкнено — замість нього блоги та офіційні джерела
    if tok:
        seen = set(st.get("smm_reddit_seen", []))
        posts = []
        for sub in SMM_SUBS:
            try:
                lst = reddit_api(f"https://oauth.reddit.com/r/{sub}/top?t=week&limit=25&raw_json=1", tok)
            except Exception as e:
                print(f"Reddit r/{sub}: {err_text(e)}")
                continue
            posts += [ch["data"] for ch in (lst.get("data") or {}).get("children", [])
                      if ch.get("data", {}).get("is_self") and not ch["data"].get("stickied")
                      and ch["data"].get("id") not in seen and (ch["data"].get("num_comments") or 0) >= 10]
        posts.sort(key=lambda d: (d.get("score") or 0) + 3 * (d.get("num_comments") or 0), reverse=True)
        for d in posts[:5]:
            try:
                tree = reddit_api(f"https://oauth.reddit.com/r/{d['subreddit']}/comments/{d['id']}?sort=top&limit=10&depth=1&raw_json=1", tok)
                best = [c["data"].get("body", "")[:800] for c in tree[1]["data"]["children"]
                        if c.get("kind") == "t1" and c["data"].get("author") != "AutoModerator"
                        and len(c["data"].get("body") or "") >= 40][:2]
            except Exception:
                best = []
            cands.append({"src": f"r/{d['subreddit']}", "title": d["title"], "id": d["id"],
                          "link": f"https://www.reddit.com{d.get('permalink', '')}",
                          "text": (d.get("selftext") or "")[:1200] + "\nКоментарі: " + " | ".join(best),
                          "meta": f"👍 {num(d.get('score') or 0)} · 💬 {num(d.get('num_comments') or 0)} · "})
    collect_pool(st, "smm_pool", SMM_FEEDS, None, now)
    cands += [dict(a, meta="") for a in st.get("smm_pool", [])[:24]]
    if not cands:
        return None
    src = [{"n": i, "source": c["src"], "title": c["title"], "text": c["text"][:1200]} for i, c in enumerate(cands)]
    raw = gemini_safe("Ти — редактор дайджесту для SMM-спеціалістів і таргетологів. Ось свіжі матеріали тижня від практиків "
                 "(обговорення Reddit, блоги, Medium). Обери 10 з найкориснішими практичними фішками (налаштування "
                 "реклами, креативи, охоплення, алгоритми, кейси з цифрами); без загальних порад і без повторів. Для "
                 "кожної поверни об'єкт: n, src_title (оригінальний заголовок матеріалу дослівно — для звірки), title (короткий заголовок українською), summary (2–3 речення: про що), "
                 "tip (1–2 речення: головна практична фішка). Перекладай природно, без кальок. Відповідь — лише JSON-масив.\n\n"
                 + json.dumps(src, ensure_ascii=False), json_mode=True, max_tokens=2500)
    try:
        titles_ = [c["title"] for c in cands]
        items = []
        for x in json.loads(raw or ""):
            ix = ai_pick_index(titles_, x)
            if ix is not None and ix not in [q["n"] for q in items]:
                x["n"] = ix
                items.append(x)
    except Exception:                                 # ШІ недоступний — не пропускаємо «Фішки практиків», а даємо оригінальні заголовки
        print("SMM практики: ШІ не відповів — беру оригінальні заголовки (без перекладу)")
        items = []
    if len(items) < 10:                               # ШІ обрав менше 10 — добираємо до 10
        items += smm_fill(cands, [q["n"] for q in items], 10 - len(items), "practice")
    blocks = []
    raw_ix = [k for k, x in enumerate(items[:10]) if not (x.get("tip") or x.get("summary"))]
    if raw_ix:                                        # 🛟 ШІ не дав опису — заголовок і коротко суть українською (автопереклад)
        for k, tr_ in zip(raw_ix, tr_uk([items[k].get("title") for k in raw_ix])):
            if tr_:
                items[k]["title_uk"] = tr_
        src_ = [first_sent(cands[int(items[k]["n"])].get("text", "")) for k in raw_ix]
        for k, sm_ in zip(raw_ix, tr_uk(src_)):
            if sm_:
                items[k]["sum_uk"] = sm_
    for k, x in enumerate(items[:10], 1):
        c = cands[int(x["n"])]
        blocks.append("<blockquote>" + f"💬 <b>{k}. {esc(x.get('title_uk') or x.get('title'))}</b> · {esc(c['src'])}{'' if x.get('tip') or x.get('summary') else (' · 🔤 автопереклад' if x.get('title_uk') else ' · 🇬🇧 без перекладу')}\n"
                      + (f"{esc(x.get('summary'))}\n" if x.get("summary") else (f"{esc(x.get('sum_uk'))}\n" if x.get("sum_uk") else "")) + (f"💡 {esc(x.get('tip'))}\n" if x.get("tip") else "") +
                      f'{c["meta"]}<a href="{html.escape(c["link"])}">джерело</a></blockquote>')
        if c.get("id"):
            st.setdefault("smm_reddit_seen", []).append(c["id"])
        else:
            st.setdefault("smm_pool_seen", []).append(c["link"])
    st["smm_reddit_seen"] = st.get("smm_reddit_seen", [])[-300:]
    st["smm_pool_seen"] = st.get("smm_pool_seen", [])[-500:]
    return smm_chunks("💬 <b>ФІШКИ ВІД ПРАКТИКІВ</b> · за тиждень\n", blocks, "") if blocks else None


# ---------- «Досвід тижня 18+»: Medium (sex, intimacy…) і подкасти ----------
def collect_experience(st: dict, now: datetime) -> None:
    if st.get("exp_pool_day") == now.date().isoformat():
        return
    feeds = EXP_FEEDS + podcast_feeds(["Sex Unwrapped", "sex relationships", "couples intimacy"])
    collect_pool(st, "exp_pool", feeds, ARTICLE_WORDS, now)


def build_experience(st: dict) -> str | None:
    pool = [a for a in st.get("exp_pool", []) if a["link"] not in set(st.get("exp_pool_seen", []))]
    if not pool:
        return None
    listing = [{"n": i, "title": a["title"], "source": a["src"], "text": a["text"][:1200]} for i, a in enumerate(pool[:10])]
    raw = gemini("Ти — редактор рубрики для дорослої подружньої пари. Ось свіжі особисті історії, есе й теми подкастів "
                 "про секс і близькість. Обери ОДНУ найцікавішу й найкориснішу для пари і перекажи українською природно, "
                 "по-людськи: що за досвід або тема, що з неї можна взяти. Поверни лише JSON: {\"n\": номер, "
                 "\"title\": \"заголовок українською\", \"points\": [\"3–5 пунктів, кожен 1–2 речення\"], "
                 "\"tip\": \"висновок або порада для пари\"}. Без вульгарності та анатомічних подробиць.\n\n"
                 + json.dumps(listing, ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=2000)
    try:
        r = json.loads(raw or "")
        a = pool[int(r["n"])]
    except Exception:
        print("Досвід: Gemini не повернув переказ")
        return None
    st["exp_pool_seen"] = (st.get("exp_pool_seen", []) + [a["link"]])[-300:]
    pts = "\n".join(f"• {esc(x)}" for x in (r.get("points") or [])[:5])
    return (f"💬 <b>ДОСВІД ТИЖНЯ 18+</b> · {esc(a['src'])}\n"
            f"<blockquote><b>{esc(r.get('title'))}</b>\n{pts}</blockquote>\n"
            f"💡 {esc(r.get('tip'))}\n🔗 <a href=\"{html.escape(a['link'])}\">оригінал</a>")


# ---------- «Поради 18+»: свіжі матеріали — статті, огляди іграшок, досвід (по одному) ----------
# (джерело, адреса RSS, тип, скільки днів вважаємо свіжим, чи фільтрувати за темою)
CONTENT_FEEDS = [
    ("Cosmopolitan", "https://www.cosmopolitan.com/rss/sex-love.xml/", "article", 14, False),
    ("Cosmopolitan", "https://www.cosmopolitan.com/rss/all.xml/", "article", 14, True),
    ("Men's Health", "https://www.menshealth.com/rss/sex-relationships.xml/", "article", 14, False),
    ("Men's Health", "https://www.menshealth.com/rss/all.xml/", "article", 14, True),
    ("Women's Health", "https://www.womenshealthmag.com/rss/sex-and-love.xml/", "article", 14, False),
    ("Women's Health", "https://www.womenshealthmag.com/rss/all.xml/", "article", 14, True),
    ("Gottman Institute", "https://www.gottman.com/blog/feed/", "article", 30, True),
    ("Sex With Emily", "https://sexwithemily.com/feed/", "article", 30, False),
    ("Dildo or Dildon't", "https://www.dildoordildont.com/feed/", "review", 60, False),
    ("Hey Epiphora", "https://heyepiphora.com/feed/", "review", 60, False),
    ("Girl on the Net", "https://www.girlonthenet.com/feed/", "experience", 45, False),
    ("LELO", "https://www.lelo.com/blog/feed/", "review", 60, False),
    ("Self", "https://www.self.com/feed/rss", "article", 21, True),
    ("Mashable", "https://mashable.com/feeds/rss/all", "review", 21, True),
    ("Refinery29", "https://www.refinery29.com/en-us/sex/rss.xml", "article", 21, False),
    ("Medium", "https://medium.com/feed/tag/sex-tips", "experience", 30, True),
    ("Medium", "https://medium.com/feed/tag/sex-education", "article", 30, True),
    ("Medium", "https://medium.com/feed/tag/sexual-health", "article", 30, True),
    ("GQ", "https://www.gq.com/feed/rss", "article", 21, True),
    ("Allure", "https://www.allure.com/feed/rss", "article", 21, True),
    ("Healthline", "https://www.healthline.com/rss/health-news", "article", 30, True),
    ("Medium", "https://medium.com/feed/tag/sex-toys", "review", 45, True),
    ("Medium", "https://medium.com/feed/tag/sex", "experience", 21, True),
    ("Medium", "https://medium.com/feed/tag/intimacy", "experience", 21, True),
    ("Medium", "https://medium.com/feed/tag/sexuality", "experience", 21, True),
    ("Medium", "https://medium.com/feed/tag/relationships", "experience", 21, True),
    ("Elle", "https://www.elle.com/rss/all.xml/", "article", 14, True),
    ("Esquire", "https://www.esquire.com/rss/all.xml/", "article", 14, True),
    ("Prevention", "https://www.prevention.com/rss/all.xml/", "article", 21, True),
    ("Bustle", "https://www.bustle.com/rss", "article", 14, True),
    ("Medium", "https://medium.com/feed/tag/sexual-wellness", "article", 30, True),
    ("Medium", "https://medium.com/feed/tag/love-and-sex", "experience", 21, True),
    ("Glamour", "https://www.glamour.com/feed/rss", "article", 14, True),
    ("Sex and Psychology", "https://www.sexandpsychology.com/feed/", "article", 45, False),
    ("Love and Lust", "https://lovelust.substack.com/feed", "article", 45, False),
    ("The Intimacy Lab", "https://zoekors.substack.com/feed", "article", 45, False),
    ("More Than Sex", "https://morethansex.substack.com/feed", "experience", 45, False),
    ("Erin Alexander, Sexologist", "https://mserina.substack.com/feed", "article", 30, False),
    ("Great Sex Guidance", "https://greatsexguidance.substack.com/feed", "article", 45, False),
    ("Sex on Wednesday", "https://sexonwednesday.substack.com/feed", "article", 45, False),
    ("Second Base", "https://secondbase.substack.com/feed", "article", 45, False),
    ("Laid Bare", "https://laidbare.substack.com/feed", "experience", 45, False),
    ("Selfish Sexuality", "https://selfishsexuality.substack.com/feed", "experience", 60, False),
    ("disintercourse", "https://disintercourse.substack.com/feed", "article", 45, False),
    ("Harper's Bazaar", "https://www.harpersbazaar.com/rss/all.xml/", "article", 14, True),
    ("Kinsey Institute", "https://blogs.iu.edu/kinseyinstitute/feed/", "article", 60, False),            # 🎓 науково-освітні джерела
    ("Scarleteen", "https://www.scarleteen.com/rss.xml", "article", 60, False),
    ("Kinkly", "https://blog.kinkly.com/feed", "article", 45, False),   # 09.12: www.kinkly.com/feed → 404, блог переїхав на blog.kinkly.com                                     # ➕ 09.12.2026 (рекомендовані освітні; якщо стрічка не відповідає — журнал покаже)
    # ("Our Bodies Ourselves", "https://ourbodiesourselves.org/feed/", "article", 60, True),   # 09.12: стрічки немає (404) — сайт оновився без RSS; лишається посиланням
    ("ASHA Sexual Health", "https://www.ashasexualhealth.org/feed/", "article", 60, True),
    ("Sex & U (SOGC)", "https://www.sexandu.ca/feed/", "article", 90, True),
    ("PsyPost", "https://www.psypost.org/feed/", "article", 14, True),
    ("ScienceDaily", "https://www.sciencedaily.com/rss/health_medicine/sexual_health.xml", "article", 30, False),
    ("The Conversation", "https://theconversation.com/global/articles.atom", "article", 14, True),
    ("Archives of Sexual Behavior", "https://link.springer.com/search.rss?facet-journal-id=10508&channel-name=Archives+of+Sexual+Behavior", "article", 60, False),
    ("Journal of Sex Research", "https://www.tandfonline.com/feed/rss/hjsr20", "article", 60, False),
    ("Oprah Daily", "https://www.oprahdaily.com/rss/all.xml/", "article", 14, True),
]
KIND_HEAD = {"tip": "💞 <b>ПОРАДА 18+</b>", "technique": "🔥 <b>ТЕХНІКА 18+</b>", "article": "📖 <b>СТАТТЯ 18+</b>",
             "review": "🧸 <b>ОГЛЯД 18+</b>", "experience": "💬 <b>ДОСВІД 18+</b>", "podcast": "🎙 <b>ПОДКАСТ 18+</b>",
             "discussion": "🗣 <b>ОБГОВОРЕННЯ 18+</b>"}


def norm_title(t: str) -> str:
    return re.sub(r"[^a-zа-яіїєґ0-9]+", " ", (t or "").lower()).strip()[:70]


def collect_content(st: dict, now: datetime) -> None:
    """Кожні ~6 год: свіжі матеріали з усіх джерел → пул st["content_pool"] (до 200, без повторів; ще не показані старі — лишаються)."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    if _time.time() - float(st.get("content_at") or 0) < 6 * 3600:
        return
    st["content_at"] = _time.time()
    seen = set(st.get("content_seen", [])) | set(st.get("art_seen", [])) | set(st.get("exp_pool_seen", []))
    feeds = list(CONTENT_FEEDS) + [(n, u, "podcast", 21, True) for n, u in podcast_feeds(
        ["Sex Unwrapped", "sex relationships", "couples intimacy"])]
    pool, titles, ok, bad_ = [], set(), [], []
    for src, url, kind, days, filt in feeds:
        if "substack.com" in url:                     # Substack відповідає 429 на часті запити — пауза між їхніми стрічками
            _time.sleep(3)
        try:
            try:
                raw_x = http_text(url)
            except urllib.error.HTTPError as he:      # 403/429 — сайт блокує GitHub (Substack тощо): пробуємо через Cloudflare-бот
                if he.code not in (403, 429) or not (SYNC_URL and SYNC_KEY):
                    raise
                px = f"{SYNC_URL}/rssget?key={urllib.parse.quote(SYNC_KEY)}&u={urllib.parse.quote(url, safe='')}"
                try:
                    raw_x = http_text(px)
                except urllib.error.HTTPError as he2:  # через Cloudflare теж 429 — ще одна спроба після паузи
                    if he2.code != 429:
                        raise
                    _time.sleep(8)
                    raw_x = http_text(px)
            try:
                root = ET.fromstring(raw_x)
            except ET.ParseError:                     # «кривий» XML (керівні символи, голі &) — чистимо й пробуємо ще раз
                raw_x = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw_x)
                raw_x = re.sub(r"&(?!#?\w+;)", "&amp;", raw_x)
                root = ET.fromstring(raw_x)
            ok.append(src)
        except Exception as e:
            bad_.append(f"{src} ({str(e)[:25]})")
            continue
        A = "{http://www.w3.org/2005/Atom}"
        entries = list(root.iter("item"))[:60] or list(root.iter(A + "entry"))[:60]   # RSS або Atom
        for it in entries:
            if it.tag.endswith("entry"):                  # Atom: інші назви полів
                le = next((l_ for l_ in it.findall(A + "link") if l_.get("rel", "alternate") == "alternate"), it.find(A + "link"))
                title, link = (it.findtext(A + "title") or "").strip(), (le.get("href") if le is not None else "")
                body = it.findtext(A + "content") or it.findtext(A + "summary") or ""
                text = strip_html(body)
                try:
                    age = (now - datetime.fromisoformat((it.findtext(A + "updated") or it.findtext(A + "published") or "").replace("Z", "+00:00")).astimezone(TZ)).days
                except Exception:
                    age = days // 2
                nt = norm_title(title)
                if (not title or not link or age > days or link in seen or nt in titles
                        or (filt and not ARTICLE_WORDS.search(title + " " + text[:400]))):
                    continue
                titles.add(nt)
                pool.append({"src": src, "kind": kind, "title": title, "link": link, "age": age, "comments": 0, "text": text[:900],
                             "d": (now - timedelta(days=age)).strftime("%Y-%m-%d")})
                continue
            title, link = (it.findtext("title") or "").strip(), (it.findtext("link") or "").strip()
            body = (it.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or it.findtext("description")
                    or it.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}summary") or "")
            text = strip_html(body)
            try:
                d = parsedate_to_datetime(it.findtext("pubDate") or "").astimezone(TZ)
                age = (now - d).days
            except Exception:
                age = days // 2
            nt = norm_title(title)
            if (not title or not link or age > days or link in seen or nt in titles
                    or (filt and not ARTICLE_WORDS.search(title + " " + text[:400]))):
                continue
            com = it.findtext("{http://purl.org/rss/1.0/modules/slash/}comments") or "0"
            titles.add(nt)
            pool.append({"src": src.replace("🎙 ", ""), "kind": kind, "title": title, "link": link, "age": age,
                         "comments": int(com) if str(com).isdigit() else 0, "text": text[:900], "d": (now - timedelta(days=age)).strftime("%Y-%m-%d")})
    try:                                              # 🧪 наука: свіжі дослідження (Europe PMC — відкритий API)
        d0, d1 = (now - timedelta(days=60)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")
        q_ = ('(TITLE:"sexual satisfaction" OR TITLE:orgasm OR TITLE:"sexual desire" OR TITLE:libido OR TITLE:"sexual pleasure" '
              'OR TITLE:"sexual function" OR TITLE:"sexual intimacy" OR TITLE:"sexual behavior" OR TITLE:"sex life") '
              f'AND HAS_ABSTRACT:Y AND LANG:eng AND FIRST_PDATE:[{d0} TO {d1}]')
        sci = http_json("https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=core&pageSize=60&query=" + urllib.parse.quote(q_))
        n_s = 0
        for it in ((sci or {}).get("resultList") or {}).get("result") or []:
            title, ab = strip_html(it.get("title") or ""), strip_html(it.get("abstractText") or "")
            if not title or len(ab) < 300 or re.search(r"\b(rats?|mice|mouse|murine|porcine|bovine|zebrafish|in vitro|cell line|cancer|tumou?r|chemotherap|hiv|prostatectomy|transplant)\b", title + " " + ab[:300], re.I):
                continue
            link = f"https://europepmc.org/article/{it.get('source', 'MED')}/{it.get('id')}"
            nt = norm_title(title)
            if link in seen or nt in titles:
                continue
            try:
                age = (now.date() - datetime.strptime(it.get("firstPublicationDate") or d1, "%Y-%m-%d").date()).days
            except ValueError:
                age = 30
            titles.add(nt); n_s += 1
            pool.append({"src": (it.get("journalTitle") or "Наукове дослідження")[:50], "kind": "science", "title": title[:200], "link": link, "age": age,
                         "comments": int(it.get("citedByCount") or 0), "text": ab[:1400], "d": (now - timedelta(days=age)).strftime("%Y-%m-%d")})
        ok.append(f"Europe PMC ({n_s})")
    except Exception as e:
        bad_.append(f"Europe PMC ({str(e)[:25]})")
    n_new = len(pool)
    links = {a["link"] for a in pool}
    for a in st.get("content_pool") or []:            # ще не показані з минулих зборів — лишаються, поки свіжі (≤ 45 днів)
        if a.get("d") and a["link"] not in links and a["link"] not in seen and norm_title(a["title"]) not in titles:
            a_age = (now.date() - datetime.strptime(a["d"], "%Y-%m-%d").date()).days
            if a_age <= 45:
                pool.append({**a, "age": a_age}); links.add(a["link"]); titles.add(norm_title(a["title"]))
    pool.sort(key=lambda a: a["age"])
    st["content_pool"] = pool[:200]
    mark_upd(st, "💞 Матеріали 18+ (журнали)", bool(pool), f"{len(pool)} шт.")
    all_src_ = {f[0] for f in feeds} | {"Europe PMC"}                      # «N з M»: рахуємо унікальні джерела за назвою (без «(53)» тощо)
    ok_src_ = {re.sub(r"\s*\(.*\)$", "", x) for x in ok} & all_src_
    print(f"Поради 18+: джерел працює {len(ok_src_)} з {len(all_src_)}, щойно знайдено {n_new}, у пулі {len(st['content_pool'])} "
          f"(за 3 дні {sum(a['age'] <= 3 for a in pool)}, за тиждень {sum(a['age'] <= 7 for a in pool)})")
    if bad_:
        print(f"Поради 18+: не відповіли {len(bad_)}: {'; '.join(bad_)[:600]}")
    print(f"Поради 18+: працюють {sorted(set(ok))}, у пулі {len(st['content_pool'])} "
          f"(статті {sum(a['kind'] == 'article' for a in pool)}, огляди {sum(a['kind'] == 'review' for a in pool)}, "
          f"досвід {sum(a['kind'] in ('experience', 'podcast') for a in pool)}, наука {sum(a['kind'] == 'science' for a in pool)})")


PREFER = re.compile(r"position|technique|how to|toy|vibrat|dildo|wand|plug|lube|review|oral|blow|cunniling|"
                    r"orgasm|foreplay|anal|kink|bdsm|bondage|massage|handjob|fingering|masturbat|sex tip|sex move", re.I)
DOWNPLAY = re.compile(r"breakup|divorce|dating app|marriage advice|communicat|argument|therapy|mental health|"
                      r"relationship advice|loneliness|red flag|cheating", re.I)


def topic_weight(a: dict) -> float:
    """Техніка, пози, іграшки й девайси — частіше; проблеми стосунків — рідше."""
    t = a.get("title", "") + " " + a.get("text", "")[:300]
    return (3.5 if PREFER.search(t) else 1.0) * (0.2 if DOWNPLAY.search(t) else 1.0)


def pick_content(pool: list, seen: set, last: dict) -> dict | None:
    """Випадковий свіжий матеріал: важить свіжість і кількість коментарів; тип і джерело — не як минулого разу."""
    cands = [a for a in pool if a["link"] not in seen]
    if not cands:
        return None
    pref = [a for a in cands if a["kind"] != last.get("kind") and a["src"] != last.get("src")] or cands
    weights = [(1 + min(a.get("comments", 0), 60) / 10) * (3.0 if a["age"] <= 3 else 2.0 if a["age"] <= 7 else 1.2 if a["age"] <= 14 else 0.7) * topic_weight(a) for a in pref]
    return random.choices(pref, weights=weights, k=1)[0]


def build_content(st: dict) -> str | None:
    """Один свіжий матеріал (стаття / огляд / досвід / подкаст): переказ українською, тип — у заголовку."""
    seen = set(st.get("content_seen", []))
    a = pick_content(st.get("content_pool", []), seen, st.get("content_last") or {})
    if not a:
        return None
    raw = gemini("Ти — редактор рубрики «Поради 18+» для дорослих. Ось один свіжий матеріал (стаття, огляд інтимного "
                 "товару, особистий досвід або тема подкасту). Перекажи його українською природно, по-людськи, "
                 "зберігаючи головне: для огляду — що за товар, плюси, мінуси, кому підійде; для техніки — як саме "
                 "робити. Визнач тип: tip | technique | article | review | experience | podcast | discussion. "
                 "Поверни лише JSON: {\"kind\": \"тип\", \"title\": \"заголовок українською\", "
                 "\"points\": [\"4–6 пунктів, кожен 1–2 речення\"], \"tip\": \"практичний висновок\"}. "
                 "Без вульгарності та анатомічних подробиць.\n\n"
                 + json.dumps({"source": a["src"], "title": a["title"], "text": a["text"]}, ensure_ascii=False),
                 json_mode=True, relaxed=True, max_tokens=2000)
    try:
        r = json.loads(raw or "")
    except Exception:
        print("Поради 18+: Gemini не повернув переказ")
        return None
    st["content_seen"] = (st.get("content_seen", []) + [a["link"]])[-600:]
    st["content_last"] = {"kind": a["kind"], "src": a["src"]}
    head = KIND_HEAD.get(r.get("kind"), KIND_HEAD.get(a["kind"], "📖 <b>СТАТТЯ 18+</b>"))
    pts = "\n".join(f"• {esc(x)}" for x in (r.get("points") or [])[:6])
    com = f" · 💬 {a['comments']}" if a.get("comments") else ""
    msg = (f"{head} · {esc(a['src'])}{com}\n<blockquote><b>{esc(r.get('title'))}</b>\n{pts}</blockquote>\n"
           f"💡 {esc(r.get('tip'))}\n🔗 <a href=\"{html.escape(a['link'])}\">оригінал</a>")
    return rich(msg, {"type": "preview", "url": a["link"]})


# ---------- Фактична наявність світла (СвітлоБот каналу ЖК) — лише вам і дружині ----------
FACT_CHANNEL = "yaskravyi_power"


def fact_kind(text: str) -> str | None:
    t = text.lower()
    if "невдовзі" in t or "імовірн" in t:
        return None                                   # попередження, а не факт
    if "електроживлення відсутнє" in t:
        return "off"
    if "електроживлення відновлено" in t:
        return "on"
    return None


def fact_intervals(events: list, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Інтервали без світла у вікні [start, end] за подіями [[iso, kind], ...]."""
    ev = sorted((datetime.fromisoformat(t), k) for t, k in events)
    state = "on"
    for t, k in ev:                                   # стан на початок вікна
        if t <= start:
            state = k
    out, off_from = [], (start if state == "off" else None)
    for t, k in ev:
        if t <= start or t > end:
            continue
        if k == "off" and off_from is None:
            off_from = t
        elif k == "on" and off_from is not None:
            out.append((off_from, t))
            off_from = None
    if off_from is not None:
        out.append((off_from, end))
    return out


def fact_png(start: datetime, end: datetime, offs: list) -> bytes | None:
    """Тонка стрічка за добу: зелене — світло є, червоне — немає; позначки годин."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None
    W, H, X0, X1, Y0, Y1 = 1000, 120, 30, 970, 34, 66
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
    except Exception:
        font = ImageFont.load_default()
    span = (end - start).total_seconds()
    x = lambda t: X0 + (X1 - X0) * (t - start).total_seconds() / span
    d.rounded_rectangle([X0, Y0, X1, Y1], radius=8, fill=(72, 187, 120))
    for a, b in offs:
        d.rectangle([x(a), Y0, max(x(b), x(a) + 3), Y1], fill=(229, 62, 62))
    t = start.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while t < end:
        if t.hour % 3 == 0:
            xx = x(t)
            d.line([xx, Y1 + 2, xx, Y1 + 10], fill=(120, 120, 120), width=2)
            d.text((xx - 11, Y1 + 14), f"{t:%H}", fill=(80, 80, 80), font=font)
        t += timedelta(hours=1)
    d.text((X0, 6), f"{start:%d.%m %H:%M}", fill=(80, 80, 80), font=font)
    d.text((X1 - 150, 6), f"{end:%d.%m %H:%M}", fill=(80, 80, 80), font=font)
    import io
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def fact_update(st: dict, now: datetime, reason: str = "") -> list[str]:
    """Нові події «світло зникло / відновлено» з каналу ЖК → повідомлення зі стрічкою за добу."""
    try:
        posts = channel_posts(FACT_CHANNEL)
    except Exception as e:
        print(f"Факт світла: канал недоступний ({str(e)[:60]})")
        return []
    f = st.get("fact") or {}
    first = "events" not in f
    events, last_id, new = f.get("events", []), f.get("last", 0), []
    for pid, dt, text in posts:
        k = fact_kind(text)
        if k and pid > last_id:
            new.append((pid, dt, k))
            events.append([dt.isoformat(), k])
    if posts:
        f["last"] = max(last_id, posts[-1][0])
    f["events"] = sorted([e for e in events if now - datetime.fromisoformat(e[0]) < timedelta(hours=48)])
    st["fact"] = f
    if f["events"]:
        k_last = f["events"][-1][1]
        print(f"Факт світла: зараз {'НЕМАЄ' if k_last == 'off' else 'є'} з {f['events'][-1][0][11:16]} "
              f"(подій за 48 год: {len(f['events'])}, нових: {len(new)})")
    if first or not new:
        return []                                      # перший запуск — лише запам'ятовуємо
    msgs = []
    for pid, dt, k in new:
        if k == "off":
            msgs.append(f"🔴 <b>СВІТЛО ЗНИКЛО</b> о <b>{dt:%H:%M}</b>" + (f"\n{reason}" if reason else ""))
        else:
            prev = [datetime.fromisoformat(t) for t, kk in f["events"] if kk == "off" and datetime.fromisoformat(t) < dt]
            lasted = f" · не було <b>{dur(dt - prev[-1])}</b>" if prev else ""
            msgs.append(f"🟢 <b>СВІТЛО Є</b> з <b>{dt:%H:%M}</b>{lasted}")
    start, end = now - timedelta(hours=24), now
    offs = fact_intervals(f["events"], start, end)
    total = sum((b - a for a, b in offs), timedelta())
    lines = "\n".join(f"🔴 {a:%H:%M}–{b:%H:%M} · {dur(b - a)}" for a, b in offs) or "🟢 відключень не було"
    caption = ("\n".join(msgs) + f"\n<blockquote>За добу без світла: <b>{dur(total)}</b>\n{lines}</blockquote>\n"
               "<i>фактично, за даними СвітлоБота будинку</i>")
    png = fact_png(start, end, offs)
    return [rich(caption, {"type": "photo", "bytes": png}) if png else caption]


def fact_now_line(st: dict, now: datetime) -> str:
    ev = (st.get("fact") or {}).get("events") or []
    if not ev:
        return ""
    t, k = datetime.fromisoformat(ev[-1][0]), ev[-1][1]
    return (f"🔌 <b>Фактично:</b> світла немає з <b>{t:%H:%M}</b> (вже {dur(now - t)})\n" if k == "off"
            else f"🔌 <b>Фактично:</b> світло є з <b>{t:%H:%M}</b>\n")


# ---------- Етап 3: банк вікторин (OpenTDB + переклад ШІ; «Україна» і «Секс 18+» — питання від ШІ) ----------
QUIZ_THEMES = {   # код: (назва, категорія OpenTDB або None — питання генерує ШІ)
    "kino": ("🎬 Кіно", 11), "music": ("🎵 Музика", 12), "sport": ("⚽ Спорт", 21), "history": ("🏛 Історія", 23),
    "geo": ("🌍 Географія", 22), "science": ("🔬 Наука", 17), "erud": ("🧠 Ерудиція", 9),
    "ua": ("🇺🇦 Україна", None), "sex": ("🔞 Секс 18+", None), "tech": ("🔥 Техніка сексу", None),
    "oral": ("👅 Оральний секс", None), "anal": ("🍑 Анальний секс", None), "toys": ("🧸 Іграшки й девайси", None)}
QUIZ_GEN = {"ua": "Україна: історія, культура, географія, видатні українці, сучасність",
            "sex": "секс і сексуальне здоров'я для дорослих: анатомія, фізіологія, контрацепція, історія сексуальності, "
                   "цікаві наукові факти; без вульгарності, коректно й науково",
            "tech": "техніка сексу для дорослих: прелюдія, темп і ритм, пози, пестощі, оргазм, міфи й факти; коректно, без вульгарності",
            "oral": "оральні пестощі для дорослих пар: техніка, гігієна, безпека й захист від ІПСШ, комфорт і згода, міфи й факти; коректно, без вульгарності",
            "anal": "анальний секс для дорослих: підготовка, мастило, поступовість, гігієна, безпека й захист, міфи й факти; коректно, без вульгарності",
            "toys": "інтимні іграшки й девайси: види, матеріали (силікон, пористі матеріали), догляд і чистка, безпека, як обрати; коректно"}
QUIZ_FILE = Path("quiz_pool.json")


def quiz_refresh(now: datetime) -> None:
    """Раз на тиждень оновлюємо по одній темі за запуск (OpenTDB має обмеження 1 запит на 5 с)."""
    try:
        pool = json.loads(QUIZ_FILE.read_text("utf-8"))
    except Exception:
        pool = {"themes": {}}
    if pool.get("pause", 0) > _time.time():          # 14.12: після невдачі не смикаємо ШІ щозапуску — пауза 12 год
        return
    wk = f"{now:%G-%V}"
    todo = ([k for k in QUIZ_THEMES if k not in pool["themes"]]                       # спершу — теми, яких ще немає
            + [k for k in QUIZ_THEMES if k in pool["themes"] and pool["themes"][k].get("week") != wk])
    if not todo:
        return
    code = todo[0]
    name, cat = QUIZ_THEMES[code]
    qs = []
    en_ = False
    try:
        if cat:
            r = http_json(f"https://opentdb.com/api.php?amount=30&category={cat}&type=multiple")
            src = [{"q": html.unescape(x["question"]), "a": html.unescape(x["correct_answer"]),
                    "w": [html.unescape(w) for w in x["incorrect_answers"]]} for x in r.get("results", [])]
            raw = gemini("Переклади українською питання вікторини, природно й точно. Власні назви (фільми, гурти, міста) — "
                         "як прийнято українською, за потреби з оригіналом у дужках. Для кожного додай коротке цікаве "
                         "пояснення правильної відповіді (до 150 символів). Поверни лише JSON-масив у тому ж порядку: "
                         "[{\"q\": \"питання\", \"a\": \"правильна\", \"w\": [\"3 неправильні\"], \"e\": \"пояснення\"}].\n\n"
                         + json.dumps(src, ensure_ascii=False), json_mode=True, max_tokens=12000)
            if not raw:                                # ШІ недоступний — тиждень англійською, переклад пізніше
                raw = json.dumps([{**x, "e": ""} for x in src], ensure_ascii=False)
                en_ = True
        else:
            raw = gemini(f"Склади 25 різних цікавих питань для вікторини українською на тему: {QUIZ_GEN[code]}. "
                         "Лише перевірені факти, без двозначностей; 4 варіанти відповіді, одна правильна. До кожного — коротке "
                         "пояснення (до 150 символів). Поверни лише JSON-масив: [{\"q\": \"питання\", \"a\": \"правильна\", "
                         "\"w\": [\"3 неправильні\"], \"e\": \"пояснення\"}].", json_mode=True, relaxed=(code in ("sex", "tech", "oral", "anal", "toys")), max_tokens=12000)
        for x in json.loads(raw or "[]"):
            opts = [str(x.get("a", ""))] + [str(w) for w in (x.get("w") or [])][:3]
            if len(opts) != 4 or not x.get("q") or any(not o or len(o) > 100 for o in opts) or len(x["q"]) > 280:
                continue
            order = list(range(4)); random.shuffle(order)
            qs.append({"q": x["q"], "o": [opts[i] for i in order], "c": order.index(0), "e": str(x.get("e") or "")[:190]})
    except Exception as e:
        print(f"Вікторина {code}: {err_text(e)[:120]}")
    if len(qs) >= 15:
        pool["themes"][code] = {"name": name, "week": wk, "ai": cat is None, "en": en_, "q": qs}
        QUIZ_FILE.write_text(json.dumps(pool, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"Вікторина: тема «{name}» — {len(qs)} питань")
    else:
        pool["pause"] = _time.time() + 12 * 3600
        QUIZ_FILE.write_text(json.dumps(pool, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"Вікторина: тема «{name}» — замало питань ({len(qs)}), наступна спроба через 12 год")


# ---------- Акції Сільпо (магазин, обраний у ⚙️) ----------
SILPO_API = "https://sf-ecom-api.silpo.ua"
SKIP_PROMO = re.compile(r"\d\s*\+\s*\d|друг(ий|у)|при купівлі|при покупці|персональн", re.I)
CAT_EMOJI = [("м'яс", "🥩"), ("мяс", "🥩"), ("риб", "🐟"), ("молоч", "🥛"), ("сир", "🧀"), ("яйц", "🥚"),
             ("овоч", "🥦"), ("фрукт", "🍎"), ("хліб", "🍞"), ("випіч", "🥐"), ("солод", "🍫"), ("снек", "🍿"),
             ("кав", "☕"), ("чай", "🍵"), ("напо", "🥤"), ("вод", "💧"), ("алкогол", "🍷"), ("вин", "🍷"),
             ("пив", "🍺"), ("заморож", "🧊"), ("бакал", "🥫"), ("консерв", "🥫"), ("ковбас", "🌭"),
             ("кулінар", "🍱"), ("побут", "🧴"), ("гігієн", "🧼"), ("космет", "💄"), ("дит", "🧸"),
             ("тварин", "🐾"), ("дім", "🏠")]


def silpo_get(path: str, **query) -> dict:
    q = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
    req = urllib.request.Request(f"{SILPO_API}{path}" + (f"?{q}" if q else ""), headers={
        "accept": "application/json", "accept-language": "uk,en;q=0.9", "origin": "https://silpo.ua",
        "referer": "https://silpo.ua/",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _find_store(obj, needle: str, path: str = "") -> list[tuple[str, dict]]:
    """Рекурсивно шукає у відповіді API об'єкти, де будь-яке текстове поле містить needle."""
    out = []
    if isinstance(obj, dict):
        if any(isinstance(v, str) and needle.lower() in v.lower() for v in obj.values()):
            out.append((path, obj))
        for k, v in obj.items():
            out += _find_store(v, needle, f"{path}.{k}")
    elif isinstance(obj, list):
        for n_, v in enumerate(obj[:2000]):
            out += _find_store(v, needle, f"{path}[{n_}]")
    return out


def silpo_probe_pickup() -> tuple[str, str] | None:
    """Шукаємо типовий фізичний магазин серед точок самовивозу (кілька можливих запитів)."""
    ext = "https://sf-external-api.silpo.ua"
    cands = [(SILPO_API, "/v1/uk/branches", {"deliveryType": "SelfPickup"}),
             (SILPO_API, "/v1/branches", {"deliveryType": "SelfPickup"}),
             (SILPO_API, "/v1/self-pickup/branches", {}), (SILPO_API, "/v2/self-pickup/branches", {}),
             (SILPO_API, "/v1/uk/self-pickup/branches", {}), (SILPO_API, "/v1/branches/self-pickup", {}),
             (SILPO_API, "/v1/polygons/self-pickup", {"latitude": SILPO_LAT, "longitude": SILPO_LON}),
             (SILPO_API, "/v1/self-pickup", {"latitude": SILPO_LAT, "longitude": SILPO_LON}),
             (ext, "/v1/uk/stores", {}), (ext, "/v1/stores", {}), (ext, "/api/v1/stores", {}),
             (ext, "/v1/uk/shops", {}), (ext, "/v1/branches", {})]
    for base, path, q in cands:
        url = f"{base}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        try:
            req = urllib.request.Request(url, headers={"accept": "application/json", "origin": "https://silpo.ua",
                                                       "referer": "https://silpo.ua/", "user-agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
        except Exception as e:
            print(f"Сільпо пошук магазину: {url} → {err_text(e)[:80]}")
            continue
        found = _find_store(data, SILPO_STORE)
        print(f"Сільпо пошук магазину: {url} → OK, знайдено «{SILPO_STORE}»: {len(found)}")
        for pth, o in found[:3]:
            print(f"   {pth}: {json.dumps(o, ensure_ascii=False)[:300]}")
        for _, o in found:
            bid = o.get("branchId") or o.get("id") or o.get("storeId") or o.get("filialId")
            if bid:
                return str(bid), "SelfPickup"
    return None


def silpo_branch(st: dict) -> tuple[str, str] | None:
    """Магазин: обраний у ⚙️ → ручний SILPO_BRANCH → типовий магазин (самовивіз) → онлайн-магазин за координатами."""
    if SILPO_BRANCH:
        return SILPO_BRANCH, "SelfPickup"
    if st.get("silpo_branch") and (st["silpo_branch"].get("store") or st.get("silpo_probe") == today_str()):
        return st["silpo_branch"]["id"], st["silpo_branch"]["type"]
    if st.get("silpo_probe") != today_str():          # пошук фізичного магазину — не частіше разу на день
        st["silpo_probe"] = today_str()
        found = silpo_probe_pickup()
        if found:
            st["silpo_branch"] = {"id": found[0], "type": found[1], "name": "Сільпо (типовий магазин)", "store": True}
            st.pop("silpo_last", None)
            st.pop("silpo_week", None)
            print("Сільпо: знайдено типовий магазин — перемикаюсь на нього")
            return found
    try:
        modes = silpo_get("/v1/polygons/contains/all", latitude=SILPO_LAT, longitude=SILPO_LON)
        modes = modes if isinstance(modes, list) else (modes.get("items") or [modes])
        print("Сільпо, магазини поруч: " + "; ".join(f"{m.get('name')} ({m.get('deliveryType')})" for m in modes))
        m = next((m for m in modes if SILPO_STORE.lower() in str(m.get("name", "")).lower()), None) or \
            next((m for m in modes if m.get("deliveryType") == "DeliveryHome"), modes[0])
        st["silpo_branch"] = {"id": m["branchId"], "type": m.get("deliveryType") or "DeliveryHome",
                              "name": "онлайн-магазин Сільпо", "store": False}
        print(f"Сільпо: типовий магазин не знайдено — беру «{m.get('name')}»")
        return m["branchId"], st["silpo_branch"]["type"]
    except Exception as e:
        print(f"Сільпо, магазин: {err_text(e)}")
        return None


def today_str() -> str:
    return datetime.now(TZ).date().isoformat()


SILPO_ALLCATS: list = []                                    # повне дерево категорій (для підкатегорій)


def silpo_categories(branch: str) -> list[dict]:
    data = silpo_get(f"/v1/uk/branches/{branch}/categories")
    cats = data.get("items") if isinstance(data, dict) else data
    SILPO_ALLCATS[:] = cats or []
    return [c for c in (cats or []) if not c.get("parentId")]


def silpo_subcat(top_id, leaf_slug: str) -> tuple:
    """Підкатегорія 2-го рівня для товару (за slug кінцевої категорії): (slug, назва)."""
    by_slug = {c.get("slug"): c for c in SILPO_ALLCATS}
    by_id = {c.get("id"): c for c in SILPO_ALLCATS}
    c = by_slug.get(leaf_slug)
    while c and c.get("parentId") and c.get("parentId") != top_id:
        c = by_id.get(c.get("parentId"))
    return (c.get("slug"), str(c.get("title") or c.get("name") or "")) if c and c.get("parentId") == top_id else (None, None)


def silpo_products(branch: str, dtype: str, category: str, promo: bool, limit: int = 100, max_pages: int = 30) -> list:
    out = []
    for page in range(max_pages):
        data = silpo_get(f"/v1/uk/branches/{branch}/products", limit=limit, offset=page * limit, category=category,
                         includeChildCategories="true", deliveryType=dtype, sortBy="popularity",
                         sortDirection="desc", inStock="true", mustHavePromotion="true" if promo else None)
        items = data.get("items") or []
        out += items
        if len(items) < limit or len(out) >= (data.get("total") or 0):
            break
    return out


def p_price(p: dict) -> float:
    return float(p.get("displayPrice") or p.get("price") or 0)


def p_old(p: dict) -> float:
    return float(p.get("displayOldPrice") or p.get("oldPrice") or 0)


# ---------- Етап 4: типи акцій (онлайн, 2+1, гуртом) і дані для «⭐ Обране» ----------
PERSONAL = re.compile(r"персональн|бонус|лише для вас|indiv", re.I)
CARD = re.compile(r"власн\w*\s+рахун|за карт|з карт|картк|loyal|member", re.I)   # ціна з карткою «Власний рахунок»
MULTI_NM = re.compile(r"(\d+)\s*\+\s*(\d+)")
MULTI_ZA = re.compile(r"(\d+)\s*(?:шт\.?\s*)?за\s*ціну\s*(\d+)|(\d+)\s*за\s*ціною\s*(\d+)", re.I)
GURT = re.compile(r"гурт|від\s*\d+\s*шт|при\s+купівлі\s+від|опт", re.I)
ONLINE = re.compile(r"онлайн|online|лише\s+в\s+застосунку|в\s+додатку", re.I)
PROMO_SAMPLES: list = []
KUPUY_SAMPLES: list = []
ALL_PROMOS: list = []                                       # усі акції магазину — для «⭐ Обране»
SEND_ERRS: list = []                                       # помилки надсилання (щоб відрізнити збій мережі від неправильного токена)
VERIFY_DROP = [0]                                           # скільки «знижок» відкинуто перевіркою
SILPO_WHY: dict = {}
SILPO_RFIELDS: list = []                                        # 🧪 назва → чому (не) в підбірці — для адмінки
GURT_SAMPLES: list = []                                     # приклади «гуртом дешевше» для логу
SILPO_BAD: set = set()                                      # товари, про які повідомили «ціна не збігається»
BAD_SEEN: dict = {}                                         # товар із «⚠️» → (назва, категорія) — для перевірки по магазинах


def silpo_probe(st: dict, main_branch: str) -> None:
    """«Слідопит»: для товарів із «⚠️» дивимось ціну в 8 найближчих магазинах (доставка й самовивіз) — щоб знайти, який магазин бачить сайт."""
    stores = (st.get("silpo_stores") or {}).get("kyiv") or []
    me = next((x for x in stores if x[0] == main_branch), None)
    print(f"Сільпо: основний магазин для цін — {me[1] if me else main_branch}")
    if not me or not BAD_SEEN:
        return
    near = sorted(stores, key=lambda x: (x[2] - me[2]) ** 2 + (x[3] - me[3]) ** 2)[:8]
    for pid, (title, slug) in list(BAD_SEEN.items())[:3]:
        out = []
        for b in near:
            for dt in ("DeliveryHome", "SelfPickup"):
                try:
                    hit = next((x for x in silpo_products(b[0], dt, slug, False, max_pages=4) if str(x.get("id")) == pid), None)
                except Exception:
                    hit = None
                if hit:
                    out.append(f"{b[1][:32]} [{'дост' if dt == 'DeliveryHome' else 'самов'}]: {p_price(hit):g}" + (f"/{p_old(hit):g}" if p_old(hit) else ""))
        print(f"Сільпо слідопит «{title[:40]}»: " + (" · ".join(out) or "не знайдено в сусідніх магазинах"))


SILPO_MARKET = re.compile(r"nova.?po[sš]h?ta|novaposhta|нова\s*пошта|новою\s*поштою|marketplace|маркетплейс|seller|продавець|partner|партнер", re.I)


def silpo_excluded(p_: dict) -> str:
    """Чому товар не показуємо: доставка Новою поштою / маркетплейс (інші ціни, ніж у магазині) або акція без коду."""
    raw = json.dumps({k: v for k, v in p_.items() if k not in ("images", "description", "title")}, ensure_ascii=False)
    if SILPO_MARKET.search(raw) or SILPO_MARKET.search(str(p_.get("deliveryType") or "")):
        return "маркетплейс / Нова пошта"
    ids = [x.get("id") for x in (p_.get("promotions") or []) if isinstance(x, dict) and x.get("type") != "set"]
    if not ids and not (p_.get("promos") or p_.get("specialPrices")):
        return "знижка без коду акції"
    return ""
SILPO_DTYPE = "DeliveryHome"                                # ціни Сільпо — для доставки (як бачить користувач на сайті)


def _num_fields(o, out, path=""):
    """Усі числові поля акції (щоб знайти ціну за штуку для «гуртом дешевше»)."""
    if isinstance(o, dict):
        for k, v in o.items():
            _num_fields(v, out, f"{path}.{k}")
    elif isinstance(o, list):
        for v in o[:5]:
            _num_fields(v, out, path)
    elif isinstance(o, (int, float)) and not isinstance(o, bool):
        out.append((path.lower(), float(o)))


def promo_kind(p_: dict) -> tuple | None:
    """(тип, ціна за шт, стара ціна, знижка %, позначка) або None. Тип: direct | online | multi | gurt."""
    price, old = p_price(p_), p_old(p_)
    pr = [x for x in (p_.get("promotions") or []) if isinstance(x, dict)]
    ids = [str(x.get("id") or "") for x in pr if x.get("type") != "set"]   # коди акцій Сільпо (set — кешбек-програми, не знижка)
    text = " ".join(str(x.get("title") or x.get("name") or x.get("description") or "") for x in pr) + " " + " ".join(ids)
    if len(PROMO_SAMPLES) < 12 and pr:
        sig = json.dumps(pr[:2], ensure_ascii=False)[:300]
        if sig not in PROMO_SAMPLES:
            PROMO_SAMPLES.append(sig)
    if not price or PERSONAL.search(text):
        return None
    m_nth = re.search(r"кожн\w*\s*(\d+)\s*-?\s*[ауої]?\b|(\d+)\s*-?\s*[ауої]?\s*(?:од|шт|товар)\w*\s*(?:за|зі\s+знижк)", text, re.I)
    kupuy = "kupuy_ta_zaoshadjuy" in ids
    if kupuy and len(KUPUY_SAMPLES) < 3:              # 🔎 сирі дані «Купуй та заощаджуй» — у лог, щоб бачити всі варіанти (2-а, 3-я, −50% на другу…)
        KUPUY_SAMPLES.append(1); print(f"Сільпо «Купуй та заощаджуй» (приклад): {json.dumps({k_: p_.get(k_) for k_ in p_ if k_ not in ('icon', 'image', 'images', 'description')}, ensure_ascii=False)[:900]}")
    if old and price < old * 0.6 and (m_nth or (kupuy and price < old * 0.15)):
        if m_nth and m_nth.group(2):
            m_nth = type("M", (), {"group": lambda self, i, v=m_nth.group(2): v})()
        # 🎁 «0.19 грн за кожну 2-у од» (Сільпо «Купуй та заощаджуй»): ціна — лише за N-ту одиницю, решта — за звичайною
        n = int(m_nth.group(1)) if m_nth else 2
        if 2 <= n <= 10:
            unit = (old * (n - 1) + price) / n
            if unit < old * 0.97:
                return ("multi", round(unit, 2), old, (old - unit) / old * 100, f"🎁 {n}-а за {price:g} ₴")
    if old and price < old * 0.15:                    # «−85% і більше» без розпізнаної акції — найчастіше різні одиниці (за 1 г / за кг) або збій даних
        SILPO_WHY[str(p_.get("title") or "")[:90]] = f"неправдоподібна знижка ({price:g} проти {old:g} ₴) — схоже на різні одиниці ціни"
        return None
    if p_.get("isAvailable") is False or p_.get("available") is False or p_.get("inStock") is False or \
            str(p_.get("stock", "x")) in ("0", "0.0") or p_.get("quantity") == 0:
        return None                                   # немає в наявності — не показуємо
    today_ = datetime.now(TZ).date().isoformat()
    for x in pr:                                      # акція з датою закінчення, що минула — не показуємо
        for k_, v_ in x.items():
            if re.search(r"end|to$|till|finish|until", str(k_), re.I) and re.match(r"\d{4}-\d{2}-\d{2}", str(v_ or "")):
                if str(v_)[:10] < today_:
                    return None
    m = MULTI_NM.search(text)
    if m:                                             # 2+1: платите за N, отримуєте N+M
        n, k = int(m.group(1)), int(m.group(2))
        if 0 < k <= n + k and n + k <= 20:
            unit = price * n / (n + k)
            return ("multi", round(unit, 2), price, k / (n + k) * 100, f"🎁 {n}+{k}")
    m = MULTI_ZA.search(text)
    if m:                                             # «3 за ціною 2»
        g = [x for x in m.groups() if x]
        n, k = int(g[0]), int(g[1])
        if n > k > 0:
            unit = price * k / n
            return ("multi", round(unit, 2), price, (n - k) / n * 100, f"🎁 {n} за ціною {k}")
    sp_ = [x for x in (p_.get("specialPrices") or []) if isinstance(x, dict)]
    if sp_:                                           # 📦 «гуртом дешевше»: спецціна від N шт (окреме поле Сільпо, без «старої» ціни)
        if len(GURT_SAMPLES) < 3:
            GURT_SAMPLES.append(json.dumps(sp_[:2], ensure_ascii=False)[:200]); print(f"Сільпо гуртом (приклад): {str(p_.get('title'))[:40]} | ціна {price} | {GURT_SAMPLES[-1]}")
        best = None
        for x in sp_:
            cnt = next((int(float(x[k_])) for k_ in ("count", "quantity", "minCount", "minQuantity", "amount", "qty") if str(x.get(k_, "")).replace(".", "", 1).isdigit()), 0)
            val = next((float(x[k_]) for k_ in ("price", "value", "displayPrice", "specialPrice", "unitPrice") if isinstance(x.get(k_), (int, float)) or str(x.get(k_, "")).replace(".", "", 1).isdigit()), 0)
            if cnt < 2 or not val:
                continue
            unit = val if val < price else (val / cnt if val / cnt < price else 0)   # «69,99 від 3 шт» або «209,97 за 3 шт»
            if unit and (best is None or unit < best[0]):
                best = (unit, cnt)
        if best:
            onl = " · 🌐 онлайн" if "only_online" in ids else ""
            return ("gurt", round(best[0], 2), price, (price - best[0]) / price * 100, f"📦 від {best[1]} шт — {best[0]:.2f} ₴/шт{onl}")
    if GURT.search(text):                             # гуртом дешевше — шукаємо нижчу ціну за штуку в даних акції
        nums = []
        for x in pr:
            _num_fields(x, nums)
        unit = min((v for k_, v in nums if "price" in k_ or "ціна" in k_ or "value" in k_
                    if 0 < v < price), default=None)
        if unit:
            return ("gurt", round(unit, 2), price, (price - unit) / price * 100, "📦 гуртом дешевше")
        return None
    if old and old > price:
        if CARD.search(text):                         # знижка лише з карткою лояльності — сайт без входу покаже повну ціну
            return ("card", price, old, (old - price) / old * 100, "💳 з карткою «Власний рахунок»")
        if "only_online" in ids or ONLINE.search(text):  # ціна лише в онлайн-замовленні (на полиці — повна)
            return ("online", price, old, (old - price) / old * 100, "🌐 лише онлайн-замовлення")
        return ("direct", price, old, (old - price) / old * 100, "")
    return None


TRM = {"а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie", "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i",
       "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh",
       "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "iu", "я": "ia", "ы": "y", "э": "e", "ё": "e", "ъ": ""}


def fflat(s: str) -> str:
    """Як у Worker: нижній регістр, транслітерація, без подвоєнь — для пошуку обраного з помилками."""
    s = re.sub(r"[’ʼ`']", "", str(s or "").lower())
    s = " ".join(re.sub(r"[^a-zа-яіїєґё0-9 ]+", " ", s).split())
    s = "".join(TRM.get(c, c) for c in s).replace("kh", "h").replace("ts", "z").replace("h", "g")
    s = re.sub(r"[yi]+", "i", s)
    return re.sub(r"(.)\1+", r"\1", s)


def fav_match(f: dict, it: list) -> bool:
    t, v = f.get("t"), f.get("v")
    if t == "p":
        return it[0] == v
    if t == "c":
        return fflat(it[3]) == fflat(v)
    if t == "b":
        return fflat(it[2]) == fflat(v)
    fv = fflat(v).replace(" ", "")
    return fflat(v) in fflat(it[1]) or fflat(v) in fflat(it[2]) or fv in fflat(it[1]).replace(" ", "") or fv in fflat(it[2]).replace(" ", "")


FAVS: dict = {}


# ---------- 🔥 Фільми 18+: каталог студійних релізів (StashDB — популярність, ThePornDB — постери й трейлери) ----------
TPDB_KEY = (os.environ.get("TPDB_KEY") or "").strip()
STASHDB_KEY = (os.environ.get("STASHDB_KEY") or "").strip()
X18_EXCL = re.compile(r"\b(teens?|18\s*y|eighteen|young(er)?|youth|school|schoolgirl|student|college|barely|loli|virgin|babysitter|"
                      r"cheerleader|tiny|petite\s*teen|amateur|homemade|home\s*made|hidden\s*cam|spy\s*cam|voyeur|leak(ed)?|revenge|"
                      r"real\s*couple\s*leak|caught|non.?consent|drunk|sleep(ing)?|forced|underage)\b", re.I)
X18_GENRES = {   # код: (назва, регулярка тегів/назви, у «Мікс»?)
    "rom": ("💕 Романтика", r"romantic|romance|sensual|lovemaking|passionate", True),
    "cpl": ("👫 Для пар", r"couple", True), "mas": ("💆 Масаж", r"massage", True),
    "lin": ("👙 Білизна", r"lingerie|stocking", True), "wet": ("🛁 Душ і ванна", r"shower|bath|pool", True),
    "out": ("🌴 На природі", r"outdoor|beach|nature", True), "les": ("👭 Лесбі", r"lesbian|girl.?girl", True),
    "ero": ("✨ Еротика", r"erotic|softcore|glamour|solo", True), "pov": ("👀 POV", r"\bpov\b", True),
    "lat": ("💃 Латина", r"latina", True), "asi": ("🌸 Азійки", r"asian", True), "blo": ("👱‍♀️ Блондинки", r"blonde", True),
    "rpl": ("🎭 Рольові сюжети", r"role.?play|\bstep|cosplay", False), "bds": ("⛓ BDSM", r"bdsm|bondage|domination|dominatrix|submission|fetish|rough|spanking", False)}
X18_WOMEN = re.compile(r"bellesa|lust|joymii|x-art|hegre|met.?art|viv thomas|femjoy|wow\s*girls|ultra\s*films|babes|sensual", re.I)
X18_SECTIONS = ["mix", "new", "best", "women"] + list(X18_GENRES)


def stash_gql(query: str, variables: dict) -> dict:
    r = http_json("https://stashdb.org/graphql", {"query": query, "variables": variables}, headers={"ApiKey": STASHDB_KEY})
    if r.get("errors"):
        raise RuntimeError(str(r["errors"])[:300])
    return r.get("data") or {}


STASH_Q = """query($input: SceneQueryInput!){ queryScenes(input:$input){ count scenes{ id title %s details duration
 urls{ url site{ name } } images{ url width height } studio{ name } performers{ performer{ name gender } } tags{ name } } } }"""


def stash_scenes(sort: str, page: int, per: int = 100) -> list:
    for date_f in ("release_date", "date"):          # схема StashDB змінювалась — пробуємо обидва поля дати
        try:
            d = stash_gql(STASH_Q % date_f, {"input": {"page": page, "per_page": per, "sort": sort, "direction": "DESC"}})
            out = (d.get("queryScenes") or {}).get("scenes") or []
            for s_ in out:
                s_["_date"] = s_.get(date_f) or ""
            return out
        except Exception as e:
            err = str(e)
    print(f"StashDB ({sort}): {err[:200]}")
    return []


def x18_item(s_: dict, rank: int) -> dict | None:
    tags = [t.get("name", "") for t in (s_.get("tags") or [])]
    title, studio = str(s_.get("title") or ""), str((s_.get("studio") or {}).get("name") or "")
    if not title or X18_EXCL.search(title) or any(X18_EXCL.search(t) for t in tags):
        return None                                   # виключення — до будь-якого сортування
    imgs = sorted(s_.get("images") or [], key=lambda i: -(i.get("width") or 0))
    perf = [p["performer"]["name"] for p in (s_.get("performers") or []) if (p.get("performer") or {}).get("name")][:4]
    url = next((u.get("url") for u in (s_.get("urls") or []) if u.get("url")), "")
    return {"k": s_.get("id"), "t": title[:120], "s": studio, "d": (s_.get("_date") or "")[:10], "p": perf, "g": tags[:10],
            "img": imgs[0]["url"] if imgs else "", "imgs": [i["url"] for i in imgs[:6]], "tr": "", "u": url, "r": rank}


def tpdb_enrich(it: dict) -> None:
    """Постер, фон і трейлер із ThePornDB (пошук за студією й назвою)."""
    if not TPDB_KEY:
        return
    try:
        r = http_json("https://api.theporndb.net/scenes?" + urllib.parse.urlencode({"parse": f"{it['s']} {it['t']}", "per_page": 1}),
                      headers={"Authorization": f"Bearer {TPDB_KEY}", "Accept": "application/json"})
        d = (r.get("data") or [None])[0]
        if not d or fflat(d.get("title", ""))[:20] != fflat(it["t"])[:20]:
            return
        poster = d.get("poster") or (d.get("posters") or {}).get("large") or d.get("image")
        bg = (d.get("background") or {}).get("large") or (d.get("background") or {}).get("full")
        if poster:
            it["img"] = poster
        if bg and bg not in it["imgs"]:
            it["imgs"] = [bg] + it["imgs"][:5]
        it["tr"] = d.get("trailer") or ""
        it["u"] = d.get("url") or it["u"]
    except Exception as e:
        print(f"ThePornDB: {err_text(e)[:120]}")


def x18_refresh(st: dict, now: datetime) -> None:
    """Раз на 6 год оновлюємо по 2 розділи (пул ~40 кандидатів) і передаємо в Cloudflare (у репозиторій — ні)."""
    if not (STASHDB_KEY and WORKER_MODE):
        return
    xs = st.setdefault("x18_at", {})
    todo = sorted(X18_SECTIONS, key=lambda k: xs.get(k, ""))[:2]
    todo = [k for k in todo if not xs.get(k) or (now - datetime.fromisoformat(xs[k])) > timedelta(hours=6)]
    if not todo:
        return
    if "x18_trend" not in X18_CACHE:                 # популярне (TRENDING) і нове (DATE) — один раз за запуск
        X18_CACHE["x18_trend"] = [s_ for pg in (1, 2, 3) for s_ in stash_scenes("TRENDING", pg)]
        X18_CACHE["x18_new"] = [s_ for pg in (1, 2) for s_ in stash_scenes("DATE", pg)]
        print(f"StashDB: популярних {len(X18_CACHE['x18_trend'])}, нових {len(X18_CACHE['x18_new'])}")
        if X18_CACHE["x18_trend"][:1]:
            print(f"StashDB приклад полів: {list(X18_CACHE['x18_trend'][0].keys())}")
    trend = [x for i, s_ in enumerate(X18_CACHE["x18_trend"]) if (x := x18_item(s_, i))]
    new = [x for i, s_ in enumerate(X18_CACHE["x18_new"]) if (x := x18_item(s_, i))]
    in_g = lambda it, code: re.search(X18_GENRES[code][1], " ".join(it["g"]) + " " + it["t"], re.I)
    adult_only = lambda it: any(in_g(it, c) for c, v in X18_GENRES.items() if not v[2])
    for sec in todo:
        if sec == "new":
            pool = [it for it in new if not adult_only(it)]
        elif sec == "best":
            pool = [it for it in trend if not adult_only(it)]
        elif sec == "mix":
            pool = [it for it in trend[:120] + new[:60] if not adult_only(it)]
        elif sec == "women":
            pool = [it for it in trend + new if X18_WOMEN.search(it["s"]) or in_g(it, "rom") or in_g(it, "cpl")]
        else:
            pool = [it for it in trend + new if in_g(it, sec)]
        pool = list({it["k"]: it for it in pool}.values())[:40]
        for it in pool[:20]:
            tpdb_enrich(it)                           # постер/трейлер — для перших 20
        try:
            http_json(f"{SYNC_URL}/x18push?key={urllib.parse.quote(SYNC_KEY)}", {"sec": sec, "items": pool})
            xs[sec] = now.isoformat()
            print(f"Фільми 18+: розділ {sec} — {len(pool)} кандидатів")
        except Exception as e:
            print(f"Фільми 18+ ({sec}): {err_text(e)[:120]}")


X18_CACHE: dict = {}


# ---------- 🛍 Знижки в ТЦ (Київ, Вінниця): сторінки акцій ТЦ → ШІ витягує структуру → лише чинні ----------
MALLS = {   # (назва, варіанти адреси — перший, що відкриється). Лише Київ.
    "kyiv": [("Lavina Mall", "https://lavinamall.ua|https://lavina.com.ua|https://www.lavinamall.com.ua"),
             ("Blockbuster Mall", "https://blockbuster.ua|https://blockbustermall.com.ua"),
             ("Gulliver", "https://gulliver.ua|https://gulliver.com.ua"), ("Respublika Park", "https://respublikapark.com.ua"),
             ("River Mall", "https://rivermall.com.ua"), ("Retroville", "https://retroville.ua|https://www.retroville.ua|https://retroville.kiev.ua"),
             ("Dream Town", "https://dreamtown.ua"), ("SkyMall", "https://skymall.ua"), ("Globus", "https://globus.com.ua"),
             ("Ocean Mall", "https://oceanmall.com.ua|https://oceanmall.ua"), ("Ocean Plaza", "https://oceanplaza.com.ua"),
             ("Smart Plaza", "https://smartplaza.com.ua"), ("Караван", "https://karavan.com.ua|https://www.karavan.com.ua"),
             ("Метрополіс", "https://metropolis.com.ua|https://metropolis.kiev.ua"), ("Променада", "https://promenada.com.ua|https://promenadapark.com.ua"),
             ("Квадрат Neo", "https://kvadrat.com.ua|https://kvadratneo.com.ua"), ("Комод", "https://komod.kiev.ua|https://komod.ua"),
             ("Городок Gorodok", "https://gorodok.com.ua|https://gorodok.ua"), ("Атмосфера", "https://atmosfera.ua|https://atmosfera.kiev.ua"),
             ("Cosmopolite", "https://cosmopolite.ua|https://cosmopolite.kiev.ua"), ("Більшовик / Rive Gauche", "https://rivegauche.com.ua")]}
WOMEN_BRANDS = [   # білизна й жіночий одяг — онлайн і мережі магазинів (акції чинні по всій Україні)
    ("Intimissimi", "https://www.intimissimi.com/ua|https://intimissimi.com.ua", "👙 білизна · 🏪 + 🌐"),
    ("Women'secret", "https://womensecret.com/ua|https://womensecret.ua", "👙 білизна · 🏪 + 🌐"),
    ("Milavitsa", "https://milavitsa.ua|https://milavitsa.com.ua", "👙 білизна · 🏪 + 🌐"),
    ("Anabel Arto", "https://anabelarto.com|https://anabelarto.ua", "👙 білизна · 🏪 + 🌐"),
    ("Jasmine", "https://jasminelingerie.com|https://jasmine-lingerie.com.ua", "👙 білизна · 🌐"),
    ("Calzedonia", "https://www.calzedonia.com/ua|https://calzedonia.ua", "👙 білизна · 🏪 + 🌐"),
    ("Reserved", "https://www.reserved.com/ua/uk|https://reserved.ua", "👗 одяг · 🏪 + 🌐"),
    ("Mohito", "https://www.mohito.com/ua/uk|https://mohito.ua", "👗 одяг · 🏪 + 🌐"),
    ("Sinsay", "https://www.sinsay.com/ua/uk", "👗 одяг · 🏪 + 🌐"),
    ("Kasta", "https://kasta.ua", "👗 одяг · 🌐"), ("Answear", "https://answear.ua", "👗 одяг · 🌐"),
    ("EVA", "https://eva.ua", "🌸 косметика · 🏪 + 🌐"), ("Watsons", "https://www.watsons.ua", "🌸 косметика · 🏪 + 🌐"),
    ("Pandora", "https://pandora.ua|https://ua.pandora.net", "💍 ювелірка · 🏪 + 🌐"), ("Zarina", "https://zarina.ua", "💍 ювелірка · 🏪 + 🌐")]
TC_CATS = ["білизна", "одяг", "взуття", "ювелірка", "парфуми й косметика", "аксесуари", "техніка", "дитяче", "дім", "спорт", "їжа й кафе",
           "іграшки 18+", "інше"]
TC_WOMEN = {"білизна": 0, "одяг": 1, "ювелірка": 2, "парфуми й косметика": 3, "взуття": 4, "аксесуари": 5}   # жіночі — вище
SEX_SHOPS = [   # секс-шопи (онлайн і мережі магазинів) — варіанти адреси через «|»
    ("No Taboo", "https://notaboo.com.ua|https://no-taboo.com.ua|https://aaaa.in.ua", "🏪 мережа магазинів + онлайн"),
    ("Полуничка", "https://polunichka.ua|https://www.polunichka.shop", "🏪 мережа магазинів + онлайн"),
    ("Насолода", "https://www.nasoloda.shop|https://nasoloda.ua", "🏪 магазини + онлайн"),
    ("Lovespace", "https://lovespace.ua", "🏪 магазини + онлайн"), ("Афродіта / Erotikon", "https://erotikon.com.ua", "🏪 інтим-бутики + онлайн"),
    ("Амурчик", "https://amurchik.ua", "🌐 онлайн"), ("Intimka", "https://intimka.ua|https://intimka.com.ua", "🌐 онлайн"),
    ("Перчинка", "https://perchinka.ua", "🌐 онлайн"), ("TopSexShop", "https://topsexshop.com.ua", "🌐 онлайн"),
    ("Candor Place", "https://candorplace.com", "🌐 онлайн · преміум"), ("Світ Інтиму", "https://mir-intima.ua", "🏪 магазини + онлайн"),
    ("iSex", "https://isex.com.ua", "🌐 онлайн"), ("Toppers", "https://toppers.ua", "🌐 онлайн · преміум (Womanizer, We-Vibe, LELO)"),
    ("Pestoshchi", "https://pestoshchi.com", "🌐 онлайн · білизна"), ("Shop-Sex", "https://shop-sex.com.ua", "🌐 онлайн"),
    ("Sex-Shop.ua", "https://sex-shop.ua", "🌐 онлайн"), ("Kazanova", "https://kazanova.ua", "🏪 магазин + онлайн"),
    ("Sextoys", "https://sextoys.com.ua", "🌐 онлайн"), ("Sexify", "https://sexify.com.ua", "🌐 онлайн")]
PROMO_LINK = re.compile(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', re.I | re.S)
PROMO_WORD = re.compile(r"акці|знижк|sale|promo|offer|aktsi|akci|skidk|розпродаж", re.I)


def tc_get(url: str) -> str:
    """Сторінка сайту; якщо в сайту проблемний SSL-сертифікат — повтор без суворої перевірки (лише читання публічних сторінок)."""
    try:
        return http_text(url)
    except Exception as e:
        if "CERTIFICATE" not in str(e).upper() and "SSL" not in str(e).upper():
            raise
        import ssl
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30, context=ssl._create_unverified_context()) as r:
            return r.read().decode("utf-8", "replace")


def tc_root(roots: str) -> str:
    """Перший робочий варіант адреси ТЦ / магазину (і старт таймера сайту — не довше 45 с)."""
    TC_SITE_T0["t"] = _time.time()
    print(f"   … {roots.split('|')[0]}", flush=True)       # живий лог: який сайт зараз
    last = None
    for r_ in roots.split("|"):
        try:
            tc_get(r_)
            return r_
        except Exception as e:
            last = e
    raise last or RuntimeError("немає адреси")


PROMO_PATHS = ["/akcii", "/aktsii", "/aktsiyi", "/ua/akcii", "/promo", "/ua/promo", "/sales", "/sale", "/actions", "/ua/actions", "/offers"]


def promo_score(html_: str) -> int:
    t = strip_html(html_).lower()
    return t.count("%") + 3 * len(re.findall(r"знижк|акці|розпродаж|sale|-\d{2}\s*%", t))


def tc_promo_url(root: str) -> str | None:
    """Сторінка акцій: кандидати з посилань головної + типові адреси; беремо ту, де найбільше ознак акцій."""
    page = tc_get(root)
    cands = []
    for href, txt in PROMO_LINK.findall(page):
        t = strip_html(txt)
        if PROMO_WORD.search(t) or PROMO_WORD.search(href):
            url = urllib.parse.urljoin(root + "/", href)
            if urllib.parse.urlparse(url).netloc.replace("www.", "") == urllib.parse.urlparse(root).netloc.replace("www.", ""):
                cands.append(url)
    cands = list(dict.fromkeys(cands))[:3] or [root.rstrip("/") + p_ for p_ in PROMO_PATHS[:3]]
    best, best_s = None, promo_score(page) // 2          # головна — як запасний варіант
    for u in cands:
        try:
            sc = promo_score(tc_get(u))
        except Exception:
            continue
        if sc > best_s:
            best, best_s = u, sc
    return best
    page = tc_get(root)
    best = None
    for href, txt in PROMO_LINK.findall(page):
        t = strip_html(txt)
        if PROMO_WORD.search(t) or PROMO_WORD.search(href):
            url = urllib.parse.urljoin(root + "/", href)
            if urllib.parse.urlparse(url).netloc.split(":")[0].endswith(urllib.parse.urlparse(root).netloc.replace("www.", "")):
                if not best or ("акці" in t.lower() or "знижк" in t.lower()):
                    best = url
                    if "акці" in t.lower():
                        break
    return best


TC_CACHE: dict = {}                                        # сторінка не змінилась — беремо минулий результат без ШІ


TC_SITE_T0 = {"t": 0.0}


def tc_extract(mall: str, url: str, now: datetime) -> list[dict]:
    if TC_SITE_T0["t"] and _time.time() - TC_SITE_T0["t"] > 75:
        raise RuntimeError("сайт відповідає надто довго (>75 с) — пропущено")
    page = tc_get(url)
    h = hashlib.md5(strip_html(page)[:14000].encode()).hexdigest()[:12]
    old = TC_CACHE.get(url)
    if old and old.get("h") == h and old.get("items") is not None:
        TC_STATS["cached"] += 1
        return [dict(x) for x in old["items"]]
    TC_STATS["ai"] += 1
    links = []
    for href, txt in PROMO_LINK.findall(page)[:400]:
        t = strip_html(txt)[:80]
        if t and len(t) > 3:
            links.append(f"{t} → {urllib.parse.urljoin(url, href)}")
    text = strip_html(page)[:14000]
    raw = gemini(f"Сьогодні {now:%Y-%m-%d}. Це сторінка акцій торгового центру «{mall}». Витягни ВСІ акції магазинів. "
                 "Для кожної: shop (назва магазину), offer (коротко українською, що за акція), discount (наприклад «−30%» або «2+1», якщо є), "
                 "start і end (YYYY-MM-DD; якщо не вказано — порожньо), url (посилання на сторінку акції зі списку посилань, якщо є), "
                 "status: «active» — з тексту ЯВНО видно, що акція діє сьогодні (є чинний термін або «постійна», «до кінця місяця», «лише сьогодні»), "
                 "«ended» — закінчилась, «unknown» — неможливо зрозуміти, чи діє (стара новина, архів). Якщо це актуальний перелік акцій магазину/ТЦ "
                 "(не архів і не новина з минулою датою), а термін просто не вказано — status «active»; "
                 f"category (одне з: {', '.join(TC_CATS)}). Не вигадуй — лише те, що є на сторінці. Поверни лише JSON-масив.\n\n"
                 f"ТЕКСТ СТОРІНКИ:\n{text}\n\nПОСИЛАННЯ:\n" + "\n".join(links[:250]), json_mode=True, max_tokens=4000)
    try:
        arr = json.loads(raw or "[]")
    except Exception:
        return []
    out = []
    for x in arr if isinstance(arr, list) else []:
        shop, offer = str(x.get("shop") or "").strip(), str(x.get("offer") or "").strip()
        if not shop or not offer:
            continue
        out.append({"mall": mall, "shop": shop[:60], "offer": offer[:160], "disc": str(x.get("discount") or "")[:20],
                    "start": str(x.get("start") or "")[:10], "end": str(x.get("end") or "")[:10],
                    "url": str(x.get("url") or url)[:300], "cat": x.get("category") if x.get("category") in TC_CATS else "інше",
                    "status": str(x.get("status") or "unknown")})
    if raw:                                           # кешуємо лише успішну відповідь ШІ
        TC_CACHE[url] = {"h": h, "items": out}
    return out


TC_STATS = {"ai": 0, "cached": 0}


def tc_valid(it: dict, today: str, first_seen: str, now: datetime) -> bool:
    """Показуємо лише точно чинні: є дата закінчення й вона не минула, або сторінка прямо каже «діє зараз» (тоді ≤ 14 днів)."""
    if it.get("status") == "ended" or (it["start"] and it["start"] > today):
        return False
    if it["end"]:
        return it["end"] >= today
    return it.get("status") == "active" and (now.date() - datetime.fromisoformat(first_seen).date()).days <= 14


TC_MALLS_OFF = True                                   # 16.12: розділ «Знижки в ТЦ» закрито — ТЦ і бренди не збираємо, лише секс-шопи (18+)


def tc_refresh(st: dict, now: datetime, force: bool = False) -> str | None:
    """Двічі на день (≈8:00 і ≈18:00) або за командою /tcnow: усі ТЦ, бренди, секс-шопи; лише чинні акції → Cloudflare."""
    if not WORKER_MODE:
        return None
    slot = f"{now:%Y-%m-%d}-{'am' if now.hour < 14 else 'pm'}"
    if not force and (st.get("tc_slot") == slot or not (8 <= now.hour < 11 or 18 <= now.hour < 21)):
        return None
    st["tc_slot"] = slot
    TC_CACHE.update(st.get("tc_cache") or {})
    today = now.date().isoformat()
    first = st.setdefault("tc_first", {})             # коли акцію вперше побачили (для акцій без дат — максимум 10 днів)
    rep = []
    for city, malls in ({} if TC_MALLS_OFF else MALLS).items():
        items = []
        for mall, root in malls:
            try:
                root = tc_root(root)
                url = tc_promo_url(root) or root
                got = tc_extract(mall, url, now)
                rep.append({"mall": mall, "city": city, "ok": True, "n": len(got), "url": url})
            except Exception as e:
                rep.append({"mall": mall, "city": city, "ok": False, "err": err_text(e)[:80]})
                continue
            for it in got:
                k = hashlib.md5(f"{mall}|{it['shop']}|{it['offer']}".encode()).hexdigest()[:10]
                first.setdefault(k, today)
                it["k"], it["seen"] = k, first[k]
                if not tc_valid(it, today, first[k], now):
                    continue                          # лише точно чинні акції
                items.append(it)
        items.sort(key=lambda x: (x["seen"], -TC_WOMEN.get(x["cat"], 9), x["start"]), reverse=True)
        try:
            http_json(f"{SYNC_URL}/tcpush?key={urllib.parse.quote(SYNC_KEY)}",
                      {"city": city, "items": items[:400], "at": now.strftime("%d.%m %H:%M"), "rep": [r for r in rep if r["city"] == city]})
        except Exception as e:
            print(f"ТЦ ({city}): {err_text(e)[:100]}")
        print(f"ТЦ {city}: чинних акцій {len(items)} · ТЦ відкрилось {sum(1 for r in rep if r['city'] == city and r['ok'])}/{len(malls)}")
    br_items = []                                     # 👙 білизна, жіночий одяг, косметика, ювелірка — бренди (онлайн і магазини)
    for shop, roots, kind in ([] if TC_MALLS_OFF else WOMEN_BRANDS):
        try:
            root = tc_root(roots)
            url = tc_promo_url(root) or root
            got = tc_extract(shop, url, now)
            rep.append({"mall": shop, "city": "brands", "ok": True, "n": len(got), "url": url})
        except Exception as e:
            rep.append({"mall": shop, "city": "brands", "ok": False, "err": err_text(e)[:80]})
            continue
        for it in got:
            k = hashlib.md5(f"{shop}|{it['offer']}".encode()).hexdigest()[:10]
            first.setdefault(k, today)
            it.update(k=k, seen=first[k], kind=kind, mall="Бренди")
            if not tc_valid(it, today, first[k], now):
                continue
            br_items.append(it)
    try:
        if TC_MALLS_OFF:
            raise StopIteration
        http_json(f"{SYNC_URL}/tcpush?key={urllib.parse.quote(SYNC_KEY)}",
                  {"city": "brands", "items": br_items[:300], "at": now.strftime("%d.%m %H:%M"), "rep": [r for r in rep if r["city"] == "brands"]})
    except StopIteration:
        pass
    except Exception as e:
        print(f"Бренди: {err_text(e)[:100]}")
    print(f"Бренди (білизна, одяг, косметика): чинних акцій {len(br_items)}")
    sx = []                                           # 🔞 секс-шопи (онлайн і офлайн) — окремо, лише в розділі 18+
    for shop, root, kind in SEX_SHOPS:
        try:
            root = tc_root(root)
            url = tc_promo_url(root) or root
            got = tc_extract(shop, url, now)
            rep.append({"mall": shop, "city": "sex", "ok": True, "n": len(got), "url": url})
        except Exception as e:
            rep.append({"mall": shop, "city": "sex", "ok": False, "err": err_text(e)[:80]})
            continue
        for it in got:
            k = hashlib.md5(f"{shop}|{it['offer']}".encode()).hexdigest()[:10]
            first.setdefault(k, today)
            it.update(k=k, seen=first[k], kind=kind)
            if not tc_valid(it, today, first[k], now):
                continue
            sx.append(it)
    sx.sort(key=lambda x: (x["seen"], x["start"]), reverse=True)
    try:
        http_json(f"{SYNC_URL}/tcpush?key={urllib.parse.quote(SYNC_KEY)}",
                  {"city": "sex", "items": sx[:200], "at": now.strftime("%d.%m %H:%M"), "rep": [r for r in rep if r["city"] == "sex"]})
    except Exception as e:
        print(f"Секс-шопи: {err_text(e)[:100]}")
    print(f"Секс-шопи: чинних акцій {len(sx)}")
    for r in rep:
        print(f"   ТЦ {r['mall']}: {'✅ ' + str(r['n']) + ' акцій · ' + r['url'] if r['ok'] else '❌ ' + r['err']}")
    cut = (now.date() - timedelta(days=60)).isoformat()
    st["tc_first"] = {k: v for k, v in first.items() if v >= cut}
    st["tc_cache"] = dict(list(TC_CACHE.items())[-80:])
    print(f"ТЦ: запитів до ШІ {TC_STATS['ai']}, без змін (з кешу) {TC_STATS['cached']}")
    bad = [r["mall"] for r in rep if not r["ok"]]
    zero = [r["mall"] for r in rep if r["ok"] and not r["n"]]
    return (f"🛍 <b>Збір акцій завершено</b>\n✅ відкрилось {sum(1 for r in rep if r['ok'])}/{len(rep)} сайтів · ШІ {TC_STATS['ai']} · з кешу {TC_STATS['cached']}"
            + (f"\n❌ не відкрились: {esc(', '.join(bad))}" if bad else "") + (f"\n⚪ 0 акцій: {esc(', '.join(zero))}" if zero else ""))


# ---------- 🎓 Секс-освіта: дослідження й опитування з PubMed (справжні посилання), діаграми, ілюстрації Wikimedia ----------
SX_QUERIES = [   # (тема, запит PubMed) — рецензовані журнали, люди, останні ~20 років
    ("частота сексу", "sexual frequency[tiab] AND (trends OR survey OR population)"),
    ("задоволеність сексом", "sexual satisfaction[tiab] AND (couples OR marriage OR relationship)"),
    ("оргазм і «оргазмовий розрив»", "orgasm[tiab] AND (gap OR women OR frequency)"),
    ("стимуляція клітора", "clitoral stimulation[tiab] OR clitoris anatomy[tiab]"),
    ("розміри статевого члена", "penis size[tiab] OR penile length[tiab]"),
    ("секс-іграшки й вібратори", "vibrator[tiab] OR sex toy*[tiab]"),
    ("сексуальне бажання", "sexual desire[tiab] AND (women OR men OR couples)"),
    ("секс у шлюбі й тривалих стосунках", "sexual (frequency OR satisfaction)[tiab] AND (marital OR long-term)"),
    ("прелюдія й тривалість сексу", "foreplay[tiab] OR intercourse duration[tiab] OR ejaculation latency[tiab]"),
    ("сквирт і жіноча еякуляція", "squirting[tiab] OR female ejaculation[tiab]"),
    ("множинний оргазм", "multiple orgasm*[tiab]"),
    ("оргазм з іграшкою, наодинці й з партнером", "orgasm[tiab] AND (vibrator OR masturbation) AND partner*[tiab]"),
    ("іграшки в парі", "(vibrator*[tiab] OR sex toy*[tiab]) AND (couple*[tiab] OR partnered[tiab])"),
    ("оргазм у гетеро, лесбі, бі", "orgasm[tiab] AND (lesbian[tiab] OR bisexual[tiab] OR heterosexual[tiab])"),
    ("улюблені пози", "sexual position*[tiab] OR coital position*[tiab]"),
    ("кількість партнерів і подвійні стандарти", "number of sexual partners[tiab] AND (women[tiab] OR double standard[tiab] OR gender[tiab])"),
    ("розмір: що важливо жінкам (довжина, обхват)", "penis size[tiab] AND (women[tiab] OR preference*[tiab] OR girth[tiab])"),
    ("відповідність розмірів пари", "vaginal length[tiab] OR vaginal dimensions[tiab] OR penile girth[tiab]"),
    ("анатомія вульви й піхви", "(vulva[ti] OR vulvar anatomy[tiab] OR vaginal anatomy[tiab] OR labia[ti]) AND (anatomy OR morphology OR variation)"),
    ("анатомія пеніса й ерекція", "(penile anatomy[tiab] OR penis[ti] OR erection[ti]) AND (anatomy OR physiology OR morphology)"),
    ("клітор: будова й чутливість", "clitoris[ti] OR clitoral[ti]"),
    ("оральний секс", "oral sex[tiab] OR cunnilingus[tiab] OR fellatio[tiab]"),
    ("анальний секс", "anal sex[tiab] OR anal intercourse[tiab]"),
    ("мастурбація", "masturbation[ti]"),
    ("тривалість статевого акту", "intravaginal ejaculation latency[tiab] OR intercourse duration[tiab]"),
    ("точка G і вагінальний оргазм", "G-spot[tiab] OR vaginal orgasm[tiab]"),
    ("жіноча еякуляція й оргазм — фізіологія", "female orgasm[ti] AND (physiology OR mechanism OR brain)"),
    ("стимуляція пальцями й руками", "(manual stimulation[tiab] OR digital stimulation[tiab] OR fingering[tiab] OR manual sex[tiab]) AND (sexual OR clitoral OR orgasm)"),
    ("іграшки під час сексу", "(vibrator*[tiab] OR sex toy*[tiab]) AND (intercourse[tiab] OR penetrat*[tiab] OR during sex[tiab])"),
    ("техніки проникнення: angling, rocking, pairing", "(angling[tiab] OR rocking[tiab] OR shallowing[tiab] OR pairing[tiab]) AND (vaginal penetration[tiab] OR intercourse[tiab])"),
    ("CAT — техніка вирівнювання", "coital alignment technique[tiab]"),
    ("тазове дно й сексуальна функція", "pelvic floor muscle training[tiab] AND sexual function[tiab]"),
    ("усвідомленість і бажання", "mindfulness[tiab] AND (sexual desire[tiab] OR sexual arousal[tiab] OR sexual function[tiab])"),
    ("передчасна еякуляція: поведінкові методи", "premature ejaculation[tiab] AND (behavioral[tiab] OR behavioural[tiab] OR stop-start[tiab] OR squeeze[tiab] OR pelvic floor[tiab])"),
    ("ерекція: тазове дно й спосіб життя", "erectile dysfunction[tiab] AND (pelvic floor[tiab] OR exercise[tiab] OR lifestyle[tiab])"),
    ("біль при глибокому проникненні", "deep dyspareunia[tiab]"),
    ("секс під час вагітності й після пологів", "(sexual function[tiab] OR sexual activity[tiab]) AND (pregnancy[tiab] OR postpartum[tiab])"),
    ("секс і менопауза", "(sexual function[tiab] OR sexual desire[tiab]) AND (menopause[tiab] OR postmenopausal[tiab])")]
SX_CORE = re.compile(r"sex|orgasm|penis|penile|vagin|vulv|clitor|labia|erect|ejacul|intercourse|coital|masturbat|vibrator|cunnilingus|fellatio|libido|arousal|g-spot|squirt", re.I)
SX_POS = [   # пози — ілюстрації з Wikimedia Commons (лише малюнки), опис — за посиланням на джерело
    ("missionary", "Місіонерська", "missionary position sex drawing", "https://uk.wikipedia.org/wiki/Місіонерська_позиція"),
    ("cat", "CAT — зсув угору (більше стимуляції клітора)", "coital alignment technique drawing", "https://pubmed.ncbi.nlm.nih.gov/?term=coital+alignment+technique"),
    ("top", "Жінка зверху", "woman on top sex position drawing", "https://en.wikipedia.org/wiki/Woman_on_top"),
    ("spoon", "Ложечки", "spooning sex position drawing", "https://en.wikipedia.org/wiki/Spooning"),
    ("rear", "Ззаду", "doggy style sex position drawing", "https://en.wikipedia.org/wiki/Doggy_style"),
    ("69", "69", "69 sex position drawing", "https://en.wikipedia.org/wiki/69_(sex_position)")]
SX_JOURNALS = re.compile(r"sex|sexual|jama|bmj|lancet|plos|urolog|bju|nature|science|gynec|obstet|psycholog|marital|relationship", re.I)
SX_FILE = Path("sexed.json")
SX_FAST = {"on": False}                               # 🖼 прискорене оновлення зображень (адмін-кнопка)


def ncbi_get(url: str, text: bool = False):
    """PubMed E-utilities: без ключа — до 3 запитів/с; пауза між запитами й повтор при 429 (API rate limit exceeded)."""
    for i in range(3):
        _time.sleep(0.45)
        try:
            return http_text(url) if text else http_json(url)
        except Exception as e:
            if "429" not in str(e) or i == 2:
                raise
            _time.sleep(2 + 2 * i)


def pubmed(term: str, mindate: str, n: int = 8) -> list[dict]:
    q = urllib.parse.urlencode({"db": "pubmed", "term": term + " AND humans[mh] AND english[la]", "retmode": "json", "retmax": n,
                                "sort": "relevance", "datetype": "pdat", "mindate": mindate, "maxdate": "3000"})
    ids = ncbi_get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?" + q).get("esearchresult", {}).get("idlist", [])
    if not ids:
        return []
    summ = ncbi_get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?db=pubmed&retmode=json&id=" + ",".join(ids)).get("result", {})
    abst = ncbi_get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&rettype=abstract&retmode=xml&id=" + ",".join(ids), True)
    out = []
    for art in re.split(r"<PubmedArticle>", abst)[1:]:
        pmid = (re.search(r"<PMID[^>]*>(\d+)</PMID>", art) or [None, None])[1]
        if not pmid or pmid not in summ:
            continue
        s_ = summ[pmid]
        ab = strip_html(" ".join(re.findall(r"<AbstractText[^>]*>(.*?)</AbstractText>", art, re.S)))
        out.append({"pmid": pmid, "title": strip_html(s_.get("title", "")), "journal": s_.get("fulljournalname") or s_.get("source", ""),
                    "year": (s_.get("pubdate") or "")[:4], "abstract": ab[:2500]})
    return out


def sx_chart(c: dict) -> bytes | None:
    """Стовпчикова діаграма з цифр дослідження (якщо в анотації є числа)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        labels, vals = [str(x)[:28] for x in c["labels"]][:7], [float(v) for v in c["values"]][:7]
        if len(vals) < 2:
            return None
        W, H = 900, 150 + 70 * len(vals)
        img = Image.new("RGB", (W, H), (255, 255, 255)); d = ImageDraw.Draw(img)
        try:
            f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
            fb = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 24)
        except Exception:
            f = fb = ImageFont.load_default()
        d.text((30, 25), str(c.get("title") or "")[:60], fill=(30, 30, 30), font=fb)
        mx = max(vals) or 1
        for i, (lb, v) in enumerate(zip(labels, vals)):
            y = 90 + i * 70
            d.text((30, y), lb, fill=(60, 60, 60), font=f)
            w = int(440 * v / mx)
            d.rounded_rectangle([330, y, 330 + max(w, 4), y + 36], radius=6, fill=(214, 51, 132))
            d.text((340 + w, y + 4), f"{v:g}{c.get('unit') or ''}", fill=(30, 30, 30), font=f)
        if c.get("src"):                              # мілко: джерело й рік
            d.text((30, H - 40), str(c["src"])[:80], fill=(130, 130, 130), font=f)
        import io
        b = io.BytesIO(); img.save(b, "PNG", optimize=True); return b.getvalue()
    except Exception as e:
        print(f"Діаграма: {err_text(e)[:80]}")
        return None


WIKI_BLOCK = {"until": 0.0}


def commons_image(query: str, drawing_only: bool = False, must: list | None = None, must_all: bool = False) -> dict | None:
    """Ілюстрація з Wikimedia Commons (відкрита ліцензія, з автором); drawing_only — лише малюнки/схеми, без фото."""
    if _time.time() < WIKI_BLOCK["until"]:
        return None                                   # отримали 429 — до наступного запуску не турбуємо
    _time.sleep(1.2)                                  # ввічлива пауза між запитами
    try:
        r = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query", "format": "json", "generator": "search",
            "gsrsearch": f"filetype:{'drawing' if drawing_only else 'bitmap|drawing'} {query}", "gsrnamespace": 6,
            "gsrlimit": 5, "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": 900}),
            headers={"User-Agent": "svitlo-bot/1.0 (educational Telegram bot)"})
        for p_ in sorted((r.get("query") or {}).get("pages", {}).values(), key=lambda x: x.get("index", 99)):
            t_ = str(p_.get("title", "")).lower().replace("_", " ")
            if must and not (all if must_all else any)(w.lower() in t_ for w in must):
                continue                              # назва файлу не про те, що шукаємо — не беремо (краще без картинки)
            ii = (p_.get("imageinfo") or [{}])[0]
            lic = ((ii.get("extmetadata") or {}).get("LicenseShortName") or {}).get("value", "")
            if ii.get("thumburl") and re.search(r"CC|Public domain|PD", lic, re.I):
                art = strip_html(((ii.get("extmetadata") or {}).get("Artist") or {}).get("value", ""))[:60]
                return {"url": ii["thumburl"], "page": ii.get("descriptionurl", ""), "lic": lic, "by": art}
    except Exception as e:
        if "429" in str(e):
            WIKI_BLOCK["until"] = _time.time() + 3600
            print("Wikimedia: 429 — пауза до наступного запуску")
        else:
            print(f"Wikimedia: {err_text(e)[:80]}")
    return None


SX_MUST = {"vulva": ["vulva"], "clitoris": ["clitoris", "clitoral"], "vagina": ["female reproductive", "vagina", "uterus"], "penis": ["penis"],
           "male": ["male reproductive", "testis", "testicle", "prostate"], "cycle": ["menstrual"], "fert": ["fertiliz", "fertilis", "zygote", "sperm"],
           "missionary": ["missionary"], "cat": ["coital", "missionary"], "top": ["woman on top", "cowgirl", "on top"], "spoon": ["spoon"],
           "rear": ["doggy", "rear entry", "from behind", "rear-entry"], "69": ["69", "sixty-nine", "sixty nine"],
           "kamasutra": ["kama", "sutra"], "shunga": ["shunga"], "antique": ["greek", "attic", "kylix", "vase", "pottery"], "persian": ["persian"],
           "renaissance": ["modi", "giulio", "raimondi", "romano"]}
SX_IMAGES = {"vulva": "vulva anatomy diagram", "clitoris": "clitoris anatomy 3D", "vagina": "female reproductive system diagram",
             "penis": "penis anatomy diagram", "male": "male reproductive system diagram", "cycle": "menstrual cycle diagram",
             "fert": "human fertilization diagram"}


POS_BASE_EN = ["Missionary position", "Coital alignment technique", "Missionary with pillow", "Legs on shoulders", "Woman on top", "Reverse cowgirl",
               "Lying on top", "Spooning", "Doggy style", "Prone bone", "Lotus position", "Chair position", "Edge of bed", "Standing sex position",
               "Standing from behind", "Scissors position", "Side by side face to face", "Sixty-nine", "Cunnilingus position", "Reverse lotus",
               "Kneeling face to face", "Butterfly position", "Spoon variation knees bent", "Pillow rear entry"]
SX_ART_Q = [("kamasutra", "Kama Sutra illustration"), ("shunga", "shunga Japanese woodblock"), ("antique", "ancient Greek erotic pottery"),
            ("persian", "Persian erotic miniature"), ("renaissance", "Giulio Romano I Modi")]


WIKI_GAL = {   # ключ галереї → стаття англ. Вікіпедії (зображення в статті вже відібрані редакторами під тему)
    "vulva": "Vulva", "clitoris": "Clitoris", "vagina": "Vagina", "penis": "Human penis", "male": "Male reproductive system",
    "female": "Female reproductive system", "cycle": "Menstrual cycle", "fert": "Human fertilization", "size": "Human penis size",
    "gspot": "G-spot", "orgasm": "Orgasm", "erection": "Erection", "foreplay": "Foreplay", "cunni": "Cunnilingus",
    "fellatio": "Fellatio", "anal": "Anal sex", "lube": "Personal lubricant", "toy": "Sex toy", "vibr": "Vibrator (sex toy)", "dildo": "Dildo",
    "plug": "Butt plug", "finger": "Fingering (sexual act)", "anilingus": "Anilingus", "fisting": "Fisting", "bdsm": "BDSM", "bondage": "Bondage (BDSM)",
    "squirt": "Female ejaculation", "condom": "Condom", "kiss": "Kiss",
    "pregnancy": "Sexual activity during pregnancy", "postpartum": "Postpartum period", "menopause": "Menopause", "pelvic": "Pelvic floor",
    "prostate": "Prostate", "testicle": "Testicle", "ed": "Erectile dysfunction", "pe": "Premature ejaculation", "kegel": "Kegel exercise",
    "mast": "Masturbation", "mutual": "Mutual masturbation"}
WIKI_POS = {"Missionary position": "Missionary position", "Coital alignment technique": "Coital alignment technique", "Woman on top": "Woman on top",
            "Doggy style": "Doggy style", "Spooning": "Spooning", "Sixty-nine": "69 (sex position)", "Lotus position": "Yab-yum",
            "Reverse cowgirl": "Woman on top", "Cunnilingus position": "Cunnilingus", "Prone bone": "Doggy style"}
GAL_SKIP = re.compile(r"fileicon|\.ogg|\.oga|\.pdf|pronunciation|posture_and_body_mechanics|posture and body mechanics|logo|icon|commons|wiki|question|edit|symbol|flag|map|portal|ambox|padlock|protect|shackle|stub|disambig|nuvola|crystal|audio|speaker|sound", re.I)

# 🕰 Старі зображення й мистецтво (вази, гравюри, реклама 1900-х, храмові рельєфи) — не в статті; для них є окремий розділ «🎨 Мистецтво»
OLD_RX = re.compile(r"vase|fresco|painting|engraving|etching|lithograph|woodcut|woodblock|advert|museum|schiele|klimt|khajuraho|temple|sculpt|relief|statue|"
                    r"shunga|ukiyo|centur|antique|ancient|\bBCE?\b|pompeii|manuscript|miniature|kylix|amphora|pottery|ceramic|mural|poster|magazine|catalog|"
                    r"sears|kama ?sutra|\b1[0-8]\d\d\b|\b19[0-7]\d\b", re.I)


def img_year(md: dict) -> int:
    m = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", strip_html((md.get("DateTimeOriginal") or {}).get("value", "")))
    return int(m.group(1)) if m else 0


def is_old(md: dict, fname: str) -> bool:
    """Старе фото / твір мистецтва: дата зйомки до 1990 або ознаки в назві, описі, категоріях, авторі."""
    y = img_year(md)
    blob = " ".join([fname, strip_html((md.get("ImageDescription") or {}).get("value", ""))[:300], (md.get("Categories") or {}).get("value", ""),
                     strip_html((md.get("Artist") or {}).get("value", ""))[:80], strip_html((md.get("ObjectName") or {}).get("value", ""))])
    return (0 < y < 1990) or bool(OLD_RX.search(blob))


# 📷 Сучасні реальні фото з Commons для тем, де стаття Вікіпедії дає мало фото (ключ галереї → запит, обовʼязкове слово в назві/описі)
# 🐾 тварини в статтях Вікіпедії (вульва собаки, жеребець, мавпа…) — у галереях анатомії людини не показуємо (09.12.2026)
ANIMAL_RX = re.compile(r"\b(dogs?|cats?|kittens?|horses?|stallions?|mares?|cows?|bulls?|pigs?|boars?|sheep|goats?|monkeys?|apes?|chimp\w*|bonobos?|gorillas?|primates?|vervet|macaques?|rats?|mice|mouse|rabbits?|"
                       r"birds?|chickens?|roosters?|ducks? ?bill|fish|snakes?|lizards?|turtles?|insects?|spiders?|whales?|dolphins?|bats?|echidnas?|kangaroos?|tigers?|lions?|elephants?|"
                       r"animals?|mammals?|feline|canine|equine|bovine|veterinar\w*|felis|katzen?|hunde?|pferde?|konj\w*)\b|german[_ ]shepherd|chlorocebus", re.I)
is_animal = lambda x: bool(ANIMAL_RX.search(re.sub(r"[_%()]+", " ", urllib.parse.unquote(f"{x.get('file', '')} {x.get('url', '')} {x.get('title', '')} {x.get('cap', '')}"))))
PHOTO_ALWAYS = ("vulva", "clitoris", "penis", "mast", "mutual")             # 📷 тут фото з Commons додаються завжди (не лише коли їх < 3)

PHOTO_Q = {"vulva": ("human vulva", r"vulva|labia"), "clitoris": ("clitoris", r"clitor"), "vagina": ("human vagina", r"vagin"),
           "penis": ("human penis", r"penis"), "erection": ("erect penis", r"erect"), "size": ("human penis", r"penis"), "testicle": ("human scrotum testicles", r"scrot|testic"),
           "toy": ("sex toy", r"sex toy|vibrat|dildo"), "vibr": ("vibrator sex toy", r"vibrat"), "dildo": ("dildo", r"dildo"), "plug": ("butt plug", r"butt ?plug|anal plug"),
           "condom": ("condom", r"condom"), "lube": ("personal lubricant", r"lubric|lube"), "kiss": ("couple kissing", r"kiss"),
           "mast": ("masturbation", r"masturbat"), "mutual": ("mutual masturbation", r"masturbat"), "finger": ("fingering vulva", r"finger"),
           "cunni": ("cunnilingus", r"cunnil"), "fellatio": ("fellatio", r"fellat"), "anal": ("anal sex", r"anal"), "squirt": ("female ejaculation", r"ejacul|squirt"),
           "pregnancy": ("pregnant woman belly", r"pregnan"), "bondage": ("rope bondage", r"bondage|shibari|rope"), "bdsm": ("BDSM", r"bdsm|bondage|fetish")}


PHOTO_QX = {"mast": [("female masturbation", r"masturbat"), ("male masturbation", r"masturbat"), ("masturbation technique", r"masturbat")],   # ➕ 10.12: кілька запитів — більше навчальних фото й схем
            "mutual": [("mutual masturbation couple", r"masturbat|mutual")]}


def commons_photos_x(k: str, have: list) -> list:
    out = commons_photos(k, have)
    for q_ in PHOTO_QX.get(k, []):
        try:
            out += commons_photos(k, have + [x["url"] for x in out], q_, n=6)
        except Exception as e:
            if "429" in str(e):
                raise
            print(f"Commons «{q_[0]}»: {err_text(e)[:50]}")
    return out


def commons_photos(k: str, have: list, qm: tuple = None, n: int = 4) -> list:
    """📷 Обхід: сучасні фото з Commons за темою (лише JPEG, вільна ліцензія, після 1990, не мистецтво, тема в назві/описі)."""
    q, must = qm or PHOTO_Q[k]
    _time.sleep(1.2)
    r = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "list": "search", "srnamespace": 6, "srlimit": 25, "srsearch": f"{q} filetype:bitmap"}), headers=WIKI_UA)
    files = [x["title"] for x in (r.get("query") or {}).get("search", []) if not GAL_SKIP.search(x["title"])]
    info = commons_info(files[:25]) if files else {}
    out = []
    for f, x in info.items():
        if x["kind"] == "photo" and not x.get("old") and not is_animal({**x, "file": f}) and x["url"] not in have and re.search(must, f"{f} {x.get('title', '')}", re.I):
            out.append({**x, "cap": x.get("title", "")[:140]})
    return out[:n]


# 🗂 категорії Commons — доповнення галерей анатомії (вільні ліцензії; 09.12.2026: «Human male reproductive system» — 44 файли)
WIKI_CAT = {"male": "Human male reproductive system", "female": "Human female reproductive system", "clitoris": "Clitoris", "mast": "Masturbation",
            "vulva": "Vulva", "penis": "Human penis|Human penis facing left", "size": "Human penis facing right"}  # ➕ v4: лише людські категорії (кілька — через «|»)


def commons_cat(cat: str, have: list, n: int = 8) -> list:
    """🗂 Файли категорії Commons → схеми спершу, потім фото (без мистецтва/старих, лише вільні ліцензії)."""
    _time.sleep(1.2)
    r = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "list": "categorymembers", "cmtitle": "Category:" + cat, "cmtype": "file", "cmlimit": 50}), headers=WIKI_UA)
    files = [x["title"] for x in (r.get("query") or {}).get("categorymembers", []) if not GAL_SKIP.search(x["title"])]
    out = []
    for i in range(0, min(len(files), 50), 25):           # commons_info — до 25 файлів за запит
        info = commons_info(files[i:i + 25])
        out += [{**x, "cap": x.get("title", "")[:140]} for f, x in info.items() if x["url"] not in have and not x.get("old") and not x.get("anim") and not is_animal({**x, "file": f})]
    out.sort(key=lambda x: x["kind"] != "draw")
    return out[:n]


def wiki_gallery(article: str, n: int = 8) -> list[dict]:
    """Зображення статті Вікіпедії → Commons (адреса, автор, ліцензія, тип: схема чи фото)."""
    _time.sleep(1.2)
    r = http_json("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({"action": "query", "format": "json", "titles": article, "prop": "images", "imlimit": 50}),
                  headers=WIKI_UA)
    files = [im["title"] for p_ in (r.get("query") or {}).get("pages", {}).values() for im in (p_.get("images") or [])]
    files = [f for f in files if not GAL_SKIP.search(f) and re.search(r"\.(jpe?g|png|svg|gif|tiff?)$", f, re.I)][:20]
    if not files:
        return []
    _time.sleep(1.2)
    info = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "format": "json", "titles": "|".join(files), "prop": "imageinfo", "iiprop": "url|extmetadata|mime", "iiurlwidth": 900}),
        headers=WIKI_UA)
    out = []
    for p_ in (info.get("query") or {}).get("pages", {}).values():
        ii = (p_.get("imageinfo") or [{}])[0]
        md = ii.get("extmetadata") or {}
        lic = (md.get("LicenseShortName") or {}).get("value", "")
        if not ii.get("thumburl") or not re.search(r"CC|Public domain|PD", lic, re.I):
            continue
        mime = ii.get("mime", "")
        if is_old(md, p_.get("title", "")):           # 🕰 старі фото й мистецтво — пропускаємо
            continue
        out.append({"url": ii["thumburl"], "page": ii.get("descriptionurl", ""), "lic": lic, "by": strip_html((md.get("Artist") or {}).get("value", ""))[:60],
                    "title": strip_html((md.get("ImageDescription") or {}).get("value", "") or p_.get("title", ""))[:120],
                    "kind": "photo" if mime == "image/jpeg" else "draw", "anim": mime == "image/gif", "file": p_.get("title", "")})
    try:                                               # 🏷 підписи редакторів Вікіпедії — що саме на зображенні (показуємо в боті)
        caps = wiki_captions(article)
    except Exception:
        caps = {}
    for x in out:
        x["cap"] = caps.get(x.pop("file"), "")
    out.sort(key=lambda x: (x["kind"] != "photo", not x["cap"], not x["anim"]))   # 📷 сучасні фото з підписом — першими
    return out[:n]


# ---------- 🛏 Малюнки поз за ПІДПИСАМИ у статтях Вікіпедії (як free-exercise-db для вправ: точна відповідність, а не пошук за словами) ----------
WIKI_UA = {"User-Agent": "svitlo-bot/1.1 (https://github.com/bylover/svitlo-bot; educational Telegram bot) python-urllib"}   # політика Wikimedia: назва/версія + контакт, інакше частіші 429
# 🛏 перевірені вручну малюнки Commons (09.12.2026; вільні ліцензії, не фото) — для поз, які автоматичний пошук не знаходить
POSE_MANUAL = {
    "Lotus position": ["File:Wiki-sitting-sp.png"],                              # опис: «seated position called Lotus position»
    "Legs on shoulders": ["File:Wiki-Wiener-auster.png"],                        # Wiener Auster — варіант місіонерської з ногами на плечах
    "Prone bone": ["File:A tergo - doggy style - lying sex position.png"],      # Wikidata «prone bone» (Q116280298) → це зображення
    "Standing from behind": ["File:Standing sex from behind.PNG"],              # «couple having sex from behind on the side of a sofa»
    "Side by side face to face": ["File:Wiki-lcp.png"],                          # бічна позиція (Masters & Johnson)
    "Spoon variation knees bent": ["File:Spoon position on bed.PNG"],            # «ложечки» на ліжку, коліна зігнуті
    "Standing carry": ["File:Wiki-standing.png"],                                # «one person stands and the other sits in his arms»
}
POSE_ARTS = ["Sex position", "List of sex positions", "Missionary position", "Woman on top", "Doggy style", "Spooning", "Lateral coital position",
             "69 (sex position)", "Coital alignment technique", "Yab-yum", "Ekiben (sexual act)", "Cunnilingus", "Kama Sutra", "Tribadism"]
# поза (англ. назва з каталогу) → [обовʼязковий шаблон у підписі, виключення] — підпис пишуть редактори Вікіпедії, тож він точно описує малюнок
POSE_RX = {
    "Missionary position": (r"missionary", r"pillow|leg|shoulder|anal|coital alignment|tribad|wom[ae]n (and|with) (a )?wom|two (men|males)|between two"),
    "Coital alignment technique": (r"coital alignment|\bCAT\b", None),
    "Missionary with pillow": (r"pillow", r"rear|behind|prone|doggy|spoon"),
    "Legs on shoulders": (r"shoulder|legs? (raised|up)|raised legs|anvil|deep stick", r"anal|two (men|males)"),
    "Woman on top": (r"woman on top|cowgirl|female[- ]on[- ]top|female[- ]superior|woman astride|astride", r"reverse|anal"),
    "Reverse cowgirl": (r"reverse(d)? cowgirl|reverse(d)? (woman|female)[- ]on[- ]top|reverse(d)? astride", None),
    "Spooning": (r"spoon", r"anal|two (men|males)"),
    "Doggy style": (r"doggy|rear[- ]entry|from behind|a tergo|on (all fours|hands and knees)", r"stand|prone|anal|spoon|lying|two (men|males)|reverse"),
    "Prone bone": (r"prone|face[- ]down|on (her|the) (stomach|belly)|flatiron", r"anal|two (men|males)"),
    "Lotus position": (r"lotus|yab[- ]?yum|seated face|sitting face|face[- ]to[- ]face.*(sitting|seated|lap)|(sitting|seated|lap).*face[- ]to[- ]face", r"reverse"),
    "Chair position": (r"chair", None),
    "Edge of bed": (r"edge of (the |a )?bed", None),
    "Standing sex position": (r"standing", r"behind|rear|doggy|ekiben|carr(y|ied)|lift|fellatio"),
    "Standing from behind": (r"standing.*(behind|rear)|(behind|rear).*standing", r"anal"),
    "Scissors position": (r"scissor", r"tribad|wom[ae]n|lesbian"),
    "Side by side face to face": (r"side[- ]by[- ]side|lateral|on (their|the) sides?", r"spoon|behind|rear|69|sixty"),
    "Sixty-nine": (r"\b69\b|sixty[- ]nine", None),
    "Cunnilingus position": (r"cunnilingus", r"\b69\b|sixty|anilingus"),
    "Reverse lotus": (r"reverse (lotus|seated|sitting)|(sitting|seated).*facing away|back to (his|the) (chest|front)", None),
    "Kneeling face to face": (r"kneel.*face[- ]to[- ]face|face[- ]to[- ]face.*kneel", None),
    "Butterfly position": (r"butterfly", None),
    "Spoon variation knees bent": (r"spoon.*(knee|bent)|(knee|bent).*spoon", None),
    "Pillow rear entry": (r"pillow.*(behind|rear|prone)|(behind|rear|prone).*pillow", None),
    "Standing carry": (r"ekiben|carr(y|ied)|lift(ed)? (her|the)", None),
}
POSE_STOP = {"position", "sex", "the", "of", "a", "style", "with", "by", "to", "and", "on", "in", "face", "variation"}


def _wl(s: str) -> str:
    """Вікірозмітка підпису → простий текст: [[a|b]] → b, {{…}} і '' прибрати."""
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", s)
    s = re.sub(r"\[https?://\S+ ([^\]]+)\]", r"\1", s)
    return re.sub(r"'{2,}|<[^>]+>", "", s).strip()


def wiki_captions(article: str) -> dict:
    """{файл: підпис} зі статті Вікіпедії: [[File:…|…|підпис]], <gallery> і картка (image= / caption=)."""
    _time.sleep(1.2)
    r = http_json("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({"action": "parse", "page": article, "prop": "wikitext",
                                                                                  "format": "json", "formatversion": 2, "redirects": 1}), headers=WIKI_UA)
    wt = (r.get("parse") or {}).get("wikitext", "") or ""
    out = {}
    for m in re.finditer(r"\[\[(?:File|Image):", wt, re.I):   # [[File:…]] — з урахуванням вкладених [[посилань]]
        i, d = m.start() + 2, 1
        j = i
        while j < len(wt) - 1 and d > 0:
            if wt.startswith("[[", j):
                d += 1; j += 2; continue
            if wt.startswith("]]", j):
                d -= 1; j += 2; continue
            j += 1
        inner, parts, buf, dd = wt[i:j - 2], [], "", 0
        for k, ch_ in enumerate(inner):
            if inner.startswith("[[", k) or inner.startswith("{{", k):
                dd += 1
            if inner.startswith("]]", k) or inner.startswith("}}", k):
                dd = max(0, dd - 1)
            if ch_ == "|" and dd == 0:
                parts.append(buf); buf = ""
            else:
                buf += ch_
        parts.append(buf)
        fn = "File:" + parts[0].split(":", 1)[1].strip().replace("_", " ")
        cap = next((p for p in reversed(parts[1:]) if p.strip() and not re.match(
            r"^\s*(thumb|thumbnail|frame|frameless|border|left|right|center|centre|none|upright[=\d. ]*|\d+(x\d+)?px|alt=.*|link=.*|class=.*|lang=.*)\s*$", p, re.I)), "")
        out[fn] = _wl(cap)[:300]
    for g in re.findall(r"<gallery[^>]*>(.*?)</gallery>", wt, re.S | re.I):
        for line in g.splitlines():
            mm = re.match(r"\s*(?:File:|Image:)?([^|]+\.(?:jpe?g|png|svg|gif|tiff?))\s*\|?(.*)$", line.strip(), re.I)
            if mm:
                out["File:" + mm.group(1).strip().replace("_", " ")] = _wl(mm.group(2))[:300]
    for mm in re.finditer(r"\|\s*image(\d?)\s*=\s*([^|\n]+\.(?:jpe?g|png|svg|gif))", wt, re.I):   # картка статті: image= + caption=
        cm = re.search(r"\|\s*caption" + mm.group(1) + r"\s*=\s*([^\n]+)", wt[mm.end():mm.end() + 600], re.I)
        out.setdefault("File:" + re.sub(r"^(File|Image):", "", mm.group(2).strip(), flags=re.I).replace("_", " "), _wl(cm.group(1) if cm else "")[:300])
    return out


def commons_info(files: list) -> dict:
    """Commons: адреса, автор, ліцензія, тип (схема/фото) для списку файлів — лише вільні ліцензії."""
    res = {}
    for i in range(0, len(files), 40):
        _time.sleep(1.2)
        info = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query", "format": "json", "titles": "|".join(files[i:i + 40]), "prop": "imageinfo", "iiprop": "url|extmetadata|mime", "iiurlwidth": 900}),
            headers=WIKI_UA)
        norm = {n_["to"]: n_["from"] for n_ in (info.get("query") or {}).get("normalized", [])}
        for p_ in (info.get("query") or {}).get("pages", {}).values():
            ii = (p_.get("imageinfo") or [{}])[0]
            md = ii.get("extmetadata") or {}
            lic = (md.get("LicenseShortName") or {}).get("value", "")
            if not ii.get("thumburl") or not re.search(r"CC|Public domain|PD", lic, re.I):
                continue
            mime = ii.get("mime", "")
            res[norm.get(p_.get("title"), p_.get("title"))] = {
                "url": ii["thumburl"], "page": ii.get("descriptionurl", ""), "lic": lic, "by": strip_html((md.get("Artist") or {}).get("value", ""))[:60],
                "title": strip_html((md.get("ImageDescription") or {}).get("value", "") or p_.get("title", ""))[:160],
                "kind": "photo" if mime == "image/jpeg" else "draw", "anim": mime == "image/gif", "old": is_old(md, p_.get("title", ""))}
    return res


def pose_match(en: str, cap: str, fname: str) -> bool:
    """Чи підпис (або назва файлу) описує саме цю позу. Для поз без правила — усі значущі слова назви мають бути в підписі."""
    t = f"{cap} {fname}".lower()
    rule = POSE_RX.get(en)
    if rule:
        inc, exc = rule
        return bool(re.search(inc, t, re.I)) and not (exc and re.search(exc, t, re.I))
    words = [w for w in re.findall(r"[a-z0-9]+", en.lower()) if w not in POSE_STOP and len(w) > 2]
    return bool(words) and all(re.search(r"\b" + re.escape(w), t) for w in words)



# ---------- 📘 bestsexpositions.com: раз на тиждень — нові пози й статті, яких ще немає в боті (бот показує посилання + превʼю, нічого не копіює) ----------
BSP_HOME = "https://bestsexpositions.com/"
BSP_KNOWN = set("""10-anal-positions 10-cowgirl-position-variations 10-missionary-position-variations 10-naughty-fingering-tricks 101-sexual-positions-for-lovers 11-blowjob-positions 12-doggystyle-positions 12-kamasutra-positions 12-naughty-foreplay-moves 5-minute-power-blowjob 6-intimate-lovemaking-styles 6-make-your-penis-feel-bigger 69-position 7-tiktok-sex-hacks-that-actually-work 8-tricks-to-drive-your-man-crazy all-fours-position amazon-position angles-moves anvil-position arch-position back-seat-driver-position backdoor-anal-position backdoor-missionary backshots-position banana-split-position big-dick box-lunch bridge-position bulldog-anal-position butterfly-position camel-style chairman-position clapper-position coital-alignment-technique corkscrew-position couch-surfer-position cowboy-position cowgirl-position crouching-tiger-position deckchair-position deep-impact deep-penetration dirty-talk-phrases doggy-style-position double-decker-position dragon-position eagle-position eating-pussy erotic-sex-positions face-down-ass-up-position face-off-position facesitting-position female-orgasm flatiron-position from-the-back g-whiz-position great-shower-sex hook-position hot-seat-position how-to-eat-pussy how-to-finger-a-girl how-to-give-a-world-class-blowjob how-to-give-g-spot-orgasm how-to-ride-a-guy inverted-missionary-position is-she-faking-it italian-chandelier jackknife-position jockey-anal-position joystick-position kamasutra-bull kamasutra-elephant-position kamasutra-indrani-position kamasutra-lotus-position kamasutra-rider-position kneeling-missionary-position lap-dance last-longer-in-doggy-style lazy-dog-position lazy-sunday-position leapfrog-position leg-lock-position legs-up-missionary-position make-sex-last-longer mating-press-position missionary-position missionary-with-a-pillow mutual-pleasure on-your-knees-blowjob-position over-the-edge-position piledriver-position pinball-wizard-position pretzel-position prone-bone-position rear-admiral-position reverse-cowgirl-anal-position reverse-cowgirl-position rocking-horse-position rodeo-anal-position scissors-position screw-position sidekick-position sideways-69-position sideways-anal-position sideways-missionary-position sideways-straddle-position slotted-spoons-position speed-bump sphinx-anal-position spider-position splitter-position spoon-anal-position spooning-position stand-and-carry standing-doggystyle-position table-top tailpipe-anal-position tight-fit under-the-hood upright-doggystyle viennese-oyster-position wall-banger-position wheelbarrow-position where-is-the-g-spot x-marks-the-spot""".split())          # те, що вже вбудовано у worker.js (атлас ілюстрацій, гайди, каталог) — 09.12.2026
BSP_POS_PAGES = {"man-on-top/": "🧑 Він зверху", "man-on-top/page/2/": "🧑 Він зверху", "woman-on-top/": "👩 Вона зверху", "woman-on-top/page/2/": "👩 Вона зверху",
                 "from-behind/": "🐕 Ззаду", "from-behind/page/2/": "🐕 Ззаду", "sitting-kneeling/": "🪑 Сидячи й на колінах", "sideways/": "↔️ На боці",
                 "standing/": "🧍 Стоячи", "oral/": "👅 Оральні", "anal/": "🍑 Анальні", "anal/page/2/": "🍑 Анальні"}
BSP_GUIDE_PAGES = ["", "tips-advice/", "tips-advice/page/2/", "hot/", "top-10/", "styles/", "moves/"]
BSP_SKIP = re.compile(r"^(go|page|feed|tag|author|category|wp-.*|about|contact|privacy.*|terms.*|resources|videos|pictures|hot|top-10|styles|moves|man-on-top|woman-on-top|"
                      r"from-behind|sitting-kneeling|sideways|standing|oral|anal|tips-advice|10-missionary-variations|10-mind-blowing-oral|15-anal-positions|sitemap.*)$|"
                      r"dating|hook-?up|fwb|porn|escort|cam-|webcam|semenax|pill|enlarg|bigger-dick|shoot-cum|black-bee|casino|onlyfans", re.I)


def sx_bsp_watch(db_: dict, now: datetime) -> bool:
    st = db_.setdefault("bspw", {})
    if st.get("at", "") >= (now.date() - timedelta(days=7)).isoformat():
        return False
    first = not st.get("done1")                      # 1-й прохід (поки не розібрано все, чого не було в боті) — без позначки 🆕
    found = {}                                       # slug → (вид, категорія)
    ok_pages = 0
    for path, cat in [*BSP_POS_PAGES.items(), *[(g, "") for g in BSP_GUIDE_PAGES]]:
        try:
            html_ = http_text(BSP_HOME + path)
            ok_pages += 1
        except Exception as e:
            print(f"📘 bestsexpositions ({path or 'головна'}): {err_text(e)[:60]}")
            continue
        _time.sleep(1.5)
        for sl in re.findall(r'href="https?://(?:www\.)?bestsexpositions\.com/([a-z0-9-]+)/"', html_):
            if sl in BSP_KNOWN or BSP_SKIP.search(sl):
                continue
            if cat and (sl not in found or not found[sl][1]):
                found[sl] = ("pos", cat)
            else:
                found.setdefault(sl, ("guide", ""))
    if not ok_pages:                                  # сайт недоступний — спробуємо наступного запуску
        return False
    new = db_.setdefault("bspnew", {})
    todo = [sl for sl in found if sl not in new][:12]
    for sl in todo:
        try:
            page = http_text(BSP_HOME + sl + "/")
        except Exception as e:
            print(f"📘 bestsexpositions ({sl}): {err_text(e)[:60]}")
            continue
        _time.sleep(1.5)
        m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page) or re.search(r"<title>([^<]+)</title>", page)
        t = html.unescape(m.group(1)).strip() if m else sl.replace("-", " ").title()
        t = re.sub(r"\s*[|–-]\s*Best ?Sex ?Positions.*$", "", t, flags=re.I)[:90]
        has_img = bool(re.search(r'<meta[^>]+property="og:image"', page))
        kind, cat = found[sl]
        new[sl] = {"t": t, "k": kind, "c": cat, "at": now.date().isoformat(), "img": has_img, **({"old": 1} if first else {})}
    st["at"] = now.date().isoformat() if len(todo) < 12 else ""   # ще є нерозібрані — продовжимо наступного запуску, не чекаючи тижня
    st["seen"] = len(found)
    if len(todo) < 12:
        st["done1"] = 1
    if len(new) > 150:                                # тримаємо 150 найновіших
        for sl in sorted(new, key=lambda k: new[k]["at"])[:len(new) - 150]:
            new.pop(sl)
    print(f"📘 bestsexpositions: сторінок перевірено {ok_pages}, нових у боті {len(todo)}, усього нових {len(new)}"
          + (f" — {', '.join(new[s]['t'] for s in todo[:5])}" if todo else ""))
    return True



# ---------- 🖼 badgirlsbible.com/best-sex-positions: раз на тиждень — нові пози атласу (категорія — за заголовком H2 на сторінці) ----------
BGB_KNOWN = set("""69 acrobat amazon anvil asian-cowgirl back-seat-driver ballerina bassett-hound bended-knee bent-spoon betty-rocker big-dipper blooming-orchid bodyguard book-ends bouncing-spoon bow-and-arrow bridge brute bulldog burning-man butterfly chair-riding coital-alignment-technique corkscrew corner-cowgirl corner-doggy-style cowboy cowgirl crab criss-cross cross dancer deckchair deep-impact doggy-style down-stroke drill eiffel-tower exposed-eagle face-off face-to-face-intimate-romantic final-furlong fire-hydrant flatiron frog-leap full-nelson g-spot golden-gate hang-loose helicopter high-chair intersection irish-garden italian-chandelier jellyfish jockey jugghead kneeling lap-dance launch-pad lazy-dog lazy-wheelbarrow leapfrog leg-glider legs-on-shoulder life-raft little-dipper lotus lunge man-missionary mastery missionary octopus pearly-gates piledriver piston poles-apart praying-mantis pretzel prone-bone pump rear-entry reverse-cowgirl reverse-missionary right-angle sandwich scissors screw sea-shell see-saw side-ride side-saddle sideways sitting slow-dance sockets sofa-spooning sofa-surprise speed-bump spooning spread-legs stairway-to-heaven stand-carry standing standing-69 straddle superwoman sybian teaspooning thigh-tide triceratops tug-of-love turtle twister viennese-oyster washing-machine wheel-barrow woman-on-top x-marks-the-spot""".split())          # 120 поз, вбудованих у worker.js (BGB_RAW) — 09.12.2026
BGB_CATS = [("girl on top", 0), ("lap", 3), ("sitting", 1), ("standing", 2), ("exotic", 4), ("side", 5), ("back", 6), ("stomach", 7), ("doggy", 8), ("kneeling", 9), ("69", 10)]


def sx_bgb_watch(db_: dict, now: datetime) -> bool:
    st = db_.setdefault("bgbw", {})
    if st.get("v") == 2 and st.get("at", "") >= (now.date() - timedelta(days=7)).isoformat():   # v2 — ширший пошук посилань (09.12: знайшлось лише 54)
        return False
    first = not st.get("at") or st.get("v") != 2                         # 1-й прохід: те, чого просто не було в боті, — без позначки 🆕
    try:
        page = http_text("https://badgirlsbible.com/best-sex-positions")
    except Exception as e:
        print(f"🖼 badgirlsbible: {err_text(e)[:80]}")
        return False
    new, found, cat, seen_k = db_.setdefault("bgbnew", {}), 0, -1, set()
    for part in re.split(r"(?=<h2[\s>])", page, flags=re.I):            # секції між заголовками H2
        h = re.match(r"<h2[^>]*>(.*?)</h2>", part, re.I | re.S)
        if h:
            ht = re.sub(r"<[^>]+>", "", h.group(1)).lower()
            cat = next((k for w, k in BGB_CATS if w in ht and "more" not in ht and "quiz" not in ht), -1)
        for sl, txt in re.findall(r'<a[^>]+href=["\'](?:https?://(?:www\.)?badgirlsbible\.com)?/([a-z0-9-]+?)-sex-position/?(?:[?#][^"\']*)?["\'][^>]*>(.*?)</a>', part, re.I | re.S):
            found += 1
            seen_k.add(sl)
            if sl in BGB_KNOWN or sl in new:
                continue
            t = html.unescape(re.sub(r"<[^>]+>", "", txt)).strip() or sl.replace("-", " ").title()
            t = re.sub(r"\s*sex position\s*$", "", t, flags=re.I)[:60]
            new[sl] = {"t": t, "c": cat, "at": now.date().isoformat(), **({"old": 1} if first else {})}
            print(f"🖼 badgirlsbible: нова поза «{t}» (категорія {cat})")
    st["at"], st["seen"], st["v"] = now.date().isoformat(), found, 2
    st["known"] = len(seen_k & BGB_KNOWN)
    if not found:
        print("🖼 badgirlsbible: на сторінці не знайдено жодної пози — можливо, змінилась верстка або сайт блокує GitHub")
    else:
        print(f"🖼 badgirlsbible: посилань на пози {found}, різних {len(seen_k)} (з них уже в боті {len(seen_k & BGB_KNOWN)} з {len(BGB_KNOWN)}), додано з сайту всього {len(new)}")
    return True



# ---------- 🧬 SexInfo Online (UCSB, sexinfoonline.com): раз на тиждень — схеми будови з усіх статей (бот показує посилання + превʼю, не копіює) ----------
SIO_HOME = "https://sexinfoonline.com/"
SIO_DIAG_RX = re.compile(r"diagram|anatom|label|cross[- ]?section|reproductive|vulva|clitor|labia|hymen|vagin|uter|ovar|cervix|fallopian|breast|g-spot|"
                         r"penis|penile|testi|scrot|prostat|semen|sperm|epididym|vas deferens|cowper|foreskin|circumcis|menstrua|cycle|response|ejaculat|puberty|repro", re.I)
SIO_NO_RX = re.compile(r"teen corner|puberty|daughter|period|menarche|parent|school|sex ed|teaching|lesson|icebreaker|abstinence|breastfeed|pump|contracep|pill|iud|implant|"
                       r"condom|sponge|sterili|cancer|meningitis|gonorrhea|suicide|anorexia|crisis|bdsm|kink|porn|stories|history of|mastectomy|infertility|fertility|vaginitis|pap smear|douching", re.I)
SIO_SKIP_RX = re.compile(r"logo|icon|avatar|gravatar|emoji|banner|button|sexperts|facebook|instagram|twitter|wikimedia\.org|placeholder|spinner|\.gif", re.I)


def _sio_imgs(html_: str, link: str, title: str, now: datetime) -> list:
    out = []
    for tag in re.findall(r"<img\b[^>]*>", html_ or "", re.I):
        src = (re.search(r'\b(?:data-src|data-lazy-src|src)=["\']([^"\']+)["\']', tag, re.I) or [None, ""])[1]
        alt = html.unescape((re.search(r'\balt=["\']([^"\']*)["\']', tag, re.I) or [None, ""])[1]).strip()
        if not src or SIO_SKIP_RX.search(src):
            continue
        src = urllib.parse.urljoin(link, src).split("?")[0]
        src = re.sub(r"-\d{2,4}x\d{2,4}(\.\w+)$", r"\1", src)   # повний розмір замість мініатюри WordPress
        if "sexinfoonline.com/wp-content/uploads/" not in src or not SIO_DIAG_RX.search(f"{alt} {src.rsplit('/', 1)[-1]}"):
            continue
        if SIO_NO_RX.search(title or ""):                # дитяче/підліткове, контрацепція, хвороби, уроки — не про будову
            continue
        out.append({"img": src, "alt": re.sub(r"\s+", " ", alt)[:220], "url": link, "t": title[:90], "at": now.date().isoformat()})
    return out


def sx_sio_watch(db_: dict, now: datetime) -> bool:
    st = db_.setdefault("siow", {})
    if st.get("at", "") >= (now.date() - timedelta(days=7)).isoformat():
        return False
    first, found, pages_ok, mode = not st.get("at"), [], 0, "api"
    try:                                               # 1) WordPress REST API — усі статті сайту за 3–6 запитів
        for pg_ in range(1, 15):
            try:
                posts = http_json(SIO_HOME + "wp-json/wp/v2/posts?" + urllib.parse.urlencode({"per_page": 100, "page": pg_, "_fields": "link,title,content"}))
            except Exception as e:
                if pg_ > 1 and re.search(r"400|rest_post_invalid_page_number", str(e)):
                    break
                raise
            if not isinstance(posts, list) or not posts:
                break
            pages_ok += 1
            for p_ in posts:
                found += _sio_imgs(((p_.get("content") or {}).get("rendered")) or "", p_.get("link", ""), html.unescape(re.sub(r"<[^>]+>", "", (p_.get("title") or {}).get("rendered", ""))), now)
            _time.sleep(1.5)
            if len(posts) < 100:
                break
    except Exception as e:                             # 2) обхід: категорія «The Body» сторінками + сторінка схем
        mode = f"html ({err_text(e)[:40]})"
        links = [SIO_HOME + "anatomy-diagrams/"]
        for pg_ in range(1, 8):
            try:
                h_ = http_text(SIO_HOME + "category/the-body/" + (f"page/{pg_}/" if pg_ > 1 else ""))
            except Exception:
                break
            pages_ok += 1
            links += [u for u in re.findall(r'<h\d[^>]*>\s*<a[^>]+href="(https://sexinfoonline\.com/[a-z0-9-]+/)"', h_) if u not in links]
            _time.sleep(1.5)
            if f"/page/{pg_ + 1}/" not in h_:
                break
        for u in links[:45]:
            try:
                h_ = http_text(u)
            except Exception:
                continue
            t_ = re.search(r"<title>([^<]+)</title>", h_)
            found += _sio_imgs(h_, u, html.unescape(t_.group(1)).split(" – ")[0].split(" | ")[0] if t_ else u, now)
            _time.sleep(1.2)
    if not pages_ok:
        print(f"🧬 SexInfo: сайт недоступний ({mode}) — спробую наступного запуску")
        return False
    have = {x["img"]: x for x in (db_.get("sio") or {}).get("items", [])}
    new_n = 0
    for x in found:
        if x["img"] in have:
            continue
        if first:
            x["old"] = 1
        have[x["img"]] = x
        new_n += 1
    items = sorted(have.values(), key=lambda x: x.get("at", ""), reverse=True)[:200]
    db_["sio"] = {"items": items}
    st["at"], st["n"] = now.date().isoformat(), len(items)
    print(f"🧬 SexInfo: режим {mode}, сторінок {pages_ok}, схем знайдено {len(found)}, нових {new_n}, усього в боті {len(items)}")
    return True


def sx_pose_images(db_: dict, now: datetime) -> bool:
    """🛏 Малюнки поз: зображення зі статей Вікіпедії про пози + їхні підписи → поза, яку описує підпис (до 3 варіантів на позу).
    Статті — по 3 за запуск, оновлення раз на 90 днів; невдалі малюнки адмін/користувачі позначають «🚩» у боті (pos_bad)."""
    pc = db_.setdefault("poscap", {})                # стаття → {at, items:[{file, cap, …info}]}
    fresh = lambda x: x and x.get("at", "") >= (now.date() - timedelta(days=90)).isoformat()
    ch = False
    for art in [a for a in POSE_ARTS if not fresh(pc.get(a))][:6 if SX_FAST["on"] else 3]:
        if not sx_img_ok():                # ⏱ запуск і так довгий — решту наступного разу (інакше GitHub не встигає зберегти стан)
            break
        if _time.time() < WIKI_BLOCK["until"]:
            break
        try:
            caps = wiki_captions(art)
            files = [f for f in caps if not GAL_SKIP.search(f) and re.search(r"\.(jpe?g|png|svg|gif|tiff?)$", f, re.I)][:45]
            info = commons_info(files) if files else {}
        except Exception as e:
            if "429" in str(e):
                WIKI_BLOCK["until"] = _time.time() + 3600
                break
            print(f"🛏 Пози ({art}): {err_text(e)[:60]}")
            continue
        pc[art] = {"at": now.date().isoformat(), "items": [{"file": f, "cap": caps.get(f, ""), **info[f]} for f in files if f in info]}
        ch = True
        print(f"🛏 Пози: «{art}» — зображень {len(pc[art]['items'])}, з підписом {sum(1 for x in pc[art]['items'] if x['cap'])}")
    if not ch and db_.get("posimg2") and not [e for e in POS_BASE_EN if e not in db_["posimg2"] and (db_.get("posimg_cs_at") or {}).get(e, "") < (now.date() - timedelta(days=30)).isoformat()] \
            and not [e for e in POSE_MANUAL if e not in db_["posimg2"] and not ((db_.get("posimg_man") or {}).get(e) or {}).get("at")]:
        return False                                  # усе вже перевірено (і ручний список теж) — нічого робити
    names = list(dict.fromkeys(POS_BASE_EN + [str(x.get("en")) for x in db_.get("poscat") or [] if x.get("en")] + ["Standing carry"]))
    pool = [x for a in POSE_ARTS for x in (pc.get(a) or {}).get("items", [])]
    seen, uniq = set(), []
    for x in pool:
        if x["file"] not in seen:
            seen.add(x["file"]); uniq.append(x)
    out = {}
    arts_ok = [a for a in POSE_ARTS if (pc.get(a) or {}).get("items")]
    print(f"🛏 Пози: статей з зображеннями {len(arts_ok)}/{len(POSE_ARTS)}, зображень {len(uniq)}, з підписом {sum(1 for x in uniq if x.get('cap'))}"
          + (" · Вікіпедія обмежила запити — пауза" if _time.time() < WIKI_BLOCK["until"] else ""))
    for en in names:                                  # підпис у статті + опис файлу на Commons + назва файлу
        hit = [x for x in uniq if pose_match(en, f"{x.get('cap', '')} {x.get('title', '')}", x["file"])
               and not x.get("old") and not OLD_RX.search(f"{x.get('cap', '')} {x.get('title', '')} {x['file']} {x.get('by', '')}")]   # 🎨 без картин, скульптур, гравюр (09.12.2026)
        hit.sort(key=lambda x: (x["kind"] == "photo", not x.get("cap")))   # спершу малюнки-схеми з підписом
        if hit:
            out[en] = hit[:3]
    cs = db_.setdefault("posimg_cs", {})            # 🛟 обхід: пошук Commons для поз без підписаного малюнка (по 3 за запуск, повтор раз на 30 днів)
    tried = db_.setdefault("posimg_cs_at", {})
    for en in [e for e in names if e not in out and tried.get(e, "") < (now.date() - timedelta(days=30)).isoformat()][:6 if SX_FAST["on"] else 3]:
        if not sx_img_ok():
            break
        if _time.time() < WIKI_BLOCK["until"]:
            break
        try:
            got = pose_commons(en)
        except Exception as e:
            if "429" in str(e):
                WIKI_BLOCK["until"] = _time.time() + 3600
            break
        tried[en] = now.date().isoformat()
        if got:
            cs[en] = got
            print(f"🛏 «{en}»: малюнок знайдено пошуком Commons ({got[0].get('by', '')[:30]})")
    for en, v in cs.items():
        if en not in out and v:
            out[en] = v
    man_need = {en: fs for en, fs in POSE_MANUAL.items() if en in names and en not in out}
    if man_need:                                      # 🛏 ручний список — один запит до Commons на всі, кеш 30 днів
        mc = db_.setdefault("posimg_man", {})
        stale = [en for en in man_need if not mc.get(en) or mc[en].get("at", "") < (now.date() - timedelta(days=30)).isoformat()]
        if stale and _time.time() >= WIKI_BLOCK["until"]:
            try:
                info_m = commons_info([f for en in stale for f in man_need[en]])
                for en in stale:
                    mc[en] = {"at": now.date().isoformat(), "items": [{**info_m[f], "file": f, "cap": info_m[f].get("title", "")[:140]} for f in man_need[en] if f in info_m]}
                print(f"🛏 Пози: ручний список Commons — {sum(1 for en in stale if mc[en]['items'])}/{len(stale)} з малюнком")
            except Exception as e:
                if "429" in str(e):
                    WIKI_BLOCK["until"] = _time.time() + 3600
                print(f"🛏 Пози (ручний список): {err_text(e)[:60]}")
        for en in man_need:
            if (mc.get(en) or {}).get("items"):
                out[en] = mc[en]["items"]
    db_["posimg2"] = out
    miss = [en for en in names if en not in out]
    if uniq and not out:                              # 🧪 нічого не збіглось — показуємо приклади підписів у лог, щоб підлаштувати правила
        for x in uniq[:6]:
            print(f"🛏 приклад: {x['file'][5:60]} | «{(x.get('cap') or x.get('title') or '')[:80]}»")
    print(f"🛏 Пози з малюнком за підписом: {len(out)}/{len(names)}" + (f" · без малюнка: {', '.join(miss[:12])}" if miss else ""))
    return True


# ---------- 🩺 Медичні схеми одним стилем: OpenStax «Anatomy & Physiology» і Servier Medical Art (обидва CC BY 4.0) через Wikimedia Commons ----------
MED_Q = {   # ключ → (запити пошуку на Commons, обовʼязкове слово в назві/описі файлу)
    "vulva": (["OpenStax vulva", "Servier Medical Art vulva"], r"vulva|female external genital"),
    "female": (["OpenStax female reproductive system", "Servier Medical Art female genital"], r"female reproductive|female genital|uterus and|internal female"),
    "clitoris": (["clitoris anatomy diagram OpenStax", "Servier Medical Art clitoris"], r"clitor"),
    "uterus": (["OpenStax uterus", "Servier Medical Art uterus"], r"uter"),
    "cycle": (["OpenStax ovarian uterine cycle", "Servier Medical Art uterine cycle"], r"cycle"),
    "male": (["OpenStax male reproductive system", "Servier Medical Art male genital"], r"male reproductive|male genital"),
    "penis": (["OpenStax penis cross section", "Servier Medical Art penis"], r"penis|penile"),
    "testis": (["OpenStax testis", "Servier Medical Art testicle"], r"testi|testicle"),
    "prostate": (["OpenStax prostate", "Servier Medical Art prostate"], r"prostat"),
    "pelvic": (["OpenStax pelvic floor muscles", "Servier Medical Art pelvic floor"], r"pelvic floor|perine|levator"),
    "pregnancy": (["OpenStax pregnancy uterus fetus", "Servier Medical Art pregnancy"], r"pregnan|fetus|foetus"),
}
MED_SRC = re.compile(r"openstax|servier", re.I)
OSX_BASE = "https://openstax.org/books/anatomy-and-physiology-2e/pages/"
OSX_MAP = {   # 📚 підручник OpenStax «Anatomy & Physiology 2e» (CC BY 4.0): ключ → [(сторінка, назва рисунка)]
    "vulva": [("27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system", r"vulva")],
    "clitoris": [("27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system", r"vulva")],
    "female": [("27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system", r"female reproductive system|ovaries, uterine tubes")],
    "uterus": [("27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system", r"ovaries, uterine tubes|uterus")],
    "cycle": [("27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system", r"hormone levels|menstrual|ovulation")],
    "male": [("27-1-anatomy-and-physiology-of-the-testicular-reproductive-system", r"testicular reproductive system|scrotum")],
    "penis": [("27-1-anatomy-and-physiology-of-the-testicular-reproductive-system", r"penis")],
    "testis": [("27-1-anatomy-and-physiology-of-the-testicular-reproductive-system", r"anatomy of the testis|scrotum and testes")],
    "prostate": [("27-1-anatomy-and-physiology-of-the-testicular-reproductive-system", r"testicular reproductive system")],
    "pelvic": [("11-4-axial-muscles-of-the-abdominal-wall-and-thorax", r"pelvic floor|perine")],
    "pregnancy": [("28-4-maternal-changes-during-pregnancy-labor-and-birth", r"uterus.*pregnan|pregnan")]}
OSX_KNOWN = {   # 🛟 запасні адреси рисунків (перевірено 07.12.2026), якщо сторінку не вдалося розібрати
    "27-2-anatomy-and-physiology-of-the-ovarian-reproductive-system": ("20260604.144757", [
        ("Figure 27.9 Female Reproductive System", "1ea115cf35f7999867f3eda8538332a5f2257792"), ("Figure 27.10 The Vulva", "b83a326160c3c061c9a2a7b969ed62009502b5fb"),
        ("Figure 27.13 Hormonal Regulation of Ovulation", "df62333694b924a3a042b077ca6999ea12d2c1f9"), ("Figure 27.14 Ovaries, Uterine Tubes, and Uterus", "d4aecde72c0a387444c2c076069ca64b3347189c"),
        ("Figure 27.15 Hormone Levels in Ovarian and Menstrual Cycles", "cdcdf2286ebcf71c2c109cbb44f5965ff258bf5a")]),
    "27-1-anatomy-and-physiology-of-the-testicular-reproductive-system": ("20260604.144757", [
        ("Figure 27.2 Testicular Reproductive System", "042d21957f771b1d4f914c8ce874c5ca2fac7d65"), ("Figure 27.3 The Scrotum and Testes", "812d4f0375ca23ad5352e2a16b013f50b5a08d83"),
        ("Figure 27.4 Anatomy of the Testis", "79fb628b116b4a7c8b7aa8a1a417b8e48aa2ce9a"), ("Figure 27.7 Cross-Sectional Anatomy of the Penis", "473ce6748c463468fd57ff3c64a0ac92cd986530")])}
OSX_CACHE: dict = {}


def openstax_figs(slug: str) -> list:
    """Рисунки сторінки підручника OpenStax: [(назва, адреса зображення)]. Розбір HTML → запасний список."""
    if slug in OSX_CACHE:
        return OSX_CACHE[slug]
    figs = []
    try:
        h = http_text(OSX_BASE + slug)
        srcs = re.findall(r'(?:https://openstax\.org)?/apps/(?:image-cdn/v1/[^"\s]*?/)?apps/archive/([\d.]+)/resources/([0-9a-f]{40})', h)
        titles = re.findall(r'os-number">\s*([\d.]+)\s*</span>.*?os-title">([^<]+)<', h, re.S)
        alts = re.findall(r'resources/([0-9a-f]{40})[^>]*?alt="([^"]*)"', h)
        alt_by = {a: t for a, t in alts}
        seen = []
        for ver, sha in srcs:
            if sha not in [x[1] for x in seen]:
                seen.append((ver, sha))
        for i, (ver, sha) in enumerate(seen):
            t = f"Figure {titles[i][0]} {titles[i][1]}" if i < len(titles) and len(titles) == len(seen) else alt_by.get(sha, "")
            figs.append((html.unescape(t).strip(), f"https://openstax.org/apps/archive/{ver}/resources/{sha}"))
    except Exception as e:
        print(f"📚 OpenStax ({slug[:30]}): {err_text(e)[:60]}")
    if not any(t for t, _ in figs) and slug in OSX_KNOWN:
        ver, lst = OSX_KNOWN[slug]
        figs = [(t, f"https://openstax.org/apps/archive/{ver}/resources/{sha}") for t, sha in lst]
        print(f"📚 OpenStax ({slug[:30]}): розбір сторінки не вдався — запасний список ({len(figs)} рис.)")
    OSX_CACHE[slug] = figs
    return figs


def openstax_items(k: str) -> list:
    out = []
    for slug, rx in OSX_MAP.get(k, []):
        for t, u in openstax_figs(slug):
            if t and re.search(rx, t, re.I) and u not in [x["url"] for x in out]:
                out.append({"url": u, "page": OSX_BASE + slug, "lic": "CC BY 4.0", "by": "OpenStax, Anatomy & Physiology 2e", "title": t[:120],
                            "cap": t[:120], "kind": "draw", "set": "OpenStax"})
    return out[:3]


SERVIER_CATS = ["https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/",
                "https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/page/2/",
                "https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/page/3/",
                "https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/female-genitalia/",
                "https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/female-genitalia/page/2/",
                "https://smart.servier.com/category/anatomy-and-the-human-body/reproductive-system/male-genitalia/"]


def servier_catalog(db_: dict, now: datetime) -> list:
    """Каталог Servier Medical Art (репродуктивна система): назва з адреси сторінки + картинка. Кеш у sexed.json на 60 днів."""
    c = db_.get("servier") or {}
    if c.get("at", "") >= (now.date() - timedelta(days=60)).isoformat() and c.get("items"):
        return c["items"]
    out, seen = [], set()
    for url in SERVIER_CATS:
        try:
            h = http_text(url)
        except Exception as e:
            print(f"Servier {url.split('/')[-2]}: {err_text(e)[:50]}"); continue
        for part in re.split(r'href="https://smart\.servier\.com/smart_image/', h)[1:]:
            slug = part.split('"', 1)[0].strip("/")
            im = re.search(r'(https://smart\.servier\.com/wp-content/uploads/[^"\'\s]+?\.(?:png|jpe?g))', part[:2500], re.I)
            if not slug or not im or slug in seen:
                continue
            seen.add(slug)
            out.append({"url": im.group(1), "page": f"https://smart.servier.com/smart_image/{slug}/", "lic": "CC BY 4.0", "by": "Servier Medical Art",
                        "title": slug.replace("-", " "), "cap": re.sub(r"-\d+$", "", slug).replace("-", " "), "kind": "draw", "set": "Servier Medical Art"})
    print(f"🩺 Servier напряму: {len(out)} ілюстрацій")
    db_["servier"] = {"at": now.date().isoformat() if out else (now.date() - timedelta(days=55)).isoformat(), "items": out}
    return out


def pose_commons(en: str) -> list:
    """🛟 Обхід для пози без підписаного малюнка: пошук на Commons за назвою пози; беремо лише малюнки (не фото), де назва/опис описує саме цю позу."""
    res = []
    for q in (f"{en} sex position drawing", f"{en} Seedfeeder"):
        _time.sleep(1.2)
        r = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query", "format": "json", "list": "search", "srnamespace": 6, "srlimit": 10, "srsearch": q}), headers=WIKI_UA)
        res += [x["title"] for x in (r.get("query") or {}).get("search", []) if x["title"] not in res]
    info = commons_info(res[:20]) if res else {}
    out = []
    for f, x in info.items():
        blob_ = f"{f} {x.get('title', '')} {x.get('by', '')}"
        if (x["kind"] == "draw" and not x.get("old") and not GAL_SKIP.search(f) and pose_match(en, x.get("title", ""), f)
                and re.search(r"\bsex|position|coit|intercourse|erotic|kama ?sutra|seedfeeder|making love", blob_, re.I)):   # лише сексуальний контекст (не «метелик-комаха»)
            out.append({**x, "file": f, "cap": x.get("title", "")[:140]})
    out.sort(key=lambda x: "seedfeeder" not in (x.get("by", "") + x["file"]).lower())
    return out[:2]


def sx_med_images(db_: dict, now: datetime) -> bool:
    """🩺 Схеми OpenStax/Servier для анатомії, «Чоловічого здоровʼя» й «Етапів життя» → db_["gal"]["med_<ключ>"] (по 3 ключі за запуск, раз на 180 днів)."""
    gal, ch = db_.setdefault("gal", {}), False
    if db_.get("med_ver") != 3:                       # 🔁 одноразово: схеми заново — тепер першим джерелом підручник OpenStax напряму
        for k_ in MED_Q:
            if gal.get("med_" + k_):
                gal["med_" + k_]["at"] = ""
        db_["med_ver"] = 3
    fresh = lambda x: x and x.get("at", "") >= (now.date() - timedelta(days=180)).isoformat()
    for k, (qs, must) in [x for x in MED_Q.items() if not fresh(gal.get("med_" + x[0]))][:6 if SX_FAST["on"] else 3]:
        if not sx_img_ok():
            break
        files, info = [], {}
        try:
            for q in (qs if _time.time() >= WIKI_BLOCK["until"] else []):   # Commons — лише поки Вікіпедія не обмежила; OpenStax нижче — завжди
                _time.sleep(1.2)
                r = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode({
                    "action": "query", "format": "json", "list": "search", "srnamespace": 6, "srlimit": 15, "srsearch": q}), headers=WIKI_UA)
                files += [x["title"] for x in (r.get("query") or {}).get("search", []) if x["title"] not in files]
            info = commons_info(files[:40]) if files else {}
        except Exception as e:
            if "429" in str(e):
                WIKI_BLOCK["until"] = _time.time() + 3600
            print(f"🩺 Схеми ({k}): Commons — {err_text(e)[:60]}; беру OpenStax/Servier напряму")
            files, info = [], {}
        items = openstax_items(k)                     # 📚 1) підручник OpenStax напряму (найточніше: рисунок саме цієї теми)
        for f in files:
            x = info.get(f)
            if not x:
                continue
            blob = f"{f} {x.get('title', '')} {x.get('by', '')}"
            if k != "pelvic" and re.search(r"muscle|perine|levator", blob, re.I):   # м'язи промежини — лише в «тазове дно», не як схема вульви
                continue
            if MED_SRC.search(blob) and re.search(must, blob, re.I):   # лише набори OpenStax / Servier і лише потрібний орган
                items.append({**x, "kind": "draw", "cap": re.sub(r"^File:|\.\w+$", "", f)[:120],
                              "set": "OpenStax" if re.search("openstax", blob, re.I) else "Servier Medical Art"})
        if not items:                                 # 🛟 обхід 1: Commons не знайшов — беремо напряму з каталогу Servier Medical Art (CC BY 4.0)
            items = [x for x in servier_catalog(db_, now) if re.search(must, x["cap"], re.I)][:3]
            if items:
                print(f"🩺 Схеми «{k}»: Commons — 0, Servier напряму — {len(items)}")
        if not items and (gal.get("med_" + k) or {}).get("items"):
            items = gal["med_" + k]["items"]          # 🛟 обхід 2: лишаємо попередні
        gal["med_" + k] = {"at": now.date().isoformat() if items else (now.date() - timedelta(days=170)).isoformat(), "items": items[:4]}   # порожньо — повтор через ~10 днів
        ch = True
        print(f"🩺 Схеми «{k}»: знайдено {len(items)} (OpenStax {sum(1 for x in items if x.get('set') == 'OpenStax')}, Servier {sum(1 for x in items if x.get('set') == 'Servier Medical Art')})")
    return ch


def sx_galleries(db_: dict, now: datetime) -> bool:
    """Галереї з Вікіпедії/Commons — по 3 статті за запуск, оновлення раз на 90 днів."""
    if db_.get("gal_ver") != 3:                       # 🔁 одноразово: галереї заново — без старих зображень і мистецтва, першими сучасні фото
        for d_ in (db_.get("gal") or {}, db_.get("posgal") or {}):
            for v_ in d_.values():
                v_["at"] = ""                         # старі зображення лишаються, доки не прийдуть нові
        db_["gal_ver"] = 3
    if db_.get("gal_cat_ver") != 5:                   # 🔁 одноразово: галереї з категоріями Commons — оновити зараз, а не через 90 днів (v3: + вульва, пеніс, без тварин)
        for k_ in [*WIKI_CAT, "vagina", "erection", "size", "orgasm", "mutual"]:
            if (db_.get("gal") or {}).get(k_):
                db_["gal"][k_]["at"] = ""
        db_["gal_cat_ver"] = 5
    gal, pg, ch = db_.setdefault("gal", {}), db_.setdefault("posgal", {}), False
    fresh = lambda x: x and x.get("at", "") >= (now.date() - timedelta(days=90)).isoformat()
    todo = [("g", k, a) for k, a in WIKI_GAL.items() if not fresh(gal.get(k))] + [("p", k, a) for k, a in WIKI_POS.items() if not fresh(pg.get(k))]
    todo.sort(key=lambda t: bool(((gal if t[0] == "g" else pg).get(t[1]) or {}).get("items")))   # спершу ті, де зображень ще немає зовсім
    for typ, k, art in todo[:8 if SX_FAST["on"] else 4]:
        if _time.time() < WIKI_BLOCK["until"] or not sx_img_ok():
            break
        try:
            items = wiki_gallery(art)
        except Exception as e:
            if "429" in str(e):
                WIKI_BLOCK["until"] = _time.time() + 3600
                break
            print(f"Галерея ({art}): {err_text(e)[:60]}")
            continue
        items = [x for x in items if not is_animal(x)]   # 🐾 без тварин
        if typ == "g" and k in PHOTO_Q and (k in PHOTO_ALWAYS or sum(1 for x in items if x["kind"] == "photo") < 3) and sx_img_ok():   # 📷 мало сучасних фото — доповнюємо з Commons
            try:
                items = [x for x in items if x["kind"] == "photo"] + commons_photos_x(k, [x["url"] for x in items]) + [x for x in items if x["kind"] != "photo"]
            except Exception as e:
                if "429" in str(e):
                    WIKI_BLOCK["until"] = _time.time() + 3600
                print(f"Галерея «{art}»: фото з Commons — {err_text(e)[:50]}")
        if typ == "g" and k in WIKI_CAT and sx_img_ok():   # 🗂 + схеми й фото з категорії Commons
            try:
                extra = []
                for cat_ in WIKI_CAT[k].split("|"):        # кілька категорій: по 8 з кожної, без дублів
                    extra += commons_cat(cat_, [x["url"] for x in items + extra])
                items = items + extra
                print(f"Галерея «{art}»: + категорія Commons «{WIKI_CAT[k]}» — {len(extra)}")
            except Exception as e:
                if "429" in str(e):
                    WIKI_BLOCK["until"] = _time.time() + 3600
                print(f"Галерея «{art}»: категорія Commons — {err_text(e)[:50]}")
        old_ = [x for x in ((gal if typ == "g" else pg).get(k) or {}).get("items") or [] if not is_animal(x) and not OLD_RX.search(f"{x.get('title', '')} {x.get('page', '')} {x.get('by', '')}")]
        if not items and old_:                        # 🛟 обхід: стаття тимчасово без вільних зображень / збій — лишаємо попередні
            print(f"Галерея «{art}»: нових зображень 0 — лишаю попередні ({len(old_)})")
            items = old_
        (gal if typ == "g" else pg)[k] = {"at": now.date().isoformat(), "items": [x for x in items if not re.search(r"rare books|onanism|self-pollution|venereal", f"{x.get('title', '')} {x.get('cap', '')}", re.I)][:20 if k in PHOTO_ALWAYS else 16 if k in WIKI_CAT else 10]}
        ch = True
        print(f"Галерея «{art}»: схем {sum(1 for x in items if x['kind'] == 'draw')}, фото {sum(1 for x in items if x['kind'] == 'photo')}")
    return ch


def sx_positions_catalog(db_: dict) -> bool:
    """Каталог поз: розділи статті Вікіпедії «List of sex positions» → ШІ переказує (з посиланням), малюнки — Wikimedia Commons."""
    pimg = db_.setdefault("posimg", {})              # пошук малюнків поз у Commons вимкнено — давав невідповідності;
    for en in []:                                     # тепер — лише зображення зі статті Вікіпедії про цю позу (posgal)
        if en in pimg:
            continue
        mw = [w for w in re.findall(r"[a-z0-9-]+", en.lower()) if w not in ("position", "sex", "the", "of", "a", "style", "with", "by", "to")][:2] or [en.lower()]
        im_ = commons_image(f"{en} sex position", drawing_only=True, must=mw, must_all=True)
        if im_ is None and _time.time() < WIKI_BLOCK["until"]:
            break
        pimg[en] = im_ or {}
        if sum(1 for e in POS_BASE_EN if e in pimg) % 4 == 0:
            break                                     # по 4 за запуск
    if db_.get("cat_ver") != 3:                       # перебудова каталогу (до 40 поз, розширені описи)
        db_["poscat"], db_["cat_ver"] = [], 3
    half_ = f"{datetime.now().year}-H{1 if datetime.now().month <= 6 else 2}"
    if db_.get("poscat") and db_.get("cat_half") != half_:   # 🔁 раз на пів року — звіряємо зі статтею Вікіпедії, нові пози позначаємо «🆕»
        db_["cat_old"] = [str(x.get("en", "")).lower() for x in db_["poscat"]]
        db_["poscat_prev"], db_["poscat"] = db_["poscat"], []
    db_["cat_half"] = half_
    cat = db_.get("poscat") or []
    if 0 < len(cat) < 10 and db_.get("cat_try") != f"{datetime.now():%Y-%m-%d}":   # 🩹 ШІ колись повернув обрізаний список (1 поза) — перебудовуємо, раз на добу
        db_["cat_try"] = f"{datetime.now():%Y-%m-%d}"
        db_["poscat_prev"], cat = cat, []
    if not cat:
        try:
            r = http_json("https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
                "action": "parse", "page": "List of sex positions", "prop": "wikitext", "format": "json", "formatversion": 2}),
                headers={"User-Agent": "svitlo-bot/1.0 (education)"})
            wt = (r.get("parse") or {}).get("wikitext", "")
        except Exception as e:
            print(f"Вікіпедія (пози): {err_text(e)[:80]}")
            return False
        txt = re.sub(r"\{\{.*?\}\}|<ref.*?</ref>|<ref[^>]*/>|\[\[(?:File|Image):.*?\]\]", "", wt, flags=re.S)[:20000]
        raw = gemini("Ось вікітекст статті Вікіпедії про сексуальні пози. Обери до 40 поз (різні, без повторів, включно з варіаціями). Для кожної поверни JSON: "
                     "name (українською), en (англійська назва), how (2 речення: як виконувати — лише за текстом статті), "
                     "why (1 речення: чим хороша), tags (з переліку: clit — більше стимуляції клітора, gspot — кут на передню стінку (точка G), deep — глибина, intim — близькість і контакт очима, "
                     "rest — мало зусиль, back — щадить спину, preg — підходить під час вагітності), level (1–3, складність), "
                     "tip (1 коротка порада), detail (3–5 речень: варіанти, як зробити зручніше, кому підходить — лише за текстом статті, без вигадок), "
                     "anchor (заголовок розділу англійською як у статті). Лише JSON-масив.\n\n" + txt,
                     json_mode=True, relaxed=True, max_tokens=12000)
        try:
            cat = [x for x in json.loads(raw or "[]") if x.get("name") and x.get("en")][:40]
        except Exception:
            cat = []
        for x in cat:
            x["src"] = "https://en.wikipedia.org/wiki/List_of_sex_positions#" + urllib.parse.quote(str(x.get("anchor") or x["en"]).replace(" ", "_"))
            if db_.get("cat_old") and str(x["en"]).lower() not in db_["cat_old"]:
                x["new"] = datetime.now().strftime("%d.%m.%Y")   # 🆕 зʼявилась у статті з минулої перевірки
        if not cat and db_.get("poscat_prev"):          # ШІ не відповів — лишаємо попередній каталог
            cat = db_["poscat_prev"]
        db_.pop("poscat_prev", None)
        db_["poscat"] = cat
        if not cat:
            return False
    n = 0
    for x in cat:                                     # малюнки — до 6 за запуск
        if "img" in x or n >= 6:
            continue
        mw = [w for w in re.findall(r"[a-z0-9-]+", x["en"].lower()) if w not in ("position", "sex", "the", "of", "a", "style")][:2] or [x["en"].lower()]
        im_ = {}                                      # пошук по Commons вимкнено (невідповідності) — лише статті про позу
        if im_ is None and _time.time() < WIKI_BLOCK["until"]:
            break                                     # 429 — спробуємо наступного разу
        x["img"] = {}                                 # лише зображення зі статті про позу (posgal) — інакше без картинки
        n += 1
    return True


def sx_art_images(db_: dict) -> bool:
    art = db_.setdefault("art", {})
    ch = False
    for k, q in SX_ART_Q:
        if k not in art:
            im = commons_image(q, must=SX_MUST.get(k))
            if im is None and _time.time() < WIKI_BLOCK["until"]:
                break
            art[k] = im or {}
            ch = True
            break                                     # по одному за запуск
    return ch


def sx_size_chart() -> None:
    """Діаграма «Розподіл довжини пеніса в ерекції» — за даними Veale et al., 2015 (BJU Int., ~15 500 чоловіків): середнє 13,12 см, SD 1,66."""
    fp = Path("sx/penis_size.png")
    if fp.exists():
        return
    try:
        from PIL import Image, ImageDraw, ImageFont
        import math
    except Exception:
        return
    Path("sx").mkdir(exist_ok=True)
    W, H, L, R, T, B = 900, 470, 60, 860, 70, 390
    img = Image.new("RGB", (W, H), (255, 255, 255)); d = ImageDraw.Draw(img)
    try:
        f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18); fb = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 22)
    except Exception:
        f = fb = ImageFont.load_default()
    mu, sd, x0, x1 = 13.12, 1.66, 7.0, 19.5
    X = lambda v: L + (v - x0) / (x1 - x0) * (R - L)
    pdf = lambda v: math.exp(-((v - mu) / sd) ** 2 / 2)
    Y = lambda p_: B - p_ * (B - T - 20)
    lo, hi = mu - 1.645 * sd, mu + 1.645 * sd     # 5–95 перцентилі
    pts = [(X(x0 + i * (x1 - x0) / 400), Y(pdf(x0 + i * (x1 - x0) / 400))) for i in range(401)]
    band = [(X(lo), B)] + [p for p in pts if X(lo) <= p[0] <= X(hi)] + [(X(hi), B)]
    d.polygon(band, fill=(248, 205, 225)); d.line(pts, fill=(214, 51, 132), width=4); d.line([(L, B), (R, B)], fill=(90, 90, 90), width=2)
    for v in range(8, 20):
        d.line([(X(v), B), (X(v), B + 6)], fill=(90, 90, 90), width=2); d.text((X(v) - 10, B + 10), str(v), fill=(60, 60, 60), font=f)
    d.line([(X(mu), T + 15), (X(mu), B)], fill=(120, 30, 80), width=2)
    d.text((X(mu) + 10, T + 5), f"середнє {mu:.1f} см".replace(".", ","), fill=(120, 30, 80), font=f)
    d.text((X(lo) + 8, B - 40), "90% чоловіків:", fill=(60, 60, 60), font=f); d.text((X(lo) + 8, B - 18), f"{lo:.1f}–{hi:.1f} см".replace(".", ","), fill=(60, 60, 60), font=f)
    d.text((L, 18), "Довжина пеніса в ерекції — розподіл", fill=(30, 30, 30), font=fb)
    d.text((L, H - 35), "Veale et al., BJU International, 2015 · ~15 500 чоловіків · см", fill=(130, 130, 130), font=f)
    img.save(fp, "PNG", optimize=True)


def sx_technique_diagrams() -> None:
    """Схеми чотирьох технік (без людей): напрям руху — малюємо самі."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return
    Path("sx").mkdir(exist_ok=True)
    try:
        f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 30)
    except Exception:
        f = ImageFont.load_default()
    for name, label in (("angling", "Angling — нахил"), ("rocking", "Rocking — погойдування"), ("shallowing", "Shallowing — неглибоко"), ("pairing", "Pairing — у парі")):
        fp = Path(f"sx/tech_{name}.png")
        if fp.exists():
            continue
        img = Image.new("RGB", (720, 360), (255, 247, 250)); d = ImageDraw.Draw(img)
        d.text((30, 25), label, fill=(150, 30, 90), font=f)
        c = (214, 51, 132)
        if name == "angling":
            d.line([(180, 280), (540, 160)], fill=c, width=14); d.polygon([(540, 160), (500, 150), (515, 190)], fill=c)
            d.arc([140, 120, 300, 280], 200, 320, fill=(120, 120, 120), width=6)
        elif name == "rocking":
            d.arc([150, 110, 570, 330], 200, 340, fill=c, width=14); d.polygon([(560, 180), (530, 160), (530, 205)], fill=c)
            d.polygon([(165, 180), (195, 160), (195, 205)], fill=c)
        elif name == "shallowing":
            for x0 in (200, 300, 400):
                d.line([(x0, 220), (x0 + 60, 220)], fill=c, width=12); d.polygon([(x0 + 60, 205), (x0 + 85, 220), (x0 + 60, 235)], fill=c)
            d.line([(520, 150), (520, 290)], fill=(120, 120, 120), width=6)
        else:
            d.ellipse([200, 150, 320, 270], outline=c, width=12); d.ellipse([400, 150, 520, 270], outline=(120, 120, 120), width=12)
            d.text((335, 185), "+", fill=c, font=f)
        img.save(fp, "PNG", optimize=True)


# ---------- 🌅 Ранковий імпульс (для всіх, за бажанням): мотивація й розвиток або класична еротика / dark (суспільне надбання) ----------
IMP_FILE = Path("impulse.json")
IMP_BOOKS = [   # суспільне надбання (Project Gutenberg): від чуттєвого до відвертого й темного
    ("Venus in Furs", "Леопольд фон Захер-Мазох", "1870"), ("Fanny Hill", "Джон Клеланд", "1748"), ("Justine", "Маркіз де Сад", "1791"),
    ("Lady Chatterley's Lover", "Д. Г. Лоуренс", "1928"), ("Women in Love", "Д. Г. Лоуренс", "1920"),
    ("The Perfumed Garden", "шейх Нафзаві (пер. Р. Бертона)", "XV ст."), ("Kama Sutra", "Ватсьяяна (пер. Р. Бертона)", "II–IV ст."),
    ("Song of Songs", "Пісня пісень (пер. короля Якова)", "1611"), ("Leaves of Grass", "Волт Вітмен", "1855"),
    ("The Art of Love", "Овідій", "I ст."), ("Sappho", "Сапфо (пер. Г. Вортона)", "VI ст. до н. е."),
    ("Songs of Bilitis", "П'єр Луїс", "1894"), ("Flowers of Evil", "Шарль Бодлер", "1857"), ("Carmilla", "Шерідан Ле Фаню", "1872"),
    ("Dracula", "Брем Стокер", "1897"), ("Salome", "Оскар Вайлд", "1891"), ("Nana", "Еміль Золя", "1880"),
    ("The Awakening", "Кейт Шопен", "1899"), ("Letters of John Keats to Fanny Brawne", "Джон Кітс", "1819–1820")]
IMP_KEYS = re.compile(r"\b(kiss|lips|bosom|breast|desire|passion|naked|embrace|trembl|whip|lust|caress|thigh|fur|pleasure|ardent|flesh|"
                      r"love|beloved|body|bed|blood|burn|sweet)\w*", re.I)
AGE_OK: set = set()
GUT_IDS = {"Venus in Furs": 6852, "Fanny Hill": 25305, "Women in Love": 4240, "Kama Sutra": 27827, "Leaves of Grass": 1322,
           "Flowers of Evil": 36098, "Carmilla": 10007, "Dracula": 345, "Salome": 42704, "Nana": 5250, "The Awakening": 160}   # номери Project Gutenberg


def gutenberg_book(title: str) -> tuple[int | None, str]:
    """Текст книги прямо з gutenberg.org: за відомим номером або через пошук Gutenberg."""
    bid = GUT_IDS.get(title)
    if not bid:
        page = http_text("https://www.gutenberg.org/ebooks/search/?" + urllib.parse.urlencode({"query": title}))
        m = re.search(r'href="/ebooks/(\d+)"', page)
        bid = int(m.group(1)) if m else None
    if not bid:
        return None, ""
    for u in (f"https://www.gutenberg.org/cache/epub/{bid}/pg{bid}.txt", f"https://www.gutenberg.org/files/{bid}/{bid}-0.txt"):
        try:
            return bid, http_text(u)
        except Exception:
            continue
    return bid, ""


def impulse_refresh(st: dict, now: datetime) -> None:
    """Мотивація — раз на тиждень (ZenQuotes + переклад); класична еротика — по одній книзі за запуск, доки не зберемо всі."""
    try:
        db_ = json.loads(IMP_FILE.read_text("utf-8"))
    except Exception:
        db_ = {"mot": [], "dark": [], "books": {}}
    ch = False
    wk = f"{now:%G-%V}"
    if db_.get("mot_week") != wk:
        try:
            qs = http_json("https://zenquotes.io/api/quotes")[:50]
            raw = gemini("Переклади цитати українською (природно, без кальки) і до кожної додай коротку практику або питання дня (1 речення) "
                         "на тему: робочий день і фокус, розвиток і навчання, пізнати себе, відпочинок і відновлення, стосунки. Враховуй українські реалії: "
                         "м'яко, без тиску й «токсичного позитиву», без новин про війну. Поверни JSON-масив у тому ж порядку: "
                         "[{\"uk\": \"…\", \"tip\": \"…\", \"theme\": \"фокус|розвиток|самопізнання|відпочинок|стосунки\"}].\n\n"
                         + json.dumps([{"q": q.get("q"), "a": q.get("a")} for q in qs], ensure_ascii=False), json_mode=True, max_tokens=6000)
            tr = json.loads(raw or "[]")
            mot = [{"uk": t.get("uk"), "orig": q.get("q"), "a": q.get("a"), "tip": t.get("tip"), "theme": t.get("theme")}
                   for q, t in zip(qs, tr) if t.get("uk")]
            if mot:
                db_["mot"], db_["mot_week"], ch = mot, wk, True
        except Exception as e:
            print(f"Імпульс (мотивація): {err_text(e)[:100]}")
    tried = db_.setdefault("tried", {})               # невдалі спроби — повтор через добу, а поки беремо наступну книгу
    todo = [b for b in IMP_BOOKS if b[0] not in db_["books"] and tried.get(b[0]) != now.date().isoformat()][:1]
    for title, author, year in todo:                  # дослівні фрагменти з Project Gutenberg (суспільне надбання)
        try:
            bid, text = gutenberg_book(title)
            if not bid:
                db_["books"][title] = {"none": True}; ch = True   # книги немає на Gutenberg — пропускаємо назавжди
                continue
            if not text:
                tried[title] = now.date().isoformat(); ch = True
                continue
            bk = {"id": bid}
            paras = [re.sub(r"\s+", " ", p_).strip() for p_ in re.split(r"\n\s*\n", text)]
            cands = [p_ for p_ in paras if 150 < len(p_) < 700 and IMP_KEYS.search(p_)][:60]
            raw = gemini("Ось абзаци з класичного твору (суспільне надбання). Обери 10 найчуттєвіших або найтемніших фрагментів. Для кожного візьми "
                         "ДОСЛІВНИЙ уривок (1–3 речення, без змін) і переклади українською літературно. JSON-масив: [{\"orig\": \"дослівно\", \"uk\": \"переклад\"}].\n\n"
                         + json.dumps(cands, ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=5000)
            got = [x for x in json.loads(raw or "[]") if x.get("orig")]
            link = f"https://www.gutenberg.org/ebooks/{bk.get('id')}"
            for x in got:
                if x.get("orig") and re.sub(r"\s+", " ", x["orig"])[:30] in re.sub(r"\s+", " ", text):   # лише справді дослівні
                    db_["dark"].append({"uk": x.get("uk"), "orig": x["orig"][:500], "book": title, "author": author, "year": year, "url": link})
            db_["books"][title] = {"id": bk.get("id"), "n": len(got)}; ch = True
            print(f"Імпульс: «{title}» — фрагментів {sum(1 for d in db_['dark'] if d['book'] == title)}")
        except Exception as e:
            tried[title] = now.date().isoformat(); ch = True
            print(f"Імпульс ({title}): {err_text(e)[:100]} — повторю завтра, беру наступну")
    if ch:
        IMP_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")


def impulse_messages(st: dict, now: datetime, today_key: str) -> list:
    """Дві окремі підписки: 🌅 «Ранковий імпульс» (мотивація) і 🕯 «Шепіт класиків 18+» (класична еротика) — кожна у свій час."""
    try:
        db_ = json.loads(IMP_FILE.read_text("utf-8"))
    except Exception:
        return []
    out = []
    for sub, kind in (("imp", "mot"), ("ero", "dark")):
        sent = st.setdefault(f"{sub}_sent", {})
        pool = db_.get(kind) or []
        for c, p_ in PROF.items():
            im = (p_ or {}).get(sub) or {}
            if not im.get("on") or sent.get(c) == today_key or not pool:
                continue
            h = int(im.get("h") or (8 if sub == "imp" else 22))
            if not (h <= now.hour < h + 3) or (im.get("days") == "wd" and now.weekday() >= 5):
                continue
            if kind == "dark" and c not in AGE_OK:
                continue
            if f"{sub}:{c}:{today_key}" not in claim([f"{sub}:{c}:{today_key}"]):
                sent[c] = today_key; continue          # 🔒 уже надіслав паралельний запуск
            if kind == "dark":                        # 🕯 щодня інша книга (випадково), без повторів уривків
                import random as _r
                seen_ = st.setdefault("ero_seen", {}).setdefault(c, [])
                books_ = sorted({x_["book"] for x_ in pool})
                last_b = st.setdefault("ero_book", {}).get(c)
                pick_b = _r.choice([b_ for b_ in books_ if b_ != last_b] or books_)
                cand_ = [x_ for x_ in pool if x_["book"] == pick_b and x_["orig"][:40] not in seen_] or [x_ for x_ in pool if x_["book"] == pick_b]
                x = _r.choice(cand_)
                st["ero_book"][c] = pick_b
                st["ero_seen"][c] = (seen_ + [x["orig"][:40]])[-200:]
            else:
                x = pool[(now.date().toordinal() + int(hashlib.md5((c + sub).encode()).hexdigest()[:6], 16)) % len(pool)]
            if kind == "dark":
                txt = (f"🕯 <b>Шепіт класиків · 18+</b>\n\n«{esc(x['uk'])}»\n\n<i>{esc(x['orig'])}</i>\n— <b>{esc(x['author'])}</b>, «{esc(x['book'])}» ({esc(x['year'])}) · "
                       f'<a href="{x["url"]}">Project Gutenberg</a>')
            else:
                txt = (f"🌅 <b>Ранковий імпульс</b>\n\n«{esc(x['uk'])}»\n— {esc(x.get('a') or '')}\n<i>{esc(x.get('orig') or '')}</i>\n\n💡 {esc(x.get('tip') or '')}"
                       f'\n<i>Цитата — <a href="https://zenquotes.io/">ZenQuotes</a></i>')
            sent[c] = today_key
            out.append((c, txt, None))
        st[f"{sub}_sent"] = {k: v for k, v in sent.items() if v == today_key}
    return out


# ---------- 🎵 Музика: власний рейтинг трендів (Last.fm + YouTube + Deezer), щоденні знімки лічильників ----------
LASTFM_KEY = (os.environ.get("LASTFM_KEY") or "").strip()
MUSIC_FILE = Path("music.json")
MUSIC_GENRES = {   # код: (назва, тег Last.fm, жанр Deezer або None)
    "pop": ("Pop", "pop", 132), "rock": ("Rock", "rock", 152), "rap": ("Rap / Hip-hop", "hip-hop", 116), "phonk": ("Phonk", "phonk", None),
    "edm": ("EDM / Dance", "dance", 113), "house": ("House", "house", None), "techno": ("Techno", "techno", None), "dnb": ("Drum & Bass", "drum and bass", None),
    "metal": ("Metal", "metal", 464), "indie": ("Indie", "indie", 85), "rnb": ("R&B", "rnb", 165), "kpop": ("K-pop", "k-pop", None),
    "jazz": ("Jazz", "jazz", 129), "lofi": ("Lo-fi", "lo-fi", None), "ambient": ("Ambient", "ambient", None), "latin": ("Latin", "latin", 197),
    "punk": ("Punk", "punk", None), "synth": ("Synthwave", "synthwave", None), "darkpop": ("Dark pop", "dark pop", None),
    "folk": ("Folk", "folk", None), "soul": ("Soul / Funk", "soul", 169), "blues": ("Blues", "blues", 153), "classical": ("Classical", "classical", 98),
    "ost": ("Саундтреки", "soundtrack", 173), "reggae": ("Reggae", "reggae", 144), "country": ("Country", "country", 84),
    "uapop": ("🇺🇦 Укр-поп", "ukrainian pop", None), "uarap": ("🇺🇦 Укр-реп", "ukrainian rap", None), "uarock": ("🇺🇦 Укр-рок", "ukrainian rock", None)}


def mkey(artist: str, title: str) -> str:
    """Один трек на різних платформах — один ключ (без «feat.», ремікс-позначок, регістру)."""
    t = re.sub(r"\(.*?\)|\[.*?\]|feat\..*|ft\..*|- remaster.*", "", f"{artist}|{title}".lower())
    return re.sub(r"[^a-zа-яіїєґ0-9|]+", "", t)


LF_DEAD = {"on": not LASTFM_KEY}                       # 10.12.2026: Last.fm API лише для Pro ($4.99/міс) — 403 «Pro Required» → вимикаємо до кінця запуску


def lastfm(method: str, **kw) -> dict:
    if LF_DEAD["on"]:
        raise RuntimeError("Last.fm вимкнено (потрібен Pro)")
    try:
        return http_json("https://ws.audioscrobbler.com/2.0/?" + urllib.parse.urlencode({"method": method, "api_key": LASTFM_KEY, "format": "json", **kw}))
    except Exception as e:
        if "Pro Required" in err_text(e) or "403" in err_text(e)[:5]:
            LF_DEAD["on"] = True
        raise


def deezer_tag_tracks(tag: str, limit: int = 40) -> list:
    """🎧 Жанр без чарту Deezer: найпопулярніший плейлист за тегом → треки (rank — популярність Deezer)."""
    pl = http_json("https://api.deezer.com/search/playlist?" + urllib.parse.urlencode({"q": tag, "limit": 5})).get("data", [])
    pl = [p_ for p_ in pl if int(p_.get("nb_tracks") or 0) >= 15] or pl
    if not pl:
        return []
    return http_json(f"https://api.deezer.com/playlist/{pl[0]['id']}/tracks?limit={limit}").get("data", [])


def music_snapshot(db_: dict, code: str, now: datetime) -> None:
    """Знімок жанру: треки з Last.fm (тег) і Deezer (чарт) + лічильники на сьогодні."""
    name, tag, dz = MUSIC_GENRES.get(code, (code, code, None))
    today = now.date().isoformat()
    tr = db_.setdefault("tracks", {})
    found = []
    if LASTFM_KEY and not LF_DEAD["on"]:
        try:
            if code == "ua":
                lst = lastfm("geo.gettoptracks", country="Ukraine", limit=50).get("tracks", {}).get("track", [])
            elif code == "world":
                lst = lastfm("chart.gettoptracks", limit=50).get("tracks", {}).get("track", [])
            else:
                lst = lastfm("tag.gettoptracks", tag=tag, limit=40).get("tracks", {}).get("track", [])
            found += [(t["artist"]["name"] if isinstance(t.get("artist"), dict) else str(t.get("artist")), t["name"]) for t in lst if t.get("name")]
        except Exception as e:
            print(f"Last.fm ({code}): {err_text(e)[:80]}")
    dzl = []
    try:
        if code == "world":
            dzl = http_json("https://api.deezer.com/chart/0/tracks?limit=50").get("data", [])
        elif dz:
            dzl = http_json(f"https://api.deezer.com/chart/{dz}/tracks?limit=40").get("data", [])
        else:                                         # ➕ без Last.fm: жанри без чарту — з популярного плейлиста Deezer
            dzl = deezer_tag_tracks("ukraine hits" if code == "ua" else tag)
    except Exception as e:
        print(f"Deezer ({code}): {err_text(e)[:80]}")
    for i, t in enumerate(dzl):
        a, n = (t.get("artist") or {}).get("name", ""), t.get("title", "")
        k = mkey(a, n)
        x = tr.setdefault(k, {"a": a, "t": n, "g": [], "lf": {}, "yt": {}, "dz": {}})
        x.update(dzid=t.get("id"), dzurl=t.get("link"), prev=t.get("preview"), cover=(t.get("album") or {}).get("cover_xl"),
                 aid=(t.get("artist") or {}).get("id"))
        x["dz"][today] = int(t.get("rank") or 0)
        x.setdefault("dp", {})[f"{code}:{today}"] = i + 1       # позиція в чарті/плейлисті жанру (для «росте»)
        if code not in x["g"]:
            x["g"].append(code)
    for a, n in found:
        k = mkey(a, n)
        x = tr.setdefault(k, {"a": a, "t": n, "g": [], "lf": {}, "yt": {}, "dz": {}})
        if code not in x["g"]:
            x["g"].append(code)
    keys = [mkey(a, n) for a, n in found]

    def info(k: str):                                 # накопичені прослуховування й слухачі (Last.fm)
        x = tr[k]
        try:
            r = lastfm("track.getinfo", artist=x["a"], track=x["t"]).get("track", {})
            return k, int(r.get("playcount") or 0), int(r.get("listeners") or 0)
        except Exception:
            return k, 0, 0
    if LASTFM_KEY and keys and not LF_DEAD["on"]:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as ex:
            for k, pc, ls in ex.map(info, keys):
                if pc:
                    tr[k]["lf"][today] = pc
                    tr[k]["ls"] = ls
    db_.setdefault("snap", {})[code] = today


def music_youtube(db_: dict, now: datetime) -> None:
    """Перегляди музичних кліпів (популярне в Україні) — раз на день; прив'язка до треків за виконавцем і назвою."""
    if not YT_KEY or db_.get("yt_day") == now.date().isoformat():
        return
    try:
        r = http_json("https://www.googleapis.com/youtube/v3/videos?" + urllib.parse.urlencode({
            "part": "snippet,statistics", "chart": "mostPopular", "videoCategoryId": "10", "regionCode": "UA", "maxResults": 50, "key": YT_KEY}))
    except Exception as e:
        print(f"YouTube (музика): {err_text(e)[:80]}")
        return
    today = now.date().isoformat()
    tr = db_.setdefault("tracks", {})
    for v in r.get("items", []):
        title = (v.get("snippet") or {}).get("title", "").lower()
        views = int((v.get("statistics") or {}).get("viewCount") or 0)
        for k, x in tr.items():
            if x["a"].lower() in title and x["t"].lower()[:20] in title:
                x["yt"][today] = views
                x["ytid"] = v.get("id")
    db_["yt_day"] = today


def music_charts(db_: dict, now: datetime) -> dict:
    """Власний рейтинг: приріст лічильників за період → перцентиль у жанрі по кожному джерелу → зважена сума."""
    tr, out = db_.get("tracks", {}), {}
    today = now.date()

    def delta(series: dict, days: int):
        if not series:
            return None, 0
        ds = sorted(series)
        last = series[ds[-1]]
        old = [d for d in ds if (today - datetime.fromisoformat(d).date()).days >= days]
        base_d = old[-1] if old else ds[0]
        span = (datetime.fromisoformat(ds[-1]).date() - datetime.fromisoformat(base_d).date()).days
        return (last - series[base_d]) if span >= 1 else None, span

    lf_live = any(x.get("lf") and (today - datetime.fromisoformat(max(x["lf"])).date()).days <= 3 for x in tr.values())   # Last.fm живий?
    for code in list(MUSIC_GENRES) + ["ua", "world"]:
        items = [(k, x) for k, x in tr.items() if code in x.get("g", [])]
        if not items:
            continue
        res = {}
        for per, days in (("w", 7), ("m", 30), ("y", 365)):
            rows_ = []
            for k, x in items:
                if lf_live:
                    dl, sl = delta(x.get("lf", {}), days)
                else:                                 # без Last.fm: скільки днів трек тримається в чарті Deezer за період
                    dd_ = [d for d in (x.get("dz") or {}) if (today - datetime.fromisoformat(d).date()).days < days]
                    dl, sl = (len(dd_) or None), (len(dd_) if dd_ else 0)
                dy, sy = delta(x.get("yt", {}), days)
                dzr = (x.get("dz") or {}).get(max(x["dz"])) if x.get("dz") else None
                src_ = x.get("lf" if lf_live else "dz") or {}
                base = src_.get(min(src_)) if src_ else None
                rows_.append({"k": k, "dl": dl, "dy": dy, "dz": dzr, "span": max(sl, sy), "base": base or 0})

            def pct(vals: list) -> dict:              # перцентиль у жанрі (стійко до різних масштабів джерел)
                v = sorted(set(x for x in vals if x is not None))
                return {x: (v.index(x) / max(1, len(v) - 1)) for x in v}
            pl, py, pz = pct([r["dl"] for r in rows_]), pct([r["dy"] for r in rows_]), pct([r["dz"] for r in rows_])
            for r in rows_:
                parts = [(0.5, pl.get(r["dl"])), (0.35, py.get(r["dy"])), (0.15, pz.get(r["dz"]))]
                parts = [(w, v) for w, v in parts if v is not None]
                sc = sum(w * v for w, v in parts) / sum(w for w, _ in parts) if parts else 0
                if len(parts) >= 2 and max(v for _, v in parts) >= 0.95 and min(v for _, v in parts) < 0.3:
                    sc *= 0.7                          # стрибок лише в одному джерелі — схоже на накрутку
                r["sc"] = round(sc, 4)
                if lf_live:
                    r["rise"] = (r["dl"] / r["base"]) if r["dl"] and r["base"] > 1000 else 0
                else:                                 # «росте»: піднявся в чарті жанру за період (позиція тоді → зараз)
                    ps_ = sorted((k_.split(":")[1], v_) for k_, v_ in (dict(items).get(r["k"], {}).get("dp") or {}).items()
                                 if k_.startswith(code + ":") and (today - datetime.fromisoformat(k_.split(":")[1]).date()).days < days)
                    r["rise"] = (ps_[0][1] - ps_[-1][1]) if len(ps_) >= 2 and ps_[0][1] > ps_[-1][1] else 0
                    r["pos"] = ps_[-1][1] if ps_ else 0
            top = sorted(rows_, key=lambda r: -r["sc"])[:20]
            rise = sorted([r for r in rows_ if r["rise"] > 0], key=lambda r: -r["rise"])[:20]
            res[per] = {"top": [[r["k"], r["dl"], r["dy"], r["span"]] for r in top],
                        "rise": [[r["k"], r["dl"], round(r["rise"] * 100, 1), r["span"]] if lf_live else [r["k"], r.get("pos", 0), r["rise"], r["span"]] for r in rise]}
        days_ = lambda x: len(x.get("dz") or {})      # без Last.fm: «усі часи» — найдовше в чартах Deezer
        alltime = sorted(items, key=lambda kx: -(max(kx[1].get("lf", {}).values() or [0]) if lf_live else days_(kx[1])))[:20]
        res["all"] = {"top": [[k, (max(x.get("lf", {}).values() or [0]) if lf_live else days_(x)), None, 0] for k, x in alltime]}
        res["src"] = "lf" if lf_live else "dz"
        out[code] = res
    return out


def music_refresh(st: dict, now: datetime) -> None:
    """По 3 жанри за запуск (раз на добу кожен) + YouTube раз на добу → рейтинги → Cloudflare."""
    if not WORKER_MODE:
        return
    try:
        db_ = json.loads(MUSIC_FILE.read_text("utf-8"))
    except Exception:
        db_ = {"tracks": {}, "snap": {}}
    today = now.date().isoformat()
    todo = [c for c in ["ua", "world"] + list(MUSIC_GENRES) if db_.get("snap", {}).get(c) != today][:3]
    for c in todo:
        music_snapshot(db_, c, now)
    music_youtube(db_, now)
    cut = (now.date() - timedelta(days=35)).isoformat()   # щоденні знімки — 35 днів, далі — щотижневі (понеділок)
    for x in db_["tracks"].values():
        for src in ("lf", "yt", "dz"):
            s_ = x.get(src) or {}
            for d in [d for d in s_ if d < cut and datetime.fromisoformat(d).weekday() != 0]:
                del s_[d]
        dp_ = x.get("dp") or {}
        for k_ in [k_ for k_ in dp_ if k_.split(":")[-1] < (now.date() - timedelta(days=400)).isoformat()]:
            del dp_[k_]
    charts = music_charts(db_, now)
    msrc = "dz" if "dz" in [c.pop("src", "lf") for c in charts.values()] else "lf"   # джерело лічильників (Last.fm або Deezer)
    meta = {k: {kk: x.get(kk) for kk in ("a", "t", "g", "dzurl", "dzid", "prev", "cover", "aid", "ytid", "ls")} for k, x in db_["tracks"].items()
            if any(k in [r[0] for per in c.values() for lst in per.values() for r in lst] for c in charts.values())}
    sid = lambda k: hashlib.md5(k.encode()).hexdigest()[:10]   # короткі ключі для кнопок Telegram (≤ 64 байти)
    charts = {g: {per: {md: [[sid(r[0])] + r[1:] for r in lst] for md, lst in v.items()} for per, v in c.items()} for g, c in charts.items()}
    meta = {sid(k): v for k, v in meta.items()}
    MUSIC_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}",
                  {"name": "music.json", "json": {"charts": charts, "meta": meta, "updated": now.strftime("%d.%m %H:%M"), "src": msrc,
                                                  "names": {k: v[0] for k, v in MUSIC_GENRES.items()}}})
        print(f"Музика: жанрів зі знімком сьогодні {sum(1 for v in db_['snap'].values() if v == today)}, треків {len(db_['tracks'])}")
    except Exception as e:
        print(f"Музика → Cloudflare: {err_text(e)[:100]}")


SX_KW = {   # тема → короткий англійський запит для OpenAlex / Europe PMC
    "частота сексу": "sexual frequency", "задоволеність сексом": "sexual satisfaction couples", "оргазм і «оргазмовий розрив»": "orgasm gap",
    "стимуляція клітора": "clitoral stimulation", "розміри статевого члена": "penis size", "секс-іграшки й вібратори": "vibrator use",
    "сексуальне бажання": "sexual desire", "секс у шлюбі й тривалих стосунках": "marital sexuality", "прелюдія й тривалість сексу": "foreplay duration",
    "сквирт і жіноча еякуляція": "female ejaculation", "множинний оргазм": "multiple orgasms", "оргазм з іграшкою, наодинці й з партнером": "orgasm masturbation partnered",
    "іграшки в парі": "couples sex toys", "оргазм у гетеро, лесбі, бі": "orgasm sexual orientation", "улюблені пози": "sexual positions",
    "кількість партнерів і подвійні стандарти": "sexual double standard partners", "розмір: що важливо жінкам (довжина, обхват)": "penis size preference women",
    "відповідність розмірів пари": "vaginal dimensions"}
SX_NEWS_Q = [("Kinsey Institute survey sex", "📊 Kinsey Institute"), ("YouGov sex survey", "📰 опитування YouGov"),
             ("Pew Research relationships sex survey", "📰 опитування Pew"), ("Gallup sexual survey", "📰 опитування Gallup"),
             ("Lovehoney survey sex", "📢 опитування бренду"), ("Durex sex survey", "📢 опитування бренду"), ("Womanizer survey orgasm", "📢 опитування бренду")]


def ntitle(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(t).lower())[:80]


def openalex(kw: str, mindate: str, n: int = 6) -> list[dict]:
    """OpenAlex: рецензовані статті з анотацією, відсортовані за цитуваннями (найвпливовіші)."""
    r = http_json("https://api.openalex.org/works?" + urllib.parse.urlencode({
        "search": kw, "filter": f"from_publication_date:{mindate}-01-01,has_abstract:true,type:article", "sort": "cited_by_count:desc",
        "per-page": n, "mailto": "svitlo-bot@users.noreply.github.com"}))
    out = []
    for w in r.get("results", []):
        inv = w.get("abstract_inverted_index") or {}
        words = sorted(((p_, wd) for wd, ps in inv.items() for p_ in ps))
        ab = " ".join(wd for _, wd in words)
        src = (((w.get("primary_location") or {}).get("source") or {}).get("display_name")) or ""
        url = w.get("doi") or w.get("id")
        out.append({"pid": "oa:" + str(w.get("id", "")).rsplit("/", 1)[-1], "title": w.get("title") or "", "journal": src,
                    "year": str(w.get("publication_year") or ""), "abstract": ab[:2500], "url": url, "cites": w.get("cited_by_count") or 0})
    return out


def europepmc(kw: str, mindate: str, n: int = 6) -> list[dict]:
    """Europe PMC: усе з PubMed + європейські журнали й препринти (позначаємо)."""
    r = http_json("https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode({
        "query": f'"{kw}" AND PUB_YEAR:[{mindate} TO 3000] AND HAS_ABSTRACT:y', "resultType": "core", "format": "json", "pageSize": n}))
    out = []
    for x in (r.get("resultList") or {}).get("result", []):
        pre = x.get("source") == "PPR"
        url = f"https://europepmc.org/article/{x.get('source')}/{x.get('id')}"
        out.append({"pid": f"epmc:{x.get('source')}{x.get('id')}", "title": x.get("title") or "", "journal": ((x.get("journalInfo") or {}).get("journal") or {}).get("title") or ("препринт" if pre else ""),
                    "year": str(x.get("pubYear") or ""), "abstract": strip_html(x.get("abstractText") or "")[:2500], "url": url,
                    "cites": x.get("citedByCount") or 0, "pre": pre})
    return out


def sx_news_surveys(db_: dict, now: datetime, known_titles: set) -> int:
    """Свіжі опитування з медіа й брендів (Google News RSS) — з позначкою джерела; лише за останній рік."""
    added = 0
    for q, lab in SX_NEWS_Q[:3] if db_.get("news_i", 0) % 2 == 0 else SX_NEWS_Q[3:]:
        try:
            items = feed_items("https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q + " when:365d", "hl": "en-US", "gl": "US", "ceid": "US:en"}), lab, days=365)[:6]
        except Exception as e:
            print(f"Секс-освіта (новини {q}): {err_text(e)[:60]}")
            continue
        items = [it for it in items if ntitle(it["title"]) not in known_titles and re.search(r"sex|orgasm|intimacy|relationship|libido|toy|vibrator", it["title"], re.I)][:3]
        if not items:
            continue
        raw = gemini("Ось заголовки й анотації новин про опитування щодо сексу. Для кожного поверни JSON: n, title (українською), "
                     "sum (1–2 речення: що показало опитування, цифри — лише якщо є в тексті). Лише JSON-масив.\n\n"
                     + json.dumps([{"n": i, "title": it["title"], "text": it["text"][:600]} for i, it in enumerate(items)], ensure_ascii=False),
                     json_mode=True, relaxed=True, max_tokens=1500)
        try:
            res = json.loads(raw or "[]")
        except Exception:
            res = []
        for x in res:
            i = x.get("n")
            if not isinstance(i, int) or i >= len(items) or not x.get("sum"):
                continue
            it = items[i]
            db_["items"].insert(0, {"id": "news:" + hashlib.md5(it["link"].encode()).hexdigest()[:10], "kind": "survey", "topic": "опитування в медіа",
                                    "lab": lab, "title": str(x.get("title"))[:140], "orig": it["title"][:200], "year": str(now.year),
                                    "source": lab.split(" ", 1)[1] if " " in lab else lab, "url": it["link"], "sum": str(x["sum"])[:500],
                                    "added": now.date().isoformat()})
            known_titles.add(ntitle(it["title"])); added += 1
    db_["news_i"] = db_.get("news_i", 0) + 1
    return added


def openverse_image(query: str, must: list | None = None) -> dict | None:
    """Openverse: зображення під вільними ліцензіями (Flickr, Commons, музеї) — запасне джерело ілюстрацій."""
    try:
        r = http_json("https://api.openverse.org/v1/images/?" + urllib.parse.urlencode({"q": query, "mature": "true", "page_size": 5}),
                      headers={"User-Agent": "svitlo-bot/1.0 (educational Telegram bot)"})
        for x in r.get("results", []):
            if must and not any(w.lower() in (str(x.get("title", "")) + " " + " ".join(t.get("name", "") for t in (x.get("tags") or []))).lower() for w in must):
                continue
            if x.get("url") and x.get("license"):
                return {"url": x["url"], "page": x.get("foreign_landing_url") or "", "lic": f"CC {x['license'].upper()} {x.get('license_version') or ''}".strip(),
                        "by": (x.get("creator") or "")[:60]}
    except Exception as e:
        print(f"Openverse: {err_text(e)[:60]}")
    return None


# ---------- ❤️ Здоров'я: картинки вправ (free-exercise-db, суспільне надбання), фото добавок (Commons), квартальний огляд досліджень ----------
HEALTH_FILE = Path("health.json")
HX_DB = "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/dist/exercises.json"
HX_IMG = "https://raw.githubusercontent.com/yuhonas/free-exercise-db/main/exercises/"
HX_NAMES = {   # наш код вправи → назви для пошуку в базі (перша, що знайдеться)
    "goblet": ["Goblet Squat"], "row": ["One-Arm Dumbbell Row", "Bent Over Two-Dumbbell Row"], "floorpress": ["Dumbbell Floor Press", "Dumbbell Bench Press"],
    "lunge": ["Dumbbell Rear Lunge", "Dumbbell Lunges"], "bridge": ["Butt Lift (Bridge)", "Glute Bridge"], "ohp": ["Dumbbell Shoulder Press", "Standing Dumbbell Press"],
    "rdl": ["Stiff-Legged Dumbbell Deadlift", "Romanian Deadlift"], "pushup": ["Pushups", "Push-Ups With Feet Elevated"], "deadbug": ["Dead Bug"],
    "birddog": ["Bird Dog", "Superman"], "sideplank": ["Side Bridge", "Side Plank"], "plank": ["Plank"], "revcrunch": ["Reverse Crunch"],
    "curlup": ["Crunches", "Crunch - Hands Overhead"], "curl": ["Dumbbell Bicep Curl"], "hammer": ["Hammer Curls"],
    "tricext": ["Standing Dumbbell Triceps Extension", "Seated Triceps Press"], "kickback": ["Tricep Dumbbell Kickback"], "lateral": ["Side Lateral Raise"],
    "thruster": ["Dumbbell Squat", "Goblet Squat"], "climber": ["Mountain Climbers"], "march": ["Step-up with Knee Raise", "Jumping Jacks"],
    "sitstand": ["Bodyweight Squat", "Chair Squat"], "bandwalk": ["Monster Walk", "Lateral Band Walk"], "donkey": ["Glute Kickback", "Donkey Kicks"],
    "clam": ["Clam", "Side-Lying Clam"], "hipabd": ["Side Leg Raises", "Lying Side Hip Abduction"], "calf": ["Standing Dumbbell Calf Raise", "Calf Raise"],
    "renegade": ["Alternating Renegade Row"], "reversefly": ["Bent Over Dumbbell Rear Delt Raise With Head On Bench", "Reverse Flyes"]}
HS_MUST = {"creatine": ["creatine"], "protein": ["protein", "whey"], "vitd": ["vitamin d", "cholecalciferol", "vitamin_d"], "omega3": ["fish oil", "omega"],
           "mg": ["magnesium"], "b12": ["b12", "cobalamin"], "psyllium": ["psyllium", "plantago"], "caffeine": ["coffee", "caffeine"], "calcium": ["calcium"],
           "iron": ["iron", "ferrous"], "collagen": ["collagen", "gelatin"], "ashwagandha": ["withania", "ashwagandha"]}
HS_IMG = {"creatine": "creatine powder", "protein": "whey protein powder", "vitd": "vitamin D capsules", "omega3": "fish oil capsules",
          "mg": "magnesium supplement", "b12": "vitamin B12", "psyllium": "psyllium husk", "caffeine": "coffee beans", "calcium": "calcium tablets",
          "iron": "iron supplement tablets", "collagen": "collagen powder", "ashwagandha": "Withania somnifera"}
HR_TOPICS = [("тренування вдома й час", "time-efficient resistance training systematic review"), ("схуднення й сила", "resistance training fat loss meta-analysis"),
             ("прес і спина", "core stability exercise low back systematic review"), ("креатин", "creatine supplementation meta-analysis"),
             ("вітамін D", "vitamin D supplementation umbrella review"), ("омега-3", "omega-3 supplementation meta-analysis"),
             ("магній", "magnesium supplementation meta-analysis"), ("протеїн 35+", "protein supplementation older adults muscle meta-analysis")]


def wger_image(term: str, must: list | None = None) -> dict | None:
    """wger.de (відкрита база вправ, CC-BY-SA): пошук вправи англійською → перше фото. None — немає / помилка."""
    for lang in ("en", "english"):
        try:
            d = http_json(f"https://wger.de/api/v2/exercise/search/?{urllib.parse.urlencode({'term': term, 'language': lang})}")
        except Exception as e:
            print(f"wger «{term}»: {err_text(e)[:50]}"); return None
        for sg in (d.get("suggestions") or []):
            dt = sg.get("data") or {}; nm = str(dt.get("name") or sg.get("value") or "").lower()
            if dt.get("image") and (not must or any(m_ in nm for m_ in must)):
                im = str(dt["image"]); im = im if im.startswith("http") else "https://wger.de" + im
                return {"url": im, "by": "wger.de", "lic": "CC-BY-SA 4.0"}
        if d.get("suggestions") is not None:
            break
    return None


def health_refresh(st: dict, now: datetime) -> None:
    """Раз: зіставити вправи з відкритою базою (кадри руху), фото добавок; раз на квартал — огляд нових досліджень для адміна."""
    if not WORKER_MODE:
        return
    try:
        db_ = json.loads(HEALTH_FILE.read_text("utf-8"))
    except Exception:
        db_ = {"ex": {}, "img": {}}
    ch = False
    if db_.get("img_ver") != 3:                       # фото добавок і вправ — заново, з перевіркою назви файлу
        db_["img"] = {}
        for x in db_.get("ex", {}).values():
            for k_ in ("pic", "pic_by", "pic_lic"):
                x.pop(k_, None)
        db_["img_ver"] = 3; ch = True
    if len(db_["ex"]) < len(HX_NAMES) and not db_.get("ex_try") == now.date().isoformat():
        db_["ex_try"] = now.date().isoformat()
        try:
            allx = http_json(HX_DB)
            byname = {fflat(x.get("name", "")): x for x in allx}
            for code, names in HX_NAMES.items():
                if code in db_["ex"]:
                    continue
                hit = next((byname[fflat(n)] for n in names if fflat(n) in byname), None)
                if not hit:                            # нечіткий пошук за словами
                    w = set(fflat(names[0]).split())
                    hit = max(allx, key=lambda x: len(w & set(fflat(x.get("name", "")).split())), default=None)
                    if hit and len(w & set(fflat(hit.get("name", "")).split())) < max(1, len(w) - 1):
                        hit = None
                if hit and hit.get("images"):
                    db_["ex"][code] = {"name": hit.get("name"), "img": [HX_IMG + i for i in hit["images"][:2]],
                                       "tips": [str(t)[:220] for t in (hit.get("instructions") or [])[:4]]}
                else:
                    db_["ex"][code] = {"name": names[0], "img": [], "tips": []}
                ch = True
            print(f"Здоров'я: вправ із кадрами {sum(1 for v in db_['ex'].values() if v['img'])}/{len(HX_NAMES)}")
        except Exception as e:
            print(f"Здоров'я (база вправ): {err_text(e)[:80]}")
    n_pic = 0                                         # немає анімації — хоча б фото вправи (Commons / Openverse), по 3 за запуск
    # 🏋️ вправи без точних кадрів у free-exercise-db: [пошуковий запит, ОБОВʼЯЗКОВА фраза в назві] — суворо, щоб не підтягувались «ліві» фото
    NOFR = {"birddog": ["bird dog", "bird dog"], "march": ["high knees", "high knee"], "clam": ["clamshell", "clam"],
            "cossack": ["cossack squat", "cossack"], "hollow": ["hollow hold", "hollow"], "burpeeno": ["burpee", "burpee"], "latlunge": ["lateral lunge", "lateral lunge"],
            "curtsy": ["curtsy lunge", "curtsy"], "ylat": ["prone y raise", "y raise"], "ytw": ["ytw", "ytw"], "sphinx": ["sphinx push up", "sphinx"], "bearhold": ["bear plank", "bear"],
            "highknees": ["high knees", "high knee"], "snowangel": ["snow angel", "snow angel"], "copenhagen": ["copenhagen plank", "copenhagen"],
            "wallsit": ["wall sit", "wall sit"], "shadowbox": ["shadow boxing", "shadow box"], "pigeon": ["pigeon pose", "pigeon"], "wallslide": ["wall slide", "wall slide"],
            "hip9090": ["90/90 hip", "90/90"], "hydrant": ["fire hydrant", "hydrant"], "jacks": ["jumping jacks", "jumping jack"], "pike": ["pike push up", "pike"],
            "rearrow": ["rear delt row", "rear delt row"]}
    if db_.get("pic_v", 0) < 3:                         # 🔁 одноразово: прибираємо фото, підібрані старим (нестрогим) пошуком — шукаємо заново суворо
        for code in list(NOFR) + ["kneerolls", "steptouch", "complex"]:
            for k_ in ("pic", "pic_by", "pic_lic"):
                (db_["ex"].get(code) or {}).pop(k_, None)
        db_["pic_v"] = 3; ch = True
    for code in NOFR:
        db_["ex"].setdefault(code, {"name": code, "img": [], "tips": []})
    for code, x in db_["ex"].items():
        if code not in NOFR or "pic" in x or n_pic >= 3:
            continue                                  # решта вправ має точні кадри (прив'язані в Cloudflare)
        q_ = HX_NAMES.get(code, [x.get("name", code)])[0]
        mw = NOFR[code]
        im = wger_image(mw[0], must=[mw[1]])            # wger.de (CC-BY-SA) — у пріоритеті; назва має містити точну фразу
        if not im:
            im = commons_image(f"{mw[0]} exercise", must=[mw[1]])
            if im is None and _time.time() < WIKI_BLOCK["until"]:
                break
        # Openverse для вправ НЕ використовуємо: пошук по тегах Flickr дає випадкові фото (різьблена шухляда для «high knees»)
        x["pic"] = (im or {}).get("url", ""); x["pic_by"] = (im or {}).get("by", ""); x["pic_lic"] = (im or {}).get("lic", "")
        n_pic += 1; ch = True
    for k, q in HS_IMG.items():                       # фото добавок — по 2 за запуск
        if k in db_["img"]:
            continue
        im = commons_image(q, must=HS_MUST.get(k))
        if im is None and _time.time() < WIKI_BLOCK["until"]:
            break
        db_["img"][k] = im or {}; ch = True
        if sum(1 for kk in HS_IMG if kk in db_["img"]) % 2 == 0:
            break
    qtr = f"{now.year}-Q{(now.month - 1) // 3 + 1}"
    if db_.get("review") != qtr and now.day >= 2:     # квартальний огляд: нові систематичні огляди — звіт адміну (програми не змінюються самі)
        lines = []
        for name, term in HR_TOPICS:
            try:
                arts = pubmed(term + " AND (systematic review[pt] OR meta-analysis[pt])", f"{now.year if now.month > 3 else now.year - 1}", 3)
                lines += [f"• <b>{esc(name)}</b>: <a href=\"https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/\">{esc(a['title'][:110])}</a> ({esc(a['year'])})" for a in arts[:2]]
            except Exception as e:
                print(f"Здоров'я (огляд {name}): {err_text(e)[:60]}")
        db_["review"] = qtr; ch = True
        if lines and CHAT_IDS:
            send(CHAT_IDS[0], f"❤️ <b>Здоров'я: огляд нових досліджень · {qtr}</b>\nПрограми й картки не змінюються самі — перегляньте й напишіть, що оновити.\n\n"
                 + "\n".join(lines[:16]))
    if ch:
        HEALTH_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")


# ---------- 🥗 КБЖВ: перевірка API Сільпо (харчова цінність), імпорт CoFID (офіційна таблиця Великої Британії) ----------
def kb_probe(st: dict, now: datetime) -> None:
    """Раз на тиждень: як Сільпо віддає харчову цінність і пошук (для розбору в боті) — у лог. Кожна спроба окремо."""
    if st.get("kb_probe2") == f"{now:%G-%V}":       # нова версія перевірки — запуститься одразу
        return
    st["kb_probe2"] = f"{now:%G-%V}"
    br = family_silpo_branch() or (silpo_branch(st) or ("", ""))[0]
    base = {"limit": 3, "deliveryType": "DeliveryHome", "sortBy": "popularity", "sortDirection": "desc", "includeChildCategories": "true"}
    slug = None
    try:
        cat = (silpo_categories(br) or [{}])[0].get("slug")
        items = silpo_get(f"/v1/uk/branches/{br}/products", category=cat, **base).get("items") or []
        slug = (items[0] if items else {}).get("slug")
        print(f"КБЖВ: категорія «{cat}» → товарів {len(items)}, приклад «{(items[0] if items else {}).get('title')}»")
    except Exception as e:
        print(f"КБЖВ: список товарів → {err_text(e)[:80]}")
    for path in ([f"/v1/uk/branches/{br}/products/{slug}", f"/v1/uk/products/{slug}"] if slug else []):
        try:
            d = silpo_get(path)
            txt = json.dumps(d, ensure_ascii=False)
            m = re.search(r".{0,120}(білк|Білк|жир|Жир|вуглевод|Вуглевод|ккал|калор).{0,200}", txt)
            print(f"КБЖВ: деталі {'/branches/…' if 'branches' in path else '/products/…'} → ключі {list(d)[:15]} · фрагмент: {m.group(0) if m else 'немає'}")
            break
        except Exception as e:
            print(f"КБЖВ: деталі {path[:30]}… → {err_text(e)[:60]}")
    for prm in ("search", "query", "q", "term"):
        try:
            r = silpo_get(f"/v1/uk/branches/{br}/products", **{prm: "кефір"}, **base)
            print(f"КБЖВ: пошук «{prm}=» → {len(r.get('items') or [])} · {[x.get('title') for x in (r.get('items') or [])][:3]}")
        except Exception as e:
            print(f"КБЖВ: пошук «{prm}=» → {err_text(e)[:60]}")


def cofid_translate(st: dict, now: datetime) -> None:
    """Назви CoFID українською (по 200 за запуск) — щоб шукати українською чи російською → Cloudflare."""
    try:
        db_ = json.loads(Path("cofid.json").read_text("utf-8"))
    except Exception:
        st["cofid"] = ""                              # локальної копії ще немає — переімпорт при наступному запуску
        return
    items = db_.get("items", [])
    todo = [i for i, r in enumerate(items) if len(r) < 8 or not r[7]][:200]
    if todo:
        raw = gemini("Переклади назви продуктів харчування українською — коротко й зрозуміло (як на упаковці чи в довіднику), зберігаючи суть: "
                     "сирий/варений/смажений, жирність тощо. Поверни JSON-масив перекладів у тому ж порядку, лише рядки.\n\n"
                     + json.dumps([items[i][0] for i in todo], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=8000)
        try:
            tr = json.loads(raw or "[]")
        except Exception:
            tr = []
        for i, t in zip(todo, tr):
            while len(items[i]) < 8:
                items[i].append("")
            items[i][7] = str(t)[:90]
        Path("cofid.json").write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"CoFID: перекладено назв {len([1 for r in items if len(r) > 7 and r[7]])}/{len(items)}")
    if WORKER_MODE and (todo or st.get("cofid_pushed") != db_.get("at")):
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "cofid.json", "json": db_})
        st["cofid_pushed"] = db_.get("at")


def cofid_import(st: dict, now: datetime) -> None:
    """CoFID (McCance & Widdowson, уряд Великої Британії, Open Government Licence) — раз на квартал → Cloudflare."""
    qtr = f"{now.year}-Q{(now.month - 1) // 3 + 1}"
    if st.get("cofid") == qtr or not WORKER_MODE:
        return
    st["cofid"] = qtr
    try:
        page = http_text("https://www.gov.uk/government/publications/composition-of-foods-integrated-dataset-cofid")
        link = next((l for l in re.findall(r'href="([^"]+\.xlsx)"', page) if re.search(r"cofid|composition|mccance", l, re.I)), None)
        if not link:
            print("CoFID: посилання на таблицю не знайдено"); return
        import io, zipfile, xml.etree.ElementTree as ET
        raw = urllib.request.urlopen(urllib.request.Request(urllib.parse.urljoin("https://www.gov.uk/", link), headers={"User-Agent": "Mozilla/5.0"}), timeout=60).read()
        z = zipfile.ZipFile(io.BytesIO(raw)); ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        ss = [("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"]))) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns)] if "xl/sharedStrings.xml" in z.namelist() else []
        wb = ET.fromstring(z.read("xl/workbook.xml")); names = [sh.get("name") for sh in wb.find("m:sheets", ns)]
        idx = next((i for i, n in enumerate(names) if re.search(r"proximates", n, re.I)), 1) + 1
        sheet = ET.fromstring(z.read(f"xl/worksheets/sheet{idx}.xml"))
        def cell(c):
            v = c.find("m:v", ns)
            if v is None: return ""
            return ss[int(v.text)] if c.get("t") == "s" else v.text
        rows_ = [[cell(c) for c in r.findall("m:c", ns)] for r in sheet.find("m:sheetData", ns).findall("m:row", ns)]
        head = next((r for r in rows_[:6] if any(re.search(r"protein", str(x), re.I) for x in r)), None)
        if not head:
            print("CoFID: не знайшов заголовки"); return
        hi = {k: next((i for i, h in enumerate(head) if re.search(p_, str(h), re.I)), None) for k, p_ in
              (("name", r"food name"), ("kcal", r"energy.*kcal"), ("p", r"^protein"), ("f", r"^fat"), ("c", r"^carbohydrate"), ("s", r"total sugars"), ("fib", r"aoac|fibre"))}
        out = []
        for r in rows_[rows_.index(head) + 1:]:
            try:
                nm = r[hi["name"]]
                if not nm: continue
                num = lambda k: (round(float(r[hi[k]]), 1) if hi.get(k) is not None and re.match(r"^[\d.]+$", str(r[hi[k]] or "")) else None)
                out.append([nm[:80], num("kcal"), num("p"), num("f"), num("c"), num("s"), num("fib")])
            except Exception:
                continue
        try:                                          # зберігаємо вже зроблені переклади назв
            old = {r[0]: r[7] for r in json.loads(Path("cofid.json").read_text("utf-8")).get("items", []) if len(r) > 7 and r[7]}
        except Exception:
            old = {}
        out = [r + [old.get(r[0], "")] for r in out]
        Path("cofid.json").write_text(json.dumps({"items": out, "at": now.strftime("%d.%m.%Y")}, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"CoFID: імпортовано {len(out)} продуктів")
    except Exception as e:
        st["cofid"] = ""
        print(f"CoFID: {err_text(e)[:100]}")


# ---------- 🎮 Ігри PS5: рейтинг найкращих за 10 років (RAWG: оцінки гравців + Metacritic), раз на місяць ----------
RAWG_KEY = os.environ.get("RAWG_KEY", "")
GAMES_FILE = Path("games.json")
GAME_SECS = {   # розділ: (назва, параметри RAWG)
    "top": ("🏆 Топ PS5", {}), "action": ("⚔️ Екшн", {"genres": "action"}), "rpg": ("🧙 RPG", {"genres": "role-playing-games-rpg"}),
    "shooter": ("🔫 Шутери", {"genres": "shooter"}), "adventure": ("🗺 Пригоди", {"genres": "adventure"}), "racing": ("🏎 Гонки", {"genres": "racing"}),
    "horror": ("👻 Хорори", {"tags": "horror"}), "indie": ("🎨 Інді", {"genres": "indie"}), "sports": ("⚽ Спорт", {"genres": "sports"}),
    "fighting": ("🥊 Файтинги", {"genres": "fighting"}), "coop": ("👥 Кооператив", {"tags": "co-op"}),
    "family": ("👨‍👩‍👧 Для всієї родини (10+)", {"esrb": "1,2"}), "teen": ("🧑 13+", {"esrb": "3"}), "mature": ("🔞 17+", {"esrb": "4"}),
    "gems": ("💎 Недооцінені", {})}
GAME_LEVELS = [(80, 4.0, 300), (75, 3.8, 150), (70, 3.6, 50), (0, 3.4, 20)]   # Metacritic, оцінка гравців, мін. оцінок — ступінчасто розширюємо


def rawg(path: str, **q) -> dict:
    return http_json(f"https://api.rawg.io/api/{path}?" + urllib.parse.urlencode({"key": RAWG_KEY, **q}))


def games_refresh(st: dict, now: datetime) -> None:
    """Раз на місяць — усі розділи; результат — у Cloudflare (games.json)."""
    if not RAWG_KEY or not WORKER_MODE or st.get("games_month") == f"{now:%Y-%m}" and not st.get("games_force") and st.get("games_v") == 2:
        return
    since = f"{now.year - 10}-01-01,{now:%Y-%m-%d}"
    pool = {}
    for page in range(1, 4):                          # 🆕 окремо — найкращі за останні 3 роки (щоб свіжих було більше)
        try:
            r = rawg("games", platforms=187, dates=f"{now.year - 3}-01-01,{now:%Y-%m-%d}", ordering="-metacritic", page_size=40, page=page)
            for g in r.get("results", []):
                pool[g["id"]] = g
            if not r.get("next"):
                break
        except Exception:
            break
    for page in range(1, 9):                          # спільний пул PS5 за 10 років (до ~320 ігор із найвищими оцінками)
        try:
            r = rawg("games", platforms=187, dates=since, ordering="-metacritic", page_size=40, page=page)
        except Exception as e:
            print(f"Ігри PS5: {err_text(e)[:80]}"); break
        for g in r.get("results", []):
            pool[g["id"]] = g
        if not r.get("next"):
            break
    def score(g):
        u, mc, n = g.get("rating") or 0, g.get("metacritic") or 0, g.get("ratings_count") or 0
        return round(u * 20 * 0.6 + (mc or u * 20) * 0.4 + min(5, math.log10(max(1, g.get("added") or 1))), 1)
    def card(g, lvl):
        return {"id": g["id"], "n": g.get("name"), "y": (g.get("released") or "")[:4], "mc": g.get("metacritic"), "u": g.get("rating"), "uc": g.get("ratings_count"),
                "g": [x.get("name") for x in (g.get("genres") or [])][:3], "age": ((g.get("esrb_rating") or {}).get("name") or ""), "pt": g.get("playtime"),
                "img": g.get("background_image"), "slug": g.get("slug"), "sc": score(g), "lvl": lvl}
    out = {}
    for sec, (title, prm) in GAME_SECS.items():
        cands = list(pool.values())
        if prm:                                       # розділ — окремий запит із фільтром (жанр/тег/вік)
            cands = []
            for page in range(1, 4):
                try:
                    r = rawg("games", platforms=187, dates=since, ordering="-metacritic", page_size=40, page=page, **({"esrb_rating": prm["esrb"]} if "esrb" in prm else {}),
                             **({k: v for k, v in prm.items() if k != "esrb"}))
                except Exception:
                    break
                cands += r.get("results", [])
                if not r.get("next"):
                    break
        items = []
        for lvl, (mc_min, u_min, n_min) in enumerate(GAME_LEVELS):
            if len(items) >= 15:
                break
            for g in cands:
                if any(x["id"] == g["id"] for x in items):
                    continue
                mc, u, n = g.get("metacritic") or 0, g.get("rating") or 0, g.get("ratings_count") or 0
                if sec == "gems":                     # недооцінені: висока оцінка гравців, але мало оцінок
                    if u >= max(4.0, u_min) and 20 <= n <= 800 and (mc == 0 or mc >= 70):
                        items.append(card(g, lvl))
                elif (mc >= mc_min or (mc == 0 and lvl >= 2)) and u >= u_min and n >= n_min:
                    items.append(card(g, lvl))
        fresh_y = now.year - 3                        # свіжіше: ігри останніх ~3 років — вище в рейтингу
        items.sort(key=lambda x: (-(x["sc"] + (8 - min(8, (x["uc"] or 0) / 100) if sec == "gems" else 0) + (6 if str(x.get("y") or "0") >= str(fresh_y) else 0))))
        out[sec] = {"t": title, "items": items[:30]}
    st["games_month"], st["games_force"], st["games_v"] = f"{now:%Y-%m}", False, 2
    GAMES_FILE.write_text(json.dumps({"at": now.strftime("%d.%m.%Y"), "secs": out}, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "games.json", "json": json.loads(GAMES_FILE.read_text("utf-8"))})
    except Exception as e:
        print(f"Ігри → Cloudflare: {err_text(e)[:60]}")
    print(f"Ігри PS5: пул {len(pool)} · розділів {len(out)} · топ: {[x['n'] for x in out.get('top', {}).get('items', [])[:3]]}")
    mark_upd(st, "🎮 Ігри PS5", bool(out))


# ---------- 🎧 Аудіокниги: рейтинг найкращих (оцінки читачів з усіх джерел), озвучка спершу 🇺🇦, інакше 🇷🇺; раз на місяць ----------
AB_FILE = Path("audiobooks.json")
AB_SECS = {"top": "🏆 Топ", "detective": "🔍 Детективи й трилери", "dystopia": "🌍 Антиутопії", "psych": "🧠 Психологія",
           "self": "🚀 Саморозвиток", "love": "❤️ Стосунки й секс", "classic": "📚 Класика", "gems": "💎 Недооцінені"}
AB_SEED = {   # визнані книги (стартовий пул); щомісяця пул доповнюється з Google Books за темами
    "detective": [("Дівчина з татуюванням дракона", "Stieg Larsson", "The Girl with the Dragon Tattoo"), ("Зникла", "Gillian Flynn", "Gone Girl"),
                  ("Убивство в «Східному експресі»", "Agatha Christie", "Murder on the Orient Express"), ("І не лишилось жодного", "Agatha Christie", "And Then There Were None"),
                  ("Собака Баскервілів", "Arthur Conan Doyle", "The Hound of the Baskervilles"), ("Сніговик", "Jo Nesbø", "The Snowman"),
                  ("Мовчання ягнят", "Thomas Harris", "The Silence of the Lambs"), ("Безмовний пацієнт", "Alex Michaelides", "The Silent Patient"),
                  ("Код да Вінчі", "Dan Brown", "The Da Vinci Code"), ("Таємна історія", "Donna Tartt", "The Secret History")],
    "dystopia": [("1984", "George Orwell", "Nineteen Eighty-Four"), ("Прекрасний новий світ", "Aldous Huxley", "Brave New World"), ("451° за Фаренгейтом", "Ray Bradbury", "Fahrenheit 451"),
                 ("Оповідь служниці", "Margaret Atwood", "The Handmaid's Tale"), ("Ми", "Yevgeny Zamyatin", "We"), ("Не відпускай мене", "Kazuo Ishiguro", "Never Let Me Go"),
                 ("Дорога", "Cormac McCarthy", "The Road"), ("Голодні ігри", "Suzanne Collins", "The Hunger Games"), ("Колгосп тварин", "George Orwell", "Animal Farm")],
    "psych": [("Мислення швидке й повільне", "Daniel Kahneman", "Thinking, Fast and Slow"), ("Людина в пошуках справжнього сенсу", "Viktor Frankl", "Man's Search for Meaning"),
              ("Психологія впливу", "Robert Cialdini", "Influence"), ("Тіло веде лік", "Bessel van der Kolk", "The Body Keeps the Score"),
              ("Емоційний інтелект", "Daniel Goleman", "Emotional Intelligence"), ("Ігри, у які грають люди", "Eric Berne", "Games People Play"), ("Сапієнс", "Yuval Noah Harari", "Sapiens")],
    "self": [("Атомні звички", "James Clear", "Atomic Habits"), ("7 звичок надзвичайно ефективних людей", "Stephen Covey", "The 7 Habits of Highly Effective People"),
             ("Сила звички", "Charles Duhigg", "The Power of Habit"), ("Глибока робота", "Cal Newport", "Deep Work"), ("Тонке мистецтво пофігізму", "Mark Manson", "The Subtle Art of Not Giving a F*ck"),
             ("Есенціалізм", "Greg McKeown", "Essentialism"), ("Думай повільно — вирішуй швидко", "Daniel Kahneman", "Thinking, Fast and Slow")],
    "love": [("Як є", "Emily Nagoski", "Come As You Are"), ("Секс у полоні", "Esther Perel", "Mating in Captivity"), ("Сім принципів щасливого шлюбу", "John Gottman", "The Seven Principles for Making Marriage Work"),
             ("П'ять мов любові", "Gary Chapman", "The Five Love Languages"), ("Прив'язаність", "Amir Levine", "Attached"), ("Стан справ", "Esther Perel", "The State of Affairs"),
             ("Обійми мене міцніше", "Sue Johnson", "Hold Me Tight"), ("Секс на світанку", "Christopher Ryan", "Sex at Dawn")],
    "classic": [("Три товариші", "Erich Maria Remarque", "Three Comrades"), ("Майстер і Маргарита", "Mikhail Bulgakov", "The Master and Margarita"), ("Граф Монте-Крісто", "Alexandre Dumas", "The Count of Monte Cristo"),
                ("Великий Гетсбі", "F. Scott Fitzgerald", "The Great Gatsby"), ("Гордість і упередження", "Jane Austen", "Pride and Prejudice"), ("Портрет Доріана Грея", "Oscar Wilde", "The Picture of Dorian Gray"),
                ("Сто років самотності", "Gabriel García Márquez", "One Hundred Years of Solitude"), ("Маленький принц", "Antoine de Saint-Exupéry", "The Little Prince")]}
AB_SUBJ = {"detective": "detective", "dystopia": "dystopian", "psych": "psychology", "self": "self-help", "love": "relationships", "classic": "classics"}


def ab_ratings(orig: str, author: str) -> tuple:
    """Оцінки читачів: Google Books + Open Library (середня з урахуванням кількості)."""
    tot, n = 0.0, 0
    try:
        g = http_json("https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode({"q": f'intitle:"{orig}" inauthor:"{author.split()[-1]}"', "maxResults": 5}))
        for it in g.get("items", []):
            vi = it.get("volumeInfo", {})
            if vi.get("averageRating") and vi.get("ratingsCount"):
                tot += vi["averageRating"] * vi["ratingsCount"]; n += vi["ratingsCount"]
    except Exception:
        pass
    try:
        o = http_json("https://openlibrary.org/search.json?" + urllib.parse.urlencode({"title": orig, "author": author, "fields": "ratings_average,ratings_count,want_to_read_count", "limit": 3}))
        for d in o.get("docs", []):
            if d.get("ratings_average") and d.get("ratings_count"):
                tot += d["ratings_average"] * d["ratings_count"]; n += d["ratings_count"]
    except Exception:
        pass
    for name, fn in (("Goodreads", ab_goodreads), ("LiveLib", ab_livelib), ("ЛитРес", ab_litres)):   # великі сайти відгуків
        try:
            r_, n_ = fn(orig, author)
            if r_ and n_:
                tot += r_ * n_; n += n_
        except Exception as e:
            if len(AB_LOG) < 6:
                AB_LOG.append(f"{name}: {err_text(e)[:40]}")
    return (round(tot / n, 2) if n else None, n)


def _cnt(x: str) -> int:
    return int(re.sub(r"[^\d]", "", x) or 0)


def ab_goodreads(orig: str, author: str) -> tuple:
    """Goodreads: «avg rating 4.27 — 1,234,567 ratings» на сторінці пошуку."""
    h = http_text("https://www.goodreads.com/search?q=" + urllib.parse.quote(f"{orig} {author}"))
    m = re.search(r"avg rating\s*([\d.]+)\s*(?:&mdash;|—|-)\s*([\d,\s]+)\s*rating", h)
    return (float(m.group(1)), _cnt(m.group(2))) if m else (None, 0)


def ab_livelib(orig: str, author: str) -> tuple:
    """LiveLib — найбільший російськомовний сайт відгуків: рейтинг із 5 і кількість оцінок."""
    h = http_text("https://www.livelib.ru/find/books/" + urllib.parse.quote(f"{orig} {author.split()[-1]}"))
    m = re.search(r'rating-value[^>]*>\s*([\d.,]+)\s*<', h)
    c = re.search(r'(\d[\d\s]*)\s*(?:оцен|рейтинг)', h)
    return (float(m.group(1).replace(",", ".")), _cnt(c.group(1)) if c else 50) if m else (None, 0)


def ab_litres(orig: str, author: str) -> tuple:
    """ЛитРес: середня оцінка й кількість оцінок (зі сторінки пошуку)."""
    h = http_text("https://www.litres.ru/search/?q=" + urllib.parse.quote(f"{orig} {author.split()[-1]}"))
    m = re.search(r'"ratingValue"\s*:\s*"?([\d.]+)', h) or re.search(r'rating[^>]{0,80}>\s*([\d][.,]\d)\s*<', h)
    c = re.search(r'"ratingCount"\s*:\s*"?(\d+)', h) or re.search(r'(\d[\d\s]*)\s*оцен', h)
    return (float(m.group(1).replace(",", ".")), _cnt(c.group(1)) if c else 30) if m else (None, 0)


def ab_audio(title_ua: str, author: str) -> dict:
    """Чи є озвучка: спершу 🇺🇦 (Абук, Yakaboo), інакше 🇷🇺 (Yakaboo). Повертає посилання й мову."""
    q = urllib.parse.quote(title_ua)
    for name, url, mark in (("Абук", f"https://abuk.com.ua/search?q={q}", "uk"), ("Yakaboo", f"https://www.yakaboo.ua/ua/search?q={q}&cat=audiobooks", "uk")):
        try:
            html_ = http_text(url)[:400000]
            low = html_.lower()
            if title_ua.lower()[:12] in low and ("аудіокниг" in low or "audiobook" in low or name == "Абук"):
                lang = "ru" if re.search(r"мова[^<]{0,40}російськ", low) and "українськ" not in low[:200000] else mark
                return {"src": name, "url": url, "lang": lang}
        except Exception as e:
            if len(AB_LOG) < 4:
                AB_LOG.append(f"{name}: {err_text(e)[:50]}")
    if YT_KEY:                                        # YouTube: повні аудіокниги (спершу 🇺🇦, потім 🇷🇺) — довгі відео з назвою книги
        for lang, qq in (("uk", f"аудіокнига {title_ua} {author.split()[-1]}"), ("ru", f"аудиокнига {title_ua} {author.split()[-1]}")):
            try:
                r = http_json("https://www.googleapis.com/youtube/v3/search?" + urllib.parse.urlencode({"part": "snippet", "q": qq, "type": "video", "videoDuration": "long",
                              "maxResults": 5, "relevanceLanguage": lang, "key": YT_KEY}))
                key_w = [w for w in re.findall(r"[а-яіїєґa-z]{4,}", title_ua.lower())][:2]
                for v in r.get("items", []):
                    t_ = (v["snippet"].get("title") or "").lower()
                    if re.search(r"аудіокниг|аудиокниг|audiobook", t_) and all(w[:5] in t_ for w in key_w):
                        ru_ = lang == "ru" or (re.search(r"[ыэъё]", t_) and not re.search(r"[іїєґ]", t_))
                        return {"src": "YouTube", "url": f"https://www.youtube.com/watch?v={v['id']['videoId']}", "lang": "ru" if ru_ else "uk"}
            except Exception as e:
                if len(AB_LOG) < 4:
                    AB_LOG.append(f"YouTube: {err_text(e)[:50]}")
                break
    try:                                              # 🇷🇺 російська озвучка — ЛитРес (аудіокниги)
        h = http_text(f"https://www.litres.ru/search/?q={q}&art_types=audiobook")
        if any(w[:5] in h.lower() for w in re.findall(r"[а-яіїєґ]{5,}", title_ua.lower())[:1]) and ("аудиокниг" in h.lower() or "audiobook" in h.lower()):
            return {"src": "ЛитРес", "url": f"https://www.litres.ru/search/?q={q}&art_types=audiobook", "lang": "ru",
                    "more": [["Яндекс Книги", f"https://books.yandex.ru/search/?text={q}"]]}
    except Exception as e:
        if len(AB_LOG) < 6:
            AB_LOG.append(f"ЛитРес: {err_text(e)[:40]}")
    return {"src": "", "url": f"https://www.yakaboo.ua/ua/search?q={q}", "lang": "",   # інші площадки — пошуком
            "more": [["Google Play Книги", f"https://play.google.com/store/search?q={q}&c=audiobooks"], ["Storytel", f"https://www.storytel.com/search?query={q}"],
                     ["YouTube", f"https://www.youtube.com/results?search_query={urllib.parse.quote('аудіокнига ' + title_ua)}"],
                     ["ЛитРес", f"https://www.litres.ru/search/?q={q}&art_types=audiobook"], ["Яндекс Книги", f"https://books.yandex.ru/search/?text={q}"]]}


AB_LOG: list = []


def audiobooks_refresh(st: dict, now: datetime) -> None:
    """Раз на місяць: пул книг (визнані + нові з Google Books), оцінки читачів з усіх джерел, наявність озвучки, «зачіпка» від ШІ."""
    if not WORKER_MODE or st.get("ab_month") == f"{now:%Y-%m}" and not st.get("ab_force"):
        return
    try:
        old = json.loads(AB_FILE.read_text("utf-8"))
    except Exception:
        old = {"books": {}}
    books = old.get("books", {})
    for sec, seeds in AB_SEED.items():                # стартовий пул
        for ua, au, orig in seeds:
            books.setdefault(f"{orig}|{au}", {"ua": ua, "au": au, "orig": orig, "sec": sec})
    for sec, subj in AB_SUBJ.items():                 # нові визнані книги за темою (Google Books, з оцінками)
        try:
            g = http_json("https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode({"q": f"subject:{subj}", "orderBy": "relevance", "maxResults": 20, "langRestrict": "en"}))
            for it in g.get("items", []):
                vi = it.get("volumeInfo", {})
                if (vi.get("averageRating") or 0) >= 4.2 and (vi.get("ratingsCount") or 0) >= 50 and vi.get("authors"):
                    books.setdefault(f"{vi['title']}|{vi['authors'][0]}", {"ua": vi["title"], "au": vi["authors"][0], "orig": vi["title"], "sec": sec})
        except Exception:
            pass
    t0 = _time.time()
    for k, b in list(books.items()):                  # оцінки й озвучка — оновлюємо раз на місяць (з обмеженням часу)
        if b.get("m") == f"{now:%Y-%m}" or _time.time() - t0 > 240:
            continue
        b["r"], b["n"] = ab_ratings(b["orig"], b["au"])
        b["audio"] = ab_audio(b["ua"], b["au"])
        b["m"] = f"{now:%Y-%m}"
    todo = [k for k, b in books.items() if not b.get("hook")][:40]
    if todo:                                          # коротка «зачіпка» без спойлерів, українською
        raw = gemini("Для кожної книги напиши 1–2 речення українською — чим вона захоплює, без спойлерів, без «води». Поверни JSON-масив рядків у тому ж порядку.\n\n"
                     + json.dumps([f"{books[k]['orig']} — {books[k]['au']}" for k in todo], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=4000)
        try:
            for k, h in zip(todo, json.loads(raw or "[]")):
                books[k]["hook"] = str(h)[:260]
        except Exception:
            pass
    def score(b):                                     # байєсівське середнє: багато оцінок — надійніше; бонус за озвучку 🇺🇦
        r, n = b.get("r") or 0, b.get("n") or 0
        return round((r * n + 3.9 * 200) / (n + 200) * 20 + (2 if (b.get("audio") or {}).get("lang") == "uk" else 0), 2)
    out = {}
    for sec, title in AB_SECS.items():
        pool = [b for b in books.values() if (sec in ("top", "gems") or b["sec"] == sec)]
        for lvl, (rmin, nmin) in enumerate([(4.2, 300), (4.0, 100), (3.8, 30), (0, 0)]):
            items = [b for b in pool if (b.get("r") or 0) >= rmin and (b.get("n") or 0) >= nmin]
            if sec == "gems":
                items = [b for b in pool if (b.get("r") or 0) >= max(4.1, rmin) and 20 <= (b.get("n") or 0) <= 800]
            if len(items) >= 8:
                break
        items.sort(key=score, reverse=True)
        out[sec] = {"t": title, "items": [{"ua": b["ua"], "au": b["au"], "orig": b["orig"], "r": b.get("r"), "n": b.get("n"), "audio": b.get("audio") or {},
                                           "hook": b.get("hook", ""), "lvl": lvl} for b in items[:30]]}
    pending = sum(1 for b in books.values() if b.get("m") != f"{now:%Y-%m}")
    if not pending:                                   # усі книги перевірено — до наступного місяця; інакше продовжимо в наступних запусках
        st["ab_month"], st["ab_force"] = f"{now:%Y-%m}", False
    AB_FILE.write_text(json.dumps({"at": now.strftime("%d.%m.%Y"), "books": books}, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "audiobooks.json", "json": {"at": now.strftime("%d.%m.%Y"), "secs": out}})
    except Exception as e:
        print(f"Аудіокниги → Cloudflare: {err_text(e)[:60]}")
    ua_ = sum(1 for b in books.values() if (b.get("audio") or {}).get("lang") == "uk")
    ru_ = sum(1 for b in books.values() if (b.get("audio") or {}).get("lang") == "ru")
    print(f"Аудіокниги: книг {len(books)} (ще перевірити {pending}) · озвучка 🇺🇦 {ua_}, 🇷🇺 {ru_} · {'; '.join(AB_LOG) or 'усі джерела відповідають'}")
    mark_upd(st, "🎧 Аудіокниги", bool(out))


# ---------- 🍿💞 Кіномэтч: пул (готові підбірки + топ глядачів із 1980-го), раз на місяць ----------
MATCH_FILE = Path("match.json")


def match_refresh(st: dict, now: datetime) -> None:
    """Пул для свайпів: усе з готових підбірок + найкращі за глядачами фільми й серіали з 1980 року (TMDB)."""
    if not WORKER_MODE or not TMDB_KEY or st.get("match_month") == f"{now:%Y-%m}":
        return
    gmap = {}
    try:
        for kind in ("movie", "tv"):
            for g in tmdb(f"/genre/{kind}/list", language="uk-UA").get("genres", []):
                gmap[g["id"]] = g["name"]
    except Exception:
        pass
    pool = {}
    def add(c, kind, src):
        k = f"{'m' if kind == 'movie' else 't'}{c['id']}"
        if k in pool or not c.get("poster_path") or kino_is_anime(c):
            return
        if 16 in (c.get("genre_ids") or []) and not kino_cartoon_ok(c, now.year):
            return                                     # мультфільм — лише свіжий і топовий
        pool[k] = {"k": k, "kind": kind, "t": c.get("title") or c.get("name"), "y": (c.get("release_date") or c.get("first_air_date") or "")[:4],
                   "r": round(c.get("vote_average") or 0, 1), "v": c.get("vote_count") or 0, "g": [gmap.get(x, "") for x in (c.get("genre_ids") or [])][:3],
                   "gi": (c.get("genre_ids") or [])[:4], "o": (c.get("overview") or "")[:220], "p": f"https://image.tmdb.org/t/p/w500{c['poster_path']}", "src": src}
    for dec in range(1980, now.year + 1, 5):          # Б: найкращі за глядачами, кожні 5 років — і класика 80–90-х
        for kind, vmin in (("movie", 2000), ("tv", 800)):
            try:
                r = tmdb(f"/discover/{kind}", language="uk-UA", sort_by="vote_average.desc", **{"vote_count.gte": vmin, "vote_average.gte": 7.2,
                         ("primary_release_date.gte" if kind == "movie" else "first_air_date.gte"): f"{dec}-01-01",
                         ("primary_release_date.lte" if kind == "movie" else "first_air_date.lte"): f"{dec + 4}-12-31", "without_genres": "99,10770,10767,10763"})
                for c in r.get("results", [])[:20]:
                    add(c, kind, "top")
            except Exception as e:
                print(f"Кіномэтч ({dec}): {err_text(e)[:50]}"); break
    try:                                              # А: усе з готових підбірок кіно й серіалів (там уже фільтр «не нудно»)
        for k, it in (st.get("km_pick") or {}).items():
            if True:
                if k and k not in pool and it.get("poster"):
                    pool[k] = {"k": k, "kind": "movie" if k.startswith("m") else "tv", "t": it.get("title", ""), "y": it.get("year", ""), "r": it.get("rating", 0),
                               "v": 0, "g": it.get("genres", [])[:3], "gi": it.get("g", [])[:4], "o": it.get("ov", "")[:220], "p": it["poster"], "src": "pick"}
    except Exception:
        pass
    items = sorted(pool.values(), key=lambda x: (-x["r"], -x["v"]))
    items = kino_clean(items, now.year, len(items), key=lambda x: {"genre_ids": x.get("gi") or [], "release_date": x.get("y"), "vote_average": x.get("r")})   # мультфільмів ≤10% пулу
    kp_ = st.get("km_pick") or {}
    if len(kp_) > 600:
        st["km_pick"] = dict(list(kp_.items())[-600:])
    MATCH_FILE.write_text(json.dumps({"at": now.strftime("%d.%m.%Y"), "items": items}, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "match.json", "json": json.loads(MATCH_FILE.read_text("utf-8"))})
        st["match_month"] = f"{now:%Y-%m}"
    except Exception as e:
        print(f"Кіномэтч → Cloudflare: {err_text(e)[:60]}")
    print(f"Кіномэтч: пул {len(items)} (фільми {sum(1 for x in items if x['kind'] == 'movie')}, серіали {sum(1 for x in items if x['kind'] == 'tv')})")
    mark_upd(st, "🍿💞 Кіномэтч", bool(items))


# ---------- 🎮 Знижки PS Store (Україна) на ігри з рейтингу — щодня ----------
def ps_deals_refresh(st: dict, now: datetime) -> None:
    if not WORKER_MODE or st.get("ps_day") == now.date().isoformat() or not GAMES_FILE.exists():
        return
    if int(st.get("ps_fail") or 0) >= 7 and now.weekday() != 0:   # PSPrices блокує тиждень поспіль — далі пробуємо лише щопонеділка
        return
    st["ps_day"] = now.date().isoformat()
    try:
        g = json.loads(GAMES_FILE.read_text("utf-8"))
    except Exception:
        return
    top = {}
    for sec in g.get("secs", {}).values():
        for x in sec.get("items", []):
            top[fflat(x["n"])] = x
    deals, seen = [], set()
    for page in range(1, 6):                          # PSPrices: актуальні знижки в українському PS Store для PS5
        try:
            h = http_text(f"https://psprices.com/region-ua/discounts?platform=PS5&sort=popularity&page={page}")
        except Exception as e:
            if page == 1:
                st["ps_fail"] = int(st.get("ps_fail") or 0) + 1
                print(f"Знижки PS Store: {err_text(e)[:60]} · збій {st['ps_fail']} дн. поспіль" + (" — далі перевіряю лише щопонеділка" if st["ps_fail"] >= 7 else ""))
            break
        st["ps_fail"] = 0
        for m in re.finditer(r'<a[^>]+href="(/region-ua/game/[^"]+)"[^>]*>([\s\S]{0,1500}?)</a>', h):
            blk = re.sub(r"<[^>]+>", " ", m.group(2)); blk = re.sub(r"\s+", " ", blk).strip()
            title_m = re.search(r'title="([^"]+)"|alt="([^"]+)"', m.group(0))
            title = (title_m.group(1) or title_m.group(2)) if title_m else blk[:60]
            prices = [float(x.replace(" ", "").replace(",", ".")) for x in re.findall(r"(\d[\d\s]{0,6}(?:[.,]\d{2})?)\s*(?:UAH|грн|₴)", blk)]
            pct = re.search(r"-\s?(\d{1,2})\s?%", blk)
            key = fflat(title)
            if key in seen or not pct:
                continue
            seen.add(key)
            hit = top.get(key) or next((v for k, v in top.items() if k and (k in key or key in k)), None)
            if hit:
                deals.append({"n": hit["n"], "pct": int(pct.group(1)), "now": min(prices) if prices else None, "old": max(prices) if len(prices) > 1 else None,
                              "url": "https://psprices.com" + m.group(1), "mc": hit.get("mc"), "u": hit.get("u"), "img": hit.get("img")})
        if len(deals) >= 30:
            break
    deals.sort(key=lambda d: (-(d.get("u") or 0), -d["pct"]))
    g["deals"] = {"at": now.strftime("%d.%m %H:%M"), "items": deals[:30]}
    GAMES_FILE.write_text(json.dumps(g, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "games.json", "json": g})
    except Exception as e:
        print(f"Знижки PS → Cloudflare: {err_text(e)[:60]}")
    print(f"Знижки PS Store: на ігри з рейтингу — {len(deals)} · {[d['n'] + ' −' + str(d['pct']) + '%' for d in deals[:3]]}")
    mark_upd(st, "🔥 Знижки PS Store", True)


# ---------- 🥗 ПП-страви: рецепти дієтологів (BBC Good Food → Healthy, JSON-LD з КБЖВ) + українські страви за принципами МОЗ; раз на місяць ----------
RECIPES_FILE = Path("recipes.json")
RC_BBC = [("breakfast", "https://www.bbcgoodfood.com/recipes/collection/healthy-breakfast-recipes"), ("lunch", "https://www.bbcgoodfood.com/recipes/collection/healthy-lunch-recipes"),
          ("dinner", "https://www.bbcgoodfood.com/recipes/collection/healthy-dinner-recipes"), ("snack", "https://www.bbcgoodfood.com/recipes/collection/healthy-snack-recipes"),
          ("dinner", "https://www.bbcgoodfood.com/recipes/collection/low-calorie-recipes"), ("lunch", "https://www.bbcgoodfood.com/recipes/collection/high-protein-recipes"),
          ("dinner", "https://www.bbcgoodfood.com/recipes/collection/healthy-chicken-recipes"), ("lunch", "https://www.bbcgoodfood.com/recipes/collection/healthy-soup-recipes"),
          ("lunch", "https://www.bbcgoodfood.com/recipes/collection/healthy-vegetarian-recipes"), ("dinner", "https://www.bbcgoodfood.com/recipes/collection/healthy-fish-recipes"),
          ("breakfast", "https://www.bbcgoodfood.com/recipes/collection/healthy-egg-recipes")]   # кілька збірок «Healthy» — щоб база росла до 300
RC_MEALS = {"breakfast": "сніданок", "lunch": "обід", "dinner": "вечеря", "snack": "перекус"}
RC_TARGET = 250                                             # цільовий обсяг бази страв (14.12: 258 є — далі лише щомісячне поповнення)
RC_RARE = re.compile(r"mirin|miso|fish sauce|lemongrass|galangal|kaffir|gochujang|harissa|za.?atar|sriracha|pak choi|bok choy|edamame|tempeh|wasabi|"
                     r"samphire|kohlrabi|pomegranate molasses|ras el hanout|sumac|chipotle|jalape|tamarind|yuzu|shiitake|enoki|nori|dashi|kimchi|"
                     r"cavolo nero|chorizo|pancetta|prosciutto|halloumi|paneer|ricotta salata|mascarpone|creme fraiche|crème fraîche|buttermilk", re.I)


def _iso_min(s: str) -> int:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", str(s or ""))
    return (int(m.group(1) or 0) * 60 + int(m.group(2) or 0)) if m else 0


def rc_bbc(meal: str, url: str, have: set, limit: int = 6) -> list:
    """Рецепти зі збірки BBC Good Food «Healthy»: JSON-LD Recipe (інгредієнти, кроки, час, КБЖВ на порцію)."""
    out = []
    try:
        links = list(dict.fromkeys(re.findall(r'href="(https://www\.bbcgoodfood\.com/recipes/[a-z0-9-]+)"', http_text(url))))
    except Exception as e:
        print(f"ПП-страви (BBC {meal}): {err_text(e)[:60]}"); return out
    for link in links:
        if len(out) >= limit or link in have or "/collection/" in link:
            continue
        try:
            h = http_text(link)
            for blk in re.findall(r'<script[^>]+application/ld\+json[^>]*>([\s\S]*?)</script>', h):
                d = json.loads(blk); d = next((x for x in (d if isinstance(d, list) else d.get("@graph", [d])) if "Recipe" in str(x.get("@type"))), None)
                if not d:
                    continue
                nu, tm = d.get("nutrition") or {}, _iso_min(d.get("totalTime")) or _iso_min(d.get("cookTime")) + _iso_min(d.get("prepTime"))
                num = lambda k: float(re.sub(r"[^\d.]", "", str(nu.get(k) or "0")) or 0)
                if not nu or tm > 40 or num("calories") > 650 or len(d.get("recipeIngredient") or []) > 12 or \
                        sum(1 for i_ in (d.get("recipeIngredient") or []) if RC_RARE.search(str(i_))) > 0:
                    break                                 # довго, складно або рідкісні інгредієнти — не беремо
                steps = [re.sub(r"<[^>]+>", "", (x.get("text") if isinstance(x, dict) else str(x))) for x in (d.get("recipeInstructions") or [])]
                img = d.get("image"); img = (img[0] if isinstance(img, list) else (img or {}).get("url") if isinstance(img, dict) else img) or ""
                serv = int(re.sub(r"\D", "", str(d.get("recipeYield") or "1")) or 1) if not isinstance(d.get("recipeYield"), list) else int(re.sub(r"\D", "", str(d["recipeYield"][0])) or 1)
                out.append({"id": "b" + hashlib.md5(link.encode()).hexdigest()[:8], "meal": meal, "orig": d.get("name"), "ing": d.get("recipeIngredient") or [], "steps": steps,
                            "time": tm, "serv": max(1, serv), "kcal": num("calories"), "p": num("proteinContent"), "f": num("fatContent"), "c": num("carbohydrateContent"),
                            "img": img, "src": {"n": "BBC Good Food · Healthy", "u": link}, "badge": "👩‍⚕️ рецепт перевірений дієтологом", "grp": "world"})
                break
        except Exception:
            continue
    return out


RC_RU_BASE = "https://xn----8sbehgcimb3cfabqj3b.xn--p1ai"      # здоровое-питание.рф (Роспотребнадзор)
RC_RU_LISTS = [RC_RU_BASE + "/healthy-nutrition/recipes/", RC_RU_BASE + "/recipes/"]


def rc_ru(have: set, limit: int = 8) -> list:
    """Рецепти порталу «Здоровое питание» (Роспотребнадзор): назва, інгредієнти, кроки, КБЖВ (JSON-LD або текст сторінки)."""
    out, links = [], []
    for lst in RC_RU_LISTS:
        for page in range(1, 4):
            try:
                h = http_text(lst + (f"?PAGEN_1={page}" if page > 1 else ""))
            except Exception as e:
                print(f"ПП-страви (РФ, список): {err_text(e)[:60]}"); break
            for l_ in re.findall(r'href="(/[^"]*recipe[s]?/[^"?#]+/)"', h):
                u_ = RC_RU_BASE + l_
                if u_ not in links and u_.rstrip("/") not in (x.rstrip("/") for x in RC_RU_LISTS):
                    links.append(u_)
        if links:
            break
    for link in links:
        if len(out) >= limit or link in have:
            continue
        try:
            h = http_text(link)
        except Exception:
            continue
        name, ing, steps, nu, tm, img = None, [], [], {}, 0, ""
        for blk in re.findall(r'<script[^>]+application/ld\+json[^>]*>([\s\S]*?)</script>', h):
            try:
                d = json.loads(blk); d = next((x for x in (d if isinstance(d, list) else d.get("@graph", [d])) if "Recipe" in str(x.get("@type"))), None)
            except Exception:
                d = None
            if d:
                name, ing = d.get("name"), d.get("recipeIngredient") or []
                steps = [re.sub(r"<[^>]+>", "", (x.get("text") if isinstance(x, dict) else str(x))) for x in (d.get("recipeInstructions") or [])]
                nu, tm = d.get("nutrition") or {}, _iso_min(d.get("totalTime")) or _iso_min(d.get("cookTime"))
                im_ = d.get("image"); img = (im_[0] if isinstance(im_, list) else (im_ or {}).get("url") if isinstance(im_, dict) else im_) or ""
                break
        txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))
        if not name:
            m_ = re.search(r"<h1[^>]*>([\s\S]*?)</h1>", h); name = re.sub(r"<[^>]+>", "", m_.group(1)).strip() if m_ else None
        g = lambda rx: float((re.search(rx, txt, re.I) or [None, "0"])[1].replace(",", "."))
        kcal = float(re.sub(r"[^\d.]", "", str(nu.get("calories") or "")) or 0) or g(r"(\d+[.,]?\d*)\s*ккал")
        p_ = float(re.sub(r"[^\d.]", "", str(nu.get("proteinContent") or "")) or 0) or g(r"белк\w*[^0-9]{0,20}(\d+[.,]?\d*)")
        f_ = float(re.sub(r"[^\d.]", "", str(nu.get("fatContent") or "")) or 0) or g(r"жир\w*[^0-9]{0,20}(\d+[.,]?\d*)")
        c_ = float(re.sub(r"[^\d.]", "", str(nu.get("carbohydrateContent") or "")) or 0) or g(r"углевод\w*[^0-9]{0,20}(\d+[.,]?\d*)")
        serv_m = re.search(r"(\d{1,2})\s*(?:порц|персон)", txt, re.I) or re.search(r"(?:порций|порции|выход)[^0-9]{0,15}(\d{1,2})", txt, re.I)
        serv_n = int(serv_m.group(1)) if serv_m and 1 <= int(serv_m.group(1)) <= 20 else 1
        if kcal > 900 and serv_n > 1:                 # на сторінці — на все блюдо: ділимо на порції
            kcal, p_, f_, c_ = kcal / serv_n, p_ / serv_n, f_ / serv_n, c_ / serv_n
        if not name or not kcal or kcal > 650 or kcal < 40 or (tm and tm > 45) or abs(p_ * 4 + f_ * 9 + c_ * 4 - kcal) > max(150, kcal * 0.45):
            continue                                  # неправдоподібні дані (не та одиниця) — не беремо
        if not ing:                                       # інгредієнти зі сторінки (список)
            ing = [re.sub(r"<[^>]+>", " ", x).strip() for x in re.findall(r"<li[^>]*>([\s\S]{3,120}?)</li>", h) if re.search(r"\d|по вкусу|шт|г\b|мл", x)][:15]
        if not ing:
            continue
        out.append({"id": "r" + hashlib.md5(link.encode()).hexdigest()[:8], "orig": name, "ing": ing, "steps": steps, "time": tm or 30, "serv": 1,
                    "kcal": kcal, "p": p_, "f": f_, "c": c_, "img": img if str(img).startswith("http") else (RC_RU_BASE + img if img else ""),
                    "src": {"n": "Здоровое питание (Роспотребнадзор)", "u": link}, "badge": "🇷🇺 перевірено спеціалістами порталу «Здоровое питание»", "grp": "our"})
    print(f"ПП-страви (РФ): посилань {len(links)}, нових рецептів {len(out)}")
    return out


FANTASY_VOICE = False                                  # 🎧 озвучка фантазії тижня (вимкнено 21.12, текст лишається)

# ---------- 🔥🎧 Фантазія тижня: відверта історія (ШІ) + озвучка українською (Gemini TTS → OGG/voice), раз на тиждень ----------
def fantasy_refresh(st: dict, now: datetime) -> None:
    wk = f"{now:%G-%V}"
    if not WORKER_MODE or not GEMINI_KEY or st.get("fan_wk") == wk:
        return
    text = gemini("Напиши максимально відверту, пристрасну еротичну історію-сценарій для подружньої пари (обоє дорослі, повна взаємна згода) на вечір удвох, 350–450 слів, українською. "
                  "Детально й відкрито описуй роздягання, поцілунки, оральні пестощі, проникнення, рухи, звуки, запахи, відчуття, наростання збудження й оргазм обох. "
                  "Пиши від другої особи («ти»), живо й чуттєво, з 3–4 репліками, які партнери можуть сказати вголос. Без насильства, без грубої лайки. Без Markdown.",
                  relaxed=True, max_tokens=2500) or ""
    text = re.sub(r"[*#]", "", text).strip()
    if len(text) < 300:
        print("Фантазія тижня: ШІ не написав історію (ліміт або фільтр) — спробую пізніше"); return
    voice_id = ""
    try:                                              # 🎧 озвучка: Gemini TTS
        if not FANTASY_VOICE:                         # 21.12: вимкнено — ліміт озвучки Gemini віддаємо 🎙 Озвучці Reels (SMM)
            raise StopIteration                       # (PCM 24 кГц → ffmpeg → OGG/Opus → Telegram)
        r = None
        for tts_m in ("gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"):   # актуальні моделі озвучки (жовтень 2026)
            try:
                r = http_json(f"https://generativelanguage.googleapis.com/v1beta/models/{tts_m}:generateContent?key={urllib.parse.quote(GEMINI_KEY)}",
                          {"contents": [{"parts": [{"text": "Прочитай повільно, тихо, інтимно й чуттєво, з паузами: " + text}]}],
                           "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Aoede"}}}}})
                break
            except Exception as e_:
                print(f"Фантазія тижня (озвучка {tts_m}): {err_text(e_)[:60]}")
        if not r:
            raise RuntimeError("усі моделі озвучки недоступні")
        b64 = r["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        import base64, subprocess, tempfile
        with tempfile.TemporaryDirectory() as td:
            Path(td, "a.pcm").write_bytes(base64.b64decode(b64))
            if not __import__("shutil").which("ffmpeg"):     # на раннері GitHub ffmpeg може не бути — ставимо раз (~30 с, лише для озвучки)
                subprocess.run("sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg", shell=True, check=False, timeout=240)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", f"{td}/a.pcm", "-c:a", "libopus", "-b:a", "32k", f"{td}/a.ogg"], check=True, timeout=120)
            res = tg_multipart("sendVoice", {"chat_id": CHAT_IDS[0], "caption": "🎧 Фантазія тижня — озвучка готова (службове)", "disable_notification": "true"},
                               "voice", "fantasy.ogg", Path(td, "a.ogg").read_bytes(), "audio/ogg")
            voice_id = ((res.get("result") or {}).get("voice") or {}).get("file_id", "")
    except StopIteration:
        pass
    except Exception as e:
        print(f"Фантазія тижня (озвучка): {err_text(e)[:80]}")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "fantasy.json", "json": {"wk": wk, "text": text, "voice": voice_id}})
        st["fan_wk"] = wk
        print(f"Фантазія тижня: {len(text)} символів · озвучка {'є' if voice_id else 'немає'}")
    except Exception as e:
        print(f"Фантазія тижня → Cloudflare: {err_text(e)[:60]}")


# ---------- 🛍 Prom.ua: розумний топ у категоріях і «усе в одного продавця» (сторінки каталогу; рейтинг продавця ≥95%) ----------
PROM_FILE = Path("prom.json")
PROM_CATS = [   # спільний список категорій для Prom і Hotline (назва, запит) — ~60 вузьких категорій
    ("🔞 Вібратори", "вібратор"), ("🔞 Вібратори-кролики", "вібратор кролик"), ("🔞 Віброяйця", "віброяйце"), ("🔞 Вакуумні стимулятори", "вакуумний стимулятор клітора"),
    ("🔞 Мастурбатори", "мастурбатор"), ("🔞 Анальні іграшки", "анальна пробка"), ("🔞 Ерекційні кільця", "ерекційне кільце"), ("🔞 Страпони", "страпон"),
    ("🔞 Лубриканти", "лубрикант"), ("🔞 Масажні олії", "масажна олія інтимна"), ("🔞 Презервативи", "презервативи"), ("🔞 БДСМ", "бдсм набір"), ("🔞 Еротична білизна", "еротична білизна"),
    ("📱 Смартфони", "смартфон"), ("💻 Ноутбуки", "ноутбук"), ("📟 Планшети", "планшет"), ("🖥 Монітори", "монітор"), ("📺 Телевізори", "телевізор"),
    ("🎧 Навушники TWS", "бездротові навушники tws"), ("🎧 Навушники накладні", "навушники накладні bluetooth"), ("🔊 Колонки", "портативна колонка"),
    ("🔋 Павербанки", "павербанк"), ("⚡ Зарядні станції", "зарядна станція"), ("⚡ Генератори", "генератор інверторний"), ("🔦 Ліхтарики", "ліхтарик акумуляторний"),
    ("⌚ Смарт-годинники", "смарт годинник"), ("⌚ Фітнес-браслети", "фітнес браслет"), ("📷 Екшн-камери", "екшн камера"), ("📶 Роутери", "wifi роутер"),
    ("💾 SSD", "ssd накопичувач"), ("🖱 Мишки", "бездротова мишка"), ("⌨️ Клавіатури", "клавіатура бездротова"), ("🎮 Геймпади", "геймпад"),
    ("🤖 Роботи-пилососи", "робот пилосос"), ("🧹 Пилососи", "пилосос"), ("🌡 Обігрівачі", "обігрівач"), ("💧 Зволожувачі", "зволожувач повітря"),
    ("👕 Праски й відпарювачі", "відпарювач"), ("☕ Кавомашини", "кавомашина автоматична"), ("☕ Кавоварки ріжкові", "кавоварка ріжкова"), ("🍟 Мультипечі", "мультипіч аерофритюрниця"),
    ("🍲 Мультиварки", "мультиварка"), ("📦 Мікрохвильовки", "мікрохвильова піч"), ("🫖 Електрочайники", "електрочайник"), ("🥤 Блендери", "блендер"), ("⚖️ Кухонні ваги", "ваги кухонні"),
    ("💨 Фени й стайлери", "фен для волосся"), ("🪒 Тримери й бритви", "тример"), ("🦷 Електрощітки", "електрична зубна щітка"), ("💆 Масажери", "масажер"),
    ("🏋️ Гантелі", "гантелі розбірні"), ("🚴 Велосипеди", "велосипед"), ("🛴 Електросамокати", "електросамокат"), ("👟 Кросівки", "кросівки чоловічі"), ("🎒 Рюкзаки", "рюкзак міський"),
    ("🧱 LEGO", "lego"), ("🚗 Відеореєстратори", "відеореєстратор"), ("🔧 Шуруповерти", "шуруповерт акумуляторний"), ("🐶 Корм для тварин", "корм для собак")]
PROM_RATING = 95
PROM_LOG: list = []
PROM_DBG: dict = {}


PROM_429 = {"hit": False, "fast": False}


def prom_page(q: str, page: int = 1) -> str:
    url = "https://prom.ua/ua/search?" + urllib.parse.urlencode({"search_term": q, **({"page": page} if page > 1 else {})})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
                                               "Accept-Language": "uk-UA,uk;q=0.9", "Accept": "text/html,application/xhtml+xml"})
    for attempt in range(2):                          # 429 — Prom обмежив запити: одна повторна спроба, далі — зупинка
        try:
            r_ = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
            _time.sleep(1.2 if PROM_429["fast"] else 3.5)   # пошук «🧺» — швидше; збір топу — повільно, щоб не ловити обмеження
            return r_
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                _time.sleep(25); continue
            if e.code == 429:
                PROM_429["hit"] = True
            raise


def _json_at(h: str, marker: str):
    """JSON-обʼєкт одразу після маркера (напр. «window.ApolloCacheState =») — за парними дужками, будь-якого розміру."""
    i = h.find(marker)
    if i < 0:
        return None
    j = h.find("{", i)
    if j < 0:
        return None
    depth, ins, esc_ = 0, False, False
    for k in range(j, min(len(h), j + 8_000_000)):
        ch = h[k]
        if ins:
            if esc_:
                esc_ = False
            elif ch == "\\":
                esc_ = True
            elif ch == '"':
                ins = False
        elif ch == '"':
            ins = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(h[j:k + 1])
                except Exception:
                    return None
    return None


def _flat_cache(d, out=None, depth=0):
    """Розгортаємо вкладений Apollo-кеш (напр. «_FAST_CACHE»): усі обʼєкти з __typename → «Тип:id»."""
    out = {} if out is None else out
    if depth > 12:
        return out
    if isinstance(d, dict):
        t, i = d.get("__typename"), d.get("id")
        if t and i is not None:
            out.setdefault(f"{t}:{i}", d)
        for k, v in d.items():
            if isinstance(k, str) and re.match(r"^(Product|Company)[:@]", k) and isinstance(v, dict):
                out.setdefault(k.replace("@", ":"), v)
            if isinstance(v, (dict, list)) or (isinstance(v, str) and len(v) > 200 and v.lstrip().startswith("{") and "__typename" in v):
                _flat_cache(v, out, depth + 1)
    elif isinstance(d, list):
        for v in d:
            _flat_cache(v, out, depth + 1)
    elif isinstance(d, str) and len(d) > 200 and d.lstrip().startswith("{") and "__typename" in d:   # кеш, збережений рядком JSON
        try:
            _flat_cache(json.loads(d), out, depth + 1)
        except Exception:
            pass
    return out


def prom_available(pres, v: dict) -> bool:
    """Наявність товару Prom: лише явні ознаки «немає» / «під замовлення» (інші прапорці на кшталт isEnding=false не враховуємо)."""
    bad = ("not_available", "unavailable", "waiting", "order", "out_of_stock", "absent", "немає", "під замовлення", "закінчився")
    if isinstance(pres, dict):
        if pres.get("isAvailable") is False or pres.get("available") is False:
            return False
        val = str(pres.get("presence") or pres.get("value") or pres.get("type") or pres.get("title") or "").lower()
        return not any(b in val for b in bad)
    if isinstance(pres, str):
        return not any(b in pres.lower() for b in bad)
    if v.get("isAvailable") is False or v.get("inStock") is False:
        return False
    return True


def _num(v) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", str(v).replace(",", ".")) or 0)
    except Exception:
        return 0.0


def prom_offers(q: str, pages: int = 2) -> list:
    """Пропозиції з пошуку Prom: назва, ціна, посилання, продавець і його % позитивних відгуків, відгуки товару, зірки, продажі."""
    out = []
    for pg in range(1, pages + 1):
        try:
            h = prom_page(q, pg)
        except Exception as e:
            PROM_LOG.append(f"{q}: {err_text(e)[:50]}"); break
        blobs = []
        ap = _json_at(h, "ApolloCacheState")             # Apollo-кеш Prom (великий) — за парними дужками
        if isinstance(ap, dict):
            ap = {**ap, **_flat_cache(ap)}               # дані можуть бути вкладені (напр. у «_FAST_CACHE»)
            blobs.append(ap)
            if pg == 1 and "apollo" not in PROM_DBG:
                prod_ = next((v for k_, v in ap.items() if str(k_).startswith("Product") or (isinstance(v, dict) and v.get("__typename") == "Product")), None)
                comp_ = next((v for k_, v in ap.items() if str(k_).startswith("Company") or (isinstance(v, dict) and v.get("__typename") == "Company")), None)
                PROM_DBG["apollo"] = {"keys": len(ap), "product_fields": sorted((prod_ or {}).keys())[:120],
                                      "sold_values": {k_: v_ for k_, v_ in (prod_ or {}).items() if re.search(r"sale|order|bought|purchas|buy", str(k_), re.I)},   # 🧪 усі поля товару — знайти «кількість покупок»
                                      "product": json.dumps(prod_, ensure_ascii=False)[:500], "company": json.dumps(comp_, ensure_ascii=False)[:300],
                                      "sold_hint": re.findall(r'.{0,60}(?:[Кк]упили|[Пп]родано|замовлен|\d+\+\s*купил)[^<]{0,40}', h)[:3]}
        for m in re.finditer(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S):
            blobs.append(m.group(1))
        for m in re.finditer(r'JSON\.parse\(\s*"((?:[^"\\]|\\.){500,})"\s*\)', h):   # екранований JSON усередині скрипта
            try:
                blobs.append(json.loads('"' + m.group(1) + '"'))
            except Exception:
                pass
        for m in re.finditer(r'<script[^>]*type="application/(?:json|ld\+json)"[^>]*>(.*?)</script>', h, re.S):
            if '"__typename"' in m.group(1) or '"Product"' in m.group(1):
                blobs.append(m.group(1))
        for m in re.finditer(r'window\.(\w+)\s*=\s*(\{"[\s\S]{500,}?\});\s*(?:window\.|</script>)', h):
            if '__typename' in m.group(2):
                blobs.append(m.group(2))
        cache = {}
        for b in blobs:
            try:
                d = json.loads(b) if isinstance(b, str) else b
                if isinstance(d, dict) and "props" in d:         # __NEXT_DATA__: шукаємо Apollo-кеш усередині
                    d = d.get("props", {}).get("apolloState") or d.get("props", {}).get("pageProps", {}).get("apolloState") or d
                cache.update(d if isinstance(d, dict) else {})
            except Exception:
                continue
        if pg == 1 and len(PROM_LOG) < 3:
            PROM_LOG.append(f"«{q}»: сторінка {len(h)} симв., JSON-блоків {len(blobs)}, обʼєктів {len(cache)}")
        def deref(v):
            return cache.get(v["__ref"], {}) if isinstance(v, dict) and "__ref" in v else v
        def find(d, rx, want=float, depth=0):
            if not isinstance(d, dict) or depth > 3:
                return None
            for k, v in d.items():
                v = deref(v)
                if re.search(rx, k, re.I) and not isinstance(v, (dict, list)) and v not in (None, ""):
                    return want(v) if want is float and _num(v) else (v if want is not float else None)
            for v in d.values():
                v = deref(v)
                if isinstance(v, dict):
                    r = find(v, rx, want, depth + 1)
                    if r is not None:
                        return r
            return None
        if pg == 1 and not PROM_DBG:                    # 🧪 що бачимо на сторінці — для адмінки
            marks = {k_: h.count(k_) for k_ in ("ApolloCacheState", "__typename", '\\"__typename', "JSON.parse(", 'data-qaid="product_block"', 'data-qaid="product_price"',
                                                 'data-qaid="product_name"', 'data-qaid="company_name"', 'data-qaid="product_presence"', "itemprop=\"price\"", '"@type":"Product"')}
            i_ = max(h.find('data-qaid="product_price"'), h.find('"price"'), 0)
            PROM_DBG.update({"q": q, "len": len(h), "marks": marks, "snip": re.sub(r"\s+", " ", h[max(0, i_ - 700):i_ + 700])})
        n_before = len(out)
        if 'data-qaid="product_block"' in h and not any(isinstance(v, dict) and (v.get("__typename") == "Product" or str(k).startswith("Product:")) for k, v in cache.items()):   # запасний спосіб: картки в HTML
            for blk in h.split('data-qaid="product_block"')[1:]:
                blk = blk[:6000]
                nm = re.search(r'data-qaid="product_name"[^>]*?(?:title="([^"]+)"|>([^<]{3,200})<)', blk)
                pr = re.search(r'data-qaid="product_price"[^>]*?(?:data-qaprice="([\d.,\s]+)"|>([\d\s.,]+)<)', blk)
                co = re.search(r'data-qaid="company_name"[^>]*>([^<]{2,80})<', blk) or re.search(r'data-qaid="company_link"[^>]*>\s*<a[^>]*title="([^"]{2,80})"', blk)
                rt = re.search(r'(\d{2,3})\s*%\s*(?:позитивн|положительн)', blk)
                pres = re.search(r'data-qaid="product_presence"[^>]*>([^<]{2,60})<', blk)
                href = re.search(r'href="([^"]*?/p\d{5,}[^"]*)"', blk)
                if not (nm and pr and co):
                    continue
                if (pres and re.search(r"немає|нет в|закінч|під замовл|под заказ", pres.group(1), re.I)) or 'data-qaid="disabled_buy_btn"' in blk:
                    continue                                  # не в наявності (кнопка «Купити» неактивна)
                u_ = href.group(1) if href else ""
                out.append({"n": html.unescape(nm.group(1) or nm.group(2)).strip()[:140], "p": _num(pr.group(1) or pr.group(2)),
                            "u": ("https://prom.ua" + u_) if u_.startswith("/") else u_, "s": html.unescape(co.group(1)).strip()[:60], "sid": html.unescape(co.group(1)).strip()[:60],
                            "r": float(rt.group(1)) if rt else 0, "rv": _num((re.search(r'(\d+)\s*відгук', blk) or [None, 0])[1]),
                            "st": _num((re.search(r'data-qaid="product_rating"[^>]*?(?:title|aria-label)="[^"]*?([\d.,]+)', blk) or [None, 0])[1]),
                            "sold": _num((re.search(r'(\d+)\s*\+?\s*(?:купил|купили|продано)', blk, re.I) or re.search(r'(?:Купили|Продано)\D{0,15}(\d+)', blk) or [None, 0])[1])})   # «10+ купили» → 10
        why_ = {"товарів": 0, "без ціни/назви/продавця": 0, "не в наявності": 0}
        href_by_id = {}                               # точні посилання на товари — як на сторінці Prom
        for m_ in re.finditer(r'href="((?:https://[a-z0-9.\-]*prom\.ua)?/(?:ua/)?p(\d{6,})-[^"#?]+\.html)', h):   # точне посилання з видачі (у т. ч. love.prom.ua для 18+)
            href_by_id.setdefault(m_.group(2), m_.group(1))
        for k, v in cache.items():
            if not isinstance(v, dict) or not (str(v.get("__typename", "")) == "Product" or str(k).startswith("Product:")):
                continue
            why_["товарів"] += 1
            name = v.get("name") or v.get("nameForCatalog")
            disc = _num(find(v, r"discountedPrice|priceWithDiscount|discountPrice|salePrice") or 0)
            price = disc or _num(v.get("price") or find(v, r"^price$|priceValue"))   # ціна зі знижкою, якщо є — саме за неї продають
            pres = deref(v.get("presence"))
            if not prom_available(pres, v):
                why_["не в наявності"] += 1
                continue                                  # 📦 лише те, що є в наявності (не «під замовлення»)
            comp = deref(v.get("company")) or cache.get(f"Company:{v.get('company_id')}") or {}   # продавець — за company_id
            if not name or not price or not comp:
                why_["без ціни/назви/продавця"] += 1
                continue
            url = v.get("urlForProductCatalog") or v.get("url") or href_by_id.get(str(v.get("id"))) or (f"/ua/p{v.get('id')}-{v.get('urlText')}.html" if v.get("urlText") else f"/ua/p{v.get('id')}.html")   # точне посилання зі сторінки
            exact = href_by_id.get(str(v.get("id")))
            if exact:
                url = exact                               # як на сторінці Prom
            out.append({"n": str(name)[:140], "p": price, "u": ("https://prom.ua" + url) if url.startswith("/") else url,
                        "s": str(comp.get("name") or "")[:60], "sid": str(comp.get("id") or ""),
                        "r": find(comp, r"positive.*percent|opinionPositivePercent|rating") or 0,
                        "rv": find(v, r"opinion.*(count|total)|reviews?Count|feedbacks?Count") or 0, "st": find(v, r"^rating$|averageRating|productRating") or 0,
                        "sold": find(v, r"sales|ordersCount|orderCount|soldCount|bought|purchase|buyers|buyCount|ordered") or 0})
        if pg == 1 and len(PROM_LOG) < 8:
            PROM_LOG.append(f"«{q}» розбір: {why_}")
        _time.sleep(1.0)
    if out and len(PROM_LOG) < 8:
        PROM_LOG.append(f"«{q}»: пропозицій {len(out)}, приклад: {json.dumps(out[0], ensure_ascii=False)[:200]}")
    return out


def _tok(s: str) -> set:
    return {w for w in re.findall(r"[a-zа-яіїєґ0-9]{3,}", str(s).lower()) if w not in {"для", "with", "the", "and", "або"}}


# ---------- 🧹 Фільтр якості для топів (Prom і Hotline): без аксесуарів, б/у, копій і «дріб'язку» ----------
QF_JUNK = re.compile(r"чохол|чехол|кабел|шнур|плівк|пленк|захисне скло|скло для|ремінц|ремешок|амбушюр|насадк[аи] для|запчаст|тримач|держател|адаптер|перехідник|переходник|"
                     r"наклейк|кейс для|фільтр для|мішок для|щітк[аи] для робот|підставк|кронштейн|пульт для|зарядний пристрій для|блок живлення для|аккумулятор для|акумулятор для", re.I)
QF_FAKE = re.compile(r"\bб/?в\b|вживан|б/у|уцінк|уценк|копія|копия|репліка|реплика|\b1:1\b|аналог|lux якість|люкс якість|refurb|відновлен", re.I)
QF_MIN = {"📱 Смартфони": 3000, "💻 Ноутбуки": 10000, "📟 Планшети": 3000, "🖥 Монітори": 2500, "📺 Телевізори": 5000, "🎧 Навушники TWS": 400, "🎧 Навушники накладні": 500,
          "🔊 Колонки": 500, "🔋 Павербанки": 400, "⚡ Зарядні станції": 5000, "⚡ Генератори": 8000, "⌚ Смарт-годинники": 800, "⌚ Фітнес-браслети": 500, "📷 Екшн-камери": 1500,
          "📶 Роутери": 500, "💾 SSD": 700, "🎮 Геймпади": 500, "🤖 Роботи-пилососи": 4000, "🧹 Пилососи": 1500, "☕ Кавомашини": 6000, "☕ Кавоварки ріжкові": 2000,
          "🍟 Мультипечі": 1200, "🍲 Мультиварки": 1200, "📦 Мікрохвильовки": 2000, "🚴 Велосипеди": 4000, "🛴 Електросамокати": 6000, "🔧 Шуруповерти": 1000,
          "🚗 Відеореєстратори": 800, "🔞 Вібратори": 250, "🔞 Вібратори-кролики": 400, "🔞 Вакуумні стимулятори": 400, "🔞 Мастурбатори": 250}


def quality_filter(items: list, title: str) -> list:
    """Відсіюємо сміття й ставимо перевірене вище; повертаємо список із полем «qs» (оцінка якості)."""
    prices = sorted(float(x.get("p") or 0) for x in items if x.get("p"))
    med = prices[len(prices) // 2] if prices else 0
    floor = max(QF_MIN.get(title, 0), 0.35 * med if len(prices) >= 8 else 0)
    junk_ok = re.search(r"Лубрикант|Презерватив|Масажн|олі", title)        # для цих категорій «дрібні» товари — норма
    out = []
    for x in items:
        n = str(x.get("n") or "")
        if QF_FAKE.search(n) or (QF_JUNK.search(n) and not junk_ok):
            continue
        if float(x.get("p") or 0) < floor:
            continue
        stars, rv, sold = float(x.get("st") or x.get("stars") or 0), float(x.get("rv") or 0), float(x.get("sold") or 0)
        brand = bool(re.search(r"\b[A-Z][A-Za-z0-9&\-]{1,}\b", n))
        x["qs"] = (3 if stars >= 4.5 and (rv >= 20 or sold >= 50) else 1 if (rv or sold) else 0) + (1 if brand else 0) + (0.5 if stars >= 4.7 else 0)
        out.append(x)
    return out


def mk_compact(lst: list, n: int = 15) -> list:
    """Стиснення для бота: до 20 позицій, короткі назви, лише потрібні поля (великий файл бот не встигає прийняти на безкоштовному Cloudflare)."""
    keep = ("n", "p", "u", "s", "r", "rv", "st", "n_off", "pmin", "pmax", "pop", "r90", "grp", "stars", "q", "sold")
    out = []
    for x in lst[:n]:
        y = {k: x[k] for k in keep if k in x and x[k] not in (None, "", 0, 0.0, False)}
        y["n"] = str(x.get("n", ""))[:90]; y["p"] = round(float(x.get("p") or 0))
        if str(y.get("u", "")).startswith("https://hotline.ua/"):
            y["u"] = y["u"][len("https://hotline.ua"):]   # коротше; бот додасть домен
        for k in ("pmin", "pmax", "pop", "rv", "r"):
            if k in y:
                y[k] = round(float(y[k]))
        out.append(y)
    return out


def prom_top(st: dict, now: datetime) -> None:
    """Раз на добу: у кожній категорії групуємо однакові товари різних продавців, беремо найпопулярніші й найдешевшу пропозицію від продавця з рейтингом ≥95%."""
    if not WORKER_MODE or st.get("prom_day") == now.date().isoformat() and not st.get("prom_force") and st.get("prom_v") == 8:
        return                                        # нова версія розбору — збираємо одразу, не чекаючи завтра
    if _time.time() < float(st.get("prom_block_until") or 0):
        print("Prom.ua: пауза після обмеження запитів (429)"); return
    try:                                              # 🧩 збір частинами: за прохід — 6 наступних категорій, решта зберігається
        res = json.loads(PROM_FILE.read_text("utf-8")).get("cats", {})
    except Exception:
        res = {}
    res = {k: v for k, v in res.items() if k in dict(PROM_CATS)}
    if st.get("prom_v") != 8:                         # нова версія (точні посилання, «куплено», ✅) — збираємо з нуля, старі посилання не лишаємо
        res, st["prom_i"] = {}, 0
    i0, t0 = int(st.get("prom_i") or 0) % len(PROM_CATS), _time.time()
    batch = [PROM_CATS[(i0 + j) % len(PROM_CATS)] for j in range(6)]
    done_ = 0
    for title, q in batch:
        if _time.time() - t0 > 300 or PROM_429["hit"]:
            break
        done_ += 1                                     # Prom обмежив запити — далі не ліземо
        offers = quality_filter(prom_offers(q, 2), title)   # 🧹 без аксесуарів, б/у, копій і «дріб'язку»
        clusters = []                                 # однакові позиції: ≥60% спільних слів назви
        for o in offers:
            tk = _tok(o["n"])
            cl = next((c for c in clusters if len(tk & c["tk"]) >= 0.6 * max(1, min(len(tk), len(c["tk"])))), None)
            (cl["o"].append(o) if cl else clusters.append({"tk": tk, "o": [o]}))
        top = []
        for thr in (PROM_RATING, 90):                     # ≥95%; якщо в категорії замало — добираємо від 90% (з позначкою)
            for c in clusters:
                if c.get("used"):
                    continue
                good = [o for o in c["o"] if (o["r"] or 0) >= thr]
                if not good:
                    continue
                c["used"] = True
                pop = sum(o["sold"] for o in c["o"]) + 5 * sum(o["rv"] for o in c["o"]) + 10 * len(c["o"])
                stars = max((o["st"] for o in c["o"]), default=0)
                best = min(good, key=lambda o: o["p"])
                top.append({**best, "pop": pop, "stars": stars, "n_off": len(c["o"]), "pmin": min(o["p"] for o in c["o"]), "pmax": max(o["p"] for o in c["o"]), "r90": thr < PROM_RATING,
                            "sold": sum(o["sold"] for o in c["o"]), "rv": max(o["rv"] for o in c["o"])})
            if len(top) >= 5:
                break
        for x in top:                                 # ✅ перевірені покупцями: оцінка ≥4,5★ і ≥20 відгуків
            x["q"] = bool((x.get("stars") or x.get("st") or 0) >= 4.5 and ((x.get("rv") or 0) >= 20 or (x.get("sold") or 0) >= 50))
        top.sort(key=lambda x: (not x.get("q"), x.get("r90", False), -x.get("qs", 0), -(x["pop"] + 20 * (x["stars"] or 0)), x["p"]))   # перевірені → продавці ≥95% → якість → популярність
        if top:
            res[title] = top[:40]   # 40 — для «🏷 Топ брендів»; у списку показуємо 15
    st["prom_i"] = (i0 + done_) % len(PROM_CATS)
    try:
        PROM_FILE.write_text(json.dumps({"cats": res}, ensure_ascii=False), "utf-8")
    except Exception:
        pass
    if PROM_429["hit"] and not done_:                 # обмеження — не перезаписуємо топ порожнім, повторимо через 2 год
        st["prom_block_until"] = _time.time() + 2 * 3600; st["prom_force"] = False
        PROM_LOG.insert(0, "⏸ Prom тимчасово обмежив запити (429) — повторю через 2 год")
        print("Prom.ua: 429 — пауза 2 год"); return
    full_cycle = st["prom_i"] < i0 or done_ >= len(PROM_CATS)
    st["prom_day"] = now.date().isoformat() if full_cycle else st.get("prom_day", "")   # поки не пройшли всі категорії — продовжуємо в наступних запусках
    st["prom_force"], st["prom_v"] = False, 8
    st["prom_last_n"] = sum(len(v) for v in res.values())
    try:
        payload = {"at": now.strftime("%d.%m %H:%M"), "cats": {k: mk_compact(v) for k, v in res.items()}}
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=prom.json", payload)   # як є, без розбору на боці бота
        print(f"Prom → бот: {len(json.dumps(payload, ensure_ascii=False).encode()) // 1024} КБ")
    except Exception as e:
        print(f"Prom → Cloudflare: {err_text(e)[:60]}")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "prom_dbg.json", "json": {**PROM_DBG, "log": PROM_LOG[:6], "at": now.strftime("%d.%m %H:%M"),
                  "snip": (json.dumps(PROM_DBG.get("apollo"), ensure_ascii=False) if PROM_DBG.get("apollo") else PROM_DBG.get("snip", ""))}})
    except Exception:
        pass
    print(f"Prom.ua: зібрано категорій {len(res)} з {len(PROM_CATS)} (цей прохід: {done_}), позицій {sum(len(v) for v in res.values())} · {'; '.join(PROM_LOG[:4]) or 'ок'} · маркери: {PROM_DBG.get('marks')}")
    mark_upd(st, "🛍 Prom.ua", bool(res))


LAT2CYR = {"a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "і", "j": "й", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п",
           "q": "к", "r": "р", "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "y": "і", "z": "з"}


def q_variants(q: str) -> list:
    """Варіанти запиту, як на маркетплейсах: регістр, зайві символи, «Pro 2» ↔ «Pro2», латиниця → кирилиця."""
    q0 = re.sub(r"\s+", " ", str(q)).strip()
    low = q0.lower()
    clean = re.sub(r"[^\w\s+\-]", " ", low)
    joined = re.sub(r"([a-zа-яіїєґ])\s+(\d)", r"\1\2", clean)
    cyr = "".join(LAT2CYR.get(ch, ch) for ch in clean) if re.search(r"[a-z]", clean) else ""
    return [v for v in dict.fromkeys([q0, low, clean.strip(), joined.strip(), cyr.strip()]) if v][:4]


def prom_cart(text: str) -> str:
    """«Усе в одного продавця»: для кожної позиції — пропозиції; продавці, в яких є все, з рейтингом ≥95%; найменша сума."""
    items = [x.strip() for x in re.split(r"[,;\n]", text) if x.strip()][:6]
    if not items:
        return "🧺 Напишіть товари через кому."
    by_seller, cheapest = {}, {}
    for it in items:
        tk = _tok(it)
        offers = []
        for qv in q_variants(it):                     # перебір варіантів запиту, доки щось знайдеться
            offers = [o for o in prom_offers(qv, 2) if len(_tok(o["n"]) & tk) >= max(1, round(0.5 * len(tk)))]   # м'якше збіг — більше продавців
            if offers or PROM_429["hit"]:
                break
        if offers:
            cheapest[it] = min(offers, key=lambda o: o["p"])
        for o in offers:
            key = o["sid"] or o["s"]
            cur = by_seller.setdefault(key, {"s": o["s"], "r": o["r"], "items": {}})
            if it not in cur["items"] or o["p"] < cur["items"][it]["p"]:
                cur["items"][it] = o
    full = [v for v in by_seller.values() if len(v["items"]) == len(items) and (v["r"] or 0) >= PROM_RATING]
    lowered = False
    if not full:                                      # немає продавців ≥95% — пробуємо від 90% (з позначкою)
        full = [v for v in by_seller.values() if len(v["items"]) == len(items) and (v["r"] or 0) >= 90]; lowered = bool(full)
    full.sort(key=lambda v: sum(o["p"] for o in v["items"].values()))
    sep = sum(o["p"] for o in cheapest.values())
    if not full:
        part = sorted([v for v in by_seller.values() if (v["r"] or 0) >= PROM_RATING], key=lambda v: (-len(v["items"]), sum(o["p"] for o in v["items"].values())))[:2]
        return ("🧺 <b>Продавця, в якого є все, не знайшов</b> (рейтинг ≥95%).\n" + ("\n".join(f"• {esc(v['s'])} ({v['r']:.0f}%) — є {len(v['items'])} з {len(items)}" for v in part) or "") +
                (f"\n\nНайдешевше окремо: {sep:.0f} ₴" if cheapest else "") + "\n<i>Спробуйте коротші назви (бренд + модель).</i>")
    out = [f"🧺 <b>Усе в одного продавця</b> · {len(items)} позицій" + ("\n<i>⚠️ Продавців із ≥95% не знайшлося — показано від 90%</i>" if lowered else "") + "\n"]
    for i, v in enumerate(full[:5 if len(items) == 1 else 3], 1):
        tot = sum(o["p"] for o in v["items"].values())
        out.append(f"{i}. <b>{esc(v['s'])}</b> · ⭐ {v['r']:.0f}% позитивних · <b>{tot:.0f} ₴</b>\n" +
                   "\n".join(f"   • <a href=\"{o['u']}\">{esc(o['n'][:60])}</a> — {o['p']:.0f} ₴" for o in v["items"].values()))
    out.append(f"\n<i>Для порівняння: найдешевше окремо в різних продавців — {sep:.0f} ₴ (але кілька доставок).</i>")
    return "\n".join(out)


# ---------- 🟢 Rozetka: розумний топ і «усе в одного продавця» (публічні JSON-сервіси сайту); Rozetka / Rozetka EU / інші продавці ----------
RZ_DBG: dict = {}
RZ_LOG: list = []


def rz_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
                                               "Accept": "application/json", "Accept-Language": "uk-UA,uk;q=0.9", "Origin": "https://rozetka.com.ua", "Referer": "https://rozetka.com.ua/"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace"))


def rz_offers(q: str, pages: int = 2) -> list:
    """Пошук → id товарів → картки (назва, ціна, наявність, продавець, оцінка, відгуки)."""
    ids = []
    for pg in range(1, pages + 1):
        try:
            d = rz_json("https://search.rozetka.com.ua/ua/search/api/v6/?" + urllib.parse.urlencode({"front-type": "xl", "country": "UA", "lang": "ua", "text": q, "page": pg}))
        except Exception as e:
            RZ_LOG.append(f"«{q}» пошук: {err_text(e)[:50]}"); break
        g = (d.get("data") or {}).get("goods") or (d.get("data") or {}).get("ids") or []
        ids += [x.get("id") if isinstance(x, dict) else x for x in g]
        if pg == 1 and not RZ_DBG:
            RZ_DBG.update({"q": q, "search_keys": list((d.get("data") or {}).keys())[:20], "first": json.dumps(g[:1], ensure_ascii=False)[:400]})
        _time.sleep(0.8)
    ids = [str(i) for i in ids if i][:120]
    out = []
    for b in range(0, len(ids), 60):
        try:
            d = rz_json("https://xl-catalog-api.rozetka.com.ua/v4/goods/get?" + urllib.parse.urlencode({"front-type": "xl", "country": "UA", "lang": "ua", "goods_ids": ",".join(ids[b:b + 60])}))
        except Exception as e:
            RZ_LOG.append(f"«{q}» картки: {err_text(e)[:50]}"); break
        goods = d.get("data") if isinstance(d.get("data"), list) else (d.get("data") or {}).get("goods") or []
        if goods and "card" not in RZ_DBG:
            RZ_DBG["card"] = json.dumps(goods[0], ensure_ascii=False)[:1200]
        for x in goods:
            if str(x.get("sell_status") or x.get("status") or "available") not in ("available", "limited", "active"):
                continue                                  # 📦 лише в наявності
            sel = x.get("seller") or {}
            sname = str(sel.get("title") or sel.get("name") or x.get("seller_title") or ("Rozetka" if x.get("seller_id") in (5, "5") else ""))
            grp = "eu" if re.search(r"\beu\b|європ|europe", sname, re.I) or x.get("is_eu") else "rz" if re.search(r"^rozetka$", sname.strip(), re.I) or str(x.get("seller_id")) == "5" else "other"
            price = _num(x.get("price") or 0)
            if not price:
                continue
            out.append({"n": str(x.get("title") or "")[:140], "p": price, "u": x.get("href") or f"https://rozetka.com.ua/ua/{x.get('id')}/p{x.get('id')}/",
                        "s": sname or "Rozetka", "sid": str(sel.get("id") or x.get("seller_id") or sname), "grp": grp,
                        "r": _num(sel.get("rating") or sel.get("positive_percent") or (100 if grp in ("rz", "eu") else 0)),
                        "rv": _num(x.get("comments_amount") or 0), "st": _num(x.get("comments_mark") or x.get("rating") or 0), "sold": _num(x.get("sold") or x.get("buys") or 0)})
        _time.sleep(0.8)
    if out and len(RZ_LOG) < 5:
        RZ_LOG.append(f"«{q}»: пропозицій {len(out)} (Rozetka {sum(o['grp'] == 'rz' for o in out)}, EU {sum(o['grp'] == 'eu' for o in out)}, інші {sum(o['grp'] == 'other' for o in out)})")
    return out


def rz_top(st: dict, now: datetime) -> None:
    """Раз на добу: топ у категоріях (ті самі категорії, що й Prom), окремо Rozetka / EU / інші; рейтинг за відгуками й оцінкою, ціна — найнижча."""
    if True:                                          # API Rozetka закритий для GitHub (403) — топ збирає браузер (rz_browser.py, workflow «Markets browser»)
        return
    res, t0 = {}, _time.time()
    for title, q in PROM_CATS:
        if _time.time() - t0 > 200:
            break
        offers = rz_offers(q, 2)
        cl_ = []
        for o in offers:
            tk = _tok(o["n"])
            c = next((c for c in cl_ if len(tk & c["tk"]) >= 0.6 * max(1, min(len(tk), len(c["tk"])))), None)
            (c["o"].append(o) if c else cl_.append({"tk": tk, "o": [o]}))
        tops = {"all": [], "rz": [], "eu": [], "other": []}   # окремі топи: усі / Rozetka / EU / інші продавці
        for c in cl_:
            good = [o for o in c["o"] if o["grp"] in ("rz", "eu") or (o["r"] or 0) >= PROM_RATING or not o["r"]]
            if not good:
                continue
            pop = sum(o["rv"] for o in c["o"]) * 5 + sum(o["sold"] for o in c["o"]) + 20 * max(o["st"] for o in c["o"])
            meta = {"pop": pop, "n_off": len(c["o"]), "pmin": min(o["p"] for o in c["o"]), "pmax": max(o["p"] for o in c["o"])}
            tops["all"].append({**min(good, key=lambda o: o["p"]), **meta})
            for g_ in ("rz", "eu", "other"):
                gg = [o for o in good if o["grp"] == g_]
                if gg:
                    tops[g_].append({**min(gg, key=lambda o: o["p"]), **meta})
        for g_ in tops:
            tops[g_].sort(key=lambda x: (-x["pop"], x["p"])); tops[g_] = tops[g_][:15]
        res[title] = tops
    st["rz_day"], st["rz_force"] = now.date().isoformat(), False
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "rozetka.json", "json": {"at": now.strftime("%d.%m %H:%M"), "cats": res}})
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "rz_dbg.json", "json": {**RZ_DBG, "log": RZ_LOG[:6], "at": now.strftime("%d.%m %H:%M")}})
    except Exception as e:
        print(f"Rozetka → Cloudflare: {err_text(e)[:60]}")
    print(f"Rozetka: категорій {len(res)}, позицій {sum(len(v['all']) for v in res.values())} · {'; '.join(RZ_LOG[:4]) or 'ок'}")
    mark_upd(st, "🟢 Rozetka", any(v["all"] for v in res.values()))


def rz_cart(text: str) -> str:
    """Усе в одного продавця на Rozetka (сама Rozetka, Rozetka EU або продавець маркетплейсу)."""
    items = [x.strip() for x in re.split(r"[,;\n]", text) if x.strip()][:6]
    if not items:
        return "🧺 Напишіть товари через кому."
    return ("🧺 <b>Rozetka: «усе в одного продавця» тимчасово недоступне</b> — сайт закрив доступ для серверів бота, зараз перевіряємо роботу через браузер. "
            "Поки що спробуйте те саме в 🛍 Prom.ua.")
    by, cheapest = {}, {}
    for it in items:
        tk = _tok(it)
        offs = [o for o in rz_offers(it, 1) if len(_tok(o["n"]) & tk) >= max(1, round(0.6 * len(tk)))]
        if offs:
            cheapest[it] = min(offs, key=lambda o: o["p"])
        for o in offs:
            cur = by.setdefault(o["sid"], {"s": o["s"], "grp": o["grp"], "r": o["r"], "items": {}})
            if it not in cur["items"] or o["p"] < cur["items"][it]["p"]:
                cur["items"][it] = o
    full = sorted([v for v in by.values() if len(v["items"]) == len(items) and (v["grp"] in ("rz", "eu") or (v["r"] or 0) >= PROM_RATING or not v["r"])],
                  key=lambda v: sum(o["p"] for o in v["items"].values()))
    sep = sum(o["p"] for o in cheapest.values())
    if not full:
        return "🧺 <b>На Rozetka немає продавця, в якого є все.</b>" + (f"\nНайдешевше окремо: {sep:.0f} ₴" if cheapest else "") + "\n<i>Спробуйте коротші назви (бренд + модель).</i>"
    lab = {"rz": "🟢 Rozetka", "eu": "🇪🇺 Rozetka EU", "other": "🏪 продавець"}
    out = [f"🧺 <b>Rozetka · усе в одного продавця</b> · {len(items)} позицій\n"]
    for i, v in enumerate(full[:3], 1):
        out.append(f"{i}. <b>{esc(v['s'])}</b> ({lab[v['grp']]}) · <b>{sum(o['p'] for o in v['items'].values()):.0f} ₴</b>\n" +
                   "\n".join(f"   • <a href=\"{o['u']}\">{esc(o['n'][:60])}</a> — {o['p']:.0f} ₴" for o in v["items"].values()))
    out.append(f"\n<i>Найдешевше окремо в різних продавців — {sep:.0f} ₴.</i>")
    return "\n".join(out)


# ---------- 🗣 Живий English: щоденне автопоповнення розділів (по 20 фраз, до 200 у кожному) ----------
LIVE_FILE = Path("en_live.json")
LIVE_DESC = {"idiom": "common English idioms that native speakers really use at work and in daily life",
             "phr": "useful English phrasal verbs (work and everyday life)",
             "slang": "modern informal English, chat abbreviations and workplace acronyms (no vulgar words, no slurs)",
             "prov": "English proverbs and sayings with their closest Ukrainian equivalent proverb"}


# ---------- 🗺 Світло поруч: мапа СвітлоБотів (api.svitlobot.in.ua) + lights-monitor.com → Київ і область, зведення для бота ----------
KYIV_DISTR = {"Голосіївський": (50.39, 30.50), "Дарницький": (50.41, 30.66), "Деснянський": (50.51, 30.61), "Дніпровський": (50.45, 30.62),
              "Оболонський": (50.50, 30.46), "Печерський": (50.43, 30.55), "Подільський": (50.48, 30.43), "Святошинський": (50.46, 30.37),
              "Солом'янський": (50.43, 30.44), "Шевченківський": (50.46, 30.48)}


def _km(a, b) -> float:
    import math
    dy, dx = (a[0] - b[0]) * 111.2, (a[1] - b[1]) * 111.2 * math.cos(math.radians(a[0]))
    return (dx * dx + dy * dy) ** 0.5


# ---------- 🌐 Інтернет і звʼязок: доступність мереж провайдерів Києва й мобільних операторів (IODA + RIPEstat), зміни → сповіщення ----------
NET_PROV = [("Triolan", "triolan"), ("SunNet", "sunnet"), ("Київстар", "kyivstar"), ("Воля", "volia"), ("Ланет", "lanet"), ("Датагруп", "datagroup"),
            ("Укртелеком", "ukrtelecom"), ("Vodafone", "vodafone"), ("lifecell", "lifecell")]
NET_MSGS: list = []
NET_ASN_KNOWN = {"triolan": "13188", "kyivstar": "15895", "volia": "25229", "datagroup": "3326", "ukrtelecom": "6849", "vodafone": "21497", "lifecell": "34058", "lanet": "39608", "sunnet": "47889"}   # SunNet — AS47889 SUNNET LLC (sunnet.com.ua, Київ)


def _asn_find(st: dict, name: str, q: str):
    cache = st.setdefault("net_asn", {})
    if q in NET_ASN_KNOWN and (not cache.get(q) or cache[q][1] != "довідник" and cache[q][0] != NET_ASN_KNOWN[q]):
        cache[q] = [NET_ASN_KNOWN[q], "довідник"]     # перевірений довідник має пріоритет (і лікує закешоване «не знайдено»)
    if cache.get(q):
        return cache[q]
    asn = None
    try:
        d = http_json("https://stat.ripe.net/data/searchcomplete/data.json?resource=" + urllib.parse.quote(q))
        for cat in (d.get("data") or {}).get("categories") or []:
            if str(cat.get("category", "")).upper().startswith("ASN"):
                for s_ in cat.get("suggestions") or []:
                    desc = str(s_.get("description") or "")
                    if re.search(q, desc, re.I) and re.search(r"\bUA\b|Ukrain|Kyiv|Kiev", desc, re.I):
                        asn = [str(s_.get("value") or "").upper().replace("AS", ""), desc[:60]]; break
            if asn:
                break
    except Exception as e:
        print(f"RIPEstat {q}: {err_text(e)[:60]}")
        return None                                   # не кешуємо помилку
    if not asn and q in NET_ASN_KNOWN:               # запасний довідник відомих мереж (якщо пошук за назвою не спрацював)
        asn = [NET_ASN_KNOWN[q], "довідник"]
    cache[q] = asn
    return asn


def _ioda_ratio(asn: str):
    """Остання точка / медіана за 24 год для ping-slash24 і bgp (1.0 — норма)."""
    now_ = int(_time.time())
    base_u = f"https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/asn/{asn}?from={now_ - 86400}&until={now_}"
    series, errs = [], []
    try:                                              # спершу один запит на всі джерела
        d = http_json(base_u, timeout=12)
        series = [s_ for grp in (d.get("data") or []) for s_ in (grp if isinstance(grp, list) else [grp]) if isinstance(s_, dict)]
    except Exception as e:                            # 500 часто дає одне «зламане» джерело — пробуємо потрібні окремо
        errs.append(e)
        for ds_ in ("ping-slash24", "bgp"):
            try:
                d = http_json(base_u + f"&datasource={ds_}", timeout=10)
                series += [s_ for grp in (d.get("data") or []) for s_ in (grp if isinstance(grp, list) else [grp]) if isinstance(s_, dict)]
            except Exception as e2:
                errs.append(e2)
        if not series:
            raise errs[-1]
    out = {}
    for s_ in series:
        src, vals = s_.get("datasource"), [v for v in (s_.get("values") or []) if isinstance(v, (int, float))]
        if src in ("ping-slash24", "bgp") and len(vals) >= 6:
            base = sorted(vals[:-3])[len(vals[:-3]) // 2] or 0
            last = sum(vals[-3:]) / 3
            out[src] = round(last / base, 3) if base else None
    return out


def net_status(st: dict, now: datetime) -> None:
    if not WORKER_MODE or (st.get("net_at") and _time.time() - float(st.get("net_at")) < 870):
        return                                        # раз на ~15 хв
    st["net_at"] = _time.time()
    if st.get("net_pause", 0) > _time.time():
        return                                        # IODA нещодавно не відповідала — не гальмуємо кожен запуск
    prev, rows, ioda_err = st.get("net_prev") or {}, [], ""
    import threading                                  # ⏱ 13.12: IODA відповідала по хвилині на провайдера → запуск вилітав за 10 хв.
    asns = {name: _asn_find(st, name, q) for name, q in NET_PROV}   #    Тепер усі паралельно і з загальним дедлайном 30 с.
    res: dict = {}

    def one(nm, asn):
        try:
            res[nm] = ("ok", _ioda_ratio(asn))
        except Exception as e_:
            res[nm] = ("err", e_)
    ths = [threading.Thread(target=one, args=(nm, a[0]), daemon=True) for nm, a in asns.items() if a]
    for t_ in ths:
        t_.start()
    dl_ = _time.time() + 30
    for t_ in ths:
        t_.join(max(0.1, dl_ - _time.time()))
    late = [nm for nm, a in asns.items() if a and nm not in res]
    if late:
        st["net_pause"] = _time.time() + 1800
        print(f"Мережі: IODA не встигла за 30 с ({len(late)} з {len(ths)}) — наступна спроба через 30 хв")
    for name, q in NET_PROV:
        a = asns.get(name)
        if not a:
            rows.append({"n": name, "st": "?", "note": "не знайдено в реєстрі"}); continue
        try:
            kind, val = res.get(name) or ("err", TimeoutError("IODA не відповіла за 30 с"))
            if kind == "err":
                raise val
            r = val
        except Exception as e:
            code = getattr(e, "code", None)
            clean = re.sub(r"<[^>]*>|\s+", " ", err_text(e)).strip()[:40]
            note = f"IODA тимчасово не відповідає ({code})" if code and int(code) >= 500 else "IODA: " + clean
            lg = (st.get("net_good") or {}).get(name)       # останній успішний стан — показуємо з часом
            rows.append({"n": name, "asn": a[0], "st": lg["st"] if lg else "?", "note": note + (f" · останні дані {lg['at']}: {'✅ норма' if lg['st'] == 'ok' else '🟡 погіршення' if lg['st'] == 'warn' else '🔴 збій'}" if lg else ""), "stale": 1})
            ioda_err = note; continue
        p_, b_ = r.get("ping-slash24"), r.get("bgp")
        stt = "?" if p_ is None and b_ is None else "down" if (p_ is not None and p_ < 0.6) or (b_ is not None and b_ < 0.8) else "warn" if (p_ is not None and p_ < 0.85) else "ok"
        rows.append({"n": name, "asn": a[0], "st": stt, "ping": p_, "bgp": b_})
        if stt != "?":
            st.setdefault("net_good", {})[name] = {"st": stt, "at": now.strftime("%d.%m %H:%M")}
        was = prev.get(name)                          # (сповіщення лише за свіжими даними — застарілі рядки сюди не доходять)
        if was in ("ok", "warn", "down") and stt in ("ok", "warn", "down") and was != stt and (stt == "down" or was == "down"):
            NET_MSGS.append((name, f"{'🔴 <b>' + esc(name) + ': масовий збій мережі</b>' if stt == 'down' else '🟢 <b>' + esc(name) + ': мережа відновилась</b>'}"
                                   f" · доступність {round((p_ or b_ or 0) * 100)}% від звичайної\n<i>Дані IODA (моніторинг мереж), оновлення ~15 хв.</i>"))
        prev[name] = stt
    st["net_prev"] = prev
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=net.json", {"at": now.strftime("%d.%m %H:%M"), "rows": rows})
    except Exception as e:
        print(f"Мережі → бот: {err_text(e)[:60]}")
    if ioda_err:
        print(f"Мережі: {ioda_err} — показано останній успішний стан; повтор через ~{30 if st.get('net_pause', 0) > _time.time() else 15} хв")
    print("Мережі: " + ", ".join(f"{r['n']} {r['st']}" + (f" (AS{r['asn']})" if r.get("asn") else "") for r in rows))


SB_DOC: dict = {}


def sched_next_line(group: str, now: datetime) -> str:
    """📅 Орієнтир за графіком ДТЕК для черги: коли наступне вимкнення або коли має зʼявитись світло."""
    sch = ((SB_DOC.get("schedules") or {}).get(group) or {}) if group else {}
    ivs = []
    for iv in sch.get("intervals", []):
        if iv.get("origin") == "fact" and iv.get("kind") == "off":
            try:
                a, b = datetime.fromisoformat(iv["start"]).astimezone(TZ), datetime.fromisoformat(iv["end"]).astimezone(TZ)
                if b > now:
                    ivs.append([a, b])
            except Exception:
                pass
    if not group or not sch:
        return ""
    ivs.sort()
    merged = []
    for a, b in ivs:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    t = lambda d: ("завтра " if d.date() > now.date() else "") + d.strftime("%H:%M")
    cur = next((x for x in merged if x[0] <= now < x[1]), None)
    if cur:
        return f"📅 За графіком (черга {esc(group)}): світло має бути з <b>{t(cur[1])}</b>"
    nx = next((x for x in merged if x[0] > now), None)
    return f"📅 За графіком (черга {esc(group)}): наступне вимкнення <b>{t(nx[0])}–{nx[1].strftime('%H:%M') if nx[1].date() == nx[0].date() or nx[1].strftime('%H:%M') == '00:00' else t(nx[1])}</b>" if nx else f"📅 За графіком (черга {esc(group)}): відключень найближчим часом не заплановано"


def sb_group_infer(now: datetime, pts: list) -> int:
    """👥 Черга будинку за поведінкою: у «показові» моменти (за графіком одні черги без світла, інші — зі світлом)
    рахуємо, з якою чергою збігається стан будинку. Достатньо збігів (≥24 моменти, ≥85%, відрив) → черга визначена."""
    try:
        doc = http_json(DTEK_URL)
    except Exception as e:
        print(f"Черги за поведінкою: графіки недоступні ({err_text(e)[:40]})"); return 0
    SB_DOC.clear(); SB_DOC.update(doc)
    off_now = {}
    for g, sch in (doc.get("schedules") or {}).items():
        off = False
        for iv in sch.get("intervals", []):
            if iv.get("origin") == "fact" and iv.get("kind") == "off":
                try:
                    if datetime.fromisoformat(iv["start"]).astimezone(TZ) <= now < datetime.fromisoformat(iv["end"]).astimezone(TZ):
                        off = True; break
                except Exception:
                    pass
        off_now[g] = off
    groups = sorted(off_now)
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=sb_groups.json") or {}
    except Exception:
        db = {}
    if db.get("groups") != groups:
        db = {"groups": groups, "h": {}}             # набір черг змінився — рахуємо заново
    informative = 0 < sum(off_now.values()) < len(groups)
    kyiv = [p for p in pts if p.get("d")]
    if informative:
        for p in kyiv:
            k = f'{p["la"]},{p["lo"]}'
            h = db["h"].setdefault(k, [0, 0, [0] * len(groups)])   # [моментів, з них без світла, збіги по чергах]
            h[0] += 1; h[1] += 0 if p["on"] else 1
            hoff = not p["on"]
            for i, g in enumerate(groups):
                if off_now[g] == hoff:
                    h[2][i] += 1
    found = 0
    for p in kyiv:
        h = db["h"].get(f'{p["la"]},{p["lo"]}')
        if not h or p.get("g") or h[0] < 24 or h[1] < 4:
            continue
        order = sorted(range(len(groups)), key=lambda i: -h[2][i])
        best, second = h[2][order[0]], (h[2][order[1]] if len(order) > 1 else 0)
        if best / h[0] >= 0.85 and best - second >= 0.1 * h[0]:
            p["g"] = groups[order[0]]; p["gi"] = True; found += 1
    if informative:
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_groups.json", db)
        except Exception as e:
            print(f"Черги за поведінкою → бот: {err_text(e)[:60]}")
    print(f"Черги за поведінкою: {'показовий момент' if informative else 'не показовий момент'} · будинків із визначеною чергою {found} з {len(kyiv)}")
    return found


def sb_hist_update(pts: list) -> None:
    """🗺 Історія будинків: останні 5 відключень (початок, кінець) — за часом зміни статусу з мапи СвітлоБота."""
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=sb_hist.json") or {}
    except Exception:
        db = {}
    db = {k: v for k, v in db.items() if isinstance(v, dict)}
    changed = 0
    for p in pts:
        k = f'{p["la"]:.5f},{p["lo"]:.5f}'
        on, since = 1 if p["on"] else 0, str(p.get("s") or "")[:16]
        h = db.get(k)
        if h is None:
            db[k] = {"s": on, "t": since, "h": []}; continue
        if h.get("s") == on:
            continue
        if on == 1 and h.get("s") == 0 and h.get("t"):   # світло повернулось → закриваємо відключення
            h["h"] = ([[h["t"], since]] + (h.get("h") or []))[:5]
        h["s"], h["t"] = on, since
        changed += 1
    if changed or len(db) > 0:
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_hist.json", db)
        except Exception as e:
            print(f"Історія будинків → бот: {err_text(e)[:60]}")
    print(f"Історія будинків: змін статусу {changed}, будинків {len(db)}")


SB_STATS = Path("sb_stats.json")


def sb_stats_update(st: dict, now: datetime, pts: list) -> None:
    """📈 Фактична статистика: щодобові суми «частка будинків без світла × хвилини» для Києва, районів і черг (історія до 100 днів)."""
    try:
        db = json.loads(SB_STATS.read_text("utf-8"))
    except Exception:
        db = {}
    last = float(db.get("_t") or 0)
    dt = min(15.0, (_time.time() - last) / 60) if last else 5.0   # хвилини з попереднього знімка (прогалини — не більше 15 хв)
    db["_t"] = _time.time()
    day = db.setdefault("days", {}).setdefault(now.strftime("%Y-%m-%d"), {})
    groups: dict = {}
    for p in pts:
        keys = (["kyiv", "d:" + p["d"]] if p.get("d") else []) + (["g:" + p["g"]] if p.get("g") else [])
        for k in keys:
            groups.setdefault(k, [0, 0])[0 if p["on"] else 1] += 1
    gd = db.setdefault("gd", {})                       # черга → район (де більшість її будинків)
    cnt: dict = {}
    for p in pts:
        if p.get("g") and p.get("d"):
            cnt.setdefault(p["g"], {}).setdefault(p["d"], 0); cnt[p["g"]][p["d"]] += 1
    for g, dd in cnt.items():
        gd[g] = max(dd, key=dd.get)
    for k, (on, off) in groups.items():
        if on + off < 3:
            continue
        v = day.setdefault(k, [0.0, 0.0])
        v[0] = round(v[0] + dt * off / (on + off), 2); v[1] = round(v[1] + dt, 2)   # хвилини «без світла» (зважено) і покриті хвилини
    keep = sorted(db["days"])[-100:]
    db["days"] = {k: db["days"][k] for k in keep}
    SB_STATS.write_text(json.dumps(db, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_stats.json", db)
    except Exception as e:
        print(f"Статистика світла → бот: {err_text(e)[:60]}")


def sb_alerts(st: dict, now: datetime, pts: list) -> None:
    """🧠 Масові зміни поруч із людиною (радіус з профілю, типово 1 км): зникло/дали світло, «схоже на аварію»."""
    prof, subs = st.get("prof_ex") or {}, st.get("subs_ex") or {}
    prev = st.get("sbm_near") or {}
    nxt = {}
    for cid, p in prof.items():
        if not p.get("sba", cid in FAMILY) or (cid not in FAMILY and "svitlo" not in (subs.get(cid) or [])):
            continue
        wl = p.get("wloc") or []                       # точка: «Світло поруч» → локація погоди → координати основних (секрети LAT/LON)
        la = p.get("sbla") or (wl[1] if len(wl) > 2 else None) or (LAT if cid in FAMILY else None)
        lo = p.get("sblo") or (wl[2] if len(wl) > 2 else None) or (LON if cid in FAMILY else None)
        if not la:
            continue
        r = float(p.get("sbr") or 1.0)
        if cid not in FAMILY:                         # 🏠 «ваш будинок»: найближча точка мапи до 300 м — світло зникло / зʼявилося
            hd = min(((_km((x["la"], x["lo"]), (float(la), float(lo))), x) for x in pts), key=lambda t: t[0], default=(99, None))
            if hd[1] is not None and hd[0] <= 0.3:
                hk, hon = f'{hd[1]["la"]},{hd[1]["lo"]}', hd[1]["on"]
                ph = (st.get("sbm_home") or {}).get(cid) or {}
                if ph.get("k") == hk and ph.get("on") is not None and ph["on"] != hon:
                    dur = ""
                    try:
                        mins = int((_time.time() - float(ph.get("t") or _time.time())) / 60)
                        dur = f" · {'було відсутнє' if hon else 'було'} ~{mins // 60} год {mins % 60} хв" if mins >= 10 else ""
                    except Exception:
                        pass
                    nl_ = sched_next_line(str(p.get("group") or ""), now)
                    SB_ALERT_MSGS.append((cid, f"{'🟢 <b>Світло зʼявилося</b>' if hon else '🔴 <b>Світло зникло</b>'} у будинку поруч з вами{dur}\n🏠 {esc(re.sub(r'^.*?->\s*', '', hd[1]['n'])[:60])}\n"
                                               + (f"{nl_}\n" if nl_ else "") + "<i>За даними мапи СвітлоБотів (затримка 3–7 хв).</i>"))
                st.setdefault("sbm_home", {})[cid] = {"k": hk, "on": hon, "t": _time.time() if ph.get("on") != hon or ph.get("k") != hk else ph.get("t", _time.time())}
        near = [x for x in pts if _km((x["la"], x["lo"]), (float(la), float(lo))) <= r]
        if len(near) < 5:
            continue
        pc = round(100 * sum(1 for x in near if x["on"]) / len(near)); nxt[cid] = [pc, (prev.get(cid) or [pc, 0])[1]]
        was = (prev.get(cid) or [None])[0]
        if was is None:
            continue
        msg = ""
        if was - pc >= 40 and pc <= 40:
            msg = f"⚠️ <b>Масово зникло світло поруч</b>: зараз є лише у {pc}% будинків у радіусі {r:g} км (було {was}%)."
        elif pc - was >= 40 and pc >= 60:
            msg = f"🔌 <b>Поруч дали світло</b>: вже у {pc}% будинків у радіусі {r:g} км (було {was}%) — у вас, імовірно, теж скоро."
        if msg and _time.time() - float(nxt[cid][1] or 0) > 1800:   # не частіше ніж раз на 30 хв
            nxt[cid][1] = _time.time()
            nl_ = sched_next_line(str(p.get("group") or (GROUP if cid in FAMILY else "")), now)
            SB_ALERT_MSGS.append((cid, msg + (f"\n{nl_}" if nl_ else "") + "\n<i>За даними мапи СвітлоБотів · оновлення ~раз на 5 хв.</i>"))
    st["sbm_near"] = nxt
    gprev, gnow = st.get("sbm_grp") or {}, {}            # 👥 «ваша черга»: світло зникло / зʼявилось у більшості будинків черги
    for x in pts:
        if x.get("g"):
            gnow.setdefault(x["g"], [0, 0])[0 if x["on"] else 1] += 1
    gpct = {g: round(100 * a / (a + b)) for g, (a, b) in gnow.items() if a + b >= 5}
    for g, pc in gpct.items():
        was = gprev.get(g)
        if was is None or abs(pc - was) < 40 or (pc > 40 and was > 40 and pc < 60 and was < 60):
            continue
        txt = (f"{'🟢' if pc > was else '🔴'} <b>Черга {esc(g)}: світло {'зʼявилося' if pc > was else 'зникло'}</b> у більшості будинків — зараз є у {pc}% (було {was}%)\n"
               "<i>За даними мапи СвітлоБотів.</i>")
        nl_ = sched_next_line(g, now)
        for cid, p in prof.items():
            if str(p.get("group") or "") == g and p.get("city") != "vin" and p.get("sba", cid in FAMILY) and (cid in FAMILY or "svitlo" in (subs.get(cid) or [])):
                SB_ALERT_MSGS.append((cid, txt.replace("\n<i>За даними", (f"\n{nl_}" if nl_ else "") + "\n<i>За даними", 1)))
    st["sbm_grp"] = {**gprev, **gpct}


SB_ALERT_MSGS: list = []
FAMILY: list = []


def sb_map(st: dict, now: datetime) -> None:
    if not WORKER_MODE or (st.get("sbm_at") and _time.time() - float(st.get("sbm_at")) < 270):
        return                                        # раз на ~5 хв — частіше сервер мапи не оновлюється (кеш ~5 хв)
    st["sbm_at"] = _time.time()
    pts, raw_n, stat = [], 0, {}
    off_t = float(st.get("sbm_off") or 0)            # ⛔ СвітлоБот закрив автоматичний доступ (401/403) — не обходимо; перевіряємо раз на 7 днів одним запитом
    if off_t and _time.time() - off_t < 7 * 86400:
        if not st.get("sbm_off_pushed"):
            try:
                http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_map.json", {"at": now.strftime("%d.%m %H:%M"), "off": 1, "n": 0, "pts": []})
                st["sbm_off_pushed"] = 1
            except Exception as e:
                print(f"Мапа світла → бот: {err_text(e)[:60]}")
        return
    try:
        req = urllib.request.Request("https://api.svitlobot.in.ua/website/getChannelsForMap", headers={"User-Agent": "svitlo-bot (Telegram)", "Referer": "https://svitlobot.in.ua/maps"})
        txt = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        recs = [r.strip() for r in re.split(r";&&&;\s+(?=-?\d+;&&&;)", txt) if r.strip()]
        raw_n = len(recs)
        for r in recs:
            f = [x.strip() for x in r.split(";&&&;")]
            if len(f) < 9:
                continue
            try:
                lat, lng = float(f[6]), float(f[7])
            except ValueError:
                continue
            if not (49.9 <= lat <= 51.2 and 29.4 <= lng <= 31.9):   # Київ і область (з запасом)
                continue
            stat[f"f1={f[1]}"] = stat.get(f"f1={f[1]}", 0) + 1; stat[f"f8={f[8]}"] = stat.get(f"f8={f[8]}", 0) + 1
            grp = next((x for x in f[8:] if re.fullmatch(r"\d{1,2}\.\d", x or "")), "")   # група (черга), якщо мапа її віддає
            pts.append({"n": f[3][:70], "la": round(lat, 5), "lo": round(lng, 5), "on": f[1] == "1", "s": f[2][:16], "g": grp, "f": f[:14], "src": "sb"})
        print(f"Мапа СвітлоБотів: записів {raw_n}, у Києві й області {len(pts)}"
              + (f" · ⚠️ мало! початок відповіді: {txt[:220]!r}" if len(pts) < 30 else ""))
        if raw_n and st.get("sbm_off"):
            st.pop("sbm_off", None); st.pop("sbm_off_pushed", None); print("Мапа СвітлоБотів: доступ знову відкрито ✅")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):                      # власник мапи закрив автоматичний доступ — поважаємо, не обходимо
            st["sbm_off"] = _time.time(); st.pop("sbm_off_pushed", None)
            print(f"Мапа СвітлоБотів: {e.code} — власник закрив автоматичний доступ. Збір вимкнено (повторна перевірка через 7 днів); у боті — посилання на svitlobot.in.ua/maps")
            try:
                http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_map.json", {"at": now.strftime("%d.%m %H:%M"), "off": 1, "n": 0, "pts": []})
                st["sbm_off_pushed"] = 1
            except Exception:
                pass
            return
        print(f"Мапа СвітлоБотів: {err_text(e)[:80]}")
    except Exception as e:
        print(f"Мапа СвітлоБотів: {err_text(e)[:80]}")
    try:                                              # 🕐 час зміни статусу: якщо мапа пише київський час із позначкою UTC — виправляємо (свіжі зміни «в майбутньому»)
        ts_ = []
        for p in pts:
            try:
                ts_.append(datetime.fromisoformat(str(p["s"]).replace("Z", "+00:00") if len(str(p["s"])) > 16 else str(p["s"]) + "+00:00"))
            except Exception:
                pass
        ahead = (max(ts_) - datetime.now(timezone.utc)).total_seconds() / 3600 if ts_ else 0
        if 0.8 <= ahead <= 3.3:                       # свіжі зміни «в майбутньому» → час у даних київський із позначкою UTC
            st["sbm_tshift_k"] = -1                   # «київський час» — зсув беремо поточний (зимовий +2 / літній +3)
        elif ts_ and ahead > -0.25 and ahead < 0.8 and sorted(ts_)[-1] > datetime.now(timezone.utc) - timedelta(minutes=15):
            st["sbm_tshift_k"] = 0                    # свіжа зміна збігається з UTC — поправка не потрібна
        shift = int(st.get("sbm_tshift_k") or 0)      # запамʼятована поправка (діє й тоді, коли свіжих змін немає)
        if shift:                                     # київський час: зсув за поточним часовим поясом Києва (перехід на зимовий/літній — автоматично)
            shift = int(datetime.now(TZ).utcoffset().total_seconds() // 3600)
        st["sbm_tshift"] = shift
        if shift:
            for p in pts:
                try:
                    d_ = datetime.fromisoformat(str(p["s"])[:16] + "+00:00") - timedelta(hours=shift)
                    p["s"] = d_.strftime("%Y-%m-%dT%H:%M")
                except Exception:
                    pass
    except Exception as e:
        print(f"Мапа світла (час): {err_text(e)[:60]}")
    if st.get("sbm_tshift"):
        print(f"Мапа світла: час у даних зсунутий на {st['sbm_tshift']} год — виправлено")
    try:                                              # 2-е джерело: lights-monitor.com
        for m in http_json("https://lights-monitor.com/api/monitors") or []:
            la, lo = float(m.get("lat") or 0), float(m.get("lng") or 0)
            if 49.9 <= la <= 51.2 and 29.4 <= lo <= 31.9:
                pts.append({"n": str(m.get("address") or m.get("name") or "")[:70], "la": round(la, 5), "lo": round(lo, 5), "on": bool(m.get("is_online")), "s": str(m.get("status_since") or "")[:16], "src": "lm"})
    except Exception as e:
        print(f"lights-monitor: {err_text(e)[:60]}")
    if not pts:
        return
    kyiv_c = (50.45, 30.52)
    distr, obl = {}, {}
    for p in pts:
        if _km((p["la"], p["lo"]), kyiv_c) <= 17 and re.search(r"Ки[їє]в|Kyiv|Киев", p["n"], re.I) or _km((p["la"], p["lo"]), kyiv_c) <= 12:
            d = min(KYIV_DISTR, key=lambda k: _km((p["la"], p["lo"]), KYIV_DISTR[k]))
            p["d"] = d; distr.setdefault(d, [0, 0])[0 if p["on"] else 1] += 1
        else:
            city = re.split(r"\s*->\s*|,", p["n"])[0].strip()[:30] or "інше"
            p["c"] = city; obl.setdefault(city, [0, 0])[0 if p["on"] else 1] += 1
    try:
        sb_group_infer(now, pts)                      # 👥 черги будинків за поведінкою (якщо мапа їх не віддає)
    except Exception as e:
        print(f"Черги за поведінкою: {err_text(e)[:80]}")
    kyiv_pts = [p for p in pts if p.get("d")]
    pct = round(100 * sum(1 for p in kyiv_pts if p["on"]) / max(1, len(kyiv_pts)))
    hist = (st.get("sbm_hist") or [])[-143:] + [[now.strftime("%H:%M"), pct]]   # 📈 % зі світлом у Києві за добу
    st["sbm_hist"] = hist
    try:
        sb_hist_update(pts)                           # 🗺 історія відключень будинків (останні 5)
    except Exception as e:
        print(f"Історія будинків: {err_text(e)[:80]}")
    try:
        sb_stats_update(st, now, pts)                 # 📈 фактична статистика (доба/тиждень/місяць/3 міс)
    except Exception as e:
        print(f"Статистика світла: {err_text(e)[:80]}")
    try:
        sb_alerts(st, now, pts)                       # 🧠 розумні сповіщення
    except Exception as e:
        print(f"Мапа світла (сповіщення): {err_text(e)[:80]}")
    out = {"at": now.strftime("%d.%m %H:%M"), "n": len(pts), "raw": raw_n, "stat": stat, "hist": hist, "kpct": pct, "tshift": st.get("sbm_tshift", 0),
           "distr": distr, "obl": dict(sorted(obl.items(), key=lambda kv: -sum(kv[1]))[:25]),
           "pts": [[p["la"], p["lo"], 1 if p["on"] else 0, p["n"], p["s"], p.get("g", ""), 1 if p.get("gi") else 0] for p in pts], "sample": next((p["f"] for p in pts if p.get("f")), None)}
    try:                                              # 🧪 усі поля запису мапи для будинку основних — щоб побачити, чи є там черга
        hp = (st.get("prof_ex") or {}).get(FAMILY[0] if FAMILY else "", {}) if FAMILY else {}
        hla, hlo = float(hp.get("sbla") or LAT), float(hp.get("sblo") or LON)
        near_ = min((p for p in pts if p.get("f")), key=lambda p: _km((p["la"], p["lo"]), (hla, hlo)))
        out["home_raw"] = {"km": round(_km((near_["la"], near_["lo"]), (hla, hlo)), 2), "f": near_["f"]}
        out["groups_n"] = sum(1 for p in pts if p.get("g")); out["groups_inf"] = sum(1 for p in pts if p.get("gi"))
    except Exception:
        pass
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sb_map.json", out)
    except Exception as e:
        print(f"Мапа світла → бот: {err_text(e)[:60]}")
    on = sum(1 for p in pts if p["on"])
    print(f"Мапа світла: точок {len(pts)} (Київ+обл.; усього на мапі {raw_n}) · зі світлом {on} ({on * 100 // max(1, len(pts))}%) · поля {stat}")


def en_live_fill(st: dict, now: datetime) -> None:
    if not WORKER_MODE or not GEMINI_KEY or st.get("live_day") == now.date().isoformat():
        return
    try:
        data = json.loads(LIVE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    added = 0
    for cat, desc in LIVE_DESC.items():
        have = data.get(cat, [])
        if len(have) >= 200:
            continue
        raw = gemini(f"Give 20 {desc}. Exclude these: {'; '.join(x[0] for x in have[-150:])}. For each: the phrase, its meaning in Ukrainian (short), "
                     "the literal-translation trap in Ukrainian if a word-by-word translation would mislead (else empty), and a short natural English example. "
                     'Return JSON {"items":[{"en":...,"uk":...,"trap":...,"ex":...}]}', json_mode=True, relaxed=True, max_tokens=4000)
        try:
            items = json.loads(raw or "{}").get("items", [])
        except Exception:
            items = []
        seen = {x[0].lower() for x in have}
        for x in items:
            en_ = str(x.get("en") or "").strip()
            if en_ and x.get("uk") and en_.lower() not in seen and len(en_) < 70:
                have.append([en_, str(x["uk"])[:120], str(x.get("trap") or "")[:80], str(x.get("ex") or "")[:140]]); seen.add(en_.lower()); added += 1
        data[cat] = have[:200]
    LIVE_FILE.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    if added:
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=en_live.json", data)
        except Exception as e:
            print(f"Живий English → бот: {err_text(e)[:60]}")
    st["live_day"] = now.date().isoformat()
    print(f"Живий English: +{added} фраз · " + ", ".join(f"{k} {len(v)}" for k, v in data.items()))


def recipes_refresh(st: dict, now: datetime) -> None:
    """Поступово: щомісяця +рецепти; переклад і адаптація до українських продуктів (ШІ, з позначкою); українські страви — КБЖВ за таблицею CoFID."""
    if not WORKER_MODE:
        return
    try:
        db_ = json.loads(RECIPES_FILE.read_text("utf-8"))
    except Exception:
        db_ = {"items": [], "month": ""}
    items, mon = db_["items"], f"{now:%Y-%m}"
    if db_.get("month") == mon and len(items) >= RC_TARGET and not st.get("rc_force"):
        return
    have = {x.get("src", {}).get("u") for x in items}
    new = []
    per_ = 4 if len(items) < RC_TARGET else 2
    for meal, url in RC_BBC:                          # 👩‍⚕️ перевірені рецепти (по кілька з кожної збірки за запуск)
        new += rc_bbc(meal, url, have | {x.get("src", {}).get("u") for x in new}, per_)
        if len(new) >= 24:
            break
    ru_new = rc_ru(have | {x.get("src", {}).get("u") for x in new}, 8 if len(items) < RC_TARGET else 4)
    for x in ru_new:
        x["meal"] = "lunch"                               # прийом їжі визначить ШІ нижче
    new += ru_new
    if new:                                           # переклад, адаптація до українських магазинів, спрощення кроків
        raw = gemini("Ти дієтолог-кулінар. Переклади рецепти українською й адаптуй до продуктів, що є в українських супермаркетах (рідкісне замінюй на доступне й познач «(заміна: …)»). "
                     "Кроки — коротко й просто, 3–7 пунктів. Кількості — у грамах/шт. Не змінюй КБЖВ і час. Поверни JSON-масив об'єктів у тому ж порядку: "
                     "{\"t\": назва, \"ing\": [рядки], \"steps\": [рядки], \"tags\": [з: protein, veg, quick, budget], \"meal\": breakfast|lunch|dinner|snack, "
                     "\"ok\": true/false — чи можна все купити в звичайному АТБ або Сільпо без пошуків (false, якщо потрібні рідкісні продукти навіть після заміни)}.\n\n"
                     + json.dumps([{"name": x["orig"], "ing": x["ing"][:20], "steps": x["steps"][:10], "time": x["time"]} for x in new], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=12000)
        try:
            for x, y in zip(new, json.loads(raw or "[]")):
                if y.get("ok") is False:
                    continue                              # недоступні в Україні продукти — пропускаємо
                x.update({"t": y.get("t") or x["orig"], "ing": y.get("ing") or x["ing"], "steps": y.get("steps") or x["steps"], "tags": y.get("tags") or []})
                if x["id"].startswith("r") and y.get("meal") in RC_MEALS:
                    x["meal"] = y["meal"]
                if x["time"] <= 20 and "quick" not in x["tags"]:
                    x["tags"].append("quick")
                items.append(x)
        except Exception as e:
            print(f"ПП-страви (переклад): {err_text(e)[:60]}")
    ua_n = sum(1 for x in items if x["id"].startswith("u"))
    if ua_n < 150:                                     # 🇺🇦 українські страви за принципами МОЗ — КБЖВ рахуємо самі за CoFID
        try:
            cof = {r[0]: r for r in json.loads(Path("cofid.json").read_text("utf-8")).get("items", [])}
        except Exception:
            cof = {}
        cof_low = {k.lower(): v for k, v in cof.items()}
        meal = list(RC_MEALS)[ua_n % 4]
        raw = gemini(f"Склади 12 різних простих корисних страв української кухні для прийому їжі «{RC_MEALS[meal]}» за принципами «Здорова тарілка» МОЗ України: "
                     "більше овочів і цільних круп, нежирний білок, мало олії й цукру, до 30 хв, до 8 інгредієнтів, лише звичайні продукти, які завжди є в АТБ чи Сільпо "
                     "(жодних рідкісних спецій, соусів чи екзотики), бюджетно, без складної техніки (каструля, сковорода, духовка), 1 порція до 550 ккал. "
                     "ЗБАЛАНСОВАНО: енергія порції приблизно білки 30% · жири 30% · вуглеводи 40%, не менше 20 г білка на порцію; частіше мʼясо, птиця, риба, яйця, кисломолочний сир, бобові; "
                     "уникай страв, де майже все — вуглеводи. Назви en — ТОЧНО як у таблиці CoFID (наприклад «Eggs, chicken, whole, raw», «Chicken, breast, grilled», «Buckwheat, raw», «Cottage cheese, plain»). "
                     "Уникай повторів: " + ", ".join(x["t"] for x in items if x["meal"] == meal)[:1500] + ". "
                     "Для кожного інгредієнта дай відповідник із британської таблиці CoFID англійською (поле en, напр. «Buckwheat, boiled»). "
                     "JSON-масив: {\"t\": назва, \"en\": коротка назва страви англійською (для пошуку фото), \"time\": хв, \"serv\": порцій, \"ing\": [{\"name\": укр, \"g\": грами, \"en\": CoFID}], \"steps\": [3–6 коротких кроків], \"tags\": [protein, veg, quick, budget]}.",
                     json_mode=True, relaxed=True, max_tokens=9000)
        try:
            for y in json.loads(raw or "[]"):
                tot, ok, ib = {"kcal": 0, "p": 0, "f": 0, "c": 0}, 0, []
                for g in y.get("ing", []):
                    r = cof_low.get(str(g.get("en") or "").strip().lower())   # лише точний збіг із таблицею CoFID (без «схожих» — звідси були помилки)
                    gg = float(g.get("g") or 0)
                    if r and r[1] is not None:
                        ok += 1
                        for k_, i_ in (("kcal", 1), ("p", 2), ("f", 3), ("c", 4)):
                            tot[k_] += (r[i_] or 0) * gg / 100
                        ib.append([g.get("name", ""), gg] + [round((r[i_] or 0) * gg / 100, 1) for i_ in (1, 2, 3, 4)])
                serv = max(1, int(y.get("serv") or 1))
                if not y.get("ing") or ok < len(y["ing"]) * 0.6:
                    continue                          # КБЖВ не можна надійно порахувати — не додаємо
                items.append({"id": "u" + hashlib.md5(y["t"].encode()).hexdigest()[:8], "meal": meal, "t": y["t"], "en": str(y.get("en") or "")[:60], "time": int(y.get("time") or 25), "serv": serv,
                              "ing": [f"{g['name']} — {g.get('g')} г" for g in y["ing"]], "steps": y.get("steps", []), "tags": y.get("tags", []),
                              **{k_: round(v_ / serv, 1) for k_, v_ in tot.items()}, "ib": ib, "pw": round(sum(float(g.get("g") or 0) for g in y.get("ing", [])) / serv), "img": "", "src": {"n": "Здорова тарілка МОЗ України (принципи)", "u": "https://moz.gov.ua/"},
                              "badge": "🇺🇦 за принципами МОЗ · КБЖВ за таблицею CoFID", "grp": "our"})
        except Exception as e:
            print(f"ПП-страви (українські): {err_text(e)[:60]}")
    try:
        cof2 = {r[0]: r for r in json.loads(Path("cofid.json").read_text("utf-8")).get("items", [])}
    except Exception:
        cof2 = {}
    need_ib = []                                      # точність понад усе: розбір інгредієнтів — лише для страв, де грами відомі точно (наші, CoFID)
    for chunk in [need_ib[i:i + 10] for i in range(0, len(need_ib), 10)]:
        if not budget_ok(60):
            break
        try:                                          # 🔎 КБЖВ інгредієнтів: продукт + грами (ложки, шт → грами) + відповідник у CoFID
            raw = gemini("Для кожного рецепта розбери інгредієнти: name (українською, коротко), g (грами на ВЕСЬ рецепт; шт/ложки/склянки переведи в грами; «за смаком», сіль, спеції — 0), "
                         "en (найближча назва з британської таблиці CoFID англійською, напр. «Buckwheat, raw», «Chicken, breast, raw», «Olive oil»; порожньо, якщо незначне). "
                         "Поверни JSON-масив масивів у тому ж порядку рецептів: [[{name,g,en},…],…].\n\n"
                         + json.dumps([x.get("ing", [])[:18] for x in chunk], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=7000)
            res = json.loads(raw or "[]")
        except Exception as e:
            print(f"ПП-страви (КБЖВ інгредієнтів): {err_text(e)[:60]}"); break
        for x, lines in zip(chunk, res if isinstance(res, list) else []):
            ib = []
            for g in lines if isinstance(lines, list) else []:
                en, gg = str(g.get("en") or ""), float(g.get("g") or 0)
                r = cof2.get(en) or (next((v for k, v in cof2.items() if en and en.split(",")[0].lower() in k.lower()), None) if en else None)
                vals = [round((r[i_] or 0) * gg / 100, 1) for i_ in (1, 2, 3, 4)] if r and r[1] is not None else [0, 0, 0, 0]
                ib.append([str(g.get("name") or "")[:50], gg] + vals + ([] if r or not en else ["?"]))
            x["ib"] = ib
    noen = [x for x in items if not x.get("img") and not x.get("en") and not x.get("noimg")][:30]
    if noen:                                          # англійська назва для пошуку фото (для вже доданих страв)
        try:
            tr = json.loads(gemini("Коротка назва страви англійською для пошуку фото (2–4 слова). JSON-масив рядків у тому ж порядку.\n\n"
                                   + json.dumps([x["t"] for x in noen], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=1500) or "[]")
            for x, e in zip(noen, tr):
                x["en"] = str(e)[:60]
        except Exception:
            pass
    n_img = 0
    for x in items:                                   # 📷 реальне фото страви з відкритих баз (Wikimedia Commons, Openverse), назва файлу має відповідати страві
        if x.get("img") or x.get("noimg") or not x.get("en") or n_img >= 6 or _time.time() < WIKI_BLOCK["until"]:
            continue
        mw = [w for w in re.findall(r"[a-z]{4,}", x["en"].lower()) if w not in ("with", "baked", "fresh", "light", "healthy", "salad", "soup")][:2] or re.findall(r"[a-z]{4,}", x["en"].lower())[:1]
        im = commons_image(f"{x['en']} food", must=mw, must_all=len(mw) > 1) or openverse_image(f"{x['en']} dish", must=mw)
        n_img += 1
        if im and im.get("url"):
            x["img"], x["img_by"], x["img_lic"] = im["url"], im.get("by", ""), im.get("lic", "")
        else:
            x["noimg"] = 1                            # не знайшли відповідного — без фото (краще, ніж чуже)
    def _pw(x):
        try:
            return float(x.get("pw") or 0) or (sum(float(r[1] or 0) for r in x.get("ib") or []) / max(1, float(x.get("serv") or 1)) if str(x.get("id", "")).startswith("u") else 0)
        except Exception:
            return 0
    bad_ = [x for x in items if not (40 <= float(x.get("kcal") or 0) <= 900) or
            (_pw(x) > 0 and (float(x.get("p") or 0) + float(x.get("f") or 0) + float(x.get("c") or 0) > 0.6 * _pw(x) or float(x.get("c") or 0) > 0.6 * _pw(x))) or
            abs(float(x.get("p") or 0) * 4 + float(x.get("f") or 0) * 9 + float(x.get("c") or 0) * 4 - float(x.get("kcal") or 0)) > max(150, float(x.get("kcal") or 0) * 0.45)]
    if bad_:                                          # прибираємо страви з неправдоподібним КБЖВ (наприклад, ккал на все блюдо замість порції)
        print(f"ПП-страви: прибрано з неправдоподібним КБЖВ — {len(bad_)}: {[x.get('t') for x in bad_][:5]}")
        items = [x for x in items if x not in bad_]
    for x in items:                                   # групи: 🇺🇦🇷🇺 «наша кухня» (u*, r*) і 🌍 «світові» (b*)
        x.setdefault("grp", "world" if x["id"].startswith("b") else "our")
    seen_ = set(); db_["items"] = [x for x in items if not (x["id"] in seen_ or seen_.add(x["id"]))]
    if len(db_["items"]) >= RC_TARGET:
        db_["month"] = mon; st["rc_force"] = False
    st["rc_need"] = len(db_["items"]) < RC_TARGET or sum(1 for x in db_["items"] if x.get("grp") == "our") < 150   # ще й розбір інгредієнтів          # поки база мала — ПП-страви першими в черзі
    RECIPES_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "recipes.json", "json": {"items": [{k: v for k, v in x.items() if k not in ("orig",)} for x in db_["items"]]}})
    except Exception as e:
        print(f"ПП-страви → Cloudflare: {err_text(e)[:60]}")
    print(f"ПП-страви: усього {len(db_['items'])} (🌍 {sum(1 for x in db_['items'] if x['id'].startswith('b'))}, 🇺🇦 {sum(1 for x in db_['items'] if x['id'].startswith('u'))}, 🇷🇺 {sum(1 for x in db_['items'] if x['id'].startswith('r'))}), нових за запуск {len(new)}")
    mark_upd(st, "🥗 ПП-страви", True)


# ---------- 🎾 Теніс (Хобі, лише адмін): календар українок (BTU, оновлює Claude у tennis_cal.json), матчі й рейтинги — ESPN ----------
TN_CAL_FILE = Path("tennis_cal.json")
TN_UA = {"Svitolina": "Еліна Світоліна", "Kostyuk": "Марта Костюк", "Snigur": "Дарія Снігур", "Starodubtseva": "Юлія Стародубцева",
         "Kalinina": "Ангеліна Калініна", "Oliynykova": "Олександра Олійникова", "Yastremska": "Даяна Ястремська", "Podrez": "Вероніка Подрез",
         "Soboleva": "Анастасія Соболєва", "Zavatska": "Катаріна Завацька", "Kotliar": "Єлизавета Котляр", "Yesypchuk": "Дар’я Єсипчук",
         "Firman": "Анастасія Фірман", "Lopatetska": "Дарія Лопатецька", "Tsurenko": "Леся Цуренко", "Baindl": "Катерина Байндль",
         "Lazarenko": "Лазаренко", "Sagdieva": "Аніта Сагдієва", "Sushkova": "Антоніна Сушкова", "Sklyar": "Поліна Скляр", "Dyatlova": "Катерина Дятлова",
         "Rakhimova": "", "Sachko": "Віталій Сачко", "Kravchenko": "Микита Кравченко", "Marchenko": "Ілля Марченко", "Stakhovsky": "Сергій Стаховський"}
TN_LINKS = {"maincast": ("Maincast Sport / Maincast.tv", "https://maincast.tv/"), "megogo": ("Eurosport / HBO Max на MEGOGO", "https://megogo.net/ua/sport"),
            "kyivstar": ("Київстар ТБ. Спорт 1", "https://tv.kyivstar.ua/"), "itf": ("ITF World Tennis TV (платно, онлайн)", "https://www.itftennis.com/en/itf-world-tennis-tv/"),
            "wta": ("Розклад і рахунок — сайт WTA", "https://www.wtatennis.com/scores"), "espn": ("Live-рахунок — ESPN", "https://www.espn.com/tennis/scoreboard")}


def tn_name(n: str) -> str:
    for k, v in TN_UA.items():
        if k.lower() in (n or "").lower() and v:
            return v
    return n


def tn_bc(ev: str, major: bool, date_: str) -> list[str]:
    """Де дивитися в Україні за категорією турніру (ключі TN_LINKS); порожній — в Україні офіційної трансляції немає."""
    e = (ev or "").lower()
    if "australian open" in e or "roland" in e or "french open" in e:
        return ["megogo"]
    if "wimbledon" in e or "us open" in e:
        return []                                     # 2027: права в Україні ще не оголошені
    if " 125" in e or "itf" in e or e.startswith("w15") or e.startswith("w35") or e.startswith("w50") or e.startswith("w75") or e.startswith("w100"):
        return []
    return ["maincast"] if (date_ or "") >= "2027" else ["kyivstar"]


def tennis_build(st: dict, now: datetime) -> None:
    if not WORKER_MODE:
        return
    tn = st.setdefault("tn", {})
    soon = any(abs(float(u.get("ts") or 0) - _time.time()) < 6 * 3600 for u in tn.get("up") or [])
    if _time.time() - float(tn.get("t") or 0) < (1100 if soon else 3300):   # раз на годину; у день матчів наших — раз на 20 хв (результати)
        return
    tn["t"] = _time.time()
    try:
        cfg = {**TN_CFG0, **(http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=tennis_cfg.json") or {})}
    except Exception:
        cfg = {**TN_CFG0, **(tn.get("cfg") or {})}
    tn["cfg"] = cfg
    out = {"upd": now.strftime("%d.%m %H:%M"), "matches": [], "rk": {}, "links": {}}
    try:
        out["cal"] = json.loads(TN_CAL_FILE.read_text("utf-8"))
    except Exception:
        out["cal"] = None
    # ✅ посилання на трансляції — перевіряємо раз на день, у меню й сповіщеннях лише робочі
    lk = tn.setdefault("lk", {})
    if lk.get("d") != now.strftime("%Y-%m-%d"):
        ok_ = {}
        for k_, (nm_, url_) in TN_LINKS.items():
            try:
                _fetch_deadline(urllib.request.Request(url_, headers={"User-Agent": "Mozilla/5.0"}), 15)
                ok_[k_] = 1
            except Exception as e:
                code_ = getattr(e, "code", 0)
                ok_[k_] = 1 if code_ in (401, 403, 405, 429) else 0   # сайт живий, просто не пускає роботів
        lk.clear(); lk.update({"d": now.strftime("%Y-%m-%d"), "ok": ok_})
    out["links"] = {k_: [nm_, url_, (lk.get("ok") or {}).get(k_, 1)] for k_, (nm_, url_) in TN_LINKS.items()}
    # 🎾 матчі українок: учора … післязавтра
    seen = set()
    for dd in (-1, 0, 1, 2):
        day = (now + timedelta(days=dd)).strftime("%Y%m%d")
        try:
            sb = http_json(f"https://site.api.espn.com/apis/site/v2/sports/tennis/wta/scoreboard?dates={day}", timeout=20)
        except Exception as e:
            print(f"🎾 ESPN {day}: {err_text(e)[:80]}")
            continue
        for ev in sb.get("events") or []:
            for g in ev.get("groupings") or []:
                draw = ((g.get("grouping") or {}).get("displayName") or "")
                for c in g.get("competitions") or []:
                    if c.get("id") in seen:
                        continue
                    sides, ua = [], []
                    for cp in c.get("competitors") or []:
                        ath = [cp["athlete"]] if cp.get("athlete") else ((cp.get("roster") or {}).get("athletes") or [])
                        nm = " / ".join(tn_name(a.get("displayName") or "") for a in ath) or ((cp.get("team") or {}).get("displayName") or "?")
                        is_ua = "ukraine" in json.dumps(ath).lower()
                        sides.append([nm, 1 if is_ua else 0, 1 if cp.get("winner") else 0])
                        ua += [nm] if is_ua else []
                    if not ua:
                        continue
                    seen.add(c.get("id"))
                    stt = (c.get("status") or {}).get("type") or {}
                    out["matches"].append({"id": c.get("id"), "t": c.get("date"), "tv": bool(c.get("timeValid")), "ev": ev.get("name"), "major": bool(ev.get("major")),
                                           "rnd": (c.get("round") or {}).get("displayName"), "draw": draw, "city": (c.get("venue") or {}).get("fullName"),
                                           "court": (c.get("venue") or {}).get("court"), "st": stt.get("state"), "det": stt.get("shortDetail"),
                                           "note": ((c.get("notes") or [{}])[0] or {}).get("text"), "sides": sides,
                                           "bc": tn_bc(ev.get("name"), bool(ev.get("major")), c.get("date") or "")})
    out["matches"].sort(key=lambda m: m.get("t") or "")
    # 🏆 рейтинги WTA / ATP: топ-20 + наші, з рухом за тиждень (current vs previous)
    for tour in ("wta", "atp"):
        try:
            r = (http_json(f"https://site.api.espn.com/apis/site/v2/sports/tennis/{tour}/rankings", timeout=20).get("rankings") or [{}])[0]
        except Exception as e:
            print(f"🎾 рейтинг {tour}: {err_text(e)[:80]}")
            continue
        rows = [[x.get("current"), x.get("previous"), tn_name((x.get("athlete") or {}).get("displayName") or ""), (x.get("athlete") or {}).get("citizenshipCountry"), x.get("points")]
                for x in r.get("ranks") or []]
        top_now = [x[2] for x in rows if (x[0] or 99) <= 20]
        out["rk"][tour] = {"upd": (r.get("update") or "")[:10], "top": rows[:20], "ua": [[a, b, tn_name(n), p] for a, b, n, cc, p in rows if cc == "UKR"],
                           "in": [x[2] for x in rows if (x[0] or 99) <= 20 and (x[1] or 999) > 20], "out": [x[2] for x in rows if (x[1] or 999) <= 20 and (x[0] or 999) > 20]}
    # 🔔 сповіщення адміну: рейтинг оновився — рух наших і зміни в топ-20 (раз на оновлення)
    rk_key = "|".join(f"{t_}:{(out['rk'].get(t_) or {}).get('upd')}" for t_ in ("wta", "atp"))
    if out["rk"] and tn.get("rk_sent") != rk_key and any((out["rk"].get(t_) or {}).get("upd") for t_ in ("wta", "atp")):
        txt_ = tn_rank_text(out["rk"], cfg.get("who") or [])
        if tn.get("rk_sent") and txt_ and cfg.get("rk"):  # перший запуск — без повідомлення (лише запам'ятати)
            try:
                tn_send(txt_, cfg, now)
            except Exception as e:
                print(f"🎾 сповіщення рейтингу: {e}")
        tn["rk_sent"] = rk_key
    # 🔔 щовечора 20:00–22:59: хто з наших грає завтра
    tmr = (now + timedelta(days=1)).date()
    mine = [m for m in out["matches"] if tn_mine(m, cfg.get("who") or [])]
    tm = [m for m in mine if m.get("st") == "pre" and m.get("t") and tn_dt(m).date() == tmr]
    if tm and cfg.get("day") and int(cfg.get("hr") or 20) <= now.hour and tn.get("day_sent") != str(tmr):
        try:
            tn_send(tn_day_text(tm, out["links"], f"{tmr:%d.%m}"), cfg, now)
            tn["day_sent"] = str(tmr)
        except Exception as e:
            print(f"🎾 сповіщення матчів: {e}")
    # 🔔 результат після матчу (раз на матч) і з ким далі
    done = [m for m in mine if m.get("st") == "post" and m.get("id")]
    if "res" not in tn:
        tn["res"] = [m["id"] for m in done]              # перший запуск — старі результати не шлемо
    for m in done:
        if m["id"] in tn["res"]:
            continue
        tn["res"] = (tn["res"] + [m["id"]])[-200:]
        if not cfg.get("res"):
            continue
        ua_ = [x[0] for x in m["sides"] if x[1]]; won = any(x[1] and x[2] for x in m["sides"])
        nxt = [n for n in mine if n.get("st") == "pre" and set(ua_) & {x[0] for x in n["sides"] if x[1]}]
        txt_ = (f"🎾 {'✅ Перемога' if won else '❌ Поразка'}: <b>{esc(' / '.join(ua_))}</b>\n{esc(m.get('ev') or '')}, {esc(m.get('rnd') or '')}\n{esc(m.get('note') or m.get('det') or '')}")
        if nxt:
            n0 = nxt[0]; op_ = " / ".join(x[0] for x in n0["sides"] if not x[1]) or "суперниця визначається"
            txt_ += f"\n\nДалі: {esc(n0.get('rnd') or '')} vs {esc(op_)}" + (f", {tn_dt(n0):%d.%m %H:%M}" if n0.get("tv") else "")
        try:
            tn_send(txt_, cfg, now)
        except Exception as e:
            print(f"🎾 результат: {e}")
    tn["up"] = [{"id": m["id"], "ts": tn_dt(m).timestamp(), "tv": m.get("tv"), "txt": tn_day_text([m], out["links"], "")} for m in mine if m.get("st") == "pre" and m.get("t")][:30]
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "tennis.json", "json": out})
        print(f"🎾 Теніс: матчів наших {len(out['matches'])}, рейтинги {','.join(out['rk'])}")
    except Exception as e:
        print(f"🎾 Теніс → бот: {err_text(e)[:100]}")


TN_CFG0 = {"day": 1, "hr": 20, "rk": 1, "pre": 1, "res": 1, "q": 1, "who": []}


def tn_dt(m: dict) -> datetime:
    return datetime.fromisoformat(m["t"].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Kyiv"))


def tn_mine(m: dict, who: list) -> bool:
    return not who or any(x[1] and any(w in x[0] or x[0] in w for w in who) for x in m.get("sides") or [])


def tn_send(text: str, cfg: dict, now: datetime) -> None:
    payload = {"chat_id": CHAT_IDS[0], "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if cfg.get("q") and (now.hour >= 23 or now.hour < 8):
        payload["disable_notification"] = True        # 🌙 тихі години тенісу — без звуку
    http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", payload)


def tennis_tick(st: dict, now: datetime) -> None:
    """Кожен запуск (без мережі): нагадування за 30 хв до матчу наших, коли час уже точний."""
    tn = st.get("tn") or {}
    cfg = tn.get("cfg") or TN_CFG0
    if not cfg.get("pre"):
        return
    sent = tn.setdefault("pre_sent", [])
    for u in tn.get("up") or []:
        left = float(u.get("ts") or 0) - _time.time()
        if u.get("tv") and 0 < left <= 35 * 60 and u["id"] not in sent:
            try:
                tn_send("⏰ <b>Через ~30 хв</b>\n" + u["txt"].split("\n", 1)[1].rsplit("\n\n", 1)[0], cfg, now)
            except Exception as e:
                print(f"🎾 нагадування: {e}")
            tn["pre_sent"] = (sent + [u["id"]])[-100:]
            sent = tn["pre_sent"]


def tn_mv(cur, prev) -> str:
    if not prev or not cur or cur == prev:
        return "="
    return f"↑{prev - cur}" if cur < prev else f"↓{cur - prev}"


def tn_rank_text(rk: dict, who: list | None = None) -> str:
    out_ = []
    for tour, lbl in (("wta", "👩 WTA"), ("atp", "👨 ATP")):
        r = rk.get(tour) or {}
        if not r:
            continue
        moved = [f"{n} — {a} ({tn_mv(a, b)})" for a, b, n, p in r.get("ua") or [] if a != b and (not who or any(w in n or n in w for w in who))]
        top_mv = [f"{a}. {n} ({tn_mv(a, b)})" for a, b, n, cc, p in r.get("top") or [] if a != b]
        if not (moved or top_mv or r.get("in") or r.get("out")):
            continue
        out_.append(f"<b>{lbl}</b> · {'.'.join(reversed(str(r.get('upd') or '').split('-')))}")
        if moved:
            out_.append("🇺🇦 " + "; ".join(esc(x) for x in moved))
        if r.get("in"):
            out_.append("⬆️ У топ-20: " + ", ".join(esc(x) for x in r["in"]))
        if r.get("out"):
            out_.append("⬇️ Вибули з топ-20: " + ", ".join(esc(x) for x in r["out"]))
        if top_mv:
            out_.append("Топ-20: " + "; ".join(esc(x) for x in top_mv[:10]))
    return ("🏆 <b>Рейтинг оновлено</b>\n" + "\n".join(out_) + "\n\nУвесь список: 🎯 Хобі → 🎾 Теніс → 🏆 Рейтинг") if out_ else ""


def tn_day_text(ms: list, links: dict, day: str) -> str:
    ls_ = [f"🎾 <b>Завтра ({day}) грають наші</b>"]
    for m in ms:
        tt = datetime.fromisoformat(m["t"].replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Kyiv")).strftime("%H:%M") if m.get("tv") else "час уточнюється"
        ua_ = [s_[0] for s_ in m["sides"] if s_[1]]; op_ = [s_[0] for s_ in m["sides"] if not s_[1]]
        bc_ = [links[k_][0] for k_ in m.get("bc") or [] if (links.get(k_) or [0, 0, 0])[2]]
        ls_.append(f"• {tt} — <b>{esc(' / '.join(ua_))}</b> vs {esc(' / '.join(op_) or '?')}\n   {esc(m.get('ev') or '')}, {esc(m.get('rnd') or '')}"
                   + (" (пара)" if "double" in (m.get("draw") or "").lower() else "") + "\n   📺 " + (", ".join(esc(x) for x in bc_) or "в Україні трансляції немає — див. «📺 Де дивитися»"))
    return "\n".join(ls_) + "\n\nЧас може зміститися через попередні матчі. Деталі: 🎯 Хобі → 🎾 Теніс"


def sexed_refresh(st: dict, now: datetime) -> None:
    """Дослідження й опитування: старт ~20+20, далі раз на місяць нові; раз на 6 міс — «що нового» для статей. → Cloudflare."""
    if not WORKER_MODE:
        return
    try:
        db_ = json.loads(SX_FILE.read_text("utf-8"))
    except Exception:
        db_ = {"items": [], "img": {}, "upd": {}, "done_q": {}}
    month = f"{now:%Y-%m}"
    n_study = sum(1 for x in db_["items"] if x["kind"] == "study")
    n_survey = sum(1 for x in db_["items"] if x["kind"] == "survey")
    extra_ch = False                                  # каталог поз, мистецтво, схеми технік — поступово
    if db_.get("core_ver") != 1:                      # прибираємо дотичні теми: лишаємо лише про секс і статеві органи
        before = len(db_["items"])
        db_["items"] = [x for x in db_["items"] if x.get("id", "").startswith("news:") or SX_CORE.search(str(x.get("orig") or x.get("title") or ""))]
        db_["core_ver"] = 1; extra_ch = True
        print(f"Секс-освіта: прибрано дотичних записів {before - len(db_['items'])}")
    if db_.get("img_ver") != 3:                       # картинки поз — суворіша перевірка; скидаємо й підбираємо заново
        db_["pos"] = {}
        for x in db_.get("poscat") or []:
            x.pop("img", None)
        if db_.get("img_ver") != 2:
            db_["img"], db_["art"] = {}, {}
        for x in db_.get("poscat") or []:
            x.pop("img", None)
        db_["img_ver"] = 3; extra_ch = True
    SX_IMG_T0["t"] = _time.time()
    try:                                              # 🩺 медичні схеми — першими й окремо: помилка/ліміт Вікіпедії в галереях їх більше не блокує
        extra_ch |= sx_med_images(db_, now)
    except Exception as e:
        print(f"🩺 Схеми: {err_text(e)[:100]}")
    try:
        extra_ch |= sx_galleries(db_, now)            # 🖼 проверені зображення зі статей Вікіпедії (Commons)
        extra_ch |= sx_positions_catalog(db_)
        extra_ch |= sx_pose_images(db_, now)         # 🛏 малюнки поз — за підписами у статтях Вікіпедії
        extra_ch |= sx_art_images(db_)
        sx_technique_diagrams()
        sx_size_chart()
    except Exception as e:
        print(f"Секс-освіта (каталог/мистецтво): {err_text(e)[:100]}")
    try:
        extra_ch |= sx_bsp_watch(db_, now)            # 📘 нові пози й статті bestsexpositions.com — раз на тиждень
    except Exception as e:
        print(f"📘 bestsexpositions: {err_text(e)[:100]}")
    try:
        extra_ch |= sx_bgb_watch(db_, now)            # 🖼 нові пози атласу badgirlsbible.com — раз на тиждень
    except Exception as e:
        print(f"🖼 badgirlsbible: {err_text(e)[:100]}")
    try:
        extra_ch |= sx_sio_watch(db_, now)            # 🧬 схеми будови з SexInfo Online (UCSB) — раз на тиждень
    except Exception as e:
        print(f"🧬 SexInfo: {err_text(e)[:100]}")
    covered = {x["topic"] for x in db_["items"]}
    seeding = n_study < 40 or n_survey < 40 or any(q[0] not in covered and db_["done_q"].get(q[0]) != "seed" for q in SX_QUERIES)
    if n_survey < 40 and all(db_["done_q"].get(q[0] + " · опитування") == "seed" for q in SX_QUERIES):
        seeding = n_study < 40 or any(q[0] not in covered and db_["done_q"].get(q[0]) != "seed" for q in SX_QUERIES)   # опитувань більше немає
    changed = extra_ch
    miss = [x for x in db_["items"] if x.get("id", "").startswith("pmid:") and not x.get("chart") and not x.get("long")][:8]
    if miss and budget_ok(150):                       # дозаповнюємо розширені виписки (де немає діаграми)
        try:
            ids = [x["id"][5:] for x in miss]
            xml = http_text("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&rettype=abstract&retmode=xml&id=" + ",".join(ids))
            abs_ = {}
            for art in re.split(r"<PubmedArticle>", xml)[1:]:
                pm = (re.search(r"<PMID[^>]*>(\d+)</PMID>", art) or [None, None])[1]
                if pm:
                    abs_[pm] = strip_html(" ".join(re.findall(r"<AbstractText[^>]*>(.*?)</AbstractText>", art, re.S)))[:2500]
            raw = gemini("Ти науковий редактор. Суворо: лише факти з анотації, нічого не додавати й не узагальнювати понад текст; цифри, відсотки, розміри вибірки — точно як в оригіналі; якщо чогось немає в анотації — не згадувати. Для кожної анотації напиши long — 5–8 речень українською без «води»: дизайн і вибірка, "
                         "головні результати з точними цифрами, практичний висновок, обмеження (якщо вказані). JSON-масив [{\"id\": \"…\", \"long\": \"…\"}].\n\n"
                         + json.dumps([{"id": i, "abstract": abs_.get(i, "")} for i in ids if abs_.get(i)], ensure_ascii=False), json_mode=True, relaxed=True, max_tokens=5000)
            got = {str(y.get("id")): str(y.get("long") or "") for y in json.loads(raw or "[]") if isinstance(y, dict)}
            for x in miss:
                if got.get(x["id"][5:]):
                    x["long"] = got[x["id"][5:]][:1800]; changed = True
        except Exception as e:
            print(f"Секс-освіта (розширені виписки): {err_text(e)[:80]}")
    if not seeding and db_.get("month") == month:
        if changed:
            SX_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")
        return
    todo = [q for q in SX_QUERIES if db_["done_q"].get(q[0]) != (month if not seeding else "seed")][:6]   # ≤6 тем за запуск
    if n_survey < 40 and not todo:                    # опитувань замало — окремо шукаємо саме опитування за тими ж темами
        todo = [(t + " · опитування", q + " AND (survey[tiab] OR questionnaire[tiab] OR nationally representative[tiab] OR poll[tiab])")
                for t, q in SX_QUERIES if db_["done_q"].get(t + " · опитування") != "seed"][:3]
    known = {x["id"] for x in db_["items"]}
    known_t = {ntitle(x.get("orig") or x.get("title")) for x in db_["items"]}   # дублікати між базами — за назвою
    if not todo:                                      # PubMed пройдено — додаємо OpenAlex (найвпливовіші) і Europe PMC
        todo = [(t + " · " + src_, q) for src_ in ("OpenAlex", "Europe PMC") for t, q in SX_QUERIES
                if t in SX_KW and db_["done_q"].get(t + " · " + src_) != (month if not seeding else "seed")][:2]
    for topic, term in todo:
        base_t = topic.split(" · ")[0]
        mind = "2006" if seeding else f"{now.year - 1}"
        try:
            if topic.endswith("OpenAlex"):
                arts = [dict(a, pmid=a["pid"]) for a in openalex(SX_KW[base_t], mind)]
            elif topic.endswith("Europe PMC"):
                arts = [dict(a, pmid=a["pid"]) for a in europepmc(SX_KW[base_t], mind)]
            else:
                arts = pubmed(term, mind, 20)
        except Exception as e:
            print(f"Секс-освіта ({topic}): {err_text(e)[:80]}")
            continue
        arts = [a for a in arts if SX_CORE.search(a["title"]) and (f"pmid:{a['pmid']}" not in known and a["pmid"] not in known) and ntitle(a["title"]) not in known_t
                and (SX_JOURNALS.search(a["journal"]) or a.get("pre") or str(a["pmid"]).startswith("oa:")) and len(a["abstract"]) > 300][:10]
        if not arts:
            db_["done_q"][topic] = month if not seeding else "seed"
            continue
        raw = gemini("Ти науковий редактор розділу секс-освіти для дорослих. Суворо: лише факти з анотації, нічого не додавати й не узагальнювати понад текст; цифри, відсотки, розміри вибірки — точно як в оригіналі; якщо чогось немає в анотації — не згадувати. Для кожної публікації поверни JSON-об'єкт: n, "
                     "kind («survey» — якщо це опитування/репрезентативне анкетування людей, інакше «study»), title (коротко українською), "
                     "sum (2–4 речення українською: що з'ясували, головні цифри; без вигадок — лише з анотації), "
                     "chart (якщо в анотації є 2–7 порівнюваних чисел: {title, labels[], values[], unit}; інакше null), "
                     "long (5–8 речень українською без «води»: дизайн дослідження й вибірка (хто, скільки, де, коли — якщо є), головні результати з точними цифрами, "
                     "практичний висновок, обмеження — якщо вказані). "
                     "Лише JSON-масив.\n\n" + json.dumps([{"n": i, "title": a["title"], "journal": a["journal"], "year": a["year"],
                                                          "abstract": a["abstract"]} for i, a in enumerate(arts)], ensure_ascii=False),
                     json_mode=True, relaxed=True, max_tokens=3500)
        try:
            res = json.loads(raw or "[]")
        except Exception:
            res = []
        for x in res:
            ix = ai_pick_index([a["title"] for a in arts], {"n": x.get("n"), "src_title": ""})
            if ix is None:
                continue
            a = arts[ix]
            pid_ = a["pmid"] if ":" in str(a["pmid"]) else f"pmid:{a['pmid']}"
            lab_ = "⚠️ препринт — ще не рецензовано" if a.get("pre") else ("🔬 рецензоване дослідження")
            it = {"id": pid_, "kind": "survey" if x.get("kind") == "survey" or "опитування" in topic else "study", "lab": lab_, "cites": a.get("cites", 0),
                  "topic": base_t,
                  "title": str(x.get("title") or a["title"])[:140], "orig": a["title"][:200], "year": a["year"], "source": a["journal"][:80],
                  "url": a.get("url") or f"https://pubmed.ncbi.nlm.nih.gov/{a['pmid']}/", "sum": str(x.get("sum") or "")[:700],
                  "long": str(x.get("long") or "")[:1800], "added": now.date().isoformat()}
            ch = x.get("chart")
            if isinstance(ch, dict) and ch.get("values"):
                ch["src"] = f"{a['journal'][:60]} · {a['year']}"
                png = sx_chart(ch)
                if png:
                    Path("sx").mkdir(exist_ok=True)
                    fn_ = re.sub(r"[^A-Za-z0-9]+", "_", str(a["pmid"]))
                    Path(f"sx/{fn_}.png").write_bytes(png)
                    it["chart"] = f"sx/{fn_}.png"
            db_["items"].insert(0, it)                 # нові — зверху; старі лишаються нижче
            known.add(it["id"]); known_t.add(ntitle(a["title"])); changed = True
        db_["done_q"][topic] = month if not seeding else "seed"
    if db_.get("news_m") != month or db_.get("news_i", 0) % 2 == 1:   # опитування з медіа й брендів — раз на місяць (2 проходи)
        try:
            if sx_news_surveys(db_, now, known_t):
                changed = True
            if db_.get("news_i", 0) % 2 == 0:
                db_["news_m"] = month
        except Exception as e:
            print(f"Секс-освіта (медіа): {err_text(e)[:80]}")
    if not seeding and all(db_["done_q"].get(q[0]) == month for q in SX_QUERIES):
        db_["month"] = month
    db_.setdefault("pos", {})
    for k, name, q, link in SX_POS:                   # пози — лише малюнки (filetype:drawing), один раз
        if k not in db_["pos"]:
            im = commons_image(q.replace("drawing", "").strip(), drawing_only=True, must=SX_MUST.get(k))
            if im is None and _time.time() < WIKI_BLOCK["until"]:
                break                                 # 429 — наступного разу
            db_["pos"][k] = {"name": name, "link": link, **(im or {})}; changed = True
    for k, q in SX_IMAGES.items():                    # ілюстрації — один раз
        if k not in db_["img"]:
            im = commons_image(q, must=SX_MUST.get(k))
            if im is None and _time.time() < WIKI_BLOCK["until"]:
                break
            db_["img"][k] = im or {}; changed = True
    half = f"{now.year}-{'H1' if now.month <= 6 else 'H2'}"
    if not seeding and db_["upd"].get("half") != half:     # раз на пів року — «що нового» для статей
        recent = [x for x in db_["items"] if x["added"] >= (now.date() - timedelta(days=183)).isoformat()][:12]
        if recent:
            raw = gemini("За цими новими дослідженнями за пів року коротко (по 1–3 пункти) напиши, що нового для трьох тем: "
                         "anatomy (анатомія й фізіологія), technique (техніка сексу), women (жіноче задоволення). Лише суттєве; якщо нічого — порожньо. "
                         "JSON: {\"anatomy\": [\"…\"], \"technique\": [], \"women\": []}, кожен пункт українською з назвою джерела.\n\n"
                         + json.dumps([{"title": x["orig"], "sum": x["sum"], "source": x["source"], "year": x["year"]} for x in recent], ensure_ascii=False),
                         json_mode=True, relaxed=True, max_tokens=1500)
            try:
                upd = json.loads(raw or "{}")
                db_["upd"] = {"half": half, "date": now.strftime("%d.%m.%Y"), **{k: upd.get(k) or [] for k in ("anatomy", "technique", "women")}}
                changed = True
            except Exception:
                pass
    if changed:
        db_["updated"] = now.strftime("%d.%m.%Y")
        SX_FILE.write_text(json.dumps(db_, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"Секс-освіта: досліджень {sum(1 for x in db_['items'] if x['kind'] == 'study')}, "
              f"опитувань {sum(1 for x in db_['items'] if x['kind'] == 'survey')}, ілюстрацій {len(db_['img'])}")


def brand_of(p_: dict) -> str:
    b = p_.get("brandTitle") or p_.get("brandName") or p_.get("brand") or ""
    if isinstance(b, dict):
        b = b.get("title") or b.get("name") or ""
    return str(b).strip()


def silpo_snapshot(st: dict, now: datetime) -> None:
    """Щосереди: ціни всіх товарів магазину → silpo_prices.json (зберігаємо 5 тижнів)."""
    fb_ = family_silpo_branch()
    br = (fb_, "SelfPickup") if fb_ else silpo_branch(st)       # той самий магазин, що й підбірка (обраний у ⚙️)
    if not br:
        return
    path = Path("silpo_prices.json")
    try:
        hist = json.loads(path.read_text("utf-8"))
    except Exception:
        hist = {}
    snap = {}
    try:
        for c in silpo_categories(br[0]):
            for p_ in silpo_products(br[0], family_silpo_dtype(), c.get("slug"), promo=False):
                if p_.get("id") and p_price(p_):
                    snap[str(p_["id"])] = round(p_price(p_), 2)
    except Exception as e:
        print(f"Сільпо, знімок цін: {err_text(e)}")
    if len(snap) < 100:
        print(f"Сільпо: знімок неповний ({len(snap)} товарів) — не зберігаю")
        return
    hist[now.date().isoformat()] = snap
    for k in sorted(hist)[:-5]:
        del hist[k]
    path.write_text(json.dumps(hist, separators=(",", ":")), "utf-8")
    st["silpo_snap"] = now.date().isoformat()
    print(f"Сільпо: збережено ціни {len(snap)} товарів")


def silpo_stores(st: dict, now: datetime) -> dict:
    """Магазини Сільпо з самовивозом у Києві, Дніпрі й Вінниці (для вибору підписниками) — раз на тиждень."""
    wk = f"{now:%G-%V}"
    if (st.get("silpo_stores") or {}).get("week") == wk and (st.get("silpo_stores") or {}).get("v") == 3:
        return st["silpo_stores"]
    try:
        data = silpo_get("/v1/uk/branches", deliveryType="SelfPickup")
        items = data.get("items") if isinstance(data, dict) else data
        out = {"week": wk, "v": 3, "kyiv": [], "vin": [], "dnipro": [], "kyiv_dl": [], "vin_dl": [], "dnipro_dl": []}
        cmap = {"Київ": "kyiv", "Вінниця": "vin", "Дніпро": "dnipro"}
        try:                                          # 🚚 окремий список — магазини (склади), що обслуговують доставку
            dd = silpo_get("/v1/uk/branches", deliveryType="DeliveryHome")
            for b in (dd.get("items") if isinstance(dd, dict) else dd) or []:
                city, addr, bid = str(b.get("cityFull") or ""), str(b.get("addressFull") or b.get("name") or "").strip(), b.get("branchId")
                try:
                    ll = [round(float(b.get("latitude")), 5), round(float(b.get("longitude")), 5)]
                except Exception:
                    ll = [0, 0]
                if bid and addr and city.strip() in cmap:
                    out[cmap[city.strip()] + "_dl"].append([bid, addr, *ll])
        except Exception as e:
            print(f"Сільпо, магазини доставки: {err_text(e)[:80]}")
        for b in items or []:
            city, addr, bid = str(b.get("cityFull") or ""), str(b.get("addressFull") or "").strip(), b.get("branchId")
            if not (bid and addr):
                continue
            try:                                      # координати — для «📍 геолокації» (найближчий магазин)
                ll = [round(float(b.get("latitude")), 5), round(float(b.get("longitude")), 5)]
            except Exception:
                ll = [0, 0]
            if city.strip() in cmap:
                out[cmap[city.strip()]].append([bid, addr, *ll])
        for k in ("kyiv", "vin", "dnipro", "kyiv_dl", "vin_dl", "dnipro_dl"):
            out[k].sort(key=lambda x: x[1])
        print(f"Сільпо: магазинів (самовивіз) — Київ {len(out['kyiv'])}, Дніпро {len(out['dnipro'])}, Вінниця {len(out['vin'])}; доставки — Київ {len(out['kyiv_dl'])}, Вінниця {len(out['vin_dl'])}")
        st["silpo_stores"] = out
    except Exception as e:
        print(f"Сільпо, список магазинів: {err_text(e)[:100]}")
    return st.get("silpo_stores") or {}


def silpo_choice(p_: dict) -> tuple:
    """(магазин, тип цін, ключ файлу): 🚚 доставка — ціни складу доставки; 🏪 самовивіз — ціни торгового залу."""
    b, mode = (p_ or {}).get("silpo"), (p_ or {}).get("silpo_mode") or "dl"
    if not b:
        return None, None, None
    return b, ("DeliveryHome" if mode == "dl" else "SelfPickup"), b + ("@dl" if mode == "dl" else "")


def family_silpo_branch() -> str | None:
    """Магазин для цін Сільпо, який обрали в ⚙️ основні отримувачі (перший обраний) — інакше SILPO_BRANCH."""
    for c in CHAT_IDS:
        b = (PROF.get(c) or {}).get("silpo")
        if b:
            return b
    return None


def family_silpo_dtype() -> str:
    for c in CHAT_IDS:
        if (PROF.get(c) or {}).get("silpo"):
            return silpo_choice(PROF.get(c))[1]
    return SILPO_DTYPE


def build_silpo(st: dict, now: datetime, branch: str | None = None, label: str | None = None, tag: str = "", dtype: str | None = None,
                fkey: str | None = None) -> str | None:
    """Топ акцій тижня. branch/label — магазин підписника (етап 2b); tag — префікс кнопок «➕ ще 5»."""
    fb = None if branch else family_silpo_branch()
    br = (branch or fb, "SelfPickup") if (branch or fb) else silpo_branch(st)
    DT_ = dtype or (family_silpo_dtype() if not branch else SILPO_DTYPE)
    if not br:
        return None
    ALL_PROMOS.clear()
    VERIFY_DROP[0] = 0
    conf = st.setdefault("silpo_conf", {})            # перша поява великих знижок (перевірка «2 дні поспіль»)
    cut_c = (now.date() - timedelta(days=14)).isoformat()
    for k_ in [k_ for k_, v_ in conf.items() if v_[0] < cut_c]:
        del conf[k_]
    try:
        hist = json.loads(Path("silpo_prices.json").read_text("utf-8"))
    except Exception:
        hist = {}
    weeks = sorted(hist)[-3:]                          # мінімальна ціна за останні 1–3 тижні
    sections, total = [], 0
    more: dict = {}                                   # «➕ ще 5»: решта позицій кожної категорії
    HITS_: list = []                                  # ⭐ хіти покупців (оцінка ≥4,5, багато оцінок, реальна знижка від 10%)
    TOP_IDS: set = set()                              # товари, що потрапили в топ підбірки (для «⭐ обране в топі»)
    best: list = []                                   # загальний топ тижня
    try:
        cats = silpo_categories(br[0])
    except Exception as e:
        print(f"Сільпо, категорії: {err_text(e)}")
        return None
    for c in cats:
        try:
            fav_cat = bool(re.search(r"Овоч|Фрукт|Ягід|Ягод|Зелен|Гриб|Солодощ|Кондитер|Шоколад|Печиво|Цукерк|Морозив|М.ясо|Ковбас|Сосиск|Птиц|Риб|Морепрод|Сир|Молоч|Кисломол|Йогурт|Готов|Кулінар|Салат|Страв|Піц|Суші", str(c.get("title") or ""), re.I))   # ❤️ солодощі, мʼясо, сир, кисломолочне, готові страви — глибше
            prods = silpo_products(br[0], DT_, c.get("slug"), promo=True, limit=100, max_pages=15 if fav_cat else 11)
        except Exception as e:
            print(f"Сільпо, {c.get('title')}: {err_text(e)}")
            continue
        try:                                          # друга перевірка: та сама знижка має бути й у режимі доставки (як бачить сайт)
            alt = None                                # основний режим — доставка; ціни беремо саме з нього
        except Exception:
            alt = None                                # режим доставки недоступний — лишаємо одну перевірку
        cand = []
        for idx, p_ in enumerate(prods):
            why_ = silpo_excluded(p_)
            nm_ = str(p_.get("title") or "")[:90]
            if why_:
                SILPO_WHY[nm_] = f"виключено: {why_}"
                VERIFY_DROP[0] += 1
                if VERIFY_DROP[0] <= 3:
                    print(f"Сільпо виключено ({why_}): {str(p_.get('title'))[:50]}")
                continue
            if str(p_.get("id")) in SILPO_BAD and not branch:
                BAD_SEEN[str(p_.get("id"))] = (str(p_.get("title") or ""), p_.get("sectionSlug") or c.get("slug"))
            if str(p_.get("id")) in SILPO_BAD:      # повідомили про невідповідність — виключаємо й пишемо сирі дані для аналізу
                print(f"Сільпо невідповідність: {str(p_.get('title'))[:50]} | {json.dumps({k_: v_ for k_, v_ in p_.items() if k_ not in ('images', 'description')}, ensure_ascii=False)[:900]}")
                continue
            pk = promo_kind(p_)                       # пряма знижка, 🌐 онлайн, 🎁 2+1, 📦 гуртом
            if not pk:
                SILPO_WHY[nm_] = "немає зрозумілої знижки (ціна без «старої», тип акції не розпізнано)"
                continue
            if alt is not None and pk[0] in ("direct", "online", "card"):
                a_ = alt.get(str(p_.get("id")))
                if not a_ or not a_[1] or a_[1] <= a_[0] or abs(a_[0] - pk[1]) > 1:
                    VERIFY_DROP[0] += 1
                    continue                          # знижка не підтвердилась — не показуємо (щоб ціна збігалась із сайтом)
            kind, price, old, declared, badge = pk
            promos = " ".join(str(x.get("title") or x.get("name") or "") for x in (p_.get("promotions") or []) if isinstance(x, dict))
            real = None
            if kind in ("direct", "online", "card"):  # реальна вигода — за історією цін
                past = [hist[w].get(str(p_.get("id"))) for w in weeks]
                past = [x for x in past if x]
                base_ = sorted(past)[len(past) // 2] if past else None   # медіана, а не мінімум: повторювані акції не «зʼїдають» реальну вигоду
                real = (base_ - price) / base_ * 100 if base_ else None
                if real is not None and real < 3 and declared < 20:
                    SILPO_WHY[nm_] = f"за історією цін не дешевше, ніж раніше (заявлено −{declared:.0f}%)"
                    continue                          # «акція», яка насправді не дешевша — пропускаємо (знижки від 20% — завжди беремо)
                if real is not None and real > declared + 3:
                    SILPO_WHY[nm_] = "суперечливі дані (реальна вигода більша за заявлену)"
                    VERIFY_DROP[0] += 1
                    continue                          # «реальна» вигода більша за заявлену — дані суперечливі, не показуємо
            rating = p_.get("guestProductRating")
            votes_ = 0
            for k_ in ("guestProductRatingCount", "ratingCount", "reviewsCount", "votesCount", "guestProductReviewsCount", "ratingsCount"):
                try:
                    votes_ = max(votes_, int(float(p_.get(k_) or 0)))
                except (TypeError, ValueError):
                    pass
            popular_ = bool(rating) and (float(rating or 0) >= 4.0 and votes_ >= 50 or (votes_ == 0 and float(rating or 0) >= 4.3))   # відомий товар з оцінками — велика знижка правдоподібна (якщо к-сть оцінок API не дає — за самою оцінкою ≥4,3)
            if declared >= 50 and not popular_:      # велика знижка — для малознайомих товарів лише якщо підтвердилась 2 дні поспіль
                ck = f"{br[0]}|{p_.get('id')}"
                seen_ = conf.get(ck)
                conf[ck] = seen_ if seen_ and abs(seen_[1] - declared) < 6 else [now.date().isoformat(), declared]
                if conf[ck][0] >= now.date().isoformat():
                    SILPO_WHY[nm_] = f"знижка −{declared:.0f}% ≥50% — чекаємо підтвердження 2 дні поспіль (оцінка {rating or '—'}, оцінок {votes_ or '—'}; популярні з ≥4★ показуються одразу)"
                    continue
            p_["_ok"] = bool(rating) and float(rating or 0) >= 4.3 and (votes_ >= 50 or (votes_ == 0 and float(rating or 0) >= 4.5))   # ✅ перевірено покупцями
            p_["_hit"] = bool(rating) and float(rating or 0) >= 4.4 and (votes_ >= 50 or votes_ == 0) and max(declared, real or 0) >= 10   # ⭐ хіт (якщо к-сть оцінок API не дає — за оцінкою ≥4,5)
            if not SILPO_RFIELDS and rating:          # 🧪 які поля оцінок віддає Сільпо — у лог
                SILPO_RFIELDS.extend(sorted(k_ for k_ in p_.keys() if re.search(r"rat|review|vote|score|opinion", str(k_), re.I))[:10])
            p_["_votes"] = votes_
            weight = {"direct": 1.0, "online": 0.8, "card": 0.85, "multi": 0.8, "gurt": 0.8}[kind]   # треба більше купити / картка / лише онлайн — нижче
            score = (real if real is not None else declared) * weight + ((float(rating) - 4) * 5 if rating else 0) + max(0, 30 - idx) / 6 + (8 if declared >= 20 else 0) + (6 if p_.get("_ok") else 0) + (6 if fav_cat and (real or 0) >= 15 else 0)   # від 20%, перевірені, і справді вигідні в улюблених категоріях — вище
            is_week = "ціна тижня" in promos.lower() or any(x.get("id") == "cinotyzhyky" for x in (p_.get("promotions") or []) if isinstance(x, dict))
            cand.append((score, p_, price, old, declared, real, rating, is_week, badge, kind))
            ALL_PROMOS.append([str(p_.get("id")), str(p_.get("title") or ""), brand_of(p_), str(c.get("title") or ""),
                               price, old, round(declared), badge, str(p_.get("slug") or "")])
        cand.sort(key=lambda x: x[0], reverse=True)
        for r_, x_ in enumerate(cand, 1):                # 🧪 «чому немає товару» — місце в категорії
            SILPO_WHY[str(x_[1].get("title") or "")[:90]] = f"у підбірці: «{c.get('title')}», місце {r_} з {len(cand)}" + (" (видно в топ-5 і «ще 5»)" if r_ <= 15 else " (далі за «ще 5» — у підкатегорії)")
        if not cand:
            continue
        title = str(c.get("title") or c.get("name") or "")
        emo = next((e for k, e in CAT_EMOJI if k in title.lower()), "🛒")
        rows = []
        for n_, (_, p_, price, old, declared, real, rating, week, badge, kind) in enumerate(cand[:SILPO_TOP + 500], 1):
            ratio = f", {esc(p_.get('displayRatio') or p_.get('ratio'))}" if (p_.get("displayRatio") or p_.get("ratio")) else ""
            real_t = f" · <b>реально −{real:.0f}%</b>" if real is not None else ""
            rate_t = f" · ⭐ {float(rating):.1f}" if rating else ""
            per = "/шт" if kind in ("multi", "gurt") else ""
            rows.append(f"{n_}. {'🔥 ' if week else ''}{'✅ ' if p_.get('_ok') else ''}<code>{esc(p_.get('title'))}</code>{ratio} — <b>{price:g} ₴{per}</b> <s>{old:g} ₴</s> · "
                        f"{badge + ' ' if badge else ''}{'заявлено ' if kind in ('direct', 'online') else ''}−{declared:.0f}%{real_t}{rate_t}\n"
                        f'🔗 <a href="https://silpo.ua/product/{html.escape(str(p_.get("slug") or ""))}">відкрити</a>')
        for r_, (_, p_x, *_r) in zip(rows, cand[:SILPO_TOP + 500]):      # ⭐ хіти покупців — з усіх категорій
            if p_x.get("_hit"):
                HITS_.append(((p_x.get("_votes") or 50) * float(p_x.get("guestProductRating") or 4.5) * (1.5 if re.search(r"Овоч|Фрукт|Ягід|Ягод|Зелен|Гриб|Солодощ|Кондитер|Шоколад|Печиво|Цукерк|Морозив|М.ясо|Ковбас|Сосиск|Птиц|Риб|Морепрод|Сир|Молоч|Кисломол|Йогурт|Готов|Кулінар|Салат|Страв|Піц|Суші", title, re.I) else 1), r_, title))
        TOP_IDS.update(str(x[1].get("id")) for x in cand[:SILPO_TOP + 10])   # топ категорії (перші 15)
        ci = f"{tag}{total}"
        more[ci] = {"t": f"{emo} <b>{esc(title)}</b>", "b": f"{emo} {title[:18]}",       # кожна категорія — кнопка
                    "first": rows[:SILPO_TOP], "rows": rows[SILPO_TOP:SILPO_TOP + 10]}
        groups_: dict = {}                            # 📂 підкатегорії: свій топ-5 (+5) усередині категорії
        for i_, c_ in enumerate(cand[:SILPO_TOP + 500]):
            sslug, stitle = silpo_subcat(c.get("id"), c_[1].get("sectionSlug") or "")
            if sslug:
                groups_.setdefault((sslug, stitle), []).append(i_)
        subs_ = []
        for j_, ((sslug, stitle), idxs) in enumerate(sorted(groups_.items(), key=lambda kv: -len(kv[1]))[:12]):
            if len(groups_) < 2:
                break
            sub_rows = [re.sub(r"^\d+\.", f"{n_}.", rows[i_]) if i_ < len(rows) else None for n_, i_ in enumerate(idxs, 1)]
            sub_rows = [r_ for r_ in sub_rows if r_]
            if not sub_rows:
                continue
            sk = f"{ci}x{j_}"
            more[sk] = {"t": f"{emo} <b>{esc(title)} › {esc(stitle)}</b>", "b": stitle[:22], "first": sub_rows[:10], "rows": sub_rows[10:20], "par": ci}   # підкатегорія: топ-10 + «ще 10»
            subs_.append(sk)
        more[ci]["subs"] = subs_
        for c_ in cand[:3]:                           # кандидати в загальний «Топ-10 найвигідніших»
            best.append((c_[0], c_[1], c_[2], c_[3], c_[5] if c_[5] is not None else c_[4], emo + (" " + c_[8] if c_[8] else "")))
        sections.append((ci, "<blockquote>" + "\n".join([f"{emo} <b>{esc(title)}</b>"] + rows[:SILPO_TOP]) + "</blockquote>"))
        total += 1
    if not sections:
        return None
    shop = (f"Сільпо, {esc(label)}" if label else 'Ціни ' + esc((st.get('silpo_branch') or {}).get('name'))
            if not (st.get('silpo_branch') or {}).get('store') else 'Сільпо')
    head = (f"🛒 <b>АКЦІЇ СІЛЬПО</b> · актуально на {now:%d.%m %H:%M} (оновлюється двічі на день)\n"
            "<i>🚚 Ціни — для доставки (як на сайті Сільпо). 🌐 «лише онлайн-замовлення» — ціна тільки при замовленні на сайті чи в застосунку. "
            "Великі знижки (від 50%) показуємо лише після підтвердження 2 дні поспіль.</i>\n"
            f"<i>{shop} · 🔥 — «Ціна тижня»</i>\n"
            + ("<i>Реальна вигода — порівняно з мінімальною ціною за останні тижні</i>" if weeks
               else "<i>Реальна вигода з'явиться з наступного тижня (бот ще збирає історію цін)</i>"))
    old = st.get("silpo_more") or {}                  # кнопки «➕ ще 5» різних магазинів не змішуємо
    print(f"Сільпо: ⭐ хітів покупців {len(HITS_)} · поля оцінок: {SILPO_RFIELDS or '—'}")
    if HITS_:                                         # ⭐ окрема кнопка «Хіти покупців»: топ-10 + «ще»
        seen_h, hrows = set(), []
        for _, r_, cat_ in sorted(HITS_, key=lambda x: -x[0]):
            key_ = re.sub(r"^\d+\.\s*", "", r_)[:80]
            if key_ in seen_h:
                continue
            seen_h.add(key_); hrows.append(re.sub(r"^\d+\.", f"{len(hrows) + 1}.", r_).replace(" — <b>", f" <i>({esc(cat_[:18])})</i> — <b>", 1))
        more[f"{tag}98"] = {"t": "⭐ <b>Хіти покупців</b> — оцінка ≥4,4★, багато оцінок, знижка від 10%", "b": "⭐ Хіти покупців", "first": hrows[:10], "rows": hrows[10:100]}
    st["silpo_more"] = {**{k: v for k, v in old.items() if (k[:len(tag)] != tag if tag else not k[:1].isdigit())}, **more}
    if not branch and FAVS:                           # ⭐ окреме сповіщення: товари з обраного потрапили в топ акцій (раз на тиждень на людину)
        wk_, day_ = f"{now:%G-%V}", now.strftime("%Y-%m-%d"); sent_ = st.setdefault("fav_top_wk", {})
        for cid_, my_ in FAVS.items():
            rec_ = sent_.get(str(cid_)) if isinstance(sent_.get(str(cid_)), dict) else {}
            if rec_.get("wk") != wk_:
                rec_ = {"wk": wk_, "ids": [], "day": ""}   # новий тиждень — заново
            if rec_.get("day") == day_ or (PROF.get(str(cid_)) or {}).get("silpo"):
                continue                              # сьогодні вже надсилали / у людини свій магазин (інша підбірка)
            hits_ = [it for it in ALL_PROMOS if str(it[0]) in TOP_IDS and any(fav_match(f_, it) for f_ in (my_.get("items") or []))
                     and str(it[0]) not in set(rec_.get("ids") or [])]   # лише НОВІ в топі з обраного
            if not hits_:
                continue
            hits_ = sorted({it[0]: it for it in hits_}.values(), key=lambda it: -it[6])[:12]
            txt_ = "⭐ <b>Обране в топі акцій Сільпо</b> — нове серед найвигідніших:\n\n" + "\n".join(
                f"• <code>{esc(it[1])}</code> <a href=\"https://silpo.ua/product/{esc(it[8])}\">🔗</a> — <b>{it[4]:g} ₴</b> <s>{it[5]:g} ₴</s> {esc(it[7] or '')} −{it[6]}%" for it in hits_) + "\n\n<i>Усі акції на обране — 🛒 Сільпо → ⭐ Акції для обраного.</i>"
            if f"ftop:{cid_}:{day_}" not in claim([f"ftop:{cid_}:{day_}"], 86400):
                rec_["day"] = day_; sent_[str(cid_)] = rec_; continue   # 🔒 уже надіслав паралельний запуск
            try:
                send(str(cid_), txt_); rec_["ids"] = (rec_.get("ids") or []) + [str(it[0]) for it in hits_]; rec_["day"] = day_; sent_[str(cid_)] = rec_
            except Exception as e:
                print(f"Обране в топі → {cid_}: {err_text(e)[:50]}")
    if not tag and SILPO_WHY and WORKER_MODE:         # 🧪 «чому немає товару» — для основної збірки
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}", {"name": "silpo_why.json", "json": {"at": now.strftime("%d.%m %H:%M"), "w": dict(list(SILPO_WHY.items())[:5000])}})
        except Exception:
            pass
    try:                                              # файл акцій магазину — для «⭐ Обране» (Worker читає його)
        Path("silpo").mkdir(exist_ok=True)
        cats_ = sorted({x[3] for x in ALL_PROMOS if x[3]})
        brands_ = sorted({x[2] for x in ALL_PROMOS if x[2]})
        Path(f"silpo/{'m' if not branch else (fkey or branch)}.json").write_text(json.dumps(
            {"week": f"{now:%G-%V}", "cats": cats_, "brands": brands_, "items": ALL_PROMOS}, ensure_ascii=False, separators=(",", ":")), "utf-8")
        print(f"Сільпо: акцій у файлі {len(ALL_PROMOS)}, брендів {len(brands_)}; не підтвердились і відкинуті: {VERIFY_DROP[0]}")
    except Exception as e:
        print(f"Сільпо, файл акцій: {err_text(e)}")
    if not branch:
        try:
            silpo_probe(st, br[0])                    # «слідопит» по сусідніх магазинах для товарів із «⚠️»
        except Exception as e:
            print(f"Сільпо слідопит: {err_text(e)[:80]}")
    best.sort(key=lambda x: x[0], reverse=True)       # одне повідомлення: топ-10 + кнопки категорій
    seen_b, uniq_b = set(), []                        # той самий товар буває в кількох категоріях (напр., «Риба» й «Заморожене») — лишаємо одну позицію
    for b_ in best:
        key_b = str(b_[1].get("id") or b_[1].get("slug") or b_[1].get("title"))
        if key_b not in seen_b:
            seen_b.add(key_b); uniq_b.append(b_)
    best = uniq_b
    if not branch:                                    # діагностика: сирі дані топ-10 (звірити з сайтом)
        for _, p_, price, old, pct, emo_ in best[:10]:
            keep = {k_: v_ for k_, v_ in p_.items() if re.search(r"price|promo|stock|avail|quant|date|unit|ratio|sale|offer|deliver", k_, re.I)}
            print(f"Сільпо діагностика: {str(p_.get('title'))[:40]} | ціна {price} / стара {old} | "
                  f"{json.dumps(keep, ensure_ascii=False)[:600]}")
    for b_ in best[:3]:                               # діагностика: які саме акції в топі (видно в лозі)
        print(f"Сільпо топ: {str(b_[1].get('title'))[:40]} · {b_[2]}/{b_[3]} · "
              f"{json.dumps(b_[1].get('promotions'), ensure_ascii=False)[:250]}")
    top = [f'{n_}. {emo_} <code>{esc(p_.get("title"))}</code> <a href="https://silpo.ua/product/{html.escape(str(p_.get("slug") or ""))}">🔗</a>'
           f" — <b>{price:g} ₴</b> <s>{old:g} ₴</s> · −{pct:.0f}%"          # назва — посилання на товар
           for n_, (_, p_, price, old, pct, emo_) in enumerate(best[:10], 1)]
    return (head + "\n🔥 <b>Топ-10 найвигідніших тижня</b>\n<blockquote>" + "\n".join(top) + "</blockquote>\n"
            "👇 <i>Оберіть категорію — покажу топ-5, далі «➕ ще 5»</i>" + f"\n§SN:{tag or 'm'}")


def rate_kb(kind: str, id_: str) -> dict:
    """Кнопки 👍/👎 під матеріалом (лише статистика; для кіно — ще й смак)."""
    return {"inline_keyboard": [[{"text": "👍", "callback_data": f"rt:{kind}:{id_}:u"},
                                 {"text": "👎", "callback_data": f"rt:{kind}:{id_}:d"}]]}


def kb_marker(ids: list, more: dict) -> str:
    """Службова позначка кнопок «➕ ще 5» для категорій цього повідомлення (розбирається при надсиланні)."""
    ids = [i for i in ids if i in more]
    return f"\n§KB:{','.join(ids)}" if ids else ""


def split_kb(text: str, more: dict) -> tuple[str, dict | None]:
    """Прибирає позначку §KB і будує кнопки «➕ ще 5»."""
    m = re.search(r"\n§KB:([\w,]+)$", text)
    if not m:
        return text, None
    ids = [i for i in m.group(1).split(",") if i in more]
    btns = [{"text": "➕ ще 5 товарів", "callback_data": f"sm:{i}:{SILPO_TOP}"} for i in ids]
    return text[:m.start()], ({"inline_keyboard": [[b] for b in btns]} if btns else None)


# ---------- YouTube (Data API v3) ----------
UA_LETTERS = re.compile("[іїєґІЇЄҐ]")


def iso_dur(s: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return 0
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def dur_text(sec: int) -> str:
    h, m = divmod(sec // 60, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


YT_POLIT = re.compile(r"політи|зеленськ|путін|вибор|депутат|верховн\w* рад|мобілізац|тцк|фронт|окупант|війн[аиіу]|воєн|військ|армі[яїю]|зсу\b|всу\b|дрон|шахед|обстріл|ракет|ппо\b|"
                      r"бойов|полонен|ветеран|окупац|звільнен\w* терит|контрнаступ|бригад|снаряд|рф\b|росі[яїю]|кремл|новин|ефір|наживо|\blive\b|стрім|"
                      r"гордон|портников|соколова|бутусов|гончаренко|арестович|умєров|єрмак|трамп|байден|переговор|мирн\w* план|санкці", re.I)
YT_POLCH = re.compile(   # 🚫 політичні й воєнні блогери, ЗМІ та новинні проєкти — за назвою каналу (у будь-яких добірках YouTube)
    r"стерненко|sternenko|гордон|gordon|портников|portnikov|бутусов|butusov|соколова|sokolova|арестович|arestovych|гончаренко|honcharenko|жданов|zhdanov|світан|svitan|"
    r"мусієнко|селезньов|березовець|berezovets|пономаренко|фейгін|feygin|шабунін|shabunin|притул|prytula|мосейчук|барчук|дроздов|drozdov|бігус|bihus|слідство|slidstvo|"
    r"skhemy|українська правда|ukrainska pravda|еспресо|espreso|прямий|pryamiy|5 канал|5 kanal|24 канал|kanal 24|новини\.?live|суспільне|suspilne|телеграф|telegraf|"
    r"обозреватель|obozrevatel|\bnv\b|новое время|апостроф|apostrophe|\bunian\b|уніан|цензор|censor|hromadske|громадське|radio svoboda|радіо свобода|настоящее время|"
    r"\bdw\b|bbc|голос америки|voa|ukraine now|бабель|babel|телемарафон|єдині новини|фронтов|воєнн\w* оглядач|oboronka|militarnyi|defense express|"
    r"рустем умєров|зеленськ|zelensky|порошенк|poroshenko|тимошенко|tymoshenko|кличко|klitschko|арахамія|безугла|bezuhla|гончарук|разумков|медведчук|шарій|sharij|"
    r"стрілков|гіркін|дубінськ|бужанськ|ze!?team|слуга народу|європейська солідарність|батьківщина", re.I)
YT_COMPIL = re.compile(r"компіляц|compilation|нарізк|збірк[аи] (мемів|приколів|відео)|best moments|кращі моменти|топ-?\s?\d+ (моментів|фейлів|приколів)", re.I)


def yt_pol(txt: str, chan: str, chid: str = "", st: dict | None = None) -> bool:
    """Політика/новини/війна: за текстом відео, за назвою каналу або канал уже позначено (часто публікує політику)."""
    return bool(YT_POLIT.search(txt + " " + chan) or YT_POLCH.search(chan) or (st and chid and chid in (st.get("yt_polch") or {})))


YT_GAMES = re.compile(r"minecraft|майнкрафт|roblox|роблокс|fortnite|фортнайт|brawl ?stars|бравл|\bgta\b|\bгта\b|\bcs ?2\b|кс ?2|counter.?strike|\bdota|\bдота|valorant|pubg|standoff|"
                      r"летсплей|let'?s ?play|проходжен|геймплей|gameplay|\bстрім|\bstream|ігров[аиі]|геймер|gamer|\bmods?\b|скіни|speedrun", re.I)
YT_LIKE = [(re.compile(r"секс|інтим|стосунк|сексолог|оргазм|лібідо|пристраст|побачен|кохан|пар[аиі]\b|розлучен|зрад|ревнощ|шлюб|флірт", re.I), 1.6, "💞"),
           (re.compile(r"психолог|психотерап|тривожн|самооцінк|вигоран|емоці|травм|стосунки з собою|ментальн|звичк|мотивац|депрес", re.I), 1.5, "🧠"),
           (re.compile(r"стендап|стенд-ап|stand.?up|гумор|прикол|скетч|пародія|comedy|смішн|шоу|розваг|челендж|реакці|імпровіз", re.I), 1.5, "😂"),
           (re.compile(r"огляд фільм|огляд серіал|рецензі|кінокрит|що подивитис|фільм[иі]? року|серіал[иі]? року|кіно\b|кінопрем|за лаштунками|акторк|режисер", re.I), 1.4, "🎬"),
           (re.compile(r"життя|влог|vlog|лайфстайл|історі[яї] з життя|побут|подорож|переїзд|їжа|рецепт|ресторан|покупк|день з|мій ранок|дім|ремонт|гроші|зарплат", re.I), 1.3, "🌿"),
           (re.compile(r"тру.?крайм|true crime|розслідув|маніяк|злочин|детектив|вбивств|загадк", re.I), 1.1, "🔪"),
           (re.compile(r"наук|дослідж|експеримент|космос|фізик|біолог|хімі|мозок|science", re.I), 0.9, "🔬"),
           (re.compile(r"подкаст|podcast|інтерв.?ю|розмова з|у гостях|відверт", re.I), 1.4, "🎙"),
           (re.compile(r"здоров|лікар|медицин|тіло|сон\b|харчуван|гормон|серце|імунітет|біохакінг", re.I), 1.2, "🩺"),
           (re.compile(r"історі[яї] україни|документальн|як працює|пояснюємо|чому ми|факти|секрет[иі]|фінанс|гроші|кар.?єр|бізнес|інвест", re.I), 1.0, "💡")]
YT_MUSIC = re.compile(r"\bкліп|official (music |lyric )?video|\blyric|\baudio\b|кавер|\bcover\b|\bпісн|\bтрек\b|прем.?єра (пісні|кліпу|треку|синглу)|\bальбом|\bсингл|\bft\.|\bfeat\.|remix|ремікс|караоке|acoustic|live session", re.I)   # музика — у топі не більше 2
YT_TECH = re.compile(r"огляд|iphone|samsung|pixel|гаджет|смартфон|ноутбук|unboxing|розпаков|техніка", re.I)
YT_SPORT = re.compile(r"футбол|матч|упл\b|ліга чемпіонів|ліга європи|динамо|шахтар|збірна україни|бокс|усик|ломаченко|ufc|mma|баскетбол|хокей|теніс|формула.?1|голи|highlights|огляд матчу|спорт", re.I)
YT_THEMES = {"💞 Стосунки й секс-просвіта": ["сексолог українською", "стосунки психолог українською", "секс освіта українською", "стосунки в парі українською"],
             "🧠 Психологія": ["психолог українською", "психологія українською ютуб", "психотерапевт українською"],
             "😂 Гумор і розваги": ["стендап українською", "гумор скетчі українською", "розважальне шоу українською", "комедійне шоу українською"],
             "🎬 Кіно й серіали": ["огляд фільмів українською", "огляд серіалів українською", "кіно українською ютуб"],
             "🌿 Життя й лайфстайл": ["влог українською", "лайфстайл українською", "історії з життя українською", "подорожі українською"],
             "🎙 Подкасти й інтерв'ю": ["подкаст українською", "розмовне шоу українською", "інтервʼю українською ютуб"],
             "🔪 Тру-крайм": ["тру крайм українською", "кримінальні історії українською"],
             "🔬 Наука й історія": ["наука українською", "історичні загадки українською"],
             "🏋️ Здоровʼя й тіло": ["тренування вдома українською", "здоровʼя лікар українською", "біль у спині шиї вправи українською", "сон харчування здоровʼя українською"],
             "👨‍👩‍👦 Підлітки й статеве виховання": ["статеве виховання підлітків українською", "як говорити з підлітком психолог", "батьки підлітків українською"]}
YT_THEME_MIN = {"👨‍👩‍👦 Підлітки й статеве виховання": 50000}   # лише найпопулярніші канали (типово — від 10 тис. підписників)
YT_THEME_TOP = {"👨‍👩‍👦 Підлітки й статеве виховання": 10}
YT_RU = re.compile(r"[ыэъёЫЭЪЁ]")


def yt_is_ua(lang: str, txt: str) -> bool:
    """Лише українською: мова відео uk або українські літери; російське (мова ru, літери ы/э/ъ/ё) — ні."""
    lang = (lang or "").lower()
    if lang.startswith("ru") or YT_RU.search(txt or ""):
        return False
    return lang.startswith("uk") or bool(UA_LETTERS.search(txt or ""))


def yt_channels(st: dict, now: datetime) -> None:
    """📺 Цікаві канали за темами (раз на тиждень): пошук каналів, активні, з підписниками, без політики; 3 свіжі відео."""
    if st.get("yt_v") != 4:                            # v3: лише українською, без ігор і війни, більше стосунків, психології, розваг, кіно, життя — перезібрати
        st["yt_v"] = 4; st["ytch_week"] = ""; st["ytf_week"] = ""; st["ytf_force"] = True
    if not YT_KEY or not WORKER_MODE or st.get("ytch_week") == f"{now:%G%V}":
        return
    api = lambda path, **q: http_json(f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode({**q, "key": YT_KEY}))
    mute = set((st.get("yt_mute") or []))
    res = {}
    for theme, qs in YT_THEMES.items():
        ids = []
        for q in qs:
            try:
                ids += [x["id"]["channelId"] for x in api("search", part="id", type="channel", q=q, regionCode="UA", maxResults=50).get("items", []) if x.get("id", {}).get("channelId")]
            except Exception as e:
                print(f"YouTube канали «{q}»: {err_text(e)[:80]}")
        chans = []
        for k in range(0, len(ids), 50):
            try:
                chans += api("channels", part="snippet,statistics,contentDetails", id=",".join(list(dict.fromkeys(ids))[k:k + 50])).get("items", [])
            except Exception:
                pass
        out = []
        for c in chans:
            sn, stt = c.get("snippet", {}), c.get("statistics", {})
            subs = int(stt.get("subscriberCount") or 0)
            ctext = sn.get("title", "") + " " + (sn.get("description") or "")[:300]
            if c.get("id") in mute or subs < YT_THEME_MIN.get(theme, 10000) or yt_pol(ctext, sn.get("title", ""), c.get("id", ""), st) or YT_GAMES.search(ctext) or sn.get("country") in ("RU", "BY"):
                continue
            if YT_TVCH.search(sn.get("title", "")) or YT_TVNAME.search(sn.get("title", "")) or YT_EDUCH.search(sn.get("title", "")) or YT_AUTO.search(sn.get("title", "")):
                continue                                  # телеканали, ЗМІ, офіційні канали телешоу, заклади освіти, авто — ні
            if not (yt_is_ua(sn.get("defaultLanguage") or "", ctext) or (sn.get("country") == "UA" and not YT_RU.search(ctext))):
                continue                                  # канал не українською — ні
            vids = []
            try:
                up = c["contentDetails"]["relatedPlaylists"]["uploads"]
                vids = [{"t": x["snippet"]["title"][:80], "id": x["snippet"]["resourceId"]["videoId"], "d": x["snippet"].get("publishedAt", "")[:10]}
                        for x in api("playlistItems", part="snippet", playlistId=up, maxResults=3).get("items", [])]
            except Exception:
                pass
            if not vids or vids[0]["d"] < (now - timedelta(days=60)).strftime("%Y-%m-%d"):
                continue                                  # неактивний канал
            out.append({"t": sn.get("title", "")[:60], "id": c["id"], "subs": subs, "desc": (sn.get("description") or "")[:140], "v": vids})
        out.sort(key=lambda x: -x["subs"])
        res[theme] = out[:YT_THEME_TOP.get(theme, 40)]                 # до 40 каналів на тему
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=yt_ch.json", {"at": now.strftime("%d.%m"), "themes": res})
        st["ytch_week"] = f"{now:%G%V}"
        print(f"YouTube канали: {', '.join(f'{k} {len(v)}' for k, v in res.items())}")
    except Exception as e:
        print(f"YouTube канали → бот: {err_text(e)[:60]}")


# ---------- 🍿 Кіно-категорії: під настрій, новинки на сервісах, серіал на вихідні, колекції (TMDB) ----------
KC_MOODS = {"light": ("😌 Легке", {"with_genres": "35|10751|16"}, 6.8), "fun": ("😂 Посміятися", {"with_genres": "35"}, 7.0),
            "tense": ("😰 Напружене", {"with_genres": "53|80|9648"}, 7.0), "love": ("💞 Романтичне", {"with_genres": "10749"}, 6.9),
            "think": ("🤔 Подумати", {"with_genres": "18|878"}, 7.5), "scary": ("👻 Страшне", {"with_genres": "27"}, 6.6)}
KC_COLS = {"70": ("🎞 Найкращі 70-х", {"primary_release_date.gte": "1970-01-01", "primary_release_date.lte": "1979-12-31", "vote_count.gte": 2000}),
           "80": ("📼 Найкращі 80-х", {"primary_release_date.gte": "1980-01-01", "primary_release_date.lte": "1989-12-31", "vote_count.gte": 2500}),
           "90": ("💿 Найкращі 90-х", {"primary_release_date.gte": "1990-01-01", "primary_release_date.lte": "1999-12-31", "vote_count.gte": 3000}),
           "00": ("📀 Найкращі 2000-х", {"primary_release_date.gte": "2000-01-01", "primary_release_date.lte": "2009-12-31", "vote_count.gte": 3000}),
           "10": ("🎬 Найкращі 2010-х", {"primary_release_date.gte": "2010-01-01", "primary_release_date.lte": "2019-12-31", "vote_count.gte": 3000}),
           "20": ("🆕 Найкращі 2020-х", {"primary_release_date.gte": "2020-01-01", "vote_count.gte": 1500}),
           "ua": ("🇺🇦 Сильне українське кіно", {"with_origin_country": "UA", "vote_count.gte": 30}),
           "pair": ("💑 Культові для вечора вдвох", {"with_genres": "10749,35", "vote_count.gte": 2000}),
           "gems": ("💎 Недооцінені перлини", {"vote_count.gte": 200, "vote_count.lte": 1500, "vote_average.gte": 7.5})}
KC_PROV = r"netflix|megogo|sweet\.?tv|kyivstar|prime video|amazon prime|apple tv|takflix|youtube premium|google play"


ANIME_LANG = {"ja", "zh", "ko", "cn"}
ANIME_CTRY = {"JP", "CN", "KR", "TW", "HK"}


def kino_is_anime(m: dict) -> bool:
    """Аніме й подібне (японська, китайська, корейська анімація) — не показуємо."""
    g = m.get("genre_ids") or [x.get("id") for x in (m.get("genres") or []) if isinstance(x, dict)]
    return 16 in g and (str(m.get("original_language") or "").lower() in ANIME_LANG or bool(set(m.get("origin_country") or []) & ANIME_CTRY))


def kino_cartoon_ok(m: dict, now_year: int) -> bool:
    """Мультфільм (не аніме) — лише свіжий (останні 3 роки) і з високою оцінкою глядачів."""
    y = int(str(m.get("release_date") or m.get("first_air_date") or m.get("y") or "0")[:4] or 0)
    return y >= now_year - 3 and float(m.get("vote_average") or m.get("r") or 0) >= 7.0


def kino_clean(lst: list, now_year: int, n: int | None = None, key=lambda x: x) -> list:
    """Прибирає аніме; мультфільми — лише свіжі топові й не більше ~10% добірки (порядок зберігається)."""
    out, cart, n = [], 0, n or len(lst)
    cap = max(1, round(n * 0.1))
    for x in lst:
        m = key(x)
        if kino_is_anime(m):
            continue
        if 16 in (m.get("genre_ids") or m.get("g") or m.get("gi") or []):
            if not kino_cartoon_ok(m, now_year) or cart >= cap:
                continue
            cart += 1
        out.append(x)
    return out


def _kc_item(m: dict, kind: str = "movie") -> dict:
    return {"id": m.get("id"), "k": kind, "t": (m.get("title") or m.get("name") or "")[:70], "y": str(m.get("release_date") or m.get("first_air_date") or "")[:4],
            "r": round(float(m.get("vote_average") or 0), 1), "v": int(m.get("vote_count") or 0), "g": m.get("genre_ids") or []}


def kino_cats(st: dict, now: datetime) -> None:
    """Пули категорій — раз на тиждень (пʼятниця) або на «🔄 Оновити підбірки»; колекції — раз на місяць."""
    if st.get("kino_v") != 2:                          # v2: без аніме, мультфільми — лише свіжі топові й ≤10% — перезібрати добірки й Кіномэтч
        st["kino_v"] = 2; st["kc_week"] = ""; st["kc_force"] = True; st["kc_cols_m"] = ""; st["match_month"] = ""
    if not (WORKER_MODE and TMDB_KEY) or st.get("kc_week") == f"{now:%G%V}":
        return
    if now.weekday() != 4 and st.get("kc_week") and not st.get("kc_force"):
        return
    st["kc_force"] = False
    base = {"language": "uk-UA", "include_adult": "false", "sort_by": "vote_average.desc"}
    out = {"at": now.strftime("%d.%m"), "moods": {}, "cols": (st.get("kc_cols") if st.get("kc_cols_m") == f"{now:%Y-%m}" else None) or {}, "new": {}, "series": []}
    for k, (title, q, minr) in KC_MOODS.items():         # 🎭 під настрій: топ за оцінкою, від 500 голосів, недавнім — бонус
        items = []
        for pg in (1, 2, 3):
            try:
                for m in kino_clean(tmdb("/discover/movie", **base, **q, **{"vote_count.gte": 500, "vote_average.gte": minr, "page": pg}).get("results", []), now.year, 20):
                    items.append(_kc_item(m))
            except Exception as e:
                print(f"Під настрій {k}: {err_text(e)[:50]}"); break
        for it in items[:60]:                            # тривалість — для фільтра «до 1,5 / 2 год»
            try:
                it["rt"] = int(tmdb(f"/movie/{it['id']}", language="uk-UA").get("runtime") or 0)
            except Exception:
                it["rt"] = 0
        srt = sorted(items[:60], key=lambda x: -(x["r"] + (0.3 if x["y"] >= str(now.year - 3) else 0)))
        out["moods"][k] = {"t": title, "items": kino_clean(srt, now.year, len(srt), key=lambda x: {"genre_ids": x["g"], "release_date": x["y"], "vote_average": x["r"]})}
    if not out["cols"]:                                  # 🏆 колекції — раз на місяць
        for k, (title, q) in KC_COLS.items():
            try:
                res = kino_clean(tmdb("/discover/movie", **base, **q).get("results", []) + tmdb("/discover/movie", **base, **q, page=2).get("results", []), now.year, 20)[:20]
                out["cols"][k] = {"t": title, "items": [_kc_item(m) for m in res]}
            except Exception as e:
                print(f"Колекція {k}: {err_text(e)[:50]}")
        st["kc_cols"], st["kc_cols_m"] = out["cols"], f"{now:%Y-%m}"
    try:                                                 # 🆕 новинки на сервісах: що зʼявилось у каталозі за тиждень
        provs = [p for p in tmdb("/watch/providers/movie", watch_region="UA").get("results", []) if re.search(KC_PROV, p.get("provider_name", ""), re.I)]
        prev = st.get("kc_snap") or {}
        snap = {}
        for p in provs:
            pid, name = str(p["provider_id"]), p["provider_name"]
            cur = []
            for kind in ("movie", "tv"):
                for pg in (1, 2, 3, 4, 5):
                    try:
                        cur += [_kc_item(m, kind) for m in kino_clean(tmdb(f"/discover/{kind}", language="uk-UA", watch_region="UA", with_watch_providers=pid, sort_by="popularity.desc", page=pg).get("results", []), now.year, 20)]
                    except Exception:
                        break
            snap[pid] = [f'{x["k"]}{x["id"]}' for x in cur]
            new_ = [x for x in cur if f'{x["k"]}{x["id"]}' not in set(prev.get(pid) or []) and (x["r"] >= 6.5 or x["v"] >= 300)] if prev.get(pid) else []
            out["new"][name] = new_[:20]
        st["kc_snap"] = snap
    except Exception as e:
        print(f"Новинки на сервісах: {err_text(e)[:60]}")
    try:                                                 # 📺 серіал на вихідні: завершені / міні, 1–2 сезони, ≥7,5
        ser = []
        for pg in (1, 2):
            ser += tmdb("/discover/tv", language="uk-UA", sort_by="vote_average.desc", **{"vote_count.gte": 300, "vote_average.gte": 7.5, "page": pg}).get("results", [])
        good = []
        for m in kino_clean(ser, now.year, 20)[:40]:
            try:
                d = tmdb(f"/tv/{m['id']}", language="uk-UA")
                if (d.get("number_of_seasons") or 9) <= 2 and d.get("status") in ("Ended", "Canceled"):
                    it = _kc_item(m, "tv"); it["s"] = d.get("number_of_seasons"); it["e"] = d.get("number_of_episodes"); good.append(it)
            except Exception:
                pass
        out["series"] = good[:20]
    except Exception as e:
        print(f"Серіал на вихідні: {err_text(e)[:60]}")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=kino_cat.json", out)
        st["kc_week"] = f"{now:%G%V}"
        print(f"Кіно-категорії: настрої {sum(len(v['items']) for v in out['moods'].values())}, колекції {len(out['cols'])}, новинки {sum(len(v) for v in out['new'].values())}, серіали {len(out['series'])}")
    except Exception as e:
        print(f"Кіно-категорії → бот: {err_text(e)[:60]}")


# ---------- 🧴 Аромат і догляд: щомісячне поповнення бази (лише преміальні бренди з білого списку, без дублів) ----------
ARO_BRANDS = re.compile(r"\b(dior|chanel|hermès|hermes|armani|yves saint laurent|ysl|tom ford|creed|givenchy|prada|valentino|gucci|lancôme|lancome|viktor ?& ?rolf|dolce ?& ?gabbana|"
                        r"maison francis kurkdjian|mfk|jo malone|byredo|le labo|diptyque|guerlain|burberry|montblanc|versace|calvin klein|marc jacobs|davidoff|carolina herrera|"
                        r"paco rabanne|rabanne|jean paul gaultier|kenzo|narciso rodriguez|chloé|chloe|bvlgari|cartier|issey miyake|azzaro|boss|hugo boss|mugler|initio|parfums de marly|"
                        r"xerjoff|amouage|maison margiela|replica|clinique|kiehl'?s|la roche-posay|vichy|cerave|avène|avene|bioderma|olaplex|kérastase|kerastase|aesop|baxter of california|"
                        r"proraso|taylor of old bond street|gillette labs|braun|philips|l'occitane|loccitane|caudalie|sisley|shiseido|clarins|dermalogica|the ordinary|paula'?s choice|"
                        r"estée lauder|estee lauder|lancaster|nuxe|uriage|eucerin|ducray|klorane|la mer|origins|moroccanoil|redken|l'oréal professionnel|loreal professionnel|kevin murphy|"
                        r"davines|living proof|king c\.? gillette|gillette|american crew|bulldog|kilian|frederic malle|frédéric malle|penhaligon'?s|acqua di parma|ex nihilo|nishane|"
                        r"zadig ?& ?voltaire|lacoste|ralph lauren|dsquared2|moschino|coach|michael kors|tommy hilfiger|abercrombie|hollister|ck one|escada|nina ricci|cacharel|"
                        r"lancôme|sol de janeiro|kayali|juliette has a gun|memo paris|maison crivelli|vilhelm|frederic|mancera|montale|tiziana terenzi|nasomatto|"
                        r"svr|a-derma|noreva|filorga|sesderma|isdin|heliocare|medik8|drunk elephant|dr\.? jart\+?|laneige|cosrx|beauty of joseon|anua|round lab|skin1004|torriden|"
                        r"weleda|mustela|aveda|bumble and bumble|oribe|briogeo|k18|pureology|wella professionals|schwarzkopf professional|matrix|joico|alfaparf|"
                        r"jack black|lab series|clinique for men|geo\.? f\.? trumper|d\.? ?r\.? harris|truefitt|edwin jagger|merkur|m[uü]hle|feather|the art of shaving|"
                        r"cremo|harry'?s|nivea men|l'oréal men expert|biotherm|lierac|embryolisse|bioderma|la roche posay|avène|elemis|rituals|the inkey list|"
                        r"ziaja|zielinski|mixa|garnier skinactive|neutrogena|dove men|old spice|rexona clinical|vichy homme|biore|kérastase|bjorn axen|nioxin|"
                        r"dercos|phyto|rene furterer|christophe robin|ouai|dyson|panasonic|remington|wahl|valet|epsom)\b", re.I)
ARO_SECT = {"m": ("f", "m", "чоловічі парфуми й туалетні води"), "w": ("f", "w", "жіночі парфуми й туалетні води"), "t": ("f", "t", "аромати для підлітків 14–18 (легкі, доречні в школі)"),
            "d": ("d", "u", "преміальні та аптечні дезодоранти й антиперспіранти (стіки, спреї)"), "s": ("s", "m", "засоби й інструменти для гоління та після гоління"),
            "k": ("k", "u", "догляд за обличчям, тілом і волоссям (дерматологічний і преміальний)")}


def web_hits(q: str):
    """Пошук для перевірки: DuckDuckGo HTML, якщо заблоковано — Bing. Повертає [(url, заголовок)] або None, якщо обидва недоступні."""
    try:
        html = http_text("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(q))
        if "result__a" in html:
            out = []
            for m in re.finditer(r'class="result__a" href="([^"]+)"[^>]*>(.*?)</a>', html):
                href = urllib.parse.unquote(m.group(1)); u = re.search(r"uddg=([^&]+)", href)
                out.append((urllib.parse.unquote(u.group(1)) if u else href, re.sub("<[^>]+>", "", m.group(2))))
            return out
    except Exception:
        pass
    try:
        html = http_text("https://www.bing.com/search?setlang=en&q=" + urllib.parse.quote(q))
        if "b_algo" in html:
            out = []
            for m in re.finditer(r'<li class="b_algo".*?<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
                out.append((_bing_url(m.group(1)), re.sub("<[^>]+>", "", m.group(2))))
            for m in re.finditer(r'<cite[^>]*>(.*?)</cite>', html, re.S):   # видимі адреси результатів — запасне джерело домену
                out.append(("https://" + re.sub(r"^https?://", "", re.sub(r"<[^>]+>|\s|›.*", "", m.group(1))), ""))
            return out
    except Exception:
        pass
    return None


def _bing_url(href: str) -> str:
    """Bing віддає переадресації bing.com/ck/a?…&u=a1<base64url> — дістаємо справжню адресу."""
    import base64
    href = href.replace("&amp;", "&")
    m = re.search(r"[?&]u=a1([^&]+)", href)
    if m:
        try:
            b = m.group(1); b += "=" * (-len(b) % 4)
            return base64.urlsafe_b64decode(b).decode("utf-8", "ignore")
        except Exception:
            pass
    return href


def _aro_found(n: str, care: bool) -> str:
    """Перевірка, що продукт реально існує: пошук → посилання на Fragrantica / Parfumo / Notino / MAKEUP тощо, де в заголовку є бренд.
    «?» — пошук недоступний (не відкидаємо: білий список брендів уже діє); «» — пошук спрацював і нічого не знайшов."""
    brand = (ARO_BRANDS.search(n) or [n.split()[0]])[0]
    hits = web_hits(f'"{n}" ' + ("notino OR makeup.com.ua OR sephora" if care else "fragrantica OR parfumo"))
    if hits is None:
        return "?"
    for href, title in hits:
        if (re.search(AROB_TRUST, href, re.I) and (brand.lower() in (title + " " + href).lower() or not title)) or (re.search(AROB_TRUST, title, re.I) and brand.lower() in title.lower()):
            return href
    return ""


ARO_SUB = {   # підкатегорії по черзі — щоб ШІ не повторював ті самі бестселери
    "s": ["бальзами й лосьйони після гоління", "креми, гелі й мила для гоління", "бритви й леза (класичні, Т-подібні, касетні преміум)", "електробритви й тримери",
          "помазки й аксесуари для гоління", "олії для гоління й засоби від подразнення та врослого волосся", "засоби для бороди (олії, бальзами, шампуні)"],
    "k": ["вмивання й очищення обличчя", "сироватки (вітамін C, ретинол, ніацинамід, кислоти)", "зволожувальні креми для обличчя", "сонцезахисні засоби (SPF) для обличчя",
          "догляд навколо очей", "гелі й олії для душу", "лосьйони й креми для тіла", "шампуні", "кондиціонери й маски для волосся", "незмивний догляд і стайлінг волосся",
          "догляд за руками й ногами", "чоловічий догляд за обличчям", "корейський догляд (K-beauty)", "аптечний догляд для чутливої та атопічної шкіри"],
}
ARO_BASE_N = {"m": 14, "w": 14, "t": 9, "d": 6, "s": 5, "k": 6}   # скільки позицій кожного розділу вже в базовій базі бота
ARO_MIN = 50                                          # мінімум позицій у кожному розділі парфумів
ARO_TARGET = {"m": 50, "w": 50, "t": 50, "d": 50, "s": 50, "k": 60}   # цілі: усюди мінімум 50; обличчя/тіло/волосся — 60 (три підрозділи)


def aroma_monthly(st: dict, now: datetime) -> None:
    if st.get("aro_v") != 2:                           # v2: ціль 50 для дезодорантів і гоління — знову добирати
        st["aro_full"] = False; st["aro_v"] = 2
    filling = not st.get("aro_full") and _time.time() - float(st.get("aro_fill_t") or 0) > 1800   # поки розділи < 50 — кожні ~30 хв
    if not WORKER_MODE or (st.get("aro_month") == f"{now:%Y-%m}" and not st.get("aro_force") and not filling):
        return
    st["aro_fill_t"] = _time.time()
    st["aro_force"] = False
    try:
        ex = http_json(f"{SYNC_URL}/export?key={urllib.parse.quote(SYNC_KEY)}") or {}
        have = [str(x).lower() for x in (ex.get("ar_names") or [])]
        extra = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=aroma_extra.json") or {}
    except Exception as e:
        print(f"Аромати: {err_text(e)[:60]}"); return
    items, banned, added = list(extra.get("items") or []), set(ex.get("ar_ban") or []), 0
    ai_down = False
    for sec, (cat, g, desc) in ARO_SECT.items():
        if ai_down:
            break
        have_sec = ARO_BASE_N.get(sec, 99) + sum(1 for it in items if str(it[0]).startswith(f"x{sec}"))
        need = max(0, ARO_TARGET.get(sec, ARO_MIN) - have_sec) if sec in ARO_BASE_N else 0
        rounds, per = (min(4, -(-need // 12)), 12) if need else (1, 6)   # парфуми: добираємо до 50 (до 4 запитів по 12)
        if not need and st.get("aro_month") == f"{now:%Y-%m}" and not st.get("aro_force"):
            continue                                    # розділ уже повний і цього місяця оновлювався
        for _round in range(rounds):
            sub = ARO_SUB.get(sec) or [""]
            sub_ = sub[(int(st.get("aro_sub_" + sec) or 0) + _round) % len(sub)]
            sec_have = [str(i[3]) for i in items if str(i[0]).startswith(f"x{sec}")]
            prompt = (f"Ти експерт парфумерії й догляду (Україна, {now.year}). Запропонуй до {per} найкращих позицій категорії «{desc}»" + (f", зараз саме підкатегорія: {sub_}" if sub_ else "") +
                      ": лише визнані преміальні, нішеві, професійні або дерматологічні (аптечні) бренди; пріоритет — популярні новинки останніх 10–15 років і визнана класика; "
                      f"лише реальні продукти, що продаються в Україні; повна точна назва продукту (бренд + лінійка + засіб). Не повторюй (уже є): {'; '.join((sec_have + have)[:220])[:4000]}. "
                      "Для кожної: n (бренд і назва, концентрація), y (рік, 0 якщо невідомо або для догляду), se (сезони: «літо», «зима», «весна-осінь», «весна-літо», «осінь-зима» або «усі»), "
                      "a (вік-орієнтир, напр. «25–45»), l (стійкість за відгуками, напр. «висока (8–10 год)» або «—»), no (основні ноти або склад), tg (одне з: «🔥 бестселер», «🏛 класика», «💎 нішевий», «🆕 новинка», "
                      "«💰 ціна/якість», «🧪 дерматологічний», «🧪 аптечний», «💎 преміум»), w (чому в списку, одне речення українською). "
                      'Поверни JSON {"items":[{"n":"","y":0,"se":"","a":"","l":"","no":"","tg":"","w":""}]}.')
            try:
                raw_ = gemini(prompt, json_mode=True, relaxed=True, max_tokens=3000)
                js = json_loose(raw_)
                ARO_LOG.append(f"🤖 {sec}: ШІ ({GEM_STATE.get('src', '?') if raw_ else 'не відповів — ' + GEM_STATE.get('err', '?')}) {len(js.get('items') or [])} кандидатів")
                if not raw_:
                    ai_down = True; break                 # ШІ недоступний (ліміт) — далі не витрачаємо запити, продовжимо в наступний раз
            except Exception:
                js = {}
            real_m = aro_selfcheck([str(x.get("n") or "").strip() for x in (js.get("items") or [])[:per] if isinstance(x, dict)])
            c_dup, c_br = [], []
            for x in (js.get("items") or [])[:per]:
                n = str(x.get("n") or "").strip() if isinstance(x, dict) else ""
                if not n:
                    continue
                if n.lower() in have or n.lower() in [str(i[3]).lower() for i in items]:
                    c_dup.append(n); continue              # дубль
                if not ARO_BRANDS.search(n):
                    c_br.append(n); continue               # бренд не з білого списку
                iid = f"x{sec}{hashlib.md5(n.lower().encode()).hexdigest()[:8]}"   # стабільний ID (між запусками)
                if iid in banned:
                    continue                               # прибране адміністратором — не повертаємо
                if n.lower() not in real_m:
                    ARO_LOG.append(f"↷ самоперевірка ШІ не підтвердила: {n[:50]}"); continue   # вигадане — не додаємо; пошук більше не відсіює
                items.append([iid, g if sec != "d" else ("w" if re.search(r"femme|women|жіноч|mademoiselle|libre|miss", n, re.I) else "m" if re.search(r"homme|men|чолов|sauvage|bleu", n, re.I) else "u"),
                              cat, n[:70], int(x.get("y") or 0), str(x.get("se") or "усі")[:20], str(x.get("a") or "")[:12], str(x.get("l") or "—")[:30],
                              str(x.get("no") or "")[:120], str(x.get("tg") or "🆕 новинка")[:20], str(x.get("w") or "")[:160], now.strftime("%m.%Y")])
                have.append(n.lower()); added += 1
            if c_dup or c_br:
                ARO_LOG.append(f"   {sec}" + (f" · {sub_[:30]}" if sub_ else "") + f": дублі {len(c_dup)}, бренд не з білого списку {len(c_br)}" + (f" ({', '.join(c_br)[:110]})" if c_br else ""))
        if sec in ARO_SUB:
            st["aro_sub_" + sec] = (int(st.get("aro_sub_" + sec) or 0) + rounds) % len(ARO_SUB[sec])   # наступного разу — інші підкатегорії
    st["aro_full"] = all(ARO_BASE_N[k] + sum(1 for it in items if str(it[0]).startswith(f"x{k}")) >= ARO_TARGET.get(k, ARO_MIN) for k in ARO_BASE_N)
    out = {"at": now.strftime("%d.%m.%Y"), "items": items[-600:]}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=aroma_extra.json", out)
        st["aro_month"] = f"{now:%Y-%m}"
        print(f"🧴 Аромати: додано {added}, у додатковій базі {len(out['items'])}")
        ARO_LOG.append(f"🧴 Аромати: додано {added}, у додатковій базі {len(out['items'])}"); aro_log_push(now)
    except Exception as e:
        print(f"Аромати → бот: {err_text(e)[:60]}")


# ---------- 🏆 Аромат і догляд: «Найкращі» — бестселери й визнана класика (по 50 у розділі), раз на рік у лютому (після річних премій і рейтингів) ----------
AROB_SECT = {"m": "чоловічі парфуми (бестселери й визнана класика всіх часів)", "w": "жіночі парфуми (бестселери й визнана класика всіх часів)",
             "t": "аромати для підлітків 14–18 (найпопулярніші й найкраще оцінені)", "face": "догляд за обличчям (вмивання, сироватки, креми, SPF) — найкраще оцінені дерматологами й покупцями",
             "hair": "догляд за волоссям (шампуні, кондиціонери, маски) — найкраще оцінені", "body": "догляд за тілом (гелі для душу, лосьйони, креми) — найкраще оцінені",
             "shave": "гоління й після гоління (бритви, електробритви, піни, бальзами) — найкраще оцінені", "deo": "дезодоранти й антиперспіранти преміум і аптечні — найкраще оцінені"}
AROB_SUB = {"face": ["вмивання", "сироватки", "креми", "SPF", "догляд навколо очей", "маски й пілінги", "K-beauty", "аптечний для чутливої шкіри"],
            "hair": ["шампуні", "кондиціонери", "маски", "незмивний догляд і олії", "професійне відновлення (бондинг)", "проти випадіння й лупи", "стайлінг"],
            "body": ["гелі й олії для душу", "лосьйони й креми", "скраби", "для дуже сухої та атопічної шкіри", "креми для рук", "парфумовані лосьйони й спреї для тіла"],
            "shave": ["бальзами після гоління", "креми й піни", "бритви й леза", "електробритви", "засоби для бороди", "від подразнення"],
            "deo": ["преміум-парфумовані стіки", "антиперспіранти клінічної сили", "натуральні без алюмінію", "аптечні для чутливої шкіри", "спреї"],
            "t": ["легкі свіжі для школи", "солодкі й фруктові", "спортивні", "унісекс", "недорогі від відомих брендів", "body mist і легкі туалетні води"]}
AROB_TRUST = (r"fragrantica|parfumo|basenotes|allure|gq\.com|vogue|elle|harpersbazaar|esquire|byrdie|cosmopolitan|menshealth|womenshealth|fifiawards|fragrancefoundation|"
              r"notino|makeup\.com\.ua|eva\.ua|rozetka|sephora|douglas|lookfantastic|boots\.com|ulta|cultbeauty|cosme|dermstore|paulaschoice|"
              r"nordstrom|macys|neimanmarcus|saksfifthavenue|harrods|selfridges|bloomingdales|libertylondon|johnlewis")


ARO_LOG: list = []


def aro_log_push(now: datetime) -> None:
    if ARO_LOG and WORKER_MODE:
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=aro_log.json", {"at": now.strftime("%d.%m %H:%M"), "lines": ARO_LOG[-25:]})
        except Exception:
            pass


def aro_selfcheck(names: list) -> set:
    """Самоперевірка ШІ: які з назв — реальні продукти (повертає множину підтверджених назв; якщо ШІ не відповів — усі)."""
    if not names:
        return set()
    raw = gemini("Перевір список. Залиш лише реально існуючі продукти (парфуми/засоби догляду), що продаються зараз або є визнаною класикою; "
                 "вигадані, переплутані чи неіснуючі — прибери. Поверни JSON {\"ok\": [точні назви зі списку, які існують]}.\n" + "\n".join(names),
                 json_mode=True, relaxed=True, max_tokens=1500)
    ok = json_loose(raw).get("ok")
    return {str(x).strip().lower() for x in ok} if isinstance(ok, list) and ok else {n.lower() for n in names}


def aroma_best(st: dict, now: datetime) -> None:
    """Раз на рік (з лютого: річні премії Fragrantica Community Awards, Allure Best of Beauty, GQ Grooming Awards, FiFi, підсумки медіа) — 2 розділи за запуск."""
    if not (WORKER_MODE and GEMINI_KEY):
        return
    yr = str(now.year if now.month >= 2 else now.year - 1)
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=aroma_best.json") or {}
    except Exception:
        db = {}
    if db.get("year") != yr or st.pop("arob_force", False):
        db = {"year": yr, "sect": {}, "at": ""}
    if st.get("arob_v") != 2:                          # v2: ширший список брендів + підкатегорії — дати розділам догляду нові спроби
        st["arob_fail"] = {}; st["arob_v"] = 2
    fails = st.setdefault("arob_fail", {})
    st["arob_full"] = all(len(db["sect"].get(k) or []) >= 50 or fails.get(k, 0) >= 3 for k in AROB_SECT) and db.get("year") == yr
    todo = [k for k in AROB_SECT if len(db["sect"].get(k) or []) < 50 and fails.get(k, 0) < 3][:1]   # добираємо до 50 (до 3 спроб без приросту)   # порожні/малі — повторюємо (до 3 спроб); 1 розділ за запуск
    if not todo:
        return
    for k in todo:
        out = list(db["sect"].get(k) or [])            # уже зібране — лишаємо, добираємо решту
        seen = {str(x[0]).lower() for x in out}
        before = len(out)
        for part in (1, 2, 3, 4):                         # менші порції (по 13) — щоб відповідь ШІ не обрізалась
            if len(out) >= 50:
                break
            sub = AROB_SUB.get(k) or []
            sub_ = sub[(len(out) // 13 + part - 1) % len(sub)] if sub else ""
            raw = gemini(f"Ти редактор рейтингу «найкраще з найкращого» ({yr}). Категорія: {AROB_SECT[k]}" + (f", зараз саме: {sub_}" if sub_ else "") +
                         ". Лише визнані преміальні, професійні або аптечні бренди, що продаються в Україні; повна точна назва засобу. "
                         f"Склади список із 13 {'найкращих' if part == 1 else 'наступних (інших, ніж уже названі)'} позицій за визнанням: бестселери, переможці премій "
                         "(Fragrantica Community Awards, FiFi Awards, Allure Best of Beauty, GQ Grooming Awards) і стабільно високі оцінки спільнот і покупців. "
                         + (f"Не повторюй: {', '.join(x[0] for x in out)[:2500]}. " if out else "") +
                         "Для кожної: n (бренд і назва), why (чим визнано — премія/рік, рейтинг або статус, коротко українською), "
                         "notes (ноти або склад/тип, українською), l (стійкість для парфумів або «—»), a (вік-орієнтир), se (сезон для парфумів або «усі»). "
                         'Поверни JSON {"items":[{"n":"","why":"","notes":"","l":"","a":"","se":""}]}', json_mode=True, relaxed=True, max_tokens=6000)
            items = json_loose(raw).get("items", []) or []
            if not raw:
                ARO_LOG.append(f"🤖 «{k}»: ШІ не відповів ({GEM_STATE.get('err', '?')})"); break
            ok_, no_, na_ = 0, 0, 0
            real_ = aro_selfcheck([str(x.get("n") or "").strip() for x in items if isinstance(x, dict)])
            for x in items:
                n = str(x.get("n") or "").strip() if isinstance(x, dict) else ""
                if not n or n.lower() in seen or len(out) >= 50:
                    continue
                if not ARO_BRANDS.search(n) or n.lower() not in real_:
                    no_ += 1; continue                   # не з білого списку брендів або ШІ-самоперевірка не підтвердила
                seen.add(n.lower())
                src = ""
                hits = web_hits(f'"{n}" ' + ("perfume fragrantica" if k in ("m", "w", "t") else "skincare review" if k in ("face", "body", "hair") else "review"))   # джерело: пошук на авторитетних сайтах
                if ok_ + no_ == 0:
                    ARO_LOG.append("🔎 пошук: " + ("недоступний" if hits is None else f"{len(hits)} результатів · " + ", ".join(sorted({re.sub(r'^https?://(www\.)?', '', h).split('/')[0] for h, _ in hits[:6]}))[:120]))
                if hits is None:
                    src = "?"                             # пошук недоступний — не відкидаємо
                else:
                    brand_ = (ARO_BRANDS.search(n) or [n.split()[0]])[0].lower()
                    bdom = re.sub(r"[^a-z]", "", brand_)
                    src = next((h for h, t_ in hits if re.search(AROB_TRUST, h, re.I) or (re.search(AROB_TRUST, t_, re.I) and brand_ in t_.lower())
                                or (len(bdom) >= 4 and bdom in re.sub(r"[^a-z.]", "", h.split("/")[2] if h.count("/") >= 2 else h).replace(".", ""))), "")   # офіційний сайт бренду
                ok_ += 1; na_ += src in ("", "?")              # пошук лише підтверджує (дає посилання); без нього позиція теж додається
                out.append([n[:70], str(x.get("why") or "")[:140], str(x.get("notes") or "")[:120], str(x.get("l") or "—")[:30],
                            str(x.get("a") or "—")[:12], str(x.get("se") or "усі")[:20], "" if src == "?" else src[:200]])
            ARO_LOG.append(f"🤖 «{k}» ч.{part}: ШІ ({GEM_STATE.get('src', '?')}) {len(items)} кандидатів · ✓ {ok_} (без посилання {na_}) · ✗ {no_}")
        db["sect"][k] = out
        if len(out) >= 50:
            fails.pop(k, None)
        elif len(out) - before < 3:
            fails[k] = fails.get(k, 0) + 1                # приросту майже немає — після 3 таких спроб зупиняємось до наступного року
        ARO_LOG.append(f"🏆 Найкращі «{k}»: {len(out)} (+{len(out) - before})" + ("" if len(out) >= 50 else f" — доберу в наступних запусках (без приросту: {fails.get(k, 0)}/3)"))
        print(ARO_LOG[-1])
    db["at"] = now.strftime("%d.%m.%Y")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=aroma_best.json", db)
    except Exception as e:
        print(f"Найкращі → бот: {err_text(e)[:60]}")
    aro_log_push(now)


# ---------- 🎧 Топ плейлистів (Deezer): ~50 категорій, рейтинг «популярність + живість + свіжість + 🔥 тренд», щотижня ----------
PL_UA_ART = ["KALUSH", "Калуш", "Jerry Heil", "Джері Хіл", "Океан Ельзи", "Okean Elzy", "Скрябін", "Skryabin", "MONATIK", "Монатік", "alyona alyona", "TVORCHI", "Klavdia Petrivna",
             "Клавдія Петрівна", "Wellboy", "Антитіла", "Antytila", "Христина Соловій", "Khrystyna Soloviy", "The Hardkiss", "Друга Ріка", "Druha Rika", "Бумбокс", "Boombox",
             "Max Barskih", "Go_A", "Tina Karol", "Тіна Кароль", "Jamala", "Джамала", "Ruslana", "Руслана", "KAZKA", "DakhaBrakha", "ДахаБраха", "Artem Pivovarov", "Артем Пивоваров",
             "YAKTAK", "KOLA", "Nadya Dorofeeva", "Dorofeeva", "SHUM", "Skofka", "Ziferblat", "Melovin", "Kalush Orchestra", "Верка Сердючка", "Verka Serduchka", "Pianoбой", "Злата Огнєвич",
             "Ірина Білик", "Iryna Bilyk", "Plach Yeremiji", "Плач Єремії", "Mad Heads", "Vopli Vidopliassova", "ВВ", "Jinjer", "Latexfauna", "Kola", "Positiff", "LAUD", "Barleben"]
PL_UA_SET = {a.lower() for a in PL_UA_ART}
PL_UA_Q = ["українська музика", "українські пісні", "українські хіти", "нове українське", "топ україна", "хіти україни", "українська попса", "укрпоп", "укр поп",
           "ukrainian music", "ukrainian hits", "ukrainian songs", "ukrainian pop", "ukraine music", "ukraine hits", "ukr pop", "ukrpop", "ukrainska muzyka", "ukrainski pisni",
           "ukrayinska muzyka", "ukrainski khity", "ua hits", "ua music", "music ukraine", "украинская музыка", "украинские песни", "украинские хиты", "top ukraine 2026", "хіти 2026 україна"]
PL_FIT = {"sport", "run", "motiv", "fit_hiit", "fit_box", "fit_dance", "fit_cycle", "fit_stretch", "fit_phonk", "fit_rap", "fit_rock", "fit_edm", "fit_pop", "uafit", "fit_retro"}
PL_FRESH = {"fit_hiit", "fit_phonk", "fit_rap", "fit_edm", "fit_pop", "uafit", "motiv", "new", "e20", "uanew", "rap", "pop", "party", "dance", "edm", "house", "uarap", "kpop", "latin", "sport", "run", "us", "gb", "summer"}   # актуальні — ротація важлива
PL_CATS = {   # ключ: (назва, група, пошукові фрази, ретро — не вимагаємо свіжих додавань, сезон)
    "new": ("🆕 Новинки", "top", ["new music friday", "new releases", "new hits", "новинки"], 0, ""),
    # 🏋️ Для тренувань — за типом (fit) і за жанром (fitg); більші плейлисти (100–400 треків) і популярні треки в пріоритеті
    "sport": ("💪 Силові й зал", "fit", ["gym", "workout", "gym music", "workout music", "gym hits", "gym motivation", "lifting", "bodybuilding", "power workout", "тренування"], 0, ""),
    "run": ("🏃 Біг", "fit", ["running", "running music", "running hits", "running 170 bpm", "jogging"], 0, ""),
    "fit_hiit": ("⚡ HIIT і кардіо", "fit", ["hiit", "cardio workout", "tabata", "fat burning workout", "cardio"], 0, ""),
    "fit_box": ("🥊 Бокс і єдиноборства", "fit", ["boxing workout", "boxing training", "fight music", "mma training"], 0, ""),
    "fit_dance": ("💃 Кардіо-денс і фітнес", "fit", ["dance workout", "fitness dance", "zumba", "aerobics hits"], 0, ""),
    "fit_cycle": ("🚴 Вело й спінінг", "fit", ["indoor cycling", "spinning workout", "cycling music", "cycling"], 0, ""),
    "fit_stretch": ("🧘 Розтяжка й заминка", "fit", ["stretching", "cool down", "post workout", "stretching music"], 0, ""),
    "fit_phonk": ("😈 Gym Phonk", "fitg", ["gym phonk", "phonk workout", "aggressive phonk", "phonk gym"], 0, ""),
    "fit_rap": ("🎤 Реп для залу", "fitg", ["gym rap", "workout rap", "hip hop workout", "rap gym"], 0, ""),
    "fit_rock": ("🤘 Рок і метал для залу", "fitg", ["workout rock", "gym rock", "metal workout", "rock gym"], 0, ""),
    "fit_edm": ("🔊 EDM і техно для тренувань", "fitg", ["workout edm", "techno workout", "edm gym", "cardio edm"], 0, ""),
    "fit_pop": ("🎧 Поп-хіти для тренувань", "fitg", ["workout pop", "pop workout", "gym pop hits", "workout hits"], 0, ""),
    "uafit": ("🇺🇦 Українське для тренувань", "fitg", ["українська музика для тренувань", "спорт українською", "тренування українське", "ukrainian workout", "українська для спортзалу"], 0, ""),
    "fit_retro": ("📼 Ретро для тренувань (80–2000-ні)", "fitg", ["80s workout", "90s workout", "2000s workout", "retro workout"], 1, ""),
    "work": ("💼 Робота й фокус", "mood", ["focus", "deep focus", "work music", "concentration"], 0, ""), "party": ("🕺 Вечірка", "mood", ["party", "party hits", "вечірка"], 0, ""),
    "love": ("💞 Для двох", "mood", ["romantic", "love songs", "sensual", "romance"], 0, ""), "chill": ("😌 Чіл", "mood", ["chill", "chill vibes", "lounge"], 0, ""),
    "sleep": ("🌙 Сон", "mood", ["sleep", "deep sleep", "sleep music"], 0, ""), "road": ("🚗 В дорогу", "mood", ["road trip", "driving", "car music"], 0, ""),
    "morning": ("☕ Ранок", "mood", ["morning", "good morning", "morning coffee"], 0, ""), "yoga": ("🧘 Медитація й йога", "mood", ["meditation", "yoga", "relaxing"], 0, ""),
    "study": ("📚 Навчання", "mood", ["lofi study", "study music", "lofi"], 0, ""), "cook": ("🍳 Готування", "mood", ["cooking", "dinner", "kitchen"], 0, ""),
    "sad": ("🌧 Сумне", "mood", ["sad songs", "sad", "сумні пісні"], 0, ""), "dance": ("💃 Танці вдома", "mood", ["dance hits", "dance", "танці"], 0, ""),
    "gaming": ("🎮 Для ігор", "mood", ["gaming music", "epic gaming", "synthwave"], 0, ""),
    "e60": ("🎷 60–70-ті", "era", ["60s hits", "70s hits", "70s disco"], 1, ""), "e80": ("📼 80-ті", "era", ["80s hits", "80s", "80s pop"], 1, ""),
    "e90": ("💿 90-ті", "era", ["90s hits", "90s", "90s dance"], 1, ""), "e00": ("📀 2000-ні", "era", ["2000s hits", "00s hits", "2000s"], 1, ""),
    "e10": ("📱 2010-ті", "era", ["2010s hits", "2010s"], 1, ""), "e20": ("🔥 Хіти 2020-х", "era", ["2020s hits", "hits 2026", "hits 2025"], 0, ""),
    "rap": ("🎤 Реп", "genre", ["rap", "hip hop", "rap hits"], 0, ""), "pop": ("🎶 Поп", "genre", ["pop hits", "pop"], 0, ""),
    "rock": ("🎸 Рок", "genre", ["rock", "rock hits", "rock classics"], 0, ""), "edm": ("⚡ Електроніка", "genre", ["electronic", "edm"], 0, ""),
    "classic": ("🎻 Класика", "genre", ["classical", "classical music"], 1, ""), "jazz": ("🎺 Джаз і блюз", "genre", ["jazz", "blues"], 1, ""),
    "metal": ("🤘 Метал", "genre", ["metal", "heavy metal"], 0, ""), "house": ("🏠 Хаус і техно", "genre", ["house", "techno", "deep house"], 0, ""),
    "latin": ("🌴 Латина", "genre", ["reggaeton", "latin hits"], 0, ""), "indie": ("🎹 Інді", "genre", ["indie", "alternative"], 0, ""),
    "ost": ("🎬 Саундтреки", "genre", ["soundtrack", "movie soundtrack", "game soundtrack"], 1, ""), "kpop": ("💫 K-pop", "genre", ["kpop", "k-pop"], 0, ""),
    "uanew": ("🆕 Нове українське", "ua", PL_UA_Q + ["KALUSH", "Jerry Heil", "YAKTAK", "KOLA", "Artem Pivovarov", "Klavdia Petrivna", "Wellboy", "TVORCHI", "Nadya Dorofeeva", "SHUM", "Max Barskih", "MONATIK"], 0, ""),
    "ua90": ("📼 Українське 90–2000-х", "ua", ["українські хіти 90", "українська естрада", "ukrainian 2000s", "ukrainian 90s", "українські пісні 2000", "старі українські пісні", "українська класика естради",
             "ukrainski pisni 2000", "ukrainska estrada", "украинская эстрада", "украинские хиты 2000", "Океан Ельзи", "Okean Elzy", "Скрябін", "Skryabin", "Друга Ріка", "Бумбокс", "Ruslana", "Tina Karol", "Ірина Білик", "Верка Сердючка"], 1, ""),
    "uarap": ("🎤 Український реп", "ua", ["український реп", "ukrainian rap", "укр реп", "ukr rap", "реп українською", "ukrainian hip hop", "ukrainskyi rep", "ukrainian drill", "украинский рэп",
             "alyona alyona", "KALUSH", "Skofka", "Positiff", "Kalush Orchestra", "Wellboy", "Барлебен", "Barleben"], 0, ""),
    "uarock": ("🎸 Український рок", "ua", ["український рок", "ukrainian rock", "рок україна", "укр рок", "ukr rock", "ukrainskyi rok", "украинский рок", "ukrainian metal", "ukrainian indie",
             "Океан Ельзи", "Okean Elzy", "Антитіла", "Antytila", "The Hardkiss", "Жадан і Собаки", "Плач Єремії", "Vopli Vidopliassova", "Mad Heads", "Jinjer", "Latexfauna"], 1, ""),
    "uafolk": ("🎻 Фолк і етно", "ua", ["український фолк", "ukrainian folk", "етно україна", "ethno ukraine", "народні пісні", "narodni pisni", "українські народні", "ukrainian ethno",
               "DakhaBrakha", "Go_A", "Kozak System", "Тінь Сонця", "Онука", "ONUKA", "Христина Соловій"], 1, ""),
    "uapatr": ("🇺🇦 Патріотичні", "ua", ["патріотичні пісні", "українські патріотичні", "військові пісні", "ukrainian patriotic", "slava ukraini", "слава україні", "пісні про україну",
               "Kalush Orchestra", "Антитіла", "Скрябін", "Океан Ельзи"], 1, ""),
    "ualove": ("💞 Українська лірика", "ua", ["українська лірика", "романтичні українські пісні", "українські пісні про кохання", "ukrainian love songs", "ліричні пісні",
               "ukrainski pisni pro kohannia", "kohannia", "кохання пісні", "Христина Соловій", "Jerry Heil", "Тіна Кароль"], 1, ""),
    "uaedm": ("⚡ Українська електроніка", "ua", ["ukrainian electronic", "українська електроніка", "ukrainian techno", "ukrainian house", "ukrainian dance", "ARTBAT", "ONUKA",
              "Tvorchi", "Mozgi", "KOLA", "Мавка"], 0, ""),
    "uaindie": ("🎧 Українське інді", "ua", ["ukrainian indie", "українське інді", "укр інді", "ukr indie", "ukrainian alternative", "Latexfauna", "Kurgan & Agregat",
                "Жадан і Собаки", "Один в каное", "Odyn v kanoe", "Хейтспіч"], 0, ""),
    "uaradio": ("📻 Хіти радіо", "ua", ["хіт fm україна", "kiss fm ukraine", "люкс фм", "radio roks", "радіо хіти україна", "українське радіо", "ukraine radio hits", "top 40 ukraine",
                "хіт-парад україна", "hit parade ukraine"], 0, ""),
    "wedding": ("💍 Весілля", "event", ["wedding", "wedding songs", "весілля"], 1, ""), "bday": ("🎂 День народження", "event", ["birthday party", "birthday"], 1, ""),
    "xmas": ("🎄 Новорічне", "event", ["christmas", "christmas songs", "новорічні пісні"], 1, "winter"), "summer": ("☀️ Літо й пляж", "event", ["summer hits", "beach", "summer"], 0, "summer"),
    "kids": ("👶 Для дітей", "event", ["kids songs", "дитячі пісні", "children"], 1, ""),
    # 🔥 18+: музика для настрою — пристрасть, прелюдія, близькість, після, кінк, для закоханих (вічні — без вимоги свіжих треків)
    "x_mood": ("😈 Настрій і пристрасть", "x18", ["horny", "seductive", "sexy songs", "sensual", "sultry", "mood for love", "turn on", "spicy", "hot and sexy"], 1, ""),
    "x_fore": ("🕯 Прелюдія", "x18", ["before sex", "foreplay", "slow jams", "make out", "seduction", "bedroom slow jams", "candle light"], 1, ""),
    "x_sex": ("💋 Для близькості", "x18", ["sex playlist", "songs for sex", "sex music", "bedroom", "love making", "making love", "for sex"], 1, ""),
    "x_after": ("🌙 Після", "x18", ["after sex", "pillow talk", "cuddle", "cuddling songs", "afterglow", "lazy morning in bed"], 1, ""),
    "x_bdsm": ("⛓ BDSM і кінк", "x18", ["bdsm", "kink", "dark sensual", "fifty shades", "dominant", "submissive", "dark erotic"], 1, ""),
    "x_lovers": ("💞 Для закоханих", "x18", ["for lovers", "lovers", "romantic night", "date night", "love songs for couples", "anniversary"], 1, ""),
    "x_massage": ("🛁 Масаж і ванна", "x18", ["sensual massage", "massage music", "bath time", "spa sensual", "tantra"], 1, ""),
    "x_rnb": ("🖤 Чуттєвий R&B", "x18", ["dark rnb", "sensual r&b", "trap soul", "sexy rnb", "late night rnb", "slow rnb"], 1, ""),
    "x_strip": ("💃 Стриптиз і танець", "x18", ["striptease", "pole dance", "lap dance", "burlesque", "sexy dance"], 1, ""),
    "x_tantra": ("🧘 Тантра й медитація", "x18", ["tantra", "tantric music", "tantra meditation", "sacred sexuality", "sensual meditation", "kundalini"], 1, ""),
    "x_sexy": ("🔥 Сексуальність", "x18", ["sexuality", "sexual", "erotic", "eroticism", "sensuality", "sexy vibes", "suxuality"], 1, ""),
    "us": ("🇺🇸 Хіти США", "country", ["usa top", "us hits", "billboard"], 0, ""), "gb": ("🇬🇧 Британія", "country", ["uk hits", "british hits"], 0, ""),
    # ➕ нові: настрої й заняття
    "code": ("💻 Для кодингу", "mood", ["coding music", "programming", "music for coding", "deep focus coding", "lofi coding", "developer playlist"], 1, ""),
    "read": ("📖 Читання", "mood", ["reading music", "music for reading", "book ambient", "reading lofi", "library vibes"], 1, ""),
    "rain": ("🌧 Дощ і затишок", "mood", ["rainy day", "cozy", "rainy mood", "autumn cozy", "cozy evening", "затишок"], 1, ""),
    "happy": ("😊 Гарний настрій", "mood", ["feel good", "happy songs", "good vibes", "happy hits", "позитив", "good mood"], 0, ""),
    "motiv": ("🚀 Мотивація / beast mode", "fitg", ["motivation", "motivational songs", "beast mode", "workout motivation", "мотивація"], 0, ""),
    "night": ("🌃 Нічне місто", "mood", ["night drive", "late night", "midnight city", "night vibes", "nocturnal"], 1, ""),
    "walk": ("🚶 Прогулянка", "mood", ["walking", "city walk", "walk songs", "sunday walk", "walking playlist"], 1, ""),
    "clean": ("🧹 Прибирання", "mood", ["cleaning music", "cleaning songs", "house cleaning", "chores playlist"], 1, ""),
    # ➕ піджанри
    "lofi": ("🎧 Lo-fi", "genre", ["lofi", "lofi hip hop", "chillhop", "lo-fi beats", "lofi chill"], 1, ""),
    "phonk": ("🚘 Phonk", "genre", ["phonk", "drift phonk", "brazilian phonk", "gym phonk", "Kordhell", "INTERWORLD"], 0, ""),
    "synth": ("🌆 Synthwave", "genre", ["synthwave", "retrowave", "outrun", "darksynth", "The Midnight", "FM-84"], 1, ""),
    "deep": ("🌊 Deep і melodic house", "genre", ["deep house", "melodic house", "melodic techno", "afro house", "Anyma", "ARTBAT"], 0, ""),
    "dnb": ("🥁 Drum & bass", "genre", ["drum and bass", "dnb", "liquid dnb", "jungle", "Sub Focus", "Wilkinson"], 0, ""),
    "trance": ("🌀 Транс", "genre", ["trance", "uplifting trance", "progressive trance", "psytrance", "Armin van Buuren"], 1, ""),
    "ifolk": ("🍂 Інді-фолк", "genre", ["indie folk", "folk pop", "acoustic indie", "Bon Iver", "Hozier", "Noah Kahan"], 1, ""),
    "acoustic": ("🪕 Акустика", "genre", ["acoustic", "acoustic covers", "unplugged", "acoustic chill", "акустика"], 1, ""),
    "rnb": ("💜 R&B", "genre", ["rnb", "r&b hits", "rnb 2020s", "rnb classics", "SZA", "The Weeknd"], 0, ""),
    "neosoul": ("🌿 Neo-soul і соул", "genre", ["neo soul", "soul", "nu soul", "Erykah Badu", "D'Angelo", "Jordan Rakei"], 1, ""),
    "jazzhop": ("☕ Jazz-hop", "genre", ["jazz hop", "jazzhop", "nujabes", "jazzy beats", "jazz lofi"], 1, ""),
    "alt": ("🎙 Альтернатива", "genre", ["alternative rock", "alt rock", "alternative", "Arctic Monkeys", "Muse", "Radiohead"], 1, ""),
    "punk": ("⚡ Панк і поп-панк", "genre", ["pop punk", "punk rock", "emo", "Blink-182", "Green Day", "Paramore"], 1, ""),
    "mcore": ("🔥 Металкор", "genre", ["metalcore", "post hardcore", "deathcore", "Bring Me The Horizon", "Architects", "Jinjer"], 1, ""),
    "ambient": ("🌌 Ембієнт", "genre", ["ambient", "dark ambient", "space ambient", "drone", "Brian Eno"], 1, ""),
    "piano": ("🎹 Фортепіано й неокласика", "genre", ["piano", "peaceful piano", "neoclassical", "Ludovico Einaudi", "Ólafur Arnalds", "Max Richter"], 1, ""),
    "epic": ("🎺 Епічна й кінематографічна", "genre", ["epic music", "cinematic", "epic orchestral", "trailer music", "Hans Zimmer", "Two Steps From Hell"], 1, ""),
    "reggae": ("🟢 Реґі", "genre", ["reggae", "roots reggae", "dub", "Bob Marley", "reggae chill"], 1, ""),
    "cntry": ("🤠 Кантрі", "genre", ["country", "country hits", "modern country", "Morgan Wallen", "Zach Bryan"], 0, ""),
    "afro": ("🌍 Afrobeats і амапіано", "genre", ["afrobeats", "amapiano", "afropop", "Burna Boy", "Rema", "Tyla"], 0, ""),
    "disco": ("🪩 Диско й ню-диско", "era", ["disco", "nu disco", "disco classics", "italo disco", "funk disco"], 1, ""),
    # ➕ українське
    "uapop": ("🎶 Український поп", "ua", ["український поп", "ukrainian pop", "укр поп", "ukr pop", "українські поп хіти", "Jerry Heil", "Klavdia Petrivna", "KOLA", "YAKTAK", "Тіна Кароль", "MONATIK", "Артем Пивоваров"], 0, ""),
    "uachill": ("😌 Українське спокійне", "ua", ["українська акустика", "спокійні українські пісні", "ukrainian acoustic", "ukrainian chill", "укр чіл", "Один в каное", "Христина Соловій", "Мелані", "Krechet"], 1, ""),
    "uaparty": ("🕺 Українська вечірка", "ua", ["українська вечірка", "укр дискотека", "ukrainian party", "українські танцювальні", "весела українська музика", "Wellboy", "Michelle Andrade", "Ірина Білик"], 0, ""),
    # ➕ країни
    "pl": ("🇵🇱 Польща", "country", ["polskie hity", "polish hits", "polski rap", "polska muzyka", "Dawid Podsiadło", "Sanah"], 0, ""),
    "de": ("🇩🇪 Німеччина", "country", ["deutsche hits", "deutschrap", "deutsch pop", "german hits", "Apache 207"], 0, ""),
    "es": ("🇪🇸 Іспанія", "country", ["éxitos españa", "spanish hits", "pop español", "musica española", "Aitana", "Quevedo"], 0, ""),
    "tr": ("🇹🇷 Туреччина", "country", ["türkçe pop", "turkish hits", "türkçe hit", "turkish pop", "Tarkan"], 0, ""),
    "jp": ("🇯🇵 Японія", "country", ["j-pop", "city pop", "anime songs", "japanese hits", "YOASOBI", "Fujii Kaze"], 1, ""),
    "fr": ("🇫🇷 Франція", "country", ["french hits", "chanson française"], 0, ""), "it": ("🇮🇹 Італія", "country", ["italian hits", "musica italiana"], 0, ""),
}
PL_SPAM = re.compile(r"follow|promo|submit|free followers|spotify|playlist exchange|curator|\$|💰", re.I)


def _dz(path: str):
    _time.sleep(0.12)                                  # ліміт Deezer — 50 запитів за 5 с
    return http_json("https://api.deezer.com" + path)


PL_ED = re.compile(r"deezer|editor|редакц", re.I)


def pl_rank(p: dict, retro: bool, prev: dict, cat: str = "", relax: bool = False) -> dict | None:
    """Оцінка плейлиста «як у найкращих сервісах»: популярність (згладжена, з поправкою на вік) + живість і ротація + розмір + різноманіття виконавців +
    «золота середина» популярності треків (хіти й перлини разом) + тренд тижня. Без бонусу редакції Deezer — пріоритет плейлистам слухачів."""
    if not isinstance(p, dict) or p.get("error") or not p.get("id"):
        return None
    fans, n, dur = int(p.get("fans") or 0), int(p.get("nb_tracks") or 0), int(p.get("duration") or 0)
    title, desc = str(p.get("title") or ""), str(p.get("description") or "")
    ua = cat.startswith("ua")
    if n < (25 if ua else 40) or n > 3000 or dur < (3600 if ua or relax else 7200) or PL_SPAM.search(title) or PL_SPAM.search(desc[:200]) or fans < (10 if ua or relax else 30):
        return None
    tr = [t for t in ((p.get("tracks") or {}).get("data") or []) if isinstance(t, dict)]
    if len(tr) < 15:
        return None
    adds = [int(t.get("time_add") or 0) for t in tr]
    last = max(adds, default=0)
    days = (_time.time() - last) / 86400 if last else 999
    rot = round(100 * sum(1 for a in adds if a and _time.time() - a <= 90 * 86400) / max(1, len(adds)))   # 🔁 частка треків, доданих за 3 міс.
    an = [str((t.get("artist") or {}).get("name") or "") for t in tr]
    if ua:                                             # справді українське: ≥25% треків від українських виконавців або з українськими літерами
        uas = sum(1 for t, a in zip(tr, an) if a.lower() in PL_UA_SET or re.search(r"[іїєґІЇЄҐ]", str(t.get("title") or "") + a))
        if uas / len(tr) < 0.25:
            return None
    if not retro and days > (365 if relax else 180):
        return None                                    # «мертвий» плейлист — не для сучасних категорій
    if cat == "new" and rot < 15:
        return None
    cnt: dict = {}
    for a in an:
        cnt[a] = cnt.get(a, 0) + 1
    uniq, top = len(cnt), max(cnt.values()) / len(tr)
    if top > 0.5 and len(tr) >= 20:
        return None                                    # один виконавець — фан- чи промо-плейлист лейбла
    div = uniq / len(tr)                               # різноманіття: 1.0 — усі різні
    ranks = sorted(int(t.get("rank") or 0) for t in tr)
    med = ranks[len(ranks) // 2] if ranks else 0
    hits = sum(1 for r in ranks if r >= 700000) / len(ranks) if ranks else 0
    created = str(p.get("creation_date") or "")[:10]
    try:
        age = (datetime.now() - datetime.fromisoformat(created)).days
    except Exception:
        age = 9999
    ed = bool(PL_ED.search(str((p.get("creator") or {}).get("name") or "")))
    pf = prev.get(str(p["id"]))
    trend = round((fans - pf) / pf * 100, 1) if pf and pf > 0 else None
    live = 1.2 if days <= 30 else 0.8 if days <= 90 else 0.4 if days <= 180 else 0
    fpy = fans / max(age / 365, 0.5) if age < 9999 else fans / 5   # 📈 підписники на рік
    pop = 0.55 * math.log10(fans + 50) + 0.45 * math.log10(fpy + 50)   # +50 — згладжування: 3 підписники не «стрибають» над 30
    size = 0.35 if 60 <= n <= 250 else 0.15 if n <= 500 else -0.2 if n <= 1000 else -0.5   # 🎵 найкраще — 60–250 треків (2,5–15 год)
    if cat in PL_FIT:                                  # 🏋️ для тренувань: більше треків (100–400) і популярні треки — у пріоритеті
        if n < (30 if ua else 40 if relax else 50):
            return None
        size = 0.6 if 100 <= n <= 400 else 0.25 if n < 100 else 0.2 if n <= 700 else -0.3
        size += 0.35 if med >= 500000 else 0.15 if med >= 250000 else 0
    mix = 0.4 if 0.15 <= hits <= 0.75 else 0 if hits < 0.15 and med >= 200000 else -0.35   # 💎 хіти + перлини; лише чарт — клон, лише невідоме — підозріло
    dv = 0.5 * min(1.0, div / 0.7) - (0.3 if top > 0.25 else 0)
    if retro:                                          # «вічні» категорії: дата й ротація не важливі
        sc = pop + 0.4 + size + mix + dv
    else:
        sc = pop + live + (min(rot, 50) / 50 * (1.2 if cat in PL_FRESH else 0.5)) + (0.3 if age <= 365 else 0) + size + mix + dv + (min(max(trend or 0, 0), 20) / 10)
    arts = []
    for a in an[:30]:
        if a and a not in arts:
            arts.append(a)
    pv = next((t.get("preview") for t in tr if t.get("preview")), "")
    return {"id": p["id"], "t": title[:70], "u": str((p.get("creator") or {}).get("name") or "")[:30], "ed": ed, "fans": fans, "n": n, "h": round(dur / 3600, 1),
            "cy": created[:4], "age": age, "days": int(days), "rot": rot, "tr": trend, "sc": round(sc, 2), "art": arts[:5], "na": uniq if len(tr) >= n else round(div * n),
            "pv": pv, "pt": (tr[0].get("title") if tr else "")[:50], "_ids": {t.get("id") for t in tr[:150]}, **({"rx": 1} if relax else {})}


def pl_pick(items: list, k: str) -> list:
    """Фінальний топ: без клонів (≥60% спільних треків), ≤2 від одного автора, ≤3 офіційних (редакція Deezer) — решта від слухачів."""
    items.sort(key=lambda x: -x["sc"])
    out, by_u, n_ed = [], {}, 0
    for x in items:
        if any(len(x["_ids"] & y["_ids"]) / max(1, min(len(x["_ids"]), len(y["_ids"]))) >= 0.6 for y in out):
            continue
        u = x["u"].lower()
        if by_u.get(u, 0) >= 2 or (x["ed"] and n_ed >= 3):
            continue
        by_u[u] = by_u.get(u, 0) + 1; n_ed += 1 if x["ed"] else 0
        out.append(x)
        if len(out) >= 25:
            break
    return [{kk: vv for kk, vv in x.items() if kk != "_ids"} for x in out]


def pl_build(st: dict, now: datetime) -> None:
    """До 4 категорій за запуск (поки є час); повне коло (~100 категорій) — раз на тиждень, за кілька годин."""
    if not WORKER_MODE:
        return
    wk = f"{now:%G%V}"
    done = st.setdefault("pl_done", {})
    if done.get("_wk") != wk or st.get("pl_v") != 5:   # новий тиждень або нова версія рейтингу — збираємо все заново
        done.clear(); done["_wk"] = wk; st["pl_v"] = 5
    if st.get("pl_fitv") != 2:                         # 🏋️ нова логіка відбору для тренувань — перезбираємо лише ці категорії
        for k_ in PL_FIT:
            done.pop(k_, None)
        st["pl_fitv"] = 2
    todo = sorted([k for k in PL_CATS if k not in done], key=lambda k: (k not in PL_FIT, not k.startswith("ua"), not k.startswith("x_")))[:4]   # 🏋️ тренування — першими   # українські й 18+ — першими
    if not todo:
        return
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=pl.json") or {}
        hist = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=pl_hist.json") or {}
    except Exception:
        db, hist = {}, {}
    db.setdefault("cats", {})
    from concurrent.futures import ThreadPoolExecutor

    def _get(pid):
        _time.sleep(0.4)                               # 4 потоки × 0.4 с ≈ 10 запитів/с — у межах ліміту Deezer (50 за 5 с)
        try:
            return http_json(f"https://api.deezer.com/playlist/{pid}")
        except Exception:
            return None
    for k in todo:
        if not budget_ok(100):
            break
        title, grp, qs, retro, season = PL_CATS[k]
        ids, by_user = [], {}
        mn = 25 if k.startswith("ua") else 40
        for qi, q in enumerate(qs):
            for idx in ((0, 50) if qi < 2 else (0,)):  # перші 2 фрази — дві сторінки (до 100 результатів)
                try:
                    for x in (_dz("/search/playlist?" + urllib.parse.urlencode({"q": q, "limit": 50, "index": idx})).get("data") or []):
                        u_ = str(((x.get("user") or {}).get("id")) or "")
                        if x.get("id") in ids or not (mn <= int(x.get("nb_tracks") or 0) <= 3000) or PL_SPAM.search(str(x.get("title") or "")) or by_user.get(u_, 0) >= 4:
                            continue
                        by_user[u_] = by_user.get(u_, 0) + 1; ids.append(x["id"])
                except Exception as e:
                    print(f"Deezer пошук «{q}»: {err_text(e)[:50]}")
        if k == "new":
            try:
                ids += [x["id"] for x in (_dz("/chart/0/playlists?limit=50").get("data") or []) if x.get("id") not in ids]
            except Exception:
                pass
        items, raw = [], []
        with ThreadPoolExecutor(4) as ex_:
            for p in ex_.map(_get, ids[:(200 if k.startswith("ua") or k in PL_FIT else 150)]):
                if p:
                    raw.append(p)
                r = pl_rank(p, bool(retro), hist, k) if p else None
                if r:
                    items.append(r)
        top = pl_pick(items, k)
        if k in PL_FIT and len(top) < 15:              # 🏋️ мало якісних — другий прохід з мʼякшими порогами (живий ≤ 1 року, ≥ 10 підписників), з невеликим штрафом
            got = {x["id"] for x in items}
            for p in raw:
                r = pl_rank(p, bool(retro), hist, k, relax=True) if p.get("id") not in got else None
                if r:
                    r["sc"] = round(r["sc"] - 0.3, 2); items.append(r)
            top = pl_pick(items, k)
            print(f"🎧 «{title}»: мало якісних — мʼякший відбір, тепер {len(top)}")
        db["cats"][k] = {"t": title, "g": grp, "s": season, "at": now.strftime("%d.%m"), "items": top}
        done[k] = 1
        print(f"🎧 Плейлисти «{title}»: кандидатів {len(ids)}, пройшли якість {len(items)}, у топі {len(top)} (від слухачів {sum(1 for x in top if not x['ed'])})")
    db["at"] = now.strftime("%d.%m.%Y"); db["n"] = len(PL_CATS)
    for k_ in [k_ for k_ in db["cats"] if k_ not in PL_CATS]:
        del db["cats"][k_]
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=pl.json", db)
        if len([k for k in PL_CATS if k in done]) == len(PL_CATS):     # коло завершено — фіксуємо підписників для тренду наступного тижня
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=pl_hist.json",
                      {str(x["id"]): x["fans"] for c in db["cats"].values() for x in c.get("items", [])})
    except Exception as e:
        print(f"Плейлисти → бот: {err_text(e)[:60]}")



# ---------- 🔴 YouTube Music: топ плейлистів для тренувань (YouTube Data API, ключ YT_KEY; ~230 од. квоти на категорію, 3 категорії за запуск, раз на тиждень) ----------
YT_PL_FILE = "plyt.json"
YT_UNITS: dict = {}


YT_PL_UNITS_DAY = 6000                               # ліміт квоти саме на плейлисти (з 10 000/добу) — решті функцій YouTube лишається запас


def _ytapi(path: str, **q) -> dict:
    q["key"] = YT_KEY
    u = YT_UNITS.setdefault("n", 0); YT_UNITS["n"] = u + (100 if path == "search" else 1)
    return http_json(f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode(q))


def yt_fit_build(st: dict, now: datetime) -> None:
    """Плейлисти YouTube (відкриваються в YouTube Music) для всіх категорій Музики (тренування — першими, 18+ — ні): пошук → розмір, підписники каналу,
    медіана переглядів і частка лайків перших 10 треків, свіжість останнього доданого → топ-10, ≤ 2 від каналу, без спаму й клонів."""
    if not (WORKER_MODE and YT_KEY):
        return
    wk = f"{now:%G%V}"
    done = st.setdefault("ytpl_done", {})
    if done.get("_wk") != wk:
        done.clear(); done["_wk"] = wk
    day, qd = now.date().isoformat(), st.setdefault("ytpl_units", {})
    if qd.get("d") != day:
        qd.clear(); qd.update({"d": day, "n": 0})
    if qd["n"] >= YT_PL_UNITS_DAY:
        return
    yt_x = {"x_mood", "x_fore", "x_sex", "x_tantra", "x_massage", "x_after", "x_bdsm"}   # 🎶 18+: топ YouTube Music лише для «Музики для близькості»
    todo = sorted([k for k in PL_CATS if k not in done and (not k.startswith("x_") or k in yt_x)], key=lambda k: (k not in PL_FIT, not k.startswith("x_"), not k.startswith("ua")))[:3]
    if not todo:
        return
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name={YT_PL_FILE}") or {}
    except Exception:
        db = {}
    db.setdefault("cats", {})
    for k in todo:
        if qd["n"] + YT_UNITS.get("n", 0) >= YT_PL_UNITS_DAY:
            break
        title, _, qs, retro, _ = PL_CATS[k]
        ua = k.startswith("ua")
        try:
            ids = []
            for q in qs[:2]:
                r = _ytapi("search", part="snippet", type="playlist", q=q, maxResults=25, regionCode="UA", **({"relevanceLanguage": "uk"} if ua else {}))
                ids += [x["id"]["playlistId"] for x in r.get("items", []) if x.get("id", {}).get("playlistId") and x["id"]["playlistId"] not in ids]
            pls = []
            for i in range(0, len(ids), 50):
                pls += _ytapi("playlists", part="snippet,contentDetails", id=",".join(ids[i:i + 50]), maxResults=50).get("items", [])
            pls = [p for p in pls if 20 <= int((p.get("contentDetails") or {}).get("itemCount") or 0) <= 600 and not PL_SPAM.search(p["snippet"].get("title", ""))]
            chs = list({p["snippet"]["channelId"] for p in pls})
            subs = {}
            for i in range(0, len(chs), 50):
                for c in _ytapi("channels", part="statistics", id=",".join(chs[i:i + 50]), maxResults=50).get("items", []):
                    subs[c["id"]] = int((c.get("statistics") or {}).get("subscriberCount") or 0)
            pls.sort(key=lambda p: -(subs.get(p["snippet"]["channelId"], 0) + 1) * min(int(p["contentDetails"]["itemCount"]), 300))
            cand, vid_of = [], {}
            for p in pls[:20]:                          # перші 10 треків: дата додавання + перегляди
                try:
                    it = _ytapi("playlistItems", part="snippet,contentDetails", playlistId=p["id"], maxResults=10).get("items", [])
                except Exception:
                    continue
                vids = [x["contentDetails"]["videoId"] for x in it if x.get("contentDetails", {}).get("videoId")]
                added = max((x["snippet"].get("publishedAt", "")[:10] for x in it), default="")
                if len(vids) < 5:
                    continue
                vid_of[p["id"]] = vids; cand.append((p, added))
            allv = [v for vs in vid_of.values() for v in vs]; views, likes = {}, {}
            for i in range(0, len(allv), 50):
                for v in _ytapi("videos", part="statistics", id=",".join(allv[i:i + 50]), maxResults=50).get("items", []):
                    views[v["id"]] = int((v.get("statistics") or {}).get("viewCount") or 0)
                    likes[v["id"]] = int((v.get("statistics") or {}).get("likeCount") or 0)
            items, seen_sets, by_ch = [], [], {}
            for p, added in cand:
                vs = sorted(views.get(v, 0) for v in vid_of[p["id"]]); med = vs[len(vs) // 2] if vs else 0
                lr = sorted(likes.get(v, 0) / views[v] for v in vid_of[p["id"]] if views.get(v, 0) > 1000); lk = lr[len(lr) // 2] if lr else 0   # 👍 медіана лайків / переглядів
                n = int(p["contentDetails"]["itemCount"]); ch = p["snippet"]["channelId"]
                try:
                    days = (now.date() - datetime.fromisoformat(added).date()).days if added else 999
                except Exception:
                    days = 999
                sc = 0.5 * math.log10(subs.get(ch, 0) + 100) + 0.8 * math.log10(med + 100) + (0.4 if 50 <= n <= 300 else 0.15 if n < 50 else 0.1) + \
                    (0.3 if retro else 0.5 if days <= 180 else 0.2 if days <= 365 else 0) + \
                    (0.3 if lk >= 0.02 else 0.15 if lk >= 0.01 else -0.3 if lr and lk < 0.003 else 0)   # якість: багато лайків — живі слухачі, мало — накрутка/спам
                items.append({"id": p["id"], "t": p["snippet"].get("title", "")[:70], "u": p["snippet"].get("channelTitle", "")[:30], "n": n, "subs": subs.get(ch, 0),
                              "med": med, "lk": round(lk * 100, 1), "upd": added, "sc": round(sc, 2), "_v": set(vid_of[p["id"]]), "_ch": ch})
            items.sort(key=lambda x: -x["sc"]); top = []
            for x in items:
                if by_ch.get(x["_ch"], 0) >= 2 or any(len(x["_v"] & y) >= 6 for y in seen_sets):
                    continue
                by_ch[x["_ch"]] = by_ch.get(x["_ch"], 0) + 1; seen_sets.append(x["_v"])
                top.append({kk: vv for kk, vv in x.items() if not kk.startswith("_")})
                if len(top) >= 10:
                    break
            db["cats"][k] = {"t": title, "at": now.strftime("%d.%m"), "items": top}
            done[k] = 1
            print(f"🔴 YouTube-плейлисти «{title}»: кандидатів {len(ids)}, перевірено {len(cand)}, у топі {len(top)}")
        except Exception as e:
            print(f"🔴 YouTube-плейлисти «{title}»: {err_text(e)[:80]}")
            if "quota" in err_text(e).lower():
                break
    qd["n"] += YT_UNITS.get("n", 0); YT_UNITS["n"] = 0
    for k_ in [k_ for k_ in db["cats"] if k_ not in PL_CATS]:
        del db["cats"][k_]
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name={YT_PL_FILE}", db)
    except Exception as e:
        print(f"YouTube-плейлисти → бот: {err_text(e)[:60]}")

# ---------- 🧑‍💻 Радар вакансій: DOU + Djinni (RSS) → дата-інженери, аналітики, BI, Oracle/PL/SQL, DWH/ETL; оцінка збігу — у боті за стеком кожного ----------
JOB_DOU = ["https://jobs.dou.ua/vacancies/feeds/?category=Data%20Engineer", "https://jobs.dou.ua/vacancies/feeds/?category=Data%20Science",
           "https://jobs.dou.ua/vacancies/feeds/?category=Analyst", "https://jobs.dou.ua/vacancies/feeds/?category=DBA"] + \
          [f"https://jobs.dou.ua/vacancies/feeds/?search={urllib.parse.quote(q)}" for q in ("oracle", "pl/sql", "power bi", "informatica", "dwh", "data engineer", "data analyst", "bi developer", "etl")]
JOB_DJ = [f"https://djinni.co/jobs/rss/?primary_keyword={urllib.parse.quote(k)}" for k in ("Data Engineer", "Data Analyst", "SQL / DBA", "Business Analyst")] + \
         [f"https://djinni.co/jobs/rss/?keywords={urllib.parse.quote(k)}" for k in ("oracle", "power bi", "informatica", "pl/sql", "dwh")]
JOB_DIRS = {   # напрям: (категорії DOU, пошук DOU, пошук Djinni, фільтр назви для пошукових стрічок) — збираємо лише ті, що хтось обрав
    "py": (["Python"], [], ["python"], r"python|django|fastapi|flask|back ?end"),
    "java": (["Java"], [], ["java"], r"\bjava\b|spring|kotlin|back ?end"),
    "front": (["Front End"], [], ["react", "angular", "vue"], r"front|react|angular|vue|javascript|typescript|\bjs\b|web"),
    "node": (["Node.js"], [], ["node.js"], r"node|back ?end|full ?stack|javascript|typescript"),
    "net": ([".NET"], [], [".net"], r"\.net|c#|asp"),
    "php": (["PHP"], [], ["php"], r"php|laravel|symfony|wordpress|magento"),
    "go": (["Golang"], [], ["golang"], r"\bgo\b|golang"),
    "cpp": (["C++"], [], ["c++"], r"c\+\+|embedded|firmware"),
    "mob": (["iOS/macOS", "Android", "Flutter"], [], ["ios", "android", "flutter"], r"ios|android|swift|kotlin|flutter|mobile|react native"),
    "qa": (["QA"], [], ["qa"], r"\bqa\b|\baqa\b|test|sdet|quality|тестув"),
    "ops": (["DevOps", "Sysadmin"], [], ["devops"], r"devops|\bsre\b|sysadmin|system admin|cloud|platform|infrastructure|kubernetes|адміністратор"),
    "ml": (["Data Science"], ["machine learning"], ["machine learning"], r"data scien|machine learning|\bml\b|\bai\b|llm|computer vision|\bnlp\b|deep learning"),
    "sec": (["Security"], [], ["security"], r"security|pentest|\bsoc\b|secops|кібер|безпек"),
    "design": (["Design"], [], ["ui/ux"], r"design|дизайн|\bux\b|\bui\b|figma"),
    "pm": (["Project Manager", "Product Manager"], [], ["project manager", "product manager"], r"project|product|manager|owner|scrum|delivery|менеджер"),
    "ba": (["Analyst"], ["business analyst"], ["business analyst"], r"business analyst|бізнес[- ]аналіт|system analyst|системн\w* аналіт"),
    "mkt": (["Marketing"], [], ["marketing"], r"market|маркет|\bseo\b|\bsmm\b|\bppc\b|content|контент|growth|brand|бренд"),
    "sales": (["Sales"], [], ["sales"], r"sales|продаж|account|business development|\bbdm?\b|lead gen"),
    "hr": (["HR"], [], ["recruiter"], r"\bhr\b|recruit|рекрут|talent|people|персонал"),
    "sup": (["Support"], [], ["support"], r"support|підтримк|customer|helpdesk|service desk"),
    "game": ([], ["unity", "gamedev"], ["unity", "unreal"], r"unity|unreal|game|ігор|гейм"),
}
JOB_LVL = (("j", r"\bjunior|\bjr\b|trainee|intern|стаж|початків|молодш"), ("l", r"\blead\b|\bhead\b|principal|architect|\bcto\b|director|керівник|тімлід|тім-лід"),
           ("s", r"senior|\bsr\b|старш|провідн"))
def job_lvl(t: str) -> str:
    return next((k for k, rx in JOB_LVL if re.search(rx, t, re.I)), "m")
def job_h(s_: str) -> str:   # djb2 — однаково з воркером (назва файла для власного ключового слова)
    h = 5381
    for ch in s_.strip().lower():
        h = (h * 33 + ord(ch)) & 0xFFFFFFFF
    return format(h, "08x")
JOB_SKILLS = {"oracle": r"\boracle\b", "pl/sql": r"pl\s*/\s*sql|plsql", "sql": r"\bsql\b", "t-sql": r"t-?sql|ms ?sql|sql server", "postgresql": r"postgre", "power bi": r"power\s*bi",
              "dax": r"\bdax\b", "tableau": r"tableau", "qlik": r"\bqlik", "looker": r"\blooker\b", "informatica": r"informatica", "ssis": r"\bssis\b", "ssrs": r"\bssrs\b|report builder|paginated",
              "etl": r"\betl\b|\belt\b", "dwh": r"\bdwh\b|data ?warehouse|сховищ", "airflow": r"airflow", "spark": r"\bspark\b|pyspark", "databricks": r"databricks", "snowflake": r"snowflake",
              "dbt": r"\bdbt\b", "bigquery": r"bigquery", "redshift": r"redshift", "aws": r"\baws\b", "azure": r"\bazure\b", "gcp": r"\bgcp\b|google cloud", "python": r"\bpython\b",
              "kafka": r"\bkafka\b", "excel": r"\bexcel\b", "clickhouse": r"clickhouse", "data vault": r"data ?vault", "kimball": r"kimball|star schema|зірков",
              "java": r"\bjava\b", "kotlin": r"kotlin", "spring": r"\bspring\b", "javascript": r"javascript|\bjs\b", "typescript": r"typescript", "react": r"\breact\b(?! native)",
              "angular": r"angular", "vue": r"\bvue", "node.js": r"node\.?js", "next.js": r"next\.?js", ".net": r"\.net\b|asp\.net", "c#": r"c#", "php": r"\bphp\b", "laravel": r"laravel",
              "symfony": r"symfony", "wordpress": r"wordpress", "golang": r"golang|\bgo\b(?: developer|lang|\))", "c++": r"c\+\+", "rust": r"\brust\b", "ruby": r"\bruby\b|rails", "swift": r"\bswift\b",
              "android": r"android", "ios": r"\bios\b", "flutter": r"flutter|\bdart\b", "react native": r"react native", "docker": r"docker", "kubernetes": r"kubernetes|\bk8s\b",
              "terraform": r"terraform", "ansible": r"ansible", "linux": r"linux", "ci/cd": r"ci/cd|jenkins|gitlab ci|github actions", "selenium": r"selenium", "cypress": r"cypress",
              "playwright": r"playwright", "postman": r"postman", "api testing": r"api test|rest assured", "manual testing": r"manual (?:qa|test)|ручн\w* тест", "jira": r"\bjira\b",
              "pytorch": r"pytorch", "tensorflow": r"tensorflow|keras", "llm": r"\bllm|\bgpt|langchain|\brag\b", "nlp": r"\bnlp\b", "computer vision": r"computer vision|opencv",
              "pandas": r"pandas", "django": r"django", "fastapi": r"fastapi", "flask": r"\bflask\b", "mongodb": r"mongo", "redis": r"\bredis\b", "mysql": r"mysql", "graphql": r"graphql",
              "microservices": r"microservice|мікросерв", "figma": r"figma", "ui/ux": r"\bux\b|\bui\b|ui/ux", "photoshop": r"photoshop|adobe", "seo": r"\bseo\b", "ppc": r"\bppc\b|google ads|facebook ads|meta ads",
              "smm": r"\bsmm\b|social media", "crm": r"\bcrm\b|salesforce|hubspot", "b2b": r"\bb2b\b", "scrum": r"scrum|agile|kanban", "unity": r"\bunity\b", "unreal": r"unreal",
              "english": r"upper[- ]intermediate|advanced english|fluent english|англійськ"}
JOB_ROLE = re.compile(r"data ?engineer|data ?analyst|аналітик даних|bi\b|business intelligence|power ?bi|dwh|etl|oracle|pl/?sql|sql|dba|database|analytics engineer|reporting|звітн|data ?warehouse|big data|data ?architect", re.I)
JOB_TEL = re.compile(r"kyivstar|київстар|lifecell|лайфсел|vodafone|водафон|ukrtelecom|укртелеком|datagroup|volia|воля|triolan|telecom|телеком|оператор зв|mobile operator|мобільн\w+ оператор", re.I)


def _job_rss(url: str) -> list:
    import xml.etree.ElementTree as ET
    root = ET.fromstring(http_text(url))
    out = []
    for it in list(root.iter("item"))[:60]:
        g = lambda t: (it.findtext(t) or "").strip()
        out.append({"t": g("title"), "l": g("link").split("?utm")[0], "d": g("description"), "pd": g("pubDate")})
    return out


JOB_KW_SYN = [["teamlead", "team lead", "team-lead", "тимлид", "тімлід", "тимлід"], ["techlead", "tech lead", "tech-lead", "техлид", "техлід"],
              ["frontend", "front-end", "front end", "фронтенд"], ["backend", "back-end", "back end", "бекенд", "бэкенд"],
              ["fullstack", "full-stack", "full stack", "фулстек"], ["devops", "dev ops", "девопс"], ["qa", "тестувальник", "тестировщик"],
              ["power bi", "powerbi", "павер бі"], ["data engineer", "дата інженер", "дата инженер"], ["support", "підтримка", "поддержка", "саппорт"],
              ["lead", "teamlead", "techlead", "лід", "лид"]]


def job_kw_vars(w: str) -> list[str]:
    """Своє слово → варіанти написання (разом / з пробілом / дефісом / укр. / рос.) — для пошуку й перевірки."""
    n = re.sub(r"\s+", " ", str(w).lower().strip())
    g = next((x for x in JOB_KW_SYN if n in x or n.replace("-", " ") in x or n.replace(" ", "") in x), None)
    return list(dict.fromkeys([n] + (g or [])))


def job_kw_rx(w: str) -> str:
    """Ціле слово/фраза: «team lead» = «teamlead» = «team-lead»; «lead» не ловить «leader»/«leading»."""
    parts = []
    for v in job_kw_vars(w):
        e = re.escape(v).replace("\\ ", " ").replace("\\-", "-")
        e = re.sub(r"[ \-]+", r"[\\s\\-]*", e)
        parts.append(e)
    return r"(?<![a-zа-яіїєґ0-9])(?:" + "|".join(parts) + r")(?![a-zа-яіїєґ0-9])"


def jobs_dirs_build(st: dict, now: datetime, need: dict) -> None:
    """Напрями, які обрали користувачі (ІТ-ролі з DOU і Djinni) + їхні власні ключові слова → jobs_d_<напрям>.json."""
    plan = [(k, JOB_DIRS[k]) for k in (need.get("dirs") or []) if k in JOB_DIRS]
    plan += [("k" + job_h(w), ([], job_kw_vars(w)[:2], job_kw_vars(w)[:2], job_kw_rx(w))) for w in (need.get("kw") or [])[:25] if str(w).strip()]
    lbl = {"k" + job_h(w): f"слово «{str(w).strip()[:30]}»" for w in (need.get("kw") or [])[:25] if str(w).strip()}
    for k, (cats, dsearch, djk, rx) in plan:
        seen_ = 0
        if not budget_ok(150):
            print("🧑‍💻 Вакансії: напрями — решта наступного запуску"); break
        try:
            db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=jobs_d_{k}.json") or {}
        except Exception:
            db = {}
        items, n_new, bad = {x["id"]: x for x in (db.get("items") or [])}, 0, 0
        feeds = [("dou", f"https://jobs.dou.ua/vacancies/feeds/?category={urllib.parse.quote(c_)}", False) for c_ in cats] + \
                [("dou", f"https://jobs.dou.ua/vacancies/feeds/?search={urllib.parse.quote(q)}", True) for q in dsearch] + \
                [("djinni", f"https://djinni.co/jobs/rss/?keywords={urllib.parse.quote(q)}", True) for q in djk]
        for src, u, flt in feeds:
            try:
                rows = _job_rss(u)
            except Exception as e:
                bad += 1; continue
            seen_ += len(rows)
            for r in rows:
                if not r["l"] or not r["t"]:
                    continue
                jid = src[:2] + hashlib.md5(r["l"].encode()).hexdigest()[:10]
                if jid in items:
                    continue
                if flt and not re.search(rx, r["t"] + (" " + r["d"][:1500] if k.startswith("k") else ""), re.I):   # пошук — посада в назві (своє слово — і в описі)
                    continue
                x = job_item(src, r, now, jid); x["dir"] = k; items[jid] = x; n_new += 1
        old = (now - timedelta(days=21)).strftime("%Y-%m-%d")
        keep = sorted((x for x in items.values() if x["add"][:10] >= old), key=lambda x: x["add"], reverse=True)[:200]
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=jobs_d_{k}.json", {"at": now.strftime("%d.%m %H:%M"), "items": keep})
        except Exception as e:
            print(f"Вакансії {k} → бот: {err_text(e)[:60]}")
        print(f"🧑‍💻 Вакансії {lbl.get(k, '«' + k + '»')}: у стрічках {seen_}, нових {n_new}, у базі {len(keep)}{f', стрічок з помилкою {bad}' if bad else ''}")
    st["jobs_nv"] = need.get("v")


def job_item(src: str, r: dict, now: datetime, jid: str) -> dict:
    desc = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", r["d"]))).strip()
    blob = (r["t"] + " " + desc).lower()
    title, co, city = r["t"], "", ""
    m = re.match(r"(.+?)\s+в\s+(.+?)(?:,\s*(.+))?$", r["t"])            # DOU: «Посада в Компанія, Київ, віддалено»
    if src == "dou" and m:
        title, co, city = m.group(1), m.group(2), m.group(3) or ""
    sal = (re.findall(r"\$\s?\d[\d\s]*(?:[–-]\s?\$?\s?\d[\d\s]*)?|\d[\d\s]*\s?[–-]\s?\d[\d\s]*\s?\$|до \$?\d[\d\s]*\$?", r["t"] + " " + desc[:300]) or [""])[0].strip()
    if src == "djinni" and not co:
        mc = re.search(r"(?:Компанія|Company)[:\s]+([^\n.,]{2,40})", desc); co = mc.group(1).strip() if mc else ""
    if not city:
        mc = re.search(r"\b(Київ|Kyiv|Львів|Lviv|Харків|Дніпро|Одеса|віддалено|remote|Remote)\b", desc[:400]); city = mc.group(1) if mc else ""
    try:
        import email.utils
        ts = email.utils.parsedate_to_datetime(r["pd"]).strftime("%Y-%m-%d %H:%M") if r["pd"] else now.strftime("%Y-%m-%d %H:%M")
    except Exception:
        ts = now.strftime("%Y-%m-%d %H:%M")
    return {"id": jid, "t": title[:110], "co": co[:50], "city": city[:40], "l": r["l"], "src": src, "sal": sal[:30], "kw": [k for k, rx in JOB_SKILLS.items() if re.search(rx, blob)],
            "tel": 1 if JOB_TEL.search(blob) else 0, "lv": job_lvl(title), "ts": ts, "add": now.strftime("%Y-%m-%d %H:%M"), "ds": desc[:1000]}


# ---------- ✨ Ідеї: подарунки (кому) і покупки (категорії) — тренди з пошуку Google через Gemini; свіже — першим, історія — в архіві ----------
IDEA_GIFT = {   # ключ: (назва в меню, кому — для запиту)
    "wife": ("👩 Дружині / коханій", "дружині або коханій дівчині (25–45 років)"),
    "husb": ("👨 Чоловікові / коханому", "чоловікові або коханому хлопцю (25–45 років)"),
    "mom": ("👵 Мамі / бабусі", "мамі або бабусі (50–75 років)"),
    "dad": ("👴 Татові / дідусеві", "татові або дідусеві (50–75 років)"),
    "k03": ("👶 Малюку 0–3", "дитині 0–3 років (і батькам малюка)"),
    "k47": ("🧸 Дитині 4–7", "дитині 4–7 років"),
    "k812": ("🧒 Дитині 8–12", "дитині 8–12 років"),
    "teen": ("🧑 Підлітку 13–17", "підлітку 13–17 років (і хлопцям, і дівчатам)"),
    "gf": ("👭 Подрузі", "подрузі (20–45 років)"),
    "fr": ("🤝 Другу", "другу (20–45 років)"),
    "col": ("💼 Колезі / керівнику", "колезі або керівнику (нейтрально, без надто особистого)"),
    "any": ("🎁 Кому завгодно", "будь-кому — універсальні подарунки, що підходять більшості"),
}
IDEA_SHOP = {
    "home": ("🏠 Дім і затишок", "дім, затишок, декор, зберігання, текстиль"),
    "tech": ("🔌 Техніка й гаджети", "побутова техніка, гаджети, аксесуари для смартфона й ПК, розумний дім"),
    "kit": ("🍳 Кухня", "кухонне приладдя, посуд, дрібна кухонна техніка"),
    "chem": ("🧴 Побутова хімія й прибирання", "побутова хімія, засоби й приладдя для прибирання, прання, догляду за домом"),
    "care": ("💆 Догляд і здоровʼя", "догляд за собою, косметика, гігієна, товари для здоровʼя й сну"),
    "kids": ("🧸 Для дітей", "дитячі товари, іграшки, розвиваючі ігри, речі для батьків"),
    "sport": ("⚽ Спорт і відпочинок", "спорт удома й на вулиці, туризм, пікнік, хобі"),
    "car": ("🚗 Авто й подорожі", "аксесуари для авто, подорожей, валізи, органайзери"),
    "souv": ("🎁 Сувеніри й дрібниці", "недорогі сувеніри, дрібні приємні подарунки, українські бренди й хендмейд"),
    "blk": ("🔋 Блекаут: світло й енергія", "павербанки, зарядні станції, ліхтарі, LED-стрічки, газові плитки, термоси — те, що рятує при відключеннях"),
}
IDEA_OCC = "ny (Новий рік і Різдво), bd (день народження), val (14 лютого), w8 (8 березня), def (День захисників), ann (річниця/весілля), hw (новосілля), sch (1 вересня/випускний), any (без приводу)"
IDEA_DAYS = 7                                         # кожен список — оновлення раз на тиждень


# ---------- 🔥 Тренди Google по Україні: «Зараз у тренді» (RSS Google Trends) кожні ~3 год → тиждень, сфери життя (ШІ), архів 60 днів ----------
GTR_CATS = {"sport": "⚽ Спорт", "show": "🎬 Кіно, серіали й шоу", "music": "🎵 Музика", "news": "🗞 Події й новини", "money": "💰 Гроші, ціни й курси",
            "energy": "⚡ Світло, комуналка, транспорт", "tech": "📱 Технології й ігри", "weather": "🌤 Погода й природа", "health": "🏥 Здоровʼя",
            "edu": "🎓 Освіта й робота", "shop": "🛍 Покупки й бренди", "people": "👤 Люди й зірки", "holiday": "🎉 Свята й дати", "other": "🔎 Інше"}


GTR_RULES = [   # запасна класифікація без ШІ (коли ліміт Gemini) — пізніше ШІ уточнить
    ("sport", r"футбол|матч|динамо|шахтар|ліга|ліги|лига|uefa|fifa|збірн|сборн|чемпіонат|чемпионат|теніс|бокс|усик|nba|nhl|f1|формул|олімп|олимп| vs |\bfc\b|real madrid|barcelona|арсенал|челсі|челси|ліверпуль|ливерпуль|man utd|манчестер|баварі|бавари|ювентус|psg|збірна"),
    ("weather", r"погод|прогноз|сніг|снег|мороз|дощ|дожд|шторм|землетрус|землетряс|гроз"),
    ("energy", r"світл|свет|відключ|отключ|графік|график|дтек|yasno|укренерго|газ|тариф|комунал|метро|укрзалізн|укрзализн|поїзд|поезд"),
    ("money", r"курс|долар|доллар|євро|евро|біткоїн|биткоин|bitcoin|пенсі|пенси|зарплат|податк|налог|ціни|цены|ціна|цена|банк|приват|монобанк|єпідтримк|выплат|виплат"),
    ("holiday", r"свят|праздн|різдв|рождеств|новий рік|новый год|великдень|пасх|день \w+|black friday|чорна п|черная п"),
    ("show", r"серіал|сериал|фільм|фильм|netflix|кіно|кино|шоу|холостяк|голос країни|маскшоу|оскар|премʼєр|премьер|сезон"),
    ("music", r"пісн|песн|концерт|альбом|кліп|клип|євробачен|евровиден|співак|певец|співачк|певиц"),
    ("tech", r"iphone|samsung|apple|android|ios|google|chatgpt|gpt|ai\b|штучн|gta|playstation|xbox|steam|гра\b|игра|windows|telegram|instagram|tiktok|youtube|starlink"),
    ("health", r"грип|грипп|covid|ковід|вірус|вирус|хвороб|болезн|лікар|врач|вакцин|симптом"),
    ("edu", r"нмт|зно|вступ|школ|універс|универс|канікул|каникул|ваканс|робот|работ"),
    ("news", r"атак|обстріл|обстрел|ракет|дрон|шахед|тривог|тревог|вибух|взрыв|зеленськ|зеленск|трамп|путін|путин|переговор|мобілізац|мобилизац|тцк|закон|рада|уряд|санкц"),
]


def gtr_rule(q: str, news: list) -> str:
    t = (q + " " + " ".join(n[0] for n in (news or [])[:2])).lower()
    return next((k for k, rx in GTR_RULES if re.search(rx, t)), "other")


def gtr_traffic(s: str) -> int:
    m = re.search(r"([\d\s.,]+)\s*([KkКкMmМм]|тис|млн)?", str(s or ""))
    if not m:
        return 0
    n = float(re.sub(r"[\s,]", "", m.group(1)).rstrip(".") or 0)
    u = (m.group(2) or "").lower()
    return int(n * (1000 if u in ("k", "к", "тис") else 1_000_000 if u in ("m", "м", "млн") else 1))


def gtr_build(st: dict, now: datetime) -> None:
    if not (SYNC_URL and SYNC_KEY) or _time.time() - float(st.get("gtr_at") or 0) < 3 * 3600:
        return
    st["gtr_at"] = _time.time()
    import xml.etree.ElementTree as ET
    try:
        req = urllib.request.Request("https://trends.google.com/trending/rss?geo=UA", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        root = ET.fromstring(urllib.request.urlopen(req, timeout=25).read())
    except Exception as e:
        print(f"🔥 Тренди Google: RSS недоступний ({err_text(e)[:80]})")
        return
    ns = {"ht": "https://trends.google.com/trending/rss"}
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=gtrends.json") or {}
    except Exception:
        old = {}
    items = old.get("items") if isinstance(old.get("items"), dict) else {}
    ts, n_new, got = now.strftime("%Y-%m-%dT%H:%M"), 0, 0
    for it in root.iter("item"):
        q = (it.findtext("title") or "").strip()
        if not q:
            continue
        got += 1
        kk = idea_key(q) or q.lower()[:40]
        tr = gtr_traffic(it.findtext("ht:approx_traffic", default="", namespaces=ns))
        news = []
        for ni in it.findall("ht:news_item", ns)[:2]:
            t_, u_ = (ni.findtext("ht:news_item_title", default="", namespaces=ns) or "").strip(), (ni.findtext("ht:news_item_url", default="", namespaces=ns) or "").strip()
            src_ = (ni.findtext("ht:news_item_source", default="", namespaces=ns) or "").strip()
            if t_ and u_.startswith("http"):
                news.append([html.unescape(t_)[:140], u_[:300], src_[:40]])
        e = items.get(kk)
        if e is None:
            n_new += 1
            items[kk] = e = {"q": q[:80], "tr": tr, "f": ts, "l": ts, "n": news, "c": ""}
        else:
            e["tr"] = max(int(e.get("tr") or 0), tr); e["l"] = ts
            if news:
                e["n"] = news
    cut = (now - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M")
    items = {k: v for k, v in items.items() if (v.get("l") or "") >= cut}
    todo = [k for k, v in items.items() if not v.get("c") or v.get("cr")][:60]   # сфера життя — ШІ, пачкою (і уточнення «запасних»)
    for k in todo:                                    # одразу — запасна сфера за ключовими словами, щоб не було «без сфери»
        if not items[k].get("c"):
            items[k]["c"], items[k]["cr"] = gtr_rule(items[k]["q"], items[k].get("n")), 1
    if todo and not gemini_out():
        lst = "\n".join(f"{i + 1}. {items[k]['q']} — {(items[k].get('n') or [['']])[0][0]}" for i, k in enumerate(todo))
        raw = gemini("Розклади пошукові запити з трендів Google (Україна) за сферами життя. Коди: " + ", ".join(f"{k} ({v})" for k, v in GTR_CATS.items()) +
                     ".\nЗапит може бути українською чи російською; поруч — заголовок новини для контексту.\n" + lst +
                     '\n\nВідповідь — лише JSON: {"c":["sport","news",...]} — рівно по одному коду на кожен рядок, у тому ж порядку.', json_mode=True, max_tokens=900)
        cs = (json_loose(raw) or {}).get("c") or []
        for i, k in enumerate(todo):
            if i < len(cs) and cs[i] in GTR_CATS:
                items[k]["c"] = cs[i]; items[k].pop("cr", None)
    out = {"at": now.strftime("%d.%m.%Y %H:%M"), "cats": GTR_CATS, "items": items}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=gtrends.json", out)
        wk = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
        mark_upd(st, "🔥 Тренди Google", True, f"{got} у RSS")
        print(f"🔥 Тренди Google: у RSS {got}, нових {n_new} · за тиждень {sum(1 for v in items.values() if (v.get('l') or '') >= wk)} · в архіві {len(items)} · сфера від ШІ {sum(1 for v in items.values() if v.get('c') and not v.get('cr'))}, за словами {sum(1 for v in items.values() if v.get('cr'))}")
    except Exception as e:
        print(f"🔥 Тренди Google → бот: {err_text(e)[:80]}")


# ---------- 📏 Офіційні таблиці розмірів брендів: ШІ з пошуком Google зчитує сторінку бренду → діапазони в см; 1 бренд за запуск, кожен раз на місяць ----------
SZ_BRANDS = {"Zara": ("zara.com", "c"), "H&M": ("hm.com", "c"), "Mango": ("mango.com", "c"), "Reserved": ("reserved.com", "c"), "Uniqlo": ("uniqlo.com", "c"),
             "LC Waikiki": ("lcwaikiki.com", "c"), "Bershka": ("bershka.com", "c"), "Pull&Bear": ("pullandbear.com", "c"), "Nike": ("nike.com", "cs"), "Adidas": ("adidas.com", "cs"),
             "Puma": ("puma.com", "cs"), "New Balance": ("newbalance.com", "cs"), "Under Armour": ("underarmour.com", "cs"), "Reebok": ("reebok.com", "cs"), "Asics": ("asics.com", "cs"),
             "Levi's": ("levi.com", "c"), "Tommy Hilfiger": ("tommy.com", "c"), "Calvin Klein": ("calvinklein.com", "c"), "Lacoste": ("lacoste.com", "c"), "Massimo Dutti": ("massimodutti.com", "c"),
             "COS": ("cos.com", "c"), "Hugo Boss": ("hugoboss.com", "c"), "Ecco": ("ecco.com", "s"), "Skechers": ("skechers.com", "s"), "Converse": ("converse.com", "s"),
             "Vans": ("vans.com", "s"), "Timberland": ("timberland.com", "s"), "Dr. Martens": ("drmartens.com", "s")}   # c — одяг, s — взуття
SZ_RANGE = {"top": (60, 160), "bot": (55, 160), "shoe": (15, 34)}


def sizes_build(st: dict, now: datetime) -> None:
    if not (SYNC_URL and SYNC_KEY) or gemini_out() or _time.time() - float(st.get("szb_t") or 0) < 3 * 3600:   # 1 бренд / 3 год — не з'їдати денний ліміт Gemini
        return
    done = st.setdefault("szb_at", {})
    due = [b for b in SZ_BRANDS if _time.time() - float(done.get(b) or 0) > 30 * 86400]
    if not due:
        return
    b = min(due, key=lambda x: float(done.get(x) or 0)); dom, kind = SZ_BRANDS[b]
    st["szb_t"] = _time.time()
    keys = ([f"{g}_{k}" for g in ("m", "f") for k in ("top", "bot")] if "c" in kind else []) + (["m_shoe", "f_shoe"] if "s" in kind else [])
    prompt = (f"Знайди ОФІЦІЙНУ таблицю розмірів бренду {b} (сайт {dom}) і перенеси її в сантиметрах. Потрібні таблиці: {', '.join(keys)}. "
              "Позначення: m_ — чоловіче, f_ — жіноче; top — верх (діапазон обхвату грудей, см), bot — низ (чоловіче: обхват талії, см; жіноче: обхват стегон, см), "
              "shoe — взуття (довжина стопи, см). Для кожного рядка: s — розмір як на бирці бренду (напр. M, 40, W32, 42.5), eu — EU-розмір (якщо є), min і max — межі діапазону в см "
              "(якщо в таблиці одне число — min = це число, max = наступне). Лише дані з офіційної таблиці бренду, нічого не вигадуй; якщо таблиці немає — порожній масив.\n"
              'Відповідь — лише JSON: {"url": "адреса сторінки таблиці на ' + dom + '", ' + ", ".join(f'"{k}": [{{"s": "M", "eu": "48", "min": 96, "max": 104}}]' for k in keys) + "}")
    GEM_STATE.pop("gr", None)
    j = json_loose(gemini(prompt, max_tokens=3000, search=True)) or {}
    out_b, n = {}, 0
    for k in keys:
        lo, hi = SZ_RANGE[k.split("_")[1]]
        rows = []
        for x in j.get(k) or []:
            try:
                mn, mx = float(x.get("min")), float(x.get("max"))
            except (TypeError, ValueError):
                continue
            if lo <= mn < mx <= hi and mx - mn <= 20 and str(x.get("s") or "").strip():
                rows.append({"s": str(x["s"]).strip()[:10], "eu": str(x.get("eu") or "").strip()[:8], "min": mn, "max": mx})
        rows.sort(key=lambda x: x["min"])
        if len(rows) >= 3 and all(rows[i]["min"] <= rows[i + 1]["min"] for i in range(len(rows) - 1)):
            out_b[k] = rows; n += 1
    if not n:
        done[b] = _time.time() - 30 * 86400 + 3 * 86400   # не вийшло — повтор за 3 дні, у боті лишається стандарт
        print(f"📏 Розміри «{b}»: офіційну таблицю не зчитано ({GEM_STATE.get('err') or 'немає даних'}) — повтор за 3 дні")
        return
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=sizes_brands.json") or {}
    except Exception:
        old = {}
    allb = old.get("b") if isinstance(old.get("b"), dict) else {}
    u = str(j.get("url") or "")
    allb[b] = {**out_b, "url": u if dom in u else "", "at": now.strftime("%d.%m.%Y")}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=sizes_brands.json", {"at": now.strftime("%d.%m.%Y %H:%M"), "b": allb})
        done[b] = _time.time(); mark_upd(st, "📏 Розміри брендів", True, b)
        print(f"📏 Розміри «{b}»: таблиць {n} з {len(keys)} ({', '.join(out_b)}) · джерел пошуку {GEM_STATE.get('gr', 0)} · брендів готово {len(allb)} з {len(SZ_BRANDS)}")
    except Exception as e:
        print(f"📏 Розміри → бот: {err_text(e)[:80]}")


# ---------- 🧵 Про що говорять у Threads (укр. і рос. пости): раз на тиждень топ за темами (Apify), метрики, 🚀 швидкість, 💬 гарячі обговорення, архів 8 тижнів ----------
THR_ACTOR = "futurizerush~threads-search-scraper"      # без логіну Threads; ~$4 за 1000 постів
THR_CATS = {   # ключ: (назва, [слова: укр. + рос.]) — Threads шукає без прив'язки до країни: рос. слово приносить і рос.-мовні пости
    "scan": ("🔥 Скандали й плітки", ["скандал", "плітки"]), "blog": ("📱 Блогери", ["блогерка", "блогер"]),
    "rel": ("💔 Стосунки й зради", ["стосунки", "отношения"]), "fam": ("👵 Свекрухи й родина", ["свекруха", "свекровь"]),
    "kids": ("👶 Діти й виховання", ["виховання", "воспитание"]), "doc": ("🩺 Лікарі й здоровʼя", ["лікар", "врач"]),
    "beau": ("💄 Бʼюті", ["косметолог", "манікюр"]), "kino": ("🎬 Кіно й серіали", ["серіал", "сериал"]),
    "money": ("💰 Гроші й робота", ["зарплата", "работодатель"]), "life": ("🏠 Побут і сусіди", ["сусіди", "соседи"]),
    "sex": ("🔞 Секс та інтим", ["секс", "інтим", "член", "оргазм", "лібідо", "сексолог", "мастурбація"]),
}
THR_18 = {"sex"}
THR_DEF = {   # що саме належить до теми — для ШІ-класифікатора
    "scan": "скандали, плітки, хайп, драми й конфлікти довкола людей, зірок, брендів",
    "blog": "блогери й інфлюенсери, соцмережі, контент, підписники, тренди TikTok/Instagram/YouTube",
    "rel": "романтичні стосунки й шлюб: побачення, кохання, сварки пари, ревнощі, зради, розлучення (НЕ секс як такий)",
    "fam": "свекрухи, тещі, невістки, родичі, конфлікти з ріднею, сімейні традиції",
    "kids": "діти, вагітність, декрет, виховання, садок і школа, материнство й батьківство",
    "doc": "лікарі, медицина, здоровʼя, хвороби, аналізи, лікарні, стоматологи",
    "beau": "краса й догляд: косметологи, манікюр, макіяж, шкіра, волосся, процедури",
    "kino": "фільми, серіали, кіно, стрімінги, актори, прем'єри",
    "money": "гроші, зарплати, робота, роботодавці, співбесіди, кредити, ціни, податки",
    "life": "побут: сусіди, ремонт, квартира, оренда, комуналка, домашні справи",
    "sex": "секс та інтим: близькість, бажання, оргазм, лібідо, техніки, сексуальне здоровʼя, тіло, відверті зізнання (тут — саме сексуальна тема)",
}
THR_RX = {k: re.compile(v, re.I) for k, v in {
    "scan": r"скандал|плітк|сплетн|хайп|драм[аиу]|срач|розбірк|разборк|викрив|разоблач",
    "blog": r"блогер|інфлюенс|инфлюенс|тікток|тикток|tiktok|інстаграм|инстаграм|instagram|ютуб|youtube|підписник|подписчик|рілс|reels|сторіс|сторис",
    "rel": r"стосунк|отношен|хлопц|парн[яюеі]|бойфренд|кохан|любов|побачен|свидан|ревн|зрад|измен|розлуч|развод|шлюб|брак\b|весілл|свадьб|чоловік|муж\b|мужа|дружин|жена\b|жену",
    "fam": r"свекр|теща|тещ|невістк|невестк|зят[ья]|родич|родственн|рідн[яі]|сват",
    "kids": r"дитин|дитя|ребен|ребён|діт[иейям]|детей|дети|виховн|воспит|садочк|садик|школ|декрет|вагітн|беремен|немовл|младен|малюк|малыш",
    "doc": r"лікар|врач|лікарн|больниц|аналіз|анализ|діагноз|диагноз|здоров|хвороб|болезн|таблетк|стоматолог|гінеколог|гинеколог|терапевт|педіатр|педиатр",
    "beau": r"косметолог|манікюр|маникюр|макіяж|макияж|шкір[аиу]|кож[аиу]\b|волосс|волос|брів|бров|вій|ресниц|ботокс|філер|филлер|догляд|уход за",
    "kino": r"серіал|сериал|фільм|фильм|кіно|кино|netflix|нетфлікс|нетфликс|megogo|мегого|прем.?єр|премьер|актор|актер|актрис|режисер|режиссер",
    "money": r"зарплат|роботодав|работодат|співбесід|собеседов|ваканс|звільн|уволь|кредит|податк|налог|гроші|деньги|долар|доллар|офіс|офис|начальник|бос\b",
    "life": r"сусід|сосед|ремонт|квартир|оренд|аренд|комуналк|коммунал|прибиран|уборк|побут|быт\b|під.?їзд|подъезд|ОСББ|осбб",
    "sex": r"секс|інтим|интим|оргазм|лібідо|либидо|мастурб|збуджен|возбужд|прелюд|ерот|эрот|презерв|сексолог|кунілінг|куннилинг|мінет|минет|в ліжку|в постели|член(?!\w*\s+(?:партії|партии|сім|сем|команд|клуб|журі|жюри|ради|делегац|комісі|комисс|кабмін|кабмин|уряд|правит))",
}.items()}
THR_JUNK = re.compile(r"(промокод|розіграш|розыгрыш|giveaway|знижка \d|скидка \d|подписывайтесь|підписуйтесь|ставк[аи] на|казино|casino|переходь|переходи по ссылке|ссылка в профиле|посилання в профілі|заробіток|заработок онлайн|onlyfans|онліфанс)", re.I)


def thr_classify(posts: list) -> dict:
    """{url: тема | "none"} — ШІ визначає тему за змістом (не за словом пошуку); без ШІ — за ключовими словами в тексті."""
    out = {}
    if not gemini_out():
        for i in range(0, len(posts), 60):
            part = posts[i:i + 60]
            lst = "\n".join(f"{j}. {p['t'][:280].replace(chr(10), ' ')}" for j, p in enumerate(part))
            raw = gemini("Ти — модератор стрічки «Про що говорять в Україні». Для кожного поста Threads визнач ОДНУ тему за ЗМІСТОМ (не за окремим словом). Теми:\n" +
                         "\n".join(f"{k} — {v}" for k, v in THR_DEF.items()) +
                         "\nnone — реклама, розіграші, спам, політика й війна, беззмістовне або не підходить жодна тема.\n"
                         "Секс — лише коли пост справді про сексуальне; стосунки без сексу — rel. Слово «член партії/сімʼї» — не секс.\n\n" + lst +
                         '\n\nВідповідь — лише JSON: {"c": ["rel", "none", ...]} — рівно по одному коду на кожен пост, у тому ж порядку.',
                         json_mode=True, relaxed=True, max_tokens=1200)
            cs = (json_loose(raw) or {}).get("c") or []
            for j, p in enumerate(part):
                if j < len(cs) and (cs[j] in THR_DEF or cs[j] == "none"):
                    out[p["u"]] = cs[j]
    for p in posts:                                   # запасний шлях: тема з тексту поста (слово пошуку має підтверджуватись змістом)
        if p["u"] in out:
            continue
        hits = [k for k, rx in THR_RX.items() if rx.search(p["t"])]
        out[p["u"]] = p["k"] if p["k"] in hits else ("sex" if "sex" in hits else hits[0]) if hits else "none"
    return out                                       # показуємо лише тим, хто підтвердив 18+
THR_EVERY, THR_POSTS, THR_MONTH_USD = 14 * 86400, 10, 4.8   # Threads UA — раз на 2 тижні (бюджет ділимо з 🎯 Радаром болів)   # раз на тиждень · 10 топ-постів на слово · стеля витрат на місяць


def thr_build(st: dict, now: datetime) -> None:
    if not (APIFY_TOKEN and SYNC_URL and SYNC_KEY):
        return
    tok = urllib.parse.quote(APIFY_TOKEN)
    if st.get("thr_cls_v") != 1 and not st.get("thr_runs") and not gemini_out():   # 🎯 разово: перерозкласти вже зібраний тиждень за змістом (без нового збору й без витрат Apify)
        try:
            old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=threads_ua.json") or {}
            cur = old.get("cur") or {}
            flat = [{**p, "k": p.get("k") or k} for k, cc in (cur.get("cats") or {}).items() for p in cc.get("p") or []]
            if flat:
                cls = thr_classify(flat)
                newc = {k: [] for k in THR_CATS}
                for p in flat:
                    kk = cls.get(p["u"], "none")
                    if kk in newc:
                        p["k"] = kk; newc[kk].append(p)
                for k in newc:
                    newc[k].sort(key=lambda x: (x.get("old", 0), -x.get("rank", x.get("s", 0)))); newc[k] = newc[k][:20]
                cur["cats"] = {k: {"p": v, "s": ((cur.get("cats") or {}).get(k) or {}).get("s", "") if len(v) else ""} for k, v in newc.items()}
                old["cur"], old["names"] = cur, {k: v[0] for k, v in THR_CATS.items()}
                http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=threads_ua.json", old)
                print(f"🧵 Threads: перерозкладено за змістом {len(flat)} постів · відсіяно {sum(1 for p in flat if cls.get(p['u']) == 'none')} · " +
                      ", ".join(f"{THR_CATS[k][0].split(' ', 1)[1]} {len(v)}" for k, v in newc.items()) + (" (ключові слова — ліміт Gemini)" if gemini_out() else " (ШІ)"))
            st["thr_cls_v"] = 1
        except Exception as e:
            print(f"🧵 Threads: перерозкладання — {err_text(e)[:80]}")
    mon = now.strftime("%Y-%m")
    spend = st.get("thr_spend") if (st.get("thr_spend") or {}).get("m") == mon else {"m": mon, "usd": 0.0}
    runs = st.get("thr_runs") or []
    if not runs:                                       # раз на тиждень — старт (по 20 слів на запуск — ліміт актора)
        if _time.time() - float(st.get("thr_at") or 0) < THR_EVERY:
            return
        kws = [w for _, (_, ws) in THR_CATS.items() for w in ws]
        est = len(kws) * THR_POSTS * 0.004
        if spend["usd"] + est > THR_MONTH_USD:
            if st.get("thr_note") != mon:
                st["thr_note"] = mon
                print(f"🧵 Threads: стеля ${THR_MONTH_USD}/міс (витрачено ≈${spend['usd']:.2f}) — наступний збір у новому місяці")
            return
        try:
            for i in range(0, len(kws), 20):
                part = kws[i:i + 20]
                r = http_json(f"https://api.apify.com/v2/acts/{THR_ACTOR}/runs?token={tok}&maxTotalChargeUsd={len(part) * THR_POSTS * 0.0045:.2f}",
                              {"keywords": part, "search_filter": "top", "max_posts": THR_POSTS})   # без дати: якщо свіжого мало — доберемо старші з позначкою
                d = (r or {}).get("data") or {}
                runs.append({"id": d.get("id"), "ds": d.get("defaultDatasetId"), "t": _time.time()})
            st["thr_runs"], st["thr_at"] = runs, _time.time()
            spend["usd"] = round(spend["usd"] + est, 2); st["thr_spend"] = spend
            print(f"🧵 Threads: запущено збір — {len(kws)} слів × {THR_POSTS} постів у {len(runs)} запуск(и), ≈${est:.2f} (за місяць ≈${spend['usd']:.2f} з $5)")
        except Exception as e:
            st["thr_runs"] = runs
            if not runs:
                st["thr_at"] = _time.time() - THR_EVERY + 6 * 3600
            print(f"🧵 Threads: не вдалося запустити Apify ({err_text(e)[:100]})")
        return
    items, waiting = [], False
    for run in runs:
        try:
            stt = ((http_json(f"https://api.apify.com/v2/actor-runs/{run['id']}?token={tok}") or {}).get("data") or {}).get("status")
        except Exception as e:
            print(f"🧵 Threads: статус збору недоступний ({err_text(e)[:60]})"); return
        if stt in ("READY", "RUNNING") and _time.time() - float(run.get("t") or 0) < 3 * 3600:
            waiting = True; continue
        if stt in ("SUCCEEDED", "TIMED-OUT", "ABORTED"):
            try:
                got = http_json(f"https://api.apify.com/v2/datasets/{run['ds']}/items?token={tok}&clean=true&format=json") or []
                items += got if isinstance(got, list) else []
            except Exception as e:
                print(f"🧵 Threads: дані недоступні ({err_text(e)[:60]})"); return
    if waiting:
        return                                         # чекаємо, поки завершаться всі запуски
    st.pop("thr_runs", None)
    if not items:
        print("🧵 Threads: збір порожній — повтор за 6 год"); st["thr_at"] = _time.time() - THR_EVERY + 6 * 3600; return
    kw2c = {w.lower(): k for k, (_, ws) in THR_CATS.items() for w in ws}
    cats, seen = {k: [] for k in THR_CATS}, set()

    def n_(x):
        try:
            return int(float(x or 0))
        except (TypeError, ValueError):
            return 0
    nowu = datetime.now(timezone.utc)
    for it in items:
        k = kw2c.get(str(it.get("search_keyword") or "").lower().lstrip("#"))
        u = str(it.get("post_url") or "")
        if not k or not u or u in seen or not str(it.get("text_content") or "").strip():
            continue
        seen.add(u)
        lk, rp, rc, qt, vw = n_(it.get("like_count")), n_(it.get("repost_count")), n_(it.get("reply_count")), n_(it.get("quote_count")), n_(it.get("view_count"))
        try:
            ca = datetime.fromisoformat(str(it.get("created_at")).replace("Z", "+00:00"))
            ca = ca if ca.tzinfo else ca.replace(tzinfo=timezone.utc)
            age_h = max(1.0, (nowu - ca).total_seconds() / 3600)
            dt = ca.astimezone(TZ).strftime("%Y-%m-%dT%H:%M")
        except Exception:
            age_h, dt = 24 * 30.0, ""
        eng = lk + 3 * (rp + qt) + 2 * rc + vw / 100     # залученість: лайки, репости й цитати, коментарі, перегляди
        vel = eng / max(age_h, 3)                       # 🚀 швидкість набору (за годину)
        hot = rc >= 20 and rc >= 0.3 * (lk + 1)         # 💬 гаряче обговорення: багато коментарів відносно лайків
        if THR_JUNK.search(str(it.get("text_content"))):
            continue                                   # реклама, розіграші, казино тощо
        cats[k].append({"k": k, "u": u, "a": str(it.get("username") or "")[:40], "t": str(it.get("text_content"))[:500], "d": dt,
                        "l": lk, "r": rp, "c": rc, "q": qt, "v": vw, "f": n_(it.get("followers_count")),
                        "s": round(eng), "vel": round(vel, 1), "hot": int(hot), "old": int(age_h > 7 * 24),
                        "rank": round(eng * (1 + 24 / (age_h + 24)) * (1.3 if hot else 1))})
    flat = [x for v in cats.values() for x in v]
    cls = thr_classify(flat)                           # 🎯 тема за змістом поста (ШІ або ключові слова), а не за словом пошуку
    n_moved = sum(1 for x in flat if cls.get(x["u"]) not in (x["k"], "none"))
    n_drop = sum(1 for x in flat if cls.get(x["u"]) == "none")
    cats = {k: [] for k in THR_CATS}
    for x in flat:
        kk = cls.get(x["u"], "none")
        if kk in cats:
            x["k"] = kk
            cats[kk].append(x)
    for k, v in cats.items():
        if v:
            vs = sorted(x["vel"] for x in v); med = vs[len(vs) // 2] or 0.1
            for x in v:
                x["boom"] = int(not x["old"] and x["vel"] >= 3 * med and x["s"] >= 100)   # 🚀 вистрелив: утричі швидше за медіану теми
        v.sort(key=lambda x: (x["old"], -x["rank"]))     # свіже (за тиждень) — першим; старше — нижче з позначкою дати
        cats[k] = v[:20]
    total = sum(len(v) for v in cats.values())
    sums = {}
    if not gemini_out():
        lst = "\n".join(f"[{k}] " + " | ".join(p["t"][:160].replace("\n", " ") for p in v[:12]) for k, v in cats.items() if v)
        sums = json_loose(gemini("Ось найпопулярніші пости українського й російськомовного Threads за тиждень, згруповані за темами. Для кожної теми 1–2 речення українською: "
                                 "про що найбільше говорили, які настрої, що «вистрілило» і де найгарячіші суперечки. Нейтрально, без імен приватних осіб.\n\n" + lst +
                                 '\n\nВідповідь — лише JSON: {"код_теми": "підсумок", ...}', json_mode=True, relaxed=True, max_tokens=1600)) or {}
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=threads_ua.json") or {}
    except Exception:
        old = {}
    wk = {"at": now.strftime("%d.%m.%Y %H:%M"), "from": (now - timedelta(days=7)).strftime("%d.%m"), "to": now.strftime("%d.%m"),
          "cats": {k: {"p": v, "s": str(sums.get(k) or "")[:400]} for k, v in cats.items()}}
    hist = ([old["cur"]] if isinstance(old.get("cur"), dict) else []) + (old.get("hist") or [])
    out = {"names": {k: v[0] for k, v in THR_CATS.items()}, "x18": sorted(THR_18), "cur": wk, "hist": hist[:8]}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=threads_ua.json", out)
        mark_upd(st, "🧵 Threads UA", True, f"{total} постів")
        print(f"🧵 Threads: постів {total} (від Apify {len(items)}) · 🚀 {sum(x['boom'] for v in cats.values() for x in v)} · 💬 гарячих {sum(x['hot'] for v in cats.values() for x in v)} · "
              f"старших за тиждень {sum(x['old'] for v in cats.values() for x in v)} · перенесено в іншу тему {n_moved}, відсіяно {n_drop} · " + ", ".join(f"{THR_CATS[k][0].split(' ', 1)[1]} {len(v)}" for k, v in cats.items()) + f" · підсумки ШІ {len(sums)}")
    except Exception as e:
        print(f"🧵 Threads → бот: {err_text(e)[:80]}")


# ---------- 🎯 Радар болів бʼюті-ніші (для SMM/таргетолога): Threads (Apify) + Reddit → ШІ-кластери болів, хуки, сценарії Reels; щотижня, архів 8 тижнів ----------
RAD_KW_SETS = [   # два набори по 15 фраз (рос. + укр.) — чергуються щотижня: охоплення 30 фраз за ціною 15
    ["салон красоты клиенты", "салон краси клієнти", "мастер маникюра клиенты", "майстер манікюру клієнти", "косметолог клиенты", "косметолог клієнти",
     "нет записи мастер", "немає записів", "пустые окна", "реклама салона красоты", "таргетолог салон", "владелец салона красоты", "власниця салону",
     "поднять цены мастер", "підняти ціни майстер"],
    ["клиенты не возвращаются", "клієнти не повертаються", "бровист клиенты", "лешмейкер клиенты", "парикмахер клиенты", "перукар клієнти",
     "массажист клиенты", "мастера уходят", "аренда кресла", "выгорание мастер", "инстаграм мастера", "рилсы для мастера", "демпинг мастеров",
     "отзывы клиентов салон", "бʼюті бізнес"]]
RAD_KW = RAD_KW_SETS[0]
RAD_REDDIT = False                                      # лише рос./укр. дописи (Reddit англомовний — вимкнено)
RAD_NRX = {"nails": r"маник|манік|ногт|нігт|гель.?лак|педик", "cosm": r"косметол|чистк|ботокс|филлер|філер|пилинг|пілінг|кож[аеиу]\b|шкір|акне",
           "hair": r"парикмах|перукар|стрижк|окрашив|фарбув|волос|барбер", "brows": r"бров|брів|ресниц|вій\b|вії|лешмейк|ламинир|ламінув",
           "massage": r"массаж|масаж", "owner": r"салон|администрат|адміністрат|владел|власни|аренд|оренд|найм|персонал"}


def rad_niche(t: str) -> str:
    return next((k for k, rx in RAD_NRX.items() if re.search(rx, t, re.I)), "all")


def rad_cyr(t: str) -> bool:
    """Рос./укр. текст: кирилиці більше за третину літер."""
    letters = re.findall(r"[a-zа-яіїєґё]", t.lower())
    return bool(letters) and sum(1 for x in letters if x >= "а" or x in "іїєґё") / len(letters) > 0.33
RAD_SUBS = ["salons", "Esthetics", "Nails", "hairstylist", "lashextensions", "Microblading", "massage", "smallbusiness"]
RAD_NICHE = {"nails": "💅 Манікюр", "cosm": "💆 Косметологія", "hair": "✂️ Перукарі", "brows": "👁 Брови й вії", "massage": "🤲 Масаж", "owner": "🏢 Власники салонів", "all": "💄 Уся бʼюті"}
RAD_EVERY = 7 * 86400


def rad_build(st: dict, now: datetime) -> None:
    if not (APIFY_TOKEN and SYNC_URL and SYNC_KEY):
        return
    tok = urllib.parse.quote(APIFY_TOKEN)
    mon = now.strftime("%Y-%m")
    spend = st.get("thr_spend") if (st.get("thr_spend") or {}).get("m") == mon else {"m": mon, "usd": 0.0}
    runs = st.get("rad_runs") or []
    if not runs:
        if _time.time() - float(st.get("rad_at") or 0) < RAD_EVERY:
            return
        kws = RAD_KW_SETS[int(st.get("rad_set") or 0) % len(RAD_KW_SETS)]
        est = len(kws) * 10 * 0.004
        if spend["usd"] + est > THR_MONTH_USD:
            if st.get("rad_note") != mon:
                st["rad_note"] = mon; print(f"🎯 Радар: стеля ${THR_MONTH_USD}/міс — наступний збір у новому місяці")
            return
        try:
            r = http_json(f"https://api.apify.com/v2/acts/{THR_ACTOR}/runs?token={tok}&maxTotalChargeUsd={est * 1.15:.2f}",
                          {"keywords": kws[:20], "search_filter": "top", "max_posts": 10})
            d = (r or {}).get("data") or {}
            st["rad_runs"], st["rad_at"] = [{"id": d.get("id"), "ds": d.get("defaultDatasetId"), "t": _time.time()}], _time.time()
            spend["usd"] = round(spend["usd"] + est, 2); st["thr_spend"] = spend
            st["rad_set"] = int(st.get("rad_set") or 0) + 1
            print(f"🎯 Радар болів: запущено збір (набір {(st['rad_set'] - 1) % len(RAD_KW_SETS) + 1} з {len(RAD_KW_SETS)}) — {len(kws)} фраз × 10 постів, ≈${est:.2f} (за місяць ≈${spend['usd']:.2f} з $5)")
        except Exception as e:
            st["rad_at"] = _time.time() - RAD_EVERY + 6 * 3600
            print(f"🎯 Радар: не вдалося запустити Apify ({err_text(e)[:100]})")
        return
    run = runs[0]
    try:
        stt = ((http_json(f"https://api.apify.com/v2/actor-runs/{run['id']}?token={tok}") or {}).get("data") or {}).get("status")
    except Exception as e:
        print(f"🎯 Радар: статус недоступний ({err_text(e)[:60]})"); return
    if stt in ("READY", "RUNNING") and _time.time() - float(run.get("t") or 0) < 3 * 3600:
        return
    if gemini_out():                                   # без ШІ кластери не зробити — дані в Apify зберігаються, заберемо після скидання ліміту
        if st.get("rad_wait") != now.strftime("%Y-%m-%d"):
            st["rad_wait"] = now.strftime("%Y-%m-%d"); print("🎯 Радар: дані зібрано, чекаю ліміт Gemini (~10:00) для аналізу")
        return
    st.pop("rad_runs", None)
    try:
        items = http_json(f"https://api.apify.com/v2/datasets/{run['ds']}/items?token={tok}&clean=true&format=json") or []
    except Exception as e:
        print(f"🎯 Радар: дані недоступні ({err_text(e)[:60]})"); return
    nowu = datetime.now(timezone.utc)

    def n_(x):
        try:
            return int(float(x or 0))
        except (TypeError, ValueError):
            return 0
    posts, seen = [], set()
    for it in items if isinstance(items, list) else []:
        u, t = str(it.get("post_url") or ""), str(it.get("text_content") or "").strip()
        if not u or not t or u in seen or THR_JUNK.search(t):
            continue
        seen.add(u)
        try:
            ca = datetime.fromisoformat(str(it.get("created_at")).replace("Z", "+00:00")); ca = ca if ca.tzinfo else ca.replace(tzinfo=timezone.utc)
            age_h = max(1.0, (nowu - ca).total_seconds() / 3600)
        except Exception:
            age_h = 24 * 30.0
        lk, rp, rc, qt = n_(it.get("like_count")), n_(it.get("repost_count")), n_(it.get("reply_count")), n_(it.get("quote_count"))
        eng = lk + 3 * (rp + qt) + 2 * rc
        if not rad_cyr(t):
            continue                                   # лише рос./укр. дописи
        posts.append({"src": "threads", "u": u, "a": str(it.get("username") or "")[:40], "t": t[:400], "l": lk, "c": rc, "r": rp + qt, "s": eng,
                      "vel": round(eng / max(age_h, 3), 1), "ua": int(bool(re.search(r"[іїєґ]", t.lower()))), "old": int(age_h > 14 * 24),
                      "cd": (nowu - timedelta(hours=age_h)).strftime("%Y-%m-%d"), "v": n_(it.get("view_count"))})
    n_th, rd_note = len(posts), ""
    try:                                               # Reddit: англомовні болі США/Європи (якщо пускає)
        rtok = reddit_token() if REDDIT_ID else None
        for sub in (RAD_SUBS if RAD_REDDIT else []):
            url = f"https://oauth.reddit.com/r/{sub}/top?t=week&limit=15&raw_json=1" if rtok else f"https://www.reddit.com/r/{sub}/top.json?t=week&limit=15&raw_json=1"
            lst = reddit_api(url, rtok) if rtok else http_json(url, headers={"User-Agent": "Mozilla/5.0 (beauty-radar)"})
            for ch in ((lst or {}).get("data") or {}).get("children", []):
                d = ch.get("data") or {}
                t = (str(d.get("title") or "") + ". " + str(d.get("selftext") or ""))[:400]
                if d.get("stickied") or THR_JUNK.search(t):
                    continue
                posts.append({"src": "reddit", "u": "https://www.reddit.com" + str(d.get("permalink") or ""), "a": "r/" + sub, "t": t, "l": n_(d.get("ups")), "c": n_(d.get("num_comments")),
                              "r": 0, "s": n_(d.get("ups")) + 2 * n_(d.get("num_comments")), "vel": 0, "ua": 0, "old": 0})
            _time.sleep(1)
    except Exception as e:
        rd_note = f" · Reddit недоступний ({err_text(e)[:40]})"
    hof, n_arch = {}, 0
    try:                                               # 🏆 мега-хіти: накопичуємо всі дописи (до пів року) → топ за 1 / 3 / 6 міс
        arch = (http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=beauty_arch.json") or {}).get("p") or {}
        for p in posts:
            if p["src"] != "threads":
                continue
            o = arch.get(p["u"]) or {}
            arch[p["u"]] = {"a": p["a"], "t": p["t"][:300], "cd": p.get("cd") or o.get("cd", ""), "l": max(p["l"], o.get("l", 0)), "c": max(p["c"], o.get("c", 0)),
                            "r": max(p["r"], o.get("r", 0)), "v": max(p.get("v", 0), o.get("v", 0)), "n": rad_niche(p["t"]), "ua": p["ua"]}
        cut = (now - timedelta(days=185)).strftime("%Y-%m-%d")
        arch = {u: x for u, x in arch.items() if x.get("cd", "") >= cut}
        arch = dict(sorted(arch.items(), key=lambda kv: -(kv[1]["l"] + 2 * kv[1]["c"] + 3 * kv[1]["r"]))[:900])
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=beauty_arch.json", {"p": arch})
        n_arch = len(arch)
        for key, days in (("m1", 31), ("m3", 92), ("m6", 183)):
            d0 = (now - timedelta(days=days)).strftime("%Y-%m-%d")
            top = sorted(((u, x) for u, x in arch.items() if x.get("cd", "") >= d0), key=lambda kv: -(kv[1]["l"] + 2 * kv[1]["c"] + 3 * kv[1]["r"]))[:20]
            hof[key] = [{"u": u, **x} for u, x in top]
    except Exception as e:
        rd_note += f" · архів хітів: {err_text(e)[:40]}"
    if len(posts) < 10:
        print(f"🎯 Радар: замало постів ({len(posts)}){rd_note} — повтор за 6 год"); st["rad_at"] = _time.time() - RAD_EVERY + 6 * 3600; return
    n_rd = sum(p["src"] == "reddit" for p in posts)
    posts.sort(key=lambda p: -p["s"])
    posts = posts[:160]
    lst = "\n".join(f"{i}. [{p['src']}] {p['t'][:230].replace(chr(10), ' ')}" for i, p in enumerate(posts))
    raw = gemini("Ти — стратег контенту для таргетолога, який продає рекламу салонам краси й бʼюті-майстрам (Україна, діаспора в США і Європі). "
                 "Ось найпопулярніші за тиждень пости з Threads і Reddit (рос./укр./англ.). Виділи до 10 КЛАСТЕРІВ БОЛЕЙ, що зараз найбільше хвилюють власників салонів і майстрів "
                 "(клієнти й запис, реклама й таргет, ціни, персонал, контент і охоплення, конкуренція, вигорання тощо). Реклама курсів, спам і пости не про бʼюті-бізнес — ігноруй.\n"
                 "Для кожного кластера українською: title — коротка назва болю; niche — nails|cosm|hair|brows|massage|owner|all; ids — номери постів; "
                 "quotes — 2–3 короткі цитати-перекази того, що пишуть люди; hooks — 3 хуки для перших 2 секунд Reels; script — сценарій Reels 20–30 с у 4–5 кроках "
                 "(біль → помилка → рішення → кейс/доказ → заклик); carousel — ідея каруселі (5–7 слайдів одним рядком); sell — як через цю тему продати послуги таргетолога (1 речення).\n\n"
                 + lst + '\n\nВідповідь — лише JSON: {"clusters":[{"title":"","niche":"","ids":[],"quotes":[],"hooks":[],"script":[],"carousel":"","sell":""}]}',
                 json_mode=True, relaxed=True, max_tokens=7000)
    cls = (json_loose(raw) or {}).get("clusters") or []
    out_c = []
    for c in cls:
        ids = [i for i in (c.get("ids") or []) if isinstance(i, int) and 0 <= i < len(posts)]
        if not ids or not str(c.get("title") or "").strip():
            continue
        ps = sorted((posts[i] for i in ids), key=lambda p: -p["s"])
        out_c.append({"t": str(c["title"])[:80], "n": c.get("niche") if c.get("niche") in RAD_NICHE else "all", "cnt": len(ps),
                      "l": sum(p["l"] for p in ps), "c": sum(p["c"] for p in ps), "ua": sum(p["ua"] for p in ps), "rd": sum(p["src"] == "reddit" for p in ps),
                      "boom": int(any(p["vel"] >= 50 for p in ps)), "hot": int(sum(p["c"] for p in ps) >= 0.3 * (sum(p["l"] for p in ps) + 1) and sum(p["c"] for p in ps) >= 50),
                      "top": [{k: p[k] for k in ("u", "a", "t", "l", "c", "src")} for p in ps[:5]],
                      "q": [str(x)[:200] for x in (c.get("quotes") or [])][:3], "h": [str(x)[:160] for x in (c.get("hooks") or [])][:3],
                      "sc": [str(x)[:220] for x in (c.get("script") or [])][:6], "car": str(c.get("carousel") or "")[:400], "sell": str(c.get("sell") or "")[:250],
                      "score": sum(p["s"] for p in ps)})
    if not out_c:
        print(f"🎯 Радар: ШІ не виділив кластерів ({GEM_STATE.get('err') or 'порожня відповідь'}) — повтор за 6 год"); st["rad_at"] = _time.time() - RAD_EVERY + 6 * 3600; return
    out_c.sort(key=lambda c: -c["score"])
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=beauty_radar.json") or {}
    except Exception:
        old = {}
    prev_t = {idea_key(c["t"]) for c in ((old.get("cur") or {}).get("cl") or [])}
    for c in out_c:
        c["new"] = int(bool(prev_t) and idea_key(c["t"]) not in prev_t)
    wk = {"at": now.strftime("%d.%m.%Y %H:%M"), "from": (now - timedelta(days=7)).strftime("%d.%m"), "to": now.strftime("%d.%m"), "cl": out_c}
    hist = ([old["cur"]] if isinstance(old.get("cur"), dict) else []) + (old.get("hist") or [])
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=beauty_radar.json",
                  {"names": RAD_NICHE, "cur": wk, "hist": hist[:8], "hof": {**hof, "at": now.strftime("%d.%m.%Y %H:%M"), "n": n_arch} if hof else old.get("hof")})
        mark_upd(st, "🎯 Радар болів бʼюті", True, f"{len(out_c)} болів")
        top_ = "\n".join(f"{i + 1}. {'🚀 ' if c['boom'] else ''}{'💬🔥 ' if c['hot'] else ''}<b>{html.escape(c['t'])}</b> · {RAD_NICHE.get(c['n'], '').split(' ')[0]} {c['cnt']} постів"
                          + (f"\n   🎬 <i>{html.escape(c['h'][0])}</i>" if c.get("h") else "") for i, c in enumerate(out_c[:5]))
        txt_ = (f"🎯 <b>Радар болів бʼюті</b> · {wk['from']}–{wk['to']}\nЩо цього тижня найбільше хвилює салони й майстрів:\n\n{top_}\n\n"
                "Сценарії Reels, карусель і як продати таргет — у картці кожного болю.")
        st["radar_msg"] = [txt_ + "\n👇", txt_ + "\n📈 SMM і таргет → 🎯 Радар болів: бʼюті"]
        print(f"🎯 Радар болів: кластерів {len(out_c)} · дописів рос./укр. {n_th} · у базі хітів {n_arch} (за пів року){rd_note} · " + "; ".join(c["t"] for c in out_c[:5]))
    except Exception as e:
        print(f"🎯 Радар → бот: {err_text(e)[:80]}")


# ---------- 📈 Що шукають у Google (подарунки): підказки пошуку Google = реальні популярні запити; 🚀 ріст — Google Trends (якщо пускає) ----------
GQ_SEEDS = {
    "wife": ["подарунок дружині", "що подарувати дружині", "подарок жене", "что подарить жене", "подарунок дівчині", "подарок девушке"],
    "husb": ["подарунок чоловіку", "що подарувати чоловіку", "подарок мужу", "что подарить мужу", "подарунок хлопцю", "подарок парню"],
    "mom": ["подарунок мамі", "що подарувати мамі", "подарок маме", "что подарить маме", "подарунок бабусі", "подарок бабушке"],
    "dad": ["подарунок татові", "що подарувати тату", "подарок папе", "что подарить папе", "подарунок дідусю", "подарок дедушке"],
    "k03": ["подарунок дитині 1 рік", "подарунок дитині 2 роки", "подарок ребенку 1 год", "подарок ребенку 2 года", "подарунок малюку"],
    "k47": ["подарунок дитині 5 років", "подарунок хлопчику 6 років", "подарунок дівчинці 5 років", "подарок ребенку 5 лет", "подарок мальчику 6 лет", "подарок девочке 7 лет"],
    "k812": ["подарунок дитині 10 років", "подарунок хлопчику 10 років", "подарунок дівчинці 11 років", "подарок мальчику 10 лет", "подарок девочке 12 лет"],
    "teen": ["подарунок підлітку", "подарунок дівчинці 14 років", "подарунок хлопцю 16 років", "подарок подростку", "подарок девочке 15 лет", "подарок парню 16 лет"],
    "gf": ["подарунок подрузі", "що подарувати подрузі", "подарок подруге", "что подарить подруге"],
    "fr": ["подарунок другу", "що подарувати другу", "подарок другу", "что подарить другу"],
    "col": ["подарунок колезі", "подарунок керівнику", "подарок коллеге", "подарок начальнику", "корпоративні подарунки"],
    "any": ["що подарувати", "подарунок на новий рік", "подарок на новый год", "оригінальний подарунок", "недорогий подарунок", "подарунок до 500 грн"],
}
GQ_OCC = [("12-31", 45, ["на новий рік", "на новый год"]), ("02-14", 30, ["на 14 лютого", "на 14 февраля"]), ("03-08", 30, ["на 8 березня", "на 8 марта"]),
          ("10-01", 25, ["на день захисників", "на день защитников"]), ("09-01", 25, ["на 1 вересня", "на 1 сентября"])]
GQ_JUNK = re.compile(r"\b(порн|секс|xxx|казино|ставк|скачать|скачати|смотреть онлайн|дивитись онлайн|фильм|фільм|песн|пісн|стих|вірш|картинк|открытк|листівк|прикол)", re.I)


def gq_suggest(q: str) -> list[str]:
    url = "https://suggestqueries.google.com/complete/search?client=firefox&hl=uk&gl=ua&ie=utf-8&oe=utf-8&q=" + urllib.parse.quote(q)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    return [str(s) for s in (d[1] if isinstance(d, list) and len(d) > 1 else [])][:10]


def gq_trends(words: list[str]) -> dict:
    """Google Trends (неофіційно): ріст запиту за 3 міс. — {запит: множник}. Якщо Google не пускає — {}."""
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"), ("Accept-Language", "uk,en;q=0.8")]
    op.open("https://trends.google.com/trends/?geo=UA", timeout=20).read()
    req_ = {"comparisonItem": [{"keyword": w, "geo": "UA", "time": "today 3-m"} for w in words[:5]], "category": 0, "property": ""}
    raw = op.open("https://trends.google.com/trends/api/explore?hl=uk&tz=-120&req=" + urllib.parse.quote(json.dumps(req_, ensure_ascii=False)), timeout=20).read().decode("utf-8", "replace")
    wd = json.loads(raw[raw.index("{"):])
    w_ = next(x for x in wd.get("widgets", []) if x.get("id") == "TIMESERIES")
    raw = op.open("https://trends.google.com/trends/api/widgetdata/multiline?hl=uk&tz=-120&req=" + urllib.parse.quote(json.dumps(w_["request"], ensure_ascii=False))
                  + "&token=" + urllib.parse.quote(w_["token"]), timeout=20).read().decode("utf-8", "replace")
    tl = json.loads(raw[raw.index("{"):]).get("default", {}).get("timelineData", [])
    out = {}
    for i, w in enumerate(words[:5]):
        v = [int((p.get("value") or [0] * 5)[i]) for p in tl if len(p.get("value") or []) > i]
        if len(v) >= 8:
            a, b = sum(v[:len(v) // 2]) / (len(v) // 2), sum(v[-14:]) / len(v[-14:])
            out[w] = round(b / a, 2) if a > 0 else (9.9 if b > 0 else 1.0)
    return out


def gq_build(st: dict, now: datetime) -> None:
    """Раз на 2 доби: популярні запити про подарунки з підказок Google по кожному «кому»; свіже — першим, зниклі — в архів."""
    if not (SYNC_URL and SYNC_KEY) or _time.time() - float(st.get("gq_at") or 0) < 2 * 86400:
        return
    st["gq_at"] = _time.time()
    md = now.strftime("%m-%d")
    occ = []
    for d_, win, sfx in GQ_OCC:                       # найближче свято (у межах вікна) — додаємо «на новий рік» тощо
        dd = (datetime.strptime(f"{now.year}-{d_}", "%Y-%m-%d") - datetime(now.year, now.month, now.day)).days
        if dd < 0:
            dd += 365
        if dd <= win:
            occ = sfx
            break
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=ideas_gq.json") or {}
    except Exception:
        old = {}
    og = old.get("g") if isinstance(old.get("g"), dict) else {}
    day, ver, req_n, bad, groups = now.strftime("%Y-%m-%d"), int(old.get("v") or 0) + 1, 0, 0, {}
    for k, seeds in GQ_SEEDS.items():
        sc = {}
        qs = seeds + [f"{s} {o}" for s in seeds[:3] for o in occ[:1]] + [f"{s} {o}" for s in seeds[2:4] for o in occ[1:2]]
        for s in qs:
            try:
                sug = gq_suggest(s); req_n += 1
            except Exception:
                bad += 1; continue
            finally:
                _time.sleep(0.2)
            base = s.lower().strip()
            for i, x in enumerate(sug):
                xl = x.lower().strip()
                if xl == base or GQ_JUNK.search(xl) or len(xl) < 8:
                    continue
                kk = idea_key(xl)
                e = sc.setdefault(kk, {"q": x.strip()[:80], "n": 0})
                e["n"] += 10 - i                       # вище в підказках — популярніше
        top = sorted(sc.values(), key=lambda e: -e["n"])[:15]
        prev = {idea_key(e["q"]): e for e in (og.get(k) or [])}
        fresh = []
        for e in top:
            kk = idea_key(e["q"]); o = prev.pop(kk, None)
            fresh.append({"q": e["q"], "n": e["n"], "v": ver, "a": (o or {}).get("a") or day, "s": day, "new": o is None and bool(og)})
        arch = sorted(prev.values(), key=lambda e: e.get("s") or "", reverse=True)[:40]
        for e in arch:
            e["new"] = False
        groups[k] = fresh + arch
    if req_n == 0:
        st["gq_at"] = _time.time() - 2 * 86400 + 6 * 3600   # Google не відповів — повтор за 6 год
        print(f"📈 Ідеї · Google-запити: підказки недоступні (помилок {bad}) — лишаю минулі")
        return
    tr_n, tr_note = 0, ""
    if _time.time() - float(st.get("gq_tr_off") or 0) > 3 * 86400:   # Google Trends — найкращий запит кожної групи, по 5 за раз
        tops = [(k, g[0]["q"]) for k, g in groups.items() if g and g[0].get("v") == ver]
        try:
            for i in range(0, len(tops), 5):
                part = tops[i:i + 5]
                res = gq_trends([q for _, q in part]); tr_n += len(res)
                for k, q in part:
                    if q in res:
                        groups[k][0]["tr"] = res[q]
                _time.sleep(2)
        except Exception as e:
            st["gq_tr_off"] = _time.time()
            tr_note = f" · Trends: {err_text(e)[:60]} (пауза 3 дні)"
    out = {"v": ver, "at": now.strftime("%d.%m.%Y %H:%M"), "occ": occ[:1], "g": groups}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=ideas_gq.json", out)
        nf = sum(1 for g in groups.values() for e in g if e.get("v") == ver)
        print(f"📈 Ідеї · Google-запити: запитів {req_n} (помилок {bad}) · свіжих {nf} · 🆕 {sum(1 for g in groups.values() for e in g if e.get('new'))}"
              f" · Trends: {tr_n} оцінок{tr_note}")
    except Exception as e:
        print(f"📈 Ідеї · Google-запити → бот: {err_text(e)[:80]}")


# ---------- 🛒 Хіти Rozetka (сортування «за популярністю») — додаткове джерело для ✨ Ідей; якщо блокує — пауза 7 днів ----------
RZ_Q = {"home": "товари для дому", "tech": "гаджети", "kit": "кухонне приладдя", "chem": "побутова хімія", "care": "догляд за обличчям",
        "kids": "іграшки", "sport": "товари для спорту", "car": "автотовари", "souv": "сувеніри", "blk": "зарядна станція"}


def rz_hits(st: dict, text: str) -> list[str]:
    if _time.time() - float(st.get("rz_off") or 0) < 7 * 86400:
        return []
    found, last = [], ""
    def walk(o):
        if isinstance(o, dict):
            t_ = o.get("title") or o.get("name")
            if isinstance(t_, str) and len(t_) > 10 and ("price" in o or "sell_status" in o):
                pr = o.get("price")
                found.append(f"{t_.strip()[:90]}{f' — {pr} грн' if isinstance(pr, (int, float, str)) and str(pr).strip() else ''}")
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for url in (f"https://search.rozetka.com.ua/ua/search/api/v6/?front-type=xl&country=UA&lang=ua&sort=popularity&text={urllib.parse.quote(text)}",
                f"https://search.rozetka.com.ua/search/api/v4/?front-type=xl&country=UA&lang=ua&sort=popularity&text={urllib.parse.quote(text)}"):
        try:
            walk(http_json(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124", "Accept": "application/json"}))
            if found:
                break
            last = "порожня відповідь"
        except Exception as e:
            last = err_text(e)[:60]
    if not found:
        st["rz_off"] = _time.time()
        print(f"🛒 Ідеї · Rozetka недоступна ({last}) — пауза 7 днів, ідеї без неї")
    return list(dict.fromkeys(found))[:30]


def gemini_out() -> bool:
    """Денний ліміт Gemini вичерпано на всіх ключах і моделях (скидається ~10:00 за Києвом)."""
    keys = [k for k in dict.fromkeys([GEMINI_KEY_BG, GEMINI_KEY]) if k]
    nw = datetime.now(TZ).isoformat()
    return bool(keys) and all(GEMINI_BLOCK.get(f"{k[-6:]}:{m}", "") > nw for k in keys for m in GEMINI_MODELS)


def json_items(raw: str | None) -> list:
    """Масив items із відповіді ШІ; якщо JSON обрізаний — рятуємо всі цілі об'єкти {...}."""
    its = (json_loose(raw) or {}).get("items") if raw else None
    if isinstance(its, list) and its:
        return its
    out = []
    for m_ in re.finditer(r"\{[^{}]*\}", raw or ""):
        try:
            o = json.loads(m_.group(0))
            if isinstance(o, dict) and o.get("t"):
                out.append(o)
        except ValueError:
            pass
    return out


def idea_key(t_: str) -> str:
    return re.sub(r"[^a-zа-яіїєґ0-9]+", "", str(t_).lower())[:40]


def ideas_build(st: dict, now: datetime) -> None:
    """1 список за запуск (не частіше ніж раз на 20 хв): найстаріший із тих, що старші за тиждень."""
    if not (SYNC_URL and SYNC_KEY) or _time.time() - float(st.get("ideas_t") or 0) < 1200:
        return
    done = st.setdefault("ideas_at", {})
    pools = [("g", k) for k in IDEA_GIFT] + [("s", k) for k in IDEA_SHOP]
    due = [p for p in pools if _time.time() - float(done.get(p[1]) or 0) > IDEA_DAYS * 86400]
    if not due:
        return
    if gemini_out():                                  # ліміт Gemini на сьогодні вичерпано — не палимо запасну модель, чекаємо скидання
        if not st.get("ideas_lim_note") == now.strftime("%Y-%m-%d"):
            st["ideas_lim_note"] = now.strftime("%Y-%m-%d")
            print("✨ Ідеї: денний ліміт Gemini — продовжу після ~10:00 (списки не чіпаю)")
        return
    kind, k = min(due, key=lambda p: float(done.get(p[1]) or 0))
    st["ideas_t"] = _time.time()
    name, who = (IDEA_GIFT if kind == "g" else IDEA_SHOP)[k]
    try:
        old = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=ideas_{k}.json") or {}
    except Exception:
        old = {}
    old = old if isinstance(old, dict) and isinstance(old.get("items"), list) else {"items": []}
    prev = [x["t"] for x in old["items"][:40]]
    rz = rz_hits(st, (GQ_SEEDS.get(k) or ["подарунок"])[0] if kind == "g" else RZ_Q.get(k, name))
    gq = []
    if kind == "g":
        try:
            gq = [e["q"] for e in ((http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=ideas_gq.json") or {}).get("g") or {}).get(k, []) if e.get("s")][:20]
        except Exception:
            gq = []
    month = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"][now.month - 1]
    if kind == "g":
        task = (f"Склади 25 актуальних ідей ПОДАРУНКІВ {who}. Орієнтуйся на те, що зараз реально купують і дарують: "
                f"бестселери й «хіти продажів» Rozetka, Prom, Epicentr, Comfy, Allo; Amazon Best Sellers і Movers & Shakers; тренди Etsy, TikTok/Instagram («made me buy it»); "
                f"свіжі статті «що подарувати {now.year}». Врахуй сезон ({month}) і найближчі свята. Поле oc — для яких приводів доречно (коди: {IDEA_OCC}).")
    else:
        task = (f"Склади 25 корисних ТРЕНДОВИХ покупок у категорії «{who}». Орієнтуйся на бестселери й рейтинги покупців Rozetka, Prom, Epicentr, Comfy, Allo, "
                f"Amazon Best Sellers / Movers & Shakers, огляди «найкорисніші покупки {now.year}», TikTok-тренди. Лише те, що реально корисне в побуті, без маркетингового сміття. Сезон: {month}.")
    prompt = (task + "\n\nПравила: усе можна купити в Україні; ціни — реалістичні, у гривнях; жодних російських брендів чи товарів; не вигадуй конкретні моделі, яких може не існувати — "
              "краще тип товару з уточненням (напр. «Зарядна станція 300–500 Вт з LiFePO4»). Мінімум 10 ідей мають бути НОВИМИ порівняно з минулим списком "
              "(решта можуть повторюватися, якщо досі в топі). Перші — найпопулярніші зараз.\n"
              f"Минулий список: {'; '.join(prev)[:1500] or 'немає'}\n"
              + (f"ФАКТИЧНІ хіти Rozetka зараз (сортування за популярністю) — спирайся на них насамперед: {'; '.join(rz)[:1800]}\n" if rz else "")
              + (f"РЕАЛЬНІ популярні запити в Google (Україна): {'; '.join(gq)[:900]}. Ідеї, що відповідають цим запитам, познач \"g\": true.\n" if gq else "")
              + "\n"
              'Відповідь — лише JSON: {"items":[{"t":"назва українською, до 60 симв.","w":"чому варто / чому в тренді — до 140 симв.",'
              '"p":"800–1500","b":1,"oc":["bd","ny"],"tag":"hot|classic|orig","q":"пошуковий запит для інтернет-магазину, 2–5 слів","src":"де видно тренд: напр. «Rozetka топ», «Amazon Movers», «TikTok»"}]}\n'
              "b — бюджет: 1 до 500 грн, 2 — 500–1500, 3 — 1500–5000, 4 — понад 5000. tag: hot — хіт/тренд зараз, classic — перевірена класика, orig — оригінальне. "
              "Для категорій покупок oc — порожній масив.")
    GEM_STATE.pop("gr", None)
    raw = gemini(prompt, max_tokens=3500, search=True)
    items = json_items(raw)
    new_ = []
    for x in items:
        if not isinstance(x, dict) or not str(x.get("t") or "").strip():
            continue
        try:
            b_ = max(1, min(4, int(x.get("b") or 2)))
        except (TypeError, ValueError):
            b_ = 2
        new_.append({"t": str(x["t"]).strip()[:70], "w": str(x.get("w") or "").strip()[:180], "p": str(x.get("p") or "").strip()[:20], "b": b_,
                     "oc": [o for o in (x.get("oc") or []) if o in ("ny", "bd", "val", "w8", "def", "ann", "hw", "sch", "any")][:6] if kind == "g" else [],
                     "tag": x.get("tag") if x.get("tag") in ("hot", "classic", "orig") else "classic",
                     "q": str(x.get("q") or x["t"]).strip()[:60], "src": str(x.get("src") or "").strip()[:50], "g": bool(x.get("g")) and bool(gq)})
    if len(new_) < 8:
        done[k] = _time.time() - IDEA_DAYS * 86400 + (3 * 3600 if not gemini_out() else 0)   # невдача — повтор за ~3 год (або після скидання ліміту), старе лишається
        print(f"✨ Ідеї «{name}»: ШІ дав {len(new_)} ідей ({GEM_STATE.get('err') or 'порожня/некоректна відповідь'}) — лишаю минулий список")
        return
    ver = int(old.get("v") or 0) + 1
    day = now.strftime("%Y-%m-%d")
    by = {idea_key(x["t"]): x for x in old["items"]}
    fresh, n_new = [], 0
    for i, x in enumerate(new_):
        kk = idea_key(x["t"])
        if not kk or any(idea_key(f["t"]) == kk for f in fresh):
            continue
        o = by.pop(kk, None)
        n_new += o is None
        fresh.append({**x, "id": job_h(kk)[:7], "a": (o or {}).get("a") or day, "s": day, "v": ver, "r": i})
    arch = sorted(by.values(), key=lambda x: x.get("s") or "", reverse=True)
    out = {"k": k, "kind": kind, "name": name, "v": ver, "at": now.strftime("%d.%m.%Y %H:%M"), "gr": GEM_STATE.get("gr", 0),
           "items": (fresh + arch)[:220]}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=ideas_{k}.json", out)
        done[k] = _time.time()
        mark_upd(st, "✨ Ідеї", True, name)
        print(f"✨ Ідеї «{name}»: свіжих {len(fresh)} (нових {n_new}), в архіві {len(arch)} · джерел пошуку {GEM_STATE.get('gr', 0)} · хітів Rozetka {len(rz)} · Google-запитів {len(gq)} · {GEM_STATE.get('src', '')}")
    except Exception as e:
        print(f"✨ Ідеї «{name}» → бот: {err_text(e)[:80]}")


def jobs_build(st: dict, now: datetime) -> None:
    """Кожні ~2 год: нові вакансії з DOU і Djinni → jobs.json (дата-напрям) + jobs_d_<напрям>.json (напрями користувачів)."""
    if not WORKER_MODE:
        return
    try:
        need = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=jobs_need.json") or {}
    except Exception:
        need = {}
    fresh_need = need.get("v") and need.get("v") != st.get("jobs_nv")      # хтось щойно обрав новий напрям — збираємо одразу
    if _time.time() - float(st.get("jobs_last") or 0) < 7000:
        if fresh_need:
            jobs_dirs_build(st, now, need)
        return
    st["jobs_last"] = _time.time()
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=jobs.json") or {}
    except Exception:
        db = {}
    items = {x["id"]: x for x in (db.get("items") or [])}
    log, ok_src = [], {"dou": 0, "djinni": 0}
    for src, urls in (("dou", JOB_DOU), ("djinni", JOB_DJ)):
        for u in urls:
            try:
                rows = _job_rss(u); ok_src[src] += len(rows)
            except Exception as e:
                log.append(f"{src}: {err_text(e)[:50]}"); continue
            for r in rows:
                if not r["l"] or not r["t"]:
                    continue
                jid = src[:2] + hashlib.md5(r["l"].encode()).hexdigest()[:10]
                if jid in items:
                    continue
                desc = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", r["d"]))).strip()
                blob = (r["t"] + " " + desc).lower()
                if not JOB_ROLE.search(r["t"]) and not (JOB_ROLE.search(desc[:600]) and re.search(r"oracle|pl/?sql|power ?bi|informatica|dwh|data ?engineer", blob)):
                    continue
                x_ = job_item(src, r, now, jid); x_["dir"] = "data"; items[jid] = x_
    old = (now - timedelta(days=21)).strftime("%Y-%m-%d")
    keep = sorted((x for x in items.values() if x["add"][:10] >= old), key=lambda x: x["add"], reverse=True)[:400]
    new_n = sum(1 for x in keep if x["add"] == now.strftime("%Y-%m-%d %H:%M"))
    out = {"at": now.strftime("%d.%m %H:%M"), "items": keep, "log": (log + [f"DOU {ok_src['dou']} · Djinni {ok_src['djinni']} у стрічках · нових відібрано {new_n} · у базі {len(keep)}"])[-12:]}
    print(f"🧑‍💻 Вакансії: {out['log'][-1]}")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=jobs.json", out)
    except Exception as e:
        print(f"Вакансії → бот: {err_text(e)[:60]}")
    jobs_dirs_build(st, now, need)


# ---------- 🎓 НМТ: банк реальних завдань з онлайн-тестів ЗНО-ОНЛАЙН (zno.osvita.ua) — ШІ лише витягує завдання з тексту сторінки, нічого не вигадує ----------
NMT_SUBJ = {"ukrmova": "українська мова", "mathematics": "математика", "ukraine-history": "історія України", "english": "англійська мова"}
NMT_MAX_TESTS = 14                                     # останніх тестів на предмет


def _nmt_text(html_: str) -> str:
    h = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html_)
    h = re.sub(r"(?is)<img[^>]*>", " [зображення] ", h)
    h = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d|table|label)>", "\n", h)
    h = re.sub(r"(?i)</t[dh]>", " | ", h)
    t = html.unescape(re.sub(r"<[^>]+>", " ", h))
    t = re.sub(r"[ \t ]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    i = t.find("Завдання 1 з")
    return t[i:] if i >= 0 else t


def nmt_build(st: dict, now: datetime) -> None:
    """Раз на тиждень шукає нові тести; за запуск розбирає до 2 тестів (ШІ витягує завдання з однією правильною відповіддю й звіряє відповідь з рядком «Відповідь: …»)."""
    if not (WORKER_MODE and GEMINI_KEY) or _time.time() - float(st.get("nmt_last") or 0) < 1700:
        return
    st["nmt_last"] = _time.time()
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=nmt.json") or {}
    except Exception:
        db = {}
    db.setdefault("subj", {}); db.setdefault("done", []); db.setdefault("queue", []); db.setdefault("log", [])
    if not db["queue"] and db.get("disc", "") < (now - timedelta(days=7)).strftime("%Y-%m-%d"):   # пошук тестів — раз на тиждень
        for s in NMT_SUBJ:
            ids = set()
            for page in (f"https://zno.osvita.ua/{s}/nmt.html", f"https://zno.osvita.ua/{s}/"):
                try:
                    ids |= {int(x) for x in re.findall(rf"/{re.escape(s)}/(\d{{3,5}})/", http_text(page))}
                except Exception as e:
                    db["log"].append(f"{s}: {err_text(e)[:40]}")
            for i_ in sorted(ids, reverse=True)[:NMT_MAX_TESTS]:
                u = f"https://zno.osvita.ua/{s}/{i_}/"
                if u not in db["done"] and u not in db["queue"]:
                    db["queue"].append(u)
        db["disc"] = now.strftime("%Y-%m-%d")
        db["log"].append(f"🔎 нових тестів у черзі: {len(db['queue'])}")
    for u in db["queue"][:2]:
        db["queue"].remove(u); db["done"].append(u)
        s = u.split("/")[3]
        try:
            txt = _nmt_text(http_text(u))
        except Exception as e:
            db["log"].append(f"{u}: {err_text(e)[:40]}"); continue
        ans = {int(n): a for n, a in re.findall(r"Завдання\s+(\d+)\s+з\s+\d+[\s\S]*?Відповідь:\s*([АБВГД])", txt)}
        if "Завдання 1 з" not in txt:
            db["log"].append(f"{u}: сторінка без завдань"); continue
        raw = gemini(f"Нижче — текст онлайн-тесту НМТ, предмет: {NMT_SUBJ[s]}. Витягни ЛИШЕ завдання з однією правильною відповіддю (варіанти А–Д або А–Г). "
                     "ПРОПУСТИ: завдання на відповідність, з відкритою відповіддю, і ті, що спираються на малюнок, графік, схему, карту або текст для читання, якого немає в умові ([зображення]). "
                     "Для кожного: n (номер завдання), q (умова дослівно; формули — Юнікодом: √, ², ³, ½, π, ≤, ≥, ≠, °, ·, без LaTeX і без «\\(»), o (масив текстів варіантів без літер, у порядку А, Б, В…), "
                     "a (літера правильної відповіді — з рядка «Відповідь: …» у тексті), ex (коротке пояснення до 300 символів, якщо воно є в тексті; інакше порожньо). Нічого не вигадуй. "
                     'Поверни JSON {"items":[{"n":1,"q":"","o":[],"a":"","ex":""}]}\n\n' + txt[:60000], json_mode=True, relaxed=True, max_tokens=12000)
        items = json_loose(raw).get("items") or []
        L = "АБВГД"; good = 0
        for x in items:
            try:
                n, o, a = int(x.get("n")), [str(v).strip()[:300] for v in (x.get("o") or [])], str(x.get("a") or "").strip()[:1]
            except Exception:
                continue
            q = str(x.get("q") or "").strip()
            if not q or len(o) not in (4, 5) or a not in L[:len(o)] or "\\" in q + "".join(o) or "[зображення]" in q:
                continue
            if n in ans and ans[n] != a:
                continue                                   # відповідь ШІ не збіглася з відповіддю на сторінці — не беремо
            qid = f"{s[:3]}{u.split('/')[4]}-{n}"
            lst = db["subj"].setdefault(s, [])
            if any(z["id"] == qid or z["q"] == q[:1500] for z in lst):
                continue
            lst.append({"id": qid, "q": q[:1500], "o": o, "a": L.index(a), "ex": str(x.get("ex") or "")[:300], "src": u})
            good += 1
        db["log"].append(f"🎓 {NMT_SUBJ[s]} · тест {u.split('/')[4]}: +{good} завдань (ШІ дав {len(items)}, відповідей на сторінці {len(ans)})")
        print(db["log"][-1])
    db["log"] = db["log"][-15:]
    db["at"] = now.strftime("%d.%m.%Y")
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=nmt.json", db)
    except Exception as e:
        print(f"НМТ → бот: {err_text(e)[:60]}")


# ---------- 🧸 18+ · Гід по секс-іграшках: топи за видами (ШІ → білий список брендів → самоперевірка) + огляди й новинки індустрії (щотижня +10) ----------
TOY_BRANDS = re.compile(r"\b(satisfyer|womanizer|we-?vibe|lelo|lovense|fun factory|dame|magic wand|hitachi|doxy|le wand|tenga|fleshlight|arcwave|kiiroo|lovehoney|b-?vibe|njoy|"
                        r"hot octopuss|svakom|zalo|je joue|romp|pjur|system jo|\bjo\b|sliquid|uberlube|überlube|swiss navy|wicked|durex|exs|bijoux indiscrets|intt|shunga|orgie|"
                        r"hot\b|ruf|tantus|vixen|blush|calexotics|cal exotics|doc johnson|pipedream|nexus|aneros|oxballs|perfect fit|bathmate|hydromax|maude|unbound|smile makers|"
                        r"ohnut|iroha|picobong|vush|biird|puissante|mystery ?vibe|motorbunny|clone-a-willy|sportsheets|fifty shades|liberator|ohmibod|lora dicarlo|nu sensuelle|"
                        r"evolved|adam ?& ?eve|toyjoy|dream toys|pretty love|baile|lola games|kokos|adrien lastic|control|egzo|one|skyn|play ?n ?joy|waterglide|lubrix|"
                        r"viamax|medica group|joydivision|aquaglide|bioglide|yes\b|good clean love|astroglide|k-?y|kama sutra|exsens|plaisirs secrets|yesforlov|coco de mer|"
                        r"unihorn|creative conceptions|kisstoy|nomi tang|tracy'?s dog|honey play ?box|inya|playboy pleasure|otouch|magic motion|love to love|xocoon|shots|vive|"
                        r"pillow talk|bellesa|loveline|skins|rocks-?off|ann summers|bswish|maia toys|natalie'?s toy box|share satisfaction|frederick'?s|gender ?x|zolo|gun oil|pink (?:water|silicone|lube|aloe|hot|indulgence)|id (?:glide|lubricants?|millennium|pleasure|sensation)|lubido|coconu|aloe ?cadabra|foria|boy butter|elbow grease|mister b|cobeco|lubrix|waterglide)\b", re.I)
TOY_SECT = {   # ключ: (назва, група, опис для ШІ, порада з безпеки)
    "vac": ("🌬 Вакуумні стимулятори", "w", "вакуумні (безконтактні, air-pulse) кліторальні стимулятори", "Починайте з мінімальної інтенсивності; з лубрикантом на водній основі відчуття м'якші."),
    "wand": ("🪄 Ванди (вібромасажери)", "w", "вібромасажери-ванди (wand massagers)", "Потужні — починайте через тканину або з найнижчого режиму."),
    "vib": ("💗 Вібратори й «кролики»", "w", "класичні вібратори та «кролики» (rabbit) для подвійної стимуляції", "Обирайте медичний силікон; до силіконових іграшок — лише лубрикант на водній основі."),
    "gspot": ("🎯 Для точки G", "w", "вібратори та стимулятори для точки G", "Вигнута форма й тиск важливіші за потужність вібрації."),
    "tap": ("🫳 «Тапалки» (tapping)", "w", "кліторальні стимулятори з постукуванням або «язичком» (tapping / flicking / fluttering) — нова категорія 2023–2026 років, без вакууму й класичної вібрації; "
            "беріть найсвіжіші й найкраще оцінені моделі; зразки потрібного типу: Lola Games AvoTap, Unihorn Karma Lilac, Satisfyer Tap & Climax 1, Satisfyer Tap & Climax 2 — шукай саме такі й подібні. "
            "НЕ включай вакуумні / air-pulse (Womanizer, We-Vibe Melt, Satisfyer Pro, Lelo Sona), «язички» з вібрацією без постукування й класичні вібратори",
            "Починайте з найнижчої швидкості; крапля лубриканту на водній основі робить дотики м'якшими."),
    "puls": ("🔁 Пульсатори (thrusting)", "w", "пульсатори й thrusting-іграшки зі зворотно-поступальним рухом замість вібрації (зокрема з підігрівом і подвійною стимуляцією)", "Використовуйте з достатньою кількістю лубриканту; починайте з найповільнішого режиму."),
    "bullet": ("💊 Міні-вібратори й віброкулі", "w", "міні-вібратори, віброкулі, вібратори-«помади»", "Зручні для подорожей; перевіряйте клас водозахисту."),
    "wear": ("📱 Для носіння та з додатком", "w", "вібратори для носіння (віброяйця, вібротрусики) з пультом або додатком", "Перевіряйте дальність зв'язку й безпеку додатка (паролі, приватність)."),
    "dildo": ("🍆 Фалоімітатори", "w", "фалоімітатори (силікон, скло, сталь), зокрема реалістичні й на присосці", "Лише безпечні матеріали: медичний силікон, боросилікатне скло, нержавіюча сталь; пористі (желе, ПВХ) — оминайте."),
    "kegel": ("🏋️ Вагінальні кульки й тренажери Кегеля", "w", "вагінальні кульки та розумні тренажери Кегеля", "Починайте з легших і більших; при болю чи після пологів — спершу порадьтеся з лікарем."),
    "mast": ("✊ Мастурбатори", "m", "чоловічі мастурбатори (рукави, яйця, реалістичні)", "Мийте після кожного використання й повністю висушуйте; лубрикант — на водній основі."),
    "auto": ("🤖 Автоматичні мастурбатори", "m", "автоматичні й інтерактивні чоловічі мастурбатори (з вібрацією, поштовхами, додатком)", "Дотримуйтесь інструкції з чищення — у багатьох знімний рукав."),
    "ring": ("⭕ Ерекційні кільця", "m", "ерекційні кільця, зокрема з вібрацією", "Не носіть довше 20–30 хв; при онімінні чи болю одразу зніміть. Не для людей із проблемами судин без консультації лікаря."),
    "prost": ("🎯 Масажери простати", "m", "масажери простати", "Лише з обмежувачем-основою, багато лубриканту, повільно; при болю — зупиніться."),
    "pump": ("⬆️ Помпи", "m", "вакуумні та гідропомпи для чоловіків", "Не перевищуйте рекомендований тиск і час; це не медичний засіб лікування."),
    "sleeve": ("🧤 Насадки", "m", "насадки на пеніс (подовжувачі, зі стимуляцією)", "Підбирайте розмір; використовуйте лубрикант усередині й зовні."),
    "together": ("🤝 Компактні для спільного використання", "c", "компактні й пласкі стимулятори, які зручно використовувати ПІД ЧАС сексу з партнером: невеликі вакуумні й кліторальні стимулятори, "
                 "вібратори-кільця, пальчикові вібратори, пласкі «лягають між тілами» моделі — саме ті, що їх радять для пар сексологи й секс-блогери (не обов'язково з категорії «для пар» у магазинах)",
                 "Обирайте за формою й розміром: пласка й мала іграшка не заважає; тримати зручніше тій, кого стимулюють."),
    "couple": ("👫 Вібратори для пар", "c", "вібратори для пар (для використання під час сексу)", "Обговоріть заздалегідь, що подобається обом; починайте з малої інтенсивності."),
    "remote": ("🌍 Іграшки на відстані", "c", "іграшки з керуванням через додаток на відстані (для пар на відстані)", "Керування — лише за взаємною згодою; перевірте приватність додатка."),
    "plug": ("🔻 Анальні пробки", "c", "анальні пробки (зокрема набори для початківців і з вібрацією)", "ЛИШЕ з розширеною основою; багато лубриканту; починайте з найменшого розміру, без поспіху."),
    "anal": ("📿 Анальні намистини й стимулятори", "c", "анальні намистини та стимулятори", "Лише з кільцем або обмежувачем; спеціальний анальний лубрикант; не міняйте анальне на вагінальне без миття."),
    "strap": ("🩲 Страпони", "c", "страпони й трусики-кріплення з насадками", "Підберіть зручне кріплення за розміром; лубрикант обов'язковий."),
    "bdsm": ("⛓ BDSM для початківців", "c", "набори й аксесуари BDSM для початківців (наручники, пов'язки, флогери, стрічки)", "Спершу домовтеся про межі й стоп-слово; не залишайте зв'язаного партнера без нагляду."),
    "game": ("🎲 Ігри й набори для пар", "c", "еротичні ігри, набори й подарункові бокси для пар", "Гарний старт, якщо ви вперше обираєте щось разом."),
    "lubew": ("💧 Лубриканти на водній основі", "l", "лубриканти на водній основі", "Сумісні з презервативами й усіма іграшками; без гліцерину й парабенів — для чутливої шкіри."),
    "lubes": ("✨ Силіконові лубриканти", "l", "лубриканти на силіконовій основі", "Довго ковзають і підходять для води, але НЕ для силіконових іграшок."),
    "lubeh": ("🔀 Гібридні лубриканти", "l", "гібридні (вода + силікон) лубриканти", "Перевірте сумісність з іграшкою на невеликій ділянці."),
    "lubewarm": ("🔥 Розігрівальні", "l", "розігрівальні (збуджувальні, з ефектом тепла) лубриканти й гелі", "Спершу тест на невеликій ділянці шкіри; не для подразненої шкіри."),
    "lubecool": ("❄️ Охолоджувальні й з ефектом", "l", "охолоджувальні лубриканти та лубриканти з ефектом (поколювання, пролонгація відчуттів)", "Спершу тест на невеликій ділянці; уникайте при чутливості до ментолу."),
    "lubeanal": ("🔻 Анальні лубриканти", "l", "анальні лубриканти (густі, тривалої дії)", "Обирайте густі формули; засоби з анестетиком маскують біль — користуйтеся обережно."),
    "lubetaste": ("🍓 Смакові та їстівні", "l", "смакові та їстівні лубриканти й гелі для орального сексу", "Без цукру — щоб не порушувати мікрофлору."),
    "liquid": ("⚡ Рідкі вібратори й збуджувальні гелі", "l", "рідкі вібратори та збуджувальні гелі для клітора", "Достатньо 1–2 крапель; спершу тест на чутливість."),
    "prolong": ("⏱ Пролонгатори", "l", "пролонгатори (спреї, гелі, серветки) для чоловіків", "Засоби з лідокаїном/бензокаїном — за інструкцією; змийте або використовуйте презерватив, щоб не знизити чутливість партнерки."),
    "massage": ("🕯 Масажні олії й свічки", "l", "масажні олії та масажні свічки для пар", "Олії несумісні з латексними презервативами."),
    "clean": ("🧼 Догляд за іграшками", "l", "очищувачі, антибактеріальні засоби й чохли для зберігання іграшок", "Мийте до й після використання; зберігайте окремо, щоб матеріали не реагували між собою."),
    "new": ("🆕 Новинки року", "top", "найпомітніші новинки секс-іграшок останнього року (усі категорії) від перевірених брендів", "Новинки дорожчі на старті — перевірте огляди перед покупкою."),
}


TOY_SEED = {   # моделі, які адміністратор назвав зразками виду: завжди в топі, без пошукових перевірок
    "tap": ["Lola Games AvoTap", "Unihorn Karma Lilac", "Satisfyer Tap & Climax 1", "Satisfyer Tap & Climax 2"],
    "bdsm": ["Sportsheets Under the Bed Restraint System", "Fifty Shades of Grey Bound to You Beginner's Bondage Kit", "Sportsheets Sex & Mischief Enchanted Feather Tickler"],   # ШІ часто відмовляє на BDSM — базові відомі моделі
    "strap": ["Fun Factory Share", "Fun Factory Share Lite", "Sportsheets Royal Harness"],
}


TOY_MALE = re.compile(r"\b(tenga|fleshlight|arcwave|kiiroo keon|masturbator|stroker|sleeve|мастурбатор|pocket pussy|egg\b(?=.*tenga)|cock ?ring|penis|prostate|простат|"
                      r"aneros|bathmate|hydromax|handy|autoblow|calor|ion|pulse solo|hot octopuss pulse|lelo f1s|we-?vibe vector|satisfyer men|womanizer men|lovense max|lovense edge|lovense gush|"
                      r"lovense solace|svakom sam|svakom alex|blowjob|для чоловіків|for men|male)\b", re.I)
TOY_FEMALE = re.compile(r"\b(clitoral|clit|g-?spot|rabbit|kegel|vagin|для жінок|for women|womanizer (?!men)|satisfyer pro|satisfyer curvy|lelo sona|lelo enigma|lelo gigi|"
                        r"lovense lush|lovense nora|we-?vibe (melt|moxie|jive|wish|rave|touch)|egg vibrator|panty|вібротрусики|віброяйце)\b", re.I)


TOY_EN = {   # англомовні пошукові запити: звідси беремо назви моделей з оглядів як підказку для ШІ
    "vac": ["best air pulse clitoral stimulator", "best suction vibrator review"], "wand": ["best wand vibrator review", "best wand massager"],
    "vib": ["best rabbit vibrator review", "best vibrator for women"], "gspot": ["best g-spot vibrator review"],
    "tap": ["best tapping vibrator", "tapping clitoral stimulator review", "tapping sex toy", "flicking tongue vibrator review", "clit tapper toy", "new tapping toy 2025", "tap vibrator Satisfyer Lola Unihorn"],
    "puls": ["best thrusting vibrator review", "pulsator thrusting toy"], "bullet": ["best bullet vibrator review", "best lipstick vibrator"],
    "wear": ["best wearable vibrator app", "best panty vibrator review"], "dildo": ["best silicone dildo review", "best glass dildo"],
    "kegel": ["best kegel balls review", "smart kegel trainer"], "mast": ["best male masturbator review", "best stroker sleeve"],
    "auto": ["best automatic male masturbator review", "best interactive stroker"], "ring": ["best vibrating cock ring review"],
    "prost": ["best prostate massager review"], "pump": ["best penis pump review", "hydro pump review"], "sleeve": ["best penis sleeve extender review"],
    "together": ["best sex toy to use during sex", "best hands-free couples toy small"], "couple": ["best couples vibrator review"],
    "remote": ["best long distance sex toy app"], "plug": ["best butt plug for beginners review", "best vibrating butt plug"],
    "anal": ["best anal beads review"], "strap": ["best strap on harness review"], "bdsm": ["best bdsm starter kit"], "game": ["best sex game for couples"],
    "lubew": ["best water based lube review"], "lubes": ["best silicone lube review"], "lubeh": ["best hybrid lube review"], "lubewarm": ["best warming lube review"],
    "lubecool": ["best tingling cooling lube"], "lubeanal": ["best anal lube review"], "lubetaste": ["best flavored lube review"],
    "liquid": ["best clitoral arousal gel review", "liquid vibrator review"], "prolong": ["best delay spray review"], "massage": ["best massage candle review", "best massage oil couples"],
    "clean": ["best sex toy cleaner review"], "new": ["best new sex toys 2026", "new sex toy launches 2026"],
}


def toy_web_hint(k: str) -> str:
    """Заголовки з англомовного пошуку (огляди, магазини) — підказка ШІ, які моделі зараз обговорюють."""
    seen, out = set(), []
    for q in TOY_EN.get(k, [])[:4 if k == "tap" else 2]:
        for _h, t in (web_hits(q) or [])[:10]:
            t = re.sub(r"\s+", " ", t).strip()
            if t and t.lower() not in seen:
                seen.add(t.lower()); out.append(t[:110])
    return " | ".join(out[:30])


def toy_gender_ok(n: str, grp: str) -> bool:
    """Груба перевірка статі: «Для неї» — без чоловічих мастурбаторів/кілець/простати, «Для нього» — без кліторальних і «кроликів»."""
    if grp == "w":
        return not TOY_MALE.search(n)
    if grp == "m":
        return not TOY_FEMALE.search(n)
    return True


def ai_fitcheck(names: list, desc: str) -> set:
    """Чи належить модель саме до цього виду (напр., вакуумний We-Vibe Melt — не «тапалка»). Якщо ШІ не відповів — пропускаємо всі."""
    if not names:
        return set()
    raw = gemini(f"Вид іграшок: {desc}.\nДля кожної моделі зі списку визнач, чи ЇЇ ОСНОВНИЙ принцип дії відповідає саме цьому виду. "
                 "Моделі іншого типу (напр., вакуумна замість постукування, звичайний вібратор замість пульсатора) — прибери. "
                 "Поверни JSON {\"ok\": [точні назви зі списку, які відповідають виду]}.\n" + "\n".join(names), json_mode=True, relaxed=True, max_tokens=1500)
    ok = json_loose(raw).get("ok")
    return {str(x).strip().lower() for x in ok} if isinstance(ok, list) else {n.lower() for n in names}


def ai_selfcheck(names: list, what: str) -> set:
    if not names:
        return set()
    raw = gemini(f"Перевір список. Залиш лише реально існуючі {what}, що продаються зараз; вигадані, переплутані чи неіснуючі назви — прибери. "
                 "Поверни JSON {\"ok\": [точні назви зі списку, які існують]}.\n" + "\n".join(names), json_mode=True, relaxed=True, max_tokens=1500)
    ok = json_loose(raw).get("ok")
    return {str(x).strip().lower() for x in ok} if isinstance(ok, list) and ok else {n.lower() for n in names}


TOY_TRUST = re.compile(r"lovehoney|amazon\.|wirecutter|nytimes|cosmopolitan|womenshealth|menshealth|self\.com|mashable|sheknows|kinkly|xbiz|ean-online|goodhousekeeping|allure|glamour|"
                       r"wired|refinery29|bustle|healthline|ellaparadis|sextoys|adameve|babeland|goodvibes|shevibe|peepshowtoys|eis\.de|orion|amorelie|notino|rozetka|hotline|"
                       r"sexshop|intim|erotic|love|kazka|anabolic|eva\.ua|makeup", re.I)


TOY_DOMAINS = {"fun factory": "funfactory.com", "lelo": "lelo.com", "womanizer": "womanizer.com", "we-vibe": "we-vibe.com", "wevibe": "we-vibe.com", "satisfyer": "satisfyer.com",
               "lovense": "lovense.com", "tenga": "tenga-global.com", "fleshlight": "fleshlight.com", "dame": "dameproducts.com", "svakom": "svakom.com", "lola games": "lolagames.com",
               "unihorn": "unihorn.com", "kisstoy": "kisstoy.com", "je joue": "jejoue.com", "arcwave": "arcwave.com", "b-vibe": "bvibe.com", "pjur": "pjur.com", "system jo": "systemjo.com",
               "sliquid": "sliquid.com", "njoy": "njoytoys.com", "hot octopuss": "hotoctopuss.com", "zalo": "zalo.com", "romp": "romp.com", "doxy": "doxy.co.uk", "le wand": "lewandmassager.com",
               "magic wand": "magicwandoriginal.com", "kiiroo": "kiiroo.com", "aneros": "aneros.com", "nomi tang": "nomitang.com", "iroha": "iroha-tenga.com", "maude": "getmaude.com", "shunga": "shunga.com", "uberlube": "uberlube.com", "astroglide": "astroglide.com", "good clean love": "goodcleanlove.com", "swiss navy": "swissnavy.com", "wicked": "wickedsensualcare.com", "bijoux indiscrets": "bijouxindiscrets.com", "joydivision": "joydivision.de", "durex": "durex.com", "k-y": "k-y.com", "gun oil": "gunoil.com", "pink": "pinklube.com", "coconu": "coconu.com", "aloe cadabra": "aloecadabra.com", "lubido": "lubido.co.uk", "boy butter": "boybutter.com", "foria": "foriawellness.com", "orgie": "orgie.com.br", "intt": "intt.com.br", "exsens": "exsens.com"}
TOY_GENERIC = {"the", "and", "for", "with", "vibrator", "vibe", "toy", "edition", "generation", "gen", "new", "original", "classic", "set", "kit", "series", "plus", "pro", "max",
               "mini", "lube", "lubricant", "gel", "massager", "stimulator", "clitoral", "wand", "masturbator", "ring", "plug", "dildo", "rechargeable", "silicone", "waterproof"}


def _model_toks(n: str, brand: str) -> list:
    rest = re.sub(re.escape(brand), " ", n, flags=re.I)
    return [t for t in re.findall(r"[a-zа-яіїєґ0-9]+", rest.lower()) if len(t) >= 2 and t not in TOY_GENERIC and not re.fullmatch(r"\d+(ml|мл|g)?", t)][:3]


def _norm_words(t: str) -> str:
    t = re.sub(r"[^a-zа-яіїєґ0-9]+", " ", (t or "").lower())
    return " " + re.sub(r"\b(and|the|for|with|і|та)\b", " ", t).replace("  ", " ") + " "


def _phrase(n: str, brand: str) -> str:
    """Уся назва моделі після бренду, як фраза: «Satisfyer Tap & Play» → «tap play» (цифри теж: «pro 2»)."""
    return re.sub(r"\s+", " ", _norm_words(re.sub(re.escape(brand), " ", n, flags=re.I))).strip()


def _has_phrase(text: str, ph: str) -> bool:
    return not ph or f" {ph} " in re.sub(r"\s+", " ", _norm_words(text))


def _has_words(text: str, toks: list) -> bool:
    t = " " + re.sub(r"[^a-zа-яіїєґ0-9]+", " ", text.lower()) + " "
    return all(f" {w} " in t for w in toks)             # лише цілими словами: «coco» ≠ «coconut»


TOY_RETAIL = ["lovehoney.co.uk", "lovehoney.com", "adameve.com", "babeland.com", "eis.de"]   # великі магазини (eis.de — багато європейських мастил: pjur, Orgie, JoyDivision, Shunga)   # великі магазини — їхні каталоги теж рахуються
TOY_CAT_FILE = Path("sx/toy_catalog.json")
_TOY_CAT: dict = {}


def _toy_cat() -> dict:
    global _TOY_CAT
    if not _TOY_CAT:
        try:
            _TOY_CAT = json.loads(TOY_CAT_FILE.read_text("utf-8"))
        except Exception:
            _TOY_CAT = {"at": {}, "s": {}}
    return _TOY_CAT


def _get_raw(url: str, timeout: int = 25) -> str:
    import gzip
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read(25_000_000)
    if b[:2] == b"\x1f\x8b":
        b = gzip.decompress(b)
    return b.decode("utf-8", "replace")


def _toy_sitemap_slugs(dom: str) -> list:
    """Усі сторінки товарів з карти сайту (sitemap) бренду чи магазину → нормалізовані назви з адрес."""
    maps = []
    for base in (f"https://www.{dom}", f"https://{dom}"):
        try:
            maps = re.findall(r"(?im)^sitemap:\s*(\S+)", _get_raw(f"{base}/robots.txt", 15))
        except Exception:
            continue
        if maps:
            break
    maps = maps or [f"https://www.{dom}/sitemap.xml", f"https://{dom}/sitemap.xml", f"https://www.{dom}/sitemap_index.xml"]
    locs, seen = [], set()
    queue = maps[:4]
    while queue and len(seen) < 12:
        u = queue.pop(0)
        if u in seen:
            continue
        seen.add(u)
        try:
            x = _get_raw(u)
        except Exception:
            continue
        found = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", x)
        subs = [f for f in found if re.search(r"\.xml(\.gz)?(\?|$)", f)]
        if subs:                                       # індекс карт — беремо карти товарів
            prod = [f for f in subs if re.search(r"product|produkt|item|catalog|shop", f, re.I)] or subs
            queue += [f for f in prod if f not in seen][:10]
        else:
            locs += found
        if len(locs) > 20000:
            break
    out = set()
    for u in locs:
        path = re.sub(r"https?://[^/]+", "", u).split("?")[0].strip("/")
        if not path or re.search(r"(^|/)(blog|news|category|categories|collections?/?$|pages?|help|faq|account|cart|search)(/|$)", path, re.I):
            continue
        seg = [x_ for x_ in path.split("/") if x_ and not re.fullmatch(r"[a-z]{2}(-[a-z]{2})?|[a-z]?\d{3,}(\.html?)?|\d+|p|products?|item|shop", x_, re.I)]
        if not seg:
            continue
        slug = re.sub(r"\.(html?|php|aspx)$", "", seg[-1], flags=re.I)
        slug = re.sub(r"[-_]+(p?\d{5,}|[a-f0-9]{8,})$", "", slug)
        nw = _norm_words(urllib.parse.unquote(slug).replace("-", " ").replace("_", " "))
        if len(nw.strip()) >= 3:
            out.add(re.sub(r"\s+", " ", nw))
    return sorted(out)[:15000]


def toy_catalog_build(st: dict, now: datetime) -> None:
    """📚 Раз на 30 днів оновлює каталог моделей з офіційних сайтів брендів і великих магазинів (sitemap) — 3 сайти за запуск."""
    if _time.time() - float(st.get("toycat_last") or 0) < 1200:
        return
    st["toycat_last"] = _time.time()
    cat = _toy_cat()
    doms = sorted(set(TOY_DOMAINS.values()) | set(TOY_RETAIL))
    old = (now - timedelta(days=30)).strftime("%Y-%m-%d")
    todo = [d for d in doms if (cat["at"].get(d) or "") < old][:3]
    if not todo:
        return
    for d in todo:
        try:
            sl = _toy_sitemap_slugs(d)
        except Exception as e:
            sl = []; print(f"📚 {d}: {err_text(e)[:60]}")
        cat["at"][d] = now.strftime("%Y-%m-%d")
        if sl:
            cat["s"][d] = sl
        TOY_LOG.append(f"📚 Каталог {d}: {len(sl)} сторінок товарів" if sl else f"📚 Каталог {d}: карту сайту не прочитано — для бренду лишається пошук")
        print(TOY_LOG[-1])
    TOY_CAT_FILE.parent.mkdir(exist_ok=True)
    TOY_CAT_FILE.write_text(json.dumps(cat, ensure_ascii=False, separators=(",", ":")), "utf-8")


TOY_KW = {   # слова в адресах сторінок товарів (sitemap), за якими беремо кандидатів виду з каталогів
    "vac": r"air ?pulse|suction|clitoral (stimulator|sucker|suction)|pressure ?wave|pleasure air|sucking|druckwelle|auflegevibrator|klitoris ?sauger|saugvibrator", "wand": r"\bwand", "vib": r"rabbit|\bvibrator|dual stim|rabbitvibrator|rabbit vibrator|vibrator",
    "gspot": r"g ?spot|g punkt", "tap": r"\btap|tapping|flick|flutter|klopf", "puls": r"thrust|pulsat|pulse|pulsing|stoss|stoß", "bullet": r"bullet|lipstick|mini vib|egg vib",
    "wear": r"wearable|panty|knicker|underwear|slip vibrator|panty", "dildo": r"dildo", "kegel": r"kegel|love ball|ben wa|pelvic|liebeskugel|beckenboden", "mast": r"masturbator|stroker|\bsleeve|\begg\b|\bcup\b|fleshlight|masturbator",
    "auto": r"automatic|interactive|\bkeon|\blaunch|\bion\b|thrusting stroker|hands free stroker", "ring": r"cock ring|penis ring|\bring\b|penisring|cockring", "prost": r"prostate|prostata",
    "pump": r"\bpump|penispumpe", "sleeve": r"penis sleeve|extender|extension|penishuelle|penishülle|verlaengerung", "together": r"couples?|\bsync\b|chorus|tango|nova|during sex|paarvibrator", "couple": r"couples?|for two|partner|paar",
    "remote": r"\bapp\b|remote|long distance|bluetooth", "plug": r"\bplug|analplug|plug", "anal": r"anal bead|\bbeads|anal toy|analkette|analkugel", "strap": r"strap ?on|harness|strap on|umschnall",
    "bdsm": r"bondage|restraint|cuff|blindfold|whip|paddle|flogger|bdsm|collar|gag|fessel|handschelle|augenbinde|peitsche|knebel", "game": r"\bgame|dice|cards|board game|spiel|wuerfel|würfel",
    "lubew": r"water ?based|aqua|\bh2o\b|wasserbasis|wasserbasiert", "lubes": r"silicone|silikonbasis|silikon", "lubeh": r"hybrid|hybrid", "lubewarm": r"warm|waerme|wärme|waermend|wärmend", "lubecool": r"cool|tingl|\bice|mint|menthol|chill|kuehl|kühl|frische|minze",
    "lubeanal": r"anal|backdoor|\brelax|anal", "lubetaste": r"flavo|taste|strawberry|cherry|vanilla|chocolate|watermelon|mango|banana|candy|geschmack|erdbeer|kirsch|vanille|schoko",
    "liquid": r"arousal|stimulat\w* gel|clit\w* gel|liquid vibrator|orgasm gel|sensitiz|stimulations|erregungs", "prolong": r"delay|prolong|desensitiz|long ?last|stamina|verzoeger|verzöger|delay",
    "massage": r"massage|massage", "clean": r"cleaner|cleansing|toy clean|sanitiz|reiniger|reinigung|toycleaner",
}
TOY_LUBE = re.compile(r"lube|lubric|glide|\bgel\b|liquid|serum|balm|cream|spray|oil|lotion|gleitgel|gleitmittel|massageoel|massageöl|creme")   # + німецькі назви (eis.de)


def toy_catalog_cands(k: str, limit: int = 120) -> list:
    """Реальні товари виду k з каталогів (офіційні сайти брендів + великі магазини): «Бренд Назва з адреси сторінки»."""
    rx = TOY_KW.get(k)
    if not rx:
        return []
    cat, out, seen = _toy_cat(), [], set()
    brand_of_dom = {d: b for b, d in TOY_DOMAINS.items()}
    lube = k.startswith("lube") or k in ("liquid", "prolong", "massage", "clean")
    lube_doms = {TOY_DOMAINS.get(b) for b in ("pjur", "system jo", "sliquid", "shunga", "uberlube", "astroglide", "good clean love", "swiss navy", "wicked", "durex", "k-y", "gun oil", "pink", "coconu", "aloe cadabra", "lubido", "boy butter", "foria", "orgie", "intt", "exsens")}
    for dom, slugs in (cat.get("s") or {}).items():
        for sl in slugs:
            t = re.sub(r"\s+", " ", sl).strip()
            if not re.search(rx, t) or (lube and dom not in lube_doms and not TOY_LUBE.search(t)) or (not lube and TOY_LUBE.search(t) and k not in ("game", "bdsm")):
                continue
            m = TOY_BRANDS.search(t)
            if m:
                name = t
            elif dom in brand_of_dom:
                name = f"{brand_of_dom[dom]} {t}"
            else:
                continue                                   # магазин, а бренд не з білого списку — пропускаємо
            name = re.sub(r"\b(\w)", lambda z: z.group(1).upper(), re.sub(r"\s+", " ", name)).strip()[:80]
            key = re.sub(r"[^a-z0-9]", "", name.lower())
            if len(name.split()) < 2 or key in seen:
                continue
            seen.add(key); out.append(name)
            if len(out) >= limit:
                return out
    return out


_EIS_CACHE: dict = {}


def toy_eis(n: str, brand: str):
    """🔎 Пошук на eis.de (великий європейський магазин): True — модель є серед знайдених товарів; False — пошук нічого не дав; None — сайт недоступний."""
    ph = _phrase(n, brand)
    if not ph:
        return None
    key = n.lower()
    if key in _EIS_CACHE:
        return _EIS_CACHE[key]
    try:
        h = http_text(f"https://www.eis.de/search?fss={urllib.parse.quote(n)}")
    except Exception:
        _EIS_CACHE[key] = None
        return None
    t = html.unescape(re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", h))
    t = re.sub(r"<[^>]+>", " ", t)
    m = re.search(r"ergab\s+([\d.]+)\s+treffer", t, re.I)
    if m and int(m.group(1).replace(".", "")) == 0:
        _EIS_CACHE[key] = False
        return False
    if m:
        t = t[m.end():]                                  # лише результати пошуку, після «… ergab N Treffer»
    t = re.sub(r"(?is)suche nach\s*[\"„“”'‘’].{0,200}?[\"„“”'‘’]", " ", t)   # прибрати повтор запиту («Deine Suche nach "…"»), щоб не знайти саму себе
    r = bool(re.search(re.escape(re.sub(r"\s+", " ", _norm_words(brand)).strip()), _norm_words(t))) and _has_phrase(t, ph)
    _EIS_CACHE[key] = r if (m or r) else None             # сторінка без лічильника й без збігу — невідомо (не «ні»)
    return _EIS_CACHE[key]


def toy_in_catalog(n: str, brand: str, dom: str):
    """True — модель є в каталозі сайту бренду або великого магазину (фразою поспіль); None — каталогу немає / не знайдено."""
    cat, ph = _toy_cat(), _phrase(n, brand)
    if not ph:
        return None
    pat, bn = f" {ph} ", re.sub(r"\s+", " ", _norm_words(brand)).strip()
    if dom and any(pat in sl for sl in cat["s"].get(dom) or []):
        return True
    for r in TOY_RETAIL:
        if any(pat in sl and f" {bn} " in sl for sl in cat["s"].get(r) or []):
            return True
    return None


def toy_exists(n: str):
    """Чи існує модель. True — знайдено бренд + назву моделі цілими словами (на сайті бренду, в магазині чи медіа); False — не знайдено; None — пошук недоступний."""
    bm = TOY_BRANDS.search(n)
    if not bm:
        return False
    brand = bm.group(0).lower()
    toks, ph = _model_toks(n, brand), _phrase(n, brand)
    if not ph:
        return True                                    # назва — лише бренд: перевіряти нічим
    if not toks:
        toks = ph.split()[:3]                          # «Satisfyer Pro 2», «pjur Original» — теж перевіряємо фразою
    dom = next((d for b_, d in TOY_DOMAINS.items() if b_ in brand or brand in b_), "")
    if toy_in_catalog(n, brand, dom):
        return True                                    # 📚 є в каталозі офіційного сайту чи великого магазину
    if toy_eis(n, brand):
        return True                                    # 🔎 знайдено пошуком на eis.de
    bkey = re.sub(r"[^a-z0-9]", "", brand)
    hits = web_hits(f'"{n}"')
    if hits is None:
        return None
    for href, title in hits:
        host = href.split("/")[2].lower() if href.count("/") >= 2 else href.lower()
        blob = title + " " + re.sub(r"[-_/.]+", " ", href)
        brand_ok = bkey in re.sub(r"[^a-z0-9]", "", (title + host).lower())
        if brand_ok and _has_words(blob, toks) and _has_phrase(blob, ph) and (TOY_TRUST.search(href) or (dom and dom in host) or (len(bkey) >= 4 and bkey in host.replace("-", "").replace(".", ""))):
            return True
    if dom:                                            # другий шанс — пошук саме по офіційному сайту бренду
        hits2 = web_hits(f"site:{dom} {' '.join(toks)}")
        if hits2:
            for href, title in hits2:
                if dom in href.lower() and _has_words(title + " " + re.sub(r"[-_/.]+", " ", href), toks) and _has_phrase(title + " " + re.sub(r"[-_/.]+", " ", href), ph):
                    return True
    return False


def toys_verify(st: dict, now: datetime) -> None:
    """Перевірка вже зібраних топів пошуком (без ШІ): 1 вид за запуск; непідтверджені моделі прибираємо."""
    if not WORKER_MODE:
        return
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=toys.json") or {}
    except Exception:
        return
    todo = [k for k, v in (db.get("sect") or {}).items() if v.get("items") and v.get("vf") != 5]   # v5: усі топи — перевірити заново суворіше
    todo.sort(key=lambda k_: (db["sect"][k_].get("g") not in ("w", "m"), k_ == "new"))   # спершу «Для неї» / «Для нього» — там знайдено чоловічі в жіночих
    if not todo:
        return
    k = todo[0]; v = db["sect"][k]
    keep, gone, unk = [], [], 0
    seeds_l = {n.lower() for n in TOY_SEED.get(k) or []}
    if k in TOY_SECT and not v.get("fit"):              # 🎯 чи це саме цей вид і чи та стать (нові правила v4) — один раз
        v["fit"] = 1
        fit = ai_fitcheck([x[0] for x in v["items"]], TOY_SECT[k][2])
        wrong = [x[0] for x in v["items"] if x[0].lower() not in seeds_l and (x[0].lower() not in fit or not toy_gender_ok(x[0], v.get("g", "")))]
        if wrong:
            v["items"] = [x for x in v["items"] if x[0] not in wrong]
            TOY_LOG.append(f"🎯 «{k}»: не той вид / не та стать — прибрано {len(wrong)}: {', '.join(wrong)[:150]}")
            v["d"] = ""                                  # розділ поменшав — перезібрати першим у черзі
    if not v["items"]:
        v["vf"] = 5
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=toys.json", db)
        except Exception:
            pass
        toy_log_push(now); return
    res = [(x, None if x[0].lower() in TOY_BAN else toy_exists(x[0])) for x in v["items"]]
    n_none = sum(1 for x, r in res if r is None and x[0].lower() not in TOY_BAN)
    if n_none > len(res) // 2:                           # пошук недоступний — нічого не змінюємо, перевіримо пізніше
        TOY_LOG.append(f"⏸ Перевірка «{k}»: пошук недоступний — відкладено"); toy_log_push(now); return
    for x, r in res:
        if x[0].lower() in TOY_BAN:
            gone.append(x[0]); continue
        if r is not True and x[0].lower() not in seeds_l:
            gone.append(x[0]); continue                  # не знайшлася (або не перевірилась) — прибираємо: краще менше, ніж вигадані
        x = list(x[:6]) + [1]
        keep.append(x)
    keep.sort(key=lambda x: -x[6])                       # неперевірені — в кінець
    v["items"] = keep
    v["vf"] = 5                                          # вид перевірено (суворо: модель — фразою поспіль)
    if len(keep) < 12:
        v["d"] = ""                                      # поменшало — добрати першим у черзі
    TOY_LOG.append(f"🔎 Перевірка «{k}»: лишилось {len(keep)}, прибрано {len(gone)}" + (f" ({', '.join(gone)[:120]})" if gone else "") + (f", без перевірки {unk}" if unk else ""))
    print(TOY_LOG[-1])
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=toys.json", db)
    except Exception:
        pass
    toy_log_push(now)


TOY_BAN: set = set()


def toys_build(st: dict, now: datetime) -> None:
    """1 розділ за запуск (не частіше ніж раз на 15 хв); кожен розділ оновлюється раз на 60 днів."""
    if not (WORKER_MODE and GEMINI_KEY) or _time.time() - float(st.get("toys_last") or 0) < 900:
        return
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=toys.json") or {}
    except Exception:
        return
    db.setdefault("sect", {})
    if st.get("toys_v") != 3:                          # v3: перевірка «чи це саме цей вид» + закріплені зразки — «тапалки» зібрати заново
        for k_ in ("tap",) if st.get("toys_v") == 2 else ("tap", "puls"):
            (db["sect"].get(k_) or {})["d"] = ""       # не видаляємо (щоб кнопка не зникала) — лише ставимо першими в чергу
        st["toys_v"] = 3
    old = (now - timedelta(days=60)).strftime("%Y-%m-%d")
    sec_ = lambda k: db["sect"].get(k) or {}
    day1, week1 = (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M"), (now - timedelta(days=7)).strftime("%Y-%m-%d")
    def due(k):                                        # порожній — кожні 6 год (не «засинає» на 60 днів); неповний (<12) — 4 спроби поспіль, далі раз на тиждень; повний — раз на 60 днів
        x = sec_(k); n_ = len(x.get("items") or []); d_ = x.get("d", "")
        return d_ < old or (n_ == 0 and (int(x.get("tries") or 0) < 4 or d_ < day1)) or (n_ < 12 and (int(x.get("tries") or 0) < 4 or d_ < week1))
    la = st.setdefault("toy_la", {})                   # коли розділ пробували востаннє (навіть невдало) — щоб один «впертий» розділ не блокував чергу
    todo = [k for k in TOY_SECT if due(k)]
    for k_ in ("bdsm", "strap"):                       # нові зразки: порожні розділи — зібрати одразу, не чекаючи 6 год
        if not sec_(k_).get("items") and st.get("toy_seed2") != 1:
            (db["sect"].setdefault(k_, {}))["tries"] = 0; (db["sect"][k_])["d"] = ""
    if st.get("toy_seed2") != 1:
        st["toy_seed2"] = 1; todo = [k for k in TOY_SECT if due(k)]
    todo.sort(key=lambda k: (k != "tap", len(sec_(k).get("items") or []) > 0, float(la.get(k) or 0), len(sec_(k).get("items") or [])))   # тапалки, далі порожні, далі — кого давно не пробували
    if not todo:
        if _time.time() - float(st.get("toys_idle") or 0) > 6 * 3600:   # раз на 6 год — пояснення в адмінці, чому нічого не відбувається
            st["toys_idle"] = _time.time()
            small = sorted(((len(sec_(k_).get("items") or []), k_) for k_ in TOY_SECT if len(sec_(k_).get("items") or []) < 12))
            TOY_LOG.append("✅ черга порожня: усі розділи зібрані" + (f"; неповні ({len(small)}): " + ", ".join(f"{k_} {n_}" for n_, k_ in small[:8]) + " — повтор раз на тиждень / порожні — раз на 6 год" if small else ""))
            toy_log_push(now)
        return
    st["toys_last"] = _time.time()
    k = todo[0]
    la[k] = _time.time()
    empty = [TOY_SECT[k_][0] for k_ in TOY_SECT if not sec_(k_).get("items")]
    if empty:
        TOY_LOG.append(f"⏳ ще без моделей: {len(empty)} — " + ", ".join(e_[:22] for e_ in empty[:8]))
    title, grp, desc, tip = TOY_SECT[k]
    rej = (db.setdefault("rej", {}).get(k) or [])[-40:]   # моделі, які пошук уже відкинув, — не пропонувати знову
    excl = (" Не пропонуй ці моделі (не знайшлися в продажу): " + "; ".join(rej) + ".") if rej else ""
    seeds = TOY_SEED.get(k) or []
    if seeds:
        excl += " Обов'язково включи (це перевірені зразки виду): " + "; ".join(seeds) + "."
    hint = toy_web_hint(k)
    if hint:
        excl += (" Ось заголовки англомовних оглядів і магазинів з пошуку (tap, tapping, flicking тощо) — візьми з них реальні моделі саме цього виду: " + hint[:2500] + ".")
    old_n = [o[0] for o in (db["sect"].get(k) or {}).get("items") or []]
    if old_n:
        excl += " Уже в топі (можеш лишити, але додай ІНШІ, щоб було 15): " + "; ".join(old_n) + "."
    cands = [c_ for c_ in toy_catalog_cands(k) if c_.lower() not in {r_.lower() for r_ in rej}]
    grounded: set = set()
    if len(cands) >= 12:                                   # 📚 є реальний асортимент — ШІ не вигадує назви, а обирає й ранжує з нього
        raw = gemini(f"Ти експерт із секс-іграшок і сексуального здоров'я (sexual wellness), складаєш споживчий рейтинг. Категорія: {desc}. "
                     "Нижче — РЕАЛЬНІ товари з офіційних сайтів брендів і великих магазинів (назви з адрес сторінок). Обери з них до 15 найкращих саме для цієї категорії, від найкращого; "
                     "орієнтуйся на відомість моделі, відгуки, огляди й нагороди. Інші товари не додавай. Для кожного: id (номер зі списку), n (назва — можна охайно оформити, але без зміни моделі), "
                     "why (чим визнано — українською), feat (особливості — українською), who (кому підійде — українською), price (₴ / ₴₴ / ₴₴₴), new (true, якщо 2024+). "
                     'Поверни JSON {"items":[...]}\n' + "\n".join(f"{i_ + 1}. {c_}" for i_, c_ in enumerate(cands)), json_mode=True, relaxed=True, max_tokens=5000)
        items = []
        for x in json_loose(raw).get("items") or []:
            try:
                base_n = cands[int(x.get("id")) - 1]
            except Exception:
                continue
            nn = str(x.get("n") or "").strip()
            bw, nw = set(_norm_words(base_n).split()), _norm_words(nn).split()
            x["n"] = nn if len(nw) >= 2 and set(nw) <= bw else base_n   # ШІ може лише скоротити назву (прибрати зайві слова з адреси), але не змінити модель
            grounded.add(x["n"].lower()); items.append(x)
        TOY_LOG.append(f"📚 «{k}»: у каталогах {len(cands)} реальних товарів → ШІ обрав {len(items)}")
    else:
        raw = None
    if not grounded:
      raw = gemini(f"Ти експерт із секс-іграшок і сексуального здоров'я (sexual wellness), складаєш споживчий рейтинг. Категорія: {desc}.{excl} "
                 "Склади топ-15 найкращих моделей у порядку від найкращої. Критерії: оцінки й відгуки покупців на великих майданчиках (Amazon, Lovehoney, офіційні магазини брендів, "
                 "великі українські секс-шопи), огляди авторитетних медіа (Wirecutter, Cosmopolitan, Women's Health, Men's Health, Self, Mashable, Good Housekeeping), галузеві нагороди "
                 "(XBIZ, EAN Erotix, AVN «O» Awards, Red Dot). Лише перевірені відомі бренди з безпечними для тіла матеріалами; без ноунеймів і підробок; бажано те, що продається в Україні. "
                 "Для кожної: n (бренд і точна назва моделі), why (чим визнано: оцінки, нагороди, огляди — коротко українською), feat (матеріал, водозахист, режими, живлення, особливості — українською), "
                 "who (кому підійде — українською), price (₴ бюджетно / ₴₴ середньо / ₴₴₴ преміум), new (true, якщо модель 2024 року або новіша). "
                 'Лише реальні існуючі продукти. Поверни JSON {"items":[...]}', json_mode=True, relaxed=True, max_tokens=5000)
      items = json_loose(raw).get("items") or []
    if (not raw or not items) and seeds:              # ШІ відмовив, але є перевірені зразки — розділ не лишається порожнім
        TOY_LOG.append(f"🤖 «{k}»: ШІ не дав списку ({GEM_STATE.get('err', 'порожньо')}) — беру закріплені зразки"); items = [{"n": n_} for n_ in seeds]; raw = raw or "seed"
    if not raw or not items:
        TOY_LOG.append(f"🤖 «{k}»: ШІ не відповів ({GEM_STATE.get('err', 'порожньо')})"); toy_log_push(now); return
    seed_l = {n.lower() for n in seeds}
    names_ = [str(x.get("n") or "").strip() for x in items if isinstance(x, dict)]
    old_items = (db["sect"].get(k) or {}).get("items") or []
    real = {n_.lower() for n_ in names_} if grounded else ai_selfcheck(names_, "секс-іграшки, лубриканти чи аксесуари")   # з каталогу — вже реальні
    fit = ai_fitcheck(list(dict.fromkeys(names_ + [o[0] for o in old_items])), TOY_SECT[k][2])   # 🎯 чи це саме цей вид (нові + старі)
    out, seen, bad, cand = [], set(), 0, []
    why_ = {"вид": 0, "бренд/перевірка": 0, "пошук": 0}
    for x in items:
        n = str(x.get("n") or "").strip() if isinstance(x, dict) else ""
        if not n or n.lower() in seen:
            continue
        seen.add(n.lower())
        if n.lower() in seed_l:
            continue                                     # зразки додаємо окремо нижче
        if n.lower() not in fit or not toy_gender_ok(n, grp):
            bad += 1; why_["вид"] += 1; TOY_LOG.append(f"↷ не цей вид: {n[:50]}"); continue
        if not TOY_BRANDS.search(n) or n.lower() not in real or n.lower() in TOY_BAN:
            bad += 1; why_["бренд/перевірка"] += 1; continue   # не з білого списку брендів, самоперевірка не підтвердила або прибрано вручну
        cand.append((x, n, True if n.lower() in grounded else toy_exists(n)))   # 📚 з каталогу — підтверджено; інакше 🔎 сайт бренду, магазин чи медіа
    n_none = sum(1 for *_, e in cand if e is None)
    if cand and n_none > len(cand) // 2:                # пошук недоступний — не зберігаємо неперевірене, спробуємо наступного запуску
        TOY_LOG.append(f"⏸ «{k}»: пошук недоступний ({n_none} з {len(cand)}) — збір відкладено"); toy_log_push(now); return
    db.setdefault("rej", {})
    for x, n, ex_ in cand:
        if ex_ is not True:                              # нові моделі — лише ті, що реально знайшлися (сайт бренду, магазин, медіа)
            bad += 1; why_["пошук"] += 1; TOY_LOG.append(f"↷ не знайдено в пошуку: {n[:50]}")
            db["rej"].setdefault(k, []).append(n[:60]); continue
        out.append([n[:70], str(x.get("why") or "")[:160], str(x.get("feat") or "")[:200], str(x.get("who") or "")[:120],
                    (re.findall(r"₴+", str(x.get("price") or "")) or ["₴₴"])[0][:3], 1 if x.get("new") in (True, "true", 1) else 0, 1 if ex_ else 0])
    db["rej"][k] = (db["rej"].get(k) or [])[-40:]
    out.sort(key=lambda x_: -x_[6])                      # підтверджені пошуком — вище; порядок усередині зберігається
    by_n = {str(x.get("n") or "").strip().lower(): x for x in items if isinstance(x, dict)}
    pinned = []
    for n in seeds:                                      # 📌 зразки виду — завжди першими
        x = by_n.get(n.lower()) or next((o for o in old_items if o[0].lower() == n.lower()), None)
        if isinstance(x, list):
            pinned.append(list(x[:6]) + [1]); continue
        x = x or {}
        pinned.append([n, str(x.get("why") or ("зразок виду: тапінг-стимуляція (постукування), нова категорія" if k == "tap" else "відома перевірена модель цього виду"))[:160], str(x.get("feat") or "")[:200],
                       str(x.get("who") or "")[:120], (re.findall(r"₴+", str(x.get("price") or "")) or ["₴₴"])[0][:3], 1 if x.get("new") in (True, "true", 1) else 0, 1])
    out = pinned + out
    if old_items:                                        # доповнюємо наявними (лише того самого виду й статі) — розділ лише росте
        have = {o[0].lower() for o in out}
        out += [o for o in old_items if o[0].lower() not in have and o[0].lower() in fit and toy_gender_ok(o[0], grp)][:15 - len(out)]
    prev = sec_(k)
    tries = 0 if len(out) >= 12 else (int(prev.get("tries") or 0) + 1 if len(out) <= len(old_items) else int(prev.get("tries") or 0))   # без приросту — після 4 спроб чекаємо 60 днів
    if out or not old_items:
        db["sect"][k] = {"t": title, "g": grp, "tip": tip, "d": now.strftime("%Y-%m-%d %H:%M"), "items": out[:15], "vf": 5, "fit": 1, "tries": tries}
    db["at"] = now.strftime("%d.%m.%Y")
    TOY_LOG.append(f"🧸 «{k}» {title}: ШІ ({GEM_STATE.get('src', '?')}) {len(items)} → у топі {len(out)} · ✗ {bad}{" (" + ", ".join(f"{a_} {b_}" for a_, b_ in why_.items() if b_) + ")" if bad else ""} · готово розділів {sum(1 for v in db['sect'].values() if v.get('items'))}/{len(TOY_SECT)}")
    print(TOY_LOG[-1])
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=toys.json", db)
    except Exception as e:
        print(f"Іграшки → бот: {err_text(e)[:60]}")
    toy_log_push(now)


TOY_LOG: list = []
TOY_NEWS_TRUST = re.compile(r"wirecutter|new york times|nytimes|cosmopolitan|women'?s health|men'?s health|\bself\b|allure|\bgq\b|mashable|wired|the verge|engadget|techcrunch|glamour|"
                            r"good housekeeping|healthline|refinery29|bustle|xbiz|ean|avn|sextech|kinkly|lovehoney|lelo|womanizer|we-vibe|satisfyer|lovense|forbes|guardian|independent|"
                            r"esquire|elle|vogue|men'?s journal|insider|cnet|pcmag|verywell|medical news today|sex with emily|future of sex|sheknows|popsugar|stylist", re.I)
TOY_NEWS_Q = ["sex toy review", "best vibrators", "best sex toys", "sex tech new launch", "sexual wellness brand launches", "new vibrator launch", "sex toy industry news",
              "Lelo OR Womanizer OR We-Vibe OR Satisfyer OR Lovense new", "best lube", "best sex toys for couples", "best sex toys for men", "секс-іграшки огляд", "секс-іграшки новинки"]


TOY_YT_Q = ["sex toy review", "best vibrators review", "Womanizer review", "Satisfyer review", "LELO review", "We-Vibe review", "Lovense review", "sex toys for couples review",
            "огляд секс-іграшок", "секс-іграшки огляд сексолог", "вакуумний стимулятор огляд", "лубриканти огляд"]


def toy_videos(have: set, now: datetime) -> list:
    """Відеоогляди блогерів і сексологів з YouTube: свіжі (до 60 днів) з найбільшою кількістю переглядів."""
    if not YT_KEY:
        return []
    after = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids = []
    for q in TOY_YT_Q:
        try:
            r = http_json("https://www.googleapis.com/youtube/v3/search?" + urllib.parse.urlencode(
                {"part": "id", "type": "video", "q": q, "order": "viewCount", "publishedAfter": after, "maxResults": 8, "videoDuration": "medium", "key": YT_KEY}))
            ids += [x["id"]["videoId"] for x in r.get("items", []) if x.get("id", {}).get("videoId") and x["id"]["videoId"] not in ids]
        except Exception as e:
            print(f"YouTube (іграшки) «{q}»: {err_text(e)[:60]}")
    out = []
    for i in range(0, len(ids), 50):
        try:
            r = http_json("https://www.googleapis.com/youtube/v3/videos?" + urllib.parse.urlencode({"part": "snippet,statistics", "id": ",".join(ids[i:i + 50]), "key": YT_KEY}))
        except Exception:
            continue
        for v in r.get("items", []):
            sn, views = v["snippet"], int(v.get("statistics", {}).get("viewCount") or 0)
            title = sn.get("title", "")
            link = f"https://youtu.be/{v['id']}"
            if views < 3000 or link in have or not re.search(r"review|огляд|best|топ|top|vs|unboxing|тест|guide|гайд|sexolog|сексолог", title, re.I) \
               or not (TOY_BRANDS.search(title + " " + (sn.get("description") or "")[:300]) or re.search(r"sex toy|vibrator|іграш|вібратор|лубрикант|lube", title, re.I)):
                continue
            out.append({"t": title[:140], "sum": f"👁 {num(views)} переглядів", "tag": "відео", "o": title, "l": link, "s": "YouTube · " + sn.get("channelTitle", "")[:40],
                        "d": sn.get("publishedAt", "")[:10], "v": views})
    out.sort(key=lambda x: -x["v"])
    return out[:5]


TOY_INDUSTRY_Q = ["site:xbiz.com pleasure products", "site:ean-online.com", "site:storerotica.com", "site:avn.com pleasure products", "site:kinkly.com",
                  "site:heyepiphora.com", "site:dildoordildont.com", "site:sextechguide.com", "sexual wellness industry launch", "pleasure products new launch"]
TOY_EXPO_Q = ["eroFame", "Venus Berlin fair", "ANME show", "XBIZ Show", "AVN Expo pleasure products", "CES sex tech", "Sexual Wellness Expo", "XBIZ Amsterdam"]


def toy_expo_and_brands(have: set, now: datetime, wk: str) -> list:
    """🏛 Виставки індустрії й 🆕 новинки з офіційних сайтів брендів (по 6 брендів на тиждень по колу)."""
    out, seen = [], set()
    for q in TOY_EXPO_Q:                               # виставки: новини за 60 днів
        for x in _gnews_days(q, "en", 60)[:3]:
            key = x["t"].lower()[:60]
            if key in seen or x["l"] in have:
                continue
            seen.add(key); out.append({"t": x["t"][:140], "sum": "", "tag": "виставка", "o": x["t"], "l": x["l"], "s": x["s"], "d": x["d"], "w": wk})
    out = out[:4]
    doms = list(dict.fromkeys(TOY_DOMAINS.values()))
    start = (int(wk[-2:]) * 6) % max(1, len(doms))
    for dom in (doms[start:] + doms[:start])[:6]:      # офіційні сайти: що нового
        hits = web_hits(f"site:{dom} new") or []
        for href, title in hits[:4]:
            if dom in href.lower() and re.search(r"new|launch|introduc|нов", title + " " + href, re.I) and href not in have and title:
                out.append({"t": f"{title[:120]}", "sum": "", "tag": "сайт бренду", "o": title, "l": href, "s": dom, "d": "", "w": wk}); break
    return out


def toy_log_push(now: datetime) -> None:
    if TOY_LOG and WORKER_MODE:
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=toys_log.json", {"at": now.strftime("%d.%m %H:%M"), "lines": TOY_LOG[-12:]})
        except Exception:
            pass


def toys_news(st: dict, now: datetime) -> None:
    """Раз на тиждень: +10 оглядів, гайдів і новин індустрії з перевірених джерел; нові — першими, старі лишаються в кінці."""
    wk = f"{now:%G%V}"
    if not WORKER_MODE or (st.get("toyn_week") == wk and not st.pop("toyn_force", False)):
        return
    try:
        db = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=toys_news.json") or {}
    except Exception:
        return
    have = {x.get("l") for x in db.get("items") or []} | {str(x.get("o") or "").lower()[:60] for x in db.get("items") or []}
    cands, seen = [], set()
    for q in TOY_NEWS_Q + TOY_INDUSTRY_Q:                # медіа + галузеві сайти (XBIZ, EAN, StorErotica, AVN, Kinkly, огляди блогерів)
        for lang in (("uk",) if re.search("[а-яіїє]", q) else ("en",)):
            for x in _gnews_days(q, lang, 14 if q in TOY_NEWS_Q else 30):
                key = x["t"].lower()[:60]
                if key in seen or key in have or x["l"] in have or (q in TOY_NEWS_Q and not TOY_NEWS_TRUST.search(x["s"] + " " + x["t"])):
                    continue
                seen.add(key); cands.append(x)
    if not cands:
        TOY_LOG.append("📰 Огляди: нових матеріалів у перевірених джерелах не знайдено"); toy_log_push(now); st["toyn_week"] = wk; return
    cands = cands[:40]
    raw = gemini("Ти редактор рубрики про секс-іграшки та sexual wellness. Обери рівно 10 найкорисніших матеріалів для покупця: огляди, гайди з вибору, рейтинги, новинки індустрії. "
                 "Для кожного: n (номер зі списку), title (заголовок українською), sum (1–2 речення українською, ЛИШЕ з того, що видно із заголовка; нічого не вигадуй), "
                 "tag (одне з: огляд, гайд, рейтинг, новинка, дослідження). Поверни JSON {\"items\":[...]}.\n\n"
                 + "\n".join(f"{i}. {c_['t']} — {c_['s']}" for i, c_ in enumerate(cands)), json_mode=True, relaxed=True, max_tokens=3000)
    picked = []
    for x in json_loose(raw).get("items") or []:
        try:
            c_ = cands[int(x.get("n"))]
        except Exception:
            continue
        if c_["l"] not in [p_["l"] for p_ in picked]:
            picked.append({"t": str(x.get("title") or c_["t"])[:140], "sum": str(x.get("sum") or "")[:260], "tag": str(x.get("tag") or "огляд")[:14], "o": c_["t"], "l": c_["l"], "s": c_["s"], "d": c_["d"], "w": wk})
    for c_ in cands:                                     # ШІ дав менше 10 — добираємо оригінальними заголовками
        if len(picked) >= 10:
            break
        if c_["l"] not in [p_["l"] for p_ in picked]:
            picked.append({"t": c_["t"], "sum": "", "tag": "огляд", "o": c_["t"], "l": c_["l"], "s": c_["s"], "d": c_["d"], "w": wk})
    vids = toy_videos(have, now)                       # 🎥 + до 5 відеооглядів блогерів і сексологів (свіжі, найбільше переглядів)
    for v_ in vids:
        v_["w"] = wk
    try:
        extra_ = toy_expo_and_brands(have | {p_["l"] for p_ in picked}, now, wk)   # 🏛 виставки + 🆕 сайти брендів
    except Exception as e:
        extra_ = []; print(f"Виставки/бренди: {err_text(e)[:60]}")
    db["items"] = (picked[:10] + extra_ + vids + (db.get("items") or []))[:400]   # нові — вперед, старі лишаються
    db["at"], db["wk"] = now.strftime("%d.%m.%Y"), wk
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=toys_news.json", db)
        st["toyn_week"] = wk
        TOY_LOG.append(f"📰 Огляди й новинки: +{len(picked[:10])} статей (кандидатів {len(cands)}), +{sum(1 for x in extra_ if x['tag'] == 'виставка')} виставки, "
                       f"+{sum(1 for x in extra_ if x['tag'] == 'сайт бренду')} з сайтів брендів, +{len(vids)} відео; усього {len(db['items'])}"); print(TOY_LOG[-1])
    except Exception as e:
        print(f"Огляди іграшок → бот: {err_text(e)[:60]}")
    toy_log_push(now)


# ---------- 🎬 Режисери: 🏆 Топ-50 (раз на тиждень) і 🎬 Мої режисери (фільмографія, рейтинги, сповіщення про нові фільми) ----------
DIR_M, DIR_C = 800, 6.8                                # зважена оцінка фільму: (v/(v+m))·R + (m/(v+m))·C — мало голосів не «перестрибує» визнані фільми


def _wr(r: float, v: int) -> float:
    return (v / (v + DIR_M)) * r + (DIR_M / (v + DIR_M)) * DIR_C


def dir_films(pid: int, with_tv: bool = True) -> tuple[str, list]:
    """Фільмографія режисера (і серіали, де він автор/творець), назви українською, якщо є."""
    p = tmdb(f"/person/{pid}", language="uk-UA", append_to_response="movie_credits,tv_credits")
    name = p.get("name") or ""
    films, seen = [], set()
    for c in (p.get("movie_credits") or {}).get("crew", []):
        if c.get("job") != "Director" or c.get("id") in seen:
            continue
        seen.add(c.get("id"))
        films.append({"id": c["id"], "k": "movie", "t": (c.get("title") or c.get("original_title") or "")[:70], "y": str(c.get("release_date") or "")[:4],
                      "d": c.get("release_date") or "", "r": round(float(c.get("vote_average") or 0), 1), "v": int(c.get("vote_count") or 0)})
    if with_tv:
        for c in (p.get("tv_credits") or {}).get("crew", []):
            if c.get("job") not in ("Creator", "Showrunner") or ("tv", c.get("id")) in seen:
                continue
            seen.add(("tv", c.get("id")))
            films.append({"id": c["id"], "k": "tv", "t": (c.get("name") or c.get("original_name") or "")[:70], "y": str(c.get("first_air_date") or "")[:4],
                          "d": c.get("first_air_date") or "", "r": round(float(c.get("vote_average") or 0), 1), "v": int(c.get("vote_count") or 0)})
    return name, films


def dir_score(films: list, omdb_budget: list) -> dict:
    """Середній зважений рейтинг (усі фільми за всі роки з ≥100 голосами) + IMDb/RT з OMDb (кеш 30 днів)."""
    good = [f for f in films if f["v"] >= 100 and f["k"] == "movie"] or [f for f in films if f["v"] >= 100]
    for f in sorted(good, key=lambda x: -x["v"])[:12]:  # IMDb/RT — для найвідоміших (економимо ліміт OMDb)
        if omdb_budget[0] <= 0 or not OMDB_KEY:
            break
        try:
            ids = tmdb(f"/{'tv' if f['k'] == 'tv' else 'movie'}/{f['id']}/external_ids")
            imdb, rt, mc = omdb_full(ids.get("imdb_id"))
            omdb_budget[0] -= 1
            if imdb:
                f["imdb"] = imdb
            if rt is not None:
                f["rt"] = rt
        except Exception:
            pass
    if not good:
        return {"n": len(films), "score": 0, "imdb": None, "rt": None, "star": False}
    score = sum(_wr(f["r"], f["v"]) for f in good) / len(good)
    im = [f["imdb"] for f in good if f.get("imdb")]
    rts = [f["rt"] for f in good if f.get("rt") is not None]
    imdb_avg = round(sum(im) / len(im), 1) if im else None
    rt_avg = round(sum(rts) / len(rts)) if rts else None
    star = len(good) >= 4 and ((imdb_avg or 0) >= 7.3 or (rt_avg or 0) >= 80 or score >= 7.3)
    return {"n": len(films), "nq": len(good), "score": round(score, 2), "imdb": imdb_avg, "rt": rt_avg, "star": star}


def directors_build(st: dict, now: datetime) -> None:
    """🏆 Топ-50 режисерів і дані «Мої режисери» — раз на тиждень (пʼятниця) або на «🔄 Оновити підбірки»."""
    if not (WORKER_MODE and TMDB_KEY):
        return
    wk = f"{now:%G%V}"
    budget = [250]                                     # OMDb-запитів за запуск (кеш 30 днів)
    if st.get("dir_week") != wk and (now.weekday() == 4 or not st.get("dir_week") or st.get("dir_force")):
        st["dir_force"] = False
        cand: dict = {}
        for pg in range(1, 9):                         # кандидати: режисери найвідоміших і найкращих фільмів
            for sort_, vmin in (("vote_average.desc", 3000), ("vote_count.desc", 500)):
                try:
                    res = tmdb("/discover/movie", sort_by=sort_, page=pg, **{"vote_count.gte": vmin}).get("results", [])
                except Exception:
                    res = []
                for m in res[:20]:
                    try:
                        crew = tmdb(f"/movie/{m['id']}/credits").get("crew", [])
                    except Exception:
                        continue
                    for c in crew:
                        if c.get("job") == "Director":
                            cand[c["id"]] = cand.get(c["id"], 0) + 1
        top = []
        for pid in sorted(cand, key=lambda k: -cand[k])[:120]:
            try:
                name, films = dir_films(pid, with_tv=False)
                sc = dir_score(films, budget)
            except Exception:
                continue
            if sc.get("nq", 0) >= 4:
                top.append({"id": pid, "name": name, **sc, "films": sorted(films, key=lambda f: -_wr(f["r"], f["v"]))[:40]})
        top.sort(key=lambda d: -((d["imdb"] or d["score"]) * 0.6 + (d["rt"] or d["score"] * 10) / 10 * 0.4))
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=dir_top.json", {"at": now.strftime("%d.%m"), "top": top[:50]})
            st["dir_week"] = wk
            print(f"🏆 Топ режисерів: кандидатів {len(cand)}, у топі {len(top[:50])}")
        except Exception as e:
            print(f"Топ режисерів → бот: {err_text(e)[:60]}")
    # 🎬 Мої режисери: дані для всіх, кого стежать (щодня, лише змінені / раз на тиждень повністю) + 🔔 нові фільми
    follow: dict = {}
    for cid, lst in (st.get("mydir_ex") or {}).items():
        for d in lst or []:
            follow.setdefault(str(d.get("id")), []).append((cid, bool(d.get("n", True))))
    if not follow:
        return
    if st.get("mydir_day") == now.strftime("%Y-%m-%d") and not st.get("dir_force_my"):
        return
    st["mydir_day"], st["dir_force_my"] = now.strftime("%Y-%m-%d"), False
    out, seen_all = {}, st.setdefault("mydir_seen", {})
    for pid, fl in list(follow.items())[:60]:
        try:
            name, films = dir_films(int(pid))
            sc = dir_score(films, budget)
        except Exception as e:
            print(f"Режисер {pid}: {err_text(e)[:50]}"); continue
        out[pid] = {"name": name, **sc, "films": films}
        known = set(seen_all.get(pid) or [])
        fresh = [f for f in films if f"{f['k']}{f['id']}" not in known and (not f["d"] or f["d"] >= (now - timedelta(days=120)).strftime("%Y-%m-%d"))]
        if known and fresh:                           # 🔔 новий / анонсований фільм режисера
            for f in fresh[:3]:
                soon = f["d"] and f["d"] > now.strftime("%Y-%m-%d")
                txt = (f"🎬 <b>{esc(name)}</b>: {'🔜 анонсовано' if soon or not f['d'] else '🆕 новий'} {'серіал' if f['k'] == 'tv' else 'фільм'} — "
                       f"<a href=\"https://www.themoviedb.org/{f['k']}/{f['id']}\">{esc(f['t'])}</a>{f' ({esc(f['y'])})' if f['y'] else ''}"
                       f"{f' · вихід {esc(f[chr(100)])}' if soon else ''}\n<i>🍿 Кіно → 🎬 Мої режисери</i>")
                for cid, on in fl:
                    if on:
                        DIR_MSGS.append((cid, txt))
        seen_all[pid] = [f"{f['k']}{f['id']}" for f in films]
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=dir_my.json", {"at": now.strftime("%d.%m %H:%M"), "d": out})
        print(f"🎬 Мої режисери: {len(out)} режисерів, сповіщень {len(DIR_MSGS)}")
    except Exception as e:
        print(f"Мої режисери → бот: {err_text(e)[:60]}")


DIR_MSGS: list = []


# ---------- 🎯 YouTube «Для вас»: індекс цікавості (випереджає свій канал, швидкість, залученість, ваші теми, антиклікбейт) + 💎 приховані перлини ----------
YT_CLICK = re.compile(r"шок|жесть|ви не повірите|терміново|скандал|!!!|🔥🔥|😱", re.I)


def yt_foryou(st: dict, now: datetime) -> None:
    if not (WORKER_MODE and YT_KEY) or st.get("ytf_week") == f"{now:%G%V}" and not st.get("ytf_force"):
        return
    st["ytf_force"] = False
    api = lambda path, **q: http_json(f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode({**q, "key": YT_KEY}))
    try:
        ych = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=yt_ch.json") or {}
    except Exception:
        ych = {}
    chans = {}                                           # канал → тема
    for theme, lst in (ych.get("themes") or {}).items():
        for c in lst:
            chans.setdefault(c["id"], theme)
    for cid_ in st.get("yt_fav") or []:
        chans.setdefault(cid_, "⭐")
    mute, fb = set(st.get("yt_mute") or []), st.get("yt_fb") or {}
    ids = list(chans)[:420]
    if not ids:
        print("YouTube «Для вас»: немає каналів (спершу 📺 цікаві канали)"); return
    meta = {}
    for k in range(0, len(ids), 50):
        for c in api("channels", part="statistics,contentDetails,snippet", id=",".join(ids[k:k + 50])).get("items", []):
            meta[c["id"]] = {"subs": int((c.get("statistics") or {}).get("subscriberCount") or 0), "up": c["contentDetails"]["relatedPlaylists"]["uploads"], "t": c["snippet"]["title"]}
    vids = []
    for cid_, m in meta.items():
        if cid_ in mute:
            continue
        try:
            pl = api("playlistItems", part="contentDetails", playlistId=m["up"], maxResults=10).get("items", [])
            vids.append((cid_, [x["contentDetails"]["videoId"] for x in pl]))
        except Exception:
            pass
    allv = [v for _, vs in vids for v in vs]
    stats = {}
    for k in range(0, len(allv), 50):
        for v in api("videos", part="statistics,snippet,contentDetails,status", id=",".join(allv[k:k + 50])).get("items", []):
            stats[v["id"]] = v
    cand = []
    for cid_, vs in vids:
        views = [int((stats.get(v) or {}).get("statistics", {}).get("viewCount") or 0) for v in vs if v in stats]
        if len(views) < 4:
            continue
        med = sorted(views)[len(views) // 2] or 1
        for v in vs:
            x = stats.get(v)
            if not x:
                continue
            sn, sc = x["snippet"], x.get("statistics", {})
            pub = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
            age_h = max(1.0, (datetime.now(timezone.utc) - pub).total_seconds() / 3600)
            if age_h > 18 * 24:
                continue                                  # свіжість ≤18 днів — перлини встигають набрати перегляди
            d_ = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", x["contentDetails"].get("duration") or "")
            secs = (int(d_.group(1) or 0) * 3600 + int(d_.group(2) or 0) * 60 + int(d_.group(3) or 0)) if d_ else 0
            txt = sn.get("title", "") + " " + (sn.get("description") or "")[:200]
            if secs < 480 or yt_pol(txt, sn.get("channelTitle", ""), sn.get("channelId", ""), st) or YT_SPORT.search(txt):
                continue                                  # коротше 8 хв, політика, спорт — ні
            if sn.get("categoryId") == "20" or YT_GAMES.search(txt + " " + " ".join(sn.get("tags") or [])) or (x.get("status") or {}).get("madeForKids"):
                continue                                  # ігри й дитяче — ні
            if sn.get("categoryId") == "10" or YT_MUSIC.search(sn.get("title", "")) or re.search(r"\s-\s*Topic$", meta[cid_]["t"]):
                continue                                  # 🎵 музика, кліпи, кавери й автоканали «- Topic» — ні (тут лише змістовне)
            if chans[cid_] != "⭐" and yt_junk(sn.get("title", ""), sn.get("description") or "", meta[cid_]["t"], sn.get("categoryId") or ""):
                continue                                  # телешоу, новини, лекції закладів, авто, огляди техніки — ні
            if not yt_is_ua(sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "", sn.get("title", "") + " " + (sn.get("description") or "")[:300]):
                continue                                  # лише українською
            vw, lk, cm = int(sc.get("viewCount") or 0), int(sc.get("likeCount") or 0), int(sc.get("commentCount") or 0)
            outlier = vw / med                            # 🚀 випереджає свій канал
            speed = (vw / age_h) / (med / (7 * 24))       # ⚡ швидкість відносно звичайної для каналу
            eng = (lk + 3 * cm) / max(1, vw)              # 💬 залученість
            score = 2.0 * min(outlier, 10) ** 0.5 + 1.0 * min(speed, 20) ** 0.5 + 40 * min(eng, 0.15) + (1.5 if chans[cid_] == "⭐" else 0) \
                + max([w for rx, w, _ in YT_LIKE if rx.search(txt + " " + " ".join(sn.get("tags") or []))] or [0]) \
                + 1.0 * float(fb.get(cid_, 0)) - (1.5 if YT_CLICK.search(sn.get("title", "")) else 0) \
                + (0.8 if sn.get("categoryId") in ("27", "28") else 0)   # освіта, наука
            cand.append({"id": v, "t": sn["title"][:90], "c": meta[cid_]["t"][:40], "ch": cid_, "th": chans[cid_], "views": vw, "o": round(outlier, 1), "sc": round(score, 2),
                         "gem": 5000 <= meta[cid_]["subs"] <= 300000 and outlier >= 2.0, "min": secs // 60})
    cand.sort(key=lambda x: -x["sc"])
    pick, per = [], {}
    for x in cand:                                        # 🌈 не більше 2 відео з каналу
        if per.get(x["ch"], 0) >= 2:
            continue
        per[x["ch"]] = per.get(x["ch"], 0) + 1; pick.append(x)
    out = {"at": now.strftime("%d.%m %H:%M"), "items": pick[:60], "gems": [x for x in pick if x["gem"]][:40]}
    try:
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=yt_foryou.json", out)
        st["ytf_week"] = f"{now:%G%V}"
        print(f"YouTube «Для вас»: кандидатів {len(cand)}, у добірці {len(out['items'])}, перлин {len(out['gems'])}")
    except Exception as e:
        print(f"YouTube «Для вас» → бот: {err_text(e)[:60]}")


# ---------- ▶️ Топ тижня: що НЕ беремо (телешоу, новини, лекції закладів, авто, огляди техніки) ----------
YT_TVCH = re.compile(r"телеканал|телебачення|\b1\+1\b|\bстб\b|\bictv\b|новий канал|\bінтер\b|\bтет\b|\bнтн\b|\b2\+2\b|трк україна|україна ?24|суспільне|еспресо|\bпрямий\b|5 канал|24 канал|"
                     r"київ ?24|\bтсн\b|\btv\b|\bтб\b|\bnews\b|новини|уніан|unian|українська правда|громадське|hromadske|радіо свобода|\bbbc\b|\bdw\b|голос америки|укрінформ|"
                     r"цензор|обозреватель|\bрбк\b|\bnv\b|телеграф|telegraf|главком|апостроф|ліга\.?net|економічна правда|дзеркало тижня|слово і діло", re.I)
YT_SHOWS = (r"говорить (вся )?(україна|країна)|стосується кожного|один за всіх|хата на тата|супермама|зважені та щасливі|ма[йс]тер ?шеф|холостя[кч]|танці з зірками|голос країни|"
            r"х-?фактор|україна має талант|битва екстрасенсів|слідство ведуть|речдок|вещдок|реальна містика|агенти справедливості|сімейні мелодрами|\bжвл\b|життя відомих людей|світське життя|"
            r"сніданок з 1|ранок з україною|зірковий шлях|від пацанки до панночки|топ-?модель по-українськи|кохання на виживання|одруження наосліп|міняю жінку|\bревізор|аферисти в мережах|"
            r"орел і решка|ліга сміху|вечірній квартал|квартал 95|дизель шоу|шоу «?маска|ліпсінк|хто зверху|врятуйте нашу сім|наречена для тата|я соромлюсь свого тіла|детектор брехні|"
            r"кохана,? ми вбиваємо дітей|таємний агент")
YT_TVNAME = re.compile(YT_SHOWS, re.I)                # назва телешоу — у назві КАНАЛУ (офіційний канал шоу)
YT_TVSHOW = re.compile(r"(" + YT_SHOWS + r").{0,80}(випуск|сезон|сері[яї]|повний|ефір|фінал|\d{2}\.\d{2}\.\d{2})|(випуск|сезон|повний ефір).{0,40}(" + YT_SHOWS + r")|ток-?шоу", re.I)   # сам випуск телешоу
YT_BLOGREV = re.compile(r"розбір|огляд|реакці|аналіз|обговор|думк[аи] про|що не так|пояснюю|рецензі", re.I)   # розбір / реакція блогера на шоу — можна
YT_SERIES = re.compile(r"\b\d+\s*[-–]?\s*сері[яї]\b|(всі|усі) серії|мелодрам|серіал 20\d\d|фільм 20\d\d|повний фільм|фільм повністю", re.I)   # серії серіалів і фільми цілком
YT_EDUCH = re.compile(r"університет|інститут|національн\w+ академі|коледж|ліцей|гімназі|кафедр|факультет|\bкпі\b|\bкну\b|наукма|prometheus|всеосвіт|на урок|всеукраїнськ\w+ школ|освіторі|"
                      r"міністерств|\bмон\b|департамент освіти|бібліотек", re.I)
YT_EDU = re.compile(r"вебінар|семінар|конференці|круглий стіл|онлайн.?урок|урок\s*(№|\d)|\d+\s*клас\b|\bнмт\b|\bзно\b|підготовка до (нмт|зно|іспит)|захист дисертац|день відкритих дверей|"
                    r"вступна кампанія|засідання|курс лекцій|навчальн\w+ (курс|відео|фільм)|методичн", re.I)
YT_LECT = re.compile(r"лекці[яїю]", re.I)                # «лекція» — ні, якщо це не ваші теми (стосунки, психологія, наука простими словами…)
YT_AUTO = re.compile(r"\bавто\b|автомоб|автоновин|автоогляд|автоблог|тест.?драйв|електромоб|електрокар|кросовер|\bседан|позашляховик|\bbmw\b|mercedes|toyota|\btesla\b|volkswagen|skoda|renault|"
                     r"hyundai|\bkia\b|\baudi\b|nissan|mazda|\bford\b|розмитнен|автобазар|автосалон|\bшини\b|зимов\w+ гум|\bдтп\b|\bпдр\b|техогляд|мотоцикл|\bмото\b", re.I)
YT_TECHX = re.compile(r"iphone|айфон|samsung|galaxy [szа]\d|pixel \d|xiaomi|redmi|\bpoco\b|huawei|oneplus|гаджет|смартфон|ноутбук|unboxing|розпаков|відеокарт|процесор|ryzen|\bintel\b|nvidia|"
                      r"rtx ?\d|навушник|airpods|планшет|\bipad|macbook|apple watch|смарт.?годинник|телевізор \d|\bмонітор\b|збірка пк|ігровий пк|бенчмарк|android \d|\bios ?\d|windows 1\d|"
                      r"огляд (телефон|смартфон|ноутбук|камер|планшет|навушник|техніки|гаджет|новинок техніки)|техноблог|повербанк|зарядн\w+ станц|ecoflow|bluetti|\bгенератор\b|інвертор", re.I)
YT_NEWSX = re.compile(r"підсумки (дня|тижня)|головне за (день|тиждень|добу)|терміново|брифінг|звернення президента|пресконференц|спецвипуск|телемарафон|єдині новини|"
                      r"прогноз погоди|курс (валют|долара)|гороскоп|останні події|огляд преси", re.I)
YT_FLOORS = (50000, 30000, 20000, 10000, 5000)        # поріг переглядів: беремо найвищий, за якого набирається повний топ; нижче 5 тис. — ніколи


def yt_junk(title: str, desc: str, channel: str, cat: str = "") -> str:
    """Причина не брати відео в добірки YouTube ("" — підходить): телешоу, новини, лекції закладів, авто, огляди техніки."""
    txt = f"{title} {desc[:300]}"
    if YT_TVCH.search(channel) or YT_TVNAME.search(channel) or ((YT_SERIES.search(title) or YT_TVSHOW.search(title)) and not YT_BLOGREV.search(title)):
        return "телешоу"
    if cat == "25" or YT_NEWSX.search(txt):
        return "новини"
    if YT_EDUCH.search(channel) or YT_EDU.search(txt) or (YT_LECT.search(title) and not any(rx.search(txt) for rx, _w, _e in YT_LIKE)):
        return "лекції"
    if cat == "2" or YT_AUTO.search(title + " " + channel):
        return "авто"
    if YT_TECHX.search(title + " " + channel):
        return "техніка"
    return ""


def build_youtube(st: dict, now: datetime) -> str | None:
    """▶️ Справді популярне українською за 7 днів.
    Звідки: тренди YouTube в Україні + найпереглядуваніше за тиждень (пошук за переглядами) + свіже з ваших тематичних і ⭐ улюблених каналів.
    Не беремо: російське, політику й новини, телешоу й серіали, лекції закладів, авто, огляди техніки, ігри, спорт, дитяче, Shorts, «- Topic».
    Поріг переглядів — найвищий, за якого набирається повний топ (нижче 5 тис. — ніколи). Порядок — насамперед за переглядами."""
    if not YT_KEY:
        print("YT_KEY не задано — YouTube пропущено")
        return None
    from concurrent.futures import ThreadPoolExecutor
    from collections import Counter
    start = now - timedelta(days=7)
    after = start.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    api = lambda path, **q: http_json(f"https://www.googleapis.com/youtube/v3/{path}?" + urllib.parse.urlencode({**q, "key": YT_KEY}))
    vids, token = [], ""
    for _ in range(4):                                 # A. «У тренді» в Україні
        try:
            r = api("videos", part="snippet,statistics,contentDetails,status", chart="mostPopular", regionCode="UA",
                    maxResults=50, **({"pageToken": token} if token else {}))
        except Exception as e:
            print(f"YouTube trending: {err_text(e)[:200]}")
            break
        vids += r.get("items", [])
        token = r.get("nextPageToken")
        if not token:
            break
    trend_ids = {v.get("id") for v in vids}                 # 🔥 офіційні тренди YouTube в Україні — головний сигнал
    for cat_ in ("23", "24", "28", "27", "10", "1", "22", "26", "19", "15"):  # + тренди за категоріями: гумор, розваги, наука, освіта, музика, кіно, блоги, «як це зробити»
        try:
            vids += api("videos", part="snippet,statistics,contentDetails,status", chart="mostPopular", regionCode="UA", videoCategoryId=cat_, maxResults=50).get("items", [])
        except Exception:
            pass
    n_trend = len(vids)
    trend_ids |= {v.get("id") for v in vids}
    ids: list[str] = []

    def srch(**q) -> dict:
        return api("search", part="id", type="video", order="viewCount", regionCode="UA", relevanceLanguage="uk", maxResults=50, publishedAfter=after, **q)
    for dur_ in ("medium", "long"):                   # B. найпереглядуваніше за тиждень українською (без запиту): 4–20 хв і 20+ хв, по 2 сторінки
        tok_ = ""
        for _ in range(2):
            try:
                r = srch(videoDuration=dur_, **({"pageToken": tok_} if tok_ else {}))
            except Exception as e:
                print(f"YouTube search {dur_}: {err_text(e)[:120]}")
                break
            ids += [x["id"]["videoId"] for x in r.get("items", []) if x.get("id", {}).get("videoId")]
            tok_ = r.get("nextPageToken")
            if not tok_:
                break
    wk_ = int(now.strftime("%V"))
    th_ = list(YT_THEMES.values())
    useful_q = [th_[(wk_ + i) % len(th_)][0] for i in range(3)]   # + 3 теми з підбірок (по колу щотижня): психологія, стосунки, подкасти, здоровʼя…
    for q in ("що|як|чому|це|коли", "україна|українською|київ|наші", "влог|реакція|розбір|історія|челендж|подкаст|інтервʼю|стендап", *useful_q):
        try:                                           # C. пошук за українськими словами й темами
            r = srch(q=q)
            ids += [x["id"]["videoId"] for x in r.get("items", []) if x.get("id", {}).get("videoId")]
        except Exception as e:
            print(f"YouTube search: {err_text(e)[:200]}")
    n_search = len(set(ids))
    curated: set = set()                               # D. свіже з ваших тематичних каналів (📺 цікаві канали) і ⭐ улюблених — блогери, психологи, сексологи, розбори
    try:
        ych = http_json(f"{SYNC_URL}/fileget?key={urllib.parse.quote(SYNC_KEY)}&name=yt_ch.json") or {} if (SYNC_URL and SYNC_KEY) else {}
    except Exception:
        ych = {}
    chs = [c["id"] for lst in (ych.get("themes") or {}).values() for c in lst[:20]] + list(st.get("yt_fav") or [])
    chs = [c for c in dict.fromkeys(chs) if c not in set(st.get("yt_mute") or [])][:240]
    ups: dict = {}
    for k in range(0, len(chs), 50):
        try:
            for c in api("channels", part="contentDetails", id=",".join(chs[k:k + 50])).get("items", []):
                ups[c["id"]] = c["contentDetails"]["relatedPlaylists"]["uploads"]
        except Exception as e:
            print(f"YouTube канали (топ): {err_text(e)[:100]}")
    cut14 = (now - timedelta(days=14)).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")

    def last_uploads(pl: str) -> list:
        try:
            return [x["contentDetails"]["videoId"] for x in api("playlistItems", part="contentDetails", playlistId=pl, maxResults=8).get("items", [])
                    if (x["contentDetails"].get("videoPublishedAt") or "9") >= cut14]
        except Exception:
            return []
    if ups:
        with ThreadPoolExecutor(8) as ex:              # паралельно — 200+ каналів за кілька секунд
            cur_ids = [v for l_ in ex.map(last_uploads, list(ups.values())) for v in l_]
        ids += cur_ids
        curated = set(ups)
    n_cur = len(curated)
    have = {v.get("id") for v in vids}
    need = [i for i in dict.fromkeys(ids) if i not in have]
    for k in range(0, len(need), 50):
        try:
            vids += api("videos", part="snippet,statistics,contentDetails,status", id=",".join(need[k:k + 50])).get("items", [])
        except Exception as e:
            print(f"YouTube videos: {err_text(e)[:200]}")
    seen = set(st.get("yt_seen", []))
    fav, mute = set(st.get("yt_fav") or []), set(st.get("yt_mute") or [])
    good, late, ids_ok, why = [], [], set(), Counter()
    polc, allc = Counter(), Counter()                  # 🚫 канал, що часто публікує політику/війну (≥2 відео і ≥30%), — прибираємо повністю й запам'ятовуємо на півроку
    for v in vids:
        sn = v.get("snippet", {})
        allc[sn.get("channelId")] += 1
        if sn.get("categoryId") == "25" or yt_pol(sn.get("title", "") + " " + (sn.get("description") or "")[:300], sn.get("channelTitle", "")):
            polc[sn.get("channelId")] += 1
    pch = st.setdefault("yt_polch", {})
    for ch_, n_ in polc.items():
        if ch_ and n_ >= 2 and n_ / max(1, allc[ch_]) >= 0.3 and ch_ not in fav:
            pch[ch_] = now.strftime("%Y-%m-%d")
    lim_ = (now - timedelta(days=180)).strftime("%Y-%m-%d")
    st["yt_polch"] = {k: d for k, d in pch.items() if d >= lim_}
    cut14_dt = now - timedelta(days=14)
    for v in vids:
        sn = v.get("snippet", {})
        lang = (sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "").lower()
        title, desc, chan = sn.get("title", ""), sn.get("description") or "", sn.get("channelTitle", "")
        txt = title + " " + desc[:300]
        try:
            pub = datetime.fromisoformat(sn.get("publishedAt", "").replace("Z", "+00:00"))
        except Exception:
            continue
        if v.get("id") in ids_ok or v.get("id") in seen or pub < cut14_dt:
            continue                                   # повтор або старе
        secs_ = iso_dur((v.get("contentDetails") or {}).get("duration"))
        if (v.get("status") or {}).get("madeForKids") or secs_ <= 180 or re.search(r"#shorts?\b|#reels?\b|\bshorts\b", txt, re.I):
            why["дитяче/Shorts"] += 1; continue        # дитяче, Shorts і Reels (до 3 хв) — ні
        if not yt_is_ua(lang, txt):
            why["не українською"] += 1; continue      # лише українською; російське — ні
        if sn.get("channelId") in mute:
            why["приховані канали"] += 1; continue
        if sn.get("categoryId") == "25" or (sn.get("channelId") not in fav and yt_pol(txt, chan, sn.get("channelId", ""), st)):
            why["політика/новини"] += 1; continue
        if sn.get("categoryId") == "17" or YT_SPORT.search(txt + " " + chan):
            why["спорт"] += 1; continue
        if sn.get("categoryId") == "20" or YT_GAMES.search(txt + " " + chan + " " + " ".join(sn.get("tags") or [])):
            why["ігри"] += 1; continue
        if re.search(r"\s-\s*Topic$", chan):
            why["музика «- Topic»"] += 1; continue    # автоканали YouTube Music (трек без відео)
        j_ = "" if sn.get("channelId") in fav else yt_junk(title, desc, chan, sn.get("categoryId") or "")   # ⭐ улюблені канали — без цього фільтра
        if j_:
            why[j_] += 1; continue
        ids_ok.add(v.get("id"))
        (good if pub >= start else late).append(v)
    vw = lambda v: int(v["statistics"].get("viewCount", 0) or 0)
    is_music = lambda v: v["snippet"].get("categoryId") == "10" or bool(YT_MUSIC.search(v["snippet"].get("title", "")))

    def capacity(pool: list) -> int:                   # скільки вийде в топ з урахуванням «не більше 2 з каналу» і «не більше 3 кліпів»
        per, n_, m_ = Counter(), 0, 0
        for v in pool:
            ch = v["snippet"].get("channelId")
            if per[ch] >= 2 or (is_music(v) and m_ >= 3):
                continue
            per[ch] += 1; n_ += 1; m_ += is_music(v)
        return n_
    floor = YT_FLOORS[-1]
    for fl in YT_FLOORS:                               # 📊 найвищий поріг переглядів, за якого набирається повний топ (20)
        if capacity([v for v in good if vw(v) >= fl]) >= 24:
            floor = fl
            break
    pool = [v for v in good if vw(v) >= floor]
    if capacity(pool) < 20:                            # тиждень виявився бідним — добираємо найпопулярнішим за 8–14 днів (а не слабким)
        pool += sorted((v for v in late if vw(v) >= max(floor, 10000)), key=vw, reverse=True)[:30]
    print(f"YouTube: тренди {n_trend} · пошук {n_search} · ваших каналів {n_cur} → українських без зайвого {len(good)} (+{len(late)} за 8–14 дн.) · поріг {floor // 1000} тис. → {len(pool)}"
          f" · відсіяно: {', '.join(f'{k} {n}' for k, n in why.most_common(8))}")
    vv_ = sorted(vw(v) for v in pool) or [0]
    p70 = vv_[int(len(vv_) * 0.7)] if vv_ else 0      # «хіт» — у верхніх 30% за переглядами

    def interest(v):                                  # 🎯 насамперед перегляди; далі — залученість, швидкість, ваші теми, ваші канали
        stt_, sn_ = v["statistics"], v["snippet"]
        views_, likes_, com_ = vw(v), int(stt_.get("likeCount", 0) or 0), int(stt_.get("commentCount", 0) or 0)
        try:
            hrs = max(1.0, (now - datetime.fromisoformat(sn_["publishedAt"].replace("Z", "+00:00"))).total_seconds() / 3600)
        except Exception:
            hrs = 72.0
        txt_ = sn_.get("title", "") + " " + (sn_.get("description") or "")[:300] + " " + " ".join(sn_.get("tags") or [])
        sc = math.log10(views_ + 1) + 10 * min((likes_ + 3 * com_) / max(1, views_), 0.08) + 0.35 * math.log10(views_ / hrs + 1)
        sc += 0.35 * max([w for rx, w, _ in YT_LIKE if rx.search(txt_)] or [0])   # стосунки, психологія, гумор, кіно, подкасти, наука… — невеликий плюс (не переважує перегляди)
        if sn_.get("channelId") in curated:
            sc += 0.25                                 # канал із ваших тематичних підбірок
        if is_music(v):
            sc -= 0.6 if views_ >= p70 else 2.0        # 🎵 кліпи — лише хіти й нижче за розмовне
        if YT_CLICK.search(sn_.get("title", "")):
            sc -= 0.4                                  # клікбейт
        if v.get("id") in trend_ids:
            sc += 0.4                                  # 🔥 є в офіційних трендах YouTube Україна
        if views_ >= 50000 and likes_ / max(1, views_) < 0.004:
            sc -= 0.5                                  # мало вподобань на багато переглядів — реклама чи накрутка
        if "commentCount" not in stt_:
            sc -= 0.2                                  # коментарі вимкнено
        if YT_COMPIL.search(sn_.get("title", "")):
            sc -= 0.3                                  # нарізки й компіляції чужого
        return sc * (1.15 if sn_.get("channelId") in fav else 1)   # ⭐ улюблені канали — вище
    good = sorted(pool, key=interest, reverse=True)
    top, per_channel, mus = [], {}, 0
    for v in good:
        ch = v["snippet"].get("channelId")
        if per_channel.get(ch, 0) >= 2:                        # не більше 2 відео з каналу
            continue
        if is_music(v):
            if mus >= (2 if len(top) < 10 else 3):             # 🎵 у топ-10 — не більше 2 кліпів, у 20 — 3
                continue
            mus += 1
        per_channel[ch] = per_channel.get(ch, 0) + 1
        top.append(v)
        if len(top) == 20:                                     # 10 у повідомленні + «▶️ ще 10»
            break
    st["yt_diag"] = f"поріг {floor // 1000} тис., у топі {len(top)} з {len(pool)}"
    end = now + timedelta(days=1)                              # для підпису періоду (start … сьогодні)
    if not top:
        return None
    st["yt_seen"] = (st.get("yt_seen", []) + [v["id"] for v in top])[-800:]
    items = []
    more_top, top = top[10:], top[:10]
    try:                                               # «▶️ ще 10» і список каналів для 🚫/⭐ — у бота
        http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=yt_more.json",
                  {"more": [{"t": v["snippet"]["title"][:90], "c": v["snippet"].get("channelTitle", "")[:40], "id": v["id"], "views": int(v["statistics"].get("viewCount", 0))} for v in more_top],
                   "top": [{"t": v["snippet"]["title"][:90], "c": v["snippet"].get("channelTitle", "")[:40], "id": v["id"], "views": int(v["statistics"].get("viewCount", 0))} for v in top],
                   "ch": [[v["snippet"].get("channelId"), v["snippet"].get("channelTitle", "")[:40]] for v in top + more_top]})
    except Exception as e:
        print(f"YouTube «ще 10» → бот: {err_text(e)[:60]}")
    for i, v in enumerate(top, 1):
        sn, stt = v["snippet"], v["statistics"]
        views, comments = int(stt.get("viewCount", 0)), int(stt.get("commentCount", 0) or 0)
        items.append("<blockquote>"
                     f"▶️ <b>{i}. {esc(sn['title'])}</b>\n"
                     f"📺 {esc(sn.get('channelTitle'))} · ⏱ {dur_text(iso_dur(v['contentDetails']['duration']))}\n"
                     f"👁 <b>{num(views)}</b> переглядів · 💬 <b>{num(comments)}</b> коментарів\n"
                     f'🔗 <a href="https://youtu.be/{v["id"]}">Дивитися</a></blockquote>')
    label = f"{start:%d.%m}–{now:%d.%m}"
    return f"▶️ <b>ТОП-{len(top)} УКРАЇНСЬКОГО YOUTUBE · {label}</b>\n" + "\n".join(items) + "\n<i>Ще 10, улюблені й приховані канали, 📺 цікаві канали за темами — кнопкою «▶️ YouTube» у меню.</i>" + f"\n§RT:yt:{now:%G%V}"


# ---------- погода (Open-Meteo, без ключа) ----------
WMO = {0: ("☀️", "ясно"), 1: ("🌤", "переважно ясно"), 2: ("⛅", "мінлива хмарність"),
       3: ("☁️", "хмарно"), 45: ("🌫", "туман"), 48: ("🌫", "туман"),
       51: ("🌦", "мряка"), 53: ("🌦", "мряка"), 55: ("🌧", "сильна мряка"),
       56: ("🌧", "крижана мряка"), 57: ("🌧", "крижана мряка"),
       61: ("🌦", "невеликий дощ"), 63: ("🌧", "дощ"), 65: ("🌧", "сильний дощ"),
       66: ("🌧", "крижаний дощ"), 67: ("🌧", "крижаний дощ"),
       71: ("🌨", "невеликий сніг"), 73: ("🌨", "сніг"), 75: ("❄️", "сильний сніг"),
       77: ("🌨", "снігова крупа"), 80: ("🌦", "короткочасний дощ"), 81: ("🌧", "зливи"),
       82: ("⛈", "сильні зливи"), 85: ("🌨", "снігопад"), 86: ("❄️", "сильний снігопад"),
       95: ("⛈", "гроза"), 96: ("⛈", "гроза з градом"), 99: ("⛈", "гроза з градом")}
PERIODS = [("🌙", "ніч", 0, 6), ("🌅", "ранок", 6, 12), ("☀️", "день", 12, 18), ("🌆", "вечір", 18, 24)]


def fetch_weather(lat: float = LAT, lon: float = LON) -> dict:
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}&timezone=Europe%2FKyiv&wind_speed_unit=ms&forecast_days=3"
           "&hourly=temperature_2m,apparent_temperature,precipitation_probability,precipitation,weather_code,wind_speed_10m,wind_gusts_10m,relative_humidity_2m"
           "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
           "sunrise,sunset,uv_index_max,precipitation_sum")
    return http_json(url)


def t_fmt(v: float) -> str:
    v = round(v)
    return f"+{v}°" if v > 0 else f"{v}°"


def weather_text(w: dict, day, title: str) -> str:
    h, dl = w["hourly"], w["daily"]
    key = day.isoformat()
    rows, rainy, gust_max, snow = [], [], 0.0, False
    for icon, name, h1, h2 in PERIODS:
        idx = [i for i, t in enumerate(h["time"])
               if t.startswith(key) and h1 <= int(t[11:13]) < h2]
        if not idx:
            continue
        temps = [h["temperature_2m"][i] for i in idx]
        code = max(h["weather_code"][i] or 0 for i in idx)
        prob = max(h["precipitation_probability"][i] or 0 for i in idx)
        wind = max(h["wind_speed_10m"][i] or 0 for i in idx)
        gust_max = max(gust_max, max(h["wind_gusts_10m"][i] or 0 for i in idx))
        snow = snow or code in (71, 73, 75, 77, 85, 86)
        lo, hi = t_fmt(min(temps)), t_fmt(max(temps))
        temp = lo if lo == hi else f"{lo}…{hi}"
        w_icon, w_txt = WMO.get(code, ("🌡", ""))
        extra = (f" · 💧{prob}%" if prob >= 20 else "") + (f" · 💨{round(wind)} м/с" if wind >= 7 else "")
        rows.append(f"{icon} {name}: <b>{temp}</b> {w_icon} {w_txt}{extra}")
        if prob >= 50:
            rainy.append(name)
    if key not in dl["time"]:
        return f"🌤 <b>ПОГОДА · {title.upper()}</b>\nПрогнозу ще немає"
    d = dl["time"].index(key)
    tmin, tmax = dl["temperature_2m_min"][d], dl["temperature_2m_max"][d]
    di = [i for i, t in enumerate(h["time"]) if t.startswith(key) and 7 <= int(t[11:13]) < 22]   # денні години — для «відчувається», вологості й дощу
    det = []
    if di and h.get("apparent_temperature"):
        a_ = [h["apparent_temperature"][i] for i in di if h["apparent_temperature"][i] is not None]
        if a_:
            det.append(f"🌡 відчувається {t_fmt(min(a_))}…{t_fmt(max(a_))}")
    if di and h.get("relative_humidity_2m"):
        hu = [h["relative_humidity_2m"][i] for i in di if h["relative_humidity_2m"][i] is not None]
        if hu:
            det.append(f"💦 вологість {round(sum(hu) / len(hu))}%")
    psum = (dl.get("precipitation_sum") or [None] * 3)[d]
    if psum and psum >= 0.3:
        det.append(f"🌧 опадів {psum:.1f} мм")
    wet = [int(h["time"][i][11:13]) for i in di if (h["precipitation_probability"][i] or 0) >= 50]
    rain_win = ""
    if wet:                                           # коли саме найімовірніший дощ / сніг
        a0, b0 = wet[0], wet[0]
        for x_ in wet[1:]:
            if x_ == b0 + 1:
                b0 = x_
            else:
                break
        pmax = max(h["precipitation_probability"][i] or 0 for i in di)
        rain_win = f"☔ найімовірніше {a0:02d}:00–{b0 + 1:02d}:00 (до {pmax}%)"
    lines = [f"🌤 <b>ПОГОДА {title.upper()} · {WD_SHORT[day.weekday()]} {day:%d.%m}</b>",
             f"📍 {PLACE} · <b>{t_fmt(tmin)}…{t_fmt(tmax)}</b>"]
    if det:
        lines.append(" · ".join(det))
    lines.append("<blockquote>" + "\n".join(rows) + "</blockquote>")
    if rain_win:
        lines.append(rain_win)
    tips = []
    if rainy:
        tips.append(f"☂️ <b>Візьміть парасольку</b> ({', '.join(rainy)})")
    if snow:
        tips.append("❄️ <b>Можливий сніг</b> — обережно на дорогах")
    if tmin <= 0:
        tips.append(f"🧤 <b>Мороз до {t_fmt(tmin)}</b>")
    if gust_max >= 15:
        tips.append(f"💨 <b>Пориви вітру до {round(gust_max)} м/с</b>")
    if d > 0:
        diff = round(tmax - dl["temperature_2m_max"][d - 1])
        if diff <= -4:
            tips.append(f"🧥 <b>Холодніше, ніж напередодні, на {abs(diff)}°</b>")
        elif diff >= 4:
            tips.append(f"😎 Тепліше, ніж напередодні, на {diff}°")
    if (dl.get("uv_index_max") or [0] * 3)[d] and dl["uv_index_max"][d] >= 6:
        tips.append("🧴 Високий УФ-індекс")
    lines += tips or ["👌 Без погодних сюрпризів"]
    sr, ss = dl["sunrise"][d][11:16], dl["sunset"][d][11:16]
    lines.append(f"<i>🌅 схід {sr} · 🌇 захід {ss}</i>")
    return "\n".join(lines)


WX3_KB = {"inline_keyboard": [[{"text": "⏱ 3 год", "callback_data": "wx:n"}], [{"text": "📅 3 дні", "callback_data": "wx:3"}, {"text": "📅 7 днів", "callback_data": "wx:7"}, {"text": "📅 10 днів", "callback_data": "wx:10"}]]}


def weather_for(now: datetime, lat: float = LAT, lon: float = LON, place: str | None = None) -> str | None:
    """До 18:00 — на сьогодні, після — на завтра. place — район підписника."""
    try:
        w = fetch_weather(lat, lon)
    except Exception as e:
        print(f"Погода: {e}")
        return None
    t = (weather_text(w, now.date(), "сьогодні") if now.hour < 18
         else weather_text(w, now.date() + timedelta(days=1), "на завтра"))
    return t.replace(PLACE, place) if (t and place) else t


def set_commands() -> None:
    http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/setMyCommands",
              {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})


# ---------- екстрені відключення (публічний Telegram-канал) ----------
def http_text(url: str) -> str:
    for attempt in range(2):                          # 🔁 один повтор при обриві / 502–504
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            out = _fetch_deadline(req, 30).decode("utf-8", "replace")
            if attempt:
                NET_STATS["ok"] += 1
            return out
        except Exception as e:
            if attempt == 0 and _transient(e):
                NET_STATS["retry"] += 1; _time.sleep(2); continue
            raise


def channel_posts(channel: str | None = None) -> list[tuple[int, datetime, str]]:
    page = http_text(f"https://t.me/s/{channel or CHANNEL}")
    posts = []
    for chunk in page.split('data-post="')[1:]:
        m_id = re.match(r'[^/"]+/(\d+)"', chunk)
        m_tx = re.search(r'class="tgme_widget_message_text js-message_text"[^>]*>(.*?)</div>', chunk, re.S)
        m_dt = re.search(r'<time datetime="([^"]+)"', chunk)
        if not (m_id and m_tx and m_dt):
            continue
        text = re.sub(r"<br\s*/?>", "\n", m_tx.group(1))
        text = html.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        posts.append((int(m_id.group(1)), datetime.fromisoformat(m_dt.group(1)).astimezone(TZ), text))
    return sorted(posts)


CANCEL_WORDS = ("скасов", "відмін", "припин", "заверш", "не застосов", "більше не", "закінч", "відновлено графік",
                "повертаємось до граф", "повертаємося до граф")


def emerg_kind(text: str) -> str | None:
    t = text.lower()
    if "екстрен" not in t:
        return None
    return "off" if any(w in t for w in CANCEL_WORDS) else "on"


# Telegram-канали для екстрених: (ім'я, назва, лише пости про Київ?)
EMERG_CHANNELS = [("yaskravyi_power", "канал ЖК «Яскравий»", False),
                  ("dtek_kem", "ДТЕК Київські електромережі", False),
                  ("DTEKKyivskielectromerezhi", "ДТЕК Київські електромережі", False),
                  ("dtekkem", "ДТЕК Київські електромережі", False)]
EM_ON = re.compile(r"(застосову\w*|діють|запроваджен\w*|оголошен\w*|введен\w*)\s+(\w+\s+){0,2}(екстрен|аварійн)\w*\s+відключ|"
                   r"(екстрен|аварійн)\w*\s+відключення\s+(застосову|діють|запроваджен)|"
                   r"графік\w*\s+(стабілізаційн\w*\s+)?(погодинних\s+)?відключень\s+не\s+діють", re.I)
EM_OFF = re.compile(r"(екстрен|аварійн)\w*\s+відключення\s+(\w+\s+){0,2}(скасов|відмін|припин|заверш|закінч|не\s+застосову)|"
                    r"(скасов|відмін|припин|заверш|закінч)\w*\s+(\w+\s+){0,2}(екстрен|аварійн)|"
                    r"повертаємо\w*\s+до\s+графік|(знову\s+)?діють\s+(графіки|ГПВ)|відновлено\s+(застосування\s+)?графік", re.I)


EMERG_FAM: list[str] = []                             # зміни статусу окремих джерел — лише вам і дружині


def emergency_channels(st: dict, now: datetime) -> tuple[bool, list[str], dict]:
    """Останнє явне оголошення про екстрені (або їх скасування) у кожному каналі за добу; діє до 12 год."""
    on_any, notes, found, per = False, [], [], {}
    for name, title, kyiv_only in EMERG_CHANNELS:
        try:
            posts = channel_posts(name)
        except Exception as e:
            continue
        if not posts:
            continue
        found.append(name)
        last = None
        for pid, dt, text in posts:
            if now - dt > timedelta(hours=24) or "екстрен" not in text.lower() and "аварійн" not in text.lower():
                continue
            if kyiv_only and not re.search(r"київ", text, re.I):
                continue
            # спершу перевіряємо скасування (в ньому теж є слово «екстрені»)
            kind = "off" if EM_OFF.search(text) else ("on" if EM_ON.search(text) else None)
            if kind:
                last = (kind, dt, text, pid)
        if last:
            kind, dt, text, pid = last
            active = kind == "on" and now - dt < timedelta(hours=12)
            on_any = on_any or active
            short = " ".join(text.split())[:140]
            print(f"Екстрені — {title} (@{name}, {dt:%d.%m %H:%M}): {'ТАК' if active else 'ні'} · «{short}»")
            if active:
                notes.append(f"{title}: {short}")
            label = "канал ЖК «Яскравий»" if name == "yaskravyi_power" else title
            per[label] = {"on": active, "dt": dt.isoformat(), "text": short}
    print(f"Екстрені — канали знайдено: {found or 'жодного'}")
    return on_any, notes, per


def emergency_yasno(st: dict, now: datetime) -> list[str] | None:
    """Екстрені відключення за офіційним статусом YASNO (компанія ДТЕК у Києві). None — якщо YASNO недоступний."""
    data = None
    for attempt in range(2):
        try:
            data = http_json(API_URL)
            break
        except Exception as e:
            print(f"YASNO (екстрені), спроба {attempt + 1}: {err_text(e)[:80]}")
            _time.sleep(3)
    if not isinstance(data, dict):
        return None
    stats = {}
    for grp, g in data.items():
        if isinstance(g, dict):
            stt = ((g.get("today") or {}).get("status")) or "—"
            stats[stt] = stats.get(stt, 0) + 1
    on_y = stats.get("EmergencyShutdowns", 0) > 0
    addr = st.get("addr") or {}
    on_a = bool((addr.get("active") and re.search(r"екстрен", addr.get("reason") or "", re.I))
                or addr.get("city_emergency"))      # сайт ДТЕК; «аварійні роботи» за адресою — не екстрені
    on_c, ch_notes, ch_per = emergency_channels(st, now)   # Telegram: ЖК, Укренерго, ДТЕК (лише явні оголошення)
    on = on_y or on_a or on_c
    print(f"Екстрені: {'ТАК' if on else 'ні'} · YASNO {'так' if on_y else 'ні'} {stats} · "
          f"сайт ДТЕК {'так' if on_a else 'ні'} (адреса: {addr.get('reason') or '—'}; місто: {(addr.get('city_text') or '—')[:120]}) · "
          f"канали {'так' if on_c else 'ні'}")
    ch = st.get("emerg") or {}
    was = bool(ch.get("on"))
    out = []
    if on and not was:
        ch.update(on=True, since=now.isoformat(), src="yasno")
        srcs = ", ".join((["сайт ДТЕК"] if on_a else []) + (["YASNO"] if on_y else [])
                         + [n.split(":")[0] for n in ch_notes]) or "ДТЕК"
        note_t = addr.get("city_text") or (ch_notes[0] if ch_notes else "")
        note = f"<blockquote>{esc(note_t)}</blockquote>\n" if note_t else ""
        out.append("🚨🚨🚨 <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ!</b> 🚨🚨🚨\n"
                   "Графік може не діяти · 🔋 зарядіть пристрої\n" + note + f"<i>джерела: {esc(srcs)}</i>")
    elif was and not on:
        ch.update(on=False, since=now.isoformat(), src="yasno")
        out.append("✅✅ <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ СКАСОВАНО</b> ✅✅\n"
                   "Знову діє графік ДТЕК\n<i>жодне джерело (сайт ДТЕК, YASNO, канали) більше не повідомляє про екстрені</i>")
    st["emerg"] = ch
    global EMERG_SRC
    EMERG_SRC = ", ".join((["YASNO"] if on_y else []) + (["сайт ДТЕК"] if on_a else []) + [n.split(":")[0] for n in ch_notes])
    # зміни статусу окремих джерел (вам і дружині) — якщо загальний статус не змінився
    src_now = {"YASNO": {"on": on_y}, "сайт ДТЕК": {"on": on_a, "text": (addr.get("city_text") or "")[:140]}, **ch_per}
    prev_src = st.get("emerg_src")
    st["emerg_src"] = {k: v["on"] for k, v in src_now.items()}
    if prev_src is not None and not out:
        changed = [k for k, v in src_now.items() if k in prev_src and prev_src[k] != v["on"]]
        for k in changed:
            v = src_now[k]
            when = f" ({datetime.fromisoformat(v['dt']):%d.%m %H:%M})" if v.get("dt") else ""
            state_t = "🚨 <b>оголошено екстрені</b>" if v["on"] else "✅ <b>скасовано</b>"
            still = [n for n, x in src_now.items() if x["on"]]
            tail = (f"<i>Ще повідомляють про екстрені: {esc(', '.join(still))}</i>" if still
                    else "<i>Жодне джерело більше не повідомляє про екстрені</i>")
            quote = f"<blockquote>{esc(v['text'])}</blockquote>\n" if v.get("text") else ""
            EMERG_FAM.append(f"📡 <b>Зміна статусу екстрених</b>\n{esc(k)}: {state_t}{when}\n{quote}{tail}")
    return out


def emergency_check(st: dict, now: datetime) -> list[str]:
    """Нові пости про екстрені відключення -> повідомлення. Помилка не ламає бота."""
    if not CHANNEL:
        return []
    ch = st.get("emerg") or {}
    if ch.get("on") and ch.get("since") and now - datetime.fromisoformat(ch["since"]) > timedelta(hours=24):
        ch["on"] = False                                   # страховка, якщо не було поста про скасування
    try:
        posts = channel_posts()
    except Exception as e:
        print(f"Канал {CHANNEL}: {e}")
        st["emerg"] = ch
        return []
    if not posts:
        st["emerg"] = ch
        return []
    if "last" not in ch:                                   # перший запуск — лише запам'ятати стан
        ch["last"] = posts[-1][0]
        for pid, dt, text in reversed(posts):
            k = emerg_kind(text)
            if k and now - dt < timedelta(hours=24):
                ch["on"], ch["since"] = k == "on", dt.isoformat()
                break
        st["emerg"] = ch
        return []
    out = []
    for pid, dt, text in posts:
        if pid <= ch["last"]:
            continue
        k = emerg_kind(text)
        if not k:
            continue
        excerpt = text if len(text) <= 350 else text[:347].rsplit(" ", 1)[0] + "…"
        src = f'<a href="https://t.me/{CHANNEL}/{pid}">джерело</a> · {dt:%H:%M}'
        if k == "on":
            ch["on"], ch["since"] = True, dt.isoformat()
            out.append("🚨🚨🚨 <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ!</b> 🚨🚨🚨\n"
                       "Графік може не діяти · 🔋 зарядіть пристрої\n"
                       f"<blockquote>{esc(excerpt)}</blockquote>\n{src}")
        else:
            ch["on"], ch["since"] = False, dt.isoformat()
            out.append("✅✅ <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ СКАСОВАНО</b> ✅✅\n"
                       "Знову діє графік ДТЕК\n"
                       f"<blockquote>{esc(excerpt)}</blockquote>\n{src}")
    ch["last"] = max(ch["last"], posts[-1][0])
    st["emerg"] = ch
    return out


def get_updates(offset: int | None) -> list[dict]:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?timeout=0&allowed_updates=%5B%22message%22%2C%22callback_query%22%5D"
    if offset:
        url += f"&offset={offset}"
    try:
        return http_json(url).get("result", [])
    except Exception as e:
        print(f"getUpdates: {e}")
        return []


# ---------- шифрування списку підписників (репозиторій публічний) ----------
def _keystream(n: int, nonce: bytes) -> bytes:
    key = hashlib.sha256(("svitlo-subs:" + BOT_TOKEN).encode()).digest()
    out, i = b"", 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:n]


def enc(obj) -> str:
    raw = json.dumps(obj).encode()
    nonce = os.urandom(16)
    return base64.b64encode(nonce + bytes(a ^ b for a, b in zip(raw, _keystream(len(raw), nonce)))).decode()


def dec(s: str | None) -> list:
    if not s:
        return []
    try:
        b = base64.b64decode(s)
        nonce, c = b[:16], b[16:]
        return json.loads(bytes(a ^ b for a, b in zip(c, _keystream(len(c), nonce))))
    except Exception:
        return []


GS_KEYS = ["upd", "silpo_last", "silpo_more", "silpo_stores", "yt_last", "smm_last", "fact", "fact_day", "fact_png", "emerg", "addr",
           "gh_beat", "heavy_to_last", "kino_q", "kino_gq", "silpo_by", "kino_last",
           "content_pool", "content_seen", "exp_pool", "exp_pool_seen", "para_articles", "kino_seen", "art_seen", "reddit_seen", "push", "gem_block", "gem_used", "thr_spend", "bj"]   # матеріали 18+ з журналів тощо


def mark_upd(st: dict, name: str, ok: bool = True, note: str = "") -> None:
    """Коли й чи успішно оновилась підбірка — для кнопки адміна «🕒 Останнє оновлення»."""
    st.setdefault("upd", {})[name] = {"at": datetime.now(TZ).strftime("%d.%m %H:%M"), "ts": int(_time.time()), "ok": ok, "note": note[:60]}


def push_to_worker(st: dict) -> None:
    """Приватний репозиторій: Cloudflare не бачить state.json і файли — передаємо потрібне в його базу (лише змінене)."""
    if not WORKER_MODE:
        return
    base = f"{SYNC_URL}/{{}}?key={urllib.parse.quote(SYNC_KEY)}"
    ph = st.setdefault("pushed_h", {})
    gs = {k: st[k] for k in GS_KEYS if k in st}
    h = hashlib.md5(json.dumps(gs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]
    if ph.get("gs") != h:
        http_json(base.format("statepush"), {"gs": gs})
        ph["gs"] = h
    files = [Path("quiz_pool.json"), Path("fact.png"), Path("sexed.json"), Path("health.json")]   # impulse.json Worker не потрібен
    for d_ in ("silpo", "sx"):
        if Path(d_).exists():
            files += sorted(Path(d_).glob("*.json")) + sorted(Path(d_).glob("*.png"))
    for f in files:
        if not f.exists():
            continue
        raw = f.read_bytes()
        fh = hashlib.md5(raw).hexdigest()[:12]
        if ph.get(str(f)) == fh:
            continue
        payload = {"name": str(f), "b64": base64.b64encode(raw).decode()} if f.suffix == ".png" else {"name": str(f), "json": json.loads(raw)}
        http_json(base.format("filepush"), payload)
        ph[str(f)] = fh
        print(f"Cloudflare: передано {f}")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {}


# ---------- обчислення ----------
def day_date(d: dict):
    return datetime.fromisoformat(d["date"]).date()


def intervals(d: dict | None, types: set) -> list[list[datetime]]:
    if not d or "date" not in d or not types:
        return []
    base = datetime.combine(day_date(d), time(0), TZ)
    return [[base + timedelta(minutes=s["start"]), base + timedelta(minutes=s["end"])]
            for s in d.get("slots", []) if s.get("type") in types]


def merge(ivs: list[list[datetime]]) -> list[list[datetime]]:
    res: list[list[datetime]] = []
    for a, b in sorted(ivs):
        if res and res[-1][1] >= a:
            res[-1][1] = max(res[-1][1], b)
        else:
            res.append([a, b])
    return res


def hm(dt: datetime, day) -> str:
    return "24:00" if dt.date() > day and dt.time() == time(0) else f"{dt:%H:%M}"


def dur(td: timedelta) -> str:
    h, m = divmod(round(td.total_seconds() / 60), 60)
    if h and m:
        return f"{h} год {m} хв"
    return f"{h} год" if h else f"{m} хв"


def when(dt: datetime, now: datetime) -> str:
    days = (dt.date() - now.date()).days
    prefix = {0: "сьогодні", 1: "завтра"}.get(days, f"{dt:%d.%m}")
    return f"{prefix} о <b>{dt:%H:%M}</b>"


def ivs_text(ivs, day) -> str:
    return ", ".join(f"{a:%H:%M}–{hm(b, day)}" for a, b in ivs) or "без відключень"


# ---------- оформлення ----------
def fmt_day(d: dict | None, title: str, mark: set | None = None) -> str:
    """Компактний блок дня. mark — нові інтервали (start, end), позначаються 🆕."""
    if not d or "date" not in d:
        return f"<blockquote>📆 <b>{title.upper()}</b>\n⏳ <i>графік ще не сформовано</i></blockquote>"
    dd = day_date(d)
    status = d.get("status") or ""
    lines = [f"📆 <b>{title.upper()}, {WD_SHORT[dd.weekday()]} {dd:%d.%m}</b>"]
    if status == "WaitingForSchedule" and not intervals(d, OFF_TYPES | POSSIBLE_TYPES):
        return "<blockquote>" + lines[0] + "\n⏳ <i>графік ще не сформовано</i></blockquote>"
    if status == "EmergencyShutdowns":
        lines.append(f"<b>{STATUS_TEXT[status]}</b>")
    elif status and status != "ScheduleApplies":
        lines.append(f"<i>{STATUS_TEXT.get(status, status)}</i>")
    off = merge(intervals(d, OFF_TYPES))
    pos = merge(intervals(d, POSSIBLE_TYPES))
    if off:
        lines += [f"🔴 <b>{a:%H:%M}–{hm(b, dd)}</b> ({dur(b - a)})"
                  + (" 🆕" if mark and (a, b) in mark else "") for a, b in off]
        total_off = sum((b - a for a, b in off), timedelta())
        lines.append(f"💡 світло {dur(timedelta(days=1) - total_off)} · без світла {dur(total_off)}")
    else:
        lines.append("🟢 <b>Без відключень</b>")
    if pos:
        lines.append(f"🟡 можливі: {ivs_text(pos, dd)}")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def now_line(off: list, now: datetime) -> str:
    for a, b in off:
        if a <= now < b:
            return f"⏳ За графіком зараз немає світла до <b>{hm(b, a.date())}</b> (ще {dur(b - now)})"
    nxt = next((a for a, _ in off if a > now), None)
    if nxt:
        day = "" if nxt.date() == now.date() else "завтра "
        return f"⏳ За графіком наступне відключення {day}о <b>{nxt:%H:%M}</b> (через {dur(nxt - now)})"
    return "⏳ За графіком відключень більше не буде"


ADDR_NOW: dict = {}
FACT_EV: list = []                                   # 🏠 факт будинку (СвітлоБот) — головне для основних
EMERG_SRC = ""


def addr_line() -> str:
    """Лише для основних: спершу фактичний стан будинку (СвітлоБот), далі — довідково що показує ДТЕК за адресою."""
    a, fact = ADDR_NOW, ""
    if FACT_EV:
        t, k = FACT_EV[-1][0], FACT_EV[-1][1]
        try:
            hh = datetime.fromisoformat(str(t)).astimezone(ZoneInfo("Europe/Kyiv")).strftime("%H:%M")
        except Exception:
            hh = ""
        fact = (f"{'🔴 <b>Фактично світла немає</b>' if k == 'off' else '🟢 <b>Фактично світло є</b>'}{' з <b>' + hh + '</b>' if hh else ''} <i>· СвітлоБот будинку</i>\n"
                "<b>📋 Довідково</b>\n")
    if not a:
        return fact
    lk = FACT_EV[-1][1] if FACT_EV else ""
    if a.get("active"):
        return fact + (f"🏠 ДТЕК показує відключення за адресою · {esc(a.get('reason'))}, з {esc(a.get('start'))}, орієнтовно до <b>{esc(a.get('end') or '—')}</b>"
                       f"{' — <i>але фактично світло є</i>' if lk == 'on' else ''} <i>· сайт ДТЕК</i>\n")
    return fact + f"🏠 ДТЕК не показує відключень за вашою адресою{' — <i>але фактично світла немає</i>' if lk == 'off' else ''} <i>· сайт ДТЕК</i>\n"


def summary(head: str, today_d, tomorrow_d, all_off, now) -> str:
    emerg = (f"🚨 <b>Діють екстрені відключення</b> — графік може не діяти · <i>джерела: {esc(EMERG_SRC or 'ДТЕК')}</i>\n"
             if EMERG_ACTIVE else "")
    al = addr_line()                                  # факт будинку першим (лише основним; підписникам addr_line() вирізається цілим шматком)
    if al.startswith(("🔴", "🟢")):
        return (f"{head}\n{al}{emerg}{now_line(all_off, now)} <i>· графік ДТЕК</i>\n"
                + fmt_day(today_d, "Сьогодні") + "\n" + fmt_day(tomorrow_d, "Завтра"))
    return (f"{head}\n{emerg}{al}{now_line(all_off, now)} <i>· графік ДТЕК</i>\n"
            + fmt_day(today_d, "Сьогодні") + "\n" + fmt_day(tomorrow_d, "Завтра"))


def settings_markup(on: list[str]) -> dict:
    b = [{"text": f"{'✅' if t in on else '⬜'} {label}", "callback_data": f"t:{t}"} for t, label in TOPICS]
    return {"inline_keyboard": [b[0:1], b[1:2], b[2:4], b[4:6], b[6:7]]}


# ---------- головна логіка ----------
def err_text(e: Exception, n: int = 300) -> str:
    """Текст помилки разом із поясненням від Telegram/API (якщо є)."""
    if isinstance(e, urllib.error.HTTPError):
        try:
            return f"{e.code} {e.read().decode('utf-8', 'replace')[:n]}"
        except Exception:
            return str(e)
    return str(e)


def check_config() -> None:
    """Зрозумілі повідомлення в лозі, якщо секрет заданий неправильно."""
    problems = []
    if not re.fullmatch(r"\d+:[\w-]{30,}", BOT_TOKEN):
        problems.append("BOT_TOKEN порожній або неправильний (має бути вигляду 123456789:AA...)")
    if not CHAT_IDS or not all(re.fullmatch(r"-?\d+", c) for c in CHAT_IDS):
        problems.append("CHAT_ID порожній або неправильний (лише цифри)")
    if WIFE_ID and not re.fullmatch(r"-?\d+", WIFE_ID):
        problems.append("WIFE_ID неправильний (лише цифри)")
    if not re.fullmatch(r"\d+\.\d+", GROUP):
        problems.append("GROUP неправильна (вигляду 4.1)")
    print(f"Налаштування: CHAT_ID={','.join(c[:4] + '…' for c in CHAT_IDS)} · GROUP={GROUP} · "
          f"дружина={'так' if WIFE_ID else 'ні'} · Worker={'так' if WORKER_MODE else 'ні'} · "
          f"кіно={'так' if TMDB_KEY else 'ні'} · YouTube={'так' if YT_KEY else 'ні'}")
    for p_ in problems:
        print("❌ " + p_)
    if problems:
        sys.exit("❌ Виправте секрети в Settings → Secrets and variables → Actions")


def cleanup_expired(st: dict) -> None:
    """Видаляємо нагадування, подія яких уже минула (Telegram дозволяє протягом 48 год)."""
    now_ = datetime.now(TZ)
    keep = []
    for cid, mid, exp in st.get("to_delete", []):
        e = datetime.fromisoformat(exp)
        if e <= now_:
            if now_ - e < timedelta(hours=40):
                tg("deleteMessage", {"chat_id": cid, "message_id": mid})
        else:
            keep.append([cid, mid, exp])
    st["to_delete"] = keep


RUN_T0 = _time.time()
SX_IMG_T0 = {"t": 0.0}


def sx_img_ok() -> bool:
    """⏱ Картинки 18+: не довше 2 хв за запуск і не пізніше 7 хв від старту — решту доберуть наступні запуски (інакше GitHub не встигає зберегти стан)."""
    return _time.time() - (SX_IMG_T0["t"] or _time.time()) < 120 and budget_ok(420)


class HeavyTimeout(BaseException):                    # BaseException — щоб «except Exception» усередині задач не ковтнули
    pass


def _heavy_alarm(sig, frm):
    DIAG["hang_stack"] = diag_stack(frm)
    raise HeavyTimeout("зависло")


# ---------- 🧪 Діагностика запусків → run_diag.json у репозиторії (лише назви задач, тривалість і стек нашого коду — без даних і ключів) ----------
DIAG_FILE = Path("run_diag.json")
DIAG: dict = {"heavy": [], "phase": "", "ok": False, "hang": None, "hang_stack": None}


def diag_stack(frm=None) -> list:
    import traceback
    fr = traceback.extract_stack(frm or sys._getframe(1))[-14:]
    return [f"{Path(f.filename).name}:{f.lineno} {f.name} | {(f.line or '')[:110]}" for f in fr]


DIAG_HOT: dict = {}                                   # функція → секунд (включно з вкладеними), семпл кожні 2 с
DIAG_SELF: dict = {}                                  # де саме стоїмо (найглибша функція check.py)


def diag_sampler() -> None:
    """Фоновий «профайлер»: кожні 2 с дивиться, яка функція головного потоку зараз працює — так видно, що їсть час запуску."""
    import threading

    def loop():
        mid = threading.main_thread().ident
        while True:
            _time.sleep(2)
            f, names = sys._current_frames().get(mid), []
            while f is not None:
                if f.f_code.co_filename.endswith("check.py") and f.f_code.co_name not in ("<module>", "run", "<lambda>", "<listcomp>", "<genexpr>"):
                    names.append(f.f_code.co_name)
                f = f.f_back
            for n in set(names):
                DIAG_HOT[n] = DIAG_HOT.get(n, 0) + 2
            if names:
                DIAG_SELF[names[0]] = DIAG_SELF.get(names[0], 0) + 2
    threading.Thread(target=loop, daemon=True).start()


def _diag_load() -> dict:
    try:
        return json.loads(DIAG_FILE.read_text("utf-8"))
    except Exception:
        return {"runs": [], "hangs": []}


def diag_mark(phase: str, task: str = "") -> None:
    """Пишемо на диск ДО початку кроку: якщо GitHub уб'є запуск, у файлі лишиться, де саме."""
    DIAG["phase"] = phase
    DIAG.setdefault("ph", []).append([phase + (f":{task}" if task else ""), round(_time.time() - RUN_T0)])
    try:
        d = _diag_load()
        d["cur"] = {"t": datetime.now(TZ).strftime("%d.%m %H:%M:%S"), "run": os.environ.get("GITHUB_RUN_ID", ""), "phase": phase, "task": task,
                    "sec": round(_time.time() - RUN_T0)}
        DIAG_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    except Exception:
        pass


def diag_finish() -> None:
    try:
        d = _diag_load()
        run = {"t": datetime.now(TZ).strftime("%d.%m %H:%M"), "run": os.environ.get("GITHUB_RUN_ID", ""), "ev": os.environ.get("GITHUB_EVENT_NAME", ""),
               "sec": round(_time.time() - RUN_T0), "ok": DIAG["ok"], "heavy": DIAG["heavy"],
               "hot": dict(sorted(((k, v) for k, v in DIAG_HOT.items() if k != "main" and v >= 6), key=lambda x: -x[1])[:15]),
               "self": dict(sorted(((k, v) for k, v in DIAG_SELF.items() if v >= 6), key=lambda x: -x[1])[:10]),
               "ph": DIAG.get("ph", [])}
        if not DIAG["ok"]:                            # не дійшли до кінця main (виняток або GitHub перервав) — фіксуємо де
            run["stopped"] = (d.get("cur") or {}) | {"stack": DIAG.get("int_stack")}
        if DIAG["hang"]:
            run["hang"] = DIAG["hang"]
            d["hangs"] = ((d.get("hangs") or []) + [DIAG["hang"]])[-20:]
        if run.get("stopped"):
            d["hangs"] = ((d.get("hangs") or []) + [{"t": run["t"], "task": run["stopped"].get("task"), "phase": run["stopped"].get("phase"),
                                                     "sec": run["sec"], "stack": run["stopped"].get("stack"), "killed": 1}])[-20:]
        d["runs"] = ((d.get("runs") or []) + [run])[-40:]
        d["cur"] = None
        DIAG_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    except Exception as e:
        print(f"diag: {e}")


def _diag_sigint(sig, frm):                           # GitHub зупиняє крок (timeout/скасування) — спершу SIGINT: запам'ятовуємо стек
    DIAG["int_stack"] = diag_stack(frm)
    raise KeyboardInterrupt


def budget_ok(sec: int) -> bool:
    """Чи вкладаємось у час: обов'язкове — завжди, важке — лише якщо від старту минуло менше sec секунд."""
    return _time.time() - RUN_T0 < sec



def cart_only() -> bool:
    """⚡ Легкий запуск лише для «🧺 Усе в одного продавця» (workflow cart.yml): без графіків, Сільпо й решти."""
    q, chat = os.environ.get("CART_Q", "").strip(), os.environ.get("CART_CHAT", "").strip()
    if not (q and chat):
        return False
    PROM_429["fast"] = True
    try:
        txt = prom_cart(q)
    except Exception as e:
        txt = f"🧺 Не вдалося перевірити Prom.ua зараз ({err_text(e)[:40]})."
    http_json(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage", {"chat_id": chat, "text": txt[:4000], "parse_mode": "HTML", "disable_web_page_preview": True})
    return True

def main() -> None:
    check_config()
    st = load_state()
    cleanup_expired(st)
    cut_ = (datetime.now(TZ).date() - timedelta(days=30)).isoformat()
    OMDB_CACHE.update({k: v for k, v in (st.get("omdb_cache") or {}).items() if len(v) > 3 and v[3] >= cut_})
    if st.get("gem_block_v") != 3:                    # 15.12: старі «добові» блоки могли стати через випадковий 429 — знімаємо один раз;
        st["gem_block"], st["gem_block_v"] = {}, 3      #   справжній денний ліміт (PerDay) поставить блок знову
        st["gem_unblock_now"] = 1                     # 18.12: блоки через 429 пошуку Google (не ліміт моделі) — знімаємо разом з лічильниками
    GEMINI_BLOCK.update(st.get("gem_block") or {})
    GEM_USED.update(st.get("gem_used") or {})
    if st.pop("gem_unblock_now", 0):
        GEM_USED.pop("q429", None); GEM_USED.pop("t", None)
    YT_SQ.update(st.get("yt_sq") or {})
    raw_subs = dec(st.get("subs"))               # {chat_id: [теми]}; старий формат — список id
    subs: dict[str, list[str]] = ({str(x): list(DEFAULT_TOPICS) for x in raw_subs} if isinstance(raw_subs, list)
                                  else {str(k): list(v) for k, v in raw_subs.items()})
    worker_alive = False
    worker_req: dict = {}
    ex_promq: dict = {}
    if WORKER_MODE:                              # підписники, «бачили» і «пульс» — з Cloudflare Worker
        try:
            ex = None
            for att_ in range(3):                      # 3 спроби — разовий збій мережі не означає, що Cloudflare «впав»
                try:
                    ex = http_json(f"{SYNC_URL}/export?key={urllib.parse.quote(SYNC_KEY)}&take=1")
                    break
                except Exception:
                    if att_ == 2:
                        raise
                    _time.sleep(4)
            worker_req = dict(ex.get("req") or {})
            ex_promq = dict(ex.get("promq") or {})     # 🛍 Prom: списки товарів «усе в одного продавця»
            if re.fullmatch(r"\d{1,2}\.\d", str(ex.get("fam_group") or "")):   # 🔄 черга основних змінилась (за адресою ДТЕК або вручну)
                globals()["GROUP"] = str(ex["fam_group"])
                st["fam_group"] = str(ex["fam_group"])   # запамʼятовуємо: якщо Worker не відповість — беремо цю чергу, а не секрет GROUP
            st["yt_mute"], st["yt_fav"] = list(ex.get("yt_mute") or []), list(ex.get("yt_fav") or [])   # 🚫/⭐ канали YouTube
            st["yt_fb"] = dict(ex.get("yt_fb") or {})   # 👍/👎 до відео «Для вас» → вага каналу
            st["mydir_ex"] = dict(ex.get("mydir") or {})   # 🎬 мої режисери (усіх)
            st["toy_ban"] = list(ex.get("toy_ban") or [])   # 🚩 моделі, прибрані вручну як неіснуючі
            if ex.get("aro_now") and ex.get("aro_now") != st.get("aro_now_seen"):   # 🧪 адмін: «▶️ Добрати зараз» (аромати)
                st["aro_now_seen"], st["aro_force"] = ex["aro_now"], True
                st["arob_fail"], st["arob_full"], st["aro_full"], st["aro_last"] = {}, False, False, 0
                st["force_heavy"] = ["аромати", "найкращі аромати й догляд"] + [x for x in (st.get("force_heavy") or []) if x not in ("аромати", "найкращі аромати й догляд")]
            worker_req["kino_used"] = ex.get("kino_used") or []
            taste_update(st, ex.get("likes") or [], ex.get("dislikes") or [])   # 👍/👎 з меню кіно
            subs = {str(k): list(v) for k, v in (ex.get("subs") or {}).items()}
            PROF.update(ex.get("prof") or {})          # профілі підписників (етап 2a)
            FAVS.update(ex.get("favs") or {})          # ⭐ обране Сільпо
            SILPO_BAD.update(str(x) for x in (ex.get("silpo_bad") or []))   # «⚠️ ціна не збігається» — виключені товари
            AGE_OK.update(str(c) for c in (ex.get("ages") or []))   # підтвердили 18+
            if ex.get("content_seen"):                # що вже показали з меню (Cloudflare) — не повторюємо
                st["content_seen"] = list(dict.fromkeys(st.get("content_seen", []) + list(ex["content_seen"])))[-600:]
            if ex.get("seen"):
                st["kino_seen"] = list(dict.fromkeys(st.get("kino_seen", []) + list(ex["seen"])))[-600:]
            worker_alive = _time.time() * 1000 - float(ex.get("beat") or 0) < 25 * 60 * 1000
        except Exception as e:
            print(f"Worker недоступний: {e} — зміни графіка надішле GitHub")
        print(f"Worker: {'працює' if worker_alive else 'НЕ відповідає'} · підписників: {len(subs)}")
        if re.fullmatch(r"\d{1,2}\.\d", str(st.get("fam_group") or "")) and GROUP != st["fam_group"]:
            print(f"Черга основних: {st['fam_group']} (збережена; секрет GROUP={GROUP} не використовуємо)")
            globals()["GROUP"] = str(st["fam_group"])
    grp_switched = False
    if st.get("group") != GROUP or st.get("source", "yasno") != SOURCE:
        # змінили групу або джерело — графік заново (без хибного «змінено» і без повторного «Бот працює»), підписники лишаються
        grp_switched = bool(st.get("group"))
        print(f"Черга/джерело змінились: {st.get('group')} → {GROUP} — відбитки графіка скинуто без сповіщень")
        st.update(group=GROUP, fp={}, reminded=[])
    subs_before = json.dumps(subs, sort_keys=True)
    st["gh_beat"] = datetime.now(TZ).isoformat()       # «пульс» GitHub — Cloudflare стежить, чи ми працюємо
    svc_msgs: list[str] = []                           # службові: збій постачальника (Cloudflare) і відновлення
    if WORKER_MODE:
        now_s = datetime.now(TZ)
        if not worker_alive:
            if st.get("cf_down_since") and (now_s - datetime.fromisoformat(st["cf_down_since"])).total_seconds() > 3 * 3600 and st.get("cf_fails", 0) < 2:
                st.pop("cf_down_since", None)          # стара позначка з часу, коли GitHub не працював — не рахуємо
            st.setdefault("cf_down_since", now_s.isoformat())
            st["cf_fails"] = st.get("cf_fails", 0) + 1
            down_min = (now_s - datetime.fromisoformat(st["cf_down_since"])).total_seconds() / 60
            if down_min >= 15 and st["cf_fails"] >= 3 and not st.get("cf_alerted"):
                st["cf_alerted"] = True
                svc_msgs.append("⚠️ <b>Збій у постачальника: Cloudflare не відповідає</b>\n"
                                "Меню бота може не працювати, а сповіщення приходитимуть повільніше (раз на 5–15 хв) — "
                                "я перейшов у запасний режим через GitHub. Робити нічого не потрібно, повідомлю, коли все відновиться.")
        else:
            if st.pop("cf_alerted", None):
                svc_msgs.append("✅ <b>Cloudflare знову працює</b> — меню й швидкі сповіщення відновлено.")
            st.pop("cf_down_since", None)
            st.pop("cf_fails", None)

    st["source"] = SOURCE
    g, keys = get_group(datetime.now(TZ))
    if g is None:
        print(f"❌ Групу {GROUP} не знайдено. Доступні: {keys}")
        try:
            send(CHAT_IDS[0], f"⚠️ Групу <b>{GROUP}</b> не знайдено в графіку.\nДоступні: {keys}")
        except Exception as e:
            print(f"Telegram: {err_text(e)}")
        sys.exit(1)

    now = datetime.now(TZ)
    today_key = now.date().isoformat()
    today_d, tomorrow_d = g.get("today"), g.get("tomorrow")
    all_off = merge(intervals(today_d, OFF_TYPES) + intervals(tomorrow_d, OFF_TYPES))
    fp = st["fp"]
    first_run = not fp
    global EMERG_ACTIVE
    try:                                              # стан за адресою (окремий процес із браузером, кожні ~10 хв)
        st["addr"] = {k: v for k, v in json.loads(Path("addr_state.json").read_text("utf-8")).items() if k not in ("address", "street_ok")}   # 🔒 репо публічне
    except Exception:
        st.pop("addr", None)
    global ADDR_NOW, FACT_EV
    ADDR_NOW = st.get("addr") or {}
    FACT_EV = (st.get("fact") or {}).get("events") or []
    emerg_msgs = emergency_yasno(st, now)            # офіційний статус YASNO + дані ДТЕК за адресою
    if WORKER_MODE and worker_alive:                  # екстрені надсилає Cloudflare; якщо він не відповідає — страхує GitHub
        emerg_msgs = []
        EMERG_FAM.clear()
    if emerg_msgs is None:
        emerg_msgs = emergency_check(st, now) if CHANNEL else []
    EMERG_ACTIVE = bool((st.get("emerg") or {}).get("on"))
    msgs: list[tuple[str, str | None]] = [(m, None) for m in emerg_msgs]
    in_sched = any(a <= now < b for a, b in all_off)  # чи є зараз відключення за графіком
    if EMERG_ACTIVE:
        f_reason = f"🚨 Причина: діють екстрені відключення <i>(джерела: {esc(EMERG_SRC or 'ДТЕК')})</i>"
    elif in_sched:
        f_reason = "📅 Причина: відключення за графіком <i>(ДТЕК)</i>"
    elif ADDR_NOW.get("active"):
        f_reason = f"🏠 Причина: {esc(ADDR_NOW.get('reason'))} <i>(ДТЕК за адресою)</i>"
    else:
        f_reason = ("⚠️ <b>Фактично світла немає, але за джерелами (ДТЕК, YASNO, канали) немає ні екстрених, "
                    "ні планових відключень</b> — можлива аварія")
    fact_msgs = fact_update(st, now, f_reason)        # фактично є/немає світла (лише вам і дружині)
    if WORKER_MODE:
        fact_msgs = []                                # повідомлення миттєво надсилає Cloudflare; тут — лише стрічка за добу
    ev = (st.get("fact") or {}).get("events") or []
    png_key = f"{now:%Y-%m-%d %H}|{len(ev)}|{ev[-1][0] if ev else ''}"
    if ev and st.get("fact_png") != png_key:          # стрічка за добу для меню «Графік світла»
        start_ = now - timedelta(hours=24)
        png = fact_png(start_, now, fact_intervals(ev, start_, now))
        if png:
            Path("fact.png").write_bytes(png)
            st["fact_png"] = png_key
            offs = fact_intervals(ev, start_, now)
            st["fact_day"] = {"total": dur(sum((b - a for a, b in offs), timedelta())),
                              "list": [f"{a:%H:%M}–{b:%H:%M} · {dur(b - a)}" for a, b in offs]}
    # (текст для всіх, окремий текст для дружини або None)
    direct: list[tuple[str, str, bool, dict | None]] = []  # (chat_id, текст, це зведення?, кнопки)
    fam_msgs: list[str] = []                  # лише вам і дружині (запуск/ручна перевірка)

    # 0) меню команд і кнопки (для всіх; відповідь при наступному запуску)
    family = list(dict.fromkeys(CHAT_IDS + ([WIFE_ID] if WIFE_ID else [])))
    kino_req: list[str] = []
    yt_req: list[str] = []
    para_req: list[str] = []
    smm_req: list[str] = []
    silpo_req: list[str] = []
    updates = [] if WORKER_MODE else get_updates(st.get("offset"))   # з Worker команди обробляє він
    for u in updates:
        st["offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if cq:
            data = str(cq.get("data", ""))
            m = cq.get("message") or {}
            ccid = str((m.get("chat") or {}).get("id", ""))
            if data.startswith("seen:"):
                if ccid in family:                       # «бачили» враховуємо лише від вас і дружини
                    key = data[5:]
                    st["kino_seen"] = list(dict.fromkeys(st.get("kino_seen", []) + [key]))[-600:]
                    kb = (m.get("reply_markup") or {}).get("inline_keyboard")
                    if kb:
                        for row in kb:
                            for b in row:
                                if b.get("callback_data") == data:
                                    b["text"] = b["text"].replace("👀", "✅")
                        tg("editMessageReplyMarkup", {"chat_id": m["chat"]["id"], "message_id": m["message_id"],
                                                      "reply_markup": {"inline_keyboard": kb}})
                tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Запам'ятав 👍"})
            elif data.startswith("t:") and ccid:
                t = data[2:]
                if ccid in family:
                    tg("answerCallbackQuery", {"callback_query_id": cq["id"],
                                               "text": "Ви основний отримувач — отримуєте все"})
                elif t in ALL_TOPICS:
                    on = subs.setdefault(ccid, list(DEFAULT_TOPICS))
                    if t in on:
                        on.remove(t)
                    else:
                        on.append(t)
                    tg("editMessageReplyMarkup", {"chat_id": m["chat"]["id"], "message_id": m["message_id"],
                                                  "reply_markup": settings_markup(on)})
                    tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Збережено ✅"})
            continue
        msg = u.get("message") or {}
        cid = str((msg.get("chat") or {}).get("id", ""))
        cmd = (msg.get("text") or "").strip().split("@")[0].split(" ")[0].lower()
        if not cid:
            continue
        primary = cid in family
        if cmd == "/start":
            direct.append((cid, WELCOME, False, None))   # привітання англійською
        if cmd == "/start" or (cmd == "/settings" and not primary):
            if primary:
                direct.append((cid, summary("✅ <b>Ви основний отримувач</b> — отримуєте все",
                                            today_d, tomorrow_d, all_off, now), True, None))
            else:
                new_sub = cid not in subs
                on = subs.setdefault(cid, list(DEFAULT_TOPICS))
                if cmd == "/start" and False:            # чужий (основний) графік підписникам не показуємо
                    direct.append((cid, summary(f"📋 <b>Чинний графік</b> · група {GROUP}",
                                                today_d, tomorrow_d, all_off, now), True, None))
                head = ("✅ <b>Ви підписані!</b> Меню — кнопка зліва від поля вводу, інструкція — /help\n\n"
                        if new_sub else "")
                direct.append((cid, head + SETTINGS_TEXT, False, settings_markup(on)))
        elif cmd == "/settings":
            direct.append((cid, "⚙️ Ви основний отримувач — отримуєте всі сповіщення.", False, None))
        elif cmd == "/help":
            direct.append((cid, HELP_TEXT + SPLIT + SOURCES_TEXT, False, None))
        elif cmd == "/stop":
            subs.pop(cid, None)
            direct.append((cid, "ℹ️ Ви основний отримувач — відписатися через бота не можна." if primary
                           else "👋 Ви відписалися від усіх сповіщень. Повернутися — /start", False, None))
        elif cmd in ("/grafik", "/графік"):
            direct.append((cid, summary(f"📋 <b>Поточний графік</b> · група {GROUP}",
                                        today_d, tomorrow_d, all_off, now) if primary
                           else "💡 Графік за вашою адресою — у меню «💡 Світло».", primary, None))
        elif cmd in ("/pogoda", "/погода"):
            _pc = (PROF.get(cid) or {}).get("city")
            direct.append((cid, (weather_for(now) if primary else weather_for(now, *((49.233, 28.468, "Вінниця") if _pc == "vin" else (48.465, 35.046, "Дніпро") if _pc == "dnipro" else (50.4501, 30.5234, "Київ")))) or "Не вдалося отримати прогноз, спробуйте пізніше.",
                           False, WX3_KB))
        elif cmd in ("/kino", "/кіно"):
            kino_req.append(cid)
        elif cmd in ("/youtube", "/ютуб"):
            yt_req.append(cid)
        elif cmd in ("/porady", "/para", "/пара"):
            para_req.append(cid)
        elif cmd == "/smm":
            smm_req.append(cid)
        elif cmd == "/silpo":
            silpo_req.append(cid)

    if REQ_KINO and re.fullmatch(r"-?\d+", REQ_KINO):
        kino_req.append(REQ_KINO)
    if REQ_YT and re.fullmatch(r"-?\d+", REQ_YT):
        yt_req.append(REQ_YT)
    kino_req += [str(c) for c in worker_req.get("kino", [])]   # запити з меню, які прийняв Worker
    yt_req += [str(c) for c in worker_req.get("yt", [])]
    para_req += [str(c) for c in worker_req.get("para", [])]
    smm_req = list(dict.fromkeys(smm_req + [str(c) for c in worker_req.get("smm", [])]))
    silpo_req = list(dict.fromkeys(silpo_req + [str(c) for c in worker_req.get("silpo", [])]))
    kino_req, yt_req = list(dict.fromkeys(kino_req)), list(dict.fromkeys(yt_req))
    para_req = list(dict.fromkeys(para_req))

    def audience(topic: str) -> list[str]:          # основні — усе, крім вимкненого в ⚙️; підписники — увімкнені теми
        return ([c for c in family if topic not in ((PROF.get(c) or {}).get("off") or [])]
                + [c for c, on in subs.items() if topic in on and c not in family])

    svitlo_to = audience("svitlo")

    def sub_group(c: str) -> str:                     # черга підписника: з профілю, інакше — основна
        p_ = PROF.get(c) or {}
        if p_.get("city") == "vin":                   # Вінниця — графіка ДТЕК немає (свій сайт ВОЕ в 💡 Світло)
            return ""
        if not p_.get("done"):
            return GROUP
        return p_.get("group") or "" if p_.get("city") == "kyiv" else ""
    svitlo_main = [c for c in svitlo_to if c in family or sub_group(c) == GROUP]
    svitlo_other: dict = {}
    for c in svitlo_to:
        if c not in family and sub_group(c) and sub_group(c) != GROUP:
            svitlo_other.setdefault(sub_group(c), []).append(c)

    # 1) поточний графік: перший запуск або ручний запуск
    if SEND_NOW or (first_run and not grp_switched):
        head = "✅ <b>Бот працює</b>" if first_run and not SEND_NOW else "📋 <b>Поточний графік</b>"
        fam_msgs.append(summary(f"{head} · група {GROUP}", today_d, tomorrow_d, all_off, now))

    # 2) ранкове зведення — у свій час кожного (за замовчуванням 10:00; змінити — ⚙️ → 🕒)
    def wx_default(c: str, p_: dict):                 # без району: основним — їхня адреса (секрети), підписникам — центр їхнього міста (не чужа адреса)
        if c in family:
            return None
        return ("loc", "Вінниця", 49.233, 28.468) if p_.get("city") == "vin" else ("loc", "Дніпро", 48.465, 35.046) if p_.get("city") == "dnipro" else ("loc", "Київ", 50.4501, 30.5234)
    def due_at(c: str, key: str, default: int) -> bool:
        p_ = PROF.get(c) or {}
        h = p_.get(key, default)
        days_ = (p_.get("dd") or {}).get(key)                    # 📅 дні тижня з ⚙️ (0 = пн … 6 = нд); не задано — щодня
        if days_ and now.weekday() not in days_:
            return False
        return h != "off" and int(h) <= now.hour < int(h) + 3
    ms = st.setdefault("mo_sent", {})
    if first_run:
        for c in svitlo_to:
            ms[c] = today_key
    due_m = [c for c in svitlo_to if ms.get(c) != today_key and due_at(c, "mtime", MORNING_HOUR)
             and "ranok" not in ((PROF.get(c) or {}).get("off") or [])]            # ☀️ ранкове зведення можна вимкнути
    if due_m:
        got_ = claim([f"mo:{c}:{today_key}" for c in due_m])
        due_m = [c for c in due_m if f"mo:{c}:{today_key}" in got_]         # 🔒 паралельний запуск уже надіслав — не дублюємо
    wx_cache: dict = {}

    def morning_wx(c: str):                           # 🌤 погода на сьогодні для ранкового зведення — у місці людини (своє місце / район / Київ)
        p_ = PROF.get(c) or {}
        wl = p_.get("wloc")
        key_ = ("loc", wl[0], round(wl[1], 3), round(wl[2], 3)) if wl else ((p_.get("city") or "kyiv", p_.get("dist")) if p_.get("dist") else wx_default(c, p_))
        if key_ not in wx_cache:
            try:
                if key_ is None:
                    wx_cache[key_] = weather_for(now)
                elif key_[0] == "loc":
                    wx_cache[key_] = weather_for(now, key_[2], key_[3], key_[1])
                else:
                    nm, la, lo = DISTRICTS.get(key_[0], {}).get(key_[1], (PLACE, LAT, LON))
                    wx_cache[key_] = weather_for(now, la, lo, nm)
            except Exception as e:
                print(f"Ранок, погода: {e}"); wx_cache[key_] = None
        return wx_cache[key_]
    if due_m:
        n = now.date().toordinal()
        wife_head = (f"☀️ <b>Доброго ранку, {WIFE_NAME}!</b>\n"
                     f"{wife_compliment(now)}\n"
                     f"✨ <i>{MOTIVATION[n % len(MOTIVATION)]}</i>\n{SEP}")
        common = summary(f"☀️ <b>Доброго ранку!</b> · група {GROUP}", today_d, tomorrow_d, all_off, now)
        wife_text = summary(wife_head, today_d, tomorrow_d, all_off, now)
        per_group: dict = {}
        for c in due_m:
            ms[c] = today_key
            if c in family or sub_group(c) == GROUP:
                txt = wife_text if (WIFE_ID and c == WIFE_ID) else common
                if c not in family and addr_line():
                    txt = txt.replace(addr_line(), "")       # адреса — лише ваша
            elif not sub_group(c):                    # Вінниця / без черги — лише привітання і погода, без чужого графіка
                txt = "☀️ <b>Доброго ранку!</b>"
            else:
                g_ = sub_group(c)
                if g_ not in per_group:
                    try:
                        gd = dtek_to_days(DTEK_DOC, g_, now)
                        ao = merge(intervals(gd.get("today"), OFF_TYPES) + intervals(gd.get("tomorrow"), OFF_TYPES))
                        t_ = summary(f"☀️ <b>Доброго ранку!</b> · група {g_}", gd.get("today"), gd.get("tomorrow"), ao, now)
                        per_group[g_] = t_.replace(addr_line(), "") if addr_line() else t_
                    except Exception as e:
                        print(f"Ранок для групи {g_}: {e}")
                        per_group[g_] = None
                txt = per_group[g_]
            if txt:
                wx_ = morning_wx(c)
                direct.append((c, txt + ("\n\n" + wx_ if wx_ else ""), False, WX3_KB if wx_ else None))   # ранкове зведення + 🌤 погода на сьогодні
        st["morning_sent"] = now.isoformat()
    st["mo_sent"] = {k: v for k, v in ms.items() if v == today_key}

    # 3) новий / змінений графік (якщо працює Cloudflare Worker — вам і дружині надсилає він)
    change_msgs: list[str] = []
    for d, title in ((today_d, "Сьогодні"), (tomorrow_d, "Завтра")):
        if not d or "date" not in d:
            continue
        dk = day_date(d).isoformat()
        new = json.dumps({"s": d.get("status"), "slots": d.get("slots", [])}, sort_keys=True)
        old = fp.get(dk)
        fp[dk] = new
        print(f"[{now:%d.%m %H:%M}] {title} {dk}: {d.get('status')} | "
              f"{ivs_text(merge(intervals(d, OFF_TYPES)), day_date(d))} | "
              f"{'перший запуск' if first_run else 'без змін' if old == new else 'ЗМІНА'}")
        if old != new:
            st.setdefault("log", []).append(
                f"{now:%d.%m %H:%M} {title} {dk} {d.get('status')}: "
                f"{ivs_text(merge(intervals(d, OFF_TYPES)), day_date(d))}"
                + (" (перший запуск — без повідомлення)" if first_run else ""))
            st["log"] = st["log"][-40:]
        if first_run or old == new:
            continue
        dd = day_date(d)
        prev = json.loads(old) if old else {}
        prev_waiting = prev.get("s") == "WaitingForSchedule" and not any(
            x.get("type") in OFF_TYPES for x in prev.get("slots", []))
        if d.get("status") == "WaitingForSchedule" and not intervals(d, OFF_TYPES):
            if old and not prev_waiting:           # графік був, а тепер його прибрали
                change_msgs.append(f"↩️ <b>ГРАФІК НА {title.upper()} ВІДКЛИКАНО</b> · група {GROUP}\n"
                                   f"ДТЕК прибрав графік на {dd:%d.%m} — чекаємо на новий")
            continue                               # графік ще не сформовано
        emergency = d.get("status") == "EmergencyShutdowns"
        was_emergency = prev.get("s") == "EmergencyShutdowns"
        banner = ""
        if emergency and not was_emergency:
            banner = ("🚨🚨🚨 <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ!</b> 🚨🚨🚨\n"
                      "Світло можуть вимкнути поза графіком · 🔋 зарядіть пристрої\n\n")
        elif was_emergency and not emergency:
            banner = "✅✅ <b>ЕКСТРЕНІ ВІДКЛЮЧЕННЯ СКАСОВАНО</b> ✅✅\n\n"
        if old is None or prev_waiting:
            change_msgs.append(f"{banner}📅 <b>НОВИЙ ГРАФІК</b> · група {GROUP}\n{fmt_day(d, title)}")
        else:
            prev_d = dict(d, slots=prev.get("slots", []), status=prev.get("s"))
            prev_off = merge(intervals(prev_d, OFF_TYPES))
            new_off = merge(intervals(d, OFF_TYPES))
            prev_set = {(a, b) for a, b in prev_off}
            fresh = {(a, b) for a, b in new_off if (a, b) not in prev_set}
            head = "" if banner and prev_off == new_off else (
                f"⚠️⚠️ <b>ГРАФІК ЗМІНЕНО!</b> ⚠️⚠️\nгрупа {GROUP}\n")
            was = ivs_text(prev_off, dd)
            tail = "" if prev_off == new_off else f"\n↩️ було: <s>{was}</s>"
            prev_pos = merge(intervals(prev_d, POSSIBLE_TYPES))
            new_pos = merge(intervals(d, POSSIBLE_TYPES))
            if prev_pos != new_pos:
                tail += f"\n↩️ можливі було: <s>{ivs_text(prev_pos, dd)}</s>"
            change_msgs.append(f"{banner}{head}{fmt_day(d, title, fresh)}{tail}")

    # 3б) тижневий прогноз ДТЕК (орієнтовний) — повідомляємо, якщо змінився
    if WEEK is not None:
        new_w = json.dumps(WEEK, sort_keys=True)
        old_w = st.get("week_fp")
        st["week_fp"] = new_w
        if old_w and old_w != new_w and not first_run:
            prev_w = {int(k): v for k, v in json.loads(old_w).items()}
            lines = []
            for i in range(7):
                day = now.date() + timedelta(days=i)
                cur, was = WEEK.get(day.isoweekday(), []), prev_w.get(day.isoweekday(), [])
                lines.append(f"{WD_SHORT[day.weekday()]} {day:%d.%m}: <b>{min_text(cur)}</b>"
                             + (f" 🆕\n      було: <s>{min_text(was)}</s>" if cur != was else ""))
            change_msgs.append(f"📊 <b>ЗМІНЕНО ПРОГНОЗ НА ТИЖДЕНЬ</b> · група {GROUP}\n"
                               f"<i>можливі відключення, орієнтовно</i>\n"
                               f"<blockquote>" + "\n".join(lines) + "</blockquote>")
            st.setdefault("log", []).append(f"{now:%d.%m %H:%M} прогноз на тиждень змінено")

    # 4) нагадування до відключення і до увімкнення
    rem = set(st["reminded"])
    for i, (a, b) in enumerate(all_off):
        nxt = all_off[i + 1][0] if i + 1 < len(all_off) else None
        for ev, t in (("off", a), ("on", b)):
            k = f"{ev}|{t.isoformat()}"
            left = (t - now).total_seconds() / 60
            if (WORKER_MODE and worker_alive) or EMERG_ACTIVE or not (0 < left <= REMIND_MIN) or k in rem:   # нагадує Cloudflare; без нього — GitHub
                continue
            m = round(left)
            if ev == "off":
                text = (f"⏰ <b>За графіком через ~{m} хв відключення</b>\n"
                        f"<blockquote>🔴 <b>{a:%H:%M}–{hm(b, a.date())}</b> ({dur(b - a)})</blockquote>")
            else:
                tail = (f"🔴 далі за графіком: {when(nxt, now)}" if nxt
                        else "🟢 далі за графіком відключень не буде")
                text = f"💡 <b>За графіком через ~{m} хв має бути світло</b> (о <b>{b:%H:%M}</b>)\n{tail}"
            msgs.append((expiring(text, t + timedelta(minutes=10)), None))   # сам видалиться після події
            rem.add(k)

    # 5) погода на завтра щодня о WEATHER_HOUR — лише вам і дружині
    topic_msgs: list[tuple[str, str, dict | None, str]] = []   # (тема, текст, кнопки, текст без кнопок)
    ws = st.setdefault("we_sent", {})                 # погода — у свій час кожного (за замовчуванням 20:00)
    if first_run:
        for c in audience("pogoda"):
            ws[c] = today_key
    due_w = [c for c in audience("pogoda") if ws.get(c) != today_key and due_at(c, "wtime", WEATHER_HOUR)]
    if due_w:
        got_ = claim([f"we:{c}:{today_key}" for c in due_w])
        for c in due_w:
            if f"we:{c}:{today_key}" not in got_:
                ws[c] = today_key                     # 🔒 уже надіслав паралельний запуск
        due_w = [c for c in due_w if f"we:{c}:{today_key}" in got_]
    if due_w:
        wt = weather_for(now)
        if wt:
            st["weather"] = today_key
            by_d: dict = {}
            for c in due_w:
                ws[c] = today_key
                p_ = PROF.get(c) or {}
                wl = p_.get("wloc")                                        # 📍 своє місце для погоди (і для основних)
                key_ = ("loc", wl[0], round(wl[1], 3), round(wl[2], 3)) if wl else \
                    ((p_.get("city") or "kyiv", p_.get("dist")) if p_.get("dist") else wx_default(c, p_))
                by_d.setdefault(key_, []).append(c)
            for key_, cids in by_d.items():
                if key_ is None:
                    txt = wt
                elif key_[0] == "loc":
                    txt = weather_for(now, key_[2], key_[3], key_[1]) or wt
                else:
                    nm, la, lo = DISTRICTS.get(key_[0], {}).get(key_[1], (PLACE, LAT, LON))
                    txt = weather_for(now, la, lo, nm) or wt
                direct += [(c, txt, False, WX3_KB) for c in cids]   # кнопка «📅 На 3 дні»
    st["we_sent"] = {k: v for k, v in ws.items() if v == today_key}

    # 6) кіно — п'ятниця 10:00; 7) YouTube — понеділок 10:00 (лише вам і дружині)
    week_key = "%d-%02d" % now.isocalendar()[:2]
    in_window = DIGEST_HOUR <= now.hour < DIGEST_HOUR + 4
    direct_m: list[tuple[str, str, dict | None]] = []
    kino_due = now.weekday() == KINO_WEEKDAY and in_window and st.get("kino_week") != week_key and f"kino:{week_key}" in claim([f"kino:{week_key}"], 6 * 3600)
    if kino_due:                                   # щотижнева підбірка — одна для всіх
        k = build_kino(st, "🍿 <b>КІНО НА ВИХІДНІ</b>")
        if k:
            st["kino_last"] = {"text": k[0], "markup": k[1]}
            st["kino_week"] = week_key
            topic_msgs.append(("kino", k[0], k[1], k[0].replace(KINO_HINT, "")))
    used = set(worker_req.get("kino_used", [])) | set(st.get("kino_used", []))
    st["kino_q"] = [q for q in st.get("kino_q", []) if q["id"] not in used]    # видані з меню — прибираємо
    gq = st.setdefault("kino_gq", {})                 # по 1 готовій підбірці на кожен жанр — меню віддає миттєво
    for g_ in list(gq):
        gq[g_] = [q for q in gq[g_] if q["id"] not in used]
    if TMDB_KEY and len(st["kino_q"]) >= 3 and budget_ok(120):
        miss = [g_ for g_ in KINO_GENRES if g_ != "mix" and not gq.get(g_)]
        if miss:
            kg_ = build_kino(st, genre=miss[0])
            if kg_:
                gq[miss[0]] = [{"id": hashlib.md5(kg_[0].encode()).hexdigest()[:10], "text": kg_[0]}]
    if TMDB_KEY and len(st["kino_q"]) < 3 and budget_ok(120):   # 3 готові «Мікс» про запас — меню віддає миттєво
        kq = build_kino(st)                            # готова підбірка «про запас» — меню віддає миттєво
        if kq:
            st["kino_q"].append({"id": hashlib.md5(kq[0].encode()).hexdigest()[:10], "text": kq[0], "markup": kq[1]})
    try:
        st["prof_ex"], st["subs_ex"] = {str(k): v for k, v in PROF.items()}, {str(k): v for k, v in (subs or {}).items()}
        FAMILY[:] = [str(x) for x in family]
        sb_map(st, now)                               # 🗺 мапа світла (раз на ~10 хв)
        one_ = {}                                     # одне повідомлення на людину за раз: будинок → черга → «масово поруч»
        for c_, t_ in SB_ALERT_MSGS:
            pri = 0 if "будинку поруч" in t_ else 1 if "Черга" in t_ else 2
            if c_ not in one_ or pri < one_[c_][0]:
                one_[c_] = (pri, t_)
        direct_m.extend((c_, t_, None) for c_, (_, t_) in one_.items())
        net_status(st, now)                           # 🌐 мережі провайдерів (раз на ~15 хв)
        if budget_ok(90):
            try:
                pl_build(st, now)                     # 🎧 топ плейлистів Deezer (3 категорії за запуск)
                yt_fit_build(st, now)                 # 🔴 топ плейлистів YouTube Music для всіх категорій (раз на тиждень, ≤ 6000 од. квоти/добу)
            except Exception as e_:
                print(f"Плейлисти: {err_text(e_)[:80]}")
        if budget_ok(110):
            try:
                gtr_build(st, now)             # 🔥 тренди Google по Україні — кожні ~3 год
                thr_build(st, now)             # 🧵 Threads UA (Apify) — раз на 2 тижні
            except Exception as e_:
                print(f"🔥 Тренди Google / 🧵 Threads: {err_text(e_)[:80]}")
        if budget_ok(110):
            try:
                rad_build(st, now)             # 🎯 Радар болів бʼюті (Apify + Reddit + ШІ) — щотижня
                rm_ = st.pop("radar_msg", None)
                if rm_:                                # 📬 розсилка — у свій день і час кожного (⚙️; основним — пн 13:00)
                    topic_msgs.append(("radar", rm_[0], {"inline_keyboard": [[{"text": "🎯 Відкрити радар", "callback_data": "rad:h:0:"}]]}, rm_[1]))
            except Exception as e_:
                print(f"🎯 Радар: {err_text(e_)[:80]}")
        if False and budget_ok(110):           # 17.12: розділ «Розміри» закрито — не збираємо
            try:
                sizes_build(st, now)           # 📏 офіційні таблиці розмірів брендів — 1 бренд за запуск, раз на місяць
            except Exception as e_:
                print(f"📏 Розміри: {err_text(e_)[:80]}")
        if budget_ok(110):
            try:
                gq_build(st, now)              # 📈 що шукають у Google (подарунки) — раз на 2 доби
            except Exception as e_:
                print(f"📈 Ідеї · Google-запити: {err_text(e_)[:80]}")
        if budget_ok(110):
            try:
                ideas_build(st, now)           # ✨ ідеї подарунків і покупок — 1 список за запуск, кожен раз на тиждень
            except Exception as e_:
                print(f"✨ Ідеї: {err_text(e_)[:80]}")
        aro_due = not st.get("aro_full") and _time.time() - float(st.get("aro_last") or 0) > 3300
        if budget_ok(100) and aro_due:                # 🧴 розділи парфумів до 50 — щогодини, поки не заповнено (у цей запуск — першими)
            st["aro_last"] = _time.time(); st["aro_force"] = True
            try:
                aroma_monthly(st, now)
            except Exception as e_:
                print(f"Аромати: {err_text(e_)[:80]}")
        elif budget_ok(100) and not st.get("arob_full"):
            try:
                aroma_best(st, now)                   # 🏆 «Найкращі» — поки не заповнено, щозапуску по 1 розділу
            except Exception as e_:
                print(f"Найкращі: {err_text(e_)[:80]}")
        if budget_ok(105):
            try:
                jobs_build(st, now)                   # 🧑‍💻 радар вакансій — кожні ~2 год
            except Exception as e_:
                print(f"Вакансії: {err_text(e_)[:80]}")
            try:
                nmt_build(st, now)                    # 🎓 банк завдань НМТ — до 2 тестів за ~30 хв, поки є черга
            except Exception as e_:
                print(f"НМТ: {err_text(e_)[:80]}")
        toy_late = _time.time() - float(st.get("toys_last") or 0) > 3 * 3600   # давно не було — даємо більше часу, щоб черга не «засинала»
        if budget_ok(110) or (toy_late and budget_ok(240)):
            TOY_BAN.update(str(x).lower() for x in (st.get("toy_ban") or []))
            for f_, n_ in ((toys_build, "топи"), (toys_news, "огляди"), (toy_catalog_build, "каталог"), (toys_verify, "перевірка")):   # кожен крок окремо: помилка одного не зупиняє інші
                if not budget_ok(300):
                    break
                try:
                    f_(st, now)
                except Exception as e_:
                    print(f"Іграшки ({n_}): {err_text(e_)[:120]}")
                    TOY_LOG.append(f"⚠️ {n_}: {err_text(e_)[:100]}"); toy_log_push(now)
        elif toy_late and not st.get("toy_bmsg") == now.strftime("%Y-%m-%d %H"):
            st["toy_bmsg"] = now.strftime("%Y-%m-%d %H"); print("Іграшки: пропущено — не вистачило часу запуску")
        direct_m.extend((c_, t_, None) for c_, t_ in DIR_MSGS); DIR_MSGS.clear()   # 🔔 нові фільми режисерів
        for prov_, txt_ in NET_MSGS:                  # сповіщення тим, хто обрав цього провайдера (основні — Triolan і SunNet за замовчуванням)
            for c_ in dict.fromkeys([str(x) for x in PROF] + FAMILY):
                p_ = PROF.get(c_) or PROF.get(int(c_) if c_.lstrip("-").isdigit() else c_) or {}
                isp_ = p_.get("isp") if p_.get("isp") is not None else (["Triolan", "SunNet"] if str(c_) in FAMILY else [])
                if prov_ in isp_:
                    direct_m.append((str(c_), txt_, None))
        st.pop("prof_ex", None); st.pop("subs_ex", None)
    except Exception as e:
        print(f"Мапа світла: {err_text(e)[:80]}")
    for c in dict.fromkeys(str(x) for x in (worker_req.get("ytch_now") or [])):    # 🧪 адмін: «YouTube: канали зараз» — без черги
        try:
            st["ytch_week"] = ""
            yt_channels(st, now)
            direct_m.append((c, "📺 <b>Цікаві канали YouTube зібрано</b> — ▶️ YouTube → «📺 Цікаві канали за темами»." if st.get("ytch_week")
                             else "📺 Не вдалося зібрати канали (ліміт YouTube API чи немає YT_KEY) — дивіться лог «YouTube канали».", None))
        except Exception as e:
            direct_m.append((c, f"📺 Помилка: {esc(err_text(e)[:100])}", None))
    for c in dict.fromkeys(str(x) for x in (worker_req.get("prom_now") or [])):    # 🧪 адмін: «Prom: оновити зараз» — без черги
        try:
            PROM_LOG.clear(); PROM_DBG.clear()
            st["prom_force"] = True
            prom_top(st, now)
            d_ = st.get("prom_last_n", 0)
            direct_m.append((c, f"🧪 <b>Prom оновлено</b>: позицій у топі — {d_}. {'Відкрийте 🛍 Маркети → 🛍 Prom.ua → 🏆 Топ.' if d_ else 'Порожньо — натисніть «🧪 Prom: сирі дані» й перешліть розробнику.'}\n<i>{esc('; '.join(PROM_LOG[:3]))[:500]}</i>", None))
        except Exception as e:
            direct_m.append((c, f"🧪 Prom: помилка {esc(err_text(e)[:100])}", None))
    for c in dict.fromkeys(str(x) for x in (worker_req.get("rz_cart") or [])):     # 🟢 Rozetka: «усе в одного продавця»
        q_ = ((ex_promq or {}).get("rz:" + c) or "").strip()
        try:
            direct_m.append((c, rz_cart(q_) if q_ else "🧺 Не бачу списку товарів — спробуйте ще раз.", None))
        except Exception as e:
            direct_m.append((c, f"🧺 Не вдалося перевірити Rozetka зараз ({err_text(e)[:40]}).", None))
    for c in dict.fromkeys(str(x) for x in (worker_req.get("prom_cart") or [])):   # 🛍 Prom: «усе в одного продавця»
        q_ = ((ex_promq or {}).get(c) or "").strip()
        try:
            direct_m.append((c, prom_cart(q_) if q_ else "🧺 Не бачу списку товарів — спробуйте ще раз.", None))
        except Exception as e:
            direct_m.append((c, f"🧺 Не вдалося перевірити Prom.ua зараз ({err_text(e)[:40]}). Спробуйте пізніше.", None))
    for k_, cids in worker_req.items():               # 🍿 жанри з меню: kg_drama, kg_ua, kg_now…
        if k_.startswith("kg_") and cids and TMDB_KEY:
            kg = build_kino(st, genre=k_[3:])
            for c in dict.fromkeys(str(x) for x in cids):
                if kg:
                    direct_m.append((c, kg[0] if c in family else kg[0].replace(KINO_HINT, ""), kg[1] if c in family else None))
                else:
                    direct_m.append((c, "🍿 Не вдалося зібрати підбірку цього жанру, спробуйте пізніше.", None))
    if kino_req:                                   # з меню — щоразу НОВА підбірка (без повторів)
        k_new = build_kino(st) if TMDB_KEY else None
        for c in kino_req:
            if not k_new:
                direct_m.append((c, "🍿 Кіно ще не налаштовано (немає ключа TMDB)." if not TMDB_KEY
                                 else "🍿 Не вдалося зібрати підбірку, спробуйте пізніше.", None))
                continue
            text = k_new[0].replace("КІНО НА ВИХІДНІ", "НОВА ПІДБІРКА КІНО", 1)
            direct_m.append((c, text, k_new[1]) if c in family else (c, text.replace(KINO_HINT, ""), None))
    if YT_KEY and not st.get("yt_last") and not st.get("yt_try") == now.strftime("%Y-%m-%d %H"):
        st["yt_try"] = now.strftime("%Y-%m-%d %H")      # топу ще немає — збираємо заздалегідь, без розсилки
        y0 = build_youtube(st, now)
        if y0:
            st["yt_last"] = y0
    if (now.weekday() == YT_WEEKDAY and in_window and st.get("yt_week") != week_key) or yt_req:
        y = None
        if now.weekday() == YT_WEEKDAY and in_window and st.get("yt_week") != week_key and f"yt:{week_key}" in claim([f"yt:{week_key}"], 6 * 3600):
            y = build_youtube(st, now)
            if y:
                st["yt_week"], st["yt_last"] = week_key, y
                mark_upd(st, "▶️ YouTube", True, st.get("yt_diag") or "")
                topic_msgs.append(("yt", y, None, y))
                yt_req = [c for c in yt_req if c not in audience("yt")]
        elif yt_req and not st.get("yt_last"):
            y = build_youtube(st, now)
            if y:
                st["yt_last"] = y
        for c in yt_req:
            direct_m.append((c, st.get("yt_last") or ("▶️ YouTube ще не налаштовано (немає ключа)." if not YT_KEY
                                                      else "▶️ Не вдалося зібрати підбірку, спробуйте пізніше."), None))

    # 8) «Для пари» — ср і пт о 18:00 (вам, дружині та підписникам, які це ввімкнули); з меню — нова порада
    st["pa_got"] = {k: v for k, v in (st.get("pa_got") or {}).items() if v == today_key}
    pa_got = st["pa_got"]                  # 💞 кожен — у свої дні й годину з ⚙️ (за замовчуванням ср і пт о 18:00)
    def _pa_due(c):
        p_ = PROF.get(c) or {}
        h_ = int((p_.get("t") or {}).get("para", PARA_HOUR)); d_ = (p_.get("dd") or {}).get("para") or list(PARA_DAYS)
        return pa_got.get(c) != today_key and now.weekday() in d_ and h_ <= now.hour < h_ + 4
    pa_cand = [c for c in audience("para") if _pa_due(c)]
    pa_to = [c for c in pa_cand if f"pa:{c}:{today_key}" in claim([f"pa:{c}:{today_key}" for c in pa_cand], 6 * 3600)] if pa_cand else []
    para_due = bool(pa_to)
    if budget_ok(200):
        try:
            tennis_build(st, now)                     # 🎾 теніс — раз на годину, легке (кілька запитів)
            tennis_tick(st, now)                      # 🎾 нагадування за 30 хв — кожен запуск, без мережі
        except Exception as e:
            print(f"🎾 Теніс: {err_text(e)[:120]}")
    if budget_ok(240):
        collect_content(st, now)                      # раз на день — пул свіжих матеріалів 18+ із журналів і сайтів
    # ВАЖКЕ — по одній задачі за запуск по черзі й лише якщо є час (ліміт запуску GitHub — 12 хв, ціль — до 4 хв)
    heavy = [("кіно, пули", lambda: kino_pool_refresh(st, now)), ("фільми 18+", lambda: x18_refresh(st, now)),
             ("секс-освіта", lambda: sexed_refresh(st, now)), ("вікторина", lambda: quiz_refresh(now)),
             ("ранковий імпульс", lambda: impulse_refresh(st, now)), ("музика", lambda: music_refresh(st, now)),
             ("здоров'я", lambda: (health_refresh(st, now), kb_probe(st, now), cofid_import(st, now), cofid_translate(st, now))),
             ("ігри PS5", lambda: (games_refresh(st, now), ps_deals_refresh(st, now))), ("аудіокниги", lambda: audiobooks_refresh(st, now)),
             ("кіномэтч", lambda: match_refresh(st, now)), ("пп-страви", lambda: recipes_refresh(st, now)), ("фантазія тижня", lambda: fantasy_refresh(st, now)), ("prom.ua", lambda: prom_top(st, now)), ("youtube канали", lambda: yt_channels(st, now)), ("живий english", lambda: en_live_fill(st, now)),
             ("кіно-категорії", lambda: kino_cats(st, now)), ("youtube для вас", lambda: yt_foryou(st, now)), ("режисери", lambda: directors_build(st, now)), ("smm-інструменти", lambda: smm_tools(st, now)), ("аромати", lambda: aroma_monthly(st, now)), ("найкращі аромати й догляд", lambda: aroma_best(st, now))]
    slot = (now.hour * 12 + now.minute // 5) % len(heavy)
    rc_turn = False                                   # 14.12: ПП-страви — низький пріоритет, лише звичайна черга (без примусу через запуск)
    forced = (st.get("force_heavy") or []) + (["пп-страви"] if rc_turn and "пп-страви" not in (st.get("force_heavy") or []) else [])
    if st.get("sx_img_runs"):                         # 🖼 адмін «Оновити зображення 18+» — секс-освіта першою кілька запусків поспіль
        forced = ["секс-освіта"] + [f_ for f_ in forced if f_ != "секс-освіта"]
        SX_FAST["on"] = True                          # і вдвічі більше статей/схем за запуск
        st["sx_img_runs"] = int(st["sx_img_runs"]) - 1
    if forced:                                        # позапланово (кнопка «🔄 Оновити підбірки») — спершу кіно й музика
        heavy = [h for h in heavy if h[0] in forced] + [h for h in heavy if h[0] not in forced]
        slot = 0
        done_ = [h[0] for h in heavy[:3] if h[0] in forced]   # позапланові — до 3 за запуск (якщо встигаємо за часом)
        st["force_heavy"] = [f_ for f_ in (st.get("force_heavy") or []) if f_ not in done_]
    diag_mark("pre-heavy")
    hto = {k: v for k, v in (st.get("heavy_to") or {}).items() if v > _time.time()}   # 🐕 задачі, що зависали, — пауза 6 год
    st["heavy_to"] = hto
    for k_ in range(len(heavy)):
        name_, fn_ = heavy[(slot + k_) % len(heavy)]
        if name_ in hto and name_ not in (st.get("force_heavy") or []):
            continue
        if not budget_ok(100 if k_ == 0 else (170 if forced and k_ < 3 else 60)):   # позапланові (🔄 Оновити підбірки) — до 3 за запуск
            break
        t_ = _time.time()
        lim_ = int(max(45, min(300, 540 - (_time.time() - RUN_T0))))
        diag_mark("heavy", name_)   # сторож: запуск має встигнути зберегтись до таймауту job (12 хв)
        old_h = signal.signal(signal.SIGALRM, _heavy_alarm)
        signal.alarm(lim_)
        try:
            fn_()
            mark_upd(st, {"кіно, пули": "🍿 Кіно (пули)", "фільми 18+": "🔥 Фільми 18+", "секс-освіта": "🎓 Секс-освіта", "вікторина": "🎯 Вікторини",
                          "ранковий імпульс": "🌅 Імпульс / 🕯 класика", "музика": "🎵 Музика", "здоров'я": "❤️ Здоровʼя"}.get(name_, name_))
        except HeavyTimeout:
            hto[name_] = _time.time() + 6 * 3600
            DIAG["hang"] = {"t": now.strftime("%d.%m %H:%M"), "task": name_, "sec": lim_, "stack": DIAG.get("hang_stack")}
            st["heavy_to_last"] = {"n": name_, "t": now.strftime("%d.%m %H:%M"), "s": lim_}
            mark_upd(st, name_, False, f"зависло понад {lim_} с — перервано, пауза 6 год")
            print(f"🐕 {name_}: зависло понад {lim_} с — перервано сторожем, пауза 6 год")
            break
        except Exception as e:
            mark_upd(st, name_, False, err_text(e)[:60])
            print(f"{name_}: {err_text(e)[:120]}")
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_h)
        print(f"⏱ {name_}: {(_time.time() - t_):.0f} с")
        DIAG["heavy"].append([name_, round(_time.time() - t_)])
        if _time.time() - t_ > 20 and not (forced and k_ < 2 and budget_ok(150)):
            break                                     # важка задача забрала час — решту в наступних запусках
    diag_mark("tail")
    if para_due:
        pm = build_para(st, now, header="💞 <b>ПОРАДА 18+</b>")
        rk = rate_kb("p18", hashlib.md5(str(pm)[:80].encode()).hexdigest()[:8])
        direct += [(c, pm, False, rk) for c in pa_to]                      # 👍/👎 під порадою — для статистики
        extra = build_content(st) or build_reddit(st)  # друге — один свіжий матеріал (стаття, огляд, досвід…)
        if extra:
            rk2 = rate_kb("p18", hashlib.md5(str(extra)[:80].encode()).hexdigest()[:8])
            direct += [(c, extra, False, rk2) for c in pa_to]
        for c in pa_to:
            pa_got[c] = today_key
        st["para_sent"] = today_key
    if para_req:
        pm = build_para(st, now, with_news=False)
        direct_m += [(c, pm, None) for c in para_req]

    if st.get("kino_ver") != 2:                       # новий формат кіно (кнопки під кожним фільмом)
        st["kino_q"] = []
        st["kino_ver"] = 2
    fam_b = (family_silpo_branch() or "") + "|" + family_silpo_dtype() + "|" + ",".join(sorted(SILPO_BAD))
    if worker_alive and (st.get("silpo_ver") != 12 or st.get("silpo_fb") != fam_b):   # змінився магазин/режим — перебудова,
        st["silpo_day"] = ""                          # але стару підбірку НЕ видаляємо (щоб не було «⏳ Готую…» щоразу)
        for v_ in (st.get("silpo_by") or {}).values():
            v_["built"] = ""
        st["silpo_ver"] = 12
        st["silpo_fb"] = fam_b
    if st.get("yt_ver") != 2:                         # новий відбір YouTube (лише українське) — стару підбірку скидаємо
        st.pop("yt_last", None)
        st["yt_ver"] = 2
    if st.get("smm_ver") != 4:                        # суворі дати (без старих статей) — перебудовуємо SMM
        (st.get("smm_last") and st.__setitem__("smm_prev", st["smm_last"])); st.pop("smm_last", None)
        st.pop("smm_pool", None)
        st["smm_ver"] = 4
    if worker_req.get("rad"):                         # 👑 «🎯 Зібрати Радар зараз»
        if not st.get("rad_runs"):
            st["rad_at"] = 0
        for c in worker_req["rad"]:
            direct_m.append((str(c), "🎯 Радар болів: запускаю збір у цьому проході (аналіз ШІ — коли є ліміт Gemini)", None))
    if worker_req.get("thr"):                         # 👑 «🧵 Зібрати Threads зараз» — поза тижневим розкладом
        if not st.get("thr_runs"):
            st["thr_at"] = 0
        for c in worker_req["thr"]:
            direct_m.append((str(c), "🧵 Збір Threads: запускаю в цьому проході" + ("" if APIFY_TOKEN else " — ⚠️ немає секрету APIFY_TOKEN у GitHub"), None))
    if worker_req.get("sximg"):                       # 👑 🧪 «🖼 Оновити зображення 18+»
        st["sx_img_runs"] = 8
        for c in worker_req["sximg"]:
            direct_m.append((str(c), "🖼 Оновлення зображень 18+ запущено: 8 запусків поспіль (~40–80 хв) — медичні схеми OpenStax/Servier, малюнки поз, галереї статей. "
                                     "Прогрес — 👑 🧪 Логи → «💞 18+» → «🧪 Тест розділів 18+».", None))
    if worker_req.get("rebuild"):                     # 👑 «🔄 Оновити підбірки»: кіно, музика, Сільпо, ТЦ — позапланово (18+, SMM, здоровʼя — за розкладом)
        st["silpo_day"] = ""
        for v_ in (st.get("silpo_by") or {}).values():
            v_["built"] = ""
        st.pop("kino_q", None); st.pop("kino_gq", None); st.pop("kp_at", None)
        try:
            mdb_ = json.loads(MUSIC_FILE.read_text("utf-8")); mdb_["snap"] = {}; mdb_["yt_day"] = ""
            MUSIC_FILE.write_text(json.dumps(mdb_, ensure_ascii=False, separators=(",", ":")), "utf-8")
        except Exception:
            pass
        (st.get("smm_last") and st.__setitem__("smm_prev", st["smm_last"])); st.pop("smm_last", None); st["smm_rebuild"], st["smm_try"] = True, ""   # 📈 SMM-дайджест — перезібрати (без розсилки, лише в розділі)
        st["smm_fail_since"] = 1                      # ручне оновлення: якщо ШІ недоступний — одразу запасний варіант (оригінальні заголовки), а не порожньо
        st["force_heavy"] = ["smm-інструменти", "аромати", "найкращі аромати й догляд", "youtube для вас", "кіно-категорії", "режисери",
                             "prom.ua", "youtube канали", "кіно, пули", "музика", "здоров'я", "ігри PS5", "аудіокниги", "пп-страви", "кіномэтч"]   # нові розділи — першими
        st["ytch_week"] = ""                          # 📺 цікаві канали YouTube — теж заново
        st["yt_seen"] = (st.get("yt_seen") or [])[:-20]; st["yt_last"], st["yt_try"] = "", ""   # ▶️ топ YouTube тижня — перезібрати (без розсилки, лише в розділі)
        st["live_day"] = ""                           # 🗣 Живий English — ще порція фраз
        st["kc_week"], st["kc_force"], st["ytf_force"] = "", True, True   # 🍿 кіно-категорії й 🎯 YouTube «Для вас» — заново
        st["dir_force"], st["dir_force_my"] = True, True   # 🎬 режисери — заново
        st["smmt_force"] = True                       # 📈 SMM-інструменти — заново
        st["aro_force"] = True                        # 🧴 аромати — поповнити базу
        st["toyn_force"] = True                       # 🧸 огляди іграшок — зібрати зараз
        st["prom_force"] = st["rz_force"] = True
        st["match_month"] = ""; st["ps_day"] = ""                # 🍿💞 пул Кіномэтчу й 🔥 знижки PS — теж свіжі
        st["games_force"] = st["ab_force"] = st["rc_force"] = True     # 🥗 ПП-страви — позапланове поповнення
        st["cofid"] = ""; st.pop("kb_probe2", None)      # 🥗 КБЖВ: переімпорт CoFID і перевірка Сільпо
        for c in worker_req["rebuild"]:
            direct_m.append((str(c), "🔄 Позапланове оновлення запущено: 🛒 Сільпо (основна й підписників) — ~10–20 хв; 🍿 кіно й 🎵 музика — "
                                     "~30–60 хв; 🛍 ТЦ — окремим процесом ~10–15 хв; 🎮 ігри, 🎧 аудіокниги, 🥗 ПП-страви — протягом кількох годин по черзі. 18+ і SMM оновлюються за своїм розкладом.", None))
    if worker_req.get("smmre"):                       # 👑 «🔄 Перезібрати SMM зараз»: новий дайджест + фішки — лише адміну, без розсилки
        (st.get("smm_last") and st.__setitem__("smm_prev", st["smm_last"])); st.pop("smm_last", None); st["smm_fail_since"] = 1; st["smmt_force"] = True
        smm_req = list(dict.fromkeys(smm_req + [str(c) for c in worker_req["smmre"]]))
    # 9) SMM і таргет — пн о 13:00 (вам, дружині та підписникам, які це ввімкнули); меню — той самий дайджест тижня
    smm_due = (now.weekday() == SMM_WEEKDAY and SMM_HOUR <= now.hour < SMM_HOUR + 4
               and st.get("smm_week") != week_key and f"smm:{week_key}" in claim([f"smm:{week_key}"], 6 * 3600))
    if smm_due:
        sm = build_smm(st, now)
        if sm:
            st["smm_week"], st["smm_last"] = week_key, sm
            mark_upd(st, "📈 SMM і таргет")
            topic_msgs.append(("smm", sm, None, sm))
            smm_req = [c for c in smm_req if c not in audience("smm")]
    if not st.get("smm_last") and not st.get("smm_try") == now.strftime("%Y-%m-%d %H"):
        st["smm_try"] = now.strftime("%Y-%m-%d %H")   # дайджесту ще немає — збираємо заздалегідь, без розсилки
        st["smm_fail_since"] = 1                      # показати нема чого — не чекаємо ШІ 20 год, одразу запасний варіант (оригінальні заголовки)
        sm = build_smm(st, now)
        if sm:
            st["smm_last"] = sm
    if smm_req and not st.get("smm_last"):
        st["smm_fail_since"] = 1                      # запит людини — відповідаємо зараз, навіть без ШІ
        sm = build_smm(st, now)
        if sm:
            st["smm_last"] = sm
    for c in smm_req:
        direct_m.append((c, st.get("smm_last") or (("📈 <i>Новий дайджест зібрати не вдалося (джерела чи ШІ недоступні) — показую попередній.</i>\n\n" + st["smm_prev"]) if st.get("smm_prev")
                                                  else "📈 Не вдалося зібрати дайджест: джерела новин не відповіли. Спробуйте за годину."), None))

    # 10) Сільпо: ср — знімок цін; чт о 13:00 — топ акцій (вам, дружині, підписникам із темою); меню — топ тижня
    if (not SILPO_BRANCH and not (st.get("silpo_branch") or {}).get("store")
            and st.get("silpo_probe") != today_key):
        silpo_branch(st)                              # раз на день — типовий магазин
        if (st.get("silpo_branch") or {}).get("store") and now.weekday() == SILPO_WEEKDAY:
            st.pop("silpo_week", None)                # знайшли — сьогоднішню підбірку перебудуємо по ньому
    if (now.weekday() == SILPO_SNAP_WEEKDAY and now.hour >= SILPO_SNAP_HOUR
            and st.get("silpo_snap") != today_key):
        silpo_snapshot(st, now)
        st["silpo_snap"] = today_key                  # навіть якщо не вдалося — не повторюємо до наступної середи
    silpo_due = (now.weekday() == SILPO_WEEKDAY and SILPO_HOUR <= now.hour < SILPO_HOUR + 8   # вікно 08:00–16:00 (надсилається кожному у його час)
                 and st.get("silpo_week") != week_key)
    if silpo_due:
        sp = build_silpo(st, now)
        late = now.hour >= SILPO_HOUR + 5                  # з 13:00 свіжа збірка так і не вдалась — шлемо останню вдалу підбірку цього тижня (оновлюється двічі на день)
        if not sp and late and st.get("silpo_last") and str(st.get("silpo_day") or "").startswith(now.strftime("%Y-%m-%d")):
            sp = st["silpo_last"]; print("Сільпо: свіжа збірка не вдалась — надсилаю сьогоднішню підбірку з меню")
        if not sp:
            silpo_due = False
            print("Сільпо: підбірку зібрати не вдалося — спробую в наступному запуску")
            mark_upd(st, "🛒 Сільпо (розсилка чт)", False)
        elif f"silpo:{week_key}" not in claim([f"silpo:{week_key}"], 20 * 3600):   # бронюємо лише ПІСЛЯ вдалої збірки (раніше невдала спроба блокувала розсилку на 6 год)
            silpo_due = False
            if st.get("silpo_week") != week_key:
                st["silpo_week"] = week_key                # інший паралельний запуск уже розсилає
        else:
            st["silpo_week"], st["silpo_last"] = week_key, sp
            topic_msgs.append(("silpo", sp, None, sp))
            silpo_req = [c for c in silpo_req if c not in audience("silpo")]
            SILPO_OWN.update(c for c in subs if (PROF.get(c) or {}).get("silpo"))   # у них свій магазин
    half_ = f"{today_key}-{'am' if now.hour < 15 else 'pm'}"   # двічі на день: зранку й після 15:00
    if (not silpo_due and now.hour >= 7 and st.get("silpo_day") != half_
            and st.get("silpo_try") != now.strftime("%Y-%m-%d %H")):   # щоранку оновлюємо підбірку меню: лише чинні й у наявності
        st["silpo_try"] = now.strftime("%Y-%m-%d %H")
        sp_d = build_silpo(st, now)
        mark_upd(st, "🛒 Сільпо (основна)", bool(sp_d))
        if sp_d:
            st["silpo_last"], st["silpo_day"] = sp_d, half_
    if silpo_due and st.get("silpo_last"):
        st["silpo_day"] = half_
    if not st.get("silpo_last") and not st.get("silpo_try") == now.strftime("%Y-%m-%d %H"):
        st["silpo_try"] = now.strftime("%Y-%m-%d %H")  # акцій тижня ще немає — збираємо заздалегідь, без розсилки
        sp = build_silpo(st, now)
        if sp:
            st["silpo_last"] = sp
    if silpo_req and not st.get("silpo_last"):
        sp = build_silpo(st, now)
        if sp:
            st["silpo_last"] = sp
    for c in silpo_req:
        direct_m.append((c, st.get("silpo_last") or "🛒 Не вдалося отримати акції Сільпо, спробуйте пізніше.", None))
    # етап 2b: магазини підписників — свій топ акцій (до 6 різних магазинів)
    stores = silpo_stores(st, now)
    names = {x[0]: x[1] for city in ("kyiv", "vin", "dnipro", "kyiv_dl", "vin_dl", "dnipro_dl") for x in stores.get(city, [])}
    main_id = (st.get("silpo_branch") or {}).get("id")
    sub_store = {c: silpo_choice(PROF.get(c))[2] for c in subs if (PROF.get(c) or {}).get("silpo")}   # ключ = магазин + режим
    key_info = {silpo_choice(PROF.get(c))[2]: silpo_choice(PROF.get(c)) for c in subs if (PROF.get(c) or {}).get("silpo")}
    wanted = list(dict.fromkeys(b for b in sub_store.values() if b))[:10]
    by = st.setdefault("silpo_by", {})
    for k_ in list(by):
        if k_ not in wanted:
            del by[k_]
    built = 0
    sp_week = (now - timedelta(days=(now.weekday() - SILPO_WEEKDAY) % 7)).date().isoformat()   # тиждень акцій — з четверга
    for n_, b in enumerate(wanted):
        req_c = [str(c) for c in worker_req.get(f"sp_{b}", [])]
        half_b = f"{today_key}-{'am' if now.hour < 15 else 'pm'}"
        if ((by.get(b) or {}).get("week") != sp_week or (by.get(b) or {}).get("built") != half_b) and built < 2 and now.hour >= 7:
            bid_, dt_, _ = key_info.get(b, (b, SILPO_DTYPE, b))
            sp_ = build_silpo(st, now, branch=bid_, label=(names.get(bid_, "ваш магазин") + (" · 🚚 доставка" if dt_ == "DeliveryHome" else " · 🏪 самовивіз")),
                              tag=f"s{n_}_", dtype=dt_, fkey=b)
            built += 1
            mark_upd(st, "🛒 Сільпо (підписники)", bool(sp_))
            if sp_:
                by[b] = {"week": sp_week, "text": sp_, "built": half_b, "at": now.strftime("%d.%m %H:%M")}
        if (by.get(b) or {}).get("week") == sp_week and now.weekday() == SILPO_WEEKDAY and now.hour >= 13 \
                and (st.get("silpo_sent_by") or {}).get(b) != sp_week:          # чт 13:00 — розсилка своїм підписникам
            st.setdefault("silpo_sent_by", {})[b] = sp_week
            if f"spb:{b}:{sp_week}" in claim([f"spb:{b}:{sp_week}"], 6 * 86400):   # не дублюємо, якщо паралельний запуск уже розіслав
                direct_m += [(c, by[b]["text"], None) for c, sb in sub_store.items() if sb == b and "silpo" in subs.get(c, [])]
        for c in req_c:
            direct_m.append((c, (by.get(b) or {}).get("text") or "🛒 Не вдалося отримати акції вашого магазину, спробуйте пізніше.", None))

    # ⭐ четвер: сигнал «на ваше обране є акції» (кому ввімкнено 🔔)
    if now.weekday() == SILPO_WEEKDAY and now.hour >= 13:
        fs = st.setdefault("fav_sent", {})
        for c, fv in FAVS.items():
            if not (fv or {}).get("n") or not fv.get("items") or fs.get(c) == sp_week:
                continue
            key = silpo_choice(PROF.get(c))[2] if c not in family else None
            try:
                data = json.loads(Path(f"silpo/{key or 'm'}.json").read_text("utf-8"))
            except Exception:
                continue
            hits, seen_ = [], set()                       # один товар під кількома ⭐ (або двічі в даних) — показуємо раз
            for f in fv["items"]:
                for it in data.get("items", []):
                    k_ = (str(it[1]).strip().lower(), it[4])
                    if k_ not in seen_ and fav_match(f, it):
                        seen_.add(k_); hits.append((f, it))
            fs[c] = sp_week
            if not hits or f"fav:{c}:{sp_week}" not in claim([f"fav:{c}:{sp_week}"], 6 * 86400):   # паралельний запуск уже надіслав
                continue
            hits.sort(key=lambda x: -x[1][6])
            lines = [f"• {esc(it[1])} — <b>{it[4]:g} ₴</b> <s>{it[5]:g} ₴</s> {esc(it[7] or '')} −{it[6]}%" for _, it in hits[:10]]
            direct_m.append((c, f"⭐ <b>На ваше обране цього тижня — {len(hits)} акц.</b>\n<blockquote>" + "\n".join(lines) + "</blockquote>",
                             {"inline_keyboard": [[{"text": "⭐ Усі акції для обраного", "callback_data": "fv:show"}]]}))

    # меню команд у Telegram (оновлюється автоматично при зміні списку)
    cmd_ver = ",".join(c for c, _ in COMMANDS)
    if not WORKER_MODE and st.get("cmds") != cmd_ver:
        try:
            set_commands()
            st["cmds"] = cmd_ver
        except Exception as e:
            print(f"setMyCommands: {e}")

    # відправка кожному окремо: помилка в одного не зупиняє інших
    ok = failed = 0
    failed_ids: set[str] = set()
    # хто вже отримує зведення в цьому запуску — тому не дублюємо відповідь на /grafik чи /start
    got_summary = set(family) if (SEND_NOW or (first_run and not grp_switched)) else set()
    if st.get("morning_sent") == now.isoformat():
        got_summary |= set(svitlo_to)
    jobs: list[tuple[str, str, dict | None]] = [
        (c, t, mk) for c, t, is_sum, mk in direct if not (is_sum and c in got_summary)]
    jobs += [(cid, t, None) for t in fam_msgs + fact_msgs + EMERG_FAM + svc_msgs for cid in family]
    jobs += [(cid, wife_text if (wife_text and cid == WIFE_ID) else text, None)
             for text, wife_text in msgs for cid in svitlo_main]
    try:
        jobs += impulse_messages(st, now, today_key)  # 🌅 ранковий імпульс — у свій час кожного
    except Exception as e:
        print(f"Імпульс: {err_text(e)[:100]}")
    jobs += direct_m
    change_to = [] if worker_alive else [c for c in svitlo_main if c in family or sub_group(c) == GROUP]     # працює Worker — зміни вже надіслав він
    if WORKER_MODE and not worker_alive and st.get("cf_fails", 0) < 2:   # разовий збій звʼязку з Worker: він, найімовірніше, уже надіслав — відкладаємо до наступного запуску
        if change_msgs:
            st["chg_pend"] = (st.get("chg_pend") or []) + change_msgs
            print(f"Зміни графіка ({len(change_msgs)}) відкладено: Worker не відповів один раз — надішлю, лише якщо не відповість і наступного разу")
        change_msgs, change_to = [], []
    elif st.get("chg_pend"):
        if not worker_alive:
            change_msgs = st["chg_pend"] + change_msgs   # Worker справді лежить — надсилаємо відкладене
        st.pop("chg_pend", None)
    jobs += [(cid, text, None) for text in change_msgs for cid in change_to]
    pend, got = st.setdefault("pend", {}), st.setdefault("got", {})   # тижневі розсилки — у свій час кожного (⚙️)
    for topic, text, mk, plain in topic_msgs:
        if isinstance(text, str) and isinstance(plain, str):
            pend[topic] = {"id": now.strftime("%Y-%m-%d %H"), "t": text, "mk": mk, "p": plain, "exp": (now + timedelta(days=7, hours=-1)).isoformat(),   # тиждень — до наступного випуску
                           "aud": [str(c) for c in audience(topic)]}   # лише ті, хто був підписаний на момент підбірки (новим — не надсилаємо старе)
        else:
            jobs += [(cid, text, mk) if cid in family else (cid, plain, None) for cid in audience(topic)]
    DEF_H = {"kino": 11, "yt": 11, "smm": 13, "silpo": 13, "radar": 13}
    DEF_D = {"kino": [KINO_WEEKDAY], "yt": [0], "smm": [SMM_WEEKDAY], "silpo": [SILPO_WEEKDAY], "radar": [0]}   # день виходу; у ⚙️ кожен обирає свої дні
    due_pd: list = []
    for topic, pd in list(pend.items()):
        if datetime.fromisoformat(pd["exp"]) < now:
            del pend[topic]
            got.pop(topic, None)
            continue
        g_ = got.setdefault(topic, {})
        for cid in audience(topic):
            if (topic == "silpo" and cid in SILPO_OWN) or g_.get(cid) == pd["id"] or ("aud" in pd and str(cid) not in pd["aud"]):
                continue
            p_ = PROF.get(cid) or {}
            h_ = (p_.get("t") or {}).get(topic, DEF_H.get(topic, 11))
            days_ = (p_.get("dd") or {}).get(topic) or DEF_D.get(topic) or list(range(7))
            if first_run or (now.weekday() in days_ and now.hour >= int(h_)):
                g_[cid] = pd["id"]
                if not first_run:
                    due_pd.append((f"pd:{topic}:{pd['id']}:{cid}", (cid, pd["t"], pd["mk"]) if cid in family else (cid, pd["p"], None)))
    if due_pd:                                        # 🔒 паралельний запуск (cron + натискання) має свій «got» — бронюємо кожну доставку
        ok_pd = set()
        for i_ in range(0, len(due_pd), 200):
            ok_pd |= claim([k_ for k_, _ in due_pd[i_:i_ + 200]], 8 * 86400)
        jobs += [j_ for k_, j_ in due_pd if k_ in ok_pd]
        if len(ok_pd) < len(due_pd):
            print(f"Тижневі розсилки: {len(due_pd) - len(ok_pd)} уже надіслав паралельний запуск — пропускаю")
    expanded = []                                     # довгі підбірки (Сільпо, SMM) — кількома повідомленнями
    for cid, text, mk in jobs:
        if type(text) is str and (SPLIT in text or "\n§KB:" in text or "\n§KN:" in text or "\n§RT:" in text or "\n§SN:" in text):
            for part in text.split(SPLIT):
                if part.strip():
                    t_, k_ = split_kb(part, st.get("silpo_more") or {})
                    mk_ = re.search(r"\n§KN:(\S+)$", t_)            # кнопки під фільмом — лише вам і дружині
                    if mk_:
                        key_, _, dir_ = mk_.group(1).partition("|")
                        t_ = t_[:mk_.start()]
                        row_ = [{"text": "👍", "callback_data": f"lk:{key_}"}, {"text": "👎", "callback_data": f"dl:{key_}"}]
                        if cid in family:
                            row_.append({"text": "👀", "callback_data": f"seen:{key_}"})
                        k_ = {"inline_keyboard": [row_] + ([[{"text": "🎬 Режисер → у мої", "callback_data": f"dr:add:{dir_}"}]] if dir_ else [])}   # 👍/👎 — усім; 👀 — лише вам
                    mn_ = re.search(r"\n§SN:(\w+)$", t_)              # Сільпо: кнопки категорій
                    if mn_:
                        t_ = t_[:mn_.start()]
                        tg_ = "" if mn_.group(1) == "m" else mn_.group(1)
                        more_ = st.get("silpo_more") or {}
                        ids_ = [k for k in more_ if "x" not in k and (k.startswith(tg_) if tg_ else k[:1].isdigit())]
                        btns_ = [{"text": more_[k].get("b", k), "callback_data": f"sc:{k}"} for k in ids_]
                        k_ = {"inline_keyboard": [btns_[i:i + 2] for i in range(0, len(btns_), 2)]
                              + [[{"text": "⚠️ Ціна не збігається з сайтом", "callback_data": "sb:ask"}]]}
                    mr_ = re.search(r"\n§RT:(\w+):(\S+)$", t_)        # 👍/👎 під матеріалом
                    if mr_:
                        t_ = t_[:mr_.start()]
                        k_ = rate_kb(mr_.group(1), mr_.group(2))
                    expanded.append((cid, t_, k_))
        else:
            expanded.append((cid, text, mk))
    jobs = expanded
    if jobs:                                          # 🔒 страховка від дублів: однаковий текст тій самій людині за 10 хв не надсилаємо двічі (два паралельні запуски)
        keys_ = [f"snd:{c_}:{hashlib.md5(str(t_).encode()).hexdigest()[:14]}" for c_, t_, _ in jobs]
        ok_k = set()
        for i_ in range(0, len(keys_), 200):
            ok_k |= claim(keys_[i_:i_ + 200], 600)
        seen_k, jobs_ = set(), []
        for k_, j_ in zip(keys_, jobs):
            if k_ in ok_k and k_ not in seen_k:
                seen_k.add(k_); jobs_.append(j_)
        if len(jobs_) < len(jobs):
            print(f"Дублі: {len(jobs) - len(jobs_)} повідомл. уже надіслано (паралельний запуск або повтор у черзі) — пропускаю")
        jobs = jobs_
    removed: set[str] = set()
    for cid, text, mk in jobs:
        if cid in removed:
            continue
        try:
            mid = send_safe(cid, text, mk)
            ok += 1
            if getattr(text, "expire", "") and mid:
                st.setdefault("to_delete", []).append([cid, mid, text.expire])
        except urllib.error.HTTPError as e:
            if e.code in (400, 403) and cid in subs and WORKER_MODE:
                print(f"Підписник {cid} недоступний ({e.code})")
                removed.add(cid)
            elif e.code in (400, 403) and cid in subs:     # підписник заблокував бота / чат зник
                subs.pop(cid, None)
                removed.add(cid)
                print(f"Підписника {cid} видалено ({e.code})")
            else:
                print(f"Не вдалося надіслати {cid}: {err_text(e)}"); SEND_ERRS.append(err_text(e))
                failed += 1
                if CHAT_GONE.search(err_text(e)):
                    failed_ids.add(cid)                   # чат справді недоступний — попросимо натиснути Start
                else:
                    CONTENT_ERRS.append(f"«{re.sub('<[^>]+>', '', str(text))[:40]}»: {err_text(e)[:120]}")   # відхилено саме повідомлення
        except Exception as e:
            print(f"Не вдалося надіслати {cid}: {err_text(e)}"); SEND_ERRS.append(err_text(e))
            failed += 1
            if CHAT_GONE.search(err_text(e)):
                failed_ids.add(cid)
            elif NET_ERR.search(err_text(e)):
                pass                                      # збій мережі після 3 спроб — це не «відхилено», не шлемо тривогу адміну
            else:
                CONTENT_ERRS.append(f"«{re.sub('<[^>]+>', '', str(text))[:40]}»: {err_text(e)[:120]}")
    if jobs and ok == 0 and failed:
        last_err = " ".join(str(x) for x in SEND_ERRS[-3:])
        if re.search(r"401|Unauthorized|chat not found", last_err, re.I):   # справжня проблема налаштувань — падаємо, щоб прийшов лист
            sys.exit("❌ Жодне повідомлення не надіслано (див. рядки «Не вдалося надіслати» вище). "
                     "Найчастіше: неправильний BOT_TOKEN або ви не натиснули Start у боті")
        print("⚠️ Цього разу не вдалося надіслати жодного повідомлення (тимчасовий збій мережі чи Telegram) — повторю в наступному запуску.")

    if json.dumps(subs, sort_keys=True) != subs_before or "subs" not in st:   # лише при зміні
        st["subs"] = enc(subs)

    st["gem_block"] = {m: t for m, t in GEMINI_BLOCK.items() if t > now.isoformat()}
    st["gem_used"] = GEM_USED
    if DTEK_DOC:                                      # ДТЕК знову відповів — скидаємо лічильник недоступності
        st.pop("dtek_fail_since", None); st.pop("dtek_alerted", None)
    st["yt_sq"] = YT_SQ
    st["omdb_cache"] = dict(list({k: v for k, v in OMDB_CACHE.items() if isinstance(v, list)}.items())[-4000:])
    keep_from = (now.date() - timedelta(days=1)).isoformat()
    st["fp"] = {k: v for k, v in fp.items() if k >= keep_from}
    st["reminded"] = sorted(k for k in rem
                            if datetime.fromisoformat(k.split("|", 1)[1]) > now - timedelta(days=1))
    diag_mark("save")
    for k_ in ("tc_cache", "tc_first", "tc_slot"):    # ТЦ тепер у tc_state.json — тут не тримаємо
        st.pop(k_, None)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")
    try:
        bj_save(st)                                   # 📋 журнал збірок → у бот (👑 → 📋 Журнал збірок)
        for k_ in [k_ for k_, v_ in (st.get("upd") or {}).items() if _time.time() - float(v_.get("ts") or 0) > 30 * 86400]:
            st["upd"].pop(k_, None)                   # підбірки, що не запускались понад 30 днів (вимкнені/замінені), — не «висять» збоєм
        push_to_worker(st)                            # репозиторій приватний — Cloudflare отримує дані від нас
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")
    except Exception as e:
        print(f"Передача в Cloudflare: {err_text(e)[:120]}")
    # недоставлені повідомлення: раз на день попередження вам у Telegram (без червоного запуску)
    if CONTENT_ERRS and st.get("warned_c") != today_key:   # повідомлення відхилив Telegram (розмітка, довжина, кнопки) — справжня причина, раз на день
        try:
            send(CHAT_IDS[0], "⚠️ Telegram відхилив повідомлення:\n" + "\n".join(esc(x) for x in dict.fromkeys(CONTENT_ERRS))[:3000])
            st["warned_c"] = today_key
        except Exception:
            pass
    if failed_ids and st.get("warned") != today_key:
        who = ", ".join("дружині" if c == WIFE_ID else c for c in sorted(failed_ids))
        try:
            send(CHAT_IDS[0], f"⚠️ Не вдалося надіслати: {who}.\nНехай відкриє бота і натисне <b>Start</b>.")
            st["warned"] = today_key
            STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), "utf-8")
        except Exception as e:
            print(f"Попередження: {e}")



# ---------- 📋 Журнал збірок: кожна підбірка автоматично — коли пробували, чи вдалось, що робила (останні рядки логу), помилка ----------
BJ_NAMES = {   # функція → назва в журналі (порядок = порядок у журналі)
    "sb_map": "🗺 Мапа світла", "net_status": "🌐 Мережі провайдерів", "build_silpo": "🛒 Сільпо", "build_kino": "🍿 Кіно: підбірка й розсилка", "kino_pool_refresh": "🍿 Кіно: пули",
    "kino_cats": "🍿 Кіно: категорії", "match_refresh": "🍿💞 Кіномэтч", "directors_build": "🎬 Режисери", "x18_refresh": "🔥 Фільми 18+", "build_youtube": "▶️ YouTube тижня",
    "yt_foryou": "▶️ YouTube для вас", "yt_channels": "▶️ YouTube: канали", "music_refresh": "🎵 Музика", "pl_build": "🎧 Плейлисти Deezer", "audiobooks_refresh": "🎧 Аудіокниги",
    "games_refresh": "🎮 Ігри PS5", "ps_deals_refresh": "🔥 Знижки PS Store", "collect_content": "💞 Матеріали 18+", "sexed_refresh": "🎓 Секс-освіта", "tennis_build": "🎾 Теніс", "fantasy_refresh": "🔥 Фантазія тижня",
    "toys_build": "🧸 Іграшки 18+", "quiz_refresh": "🎯 Вікторини", "impulse_refresh": "🌅 Імпульс / 🕯 класика", "health_refresh": "❤️ Здоровʼя", "recipes_refresh": "🥗 ПП-страви",
    "build_smm": "📈 SMM: підбірка тижня", "smm_tools": "📈 SMM-інструменти", "rad_build": "🎯 Радар болів бʼюті", "gtr_build": "🔎 Тренди Google", "thr_build": "🧵 Threads UA",
    "gq_build": "📈 Запити Google (подарунки)", "ideas_build": "✨ Подарунки й покупки", "sizes_build": "📏 Розміри брендів", "aroma_monthly": "🧴 Аромати: розділи",
    "aroma_best": "🏆 Аромати: найкращі", "prom_top": "🛍 Prom.ua", "jobs_build": "🧑‍💻 Вакансії", "jobs_dirs_build": "🧑‍💻 Вакансії: напрями й слова", "nmt_build": "🎓 НМТ",
    "en_live_fill": "🇬🇧 English", "tc_refresh": "🛍 Знижки в ТЦ", "toy_catalog_build": "🧸 Каталог іграшок", "build_now_playing": "🎬 Зараз у кіно", "build_smm_practice": "📈 SMM: фішки практиків",
}
BJ: dict = {}
BJ_ALL: dict = {}


def _bj_wrap(fname: str, label: str, fn):
    def run(*a, **k):
        i0, t0, err, ok = len(ALL_LOG), _time.time(), "", True
        CUR_JOB.append(fname)
        try:
            return fn(*a, **k)
        except Exception as e:
            ok, err = False, err_text(e)[:140]
            raise
        finally:
            try:
                lines = [x for x in ALL_LOG[i0:] if x.strip() and not x.startswith("⏱")]
                if lines or err:                       # лише коли була робота або помилка (холості запуски не пишемо — менше записів у базу)
                    rec = BJ.setdefault(label, {})
                    rec.update({"t": datetime.now(TZ).strftime("%d.%m %H:%M"), "ts": int(_time.time()), "ok": ok, "d": round(_time.time() - t0, 1),
                                "l": [x[:220] for x in lines[-3:]] or [f"❌ {err}"]})
                    if err:
                        rec["e"], rec["et"] = err, rec["t"]
            except Exception:
                pass
            if CUR_JOB:
                CUR_JOB.pop()
    run.__name__ = fname
    return run


BJ_SKIP = {"build_para", "build_content", "build_reddit", "build_rss", "build_kino_text", "build_article", "build_experience"}   # допоміжні — не окремі підбірки


def bj_install() -> None:
    """Обгортає всі підбірки: з BJ_NAMES — з гарною назвою; нові функції *_build / *_refresh / build_* — автоматично (назва = імʼя функції)."""
    import types
    g = globals()
    auto = {n: f"🧩 {n}" for n, f in list(g.items()) if isinstance(f, types.FunctionType) and n not in BJ_NAMES and n not in BJ_SKIP
            and re.search(r"(_build|_refresh)$|^build_", n) and f.__module__ == __name__}
    for fname, label in {**BJ_NAMES, **auto}.items():
        if callable(g.get(fname)) and not getattr(g[fname], "_bj", False):
            g[fname] = _bj_wrap(fname, label, g[fname]); g[fname]._bj = True
    BJ_ALL.update({**BJ_NAMES, **auto})


def bj_save(st: dict) -> None:
    """Зливаємо журнал цього запуску зі збереженим (ok/помилка — останнє; «що робила» — остання робота)."""
    j = st.setdefault("bj", {})
    for k, v in BJ.items():
        j[k] = {**j.get(k, {}), **v}
        j[k].pop("never", None)                         # уже працювала — прибираємо позначку «ще не працювала» (раніше лишалась назавжди)
    for k, v in j.items():                              # ремонт старих записів: є час запуску — значить працювала
        if v.get("ts"):
            v.pop("never", None)
    for k in list(j):                                   # прибираємо назви, яких більше немає
        if k not in (BJ_ALL or BJ_NAMES).values():
            j.pop(k, None)
    for k in (BJ_ALL or BJ_NAMES).values():             # ще жодного разу не працювали — теж показуємо
        j.setdefault(k, {"never": 1})

if __name__ == "__main__":
    import atexit
    bj_install()                                      # 📋 журнал збірок — обгортаємо всі підбірки
    atexit.register(diag_push)                        # 🧪 логи по темах — в бот (і при помилці теж)
    atexit.register(diag_finish)                      # 🧪 run_diag.json — останнім (atexit — у зворотному порядку → виконається першим)
    signal.signal(signal.SIGINT, _diag_sigint)
    signal.signal(signal.SIGTERM, _diag_sigint)
    import faulthandler
    _tb_f = open("/tmp/run_tb.txt", "w")                   # «чорна скринька»: якщо через 9 хв ще працюємо — стеки всіх потоків у файл
    faulthandler.dump_traceback_later(540, exit=False, file=_tb_f)
    diag_mark("start")
    diag_sampler()
    atexit.register(lambda: NET_STATS["retry"] and print(f"🔁 Мережа: повторних спроб {NET_STATS['retry']}, з них вдалих {NET_STATS['ok']}"))   # виконається до diag_push
    try:
        if not cart_only():                           # ⚡ cart.yml — лише пошук «🧺», без повного запуску
            main()
        DIAG["ok"] = True
    except SystemExit:
        raise                                         # справжня проблема налаштувань (токен тощо) — падаємо, щоб прийшов лист
    except Exception as e_:                           # будь-яка інша помилка: у лог і в бота (🧪 стан), без «Run failed» на пошті
        import traceback
        tb_ = traceback.format_exc()
        print(tb_)
        try:
            http_json(f"{SYNC_URL}/filepush?key={urllib.parse.quote(SYNC_KEY)}&name=gh_err.json",
                      {"t": f"{datetime.now(TZ).strftime('%d.%m %H:%M')} {type(e_).__name__}: {str(e_)[:120]} · {tb_.strip().splitlines()[-3][:120] if len(tb_.splitlines()) > 2 else ''}"})
        except Exception:
            pass
