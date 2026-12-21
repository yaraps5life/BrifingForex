"""Ежедневный экономический брифинг для Telegram-канала.

python bot.py            опубликовать (нужны BOT_TOKEN и CHANNEL_ID)
python bot.py --preview  только сохранить картинку preview.png
"""
import csv
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont

# ---------- Настройки ----------
TZ = ZoneInfo("Europe/Amsterdam")
TZ_LABEL = "Амстердам"
TITLE = "Экономический брифинг"
POST_AT = "07:00"  # время поста; запуск в briefing.yml должен быть раньше
DAYS_AHEAD = 14
MAX_TODAY, MAX_AHEAD, MAX_NEWS = 12, 6, 6
BUTTON = ("Календарь Forex Factory", "https://www.forexfactory.com/calendar")

BLS = "https://www.bls.gov/schedule/news_release/bls.ics"
EUROSTAT = "https://ec.europa.eu/eurostat/o/calendars/eventsIcal?theme=0&category=0"
NEWS = [("ФРС", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
        ("ЕЦБ", "https://www.ecb.europa.eu/rss/press.html")]

# (шаблон в названии, русское название, важность 3/2/1)
US_NAMES = [
    (r"^Employment Situation( for .*)?$", "Занятость в США (Non-Farm Payrolls)", 3),
    (r"^Consumer Price Index", "Инфляция CPI", 3),
    (r"^Producer Price Index", "Цены производителей PPI", 3),
    (r"^Job Openings and Labor Turnover", "Открытые вакансии JOLTS", 2),
    (r"^Employment Cost Index", "Индекс стоимости труда", 2),
    (r"^Productivity and Costs \(", "Производительность и затраты на труд", 2),
    (r"Import and Export Price", "Цены импорта и экспорта", 2),
    (r"^Real Earnings", "Реальные заработки", 1),
    (r"^Metropolitan Area Employment", "Безработица по агломерациям", 1),
    (r"^State Employment and Unemployment", "Занятость по штатам", 1),
]
# Eurostat публикует и статьи, и обзоры, поэтому берём только эти показатели
EU_NAMES = [
    (r"\bflash\b.*\binflation|\binflation\b.*\bflash", "Инфляция HICP, предварительно", 3),
    (r"\binflation\b|\bHICP\b", "Инфляция HICP", 3),
    (r"\bGDP\b.*\b(flash|estimate|growth|employment)|\bflash\b.*\bGDP\b", "ВВП еврозоны", 3),
    (r"^(euro area )?unemployment( rate)?\b", "Безработица", 2),
    (r"\bindustrial production\b", "Промышленное производство", 2),
    (r"\bretail trade\b", "Розничная торговля", 2),
    (r"\bindustrial producer prices\b", "Цены производителей", 2),
    (r"\binternational trade in goods\b", "Внешняя торговля товарами", 2),
]
EU_SKIP = re.compile(r"overview|statistics explained|publication|webinar|region|article", re.I)

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
WEEKDAYS = "понедельник вторник среда четверг пятница суббота воскресенье".split()
HERE = Path(__file__).resolve().parent
STATE = HERE / "last_sent.txt"
TZ_ALIASES = {"US-Eastern": "America/New_York", "US/Eastern": "America/New_York"}


# ---------- Загрузка ----------
def fetch(url):
    repo = os.getenv("GITHUB_REPOSITORY")
    contact = f" (+https://github.com/{repo})" if repo else ""
    for attempt in range(3):
        try:
            r = requests.get(url, headers={"User-Agent": "daily-briefing-bot/1.0" + contact}, timeout=40)
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            status = getattr(e.response, "status_code", None)
            # Отказ сайта (403 и т. п.) принимаем как есть, повторяем только сбои
            if attempt == 2 or (status and status < 500):
                raise
            time.sleep(5 * (attempt + 1))


def parse_ics(raw):
    """Список (день, время datetime или None, название)."""
    text = re.sub(r"\r?\n[ \t]", "", raw.decode("utf-8-sig", "replace"))
    if "BEGIN:VCALENDAR" not in text:
        raise ValueError("ответ не похож на календарь")
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        start = re.search(r"^DTSTART([^:\r\n]*):(\S+)", block, re.M)
        name = re.search(r"^SUMMARY[^:\r\n]*:(.*)$", block, re.M)
        if not start or not name:
            continue
        params, val = start.groups()
        title = re.sub(r"\\([,;\\])", r"\1", name.group(1).replace("\\n", " ")).strip()
        try:
            if "T" not in val:
                out.append((datetime.strptime(val[:8], "%Y%m%d").date(), None, title))
                continue
            dt = datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
            tzid = re.search(r'TZID="?([^;":]+)', params)
            if val.endswith("Z"):
                zone = timezone.utc
            elif tzid:
                zone = ZoneInfo(TZ_ALIASES.get(tzid.group(1), tzid.group(1)))
            else:
                zone = TZ
            local = dt.replace(tzinfo=zone).astimezone(TZ)
            out.append((local.date(), local, title))
        except (ValueError, KeyError):
            continue
    return out


def load_bls():
    res = []
    for day, at, title in parse_ics(fetch(BLS)):
        ru, imp = next(((r, i) for p, r, i in US_NAMES if re.search(p, title, re.I)), (title, 1))
        res.append(dict(day=day, at=at, cur="USD", imp=imp, title=ru))
    return res


def load_eurostat():
    res = []
    for day, at, title in parse_ics(fetch(EUROSTAT)):
        if EU_SKIP.search(title):
            continue
        hit = next(((r, i) for p, r, i in EU_NAMES if re.search(p, title, re.I)), None)
        if hit:
            res.append(dict(day=day, at=at, cur="EUR", imp=hit[1], title=hit[0]))
    return res


def load_manual():
    path, res = HERE / "my_events.csv", []
    if not path.exists():
        return res
    with path.open(encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.DictReader(f), 2):
            try:
                day = date.fromisoformat(row["date"].strip())
                t = (row["time"] or "").strip()
                at = datetime.combine(day, datetime.strptime(t, "%H:%M").time(), TZ) if t else None
                imp = min(3, max(1, int(row["importance"] or 2)))
                res.append(dict(day=day, at=at, cur=row["currency"].strip().upper()[:3],
                                imp=imp, title=row["title"].strip()))
            except (ValueError, KeyError, AttributeError, TypeError) as e:
                print(f"my_events.csv, строка {n} пропущена: {e}")
    return res


def load_news(source, url, now):
    # В понедельник захватываем и выходные
    since = now - timedelta(hours=72 if now.weekday() == 0 else 24)
    res = []
    for item in ET.fromstring(fetch(url).strip()).iter("item"):
        title = html.unescape(" ".join((item.findtext("title") or "").split()))
        stamp = item.findtext("pubDate")
        if not title or not stamp:
            continue
        at = parsedate_to_datetime(stamp)
        at = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(TZ)
        if since <= at <= now:
            res.append(dict(at=at, src=source, title=title, link=(item.findtext("link") or "").strip()))
    return res


def collect(now):
    events, news, failed = load_manual(), [], []
    jobs = [("BLS", load_bls, events), ("Eurostat", load_eurostat, events)]
    jobs += [(s, lambda s=s, u=u: load_news(s, u, now), news) for s, u in NEWS]
    for name, fn, target in jobs:
        try:
            got = fn()
            target += got
            print(f"{name}: {len(got)}")
        except Exception as e:
            print(f"{name}: ошибка: {e}")
            failed.append(name)
    if len(failed) == len(jobs):
        sys.exit("Ни один источник не ответил, пост не публикую.")

    uniq = {(e["day"], e["cur"], e["title"]): e for e in events}.values()
    order = lambda e: (e["day"], e["at"] is None, e["at"] or now)
    top = lambda items, n: sorted(sorted(items, key=lambda e: (-e["imp"], order(e)))[:n], key=order)
    today = now.date()
    return dict(
        today=top([e for e in uniq if e["day"] == today], MAX_TODAY),
        ahead=top([e for e in uniq if today < e["day"] <= today + timedelta(DAYS_AHEAD)], MAX_AHEAD),
        news=sorted(news, key=lambda n: n["at"], reverse=True)[:MAX_NEWS],
        failed=failed)


# ---------- Картинка ----------
W, M = 1080, 48
BG, INK, MUTED, LINE, HEAD = "#ffffff", "#17212f", "#66717f", "#e3e7ec", "#1d3557"
DOT = {3: "#d62828", 2: "#f08c00", 1: "#b6bec8"}


def font(size, bold=False):
    return ImageFont.truetype(str(HERE / "fonts" / f"DejaVuSans{'-Bold' if bold else ''}.ttf"), size)


def wrap(text, f, width, limit=2):
    lines, cur = [], ""
    for word in text.split():
        if cur and f.getlength(cur + " " + word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word).strip()
    lines.append(cur)
    cut = len(lines) > limit
    lines = lines[:limit]
    if cut or f.getlength(lines[-1]) > width:
        while lines[-1] and f.getlength(lines[-1] + "…") > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines


def render(data, now, path):
    body, bold = font(27), font(27, True)
    im = Image.new("RGB", (W, 4000), BG)
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, W, 150), fill=HEAD)
    d.text((M, 34), TITLE, font=font(42, True), fill="white")
    d.text((M, 94), f"{WEEKDAYS[now.weekday()]}, {now.day} {MONTHS[now.month - 1]} {now.year}",
           font=font(26), fill="#cfd9e6")
    y = 180

    def section(name):
        nonlocal y
        d.text((M, y), name, font=font(30, True), fill=HEAD)
        y += 52

    def row(left, tag, text, imp=None):
        nonlocal y
        lines = wrap(text, body, W - M - 370)
        d.text((M, y), left, font=body, fill=MUTED)
        if imp:
            d.ellipse((222, y + 8, 240, y + 26), fill=DOT[imp])
        d.text((262, y), tag, font=bold, fill=INK)
        for ln in lines:
            d.text((370, y), ln, font=body, fill=INK)
            y += 36
        y += 12
        d.line((M, y, W - M, y), fill=LINE, width=2)
        y += 14

    def empty(text):
        nonlocal y
        d.text((M, y), text, font=body, fill=MUTED)
        y += 50

    section("Сегодня")
    for e in data["today"]:
        row(e["at"].strftime("%H:%M") if e["at"] else "днём", e["cur"], e["title"], e["imp"])
    if not data["today"]:
        empty("Важных публикаций в календаре нет")
    y += 18
    if data["ahead"]:
        section("Впереди")
        for e in data["ahead"]:
            row(e["day"].strftime("%d.%m") + (e["at"].strftime(" %H:%M") if e["at"] else ""),
                e["cur"], e["title"], e["imp"])
        y += 18
    if data["news"]:
        section("Новости центробанков")
        for n in data["news"]:
            row(n["at"].strftime("%d.%m %H:%M"), n["src"], n["title"])
        y += 18

    small = font(20)
    x = M
    for imp, name in ((3, "высокая"), (2, "средняя"), (1, "низкая важность")):
        d.ellipse((x, y + 5, x + 14, y + 19), fill=DOT[imp])
        d.text((x + 22, y), name, font=small, fill=MUTED)
        x += 50 + int(small.getlength(name))
    y += 32
    d.text((M, y), f"Время: {TZ_LABEL}. Источники: BLS, Eurostat, ФРС, ЕЦБ. Перевод и отбор наши.",
           font=small, fill=MUTED)
    y += 30
    if data["failed"]:
        d.text((M, y), "Сегодня не ответили: " + ", ".join(data["failed"]), font=small, fill="#b02a2a")
        y += 30
    im.crop((0, 0, W, y + 24)).save(path)


