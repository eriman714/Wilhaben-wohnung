#!/usr/bin/env python3
"""willhaben-rent-watcher: стежить за willhaben.at/immobilien і шле в Telegram
нові квартири на оренду у Відні, 22-й район (Donaustadt):
ціна до MAX_PRICE євро, площа від MIN_AREA м²."""
import html as htmllib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

STATE_FILE = os.environ.get("STATE_FILE", "state.json")
BASE = "https://www.willhaben.at"
DEFAULT_URL = (
    BASE + "/iad/immobilien/mietwohnungen/mietwohnung-angebote"
    "?areaId=900&PRICE_TO=800&ESTATE_SIZE%2FLIVING_AREA_FROM=50&sort=1&rows=200"
)
VIENNA_TZ = ZoneInfo("Europe/Vienna")
MODE = "rent"


def env(name, default):
    v = os.environ.get(name, "")
    return v.strip() if v.strip() else default


TOKEN = env("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = env("TELEGRAM_CHAT_ID", "")
WATCH_URLS = [u.strip() for u in env("WATCH_URLS", DEFAULT_URL).split(",") if u.strip()]
ERROR_ALERT_AFTER = int(env("ERROR_ALERT_AFTER", "3"))
LOOP_SECONDS = int(env("LOOP_SECONDS", "0"))
NOTIFY_EXISTING = env("NOTIFY_EXISTING_ON_FIRST_RUN", "0") == "1"
MAX_PRICE = float(env("MAX_PRICE", "800"))
MIN_AREA = float(env("MIN_AREA", "50"))
POSTCODES = [p.strip() for p in env("POSTCODES", "1220").split("|") if p.strip()]
DISTRICT_WORDS = [w.strip().lower() for w in env(
    "DISTRICT_WORDS", "donaustadt|1220").split("|") if w.strip()]
PAGE_MARKERS = [m.lower() for m in env(
    "PAGE_MARKERS", "willhaben|__next_data__").split("|")]

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
}


def log(*a):
    print(datetime.now(VIENNA_TZ).strftime("%H:%M:%S"), *a, flush=True)


# ---------- стан ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        return {}
    if st.get("mode") != MODE:  # старий стан від іншого бота -> починаємо з нуля
        return {}
    return st


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False)


# ---------- Telegram ----------
def tg(text):
    if not TOKEN or not CHAT_ID:
        log("[TG не налаштовано]", text.replace("\n", " | "))
        return False
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": "false"}
    for _ in range(3):
        try:
            r = requests.post(url, data=payload, timeout=20)
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                wait = 5
                try:
                    wait = r.json().get("parameters", {}).get("retry_after", 5)
                except Exception:
                    pass
                log(f"Telegram 429, чекаю {wait} с...")
                time.sleep(wait + 1)
                continue
            log("Telegram помилка:", r.status_code, r.text[:200])
            return False
        except Exception as e:
            log("Telegram виняток:", e)
            time.sleep(2)
    return False


# ---------- парсинг ----------
def _find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], list):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def _attr(ad, *names):
    for a in (ad.get("attributes") or {}).get("attribute", []) or []:
        if a.get("name") in names:
            vals = a.get("values") or []
            if vals:
                return str(vals[0])
    return ""


