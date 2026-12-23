"""AIMnogo for FunPay Cardinal. Configure a personal API key, then use /aim."""
import html
import http.client
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

NAME = "AIMnogo · Реселлер"
VERSION = "1.0.0"
DESCRIPTION = "Каталог AIMnogo, цены, остатки и автовыдача заказов FunPay. Управление через /aim"
CREDITS = "@aimnogobot"
UUID = "c314924e-00a5-4e31-89e9-6dca123c05a0"
SETTINGS_PAGE = False
BIND_TO_DELETE = None
ROOT = Path("storage/plugins/aimnogo")
HOST = "45.137.43.77"
SYNC_SECONDS = 300
log = logging.getLogger("FPC.AIMnogo")
LOCK = threading.RLock()

ERRORS = {
    "INVALID_API_KEY": "Проверьте ключ AIMnogo.",
    "INSUFFICIENT_BALANCE": "Недостаточно средств на балансе AIMnogo.",
    "ORDER_IN_PROGRESS": "AIMnogo ещё обрабатывает запрос.",
    "ORDER_NOT_FOUND": "Заказ пока не найден в AIMnogo.",
    "PRICE_CHANGED": "Закупочная цена изменилась.",
    "PRODUCT_NOT_FOUND": "Товар снят с продажи или не найден.",
    "OUT_OF_STOCK": "Количество недоступно.",
    "BUYER_INPUT_REQUIRED": "Нужны данные покупателя. Требуется ручная выдача.",
    "ORDER_ALREADY_EXISTS": "Номер заказа уже использован для другой покупки.",
}
STATES = {"new": "проверка", "pending": "ждём AIMnogo", "sending": "проверьте чат",
          "done": "выдан", "manual": "нужна проверка"}


class Stop(Exception):
    """Only operator-safe messages, never remote exception bodies."""


class Later(Exception):
    """Temporary failure. After a create attempt only status polling is safe."""


def key():
    value = os.getenv("AIMNOGO_API_KEY", "").strip()
    if not value:
        try:
            value = (ROOT / "api_key.txt").read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            value = ""
    if not re.fullmatch(r"amk_[A-Za-z0-9_-]{20,100}", value):
        raise Stop("Вставьте личный ключ в storage/plugins/aimnogo/api_key.txt на сервере Cardinal.")
    return value


class API:
    def __init__(self):
        self._key = key()

    def call(self, method, **body):
        conn = http.client.HTTPSConnection(HOST, timeout=60 if method == "orders/create" else 15)
        try:
            conn.request("POST", "/v1/" + method, json.dumps(body).encode(),
                         {"X-API-Key": self._key, "Content-Type": "application/json"})
            response = conn.getresponse()
            result = json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError):
            raise Later("Нет подтверждения от AIMnogo.") from None
        finally:
            conn.close()
        if response.status == 200 and result.get("ok") is True:
            return result["data"]
        detail = result.get("detail")
        code = detail.get("code") if isinstance(detail, dict) else None
        message = ERRORS.get(code, f"Ошибка API AIMnogo (HTTP {response.status}).")
        if code in ("ORDER_IN_PROGRESS", "ORDER_NOT_FOUND") or response.status >= 500 or response.status == 429:
            raise Later(message)
        raise Stop(message)

    def verify(self, client):
        if self.call("account")["id"] != client:
            raise Stop("Ключ другого клиента AIMnogo. Проверьте привязки.")

    def product(self, pid):
        product = self.call("catalog/product", product_id=pid)
        if product["id"] != pid:
            raise Stop("AIMnogo вернул другой товар.")
        return product

    def balance(self):
        data = self.call("balance")
        if data["currency"] != "RUB":
            raise Stop("Нужен рублёвый баланс AIMnogo.")
        return max(0, int(data["balance"]))


