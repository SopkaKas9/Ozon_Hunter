"""
Ozon Review-Points Hunter v5.2
Прод-версия мониторинга Ozon по товарам с баллами за отзыв.

Что нового:
- Поиск по времени на категорию, а не по числу страниц
- Максимальная цена товара
- Расчёт профита: profit = review_points / price * 100
- Случайный порядок категорий в каждом цикле
- Пауза между категориями с учётом Telegram-отправки
- Бесконечный мониторинг по циклам
- Дедупликация Telegram-уведомлений между циклами
- Детекция протухшего cookie
- Ранний выход из категории после N пустых страниц подряд
- Итоговый отчёт после полного цикла
- Уведомление о старте каждого нового цикла
- Конфигурация через .env (секреты вне кода)
"""

import json
import logging
import random
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv не установлен — используем переменные окружения напрямую

import os
import httpx

# ═══════════════════════════════════════════════════════════════════
# НАСТРОЙКИ
# ═══════════════════════════════════════════════════════════════════
def _env_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (ValueError, TypeError):
        return default

def _env_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except (ValueError, TypeError):
        return default

def _env_bool(key: str, default: bool) -> bool:
    val = os.environ.get(key, "").strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")

def _load_tg_recipients() -> list[dict]:
    """Загружает получателей Telegram из TG_1_*, TG_2_*, ... переменных окружения."""
    recipients = []
    i = 1
    while True:
        token   = os.environ.get(f"TG_{i}_TOKEN", "").strip()
        chat_id = os.environ.get(f"TG_{i}_CHAT_ID", "").strip()
        if not token and not chat_id:
            break
        recipients.append({
            "label":            os.environ.get(f"TG_{i}_LABEL",      f"Получатель #{i}"),
            "token":            token,
            "chat_id":          chat_id,
            "min_points":       _env_int(  f"TG_{i}_MIN_POINTS", 100),
            "min_profit":       _env_float(f"TG_{i}_MIN_PROFIT",  0.0),
            "max_price":        _env_int(  f"TG_{i}_MAX_PRICE",   999_999),
            "send_cycle_summary": _env_bool(f"TG_{i}_SEND_SUMMARY", True),
        })
        i += 1
    return recipients

def build_config() -> dict:
    return {
        "min_points":                _env_int(  "MIN_POINTS",                100),
        "min_profit":                _env_float("MIN_PROFIT",                 0.0),
        "max_price":                 _env_int(  "MAX_PRICE",                 5000),
        "category_search_seconds":   _env_int(  "CATEGORY_SEARCH_SECONDS",   180),
        "delay_min":                 _env_float("DELAY_MIN",                  1.2),
        "delay_max":                 _env_float("DELAY_MAX",                  3.5),
        "category_pause_min":        _env_int(  "CATEGORY_PAUSE_MIN",         15),
        "category_pause_max":        _env_int(  "CATEGORY_PAUSE_MAX",         40),
        "cycle_pause_min":           _env_int(  "CYCLE_PAUSE_MIN",          7200),
        "cycle_pause_max":           _env_int(  "CYCLE_PAUSE_MAX",         14400),
        "empty_pages_stop":          _env_int(  "EMPTY_PAGES_STOP",            3),
        "notification_dedup_hours":  _env_int(  "NOTIFICATION_DEDUP_HOURS",   24),
        "cookie_suspect_categories": _env_int(  "COOKIE_SUSPECT_CATEGORIES",   2),
        "cookie_string":             os.environ.get("OZON_COOKIE", "").strip(),
        "cookie_file":               os.environ.get("COOKIE_FILE", "ozon_cookies.json"),
        "output_sqlite":             os.environ.get("OUTPUT_SQLITE", "ozon_review_points.db"),
        "tg_recipients":             _load_tg_recipients(),
    }

CONFIG = build_config()