def to_num(s):
    """'1.234,50' / '750' / '55.5 m²' -> float або None."""
    if not s:
        return None
    s = str(s).replace("\xa0", " ")
    m = re.search(r"\d[\d.,]*", s)
    if not m:
        return None
    t = m.group(0)
    if "," in t and "." in t:
        t = t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    elif t.count(".") > 1:
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def parse_next_data(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    ads = _find_key(data, "advertSummary")
    if ads is None:
        return []
    out = []
    for ad in ads:
        ad_id = str(ad.get("id") or "")
        if not ad_id:
            continue
        seo = _attr(ad, "SEO_URL")
        url = f"{BASE}/iad/{seo}" if seo else f"{BASE}/iad/object?adId={ad_id}"
        out.append({
            "id": ad_id,
            "title": (ad.get("description") or "").strip(),
            "url": url,
            "price": to_num(_attr(ad, "PRICE", "RENT/PER_MONTH_LETTINGS")),
            "price_text": _attr(ad, "PRICE_FOR_DISPLAY"),
            "area": to_num(_attr(ad, "ESTATE_SIZE/LIVING_AREA", "LIVING_AREA", "ESTATE_SIZE")),
            "rooms": _attr(ad, "NUMBER_OF_ROOMS"),
            "postcode": _attr(ad, "POSTCODE"),
            "location": _attr(ad, "LOCATION"),
            "address": _attr(ad, "ADDRESS"),
            "published": _attr(ad, "PUBLISHED_String"),
        })
    return out


def parse_links(page):
    """Запасний варіант: лише посилання (без ціни/площі)."""
    out, seen = [], set()
    for m in re.finditer(r'/iad/immobilien/d/([a-z0-9\-äöüß]+?)-(\d{6,})', page):
        slug, ad_id = m.group(1), m.group(2)
        if ad_id in seen:
            continue
        seen.add(ad_id)
        out.append({
            "id": ad_id, "title": slug.replace("-", " "),
            "url": f"{BASE}/iad/immobilien/d/{slug}-{ad_id}",
            "price": None, "price_text": "", "area": None, "rooms": "",
            "postcode": "", "location": "", "address": "", "published": "",
        })
    return out


# ---------- фільтри ----------
def in_donaustadt(ad):
    if ad["postcode"]:
        return ad["postcode"] in POSTCODES
    text = f"{ad['location']} {ad['address']} {ad['title']}".lower()
    return any(w in text for w in DISTRICT_WORDS)


def matches(ad):
    if not in_donaustadt(ad):
        return False
    if ad["price"] is None or ad["price"] > MAX_PRICE:
        return False
    if ad["area"] is not None and ad["area"] < MIN_AREA:
        return False
    return True


def fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
    except Exception as e:
        return None, f"запит не вдався: {e}"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    page = r.text
    low = page.lower()
    if "just a moment" in low and "cloudflare" in low:
        return None, "Cloudflare-челендж"
    if not any(m in low for m in PAGE_MARKERS):
        return None, "немає маркерів сторінки"
    try:
        ads = parse_next_data(page)
    except Exception as e:
        log("JSON не розібрався:", e)
        ads = None
    if ads is None:
        ads = parse_links(page)
    return ads, None


def format_ad(ad):
    lines = ["🏠 <b>Нова квартира!</b>", f"📦 {htmllib.escape(ad['title'] or 'Без назви')}"]
    price = ad["price_text"] or (f"€ {ad['price']:.0f}" if ad["price"] else "")
    if price:
        lines.append(f"💶 {htmllib.escape(price)}")
    if ad["area"]:
        lines.append(f"📐 {ad['area']:.0f} м²")
    else:
        lines.append("📐 площа не вказана, перевір вручну")
    if ad["rooms"]:
        lines.append(f"🚪 кімнат: {htmllib.escape(ad['rooms'])}")
    place = " ".join(x for x in (ad["postcode"], ad["location"], ad["address"]) if x)
    if place:
        lines.append(f"📍 {htmllib.escape(place)}")
    if ad["published"]:
        lines.append(f"🕒 {htmllib.escape(ad['published'])}")
    lines.append(f'🔗 <a href="{htmllib.escape(ad["url"])}">Відкрити оголошення</a>')
    return "\n".join(lines)


# ---------- один прогін ----------
def run_once(is_initial_cycle=False):
    st = load_state()
    first_run = not st or is_initial_cycle
    seen = set(st.get("seen", []))
    fails = st.get("fails", {})
    broken = st.get("broken", {})
    to_notify = []

    for url in WATCH_URLS:
        ads, err = fetch(url)
        if err:
            fails[url] = fails.get(url, 0) + 1
            log("ПОМИЛКА", url, err, f"(поспіль: {fails[url]})")
            if fails[url] >= ERROR_ALERT_AFTER and not broken.get(url):
                broken[url] = True
                tg(f"⚠️ <b>Не можу перевірити сторінку</b>\n{htmllib.escape(url)}\n"
                   f"Причина: {htmllib.escape(err)}")
            continue
        if broken.get(url):
            broken[url] = False
            tg(f"✅ <b>Автомат знову працює</b>\n{htmllib.escape(url)}")
        fails[url] = 0

        good = [a for a in ads if matches(a)]
        log(f"Всього: {len(ads)} | Підходять (1220, до {MAX_PRICE:.0f}€, від {MIN_AREA:.0f} м²): {len(good)}")
        for a in good:
            if a["id"] not in seen:
                seen.add(a["id"])
                to_notify.append(a)

    if first_run and not NOTIFY_EXISTING:
        log(f"Старт: {len(to_notify)} поточних оголошень зафіксовано, чекаю нові...")
        to_notify = []
    else:
        log(f"Нових до відправки: {len(to_notify)}")

    for ad in to_notify:
        tg(format_ad(ad))
        time.sleep(0.45)

    save_state({"mode": MODE, "seen": list(seen)[-3000:], "fails": fails,
                "broken": broken, "updated": datetime.now(timezone.utc).isoformat()})


def main():
    if LOOP_SECONDS > 0:
        first = True
        while True:
            try:
                run_once(is_initial_cycle=first)
            except Exception as e:
                log("Збій прогону:", e)
            first = False
            log(f"Наступна перевірка через {LOOP_SECONDS} с...")
            time.sleep(LOOP_SECONDS)
    else:
        run_once()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("Збій прогону:", e)
        sys.exit(1)
