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
from datetime import date, datetime, timedelta, timezone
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
MAX_TODAY, MAX_AHEAD = 15, 6
MIN_IMPORTANCE = 2  # 3 = красные, 2 = оранжевые, 1 = все
BUTTON = ("Календарь Forex Factory", "https://www.forexfactory.com/calendar")

EUROSTAT = "https://ec.europa.eu/eurostat/o/calendars/eventsIcal?theme=0&category=0"
ONS = "https://www.ons.gov.uk/calendar/releasecalendar"

# (шаблон в названии, русское название, важность 3/2/1)
EU_NAMES = [
    (r"^flash estimate inflation", "Инфляция HICP, предварительно", 3),
    (r"^inflation \(HICP\)", "Инфляция HICP", 2),
    (r"\bGDP\b", "ВВП еврозоны", 2),
]
UK_NAMES = [
    (r"^Consumer price inflation, UK: \w+ \d{4}$", "Инфляция CPI", 3),
    (r"^UK Labour Market:? \w+ \d{4}$", "Занятость и зарплаты", 3),
    (r"^GDP (monthly|first quarterly) estimate, UK: (?!.*time series)", "ВВП", 3),
    (r"^Retail Sales\W+Great Britain\W+\w+ \d{4}$", "Розничные продажи", 2),
]

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
WEEKDAYS = "понедельник вторник среда четверг пятница суббота воскресенье".split()
HERE = Path(__file__).resolve().parent
STATE = HERE / "last_sent.txt"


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
    """Список (день, время datetime или None, название, весь текст события)."""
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
                out.append((datetime.strptime(val[:8], "%Y%m%d").date(), None, title, block))
                continue
            dt = datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
            tzid = re.search(r'TZID="?([^;":]+)', params)
            if val.endswith("Z"):
                zone = timezone.utc
            elif tzid:
                zone = ZoneInfo(tzid.group(1))
            else:
                zone = TZ
            local = dt.replace(tzinfo=zone).astimezone(TZ)
            out.append((local.date(), local, title, block))
        except (ValueError, KeyError):
            continue
    return out


def match(events, names, cur):
    res = []
    for day, at, title, _ in events:
        hit = next(((ru, imp) for p, ru, imp in names if re.search(p, title, re.I)), None)
        if hit:
            res.append(dict(day=day, at=at, cur=cur, imp=hit[1], title=hit[0]))
    return res


def load_eurostat():
    # В календаре есть и статьи, и обзоры; нужны только евроиндикаторы
    events = [e for e in parse_ics(fetch(EUROSTAT)) if "Euro indicators release" in e[3]]
    return match(events, EU_NAMES, "EUR")


def load_ons():
    events = [e for e in parse_ics(fetch(ONS)) if not re.search(r"STATUS:(Cancel|Postpon)", e[3], re.I)]
    return match(events, UK_NAMES, "GBP")


def load_csv(name):
    """События из файла. Время в поясе из колонки timezone, без неё в TZ."""
    path, res = HERE / name, []
    if not path.exists():
        return res
    with path.open(encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.DictReader(f), 2):
            try:
                day = date.fromisoformat(row["date"].strip())
                t = (row["time"] or "").strip()
                zone = ZoneInfo((row.get("timezone") or "").strip() or str(TZ))
                at = datetime.combine(day, datetime.strptime(t, "%H:%M").time(), zone).astimezone(TZ) if t else None
                imp = min(3, max(1, int(row["importance"] or 2)))
                res.append(dict(day=at.date() if at else day, at=at, cur=row["currency"].strip().upper()[:3],
                                imp=imp, title=row["title"].strip()))
            except (ValueError, KeyError, AttributeError, TypeError) as e:  # ошибка в строке
                print(f"{name}, строка {n} пропущена: {e}")
    return res


