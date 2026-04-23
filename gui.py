import os
import json
import time
import sqlite3
import threading
import asyncio
import hmac
import hashlib
import io
import qrcode
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, List, Dict, Any

import requests

from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

DB_FILE = "tele_shop.sqlite3"
CONFIG_FILE = "tele_shop_config.json"
ADMIN_MODE = set()

def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def safe_int(x, default=0) -> int:
    try:
        return int(str(x).replace(",", "").strip())
    except Exception:
        return default

def make_qr_png_bytes(qr_text: str) -> bytes:
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=4)
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    bio.seek(0)
    return bio.getvalue()

def create_payos_signature(data: Dict[str, Any], checksum_key: str) -> str:
    keys = ["amount", "cancelUrl", "description", "orderCode", "returnUrl"]
    raw = "&".join(f"{k}={data[k]}" for k in sorted(keys) if k in data)
    return hmac.new(checksum_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()

def gen_payos_order_code(user_id: int) -> int:
    now_num = int(time.time())
    suffix = int(str(user_id)[-4:]) if user_id else 0
    return int(f"{now_num}{suffix:04d}")

def db_connect():
    con = sqlite3.connect(DB_FILE, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con

def _ensure_column(cur, table: str, column: str, definition: str):
    cur.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in cur.fetchall()}
    if column not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

def init_db():
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        created_at TEXT
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS categories(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        is_active INTEGER DEFAULT 1
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS products(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category_id INTEGER,
        name TEXT NOT NULL,
        price INTEGER NOT NULL,
        deliver_text TEXT DEFAULT '',
        is_active INTEGER DEFAULT 1
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS product_items(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        content TEXT NOT NULL,
        is_sold INTEGER DEFAULT 0,
        sold_at TEXT,
        order_id INTEGER
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        product_id INTEGER,
        price INTEGER,
        payment_order_code INTEGER,
        payment_link_id TEXT,
        status TEXT,
        created_at TEXT,
        paid_at TEXT
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS payos_product_orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_code INTEGER UNIQUE,
        user_id INTEGER NOT NULL,
        product_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        payment_link_id TEXT,
        checkout_url TEXT,
        qr_code TEXT,
        status TEXT DEFAULT 'PENDING',
        raw_response TEXT,
        created_at TEXT,
        paid_at TEXT
    )
    """)
    _ensure_column(cur, "orders", "payment_order_code", "INTEGER")
    _ensure_column(cur, "orders", "payment_link_id", "TEXT")
    _ensure_column(cur, "orders", "status", "TEXT")
    _ensure_column(cur, "orders", "created_at", "TEXT")
    _ensure_column(cur, "orders", "paid_at", "TEXT")
    _ensure_column(cur, "products", "deliver_text", "TEXT DEFAULT ''")
    _ensure_column(cur, "products", "is_active", "INTEGER DEFAULT 1")
    con.commit()
    con.close()

def upsert_user(tg_user):
    con = db_connect()
    cur = con.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id=?", (tg_user.id,))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO users(user_id, username, first_name, created_at) VALUES(?,?,?,?)", (tg_user.id, tg_user.username or "", tg_user.first_name or "", now_str()))
    else:
        cur.execute("UPDATE users SET username=?, first_name=? WHERE user_id=?", (tg_user.username or "", tg_user.first_name or "", tg_user.id))
    con.commit()
    con.close()

def add_category(name: str) -> int:
    con = db_connect()
    cur = con.cursor()
    cur.execute("INSERT INTO categories(name, is_active) VALUES(?,1)", (name,))
    con.commit()
    cid = cur.lastrowid
    con.close()
    return cid

def edit_category(cid: int, name: str):
    con = db_connect()
    cur = con.cursor()
    cur.execute("UPDATE categories SET name=? WHERE id=?", (name, cid))
    con.commit()
    con.close()

def delete_category(cid: int):
    con = db_connect()
    cur = con.cursor()
    cur.execute("UPDATE categories SET is_active=0 WHERE id=?", (cid,))
    con.commit()
    con.close()

def add_product(category_id: int, name: str, price: int) -> int:
    con = db_connect()
    cur = con.cursor()
    cur.execute("INSERT INTO products(category_id, name, price, deliver_text, is_active) VALUES(?,?,?,?,1)", (category_id, name, int(price), ""))
    con.commit()
    pid = cur.lastrowid
    con.close()
    return pid

def edit_product(pid: int, name: str, price: int):
    con = db_connect()
    cur = con.cursor()
    cur.execute("UPDATE products SET name=?, price=? WHERE id=?", (name, int(price), pid))
    con.commit()
    con.close()

def delete_product(pid: int):
    con = db_connect()
    cur = con.cursor()
    cur.execute("UPDATE products SET is_active=0 WHERE id=?", (pid,))
    con.commit()
    con.close()

def list_active_products():
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        SELECT p.id, p.name, p.price, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id=p.category_id
        WHERE p.is_active=1
        ORDER BY p.id DESC
    """)
    rows = cur.fetchall()
    con.close()
    return rows

def get_product(pid: int):
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        SELECT p.*, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id=p.category_id
        WHERE p.id=? AND p.is_active=1
    """, (pid,))
    row = cur.fetchone()
    con.close()
    return row

def get_available_stock(pid: int) -> int:
    con = db_connect()
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) AS c FROM product_items WHERE product_id=? AND is_sold=0", (pid,))
    c = int(cur.fetchone()["c"] or 0)
    con.close()
    return c

def add_product_items(product_id: int, lines: List[str]) -> int:
    clean = [x.strip() for x in lines if x.strip()]
    if not clean:
        return 0
    con = db_connect()
    cur = con.cursor()
    cur.executemany("INSERT INTO product_items(product_id, content, is_sold, sold_at, order_id) VALUES(?,?,0,NULL,NULL)", [(int(product_id), x) for x in clean])
    con.commit()
    n = cur.rowcount
    con.close()
    return n

def list_recent_sold_items(product_id: int, limit: int = 10):
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        SELECT id, content, sold_at, order_id
        FROM product_items
        WHERE product_id=? AND is_sold=1
        ORDER BY id DESC
        LIMIT ?
    """, (product_id, int(limit)))
    rows = cur.fetchall()
    con.close()
    return rows

def reserve_next_unsold_item(product_id: int, order_id: int) -> Optional[str]:
    con = db_connect()
    cur = con.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("""
            SELECT id, content
            FROM product_items
            WHERE product_id=? AND is_sold=0
            ORDER BY id ASC
            LIMIT 1
        """, (product_id,))
        row = cur.fetchone()
        if not row:
            con.rollback()
            return None
        cur.execute("""
            UPDATE product_items
            SET is_sold=1, sold_at=?, order_id=?
            WHERE id=? AND is_sold=0
        """, (now_str(), order_id, row["id"]))
        if cur.rowcount != 1:
            con.rollback()
            return None
        con.commit()
        return row["content"]
    finally:
        con.close()

def create_order(user_id: int, product_id: int, price: int, payment_order_code: int, payment_link_id: str, status: str) -> int:
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        INSERT INTO orders(user_id, product_id, price, payment_order_code, payment_link_id, status, created_at, paid_at)
        VALUES(?,?,?,?,?,?,?,NULL)
    """, (user_id, product_id, int(price), int(payment_order_code), payment_link_id or "", status, now_str()))
    con.commit()
    oid = cur.lastrowid
    con.close()
    return oid

def mark_order_paid(order_code: int, payment_link_id: str):
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        UPDATE orders
        SET status='PAID', payment_link_id=COALESCE(NULLIF(?, ''), payment_link_id), paid_at=?
        WHERE payment_order_code=? AND status!='PAID'
    """, (payment_link_id or "", now_str(), int(order_code)))
    con.commit()
    con.close()