@contextmanager
def db():
    con = sqlite3.connect(ROOT / "journal.sqlite3", timeout=10)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def setup():
    ROOT.mkdir(parents=True, exist_ok=True)
    if not (ROOT / "api_key.txt").exists():
        (ROOT / "api_key.txt").touch(mode=0o600, exist_ok=True)
    with db() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS sellers (
                seller INTEGER PRIMARY KEY, client INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS links (
                seller INTEGER, lot INTEGER, pid INTEGER NOT NULL, node INTEGER NOT NULL,
                ru TEXT NOT NULL, en TEXT NOT NULL, markup INTEGER, ceiling INTEGER NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (seller, lot)
            );
            CREATE TABLE IF NOT EXISTS orders (
                seller INTEGER, oid TEXT, client INTEGER NOT NULL, lot INTEGER NOT NULL,
                pid INTEGER NOT NULL, buyer INTEGER NOT NULL, state TEXT NOT NULL, note TEXT DEFAULT '',
                qty INTEGER, cost INTEGER, aim_id INTEGER, failures INTEGER DEFAULT 0,
                due INTEGER DEFAULT 0, PRIMARY KEY (seller, oid)
            );
            CREATE INDEX IF NOT EXISTS waiting ON orders(seller,state,due);
        """)


def one(sql, *args):
    with db() as con:
        return con.execute(sql, args).fetchone()


def many(sql, *args):
    with db() as con:
        return con.execute(sql, args).fetchall()


def change(sql, *args):
    with db() as con:
        return con.execute(sql, args).rowcount


def notify(c, message):
    log.info("[AIMnogo] %s", message)
    if c.telegram:
        try:
            c.telegram.send_notification("🟢 <b>AIMnogo</b>\n" + html.escape(message))
        except Exception:
            log.warning("[AIMnogo] Не удалось отправить уведомление Cardinal.")


def installed(c):
    return UUID in c.plugins and c.plugins[UUID].enabled


def live(c):
    if not installed(c) or not c.account.id:
        return None
    return one("SELECT client FROM sellers WHERE seller=? AND enabled=1", c.account.id)


def links(seller):
    return many("SELECT * FROM links WHERE seller=? ORDER BY lot", seller)


def norm(title):
    return " ".join((title or "").split()).casefold()


def titles(link):
    return {link["ru"], link["en"]} - {""}


def check_lot(c, lot, link=None):
    if lot.currency.name != "RUB" or not lot.subcategory or lot.subcategory.type.name != "COMMON":
        raise Stop("Поддерживаются обычные лоты в рублях.")
    if lot.amount is None or lot.deactivate_after_sale:
        raise Stop("Нужно поле количества без отключения после продажи.")
    if lot.auto_delivery or lot.secrets:
        raise Stop("Отключите встроенную автовыдачу FunPay и уберите товары из неё.")
    names = {norm(lot.title_ru), norm(lot.title_en)} - {""}
    if not names:
        raise Stop("Заполните краткое описание лота.")
    if link and (lot.lot_id != link["lot"] or lot.subcategory.id != link["node"] or names != titles(link)):
        raise Stop("Лот изменился. Проверьте и создайте привязку заново.")
    if any(norm(t) in name for t in c.AD_CFG if norm(t) for name in names):
        raise Stop("Уберите совпадающее правило из автовыдачи Cardinal.")
    for other in c.profile.get_lots():
        if (other.id != lot.lot_id and other.subcategory and other.subcategory.id == lot.subcategory.id
                and norm(other.description) in names):
            raise Stop("Есть лот с таким же названием в этой категории. Сделайте названия уникальными.")


def offer(product, link, balance):
    if not product or not product["in_stock"]:
        return 0, None, "нет в наличии"
    cost = product["price"]
    if product["currency"] != "RUB" or type(cost) is not int or cost <= 0:
        return 0, None, "некорректная цена"
    if cost > link["ceiling"]:
        return 0, None, "закупка выше лимита"
    if "auto_delivery_max_qty" not in product:
        raise Stop("API не сообщил лимит автовыдачи. Уточните версию сервера.")
    limit = product["auto_delivery_max_qty"]
    qty = min(25, product["stock_count"], product["max_qty"], limit)
    if product["min_qty"] != 1 or qty < 1:
        return 0, None, "нет автовыдачи от одной штуки"
    qty = min(qty, balance // cost)
    if not qty:
        return 0, None, "не хватает баланса"
    markup = link["markup"]
    price = None if markup is None else (cost * (100 + markup) + 99) // 100
    return qty, price, ""


def sync_lot(c, link, product, balance, apply):
    seller, lid = link["seller"], link["lot"]
    lot = c.account.get_lot_fields(lid)
    check_lot(c, lot, link)
    qty, price, reason = offer(product, link, balance)
    if qty and price is None and (not lot.price or lot.price < product["price"]):
        qty, reason = 0, "ручная цена ниже закупки"
    sold_out = lot.amount == 0 and getattr(lot, "fields", {}).get("active") == "on"
    if not lot.active and not link["paused"] and not sold_out:
        return "выключен вручную"
    if qty:
        desired = (True, qty, price if price is not None else lot.price)
        description = f"{qty} шт. × {desired[2]:g} ₽"
    else:
        # A zero quantity is serialized as an empty string by Cardinal.
        desired = (False, lot.amount, lot.price)
        description = "пауза · " + reason
    if not apply:
        return description
    with LOCK:
        if not live(c) or seller != c.account.id or HALT.is_set():
            return "остановлено"
        if one("SELECT * FROM links WHERE seller=? AND lot=?", seller, lid) != link:
            return "привязка изменилась"
        if (lot.active, lot.amount, lot.price) != desired:
            lot.active, lot.amount, lot.price = desired
            c.account.save_lot(lot)
        if bool(link["paused"]) != (not qty):
            change("UPDATE links SET paused=? WHERE seller=? AND lot=?", int(not qty), seller, lid)
            notify(c, f"Лот {lid} · {description}")
    return description


def external(row):
    return f"funpay:{row['seller']}:{row['oid']}"


def new_order(c, event, *args):
    """Only queue NEW_ORDER events. No network calls on Cardinal's event thread."""
    config = live(c)
    order = event.order
    if not config or order.status.name != "PAID" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", order.id):
        return
    seller = c.account.id
    lid = getattr(event, "lot_id", None)
    if lid is not None:
        candidates = [m for m in links(seller) if m["lot"] == int(lid)]
    else:
        # A just-sold last item can already be missing from the seller's profile.
        # This hint only queues a check. The full order must also match exactly.
        candidates = [m for m in links(seller) if order.subcategory and order.subcategory.id == m["node"]
                      and any(t in norm(order.description) for t in titles(m))]
    if not candidates:
        return
    error = ""
    if len(candidates) != 1:
        error = "Неоднозначная привязка. Проверьте лот."
    elif getattr(event, "delivered", False) or getattr(event, "config_section_obj", None) is not None:
        error = "Обнаружена автовыдача Cardinal. Проверьте чат."
    link = candidates[0]
    inserted = change("""INSERT OR IGNORE INTO orders(seller,oid,client,lot,pid,buyer,state,note)
                         VALUES(?,?,?,?,?,?,?,?)""", seller, order.id, config["client"], link["lot"],
                      link["pid"], order.buyer_id, "manual" if error else "new", error)
    if inserted:
        if error:
            notify(c, f"⚠️ #{order.id} · {error}")
        WAKE.set()


def paid_order(c, row):
    order = c.account.get_order(row["oid"])
    seller, buyer = row["seller"], row["buyer"]
    chat = "users-{}-{}".format(*sorted((seller, buyer)))
    if (order.id != row["oid"] or order.status.name != "PAID" or order.seller_id != seller
            or seller != c.account.id or buyer != order.buyer_id or buyer <= 0 or buyer == seller
            or order.chat_id != chat or order.currency.name != "RUB" or order.order_secrets):
        raise Stop("Проверьте оплату, продавца, чат и автовыдачу FunPay.")
    if c.bl_delivery_enabled and order.buyer_username in c.blacklist:
        raise Stop("Покупатель в чёрном списке.")
    if type(order.amount) is not int or not 1 <= order.amount <= 25:
        raise Stop("Не удалось подтвердить количество от 1 до 25 шт.")
    if row["qty"] and (order.amount != row["qty"] or Decimal(str(order.sum)) < row["cost"] * row["qty"]):
        raise Stop("Данные заказа FunPay изменились.")
    return order


def prepare(c, api, row):
    seller, lid = row["seller"], row["lot"]
    link = one("SELECT * FROM links WHERE seller=? AND lot=?", seller, lid)
    if not link or link["pid"] != row["pid"]:
        raise Stop("Привязка изменилась.")
    check_lot(c, c.account.get_lot_fields(lid), link)
    product = api.product(link["pid"])
    available, _, reason = offer(product, link, api.balance())
    order = paid_order(c, row)
    if (not order.subcategory or order.subcategory.type.name != "COMMON" or order.subcategory.id != link["node"]
            or norm(order.short_description) not in titles(link)):
        raise Stop("Название или категория заказа не совпали с лотом.")
    qty, cost = order.amount, product["price"]
    if qty > available:
        raise Stop(reason or "Недостаточно товара или средств на всё количество.")
    if Decimal(str(order.sum)) < cost * qty:
        raise Stop("Сумма заказа ниже закупочной стоимости.")
    with LOCK:
        if HALT.is_set() or not live(c) or one("SELECT * FROM links WHERE seller=? AND lot=?", seller, lid) != link:
            raise Stop("Изменились настройки. Проверьте заказ.")
        # Commit before the HTTP request. No path from pending back to new.
        claimed = change("""UPDATE orders SET state='pending', qty=?, cost=?, failures=0, note='', due=?
                            WHERE seller=? AND oid=? AND state='new'""",
                         qty, cost, int(time.time()) + 90, seller, row["oid"])
    if not claimed:
        return None
    return api.call("orders/create", external_id=external(row), product_id=row["pid"],
                    quantity=qty, expected_price=cost)


def get_row(seller, oid):
    return one("SELECT * FROM orders WHERE seller=? AND oid=?", seller, oid)


def handle_result(c, row, result):
    seller, oid = row["seller"], row["oid"]
    if (result["external_id"] != external(row) or result.get("product_id") != row["pid"]
            or result["currency"] != "RUB" or result["quantity"] != row["qty"]
            or result["unit_price"] != row["cost"] or result["total"] != row["cost"] * row["qty"]
            or type(result["order_id"]) is not int or result["order_id"] <= 0
            or row["aim_id"] and row["aim_id"] != result["order_id"]):
        raise Stop("Данные покупки AIMnogo не совпали. Проверьте заказ.")
    aid = result["order_id"]
    change("""UPDATE orders SET aim_id=?, failures=0, note='', due=?
              WHERE seller=? AND oid=? AND state='pending'""", aid, int(time.time()) + 30, seller, oid)
    if result["status"] == "pending":
        if not row["aim_id"]:
            notify(c, f"⏳ #{oid} · AIMnogo №{aid} · ожидаем выдачу.")
        return
    if result["status"] != "delivered":
        raise Stop("AIMnogo не выдал заказ. Проверьте статус и баланс.")
    items = (result.get("delivery") or {}).get("items")
    if not isinstance(items, list) or not items or not all(isinstance(s, str) and s.strip() for s in items):
        raise Stop("Пустая выдача. Проверьте заказ AIMnogo.")
    order = paid_order(c, row)
    header = "Your order" if order.locale == "en" else "Ваш заказ"
    message = f"{header} #{oid}\n\n" + "\n".join(items)
    if len(message) > 3500:
        raise Stop("Выдача длиннее одного сообщения. Отправьте товар вручную.")
    with LOCK:
        if HALT.is_set() or not live(c):
            return
        # A crash or uncertain reply after sending must not trigger a second message.
        if not change("""UPDATE orders SET state='sending',note='Проверьте чат перед ручной выдачей.'
                         WHERE seller=? AND oid=? AND state='pending'""", seller, oid):
            return
    sent = c.account.send_message(order.chat_id, message, order.buyer_username, order.buyer_id)
    if not sent or not sent.id:
        raise Stop("Нет подтверждения отправки. Сначала проверьте чат FunPay.")
    change("UPDATE orders SET state='done',note='' WHERE seller=? AND oid=?", seller, oid)
    notify(c, f"✅ #{oid} · выдано {row['qty']} шт. · AIMnogo №{aid} · закупка {result['total']} ₽.")


def process(c, row):
    seller, oid = row["seller"], row["oid"]
    try:
        config = live(c)
        if not config or row["state"] not in ("new", "pending"):
            return
        if config["client"] != row["client"]:
            raise Stop("Изменился клиент AIMnogo.")
        api = API()
        api.verify(row["client"])
        if row["state"] == "new":
            result = prepare(c, api, row)
        else:
            result = api.call("orders/get", external_id=external(row))
        if result is not None:
            handle_result(c, get_row(seller, oid), result)
        return
    except Exception as exc:
        # API/merchant payloads can contain goods. Never forward raw exceptions.
        final = isinstance(exc, Stop)
        reason = str(exc) if isinstance(exc, (Stop, Later)) else "Нет подтверждения операции."
    current = get_row(seller, oid)
    if current["state"] in ("done", "manual"):
        return
    failures = current["failures"] + 1
    if current["state"] == "sending":
        reason = "Отправка не подтверждена. Проверьте чат FunPay."
        final = True
    if final or failures >= 10:
        change("UPDATE orders SET state='manual',note=? WHERE seller=? AND oid=?", reason, seller, oid)
        notify(c, f"⚠️ #{oid} · {reason} Сверьте {external(row)} в AIMnogo перед ручными действиями.")
    else:
        delay = min(300, failures * 15)
        change("UPDATE orders SET failures=?,due=?,note=? WHERE seller=? AND oid=?",
               failures, int(time.time()) + delay, reason, seller, oid)
        if failures == 1:
            notify(c, f"⏳ #{oid} · {reason} Повторим проверку.")


WAKE = threading.Event()
REFRESH = threading.Event()
HALT = threading.Event()
WORKER = None


def worker(c):
    next_sync = 0
    last_error = {}
    batch = []
    while not HALT.is_set():
        try:
            config = live(c)
            if not config:
                batch = []
                next_sync = 0
                WAKE.wait(5)
                WAKE.clear()
                continue
            seller = c.account.id
            pending = one("""SELECT * FROM orders WHERE seller=? AND state IN ('new','pending') AND due<=?
                             ORDER BY due,rowid LIMIT 1""", seller, int(time.time()))
            if pending:
                process(c, pending)
                if pending["state"] == "new":
                    REFRESH.set()
                continue
            if REFRESH.is_set() or (time.monotonic() >= next_sync and not batch):
                batch = []
                REFRESH.clear()
                next_sync = time.monotonic() + SYNC_SECONDS
                api = API()
                api.verify(config["client"])
                products = {p["id"]: p for p in api.call("catalog/products")}
                balance = api.balance()
                batch = links(seller)[::-1]
                last_error.pop("sync", None)
            if batch:
                m = batch.pop()
                lid = m["lot"]
                try:
                    sync_lot(c, m, products.get(m["pid"]), balance, True)
                    last_error.pop(lid, None)
                except Exception as exc:
                    problem = str(exc) if isinstance(exc, Stop) else "Проверьте доступность и настройки лота."
                    if last_error.get(lid) != problem:
                        notify(c, f"⚠️ Лот {lid} · {problem}")
                        last_error[lid] = problem
        except Exception as exc:
            problem = str(exc) if isinstance(exc, (Stop, Later)) else "Проверьте подключение и журнал."
            if last_error.get("sync") != problem:
                notify(c, f"⚠️ Ошибка AIMnogo · {problem}")
                last_error["sync"] = problem
        WAKE.wait(2 if batch else 5)
        WAKE.clear()


def bind(c, args):
    if (len(args) != 4 or any(not re.fullmatch(r"[1-9]\d{0,11}", args[i]) for i in (0, 1, 3))
            or not re.fullmatch(r"(?:\d{1,4}|keep)", args[2])):
        raise Stop("Формат /aim_link ID_лота ID_товара процент_или_keep лимит_закупки_за_шт")
    lid, pid, ceiling = int(args[0]), int(args[1]), int(args[3])
    markup = None if args[2] == "keep" else int(args[2])
    seller = c.account.id
    api = API()
    client = api.call("account")["id"]
    product = api.product(pid)
    if "auto_delivery_max_qty" not in product:
        raise Stop("Обновите API AIMnogo для поддержки автовыдачи.")
    if product["in_stock"] and not product["auto_delivery_max_qty"]:
        raise Stop("Нет автовыдачи от одной штуки. Выберите другой товар.")
    lot = c.account.get_lot_fields(lid)
    check_lot(c, lot)
    if lid != lot.lot_id:
        raise Stop("Проверьте номер лота.")
    ru, en, node = norm(lot.title_ru), norm(lot.title_en), lot.subcategory.id
    with LOCK, db() as con:
        if live(c):
            raise Stop("Сначала /aim_off")
        old = one("SELECT client FROM sellers WHERE seller=?", seller)
        existing = links(seller)
        if old and old["client"] != client and existing:
            raise Stop("Сначала удалите привязки другого клиента AIMnogo.")
        if one("SELECT 1 FROM orders WHERE seller=? AND lot=? AND state IN ('new','pending','sending')",
               seller, lid):
            raise Stop("У лота есть незавершённые заказы. Проверьте /aim_orders")
        if any(m["lot"] != lid and node == m["node"] and titles(m) & {ru, en} for m in existing):
            raise Stop("Другое предложение с таким названием уже связано.")
        con.execute("INSERT OR REPLACE INTO sellers(seller,client) VALUES(?,?)", (seller, client))
        con.execute("""INSERT INTO links(seller,lot,pid,node,ru,en,markup,ceiling) VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(seller,lot) DO UPDATE SET pid=excluded.pid,node=excluded.node,
                       ru=excluded.ru,en=excluded.en,markup=excluded.markup,ceiling=excluded.ceiling""",
                    (seller, lid, pid, node, ru, en, markup, ceiling))
    return (f"🔗 {lid} · {lot.title_ru or lot.title_en}\n→ {pid} · {product['name']} · {product['price']} ₽\n"
            f"Предел закупки {ceiling} ₽/шт.\nПроверьте настройки через /aim_preview")


def catalog(api, args):
    query = norm(" ".join(args))
    lines = []
    for p in api.call("catalog/products"):
        if query and query not in norm(p["name"]) and query != str(p["id"]):
            continue
        if p["in_stock"] and not p.get("auto_delivery_max_qty"):
            continue
        qty = p["auto_delivery_max_qty"] if p["in_stock"] else 0
        lines.append(f"{p['id']} · {p['name'][:75]} · {p['price']} ₽ · до {qty} шт.")
    if not lines:
        return "Товары не найдены. Попробуйте часть названия или ID."
    return "🛍 AIMnogo · доступно за заказ\n" + "\n".join(lines[:25]) + (
        f"\nПоказано 25 из {len(lines)}. Уточните /aim_catalog название" if len(lines) > 25 else "")


def preview(c, seller):
    config = one("SELECT * FROM sellers WHERE seller=?", seller)
    mappings = links(seller)
    if not config or not mappings:
        raise Stop("Сначала привяжите лот через /aim_link")
    api = API()
    api.verify(config["client"])
    products = {p["id"]: p for p in api.call("catalog/products")}
    balance = api.balance()
    lines = [f"🔎 Предпросмотр · баланс {balance} ₽"]
    for m in mappings:
        p = products.get(m["pid"])
        try:
            plan = sync_lot(c, m, p, balance, False)
        except Stop as exc:
            plan = str(exc)
        cost = str(p["price"]) + " ₽" if p else "нет товара"
        rule = "вручную" if m["markup"] is None else f"+{m['markup']}%"
        lines.append(f"Лот {m['lot']} → {m['pid']} · {cost} · {rule} · лимит {m['ceiling']} ₽\n{plan}")
    return "\n\n".join(lines)


def command(c, text):
    cmd, *args = text.strip().split()
    cmd = cmd.partition("@")[0].lower()
    seller = c.account.id
    if not seller:
        raise Stop("Подождите загрузки профиля FunPay.")
    if cmd == "/aim":
        try:
            balance = f"{API().balance()} ₽"
        except (Stop, Later) as exc:
            balance = str(exc)
        mode = "🟢 включено" if live(c) else "⚪️ выключено"
        return (f"AIMnogo · {mode}\nБаланс · {balance}\nЛотов · {len(links(seller))}\n\n"
                "🔍 /aim_catalog название\n"
                "📦 /aim_lots — ID лотов FunPay\n"
                "🔗 /aim_link лот товар процент лимит\n"
                "Пример /aim_link 12345 678 20 500\n"
                "Вместо процента укажите keep для своей цены.\n"
                "🔎 /aim_preview — цены и остатки без применения\n"
                "Отключите другие способы автовыдачи у этих лотов.\n"
                "⚡ /aim_on — включить закупки и синхронизацию\n"
                "🔄 /aim_sync — обновить лоты сейчас\n"
                "📦 /aim_orders — журнал заказов\n"
                "⏸ /aim_off — остановить обработку\n"
                "✂️ /aim_unlink номер_лота")
    if cmd == "/aim_catalog":
        return catalog(API(), args)
    if cmd == "/aim_lots":
        query = norm(" ".join(args))
        lines = []
        targets = {m["lot"]: m["pid"] for m in links(seller)}
        for lot in c.profile.get_lots():
            if not lot.subcategory or lot.subcategory.type.name != "COMMON":
                continue
            if query and query not in norm(lot.description) and query != str(lot.id):
                continue
            bound = f" → {targets[lot.id]}" if lot.id in targets else ""
            lines.append(f"{lot.id}{bound} · {(lot.description or '—')[:75]}")
        if not lines:
            return "В профиле не найдено лотов. Можно указать ID из ссылки FunPay."
        return "📦 Лоты FunPay → ID AIMnogo\n" + "\n".join(lines[:25]) + (
            "\nУточните /aim_lots название" if len(lines) > 25 else "")
    if cmd == "/aim_orders":
        if args:
            rows = many("SELECT * FROM orders WHERE seller=? AND oid=?", seller, args[0].lstrip("#"))
        else:
            rows = many("SELECT * FROM orders WHERE seller=? ORDER BY rowid DESC LIMIT 15", seller)
        return "\n".join(f"#{m['oid']} · лот {m['lot']} · AIM №{m['aim_id'] or '—'} · "
                         f"{STATES[m['state']]} {m['note']}".strip() for m in rows) or "Заказов нет."
    if cmd == "/aim_off":
        with LOCK:
            change("UPDATE sellers SET enabled=0 WHERE seller=?", seller)
        WAKE.set()
        return ("⏸ Остановлено. Лоты на FunPay остаются в текущем состоянии. "
                "Проверьте активные лоты и незавершённые заказы.")
    if cmd == "/aim_preview":
        return preview(c, seller)
    if cmd in ("/aim_on", "/aim_sync"):
        config = one("SELECT * FROM sellers WHERE seller=?", seller)
        if not config or not links(seller):
            raise Stop("Сначала привяжите лот через /aim_link")
        if cmd == "/aim_on":
            API().verify(config["client"])
            with LOCK:
                if not change("UPDATE sellers SET enabled=1 WHERE seller=? AND client=?", seller, config["client"]):
                    raise Stop("Настройки изменились. Проверьте /aim_preview")
        elif not live(c):
            raise Stop("Обработка отключена. Для просмотра используйте /aim_preview")
        REFRESH.set()
        WAKE.set()
        return "🟢 Автозакупка включена. Синхронизация поставлена в очередь."
    if live(c):
        raise Stop("Для изменения привязок сначала /aim_off")
    if cmd == "/aim_link":
        return bind(c, args)
    if cmd == "/aim_unlink":
        if len(args) != 1 or not re.fullmatch(r"[1-9]\d{0,11}", args[0]):
            raise Stop("Формат /aim_unlink номер_лота")
        with LOCK:
            if live(c):
                raise Stop("Сначала /aim_off")
            if one("SELECT 1 FROM orders WHERE seller=? AND lot=? AND state IN ('new','pending','sending')",
                   seller, int(args[0])):
                raise Stop("У лота есть незавершённые заказы. Проверьте /aim_orders")
            if not change("DELETE FROM links WHERE seller=? AND lot=?", seller, int(args[0])):
                raise Stop("Привязка не найдена.")
        return "Привязка удалена. Проверьте активность лота на FunPay."


COMMANDS = {"aim": "AIMnogo · панель реселлера", "aim_catalog": "Поиск товара", "aim_lots": "Лоты FunPay",
            "aim_link": "Привязать лот", "aim_unlink": "Убрать привязку",
            "aim_preview": "Предпросмотр цен и остатков", "aim_sync": "Синхронизировать лоты",
            "aim_orders": "Журнал заказов", "aim_on": "Включить закупки", "aim_off": "Остановить закупки"}


def keyboard():
    from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
    markup = InlineKeyboardMarkup()
    for row in ((("🛍 Товары AIMnogo", "catalog"), ("📦 Мои лоты", "lots")),
                (("🔎 Предпросмотр", "preview"), ("🧾 Заказы", "orders")),
                (("🔄 Синхронизировать", "sync"), ("🟢 Панель", "home"))):
        markup.row(*(InlineKeyboardButton(label, callback_data="aimnogo:" + code) for label, code in row))
    return markup


def init(c):
    setup()
    if not c.telegram:
        return

    def handle(message, command_text=None, user=None):
        user = user or message.from_user
        if (not installed(c) or message.chat.type != "private" or message.chat.id != user.id
                or user.id not in c.telegram.authorized_users):
            return
        try:
            answer = command(c, command_text or message.text)
        except (Stop, Later) as exc:
            answer = "⚠️ " + str(exc)
        except Exception as exc:
            log.error("[AIMnogo] Ошибка команды (%s)", type(exc).__name__)
            answer = "⚠️ Проверьте соединение и настройки лота."
        try:
            markup = keyboard()
        except ImportError:
            markup = None
        for offset in range(0, len(answer), 3000):
            c.telegram.bot.send_message(message.chat.id, html.escape(answer[offset:offset+3000]),
                                         parse_mode="HTML", reply_markup=markup if offset+3000 >= len(answer) else None)

    def clicked(call):
        c.telegram.bot.answer_callback_query(call.id)
        code = call.data.partition(":")[2]
        if call.message and code in ("catalog", "lots", "orders", "sync", "preview", "home"):
            handle(call.message, "/aim" if code == "home" else "/aim_" + code, call.from_user)

    c.telegram.msg_handler(handle, commands=list(COMMANDS))
    c.telegram.cbq_handler(clicked, lambda call: (call.data or "").startswith("aimnogo:"))
    c.add_telegram_commands(UUID, [(name, title, name == "aim") for name, title in COMMANDS.items()])


def start(c):
    global WORKER
    with LOCK:
        HALT.clear()
        if not WORKER or not WORKER.is_alive():
            # A previous process may have exited after FunPay accepted the message.
            count = change("""UPDATE orders SET state='manual',note='Отправка прервана. Проверьте чат.'
                              WHERE seller=? AND state='sending'""", c.account.id)
            if count:
                notify(c, f"⚠️ Отправок без подтверждения · {count}. Проверьте /aim_orders и чаты FunPay.")
            WORKER = threading.Thread(target=worker, args=(c,), name="AIMnogo", daemon=True)
            WORKER.start()


def stop(c):
    HALT.set()
    WAKE.set()


BIND_TO_PRE_INIT = [init]
BIND_TO_POST_START = [start]
BIND_TO_PRE_STOP = [stop]
BIND_TO_NEW_ORDER = [new_order]