def collect(now):
    today = now.date()
    fixed = [e for p in sorted(HERE.glob("schedule_*.csv")) for e in load_csv(p.name)]
    if not fixed or max(e["day"] for e in fixed) < today + timedelta(14):
        print("Пора добавить расписание на новый год: schedule_ГОД.csv")
    events, failed = load_csv("my_events.csv") + fixed, []
    for name, fn in (("Eurostat", load_eurostat), ("ONS", load_ons)):
        try:
            got = fn()
            events += got
            print(f"{name}: {len(got)}")
        except Exception as e:
            print(f"{name}: ошибка: {e}")
            failed.append(name)

    events = [e for e in events if e["imp"] >= MIN_IMPORTANCE]
    uniq = {(e["day"], e["cur"], e["title"]): e for e in events}.values()
    order = lambda e: (e["day"], e["at"] is None, e["at"] or now, -e["imp"], e["cur"])
    top = lambda items, n: sorted(sorted(items, key=lambda e: (-e["imp"], order(e)))[:n], key=order)
    return dict(
        today=top([e for e in uniq if e["day"] == today], MAX_TODAY),
        ahead=sorted([e for e in uniq if today < e["day"] <= today + timedelta(DAYS_AHEAD)], key=order)[:MAX_AHEAD],
        failed=failed)


# ---------- Картинка ----------
W, M = 1080, 48
BG, INK, MUTED, LINE, HEAD = "#ffffff", "#17212f", "#66717f", "#e3e7ec", "#1d3557"
DOT = {3: "#d62828", 2: "#f08c00", 1: "#b6bec8"}


def font(size, bold=False):
    name = f"DejaVuSans{'-Bold' if bold else ''}.ttf"
    path = HERE / "fonts" / name
    return ImageFont.truetype(str(path if path.exists() else HERE / name), size)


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
        row(e["at"].strftime("%H:%M") if e["at"] else "—", e["cur"], e["title"], e["imp"])
    if not data["today"]:
        empty("Важных событий нет")
    y += 18
    if data["ahead"]:
        section("Впереди")
        for e in data["ahead"]:
            row(e["day"].strftime("%d.%m") + (e["at"].strftime(" %H:%M") if e["at"] else ""),
                e["cur"], e["title"], e["imp"])
        y += 18
    small = font(20)
    x = M
    for imp, name in ((3, "высокая важность"), (2, "средняя"), (1, "низкая")):
        if imp < MIN_IMPORTANCE:
            continue
        d.ellipse((x, y + 5, x + 14, y + 19), fill=DOT[imp])
        d.text((x + 22, y), name, font=small, fill=MUTED)
        x += 50 + int(small.getlength(name))
    y += 32
    d.text((M, y), f"Время: {TZ_LABEL}. Данные: календари статслужб и центробанков. Перевод и отбор наши.",
           font=small, fill=MUTED)
    y += 30
    if data["failed"]:
        d.text((M, y), "Сегодня не ответили: " + ", ".join(data["failed"]), font=small, fill="#b02a2a")
        y += 30
    im.crop((0, 0, W, y + 24)).save(path)


# ---------- Telegram ----------
def caption(now):
    return f"<b>{html.escape(TITLE)}, {now.day} {MONTHS[now.month - 1]}</b>"


def check_secrets():
    missing = [n for n in ("BOT_TOKEN", "CHANNEL_ID") if not os.getenv(n, "").strip()]
    if missing:
        sys.exit("Не задан секрет: " + ", ".join(missing))


def send(path, text):
    token, chat = os.environ["BOT_TOKEN"].strip(), os.environ["CHANNEL_ID"].strip()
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
    if not preview:
        check_secrets()
    if not preview and not os.getenv("FORCE"):
        wait_for_post_time()
        now = datetime.now(TZ)
    data = collect(now)
    path = HERE / "preview.png"
    render(data, now, path)
    if preview:
        print("Готово: preview.png")
        return
    send(path, caption(now))
    STATE.write_text(today + "\n")
    print("Опубликовано.")


if __name__ == "__main__":
    main()