CATEGORIES = [
    ("odezhda-obuv-i-aksessuary-7500", "Одежда, обувь и аксессуары"),
    ("obuv-17777", "Обувь"),
    ("dom-i-sad-14500", "Дом и сад"),
    ("detskie-tovary-7000", "Детские товары"),
    ("bytovaya-tehnika-10500", "Бытовая техника"),
    ("sport-i-otdyh-11000", "Спорт и отдых"),
    ("stroitelstvo-i-remont-9700", "Строительство и ремонт"),
    ("produkty-pitaniya-9200", "Продукты питания"),
    ("apteka-6000", "Аптека"),
    ("elektronika-15500", "Электроника"),
    ("tovary-dlya-zhivotnyh-12300", "Товары для животных"),
    ("knigi-16500", "Книги"),
    ("ohota-rybalka-turizm-33332", "Охота, рыбалка, туризм"),
    ("avtotovary-8500", "Автотовары"),
    ("mebel-15000", "Мебель"),
    ("hobbi-i-tvorchestvo-13500", "Хобби и творчество"),
    ("yuvelirnye-ukrasheniya-50001", "Ювелирные украшения"),
    ("aksessuary-7697", "Аксессуары"),
    ("igry-i-soft-13300", "Игры и софт"),
    ("kantselyarskie-tovary-18000", "Канцелярские товары"),
]

API_ENDPOINT = "https://www.ozon.ru/api/entrypoint-api.bx/page/json/v2"
BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
    "Referer": "https://www.ozon.ru/",
    "x-o3-app-name": "ozonweb",
    "x-o3-app-version": "6.0.0",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("ozon")


class CookieExpiredError(RuntimeError):
    pass


@dataclass
class Product:
    sku: Optional[int] = None
    name: Optional[str] = None
    price: Optional[int] = None
    original_price: Optional[int] = None
    discount: Optional[int] = None
    review_points: Optional[int] = None
    profit: Optional[float] = None
    carrots: Optional[str] = None
    rating: Optional[str] = None
    reviews: Optional[int] = None
    category: Optional[str] = None
    url: Optional[str] = None
    found_at: str = field(default_factory=lambda: datetime.now().isoformat())


