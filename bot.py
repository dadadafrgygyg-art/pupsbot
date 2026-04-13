from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "grocery_bot.db"

(
    ADD_ITEM_NAME,
    ADD_ITEM_QTY,
    ADD_ITEM_UNIT,
    ADD_ITEM_NOTE,
    BOUGHT_PICK,
    BOUGHT_QTY,
    BOUGHT_PRICE,
    ADD_STOCK_NAME,
    ADD_STOCK_QTY,
    ADD_STOCK_UNIT,
    USE_STOCK_NAME,
    USE_STOCK_QTY,
    THRESHOLD_NAME,
    THRESHOLD_VALUE,
    EXPENSES_PERIOD,
) = range(15)


@dataclass
class Settings:
    token: str
    allowed_user_ids: set[int]
    allowed_usernames: set[str]
    check_interval_hours: int = 6
    notification_cooldown_hours: int = 12
    currency: str = "₽"


settings: Optional[Settings] = None

HELP_TEXT = """
Доступные команды:

/start — запуск и регистрация
/help — показать помощь
/add_item — добавить продукт в список покупок
/list — показать список покупок
/bought — отметить, что продукт куплен, и сохранить сумму
/inventory — показать текущие остатки
/add_stock — вручную добавить остаток дома
/use_stock — списать продукт из дома
/set_threshold — задать минимальный порог остатка
/low_stock — показать, что заканчивается
/expenses — показать расходы за период
/report_month — отчёт за текущий месяц
/cancel — отменить текущее действие
""".strip()

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["/add_item", "/list"],
        ["/inventory", "/bought"],
        ["/add_stock", "/use_stock"],
        ["/low_stock", "/expenses"],
        ["/report_month", "/help"],
    ],
    resize_keyboard=True,
)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def split_csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def normalize_username(username: str) -> str:
    username = username.strip()
    if username.startswith("https://t.me/"):
        username = username.rsplit("/", 1)[-1]
    if username.startswith("@"):
        username = username[1:]
    return username.strip().lower()