# ---------- Telegram ----------
def caption(data, now):
    text = f"<b>{html.escape(TITLE)}, {now.day} {MONTHS[now.month - 1]}</b>"
    size = len(text)  # лимит Telegram: 1024 видимых символа
    for n in data["news"]:
        if not n["link"].startswith("https://"):
            continue
        size += len(n["src"]) + len(n["title"]) + 5
        if size > 950:
            break
        text += (f'\n\n{n["src"]}: <a href="{html.escape(n["link"], quote=True)}">'
                 f'{html.escape(n["title"])}</a>')
    return text


def send(path, text):
    token, chat = os.getenv("BOT_TOKEN", "").strip(), os.getenv("CHANNEL_ID", "").strip()
    if not token or not chat:
        sys.exit("Не заданы секреты BOT_TOKEN и CHANNEL_ID.")
    markup = {"inline_keyboard": [[{"text": BUTTON[0], "url": BUTTON[1]}]]}
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", timeout=60,
                              data=dict(chat_id=chat, caption=text, parse_mode="HTML",
                                        reply_markup=json.dumps(markup)),
                              files={"photo": ("briefing.png", f, "image/png")})
        answer = r.json()
    except (requests.RequestException, ValueError) as e:
        # Текст ошибки может содержать адрес с токеном, поэтому печатаем только тип
        sys.exit(f"Telegram не ответил: {type(e).__name__}")
    if not answer.get("ok"):
        sys.exit(f"Telegram отказал: {answer.get('description')}")


def wait_for_post_time():
    """GitHub запускает нас заранее, здесь ждём точного времени поста."""
    now = datetime.now(TZ)
    target = datetime.combine(now.date(), datetime.strptime(POST_AT, "%H:%M").time(), TZ)
    pause = (target - now).total_seconds()
    if 0 < pause <= 3600:
        print(f"Жду {POST_AT}, осталось {pause / 60:.0f} мин.", flush=True)
        time.sleep(pause)


def main():
    now = datetime.now(TZ)
    today = now.date().isoformat()
    preview = "--preview" in sys.argv
    if not preview and not os.getenv("FORCE") and STATE.exists() and STATE.read_text().strip() == today:
        print("Сегодня уже опубликовано.")
        return
    if not preview and not os.getenv("FORCE"):
        wait_for_post_time()
        now = datetime.now(TZ)
    data = collect(now)
    path = HERE / "preview.png"
    render(data, now, path)
    if preview:
        print("Готово: preview.png")
        return
    send(path, caption(data, now))
    STATE.write_text(today + "\n")
    print("Опубликовано.")


if __name__ == "__main__":
    main()