def _clean_int(text: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else None


def load_cookie_header() -> str:
    manual = CONFIG.get("cookie_string", "").strip()
    if manual:
        log.info(f"Cookie: ручной режим ({manual.count('=')} параметров)")
        return manual

    cookie_file = Path(CONFIG["cookie_file"])
    if not cookie_file.exists():
        raise CookieExpiredError(
            "Cookie не заданы. Вставь строку в CONFIG['cookie_string'] "
            "или положи JSON-файл в ozon_cookies.json"
        )

    with open(cookie_file, encoding="utf-8") as f:
        cookies = json.load(f)
    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
    log.info(f"Cookie: из файла {cookie_file} ({len(cookies)} шт.)")
    return cookie_str


def build_category_url(slug: str, page: int) -> str:
    return (
        f"https://www.ozon.ru/category/{slug}/"
        f"?haspointsfromreviews=t&sorting=rating&page={page}"
    )


def extract_product(item: dict, category_name: str) -> Optional[Product]:
    p = Product(category=category_name)
    p.sku = item.get("sku")

    raw_link = item.get("action", {}).get("link", "")
    p.url = "https://www.ozon.ru" + raw_link.split("?")[0] if raw_link else None

    for state in item.get("mainState", []):
        stype = state.get("type")

        if stype == "textAtom" and state.get("id") == "name":
            p.name = state.get("textAtom", {}).get("text")

        if stype == "priceV2":
            pv2 = state.get("priceV2", {})
            p.discount = pv2.get("discount")
            for entry in pv2.get("price", []):
                val = _clean_int(entry.get("text", ""))
                style = entry.get("textStyle", "")
                if style == "PRICE":
                    p.price = val
                elif style == "ORIGINAL_PRICE":
                    p.original_price = val

        if stype == "labelList":
            for label in state.get("labelList", {}).get("items", []):
                aid = label.get("testInfo", {}).get("automatizationId", "")
                if aid == "tile-list-rating":
                    p.rating = label.get("title", "").strip()
                elif aid == "tile-list-comments":
                    p.reviews = _clean_int(label.get("title", ""))

    tile_image = item.get("tileImage", {})
    for badge_key in ("leftBottomBadgeV2", "rightBottomBadgeV2"):
        badge = tile_image.get(badge_key, {})
        aid = badge.get("common", {}).get("testInfo", {}).get("automatizationId", "")
        if aid == "badge-reviewPayout":
            p.review_points = _clean_int(badge.get("text", ""))
        elif aid == "badge-carrotsPayout":
            p.carrots = badge.get("text", "")

    if p.price and p.price > 0 and p.review_points:
        p.profit = round(p.review_points / p.price * 100, 2)

    return p if p.sku else None


def parse_response(response_json: dict, category_name: str) -> list[Product]:
    products = []
    for key, raw in response_json.get("widgetStates", {}).items():
        if "tileGridDesktop" not in key:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        for item in data.get("items", []):
            prod = extract_product(item, category_name)
            if prod:
                products.append(prod)
    return products


def fetch_page(client: httpx.Client, slug: str, page: int, retries: int = 3) -> Optional[dict]:
    params = {"url": build_category_url(slug, page)}
    last_status = None
    for attempt in range(1, retries + 1):
        try:
            resp = client.get(API_ENDPOINT, params=params, timeout=20)
            last_status = resp.status_code
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (401, 403):
                raise CookieExpiredError(f"Ozon вернул HTTP {resp.status_code}: cookie, вероятно, протухли")
            log.warning(f"HTTP {resp.status_code}, попытка {attempt}/{retries}")
        except CookieExpiredError:
            raise
        except Exception as e:
            log.warning(f"Ошибка: {e}, попытка {attempt}/{retries}")
        time.sleep(2 ** attempt)

    if last_status in (401, 403):
        raise CookieExpiredError(f"Ozon вернул HTTP {last_status}: cookie, вероятно, протухли")
    return None


def init_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            sku            INTEGER PRIMARY KEY,
            name           TEXT,
            price          INTEGER,
            original_price INTEGER,
            discount       INTEGER,
            review_points  INTEGER,
            profit         REAL,
            carrots        TEXT,
            rating         TEXT,
            reviews        INTEGER,
            category       TEXT,
            url            TEXT,
            found_at       TEXT,
            updated_at     TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at    TEXT,
            finished_at   TEXT,
            total_found   INTEGER,
            total_new     INTEGER,
            cycle_seconds REAL,
            status        TEXT,
            note          TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            recipient_label TEXT,
            sku             INTEGER,
            sent_at         TEXT
        )
    """)
    conn.commit()
    return conn


def upsert_products(conn: sqlite3.Connection, products: list[Product]) -> int:
    if not products:
        return 0

    now = datetime.now().isoformat()
    new_count = 0
    for p in products:
        exists = conn.execute("SELECT 1 FROM products WHERE sku = ?", (p.sku,)).fetchone()
        if not exists:
            new_count += 1
        conn.execute(
            """
            INSERT INTO products (
                sku, name, price, original_price, discount, review_points,
                profit, carrots, rating, reviews, category, url, found_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sku) DO UPDATE SET
                name=excluded.name,
                price=excluded.price,
                original_price=excluded.original_price,
                discount=excluded.discount,
                review_points=excluded.review_points,
                profit=excluded.profit,
                carrots=excluded.carrots,
                rating=excluded.rating,
                reviews=excluded.reviews,
                category=excluded.category,
                url=excluded.url,
                updated_at=excluded.updated_at
            """,
            (
                p.sku, p.name, p.price, p.original_price, p.discount, p.review_points,
                p.profit, p.carrots, p.rating, p.reviews, p.category, p.url, p.found_at, now
            ),
        )
    conn.commit()
    return new_count


def was_recently_notified(conn: sqlite3.Connection, recipient_label: str, sku: int, hours: int) -> bool:
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat()
    row = conn.execute(
        "SELECT 1 FROM notifications WHERE recipient_label = ? AND sku = ? AND sent_at >= ? LIMIT 1",
        (recipient_label, sku, cutoff),
    ).fetchone()
    return bool(row)


def mark_notified(conn: sqlite3.Connection, recipient_label: str, sku: int):
    conn.execute(
        "INSERT INTO notifications (recipient_label, sku, sent_at) VALUES (?, ?, ?)",
        (recipient_label, sku, datetime.now().isoformat()),
    )
    conn.commit()


def _send_tg_message(token: str, chat_id: str, text: str):
    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": "true",
    }).encode()
    urllib.request.urlopen(
        urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
        ),
        timeout=15,
    )


def notify_cookie_problem(message: str):
    recipients = CONFIG.get("tg_recipients", [])
    for recipient in recipients:
        token = recipient.get("token", "").strip()
        chat_id = recipient.get("chat_id", "").strip()
        label = recipient.get("label", chat_id)
        if not token or not chat_id:
            continue
        try:
            _send_tg_message(token, chat_id, f"⚠️ *Cookie issue*\n{message}")
            log.info(f"Telegram [{label}]: отправлено уведомление о cookie")
            time.sleep(0.2)
        except Exception as e:
            log.warning(f"Telegram [{label}] cookie alert: {e}")


def tg_notify_category(conn: sqlite3.Connection, products: list[Product], category_name: str) -> float:
    recipients = CONFIG.get("tg_recipients", [])
    if not recipients or not products:
        return 0.0

    start = time.monotonic()
    dedup_hours = int(CONFIG.get("notification_dedup_hours", 24))

    for recipient in recipients:
        token = recipient.get("token", "").strip()
        chat_id = recipient.get("chat_id", "").strip()
        label = recipient.get("label", chat_id)
        min_pts = recipient.get("min_points", 0)
        min_pft = recipient.get("min_profit", 0.0)
        max_price = recipient.get("max_price", 10**9)

        if not token or not chat_id:
            continue

        candidate = [
            p for p in products
            if (p.review_points or 0) >= min_pts
            and (p.profit or 0.0) >= min_pft
            and (p.price or 10**9) <= max_price
        ]
        candidate.sort(key=lambda p: ((p.profit or 0.0), (p.review_points or 0)), reverse=True)

        fresh = [p for p in candidate if not was_recently_notified(conn, label, p.sku or 0, dedup_hours)]
        if not fresh:
            log.info(f"  Telegram [{label}]: нет новых товаров по порогу")
            continue

        try:
            _send_tg_message(token, chat_id, f"📂 *{category_name}* — новых товаров: {len(fresh)}")
            time.sleep(0.3)
        except Exception as e:
            log.warning(f"  Telegram [{label}] header: {e}")

        sent = 0
        for p in fresh:
            profit_str = f"{p.profit:.1f}%" if p.profit is not None else "—"
            msg = "\n".join([
                f"🟣 *{p.review_points} баллов*  📈 *{profit_str}*",
                f"📦 {p.name}",
                f"💰 {p.price} ₽" + (f"  ~~{p.original_price} ₽~~" if p.original_price else "") + (f"  (-{p.discount}%)" if p.discount else ""),
                f"⭐ {p.rating}  💬 {p.reviews} отз.",
                f"🔗 {p.url}",
            ])
            try:
                _send_tg_message(token, chat_id, msg)
                mark_notified(conn, label, p.sku or 0)
                sent += 1
            except Exception as e:
                log.warning(f"  Telegram [{label}] send: {e}")
            time.sleep(0.4)

        log.info(f"  Telegram [{label}]: отправлено {sent}/{len(fresh)} новых")

    return time.monotonic() - start


def tg_notify_cycle_summary(stats: dict):
    recipients = CONFIG.get("tg_recipients", [])
    if not recipients:
        return

    best = stats.get("best_product")
    best_line = "—"
    if best:
        best_line = f"{best.review_points} баллов / {best.profit or 0:.1f}% / {best.name[:40]}"

    text = "\n".join([
        "✅ *Цикл завершён*",
        f"⏱ Длительность: {stats.get('cycle_seconds', 0):.1f} сек",
        f"📚 Категорий: {stats.get('categories_done', 0)}",
        f"📦 Найдено всего: {stats.get('total_found', 0)}",
        f"🆕 Новых в БД: {stats.get('total_new', 0)}",
        f"🏆 Лучший: {best_line}",
        f"😴 Следующий цикл через: {stats.get('next_sleep', 0):.0f} сек",
    ])

    for recipient in recipients:
        if not recipient.get("send_cycle_summary", True):
            continue
        token = recipient.get("token", "").strip()
        chat_id = recipient.get("chat_id", "").strip()
        label = recipient.get("label", chat_id)
        if not token or not chat_id:
            continue
        try:
            _send_tg_message(token, chat_id, text)
            log.info(f"Telegram [{label}]: отправлена сводка цикла")
            time.sleep(0.2)
        except Exception as e:
            log.warning(f"Telegram [{label}] summary: {e}")


def apply_global_filters(products: list[Product]) -> list[Product]:
    min_points = CONFIG.get("min_points", 0)
    min_profit = CONFIG.get("min_profit", 0.0)
    max_price = CONFIG.get("max_price", 10**9)
    filtered = []
    for p in products:
        if (p.review_points or 0) < min_points:
            continue
        if (p.profit or 0.0) < min_profit:
            continue
        if (p.price or 10**9) > max_price:
            continue
        filtered.append(p)
    return filtered


def pause_between_categories(tg_elapsed: float):
    extra = random.uniform(CONFIG["category_pause_min"], CONFIG["category_pause_max"])
    remaining = max(0.0, extra - tg_elapsed)
    total = tg_elapsed + remaining
    log.info(f"  ⏸ Пауза между категориями: TG={tg_elapsed:.1f}с + простой={remaining:.1f}с = {total:.1f}с")
    if remaining > 0:
        time.sleep(remaining)


def search_category(client: httpx.Client, slug: str, name: str) -> tuple[list[Product], dict]:
    deadline = time.monotonic() + CONFIG["category_search_seconds"]
    page = 1
    consecutive_empty = 0
    found: list[Product] = []
    seen_skus = set()
    raw_tiles_total = 0

    log.info(f"\n{'═' * 60}")
    log.info(f"Категория: {name}")
    log.info(f"Поиск до {CONFIG['category_search_seconds']} сек")
    log.info(f"{'═' * 60}")

    while time.monotonic() < deadline:
        data = fetch_page(client, slug, page)
        if not data:
            log.warning(f"  Стр.{page}: нет ответа, пропуск")
            consecutive_empty += 1
        else:
            products = parse_response(data, name)
            raw_tiles_total += len(products)
            filtered = apply_global_filters(products)
            new_on_page = 0
            for p in filtered:
                if p.sku not in seen_skus:
                    seen_skus.add(p.sku)
                    found.append(p)
                    new_on_page += 1

            log.info(
                f"  Стр.{page:>2}: тайлов={len(products):>3}  "
                f"прошли глобальный фильтр: {len(filtered):>3}  "
                f"новых: {new_on_page:>3}"
            )

            if len(products) == 0:
                consecutive_empty += 1
            else:
                consecutive_empty = 0

        if consecutive_empty >= CONFIG["empty_pages_stop"]:
            log.info(f"  ↪ Ранний выход: {consecutive_empty} пустых страниц подряд")
            break

        time.sleep(random.uniform(CONFIG["delay_min"], CONFIG["delay_max"]))
        page += 1

    found.sort(key=lambda p: ((p.profit or 0.0), (p.review_points or 0)), reverse=True)
    stats = {
        "pages_scanned": page,
        "raw_tiles_total": raw_tiles_total,
        "found_count": len(found),
    }
    log.info(f"  → Итого по «{name}»: {len(found)} уникальных товаров")
    return found, stats



def tg_notify_cycle_start(cycle_num: int, categories_count: int, next_run: Optional[str] = None):
    """Отправляет всем получателям уведомление о начале нового цикла поиска."""
    recipients = CONFIG.get("tg_recipients", [])
    if not recipients:
        return

    lines = [
        f"🚀 *Цикл #{cycle_num} запущен*",
        f"📂 Категорий в очереди: {categories_count}",
        f"🔎 Фильтры: баллы ≥ {CONFIG['min_points']}  |  профит ≥ {CONFIG.get('min_profit', 0.0)}%  |  цена ≤ {CONFIG.get('max_price', '∞')} ₽",
        f"⏱ Время на категорию: {CONFIG['category_search_seconds']} сек",
        f"🕐 Старт: {datetime.now().strftime('%d.%m.%Y  %H:%M:%S')}",
    ]
    if next_run:
        lines.append(f"📅 Предыдущий цикл завершился: {next_run}")

    text = "\n".join(lines)

    for recipient in recipients:
        token   = recipient.get("token", "").strip()
        chat_id = recipient.get("chat_id", "").strip()
        label   = recipient.get("label", chat_id)
        if not token or not chat_id:
            continue
        try:
            _send_tg_message(token, chat_id, text)
            log.info(f"Telegram [{label}]: старт цикла #{cycle_num} отправлен")
            time.sleep(0.2)
        except Exception as e:
            log.warning(f"Telegram [{label}] cycle_start: {e}")

def run_cycle(conn: sqlite3.Connection) -> dict:
    cycle_started = datetime.now().isoformat()
    t0 = time.monotonic()
    cookie_str = load_cookie_header()
    headers = {**BASE_HEADERS, "Cookie": cookie_str}
    categories = CATEGORIES[:]
    random.shuffle(categories)

    cycle_products: list[Product] = []
    total_new = 0
    categories_done = 0
    suspicious_empty_categories = 0

    with httpx.Client(headers=headers, follow_redirects=True) as client:
        for idx, (slug, name) in enumerate(categories, 1):
            cat_products, cat_stats = search_category(client, slug, name)
            categories_done += 1

            if cat_stats["raw_tiles_total"] == 0:
                suspicious_empty_categories += 1
            else:
                suspicious_empty_categories = 0

            if suspicious_empty_categories >= CONFIG["cookie_suspect_categories"]:
                raise CookieExpiredError(
                    "Подряд несколько категорий вернули 0 тайлов на первых страницах. "
                    "Cookie, вероятно, устарели или Ozon режет доступ."
                )

            cycle_products.extend(cat_products)
            new_in_db = upsert_products(conn, cat_products)
            total_new += new_in_db
            log.info(f"  💾 Новых записей в БД по категории: {new_in_db}")

            tg_elapsed = tg_notify_category(conn, cat_products, name)
            if idx < len(categories):
                pause_between_categories(tg_elapsed)

    unique = {}
    for p in cycle_products:
        unique[p.sku] = p
    all_unique = list(unique.values())
    all_unique.sort(key=lambda p: ((p.profit or 0.0), (p.review_points or 0)), reverse=True)

    cycle_seconds = time.monotonic() - t0
    next_sleep = random.uniform(CONFIG["cycle_pause_min"], CONFIG["cycle_pause_max"])
    best_product = all_unique[0] if all_unique else None

    conn.execute(
        "INSERT INTO runs (started_at, finished_at, total_found, total_new, cycle_seconds, status, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            cycle_started,
            datetime.now().isoformat(),
            len(all_unique),
            total_new,
            cycle_seconds,
            "ok",
            f"Категорий обработано: {categories_done}",
        ),
    )
    conn.commit()

    stats = {
        "cycle_seconds": cycle_seconds,
        "categories_done": categories_done,
        "total_found": len(all_unique),
        "total_new": total_new,
        "best_product": best_product,
        "next_sleep": next_sleep,
    }

    log.info(f"\n{'═' * 60}")
    log.info(f"Цикл завершён: {len(all_unique)} уникальных товаров, новых в БД: {total_new}")
    log.info(f"Лучший товар: {(best_product.name[:50] if best_product else '—')} | {(best_product.profit or 0):.1f}%" if best_product else "Лучший товар: —")
    log.info(f"Следующий цикл через {next_sleep:.0f} сек")
    log.info(f"{'═' * 60}")
    return stats


def run_forever():
    conn = init_db(CONFIG["output_sqlite"])
    cycle_num = 0
    while True:
        try:
            cycle_num += 1
            categories_count = len(CATEGORIES)
            tg_notify_cycle_start(cycle_num, categories_count)
            stats = run_cycle(conn)
            tg_notify_cycle_summary(stats)
            time.sleep(stats["next_sleep"])
        except KeyboardInterrupt:
            log.info("Остановка по Ctrl+C")
            break
        except CookieExpiredError as e:
            note = str(e)
            log.error(note)
            conn.execute(
                "INSERT INTO runs (started_at, finished_at, total_found, total_new, cycle_seconds, status, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (datetime.now().isoformat(), datetime.now().isoformat(), 0, 0, 0.0, "cookie_error", note),
            )
            conn.commit()
            notify_cookie_problem(note)
            break
        except Exception as e:
            note = f"Неперехваченная ошибка: {e}"
            log.exception(note)
            conn.execute(
                "INSERT INTO runs (started_at, finished_at, total_found, total_new, cycle_seconds, status, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (datetime.now().isoformat(), datetime.now().isoformat(), 0, 0, 0.0, "error", note),
            )
            conn.commit()
            time.sleep(60)


if __name__ == "__main__":
    run_forever()