def load_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в .env")

    allowed_ids = {int(item) for item in split_csv(os.getenv("ALLOWED_USER_IDS", ""))}
    allowed_usernames = {
        normalize_username(item)
        for item in split_csv(os.getenv("ALLOWED_USERNAMES", ""))
        if normalize_username(item)
    }
    if not allowed_ids and not allowed_usernames:
        raise RuntimeError("Нужно указать ALLOWED_USER_IDS или ALLOWED_USERNAMES в .env")

    return Settings(
        token=token,
        allowed_user_ids=allowed_ids,
        allowed_usernames=allowed_usernames,
        check_interval_hours=int(os.getenv("LOW_STOCK_CHECK_HOURS", "6")),
        notification_cooldown_hours=int(os.getenv("NOTIFICATION_COOLDOWN_HOURS", "12")),
        currency=os.getenv("CURRENCY_SYMBOL", "₽").strip() or "₽",
    )


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def init_db() -> None:
    with closing(get_conn()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                unit TEXT NOT NULL DEFAULT 'шт',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS inventory (
                product_id INTEGER PRIMARY KEY,
                quantity REAL NOT NULL DEFAULT 0,
                threshold REAL NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS shopping_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                requested_quantity REAL NOT NULL,
                note TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                bought_at TEXT,
                FOREIGN KEY(product_id) REFERENCES products(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            );

            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                quantity REAL NOT NULL,
                total_price REAL NOT NULL,
                buyer_id INTEGER NOT NULL,
                purchased_at TEXT NOT NULL,
                shopping_item_id INTEGER,
                FOREIGN KEY(product_id) REFERENCES products(id),
                FOREIGN KEY(buyer_id) REFERENCES users(id),
                FOREIGN KEY(shopping_item_id) REFERENCES shopping_list(id)
            );

            CREATE TABLE IF NOT EXISTS notifications_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                sent_to INTEGER NOT NULL,
                notification_type TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                FOREIGN KEY(product_id) REFERENCES products(id)
            );
            """
        )

        existing_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "username" not in existing_columns:
            conn.execute("ALTER TABLE users ADD COLUMN username TEXT")


def normalize_name(name: str) -> str:
    return " ".join(name.strip().split())


def user_is_allowed(update: Update) -> bool:
    tg_user = update.effective_user
    if not tg_user or not settings:
        return False
    username = normalize_username(tg_user.username or "")
    return tg_user.id in settings.allowed_user_ids or username in settings.allowed_usernames


async def require_allowed(update: Update) -> bool:
    if user_is_allowed(update):
        return True
    text = (
        "У вас нет доступа к этому боту. Проверьте, что ваш Telegram username добавлен в настройки."
    )
    if update.message:
        await update.message.reply_text(text)
    elif update.callback_query:
        await update.callback_query.answer("Нет доступа", show_alert=True)
    return False


def ensure_user(telegram_id: int, name: str, username: str | None) -> int:
    with closing(get_conn()) as conn, conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, username, name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username=excluded.username,
                name=excluded.name
            """,
            (telegram_id, normalize_username(username or "") or None, name, now_iso()),
        )
        row = conn.execute(
            "SELECT id FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
        return int(row["id"])


def get_user_db_id(telegram_id: int) -> int:
    with closing(get_conn()) as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row:
        raise ValueError("Пользователь не найден в базе")
    return int(row["id"])


def get_or_create_product(name: str, unit: str = "шт") -> int:
    name = normalize_name(name)
    unit = unit.strip() or "шт"
    with closing(get_conn()) as conn, conn:
        row = conn.execute(
            "SELECT id FROM products WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        if row:
            return int(row["id"])
        conn.execute(
            "INSERT INTO products (name, unit, created_at) VALUES (?, ?, ?)",
            (name, unit, now_iso()),
        )
        product_id = int(
            conn.execute(
                "SELECT id FROM products WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()["id"]
        )
        conn.execute(
            "INSERT OR IGNORE INTO inventory (product_id, quantity, threshold, updated_at) VALUES (?, 0, 1, ?)",
            (product_id, now_iso()),
        )
        return product_id


def get_product_by_name(name: str) -> Optional[sqlite3.Row]:
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT p.id, p.name, p.unit, COALESCE(i.quantity, 0) AS quantity,
                   COALESCE(i.threshold, 1) AS threshold
            FROM products p
            LEFT JOIN inventory i ON i.product_id = p.id
            WHERE p.name = ? COLLATE NOCASE
            """,
            (normalize_name(name),),
        ).fetchone()


def add_shopping_item(product_id: int, requested_quantity: float, note: str, created_by: int) -> int:
    with closing(get_conn()) as conn, conn:
        conn.execute(
            """
            INSERT INTO shopping_list (product_id, requested_quantity, note, status, created_by, created_at)
            VALUES (?, ?, ?, 'pending', ?, ?)
            """,
            (product_id, requested_quantity, note, created_by, now_iso()),
        )
        return int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])


def list_pending_items() -> list[sqlite3.Row]:
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT s.id, p.name, p.unit, s.requested_quantity, COALESCE(s.note, '') AS note,
                   s.created_at, u.name AS created_by_name
            FROM shopping_list s
            JOIN products p ON p.id = s.product_id
            JOIN users u ON u.id = s.created_by
            WHERE s.status = 'pending'
            ORDER BY s.created_at ASC
            """
        ).fetchall()


def mark_bought(item_id: int, quantity: float, total_price: float, buyer_id: int) -> sqlite3.Row:
    with closing(get_conn()) as conn, conn:
        item = conn.execute(
            """
            SELECT s.id, s.product_id, p.name, p.unit
            FROM shopping_list s
            JOIN products p ON p.id = s.product_id
            WHERE s.id = ? AND s.status = 'pending'
            """,
            (item_id,),
        ).fetchone()
        if not item:
            raise ValueError("Позиция списка покупок не найдена или уже закрыта")

        conn.execute(
            "UPDATE shopping_list SET status = 'bought', bought_at = ? WHERE id = ?",
            (now_iso(), item_id),
        )
        conn.execute(
            """
            INSERT INTO expenses (product_id, quantity, total_price, buyer_id, purchased_at, shopping_item_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (item["product_id"], quantity, total_price, buyer_id, now_iso(), item_id),
        )
        conn.execute(
            """
            INSERT INTO inventory (product_id, quantity, threshold, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(product_id) DO UPDATE SET
                quantity = quantity + excluded.quantity,
                updated_at = excluded.updated_at
            """,
            (item["product_id"], quantity, now_iso()),
        )
        return item


def adjust_stock(product_id: int, delta: float, default_threshold: float = 1) -> sqlite3.Row:
    with closing(get_conn()) as conn, conn:
        current = conn.execute(
            "SELECT quantity FROM inventory WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        current_qty = float(current["quantity"]) if current else 0.0
        new_qty = max(0.0, current_qty + delta)
        conn.execute(
            """
            INSERT INTO inventory (product_id, quantity, threshold, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(product_id) DO UPDATE SET
                quantity = excluded.quantity,
                updated_at = excluded.updated_at
            """,
            (product_id, new_qty, default_threshold, now_iso()),
        )
        return conn.execute(
            """
            SELECT p.name, p.unit, i.quantity, i.threshold
            FROM inventory i
            JOIN products p ON p.id = i.product_id
            WHERE i.product_id = ?
            """,
            (product_id,),
        ).fetchone()


def set_threshold(product_id: int, threshold: float) -> sqlite3.Row:
    with closing(get_conn()) as conn, conn:
        conn.execute(
            """
            INSERT INTO inventory (product_id, quantity, threshold, updated_at)
            VALUES (?, 0, ?, ?)
            ON CONFLICT(product_id) DO UPDATE SET
                threshold = excluded.threshold,
                updated_at = excluded.updated_at
            """,
            (product_id, threshold, now_iso()),
        )
        return conn.execute(
            """
            SELECT p.name, p.unit, i.quantity, i.threshold
            FROM inventory i
            JOIN products p ON p.id = i.product_id
            WHERE i.product_id = ?
            """,
            (product_id,),
        ).fetchone()


def get_inventory() -> list[sqlite3.Row]:
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT p.name, p.unit, COALESCE(i.quantity, 0) AS quantity,
                   COALESCE(i.threshold, 1) AS threshold
            FROM products p
            LEFT JOIN inventory i ON i.product_id = p.id
            ORDER BY p.name COLLATE NOCASE ASC
            """
        ).fetchall()


def get_low_stock_items() -> list[sqlite3.Row]:
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT p.id, p.name, p.unit, i.quantity, i.threshold
            FROM inventory i
            JOIN products p ON p.id = i.product_id
            WHERE i.quantity <= i.threshold
            ORDER BY (i.quantity - i.threshold) ASC, p.name COLLATE NOCASE ASC
            """
        ).fetchall()


def get_expenses(days: int) -> list[sqlite3.Row]:
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT e.id, p.name, p.unit, e.quantity, e.total_price, e.purchased_at, u.name AS buyer_name
            FROM expenses e
            JOIN products p ON p.id = e.product_id
            JOIN users u ON u.id = e.buyer_id
            WHERE e.purchased_at >= ?
            ORDER BY e.purchased_at DESC
            """,
            (since,),
        ).fetchall()


def get_current_month_summary() -> sqlite3.Row:
    start = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with closing(get_conn()) as conn:
        return conn.execute(
            """
            SELECT COUNT(*) AS purchases,
                   COALESCE(SUM(total_price), 0) AS total_spent,
                   COALESCE(SUM(quantity), 0) AS total_quantity
            FROM expenses
            WHERE purchased_at >= ?
            """,
            (start.isoformat(timespec="seconds"),),
        ).fetchone()


def low_stock_recently_sent(product_id: int, telegram_id: int) -> bool:
    cutoff = (datetime.now() - timedelta(hours=settings.notification_cooldown_hours)).isoformat(timespec="seconds")
    with closing(get_conn()) as conn:
        row = conn.execute(
            """
            SELECT id FROM notifications_log
            WHERE product_id = ? AND sent_to = ? AND notification_type = 'low_stock' AND sent_at >= ?
            LIMIT 1
            """,
            (product_id, telegram_id, cutoff),
        ).fetchone()
        return row is not None


def log_notification(product_id: int, telegram_id: int, notification_type: str) -> None:
    with closing(get_conn()) as conn, conn:
        conn.execute(
            """
            INSERT INTO notifications_log (product_id, sent_to, notification_type, sent_at)
            VALUES (?, ?, ?, ?)
            """,
            (product_id, telegram_id, notification_type, now_iso()),
        )


def format_money(value: float) -> str:
    return f"{value:.2f} {settings.currency}"


def parse_positive_number(text: str) -> float:
    value = float(text.replace(",", ".").strip())
    if value <= 0:
        raise ValueError("Число должно быть положительным")
    return value


def chunked(rows: Iterable[str], size: int = 40) -> list[str]:
    items = list(rows)
    return ["\n".join(items[i:i + size]) for i in range(0, len(items), size)] or [""]


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    user = update.effective_user
    ensure_user(user.id, user.full_name, user.username)
    await update.message.reply_text(
        "Привет! Я готов вести общий список покупок, домашние остатки и расходы.",
        reply_markup=MAIN_KEYBOARD,
    )
    await update.message.reply_text(HELP_TEXT)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    await update.message.reply_text(HELP_TEXT, reply_markup=MAIN_KEYBOARD)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    context.user_data.clear()
    await update.message.reply_text("Действие отменено.", reply_markup=MAIN_KEYBOARD)
    return ConversationHandler.END


async def add_item_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    await update.message.reply_text("Введите название продукта, который нужно купить.")
    return ADD_ITEM_NAME


async def add_item_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["new_item_name"] = normalize_name(update.message.text)
    await update.message.reply_text("Введите количество, например 2 или 0.5")
    return ADD_ITEM_QTY


async def add_item_qty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["new_item_qty"] = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Количество должно быть положительным числом. Попробуйте ещё раз.")
        return ADD_ITEM_QTY
    await update.message.reply_text("Введите единицу измерения: шт, кг, л и так далее.")
    return ADD_ITEM_UNIT


async def add_item_unit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["new_item_unit"] = update.message.text.strip() or "шт"
    await update.message.reply_text("Добавьте комментарий или отправьте - если комментарий не нужен.")
    return ADD_ITEM_NOTE


async def add_item_note(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    note = "" if update.message.text.strip() == "-" else update.message.text.strip()
    tg_user = update.effective_user
    user_id = ensure_user(tg_user.id, tg_user.full_name, tg_user.username)
    product_id = get_or_create_product(
        context.user_data["new_item_name"],
        context.user_data["new_item_unit"],
    )
    item_id = add_shopping_item(product_id, context.user_data["new_item_qty"], note, user_id)
    context.user_data.clear()
    await update.message.reply_text(f"Готово. Позиция добавлена в список покупок под номером #{item_id}.")
    return ConversationHandler.END


async def show_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    items = list_pending_items()
    if not items:
        await update.message.reply_text("Список покупок сейчас пуст.")
        return
    lines = ["Список покупок:"]
    for row in items:
        note = f" — {row['note']}" if row["note"] else ""
        lines.append(f"#{row['id']}: {row['name']} — {row['requested_quantity']} {row['unit']}{note}")
    for part in chunked(lines):
        await update.message.reply_text(part)


async def bought_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    items = list_pending_items()
    if not items:
        await update.message.reply_text("Нет активных позиций для покупки.")
        return ConversationHandler.END
    keyboard = [
        [InlineKeyboardButton(f"#{row['id']} {row['name']} ({row['requested_quantity']} {row['unit']})", callback_data=f"buy:{row['id']}")]
        for row in items[:30]
    ]
    await update.message.reply_text("Выберите купленную позицию:", reply_markup=InlineKeyboardMarkup(keyboard))
    return BOUGHT_PICK


async def bought_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    context.user_data["bought_item_id"] = int(query.data.split(":", 1)[1])
    await query.edit_message_text("Введите фактически купленное количество.")
    return BOUGHT_QTY


async def bought_qty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        context.user_data["bought_qty"] = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Количество должно быть положительным числом. Попробуйте ещё раз.")
        return BOUGHT_QTY
    await update.message.reply_text(f"Введите общую стоимость покупки в {settings.currency}.")
    return BOUGHT_PRICE


async def bought_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        total_price = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Цена должна быть положительным числом. Попробуйте ещё раз.")
        return BOUGHT_PRICE
    tg_user = update.effective_user
    ensure_user(tg_user.id, tg_user.full_name, tg_user.username)
    buyer_id = get_user_db_id(tg_user.id)
    item = mark_bought(context.user_data["bought_item_id"], context.user_data["bought_qty"], total_price, buyer_id)
    context.user_data.clear()
    await update.message.reply_text(
        f"Покупка сохранена: {item['name']}. Остаток пополнен, расход записан на сумму {format_money(total_price)}."
    )
    return ConversationHandler.END


async def inventory(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    rows = get_inventory()
    if not rows:
        await update.message.reply_text("Запасы пока пустые.")
        return
    lines = ["Остатки дома:"]
    for row in rows:
        warning = " ⚠" if row["quantity"] <= row["threshold"] else ""
        lines.append(f"{row['name']}: {row['quantity']} {row['unit']} | порог {row['threshold']} {row['unit']}{warning}")
    for part in chunked(lines):
        await update.message.reply_text(part)


async def add_stock_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    await update.message.reply_text("Введите название продукта, остаток которого нужно увеличить.")
    return ADD_STOCK_NAME


async def add_stock_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["stock_name"] = normalize_name(update.message.text)
    if not get_product_by_name(context.user_data["stock_name"]):
        await update.message.reply_text("Такого продукта пока нет. Введите единицу измерения: шт, кг, л и так далее.")
        return ADD_STOCK_UNIT
    await update.message.reply_text("Введите, на сколько увеличить остаток.")
    return ADD_STOCK_QTY


async def add_stock_unit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["stock_unit"] = update.message.text.strip() or "шт"
    await update.message.reply_text("Введите, на сколько увеличить остаток.")
    return ADD_STOCK_QTY


async def add_stock_qty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        qty = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Количество должно быть положительным числом. Попробуйте ещё раз.")
        return ADD_STOCK_QTY
    product = get_product_by_name(context.user_data["stock_name"])
    product_id = int(product["id"]) if product else get_or_create_product(context.user_data["stock_name"], context.user_data.get("stock_unit", "шт"))
    row = adjust_stock(product_id, qty)
    context.user_data.clear()
    await update.message.reply_text(f"Остаток обновлён: {row['name']} — теперь {row['quantity']} {row['unit']}.")
    return ConversationHandler.END


async def use_stock_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    await update.message.reply_text("Введите название продукта, который нужно списать.")
    return USE_STOCK_NAME


async def use_stock_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    product = get_product_by_name(update.message.text)
    if not product:
        await update.message.reply_text("Такой продукт не найден. Сначала добавьте его в список или в остатки.")
        return USE_STOCK_NAME
    context.user_data["use_product_id"] = int(product["id"])
    await update.message.reply_text("Введите, сколько было использовано.")
    return USE_STOCK_QTY


async def use_stock_qty(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        qty = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Количество должно быть положительным числом. Попробуйте ещё раз.")
        return USE_STOCK_QTY
    row = adjust_stock(context.user_data["use_product_id"], -qty)
    context.user_data.clear()
    await update.message.reply_text(f"Остаток уменьшен: {row['name']} — теперь {row['quantity']} {row['unit']}.")
    return ConversationHandler.END


async def threshold_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    await update.message.reply_text("Введите название продукта, для которого нужно задать порог.")
    return THRESHOLD_NAME


async def threshold_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    product = get_product_by_name(update.message.text)
    if not product:
        await update.message.reply_text("Продукт не найден. Сначала добавьте его в список или в остатки.")
        return THRESHOLD_NAME
    context.user_data["threshold_product_id"] = int(product["id"])
    await update.message.reply_text(f"Введите минимальный остаток для {product['name']} в {product['unit']}.")
    return THRESHOLD_VALUE


async def threshold_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    try:
        threshold = parse_positive_number(update.message.text)
    except ValueError:
        await update.message.reply_text("Порог должен быть положительным числом. Попробуйте ещё раз.")
        return THRESHOLD_VALUE
    row = set_threshold(context.user_data["threshold_product_id"], threshold)
    context.user_data.clear()
    await update.message.reply_text(
        f"Порог обновлён: {row['name']} — уведомление придёт при остатке {row['threshold']} {row['unit']} и ниже."
    )
    return ConversationHandler.END


async def low_stock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    rows = get_low_stock_items()
    if not rows:
        await update.message.reply_text("Сейчас нет продуктов с низким остатком.")
        return
    lines = ["Заканчиваются продукты:"]
    for row in rows:
        lines.append(f"{row['name']}: осталось {row['quantity']} {row['unit']}, порог {row['threshold']} {row['unit']}")
    await update.message.reply_text("\n".join(lines))


async def expenses_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("7 дней", callback_data="exp:7")],
            [InlineKeyboardButton("30 дней", callback_data="exp:30")],
            [InlineKeyboardButton("90 дней", callback_data="exp:90")],
        ]
    )
    await update.message.reply_text("Выберите период расходов:", reply_markup=keyboard)
    return EXPENSES_PERIOD


async def expenses_period(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await require_allowed(update):
        return ConversationHandler.END
    query = update.callback_query
    await query.answer()
    days = int(query.data.split(":", 1)[1])
    rows = get_expenses(days)
    if not rows:
        await query.edit_message_text("За выбранный период расходов нет.")
        return ConversationHandler.END
    total = sum(float(row["total_price"]) for row in rows)
    lines = [f"Расходы за {days} дней: {format_money(total)}", ""]
    for row in rows[:30]:
        lines.append(
            f"{row['purchased_at'][:10]} — {row['name']} — {row['quantity']} {row['unit']} — {format_money(float(row['total_price']))} — {row['buyer_name']}"
        )
    await query.edit_message_text("\n".join(lines))
    return ConversationHandler.END


async def report_month(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await require_allowed(update):
        return
    summary = get_current_month_summary()
    await update.message.reply_text(
        "Отчёт за текущий месяц:\n"
        f"Покупок: {summary['purchases']}\n"
        f"Куплено единиц товара: {float(summary['total_quantity']):.2f}\n"
        f"Потрачено: {format_money(float(summary['total_spent']))}"
    )


async def scheduled_low_stock_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = get_low_stock_items()
    if not rows:
        return
    known_users: set[int] = set(settings.allowed_user_ids)
    with closing(get_conn()) as conn:
        for row in conn.execute("SELECT telegram_id FROM users").fetchall():
            known_users.add(int(row["telegram_id"]))
    for item in rows:
        for telegram_id in known_users:
            if low_stock_recently_sent(int(item["id"]), telegram_id):
                continue
            text = (
                f"Заканчивается продукт: {item['name']}\n"
                f"Осталось: {item['quantity']} {item['unit']}\n"
                f"Порог: {item['threshold']} {item['unit']}\n"
                "Пора добавить его в список покупок."
            )
            try:
                await context.bot.send_message(chat_id=telegram_id, text=text)
                log_notification(int(item["id"]), telegram_id, "low_stock")
            except Exception as exc:
                logger.exception("Не удалось отправить уведомление %s: %s", telegram_id, exc)


def build_application() -> Application:
    application = Application.builder().token(settings.token).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("list", show_list))
    application.add_handler(CommandHandler("inventory", inventory))
    application.add_handler(CommandHandler("low_stock", low_stock))
    application.add_handler(CommandHandler("report_month", report_month))
    application.add_handler(CommandHandler("cancel", cancel))

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("add_item", add_item_start)],
            states={
                ADD_ITEM_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_item_name)],
                ADD_ITEM_QTY: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_item_qty)],
                ADD_ITEM_UNIT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_item_unit)],
                ADD_ITEM_NOTE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_item_note)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("bought", bought_start)],
            states={
                BOUGHT_PICK: [CallbackQueryHandler(bought_pick, pattern=r"^buy:\d+$")],
                BOUGHT_QTY: [MessageHandler(filters.TEXT & ~filters.COMMAND, bought_qty)],
                BOUGHT_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, bought_price)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("add_stock", add_stock_start)],
            states={
                ADD_STOCK_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_stock_name)],
                ADD_STOCK_UNIT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_stock_unit)],
                ADD_STOCK_QTY: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_stock_qty)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("use_stock", use_stock_start)],
            states={
                USE_STOCK_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, use_stock_name)],
                USE_STOCK_QTY: [MessageHandler(filters.TEXT & ~filters.COMMAND, use_stock_qty)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("set_threshold", threshold_start)],
            states={
                THRESHOLD_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, threshold_name)],
                THRESHOLD_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, threshold_value)],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("expenses", expenses_start)],
            states={
                EXPENSES_PERIOD: [CallbackQueryHandler(expenses_period, pattern=r"^exp:\d+$")],
            },
            fallbacks=[CommandHandler("cancel", cancel)],
        )
    )

    if application.job_queue is None:
        raise RuntimeError("JobQueue недоступен. Установите python-telegram-bot[job-queue].")

    application.job_queue.run_repeating(
        scheduled_low_stock_check,
        interval=settings.check_interval_hours * 3600,
        first=30,
        name="low_stock_check",
    )
    return application


def main() -> None:
    global settings
    settings = load_settings()
    init_db()
    application = build_application()
    logger.info("Бот запущен")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