def get_order_by_payment_code(order_code: int):
    con = db_connect()
    cur = con.cursor()
    cur.execute("""
        SELECT o.*, p.name AS product_name
        FROM orders o
        LEFT JOIN products p ON p.id=o.product_id
        WHERE o.payment_order_code=?
        ORDER BY o.id DESC
        LIMIT 1
    """, (int(order_code),))
    row = cur.fetchone()
    con.close()
    return row

@dataclass
class BotConfig:
    admin_id: int = 0
    bot_token: str = ""
    log_group_id: int = 0
    payos_client_id: str = ""
    payos_api_key: str = ""
    payos_checksum_key: str = ""
    payos_return_url: str = "https://t.me/your_bot"
    payos_cancel_url: str = "https://t.me/your_bot"
    poll_interval: int = 15

def load_config() -> BotConfig:
    if not os.path.exists(CONFIG_FILE):
        return BotConfig()
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        allowed = {k: data.get(k) for k in BotConfig.__annotations__.keys() if k in data}
        return BotConfig(**allowed)
    except Exception:
        return BotConfig()

class BotRunner:
    def __init__(self):
        self.cfg = load_config()
        self._app: Optional[Application] = None
        self._bot_thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._bot_loop: Optional[asyncio.AbstractEventLoop] = None

    def log(self, msg: str):
        print(f"[{now_str()}] {msg}", flush=True)

    def user_main_keyboard(self, user_id: int) -> InlineKeyboardMarkup:
        rows = [[InlineKeyboardButton("📦 Danh sách sản phẩm", callback_data="u:products")]]
        if user_id in ADMIN_MODE:
            rows.append([InlineKeyboardButton("🛠 Admin Panel", callback_data="a:panel")])
        return InlineKeyboardMarkup(rows)

    async def _send_products(self, reply_func, user_id: int):
        rows = []
        for p in list_active_products():
            stock = get_available_stock(int(p["id"]))
            rows.append([InlineKeyboardButton(f"🛒 {p['name']} — {int(p['price']):,}đ (Còn: {stock})", callback_data=f"u:prod:{p['id']}")])
        if user_id in ADMIN_MODE:
            rows.append([InlineKeyboardButton("🛠 Admin Panel", callback_data="a:panel")])
        if not rows:
            await reply_func("❌ Chưa có sản phẩm.")
            return
        await reply_func("📦 <b>Danh sách sản phẩm</b>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        upsert_user(user)
        text = f"👋 Xin chào <b>{user.first_name}</b>\nChọn sản phẩm bên dưới để mua trực tiếp."
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=self.user_main_keyboard(user.id))
        await self._send_products(update.message.reply_text, user.id)

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "/start\n/checkadmin\n/getchatid\n\n"
            "Admin:\n"
            "/addcat Tên\n/editcat ID Tên mới\n/delcat ID\n"
            "/addprod CAT_ID | Tên | Giá\n"
            "/editprod PROD_ID | Tên | Giá\n"
            "/delprod PROD_ID\n/productids\n"
            "/addstock PRODUCT_ID rồi xuống dòng danh sách acc\n"
            "/stock PRODUCT_ID\n/sold PRODUCT_ID"
        )

    async def cmd_getchatid(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(f"🆔 Chat ID: <code>{update.effective_chat.id}</code>", parse_mode=ParseMode.HTML)

    async def cmd_checkadmin(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        upsert_user(user)
        if user.id == int(self.cfg.admin_id or 0):
            ADMIN_MODE.add(user.id)
            await update.message.reply_text("✅ Đã bật admin.", reply_markup=self.user_main_keyboard(user.id))
        else:
            await update.message.reply_text("❌ Bạn không phải admin.")

    def _products_keyboard(self, user_id: int) -> InlineKeyboardMarkup:
        rows = []
        for p in list_active_products():
            stock = get_available_stock(int(p["id"]))
            rows.append([InlineKeyboardButton(f"🛒 {p['name']} — {int(p['price']):,}đ (Còn: {stock})", callback_data=f"u:prod:{p['id']}")])
        if user_id in ADMIN_MODE:
            rows.append([InlineKeyboardButton("🛠 Admin Panel", callback_data="a:panel")])
        return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("Chưa có sản phẩm", callback_data="u:home")]])

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        await q.answer()
        user = q.from_user
        upsert_user(user)
        data = q.data or ""
        if data in {"u:home", "u:products"}:
            await q.edit_message_text("📦 <b>Danh sách sản phẩm</b>", parse_mode=ParseMode.HTML, reply_markup=self._products_keyboard(user.id))
            return
        if data.startswith("u:prod:"):
            pid = safe_int(data.split(":")[2], 0)
            prod = get_product(pid)
            if not prod:
                await q.edit_message_text("❌ Sản phẩm không tồn tại.", reply_markup=self.user_main_keyboard(user.id))
                return
            stock = get_available_stock(pid)
            txt = (
                f"🛒 <b>{prod['name']}</b>\n"
                f"📁 Danh mục: <b>{prod['category_name'] or 'Chưa phân loại'}</b>\n"
                f"💵 Giá: <b>{int(prod['price']):,}đ</b>\n"
                f"📦 Còn lại: <b>{stock}</b>\n\n"
                "Thanh toán thành công, bot sẽ đưa tài khoản."
            )
            rows = [[InlineKeyboardButton("✅ Mua ngay", callback_data=f"u:buy:{pid}")], [InlineKeyboardButton("⬅️ Quay lại", callback_data="u:products")]]
            await q.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
            return
        if data.startswith("u:buy:"):
            pid = safe_int(data.split(":")[2], 0)
            prod = get_product(pid)
            if not prod or get_available_stock(pid) <= 0:
                await q.edit_message_text("❌ Sản phẩm không tồn tại hoặc đã hết hàng.", reply_markup=self.user_main_keyboard(user.id))
                return
            try:
                payos = self.create_payos_product_payment(user.id, pid)
                info = payos.get("data") or {}
                qr_text = str(info.get("qrCode") or "").strip()
                caption = (
                    "💳 <b>Thanh toán sản phẩm</b>\n"
                    f"🛒 Sản phẩm: <b>{prod['name']}</b>\n"
                    f"🧾 Mã thanh toán: <code>{info.get('orderCode')}</code>\n"
                    f"💰 Số tiền: <b>{safe_int(info.get('amount'), 0):,}đ</b>\n\n"
                    "Quét mã QR để thanh toán.\n"
                    "Thanh toán xong bot sẽ tự trả tài khoản."
                )
                if qr_text:
                    bio = io.BytesIO(make_qr_png_bytes(qr_text))
                    bio.name = "payment_qr.png"
                    bio.seek(0)
                    await context.bot.send_photo(chat_id=q.message.chat_id, photo=bio, caption=caption, parse_mode=ParseMode.HTML, reply_markup=self.user_main_keyboard(user.id))
                    try:
                        await q.delete_message()
                    except Exception:
                        pass
                else:
                    await q.edit_message_text(caption + f"\n\n🔗 {info.get('checkoutUrl')}", parse_mode=ParseMode.HTML, reply_markup=self.user_main_keyboard(user.id), disable_web_page_preview=True)
            except Exception as e:
                await q.edit_message_text(f"❌ Tạo thanh toán thất bại: {e}", reply_markup=self.user_main_keyboard(user.id))
            return
        if data == "a:panel":
            if user.id not in ADMIN_MODE:
                await q.edit_message_text("❌ Chưa bật admin.", reply_markup=self.user_main_keyboard(user.id))
                return
            rows = [
                [InlineKeyboardButton("📦 Product IDs", callback_data="a:productids")],
                [InlineKeyboardButton("⬅️ Quay lại", callback_data="u:home")],
            ]
            await q.edit_message_text(
                "🛠 <b>Admin Panel</b>\n"
                "➕ /addcat Tên chuyên mục\n"
                "✏️ /editcat ID Tên mới\n"
                "🗑 /delcat ID\n"
                "➕ /addprod CAT_ID | Tên | Giá\n"
                "✏️ /editprod PROD_ID | Tên | Giá\n"
                "🗑 /delprod PROD_ID\n"
                "📦 /addstock PRODUCT_ID rồi xuống dòng danh sách acc\n"
                "📊 /stock PRODUCT_ID\n"
                "📜 /sold PRODUCT_ID",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows)
            )
            return
        if data == "a:productids":
            await q.edit_message_text(self._format_product_ids(), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Quay lại", callback_data="a:panel")]]))
            return

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        upsert_user(update.effective_user)
        await update.message.reply_text("Dùng /start để xem danh sách sản phẩm.", reply_markup=self.user_main_keyboard(update.effective_user.id))

    def _is_admin(self, user_id: int) -> bool:
        return user_id == int(self.cfg.admin_id or 0) and user_id in ADMIN_MODE

    async def admin_guard(self, update: Update) -> bool:
        if not self._is_admin(update.effective_user.id):
            await update.message.reply_text("❌ Không có quyền admin hoặc chưa /checkadmin.")
            return False
        return True

    async def cmd_addcat(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        name = " ".join(context.args).strip()
        if not name:
            await update.message.reply_text("Dùng: /addcat Tên chuyên mục")
            return
        cid = add_category(name)
        await update.message.reply_text(f"✅ Đã thêm chuyên mục #{cid}: {name}")

    async def cmd_editcat(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        if len(context.args) < 2:
            await update.message.reply_text("Dùng: /editcat ID Tên mới")
            return
        edit_category(safe_int(context.args[0], 0), " ".join(context.args[1:]).strip())
        await update.message.reply_text(f"✅ Đã sửa chuyên mục #{context.args[0]}")

    async def cmd_delcat(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        cid = safe_int(context.args[0], 0) if context.args else 0
        if cid <= 0:
            await update.message.reply_text("Dùng: /delcat ID")
            return
        delete_category(cid)
        await update.message.reply_text(f"✅ Đã ẩn chuyên mục #{cid}")

    def _parse_pipe(self, raw: str) -> List[str]:
        return [x.strip() for x in raw.split("|")]

    async def cmd_addprod(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        parts = self._parse_pipe(update.message.text.replace("/addprod", "", 1).strip())
        if len(parts) < 3:
            await update.message.reply_text("Dùng: /addprod CAT_ID | Tên | Giá")
            return
        cid = safe_int(parts[0], 0)
        name = parts[1]
        price = safe_int(parts[2], 0)
        if cid <= 0 or not name or price <= 0:
            await update.message.reply_text("❌ Sai dữ liệu.")
            return
        pid = add_product(cid, name, price)
        await update.message.reply_text(f"✅ Đã thêm sản phẩm #{pid}: {name}")

    async def cmd_editprod(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        parts = self._parse_pipe(update.message.text.replace("/editprod", "", 1).strip())
        if len(parts) < 3:
            await update.message.reply_text("Dùng: /editprod PROD_ID | Tên | Giá")
            return
        edit_product(safe_int(parts[0], 0), parts[1], safe_int(parts[2], 0))
        await update.message.reply_text(f"✅ Đã sửa sản phẩm #{parts[0]}")

    async def cmd_delprod(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        pid = safe_int(context.args[0], 0) if context.args else 0
        if pid <= 0:
            await update.message.reply_text("Dùng: /delprod PROD_ID")
            return
        delete_product(pid)
        await update.message.reply_text(f"✅ Đã ẩn sản phẩm #{pid}")

    def _format_product_ids(self) -> str:
        rows = list_active_products()
        if not rows:
            return "❌ Chưa có sản phẩm."
        lines = ["📦 <b>Danh sách PRODUCT_ID</b>\n"]
        for p in rows:
            lines.append(f"ID <code>{p['id']}</code> • {p['name']} • {int(p['price']):,}đ")
        return "\n".join(lines)

    async def cmd_productids(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        await update.message.reply_text(self._format_product_ids(), parse_mode=ParseMode.HTML)

    async def cmd_addstock(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        raw = (update.message.text or "").splitlines()
        first = raw[0].split()
        if len(first) < 2:
            await update.message.reply_text("Dùng:\n/addstock PRODUCT_ID\nacc1\nacc2")
            return
        product_id = safe_int(first[1], 0)
        if product_id <= 0 or not get_product(product_id):
            await update.message.reply_text("❌ PRODUCT_ID không hợp lệ.")
            return
        n = add_product_items(product_id, raw[1:])
        await update.message.reply_text(f"✅ Đã thêm {n} acc vào sản phẩm {product_id}")

    async def cmd_stock(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        pid = safe_int(context.args[0], 0) if context.args else 0
        if pid <= 0:
            await update.message.reply_text("Dùng: /stock PRODUCT_ID")
            return
        prod = get_product(pid)
        if not prod:
            await update.message.reply_text("❌ Không tìm thấy sản phẩm.")
            return
        await update.message.reply_text(f"📦 {prod['name']}\nCòn: {get_available_stock(pid)} acc")

    async def cmd_sold(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_guard(update):
            return
        pid = safe_int(context.args[0], 0) if context.args else 0
        if pid <= 0:
            await update.message.reply_text("Dùng: /sold PRODUCT_ID")
            return
        prod = get_product(pid)
        if not prod:
            await update.message.reply_text("❌ Không tìm thấy sản phẩm.")
            return
        rows = list_recent_sold_items(pid, 10)
        if not rows:
            await update.message.reply_text(f"📦 {prod['name']}\nChưa có acc nào đã bán.")
            return
        lines = [f"📦 {prod['name']} • 10 acc đã bán gần nhất:\n"]
        for r in rows:
            lines.append(f"#{r['id']} • Order {r['order_id']} • {r['sold_at']}\n{r['content']}")
        await update.message.reply_text("\n\n".join(lines))

    def _payos_headers(self) -> Dict[str, str]:
        return {"x-client-id": str(self.cfg.payos_client_id or "").strip(), "x-api-key": str(self.cfg.payos_api_key or "").strip(), "Content-Type": "application/json"}

    def create_payos_product_payment(self, user_id: int, product_id: int) -> Dict[str, Any]:
        prod = get_product(product_id)
        if not prod:
            raise RuntimeError("Sản phẩm không tồn tại")
        if get_available_stock(product_id) <= 0:
            raise RuntimeError("Hết hàng")
        if not (self.cfg.payos_client_id and self.cfg.payos_api_key and self.cfg.payos_checksum_key):
            raise RuntimeError("Thiếu cấu hình PayOS trong tele_shop_config.json")
        order_code = gen_payos_order_code(user_id)
        payload = {
            "orderCode": order_code,
            "amount": int(prod["price"]),
            "description": f"SP{product_id}-{user_id%10000}",
            "returnUrl": self.cfg.payos_return_url,
            "cancelUrl": self.cfg.payos_cancel_url,
            "expiredAt": int(time.time()) + 600,
            "items": [{"name": str(prod["name"])[:25], "quantity": 1, "price": int(prod["price"])}],
        }
        payload["signature"] = create_payos_signature(payload, self.cfg.payos_checksum_key)
        r = requests.post("https://api-merchant.payos.vn/v2/payment-requests", headers=self._payos_headers(), json=payload, timeout=30)
        data = r.json()
        if r.status_code >= 300 or str(data.get("code")) != "00":
            raise RuntimeError(data.get("desc") or data.get("message") or f"HTTP {r.status_code}")
        info = data.get("data") or {}
        con = db_connect()
        cur = con.cursor()
        cur.execute("""
            INSERT OR REPLACE INTO payos_product_orders(order_code, user_id, product_id, amount, payment_link_id, checkout_url, qr_code, status, raw_response, created_at, paid_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,NULL)
        """, (
            int(info.get("orderCode") or order_code), int(user_id), int(product_id), int(info.get("amount") or prod["price"]),
            str(info.get("paymentLinkId") or ""), str(info.get("checkoutUrl") or ""), str(info.get("qrCode") or ""),
            str(info.get("status") or "PENDING"), json.dumps(data, ensure_ascii=False), now_str(),
        ))
        con.commit()
        con.close()
        create_order(user_id, product_id, int(prod["price"]), int(info.get("orderCode") or order_code), str(info.get("paymentLinkId") or ""), "PENDING")
        return data

    async def _deliver_paid_order(self, user_id: int, order_code: int, payment_link_id: str):
        order = get_order_by_payment_code(order_code)
        if not order or str(order["status"]).upper() == "PAID":
            return
        prod = get_product(int(order["product_id"]))
        item_content = reserve_next_unsold_item(int(order["product_id"]), int(order["id"]))
        if not item_content:
            await self._app.bot.send_message(chat_id=user_id, text=f"⚠️ Đơn #{order['id']} đã thanh toán nhưng hiện tạm hết acc. Liên hệ admin.")
            return
        mark_order_paid(order_code, payment_link_id)
        text = (
            "✅ <b>Thanh toán thành công</b>\n"
            f"🧾 Đơn: <b>#{order['id']}</b>\n"
            f"🛒 Sản phẩm: <b>{prod['name'] if prod else order['product_name']}</b>\n\n"
            f"📦 <b>Kết quả trả về:</b>\n{item_content}"
        )
        await self._app.bot.send_message(chat_id=user_id, text=text, parse_mode=ParseMode.HTML)

    def poll_payos_pending_sync(self):
        if not (self.cfg.payos_client_id and self.cfg.payos_api_key):
            return
        con = db_connect()
        cur = con.cursor()
        cur.execute("SELECT order_code, user_id FROM payos_product_orders WHERE status='PENDING' ORDER BY id DESC LIMIT 20")
        rows = cur.fetchall()
        con.close()
        for row in rows:
            order_code = int(row["order_code"])
            user_id = int(row["user_id"])
            try:
                r = requests.get(f"https://api-merchant.payos.vn/v2/payment-requests/{order_code}", headers=self._payos_headers(), timeout=20)
                data = r.json()
                if r.status_code >= 300 or str(data.get("code")) != "00":
                    continue
                info = data.get("data") or {}
                status = str(info.get("status") or "").upper().strip()
                if status == "PAID":
                    con = db_connect()
                    cur = con.cursor()
                    cur.execute("UPDATE payos_product_orders SET status='PAID', paid_at=? WHERE order_code=?", (now_str(), order_code))
                    con.commit()
                    con.close()
                    if self._app and self._bot_loop:
                        asyncio.run_coroutine_threadsafe(self._deliver_paid_order(user_id, order_code, str(info.get("id") or info.get("paymentLinkId") or "")), self._bot_loop)
                elif status in {"EXPIRED", "CANCELLED"}:
                    con = db_connect()
                    cur = con.cursor()
                    cur.execute("UPDATE payos_product_orders SET status=? WHERE order_code=?", (status, order_code))
                    cur.execute("UPDATE orders SET status=? WHERE payment_order_code=? AND status='PENDING'", (status, order_code))
                    con.commit()
                    con.close()
            except Exception as e:
                self.log(f"PayOS poll order {order_code} error: {e}")

    def poll_loop(self):
        self.log("Poll thread started.")
        while not self._stop_event.is_set():
            try:
                self.poll_payos_pending_sync()
            except Exception as e:
                self.log(f"Poll loop error: {e}")
            self._stop_event.wait(max(5, int(self.cfg.poll_interval or 15)))
        self.log("Poll thread stopped.")

    def _build_application(self) -> Application:
        app = Application.builder().token(self.cfg.bot_token).build()
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_help))
        app.add_handler(CommandHandler("getchatid", self.cmd_getchatid))
        app.add_handler(CommandHandler("checkadmin", self.cmd_checkadmin))
        app.add_handler(CommandHandler("addcat", self.cmd_addcat))
        app.add_handler(CommandHandler("editcat", self.cmd_editcat))
        app.add_handler(CommandHandler("delcat", self.cmd_delcat))
        app.add_handler(CommandHandler("addprod", self.cmd_addprod))
        app.add_handler(CommandHandler("editprod", self.cmd_editprod))
        app.add_handler(CommandHandler("delprod", self.cmd_delprod))
        app.add_handler(CommandHandler("productids", self.cmd_productids))
        app.add_handler(CommandHandler("addstock", self.cmd_addstock))
        app.add_handler(CommandHandler("stock", self.cmd_stock))
        app.add_handler(CommandHandler("sold", self.cmd_sold))
        app.add_handler(CallbackQueryHandler(self.on_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_message))
        return app

    def _bot_thread_main(self):
        try:
            asyncio.set_event_loop(asyncio.new_event_loop())
            loop = asyncio.get_event_loop()
            self._bot_loop = loop
            self._app = self._build_application()
            self.log("Telegram bot starting...")
            async def runner():
                await self._app.initialize()
                await self._app.start()
                await self._app.updater.start_polling(drop_pending_updates=True)
                me = await self._app.bot.get_me()
                self.log(f"Bot username: @{me.username}")
                while not self._stop_event.is_set():
                    await asyncio.sleep(0.5)
                await self._app.updater.stop()
                await self._app.stop()
                await self._app.shutdown()
            loop.run_until_complete(runner())
        except Exception as e:
            self.log(f"Bot thread error: {e}")

    def start(self):
        if not self.cfg.bot_token:
            raise RuntimeError("Chưa nhập BOT TOKEN trong tele_shop_config.json")
        if int(self.cfg.admin_id or 0) <= 0:
            raise RuntimeError("Chưa nhập ADMIN ID trong tele_shop_config.json")
        self._stop_event.clear()
        self._bot_thread = threading.Thread(target=self._bot_thread_main, daemon=True)
        self._bot_thread.start()
        self._poll_thread = threading.Thread(target=self.poll_loop, daemon=True)
        self._poll_thread.start()
        self.log("✅ Started.")

    def stop(self):
        self._stop_event.set()
        self.log("⛔ Stopping...")

if __name__ == "__main__":
    init_db()
    runner = BotRunner()
    try:
        runner.start()
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        runner.stop()
